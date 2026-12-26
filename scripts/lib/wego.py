"""Read-only client for Wego's public, stateless flight and hotel MCP tools."""

from __future__ import annotations

import datetime as dt
import http.client
import json
import math
import re
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from .deeplinks import CITY_META, generate_links
from .pricing import save_live_quotes
from .storage import load_trip, now_iso

_ENDPOINT = "https://mcp.wego.com/public-app/v1/mcp"
_MAX_BYTES = 2 * 1024 * 1024


def _call(tool: str, **args: Any) -> dict[str, Any]:
    """Wego supports single POST requests. Ignore display text and consume structured data only."""
    msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}}
    req = urllib.request.Request(_ENDPOINT, data=json.dumps(msg).encode(), headers={
        "Content-Type": "application/json", "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": "2025-11-25", "User-Agent": "WayGo/1.0",
    })
    with urllib.request.urlopen(req, timeout=10) as response:
        raw = response.read(_MAX_BYTES + 1)
        if len(raw) > _MAX_BYTES:
            raise ValueError("Wego response too large")
        if response.headers.get_content_type() == "text/event-stream":
            raw = b"\n".join(line[5:].lstrip() for line in raw.splitlines() if line.startswith(b"data:"))
    reply = json.loads(raw)
    if reply["id"] != 1 or "error" in reply or reply["result"].get("isError"):
        raise ValueError("Wego tool failed")
    data = reply["result"]["structuredContent"]
    if not isinstance(data, dict):
        raise ValueError("Expected structured search data")
    return data


def _city_code(city: str) -> str:
    # Chinese city names often produce no matches. Verify the local IATA mapping with Wego.
    query = CITY_META.get(city.removesuffix("市"), (city,))[0]
    rows = _call("places_find_location", query=query, types=["city"], pageSize=5, locale="zh")["results"]
    matches = {
        r["cityCode"] for r in rows if r.get("type") == "city"
        and (r.get("cityCode") == query.upper() or r.get("name", "").casefold() == query.casefold())
    }
    if len(matches) != 1 or not re.fullmatch(r"[A-Z]{3}", next(iter(matches))):
        raise ValueError("Ambiguous or unknown city")
    return matches.pop()


def _search(tool: str, query: dict[str, Any], limit: int) -> dict[str, Any]:
    options = {"currencyCode": "CNY", "siteCode": "CN", "locale": "zh", "sorting": "price_asc"}
    if tool == "flights_search":
        options.update(pageSize=limit, filters={"stops": [0]})
    else:
        options["pagination"] = {"perPage": limit}
    result = _call(tool, **query, **options)
    search_id = result.get("searchId") or result.get("search", {}).get("id")
    deadline = time.monotonic() + 45
    for _ in range(3):
        if result["status"] == "complete":
            break
        if result["status"] not in ("created", "incomplete") or not search_id:
            raise ValueError("Unexpected search status")
        delay = float(result["pollAgainInSeconds"])
        if not math.isfinite(delay) or delay < 0 or time.monotonic() + delay > deadline:
            break
        time.sleep(delay)
        result = _call(tool, searchId=search_id, **options)
        if (result.get("searchId") or result["search"]["id"]) != search_id:
            raise ValueError("Search changed while polling")
    if result["status"] not in ("complete", "incomplete"):
        raise ValueError("No results yet")
    return result


def _price(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value) and value > 0


def _url(value: str) -> str:
    url = urllib.parse.urlsplit(value)
    if url.scheme != "https" or url.hostname not in ("www.wego.cn", "www.wego.com", "handoff.wego.com"):
        raise ValueError("Unexpected Wego link")
    return value


