"""Amap (高德) POI verification & multi-modal commute route query (pure Python 3 stdlib).

Capabilities:
1. POI search & verification (address, coordinates, category, rating, avg cost, opening hours).
2. Multi-modal commute estimation (walking, public transit/metro, driving + taxi fare estimate).

Graceful degradation when AMAP_API_KEY is not configured:
- Basic POI geocoding falls back to zero-key Photon / Nominatim.
- Walking & driving distance/duration fall back to zero-key OSRM.
- Transit schedules, taxi fare estimates, and POI business hours/ratings clearly report
  `degraded: true` along with an optional Amap Web Service key setup guide.
"""

from __future__ import annotations

import json
import math
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from .fare_rules import metro_pair, taxi_reference
from .routemap import (
    _fetch_osrm_leg,
    _load_geo_cache,
    _save_geo_cache,
    geocode_place,
    haversine_km,
    photon_url,
)
from .storage import load_config

USER_AGENT = "WayGo-Skill/1.0"
_AMAP_LOCK = threading.Lock()
_NEXT_CALL = {}

MAP_PROVIDER = {"type": "string", "enum": ["auto", "open"], "default": "auto",
                "description": "Use open to skip Amap entirely. Only send public landmarks to Photon/OSRM."}
ATTRIBUTION = "© OpenStreetMap contributors (https://www.openstreetmap.org/copyright), Photon / OSRM"
AMAP_UPGRADE_HINT = (
    "开源地图可查地点及步行、驾车路线。公交、打车估价和营业时间需另行核实。"
    "可选高德 Web 服务 AMAP_API_KEY，使用前请核对授权与额度 https://lbs.amap.com/pages/base_service_price"
)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def _use_open(provider):
    if provider not in MAP_PROVIDER["enum"]:
        raise ValueError("地图来源请选择 auto 或 open。")
    return provider == "open"


def _http_json(url: str, timeout: int = 8) -> dict[str, Any]:
    # The outbound and return searches share personal per-API rate limits.
    endpoint = urllib.parse.urlsplit(url)
    if endpoint.hostname == "restapi.amap.com":
        with _AMAP_LOCK:
            delay = _NEXT_CALL.get(endpoint.path, 0) - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            _NEXT_CALL[endpoint.path] = time.monotonic() + 0.34
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.build_opener(_NoRedirect).open(req, timeout=timeout) as resp:
        raw = resp.read(2_000_001)
    if len(raw) > 2_000_000:
        raise ValueError("地图响应过大")
    return json.loads(raw)


def _get_amap_key(explicit_key: str = "") -> str:
    if explicit_key:
        return explicit_key.strip()
    return (load_config().get("amap_api_key") or "").strip()


def _parse_coord_pair(text: str) -> tuple[float, float] | None:
    """Parse explicit 'lng,lat' (Amap convention, e.g. '121.4737,31.2304') if provided."""
    m = re.fullmatch(r"\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*", text or "")
    if not m:
        return None
    first, second = float(m.group(1)), float(m.group(2))
    # Heuristic: in China/global lng is [-180,180], lat is [-90,90].
    # Amap format is lng,lat (first ~ 73..136, second ~ 3..54 for China).
    if abs(first) <= 90 and abs(second) > 90:
        return (second, first)  # (lng, lat)
    return (first, second)  # (lng, lat)


def _safe_float(val: Any) -> float | None:
    if val is None or val == "" or val == []:
        return None
    try:
        return round(float(val), 2)
    except (ValueError, TypeError):
        return None


def _fare(value: Any) -> float | None:
    """Zero, placeholders and ranges are not evidence of a free journey."""
    if not re.fullmatch(r"[0-9]{1,7}(?:\.[0-9]{1,2})?", str(value)):
        return None
    return float(value) or None


def _safe_str(val: Any) -> str:
    if val is None or val == []:
        return ""
    if isinstance(val, list):
        return "; ".join(str(x) for x in val if x)
    return str(val).strip()


# ---------------------------------------------------------------------------
# 1. POI Search & Verification
# ---------------------------------------------------------------------------

