"""One read-only Agent request for weather, verified fares and a transparent shortlist."""

from __future__ import annotations

import datetime as dt
import http.client
import re
import subprocess
from threading import Lock
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from . import provider_auth, tuniu
from .access import ACCESS_FIELDS, access_routes, map_key, validate_access
from .amap import MAP_PROVIDER
from .checkout import CHECKOUTS, checkout_rows
from .deeplinks import generate_links
from .discovery import discover
from .domestic import PROVIDERS, domestic_search
from .fare_rules import stop_key
from .pricing import compare_quotes, format_duration
from .rail import direct_rail_quotes
from .storage import now_iso
from .suppliers import SUPPLIERS, supplier_search
from .tourmind import tourmind_quotes
from .transport_cost import COST_FIELDS, cost_quotes, validate_costs, valid_transport_price
from .weather import fetch_weather
from .wego import wego_quotes

SOURCES = frozenset({"weather", "12306", "wego", "tourmind", "amap", "photon", "osrm", "tavily",
                     *PROVIDERS, *SUPPLIERS})
QUICK_FIELDS = {
    **COST_FIELDS, **ACCESS_FIELDS,
    "checkouts": CHECKOUTS,
    "map_provider": MAP_PROVIDER,
    "guide_topic": {"type": "string", "maxLength": 60,
                    "description": "Optional public destination POI or attraction, for Amap and indexed Xiaohongshu notes"},
    "depth": {"type": "string", "enum": ["full", "fast"], "default": "full",
              "description": "Full includes additional flight and hotel channels. Fast skips them and uses Wego as flight fallback."},
    "origin": {"type": "string", "description": "Chinese departure city, required except for hotels"},
    "destination": {"type": "string", "description": "Chinese destination city"},
    "start_date": {"type": "string", "format": "date"},
    "end_date": {"type": "string", "format": "date", "description": "Last travel day or hotel checkout"},
    "kind": {"type": "string", "enum": ["transport", "train", "flight", "hotel", "explore"], "default": "transport"},
    "preference": {"type": "string", "enum": ["balanced", "price", "time"], "default": "balanced"},
    "adults": {"type": "integer", "minimum": 1, "maximum": 9, "default": 1,
               "description": "Total adults traveling together. Do not count children as adults."},
    "rooms": {"type": "integer", "minimum": 1, "maximum": 9,
              "description": "Hotel searches only. Confirm rooms with equal occupancy. Defaults to one for 1–2 adults."},
    "keep_dates": {"type": "boolean", "default": False,
                   "description": "Use true only after the traveler confirms keeping rainy dates"},
}
_REQUIRED = {"destination", "start_date"}
_PROVIDER_ERRORS = (OSError, ValueError, RuntimeError, TypeError, AttributeError, KeyError,
                    IndexError, OverflowError, http.client.HTTPException, subprocess.SubprocessError)
_RAIL_SLOT = Lock()


def _rail_search(origin, destination, start, adults):
    # Round trips can fan out to two dates. Keep 12306 reads serial.
    with _RAIL_SLOT:
        result = direct_rail_quotes(origin, destination, start)
    if adults == 1 or not result["quotes"]:
        return result
    rows = []
    for q in result["quotes"]:
        left = str(q.get("availability", ""))
        if left not in ("有", "充足") and not (re.fullmatch("[0-9]{1,5}", left) and int(left) >= adults):
            continue
        unit = q["base_fare"]
        rows.append({**q, "adults": adults, "price_scope": "party", "unit_fare": unit,
                     "base_fare": round(unit * adults, 2), "label": q["label"].replace("单人", f"{adults}人")})
    return {**result, "quotes": rows, "status": "quoted" if rows else "insufficient_seats"}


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


def _rank(rows: list[dict], preference: str, price, duration):
    cheapest = min(rows, key=lambda q: (price(q), duration(q)))
    if preference != "balanced":
        return cheapest, cheapest
    limit = round(price(cheapest) * 1.10, 2)
    allowed = [q for q in rows if price(q) <= limit]
    return min(allowed, key=lambda q: (duration(q), price(q))), cheapest


_COST_LABELS = {"ticket_fees": "机票税费", "origin_transfer": "出发接驳", "dest_transfer": "到达接驳"}


