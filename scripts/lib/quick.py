"""One read-only Agent request for weather, verified fares and a transparent shortlist."""

from __future__ import annotations

import datetime as dt
import http.client
import re
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from .deeplinks import generate_links
from .domestic import PROVIDERS, domestic_search
from .pricing import compare_quotes, format_duration
from .rail import direct_rail_quotes
from .storage import now_iso
from .weather import fetch_weather
from .wego import wego_quotes

SOURCES = frozenset({"weather", "12306", "wego", *PROVIDERS})
QUICK_FIELDS = {
    "origin": {"type": "string", "description": "Chinese departure city, required except for hotels"},
    "destination": {"type": "string", "description": "Chinese destination city"},
    "start_date": {"type": "string", "format": "date"},
    "end_date": {"type": "string", "format": "date", "description": "Last travel day or hotel checkout"},
    "kind": {"type": "string", "enum": ["transport", "train", "flight", "hotel"], "default": "transport"},
    "preference": {"type": "string", "enum": ["balanced", "price", "time"], "default": "balanced"},
    "adults": {"type": "integer", "enum": [1, 2], "default": 1},
    "keep_dates": {"type": "boolean", "default": False,
                   "description": "Use true only after the traveler confirms keeping rainy dates"},
}
_REQUIRED = {"destination", "start_date"}
_PROVIDER_ERRORS = (OSError, ValueError, RuntimeError, TypeError, AttributeError, KeyError,
                    IndexError, OverflowError, http.client.HTTPException)


def _forecast(city: str, start: str, end: str) -> dict:
    if (dt.date.fromisoformat(start) - dt.date.today()).days > 15:
        return {"status": "outside_forecast"}
    try:
        data = fetch_weather(city, start, end)
        if data.get("ok") and data["days"]:
            return {"status": "available", "days": data["days"],
                    "advisory": data["date_change_advisory"], "packing": data["plan_b"]["packing_hints"]}
    except _PROVIDER_ERRORS:
        pass
    return {"status": "unavailable"}


def _recommend(rows: list[dict], preference: str) -> dict:
    """Choose within an explicit fare band. Never convert travel time into money."""
    if not rows:
        return {"message": "这次没有可核实的明确价格，暂不推荐最低价方案。"}
    cheapest = min(rows, key=lambda q: (q["base_fare"], q.get("main_leg_min") or float("inf")))
    if cheapest["mode"] == "hotel":
        return {"pick": cheapest["id"], "basis": "stay_total",
                "message": f"已查到的含税全程价中，{cheapest['label']} 最低，¥{cheapest['base_fare']:g}。请核对房型和取消条件。"}

    timed = sorted((q for q in rows if q.get("main_leg_min")), key=lambda q: (q["main_leg_min"], q["base_fare"]))
    fastest = timed[0] if timed else None
    pick = cheapest
    reason = "票面价最低"
    if preference == "time" and fastest:
        pick = fastest
        reason = "在途时间最短"
    elif preference == "balanced" and timed:
        pick = next((q for q in timed if q["base_fare"] <= cheapest["base_fare"] * 1.10), cheapest)
        reason = "在最低票面价上浮 10% 以内，在途时间最短"
    message = f"已查到的方案中，建议先看{pick['platform']} {pick['label']}，¥{pick['base_fare']:g}，{reason}。"
    if pick != cheapest and cheapest.get("main_leg_min"):
        saved = cheapest["main_leg_min"] - pick["main_leg_min"]
        extra = pick["base_fare"] - cheapest["base_fare"]
        message += f"比最低票面价多 ¥{extra:g}，在途少 {format_duration(saved)}。"
    message += "未计接驳和候车时间。"
    rail = min((q["base_fare"] for q in rows if q["mode"] == "train"), default=None)
    air = min((q["base_fare"] for q in rows if q["mode"] == "flight"), default=None)
    if rail and air and rail != air:
        lower, higher = ("飞机", "火车") if air < rail else ("火车", "飞机")
        message += (f"两边最低票面价相差 ¥{abs(rail - air):g}。若{lower}的额外费用比{higher}多出"
                    f"超过这个差额，{higher}就更省钱。")
    if any(q["mode"] == "flight" for q in rows):
        message += "机票税费、行李额与安检时间需另核。"
    return {"pick": pick["id"], "basis": preference, "lowest_fare": cheapest["id"],
            "fastest_leg": fastest["id"] if fastest else None, "message": message}


def _shortlist(rows: list[dict], recommendation: dict) -> list[dict]:
    """Rank before trimming, so an inexpensive sleeper cannot hide a much faster daytime option."""
    leaders = {recommendation.get(k) for k in ("pick", "lowest_fare", "fastest_leg")}
    by_source = {}
    for q in sorted(rows, key=lambda q: q["base_fare"]):
        bucket = by_source.setdefault(q["source"], [])
        if len(bucket) < 2 or q["id"] in leaders:
            bucket.append(q)
    for mode in ("flight", "train"):
        timed = [q for q in rows if q["mode"] == mode and q.get("main_leg_min")]
        if timed:
            fastest = min(timed, key=lambda q: (q["main_leg_min"], q["base_fare"]))
            if fastest not in by_source[fastest["source"]]:
                by_source[fastest["source"]].append(fastest)
    return [q for group in by_source.values() for q in group]