def _fare_detail(search_id: str, trip_id: str, quote: dict, start: str) -> dict:
    """Match a single published flight and keep explicit full-party, fee-inclusive offers."""
    try:
        data = _call("flights_get_trip", searchId=search_id, tripId=trip_id, currencyCode="CNY", locale="zh")
        leg = data["outbound"]
        seg, = leg["segments"]
        number = seg["flightNumber"]
        dep, arr = (dt.datetime.fromisoformat(seg[k].replace("Z", "+00:00")) for k in ("departsAt", "arrivesAt"))
        if (data["tripId"] != trip_id or data.get("inbound") or leg["stops"] != 0 or seg["transportType"] != "FLIGHT"
                or (seg["from"], seg["to"]) != (quote["from_stop"], quote["to_stop"])
                or dep.date().isoformat() != start or dep.strftime("%H:%M") != quote["departure"]
                or arr.strftime("%H:%M") != quote["arrival"] or (arr.date() - dep.date()).days != quote["arrival_day_offset"]
                or not re.fullmatch(r"[A-Z0-9]{2}\d{1,4}[A-Z]?", number)):
            return quote
        sellers = {}
        for fare in data["fares"]:
            price = fare.get("price") or {}
            seller = fare.get("providerName")
            if (price.get("includesFees") is not True or price.get("scope") != "party"
                    or price.get("currency") != "CNY" or not _price(price.get("total"))
                    or not isinstance(seller, str) or not 0 < len(seller.strip()) <= 80):
                continue
            if seller not in sellers or sellers[seller]["total"] > price["total"]:
                sellers[seller] = {"seller": seller, "total": price["total"],
                                   "refundable": fare.get("refundable") if type(fare.get("refundable")) is bool else None}
        offers = sorted(sellers.values(), key=lambda x: x["total"])
        if offers:
            return {**quote, "number": number, "label": number + " " + quote["label"],
                    "base_fare": offers[0]["total"], "hidden_cash_costs": {"ticket_fees": 0},
                    "seller": offers[0]["seller"], "seller_offers": offers[:5], "seller_count": len(offers),
                    "notes": f"{start} Wego 明确含费的单人报价，行李额及退改以销售方为准"}
    except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError, AttributeError, OverflowError):
        pass
    return quote


def _flights(origin: str, dest: str, start: str, limit: int) -> tuple[dict, str, list]:
    src, dst = _city_code(origin), _city_code(dest)
    data = _search("flights_search", {"newSearch": {
        "from": src, "to": dst, "fromDate": start, "adultsCount": 1, "cabinClass": "economy",
    }}, limit)
    search = data["search"]
    leg, = search["legs"]
    if (leg["departureCityCode"], leg["arrivalCityCode"], leg["date"]) != (src, dst, start):
        raise ValueError("Mismatched flight search")
    url = _url(search["resultUrl"])
    quotes = []
    details = {}
    for trip in data["trips"]:
        price = trip.get("pricePerPerson")
        if trip.get("currencySymbol") != "CNY" or not _price(price) or len(trip["legs"]) != 1:
            continue
        flight = trip["legs"][0]
        if flight["stopsCount"] != 0 or not _price(flight["durationMinutes"]):
            continue
        a, b = flight["departureAirportCode"], flight["arrivalAirportCode"]
        dep, arr = flight["departureTime"], flight["arrivalTime"]
        offset = flight.get("dayOffset", 0)
        arrival = f"{arr} (+{offset}天)" if offset else arr
        quotes.append({
            "id": f"wego:flight:{start}:{a}:{b}:{flight['airlineCode']}:{dep}:{arr}",
            "label": f"{flight['airlineName']} {a}→{b} {dep}–{arrival}",
            "base_fare": price, "from_stop": a, "to_stop": b, "main_leg_min": flight["durationMinutes"],
            "departure": dep, "arrival": arr, "arrival_day_offset": offset,
            "notes": f"{start} 单人直飞经济舱，起降时间为当地时间，行李额需复核",
        })
        if trip.get("taxInclusive") is True:
            quotes[-1]["hidden_cash_costs"] = {"ticket_fees": 0}
        if data["status"] == "complete" and trip.get("tripId") and len(details) < 5:
            details[len(quotes) - 1] = trip["tripId"]
    if details:
        with ThreadPoolExecutor(max_workers=3) as pool:
            jobs = {i: pool.submit(_fare_detail, search["id"], tid, quotes[i], start) for i, tid in details.items()}
            for i, job in jobs.items():
                quotes[i] = job.result()
    return data, url, quotes


def _hotels(dest: str, start: str, end: str, adults: int, limit: int) -> tuple[dict, str, list]:
    code = _city_code(dest)
    nights = (dt.date.fromisoformat(end) - dt.date.fromisoformat(start)).days
    data = _search("hotels_search", {
        "citySearch": {"cityCode": code}, "checkIn": start, "checkOut": end,
        "rooms": [{"adultsCount": adults, "childrenCount": 0}],
    }, limit)
    s = data["search"]
    if (s["city"]["code"], s["checkIn"], s["checkOut"], s["roomsCount"], s["guestsCount"]) != (
        code, start, end, 1, adults
    ):
        raise ValueError("Mismatched hotel search")
    url = _url(_call("hotels_get_search_link", cityCode=code, checkIn=start, checkOut=end,
                     adults=adults, rooms=1, siteCode="CN")["searchUrl"])
    quotes = []
    for hotel in data["hotels"]:
        rate = hotel.get("price") or {}
        nightly = rate.get("amountPerNight")
        if hotel.get("currencyCode") != "CNY" or not _price(nightly) or rate.get("taxInclusive") is not True:
            continue
        quotes.append({
            "id": f"wego:hotel:{code}:{hotel['id']}:{start}:{end}:{adults}",
            "hotel": hotel["name"], "basis": "nightly_projection",
            "label": f"{hotel['name']}（{adults}成人，1间{nights}晚）",
            "base_fare": round(nightly * nights, 2), "nightly_cny": nightly, "nights": nights,
            "district": hotel.get("districtName", ""), "property_type": hotel.get("propertyType", ""),
            "notes": f"{start} 至 {end}，含税每晚 ¥{nightly}，全程按晚数折算，房型及到店费用需复核",
        })
    return data, url, quotes


