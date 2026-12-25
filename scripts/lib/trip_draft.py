"""Turn a selected round trip into editable days. No network or storage access."""

from __future__ import annotations

import hashlib
import json

from .access import _station

# Suggested walking areas and indoor alternatives. Never treat these suggestions as
# verified opening hours, transit results, reservations or ticket prices.
_WALKS = {
    "杭州": [
        ("湖滨散步", ["龙翔桥", "湖滨公园", "西湖音乐喷泉"], "杭州博物馆"),
        ("西湖北岸", ["断桥残雪", "白堤", "平湖秋月", "孤山公园"], "浙江省博物馆孤山馆区"),
        ("老城街巷", ["南宋御街", "河坊街", "鼓楼"], "胡庆余堂中药博物馆"),
        ("运河两岸", ["拱宸桥", "桥西历史文化街区"], "中国京杭大运河博物馆"),
    ],
    "北京": [
        ("老城中轴", ["前门大街", "大栅栏"], "中国铁道博物馆正阳门展馆"),
        ("什刹海", ["鼓楼", "烟袋斜街", "银锭桥", "后海"], "首都博物馆"),
        ("紫禁城北", ["景山公园", "北海公园"], "中国美术馆"),
    ],
    "上海": [
        ("黄浦江畔", ["南京路步行街", "外滩"], "上海市历史博物馆"),
        ("老城厢", ["豫园", "城隍庙", "古城公园"], "上海博物馆人民广场馆"),
        ("梧桐街区", ["武康大楼", "武康路", "安福路"], "上海工艺美术博物馆"),
    ],
    "成都": [
        ("老城街巷", ["人民公园", "宽窄巷子"], "成都博物馆"),
        ("浣花溪畔", ["杜甫草堂", "浣花溪公园"], "四川博物院"),
        ("锦里", ["武侯祠", "锦里古街"], "成都博物馆"),
    ],
    "广州": [
        ("骑楼街区", ["永庆坊", "荔枝湾涌"], "粤剧艺术博物馆"),
        ("珠江新城", ["花城广场", "海心沙"], "广东省博物馆"),
        ("老城", ["北京路步行街", "大佛寺"], "南越王博物院王宫展区"),
    ],
    "深圳": [
        ("福田中心", ["莲花山公园", "市民中心"], "深圳博物馆历史民俗馆"),
        ("深圳湾", ["深圳湾公园", "人才公园"], "深圳湾万象城"),
        ("南头", ["南头古城", "中山公园"], "南山博物馆"),
    ],
}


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


def _spot(name, city, time=""):
    return {"type": "spot", "title": name, "place": name, "city": city, "time": time,
            "hard_time": False}


def _clock(minutes):
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def build_itinerary(result, plan):
    """Keep hard times fixed. Suggestions never create a claim about actual POI availability."""
    city = result["destination"]
    origin = result["origin"]
    days = plan["days"]
    hotel = plan.get("hotel") or {}
    walks = iter(_WALKS.get(city.removesuffix("市"), []))
    # Do not fill in extra activities behind a caller's explicit daily route/budget.
    custom = any(d.get("stops") or d["cash"] is not None or d["commute_min"] is not None for d in days)
    itinerary = []
    for i, day in enumerate(days):
        first, last = i == 0, i == len(days) - 1
        items = _journey(plan["outbound"], origin, city) if first else []
        if hotel.get("hotel") and (first or last):
            action = "住宿候选，确认入住或寄存" if first else "安排退房或取行李"
            items.append({"type": "hotel", "title": hotel["hotel"], "place": hotel["hotel"], "city": city,
                          "time": "", "note": f"{action} · {hotel['room']}，未预订"})
        available = day["play_upper_min"]
        theme = "抵达" if first else "返程" if last else "自由安排"
        stops = day.get("stops", [])
        backup = day.get("plan_b")
        source = "provided" if stops else "free"
        # Keep at least 90 minutes per suggested stop, plus an hour on travel days.
        capacity = max(0, (available - (60 if first or last else 0)) // 90)
        if not custom and capacity:
            walk = next(walks, None)
            if walk:
                theme, candidates, backup = walk
                stops = candidates[:capacity]
                source = "suggestion"
        data = {"date": day["date"], "theme": theme, "items": items, "stops_source": source}
        if stops and not available:
            data["unscheduled_stops"] = stops
            data["warning"] = "抵达或返程时间与游览冲突，这些地点尚未排入。"
        elif stops:
            # If transfers are not timed, publish order only. Never invent journey minutes.
            timed = day["play_min"] is not None and len(stops) <= capacity
            start = (1200 - available - (day["commute_min"] or 0) if first else 540) + (60 if first or last else 0)
            elapsed = 0
            for j, name in enumerate(stops):
                items.append(_spot(name, city, _clock(start + elapsed) if timed else ""))
                elapsed += 90
                if j < len(day.get("legs", [])):
                    elapsed += int((day["legs"][j] or {}).get("minutes") or 0)
            if not timed:
                data["warning"] = "建议顺序，接驳、开放和预约待核实。"
            else:
                data["warning"] = "游览时间为建议，开放和预约待核实。"
            if backup:
                data.update(plan_b=backup, plan_b_items=[_spot(backup, city)])
        elif not first and not last:
            data["needs_stops"] = True
            items.append({"type": "free", "title": "自由安排，地点待选", "city": city, "time": ""})
        if last:
            items.extend(_journey(plan["return"], city, origin))
        itinerary.append(data)
    return itinerary


def snapshot_id(result):
    """Stable across JSON round trips. Detect accidental edits, not proof of a booking."""
    data = {k: v for k, v in result.items() if k != "decision_id"}
    return hashlib.sha256(json.dumps(data, sort_keys=True, allow_nan=False).encode()).hexdigest()[:24]
