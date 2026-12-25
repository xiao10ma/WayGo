"""Generate pre-filled search & price-check deep links for domestic & international platforms."""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from .storage import get_waygo_home

STATION_JS_URL = "https://kyfw.12306.cn/otn/resources/js/framework/station_name.js"
_STATION_CACHE_TTL_SEC = 7 * 86400
_STATION_MEM_CACHE: dict[str, str] | None = None

# Common Chinese & international cities mapped to (IATA, English/Pinyin slug, 12306 station telecode)
CITY_META: dict[str, tuple[str, str, str]] = {
    "北京": ("BJS", "beijing", "BJP"),
    "上海": ("SHA", "shanghai", "SHH"),
    "广州": ("CAN", "guangzhou", "GZQ"),
    "深圳": ("SZX", "shenzhen", "SZQ"),
    "杭州": ("HGH", "hangzhou", "HZH"),
    "成都": ("CTU", "chengdu", "CDW"),
    "重庆": ("CKG", "chongqing", "CQW"),
    "西安": ("SIA", "xian", "XAY"),
    "南京": ("NKG", "nanjing", "NJH"),
    "苏州": ("SZV", "suzhou", "SZH"),
    "武汉": ("WUH", "wuhan", "WHN"),
    "长沙": ("CSX", "changsha", "CSQ"),
    "厦门": ("XMN", "xiamen", "XMS"),
    "青岛": ("TAO", "qingdao", "QDK"),
    "大理": ("DLU", "dali", "DKM"),
    "丽江": ("LJG", "lijiang", "LHM"),
    "昆明": ("KMG", "kunming", "KMM"),
    "三亚": ("SYX", "sanya", "SEQ"),
    "海口": ("HAK", "haikou", "VUQ"),
    "桂林": ("KWL", "guilin", "GLZ"),
    "哈尔滨": ("HRB", "harbin", "HBB"),
    "沈阳": ("SHE", "shenyang", "SYT"),
    "大连": ("DLC", "dalian", "DLT"),
    "天津": ("TSN", "tianjin", "TJP"),
    "郑州": ("CGO", "zhengzhou", "ZZF"),
    "济南": ("TNA", "jinan", "JNK"),
    "福州": ("FOC", "fuzhou", "FZS"),
    "泉州": ("JJN", "quanzhou", "QYS"),
    "贵阳": ("KWE", "guiyang", "GIW"),
    "拉萨": ("LXA", "lhasa", "LSO"),
    "乌鲁木齐": ("URC", "urumqi", "WAR"),
    "兰州": ("LHW", "lanzhou", "LZJ"),
    "西宁": ("XNN", "xining", "XNO"),
    "宁波": ("NGB", "ningbo", "NGH"),
    "无锡": ("WUX", "wuxi", "WXH"),
    "珠海": ("ZUH", "zhuhai", "ZHQ"),
    "潮汕": ("SWA", "shantou", "OTQ"),
    "汕头": ("SWA", "shantou", "OTQ"),
    "扬州": ("YTY", "yangzhou", "YLH"),
    "黄山": ("TXN", "huangshan", "HKH"),
    "香港": ("HKG", "hong-kong", "XJA"),
    "澳门": ("MFM", "macau", ""),
    "台北": ("TPE", "taipei", ""),
    "东京": ("TYO", "tokyo", ""),
    "大阪": ("OSA", "osaka", ""),
    "京都": ("UKY", "kyoto", ""),
    "首尔": ("SEL", "seoul", ""),
    "济州": ("CJU", "jeju", ""),
    "曼谷": ("BKK", "bangkok", ""),
    "清迈": ("CNX", "chiang-mai", ""),
    "普吉": ("HKT", "phuket", ""),
    "新加坡": ("SIN", "singapore", ""),
    "吉隆坡": ("KUL", "kuala-lumpur", ""),
    "巴厘岛": ("DPS", "bali", ""),
    "伦敦": ("LON", "london", ""),
    "巴黎": ("PAR", "paris", ""),
    "罗马": ("ROM", "rome", ""),
    "悉尼": ("SYD", "sydney", ""),
    "纽约": ("NYC", "new-york", ""),
    "洛杉矶": ("LAX", "los-angeles", ""),
}


