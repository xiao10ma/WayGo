"""Read-only TourMind guest search. No account, order, verification or payment endpoints."""

from __future__ import annotations

import datetime as dt
import http.client
import json
import re
import urllib.request
from contextlib import nullcontext
from decimal import Decimal
from threading import Lock

from .deeplinks import CITY_AIRPORTS, CITY_META
from .storage import now_iso

_FLIGHTS = "https://airxapi.hlzinterface.cn/skill/flight/v1/"
_HOTELS = "https://api.tourmind.com/skill/toc/"
_MAX_BYTES = 4 * 1024 * 1024
_INVALID = (ValueError, KeyError, TypeError, AttributeError, OverflowError)
_GROUP_FLIGHT_SLOT = Lock()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def _post(method, **params):
    flight = method in ("search_flights", "search_airports")
    if not flight and method not in ("check_skill_update", "search_location", "search_hotels", "batch_query_room_rates"):
        raise ValueError("Unsupported search")
    request = urllib.request.Request((_FLIGHTS if flight else _HOTELS) + method, data=json.dumps(params).encode(),
                                     headers={"Content-Type": "application/json", "Accept": "application/json"})
    timeout = {"search_flights": 35, "search_hotels": 25, "batch_query_room_rates": 25,
               "check_skill_update": 3}.get(method, 8)
    with urllib.request.build_opener(_NoRedirect).open(request, timeout=timeout) as response:
        raw = response.read(_MAX_BYTES + 1)
    if len(raw) > _MAX_BYTES:
        raise ValueError("Response too large")
    reply = json.loads(raw)
    if flight:
        if type(reply.get("code")) is not int or reply["code"] != 0:
            raise ValueError("Flight search unavailable")
    elif reply.get("ok") is not True:
        raise ValueError("Hotel search unavailable")
    return reply.get("skill_update" if method == "check_skill_update" else "data") or {}


def _money(value):
    if not re.fullmatch(r"[0-9]{1,8}(?:\.[0-9]{1,2})?", str(value)):
        raise ValueError("Unconfirmed amount")
    return Decimal(str(value))


def _airports(city):
    if city in CITY_AIRPORTS:
        return CITY_AIRPORTS[city]
    if city in CITY_META and CITY_META[city][2]:
        return (CITY_META[city][0],)
    matches = [r for r in _post("search_airports", keyword=city)["list"]
               if r.get("match_city") is True and r.get("city_cn") == city]
    if len(matches) != 1:
        return ()
    return tuple(a["airport_code"] for a in matches[0]["airports"]
                 if re.fullmatch("[A-Z]{3}", a.get("airport_code", "")))


