"""Amap (高德) POI verification & multi-modal commute route query (pure Python 3 stdlib).

Capabilities:
1. POI search & verification (address, coordinates, category, rating, avg cost, opening hours).
2. Multi-modal commute estimation (walking, public transit/metro, driving + taxi fare estimate).

Graceful degradation when AMAP_API_KEY is not configured:
- Basic POI geocoding falls back to zero-key Photon / Nominatim.
- Walking & driving distance/duration fall back to zero-key OSRM.
- Transit schedules, taxi fare estimates, and POI business hours/ratings clearly report
  `degraded: true` along with a concise free Amap Web Service key setup guide.
"""

from __future__ import annotations

import json
import math
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from .routemap import (
    _fetch_osrm_leg,
    _load_geo_cache,
    _save_geo_cache,
    geocode_place,
    haversine_km,
)
from .storage import load_config

USER_AGENT = "WayGo-Skill/1.0"

AMAP_UPGRADE_HINT = (
    "当前未配置高德 Web 服务 Key（AMAP_API_KEY），已自动降级为零 Key 开源地理/路网服务。"
    "若宿主已安装高德 MCP 可优先复用；或在 https://lbs.amap.com/ 免费申请「Web服务」Key 后执行 "
    "`python3 scripts/waygo.py config set --amap-key \"<你的Key>\"`（或设置环境变量 AMAP_API_KEY），"
    "即可解锁 POI 评分/人均/营业时间、公交地铁方案与打车估价。"
)


def _http_json(url: str, timeout: int = 8) -> dict[str, Any]:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="ignore"))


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
        if "," in loc:
            lng_s, lat_s = loc.split(",", 1)
            lng, lat = _safe_float(lng_s), _safe_float(lat_s)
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
        if "," in loc:
            lng_s, lat_s = loc.split(",", 1)
            lng, lat = _safe_float(lng_s), _safe_float(lat_s)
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
        data = _http_json(f"https://photon.komoot.io/api/?{params}", timeout=6)
        for feat in data.get("features") or []:
            props = feat.get("properties") or {}
            coords = (feat.get("geometry") or {}).get("coordinates") or []
            if len(coords) < 2:
                continue
            addr_parts = [props.get("state"), props.get("city"), props.get("district"), props.get("street"), props.get("housenumber")]
            results.append(
                {
                    "id": str(props.get("osm_id") or ""),
                    "name": _safe_str(props.get("name") or keywords),
                    "type": _safe_str(props.get("osm_value") or props.get("osm_key") or "place"),
                    "address": " ".join(str(x) for x in addr_parts if x),
                    "city": _safe_str(props.get("city") or city),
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
    except (urllib.error.URLError, TimeoutError, ValueError, KeyError, OSError):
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
) -> dict[str, Any]:
    """Search and verify POIs (spots/restaurants/hotels/stations) via Amap or zero-key fallback."""
    kw = (keywords or "").strip()
    if not kw:
        raise ValueError("POI 搜索关键词 keywords 不能为空。")

    key = _get_amap_key(amap_key)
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
            err_msg = str(exc_v5)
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
                err_msg = f"v5={exc_v5}; v3={exc_v3}"

        # Fall back cleanly if key failed (e.g. quota exceeded / invalid key)
        pois = _fallback_poi_osm(kw, city, limit)
        return {
            "ok": bool(pois),
            "source": "fallback_osm",
            "has_amap_key": True,
            "degraded": True,
            "amap_error": err_msg,
            "query": kw,
            "city": city,
            "count": len(pois),
            "pois": pois,
            "upgrade_hint": f"高德接口调用失败（{err_msg}），已降级为零 Key 开源地理查询（不含评分与营业时间）。",
        }

    pois = _fallback_poi_osm(kw, city, limit)
    return {
        "ok": bool(pois),
        "source": "fallback_osm",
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
    route = data.get("route") or {}
    paths = route.get("paths") or []
    if not paths:
        return None
    p0 = paths[0]
    cost_obj = p0.get("cost") or {}
    dur_s = float(cost_obj.get("duration") or p0.get("duration") or 0)
    taxi_cost = _safe_float(route.get("taxi_cost"))
    tolls = _safe_float(cost_obj.get("tolls")) or 0.0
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
    }
    if date and time:
        params.update(date=date, time=time)
    if dest_city:
        params["cityd"] = dest_city
    data = _http_json(f"https://restapi.amap.com/v3/direction/transit/integrated?{urllib.parse.urlencode(params)}")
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
        "cost_cny": _safe_float(t0.get("cost")),
        "taxi_cost_cny": _safe_float(route.get("taxi_cost")),
        "lines": [ln for ln in lines if ln],
    }


