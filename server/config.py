import os
from pathlib import Path
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")

GOOGLE_MAPS_API_KEY = os.environ["GOOGLE_MAPS_API_KEY"]
SHADE_PENALTY = float(os.environ.get("SHADE_PENALTY", "3.0"))

BBOX = {
    "north": float(os.environ["DEFAULT_BBOX_NORTH"]),
    "south": float(os.environ["DEFAULT_BBOX_SOUTH"]),
    "east": float(os.environ["DEFAULT_BBOX_EAST"]),
    "west": float(os.environ["DEFAULT_BBOX_WEST"]),
}

def in_bbox(lat: float, lng: float) -> bool:
    return BBOX["south"] <= lat <= BBOX["north"] and BBOX["west"] <= lng <= BBOX["east"]


DATA_DIR = Path(__file__).resolve().parent / "data"
DATA_DIR.mkdir(exist_ok=True)

GRAPH_PATH = DATA_DIR / "walk_graph.graphml"
BUILDINGS_PATH = DATA_DIR / "buildings.geojson"
TREES_PATH = DATA_DIR / "trees.geojson"

# City-scale binary caches (see build_data.py docstring).
GRAPH_PICKLE_PATH = DATA_DIR / "walk_graph.pickle"
BUILDINGS_PICKLE_PATH = DATA_DIR / "buildings.pickle"
TREES_PICKLE_PATH = DATA_DIR / "trees.pickle"
