"""Spatial route map builder & PNG screenshot renderer (pure Python 3 stdlib).

Features:
- Geocodes station/airport, hotel anchor, attractions & restaurants via:
  1) Inline lat/lng if already provided
  2) Amap REST API (when AMAP_API_KEY is configured, domestic China)
  3) OpenStreetMap Nominatim (zero-API-key fallback)
  with persistent local cache under ~/.config/waygo/.geocode_cache.json
- Converts WGS-84 <-> GCJ-02 so China Amap basemap tiles align accurately
- Computes pairwise Haversine distances & realistic door-to-door transit estimates
- Populates `assets/route-map-template.html` into a standalone interactive HTML map
- Captures a crisp 2x Retina PNG screenshot via headless Chrome/Edge/Chromium
  (with pure-Python stdlib PNG fallback when no headless browser is available)
"""

from __future__ import annotations

import http.client
import json
import math
import os
import shutil
import struct
import subprocess
import threading
import time
import urllib.parse
import urllib.request
import zlib
from pathlib import Path
from typing import Any

from .fare_rules import metro_pair, taxi_reference
from .storage import format_item_time, get_waygo_home, load_config, resolve_planning_style, trip_path

TEMPLATE_PATH = Path(__file__).resolve().parent.parent.parent / "assets" / "route-map-template.html"
_PROVIDER_ERRORS = (OSError, http.client.HTTPException, ValueError, KeyError, IndexError, TypeError, AttributeError)

# ---------------------------------------------------------------------------
# Coordinate math (WGS-84 <-> GCJ-02 for accurate China Amap tile alignment)
# ---------------------------------------------------------------------------

_PI = math.pi
_A = 6378245.0
_EE = 0.00669342162296594323


def _out_of_china(lat: float, lng: float) -> bool:
    return not (72.004 <= lng <= 137.8347 and 0.8293 <= lat <= 55.8271)


def _transform_lat(x: float, y: float) -> float:
    ret = -100.0 + 2.0 * x + 3.0 * y + 0.2 * y * y + 0.1 * x * y + 0.2 * math.sqrt(abs(x))
    ret += (20.0 * math.sin(6.0 * x * _PI) + 20.0 * math.sin(2.0 * x * _PI)) * 2.0 / 3.0
    ret += (20.0 * math.sin(y * _PI) + 40.0 * math.sin(y / 3.0 * _PI)) * 2.0 / 3.0
    ret += (160.0 * math.sin(y / 12.0 * _PI) + 320.0 * math.sin(y * _PI / 30.0)) * 2.0 / 3.0
    return ret


def _transform_lng(x: float, y: float) -> float:
    ret = 300.0 + x + 2.0 * y + 0.1 * x * x + 0.1 * x * y + 0.1 * math.sqrt(abs(x))
    ret += (20.0 * math.sin(6.0 * x * _PI) + 20.0 * math.sin(2.0 * x * _PI)) * 2.0 / 3.0
    ret += (20.0 * math.sin(x * _PI) + 40.0 * math.sin(x / 3.0 * _PI)) * 2.0 / 3.0
    ret += (150.0 * math.sin(x / 12.0 * _PI) + 300.0 * math.sin(x / 30.0 * _PI)) * 2.0 / 3.0
    return ret


