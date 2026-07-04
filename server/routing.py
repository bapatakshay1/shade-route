"""Builds a shade-weighted walk graph and finds shortest paths over it.

City-scale design notes:
- The walk graph covers all five boroughs (~1M+ edges), so per-request work
  is scoped to a padded bounding box around the requested endpoints; shadows
  are computed lazily for just that area (see shade_engine) and cached per
  (time bucket, area).
- Nearest-node lookup uses a BallTree built once at startup — osmnx's
  nearest_nodes rebuilds its index on every call, which is seconds of wasted
  work per request at this node count.
"""
import pickle

import networkx as nx
import numpy as np
from shapely.geometry import LineString
from sklearn.neighbors import BallTree

import config
from shade_engine import ShadeEngine

WALK_SPEED_MPS = 1.4
SHADE_CACHE_BUCKET_MINUTES = 15
INITIAL_PAD_DEG = 0.01  # ~1.1km
MAX_PAD_DEG = 0.12
PATH_SHADE_BUFFER_DEG = 0.0015  # ~150m — how far off the drawn path to show shadow/canopy shapes

# How strongly each mode avoids sun-exposed streets: weight multiplier is
# 1 + penalty * (1 - shade_fraction), so shade mode makes a fully exposed
# street cost 9x a fully shaded one — it will genuinely detour for shade.
OPTIMIZE_PENALTIES = {
    "shade": config.SHADE_PENALTY,
    "balanced": 1.5,
    "distance": 0.0,
}


