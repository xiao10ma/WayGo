"""Pure round-trip comparison. Amounts in calculations are integer fen, time stays in minutes."""

from __future__ import annotations

import datetime as dt
import math
import re
from collections import Counter
from dataclasses import dataclass
from itertools import product

_PRIVATE = re.compile(r"大床|双床|单人房|双人房|套房|标间|标准间|单间|家庭房|亲子房|"
                      r"\b(?:king|queen|double|twin|single|private|family|suite)\b", re.I)
_SHARED = re.compile(r"床位|多人间|宿舍|合住|胶囊|上下铺|dorm|shared|capsule|bunk|bed in", re.I)
_CLOCK = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")
_RULES = {"price": "优先可比金额低，再选可游玩时间长的方案。",
          "balanced": "优先避开早晚班，在首尾两天可游玩时间合计达到同组最长 90% 的组合中比价。",
          "comfort": "优先避开早晚班，减少在途和候车时间，再考虑房型、退改和早餐。"}


def _fen(amount):
    if type(amount) not in (int, float) or not 0 <= amount < 1e9 or round(amount, 2) != amount:
        raise ValueError("报价金额无效")
    return round(amount * 100)


def _minute(t):
    if not isinstance(t, str) or not _CLOCK.fullmatch(t):
        raise ValueError("无效时间")
    return int(t[:2]) * 60 + int(t[3:])


@dataclass(frozen=True)
class _Leg:
    quote: dict
    ticket: int
    cash: int
    missing: tuple
    play: int
    access_unknown: bool
    inconvenient: int
    journey: int


def _legs(rows, limits, outbound, excluded, adults):
    legs = []
    for q in rows:
        try:
            if q.get("adults", 1) != adults or adults > 1 and q.get("price_scope") != "party":
                excluded["party_mismatch"] += 1
                continue
            dep, arr = _minute(q["departure"]), _minute(q["arrival"])
            if q.get("arrival_day_offset", 0) != 0 or arr <= dep:
                excluded["overnight"] += 1
                continue
            if not limits[0] <= dep < arr <= limits[1]:
                excluded["time_limit"] += 1
                continue
            if q["currency"] != "CNY" or q["main_leg_min"] != arr - dep or q["base_fare"] <= 0:
                raise ValueError
            c = q["cost"]
            air = q["mode"] == "flight"
            if air:
                if c.get("fee_basis") not in ("provider", "included", "checkout") or c.get("fee_source") != q["source"]:
                    excluded["unverified_flight_fees"] += 1
                    continue
            elif q["mode"] != "train" or q.get("availability") in ("无", "候补", "--", "0"):
                raise ValueError
            ticket = _fen(q["base_fare"]) + _fen(c["ticket_fees"])
            if "ticket_total" in q and _fen(q["ticket_total"]) != ticket:
                raise ValueError
            sides = ("origin_transfer", "dest_transfer")
            missing = tuple(k for k in sides if c[k] is None)
            cash = ticket + sum(_fen(c[k]) for k in sides if k not in missing)
            if c.get("total") is not None and (missing or cash != _fen(c["total"])):
                raise ValueError
            # Time available at the destination, intersected with the 09:00–20:00 activity window.
            buffer = c.get("buffer_min")
            before = (100 if air else 35) if buffer is None else math.ceil(buffer)
            after = 30 if air else 10
            access = c.get("dest_transfer_min" if outbound else "origin_transfer_min")
            minutes = math.ceil(access) if access is not None else 0
            available = 1200 - (arr + after + minutes) if outbound else dep - before - minutes - 540
            journey = arr - dep + before + after
            if c.get("origin_transfer_min") is not None and c.get("dest_transfer_min") is not None:
                journey += math.ceil(c["origin_transfer_min"] + c["dest_transfer_min"])
            legs.append(_Leg(q, ticket, cash, missing, max(0, min(660, available)), access is None,
                             max(0, 480 - dep) + max(0, arr - 1260), journey))
        except (KeyError, TypeError, ValueError, OverflowError):
            excluded["invalid_quote"] += 1
    return legs