def _amap_poi_v5(keywords: str, city: str, types: str, limit: int, api_key: str,
                 *, around: dict | None = None) -> list[dict[str, Any]]:
    params: dict[str, Any] = {
        "key": api_key,
        "keywords": keywords,
        "page_size": max(1, min(int(limit), 20)),
        "show_fields": "business",
    }
    if city:
        params["region"] = city
        params["city_limit"] = "true"
    if types:
        params["types"] = types

    endpoint = "text"
    if around is not None:
        endpoint = "around"
        params.update(location=f"{around['lng']:.6f},{around['lat']:.6f}", radius=2000, sortrule="distance")
    url = f"https://restapi.amap.com/v5/place/{endpoint}?{urllib.parse.urlencode(params)}"
    data = _http_json(url)
    if str(data.get("status")) != "1":
        raise RuntimeError(data.get("info") or "Amap v5 place/text failed")

    results: list[dict[str, Any]] = []
    for p in data.get("pois") or []:
        loc = _safe_str(p.get("location"))
        lng, lat = (None, None)
        point = _parse_coord_pair(loc)
        if point and abs(point[0]) <= 180 and abs(point[1]) <= 90:
            lng, lat = point
        biz = p.get("business") or {}
        results.append(
            {
                "id": _safe_str(p.get("id")),
                "name": _safe_str(p.get("name")),
                "type": _safe_str(p.get("type")),
                "address": _safe_str(p.get("address")),
                "city": _safe_str(p.get("cityname") or city),
                "district": _safe_str(p.get("adname")),
                "business_area": _safe_str(biz.get("business_area")),
                "lat": lat,
                "lng": lng,
                "coord_sys": "gcj02",
                "rating": _safe_float(biz.get("rating")),
                "avg_cost_cny": _safe_float(biz.get("cost")),
                "open_time_today": _safe_str(biz.get("opentime_today")),
                "open_time_week": _safe_str(biz.get("opentime_week")),
                "tel": _safe_str(biz.get("tel")),
                "source": "amap_v5",
                "distance_m": _safe_float(p.get("distance")),
            }
        )
    return results


def _amap_poi_v3(keywords: str, city: str, types: str, limit: int, api_key: str) -> list[dict[str, Any]]:
    params: dict[str, Any] = {
        "key": api_key,
        "keywords": keywords,
        "offset": max(1, min(int(limit), 20)),
        "extensions": "all",
    }
    if city:
        params["city"] = city
        params["citylimit"] = "true"
    if types:
        params["types"] = types

    url = f"https://restapi.amap.com/v3/place/text?{urllib.parse.urlencode(params)}"
    data = _http_json(url)
    if str(data.get("status")) != "1":
        raise RuntimeError(data.get("info") or "Amap v3 place/text failed")

    results: list[dict[str, Any]] = []
    for p in data.get("pois") or []:
        loc = _safe_str(p.get("location"))
        lng, lat = (None, None)
        point = _parse_coord_pair(loc)
        if point and abs(point[0]) <= 180 and abs(point[1]) <= 90:
            lng, lat = point
        biz = p.get("biz_ext") or {}
        results.append(
            {
                "id": _safe_str(p.get("id")),
                "name": _safe_str(p.get("name")),
                "type": _safe_str(p.get("type")),
                "address": _safe_str(p.get("address")),
                "city": _safe_str(p.get("cityname") or city),
                "district": _safe_str(p.get("adname")),
                "business_area": _safe_str(p.get("business_area")),
                "lat": lat,
                "lng": lng,
                "coord_sys": "gcj02",
                "rating": _safe_float(biz.get("rating")),
                "avg_cost_cny": _safe_float(biz.get("cost")),
                "open_time_today": "",
                "open_time_week": "",
                "tel": _safe_str(p.get("tel")),
                "source": "amap_v3",
            }
        )
    return results


