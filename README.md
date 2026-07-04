# ShadeRoute

**Walking directions optimized for shade, across all of New York City.**

Google Maps tells you the fastest route. ShadeRoute tells you the *coolest* one — it simulates
where every building's shadow falls at the current (or any chosen) time, adds street-tree
canopy, scores every street segment in the city by how shaded it is, and routes you through
the shade. It runs its own routing engine because no mapping API has a concept of "shade."

![Shadows and tree canopy rendered along a route](docs/shadows-zoom17.png)

## Features

- **Shade-optimized walking routes** over the full NYC pedestrian network
  (all five boroughs: 307K intersections, 969K street segments from OpenStreetMap).
- **Real shadow simulation** — 1,075,308 real building footprints with measured roof heights
  (NYC Open Data) cast shadows using the sun's true azimuth/altitude for the requested time.
  652,173 living street trees (2015 Street Tree Census) contribute canopy cover.
- **Three routing modes** — segmented toggle in the UI:
  | Mode | Behavior |
  |---|---|
  | **Shade** | Aggressively detours for shade — an exposed street costs 9× a shaded one |
  | **Balanced** | Mild shade preference (~1.5× penalty), small detours only |
  | **Distance** | Pure shortest path, ignores sun entirely |
- **Time travel** — a datetime picker recomputes the route for any time of day/year;
  **Live mode** tracks the actual sun and refreshes as it moves.
- **Shadow visualization** — the shadows and tree canopy that produced the score are drawn
  on the map as one dissolved ground layer (building footprints are cut out so shadows never
  paint over the buildings themselves). Shapes appear only at zoom ≥ 16, where individual
  buildings are legible; zoomed out you get a clean map.
- **Live GPS navigation** — "Use current location" tracks you and automatically re-routes
  when you stray more than 40m off the path.
- **Route stats** — % of route in shade, distance, walking ETA, live sun position.
- **3D buildings** — optional tilted vector view (requires a Google Map ID, see setup).

![A shade-optimized Brooklyn route](docs/brooklyn-route.png)

## How it works

```
shade-route/
├── server/                 Python + FastAPI
│   ├── build_data.py       one-time data pipeline (OSM graph, buildings, trees)
│   ├── fetch_tiles.py      resilient tiled OSM fetcher (timeouts, mirror rotation)
│   ├── shade_engine.py     sun position, shadow casting, canopy, display geometry
│   ├── routing.py          shade-weighted graph search + caching
│   ├── main.py             API endpoints
│   └── data/               generated datasets (gitignored, ~900MB)
└── web/                    React + Vite + Google Maps JavaScript API
```

### The shade engine (`server/shade_engine.py`)

1. **Sun position** for the requested time via astronomical calculation (`astral`).
2. **Shadow casting**: each building footprint is swept along the shadow vector by
   `length = height / tan(sun_altitude)` (capped at 150m). The sweep is a union of
   interpolated translations — a true shadow shape, not a convex-hull blob.
3. **Tree canopy**: each street tree is buffered by a radius estimated from its measured
   trunk diameter.
4. **Segment scoring**: every street segment gets `shade_fraction` = the portion of its
   length covered by shadow or canopy (spatial-indexed intersection tests).

**City-scale trick:** shadows are *never* precomputed citywide. They're computed lazily for
just the buildings near the requested route and cached per (15-minute sun window, area).
First route in a fresh area ≈ 4–7s; repeats ≈ 0.5s.

### Routing (`server/routing.py`)

Dijkstra over the OSM walk graph with edge weight
`length × (1 + penalty × (1 − shade_fraction))`, where `penalty` depends on the selected
mode (8.0 / 1.5 / 0.0). The search runs on a bounding-box subgraph around the endpoints,
expanding automatically if no path is found. Nearest-node lookup uses a BallTree built once
at startup.

### Sun-below-horizon semantics

At night everything scores 100% shaded (no sun → no exposure), so all modes converge to the
shortest path. Try midday for dramatic mode differences.

## Setup

### Prerequisites

