from datetime import datetime, timezone

import requests
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware

import config
from routing import Router

app = FastAPI(title="ShadeRoute API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

router = Router()


def _parse_latlng(value: str, field: str):
    try:
        lat_str, lng_str = value.split(",")
        return float(lat_str), float(lng_str)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid {field}, expected 'lat,lng'")


@app.get("/route")
def get_route(
    start: str = Query(..., description="lat,lng"),
    end: str = Query(..., description="lat,lng"),
    mode: str = Query("walk"),
    optimize: str = Query("shade", description="shade | balanced | distance"),
    when: str | None = Query(None, description="ISO 8601 datetime, defaults to now"),
):
    start_lat, start_lng = _parse_latlng(start, "start")
    end_lat, end_lng = _parse_latlng(end, "end")

    if optimize not in ("shade", "balanced", "distance"):
        raise HTTPException(status_code=400, detail="Invalid 'optimize', expected shade | balanced | distance")

    if not config.in_bbox(start_lat, start_lng):
        raise HTTPException(status_code=400, detail="Start location is outside the supported coverage area (New York City)")
    if not config.in_bbox(end_lat, end_lng):
        raise HTTPException(status_code=400, detail="Destination is outside the supported coverage area (New York City)")

    if when:
        try:
            when_dt = datetime.fromisoformat(when)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid 'when', expected ISO 8601 datetime")
    else:
        when_dt = datetime.now(timezone.utc)
    if when_dt.tzinfo is None:
        when_dt = when_dt.replace(tzinfo=timezone.utc)

    try:
        result = router.route(start_lat, start_lng, end_lat, end_lng, when_dt, optimize=optimize)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=str(exc))

    result["mode"] = mode
    result["optimize"] = optimize
    return result


@app.get("/traffic-eta")
def get_traffic_eta(
    start: str = Query(..., description="lat,lng"),
    end: str = Query(..., description="lat,lng"),
    mode: str = Query("driving", description="driving or bicycling"),
):
    start_lat, start_lng = _parse_latlng(start, "start")
    end_lat, end_lng = _parse_latlng(end, "end")

    resp = requests.get(
        "https://maps.googleapis.com/maps/api/directions/json",
        params={
            "origin": f"{start_lat},{start_lng}",
            "destination": f"{end_lat},{end_lng}",
            "mode": mode,
            "departure_time": "now",
            "key": config.GOOGLE_MAPS_API_KEY,
        },
        timeout=15,
    )
    resp.raise_for_status()
    data = resp.json()
    if data.get("status") != "OK" or not data.get("routes"):
        raise HTTPException(status_code=502, detail=f"Google Directions error: {data.get('status')}")

    leg = data["routes"][0]["legs"][0]
    return {
        "distance_m": leg["distance"]["value"],
        "duration_s": leg["duration"]["value"],
        "duration_in_traffic_s": leg.get("duration_in_traffic", leg["duration"])["value"],
        "mode": mode,
    }


@app.get("/health")
def health():
    return {"status": "ok"}
