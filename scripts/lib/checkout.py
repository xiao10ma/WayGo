"""Local, traveler-confirmed checkout totals. Never ingest screenshots, links or login data."""

from __future__ import annotations

import datetime as dt
import re
from decimal import Decimal

from .deeplinks import CITY_AIRPORTS, CITY_META
from .storage import now_iso

_PLATFORMS = {"ctrip": "携程", "fliggy": "飞猪", "meituan": "美团"}
_TRUE = {"type": "boolean", "enum": [True]}
_DAY = {"type": "string", "format": "date"}
_COUNT = {"type": "integer", "minimum": 1, "maximum": 9}
_PRICE = {"type": "number", "minimum": 0, "maximum": 1000000, "multipleOf": 0.01}
_TEXT = {"type": "string", "minLength": 1, "maxLength": 120}
_CLOCK = {"type": "string", "pattern": r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$"}
_COMMON = {
    "provider": {"type": "string", "enum": list(_PLATFORMS)},
    "destination": _TEXT, "start_date": _DAY, "adults": _COUNT,
    "currency": {"type": "string", "enum": ["CNY"]},
    "total": {**_PRICE, "minimum": 0.01, "description": "Final CNY total for the entire party including mandatory charges."},
    "all_in": _TRUE, "confirmed": _TRUE,
}
_FLIGHT = {
    "kind": {"type": "string", "enum": ["flight"]}, "origin": _TEXT,
    "number": {"type": "string", "pattern": "^[A-Z0-9]{2}[0-9]{1,4}[A-Z]?$"},
    "from_stop": {"type": "string", "description": "Origin airport IATA code"},
    "to_stop": {"type": "string", "description": "Destination airport IATA code"},
    "departure": _CLOCK, "arrival": _CLOCK, "nonstop": _TRUE,
    "cabin": {"type": "string", "enum": ["economy"]},
}
_HOTEL = {"kind": {"type": "string", "enum": ["hotel"]}, "end_date": _DAY, "rooms": _COUNT,
          "hotel": _TEXT, "room": _TEXT}
_BREAKDOWN = {"base_fare": _PRICE, "tax_total": _PRICE}
CHECKOUTS = {
    "type": "array", "minItems": 1, "maxItems": 12,
    "description": ("Local only. Use current checkout amounts explicitly confirmed by the traveler. "
                    "No estimates, search cards, screenshots, URLs or private data. Include all taxes, "
                    "mandatory fees and amounts due on site, for all rooms/nights or all adult tickets. "
                    "For a same-day nonstop economy flight provide both party base_fare and tax_total or neither."),
    "items": {"oneOf": [{"type": "object", "properties": {**_COMMON, **fields},
                         "required": [*_COMMON, *fields], "additionalProperties": False}
                        for fields in (_HOTEL, _FLIGHT, {**_FLIGHT, **_BREAKDOWN})]},
}


def _money(value):
    if type(value) not in (int, float) or not 0 <= value <= 1_000_000 or round(value, 2) != value:
        raise ValueError("结算金额须为人民币数字，最多两位小数。")
    return Decimal(str(value))


def _flight(item, request, total):
    if (item["origin"] != request.get("origin") or item["nonstop"] is not True or item["cabin"] != "economy"
            or not isinstance(item["number"], str) or not re.fullmatch(_FLIGHT["number"]["pattern"], item["number"])):
        raise ValueError("请核对出发城市、经济舱直飞条件和航班号。")
    a, b = item["from_stop"], item["to_stop"]
    for place, airport in (("origin", a), ("destination", b)):
        city = item[place].removesuffix("市")
        meta = CITY_META.get(city)
        if not meta or not meta[2] or airport not in CITY_AIRPORTS.get(city, (meta[0],)):
            raise ValueError("无法核对结算页机场与查询城市。")
    dep, arr = item["departure"], item["arrival"]
    if not all(isinstance(t, str) and re.fullmatch(_CLOCK["pattern"], t) for t in (dep, arr)) or arr <= dep:
        raise ValueError("仅支持当日抵达，请核对起降时间。")
    duration = dt.datetime.strptime(arr, "%H:%M") - dt.datetime.strptime(dep, "%H:%M")
    fare, tax = total, Decimal(0)
    evidence = {"total": float(total), "scope": "party", "tax_inclusive": True}
    if "base_fare" in item:
        fare, tax = _money(item["base_fare"]), _money(item["tax_total"])
        if not fare or fare + tax != total:
            raise ValueError("同一结算页全员票面价加税费与应付总额不一致。")
        evidence.update(base_fare=float(fare), tax_total=float(tax))
    return {"number": item["number"], "from_stop": a, "to_stop": b, "departure": dep, "arrival": arr,
            "arrival_day_offset": 0, "main_leg_min": int(duration.total_seconds() // 60),
            "label": f"{item['number']} {a}→{b} {dep}–{arr} 经济舱", "fee_evidence": evidence,
            "base_fare": float(fare), "hidden_cash_costs": {"ticket_fees": float(tax)}, "ticket_total": float(total)}


def _hotel(item, request, total):
    rooms = item["rooms"]
    if (type(rooms) is not int or rooms != request.get("rooms", 1) or item["end_date"] != request["end_date"]
            or not all(isinstance(s, str) and re.fullmatch(r"[\w·（）、(). +&，-]{1,120}", s) and s.strip()
                       and not re.search(r"\d{7,}|https?|验证码|订单号|待定|未知|起步|床型未定", s, re.I)
                       for s in (item["hotel"], item["room"]))):
        raise ValueError("请核对退房日、房数、酒店和具体房型，只提供公开名称。")
    nights = (dt.date.fromisoformat(item["end_date"]) - dt.date.fromisoformat(item["start_date"])).days
    return {"hotel": item["hotel"], "room": item["room"], "rooms": rooms, "check_in": item["start_date"],
            "check_out": item["end_date"], "adults_per_room": item["adults"] // rooms, "tax_inclusive": True,
            "label": f"{item['hotel']} {item['room']}（{item['adults']}成人，{rooms}间{nights}晚）",
            "base_fare": float(total), "price": float(total), "basis": "stay"}


def checkout_rows(request):
    if "checkouts" not in request:
        return []
    items = request["checkouts"]
    if not isinstance(items, list) or not 1 <= len(items) <= CHECKOUTS["maxItems"]:
        raise ValueError("一次可核对 1 至 12 条已确认的结算价。")
    kind = request.get("kind", "transport")
    expected = "flight" if kind == "transport" else kind
    rows = []
    for i, item in enumerate(items):
        if (not isinstance(item, dict) or expected not in ("flight", "hotel") or item.get("kind") != expected
                or not any(item.keys() == spec["properties"].keys() and expected in spec["properties"]["kind"]["enum"]
                           for spec in CHECKOUTS["items"]["oneOf"])
                or item["provider"] not in _COMMON["provider"]["enum"] or item["currency"] != "CNY"
                or item["confirmed"] is not True or item["all_in"] is not True or type(item["adults"]) is not int
                or item["adults"] != request.get("adults", 1) or item["start_date"] != request["start_date"]
                or item["destination"] != request["destination"]):
            raise ValueError("仅接收用户确认的同日期、地点、人数、全员含税费结算价，不接受个人信息。")
        total = _money(item["total"])
        if not total:
            raise ValueError("结算总额须大于零。")
        row = (_hotel if expected == "hotel" else _flight)(item, request, total)
        platform = item["provider"]
        rows.append({**row, "id": f"checkout:{platform}:{expected}:{item['start_date']}:{i}",
                     "mode": expected, "source": f"checkout/{platform}/{expected}", "platform": _PLATFORMS[platform],
                     "price_origin": "user_checkout", "adults": item["adults"], "price_scope": "party",
                     "currency": "CNY", "checked_at": now_iso(), "notes": "用户确认的结算页金额，未向平台复验。"})
    return rows
