"""Read-only domestic round trips. Validate the whole request before any provider call."""

from __future__ import annotations

import datetime as dt
import math
import re
from concurrent.futures import ThreadPoolExecutor

from . import access, provider_auth, quick
from .deeplinks import CITY_META
from .fare_rules import metro_pair
from .options import build_plans
from .storage import now_iso
from .trip_draft import build_itinerary, snapshot_id
from .transport_cost import ESTIMATE_SOURCE, validate_estimate

REQUIRED = ["origin", "destination", "start_date", "end_date"]
_MONEY = {"type": "number", "minimum": 0, "maximum": 1000000}
_CLOCK = {"type": "string", "pattern": r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$"}
_DAY = {"date": {"type": "string", "format": "date"},
        "estimate_source": ESTIMATE_SOURCE,
        "mode": {"type": "string", "enum": ["walking", "driving"],
                 "description": "Only with map_provider=open and public stops. Defaults to driving, price unknown."},
        "plan_b": {"type": "string", "maxLength": 80, "description": "Indoor alternative for this day."},
        "stops": {"type": "array", "minItems": 2, "maxItems": 7,
                  "items": {"type": "string", "maxLength": 80}},
        "commute_min": {"type": "integer", "minimum": 0, "maximum": 1440}, "cash": _MONEY}
FIELDS = {
    **{k: quick.QUICK_FIELDS[k] for k in REQUIRED + ["depth", "keep_dates", "adults", "rooms", "checkouts",
                                                     "map_provider", *access.ACCESS_FIELDS]},
    "strategy": {"type": "string", "enum": ["balanced", "price", "comfort"], "default": "balanced"},
    "stay": {"type": "string", "enum": ["pending", "private", "shared_ok", "arranged"], "default": "pending",
             "description": "Pending skips hotels. Search only after confirming preferences. Arranged requires stay_cost."},
    "stay_cost": {**_MONEY, "description": "Confirmed cost for the entire arranged stay. Use 0 only if explicitly free."},
    "hotel_keyword": {"type": "string", "maxLength": 60, "description": "Required text in the hotel name."},
    "max_nightly": {**_MONEY, "description": "Cap on average CNY per room per night."},
    "budget": {**_MONEY, "description": "Full trip budget in CNY for all adults unless budget_scope=per_person."},
    "budget_scope": {"type": "string", "enum": ["party", "per_person"], "default": "party",
                     "description": "Applies only to budget. stay_cost, other_budget and days[].cash are party totals."},
    "other_budget": {**_MONEY, "description": "Explicit total allowance for meals, tickets and other extras. Excludes transit."},
    "depart_after": {**_CLOCK, "description": "Earliest outbound departure, inclusive."},
    "arrive_by": {**_CLOCK, "description": "Latest outbound arrival on the first day."},
    "return_after": {**_CLOCK, "description": "Earliest return departure on the last day."},
    "return_by": {**_CLOCK, "description": "Latest return arrival on the last day."},
    "outbound_transfers": quick.QUICK_FIELDS["transfers"],
    "return_transfers": quick.QUICK_FIELDS["transfers"],
    "days": {"type": "array", "maxItems": 15,
             "description": ("Daily routes excluding station access. For sightseeing, use guides and maps to plan "
                             "days marked needs_stops. Give ordered public stops or minutes and party cash. "
                             "Mark external estimates with estimate_source. Never invent missing values."),
             "items": {"type": "object", "properties": _DAY, "required": ["date"], "additionalProperties": False}},
}


def _amount(value):
    if type(value) not in (int, float) or not 0 <= value <= 1_000_000 or round(value, 2) != value:
        raise ValueError("请用非负人民币金额，保留至多两位小数。")


def _text(value, limit):
    return isinstance(value, str) and value.strip() and value.isprintable() and len(value) <= limit


def _queries(req):
    if not isinstance(req, dict) or req.keys() - FIELDS.keys() or not set(REQUIRED) <= req.keys():
        raise ValueError("请提供出发地、目的地、出行日期和返程日期，目前支持境内成人往返。")
    for k in ("stay", "strategy", "budget_scope"):
        if k in req and req[k] not in FIELDS[k]["enum"]:
            raise ValueError("请检查住宿、预算单位或出行偏好。")
    if req.get("budget_scope") == "per_person" and "budget" not in req:
        raise ValueError("请提供每人的全程预算。")
    for k in ("stay_cost", "max_nightly", "budget", "other_budget"):
        if k in req:
            _amount(req[k])
    for k in ("depart_after", "arrive_by", "return_after", "return_by"):
        if k in req and (not isinstance(req[k], str) or not re.fullmatch(_CLOCK["pattern"], req[k])):
            raise ValueError("车次和航班时限请使用 HH:MM。")
    if any(req.get(a, "00:00") >= req.get(b, "23:59") for a, b in
           (("depart_after", "arrive_by"), ("return_after", "return_by"))):
        raise ValueError("请检查出发和抵达时限。")
    stay = req.get("stay", "pending")
    if (stay == "arranged") != ("stay_cost" in req):
        raise ValueError("住宿已定时请提供全程房费，确认免费可填 0。")
    if ({"hotel_keyword", "max_nightly", "rooms"} & req.keys() and stay not in ("private", "shared_ok")
            or "hotel_keyword" in req and not _text(req["hotel_keyword"], 60)):
        raise ValueError("请确认住宿偏好后，再筛选酒店名或每晚预算。")

    a, b, start, end = (req[k] for k in REQUIRED)
    common = {k: req[k] for k in ("depth", "keep_dates", "adults", "map_provider") if k in req}
    out = dict(common, origin=a, destination=b, start_date=start, end_date=end)
    back = dict(common, origin=b, destination=a, start_date=end)
    for key, reverse in (("origin_place", "destination_place"), ("destination_place", "origin_place"),
                         ("transfer_mode", "transfer_mode")):
        if key in req:
            out[key] = back[reverse] = req[key]
    for key, leg in (("outbound_transfers", out), ("return_transfers", back)):
        if key in req:
            leg["transfers"] = req[key]
    queries = {"outbound": out, "return": back}
    if stay in ("private", "shared_ok"):
        queries["hotel"] = dict(common, kind="hotel", destination=b, start_date=start, end_date=end)
        if "rooms" in req:
            queries["hotel"]["rooms"] = req["rooms"]
    if "checkouts" in req:
        items = req["checkouts"]
        if not isinstance(items, list) or not 1 <= len(items) <= FIELDS["checkouts"]["maxItems"]:
            raise ValueError("请提供 1 至 12 条已确认的结算价。")
        for item in items:
            if not isinstance(item, dict) or item.get("kind") not in ("hotel", "flight"):
                raise ValueError("仅支持机票与酒店的结算价。")
            leg = "hotel" if item["kind"] == "hotel" else ("outbound" if item.get("start_date") == start else "return")
            if leg not in queries:
                raise ValueError("请先确认住宿偏好，再比较酒店结算价。")
            queries[leg].setdefault("checkouts", []).append(item)
    for query in queries.values():
        quick.validate_query(query)
    for city in (a.removesuffix("市"), b.removesuffix("市")):
        if city in CITY_META and (not CITY_META[city][2] or city == "香港"):
            raise ValueError("当前只比较中国大陆城市之间的往返。")
    nights = (dt.date.fromisoformat(end) - dt.date.fromisoformat(start)).days
    if not 1 <= nights <= 14:
        raise ValueError("当前支持 2 至 15 天的境内往返。")

    days = req.get("days", [])
    if not isinstance(days, list) or len(days) > nights + 1:
        raise ValueError("每天最多一条市内动线。")
    seen, segments = set(), 0
    for day in days:
        if (not isinstance(day, dict) or day.keys() - _DAY.keys() or not isinstance(day.get("date"), str)
                or not start <= day["date"] <= end or day["date"] in seen
                or dt.date.fromisoformat(day["date"]).isoformat() != day["date"]):
            raise ValueError("市内动线须在行程范围内，日期不可重复。")
        seen.add(day["date"])
        validate_estimate(day)
        if "mode" in day and (req.get("map_provider") != "open" or "stops" not in day
                              or day["mode"] not in _DAY["mode"]["enum"]):
            raise ValueError("仅在开源地图模式下可为每日地标指定步行或驾车。")
        if "plan_b" in day and ("stops" not in day or not _text(day["plan_b"], 80)):
            raise ValueError("请将雨天备选与当天计划地点一起提供。")
        if "stops" in day:
            stops = day["stops"]
            if ({"cash", "commute_min"} & day.keys() or not isinstance(stops, list) or not 2 <= len(stops) <= 7
                    or not all(_text(s, 80) for s in stops)):
                raise ValueError("每天请提供有序公共地标，或已知的市内交通金额和耗时。")
            segments += len(stops) - 1
        if "cash" in day:
            _amount(day["cash"])
        if "commute_min" in day and (type(day["commute_min"]) is not int or not 0 <= day["commute_min"] <= 1440):
            raise ValueError("市内通勤分钟数超出范围。")
    if segments > 24:
        raise ValueError("一次至多核对 24 段市内路线。")
    return queries


def _local_days(req, sources):
    """Keep location lookups separate from inventory. A partial day is never a free day."""
    days = {d["date"]: dict(d) for d in req.get("days", [])}
    for day in days.values():
        if "estimate_source" in day:
            day["estimated"] = True
    city = req["destination"].removesuffix("市")
    tasks = [(city, a, b, req.get("transfer_mode", "auto"), date, "12:00", 0)
             for date, d in days.items() for a, b in zip(d.get("stops", []), d.get("stops", [])[1:])]
    if not tasks:
        return days
    if req.get("map_provider") == "open":
        adults = req.get("adults", 1)
        transit = req.get("transfer_mode") == "transit"
        indexed = []
        for t in tasks:
            day = days[t[4]]
            if transit and "mode" not in day:
                day.setdefault("legs", []).append(metro_pair(*t[:3], adults))
            elif {"photon", "osrm"} <= sources:
                indexed.append((t[4], (*t[:3], day.get("mode", "driving"))))
        routes = access.open_routes((task for _, task in indexed), adults)
        for date, task in indexed:
            days[date].setdefault("legs", []).append(routes[task])
    else:
        key = access.map_key(sources, sources is quick.SOURCES)
        if not key:
            return days
        places = list(dict.fromkeys((city, name) for task in tasks for name in task[1:3]))
        with ThreadPoolExecutor(max_workers=4) as pool:
            points = dict(zip(places, pool.map(lambda p: access._resolve(p, key), places)))
            for task, route in zip(tasks, pool.map(lambda t: access._route(t, points, key, req.get("adults", 1)), tasks)):
                days[task[4]].setdefault("legs", []).append(route)
    for day in days.values():
        if day.get("legs") and all(day["legs"]):
            day["estimated"] = True
            if all(leg["minutes"] is not None for leg in day["legs"]):
                day["commute_min"] = math.ceil(sum(leg["minutes"] for leg in day["legs"]))
            if all(leg["cash"] is not None for leg in day["legs"]):
                day["cash"] = round(sum(leg["cash"] for leg in day["legs"]), 2)
    return days


def decide_trip(request, *, sources=quick.SOURCES, local_auth=True):
    if not local_auth and isinstance(request, dict) and "checkouts" in request:
        raise ValueError("结算价仅用于本机比价。")
    queries = _queries(request)
    args = {k: request[k] for k in REQUIRED}
    weather = (quick._forecast(args["destination"], args["start_date"], args["end_date"])
               if "weather" in sources else {"status": "not_enabled"})
    result = {**args, "ok": True, "saved": False, "weather": weather, "currency": "CNY",
              "adults": request.get("adults", 1), "rooms": request.get("rooms", 1) if "hotel" in queries else None}
    if weather.get("advisory", {}).get("should_confirm_date") and not request.get("keep_dates"):
        return {**result, "status": "confirm_dates", "message": "有降水风险，先确认是否保留日期。"}
    with ThreadPoolExecutor(max_workers=3) as pool:
        jobs = {leg: pool.submit(quick.quick_search, q, sources=sources, trip_weather=weather, local_auth=local_auth)
                for leg, q in queries.items()}
        feeds = {k: job.result() for k, job in jobs.items()}
    days = _local_days(request, sources)
    result.update(sources={k: feed["sources"] for k, feed in feeds.items()},
                  offers_checked={k: len(feed["quotes"]) + len(feed.get("room_offers", [])) for k, feed in feeds.items()},
                  checked_at=now_iso())
    if local_auth:
        result.update(provider_auth.hints(*result["sources"].values()))
        candidates = feeds.get("hotel", {}).get("unverified", {}).get("tuniu")
        if candidates:
            result["hotel_starting_prices"] = {"tuniu": candidates}
    result["coverage"] = {k: sorted({q["mode"] for q in feeds[k]["quotes"]}) for k in ("outbound", "return")}
    result["warnings"] = ["报价是本次查询快照，未进行订单验价。"]
    if request.get("checkouts"):
        result["warnings"].append("user_checkout 为用户确认的全员结算价，未向平台复验，优惠条件和库存可能变化。")
    stops = [d for d in days.values() if d.get("stops")]
    if stops:
        complete = sum(d.get("commute_min") is not None for d in stops)
        provider = "osrm" if request.get("map_provider") == "open" else "amap"
        if provider == "osrm" and request.get("transfer_mode") == "transit":
            provider = "metro_reference" if not any(d.get("mode") for d in stops) else "osrm_and_metro_reference"
        result["sources"]["daily"] = {"provider": provider,
                                      "days_requested": len(stops), "days_routed": complete}
        if complete < len(stops):
            result["warnings"].append("部分市内路线缺少耗时，已知的参考票价单独保留。")
    if request.get("map_provider") == "open":
        result["warnings"].append("开源路网耗时不含实时拥堵和候车。地铁普通票和巡游出租车白天里程费仅作参考，班次、等候及附加费另核。")
    if result["adults"] > 1:
        result["warnings"].append("仅查询支持当前人数的渠道。车票按成人单价合计，余票不保证连座。")
    for name, label in (("outbound", "去程"), ("return", "返程")):
        seen = result["coverage"][name]
        if "train" not in seen:
            result["warnings"].append(label + "未查到可用火车票，不能据此判断飞机更划算。")
        if "flight" not in seen:
            result["warnings"].append(label + "未查到机票，不能据此判断火车更划算。")
        if feeds[name].get("rail_release_date"):
            result.setdefault("rail_release_dates", {})[name] = feeds[name]["rail_release_date"]
    result.update(build_plans(request, feeds, days))
    for plan in result["plans"]:
        plan["itinerary"] = build_itinerary(result, plan)
    if result["plans"]:
        result["warnings"].append("行程为建议，未预订。请核对景点开放、预约、门票与酒店位置。")
        result["decision_id"] = snapshot_id(result)
    return result