def wgs84_to_gcj02(lat: float, lng: float) -> tuple[float, float]:
    """Convert WGS-84 (OSM/GPS) coordinates to GCJ-02 (Amap/Gaode China tiles)."""
    if _out_of_china(lat, lng):
        return lat, lng
    dlat = _transform_lat(lng - 105.0, lat - 35.0)
    dlng = _transform_lng(lng - 105.0, lat - 35.0)
    radlat = lat / 180.0 * _PI
    magic = math.sin(radlat)
    magic = 1.0 - _EE * magic * magic
    sqrtmagic = math.sqrt(magic)
    dlat = (dlat * 180.0) / ((_A * (1.0 - _EE)) / (magic * sqrtmagic) * _PI)
    dlng = (dlng * 180.0) / (_A / sqrtmagic * math.cos(radlat) * _PI)
    return lat + dlat, lng + dlng


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Great-circle distance in kilometers."""
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lng2 - lng1)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2.0 * r * math.asin(min(1.0, math.sqrt(h)))


def estimate_leg_display(dist_km: float) -> tuple[str, str]:
    """Return (full_label, short_label) estimating realistic city/intercity transit."""
    if dist_km < 0.05:
        return "同片区/原地", "同点"
    if dist_km <= 1.2:
        mins = max(3, int(round(dist_km * 1.25 / 4.2 * 60)))
        return f"步行约 {mins} 分钟 ({dist_km:.1f}km)", f"步行{mins}m"
    if dist_km <= 50.0:
        # Road detour factor ~1.3, avg city driving ~28 km/h
        mins = max(6, int(round(dist_km * 1.3 / 28.0 * 60)))
        return f"打车约 {mins} 分钟 ({dist_km:.1f}km)", f"约{mins}m · {dist_km:.1f}km"
    # Intercity leg
    hrs = dist_km * 1.15 / 220.0
    return f"跨城约 {dist_km:.0f}km（高铁约 {hrs:.1f}h）", f"{dist_km:.0f}km"


# ---------------------------------------------------------------------------
# Geocoding (Amap optional -> Nominatim zero-key + local cache)
# ---------------------------------------------------------------------------

def _cache_file() -> Path:
    return get_waygo_home() / ".geocode_cache.json"


def _load_geo_cache() -> dict[str, dict[str, Any]]:
    path = _cache_file()
    if not path.exists():
        return {}
    try:
        with path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
            return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _save_geo_cache(cache: dict[str, dict[str, Any]]) -> None:
    path = _cache_file()
    tmp = path.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        json.dump(cache, fh, ensure_ascii=False, indent=2)
    tmp.replace(path)


def _http_json(url: str, timeout: int = 10) -> Any:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "WayGo-Travel-Skill/1.0 (+https://github.com/xiao10ma/WayGo)"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _geocode_amap(query: str, city: str, api_key: str) -> dict[str, Any] | None:
    params = urllib.parse.urlencode({"key": api_key, "keywords": query, "city": city, "offset": 1})
    url = f"https://restapi.amap.com/v3/place/text?{params}"
    data = _http_json(url)
    pois = data.get("pois") or []
    if pois and pois[0].get("location"):
        lng_s, lat_s = pois[0]["location"].split(",")
        return {"lat": float(lat_s), "lng": float(lng_s), "coord_sys": "gcj02", "source": "amap"}
    return None


def photon_url(params: str) -> str:
    endpoint = os.getenv("WAYGO_PHOTON_URL") or "https://photon.komoot.io/api/"
    return f"{endpoint}?{params}"


def _geocode_photon(query: str, city: str = "") -> dict[str, Any] | None:
    """Zero-key geocoding via Komoot Photon (accessible from mainland China)."""
    q = f"{city} {query}".strip() if (city and city not in query) else query
    params = urllib.parse.urlencode({"q": q, "limit": 1})
    url = photon_url(params)
    data = _http_json(url, timeout=6)
    feats = data.get("features") or []
    if feats:
        coords = (feats[0].get("geometry") or {}).get("coordinates") or []
        if len(coords) >= 2:
            return {
                "lat": float(coords[1]),
                "lng": float(coords[0]),
                "coord_sys": "wgs84",
                "source": "photon",
            }
    return None


def _geocode_nominatim(query: str, city: str = "") -> dict[str, Any] | None:
    candidates = [f"{city} {query}".strip()] if (city and city not in query) else [query]
    if city and city not in query:
        candidates.append(query)
    for q in candidates:
        params = urllib.parse.urlencode({"q": q, "format": "json", "limit": 1, "accept-language": "zh-CN"})
        url = f"https://nominatim.openstreetmap.org/search?{params}"
        rows = _http_json(url, timeout=5)
        if rows:
            return {
                "lat": float(rows[0]["lat"]),
                "lng": float(rows[0]["lon"]),
                "coord_sys": "wgs84",
                "source": "nominatim",
            }
        time.sleep(0.35)
    return None


def geocode_place(
    place: str,
    city: str = "",
    scope: str = "domestic",
    amap_key: str = "",
    cache: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """Resolve a POI name to coordinates with local caching."""
    key = f"{scope}|{city}|{place}".strip()
    if cache is not None and key in cache:
        return cache[key]

    providers = [_geocode_photon, _geocode_nominatim]
    if amap_key and scope == "domestic":
        providers.insert(0, lambda name, area: _geocode_amap(name, area, amap_key))
    for provider in providers:
        try:
            found = provider(place, city)
            if found and -90 <= found["lat"] <= 90 and -180 <= found["lng"] <= 180:
                if cache is not None:
                    cache[key] = found
                return found
        except _PROVIDER_ERRORS:
            continue
    return None


# ---------------------------------------------------------------------------
# Real Road Routing Polylines (Amap v5 optional -> OSRM zero-key + cache)
# ---------------------------------------------------------------------------

def _route_cache_file() -> Path:
    return get_waygo_home() / ".route_cache.json"


def _load_route_cache() -> dict[str, dict[str, Any]]:
    path = _route_cache_file()
    if not path.exists():
        return {}
    try:
        with path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
            return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _save_route_cache(cache: dict[str, dict[str, Any]]) -> None:
    path = _route_cache_file()
    tmp = path.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        json.dump(cache, fh, ensure_ascii=False)
    tmp.replace(path)


_OSRM_LOCK = threading.Lock()
_NEXT_OSRM = 0.0


def _pace_demo_server():
    """Both public OSRM profiles share a one-request-per-second limit."""
    global _NEXT_OSRM
    with _OSRM_LOCK:
        time.sleep(max(0, _NEXT_OSRM - time.monotonic()))
        _NEXT_OSRM = time.monotonic() + 1.01


def _fetch_osrm_leg(
    lat1: float,
    lng1: float,
    lat2: float,
    lng2: float,
    mode: str,
    use_amap_tiles: bool,
) -> dict[str, Any] | None:
    """Only the host can configure an alternative routing service."""
    walking = mode == "walking"
    endpoint = os.getenv("WAYGO_OSRM_WALKING_URL" if walking else "WAYGO_OSRM_DRIVING_URL")
    if not endpoint:
        _pace_demo_server()
        endpoint = ("https://routing.openstreetmap.de/routed-foot/route/v1/foot" if walking else
                    "https://router.project-osrm.org/route/v1/driving")
    url = (f"{endpoint.rstrip('/')}/{lng1:.6f},{lat1:.6f};{lng2:.6f},{lat2:.6f}"
           "?overview=simplified&geometries=geojson")
    data = _http_json(url, timeout=5)
    routes = data.get("routes") or []
    if not routes:
        return None
    r0 = routes[0]
    if not all(math.isfinite(float(r0.get(k, 0))) and float(r0.get(k, 0)) > 0 for k in ("duration", "distance")):
        return None
    coords = (r0.get("geometry") or {}).get("coordinates") or []
    pts: list[list[float]] = []
    for lon, lat in coords:
        mlat, mlng = wgs84_to_gcj02(lat, lon) if use_amap_tiles else (lat, lon)
        pts.append([round(mlat, 6), round(mlng, 6)])
    return {
        "distance_km": round(float(r0.get("distance", 0.0)) / 1000.0, 2),
        "duration_min": max(1, int(round(float(r0.get("duration", 0.0)) / 60.0))),
        "mode": mode,
        "points": pts,
        "source": "osrm",
    }


def _fetch_amap_leg(
    mlat1: float,
    mlng1: float,
    mlat2: float,
    mlng2: float,
    mode: str,
    api_key: str,
) -> dict[str, Any] | None:
    """Fetch real street polyline from Amap Direction API v5 (when AMAP_API_KEY is set)."""
    endpoint = "walking" if mode == "walking" else "driving"
    params = urllib.parse.urlencode(
        {
            "key": api_key,
            "origin": f"{mlng1:.6f},{mlat1:.6f}",
            "destination": f"{mlng2:.6f},{mlat2:.6f}",
            "show_fields": "cost,polyline",
        }
    )
    url = f"https://restapi.amap.com/v5/direction/{endpoint}?{params}"
    data = _http_json(url, timeout=6)
    paths = ((data.get("route") or {}).get("paths") or [])
    if not paths:
        return None
    p0 = paths[0]
    pts: list[list[float]] = []
    for step in p0.get("steps") or []:
        poly = step.get("polyline") or ""
        for pair in poly.split(";"):
            if "," not in pair:
                continue
            x_s, y_s = pair.split(",", 1)
            pts.append([round(float(y_s), 6), round(float(x_s), 6)])
    # Downsample if overly dense for compact HTML
    if len(pts) > 90:
        step_n = max(1, len(pts) // 80)
        pts = pts[::step_n] + [pts[-1]]
    dur_s = float((p0.get("cost") or {}).get("duration") or p0.get("duration") or 0)
    return {
        "distance_km": round(float(p0.get("distance", 0.0)) / 1000.0, 2),
        "duration_min": max(1, int(round(dur_s / 60.0))) if dur_s else 0,
        "mode": mode,
        "points": pts,
        "source": "amap_v5",
    }


def _gps(point: dict[str, Any]) -> tuple[float, float]:
    """OSRM expects WGS-84, including when Amap supplied the original point."""
    lat, lng = point["lat"], point["lng"]
    if point.get("coord_sys") == "gcj02":
        for _ in range(3):
            x, y = wgs84_to_gcj02(lat, lng)
            lat += point["lat"] - x
            lng += point["lng"] - y
    return lat, lng


def fetch_route_leg(
    a: dict[str, Any],
    b: dict[str, Any],
    straight_km: float,
    use_amap_tiles: bool,
    amap_key: str = "",
    cache: dict[str, dict[str, Any]] | None = None,
    max_distance_km: float = 45.0,
) -> dict[str, Any] | None:
    """Fetch and cache a real street-following leg between two local stops."""
    if straight_km < 0.08 or straight_km > max_distance_km:
        return None
    mode = "walking" if straight_km <= 1.6 else "driving"
    start, end = _gps(a), _gps(b)
    ckey = f"{mode}|{use_amap_tiles}|{start[0]:.4f},{start[1]:.4f}->{end[0]:.4f},{end[1]:.4f}"
    if cache is not None and ckey in cache:
        return cache[ckey]

    leg: dict[str, Any] | None = None
    if amap_key and use_amap_tiles:
        try:
            leg = _fetch_amap_leg(a["map_lat"], a["map_lng"], b["map_lat"], b["map_lng"], mode, amap_key)
        except _PROVIDER_ERRORS:
            pass
    if not leg or not leg.get("duration_min"):
        try:
            leg = _fetch_osrm_leg(*start, *end, mode, use_amap_tiles)
        except _PROVIDER_ERRORS:
            return None

    if leg and cache is not None:
        cache[ckey] = leg
    return leg


def transfer_route(city: str, origin: str, destination: str, scope: str = "domestic") -> dict[str, Any]:
    """Look up an access leg without guessing taxi fares or using private profile locations."""
    if not all(isinstance(s, str) and s.strip() for s in (city, origin, destination)):
        raise ValueError("请提供城市及两个具体地点。")
    if scope not in ("domestic", "international"):
        raise ValueError("请指定境内或境外行程。")
    domestic = scope == "domestic"
    key = load_config().get("amap_api_key", "") if domestic else ""
    points = []
    for place in (origin, destination):
        geo = geocode_place(place, city, scope, key)
        if not geo:
            raise ValueError(f"无法定位「{place}」，请提供更具体的地名。")
        coords = geo["lat"], geo["lng"]
        if domestic and geo["coord_sys"] == "wgs84":
            coords = wgs84_to_gcj02(*coords)
        points.append({**geo, "map_lat": coords[0], "map_lng": coords[1]})
    a, b = points
    distance = haversine_km(*_gps(a), *_gps(b))
    leg = fetch_route_leg(a, b, distance, domestic, key, max_distance_km=150.0)
    if not leg or not leg.get("duration_min") or not leg.get("distance_km"):
        raise ValueError("无法核实接驳路线，请核对起终点或手动提供接驳时间。")
    refs = {}
    if domestic:
        metro = metro_pair(city, origin, destination)
        if metro:
            refs["metro_reference"] = metro
        if leg["mode"] == "driving":
            meter = taxi_reference(city, a, b, leg["distance_km"])
            if meter:
                refs["taxi_reference"] = meter
    return {
        **refs, "origin": origin, "destination": destination, "mode": leg["mode"], "source": leg["source"],
        "distance_km": leg["distance_km"], "minutes": leg["duration_min"],
        "cash": 0 if leg["mode"] == "walking" else None,
        "notes": "路线估时，不含候车、安检和实时拥堵。车费请按实际报价补充。",
    }


def _compass_dir_zh(from_lat: float, from_lng: float, to_lat: float, to_lng: float) -> tuple[str, str]:
    """Return (chinese_direction, corner_slot) from city core to suburban hub."""
    dlat = to_lat - from_lat
    dlng = to_lng - from_lng
    angle = (math.degrees(math.atan2(dlng, dlat)) + 360.0) % 360.0
    if 337.5 <= angle or angle < 22.5:
        return "正北", "top"
    if angle < 67.5:
        return "东北", "top-right"
    if angle < 112.5:
        return "正东", "right"
    if angle < 157.5:
        return "东南", "bottom-right"
    if angle < 202.5:
        return "正南", "bottom"
    if angle < 247.5:
        return "西南", "bottom-left"
    if angle < 292.5:
        return "正西", "left"
    return "西北", "top-left"


# ---------------------------------------------------------------------------
# Stop Extraction & Spatial Enrichment
# ---------------------------------------------------------------------------

def _shorten_name(name: str, max_len: int = 12) -> str:
    clean = name.split("（")[0].split("(")[0].split("：")[-1].strip()
    return clean if len(clean) <= max_len else clean[: max_len - 1] + "…"


def extract_stops_from_trip(trip: dict[str, Any]) -> list[dict[str, Any]]:
    """Convert a WayGo trip's itinerary into a flat sequential list of map stops."""
    stops: list[dict[str, Any]] = []
    itinerary = trip.get("itinerary") or []
    dest = trip.get("destination", "")

    for d_idx, day in enumerate(itinerary, start=1):
        date_str = day.get("date", "")
        theme = day.get("theme", "")
        day_label = f"Day {d_idx}｜{date_str}" + (f" · {theme}" if theme else "")
        for item in day.get("items") or []:
            # An unplanned day is a calendar entry, not a location to look up.
            if day.get("stops_source") == "free" and item.get("type") == "free" and not item.get("place"):
                continue
            stops.append(
                {
                    "day_index": d_idx,
                    "day_date": date_str,
                    "day_theme": theme,
                    "day_label": day_label,
                    "time": item.get("time", ""),
                    "hard_time": item.get("hard_time"),
                    "reservation": item.get("reservation"),
                    "type": item.get("type", "spot"),
                    "name": item.get("title") or item.get("name") or "",
                    "short_name": item.get("short_name") or _shorten_name(item.get("title") or item.get("name") or ""),
                    "place": item.get("place") or item.get("title") or item.get("name") or "",
                    "city": item.get("city") or dest,
                    "note": item.get("note", ""),
                    "lat": item.get("lat"),
                    "lng": item.get("lng"),
                    "coord_sys": item.get("coord_sys", "wgs84"),
                    "xhs_url": item.get("xhs_url") or item.get("xhs_note_url") or item.get("xiaohongshu_url") or "",
                    "xhs_title": item.get("xhs_title") or "",
                    "image_url": item.get("image_url") or "",
                    "photo_url": item.get("photo_url") or "",
                }
            )
    return stops


