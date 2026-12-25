"""Reference prices for single adult domestic nonstops. See references/domestic-search.md."""

from __future__ import annotations

import datetime as dt
import http.client
import re
import urllib.request

from .routemap import haversine_km

# Ordinary single tickets to a common metro station, in CNY. No origin address is inferred.
# Shanghai Metro, Beijing Metro distance tariffs and Shenzhen route prices, 2026-12-25.
METRO = {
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
    if key == "SHA" and stop.endswith("T1"):
        key = "SHA-T1"
    if key in fares:
        return city + anchor, fares[key]
    return None


# First day of ticket ISSUE, short (<=800 km), long (>800 km). Review monthly.
_FUEL = (dt.date(2026, 12, 5), 80, 150)
_NOTICE = re.compile(
    r"我司自(\d{4})年(\d{1,2})月(\d{1,2})日零时（含）起（以出票时间为准），调整吉祥航空国内航线"
    r".{0,150}?800公里（含）以下航线每位旅客征收(\d{1,3})元/段，800公里以上航段每位旅客征收(\d{1,3})元/段"
)


def _current(start: dt.date, today: dt.date) -> bool:
    # Stop carrying forward any rate on the next monthly review date.
    month = (start.replace(day=1) + dt.timedelta(days=32)).replace(day=5)
    return start <= today < month


def fuel_schedule(refresh: bool) -> tuple[dt.date, int, int] | None:
    today = dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).date()
    if _current(_FUEL[0], today):
        return _FUEL
    if not refresh:
        return None
    # Public airline notice, no route, traveler or credentials in the request.
    try:
        with urllib.request.urlopen("https://www.juneyaoair.com/", timeout=3) as response:
            page = response.read(1_000_000).decode("utf-8")
        valid = []
        for match in _NOTICE.findall(page):
            year, month, day, short, long = map(int, match)
            start = dt.date(year, month, day)
            if _current(start, today) and short <= long:
                valid.append((start, short, long))
        return max(valid, default=None)
    except (OSError, ValueError, http.client.HTTPException):
        return None


def reference_fees(a: str, b: str, schedule: tuple | None) -> dict | None:
    if a not in _AIRPORTS or b not in _AIRPORTS or a == b or schedule is None:
        return None
    km = haversine_km(*_AIRPORTS[a][1:], *_AIRPORTS[b][1:])
    # Great-circle distance is not the carrier's tariff mileage. Leave borderline routes open.
    if 650 < km < 810:
        return None
    start, short, long = schedule
    return {"airport_fee": 50, "fuel_surcharge": long if km > 800 else short,
            "effective_from": start.isoformat(), "distance_band": ">800km" if km > 800 else "<=800km"}
