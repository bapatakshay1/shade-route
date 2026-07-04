import { useCallback, useEffect, useRef, useState } from 'react'
import { Map, Marker, Polyline, useMap } from '@vis.gl/react-google-maps'
import { getPosition } from 'suncalc'
import { PlaceAutocomplete } from './PlaceAutocomplete'
import './App.css'

// Zooms/pans the map to fit the current route, padded for the floating panel.
function FitBoundsToRoute({ coordinates }) {
  const map = useMap()
  useEffect(() => {
    if (!map || !coordinates || coordinates.length < 2 || !window.google) return
    window.__map = map // test hook for automated verification
    const bounds = new window.google.maps.LatLngBounds()
    for (const [lng, lat] of coordinates) bounds.extend({ lat, lng })
    map.fitBounds(bounds, { top: 40, right: 40, bottom: 40, left: 380 })
  }, [map, coordinates])
  return null
}

// Renders the dissolved shadow + tree-canopy MultiPolygons through a single
// google.maps.Data layer — one canvas pass instead of thousands of React
// polygon components, which matters at city density.
function ShadeLayers({ shadowGeojson, treeGeojson, visible }) {
  const map = useMap()
  const layerRef = useRef(null)

  useEffect(() => {
    if (!map || !window.google) return
    const layer = new window.google.maps.Data()
    layer.setStyle((feature) =>
      feature.getProperty('kind') === 'shadow'
        ? { fillColor: '#1c2733', fillOpacity: 0.3, strokeWeight: 0, clickable: false }
        : { fillColor: '#34c759', fillOpacity: 0.22, strokeColor: '#2da44e', strokeOpacity: 0.35, strokeWeight: 1, clickable: false },
    )
    layerRef.current = layer
    return () => {
      layer.setMap(null)
      layerRef.current = null
    }
  }, [map])

  useEffect(() => {
    const layer = layerRef.current
    if (!layer) return
    layer.forEach((f) => layer.remove(f))
    if (treeGeojson) {
      layer.addGeoJson({ type: 'Feature', geometry: treeGeojson, properties: { kind: 'tree' } })
    }
    if (shadowGeojson) {
      layer.addGeoJson({ type: 'Feature', geometry: shadowGeojson, properties: { kind: 'shadow' } })
    }
  }, [shadowGeojson, treeGeojson])

  useEffect(() => {
    layerRef.current?.setMap(visible ? map : null)
  }, [visible, map, shadowGeojson, treeGeojson])

  return null
}

const API_BASE = import.meta.env.VITE_API_BASE
const MAP_ID = import.meta.env.VITE_GOOGLE_MAPS_MAP_ID || null
const CENTER = { lat: 40.73, lng: -73.94 } // NYC
const LIVE_TICK_MS = 60 * 1000
const DEVIATION_THRESHOLD_M = 40
// Shadow/canopy shapes only render once individual buildings are legible —
// zoomed out they collapse into unreadable speckle.
const SHADE_SHAPES_MIN_ZOOM = 16

const OPTIMIZE_MODES = [
  { key: 'shade', label: 'Shade' },
  { key: 'balanced', label: 'Balanced' },
  { key: 'distance', label: 'Distance' },
]

// Cool blue (fully shaded) to warm amber (fully exposed) — reads at a glance,
// same logic Apple/Google traffic layers use for a good/bad gradient.
function shadeColor(fraction) {
  const shaded = [58, 130, 214] // blue
  const exposed = [242, 153, 74] // amber
  const r = Math.round(exposed[0] + fraction * (shaded[0] - exposed[0]))
  const g = Math.round(exposed[1] + fraction * (shaded[1] - exposed[1]))
  const b = Math.round(exposed[2] + fraction * (shaded[2] - exposed[2]))
  return `rgb(${r},${g},${b})`
}

function haversineMeters(a, b) {
  const R = 6371000
  const toRad = (d) => (d * Math.PI) / 180
  const dLat = toRad(b.lat - a.lat)
  const dLng = toRad(b.lng - a.lng)
  const lat1 = toRad(a.lat)
  const lat2 = toRad(b.lat)
  const h = Math.sin(dLat / 2) ** 2 + Math.cos(lat1) * Math.cos(lat2) * Math.sin(dLng / 2) ** 2
  return 2 * R * Math.asin(Math.sqrt(h))
}

function distanceToPath(point, path) {
  let min = Infinity
  for (const [lng, lat] of path) {
    const d = haversineMeters(point, { lat, lng })
    if (d < min) min = d
  }
  return min
}

