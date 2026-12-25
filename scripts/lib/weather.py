"""Zero-API-key weather forecast & Plan B alert evaluation using Open-Meteo."""

from __future__ import annotations

import datetime as dt
import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

WMO_DESC: dict[int, str] = {
    0: "晴",
    1: "大部晴朗",
    2: "多云",
    3: "阴",
    45: "雾",
    48: "冻雾",
    51: "小毛毛雨",
    53: "毛毛雨",
    55: "浓毛毛雨",
    61: "小雨",
    63: "中雨",
    65: "大雨",
    71: "小雪",
    73: "中雪",
    75: "大雪",
    80: "阵雨",
    81: "中阵雨",
    82: "强阵雨",
    95: "雷阵雨",
    96: "雷阵雨伴冰雹",
    99: "强雷阵雨伴冰雹",
}

WEEKDAY_ZH = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")


def _weekday_zh(date_str: str) -> str:
    try:
        return WEEKDAY_ZH[dt.date.fromisoformat(date_str).weekday()]
    except ValueError:
        return ""


def is_rain_or_storm_day(day: dict[str, Any]) -> bool:
    """Return True when a day has meaningful rain/snow/thunderstorm risk."""
    precip_prob = int(day.get("precip_prob_max") or 0)
    precip_mm = float(day.get("precip_sum_mm") or 0.0)
    code = int(day.get("weather_code") or 0)
    weather_text = str(day.get("weather") or "")

    if precip_prob >= 50 or precip_mm >= 5.0:
        return True
    has_precip_label = code >= 51 or any(k in weather_text for k in ("雨", "雪", "雹"))
    if has_precip_label and (precip_prob >= 35 or precip_mm >= 1.5):
        return True
    return False


def _format_shift_zh(shift_days: int) -> str:
    if shift_days == 0:
        return "原定日期"
    if shift_days > 0:
        return f"推迟 {shift_days} 天"
    return f"提前 {abs(shift_days)} 天"


def _format_temp_range(day: dict[str, Any]) -> str:
    tmin = day.get("temp_min")
    tmax = day.get("temp_max")
    if tmin is not None and tmax is not None:
        return f"{tmin:.0f}~{tmax:.0f}°C"
    return ""