def _recommend(rows: list[dict], preference: str) -> dict:
    """Rank like-for-like cash amounts. Never convert travel time into money."""
    if not rows:
        return {"message": "这次没有可核实的明确价格，暂不推荐最低价方案。"}
    fare = min(rows, key=lambda q: (q["base_fare"], q.get("main_leg_min") or float("inf")))
    if fare["mode"] == "hotel":
        origin = "（用户确认的结算价）" if fare.get("price_origin") == "user_checkout" else ""
        return {"pick": fare["id"], "basis": "stay_total",
                "message": f"含税全程价中，{fare['platform']}{origin} {fare['label']} 最低，¥{fare['base_fare']:g}。请核对房型和取消条件。"}

    confirmed_bases = {"included", "provider", "provided", "checkout"}
    eligible = [q for q in rows if q["mode"] == "train" or q["cost"].get("fee_basis") in confirmed_bases]
    if not eligible:
        display = {}
        for q in sorted(rows, key=lambda q: q["base_fare"]):
            if q["source"] in ("fliggy/flight", "ctrip/flight") and q.get("url"):
                display.setdefault(q["platform"], q["id"])
        return {"basis": "display_only", "price_basis": "fare_only", "lowest_fare": fare["id"],
                "lowest_total": None, "domestic_lowest_display": display,
                "message": "目前只有机票标价，未确认是否含税，暂不推荐最低总价。"}
    priced = [q for q in eligible if q["cost"]["total"] is not None]
    modes = {q["mode"] for q in eligible}
    comparable = {q["mode"] for q in priced} == modes
    pool = priced if comparable else eligible
    fields = [k for k in _COST_LABELS if all(q["cost"][k] is not None for q in pool)
              and (k != "ticket_fees" or "flight" in modes)]
    basis = "total" if comparable else ("subtotal" if fields else "fare_only")
    door = all(q["cost"]["door_to_door_min"] for q in (rows if preference == "time" else pool))

    def price(q):
        if q["cost"].get("fee_basis") == "unknown":
            return None
        if comparable:
            return q["cost"]["total"]
        # The fastest option can be outside the price pool and lack one of its fees.
        if any(q["cost"][k] is None for k in fields):
            return None
        return round(q["base_fare"] + sum(q["cost"][k] for k in fields), 2)

    def duration(q):
        return (q["cost"]["door_to_door_min"] if door else q.get("main_leg_min")) or float("inf")

    fastest = min((q for q in rows if q.get("main_leg_min")), key=lambda q: q["main_leg_min"], default=None)
    pick, cheapest = _rank(pool, preference, price, duration)
    if preference == "time":
        pick = min(rows, key=lambda q: (duration(q), q["base_fare"]))
    by_mode = {mode: min((q for q in pool if q["mode"] == mode), key=price) for mode in sorted(modes)}
    rec = {"pick": pick["id"], "basis": preference, "lowest_fare": fare["id"],
           "fastest_leg": fastest["id"] if fastest else None, "price_basis": basis,
           "time_basis": "door_to_door" if door else "main_leg", "components": fields,
           "lowest_total": cheapest["id"] if comparable else None,
           "lowest_by_mode": {mode: q["id"] for mode, q in by_mode.items()},
           "amount_by_mode": {mode: price(q) for mode, q in by_mode.items()}}
    confirmed = [q for q in rows if q["cost"].get("fee_basis") in confirmed_bases]
    if confirmed:
        verified = min(confirmed, key=lambda q: q["base_fare"] + q["cost"]["ticket_fees"])
        rec["lowest_verified_flight"] = verified["id"]
        rec["verified_flight_price"] = round(verified["base_fare"] + verified["cost"]["ticket_fees"], 2)
    if len(eligible) < len(rows):
        rec["requires_verified_fees"] = True
    time_label = "门到门" if door else "在途"
    price_label = {"total": "总价", "subtotal": "小计", "fare_only": "票面价"}[basis]
    reason = {"time": f"{time_label}时间最短", "price": f"{price_label}最低",
              "balanced": f"在最低{price_label}上浮 10% 以内，{time_label}时间最短"}[preference]
    cost = pick["cost"]
    origin = "（用户确认的结算价）" if pick.get("price_origin") == "user_checkout" else ""
    fare_label = "含税票价" if cost.get("fee_detail") == "included" else "票面"
    message = f"{pick['platform']}{origin} {pick['label']}，{fare_label} ¥{pick['base_fare']:g}"
    if comparable and cost["total"] is not None:
        if pick["mode"] == "flight":
            label = "税费合计" if cost.get("fee_detail") == "aggregate" else "另计机建燃油"
            message += f"，{label} ¥{cost['ticket_fees']:g}" if cost["ticket_fees"] else "，机建燃油无需另加"
        message += (f"，两端接驳 ¥{cost['origin_transfer']:g} + ¥{cost['dest_transfer']:g}，"
                    f"{'预计' if cost['status'] == 'estimated' else ''}合计 ¥{cost['total']:g}")
    elif fields and not comparable and price(pick) is not None:
        message += f"，加上{'、'.join(_COST_LABELS[k] for k in fields)}，小计 ¥{price(pick):g}"
    message += f"。{reason}。"
    if not comparable or cost["missing"]:
        message += "费用未齐，暂不能判定谁总价最低。"
    elif len(priced) < len(rows):
        message += "总价排名仅含费用齐全的方案。"
    if rec.get("requires_verified_fees"):
        message += "税费不明的机票仅列标价，不参与金额排名。"
    if not door:
        message += "耗时只比较车程或飞行时间。"
    if (pick != cheapest and price(pick) is not None and price(pick) >= price(cheapest)
            and duration(pick) < duration(cheapest) < float("inf")):
        extra = round(price(pick) - price(cheapest), 2)
        message += f"比最低{price_label}多 ¥{extra:g}，{time_label}少 {format_duration(duration(cheapest) - duration(pick))}。"
    if len(by_mode) == 2:
        diff = round(price(by_mode["flight"]) - price(by_mode["train"]), 2)
        if diff:
            lower = "火车" if diff > 0 else "飞机"
            message += f"按两边最低{price_label}算，{lower}便宜 ¥{abs(diff):g}。"
        else:
            message += f"两边最低{price_label}相同。"
    if confirmed:
        origin = "（用户确认的结算价）" if verified.get("price_origin") == "user_checkout" else ""
        message += f"明确含费或有税费明细的机票中，{verified['platform']}{origin} 最低 ¥{rec['verified_flight_price']:g}，未计接驳。"
    # Keep each domestic platform's own best card available even if its fee basis
    # cannot be compared to a confirmed total or no other source saw that flight.
    for source in ("fliggy/flight", "ctrip/flight"):
        cards = [q for q in rows if q["source"] == source and q.get("url")]
        if cards:
            best = min(cards, key=lambda q: q["base_fare"])
            rec.setdefault("domestic_lowest_display", {})[best["platform"]] = best["id"]
    rec["message"] = message
    return rec


