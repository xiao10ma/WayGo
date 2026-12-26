"""Build comparable cost scenarios without turning estimates into confirmed fares."""

from __future__ import annotations

import math
from decimal import Decimal
from collections import Counter

from .fare_rules import HANGZHOU_METRO_SOURCES, metro_pair, metro_reference, stop_key
from .pricing import evaluate_quote

_NUMBER = {"type": "number", "minimum": 0, "maximum": 1000000}
ESTIMATE_SOURCE = {"type": "string", "enum": ["amap", "baidu_maps", "didi", "other"],
                   "description": "Caller-reported source of a CNY estimate. Never implies a verified payment."}
_TRANSFER = {"cash": _NUMBER, "minutes": _NUMBER, "buffer_min": _NUMBER, "estimated": {"type": "boolean"},
             "estimate_source": ESTIMATE_SOURCE,
             "scope": {"type": "string", "enum": ["per_person", "party"], "default": "per_person"}}
_FEES = {"airport_fee": _NUMBER, "fuel_surcharge": _NUMBER, "included": {"type": "boolean", "enum": [True]}}
COST_FIELDS = {
    "transfers": {
        "type": "object", "description": "Per station or IATA code, CNY/person unless scope=party. Replaces metro defaults.",
        "additionalProperties": {"type": "object", "properties": _TRANSFER, "required": ["cash"],
                                 "additionalProperties": False},
    },
    "flight_fees": {
        "type": "object", "description": "Only exact fees supplied by the user, keyed by quote ID (unique flight number accepted). Never infer. Use included=true "
                                       "or supply both airport_fee and fuel_surcharge in CNY.",
        "additionalProperties": {"type": "object", "properties": _FEES, "additionalProperties": False,
                                 "oneOf": [{"required": ["included"]}, {"required": ["airport_fee", "fuel_surcharge"]}]},
    },
}


def validate_estimate(values: dict) -> None:
    if "estimate_source" not in values:
        return
    if (values["estimate_source"] not in ESTIMATE_SOURCE["enum"] or values.get("estimated", True) is not True
            or type(values.get("cash")) not in (int, float) or values["cash"] <= 0):
        raise ValueError("外部估价须有明确来源和正数金额，不能标为已确认支出。")


def validate_costs(request: dict, kind: str) -> None:
    for field in COST_FIELDS:
        items = request.get(field, {})
        if not isinstance(items, dict) or (items and (kind == "hotel" or (field == "flight_fees" and kind == "train"))):
            raise ValueError("请按站点提供交通接驳，按航班号或报价 ID 提供机建燃油费。")
        for key, values in items.items():
            if not isinstance(key, str) or not key.strip() or not isinstance(values, dict):
                raise ValueError("费用须按站点、航班号或报价 ID 分组。")
            if field == "transfers":
                validate_estimate(values)
                if values.get("estimate_source") == "didi" and values.get("scope") != "party":
                    raise ValueError("滴滴接驳费请用 scope=party 填全员所需车辆的合计估价。")
                if ("cash" not in values or values.keys() - _TRANSFER.keys()
                        or type(values.get("estimated", False)) is not bool
                        or values.get("scope", "per_person") not in ("per_person", "party")):
                    raise ValueError("请提供接驳费 cash，默认每人，整车总价用 scope=party。")
            elif values.keys() == {"included"} and values["included"] is True:
                continue
            elif values.keys() != {"airport_fee", "fuel_surcharge"}:
                raise ValueError("请确认已含税费 included=true，或同时提供机建费和燃油费。")
            for name, amount in values.items():
                if name in ("estimated", "scope", "estimate_source"):
                    continue
                if (type(amount) not in (int, float) or not 0 <= amount <= _NUMBER["maximum"]
                        or not math.isfinite(amount) or round(amount, 2) != amount):
                    raise ValueError("接驳、机建燃油及耗时须为非负数字，最多两位小数。")


def valid_transport_price(q, adults):
    """Drop inconsistent supplier rows before routing or ranking, keeping unknown tax distinct from zero."""
    def money(value):
        if type(value) not in (int, float) or not 0 <= value <= 1_000_000 or round(value, 2) != value:
            raise ValueError
        return Decimal(str(value))

    try:
        if (not isinstance(q, dict) or q.get("currency", "CNY") != "CNY" or q.get("approximate")
                or q.get("mode") not in ("train", "flight") or q.get("adults", 1) != adults
                or adults > 1 and q.get("price_scope") != "party"):
            return False
        fare = money(q["base_fare"])
        if not fare or ("unit_fare" in q and money(q["unit_fare"]) * adults != fare):
            return False
        costs = q.get("hidden_cash_costs") or {}
        fee = costs.get("ticket_fees", 0 if q["mode"] == "train" else None)
        if fee is not None:
            fee = money(fee)
        if "airport_fee" in q and "fuel_surcharge" in q:
            if fee != money(q["airport_fee"]) + money(q["fuel_surcharge"]):
                return False
        for field in ("origin_transfer", "dest_transfer"):
            if costs.get(field) is not None:
                money(costs[field])
        return "ticket_total" not in q or (fee is not None and money(q["ticket_total"]) == fare + fee)
    except (KeyError, ValueError, TypeError, AttributeError):
        return False