def _fallback_poi_osm(keywords: str, city: str, limit: int, *, photon_only: bool = False) -> list[dict[str, Any]]:
    q = f"{city} {keywords}".strip() if (city and city not in keywords) else keywords
    params = urllib.parse.urlencode({"q": q, "limit": max(1, min(int(limit), 10))})
    results: list[dict[str, Any]] = []
    try:
        data = _http_json(photon_url(params), timeout=6)
        for feat in data.get("features") or []:
            props = feat.get("properties") or {}
            coords = (feat.get("geometry") or {}).get("coordinates") or []
            if (len(coords) < 2 or not _safe_str(props.get("name"))
                    or not -180 <= float(coords[0]) <= 180 or not -90 <= float(coords[1]) <= 90):
                continue
            addr_parts = [props.get("state"), props.get("city"), props.get("district"), props.get("street"), props.get("housenumber")]
            results.append(
                {
                    "id": str(props.get("osm_id") or ""),
                    "name": _safe_str(props["name"]),
                    "type": _safe_str(props.get("osm_value") or props.get("osm_key") or "place"),
                    "address": " ".join(str(x) for x in addr_parts if x),
                    "city": _safe_str(props.get("city")),
                    "district": _safe_str(props.get("district")),
                    "business_area": "",
                    "lat": round(float(coords[1]), 6),
                    "lng": round(float(coords[0]), 6),
                    "coord_sys": "wgs84",
                    "rating": None,
                    "avg_cost_cny": None,
                    "open_time_today": "",
                    "open_time_week": "",
                    "tel": "",
                    "source": "fallback_photon",
                }
            )
    except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError):
        pass

    if not results and not photon_only:
        cache = _load_geo_cache()
        geo = geocode_place(keywords, city=city, scope="domestic", amap_key="", cache=cache)
        if geo:
            _save_geo_cache(cache)
            results.append(
                {
                    "id": "",
                    "name": keywords,
                    "type": "place",
                    "address": city,
                    "city": city,
                    "district": "",
                    "business_area": "",
                    "lat": round(float(geo["lat"]), 6),
                    "lng": round(float(geo["lng"]), 6),
                    "coord_sys": geo.get("coord_sys", "wgs84"),
                    "rating": None,
                    "avg_cost_cny": None,
                    "open_time_today": "",
                    "open_time_week": "",
                    "tel": "",
                    "source": f"fallback_{geo.get('source', 'osm')}",
                }
            )
    return results


def search_poi(
    keywords: str,
    city: str = "",
    types: str = "",
    limit: int = 5,
    amap_key: str = "",
    map_provider: str = "auto",
) -> dict[str, Any]:
    """Search and verify POIs (spots/restaurants/hotels/stations) via Amap or zero-key fallback."""
    kw = (keywords or "").strip()
    if not kw:
        raise ValueError("POI 搜索关键词 keywords 不能为空。")

    use_open = _use_open(map_provider)
    key = "" if use_open else _get_amap_key(amap_key)
    if key:
        err_msg = ""
        try:
            pois = _amap_poi_v5(kw, city, types, limit, key)
            return {
                "ok": True,
                "source": "amap_v5",
                "has_amap_key": True,
                "degraded": False,
                "query": kw,
                "city": city,
                "count": len(pois),
                "pois": pois,
            }
        except Exception as exc_v5:
            err_msg = type(exc_v5).__name__
            try:
                pois = _amap_poi_v3(kw, city, types, limit, key)
                return {
                    "ok": True,
                    "source": "amap_v3",
                    "has_amap_key": True,
                    "degraded": False,
                    "query": kw,
                    "city": city,
                    "count": len(pois),
                    "pois": pois,
                }
            except Exception as exc_v3:
                err_msg = f"v5={err_msg}, v3={type(exc_v3).__name__}"

        # Fall back cleanly if key failed (e.g. quota exceeded / invalid key)
        pois = _fallback_poi_osm(kw, city, limit)
        return {
            "ok": bool(pois),
            "source": "fallback_osm", "attribution": ATTRIBUTION,
            "has_amap_key": True,
            "degraded": True,
            "amap_error": err_msg,
            "query": kw,
            "city": city,
            "count": len(pois),
            "pois": pois,
            "upgrade_hint": f"高德接口调用失败（{err_msg}），已降级为零 Key 开源地理查询（不含评分与营业时间）。",
        }

    pois = _fallback_poi_osm(kw, city, limit, photon_only=use_open)
    return {
        "ok": bool(pois),
        "source": "fallback_osm", "attribution": ATTRIBUTION,
        "has_amap_key": False,
        "degraded": True,
        "query": kw,
        "city": city,
        "count": len(pois),
        "pois": pois,
        "upgrade_hint": AMAP_UPGRADE_HINT,
    }


# ---------------------------------------------------------------------------
# 2. Multi-modal Commute Route Estimation
# ---------------------------------------------------------------------------

def open_point(city: str, name: str):
    """Skip ambiguous names and cross-city matches. Never reuse Amap coordinates."""
    pair = _parse_coord_pair(name)
    if pair:
        if abs(pair[0]) <= 180 and abs(pair[1]) <= 90:
            return {"name": name, "lng": pair[0], "lat": pair[1], "source": "explicit_coord", "coord_sys": "wgs84"}
        return None
    candidates = _fallback_poi_osm(name, city, 5, photon_only=True)
    matches = [p for p in candidates if city.removesuffix("市") in p["city"]
               and p["name"].removesuffix("站") == name.removesuffix("站")
               and abs(p["lng"]) <= 180 and abs(p["lat"]) <= 90]
    if not matches:
        return None
    first = matches[0]
    if any(haversine_km(first["lat"], first["lng"], p["lat"], p["lng"]) > 1 for p in matches[1:]):
        return None
    return first


