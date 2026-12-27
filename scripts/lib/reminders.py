"""Automatic milestone reminder generator & smart packing checklist builder."""

from __future__ import annotations

import datetime as dt
from typing import Any


def _iso_local(date_str: str, hm: str, tz_offset: str = "+08:00") -> str:
    return f"{date_str}T{hm}:00{tz_offset}"


def _shift_iso(date_str: str, hm: str, delta_minutes: int, tz_offset: str = "+08:00") -> tuple[str, str]:
    base = dt.datetime.fromisoformat(f"{date_str}T{hm}:00")
    start = base + dt.timedelta(minutes=delta_minutes)
    end = start + dt.timedelta(minutes=30)
    return (
        start.strftime("%Y-%m-%dT%H:%M:00") + tz_offset,
        end.strftime("%Y-%m-%dT%H:%M:00") + tz_offset,
    )


def generate_reminders(
    trip: dict[str, Any],
    tz_offset: str = "+08:00",
    *,
    now: dt.datetime | None = None,
    include_past: bool = False,
) -> list[dict[str, Any]]:
    """Reverse-calculate all pre-trip & in-trip reminders (Feishu Calendar ready)."""
    start_date = dt.date.fromisoformat(trip["start_date"])
    end_date = dt.date.fromisoformat(trip["end_date"])
    dest = trip.get("destination", "目的地")
    scope = trip.get("scope", "domestic")
    is_booked = str(trip.get("status") or "").strip().lower() == "booked"
    reminders: list[dict[str, Any]] = []

    # 1. International passport / visa / eSIM checks
    if scope == "international":
        d30 = (start_date - dt.timedelta(days=30)).isoformat()
        reminders.append(
            {
                "key": "intl-visa-passport",
                "category": "pre_trip",
                "title": f"[WayGo] 检查护照有效期(>6个月)与{dest}签证/签注",
                "start_time": _iso_local(d30, "10:00", tz_offset),
                "end_time": _iso_local(d30, "10:30", tz_offset),
                "alert_before_min": 60,
                "description": "确认护照剩余有效期满足入境要求，核对签证/签注办理时长及机酒预订单材料。",
            }
        )
        d5 = (start_date - dt.timedelta(days=5)).isoformat()
        reminders.append(
            {
                "key": "intl-esim-currency",
                "category": "pre_trip",
                "title": f"[WayGo] 准备{dest}境外流量/eSIM、换汇与离线地图",
                "start_time": _iso_local(d5, "20:00", tz_offset),
                "end_time": _iso_local(d5, "20:30", tz_offset),
                "alert_before_min": 30,
                "description": "开通境外漫游或购买 eSIM，准备少量现金与支持外币的信用卡，下载离线 Google Maps。",
            }
        )

    # 2. 12306 ticket release (15 days before departure, domestic; skip when already booked)
    if scope == "domestic" and not is_booked:
        d15_out = (start_date - dt.timedelta(days=15)).isoformat()
        reminders.append(
            {
                "key": "train-release-outbound",
                "category": "booking",
                "title": f"[WayGo抢票] 12306 去程放票（{trip.get('origin', '')}→{dest}）",
                "start_time": _iso_local(d15_out, "08:00", tz_offset),
                "end_time": _iso_local(d15_out, "08:30", tz_offset),
                "alert_before_min": 15,
                "description": "提前核对出发站具体起售时间，预填乘车人信息并开启候补备选。",
            }
        )
        if end_date != start_date:
            d15_ret = (end_date - dt.timedelta(days=15)).isoformat()
            reminders.append(
                {
                    "key": "train-release-return",
                    "category": "booking",
                    "title": f"[WayGo抢票] 12306 返程放票（{dest}→{trip.get('origin', '')}）",
                    "start_time": _iso_local(d15_ret, "08:00", tz_offset),
                    "end_time": _iso_local(d15_ret, "08:30", tz_offset),
                    "alert_before_min": 15,
                    "description": "记得同步抢返程车票，若无直达立即提交多车次候补。",
                }
            )

    # 3. Pre-trip Day-3 Weather & Price Re-check (Feishu Calendar fallback trigger!)
    d3 = (start_date - dt.timedelta(days=3)).isoformat()
    reminders.append(
        {
            "key": "pretrip-d3-recheck",
            "category": "monitor_fallback",
            "title": f"[WayGo复查] 行前3天复查{dest}天气与票价（确认是否切Plan B）",
            "start_time": _iso_local(d3, "09:00", tz_offset),
            "end_time": _iso_local(d3, "09:30", tz_offset),
            "alert_before_min": 15,
            "description": (
                "复查最新逐日天气（确认雨天/降温是否需要切换室内 Plan B），核对酒店免费取消截止前是否有更低价格及景区/餐厅预约状态。"
            ),
        }
    )

    # 4. Pre-trip Day-1 Packing & Docs Check
    d1 = (start_date - dt.timedelta(days=1)).isoformat()
    reminders.append(
        {
            "key": "pretrip-d1-packing",
            "category": "pre_trip",
            "title": f"[WayGo] 行前打包与证件终检（明天出发去{dest}）",
            "start_time": _iso_local(d1, "20:00", tz_offset),
            "end_time": _iso_local(d1, "20:45", tz_offset),
            "alert_before_min": 30,
            "description": "核对身份证/护照、充电宝、常用药、雨具及打包清单；确认首日交通与酒店入住信息。",
        }
    )

    # 5. Extract transport, ticket reservations & restaurant queues from itinerary days
    for day_idx, day in enumerate(trip.get("itinerary", []), start=1):
        day_date = day.get("date") or (start_date + dt.timedelta(days=day_idx - 1)).isoformat()
        for item_idx, item in enumerate(day.get("items", []), start=1):
            kind = item.get("type", "")
            name = item.get("title", f"行程项{item_idx}")
            hm = item.get("time", "")

            # Flight check-in & departure buffer
            if kind == "flight" and hm:
                checkin_hours = 48 if scope == "international" else 24
                ci_start, ci_end = _shift_iso(day_date, hm, -checkin_hours * 60, tz_offset)
                reminders.append(
                    {
                        "key": f"d{day_idx}-i{item_idx}-checkin",
                        "category": "transport",
                        "title": f"[WayGo值机] 线上值机选座：{name}",
                        "start_time": ci_start,
                        "end_time": ci_end,
                        "alert_before_min": 15,
                        "description": f"航班时间 {day_date} {hm}，建议第一时间选心仪座位并核对航站楼与行李额。",
                    }
                )
                dep_buffer = (210 if scope == "international" else 150) + int(item.get("transfer_min", 45))
                go_start, go_end = _shift_iso(day_date, hm, -dep_buffer, tz_offset)
                reminders.append(
                    {
                        "key": f"d{day_idx}-i{item_idx}-depart-airport",
                        "category": "transport",
                        "title": f"[WayGo出发] 出发去机场：{name}",
                        "start_time": go_start,
                        "end_time": go_end,
                        "alert_before_min": 15,
                        "description": f"航班 {hm} 起飞，已含路程与值机安检预留，带好证件出发。",
                    }
                )

            # High-speed train departure buffer
            elif kind == "train" and hm:
                dep_buffer = 60 + int(item.get("transfer_min", 35))
                go_start, go_end = _shift_iso(day_date, hm, -dep_buffer, tz_offset)
                reminders.append(
                    {
                        "key": f"d{day_idx}-i{item_idx}-depart-station",
                        "category": "transport",
                        "title": f"[WayGo出发] 出发去高铁/火车站：{name}",
                        "start_time": go_start,
                        "end_time": go_end,
                        "alert_before_min": 15,
                        "description": f"车次 {hm} 发车，建议提前到站过安检找检票口。",
                    }
                )

            # Attraction / museum reservation release
            reserve = item.get("reservation") or {}
            if reserve.get("advance_days"):
                rel_date = (dt.date.fromisoformat(day_date) - dt.timedelta(days=int(reserve["advance_days"]))).isoformat()
                rel_time = reserve.get("release_time", "20:00")
                reminders.append(
                    {
                        "key": f"d{day_idx}-i{item_idx}-reserve",
                        "category": "booking",
                        "title": f"[WayGo预约] 放票抢预约：{name}",
                        "start_time": _iso_local(rel_date, rel_time, tz_offset),
                        "end_time": _shift_iso(rel_date, rel_time, 0, tz_offset)[1],
                        "alert_before_min": 10,
                        "description": (
                            f"预约日期：{day_date}；渠道：{reserve.get('channel', '官方小程序/公众号')}；"
                            f"备注：{reserve.get('note', '提前录入实名信息')}"
                        ),
                    }
                )

            # Popular restaurant virtual queue
            if kind == "food" and hm and item.get("queue_advance_min"):
                q_min = int(item["queue_advance_min"])
                q_start, q_end = _shift_iso(day_date, hm, -q_min, tz_offset)
                reminders.append(
                    {
                        "key": f"d{day_idx}-i{item_idx}-queue",
                        "category": "queue",
                        "title": f"[WayGo取号] 线上提前取号：{name}",
                        "start_time": q_start,
                        "end_time": q_end,
                        "alert_before_min": 5,
                        "description": f"预计 {hm} 用餐，请提前 {q_min} 分钟在微信/美团/大众点评取号以免现场久等。",
                    }
                )

    reminders.sort(key=lambda r: r["start_time"])
    # For upcoming trips, automatically drop past booking/ticket-release reminders
    # (keep pre-trip packing/departure reminders even if planning late the night before)
    if not include_past:
        ref_now = now or dt.datetime.now().astimezone()
        if start_date >= ref_now.date():
            filtered: list[dict[str, Any]] = []
            for r in reminders:
                if str(r.get("category") or "") == "booking":
                    try:
                        st = dt.datetime.fromisoformat(r["start_time"])
                        if st.tzinfo is None and ref_now.tzinfo is not None:
                            st = st.replace(tzinfo=ref_now.tzinfo)
                        if st < ref_now:
                            continue
                    except ValueError:
                        pass
                filtered.append(r)
            reminders = filtered
    return reminders