def _coordinates(point):
    """Only publish a coordinate pair when both components are usable."""
    if not isinstance(point, dict):
        return None
    try:
        if any(isinstance(point.get(k), bool) for k in ("lat", "lng")):
            return None
        lat, lng = float(point.get("lat")), float(point.get("lng"))
    except (TypeError, ValueError, OverflowError):
        return None
    if -90 <= lat <= 90 and -180 <= lng <= 180:
        return lat, lng
    return None


def enrich_stops(
    raw_stops: list[dict[str, Any]],
    destination: str = "",
    scope: str = "domestic",
    allow_network_geocode: bool = True,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Geocode stops, align coordinates to basemap tile CRS, and compute leg distances."""
    cfg = load_config()
    amap_key = cfg.get("amap_api_key", "")
    cache = _load_geo_cache()
    cache_dirty = False
    warnings: list[str] = []

    use_amap_tiles = scope == "domestic"
    enriched: list[dict[str, Any]] = []

    for idx, raw in enumerate(raw_stops, start=1):
        stop = dict(raw)
        stop["seq"] = idx
        stop["name"] = stop.get("name") or stop.get("title") or f"第{idx}站"
        stop["short_name"] = stop.get("short_name") or _shorten_name(stop["name"])
        stop["type"] = stop.get("type") or "spot"
        stop["day_index"] = int(stop.get("day_index") or 1)
        stop["day_label"] = stop.get("day_label") or f"Day {stop['day_index']}"

        coords = _coordinates(stop)
        # Downstream grouping, distance and rendering all use key presence.
        for field in ("lat", "lng", "map_lat", "map_lng"):
            stop.pop(field, None)
        coord_sys = stop.get("coord_sys", "wgs84")

        if coords is None and allow_network_geocode:
            place = stop.get("place") or stop["name"]
            city = stop.get("city") or destination
            geo = geocode_place(place, city=city, scope=scope, amap_key=amap_key, cache=cache)
            coords = _coordinates(geo)
            if coords:
                coord_sys = geo.get("coord_sys", "wgs84")
                cache_dirty = True

        if coords is None:
            warnings.append(f"第 {idx} 站「{stop['name']}」未定位，保留行程，跳过相关路段的距离和耗时。")
        else:
            lat_f, lng_f = coords
            stop["lat"] = lat_f
            stop["lng"] = lng_f
            stop["coord_sys"] = coord_sys
            if use_amap_tiles and coord_sys == "wgs84":
                mlat, mlng = wgs84_to_gcj02(lat_f, lng_f)
            else:
                mlat, mlng = lat_f, lng_f
            stop["map_lat"] = round(mlat, 6)
            stop["map_lng"] = round(mlng, 6)
        enriched.append(stop)

    if cache_dirty:
        _save_geo_cache(cache)

    # Identify destination cluster centroid & separate faraway origin hubs (>80km) AND suburban stations (>4.5km outside compact city core)
    coord_stops = [s for s in enriched if "lat" in s and "lng" in s]
    if len(coord_stops) >= 3:
        lats_sorted = sorted(s["lat"] for s in coord_stops)
        lngs_sorted = sorted(s["lng"] for s in coord_stops)
        med_lat = lats_sorted[len(lats_sorted) // 2]
        med_lng = lngs_sorted[len(lngs_sorted) // 2]
        for s in enriched:
            if "lat" in s and "lng" in s:
                dist_from_cluster = haversine_km(s["lat"], s["lng"], med_lat, med_lng)
                s["is_remote_origin"] = dist_from_cluster > 80.0

        # Compute core scenic/hotel cluster diameter to detect suburban stations/airports that would zoom out the city core
        core_stops = [
            s
            for s in enriched
            if "lat" in s
            and "lng" in s
            and not s.get("is_remote_origin")
            and s.get("type") not in ("station", "airport", "train", "flight")
        ]
        if len(core_stops) >= 2:
            c_lat = sum(s["lat"] for s in core_stops) / len(core_stops)
            c_lng = sum(s["lng"] for s in core_stops) / len(core_stops)
            core_radius = max(haversine_km(c_lat, c_lng, s["lat"], s["lng"]) for s in core_stops)
            for s in enriched:
                if (
                    "lat" in s
                    and "lng" in s
                    and not s.get("is_remote_origin")
                    and s.get("type") in ("station", "airport", "train", "flight")
                ):
                    hub_dist = haversine_km(c_lat, c_lng, s["lat"], s["lng"])
                    if hub_dist > max(4.5, core_radius * 2.2):
                        s["is_suburban_hub"] = True
                        dir_zh, slot = _compass_dir_zh(c_lat, c_lng, s["lat"], s["lng"])
                        s["hub_distance_km"] = round(hub_dist, 1)
                        s["hub_direction_zh"] = dir_zh
                        s["hub_edge_slot"] = slot

    # Compute consecutive leg distances, realistic transit estimates, and real street-following polylines
    route_cache = _load_route_cache()
    route_cache_dirty = False
    for i in range(len(enriched) - 1):
        a, b = enriched[i], enriched[i + 1]
        # Do not connect across different days with an inter-day leg arrow
        if a.get("day_index") != b.get("day_index"):
            continue
        if "lat" in a and "lng" in a and "lat" in b and "lng" in b:
            d_km = round(haversine_km(a["lat"], a["lng"], b["lat"], b["lng"]), 2)
            full_lbl, short_lbl = estimate_leg_display(d_km)
            a["dist_to_next_km"] = d_km
            a["leg_to_next"] = full_lbl
            a["leg_to_next_short"] = short_lbl

            # Fetch real street polyline for local core legs (skip remote intercity & suburban zoom-out legs)
            if (
                allow_network_geocode
                and not a.get("is_remote_origin")
                and not b.get("is_remote_origin")
                and not a.get("is_suburban_hub")
                and not b.get("is_suburban_hub")
                and 0.08 <= d_km <= 45.0
            ):
                leg = fetch_route_leg(a, b, d_km, use_amap_tiles, amap_key=amap_key, cache=route_cache)
                if leg and leg.get("points"):
                    route_cache_dirty = True
                    a["route_polyline"] = leg["points"]
                    r_km = leg["distance_km"]
                    r_min = leg["duration_min"]
                    if r_km > 0 and r_min > 0:
                        verb = "步行" if leg["mode"] == "walking" else "打车"
                        a["dist_to_next_km"] = r_km
                        a["leg_to_next"] = f"{verb}约 {r_min} 分钟 ({r_km:.1f}km)"
                        a["leg_to_next_short"] = f"{verb}{r_min}m · {r_km:.1f}km"

    if route_cache_dirty:
        _save_route_cache(route_cache)

    # Note if trip is still in draft (pre-hotel) stage
    has_hotel = any(s["type"] == "hotel" for s in enriched)
    if enriched and not has_hotel:
        warnings.append("当前为无酒店行程草案：确认每日景点片区后，可结合地图重心与用户沟通敲定酒店，再补充酒店锚点刷新含接驳的定稿动线图。")

    # Detect same-day geographic backtracking (detour / zigzag)
    backtracking = detect_backtracking(enriched)
    for bt in backtracking:
        warnings.append(bt["warning"])

    return enriched, warnings


def _leg_distance_sum(seq: list[dict[str, Any]]) -> float:
    total = 0.0
    for i in range(len(seq) - 1):
        total += haversine_km(seq[i]["lat"], seq[i]["lng"], seq[i + 1]["lat"], seq[i + 1]["lng"])
    return total


def detect_backtracking(enriched: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Detect avoidable same-day backtracking among local stops via 2-opt route comparison."""
    by_day: dict[int, list[dict[str, Any]]] = {}
    for s in enriched:
        if "lat" not in s or "lng" not in s or s.get("is_remote_origin"):
            continue
        by_day.setdefault(int(s.get("day_index") or 1), []).append(s)

    findings: list[dict[str, Any]] = []
    for day_idx, stops in sorted(by_day.items()):
        if len(stops) < 4:
            continue
        orig_dist = _leg_distance_sum(stops)
        if orig_dist < 2.0:
            continue

        # Keep first & last stop of the day fixed (typically station/hotel anchors); optimize middle stops
        best = list(stops)
        improved = True
        while improved:
            improved = False
            for i in range(1, len(best) - 2):
                for j in range(i + 1, len(best) - 1):
                    cand = best[:i] + list(reversed(best[i : j + 1])) + best[j + 1 :]
                    if _leg_distance_sum(cand) + 0.05 < _leg_distance_sum(best):
                        best = cand
                        improved = True

        opt_dist = _leg_distance_sum(best)
        saved_km = round(orig_dist - opt_dist, 2)
        if saved_km >= 1.0 and (saved_km / orig_dist) >= 0.18:
            suggested = [s["short_name"] for s in best]
            findings.append(
                {
                    "day_index": day_idx,
                    "original_km": round(orig_dist, 2),
                    "optimized_km": round(opt_dist, 2),
                    "saved_km": saved_km,
                    "suggested_order": suggested,
                    "warning": (
                        f"Day {day_idx} 存在折返/走回头路（当前局部跨度约 {orig_dist:.1f}km，"
                        f"调整中段顺序为「{' → '.join(suggested)}」可省约 {saved_km:.1f}km）。"
                    ),
                }
            )
    return findings


# ---------------------------------------------------------------------------
# HTML Rendering & PNG Screenshot Capture
# ---------------------------------------------------------------------------

def _find_headless_browser() -> str | None:
    candidates = [
        os.environ.get("WAYGO_CHROME_BIN", ""),
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
        "/Applications/Chromium.app/Contents/MacOS/Chromium",
        shutil.which("google-chrome") or "",
        shutil.which("chromium") or "",
        shutil.which("chromium-browser") or "",
        shutil.which("msedge") or "",
    ]
    for path in candidates:
        if path and Path(path).is_file() and os.access(path, os.X_OK):
            return path
    return None


def _render_fallback_png(stops: list[dict[str, Any]], out_path: Path, width: int = 960, height: int = 640) -> Path:
    """Pure-Python stdlib PNG fallback map (used only when no headless browser is installed)."""
    # RGB canvas filled with light slate background #f1f5f9
    buf = bytearray([241, 245, 249] * (width * height))

    def set_px(x: int, y: int, r: int, g: int, b: int) -> None:
        if 0 <= x < width and 0 <= y < height:
            o = (y * width + x) * 3
            buf[o] = r
            buf[o + 1] = g
            buf[o + 2] = b

    def draw_circle(cx: int, cy: int, rad: int, col: tuple[int, int, int]) -> None:
        r2 = rad * rad
        for dy in range(-rad, rad + 1):
            for dx in range(-rad, rad + 1):
                if dx * dx + dy * dy <= r2:
                    set_px(cx + dx, cy + dy, *col)

    def draw_line(x0: int, y0: int, x1: int, y1: int, col: tuple[int, int, int], thickness: int = 2) -> None:
        steps = max(abs(x1 - x0), abs(y1 - y0), 1)
        for i in range(steps + 1):
            x = int(round(x0 + (x1 - x0) * i / steps))
            y = int(round(y0 + (y1 - y0) * i / steps))
            for dy in range(-thickness, thickness + 1):
                for dx in range(-thickness, thickness + 1):
                    set_px(x + dx, y + dy, *col)

    # Subtle grid
    for gx in range(80, width, 80):
        for gy in range(0, height, 2):
            set_px(gx, gy, 215, 224, 234)
    for gy in range(80, height, 80):
        for gx in range(0, width, 2):
            set_px(gx, gy, 215, 224, 234)

    plotted = [s for s in stops if "map_lat" in s and "map_lng" in s and not s.get("is_remote_origin")]
    if len(plotted) < 2:
        plotted = [s for s in stops if "map_lat" in s and "map_lng" in s]

    palette = [(249, 115, 22), (13, 148, 136), (139, 92, 246), (225, 29, 72)]
    if plotted:
        min_lat = min(s["map_lat"] for s in plotted)
        max_lat = max(s["map_lat"] for s in plotted)
        min_lng = min(s["map_lng"] for s in plotted)
        max_lng = max(s["map_lng"] for s in plotted)
        span_lat = max(0.01, max_lat - min_lat)
        span_lng = max(0.01, max_lng - min_lng)
        pad = 90

        pts = []
        for s in plotted:
            px = int(pad + (s["map_lng"] - min_lng) / span_lng * (width - 2 * pad))
            py = int(height - pad - (s["map_lat"] - min_lat) / span_lat * (height - 2 * pad))
            pts.append((px, py, s))

        for i in range(len(pts) - 1):
            x0, y0, _ = pts[i]
            x1, y1, sb = pts[i + 1]
            c = palette[(sb.get("day_index", 1) - 1) % len(palette)]
            draw_line(x0, y0, x1, y1, c, thickness=2)

        for px, py, s in pts:
            if s.get("type") == "hotel":
                c = (217, 119, 6)
            elif s.get("type") in ("station", "airport", "train", "flight"):
                c = (79, 70, 229)
            else:
                c = palette[(s.get("day_index", 1) - 1) % len(palette)]
            draw_circle(px, py, 14, (255, 255, 255))
            draw_circle(px, py, 11, c)

    raw = bytearray()
    stride = width * 3
    for y in range(height):
        raw.append(0)
        raw.extend(buf[y * stride : (y + 1) * stride])

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(bytes(raw), 6)) + chunk(b"IEND", b"")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(png)
    return out_path