def _resolve_endpoint(label: str, city: str, amap_key: str, cache: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
    parsed = _parse_coord_pair(label)
    if parsed:
        lng, lat = parsed
        return {
            "name": label,
            "lat": lat,
            "lng": lng,
            "coord_sys": "gcj02" if amap_key else "wgs84",
            "source": "explicit_coord",
        }
    geo = geocode_place(label, city=city, scope="domestic", amap_key=amap_key, cache=cache)
    if not geo:
        return None
    return {
        "name": label,
        "lat": float(geo["lat"]),
        "lng": float(geo["lng"]),
        "coord_sys": geo.get("coord_sys", "wgs84"),
        "source": geo.get("source", "unknown"),
    }


def _amap_walking(orig: dict[str, Any], dest: dict[str, Any], api_key: str) -> dict[str, Any] | None:
    params = urllib.parse.urlencode(
        {
            "key": api_key,
            "origin": f"{orig['lng']:.6f},{orig['lat']:.6f}",
            "destination": f"{dest['lng']:.6f},{dest['lat']:.6f}",
            "show_fields": "cost",
        }
    )
    data = _http_json(f"https://restapi.amap.com/v5/direction/walking?{params}")
    paths = (data.get("route") or {}).get("paths") or []
    if not paths:
        return None
    p0 = paths[0]
    dur_s = float((p0.get("cost") or {}).get("duration") or p0.get("duration") or 0)
    return {
        "available": True,
        "source": "amap_v5",
        "distance_km": round(float(p0.get("distance", 0)) / 1000.0, 2),
        "duration_min": max(1, int(round(dur_s / 60.0))) if dur_s else 0,
        "cost_cny": 0.0,
    }


def _amap_driving(orig: dict[str, Any], dest: dict[str, Any], api_key: str) -> dict[str, Any] | None:
    params = urllib.parse.urlencode(
        {
            "key": api_key,
            "origin": f"{orig['lng']:.6f},{orig['lat']:.6f}",
            "destination": f"{dest['lng']:.6f},{dest['lat']:.6f}",
            "show_fields": "cost",
        }
    )
    data = _http_json(f"https://restapi.amap.com/v5/direction/driving?{params}")
    if str(data.get("status")) != "1":
        return None
    route = data.get("route") or {}
    paths = route.get("paths") or []
    if not paths:
        return None
    p0 = paths[0]
    cost_obj = p0.get("cost") or {}
    dur_s = float(cost_obj.get("duration") or p0.get("duration") or 0)
    taxi_cost = _fare(route.get("taxi_cost"))
    tolls = _safe_float(cost_obj.get("tolls"))
    return {
        "available": True,
        "source": "amap_v5",
        "distance_km": round(float(p0.get("distance", 0)) / 1000.0, 2),
        "duration_min": max(1, int(round(dur_s / 60.0))) if dur_s else 0,
        "taxi_cost_cny": taxi_cost,
        "tolls_cny": tolls,
    }


def _amap_transit(orig: dict[str, Any], dest: dict[str, Any], city: str, dest_city: str, api_key: str,
                  *, date: str = "", time: str = "") -> dict[str, Any] | None:
    params: dict[str, Any] = {
        "key": api_key,
        "origin": f"{orig['lng']:.6f},{orig['lat']:.6f}",
        "destination": f"{dest['lng']:.6f},{dest['lat']:.6f}",
        "city": city or dest_city or "北京",
        "strategy": "0",
        "extensions": "all",
    }
    if date and time:
        params.update(date=date, time=time)
    if dest_city:
        params["cityd"] = dest_city
    data = _http_json(f"https://restapi.amap.com/v3/direction/transit/integrated?{urllib.parse.urlencode(params)}")
    if str(data.get("status")) != "1":
        return None
    route = data.get("route") or {}
    transits = route.get("transits") or []
    if not transits:
        return None
    t0 = transits[0]
    dur_s = float(t0.get("duration") or 0)
    lines: list[str] = []
    for seg in t0.get("segments") or []:
        buslines = (seg.get("bus") or {}).get("buslines") or []
        if buslines:
            lines.append(_safe_str(buslines[0].get("name")))
        rail = seg.get("railway") or {}
        if rail.get("name"):
            lines.append(_safe_str(rail.get("name")))
    return {
        "available": True,
        "source": "amap_v3",
        "distance_km": round(float(t0.get("distance") or 0) / 1000.0, 2),
        "duration_min": max(1, int(round(dur_s / 60.0))) if dur_s else 0,
        "walking_distance_m": int(float(t0.get("walking_distance") or 0)),
        "cost_cny": _fare(t0.get("cost")),
        "taxi_cost_cny": _fare(route.get("taxi_cost")),
        "lines": [ln for ln in lines if ln],
    }


def estimate_route(
    origin: str,
    destination: str,
    city: str = "",
    dest_city: str = "",
    mode: str = "all",
    amap_key: str = "",
    map_provider: str = "auto",
) -> dict[str, Any]:
    """Estimate multi-modal commute time & cost (walking / transit / driving+taxi)."""
    mode_norm = (mode or "all").strip().lower()
    if mode_norm not in ("all", "walking", "transit", "driving"):
        raise ValueError(f"不支持的通勤模式：{mode}（可选 all / walking / transit / driving）")

    use_open = _use_open(map_provider)
    key = "" if use_open else _get_amap_key(amap_key)
    local = not dest_city or city.removesuffix("市") == dest_city.removesuffix("市")
    reference = metro_pair(city, origin, destination) if local and mode_norm in ("all", "transit") else None
    if reference and not key and mode_norm == "transit":
        return {"ok": True, "source": "metro_reference", "degraded": True, "has_amap_key": False,
                "metro_reference": reference, "modes": {"transit": {"available": False}},
                "recommendation": f"地铁普通票参考 ¥{reference['unit_cash']}/人，班次和耗时未核实。"}
    if use_open:
        orig_pt = open_point(city, origin)
        dest_pt = open_point(dest_city or city, destination)
    else:
        cache = _load_geo_cache()
        orig_pt = _resolve_endpoint(origin, city, key, cache)
        dest_pt = _resolve_endpoint(destination, dest_city or city, key, cache)
        _save_geo_cache(cache)

    if not orig_pt or not dest_pt:
        missing = []
        if not orig_pt:
            missing.append(f"起点({origin})")
        if not dest_pt:
            missing.append(f"终点({destination})")
        return {
            "ok": False,
            **({"metro_reference": reference} if reference else {}),
            "has_amap_key": bool(key),
            "message": f"未能解析坐标：{'、'.join(missing)}。请补充更具体的地名或城市名。",
            "upgrade_hint": "" if key else AMAP_UPGRADE_HINT,
        }

    if orig_pt["coord_sys"] != dest_pt["coord_sys"]:
        return {"ok": False, "message": "两端地图坐标系不一致，请使用同一来源重新查找。"}
    if orig_pt["coord_sys"] != "gcj02":
        key = ""
    elif not key:
        return {"ok": False, "message": "请使用开源模式重新查询 WGS84 坐标。"}
    straight_km = round(haversine_km(orig_pt["lat"], orig_pt["lng"], dest_pt["lat"], dest_pt["lng"]), 2)
    want_modes = ["walking", "transit", "driving"] if mode_norm == "all" else [mode_norm]
    modes_out: dict[str, Any] = {}
    degraded = not bool(key)
    errors: list[str] = []

    for m in want_modes:
        if m == "walking":
            if mode_norm == "all" and straight_km > 15.0:
                modes_out["walking"] = {
                    "available": False,
                    "reason": f"直线距离 {straight_km}km，不建议步行",
                }
                continue
            res = None
            if key:
                try:
                    res = _amap_walking(orig_pt, dest_pt, key)
                except Exception as exc:
                    errors.append(f"amap_walking: {type(exc).__name__}")
                    degraded = True
            if not res and not key:
                try:
                    osrm = _fetch_osrm_leg(orig_pt["lat"], orig_pt["lng"], dest_pt["lat"], dest_pt["lng"], "walking", False)
                    if osrm:
                        res = {
                            "available": True,
                            "source": "fallback_osrm",
                            "distance_km": osrm["distance_km"],
                            "duration_min": osrm["duration_min"],
                            "cost_cny": 0.0,
                        }
                except Exception as exc:
                    errors.append(f"osrm_walking: {type(exc).__name__}")
            modes_out["walking"] = res or {"available": False, "reason": "步行路径查询暂不可用"}

        elif m == "driving":
            res = None
            if key:
                try:
                    res = _amap_driving(orig_pt, dest_pt, key)
                except Exception as exc:
                    errors.append(f"amap_driving: {type(exc).__name__}")
                    degraded = True
            if not res and not key:
                try:
                    osrm = _fetch_osrm_leg(orig_pt["lat"], orig_pt["lng"], dest_pt["lat"], dest_pt["lng"], "driving", False)
                    if osrm:
                        res = {
                            "available": True,
                            "source": "fallback_osrm",
                            "distance_km": osrm["distance_km"],
                            "duration_min": osrm["duration_min"],
                            "taxi_cost_cny": None,
                            "requires_amap_key_for_taxi_cost": True,
                        }
                except Exception as exc:
                    errors.append(f"osrm_driving: {type(exc).__name__}")
            modes_out["driving"] = res or {"available": False, "reason": "驾车路径查询暂不可用"}

        elif m == "transit":
            if key:
                try:
                    res = _amap_transit(orig_pt, dest_pt, city, dest_city or city, key)
                    modes_out["transit"] = res or {"available": False, "reason": "未查询到公交地铁换乘方案"}
                    # Backfill driving taxi_cost if transit returned it and driving didn't
                    if res and res.get("taxi_cost_cny") and isinstance(modes_out.get("driving"), dict):
                        if modes_out["driving"].get("taxi_cost_cny") is None:
                            modes_out["driving"]["taxi_cost_cny"] = res["taxi_cost_cny"]
                except Exception as exc:
                    errors.append(f"amap_transit: {type(exc).__name__}")
                    degraded = True
                    modes_out["transit"] = {"available": False, "reason": f"高德公交查询失败：{type(exc).__name__}"}
            else:
                modes_out["transit"] = {
                    "available": False,
                    "requires_amap_key": True,
                    "reason": "开源路网未提供公交换乘或打车报价",
                }

    # Build concise recommendation & pricing transfer hint
    recommendation = ""
    w_info = modes_out.get("walking") or {}
    t_info = modes_out.get("transit") or {}
    d_info = modes_out.get("driving") or {}
    if w_info.get("available") and w_info.get("duration_min", 999) <= 20:
        recommendation = f"步行直达最佳：约 {w_info['duration_min']} 分钟（{w_info['distance_km']}km，¥0）。"
    elif t_info.get("available") and d_info.get("available"):
        t_cost = f"¥{t_info['cost_cny']:.2f}/人" if t_info.get("cost_cny") is not None else "票价待核"
        d_cost = f"打车约 ¥{d_info['taxi_cost_cny']:.2f}/车" if d_info.get("taxi_cost_cny") is not None else "车费待核"
        recommendation = (
            f"公共交通约 {t_info['duration_min']} 分钟（{t_cost}）；"
            f"驾车/{d_cost} 约 {d_info['duration_min']} 分钟（{d_info['distance_km']}km）。"
        )
    elif t_info.get("available"):
        fare = t_info.get("cost_cny")
        price = f"约 ¥{fare:.2f}/人" if fare is not None else "票价待核"
        recommendation = f"公共交通约 {t_info['duration_min']} 分钟，{price}。"
    elif d_info.get("available"):
        d_cost = f"，打车估价约 ¥{d_info['taxi_cost_cny']:.2f}/车" if d_info.get("taxi_cost_cny") is not None else ""
        recommendation = f"驾车约 {d_info['duration_min']} 分钟（{d_info['distance_km']}km{d_cost}）。"
    else:
        recommendation = f"两地直线距离约 {straight_km}km。"

    out: dict[str, Any] = {
        "ok": True,
        "has_amap_key": bool(key),
        "degraded": degraded,
        "source": "amap" if key else "fallback_osm",
        "origin": orig_pt,
        "destination": dest_pt,
        "straight_distance_km": straight_km,
        "modes": modes_out,
        "recommendation": recommendation,
    }
    if reference and t_info.get("cost_cny") is None:
        out["metro_reference"] = reference
    if local and d_info.get("source") == "fallback_osrm":
        ref = taxi_reference(city, orig_pt, dest_pt, d_info["distance_km"])
        if ref:
            d_info["taxi_reference"] = ref
            out["recommendation"] += f" 杭州市区普通巡游车白天里程部分约 ¥{ref['unit_cash']}/车，等候等附加费另计。"
    if errors:
        out["warnings"] = errors
    if degraded:
        out["upgrade_hint"] = AMAP_UPGRADE_HINT
        if not key:
            out["attribution"] = ATTRIBUTION
    return out