def _warnings(rows: list[dict]) -> list[str]:
    costs = [q["cost"] for q in rows if "cost" in q]
    warnings = []
    legs = [leg for q in rows for leg in q.get("access", {}).values()]
    if legs:
        note = ("开源路网仅估算驾车时间，不含等车、实时路况和车费。" if any(l.get("source") == "osrm" for l in legs)
                else "高德接驳按时段估算。")
        warnings.append(note + "门到门含飞机出发前 100 分钟、抵达后 30 分钟，火车分别为 35 和 10 分钟。")
        if any(l.get("mode") == "taxi" and q.get("adults", 1) > 1 for q in rows for l in q.get("access", {}).values()):
            warnings.append("打车按每车最多 4 人估价，实际车型与行李另核。")
    if any(c["metro_anchors"] for c in costs):
        warnings.append("接驳按标明的市区地铁站及普通单程票估算，需核对首末班、换乘和实际住址。")
    if any(c.get("fee_basis") == "unknown" for c in costs):
        warnings.append("未确认税费的机票仅显示标价，不按航程补税，不复制其他卖家的税费。")
    if any(c["missing"] for c in costs):
        warnings.append("部分接驳费或机建燃油费待核，未按免费计算。仅在费用齐全的方案中比较总价。")
    return warnings