def evaluate_date_change_options(
    all_days: list[dict[str, Any]],
    start_date: str,
    end_date: str,
    max_alternatives: int = 3,
) -> dict[str, Any]:
    """Check if requested dates have rain risk and rank drier nearby same-length windows."""
    req_start = dt.date.fromisoformat(start_date)
    req_end = dt.date.fromisoformat(end_date)
    trip_len = max(1, (req_end - req_start).days + 1)

    req_days = [d for d in all_days if start_date <= d["date"] <= end_date]
    rainy_req = [
        {
            "date": d["date"],
            "weekday": d.get("weekday") or _weekday_zh(d["date"]),
            "weather": d.get("weather", ""),
            "precip_prob_max": int(d.get("precip_prob_max") or 0),
            "precip_sum_mm": round(float(d.get("precip_sum_mm") or 0.0), 1),
        }
        for d in req_days
        if is_rain_or_storm_day(d)
    ]
    should_confirm = len(rainy_req) > 0
    req_total_mm = round(sum(float(d.get("precip_sum_mm") or 0.0) for d in req_days), 1)

    # Evaluate every contiguous same-length window within all_days
    candidates: list[dict[str, Any]] = []
    for i in range(0, max(0, len(all_days) - trip_len + 1)):
        chunk = all_days[i : i + trip_len]
        c_start = dt.date.fromisoformat(chunk[0]["date"])
        c_end = dt.date.fromisoformat(chunk[-1]["date"])
        if (c_end - c_start).days != trip_len - 1:
            continue
        is_req = chunk[0]["date"] == start_date and chunk[-1]["date"] == end_date
        rainy_cnt = sum(1 for d in chunk if is_rain_or_storm_day(d))
        total_mm = round(sum(float(d.get("precip_sum_mm") or 0.0) for d in chunk), 1)
        max_prob = max((int(d.get("precip_prob_max") or 0) for d in chunk), default=0)
        shift_days = (c_start - req_start).days

        if rainy_cnt == 0 and max_prob < 35 and total_mm < 1.0:
            rating = "ideal"
        elif rainy_cnt == 0:
            rating = "good"
        else:
            rating = "rainy"

        day_briefs = []
        for d in chunk:
            wd = d.get("weekday") or _weekday_zh(d["date"])
            tr = _format_temp_range(d)
            brief = f"{d['date'][5:]}({wd}) {d.get('weather', '')}"
            if tr:
                brief += f" {tr}"
            day_briefs.append(brief)

        candidates.append(
            {
                "start_date": chunk[0]["date"],
                "end_date": chunk[-1]["date"],
                "days": trip_len,
                "shift_days": shift_days,
                "shift_label": _format_shift_zh(shift_days),
                "is_requested": is_req,
                "rainy_days": rainy_cnt,
                "total_precip_mm": total_mm,
                "max_precip_prob": max_prob,
                "rating": rating,
                "summary": " / ".join(day_briefs),
            }
        )

    alternatives = [
        w
        for w in candidates
        if not w["is_requested"]
        and (
            w["rainy_days"] < len(rainy_req)
            or (w["rainy_days"] == 0)
            or (w["rainy_days"] == len(rainy_req) and w["total_precip_mm"] < req_total_mm - 2.0)
        )
    ]
    alternatives.sort(
        key=lambda w: (
            w["rainy_days"],
            w["total_precip_mm"],
            w["max_precip_prob"],
            abs(w["shift_days"]),
            0 if w["shift_days"] > 0 else 1,
        )
    )
    top_alternatives = alternatives[:max_alternatives]

    suggested_options: list[dict[str, Any]] = []
    if should_confirm:
        for alt in top_alternatives:
            date_span = (
                alt["start_date"]
                if alt["start_date"] == alt["end_date"]
                else f"{alt['start_date']} ~ {alt['end_date']}"
            )
            rain_note = (
                "无明显降雨"
                if alt["rainy_days"] == 0
                else f"仅 {alt['rainy_days']} 天有雨，降水更少"
            )
            suggested_options.append(
                {
                    "action": "reschedule",
                    "start_date": alt["start_date"],
                    "end_date": alt["end_date"],
                    "shift_days": alt["shift_days"],
                    "label": f"改期到 {date_span}（{alt['shift_label']}｜{rain_note}｜{alt['summary']}）",
                }
            )
        suggested_options.append(
            {
                "action": "keep_date",
                "start_date": start_date,
                "end_date": end_date,
                "label": f"保留原日期（{start_date} ~ {end_date}），行程以室内/雨天 Plan B 为主",
            }
        )
        suggested_options.append(
            {
                "action": "change_destination",
                "label": "日期不便调整，换一个同期天气更好的目的地",
            }
        )

    prompt_guidance = (
        "所选日期存在降雨/恶劣天气风险：请先展示目标日期与附近几天天气对比，并向用户提供改期/保留原日期/换目的地选项；待用户确认日期后再继续查价与细化行程。"
        if should_confirm
        else "所选日期暂无明显降雨风险，可直接按原定日期推进后续规划。"
    )

    return {
        "should_confirm_date": should_confirm,
        "rainy_dates": rainy_req,
        "alternative_windows": top_alternatives,
        "suggested_options": suggested_options,
        "prompt_guidance": prompt_guidance,
    }


