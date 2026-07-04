"""One-time data pipeline for all of New York City: fetches and caches the
OSM walk graph, NYC building footprints (with heights), and the street tree
census for the configured bounding box.

At city scale (~1M buildings, ~680K trees) GeoJSON is too slow to parse at
server startup, so geometry is cached as WKB inside pickles instead, and the
walk graph is additionally pickled (GraphML parsing of a city-size graph
takes minutes; pickle loads in seconds).

Run stages individually or all: python3 build_data.py [graph|buildings|trees]
"""
import pickle
import sys

import numpy as np
import osmnx as ox
import requests
from shapely import to_wkb
from shapely.geometry import shape

import config

# The Socrata "BUILDING" view (5zhs-2jue) is truncated at 200K rows; the
# ArcGIS feature service is the full ~1.08M-building dataset with heights.
NYC_BUILDINGS_ARCGIS = (
    "https://services6.arcgis.com/yG5s3afENB5iO9fj/arcgis/rest/services/BUILDING_view/FeatureServer/0/query"
)
NYC_TREES_ENDPOINT = "https://data.cityofnewyork.us/resource/uvpi-gqnh.json"
PAGE_SIZE = 20000
ARCGIS_PAGE_SIZE = 2000  # service maxRecordCount

import os

# The default overpass-api.de endpoint rate-limits/blocks this environment.
# Mirror is selectable via OVERPASS_URL so the tile driver can alternate
# mirrors on retry (both known-working ones stall occasionally mid-query).
ox.settings.overpass_url = os.environ.get("OVERPASS_URL", "https://overpass.private.coffee/api/interpreter")
ox.settings.http_user_agent = "ShadeRoute/0.1 (research prototype; contact bapat.akshay1@gmail.com)"
ox.settings.overpass_rate_limit = False
ox.settings.requests_timeout = 180
ox.settings.max_query_area_size = 4 * 10**8  # 400 km^2 per subquery


GRID = 3  # tiles per axis — keeps each Overpass query Manhattan-sized, which the mirrors handle reliably
TILES_DIR = config.DATA_DIR / "tiles"


def tile_bbox(row, col):
    bbox = config.BBOX
    lat_step = (bbox["north"] - bbox["south"]) / GRID
    lng_step = (bbox["east"] - bbox["west"]) / GRID
    overlap = 0.003  # ~300m so boundary-crossing streets stitch cleanly
    south = bbox["south"] + row * lat_step - overlap
    north = bbox["south"] + (row + 1) * lat_step + overlap
    west = bbox["west"] + col * lng_step - overlap
    east = bbox["west"] + (col + 1) * lng_step + overlap
    return west, south, east, north


def build_tile(row, col):
    """Fetches one grid tile (unsimplified) and saves it as its own pickle,
    so a stalled Overpass response only costs one tile retry."""
    TILES_DIR.mkdir(exist_ok=True)
    west, south, east, north = tile_bbox(row, col)
    print(f"Tile r{row}c{col}: ({south:.3f},{west:.3f})-({north:.3f},{east:.3f}) via {ox.settings.overpass_url}", flush=True)
    try:
        tile = ox.graph_from_bbox(
            bbox=(west, south, east, north),
            network_type="walk",
            simplify=False,
            retain_all=True,
            truncate_by_edge=True,
        )
    except ValueError as exc:
        # Every NYC grid tile contains walkable land, so "no data" always
        # means a bad mirror response (e.g. a regional mirror that doesn't
        # carry NYC) — fail so the driver retries elsewhere, never save it.
        print(f"  no-data response, treating as failure: {exc}", flush=True)
        raise SystemExit(2)
    with open(TILES_DIR / f"tile_{row}_{col}.pickle", "wb") as f:
        pickle.dump(tile, f, protocol=5)
    print(f"  saved {len(tile.nodes)} nodes, {len(tile.edges)} edges", flush=True)


def compose_tiles():
    """Composes all fetched tiles, simplifies once (so tile boundaries don't
    leave doubled-up topology), keeps the largest connected component, and
    saves the final routing graph."""
    import networkx as nx

    tiles = []
    for row in range(GRID):
        for col in range(GRID):
            path = TILES_DIR / f"tile_{row}_{col}.pickle"
            if not path.exists():
                raise SystemExit(f"missing {path} — fetch all tiles first")
            with open(path, "rb") as f:
                tile = pickle.load(f)
            if tile is not None:
                tiles.append(tile)
    print(f"Composing {len(tiles)} tiles...", flush=True)
    graph = nx.compose_all(tiles)
    del tiles
    print(f"Composed: {len(graph.nodes)} nodes, {len(graph.edges)} edges. Simplifying...", flush=True)
    graph = ox.simplify_graph(graph)
    graph = ox.truncate.largest_component(graph, strongly=False)
    print(f"Final: {len(graph.nodes)} nodes, {len(graph.edges)} edges. Saving...", flush=True)
    with open(config.GRAPH_PICKLE_PATH, "wb") as f:
        pickle.dump(graph, f, protocol=5)
    print(f"Saved walk graph -> {config.GRAPH_PICKLE_PATH}", flush=True)