def capture_html_screenshot(html_path: Path, png_path: Path, width: int = 1280, height: int = 860) -> tuple[bool, str]:
    """Capture a crisp Retina PNG screenshot of the rendered HTML route map via headless Chrome/Edge."""
    browser = _find_headless_browser()
    if not browser:
        return False, "未检测到本机 Chrome/Edge/Chromium，已降级为轻量纯 Python 路线图。"

    png_path.parent.mkdir(parents=True, exist_ok=True)
    url = html_path.resolve().as_uri()
    cmd = [
        browser,
        "--headless=new",
        "--disable-gpu",
        "--hide-scrollbars",
        f"--window-size={width},{height}",
        "--force-device-scale-factor=2",
        "--virtual-time-budget=8000",
        f"--screenshot={png_path.resolve()}",
        url,
    ]
    try:
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=25)
        if res.returncode == 0 and png_path.exists() and png_path.stat().st_size > 1000:
            return True, f"chrome_headless ({Path(browser).name})"
        # Retry with legacy --headless flag for older Chromium builds
        cmd[1] = "--headless"
        res2 = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=25)
        if res2.returncode == 0 and png_path.exists() and png_path.stat().st_size > 1000:
            return True, f"chrome_headless_legacy ({Path(browser).name})"
        return False, f"浏览器截图失败 (code={res2.returncode})"
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"浏览器截图异常：{exc}"