def _http_get_json(url: str, timeout: int = 12) -> dict[str, Any]:
    req = urllib.request.Request(url, headers={"User-Agent": "WayGo-Skill/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def geocode_city(city: str) -> dict[str, Any] | None:
    """Resolve a city name to latitude/longitude using Open-Meteo Geocoding API."""
    params = urllib.parse.urlencode({"name": city, "count": 3, "language": "zh", "format": "json"})
    url = f"https://geocoding-api.open-meteo.com/v1/search?{params}"
    data = _http_get_json(url)
    results = data.get("results") or []
    if not results:
        return None
    top = results[0]
    return {
        "name": top.get("name", city),
        "country": top.get("country", ""),
        "admin1": top.get("admin1", ""),
        "latitude": top["latitude"],
        "longitude": top["longitude"],
        "timezone": top.get("timezone", "auto"),
    }


def evaluate_plan_b(days: list[dict[str, Any]]) -> dict[str, Any]:
    """Inspect daily forecast rows and flag rain / extreme temp Plan B triggers."""
    alerts: list[dict[str, Any]] = []
    packing_hints: set[str] = set()

    for d in days:
        reasons: list[str] = []
        precip_prob = d.get("precip_prob_max") or 0
        precip_mm = d.get("precip_sum_mm") or 0.0
        tmax = d.get("temp_max")
        tmin = d.get("temp_min")

        if is_rain_or_storm_day(d):
            reasons.append(f"降水风险高（概率 {precip_prob}%，约 {precip_mm:.1f}mm），建议先确认是否改期，或切换室内 Plan B")
            packing_hints.add("雨具（折叠伞/轻便雨衣）+ 防水鞋套")
        if tmax is not None and tmax >= 34:
            reasons.append(f"高温预警（最高 {tmax:.0f}°C），建议午间避晒安排室内馆/咖啡茶馆")
            packing_hints.add("防晒霜 + 遮阳帽/墨镜 + 电解质水")
        if tmin is not None and tmin <= 3:
            reasons.append(f"低温预警（最低 {tmin:.0f}°C），注意保暖防风")
            packing_hints.add("羽绒服/抓绒保暖层 + 暖宝宝")
        if tmax is not None and tmin is not None and (tmax - tmin) >= 12:
            reasons.append(f"昼夜温差大（{tmin:.0f}°C ~ {tmax:.0f}°C），建议洋葱式穿衣")
            packing_hints.add("轻便防风外套（应对早晚大温差）")

        if reasons:
            alerts.append({"date": d["date"], "weather": d["weather"], "reasons": reasons})

    return {
        "needs_plan_b": len(alerts) > 0,
        "alerts": alerts,
        "packing_hints": sorted(packing_hints),
    }


def fetch_weather(city: str, start_date: str, end_date: str, nearby_days: int = 3) -> dict[str, Any]:
    """Fetch daily weather forecast for a city, including nearby days for rain-reschedule options."""
    try:
        geo = geocode_city(city)
        if not geo:
            return {"ok": False, "error": f"未能定位城市：{city}", "city": city}

        today = dt.date.today()
        req_start = dt.date.fromisoformat(start_date)
        req_end = dt.date.fromisoformat(end_date)
        if req_end < req_start:
            req_end = req_start
            end_date = start_date
        max_forecast = today + dt.timedelta(days=15)

        if req_start > max_forecast:
            return {
                "ok": False,
                "out_of_range": True,
                "city": geo["name"],
                "message": (
                    f"出发日期 {start_date} 距今超过 15 天，暂无精确逐日预报。"
                    "建议先按季节气候规划并预留 Plan B，待行前 3 天再执行一次复查。"
                ),
            }

        clamped_start = max(today, req_start)
        clamped_end = min(max_forecast, req_end)

        margin = max(0, int(nearby_days))
        max_back = max(0, (clamped_start - today).days)
        max_fwd = max(0, (max_forecast - clamped_end).days)
        lookback = min(margin, max_back)
        lookahead = min(margin, max_fwd)
        if margin > 0:
            if lookback < margin:
                lookahead = min(max_fwd, lookahead + (margin - lookback))
            elif lookahead < margin:
                lookback = min(max_back, lookback + (margin - lookahead))

        fetch_start = max(today, clamped_start - dt.timedelta(days=lookback))
        fetch_end = min(max_forecast, clamped_end + dt.timedelta(days=lookahead))

        params = urllib.parse.urlencode(
            {
                "latitude": geo["latitude"],
                "longitude": geo["longitude"],
                "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_sum,precipitation_probability_max",
                "timezone": geo["timezone"] or "auto",
                "start_date": fetch_start.isoformat(),
                "end_date": fetch_end.isoformat(),
            }
        )
        url = f"https://api.open-meteo.com/v1/forecast?{params}"
        raw = _http_get_json(url)
        daily = raw.get("daily") or {}
        dates = daily.get("time") or []

        nearby_rows: list[dict[str, Any]] = []
        for idx, day_str in enumerate(dates):
            code = int((daily.get("weather_code") or [0])[idx] or 0)
            nearby_rows.append(
                {
                    "date": day_str,
                    "weekday": _weekday_zh(day_str),
                    "in_requested_range": start_date <= day_str <= end_date,
                    "weather_code": code,
                    "weather": WMO_DESC.get(code, f"天气码{code}"),
                    "temp_max": (daily.get("temperature_2m_max") or [None])[idx],
                    "temp_min": (daily.get("temperature_2m_min") or [None])[idx],
                    "precip_sum_mm": (daily.get("precipitation_sum") or [0.0])[idx] or 0.0,
                    "precip_prob_max": (daily.get("precipitation_probability_max") or [0])[idx] or 0,
                }
            )

        days = [d for d in nearby_rows if d["in_requested_range"]]
        plan_b = evaluate_plan_b(days)
        date_change_advisory = evaluate_date_change_options(nearby_rows, start_date, end_date)
        return {
            "ok": True,
            "city": geo["name"],
            "location": geo,
            "requested_range": [start_date, end_date],
            "forecast_range": [clamped_start.isoformat(), clamped_end.isoformat()],
            "nearby_range": [fetch_start.isoformat(), fetch_end.isoformat()],
            "days": days,
            "nearby_days": nearby_rows,
            "plan_b": plan_b,
            "date_change_advisory": date_change_advisory,
        }
    except (urllib.error.URLError, TimeoutError, ValueError, KeyError) as exc:
        return {"ok": False, "error": f"天气接口暂不可用：{exc}", "city": city}