def estimate_route(
    origin: str,
    destination: str,
    city: str = "",
    dest_city: str = "",
    mode: str = "all",
    amap_key: str = "",
) -> dict[str, Any]:
    """Estimate multi-modal commute time & cost (walking / transit / driving+taxi)."""
    mode_norm = (mode or "all").strip().lower()
    if mode_norm not in ("all", "walking", "transit", "driving"):
        raise ValueError(f"不支持的通勤模式：{mode}（可选 all / walking / transit / driving）")

    key = _get_amap_key(amap_key)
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
            "has_amap_key": bool(key),
            "message": f"未能解析坐标：{'、'.join(missing)}。请补充更具体的地名或城市名。",
            "upgrade_hint": "" if key else AMAP_UPGRADE_HINT,
        }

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
                    errors.append(f"amap_walking: {exc}")
                    degraded = True
            if not res:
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
                    errors.append(f"osrm_walking: {exc}")
            modes_out["walking"] = res or {"available": False, "reason": "步行路径查询暂不可用"}

        elif m == "driving":
            res = None
            if key:
                try:
                    res = _amap_driving(orig_pt, dest_pt, key)
                except Exception as exc:
                    errors.append(f"amap_driving: {exc}")
                    degraded = True
            if not res:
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
                    errors.append(f"osrm_driving: {exc}")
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
                    errors.append(f"amap_transit: {exc}")
                    degraded = True
                    modes_out["transit"] = {"available": False, "reason": f"高德公交查询失败：{exc}"}
            else:
                modes_out["transit"] = {
                    "available": False,
                    "requires_amap_key": True,
                    "reason": "公交地铁方案与打车估价需配置免费 AMAP_API_KEY 解锁",
                }

    # Build concise recommendation & pricing transfer hint
    recommendation = ""
    w_info = modes_out.get("walking") or {}
    t_info = modes_out.get("transit") or {}
    d_info = modes_out.get("driving") or {}
    if w_info.get("available") and w_info.get("duration_min", 999) <= 20:
        recommendation = f"步行直达最佳：约 {w_info['duration_min']} 分钟（{w_info['distance_km']}km，¥0）。"
    elif t_info.get("available") and d_info.get("available"):
        t_cost = f"¥{t_info['cost_cny']:.0f}" if t_info.get("cost_cny") is not None else "公交票价"
        d_cost = f"打车约 ¥{d_info['taxi_cost_cny']:.0f}" if d_info.get("taxi_cost_cny") is not None else "打车"
        recommendation = (
            f"公共交通约 {t_info['duration_min']} 分钟（{t_cost}）；"
            f"驾车/{d_cost} 约 {d_info['duration_min']} 分钟（{d_info['distance_km']}km）。"
        )
    elif d_info.get("available"):
        d_cost = f"，打车估价约 ¥{d_info['taxi_cost_cny']:.0f}" if d_info.get("taxi_cost_cny") is not None else ""
        recommendation = f"驾车约 {d_info['duration_min']} 分钟（{d_info['distance_km']}km{d_cost}）。"
    else:
        recommendation = f"两地直线距离约 {straight_km}km。"

    out: dict[str, Any] = {
        "ok": True,
        "has_amap_key": bool(key),
        "degraded": degraded,
        "source": "amap" if (key and not degraded) else "fallback_osm",
        "origin": orig_pt,
        "destination": dest_pt,
        "straight_distance_km": straight_km,
        "modes": modes_out,
        "recommendation": recommendation,
    }
    if errors:
        out["warnings"] = errors
    if degraded:
        out["upgrade_hint"] = AMAP_UPGRADE_HINT
    return out