def _room_options(request, feed, nights, excluded):
    stay = request.get("stay", "pending")
    if stay == "arranged":
        return [{"source": "request", "amount": request["stay_cost"], "basis": "arranged"}]
    if stay == "pending":
        return []
    candidates = [*feed["quotes"], *feed.get("room_offers", []),
                  *feed.get("market_offers", {}).get("onebooking", [])]
    rooms = {}
    for q in candidates:
        try:
            name, room = q.get("hotel", ""), q.get("room", "")
            count = request.get("rooms", 1)
            if (not name or not room or q.get("currency") != "CNY" or q.get("adults") != request.get("adults", 1)
                    or q.get("approximate") or q.get("rooms", q.get("room_count")) != count or q.get("children", 0) != 0
                    or count > 1 and (q.get("price_scope") != "party" or q.get("adults_per_room") != q["adults"] // count)
                    or q.get("check_in", q.get("check_in_date")) != request["start_date"]
                    or q.get("check_out", q.get("check_out_date")) != request["end_date"]):
                excluded["unverified_room"] += 1
                continue
            shared = bool(_SHARED.search(room))
            if (shared and (stay != "shared_ok" or q["adults"] > 1)) or (not shared and not _PRIVATE.search(room)):
                excluded["room_type"] += 1
                continue
            if request.get("hotel_keyword", "").strip().casefold() not in name.casefold():
                excluded["hotel_filter"] += 1
                continue
            if q["platform"] == "TourMind":
                amount = q["room_total"]
            elif (q["platform"] == "OneBookingOnline" or q.get("price_origin") == "user_checkout") and q["basis"] == "stay":
                amount = q["price"]
            else:
                raise ValueError
            cost = _fen(amount)
            if not cost or "max_nightly" in request and cost > _fen(request["max_nightly"]) * nights * count:
                excluded["room_price"] += 1
                continue
            included = q.get("tax_inclusive") is True
            quality = (not shared, not re.search("无窗|windowless|no window", room, re.I),
                       "免费取消" in q.get("cancellation", ""), bool(q.get("breakfast_count")))
            row = {**q, "amount": amount, "basis": "tax_inclusive" if included else "room_only",
                   "room_type": "shared" if shared else "private"}
            # For a given quality and tax basis a higher price cannot win any strategy.
            key = (included, quality)
            if key not in rooms or amount < rooms[key]["amount"]:
                rooms[key] = row
        except (KeyError, TypeError, ValueError):
            excluded["invalid_room"] += 1
    return [rooms[k] for k in sorted(rooms, reverse=True)]


def _calendar(request, days):
    start, end = (dt.date.fromisoformat(request[k]) for k in ("start_date", "end_date"))
    dates = [(start + dt.timedelta(days=i)).isoformat() for i in range((end - start).days + 1)]
    return [days.get(date, {"date": date}) for date in dates]


def _ticket(leg):
    q = leg.quote
    return {**{k: q[k] for k in ("id", "platform", "source", "number", "mode", "label", "departure", "arrival",
                                 "from_stop", "to_stop", "availability", "seller", "baggage", "checked_at", "url",
                                 "base_fare", "access", "cost", "fee_evidence", "price_origin", "from_terminal", "to_terminal", "adults", "unit_fare", "price_scope") if k in q},
            "ticket_total": leg.ticket / 100}


def _budget(req):
    if "budget" not in req:
        return None
    return _fen(req["budget"]) * (req.get("adults", 1) if req.get("budget_scope") == "per_person" else 1)


def _describe(pair, room, calendar, req):
    a, b = pair
    days, missing = [], []
    for direction, leg in zip(("outbound", "return"), pair):
        missing.extend(f"{direction}.{k}" for k in leg.missing)
    if not room:
        missing.append("lodging")
    elif room["basis"] == "room_only":
        missing.append("hotel_taxes_and_charges")
    if "other_budget" not in req:
        missing.append("other_budget")
    for i, day in enumerate(calendar):
        edge = a if i == 0 else b if i == len(calendar) - 1 else None
        window = edge.play if edge else 660
        unknown = day.get("commute_min") is None or edge and edge.access_unknown
        free = max(0, window - day.get("commute_min", 0))
        days.append({**day, "commute_min": day.get("commute_min"), "cash": day.get("cash"),
                     "play_min": None if unknown else free, "play_upper_min": free})
        if day.get("cash") is None:
            missing.append(day["date"] + ".local_transport")
    transfers = [(c[k], k in c.get("estimated_transfers", [])) for c in (a.quote["cost"], b.quote["cost"])
                 for k in ("origin_transfer", "dest_transfer") if c[k] is not None]
    local = [(d["cash"], d.get("estimated", False)) for d in days if d["cash"] is not None]
    subtotal = (a.cash + b.cash + sum(_fen(x) for x, _ in local)
                + (_fen(room["amount"]) if room else 0) + _fen(req.get("other_budget", 0)))
    margin = _budget(req) - subtotal if "budget" in req else None
    complete = not missing
    def component(rows, estimated):
        values = [_fen(x) for x, flag in rows if flag == estimated]
        return sum(values) / 100 if values else None

    estimate = any(flag for _, flag in transfers + local)
    cash = {"tickets": (a.ticket + b.ticket) / 100, "known_access": component(transfers, False),
            "estimated_access": component(transfers, True), "estimated_local_transport": component(local, True),
            "lodging": room["amount"] if room else None, "known_local_transport": component(local, False),
            "other_budget": req.get("other_budget"), "missing": missing,
            "basis": "subtotal" if missing else "estimated" if estimate else "planned", "includes_estimates": estimate,
            "subtotal": subtotal / 100, "planned_total": subtotal / 100 if complete else None,
            "remaining": margin / 100 if complete and margin is not None else None,
            "budget_status": "unset" if margin is None else "over" if margin < 0 else "unknown" if missing else "within",
            "over_by": -margin / 100 if margin is not None and margin < 0 else None}
    adults = req.get("adults", 1)
    average = (subtotal + adults // 2) // adults / 100
    cash.update(scope="party", per_person_subtotal=average, per_person_total=average if complete else None)
    if req.get("transfer_mode") == "taxi":
        # A daytime meter component can aid budgeting without certifying a fare.
        legs = [leg for edge in pair for leg in edge.quote.get("access", {}).values()]
        legs.extend(leg for d in days for leg in d.get("legs", []) if leg)
        refs = [l["taxi_reference"] for l in legs if l.get("taxi_reference") and l["cash"] is None]
        if refs:
            extra = sum(_fen(ref["cash"]) for ref in refs)
            cash["taxi_distance_scenario"] = {"legs": len(refs), "distance_component": extra / 100,
                                              "subtotal_with_distance": (subtotal + extra) / 100,
                                              "includes_surcharges": False, "used_for_ranking": False}
    full_time = all(day["play_min"] is not None for day in days)
    return {"outbound": _ticket(a), "return": _ticket(b), "hotel": room, "cash": cash, "days": days,
            "play_min": sum(d["play_min"] for d in days) if full_time else None,
            "play_upper_min": sum(d["play_upper_min"] for d in days),
            "time_basis": "estimate" if full_time else "upper_bound"}


def build_plans(request, feeds, days):
    """Choose across all feasible pairs, without putting a yuan value on time."""
    calendar = _calendar(request, days)
    excluded = Counter()
    rejected = sum(feed.get("rejected_prices", 0) for feed in feeds.values())
    if rejected:
        excluded["invalid_quote"] = rejected
    groups = []
    for direction, first, last in (("outbound", "depart_after", "arrive_by"),
                                   ("return", "return_after", "return_by")):
        limits = _minute(request.get(first, "00:00")), _minute(request.get(last, "23:59"))
        groups.append(_legs(feeds[direction]["quotes"], limits, direction == "outbound", excluded, request.get("adults", 1)))
    rooms = _room_options(request, feeds.get("hotel", {}), len(calendar) - 1, excluded)
    result = {"plans": [], "recommended": None, "excluded": dict(excluded),
              "budget": request.get("budget"), "stay": request.get("stay", "pending"),
              "budget_scope": request.get("budget_scope", "party"),
              "party_budget": _budget(request) / 100 if "budget" in request else None,
              "assumptions": ["仅同日抵达的直达往返。按每日 09:00–20:00 规划。",
                              "默认进站预留 35 分钟、出站 10 分钟，机场分别为 100、30 分钟。",
                              "缺接驳或市内耗时时只报可游玩时间上限。住宿位置与动线需另核对。"]}
    if request.get("adults", 1) > 1:
        result["assumptions"].append("金额按全员合计，人均为均摊参考。公交按人数，打车估价按每车最多 4 人分车，行李另核。")
    if not all(groups):
        return {**result, "status": "no_round_trip", "message": "未找到符合时限且税费明确的往返组合。",
                "missing_legs": [k for k, g in zip(("outbound", "return"), groups) if not g]}
    fixed = _fen(request.get("other_budget", 0)) + sum(_fen(d["cash"]) for d in calendar if "cash" in d)
    cap = _budget(request) if "budget" in request else math.inf
    pairs = []
    for a, b in product(*groups):
        play = max(0, a.play - calendar[0].get("commute_min", 0)) + max(0, b.play - calendar[-1].get("commute_min", 0))
        if not play and len(calendar) == 2:
            continue
        fare = a.ticket + b.ticket
        cost = fixed + a.cash + b.cash
        # Room options are ordered by confidence then comfort. Keep the lowest and
        # the most comfortable affordable room of the best available tax basis.
        available = [r for r in rooms if cost + _fen(r["amount"]) <= cap]
        if not available:
            selected = [min(rooms, key=lambda r: r["amount"], default=None)]
        else:
            best = available[0]
            cheap = min((r for r in available if r["basis"] == best["basis"]), key=lambda r: r["amount"])
            selected = [best] if best is cheap else [best, cheap]
        for room in selected:
            amount = _fen(room["amount"]) if room else 0
            pairs.append(((a, b), room, cost + amount, fare + amount, play))
    if not pairs:
        return {**result, "status": "no_round_trip", "message": "组合没有可用的游玩时间。"}
    feasible = [p for p in pairs if p[2] <= cap]
    if not feasible:
        best = min(pairs, key=lambda p: p[2])
        return {**result, "status": "over_budget", "closest": _describe(*best[:2], calendar, request),
                "message": "所有组合的已知费用已超过预算，不推荐超支方案。"}

    def reliability(p):
        return (bool(p[1] and p[1]["basis"] == "room_only"), sum(len(leg.missing) for leg in p[0]),
                sum(leg.access_unknown for leg in p[0]))

    tier = min(map(reliability, feasible))
    pool = [p for p in feasible if reliability(p) == tier]
    # Compare the same components within the best affordable evidence tier.
    comparable = [[k for k in ("origin_transfer", "dest_transfer") if all(k not in p[0][i].missing for p in pool)]
                  for i in (0, 1)]
    result["access_compared"] = dict(zip(("outbound", "return"), comparable))

    def by_price(p):
        access = sum(_fen(leg.quote["cost"][k]) for leg, fields in zip(p[0], comparable) for k in fields)
        return (p[3] + access, -p[4], sum(leg.journey for leg in p[0]))

    # Prefer departures after 07:00 and arrivals by 22:00, but never silently relax user limits.
    regular = [p for p in pool if all(l.quote["departure"] >= "07:00" and l.quote["arrival"] <= "22:00"
                                       for l in p[0])] or pool
    target = max(p[4] for p in regular) * 0.9
    choices = {
        "price": min(pool, key=by_price),
        "balanced": min((p for p in regular if p[4] >= target), key=by_price),
        "comfort": min(pool, key=lambda p: (sum(l.inconvenient for l in p[0]), sum(l.journey for l in p[0]),
                                             -p[4], rooms.index(p[1]) if p[1] else 0, p[3])),
    }
    indices = {}
    for strategy, choice in choices.items():
        key = tuple(l.quote["id"] for l in choice[0]) + (choice[1] and rooms.index(choice[1]),)
        if key not in indices:
            indices[key] = len(result["plans"])
            result["plans"].append({**_describe(*choice[:2], calendar, request), "strategies": []})
        index = indices[key]
        result["plans"][index]["strategies"].append(strategy)
        if strategy == request.get("strategy", "balanced"):
            result["recommended"] = index
    result.update(status="options" if rooms else "transport_only", rules=_RULES,
                  pairs_checked=len(groups[0]) * len(groups[1]))
    if tier[2]:
        result["assumptions"].append("部分市内接驳时间未知，游玩时长仅作初筛。")
    if not rooms:
        result["message"] = "住宿偏好待确认。" if result["stay"] == "pending" else "没有符合条件的明确房型，房费未计入。"
    return result