// datetime-local inputs need "YYYY-MM-DDTHH:mm" in local time, not UTC.
function toDatetimeLocalValue(date) {
  const pad = (n) => String(n).padStart(2, '0')
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}T${pad(date.getHours())}:${pad(date.getMinutes())}`
}

export default function App() {
  const [origin, setOrigin] = useState(null)
  const [destination, setDestination] = useState(null)
  const [route, setRoute] = useState(null)
  const [userPosition, setUserPosition] = useState(null)
  const [error, setError] = useState(null)
  const [loading, setLoading] = useState(false)
  const [liveMode, setLiveMode] = useState(true)
  const [selectedWhen, setSelectedWhen] = useState(() => new Date())
  const [is3D, setIs3D] = useState(false)
  const [optimize, setOptimize] = useState('shade')
  const [followingLiveLocation, setFollowingLiveLocation] = useState(false)
  const [showShadeShapes, setShowShadeShapes] = useState(true)
  const [zoom, setZoom] = useState(12)
  const watchIdRef = useRef(null)

  const fetchRoute = useCallback(async (start, end, when, opt) => {
    if (!start || !end) return
    setLoading(true)
    setError(null)
    try {
      const params = new URLSearchParams({
        start: `${start.lat},${start.lng}`,
        end: `${end.lat},${end.lng}`,
        mode: 'walk',
        optimize: opt,
        when: when.toISOString(),
      })
      const res = await fetch(`${API_BASE}/route?${params}`)
      if (!res.ok) {
        const body = await res.json().catch(() => ({}))
        throw new Error(body.detail || 'Route request failed')
      }
      const data = await res.json()
      setRoute(data)
    } catch (e) {
      setError(e.message)
    } finally {
      setLoading(false)
    }
  }, [])

  // Re-fetch whenever the endpoints, time, or optimization mode change
  // (manual edits update in real time; live-mode ticks do too, below).
  useEffect(() => {
    if (origin && destination) fetchRoute(origin, destination, selectedWhen, optimize)
  }, [origin, destination, selectedWhen, optimize, fetchRoute])

  // Live GPS tracking
  useEffect(() => {
    if (!navigator.geolocation) return
    const id = navigator.geolocation.watchPosition(
      (pos) => setUserPosition({ lat: pos.coords.latitude, lng: pos.coords.longitude }),
      (err) => setError(err.message),
      { enableHighAccuracy: true, maximumAge: 5000 },
    )
    watchIdRef.current = id
    return () => navigator.geolocation.clearWatch(id)
  }, [])

  // Re-route if the user deviates from the planned path — only while actually
  // navigating from their live position, not when they picked a fixed start address.
  useEffect(() => {
    if (!followingLiveLocation || !userPosition || !route || !destination) return
    const coords = route.geojson.geometry.coordinates
    if (distanceToPath(userPosition, coords) > DEVIATION_THRESHOLD_M) {
      fetchRoute(userPosition, destination, selectedWhen, optimize)
    }
  }, [followingLiveLocation, userPosition, route, destination, selectedWhen, optimize, fetchRoute])

  // In live mode, keep the clock (and therefore sun position + route shade) current.
  useEffect(() => {
    if (!liveMode) return
    const id = setInterval(() => setSelectedWhen(new Date()), LIVE_TICK_MS)
    return () => clearInterval(id)
  }, [liveMode])

  const useMyLocationAsOrigin = () => {
    if (userPosition) {
      setOrigin(userPosition)
      setFollowingLiveLocation(true)
    }
  }

  const handleTimeChange = (e) => {
    if (!e.target.value) return
    setLiveMode(false)
    setSelectedWhen(new Date(e.target.value))
  }

  const goLive = () => {
    setLiveMode(true)
    setSelectedWhen(new Date())
  }

  // This suncalc version already returns north-based clockwise degrees, not radians.
  const sun = getPosition(selectedWhen, CENTER.lat, CENTER.lng)
  // google.maps.SymbolPath.CIRCLE is the enum value 0 — falsy, so it must be
  // checked with `!= null`, not a truthy check, or the icon silently drops.
  const circlePathRaw = typeof window !== 'undefined' ? window.google?.maps?.SymbolPath?.CIRCLE : undefined
  const circlePath = circlePathRaw != null ? circlePathRaw : undefined
  const shapesVisible = showShadeShapes && zoom >= SHADE_SHAPES_MIN_ZOOM

  return (
    <div className="app">
      <Map
        className="map"
        defaultCenter={CENTER}
        defaultZoom={12}
        mapId={MAP_ID || 'shade-route-map'}
        gestureHandling="greedy"
        disableDefaultUI
        zoomControl
        tilt={is3D ? 45 : 0}
        heading={0}
        onCameraChanged={(ev) => setZoom(ev.detail.zoom)}
      >
        {route && <FitBoundsToRoute coordinates={route.geojson.geometry.coordinates} />}
        <ShadeLayers
          shadowGeojson={route?.shadow_geojson}
          treeGeojson={route?.tree_geojson}
          visible={Boolean(route) && shapesVisible}
        />
        {route &&
          route.segments.map((seg, i) => (
            <Polyline
              key={i}
              path={seg.coordinates.map(([lng, lat]) => ({ lat, lng }))}
              strokeColor={shadeColor(seg.shade_fraction)}
              strokeOpacity={0.95}
              strokeWeight={5}
            />
          ))}
        {origin && (
          <Marker
            position={origin}
            icon={circlePath != null ? { path: circlePath, scale: 7, fillColor: '#34c759', fillOpacity: 1, strokeColor: '#fff', strokeWeight: 2 } : undefined}
          />
        )}
        {destination && <Marker position={destination} />}
        {userPosition && (
          <Marker
            position={userPosition}
            title="You are here"
            icon={circlePath != null ? { path: circlePath, scale: 7, fillColor: '#0a84ff', fillOpacity: 1, strokeColor: '#fff', strokeWeight: 2 } : undefined}
          />
        )}
      </Map>

      <div className="panel">
        <div className="panel-heading">
          <h1>ShadeRoute</h1>
          <p>Walk in the shade — New York City</p>
        </div>

        <div className="search-group">
          <div className="search-row">
            <span className="dot dot-start" />
            <PlaceAutocomplete
              placeholder="Start"
              onPlaceSelect={(place) => {
                const loc = place?.geometry?.location
                if (loc) {
                  setOrigin({ lat: loc.lat(), lng: loc.lng() })
                  setFollowingLiveLocation(false)
                }
              }}
            />
          </div>
          <div className="search-row">
            <span className="dot dot-end" />
            <PlaceAutocomplete
              placeholder="Destination"
              onPlaceSelect={(place) => {
                const loc = place?.geometry?.location
                if (loc) setDestination({ lat: loc.lat(), lng: loc.lng() })
              }}
            />
          </div>
          <button className="text-link" onClick={useMyLocationAsOrigin} disabled={!userPosition}>
            Use current location
          </button>
        </div>

        <div className="segmented">
          {OPTIMIZE_MODES.map((m) => (
            <button
              key={m.key}
              className={`segmented-btn ${optimize === m.key ? 'active' : ''}`}
              onClick={() => setOptimize(m.key)}
            >
              {m.label}
            </button>
          ))}
        </div>

        <div className="control-row">
          <input
            type="datetime-local"
            className="time-input"
            value={toDatetimeLocalValue(selectedWhen)}
            onChange={handleTimeChange}
          />
          <button className="pill-btn" onClick={goLive} disabled={liveMode}>
            {liveMode ? '● Live' : 'Go live'}
          </button>
        </div>

        <div className="toggle-row">
          <button className="text-link" onClick={() => setIs3D((v) => !v)}>
            {is3D ? 'Switch to 2D' : 'Switch to 3D'}
          </button>
          <button className="text-link" onClick={() => setShowShadeShapes((v) => !v)}>
            {showShadeShapes ? 'Hide shade shapes' : 'Show shade shapes'}
          </button>
        </div>

        {route && shapesVisible && (
          <div className="legend">
            <span className="legend-item">
              <span className="legend-swatch" style={{ background: '#1c2733' }} /> building shadow
            </span>
            <span className="legend-item">
              <span className="legend-swatch" style={{ background: '#34c759' }} /> tree canopy
            </span>
          </div>
        )}
        {route && showShadeShapes && !shapesVisible && (
          <p className="hint">Zoom in to see shadows and tree canopy on the ground.</p>
        )}

        {loading && <p className="hint">Finding the shadiest route…</p>}
        {error && <p className="hint error">{error}</p>}

        {route && (
          <div className="route-summary">
            <div className="route-summary-main">
              <span className="shade-badge">{route.shade_percent}%</span>
              <div>
                <div className="route-summary-title">shaded</div>
                <div className="route-summary-sub">
                  {(route.distance_m / 1000).toFixed(2)} km · {Math.round(route.eta_minutes)} min walk
                </div>
              </div>
            </div>
            <div className="sun-info">
              {selectedWhen.toLocaleString([], { dateStyle: 'medium', timeStyle: 'short' })} · sun {sun.altitude.toFixed(0)}°
              {sun.altitude <= 0 && ' · below horizon'}
            </div>
          </div>
        )}
      </div>
    </div>
  )
}
