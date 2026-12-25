"""Local, opt-in conversion of an exact decision snapshot to a new WayGo trip."""

from __future__ import annotations

import datetime as dt

from .feishu import build_sync_plan
from .itinerary import patch_itinerary
from .journal import render_trip_journal
from .reminders import generate_packing_checklist, generate_reminders
from .storage import create_trip, load_trip, save_trip, trip_path
from .trip_draft import snapshot_id

MAX_AGE = dt.timedelta(minutes=30)


def _select(result, index):
    if (not isinstance(result, dict) or result.get("status") not in ("options", "transport_only")
            or not isinstance(result.get("plans"), list) or type(index) is not int
            or not 0 <= index < len(result["plans"]) or result.get("decision_id") != snapshot_id(result)):
        raise ValueError("需要未经修改的往返方案和有效序号。请重新查询并确认选择。")
    try:
        checked = dt.datetime.fromisoformat(result["checked_at"])
        age = dt.datetime.now().astimezone() - checked
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("报价缺少有效查询时间。") from exc
    if not dt.timedelta(0) <= age <= MAX_AGE:
        raise ValueError("报价已过期或时间异常，请重新查询并确认方案。")
    return result["plans"][index]


def _future_reminders(trip, plan):
    now = dt.datetime.now().astimezone()
    for entry in generate_reminders(trip):
        if entry["key"].startswith("train-release-"):
            direction = entry["key"].removeprefix("train-release-")
            if plan[direction]["mode"] != "train":
                continue
        if dt.datetime.fromisoformat(entry["start_time"]) > now:
            yield entry


def apply_plan(result, index, *, confirm=False, posters=True):
    """Never requery, book, message, or modify an existing itinerary."""
    if type(confirm) is not bool or type(posters) is not bool:
        raise ValueError("确认和海报选项必须为布尔值。")
    plan = _select(result, index)
    tid = f"plan-{result['decision_id']}-{index}"
    preview = {"ok": True, "decision_id": result["decision_id"], "plan_index": index,
               "checked_at": result["checked_at"], "saved": False, "booked": False, "sent": False,
               "itinerary": plan["itinerary"], "cash": plan["cash"], "warnings": list(result["warnings"])}
    if not confirm:
        return {**preview, "status": "preview", "message": "确认选定方案后才新建本地行程，不订票、不发送。"}

    path = trip_path(tid)
    # Reserve the ID exclusively, even across separate CLI processes. A retry
    # must never replace a trip that the traveler has edited since the first save.
    try:
        path.touch(mode=0o600, exist_ok=False)
    except FileExistsError as exc:
        raise ValueError(f"行程 {tid} 已存在，未重复创建或覆盖。请用 trip show --trip {tid} 查看。") from exc
    adults = result["adults"]
    try:
        trip = create_trip(title="", origin=result["origin"], destination=result["destination"],
                           start_date=result["start_date"], end_date=result["end_date"], trip_id=tid,
                           travelers=["我"] + [f"同行人{i}" for i in range(1, adults)],
                           companion="solo" if adults == 1 else "group", budget_cny=result["party_budget"])
    except (ValueError, OSError):
        if path.exists() and path.stat().st_size == 0:
            path.unlink()
        raise
    patch_itinerary(trip, "import", itinerary=plan["itinerary"])
    # Keep both directions together. Feeding them into the one-way cheapest-fare
    # table would incorrectly compare opposite directions or claim a room-only total.
    trip.update(adults=adults, rooms=result["rooms"], selected_plan={
        **{k: result[k] for k in ("decision_id", "checked_at", "origin", "destination", "start_date", "end_date")},
        **{k: plan[k] for k in ("outbound", "return", "hotel", "cash", "days", "strategies")},
        "plan_index": index, "booked": False,
    })
    trip["packing_checklist"] = generate_packing_checklist(
        days=len(trip["itinerary"]), companion=trip["companion"], weather_hints=result["weather"].get("packing"))
    trip["reminders"] = list(_future_reminders(trip, plan))
    save_trip(trip)
    original = dict(trip)
    try:
        journal = render_trip_journal(trip, allow_network_geocode=False, allow_network_photos=False,
                                      render_posters=posters)
        if load_trip(tid) != original:
            return {**preview, "saved": True, "status": "trip_changed", "trip_id": tid,
                    "message": "手账生成期间行程发生了变化。保留已修改的行程，请重新生成手账。"}
        save_trip(trip)
    except (OSError, ValueError, RuntimeError):
        journal = {"ok": False, "message": "行程已保存，手账未生成，可稍后单独重试。"}
    sync = build_sync_plan(trip, targets=["calendar", "doc", "bitable", "card"])
    return {**preview, "saved": True, "status": "saved" if journal["ok"] else "saved_without_journal",
            "trip_id": tid, "journal": journal, "reminder_count": len(trip["reminders"]),
            "feishu_preview": sync, "itinerary": trip["itinerary"]}