def generate_packing_checklist(
    scope: str = "domestic",
    companion: str = "solo",
    days: int = 3,
    tags: list[str] | None = None,
    weather_hints: list[str] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Build a tailored, checkable pre-trip packing & documents checklist."""
    tag_set = {t.lower() for t in (tags or [])}

    docs = ["身份证"] if scope == "domestic" else [
        "护照（确认有效期 > 6 个月）",
        "签证 / 港澳台通行证与有效签注",
        "机票与酒店确认单（电子+离线截图）",
        "境外流量卡 / eSIM + 国际漫游确认",
        "外币现金少量 + Visa/Mastercard 信用卡",
    ]
    if companion in ("parents", "kids"):
        docs.append("老人优待证 / 户口本或出生证明（如有优惠或儿童票）")

    essentials = [
        f"换洗衣物（按 {days} 天 + 1 套备用）",
        "舒适防磨步行鞋",
        "手机充电器 + 数据线 + 符合航空标准的充电宝",
        "基础洗漱与护肤小样",
        "常用药（肠胃药、晕车药、创可贴、退烧止痛）",
    ]
    if scope == "international":
        essentials.append("目标国标准电源转换插头")

    companion_items: list[str] = []
    if companion == "parents":
        companion_items += ["长辈日常慢性病处方药", "保温杯", "轻便折叠坐垫/护膝"]
    elif companion == "kids":
        companion_items += ["儿童退烧药与体温计", "便携零食与水杯", "湿巾/备用衣裤", "推车或背带（按年龄）"]
    elif companion == "commando":
        companion_items += ["轻量化双肩包", "便携能量棒/电解质粉", "防磨脚贴"]

    activity_items: list[str] = []
    if "beach" in tag_set or "海边" in tag_set:
        activity_items += ["泳衣与速干浴巾", "高倍防晒霜 + 晒后修复", "手机防水袋", "拖鞋/溯溪鞋"]
    if "hiking" in tag_set or "徒步" in tag_set:
        activity_items += ["防滑徒步鞋", "防风冲锋衣", "护膝/登山杖", "头灯与应急雨衣"]
    if "snow" in tag_set or "雪景" in tag_set:
        activity_items += ["防水防滑雪地靴", "触屏保暖手套/帽子/围巾", "墨镜（防雪盲）", "暖宝宝"]

    weather_items = list(weather_hints or [])
    if not weather_items:
        weather_items.append("轻便折叠晴雨伞（通用兜底）")

    def _wrap(items: list[str]) -> list[dict[str, Any]]:
        seen: list[str] = []
        for it in items:
            if it not in seen:
                seen.append(it)
        return [{"item": it, "done": False} for it in seen]

    result: dict[str, list[dict[str, Any]]] = {
        "证件与金融": _wrap(docs),
        "基础随身": _wrap(essentials),
        "气候适配": _wrap(weather_items),
    }
    if companion_items:
        result["同行人专属"] = _wrap(companion_items)
    if activity_items:
        result["玩法装备"] = _wrap(activity_items)
    return result