def _render_single_canvas(
    title: str,
    stops: list[dict[str, Any]],
    *,
    origin: str,
    destination: str,
    start_date: str,
    end_date: str,
    scope: str,
    hotel_name: str,
    output_stem: str,
    out_dir: Path,
    render_png: bool,
    day_index: int | None = None,
    day_date: str = "",
    day_label: str = "",
) -> dict[str, Any]:
    """Render one standalone HTML + PNG route map canvas."""
    use_amap_tiles = scope == "domestic"
    map_data = {
        "title": title,
        "origin": origin,
        "destination": destination,
        "start_date": start_date,
        "end_date": end_date,
        "day_index": day_index,
        "day_date": day_date,
        "day_label": day_label,
        "scope": scope,
        "hotel_name": hotel_name,
        "tile_url": (
            "https://wprd0{s}.is.autonavi.com/appmaptile?lang=zh_cn&size=1&scl=2&style=7&ltype=11&x={x}&y={y}&z={z}"
            if use_amap_tiles
            else "https://tile.openstreetmap.org/{z}/{x}/{y}.png"
        ),
        "tile_subdomains": "1234" if use_amap_tiles else "abc",
        "stops": stops,
    }

    out_dir.mkdir(parents=True, exist_ok=True)
    html_path = out_dir / f"{output_stem}.html"
    png_path = out_dir / f"{output_stem}.png"

    template = TEMPLATE_PATH.read_text(encoding="utf-8")
    payload_json = json.dumps(map_data, ensure_ascii=False)
    html_content = template.replace("__WAYGO_MAP_DATA__", payload_json)
    html_path.write_text(html_content, encoding="utf-8")

    png_engine = "skipped"
    final_png_path = ""
    if render_png:
        ok, engine = capture_html_screenshot(html_path, png_path)
        if ok:
            png_engine = engine
            final_png_path = str(png_path)
        else:
            _render_fallback_png(stops, png_path)
            png_engine = f"stdlib_fallback ({engine})"
            final_png_path = str(png_path)

    located_count = sum(1 for s in stops if "lat" in s and "lng" in s)
    return {
        "day_index": day_index,
        "day_date": day_date,
        "day_label": day_label or (f"Day {day_index}" if day_index else title),
        "title": title,
        "stop_count": len(stops),
        "located_count": located_count,
        "html_path": str(html_path),
        "png_path": final_png_path,
        "png_engine": png_engine,
        "stops": [
            {
                "seq": s["seq"],
                "day_index": s["day_index"],
                "time": s.get("time", ""),
                "type": s["type"],
                "name": s["name"],
                "lat": s.get("lat"),
                "lng": s.get("lng"),
                "leg_to_next": s.get("leg_to_next", ""),
            }
            for s in stops
        ],
    }


