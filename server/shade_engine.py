"""Computes real-time shade for street segments from two sources:
building-cast shadows (via solar position) and tree canopy cover.

City-scale design: NYC has ~1M buildings, so shadows are NOT precomputed
globally per time bucket (that took ~1s per 18K buildings — minutes for the
whole city). Instead `local_shadow_index` computes shadows lazily for just
the buildings near a requested route, and the router caches that per
(time bucket, area). Each shadow is a true sweep of the footprint along the
shadow vector — not a convex hull, which rounds concave outlines into blobs.

For display, `display_shade_layers` dissolves the individual shadow pieces
into one merged layer and cuts out building footprints, so the map shows a
single clean shadow field on the ground instead of hundreds of overlapping
gray shapes stacked on top of the buildings themselves.
"""
import math
import pickle

import numpy as np
import shapely
from astral import Observer
from astral.sun import azimuth, elevation
from shapely.affinity import translate
from shapely.geometry import box
from shapely.geometry.polygon import orient
from shapely.ops import unary_union
from shapely.strtree import STRtree

import config

METERS_PER_DEG_LAT = 111_320.0
MAX_SHADOW_METERS = 150.0
MIN_ALTITUDE_DEG = 0.5  # below this, sun is at/below horizon -> treat as fully shaded
SWEEP_STEP_METERS = 15.0  # sweep resolution along the shadow vector
MAX_SWEEP_STEPS = 8
DISPLAY_SIMPLIFY_DEG = 1e-5  # ~1m — smooths display polygons without visible loss


def meters_per_deg_lng(lat):
    return 111_320.0 * math.cos(math.radians(lat))


