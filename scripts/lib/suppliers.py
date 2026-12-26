"""Independent live search channels. Only comparable offers enter WayGo's rankings."""

from __future__ import annotations

import datetime as dt
import re
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from .deeplinks import CITY_AIRPORTS, CITY_META
from .storage import now_iso
from .supplier_mcp import SOURCE_ERRORS, call

_INVALID = (ValueError, TypeError, AttributeError, IndexError, KeyError, OverflowError)
_CHANNELS = {
    "kiwi": ("Kiwi.com", "kiwi.com", "/u/"),
    "routeanyday": ("RouteAnyDay", "routeanyday.com", "/go/"),
    "skiplagged": ("Skiplagged", "skiplagged.com", "/"),
    "onebooking": ("OneBookingOnline", "onebookingonline.com", "/hotel/"),
    "pilot": ("Pilot", "pilotplans.com", "/stays/"),
    "pricewin": ("PriceWin", "www.price.win", "/go/"),
}
_TRACKING = {"utm_source", "utm_medium", "utm_campaign", "utm_content"}
_LINK_FIELDS = {
    "onebooking": _TRACKING | {"check_in", "check_out", "adults", "rooms", "children", "cur", "aih", "ch", "dc", "cc"},
    "pilot": {"checkInDate", "checkOutDate", "currency", "rooms"},
    "skiplagged": _TRACKING | {"quantity", "quantityChild", "quantityInfantsLap", "quantityInfantsSeat",
                               "trip", "tripMeta", "fareClass"},
}


def _require(valid):
    if not valid:
        raise ValueError("Mismatched search result")


def _amount(value):
    _require(re.fullmatch(r"[0-9]{1,8}(?:\.[0-9]{1,2})?", str(value)) and float(value) > 0)
    return float(value)


def _label(value):
    _require(isinstance(value, str) and 0 < len(value.strip()) <= 160 and value.isprintable()
             and "://" not in value)
    return value.strip()


def _link(provider, value):
    _, host, prefix = _CHANNELS[provider]
    _require(isinstance(value, str) and len(value) <= 2048 and not re.search(r'[\s\\<>"]', value))
    p = urllib.parse.urlsplit(value)
    _require(p.scheme == "https" and p.netloc == host and p.path.startswith(prefix) and not p.fragment
             and '..' not in p.path)
    if provider in ("kiwi", "routeanyday", "pricewin"):
        _require(re.fullmatch(r"[a-zA-Z0-9_-]+", p.path[len(prefix):]) and not p.query)
    else:
        fields = urllib.parse.parse_qs(p.query, keep_blank_values=True)
        _require(fields.keys() <= _LINK_FIELDS[provider] and all(len(values) == 1 for values in fields.values()))
    return value


def _items(rows, parse, limit=20):
    """A malformed offer should not hide valid offers in the same response."""
    out = []
    for row in rows[:limit]:
        try:
            out.append(parse(row))
        except _INVALID:
            continue
    return out


@dataclass(frozen=True)
class _Search:
    origin: str
    destination: str
    start_date: str
    end_date: str
    adults: int

    @property
    def city(self):
        return CITY_META[self.destination][1].title()

    @property
    def codes(self):
        return CITY_META[self.origin][0], CITY_META[self.destination][0]

    @property
    def nights(self):
        return (dt.date.fromisoformat(self.end_date) - dt.date.fromisoformat(self.start_date)).days

    def leg(self, a, b, dep, arr, minutes):
        for city, code in zip((self.origin, self.destination), (a, b)):
            _require(code in CITY_AIRPORTS.get(city, (CITY_META[city][0],)))
        start, end = (dt.datetime.fromisoformat(t) for t in (dep, arr))
        _require(start.date().isoformat() == self.start_date and a != b and 0 < minutes < 1440
                 and (end - start).total_seconds() == minutes * 60)
        return {"from_stop": a, "to_stop": b, "departure": start.strftime("%H:%M"), "arrival": end.strftime("%H:%M"),
                "arrival_day_offset": (end.date() - start.date()).days, "main_leg_min": minutes}

    def flight(self, provider, number, leg, price, url):
        _require(re.fullmatch(r"[A-Z0-9]{2}[0-9]{1,4}[A-Z]?", number))
        a, b, dep, arr = (leg[k] for k in ("from_stop", "to_stop", "departure", "arrival"))
        return {**leg, "number": number, "mode": "flight", "source": provider + "/flight",
                "platform": _CHANNELS[provider][0], "currency": "CNY", "checked_at": now_iso(),
                "id": f"{provider}:flight:{self.start_date}:{number}:{a}:{b}:{dep}:{arr}",
                "label": f"{number} {a}→{b} {dep}–{arr} 经济舱", "url": _link(provider, url),
                "base_fare": _amount(price), "notes": "单人展示价，含税情况待核，不自动叠加机建燃油。"}

    def hotel(self, provider, name, price, url, basis, currency="CNY"):
        return {"platform": _CHANNELS[provider][0], "hotel": _label(name), "price": _amount(price),
                "currency": currency, "basis": basis, "check_in": self.start_date, "check_out": self.end_date,
                "adults": self.adults, "rooms": 1, "url": _link(provider, url), "checked_at": now_iso(),
                "tax_inclusive": None}


