"""Turn a selected round trip into editable days. No network or storage access."""

from __future__ import annotations

import hashlib
import json

from .access import _station


def _journey(quote, origin, destination):
    air = quote["mode"] == "flight"
    number = quote.get("number") or quote.get("label") or quote["id"]
    a = _station(quote, origin, "from") or quote.get("from_stop") or origin
    b = _station(quote, destination, "to") or quote.get("to_stop") or destination
    depart = {"type": quote["mode"], "title": f"{number} · {a}出发", "place": a, "city": origin,
              "hard_time": True, "time": quote["departure"], "quote_id": quote["id"],
              "note": f"{quote['platform']} · 全员票款 ¥{quote['ticket_total']:.2f}，未预订"}
    transfer = quote["cost"].get("origin_transfer_min")
    if transfer is not None:
        depart["transfer_min"] = transfer
    arrive = {"type": "airport" if air else "station", "title": f"抵达{b}", "place": b, "city": destination,
              "hard_time": True, "time": quote["arrival"], "quote_id": quote["id"]}
    return [depart, arrive]


def _spot(name, city):
    return {"type": "spot", "title": name, "place": name, "city": city, "time": "",
            "hard_time": False}


def build_itinerary(result, plan):
    """Keep quoted travel times and agent-provided visits separate for every destination."""
    city = result["destination"]
    origin = result["origin"]
    days = plan["days"]
    hotel = plan.get("hotel") or {}
    itinerary = []
    for i, day in enumerate(days):
        first, last = i == 0, i == len(days) - 1
        items = _journey(plan["outbound"], origin, city) if first else []
        if hotel.get("hotel") and (first or last):
            action = "住宿候选，确认入住或寄存" if first else "安排退房或取行李"
            items.append({"type": "hotel", "title": hotel["hotel"], "place": hotel["hotel"], "city": city,
                          "time": "", "note": f"{action} · {hotel['room']}，未预订"})
        stops = day.get("stops", [])
        available = day["play_upper_min"] > 0
        if first or last:
            theme = "抵达" if first else "返程"
        elif not available:
            theme = "当天暂无游览时间"
        else:
            theme = f"{city}游览" if stops else "自由安排，地点待选"
        data = {"date": day["date"], "theme": theme, "items": items,
                "stops_source": "provided" if stops else "free"}
        if stops and not available:
            data["unscheduled_stops"] = stops
            data["warning"] = "当天没有可用的游览时间，这些地点尚未排入。"
        elif stops:
            # Route estimates tell us travel time, not how long a visit takes.
            items.extend(_spot(name, city) for name in stops)
            data["warning"] = "仅列游览顺序，开放和预约待核实。"
            if backup := day.get("plan_b"):
                data.update(plan_b=backup, plan_b_items=[_spot(backup, city)])
        else:
            if available:
                data["needs_stops"] = True
            if not first and not last:
                items.append({"type": "free", "title": theme, "city": city, "time": ""})
        if last:
            items.extend(_journey(plan["return"], city, origin))
        itinerary.append(data)
    return itinerary


def snapshot_id(result):
    """Stable across JSON round trips. Detect accidental edits, not proof of a booking."""
    data = {k: v for k, v in result.items() if k != "decision_id"}
    return hashlib.sha256(json.dumps(data, sort_keys=True, allow_nan=False).encode()).hexdigest()[:24]
