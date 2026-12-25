"""Transparent true landed cash cost calculator & price snapshot diff engine.

Design rule:
- Only hard cash hidden costs (airport/station transfers, baggage fees, refund/change
  fee diffs, red-eye extra hotel nights, etc.) are added to the base price.
- Door-to-door time is NEVER converted into fake currency; it is presented in its own
  dedicated column so the user weighs money vs time transparently.
"""

from __future__ import annotations

from typing import Any

HIDDEN_CASH_KEYS = (
    "origin_transfer",
    "dest_transfer",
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


def _num(val: Any) -> float:
    if val is None or val == "":
        return 0.0
    return float(val)


def evaluate_quote(quote: dict[str, Any]) -> dict[str, Any]:
    """Compute true landed cash cost and independent door-to-door duration."""
    base_fare = _num(quote.get("base_fare"))
    hidden_raw = quote.get("hidden_cash_costs") or {}
    hidden_breakdown = {k: round(_num(hidden_raw.get(k)), 2) for k in HIDDEN_CASH_KEYS if _num(hidden_raw.get(k)) != 0}
    hidden_total = round(sum(hidden_breakdown.values()), 2)

    discount_raw = quote.get("discounts") or {}
    discount_breakdown = {k: round(_num(discount_raw.get(k)), 2) for k in DISCOUNT_KEYS if _num(discount_raw.get(k)) != 0}
    discount_total = round(sum(discount_breakdown.values()), 2)

    true_cash_total = round(max(0.0, base_fare + hidden_total - discount_total), 2)

    time_raw = quote.get("time_breakdown") or {}
    if time_raw:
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
        "hidden_cash_breakdown": hidden_breakdown,
        "discount_total": discount_total,
        "discount_breakdown": discount_breakdown,
        "true_cash_total": true_cash_total,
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


def compare_quotes(quotes: list[dict[str, Any]]) -> dict[str, Any]:
    """Evaluate and rank quotes transparently by true landed cash and door-to-door time."""
    evaluated = [evaluate_quote(q) for q in quotes]
    if not evaluated:
        return {
            "count": 0,
            "items": [],
            "lowest_true_cash": None,
            "lowest_base_fare": None,
            "fastest_door_to_door": None,
            "warnings": [],
        }

    by_true_cash = sorted(evaluated, key=lambda x: (x["true_cash_total"], x["door_to_door_min"] or 10**9))
    by_base_fare = sorted(evaluated, key=lambda x: x["base_fare"])
    with_time = [x for x in evaluated if x["door_to_door_min"] > 0]
    fastest = min(with_time, key=lambda x: (x["door_to_door_min"], x["true_cash_total"])) if with_time else None

    cheapest = by_true_cash[0]
    cheapest_base = by_base_fare[0]
    warnings: list[str] = []

    if cheapest_base["label"] != cheapest["label"]:
        diff = round(cheapest_base["true_cash_total"] - cheapest["true_cash_total"], 2)
        warnings.append(
            f"隐性成本反转提示：「{cheapest_base['label']}」票面裸价最低(¥{cheapest_base['base_fare']:.0f})，"
            f"但算上硬性接驳/行李/红眼成本后真实落地为 ¥{cheapest_base['true_cash_total']:.0f}，"
            f"反而比「{cheapest['label']}」(¥{cheapest['true_cash_total']:.0f}) 贵 ¥{diff:.0f}。"
        )

    for item in by_true_cash:
        item["delta_vs_cheapest_cash"] = round(item["true_cash_total"] - cheapest["true_cash_total"], 2)
        if fastest and item["door_to_door_min"] > 0:
            item["delta_vs_fastest_min"] = item["door_to_door_min"] - fastest["door_to_door_min"]
        else:
            item["delta_vs_fastest_min"] = None

    return {
        "count": len(by_true_cash),
        "items": by_true_cash,
        "lowest_true_cash": cheapest,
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
        return "暂无可比价方案。"

    lines = [
        "| 方案 | 平台 | 方式 | 票面裸价 | 硬性隐性现金 | 优惠 | **真实落地总现金** | **门到门总耗时** | 退改/备注 |",
        "|---|---|---|---:|---:|---:|---:|---:|---|",
    ]
    for it in items:
        hidden_note = f"+¥{it['hidden_cash_total']:.0f}" if it["hidden_cash_total"] else "¥0"
        disc_note = f"-¥{it['discount_total']:.0f}" if it["discount_total"] else "¥0"
        remark = " / ".join(x for x in (it.get("refund_policy"), it.get("notes")) if x) or "-"
        lines.append(
            f"| {it['label']} | {it['platform'] or '-'} | {it['mode']} | "
            f"¥{it['base_fare']:.0f} | {hidden_note} | {disc_note} | "
            f"**¥{it['true_cash_total']:.0f}** | **{it['door_to_door_display']}** | {remark} |"
        )
    if result.get("warnings"):
        lines.append("")
        for w in result["warnings"]:
            lines.append(f"> ⚠️ {w}")
    return "\n".join(lines)