def _kiwi(q):
    src, dst = q.codes
    data = call("kiwi", "search-flight", flyFrom=src, flyTo=dst, cabinClass="M", currency="CNY", adults=1,
                departureDate=dt.date.fromisoformat(q.start_date).strftime("%d/%m/%Y"), max_sector_stopovers=0)
    _require(data["currency"] == "CNY" and data["passengers"] == {"adults": 1, "children": 0, "infants": 0})

    def parse(item):
        out = item["outbound"]
        seg, = out["segments"]
        _require(item["tripType"] == "oneway" and not item.get("inbound") and out["stops"] == 0
                 and seg["cabinClass"] == out["cabinClass"] == "Economy" and out["durationSeconds"] % 60 == 0
                 and all(out[k] == seg[k] for k in ("from", "to", "departureTime", "arrivalTime", "durationSeconds")))
        leg = q.leg(seg["from"], seg["to"], seg["departureTime"], seg["arrivalTime"], seg["durationSeconds"] // 60)
        row = q.flight("kiwi", seg["flightNumber"], leg, item["price"], item["bookingUrl"])
        row["seller"] = "Kiwi.com"
        return row

    return _items(data["itineraries"], parse)


def _route_flights(q):
    src, dst = q.codes
    data = call("routeanyday", "search_flights", origin=src, destination=dst, departure_date=q.start_date,
                cabin="economy", passengers={"adults": 1}, max_stops=0, market="CN", currency="CNY", sort="price", limit=8)
    _require(data["vertical"] == "flight" and data["currency"] == "CNY")

    def parse(item):
        seg, = item["legs"]
        _require(item["passengers"] == {"adults": 1} and item["stops"] == 0 and item["cabin"] == "economy"
                 and item["price_scope"] == "party" and item["price"]["currency"] == "CNY"
                 and item["departure_date"] == q.start_date and (item["origin"], item["destination"]) == (seg["from"], seg["to"]))
        leg = q.leg(seg["from"], seg["to"], seg["departure"], seg["arrival"], seg["duration_minutes"])
        row = q.flight("routeanyday", seg["flight_number"].replace(" ", ""), leg, item["price"]["amount"], item["booking_url"])
        return row, item.get("offer_id")

    offers = _items(data["results"], parse)
    if offers and offers[0][1]:
        # One bounded detail lookup. A comparison channel can resell a direct provider's offer.
        row, key = offers[0]
        try:
            detail = call("routeanyday", "get_offer_details", offer_id=key)
            if detail["offer_id"] == key and detail["vertical"] == "flight":
                for offer in detail["quotes"]:
                    if (offer.get("price_scope") == "party" and offer.get("price", {}).get("currency") == "CNY"
                            and _amount(offer["price"]["amount"]) == row["base_fare"]):
                        row["seller"] = _label(offer["seller"])
                        break
        except SOURCE_ERRORS:
            pass
    return [row for row, _ in offers]


def _route_hotels(q):
    data = call("routeanyday", "search_hotels", location=q.city + ", China", check_in=q.start_date,
                check_out=q.end_date, guests={"adults": q.adults}, sort="price", market="CN", currency="CNY", limit=6)
    _require(data["vertical"] == "hotel" and data["currency"] == "CNY")

    def parse(item):
        _require((item["check_in"], item["check_out"], item["nights"]) == (q.start_date, q.end_date, q.nights)
                 and item["guests"] == {"adults": q.adults} and item["property_type"] == "hotel"
                 and item["price_scope"] == "entire_stay" and item["price"]["currency"] == "CNY")
        # This feed has no hotel city field. Cross-check the city on its offer identifier.
        _require(CITY_META[q.destination][0] in item["offer_id"].split("_")
                 and item["booking_url"].endswith("/" + item["offer_id"]))
        return q.hotel("routeanyday", item["name"], item["price"]["amount"], item["booking_url"], "stay")

    return _items(data["results"], parse)


def _onebooking(q):
    stay = dict(check_in=q.start_date, check_out=q.end_date, adults=q.adults, rooms=1, currency="CNY")
    data = call("onebooking", "search_hotels", destination=q.city, country="CN", sort="price", limit=6, **stay)

    def check(response):
        occ = response["occupancy"]
        _require((response["check_in"], response["check_out"], response["nights"]) == (q.start_date, q.end_date, q.nights)
                 and response["currency"] == "CNY" and (occ["adults"], occ["children"], occ["rooms"]) == (q.adults, 0, 1))

    check(data)
    _require(data["country"] == "CN" and data["destination"].casefold() == q.city.casefold()
             and not data.get("ambiguous_destination"))

    def parse(item, name, hotel_url=None):
        price = item["price"]["total"]
        _require(price["currency"] == item["currency"] == "CNY" and price["amount"] == item["total_price"])
        # Keep the dated hotel link, never the room selection token or expiring deep link.
        row = q.hotel("onebooking", name, price["amount"], hotel_url or item["booking_url"], "stay")
        params = urllib.parse.parse_qs(urllib.parse.urlsplit(row["url"]).query)
        for k, v in (("check_in", q.start_date), ("check_out", q.end_date), ("adults", str(q.adults)),
                     ("rooms", "1"), ("cur", "CNY")):
            _require(params.get(k) == [v])
        return row

    def listing(item):
        _require(type(item["hotel_id"]) in (int, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,80}", str(item["hotel_id"]))
                 and item["country_code"] == "CN" and item["city"].casefold() == q.city.casefold()
                 and item["cheapest_offer_summary"].get("on_request") is False)
        # The top-level city can echo the query even for hotels in a different province.
        # Require independent location evidence when the nested property record is present.
        if "hotel" in item:
            h = item["hotel"]
            evidence = " ".join(str(x or "") for x in (item["name"], h.get("address"), h.get("name")))
            _require(q.destination in evidence or re.search(rf"\b{re.escape(q.city)}\b", evidence, re.I))
            if h.get("address") and re.search(r"\b(?:China|CN)\b", h["address"], re.I):
                _require(q.destination in h["address"] or q.city.casefold() in h["address"].casefold())
        return parse(item, item["name"]), item["hotel_id"]

    matches = _items(data["results"], listing)
    if not matches:
        return []
    def detail(first, hotel_id):
        rates = call("onebooking", "get_hotel_offers", hotel_id=hotel_id, **stay)
        check(rates)
        _require(rates["hotel"]["hotel_id"] == hotel_id and rates.get("available", True) is True
                 and rates.get("live_prices", "ok") == "ok")

        def room(item):
            unit, = item["rooms"]
            stock = item["availability"]
            left = stock.get("rooms_left")
            _require(stock["status"] in ("available", "limited"))
            if stock["status"] == "limited" or left is not None:
                _require(type(left) is int and left > 0)
            _require(item["hotel_id"] == hotel_id and item["on_request"] is False
                     and unit["adults"] == q.adults and unit["children"] == 0)
            row = parse(item, first["hotel"], first["url"])
            price = item["price"]
            if (price.get("taxes_included") is True and price.get("fees_included") is True
                    and price.get("extra_charges") == []):
                row["tax_inclusive"] = True
            return {**row, "hotel_id": hotel_id, "link_scope": "hotel", "room": _label(unit["room_name"]),
                    "meal": _label(item["meal_plan"]), "cancellation": _label(item["cancellation"]["kind"])}

        rooms = sorted(_items(rates["offers"], room), key=lambda r: r["price"])
        # Do not let a cheap rate with unknown fees hide a complete rate for the same stay.
        choices = {}
        for r in rooms:
            choices.setdefault((r["tax_inclusive"], r["room"], r["meal"], r["cancellation"]), r)
        return list(choices.values()) or [first]

    # Resolve at most three properties. Keep the original dated listing if detail fails.
    rows = []
    unique = {}
    for row, hotel_id in matches:
        unique.setdefault(hotel_id, row)
    with ThreadPoolExecutor(max_workers=3) as pool:
        jobs = {key: pool.submit(detail, row, key) for key, row in list(unique.items())[:3]}
        for key, first in unique.items():
            try:
                rows.extend(jobs[key].result() if key in jobs else [first])
            except SOURCE_ERRORS:
                rows.append(first)
    return sorted(rows, key=lambda r: r["price"])


def _pilot(q):
    data = call("pilot", "search_hotels", location=q.city + ", China", check_in=q.start_date, check_out=q.end_date,
                guests=q.adults, rooms=1, currency="CNY", guest_nationality="CN", limit=6)

    def parse(item):
        _require(item["country"].upper() == "CN" and item["city"].casefold() == q.city.casefold()
                 and item["currency"] == data["currency"] == "CNY")
        row = q.hotel("pilot", item["name"], item["price"], item["url"], "display")
        params = urllib.parse.parse_qs(urllib.parse.urlsplit(row["url"]).query)
        _require(params.get("checkInDate") == [q.start_date] and params.get("checkOutDate") == [q.end_date]
                 and params.get("rooms") == ["1"] and params.get("currency") == ["CNY"])
        return {**row, "guest_nationality": "CN", "notes": "按中国籍住客试查，标价口径待核，不乘晚数。"}

    return _items(data["hotels"], parse)


def _skip_flights(q):
    src, dst = q.codes
    data = call("skiplagged", "sk_flights_search", origin=src, destination=dst, departureDate=q.start_date,
                adults=1, includeHiddenCity=False, includeVirtualInterlining=False, maxStops="none",
                fareClass="economy", currency="CNY", sort="price", limit=6)
    _require(data["pricing"]["currency"] == "CNY" and
             urllib.parse.urlsplit(data["searchUrl"]).path == f"/flights/{src}/{dst}/{q.start_date}")

    def parse(item):
        attrs = set(item["attributes"])
        _require("standard" in attrs and attrs <= {"standard", "nonstop"} and item["layovers"] == 0
                 and item["price"]["currency"] == "CNY")
        a, b = item["departure"], item["arrival"]
        duration = re.fullmatch(r"([0-9]+)h(?: ([0-9]+)m)?", item["duration"])
        leg = q.leg(a["airport"], b["airport"], a["dateTime"], b["dateTime"],
                    int(duration[1]) * 60 + int(duration[2] or 0))
        url = _link("skiplagged", item["deepLink"])
        p = urllib.parse.urlsplit(url)
        params = urllib.parse.parse_qs(p.query)
        _require(p.path == "/flights/view/start" and params.get("quantity") == ["1"]
                 and all(params.get(k) == ["0"] for k in ("quantityChild", "quantityInfantsLap", "quantityInfantsSeat")))
        return {**leg, "platform": "Skiplagged", "airline": _label(item["airlines"]),
                "price": _amount(item["price"]["amount"]), "currency": "CNY", "approximate": True,
                "basis": "ticket", "tax_inclusive": None, "url": url, "checked_at": now_iso()}

    return _items(data["flights"], parse)


def _skip_hotels(q):
    data = call("skiplagged", "sk_hotels_search", city=q.city, checkin=q.start_date, checkout=q.end_date,
                numAdults=q.adults, numRooms=1, currency="CNY", limit=6)
    path = urllib.parse.urlsplit(data["searchUrl"]).path
    suffix = f"/{q.start_date}/{q.end_date}"
    _require(data["pricing"]["currency"] == "CNY" and path.endswith(f"/{q.city.lower()}-china-hotels" + suffix))

    def parse(item):
        row = q.hotel("skiplagged", item["name"], item["price"]["amount"], item["deepLink"], "night")
        path = urllib.parse.urlsplit(row["url"]).path
        _require(item["price"]["currency"] == "CNY" and path.startswith("/hotel/") and path.endswith(suffix))
        return {**row, "approximate": True}

    return _items(data["results"], parse)


def _pricewin(q):
    """The session identifier is only used to finish this one read. No interaction or booking tools."""
    air = not q.end_date
    if air:
        src, dst = (CITY_AIRPORTS.get(city, (CITY_META[city][0],))[0] for city in (q.origin, q.destination))
        args = dict(origin=src, destination=dst, departureDate=q.start_date, cabin="economy")
        start, poll = "search_flights_live", "poll_flight_results"
    else:
        args = dict(city=q.city, checkIn=q.start_date, checkOut=q.end_date, rooms=1)
        start, poll = "search_hotels_live", "poll_search_results"
    data = call("pricewin", start, adults=q.adults, language="zh", **args)
    _require(data["adults"] == q.adults and all(data.get(k) == v for k, v in args.items()))
    for delay in (5, 6, 6):
        if data["status"] in ("completed", "failed"):
            break
        key = data["sessionId"]
        _require(isinstance(key, str) and 0 < len(key) <= 150)
        time.sleep(delay)
        result = call("pricewin", poll, sessionId=key, limit=6, **({} if air else {"nights": q.nights}))
        data = {"sessionId": key, **result}
        _require(data.get("sessionId", key) == key)
    if data["status"] not in ("completed", "failed"):
        raise TimeoutError
    _require(data["status"] == "completed")
    if air:
        _require(data["tripType"] == "one_way" and data["adults"] == 1 and not data.get("returnFlights")
                 and all(data.get(k) == v for k, v in args.items()))

        def fare(item):
            a, b = item["departure"], item["arrival"]
            _require(item["stops"] == 0 and item["cabin"] == "economy" and (a["airport"], b["airport"]) == (src, dst))
            leg = q.leg(src, dst, a["date"] + "T" + a["time"], b["date"] + "T" + b["time"], item["duration"])
            number = item["airlineCode"] + str(item["flightNumber"])
            _require(re.fullmatch(r"[A-Z0-9]{2}[0-9]{1,4}", number))

            def seller(o):
                _require(o["currency"] in ("CNY", "USD") and o["price"] == o["pricePerTraveler"])
                return {"seller": _label(o["agent"]), "price": _amount(o["price"]), "currency": o["currency"],
                        "url": _link("pricewin", o["bookingUrl"])}

            offers = _items(item["offers"], seller)
            _require(offers)
            return {**leg, "platform": "PriceWin", "number": number, "basis": "ticket", "tax_inclusive": None,
                    "offers": offers[:4], "checked_at": now_iso()}

        return _items(data["outboundFlights"], fare)
    context = data["comparisonContext"]
    _require(context["priceBasis"] == "whole_stay_all_rooms" and context["adults"] == q.adults
             and context["rooms"] == 1 and not context["childAges"] and data["nights"] == q.nights
             and (data["city"], data["checkIn"], data["checkOut"]) == (q.city, q.start_date, q.end_date))

    def stay(item):
        _require(q.city.casefold() in item["location"].casefold())

        def seller(pair):
            name, o = pair
            _require(o["currency"] in ("CNY", "USD"))
            return {"seller": _label(name), "price": _amount(o["price"]), "currency": o["currency"],
                    "url": _link("pricewin", o["url"])}

        offers = _items(list(item["prices"].items()), seller)
        _require(offers)
        return {"platform": "PriceWin", "hotel": _label(item["name"]), "basis": "stay_from", "offers": offers[:4],
                "adults": q.adults, "rooms": 1, "tax_inclusive": None, "checked_at": now_iso()}

    return _items(data["hotels"], stay)


_SEARCH = {
    "kiwi": {"flight": _kiwi},
    "routeanyday": {"flight": _route_flights, "hotel": _route_hotels},
    "onebooking": {"hotel": _onebooking},
    "pilot": {"hotel": _pilot},
    "skiplagged": {"flight": _skip_flights, "hotel": _skip_hotels},
    "pricewin": {"flight": _pricewin, "hotel": _pricewin},
}
SUPPLIERS = {name: frozenset(handlers) for name, handlers in _SEARCH.items()}


def supplier_search(provider, kind, *, origin, destination, start_date, end_date, adults):
    q = _Search(origin.removesuffix("市"), destination.removesuffix("市"), start_date, end_date, adults)
    cities = (q.origin, q.destination) if kind == "flight" else (q.destination,)
    if any(c not in CITY_META or not CITY_META[c][2] or c == "香港" for c in cities):
        return {"status": "unsupported_city", "quotes": []}
    try:
        rows = _SEARCH[provider][kind](q)
    except PermissionError:
        return {"status": "authorization_required", "quotes": []}
    except BlockingIOError:
        return {"status": "rate_limited", "quotes": []}
    except TimeoutError:
        return {"status": "timeout", "quotes": []}
    except SOURCE_ERRORS:
        return {"status": "unavailable", "quotes": []}
    if not rows:
        return {"status": "no_matching_price", "quotes": []}
    if kind == "flight" and provider in ("kiwi", "routeanyday"):
        chosen = {}
        for row in sorted(rows, key=lambda r: r["base_fare"]):
            chosen.setdefault(row["id"], row)
        return {"status": "quoted", "quotes": list(chosen.values())}
    if provider == "onebooking":
        quotes = []
        for offer in rows:
            if offer["tax_inclusive"] is True:
                key = ":".join(str(offer[k]) for k in ("hotel_id", "room", "meal", "cancellation"))
                quotes.append({**offer, "mode": "hotel", "source": "onebooking/hotel", "base_fare": offer["price"],
                               "label": f"{offer['hotel']} {offer['room']}（{q.adults}成人，1间{q.nights}晚）",
                               "id": f"onebooking:hotel:{q.start_date}:{q.end_date}:{q.adults}:{key}"})
        if quotes:
            return {"status": "quoted", "quotes": quotes,
                    "market_offers": [r for r in rows if r["tax_inclusive"] is not True][:3]}
    return {"status": "reference_prices", "quotes": [], "market_offers": rows[:3]}