def render_route_map(
    title: str,
    stops: list[dict[str, Any]],
    origin: str = "",
    destination: str = "",
    start_date: str = "",
    end_date: str = "",
    scope: str = "domestic",
    output_stem: str = "waygo-route-map",
    output_dir: Path | None = None,
    allow_network_geocode: bool = True,
    render_png: bool = True,
    split_by_day: bool = True,
    day_filter: int | None = None,
    planning_style: str | None = None,
) -> dict[str, Any]:
    """Build interactive HTML route map(s) + high-DPI PNG screenshot(s) from ordered stops.

    By default (`split_by_day=True`), generates one clean dedicated map image per day
    (Day 1 -> *-day1.png, Day 2 -> *-day2.png, ...) so multi-day routes never clutter
    a single canvas. Pass `day_filter=N` to render only Day N, or `split_by_day=False`
    to merge all days onto one overview map.
    """
    effective_style = resolve_planning_style(override=planning_style)
    enriched, warnings = enrich_stops(
        stops,
        destination=destination,
        scope=scope,
        allow_network_geocode=allow_network_geocode,
    )
    for s in enriched:
        s["time"] = format_item_time(s, effective_style)

    hotel_stop = next((s for s in enriched if s.get("type") == "hotel"), None)
    hotel_name = hotel_stop["name"] if hotel_stop else ""
    out_dir = output_dir or (get_waygo_home() / "trips")

    # Group stops by day_index while preserving order
    day_groups: dict[int, list[dict[str, Any]]] = {}
    for s in enriched:
        d_idx = int(s.get("day_index") or 1)
        day_groups.setdefault(d_idx, []).append(s)

    if day_filter is not None:
        if day_filter not in day_groups:
            raise ValueError(f"行程中未找到 Day {day_filter}，可选天数：{sorted(day_groups.keys())}")
        day_groups = {day_filter: day_groups[day_filter]}

    day_maps: list[dict[str, Any]] = []
    if split_by_day:
        for d_idx in sorted(day_groups.keys()):
            raw_day_stops = day_groups[d_idx]
            day_stops: list[dict[str, Any]] = []
            for local_seq, s in enumerate(raw_day_stops, start=1):
                item = dict(s)
                item["seq"] = local_seq
                if local_seq == len(raw_day_stops):
                    item.pop("dist_to_next_km", None)
                    item.pop("leg_to_next", None)
                    item.pop("leg_to_next_short", None)
                    item.pop("route_polyline", None)
                day_stops.append(item)

            first = day_stops[0]
            day_date = first.get("day_date", "")
            day_theme = first.get("day_theme", "")
            day_label = first.get("day_label") or f"Day {d_idx}"
            if day_theme:
                day_title = f"{destination or title} · {day_theme}"
            else:
                day_title = f"{title} · Day {d_idx}"

            day_maps.append(
                _render_single_canvas(
                    title=day_title,
                    stops=day_stops,
                    origin=origin,
                    destination=destination,
                    start_date=start_date,
                    end_date=end_date,
                    scope=scope,
                    hotel_name=hotel_name,
                    output_stem=f"{output_stem}-day{d_idx}",
                    out_dir=out_dir,
                    render_png=render_png,
                    day_index=d_idx,
                    day_date=day_date,
                    day_label=day_label,
                )
            )
    else:
        day_maps.append(
            _render_single_canvas(
                title=title,
                stops=enriched,
                origin=origin,
                destination=destination,
                start_date=start_date,
                end_date=end_date,
                scope=scope,
                hotel_name=hotel_name,
                output_stem=output_stem,
                out_dir=out_dir,
                render_png=render_png,
            )
        )

    located_count = sum(1 for s in enriched if "lat" in s and "lng" in s)
    primary = day_maps[0]
    return {
        "ok": True,
        "title": title,
        "planning_style": effective_style,
        "per_day": split_by_day,
        "day_count": len(day_maps),
        "stop_count": len(enriched),
        "located_count": located_count,
        "has_hotel_anchor": hotel_stop is not None,
        "days": day_maps,
        "html_paths": [d["html_path"] for d in day_maps],
        "png_paths": [d["png_path"] for d in day_maps if d.get("png_path")],
        "html_path": primary["html_path"],
        "png_path": primary["png_path"],
        "png_engine": primary["png_engine"],
        "warnings": warnings,
        "stops": [
            {
                "seq": s["seq"],
                "day_index": s["day_index"],
                "time": s.get("time", ""),
                "type": s["type"],
                "name": s["name"],
                "lat": s.get("lat"),
                "lng": s.get("lng"),
                "leg_to_next": s.get("leg_to_next", ""),
            }
            for s in enriched
        ],
    }