def wego_quotes(
    kind: str, *, trip_id: str = "", origin: str = "", destination: str = "",
    start_date: str = "", end_date: str = "", adults: int = 1, limit: int = 5, save: bool = False,
) -> dict[str, Any]:
    """Search one category at a time. Never send traveler names, contacts or credentials."""
    if kind not in ("flight", "hotel") or type(limit) is not int or not 1 <= limit <= 20:
        raise ValueError("请选择机票或住宿，返回条数须为 1 到 20 的整数。")
    if type(adults) is not int or adults not in (1, 2) or (kind == "flight" and adults != 1):
        raise ValueError("机票按单人查询，住宿支持一间房 1 到 2 位成人。")
    if type(save) is not bool or (save and not trip_id) or not isinstance(trip_id, str):
        raise ValueError("保存需要有效的 trip_id 和布尔值 save。")
    if trip_id:
        if origin or destination or start_date or end_date:
            raise ValueError("请使用已存行程或单独指定地点与日期。")
        trip = load_trip(trip_id)
        origin, destination = trip["origin"], trip["destination"]
        start_date, end_date = trip["start_date"], trip["end_date"]
    elif (kind == "flight" and end_date) or (kind == "hotel" and origin):
        raise ValueError("直飞仅查单程，酒店只需目的地和入住、退房日期。")
    cities = [destination, origin] if kind == "flight" else [destination]
    if not all(isinstance(c, str) and c.strip() for c in cities):
        raise ValueError("请提供城市名称或城市三字码。")
    if not isinstance(start_date, str) or not isinstance(end_date, str):
        raise ValueError("请提供 YYYY-MM-DD 格式的日期。")
    start = dt.date.fromisoformat(start_date)
    if start < dt.date.today() or (kind == "hotel" and dt.date.fromisoformat(end_date) <= start):
        raise ValueError("日期不能早于今天，退房日期须晚于入住日期。")
    source = f"wego/{kind}"
    result = {"ok": False, "source": source, "origin": origin, "destination": destination,
              "depart_date": start_date, "saved": False}
    if kind == "hotel":
        result.update(check_out=end_date, adults=adults)
    try:
        if kind == "flight":
            data, url, rows = _flights(origin.strip(), destination.strip(), start_date, limit)
        else:
            data, url, rows = _hotels(destination.strip(), start_date, end_date, adults, limit)
    except (OSError, http.client.HTTPException, ValueError, IndexError, KeyError, AttributeError, TypeError, OverflowError):
        links = generate_links(origin or destination, destination, start_date, end_date if kind == "hotel" else "",
                               scope=trip["scope"] if trip_id else "domestic", adults=adults, lookup_stations=False)
        return {**result, "error": "Wego 查询失败或城市、日期未能核实，请检查城市三字码或打开链接核价。",
                "links": links["hotels" if kind == "hotel" else "transport"]}
    checked = now_iso()
    complete = data["status"] == "complete"
    quotes = {}
    for item in sorted(rows, key=lambda q: q["base_fare"]):
        item.update(source=source, mode=kind, platform="Wego", checked_at=checked, url=url, currency="CNY")
        quotes.setdefault(item["id"], item)
    items = list(quotes.values())[:limit]
    snapshot = [{"key": q["id"], "price": q["base_fare"], "platform": "Wego"} for q in items]
    result.update(ok=True, complete=complete, checked_at=checked, url=url, count=len(items),
                  quotes=items, price_snapshot=snapshot if complete else [])
    if not complete:
        result["message"] = "供应商仍在返回价格，仅展示部分结果，未更新存档。"
    elif not items:
        result["message"] = "未查到符合条件的人民币报价，未更新存档。"
    elif save:
        save_live_quotes(trip, source, items)
        result["saved"] = True
    return result
