"""Reference prices for single adult domestic nonstops. See references/domestic-search.md."""

from __future__ import annotations

import re
from decimal import Decimal, ROUND_HALF_UP

# Ordinary single tickets to a common metro station, in CNY. No origin address is inferred.
# Shanghai Metro, Beijing Metro distance tariffs and Shenzhen route prices, 2026-12-25.
METRO = {
    "杭州": ("定安路", {"杭州东": 4, "HGH": 7}),
    "上海": ("人民广场", {"上海": 3, "上海南": 5, "上海松江": 10, "上海虹桥": 7,
                       "PVG": 10, "SHA": 7, "SHA-T1": 6}),
    "北京": ("西单", {"北京": 3, "北京南": 3, "北京西": 3, "北京北": 3, "北京丰台": 4,
                    "北京朝阳": 5, "PEK": 25 + 4, "PKX": 35 + 4}),
    "深圳": ("福田站", {"深圳": 4, "深圳北": 4, "深圳东": 4, "福田": 0, "SZX": 7}),
}

# IATA, Chinese airport name, rounded WGS84 lat/lon from OurAirports (public domain).
_AIRPORTS = {
    "PEK": ("首都", 40.08, 116.60), "PKX": ("大兴", 39.50, 116.41),
    "PVG": ("浦东", 31.14, 121.81), "SHA": ("虹桥", 31.20, 121.33),
    "CAN": ("白云", 23.39, 113.30), "SZX": ("宝安", 22.64, 113.80),
    "CTU": ("双流", 30.56, 103.95), "TFU": ("天府", 30.31, 104.44),
    "HGH": ("萧山", 30.24, 120.43), "NKG": ("禄口", 31.74, 118.87),
    "CSX": ("黄花", 28.19, 113.22), "WUH": ("天河", 30.77, 114.21),
    "CKG": ("江北", 29.71, 106.65), "XIY": ("咸阳", 34.44, 108.76),
    "XMN": ("高崎", 24.54, 118.13), "TAO": ("胶东", 36.36, 120.09),
    "KMG": ("长水", 25.11, 102.94), "SYX": ("凤凰", 18.30, 109.41),
    "HAK": ("美兰", 19.93, 110.46), "KWL": ("两江", 25.22, 110.04),
    "HRB": ("太平", 45.62, 126.25), "SHE": ("桃仙", 41.64, 123.48),
    "DLC": ("周水子", 38.97, 121.54), "TSN": ("滨海", 39.12, 117.35),
    "CGO": ("新郑", 34.53, 113.85), "TNA": ("遥墙", 36.86, 117.22),
    "FOC": ("长乐", 25.93, 119.67), "KWE": ("龙洞堡", 26.54, 106.80),
    "URC": ("天山", 43.91, 87.48), "LHW": ("中川", 36.52, 103.62),
    "XNN": ("曹家堡", 36.53, 102.04), "NGB": ("栎社", 29.83, 121.46),
    "WUX": ("硕放", 31.50, 120.43), "ZUH": ("金湾", 22.01, 113.38),
    "SWA": ("潮汕", 23.55, 116.50), "YTY": ("扬州泰州", 32.56, 119.72),
    "LJG": ("三义", 26.68, 100.24), "DLU": ("凤仪", 25.65, 100.32),
    "LXA": ("贡嘎", 29.30, 90.91), "JJN": ("晋江", 24.80, 118.59),
}


def stop_key(stop: str, city: str, flight: bool) -> str:
    if not flight or stop in _AIRPORTS:
        return stop
    name = stop.replace(" ", "").removeprefix(city)
    name = re.sub(r"(?:(?:国际)?机场)?(?:T\d+)?$", "", name)
    return next((code for code, data in _AIRPORTS.items() if name == data[0]), stop)


def metro_reference(city: str, stop: str, key: str, clock: str, departing: bool, flight: bool) -> tuple | None:
    if city not in METRO:
        return None
    # Conservative daytime window only. This is a cost scenario, not a timetable check.
    earliest = "08:00" if flight and departing else "07:00"
    if not clock or not earliest <= clock < "22:00":
        return None
    anchor, fares = METRO[city]
    if city == "杭州" and flight and (clock < "09:00" if departing else clock >= "21:30"):
        return None  # Allow for airport processing and a long ride to/from the centre.
    if key == "SHA" and stop.endswith("T1"):
        key = "SHA-T1"
    if key in fares:
        return city + anchor, fares[key]
    return None


# Exact station pairs only. These are public reference prices, not live journey requests.
HANGZHOU_METRO_SOURCES = {
    "杭州东": "https://hz.bendibao.com/ditie/hc/dinganlu_huochedongzhan.shtml",
    "HGH": "https://hk.trip.com/transport/metro/hangzhou-line-1.html",
}
HANGZHOU_TAXI = "https://zfgb.hangzhou.gov.cn/11/105220253/t121220253054/519507.shtml"


def metro_pair(city, a, b, adults=1):
    if city.removesuffix("市") != "杭州":
        return None
    names = {"杭州东站": "杭州东", "火车东站": "杭州东", "萧山国际机场": "HGH",
             "杭州萧山国际机场": "HGH", "杭州东": "杭州东", "HGH": "HGH"}
    for anchor, station in ((a, b), (b, a)):
        key = names.get(station)
        if anchor in ("定安路", "定安路站", "定安路地铁站") and key:
            unit = METRO["杭州"][1][key]
            return {"from": a, "to": b, "mode": "transit", "unit_cash": unit, "units": adults,
                    "unit": "person", "cash": unit * adults, "estimated": True, "minutes": None,
                    "source": "metro_reference", "source_url": HANGZHOU_METRO_SOURCES[key],
                    "lines": ["杭州地铁1号线"], "timetable_checked": False}
    return None


def taxi_reference(city, start, end, distance_km, adults=1):
    """Daytime distance component only. Never derive the meter price from a straight line."""
    if city.removesuffix("市") != "杭州" or not 0 < distance_km <= 60:
        return None
    # Deliberately narrow coverage around the urban core and airport, excluding Lin'an.
    if not all(30.15 <= p["lat"] <= 30.39 and 120.05 <= p["lng"] <= 120.46 for p in (start, end)):
        return None
    km = Decimal(str(distance_km))
    fare = 13 + max(km - 3, 0) * Decimal("2.5") + max(km - 10, 0) * Decimal("1.25")
    unit = int(fare.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    cars = (adults + 3) // 4
    return {"source": "hangzhou_meter", "source_url": HANGZHOU_TAXI, "estimated": True,
            "basis": "daytime_distance_only", "distance_km": distance_km, "unit": "vehicle",
            "unit_cash": unit, "units": cars, "cash": unit * cars, "included_in_total": False,
            "excludes": ["低速等候", "夜间及节假日加收", "过路费", "燃油附加费", "特殊车型和区域附加费"]}