def _flight_cost(q, cash, entry):
    """A confirmed zero is different from an absent fee. Never add to an inclusive fare."""
    confirmed = cash.get("ticket_fees")
    if confirmed is not None and q.get("price_origin") == "user_checkout":
        return {"fee_basis": "checkout", "fee_source": q["source"]}
    if confirmed is not None and "airport_fee" in q and "fuel_surcharge" in q:
        return {"fee_basis": "provider", "fee_source": q["source"], "airport_fee": q["airport_fee"], "fuel_surcharge": q["fuel_surcharge"]}
    if confirmed is not None:
        return {"fee_basis": "included" if confirmed == 0 else "provider", "fee_source": q["source"]}
    if entry:
        if entry.get("included"):
            cash["ticket_fees"] = 0
            return {"fee_basis": "included", "fee_source": "request"}
        cash["ticket_fees"] = round(entry["airport_fee"] + entry["fuel_surcharge"], 2)
        return {"fee_basis": "provided", "fee_source": "request", **entry}
    return {"fee_basis": "unknown", "fee_source": None}


def _cost(q: dict, cities: tuple, request: dict, entry: dict | None) -> dict:
    transfers = request.get("transfers", {})
    adults = request.get("adults", 1)
    cash = dict(q.get("hidden_cash_costs") or {})
    is_flight = q["mode"] == "flight"
    missing, refs, legs, evidence = [], {}, {}, {}
    estimated, reported = [], {}
    for (stop, side, clock), city in zip((("from_stop", "origin", "departure"), ("to_stop", "dest", "arrival")), cities):
        raw = q.get(stop, "")
        key = stop_key(raw, city, is_flight)
        field = side + "_transfer"
        leg = transfers.get(raw, transfers.get(key))
        if leg and leg.get("scope", "per_person") == "per_person":
            leg = {**leg, "cash": round(leg["cash"] * adults, 2)}
        if not leg:
            leg = q.get("access", {}).get(stop.split("_")[0])
        personal = "origin_place" if side == "origin" else "destination_place"
        if leg:
            legs[raw] = leg
            cash[field] = leg["cash"]
            if leg.get("estimate_source"):
                reported[field] = leg["estimate_source"]
            if (leg.get("estimated") or field in reported) and leg["cash"] is not None:
                estimated.append(field)
        elif (cash.get(field) is None and not transfers
              and (personal not in request or metro_pair(city, request[personal], key))
              and request.get("transfer_mode") != "taxi" and ("access" not in q or request.get("map_provider") == "open")):
            terminal = q.get(stop.replace("_stop", "_terminal"), "")
            ref = metro_reference(city, raw + terminal, key, q.get(clock, ""), side == "origin", is_flight)
            if ref:
                refs[side], cash[field] = ref
                if city == "杭州":
                    evidence[side] = {"source_url": HANGZHOU_METRO_SOURCES[key], "unit_cash": cash[field],
                                      "units": adults, "timetable_checked": False}
                cash[field] *= adults
                estimated.append(field)
        if cash.get(field) is None:
            missing.append(field)
    fees = _flight_cost(q, cash, entry) if is_flight else {}
    if is_flight:
        fees["fee_detail"] = ("itemized" if "airport_fee" in fees else
                              "included" if cash.get("ticket_fees") == 0 else
                              "aggregate" if cash.get("ticket_fees") is not None else "unknown")
    if is_flight and cash.get("ticket_fees") is None:
        missing.append("ticket_fees")
    # Keep the original quote suitable for a later price check or exact comparison.
    item = evaluate_quote({**q, "hidden_cash_costs": cash}, legs)
    total = None if missing else item["true_cash_total"]
    minutes = item["door_to_door_min"] or None
    if minutes and q.get("access", {}).get("to"):
        minutes += 30 if is_flight else 10
    return {"status": "incomplete" if missing else ("estimated" if estimated else "complete"),
            "total": total, "missing": missing, "metro_anchors": refs, "metro_evidence": evidence, "estimated_transfers": estimated,
            "reported_estimate_sources": reported,
            "origin_transfer_min": legs.get(q.get("from_stop"), {}).get("minutes"),
            "dest_transfer_min": legs.get(q.get("to_stop"), {}).get("minutes"),
            "buffer_min": legs.get(q.get("from_stop"), {}).get("buffer_min"),
            "door_to_door_min": minutes,
            "origin_transfer": cash.get("origin_transfer"), "dest_transfer": cash.get("dest_transfer"),
            "ticket_fees": cash.get("ticket_fees") if is_flight else 0, **fees}


def cost_quotes(rows: list[dict], request: dict) -> list[dict]:
    cities = tuple(request[k].removesuffix("市") for k in ("origin", "destination"))
    overrides = request.get("flight_fees", {})
    # A flight number alone cannot identify a seller's tax policy.
    counts = Counter(q.get("number") for q in rows if q["mode"] == "flight")
    result = []
    for q in rows:
        entry = overrides.get(q["id"])
        if not entry and q.get("number") and counts[q["number"]] == 1:
            entry = overrides.get(q["number"])
        result.append({**q, "cost": _cost(q, cities, request, entry)})
    return result