def build_walk_graph():
    for row in range(GRID):
        for col in range(GRID):
            build_tile(row, col)
    compose_tiles()


def _paged_fetch(endpoint, where, select=None):
    offset = 0
    while True:
        params = {"$where": where, "$limit": PAGE_SIZE, "$offset": offset}
        if select:
            params["$select"] = select
        resp = requests.get(endpoint, params=params, timeout=120)
        resp.raise_for_status()
        batch = resp.json()
        if not batch:
            return
        yield from batch
        offset += PAGE_SIZE
        print(f"  ...{offset} rows", flush=True)
        if len(batch) < PAGE_SIZE:
            return


def build_buildings():
    print("Fetching all NYC building footprints from ArcGIS (~1.08M, takes several minutes)...", flush=True)
    wkbs = []
    heights_ft = []
    last_oid = 0
    while True:
        resp = requests.get(
            NYC_BUILDINGS_ARCGIS,
            params={
                "where": f"HEIGHT_ROOF > 8 AND OBJECTID > {last_oid}",
                "outFields": "OBJECTID,HEIGHT_ROOF",
                "orderByFields": "OBJECTID",
                "resultRecordCount": ARCGIS_PAGE_SIZE,
                "f": "geojson",
                "outSR": 4326,
                "geometryPrecision": 6,
            },
            timeout=120,
        )
        resp.raise_for_status()
        features = resp.json().get("features", [])
        if not features:
            break
        for feat in features:
            props = feat.get("properties", {})
            geom_json = feat.get("geometry")
            height = props.get("HEIGHT_ROOF")
            if not geom_json or height is None:
                continue
            try:
                geom = shape(geom_json)
            except (ValueError, TypeError):
                continue
            if geom.is_empty:
                continue
            wkbs.append(to_wkb(geom))
            heights_ft.append(float(height))
        last_oid = features[-1]["properties"]["OBJECTID"]
        if len(wkbs) % 50000 < ARCGIS_PAGE_SIZE:
            print(f"  ...{len(wkbs)} buildings (OBJECTID {last_oid})", flush=True)
        if len(features) < ARCGIS_PAGE_SIZE:
            break

    data = {"wkb": wkbs, "heights_m": np.array(heights_ft) * 0.3048}
    with open(config.BUILDINGS_PICKLE_PATH, "wb") as f:
        pickle.dump(data, f, protocol=5)
    print(f"Saved {len(wkbs)} building footprints -> {config.BUILDINGS_PICKLE_PATH}", flush=True)


def build_trees():
    print("Fetching NYC street tree census...", flush=True)
    bbox = config.BBOX
    where = (
        f"latitude between {bbox['south']} and {bbox['north']} "
        f"AND longitude between {bbox['west']} and {bbox['east']} "
        "AND status = 'Alive'"
    )
    lngs, lats, dbhs = [], [], []
    for row in _paged_fetch(NYC_TREES_ENDPOINT, where, select="latitude,longitude,tree_dbh"):
        try:
            lat = float(row["latitude"])
            lng = float(row["longitude"])
            dbh = float(row.get("tree_dbh") or 0)
        except (KeyError, ValueError, TypeError):
            continue
        lngs.append(lng)
        lats.append(lat)
        dbhs.append(dbh)

    data = {
        "lng": np.array(lngs),
        "lat": np.array(lats),
        "dbh_in": np.array(dbhs),
    }
    with open(config.TREES_PICKLE_PATH, "wb") as f:
        pickle.dump(data, f, protocol=5)
    print(f"Saved {len(lngs)} trees -> {config.TREES_PICKLE_PATH}", flush=True)


if __name__ == "__main__":
    stages = sys.argv[1:] or ["graph", "buildings", "trees"]
    if stages[0] == "tile":
        build_tile(int(stages[1]), int(stages[2]))
        raise SystemExit(0)
    if stages[0] == "compose":
        compose_tiles()
        raise SystemExit(0)
    if "graph" in stages:
        build_walk_graph()
    if "buildings" in stages:
        build_buildings()
    if "trees" in stages:
        build_trees()
    print("Data pipeline complete.", flush=True)