class ShadeEngine:
    def __init__(self):
        self._load_buildings()
        self._load_trees()

    def _load_buildings(self):
        with open(config.BUILDINGS_PICKLE_PATH, "rb") as f:
            data = pickle.load(f)
        self.building_geoms = shapely.from_wkb(data["wkb"])
        self.building_heights_m = data["heights_m"]
        self.building_tree = STRtree(self.building_geoms)

    def _load_trees(self):
        with open(config.TREES_PICKLE_PATH, "rb") as f:
            data = pickle.load(f)
        radius_m = np.maximum(1.5, data["dbh_in"] * 0.3)
        radius_deg = radius_m / METERS_PER_DEG_LAT
        points = shapely.points(data["lng"], data["lat"])
        self.tree_polys = shapely.buffer(points, radius_deg, quad_segs=3)
        self.tree_tree = STRtree(self.tree_polys)

    def sun_position(self, lat, lng, when):
        """Returns (azimuth_deg, altitude_deg) for the given point and time."""
        observer = Observer(latitude=lat, longitude=lng)
        return azimuth(observer, when), elevation(observer, when)

    def local_shadow_index(self, az, alt, bbox):
        """Shadow polygons for the buildings within `bbox` (west, south,
        east, north) at this sun position. Returns None when the sun is below
        the horizon (caller treats everything as shaded). Otherwise returns
        (strtree, shadow_polys, building_idxs)."""
        if alt <= MIN_ALTITUDE_DEG:
            return None

        west, south, east, north = bbox
        ref_lat = (south + north) / 2
        mlng = meters_per_deg_lng(ref_lat)
        # Pad the query so shadows cast INTO the bbox from buildings just
        # outside it are still included.
        pad = MAX_SHADOW_METERS / min(METERS_PER_DEG_LAT, mlng)
        region = box(west - pad, south - pad, east + pad, north + pad)
        idxs = self.building_tree.query(region)

        shadow_dir_rad = math.radians(az + 180.0)
        dx_unit = math.sin(shadow_dir_rad)
        dy_unit = math.cos(shadow_dir_rad)
        tan_alt = math.tan(math.radians(alt))

        shadow_polys = []
        for i in idxs:
            geom = self.building_geoms[i]
            shadow_len_m = min(self.building_heights_m[i] / tan_alt, MAX_SHADOW_METERS)
            dx_deg = (dx_unit * shadow_len_m) / mlng
            dy_deg = (dy_unit * shadow_len_m) / METERS_PER_DEG_LAT
            steps = min(MAX_SWEEP_STEPS, max(2, int(shadow_len_m / SWEEP_STEP_METERS) + 1))
            sweep = [translate(geom, xoff=dx_deg * (s / steps), yoff=dy_deg * (s / steps)) for s in range(1, steps + 1)]
            shadow_polys.append(unary_union([geom, *sweep]))

        return STRtree(shadow_polys), shadow_polys, idxs

    def edge_shade_fraction(self, edge_geom, shadow_index):
        """Fraction (0-1) of edge_geom covered by building shadow or tree
        canopy. `shadow_index` comes from `local_shadow_index` (None means
        sun below horizon)."""
        length = edge_geom.length
        if length == 0:
            return 0.0

        if shadow_index is None:
            return 1.0

        shadow_tree, shadow_polys, _ = shadow_index
        combined_parts = [shadow_polys[i] for i in shadow_tree.query(edge_geom)]
        combined_parts.extend(self.tree_polys[i] for i in self.tree_tree.query(edge_geom))

        if not combined_parts:
            return 0.0

        combined = unary_union(combined_parts) if len(combined_parts) > 1 else combined_parts[0]
        if not combined.intersects(edge_geom):
            return 0.0

        shaded_length = edge_geom.intersection(combined).length
        return min(1.0, shaded_length / length)

    def display_shade_layers(self, shadow_index, corridor):
        """Clean display geometry along the route corridor (a shapely polygon,
        e.g. the path buffered ~150m): one dissolved shadow layer with
        building footprints cut out (shadows paint only the ground), and one
        dissolved tree-canopy layer. Each is returned as a GeoJSON
        MultiPolygon geometry dict (or None) so the frontend can hand it to a
        google.maps.Data layer in one shot instead of thousands of separate
        polygon components."""
        shadow_geojson = None
        if shadow_index is not None:
            shadow_tree, shadow_polys, _ = shadow_index
            near = [shadow_polys[i].intersection(corridor) for i in shadow_tree.query(corridor)]
            near = [g for g in near if not g.is_empty]
            if near:
                dissolved = unary_union(near)
                footprints = [self.building_geoms[i] for i in self.building_tree.query(corridor)]
                if footprints:
                    dissolved = dissolved.difference(unary_union(footprints))
                shadow_geojson = _to_multipolygon_geojson(dissolved.simplify(DISPLAY_SIMPLIFY_DEG))

        tree_geojson = None
        near_trees = [self.tree_polys[i].intersection(corridor) for i in self.tree_tree.query(corridor)]
        near_trees = [g for g in near_trees if not g.is_empty]
        if near_trees:
            tree_geojson = _to_multipolygon_geojson(unary_union(near_trees).simplify(DISPLAY_SIMPLIFY_DEG))

        return shadow_geojson, tree_geojson


MIN_DISPLAY_AREA_DEG2 = 1.5e-9  # ~15 m^2 — slivers below this are invisible noise


def _to_multipolygon_geojson(geom):
    """Normalizes a (Multi)Polygon into a GeoJSON MultiPolygon dict with
    consistent winding (exterior CCW, holes CW) and tiny slivers dropped."""
    if geom.is_empty:
        return None
    parts = geom.geoms if geom.geom_type == "MultiPolygon" else [geom]
    coords = []
    for part in parts:
        if part.geom_type != "Polygon" or part.exterior is None or part.area < MIN_DISPLAY_AREA_DEG2:
            continue
        part = orient(part, sign=1.0)
        rings = [[[round(x, 6), round(y, 6)] for x, y in part.exterior.coords]]
        for interior in part.interiors:
            rings.append([[round(x, 6), round(y, 6)] for x, y in interior.coords])
        coords.append(rings)
    if not coords:
        return None
    return {"type": "MultiPolygon", "coordinates": coords}
