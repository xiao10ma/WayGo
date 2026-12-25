"""Authorized Fliggy Jinghang listing search. No booking, account or order operations."""

from __future__ import annotations

import datetime as dt
import hmac
import json
import os
import re
import urllib.parse
import urllib.request

from .deeplinks import CITY_META

_FIELDS = ("FLIGGY_TOP_APP_KEY", "FLIGGY_TOP_APP_SECRET", "FLIGGY_TOP_SESSION", "FLIGGY_TOP_AGENT")
_URL = "https://eco.taobao.com/router/rest"
_MAX_READ = 4 * 1024 * 1024


def configured() -> bool:
    return all(os.getenv(k, "").strip() for k in _FIELDS)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def _listing(src: str, dst: str, day: str) -> list:
    if not configured():
        raise PermissionError
    app, secret, session, agent = (os.environ[k].strip() for k in _FIELDS)
    query = {"cabin_class": "Y", "search_mode": 0, "external_agent_name": agent, "trip_type": 1,
             "search_od_info_list": [{"dep_city_code": src, "arr_city_code": dst, "dep_date": day}]}
    now = dt.datetime.now(dt.timezone(dt.timedelta(hours=8)))
    params = {"app_key": app, "session": session, "format": "json", "method": "alitrip.flight.service.search",
              "timestamp": now.strftime("%Y-%m-%d %H:%M:%S"), "v": "2.0", "sign_method": "hmac",
              "search_flight_info_req": json.dumps(query, ensure_ascii=False, separators=(",", ":"))}
    # Use the TOP gateway's documented HMAC signing method and UTF-8 parameter order.
    payload = "".join(k + params[k] for k in sorted(params))
    params["sign"] = hmac.digest(secret.encode(), payload.encode(), "md5").hex().upper()
    req = urllib.request.Request(_URL, data=urllib.parse.urlencode(params).encode())
    with urllib.request.build_opener(_NoRedirect).open(req, timeout=10) as response:
        raw = response.read(_MAX_READ + 1)
    if len(raw) > _MAX_READ:
        raise ValueError
    data = json.loads(raw)
    if "error_response" in data:
        raise RuntimeError("TOP listing unavailable")
    result = data["alitrip_flight_service_search_response"]["search_flight_info_res"]
    if str(result.get("is_success")).lower() != "true":
        raise ValueError
    return (result.get("flight_group_item_list") or {}).get("flight_group_item", [])


def _price(value):
    if not re.fullmatch(r"[0-9]{1,7}(?:\.[0-9]{1,2})?", str(value)):
        raise ValueError
    return float(value)


def _offer(item: dict, day: str) -> dict | None:
    route = item["flight_route"]
    if route["trip_type"] != 1:
        return None
    journey, = route["flight_journey_list"]["flight_journey"]
    seg, = journey["flight_segment_list"]["flight_segment"]
    adult, = [p for p in item["passenger_price_list"]["flight_passenger_item"] if p["passenger_type"] == "ADT"]
    seat, = adult["flight_segment_item_list"]["flight_segment_item"]
    if (seat["flight_segment_id"] != seg["id"] or seat["cabin_class"] != "Y"
            or not re.fullmatch(r"A|[1-9]\d?", str(seat.get("cabin_quantity", "")))):
        return None
    limits = item.get("passenger_restrict") or {}
    persons = limits.get("person_num_range") or {}
    if (limits.get("regions") or limits.get("member_restrict") or limits.get("age_range_list")
            or int(persons.get("min_num", 1)) > 1 or int(persons.get("max_num", 1)) < 1):
        return None
    price = adult["flight_price"]
    base, build, fuel, tax = (_price(price[k]) for k in ("sell_price", "build_price", "oil_price", "tax"))
    if not base or round(build + fuel, 2) != tax or price.get("currency", "CNY") != "CNY":
        return None
    a, b, number = seg["dep_airport"], seg["arr_airport"], seg["marketing_flight_no"]
    if not (re.fullmatch("[A-Z]{3}", a) and re.fullmatch("[A-Z]{3}", b) and re.fullmatch(r"[A-Z0-9]{2}\d{3,4}", number)):
        return None
    dep, arr = (dt.datetime.strptime(seg[k], "%Y-%m-%d %H:%M:%S") for k in ("dep_time", "arr_time"))
    if dep.date().isoformat() != day or not 0 < (arr - dep).total_seconds() < 86400:
        return None
    row = {"number": number, "label": f"{number} {a}→{b} {dep:%H:%M}–{arr:%H:%M} 经济舱",
           "from_stop": a, "to_stop": b, "departure": dep.strftime("%H:%M"), "arrival": arr.strftime("%H:%M"),
           "arrival_day_offset": (arr.date() - dep.date()).days, "main_leg_min": int((arr - dep).total_seconds() // 60),
           "base_fare": base, "airport_fee": build, "fuel_surcharge": fuel,
           "hidden_cash_costs": {"ticket_fees": tax}}
    for side, field in (("from", "dep_term"), ("to", "arr_term")):
        if re.fullmatch(r"T\d+", str(seg.get(field, ""))):
            row[side + "_terminal"] = seg[field]
    return row


def search(origin: str, destination: str, day: str) -> list[dict]:
    src, dst = (CITY_META[c.removesuffix("市")][0] for c in (origin, destination))
    rows = []
    for item in _listing(src, dst, day):
        try:
            row = _offer(item, day)
            if row:
                rows.append(row)
        except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
            continue
    return rows