def _same_flights(rows, request, recommendation):
    """All rows belong to the same departure day and party. Never join prices by route alone."""
    groups = {}
    for q in rows:
        if q["mode"] != "flight" or not all(q.get(k) for k in ("number", "departure", "arrival", "from_stop", "to_stop")):
            continue
        a = stop_key(q["from_stop"], request["origin"].removesuffix("市"), True)
        b = stop_key(q["to_stop"], request["destination"].removesuffix("市"), True)
        if not all(re.fullmatch("[A-Z]{3}", s) for s in (a, b)):
            continue
        key = (q["number"], a, b, q["departure"], q["arrival"], q.get("arrival_day_offset", 0))
        groups.setdefault(key, []).append(q)
    leaders = {recommendation.get(k) for k in ("pick", "lowest_verified_flight", "lowest_fare")}
    matches = []
    for (number, a, b, dep, arr, offset), group in groups.items():
        if len({q["source"] for q in group}) < 2:
            continue
        offers, sellers = [], {}
        for q in group:
            cost = q["cost"]
            offer = {"quote_id": q["id"], "platform": q["platform"], "display_price": q["base_fare"],
                     "fee_basis": cost["fee_basis"], "ticket_total": None}
            if q.get("price_origin"):
                offer["price_origin"] = q["price_origin"]
            if q.get("seller"):
                offer["seller"] = q["seller"]
                # Two channels can quote one seller. Retain both prices and
                # their own URLs without counting them as independent sellers.
                seller = q["seller"].strip().casefold().removesuffix(".com")
                if seller in sellers:
                    offer["same_seller_as"] = sellers[seller]
                else:
                    sellers[seller] = q["id"]
            if cost["ticket_fees"] is not None:
                offer["ticket_total"] = round(q["base_fare"] + cost["ticket_fees"], 2)
            offers.append(offer)
        priced = [o for o in offers if o["ticket_total"] is not None]
        best = min(priced, key=lambda o: o["ticket_total"], default=None)
        matches.append({"number": number, "from_stop": a, "to_stop": b, "departure": dep, "arrival": arr,
                        "arrival_day_offset": offset, "offers": offers,
                        "lowest_inclusive": best["quote_id"] if best else None,
                        "unpriced_fees": [o["quote_id"] for o in offers if o["ticket_total"] is None]})

    def priority(match):
        offers = match["offers"]
        return (not any(o["quote_id"] in leaders for o in offers), match["lowest_inclusive"] is None,
                -sum("same_seller_as" not in o for o in offers),
                min(o["ticket_total"] or float("inf") for o in offers))

    return sorted(matches, key=priority)[:3]


def _shortlist(rows: list[dict], recommendation: dict, comparisons: list[dict]) -> list[dict]:
    """Rank before trimming, so an inexpensive sleeper cannot hide a much faster daytime option."""
    leaders = {recommendation.get(k) for k in ("pick", "lowest_fare", "fastest_leg", "lowest_total", "lowest_verified_flight")}
    leaders.update(recommendation.get("lowest_by_mode", {}).values())
    leaders.update(recommendation.get("domestic_lowest_display", {}).values())
    leaders.update(o["quote_id"] for m in comparisons for o in m["offers"])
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
            if product == "hotel" and data["quotes"]:
                # The hotel list reports nightly rates. A multiplication is not a quoted stay total.
                nightly = [{"hotel": q["hotel"], "platform": q["platform"], "basis": "night",
                            "currency": q["currency"], "price": q["nightly_cny"], "tax_inclusive": True,
                            "check_in": params["start_date"], "check_out": params["end_date"],
                            "adults": params["adults"], "rooms": 1, "url": q["url"], "checked_at": q["checked_at"]}
                           for q in data["quotes"] if "nightly_cny" in q]
                if nightly:
                    return {"status": "reference_prices", "quotes": [], "market_offers": nightly}
            return {"status": "quoted" if data["quotes"] else "no_matching_price", "quotes": data["quotes"]}
    except _PROVIDER_ERRORS:
        pass
    return {"status": "unavailable", "quotes": []}


