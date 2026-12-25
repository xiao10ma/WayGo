"""Build comparable cost scenarios without turning estimates into confirmed fares."""

from __future__ import annotations

import math

from .fare_rules import fuel_schedule, metro_reference, reference_fees, stop_key
from .pricing import evaluate_quote

_NUMBER = {"type": "number", "minimum": 0, "maximum": 1000000}
_TRANSFER = {"cash": _NUMBER, "minutes": _NUMBER, "buffer_min": _NUMBER, "estimated": {"type": "boolean"}}
_FEES = {"airport_fee": _NUMBER, "fuel_surcharge": _NUMBER, "included": {"type": "boolean", "enum": [True]}}
_NO_SURCHARGE_ESTIMATE = {"kiwi/flight", "routeanyday/flight"}
COST_FIELDS = {
    "transfers": {
        "type": "object", "description": "Per station or IATA code, CNY/person. Replaces metro defaults.",
        "additionalProperties": {"type": "object", "properties": _TRANSFER, "required": ["cash"],
                                 "additionalProperties": False},
    },
    "flight_fees": {
        "type": "object", "description": "Confirmed fees by quote ID or flight number. Use included=true "
                                       "or supply both airport_fee and fuel_surcharge in CNY.",
        "additionalProperties": {"type": "object", "properties": _FEES, "additionalProperties": False,
                                 "oneOf": [{"required": ["included"]}, {"required": ["airport_fee", "fuel_surcharge"]}]},
    },
}


def validate_costs(request: dict, kind: str) -> None:
    for field in COST_FIELDS:
        items = request.get(field, {})
        if not isinstance(items, dict) or (items and (kind == "hotel" or (field == "flight_fees" and kind == "train"))):
            raise ValueError("请按站点提供交通接驳，按航班号或报价 ID 提供机建燃油费。")
        for key, values in items.items():
            if not isinstance(key, str) or not key.strip() or not isinstance(values, dict):
                raise ValueError("费用须按站点、航班号或报价 ID 分组。")
            if field == "transfers":
                if "cash" not in values or values.keys() - _TRANSFER.keys() or type(values.get("estimated", False)) is not bool:
                    raise ValueError("请提供单人接驳费 cash，可选 minutes、buffer_min 和 estimated。")
            elif values.keys() == {"included"} and values["included"] is True:
                continue
            elif values.keys() != {"airport_fee", "fuel_surcharge"}:
                raise ValueError("请确认已含税费 included=true，或同时提供机建费和燃油费。")
            for name, amount in values.items():
                if name == "estimated":
                    continue
                if (type(amount) not in (int, float) or not 0 <= amount <= _NUMBER["maximum"]
                        or not math.isfinite(amount) or round(amount, 2) != amount):
                    raise ValueError("接驳、机建燃油及耗时须为非负数字，最多两位小数。")


def _flight_cost(q, cash, keys, overrides, schedule):
    """A confirmed zero is different from an absent fee. Never add to an inclusive fare."""
    confirmed = cash.get("ticket_fees")
    entry = overrides.get(q["id"], overrides.get(q.get("number")))
    if confirmed is not None and "airport_fee" in q and "fuel_surcharge" in q:
        return {"fee_basis": "provider", "airport_fee": q["airport_fee"], "fuel_surcharge": q["fuel_surcharge"]}
    if confirmed is not None:
        return {"fee_basis": "included" if confirmed == 0 else "provider"}
    if entry:
        if entry.get("included"):
            cash["ticket_fees"] = 0
            return {"fee_basis": "included"}
        cash["ticket_fees"] = round(entry["airport_fee"] + entry["fuel_surcharge"], 2)
        return {"fee_basis": "provided", **entry}
    # A foreign channel's displayed amount may already be a total. Do not
    # add the domestic base-fare surcharge model to it.
    if q.get("source") in _NO_SURCHARGE_ESTIMATE:
        return {"fee_basis": "unknown"}
    rule = reference_fees(*keys, schedule)
    if not rule:
        return {"fee_basis": "unknown"}
    cash["ticket_fees"] = rule["airport_fee"] + rule["fuel_surcharge"]
    return {"fee_basis": "reference", **rule}


def _cost(q: dict, cities: tuple, request: dict, overrides: dict, schedule: tuple | None) -> dict:
    transfers = request.get("transfers", {})
    cash = dict(q.get("hidden_cash_costs") or {})
    is_flight = q["mode"] == "flight"
    keys, missing, refs, legs = [], [], {}, {}
    estimated = False
    for (stop, side, clock), city in zip((("from_stop", "origin", "departure"), ("to_stop", "dest", "arrival")), cities):
        raw = q.get(stop, "")
        key = stop_key(raw, city, is_flight)
        keys.append(key)
        field = side + "_transfer"
        leg = transfers.get(raw, transfers.get(key)) or q.get("access", {}).get(stop.split("_")[0])
        personal = "origin_place" if side == "origin" else "destination_place"
        if leg:
            legs[raw] = leg
            cash[field] = leg["cash"]
            estimated |= leg.get("estimated", False)
        elif (cash.get(field) is None and not transfers and personal not in request
              and request.get("transfer_mode") != "taxi" and "access" not in q):
            terminal = q.get(stop.replace("_stop", "_terminal"), "")
            ref = metro_reference(city, raw + terminal, key, q.get(clock, ""), side == "origin", is_flight)
            if ref:
                refs[side], cash[field] = ref
                estimated = True
        if cash.get(field) is None:
            missing.append(field)
    fees = _flight_cost(q, cash, keys, overrides, schedule) if is_flight else {}
    if is_flight and cash.get("ticket_fees") is None:
        missing.append("ticket_fees")
    # Keep the original quote suitable for a later price check or exact comparison.
    item = evaluate_quote({**q, "hidden_cash_costs": cash}, legs)
    total = None if missing else item["true_cash_total"]
    minutes = item["door_to_door_min"] or None
    if minutes and q.get("access", {}).get("to"):
        minutes += 30 if is_flight else 10
    if fees.get("fee_basis") == "reference":
        estimated = True
        if total is not None:
            fees["total_if_included"] = round(total - cash["ticket_fees"], 2)
    return {"status": "incomplete" if missing else ("estimated" if estimated else "complete"),
            "total": total, "missing": missing, "metro_anchors": refs,
            "door_to_door_min": minutes,
            "origin_transfer": cash.get("origin_transfer"), "dest_transfer": cash.get("dest_transfer"),
            "ticket_fees": cash.get("ticket_fees") if is_flight else 0, **fees}


def cost_quotes(rows: list[dict], request: dict, *, refresh: bool) -> list[dict]:
    cities = tuple(request[k].removesuffix("市") for k in ("origin", "destination"))
    overrides = request.get("flight_fees", {})
    schedule = None
    if any(q["mode"] == "flight" and q.get("source") not in _NO_SURCHARGE_ESTIMATE
           and q["id"] not in overrides and q.get("number") not in overrides
           and (q.get("hidden_cash_costs") or {}).get("ticket_fees") is None for q in rows):
        schedule = fuel_schedule(refresh)
    return [{**q, "cost": _cost(q, cities, request, overrides, schedule)} for q in rows]