def _flight(offer, src, dst, start, adults=1):
    journey, = offer["journeys"]
    seg, = offer["segments"]
    a, b = seg["departure_airport"], seg["arrival_airport"]
    dep, arr = (dt.datetime.strptime(seg[k + "_time"], "%Y-%m-%d %H:%M") for k in ("departure", "arrival"))
    minutes = int((arr - dep).total_seconds() // 60)
    if (offer["currency"] != "CNY" or any(type(offer[k]) is not int for k in ("adults", "children", "infants"))
            or (offer["adults"], offer["children"], offer["infants"]) != (adults, 0, 0)
            or a not in src or b not in dst or a == b or journey["transfer_count"] != 0
            or (journey["departure_airport"], journey["arrival_airport"]) != (a, b)
            or dep.date().isoformat() != start or not 0 < minutes < 1440 or minutes != seg["duration_minutes"]
            or seg["cabin_class"] != "Y" or type(seg["available_seats"]) is not int or seg["available_seats"] < adults):
        return None
    if not re.fullmatch("[A-Z0-9]{2}", seg["airline"]) or not re.fullmatch("[0-9]{1,4}[A-Z]?", seg["flight_no"]):
        return None
    number = seg["airline"] + seg["flight_no"]
    fare, tax, total = (_money(offer[k]) for k in ("adult_fare", "adult_tax", "total_price"))
    if not fare or (fare + tax) * adults != total:
        return None
    row = {
        "id": f"tourmind:flight:{start}:{number}:{a}:{b}:{dep:%H:%M}:{arr:%H:%M}",
        "mode": "flight", "source": "tourmind/flight", "platform": "TourMind", "currency": "CNY",
        "number": number, "label": f"{number} {a}→{b} {dep:%H:%M}–{arr:%H:%M} 经济舱",
        "from_stop": a, "to_stop": b, "departure": dep.strftime("%H:%M"), "arrival": arr.strftime("%H:%M"),
        "arrival_day_offset": (arr.date() - dep.date()).days, "main_leg_min": minutes,
        "adults": adults, "price_scope": "party", "availability": seg["available_seats"],
        "base_fare": float(fare * adults), "hidden_cash_costs": {"ticket_fees": float(tax * adults)},
        "ticket_total": float(total),
        "fee_evidence": {k: offer[k] for k in ("adult_fare", "adult_tax", "total_price")},
        "checked_at": now_iso(), "notes": f"{adults} 人含税查询价，税费为合计，未做出票前验价。支付手续费另核。",
    }
    for side, field in (("from", "departure_terminal"), ("to", "arrival_terminal")):
        if re.fullmatch(r"T[0-9]+", seg.get(field) or ""):
            row[side + "_terminal"] = seg[field]
    for bag in offer.get("baggage") or []:
        if (bag.get("passenger_type") == "adult" and bag.get("segment_index") == 1
                and bag.get("type") in ("carry_on", "checked", "cabin")):
            allowance = {k: bag[k] for k in ("weight_kg", "pieces") if type(bag.get(k)) is int and 0 < bag[k] <= 100}
            if allowance:
                row.setdefault("baggage", {})[bag["type"]] = allowance
    return row


def _flights(origin, dest, start, adults):
    today = dt.date.today()
    try:
        latest = today.replace(year=today.year + 1)
    except ValueError:  # February 29
        latest = today.replace(year=today.year + 1, day=28)
    if not today.isoformat() <= start <= latest.isoformat():
        return {"status": "outside_search_window", "quotes": []}
    src, dst = _airports(origin), _airports(dest)
    if not src or not dst or set(src) & set(dst):
        return {"status": "unknown_route", "quotes": []}
    # Use actual airports (e.g. PEK, not the metropolitan code BJS). The service
    # can also return other airports in either city. Validate each actual pair.
    # Concurrent outbound/return group lookups repeatedly timed out on one leg.
    with _GROUP_FLIGHT_SLOT if adults > 1 else nullcontext():
        data = _post("search_flights", trip_type="one_way", flight_type="direct", cabin_class="Y",
                     adults=adults, children=0, infants=0,
                     legs=[{"departure": src[0], "arrival": dst[0], "departure_date": start}])
    chosen = {}
    for offer in data["offers"][:50]:
        try:
            row = _flight(offer, src, dst, start, adults)
        except _INVALID:
            continue
        if row and (row["id"] not in chosen or row["ticket_total"] < chosen[row["id"]]["ticket_total"]):
            chosen[row["id"]] = row
    rows = sorted(chosen.values(), key=lambda q: q["ticket_total"])
    return {"status": "quoted" if rows else "no_matching_price", "quotes": rows}


def _room(hotel, room, product, stay):
    rate = product["rate"]
    if (rate["currency"] != "CNY" or rate["is_on_request"] is not False
            or type(product["max_occupancy"]) is not int or product["max_occupancy"] < stay["adults"]):
        return None
    total = _money(rate["total_price"])
    count = stay["room_count"]
    if count > 1:
        # Per-room nightly average can differ by half a fen after rounding.
        nights = (dt.date.fromisoformat(stay["check_out_date"]) - dt.date.fromisoformat(stay["check_in_date"])).days
        units = count * nights
        if abs(_money(rate["per_night_price"]) * units - total) > Decimal("0.005") * units:
            return None
    name = room.get("name_cn") or room.get("name")
    if not total or not isinstance(name, str) or not 0 < len(name.strip()) <= 160:
        return None
    policy = product.get("cancellation_policy") or {}
    deadline = policy.get("free_cancel_deadline")
    cancel = "待核"
    if policy.get("effective_non_refundable") is True or policy.get("type") == "non_refundable":
        cancel = "不可退款"
    elif (policy.get("type") == "free_cancel_before_deadline" and policy.get("effective_non_refundable") is False
          and isinstance(deadline, str) and dt.datetime.fromisoformat(deadline).tzinfo):
        cancel = f"{deadline} 前免费取消"
    meal = str(product.get("meal_type", ""))
    breakfast = {"1": 0, "2": stay["adults"], **{str(i): i - 2 for i in range(3, 11)}}.get(meal)
    row = {"platform": "TourMind", "hotel": hotel, "room": name, **stay, "currency": "CNY",
           "adults": stay["adults"] * count, "adults_per_room": stay["adults"], "price_scope": "party",
           "room_total": float(total), "tax_inclusive": None, "breakfast_count": breakfast,
           "cancellation": cancel, "checked_at": now_iso()}
    if count > 1:
        row["nightly_per_room"] = float(_money(rate["per_night_price"]))
        row["breakfast_scope"] = "per_room"
    stripe = rate.get("stripe_payment_fee") or {}
    if stripe.get("currency") == "CNY" and stripe.get("payable_amount") is not None:
        payable = _money(stripe["payable_amount"])
        if payable == total + _money(stripe["fee_amount"]):
            row["if_paid_by_stripe"] = float(payable)
    return row


def _hotels(dest, start, end, adults, all_rooms=False, rooms=1):
    regions = _post("search_location", keyword=dest)["regions"]
    # Other countries' cities can have the same translated name, even 北京.
    ids = {r["region_id"] for r in regions if r.get("region_type") == "City"
           and r.get("name_cn") == dest and r.get("country") == "China"}
    if len(ids) != 1:
        return {"status": "unknown_city", "quotes": []}
    stay = dict(check_in_date=start, check_out_date=end, adults=adults // rooms, room_count=rooms, children=0)
    hotels = _post("search_hotels", region_id=ids.pop(), location_name=dest, children_ages=[], **stay)["hotels"]
    # List minima may be cached or nightly. Only price the matching live room products.
    names = {}
    for h in hotels:
        hotel_id, name = str(h.get("hotel_id", "")), h.get("hotel_name_cn") or h.get("hotel_name")
        if re.fullmatch("[0-9]{1,20}", hotel_id) and isinstance(name, str) and 0 < len(name.strip()) <= 160:
            names[hotel_id] = name
        if len(names) == 20:
            break
    if not names:
        return {"status": "no_matching_price", "quotes": []}
    batch = _post("batch_query_room_rates", hotel_ids=list(names), children_ages=[], **stay)
    chosen = {}
    for item in batch["results"]:
        key = str(item.get("hotel_id"))
        if item.get("ok") is not True or key not in names:
            continue
        for room in (item.get("data") or {}).get("room_types") or []:
            for product in room.get("products") or []:
                try:
                    row = _room(names[key], room, product, stay)
                except _INVALID:
                    continue
                if not row:
                    continue
                group = (key, row["room"], row["cancellation"], row["breakfast_count"]) if all_rooms else key
                if group not in chosen or row["room_total"] < chosen[group]["room_total"]:
                    chosen[group] = row
    rooms = sorted(chosen.values(), key=lambda r: r["room_total"])
    return {"status": "room_rates" if rooms else "no_matching_price", "quotes": [],
            "room_offers": rooms if all_rooms else rooms[:5], "hotels_priced": len({r["hotel"] for r in rooms})}


def tourmind_quotes(kind, *, origin, destination, start_date, end_date, adults, all_rooms=False, rooms=1):
    """One stateless guest search. An advisory version check never installs anything."""
    if (kind not in ("flight", "hotel") or type(adults) is not int or not 1 <= adults <= 9
            or type(rooms) is not int or not 1 <= rooms <= adults or adults % rooms
            or (kind == "flight" and rooms != 1)):
        raise ValueError("Unsupported guest search")
    try:
        _post("check_skill_update", current_version="1.1.1")
    except (OSError, http.client.HTTPException, *_INVALID):
        pass
    dest = destination.removesuffix("市")
    if kind == "flight":
        return _flights(origin.removesuffix("市"), dest, start_date, adults)
    return _hotels(dest, start_date, end_date, adults, all_rooms, rooms)