# Actual airports for multi-airport cities and metropolitan codes.
CITY_AIRPORTS = {
    "北京": ("PEK", "PKX"), "上海": ("SHA", "PVG"), "成都": ("CTU", "TFU"),
    "西安": ("XIY",), "台北": ("TPE", "TSA"),
}


def _load_12306_stations() -> dict[str, str]:
    """Load nationwide 3,400+ 12306 station telecodes with 7-day local cache (zero key)."""
    global _STATION_MEM_CACHE
    if _STATION_MEM_CACHE is not None:
        return _STATION_MEM_CACHE

    cache_path = get_waygo_home() / ".12306_stations.json"
    if cache_path.exists():
        try:
            age = time.time() - cache_path.stat().st_mtime
            if age < _STATION_CACHE_TTL_SEC:
                data = json.loads(cache_path.read_text(encoding="utf-8"))
                if isinstance(data, dict) and data:
                    _STATION_MEM_CACHE = data
                    return data
        except (OSError, json.JSONDecodeError):
            pass

    stations: dict[str, str] = {}
    try:
        req = urllib.request.Request(STATION_JS_URL, headers={"User-Agent": "WayGo-Skill/1.0"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            raw = resp.read().decode("utf-8", errors="ignore")
        # Format: @bjb|北京北|VAP|beijingbei|bjb|0@...
        for chunk in raw.split("@")[1:]:
            parts = chunk.split("|")
            if len(parts) >= 3 and parts[1] and parts[2]:
                stations[parts[1]] = parts[2]
        if stations:
            tmp = cache_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(stations, ensure_ascii=False), encoding="utf-8")
            tmp.replace(cache_path)
    except (urllib.error.URLError, TimeoutError, OSError):
        pass

    _STATION_MEM_CACHE = stations
    return stations


def _lookup_city(city: str, lookup_stations: bool = True) -> tuple[str, str, str]:
    clean = city.strip().rstrip("市站")
    if clean in CITY_META:
        return CITY_META[clean]
    stations = _load_12306_stations() if lookup_stations else {}
    code = stations.get(clean) or stations.get(city.strip()) or ""
    return ("", clean.lower(), code)


def _q(text: str) -> str:
    return urllib.parse.quote(text, safe="")


def build_stop_nav_links(
    name: str,
    *,
    place: str = "",
    city: str = "",
    lat: float | None = None,
    lng: float | None = None,
    coord_sys: str = "wgs84",
    scope: str = "domestic",
) -> dict[str, str]:
    """Build mobile-friendly one-tap navigation URLs for an itinerary stop.

    Domestic trips return Amap (primary, with `callnative=1` to launch Amap App
    directly from Feishu mobile) and Baidu Maps fallback; international trips
    return Google Maps.
    """
    label = (name or place or city).strip()
    query_place = (place or name or "").strip()
    city_clean = (city or "").strip()
    full_query = f"{city_clean} {query_place}".strip() if (city_clean and city_clean not in query_place) else (query_place or city_clean)

    has_coords = lat is not None and lng is not None
    if scope == "international":
        if has_coords:
            q_val = f"{float(lat):.6f},{float(lng):.6f}"
        else:
            q_val = full_query or label
        gmap_url = "https://www.google.com/maps/search/?" + urllib.parse.urlencode({"api": 1, "query": q_val})
        return {
            "primary_label": "Google 导航",
            "primary_url": gmap_url,
            "google_maps": gmap_url,
        }

    # Domestic China: Amap URI API (opens Amap App if installed, else mobile web)
    if has_coords:
        lat_f, lng_f = float(lat), float(lng)
        if coord_sys != "gcj02":
            from .routemap import wgs84_to_gcj02

            lat_f, lng_f = wgs84_to_gcj02(lat_f, lng_f)
        amap_url = (
            "https://uri.amap.com/marker?"
            + urllib.parse.urlencode(
                {
                    "position": f"{lng_f:.6f},{lat_f:.6f}",
                    "name": label or query_place,
                    "callnative": 1,
                }
            )
        )
        baidu_url = (
            "https://api.map.baidu.com/marker?"
            + urllib.parse.urlencode(
                {
                    "location": f"{lat_f:.6f},{lng_f:.6f}",
                    "title": label or query_place,
                    "content": full_query or label,
                    "output": "html",
                    "coord_type": "gcj02",
                    "src": "webapp.waygo",
                }
            )
        )
    else:
        amap_params: dict[str, Any] = {"keyword": query_place or label, "callnative": 1}
        if city_clean:
            amap_params["city"] = city_clean
        amap_url = "https://uri.amap.com/search?" + urllib.parse.urlencode(amap_params)
        baidu_url = (
            "https://api.map.baidu.com/geocoder?"
            + urllib.parse.urlencode(
                {
                    "address": full_query or label,
                    "output": "html",
                    "src": "webapp.waygo",
                }
            )
        )

    return {
        "primary_label": "高德导航",
        "primary_url": amap_url,
        "amap": amap_url,
        "baidu": baidu_url,
    }


def generate_links(
    origin: str,
    destination: str,
    depart_date: str,
    return_date: str = "",
    scope: str = "domestic",
    adults: int = 1,
    *,
    lookup_stations: bool = True,
) -> dict[str, Any]:
    """Build categorized verification & price-check URLs for a trip."""
    orig_iata, orig_slug, orig_12306 = _lookup_city(origin, lookup_stations)
    dest_iata, dest_slug, dest_12306 = _lookup_city(destination, lookup_stations)

    transport: dict[str, str] = {}
    hotels: dict[str, str] = {}
    social_and_maps: dict[str, str] = {}

    if scope == "domestic":
        # 12306 train query
        if orig_12306 and dest_12306:
            transport["12306_train"] = (
                "https://kyfw.12306.cn/otn/leftTicket/init?linktypeid=dc"
                f"&fs={_q(origin)},{orig_12306}&ts={_q(destination)},{dest_12306}"
                f"&date={depart_date}&flag=N,N,Y"
            )
        else:
            transport["12306_train"] = "https://kyfw.12306.cn/otn/leftTicket/init"

        # Ctrip flights & trains
        if orig_iata and dest_iata:
            ctrip_flight = (
                f"https://flights.ctrip.com/online/list/oneway-{orig_iata.lower()}-{dest_iata.lower()}"
                f"?depdate={depart_date}&cabin=y_s_c_f&adult={adults}"
            )
            if return_date:
                ctrip_flight = (
                    f"https://flights.ctrip.com/online/list/round-{orig_iata.lower()}-{dest_iata.lower()}"
                    f"?depdate={depart_date}_{return_date}&cabin=y_s_c_f&adult={adults}"
                )
            transport["ctrip_flight"] = ctrip_flight
        else:
            transport["ctrip_flight"] = "https://flights.ctrip.com/"

        transport["ctrip_train"] = (
            f"https://trains.ctrip.com/webapp/train/list?ticketType=0"
            f"&dStation={_q(origin)}&aStation={_q(destination)}&dDate={depart_date}"
        )

        # Fliggy flights
        fliggy_params = urllib.parse.urlencode(
            {
                "depCityName": origin,
                "arrCityName": destination,
                "depDate": depart_date,
                "tripType": 1 if return_date else 0,
                **({"arrDate": return_date} if return_date else {}),
            }
        )
        transport["fliggy_flight"] = f"https://sjipiao.fliggy.com/flight_search_result.htm?{fliggy_params}"

        # Hotels: Ctrip, Fliggy, Meituan
        checkout = return_date or depart_date
        hotels["ctrip_hotel"] = (
            "https://hotels.ctrip.com/hotels/list?"
            + urllib.parse.urlencode({"keyword": destination, "checkin": depart_date, "checkout": checkout})
        )
        hotels["fliggy_hotel"] = (
            "https://hotel.fliggy.com/hotel_list3.htm?"
            + urllib.parse.urlencode({"cityName": destination, "checkIn": depart_date, "checkOut": checkout})
        )
        hotels["meituan_hotel"] = (
            "https://hotel.meituan.com/?"
            + urllib.parse.urlencode({"cityName": destination, "ci": depart_date, "co": checkout})
        )

        # Social & Maps (Domestic)
        social_and_maps["xiaohongshu_guide"] = (
            f"https://www.xiaohongshu.com/search_result?keyword={_q(destination + ' 旅游攻略 错峰')}"
        )
        social_and_maps["xiaohongshu_route"] = (
            f"https://www.xiaohongshu.com/search_result?keyword={_q(destination + ' 不走回头路 路线 住哪里方便')}"
        )
        social_and_maps["xiaohongshu_pitfalls"] = (
            f"https://www.xiaohongshu.com/search_result?keyword={_q(destination + ' 避雷 真实评价')}"
        )
        social_and_maps["xiaohongshu_food"] = (
            f"https://www.xiaohongshu.com/search_result?keyword={_q(destination + ' 本地人推荐 美食')}"
        )
        social_and_maps["dianping_food"] = (
            f"https://www.dianping.com/search/keyword/0/0_{_q(destination + ' 美食')}"
        )
        social_and_maps["amap"] = f"https://ditu.amap.com/search?query={_q(destination)}"

    else:
        # International lightweight universal compatibility
        gf_query = f"Flights from {origin} to {destination} on {depart_date}"
        if return_date:
            gf_query += f" returning {return_date}"
        transport["google_flights"] = (
            "https://www.google.com/travel/flights?" + urllib.parse.urlencode({"q": gf_query})
        )

        if orig_iata and dest_iata:
            trip_flight = (
                f"https://www.trip.com/flights/{orig_slug}-to-{dest_slug}/tickets-{orig_iata.lower()}-{dest_iata.lower()}"
                f"?dcity={orig_iata.lower()}&acity={dest_iata.lower()}&ddate={depart_date}&quantity={adults}"
            )
            if return_date:
                trip_flight += f"&rdate={return_date}&triptype=rt"
            else:
                trip_flight += "&triptype=ow"
            transport["trip_com_flight"] = trip_flight
        else:
            transport["trip_com_flight"] = "https://www.trip.com/flights/"

        fliggy_params = urllib.parse.urlencode(
            {
                "depCityName": origin,
                "arrCityName": destination,
                "depDate": depart_date,
                "tripType": 1 if return_date else 0,
                **({"arrDate": return_date} if return_date else {}),
            }
        )
        transport["fliggy_intl_flight"] = f"https://sjipiao.fliggy.com/flight_search_result.htm?{fliggy_params}"

        checkout = return_date or depart_date
        hotels["booking"] = (
            "https://www.booking.com/searchresults.html?"
            + urllib.parse.urlencode(
                {
                    "ss": destination,
                    "checkin": depart_date,
                    "checkout": checkout,
                    "group_adults": adults,
                }
            )
        )
        hotels["agoda"] = (
            "https://www.agoda.com/search?"
            + urllib.parse.urlencode(
                {
                    "textToSearch": destination,
                    "checkIn": depart_date,
                    "checkOut": checkout,
                    "adults": adults,
                }
            )
        )
        hotels["trip_com_hotel"] = (
            "https://www.trip.com/hotels/list?"
            + urllib.parse.urlencode({"keyword": destination, "checkin": depart_date, "checkout": checkout})
        )

        social_and_maps["xiaohongshu_guide"] = (
            f"https://www.xiaohongshu.com/search_result?keyword={_q(destination + ' 自由行 攻略 避雷')}"
        )
        social_and_maps["xiaohongshu_food"] = (
            f"https://www.xiaohongshu.com/search_result?keyword={_q(destination + ' 美食 必吃')}"
        )
        social_and_maps["google_maps"] = (
            "https://www.google.com/maps/search/?" + urllib.parse.urlencode({"api": 1, "query": destination})
        )

    return {
        "origin": origin,
        "destination": destination,
        "depart_date": depart_date,
        "return_date": return_date,
        "scope": scope,
        "adults": adults,
        "transport": transport,
        "hotels": hotels,
        "social_and_maps": social_and_maps,
    }
