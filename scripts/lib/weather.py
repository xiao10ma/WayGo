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

        if precip_prob >= 50 or precip_mm >= 5.0:
            reasons.append(f"降水风险高（概率 {precip_prob}%，约 {precip_mm:.1f}mm），建议切换室内 Plan B")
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


def fetch_weather(city: str, start_date: str, end_date: str) -> dict[str, Any]:
    """Fetch daily weather forecast for a city and date window (up to 16 days ahead)."""
    try:
        geo = geocode_city(city)
        if not geo:
            return {"ok": False, "error": f"未能定位城市：{city}", "city": city}

        today = dt.date.today()
        req_start = dt.date.fromisoformat(start_date)
        req_end = dt.date.fromisoformat(end_date)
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
        params = urllib.parse.urlencode(
            {
                "latitude": geo["latitude"],
                "longitude": geo["longitude"],
                "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_sum,precipitation_probability_max",
                "timezone": geo["timezone"] or "auto",
                "start_date": clamped_start.isoformat(),
                "end_date": clamped_end.isoformat(),
            }
        )
        url = f"https://api.open-meteo.com/v1/forecast?{params}"
        raw = _http_get_json(url)
        daily = raw.get("daily") or {}
        dates = daily.get("time") or []

        days: list[dict[str, Any]] = []
        for idx, day_str in enumerate(dates):
            code = int((daily.get("weather_code") or [0])[idx] or 0)
            days.append(
                {
                    "date": day_str,
                    "weather_code": code,
                    "weather": WMO_DESC.get(code, f"天气码{code}"),
                    "temp_max": (daily.get("temperature_2m_max") or [None])[idx],
                    "temp_min": (daily.get("temperature_2m_min") or [None])[idx],
                    "precip_sum_mm": (daily.get("precipitation_sum") or [0.0])[idx] or 0.0,
                    "precip_prob_max": (daily.get("precipitation_probability_max") or [0])[idx] or 0,
                }
            )

        plan_b = evaluate_plan_b(days)
        return {
            "ok": True,
            "city": geo["name"],
            "location": geo,
            "requested_range": [start_date, end_date],
            "forecast_range": [clamped_start.isoformat(), clamped_end.isoformat()],
            "days": days,
            "plan_b": plan_b,
        }
    except (urllib.error.URLError, TimeoutError, ValueError, KeyError) as exc:
        return {"ok": False, "error": f"天气接口暂不可用：{exc}", "city": city}