def validate_query(request: dict[str, Any]) -> list[dict]:
    if not isinstance(request, dict) or request.keys() - QUICK_FIELDS.keys() or not _REQUIRED <= request.keys():
        raise ValueError("请提供目的地和出发日期，交通另需出发地。")
    kind = request.get("kind", "transport")
    preference = request.get("preference", "balanced")
    adults = request.get("adults", 1)
    keep_dates = request.get("keep_dates", False)
    if (request.get("depth", "full") not in QUICK_FIELDS["depth"]["enum"]
            or request.get("map_provider", "auto") not in MAP_PROVIDER["enum"]
            or kind not in QUICK_FIELDS["kind"]["enum"] or preference not in QUICK_FIELDS["preference"]["enum"]
            or type(keep_dates) is not bool):
        raise ValueError("请检查查询类别、价格或时间偏好以及日期确认选项。")
    if type(adults) is not int or not 1 <= adults <= 9:
        raise ValueError("目前可比 1 至 9 位同行成人，儿童和婴儿需另查。")
    rooms = request.get("rooms", 1)
    if ("rooms" in request and kind != "hotel" or type(rooms) is not int or not 1 <= rooms <= adults
            or adults % rooms or kind == "hotel" and adults > 2 and "rooms" not in request):
        raise ValueError("查酒店请确认房间数 rooms，当前仅支持每间入住人数相同。")
    if adults > 1 and request.get("flight_fees"):
        raise ValueError("多人机票仅使用供应商返回的全员含税价。")
    dest = request["destination"]
    transport = kind not in ("hotel", "explore")
    origin = request.get("origin", "") if transport else dest
    topic = request.get("guide_topic", "")
    if (not isinstance(topic, str) or len(topic) > 60 or not topic.isprintable()
            or (("guide_topic" in request or kind == "explore") and not topic.strip())):
        raise ValueError("地点检索需要不超过 60 个字的目的地景点名称。")
    for city in (origin, dest):
        if not isinstance(city, str) or not re.fullmatch(r"[\u3400-\u9fff·]{2,24}", city):
            raise ValueError("请使用中文城市名，如上海、北京。")
    if transport and origin.removesuffix("市") == dest.removesuffix("市"):
        raise ValueError("出发地和目的地不能相同。")
    start = request["start_date"]
    end = request.get("end_date", start)
    for day in (start, end):
        if not isinstance(day, str) or dt.date.fromisoformat(day).isoformat() != day:
            raise ValueError("请提供 YYYY-MM-DD 格式的日期。")
    if dt.date.fromisoformat(start) < dt.date.today() or end < start or (kind == "hotel" and end == start):
        raise ValueError("请检查出行日期，酒店须提供晚于入住日的退房日。")

    validate_costs(request, kind if transport else "hotel")
    validate_access(request, kind if transport else "hotel")
    return checkout_rows(request)


