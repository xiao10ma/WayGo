"""Read-only, request-scoped station/airport access from Amap. Never forward places to fare providers."""

from __future__ import annotations

import datetime as dt
import http.client
import math
import os
import re
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor

from . import amap
from .fare_rules import METRO, _AIRPORTS, stop_key

ACCESS_FIELDS = {
    "origin_place": {"type": "string", "maxLength": 80, "description": "Departure landmark for Amap only"},
    "destination_place": {"type": "string", "maxLength": 80, "description": "Arrival landmark for Amap only"},
    "transfer_mode": {"type": "string", "enum": ["auto", "transit", "taxi"], "default": "auto"},
}
_ERRORS = (OSError, http.client.HTTPException, KeyError, IndexError, ValueError, TypeError, RuntimeError,
           AttributeError, OverflowError)


def validate_access(request: dict, kind: str) -> None:
    if request.get("transfer_mode", "auto") not in ACCESS_FIELDS["transfer_mode"]["enum"]:
        raise ValueError("请选择自动、公交地铁或打车接驳。")
    if request.keys() & ACCESS_FIELDS.keys() and (request.get("transfers") or kind == "hotel"):
        raise ValueError("自动接驳用于交通查价，不能与手填接驳同时使用。")
    for name in ("origin_place", "destination_place"):
        if name in request and (not isinstance(request[name], str) or not 1 <= len(request[name].strip()) <= 80
                                or not request[name].isprintable()):
            raise ValueError("请提供简短的起点或终点地标。")


def map_key(sources, local):
    if "amap" not in sources:
        return ""
    key = os.getenv("AMAP_API_KEY", "").strip()
    if key or not local:
        return key
    home = Path(os.getenv("WAYGO_HOME") or "~/.config/waygo").expanduser()
    if not (home / "config.json").is_file():
        return ""
    try:
        return amap._get_amap_key()
    except _ERRORS:
        return ""


def _resolve(pair, key):
    city, name = pair
    try:
        points = amap._amap_poi_v5(name, city, "", 3, key)
        for point in points:
            if (point["city"].removesuffix("市") == city and point["name"]
                    and all(v is not None and math.isfinite(v) for v in (point["lat"], point["lng"]))):
                return point
    except _ERRORS:
        pass
    return None


def _station(q, city, side):
    stop = q.get(side + "_stop", "")
    if not stop:
        return ""
    if q["mode"] == "train":
        return stop if stop.endswith("站") else stop + "站"
    code = stop_key(stop, city, True)
    name = _AIRPORTS.get(code, ("",))[0]
    term = q.get(side + "_terminal") or (re.search(r"T\d+$", stop) or [""])[0]
    return name + "机场" + (term + "航站楼" if term else "") if name else ""


def _route(task, points, key):
    city, a, b, mode, day, hour, buffer = task
    start, end = points[city, a], points[city, b]
    if not start or not end or start["id"] == end["id"]:
        return None
    for choice in (("transit", "taxi") if mode == "auto" else (mode,)):
        try:
            if choice == "transit":
                info = amap._amap_transit(start, end, city, "", key, date=day, time=hour)
                cash = (info or {}).get("cost_cny")
            else:
                info = amap._amap_driving(start, end, key)
                cash = (info or {}).get("taxi_cost_cny")
            if not cash or not math.isfinite(cash) or cash < 0 or info["duration_min"] <= 0:
                continue
            return {"mode": choice, "source": info["source"], "cash": cash, "estimated": True,
                    "minutes": info["duration_min"], "buffer_min": buffer, "from": start["name"], "to": end["name"],
                    "lines": info.get("lines", []), "route_time": day + " " + hour if choice == "transit" else None}
        except _ERRORS:
            continue
    return None


def access_routes(rows, request, key):
    """Bound network cost by grouping identical endpoints and travel windows across tickets."""
    mode = request.get("transfer_mode", "auto")
    if request.get("transfers") or not rows:
        return rows, "provided" if request.get("transfers") else "no_routes"
    if not key:
        return rows, "not_configured"
    tasks, locations, lookup = {}, {}, {}
    start = dt.date.fromisoformat(request["start_date"])
    # Keep a place for each mode before filling the remaining per-request budget.
    groups = [sorted((q for q in rows if q["mode"] == m), key=lambda q: q["base_fare"]) for m in ("train", "flight")]
    priority = [q for group in groups for q in group[:1]] + [q for group in groups for q in group[1:]]
    for q in priority:
        air = q["mode"] == "flight"
        for side, field, clock in (("from", "origin", "departure"), ("to", "destination", "arrival")):
            city = request[field].removesuffix("市")
            place = request.get(field + "_place") or METRO.get(city, (city + "市人民政府",))[0]
            station = _station(q, city, side)
            if not station or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", q.get(clock, "")):
                continue
            when = dt.datetime.combine(start, dt.time.fromisoformat(q[clock]))
            if side == "from":
                a, b, buffer = place, station, 100 if air else 35
                when -= dt.timedelta(minutes=buffer + 60)
            else:
                a, b, buffer = station, place, 0
                when += dt.timedelta(days=q.get("arrival_day_offset", 0), minutes=30 if air else 10)
            # Reuse daytime routes. Keep early and late departures in separate hour windows.
            hour = "12:00" if 8 <= when.hour < 20 else when.strftime("%H:00")
            task = (city, a, b, mode, when.date().isoformat(), hour, buffer)
            if task not in tasks and len(tasks) >= 16:
                continue
            tasks[task] = None
            locations[city, a] = locations[city, b] = None
            lookup[q["id"], side] = task
    with ThreadPoolExecutor(max_workers=4) as pool:
        points = dict(zip(locations, pool.map(lambda p: _resolve(p, key), locations)))
        results = dict(zip(tasks, pool.map(lambda t: _route(t, points, key), tasks)))
    enriched = []
    for q in rows:
        legs = {side: results.get(lookup.get((q["id"], side))) for side in ("from", "to")}
        enriched.append({**q, "access": {k: v for k, v in legs.items() if v}})
    found = sum(len(q["access"]) for q in enriched)
    return enriched, ("quoted" if found == len(rows) * 2 else "partial" if found else "unavailable")
