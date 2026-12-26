"""Transparent true landed cash cost calculator & price snapshot diff engine.

Design rule:
- Only hard cash hidden costs (airport/station transfers, baggage fees, refund/change
  fee diffs, red-eye extra hotel nights, etc.) are added to the base price.
- Door-to-door time is NEVER converted into fake currency; it is presented in its own
  dedicated column so the user weighs money vs time transparently.
"""

from __future__ import annotations

import math
import re
from typing import Any

from .storage import load_trip, save_trip

HIDDEN_CASH_KEYS = (
    "origin_transfer",
    "dest_transfer",
    "ticket_fees",
    "baggage_fee",
    "refund_change_buffer",
    "extra_hotel_night",
    "seat_or_meal_fee",
    "other_cash",
)

DISCOUNT_KEYS = (
    "member_discount",
    "coupon_discount",
)

TIME_KEYS = (
    "origin_transfer_min",
    "buffer_min",
    "main_leg_min",
    "transfer_layover_min",
    "dest_transfer_min",
)


def save_live_quotes(trip: dict[str, Any], source: str, quotes: list[dict[str, Any]]) -> None:
    """Refresh one feed only if nothing changed during the remote query."""
    save_live_batches(trip, {source: quotes})


def save_live_batches(trip: dict[str, Any], batches: dict[str, list[dict]]) -> None:
    """Refresh successful feeds together, leaving manual and unavailable sources alone."""
    batches = {source: rows for source, rows in batches.items() if rows}
    if not batches:
        return
    if load_trip(trip["trip_id"]) != trip:
        raise ValueError("查询期间行程已变更，未保存本次报价，请重新查询。")
    kept = [q for q in trip["price_quotes"] if q.get("source") not in batches]
    for source, quotes in batches.items():
        fields = ("destination", "start_date", "end_date") if source.endswith("/hotel") else ("origin", "destination", "start_date")
        route = {field: trip[field] for field in fields}
        kept.extend({**q, "trip_query": route} for q in quotes)
    trip["price_quotes"] = kept
    save_trip(trip)


def selected_budget(trip: dict[str, Any]) -> str:
    """A past whole-trip snapshot is distinct from any new single-leg searches."""
    selected = trip.get("selected_plan") or {}
    if not selected or any(selected.get(k) != trip.get(k) for k in ("origin", "destination", "start_date", "end_date")):
        return ""
    cash = selected["cash"]
    label = "已计小计" if cash["missing"] else "计划费用"
    estimate = "，含估算" if cash["includes_estimates"] else ""
    missing = f"，另有 {len(cash['missing'])} 项待核" if cash["missing"] else ""
    return (f"选定时全员{label} ¥{cash['subtotal']:.2f}，人均 ¥{cash['per_person_subtotal']:.2f}"
            f"{estimate}{missing}。查询于 {selected['checked_at']}，未预订。")


def current_quotes(trip: dict[str, Any]) -> list[dict[str, Any]]:
    """Keep older automatic quotes on disk but do not reuse them after a route/date change."""
    return [
        q for q in trip.get("price_quotes") or []
        if not isinstance(q.get("trip_query"), dict) or all(trip.get(k) == v for k, v in q["trip_query"].items())
    ]