- Python 3.12+ (developed on 3.14) and Node 20+
- A [Google Maps Platform](https://console.cloud.google.com/google/maps-apis) project with
  billing enabled and these APIs turned on:
  - **Maps JavaScript API** (map rendering)
  - **Places API** (classic — powers address autocomplete; "Places API (New)" alone won't work)
  - **Directions API** (optional — only for the `/traffic-eta` drive/bike endpoint)
- Optional, for 3D buildings: a **Map ID** (Maps Platform → Map Management → Create Map ID →
  JavaScript / Vector / enable "3D Buildings")

### 1. Configure keys

```bash
cp .env.example .env            # server config — add your server key
cp web/.env.example web/.env    # web config — add your browser key + optional Map ID
```

Use two keys: a browser key restricted by HTTP referrer, and a server key restricted by IP.

### 2. Backend

```bash
cd server
python3 -m venv venv && source venv/bin/activate
pip install -r requirements.txt
```

### 3. Build the datasets (one-time, ~20–40 min)

```bash
python3 fetch_tiles.py            # NYC walk graph: 9 tiles, auto-retry, resumable
python3 build_data.py buildings   # 1.08M building footprints w/ heights (~6 min)
python3 build_data.py trees       # 652K street trees (~3 min)
```

`fetch_tiles.py` exists because public Overpass mirrors routinely stall on citywide queries:
it fetches tile subprocesses with hard timeouts, rotates mirrors on failure, resumes where it
left off, and rejects fake-empty responses (some mirrors only carry regional data). Rerunning
it is always safe.

### 4. Run

```bash
# backend (from server/, venv active) — first start loads the city graph, ~30-60s
uvicorn main:app --port 8000

# frontend (from web/)
npm install
npm run dev            # → http://localhost:5173
```

## API

### `GET /route`

| Param | Example | Notes |
|---|---|---|
| `start` | `40.6602,-73.9690` | `lat,lng`, must be inside NYC |
| `end` | `40.6829,-73.9754` | `lat,lng`, must be inside NYC |
| `optimize` | `shade` | `shade` \| `balanced` \| `distance` |
| `when` | `2026-07-04T13:00:00-04:00` | ISO 8601; defaults to now |

Returns the route as GeoJSON, per-segment `shade_fraction`, total `shade_percent`,
`distance_m`, `eta_minutes`, sun azimuth/altitude, and two dissolved MultiPolygons
(`shadow_geojson`, `tree_geojson`) for drawing the shade field along the route corridor.

```bash
curl "localhost:8000/route?start=40.6602,-73.9690&end=40.6829,-73.9754&optimize=shade&when=2026-07-04T13:00:00-04:00"
```

### `GET /traffic-eta`

Traffic-aware drive/bike ETA between two points (proxies Google Directions;
requires the server key). Walking shade routes never call Google for routing.

### `GET /health`

Liveness check.

## Data sources

| Dataset | Source | Size |
|---|---|---|
| Pedestrian network | OpenStreetMap via Overpass | 307K nodes / 969K edges |
| Building footprints + heights | [NYC Open Data — Building Footprints](https://data.cityofnewyork.us/) (ArcGIS service) | 1,075,308 buildings |
| Street trees | [2015 Street Tree Census](https://data.cityofnewyork.us/Environment/2015-Street-Tree-Census-Tree-Data/uvpi-gqnh) | 652,173 living trees |

All are fetched once by the pipeline and cached locally as binary pickles (fast startup);
none are committed to the repo.

## Extending to other cities

The engine is city-agnostic — it needs three inputs for any target area:

1. Change the bbox in `.env`.
2. A building-footprints-with-heights dataset (edit `build_data.py:build_buildings`).
3. Optionally, a tree inventory (edit `build_data.py:build_trees`; the engine works
   without trees, on building shadows alone).

## Known limitations

- **Shadow model is 2.5D**: footprint × roof height, flat terrain. No terrain shading,
  bridges/overpasses, awnings, or scaffolding (this is NYC — scaffolding would probably
  double the shade score).
- Tree canopy radius is estimated from trunk diameter (≈ 0.3m of radius per inch of DBH).
- The 2015 tree census is the latest complete citywide inventory; trees planted since
  are missing.
- First request in a fresh area pays a few seconds of shadow computation (then cached
  per 15-minute sun window).
- 3D view requires a vector Map ID and a WebGL-capable browser.