def _wego(product: str, params: dict) -> dict:
    try:
        data = wego_quotes(product, limit=5, **params)
        if data.get("ok"):
            if not data.get("complete"):
                return {"status": "partial", "quotes": []}
            return {"status": "quoted" if data["quotes"] else "no_matching_price", "quotes": data["quotes"]}
    except _PROVIDER_ERRORS:
        pass
    return {"status": "unavailable", "quotes": []}


def quick_search(request: dict[str, Any], *, sources: frozenset[str] = SOURCES) -> dict:
    """No trip record, profile, account setup, HTML or booking. Only the host chooses providers."""
    if not isinstance(request, dict) or request.keys() - QUICK_FIELDS.keys() or not _REQUIRED <= request.keys():
        raise ValueError("请提供目的地和出发日期，交通另需出发地。")
    kind = request.get("kind", "transport")
    preference = request.get("preference", "balanced")
    adults = request.get("adults", 1)
    keep_dates = request.get("keep_dates", False)
    if (kind not in QUICK_FIELDS["kind"]["enum"] or preference not in QUICK_FIELDS["preference"]["enum"]
            or type(keep_dates) is not bool):
        raise ValueError("请检查查询类别、价格或时间偏好以及日期确认选项。")
    if type(adults) is not int or adults not in (1, 2) or (kind != "hotel" and adults != 1):
        raise ValueError("交通按单人票价比较，酒店支持一间房 1 到 2 名成人。")
    dest = request["destination"]
    origin = request.get("origin", "") if kind != "hotel" else dest
    for city in (origin, dest):
        if not isinstance(city, str) or not re.fullmatch(r"[\u3400-\u9fff·]{2,24}", city):
            raise ValueError("请使用中文城市名，如上海、北京。")
    if kind != "hotel" and origin.removesuffix("市") == dest.removesuffix("市"):
        raise ValueError("出发地和目的地不能相同。")
    start = request["start_date"]
    end = request.get("end_date", start)
    for day in (start, end):
        if not isinstance(day, str) or dt.date.fromisoformat(day).isoformat() != day:
            raise ValueError("请提供 YYYY-MM-DD 格式的日期。")
    if dt.date.fromisoformat(start) < dt.date.today() or end < start or (kind == "hotel" and end == start):
        raise ValueError("请检查出行日期，酒店须提供晚于入住日的退房日。")

    weather = _forecast(dest, start, end) if "weather" in sources else {"status": "not_enabled"}
    result = {"ok": True, "kind": kind, "destination": dest, "start_date": start, "end_date": end,
              "weather": weather, "quotes": [], "sources": {}, "saved": False}
    if kind != "hotel":
        result["origin"] = origin
    if weather.get("advisory", {}).get("should_confirm_date") and not keep_dates:
        return {**result, "status": "confirm_dates", "message": "有降水风险，请先确认保留日期还是改期。"}

    # A trip's last day is not a request for a return ticket.
    links = generate_links(origin, dest, start, end if kind == "hotel" else "", adults=adults, lookup_stations=False)
    result["links"] = {k: url for k, url in links["hotels" if kind == "hotel" else "transport"].items()
                       if kind == "transport" or k.endswith("_" + kind)}
    rail = kind in ("train", "transport") and "12306" in sources
    product = "flight" if kind == "transport" else kind
    params = {"origin": "" if kind == "hotel" else origin, "destination": dest, "start_date": start,
              "end_date": end if kind == "hotel" else "", "adults": adults}
    providers = [p for p in PROVIDERS if p in sources]
    status = result["sources"]
    rows = result["quotes"]
    with ThreadPoolExecutor(max_workers=3) as pool:
        jobs = {}
        if rail:
            jobs["12306"] = pool.submit(direct_rail_quotes, origin, dest, start)
        if providers and not (kind == "train" and rail):
            jobs["domestic"] = pool.submit(domestic_search, product, providers=providers, limit=10, **params)
        if "wego" in sources and product == "hotel":
            jobs["wego"] = pool.submit(_wego, product, params)
        for name, job in jobs.items():
            try:
                data = job.result()
                if name == "12306":
                    status[name] = data["status"]
                    if data.get("release_date"):
                        result["rail_release_date"] = data["release_date"]
                elif name == "domestic":
                    for p, info in data["providers"].items():
                        status[p] = info["status"]
                        if info.get("candidates"):
                            result.setdefault("unverified", {})[p] = info["candidates"][:3]
                else:
                    status[name] = data["status"]
                rows.extend(data["quotes"])
            except _PROVIDER_ERRORS:
                status[name] = "unavailable"
    # Wego may need several rounds of polling. Only wait for it when domestic flights are missing.
    if product == "flight" and "wego" in sources and not any(q["mode"] == "flight" for q in rows):
        fallback = _wego("flight", params)
        rows.extend(fallback["quotes"])
        status["wego"] = fallback["status"]
    recommendation = _recommend(rows, preference)
    shortlist = _shortlist(rows, recommendation)
    result.update(status="results" if rows else "no_verified_prices", checked_at=now_iso(),
                  recommendation=recommendation, quotes=shortlist, offers_checked=len(rows),
                  warnings=compare_quotes(shortlist)["warnings"])
    return result