def previous_prices(snapshots: list[dict[str, Any]], items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Find the last observation of each item, even after checking another provider."""
    pending = {str(item.get("key") or item.get("label")) for item in items}
    previous = []
    for snapshot in reversed(snapshots):
        if not pending:
            break
        for item in snapshot["items"]:
            key = str(item.get("key") or item.get("label"))
            if key in pending:
                previous.append(item)
                pending.remove(key)
    return previous


def _num(val: Any) -> float:
    if val is None or val == "":
        return 0.0
    return float(val)


def _with_transfers(quote: dict[str, Any], transfers: dict[str, Any]) -> dict[str, Any]:
    """Use the actual station or airport on each ticket. Never infer a driving fare."""
    cash = dict(quote.get("hidden_cash_costs") or {})
    times = dict(quote.get("time_breakdown") or {})
    for stop, side in (("from_stop", "origin"), ("to_stop", "dest")):
        leg = transfers.get(quote.get(stop), {})
        if not isinstance(leg, dict):
            raise ValueError("接驳数据须按车站名或机场代码分组。")
        for field in ("cash", "minutes", "buffer_min"):
            value = leg.get(field)
            if value is None:
                continue
            if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
                raise ValueError("接驳费和耗时必须是非负数字。")
            if field == "cash":
                cash[side + "_transfer"] = value
            elif field == "minutes":
                times[side + "_transfer_min"] = value
            elif side == "origin":
                times["buffer_min"] = value
    if quote.get("main_leg_min"):
        times["main_leg_min"] = quote["main_leg_min"]
    return {**quote, "hidden_cash_costs": cash, "time_breakdown": times}


def evaluate_quote(quote: dict[str, Any], transfers: dict[str, Any] | None = None) -> dict[str, Any]:
    """Compute true landed cash cost and independent door-to-door duration."""
    flight = quote.get("source") in ("fliggy/flight", "fliggy_top/flight", "ctrip/flight", "wego/flight",
                                     "tourmind/flight", "kiwi/flight", "routeanyday/flight", "tuniu/flight") or (
        quote.get("mode") == "flight" and quote.get("price_origin") == "user_checkout")
    live_fare = flight or quote.get("source") in (
        "12306_live", "12306-mcp/get-tickets", "fliggy/train"
    )
    if live_fare:
        quote = _with_transfers(quote, transfers or {})
    base_fare = _num(quote.get("base_fare"))
    hidden_raw = quote.get("hidden_cash_costs") or {}
    fees = hidden_raw.get("ticket_fees")
    if fees is not None and (type(fees) not in (int, float) or not math.isfinite(fees) or fees < 0):
        raise ValueError("请填写非负数字作为机建燃油等附加税费，已含时可填 0。")
    hidden_breakdown = {k: round(_num(hidden_raw.get(k)), 2) for k in HIDDEN_CASH_KEYS if _num(hidden_raw.get(k)) != 0}
    hidden_total = round(sum(hidden_breakdown.values()), 2)

    discount_raw = quote.get("discounts") or {}
    discount_breakdown = {k: round(_num(discount_raw.get(k)), 2) for k in DISCOUNT_KEYS if _num(discount_raw.get(k)) != 0}
    discount_total = round(sum(discount_breakdown.values()), 2)

    true_cash_total = round(max(0.0, base_fare + hidden_total - discount_total), 2)
    missing_fees = flight and hidden_raw.get("ticket_fees") in (None, "")
    if missing_fees or (live_fare and any(hidden_raw.get(k) in (None, "") for k in ("origin_transfer", "dest_transfer"))):
        true_cash_total = None

    time_raw = quote.get("time_breakdown") or {}
    required_times = ("origin_transfer_min", "buffer_min", "main_leg_min", "dest_transfer_min")
    if live_fare and any(time_raw.get(k) in (None, "") for k in required_times):
        door_to_door_min = int(round(_num(quote.get("door_to_door_min"))))
    elif time_raw:
        door_to_door_min = int(round(sum(_num(time_raw.get(k)) for k in TIME_KEYS)))
    else:
        door_to_door_min = int(round(_num(quote.get("door_to_door_min"))))

    return {
        "id": quote.get("id", ""),
        "label": quote.get("label") or f"{quote.get('platform', 'unknown')} {quote.get('mode', '')}".strip(),
        "platform": quote.get("platform", ""),
        "mode": quote.get("mode", "other"),  # flight | train | air_rail | hotel | package
        "currency": quote.get("currency", "CNY"),
        "base_fare": round(base_fare, 2),
        "hidden_cash_total": hidden_total,
        "hidden_cash_display": (f"¥{hidden_total:.2f}" if true_cash_total is not None else
                                f"已知 ¥{hidden_total:.2f}，待补" if hidden_total else "待补"),
        "hidden_cash_breakdown": hidden_breakdown,
        "discount_total": discount_total,
        "discount_breakdown": discount_breakdown,
        "true_cash_total": true_cash_total,
        "cash_display": (f"¥{true_cash_total:.2f}".rstrip("0").rstrip(".") if true_cash_total is not None
                         else ("税费待核" if missing_fees else "接驳费待补")),
        "from_stop": quote.get("from_stop", ""),
        "to_stop": quote.get("to_stop", ""),
        "door_to_door_min": door_to_door_min,
        "door_to_door_display": format_duration(door_to_door_min) if door_to_door_min > 0 else "-",
        "refund_policy": quote.get("refund_policy", ""),
        "notes": quote.get("notes", ""),
        "url": quote.get("url", ""),
    }


def format_duration(minutes: int) -> str:
    if minutes <= 0:
        return "-"
    hours, rem = divmod(int(minutes), 60)
    if hours and rem:
        return f"{hours}h{rem:02d}m"
    if hours:
        return f"{hours}h"
    return f"{rem}m"


def _needs_rail_refresh(quote: dict[str, Any]) -> bool:
    """Old automatic quotes did not record whether access amounts were defaults."""
    if quote.get("source") in ("12306_live", "12306-mcp/get-tickets"):
        fare = quote.get("base_fare")
        return type(fare) not in (int, float) or not 0 < fare < math.inf
    if quote.get("source") or quote.get("platform") != "12306" or quote.get("mode") != "train":
        return False
    match = re.fullmatch(r"12306-([a-z0-9]+)-\d{4}-\d{2}-\d{2}", str(quote.get("id")))
    return bool(match and f"12306 {match[1]} (" in str(quote.get("label")).lower())


def compare_quotes(quotes: list[dict[str, Any]], transfers: dict[str, Any] | None = None) -> dict[str, Any]:
    """Evaluate and rank quotes transparently by true landed cash and door-to-door time."""
    if transfers is not None and not isinstance(transfers, dict):
        raise ValueError("请按实际车站名或机场代码提供接驳数据。")
    verified = [q for q in quotes if not _needs_rail_refresh(q)]
    if len(verified) != len(quotes):
        result = compare_quotes(verified, transfers)
        result["warnings"].append("部分 12306 报价缺票价或来自旧版自动比价，已跳过。请重新查票并核对接驳。")
        return result
    stays = [q for q in quotes if q.get("mode") == "hotel"]
    if stays and len(stays) != len(quotes):
        transport = compare_quotes([q for q in quotes if q.get("mode") != "hotel"], transfers)
        hotels = compare_quotes(stays)
        return {
            **transport, "count": len(quotes), "items": transport["items"] + hotels["items"],
            "lowest_hotel": hotels["lowest_true_cash"],
            "warnings": transport["warnings"] + hotels["warnings"] + ["交通与住宿分开排名，房费按整段住宿计算。"],
        }
    evaluated = [evaluate_quote(q, transfers) for q in quotes]
    if not evaluated:
        return {
            "count": 0,
            "items": [],
            "lowest_true_cash": None,
            "lowest_hotel": None,
            "lowest_base_fare": None,
            "fastest_door_to_door": None,
            "warnings": [],
        }

    def cash_order(item: dict[str, Any]) -> float:
        return item["true_cash_total"] if item["true_cash_total"] is not None else math.inf

    by_true_cash = sorted(evaluated, key=lambda x: (cash_order(x), x["door_to_door_min"] or 10**9, x["base_fare"]))
    by_base_fare = sorted(evaluated, key=lambda x: x["base_fare"])
    with_time = [x for x in evaluated if x["door_to_door_min"] > 0]
    fastest = min(with_time, key=lambda x: (x["door_to_door_min"], cash_order(x))) if with_time else None

    cheapest = by_true_cash[0] if by_true_cash[0]["true_cash_total"] is not None else None
    cheapest_base = by_base_fare[0]
    warnings: list[str] = []

    if by_true_cash[-1]["true_cash_total"] is None:
        warnings.append("部分票价缺少接驳费或税费，未参与最低落地价排名。确认免费或已含时可填 0。")
    if cheapest and cheapest_base["true_cash_total"] is not None and cash_order(cheapest_base) > cash_order(cheapest):
        diff = round(cheapest_base["true_cash_total"] - cheapest["true_cash_total"], 2)
        warnings.append(
            f"隐性成本反转提示：「{cheapest_base['label']}」票面裸价最低(¥{cheapest_base['base_fare']:.0f})，"
            f"但算上硬性接驳/行李/红眼成本后真实落地为 ¥{cheapest_base['true_cash_total']:.0f}，"
            f"反而比「{cheapest['label']}」(¥{cheapest['true_cash_total']:.0f}) 贵 ¥{diff:.0f}。"
        )

    for item in by_true_cash:
        item["delta_vs_cheapest_cash"] = (
            round(item["true_cash_total"] - cheapest["true_cash_total"], 2)
            if cheapest and item["true_cash_total"] is not None else None
        )
        if fastest and item["door_to_door_min"] > 0:
            item["delta_vs_fastest_min"] = item["door_to_door_min"] - fastest["door_to_door_min"]
        else:
            item["delta_vs_fastest_min"] = None

    return {
        "count": len(by_true_cash),
        "items": by_true_cash,
        "lowest_true_cash": cheapest,
        "lowest_hotel": cheapest if stays else None,
        "lowest_base_fare": cheapest_base,
        "fastest_door_to_door": fastest,
        "warnings": warnings,
    }


def compare_offpeak_windows(windows: list[dict[str, Any]]) -> dict[str, Any]:
    """Compare total trip costs across candidate date windows to highlight off-peak savings.

    Each item: {"label": "五一正期", "start_date": "2026-05-01", "end_date": "2026-05-04",
                "transport_total": 1800, "hotel_total": 2400, "crowd_level": "high"}
    """
    if not windows:
        return {"windows": [], "best_offpeak": None, "peak_baseline": None, "max_savings": 0.0}

    enriched = []
    for w in windows:
        transport = _num(w.get("transport_total"))
        hotel = _num(w.get("hotel_total"))
        other = _num(w.get("other_total"))
        total = round(transport + hotel + other, 2)
        enriched.append(
            {
                "label": w.get("label") or f"{w.get('start_date', '')}~{w.get('end_date', '')}",
                "start_date": w.get("start_date", ""),
                "end_date": w.get("end_date", ""),
                "transport_total": round(transport, 2),
                "hotel_total": round(hotel, 2),
                "other_total": round(other, 2),
                "total": total,
                "crowd_level": w.get("crowd_level", "medium"),
            }
        )

    best = min(enriched, key=lambda x: x["total"])
    peak = max(enriched, key=lambda x: x["total"])
    max_savings = round(peak["total"] - best["total"], 2)
    pct = round((max_savings / peak["total"]) * 100, 1) if peak["total"] > 0 else 0.0

    for item in enriched:
        item["savings_vs_peak"] = round(peak["total"] - item["total"], 2)
        item["savings_pct"] = round((item["savings_vs_peak"] / peak["total"]) * 100, 1) if peak["total"] > 0 else 0.0

    return {
        "windows": sorted(enriched, key=lambda x: x["total"]),
        "best_offpeak": best,
        "peak_baseline": peak,
        "max_savings": max_savings,
        "max_savings_pct": pct,
    }


def diff_price_snapshots(
    previous: list[dict[str, Any]],
    current: list[dict[str, Any]],
    target_price: float | None = None,
) -> dict[str, Any]:
    """Compare previous vs current price snapshots to detect price drops or target hits."""
    prev_map = {str(item.get("key") or item.get("label")): item for item in previous}
    changes: list[dict[str, Any]] = []
    alerts: list[str] = []

    for cur in current:
        key = str(cur.get("key") or cur.get("label"))
        cur_price = _num(cur.get("price"))
        prev = prev_map.get(key)
        prev_price = _num(prev.get("price")) if prev else None
        delta = round(cur_price - prev_price, 2) if prev_price is not None else 0.0
        target = _num(cur.get("target_price")) if cur.get("target_price") is not None else target_price
        hit_target = bool(target is not None and target > 0 and cur_price <= target)

        entry = {
            "key": key,
            "platform": cur.get("platform", ""),
            "prev_price": prev_price,
            "current_price": cur_price,
            "delta": delta,
            "availability": cur.get("availability", ""),
            "target_price": target,
            "hit_target": hit_target,
        }
        changes.append(entry)

        if hit_target:
            alerts.append(f"命中目标价：{key} 当前 ¥{cur_price:.0f} (<= 目标价 ¥{target:.0f})")
        elif prev_price is not None and delta <= -30:
            alerts.append(f"降价提醒：{key} 从 ¥{prev_price:.0f} 降至 ¥{cur_price:.0f} (省 ¥{abs(delta):.0f})")
        elif prev_price is not None and delta >= 80:
            alerts.append(f"涨价预警：{key} 上涨 ¥{delta:.0f} 至 ¥{cur_price:.0f}，建议尽快锁定或换备选")

    return {"changes": changes, "alerts": alerts}


def render_comparison_markdown(result: dict[str, Any]) -> str:
    """Format a compare_quotes() result as a clean Markdown table."""
    items = result.get("items", [])
    if not items:
        return "\n".join(["暂无可比价方案。", *result.get("warnings", [])])

    lines = [
        "| 方案 | 平台 | 方式 | 票面裸价 | 硬性隐性现金 | 优惠 | **真实落地总现金** | **门到门总耗时** | 退改/备注 |",
        "|---|---|---|---:|---:|---:|---:|---:|---|",
    ]
    for it in items:
        disc_note = f"-¥{it['discount_total']:.2f}" if it["discount_total"] else "¥0"
        remark = " / ".join(x for x in (it.get("refund_policy"), it.get("notes")) if x) or "-"
        lines.append(
            f"| {it['label']} | {it['platform'] or '-'} | {it['mode']} | "
            f"¥{it['base_fare']:.2f} | {it['hidden_cash_display']} | {disc_note} | "
            f"**{it['cash_display']}** | **{it['door_to_door_display']}** | {remark} |"
        )
    if result.get("warnings"):
        lines.append("")
        for w in result["warnings"]:
            lines.append(f"> ⚠️ {w}")
    return "\n".join(lines)
