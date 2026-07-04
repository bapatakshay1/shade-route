"""Driver for the tiled walk-graph fetch: runs each tile as a subprocess with
a hard timeout, retrying with alternating Overpass mirrors — both available
mirrors occasionally accept a query and then stall forever, and a hung
in-process request would block the whole build (it did, twice).
"""
import os
import subprocess
import sys
from pathlib import Path

from build_data import GRID, TILES_DIR

# NOTE: overpass.osm.ch is Swiss-coverage-only — it returns fake-empty
# results for NYC. Only worldwide mirrors belong here.
MIRRORS = [
    "https://overpass.private.coffee/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
]
TILE_TIMEOUT_S = 300
MAX_ATTEMPTS = 6

failed = []
for row in range(GRID):
    for col in range(GRID):
        out = TILES_DIR / f"tile_{row}_{col}.pickle"
        if out.exists():
            print(f"tile r{row}c{col}: already fetched, skipping", flush=True)
            continue
        ok = False
        for attempt in range(MAX_ATTEMPTS):
            mirror = MIRRORS[attempt % len(MIRRORS)]
            print(f"tile r{row}c{col}: attempt {attempt + 1} via {mirror}", flush=True)
            env = {**os.environ, "OVERPASS_URL": mirror}
            try:
                subprocess.run(
                    [sys.executable, "-u", "build_data.py", "tile", str(row), str(col)],
                    timeout=TILE_TIMEOUT_S,
                    env=env,
                    check=True,
                    cwd=Path(__file__).parent,
                )
                ok = True
                break
            except subprocess.TimeoutExpired:
                print(f"tile r{row}c{col}: timed out after {TILE_TIMEOUT_S}s, retrying", flush=True)
            except subprocess.CalledProcessError as exc:
                print(f"tile r{row}c{col}: failed ({exc}), retrying", flush=True)
        if not ok:
            failed.append((row, col))

if failed:
    print(f"FAILED tiles after {MAX_ATTEMPTS} attempts each: {failed}", flush=True)
    raise SystemExit(1)

print("All tiles fetched. Composing...", flush=True)
subprocess.run([sys.executable, "-u", "build_data.py", "compose"], check=True, cwd=Path(__file__).parent)
print("Graph build complete.", flush=True)