def _round_to_bucket(when):
    minute = (when.minute // SHADE_CACHE_BUCKET_MINUTES) * SHADE_CACHE_BUCKET_MINUTES
    return when.replace(minute=minute, second=0, microsecond=0)


class Router:
    def __init__(self):
        with open(config.GRAPH_PICKLE_PATH, "rb") as f:
            self.graph = pickle.load(f)
        self.shade_engine = ShadeEngine()

        self._node_ids = np.array(list(self.graph.nodes))
        xs = np.array([self.graph.nodes[n]["x"] for n in self._node_ids])
        ys = np.array([self.graph.nodes[n]["y"] for n in self._node_ids])
        self._node_x = xs
        self._node_y = ys
        self._node_xy = {n: (x, y) for n, x, y in zip(self._node_ids, xs, ys)}
        self._ball_tree = BallTree(np.deg2rad(np.column_stack([ys, xs])), metric="haversine")

        self._shadow_cache = {}  # (bucket, bbox_key) -> shadow_index or None
        self._fraction_cache = {}  # (bucket, bbox_key) -> {(u, v, k): shade_fraction}
        self._sun_cache = {}  # bucket -> (az, alt)

    def _edge_geom(self, u, v, data):
        if "geometry" in data:
            return data["geometry"]
        return LineString([self._node_xy[u], self._node_xy[v]])

    def nearest_node(self, lat, lng):
        _, idx = self._ball_tree.query(np.deg2rad([[lat, lng]]), k=1)
        return self._node_ids[idx[0][0]]

    def _padded_bbox(self, start_lat, start_lng, end_lat, end_lng, pad_deg):
        return (
            min(start_lng, end_lng) - pad_deg,
            min(start_lat, end_lat) - pad_deg,
            max(start_lng, end_lng) + pad_deg,
            max(start_lat, end_lat) + pad_deg,
        )

    def _subgraph_for_bbox(self, bbox):
        west, south, east, north = bbox
        mask = (self._node_x >= west) & (self._node_x <= east) & (self._node_y >= south) & (self._node_y <= north)
        return self.graph.subgraph(self._node_ids[mask])

    def _sun_for_bucket(self, bucket):
        cached = self._sun_cache.get(bucket)
        if cached is None:
            center_lat = (config.BBOX["north"] + config.BBOX["south"]) / 2
            center_lng = (config.BBOX["east"] + config.BBOX["west"]) / 2
            cached = self.shade_engine.sun_position(center_lat, center_lng, bucket)
            self._sun_cache[bucket] = cached
            if len(self._sun_cache) > 32:
                del self._sun_cache[next(iter(self._sun_cache))]
        return cached

    def _shadow_index(self, bucket, bbox):
        bbox_key = tuple(round(c, 3) for c in bbox)
        cache_key = (bucket, bbox_key)
        if cache_key in self._shadow_cache:
            return self._shadow_cache[cache_key]
        az, alt = self._sun_for_bucket(bucket)
        index = self.shade_engine.local_shadow_index(az, alt, bbox)
        self._shadow_cache[cache_key] = index
        if len(self._shadow_cache) > 8:
            del self._shadow_cache[next(iter(self._shadow_cache))]
        return index

    def _shade_fractions(self, sub, bucket, bbox, shadow_index):
        bbox_key = tuple(round(c, 3) for c in bbox)
        cache_key = (bucket, bbox_key)
        cached = self._fraction_cache.get(cache_key)
        if cached is not None:
            return cached

        fractions = {}
        for u, v, k, data in sub.edges(keys=True, data=True):
            geom = self._edge_geom(u, v, data)
            fractions[(u, v, k)] = self.shade_engine.edge_shade_fraction(geom, shadow_index)

        self._fraction_cache[cache_key] = fractions
        if len(self._fraction_cache) > 16:
            del self._fraction_cache[next(iter(self._fraction_cache))]
        return fractions

    def route(self, start_lat, start_lng, end_lat, end_lng, when, optimize="shade"):
        orig = self.nearest_node(start_lat, start_lng)
        dest = self.nearest_node(end_lat, end_lng)
        shade_penalty = OPTIMIZE_PENALTIES[optimize]
        bucket = _round_to_bucket(when)
        az, alt = self._sun_for_bucket(bucket)

        pad_deg = INITIAL_PAD_DEG
        while True:
            bbox = self._padded_bbox(start_lat, start_lng, end_lat, end_lng, pad_deg)
            sub = self._subgraph_for_bbox(bbox)
            shadow_index = self._shadow_index(bucket, bbox)
            fractions = self._shade_fractions(sub, bucket, bbox, shadow_index)

            for u, v, k, data in sub.edges(keys=True, data=True):
                shade = fractions[(u, v, k)]
                length = data.get("length") or self._edge_geom(u, v, data).length
                data["shade_fraction"] = shade
                data["shade_weight"] = length * (1 + shade_penalty * (1 - shade))

            try:
                path = nx.shortest_path(sub, orig, dest, weight="shade_weight")
                break
            except (nx.NetworkXNoPath, nx.NodeNotFound):
                if pad_deg >= MAX_PAD_DEG:
                    raise
                pad_deg = min(pad_deg * 3, MAX_PAD_DEG)

        return self._build_response(sub, path, az, alt, bucket, shadow_index)

    def _build_response(self, graph, path, az, alt, bucket, shadow_index):
        coords = []
        segments = []
        total_length = 0.0
        total_shaded_length = 0.0

        for u, v in zip(path[:-1], path[1:]):
            edge_data = graph.get_edge_data(u, v)
            data = min(edge_data.values(), key=lambda d: d["shade_weight"])
            geom = self._edge_geom(u, v, data)
            seg_coords = list(geom.coords)
            if self._node_xy[u] != seg_coords[0]:
                seg_coords = seg_coords[::-1]

            coords.extend(seg_coords if not coords else seg_coords[1:])

            length = data.get("length") or geom.length
            shade = data["shade_fraction"]
            total_length += length
            total_shaded_length += length * shade
            segments.append(
                {
                    "coordinates": seg_coords,
                    "shade_fraction": round(shade, 3),
                    "length_m": round(length, 1),
                }
            )

        shade_percent = (total_shaded_length / total_length * 100) if total_length else 0.0
        eta_minutes = (total_length / WALK_SPEED_MPS) / 60

        # Display shapes are restricted to a corridor hugging the path — an
        # L-shaped route's bounding rectangle would include blocks of shapes
        # nowhere near the walk.
        corridor = LineString(coords).buffer(PATH_SHADE_BUFFER_DEG)
        shadow_geojson, tree_geojson = self.shade_engine.display_shade_layers(shadow_index, corridor)

        return {
            "geojson": {
                "type": "Feature",
                "geometry": {"type": "LineString", "coordinates": coords},
                "properties": {},
            },
            "segments": segments,
            "distance_m": round(total_length, 1),
            "shade_percent": round(shade_percent, 1),
            "eta_minutes": round(eta_minutes, 1),
            "sun_azimuth": round(az, 1),
            "sun_altitude": round(alt, 1),
            "computed_for": bucket.isoformat(),
            "shadow_geojson": shadow_geojson,
            "tree_geojson": tree_geojson,
        }