def render_trip_route_map(
    trip: dict[str, Any],
    override_stops: list[dict[str, Any]] | None = None,
    allow_network_geocode: bool = True,
    render_png: bool = True,
    split_by_day: bool = True,
    day_filter: int | None = None,
    planning_style: str | None = None,
) -> dict[str, Any]:
    """Render per-day (default) or combined route map HTML & PNG for a saved WayGo trip."""
    stops = override_stops if override_stops is not None else extract_stops_from_trip(trip)
    if not stops:
        raise ValueError("该行程尚无可用动线站点，请先导入行程（trip import-itinerary）或通过 --file 传入站点清单。")
    stem = f"{trip['trip_id']}-map"
    effective_style = resolve_planning_style(trip=trip, override=planning_style)
    return render_route_map(
        title=trip.get("title") or f"{trip.get('origin', '')}→{trip.get('destination', '')} 行程动线图",
        stops=stops,
        origin=trip.get("origin", ""),
        destination=trip.get("destination", ""),
        start_date=trip.get("start_date", ""),
        end_date=trip.get("end_date", ""),
        scope=trip.get("scope", "domestic"),
        output_stem=stem,
        output_dir=trip_path(trip["trip_id"]).parent,
        allow_network_geocode=allow_network_geocode,
        render_png=render_png,
        split_by_day=split_by_day,
        day_filter=day_filter,
        planning_style=effective_style,
    )
