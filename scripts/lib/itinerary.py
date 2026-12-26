"""Incremental itinerary editing & Plan B switching for WayGo trips (pure Python 3 stdlib).

Supports:
- Full import (`import`)
- Single-day replacement (`replace_day`)
- Stop-level add / update / remove / reorder (`add_item`, `update_item`, `remove_item`, `move_item`)
- One-click rainy-day Plan B activation & Plan A restoration (`switch_plan_b`)

Every stop is assigned a stable `item_id` on write while remaining backward-compatible
with legacy itineraries via 1-based `item_index` or `title` matching.
"""

from __future__ import annotations

import copy
import datetime as dt
import uuid
from typing import Any

ANCHOR_STOP_TYPES = {"station", "airport", "hotel", "train", "flight"}


def _new_item_id(day_index: int) -> str:
    return f"d{day_index}-{uuid.uuid4().hex[:6]}"


def _infer_day_date(trip: dict[str, Any], day_index: int) -> str:
    start_str = trip.get("start_date") or ""
    if not start_str:
        return ""
    try:
        base = dt.date.fromisoformat(start_str)
        return (base + dt.timedelta(days=max(0, day_index - 1))).isoformat()
    except ValueError:
        return ""


def ensure_itinerary_ids(itinerary: list[dict[str, Any]], trip: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Ensure every day has items list and every item has a unique stable item_id."""
    seen: set[str] = set()
    for d_idx, day in enumerate(itinerary, start=1):
        if trip and not day.get("date"):
            inferred = _infer_day_date(trip, d_idx)
            if inferred:
                day["date"] = inferred
        items = day.setdefault("items", [])
        for item in items:
            iid = str(item.get("item_id") or "").strip()
            if not iid or iid in seen:
                iid = _new_item_id(d_idx)
                while iid in seen:
                    iid = _new_item_id(d_idx)
                item["item_id"] = iid
            seen.add(iid)
    return itinerary


def _ensure_day_exists(trip: dict[str, Any], day_index: int, allow_create: bool = False) -> dict[str, Any]:
    if day_index < 1:
        raise ValueError("day_index 必须为从 1 开始的正整数。")
    itinerary = trip.setdefault("itinerary", [])
    if day_index <= len(itinerary):
        return itinerary[day_index - 1]
    if not allow_create:
        raise ValueError(f"行程目前只有 {len(itinerary)} 天，找不到第 {day_index} 天。")
    while len(itinerary) < day_index:
        idx = len(itinerary) + 1
        itinerary.append(
            {
                "date": _infer_day_date(trip, idx),
                "theme": f"Day {idx}",
                "plan_b": "",
                "items": [],
            }
        )
    return itinerary[day_index - 1]


def _locate_item(
    items: list[dict[str, Any]],
    item_id: str = "",
    item_index: int | None = None,
    title: str = "",
) -> int:
    """Resolve target stop position (0-based) by item_id -> 1-based item_index -> title."""
    if item_id:
        for idx, it in enumerate(items):
            if it.get("item_id") == item_id:
                return idx
        raise ValueError(f"未找到 item_id='{item_id}' 对应的站点。")

    if item_index is not None:
        pos = int(item_index) - 1
        if 0 <= pos < len(items):
            return pos
        raise ValueError(f"item_index={item_index} 超出范围（当天共 {len(items)} 站）。")

    if title:
        q = title.strip()
        for idx, it in enumerate(items):
            if (it.get("title") or it.get("name") or "").strip() == q:
                return idx
        for idx, it in enumerate(items):
            if q in (it.get("title") or it.get("name") or ""):
                return idx
        raise ValueError(f"当天行程中未找到标题包含 '{title}' 的站点。")

    raise ValueError("请提供 item_id、item_index（从1开始）或 title 以定位目标站点。")


def _compute_stale_hints(trip: dict[str, Any]) -> list[str]:
    hints: list[str] = []
    if trip.get("reminders"):
        hints.append("reminders")
    if trip.get("route_map"):
        hints.append("route_map")
    if (trip.get("feishu_sync") or {}).get("last_synced_at"):
        hints.append("feishu_sync")
    return hints


def patch_itinerary(
    trip: dict[str, Any],
    operation: str,
    *,
    itinerary: list[dict[str, Any]] | None = None,
    day_index: int | None = None,
    day_data: dict[str, Any] | None = None,
    item: dict[str, Any] | None = None,
    item_id: str = "",
    item_index: int | None = None,
    title: str = "",
    patch: dict[str, Any] | None = None,
    position: int | None = None,
    target_day_index: int | None = None,
    target_position: int | None = None,
    plan_b_items: list[dict[str, Any]] | None = None,
    restore_plan_a: bool = False,
) -> dict[str, Any]:
    """Apply an incremental (or full) itinerary mutation to a trip dict in-place."""
    op = (operation or "").strip().lower()
    trip_itin = trip.setdefault("itinerary", [])
    ensure_itinerary_ids(trip_itin, trip=trip)

    affected_item: dict[str, Any] | None = None
    affected_day_idx = day_index

    if op == "import":
        if not isinstance(itinerary, list):
            raise ValueError("import 操作需要传入 itinerary 数组。")
        trip["itinerary"] = ensure_itinerary_ids(copy.deepcopy(itinerary), trip=trip)
        return {
            "ok": True,
            "trip_id": trip["trip_id"],
            "operation": op,
            "total_days": len(trip["itinerary"]),
            "stale_hints": _compute_stale_hints(trip),
        }

    if day_index is None:
        raise ValueError(f"{op} 操作必须指定 day_index（从 1 开始）。")

    if op == "replace_day":
        if not isinstance(day_data, dict):
            raise ValueError("replace_day 操作需要传入 day_data 对象。")
        _ensure_day_exists(trip, day_index, allow_create=True)
        new_day = copy.deepcopy(day_data)
        if not new_day.get("date"):
            new_day["date"] = _infer_day_date(trip, day_index)
        new_day.setdefault("items", [])
        trip["itinerary"][day_index - 1] = new_day
        ensure_itinerary_ids(trip["itinerary"], trip=trip)
        day_obj = trip["itinerary"][day_index - 1]

    elif op == "add_item":
        if not isinstance(item, dict) or not (item.get("title") or item.get("name")):
            raise ValueError("add_item 操作需要传入含 title（或 name）的 item 对象。")
        day_obj = _ensure_day_exists(trip, day_index, allow_create=True)
        new_item = copy.deepcopy(item)
        if not new_item.get("title") and new_item.get("name"):
            new_item["title"] = new_item["name"]
        new_item.setdefault("type", "spot")
        new_item.setdefault("city", trip.get("destination", ""))
        new_item["item_id"] = str(new_item.get("item_id") or "").strip() or _new_item_id(day_index)

        items = day_obj.setdefault("items", [])
        if position is not None:
            insert_at = max(0, min(int(position) - 1, len(items)))
            items.insert(insert_at, new_item)
        else:
            items.append(new_item)
        ensure_itinerary_ids(trip["itinerary"], trip=trip)
        affected_item = new_item

    elif op == "update_item":
        if not isinstance(patch, dict) or not patch:
            raise ValueError("update_item 操作需要传入非空的 patch 对象。")
        day_obj = _ensure_day_exists(trip, day_index, allow_create=False)
        items = day_obj.setdefault("items", [])
        idx = _locate_item(items, item_id=item_id, item_index=item_index, title=title)
        target = items[idx]
        for k, v in patch.items():
            if k == "item_id":
                continue
            if v is not None:
                target[k] = v
        affected_item = target

    elif op == "remove_item":
        day_obj = _ensure_day_exists(trip, day_index, allow_create=False)
        items = day_obj.setdefault("items", [])
        idx = _locate_item(items, item_id=item_id, item_index=item_index, title=title)
        affected_item = items.pop(idx)

    elif op == "move_item":
        src_day = _ensure_day_exists(trip, day_index, allow_create=False)
        src_items = src_day.setdefault("items", [])
        src_idx = _locate_item(src_items, item_id=item_id, item_index=item_index, title=title)
        moved = src_items.pop(src_idx)

        dst_day_idx = int(target_day_index) if target_day_index is not None else day_index
        dst_day = _ensure_day_exists(trip, dst_day_idx, allow_create=True)
        dst_items = dst_day.setdefault("items", [])
        if target_position is not None:
            insert_at = max(0, min(int(target_position) - 1, len(dst_items)))
            dst_items.insert(insert_at, moved)
        else:
            dst_items.append(moved)
        affected_item = moved
        day_obj = dst_day
        affected_day_idx = dst_day_idx

    elif op == "switch_plan_b":
        day_obj = _ensure_day_exists(trip, day_index, allow_create=False)
        if restore_plan_a:
            backup = day_obj.get("plan_a_backup")
            if not backup:
                raise ValueError(f"Day {day_index} 没有可恢复的原行程备份（plan_a_backup）。")
            day_obj["items"] = copy.deepcopy(backup)
            day_obj["active_plan"] = "plan_a"
            theme = day_obj.get("theme") or ""
            day_obj["theme"] = theme.replace("（雨天 Plan B）", "").strip()
        else:
            current_items = day_obj.get("items") or []
            if day_obj.get("active_plan") != "plan_b":
                day_obj["plan_a_backup"] = copy.deepcopy(current_items)

            replacement = plan_b_items if plan_b_items is not None else day_obj.get("plan_b_items")
            if isinstance(replacement, list) and replacement:
                new_stops = copy.deepcopy(replacement)
            elif day_obj.get("plan_b"):
                new_stops = [
                    {
                        "time": "10:00",
                        "type": "spot",
                        "title": f"室内 Plan B：{day_obj['plan_b']}",
                        "place": trip.get("destination", ""),
                        "city": trip.get("destination", ""),
                        "note": "由雨天/闭馆 Plan B 自动切换",
                    }
                ]
            else:
                raise ValueError(f"Day {day_index} 未配置 plan_b 文案或 plan_b_items，请传入 plan_b_items。")

            # Preserve leading/trailing station/airport/hotel anchors when replacing outdoor spots
            leading_anchors: list[dict[str, Any]] = []
            trailing_anchors: list[dict[str, Any]] = []
            first_non_anchor = next(
                (i for i, it in enumerate(current_items) if it.get("type") not in ANCHOR_STOP_TYPES),
                len(current_items),
            )
            last_non_anchor = next(
                (i for i in range(len(current_items) - 1, -1, -1) if current_items[i].get("type") not in ANCHOR_STOP_TYPES),
                -1,
            )
            if first_non_anchor > 0:
                leading_anchors = copy.deepcopy(current_items[:first_non_anchor])
            if last_non_anchor >= 0 and last_non_anchor < len(current_items) - 1:
                trailing_anchors = copy.deepcopy(current_items[last_non_anchor + 1 :])

            has_anchor_in_new = any(it.get("type") in ANCHOR_STOP_TYPES for it in new_stops)
            if has_anchor_in_new:
                day_obj["items"] = new_stops
            else:
                day_obj["items"] = leading_anchors + new_stops + trailing_anchors

            if plan_b_items is not None:
                day_obj["plan_b_items"] = copy.deepcopy(plan_b_items)
            day_obj["active_plan"] = "plan_b"
            theme = day_obj.get("theme") or f"Day {day_index}"
            if "Plan B" not in theme:
                day_obj["theme"] = f"{theme}（雨天 Plan B）"

        ensure_itinerary_ids(trip["itinerary"], trip=trip)

    else:
        raise ValueError(
            f"不支持的行程操作：{operation}（可选 import / replace_day / add_item / update_item / remove_item / move_item / switch_plan_b）"
        )

    return {
        "ok": True,
        "trip_id": trip["trip_id"],
        "operation": op,
        "day_index": affected_day_idx,
        "total_days": len(trip["itinerary"]),
        "affected_item": affected_item,
        "day": day_obj,
        "stale_hints": _compute_stale_hints(trip),
    }