def quick_search(request: dict[str, Any], *, sources: frozenset[str] = SOURCES, trip_weather=None, local_auth=True) -> dict:
    """Only the internal round-trip planner supplies a prechecked forecast and needs all rows."""
    if not local_auth and isinstance(request, dict) and "checkouts" in request:
        raise ValueError("结算价仅用于本机比价。")
    checkouts = validate_query(request)
    kind, preference = request.get("kind", "transport"), request.get("preference", "balanced")
    adults, topic = request.get("adults", 1), request.get("guide_topic", "")
    dest, start = request["destination"], request["start_date"]
    end = request.get("end_date", start)
    transport = kind not in ("hotel", "explore")
    origin = request["origin"] if transport else dest
    weather = trip_weather
    if weather is None:
        weather = _forecast(dest, start, end) if "weather" in sources else {"status": "not_enabled"}
    result = {"ok": True, "kind": kind, "destination": dest, "start_date": start, "end_date": end,
              "weather": weather, "quotes": [], "sources": {}, "saved": False, "adults": adults}
    rooms = request.get("rooms", 1)
    if kind == "hotel":
        result["rooms"] = rooms
    if transport:
        result["origin"] = origin
    if weather.get("advisory", {}).get("should_confirm_date") and not request.get("keep_dates"):
        return {**result, "status": "confirm_dates", "message": "有降水风险，请先确认保留日期还是改期。"}

    need_map = topic or (transport and not request.get("transfers"))
    use_open = request.get("map_provider") == "open"
    key = map_key(sources, sources is SOURCES) if need_map and not use_open and "amap" in sources else ""
    if kind == "explore":
        guides = discover(dest, topic, key, sources)
        status = result["sources"]
        status.update({p: guides[p] for p in ("amap", "tavily", "photon") if p in guides})
        if local_auth and "tuniu" in sources and request.get("depth") != "fast":
            try:
                offers = tuniu.tickets(provider_auth.tuniu_home(), dest, topic, start)
                status["tuniu"] = "reference" if offers else "no_matching_price"
                if offers:
                    result["ticket_offers"] = {"tuniu": offers}
            except FileNotFoundError:
                status["tuniu"] = "not_installed"
            except PermissionError:
                status["tuniu"] = "authorization_required"
            except _PROVIDER_ERRORS:
                status["tuniu"] = "unavailable"
            result.update(provider_auth.hints(status))
        return {**result, "guides": guides, "checked_at": now_iso(),
                "status": "results" if guides["places"] or guides["indexed_notes"] or result.get("ticket_offers")
                else "no_verified_places"}

    # A trip's last day is not a request for a return ticket.
    # Other channels and their deep links currently describe a solo ticket or one room.
    group = adults > (2 if kind == "hotel" else 1) or rooms > 1
    result["links"] = {}
    if not group:
        links = generate_links(origin, dest, start, end if kind == "hotel" else "", adults=adults, lookup_stations=False)
        result["links"] = {k: url for k, url in links["hotels" if kind == "hotel" else "transport"].items()
                           if kind == "transport" or k.endswith("_" + kind)}
    rail = kind in ("train", "transport") and "12306" in sources
    product = "flight" if kind == "transport" else kind
    params = {"origin": "" if kind == "hotel" else origin, "destination": dest, "start_date": start,
              "end_date": end if kind == "hotel" else "", "adults": adults}
    providers = [p for p in PROVIDERS if p in sources and (local_auth or p != "tuniu")]
    if kind == "train" and rail:
        # Preserve direct 12306 lookup. Only add Tuniu for users who opted in.
        providers = (["tuniu"] if not group and "tuniu" in providers and
                     provider_auth.tuniu_status()["state"] in ("configured", "refresh_pending") else [])
    status = result["sources"]
    if group:
        skipped = set(providers)
        if product in ("flight", "hotel"):
            skipped.add("wego")
            skipped.update(p for p, kinds in SUPPLIERS.items() if product in kinds)
        status.update({p: "unsupported_party" for p in sorted(skipped & sources)})
    rows = result["quotes"]
    if checkouts:
        rows.extend(checkouts)
        status["user_checkout"] = "confirmed_by_user"
    with ThreadPoolExecutor(max_workers=8) as pool:
        jobs = {}
        if topic:
            jobs["guides"] = pool.submit(discover, dest, topic, key, sources)
        if rail:
            jobs["12306"] = pool.submit(_rail_search, origin, dest, start, adults)
        if not group and providers:
            jobs["domestic"] = pool.submit(domestic_search, product, providers=providers, limit=10,
                                           local_auth=local_auth, **params)
        if "tourmind" in sources and product in ("flight", "hotel"):
            extra = {"all_rooms": True} if product == "hotel" and trip_weather is not None else {}
            if rooms > 1:
                extra["rooms"] = rooms
            jobs["tourmind"] = pool.submit(tourmind_quotes, product, **params, **extra)
        if not group and "wego" in sources and (product == "hotel" or (product == "flight" and request.get("depth") != "fast")):
            jobs["wego"] = pool.submit(_wego, product, params)
        if not group and request.get("depth") != "fast":
            for provider, kinds in SUPPLIERS.items():
                if provider in sources and product in kinds:
                    jobs[provider] = pool.submit(supplier_search, provider, product, **params)
        for name, job in jobs.items():
            try:
                data = job.result()
                if name == "guides":
                    result["guides"] = data
                    continue
                if name == "12306":
                    status[name] = data["status"]
                    if data.get("release_date"):
                        result["rail_release_date"] = data["release_date"]
                elif name == "domestic":
                    if "provider_auth" in data:
                        result["provider_auth"] = data["provider_auth"]
                    for p, info in data["providers"].items():
                        status[p] = info["status"]
                        if info.get("candidates"):
                            result.setdefault("unverified", {})[p] = info["candidates"][:3]
                        if p == "meituan" and info.get("reference_text"):
                            result.setdefault("unverified", {})[p] = [{"reference_text": info["reference_text"]}]
                else:
                    status[name] = data["status"]
                    if data.get("market_offers"):
                        result.setdefault("market_offers", {})[name] = data["market_offers"]
                    if data.get("room_offers"):
                        result["room_offers"] = data["room_offers"]
                        result["hotels_priced"] = data["hotels_priced"]
                rows.extend(data["quotes"])
            except TimeoutError:
                status[name] = "timeout"
            except _PROVIDER_ERRORS:
                status[name] = "unavailable"
    # In a flight search or round-trip decision a bare fare cannot substitute for an inclusive quote.
    need_total = kind == "flight" or trip_weather is not None

    def usable_flight(q):
        return (valid_transport_price(q, adults) and q["mode"] == "flight"
                and (not need_total or (q.get("hidden_cash_costs") or {}).get("ticket_fees") is not None))

    if (not group and product == "flight" and "wego" in sources and "wego" not in status
            and not any(usable_flight(q) for q in rows)):
        fallback = _wego("flight", params)
        rows.extend(fallback["quotes"])
        status["wego"] = fallback["status"]
    if transport:
        received = len(rows)
        rows = [q for q in rows if valid_transport_price(q, adults)]
        if received != len(rows):
            result["rejected_prices"] = received - len(rows)
        if rows and use_open:
            if {"photon", "osrm"} <= sources:
                rows, status["osrm"] = access_routes(rows, request, "")
            else:
                status["osrm"] = "not_enabled"
        elif rows and ("amap" in sources or request.keys() & ACCESS_FIELDS.keys()):
            rows, status["amap"] = access_routes(rows, request, key)
        rows = cost_quotes(rows, request)
        for row in rows:
            if row["mode"] == "flight" and row["cost"]["ticket_fees"] is not None:
                row["ticket_total"] = round(row["base_fare"] + row["cost"]["ticket_fees"], 2)
    if trip_weather is not None:
        # Do not discard daytime departures or rooms before combining both legs.
        return {**result, "quotes": rows, "checked_at": now_iso()}
    recommendation = _recommend(rows, preference)
    if transport and adults > 1 and rows:
        recommendation["message"] = f"以下为 {adults} 人合计。" + recommendation["message"]
    comparisons = _same_flights(rows, request, recommendation) if product == "flight" else []
    if comparisons:
        result["flight_comparisons"] = comparisons
    shortlist = _shortlist(rows, recommendation, comparisons)
    result.update(status="results" if rows else "no_verified_prices", checked_at=now_iso(),
                  recommendation=recommendation, quotes=shortlist, offers_checked=len(rows),
                  warnings=compare_quotes(shortlist)["warnings"] if kind == "hotel" else _warnings(rows))
    if result.get("rejected_prices"):
        result["warnings"].append("已剔除金额、人数或币种不一致的报价。")
    if checkouts:
        result["warnings"].append("用户确认的结算价单独标注，未向平台复验，优惠条件和库存可能变化。")
    if result.get("room_offers"):
        result["warnings"].append("TourMind 房费为整段住宿的房型报价，含税情况及支付费用待核，单列展示。")
        if not rows:
            first = result["room_offers"][0]
            result.update(status="room_rates", recommendation={
                "basis": "room_only", "message": f"TourMind 查到 {result['hotels_priced']} 家酒店的房型。"
                f"{first['hotel']} {first['room']} 全程房费 ¥{first['room_total']:g}，含税总价待核。"})
    if kind == "hotel" and result.get("unverified", {}).get("tuniu"):
        result["warnings"].append("途牛酒店仅提供起价，不计入整段住宿费用。")
        if not rows and not result.get("room_offers"):
            result.update(status="reference_prices", recommendation={
                "basis": "reference_only", "message": "途牛查到酒店起价，入住全程实付金额待核。"})
    if result.get("market_offers"):
        result["warnings"].append("market_offers 是各渠道的参考价，保留原币、计价单位和估算标记，不参与总价排名。")
        if not rows and not result.get("room_offers"):
            result.update(status="reference_prices", recommendation={
                "basis": "reference_only", "message": "已取得渠道报价，税费或计价条件待核，暂不推荐最低总价。"})
    if result.get("unverified", {}).get("meituan"):
        result["warnings"].append("美团返回的文字仅供参考，未核实结算条件，不参与价格排名。")
    return result
