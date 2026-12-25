"""Live 12306 train schedule, seat availability & fare query (pure Python 3 stdlib, zero API key).

Uses 12306's public unauthenticated leftTicket/init + query endpoints via stdlib
http.cookiejar and urllib.request, reusing WayGo's 3,400+ station telecode cache.
Also converts representative or selected trains into transparent `compare_quotes`
entries ready to merge into a trip.
"""

from __future__ import annotations

import datetime as dt
import http.cookiejar
import json
import math
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from .deeplinks import CITY_META, _load_12306_stations, generate_links

INIT_URL = "https://kyfw.12306.cn/otn/leftTicket/init"
FALLBACK_QUERY_PATHS = (
    "leftTicket/query",
    "leftTicket/queryG",
    "leftTicket/queryZ",
    "leftTicket/queryA",
)
DEFAULT_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

# 12306 leftTicket pipe-delimited field indices -> internal seat key + label
SEAT_FIELDS: list[tuple[str, int, str]] = [
    ("swz", 32, "商务座"),
    ("tz", 25, "特等座"),
    ("zy", 31, "一等座"),
    ("ze", 30, "二等座"),
    ("gr", 21, "高级软卧"),
    ("rw", 23, "软卧"),
    ("srrb", 33, "动卧"),
    ("yw", 28, "硬卧"),
    ("rz", 24, "软座"),
    ("yz", 29, "硬座"),
    ("wz", 26, "无座"),
]

# 12306 yp_info_new single-char seat code -> internal seat key
YP_CODE_MAP: dict[str, str] = {
    "9": "swz",
    "P": "tz",
    "M": "zy",
    "O": "ze",
    "6": "gr",
    "A": "gr",
    "4": "rw",
    "I": "rw",
    "F": "srrb",
    "3": "yw",
    "J": "yw",
    "2": "rz",
    "1": "yz",
    "W": "wz",
}

DEFAULT_SEAT_PREFERENCE = ("ze", "yw", "yz", "zy", "rw", "srrb", "rz", "tz", "swz", "gr", "wz")


# Shared by MCP and HTTP. Omit unknown amounts and pass zero only for confirmed free rides.
RAIL_ACCESS_FIELDS = {
    "origin_transfer_cny": {"type": "number", "minimum": 0, "description": "Confirmed cost to departure station. Omit if unknown."},
    "dest_transfer_cny": {"type": "number", "minimum": 0, "description": "Confirmed cost from arrival station. Omit if unknown."},
    "origin_transfer_min": {"type": "integer", "minimum": 0},
    "dest_transfer_min": {"type": "integer", "minimum": 0},
    "buffer_min": {"type": "integer", "minimum": 0},
}


def resolve_station_code(name: str) -> tuple[str, str]:
    """Resolve a city or exact station name to (matched_name, 12306_telecode)."""
    raw = (name or "").strip()
    if not raw:
        return ("", "")

    # Exact telecode passed directly (e.g. SHH / AOH)
    if re.fullmatch(r"[A-Z]{3}", raw):
        return (raw, raw)

    stations = _load_12306_stations()
    no_suffix = raw.rstrip("市站")

    # 1. Exact station match first (e.g. "上海虹桥" -> AOH, "北京南" -> VNP)
    for candidate in (raw, raw.rstrip("站")):
        if candidate and candidate in stations:
            return (candidate, stations[candidate])

    # 2. City meta main station (e.g. "上海" -> SHH, "杭州" -> HZH)
    if no_suffix in CITY_META and CITY_META[no_suffix][2]:
        return (no_suffix, CITY_META[no_suffix][2])

    # 3. Fallback stripped lookup in nationwide station map
    if no_suffix in stations:
        return (no_suffix, stations[no_suffix])

    return (raw, "")


def _parse_duration_min(hhmm: str) -> int:
    parts = (hhmm or "").split(":")
    if len(parts) != 2:
        return 0
    try:
        return int(parts[0]) * 60 + int(parts[1])
    except ValueError:
        return 0


def _is_seat_available(raw_val: str) -> bool:
    val = (raw_val or "").strip()
    if not val or val in ("无", "--", "*"):
        return False
    if val == "有":
        return True
    try:
        return int(val) > 0
    except ValueError:
        return False


def parse_12306_price_chunks(yp_info_new: str) -> dict[str, float]:
    """Decode 12306 field [39] yp_info_new (10-char chunks) into {seat_key: price_cny}."""
    prices: dict[str, float] = {}
    raw = (yp_info_new or "").strip()
    if len(raw) < 10:
        return prices

    for i in range(0, len(raw) - 9, 10):
        chunk = raw[i : i + 10]
        code = chunk[0]
        price_str = chunk[1:6]
        count_str = chunk[6:10]
        if not re.fullmatch(r"[0-9]{9}", price_str + count_str):
            continue
        price = round(int(price_str) / 10.0, 1)
        if price <= 0:
            continue

        # In 12306 yp_info_new, count >= 3000 marks standing (无座) tickets
        is_standing = int(count_str) >= 3000
        seat_key = "wz" if is_standing else YP_CODE_MAP.get(code, "")
        if not seat_key:
            continue
        if seat_key not in prices or price < prices[seat_key]:
            prices[seat_key] = price
    return prices


def parse_train_record(
    raw: str,
    station_map: dict[str, str],
    depart_date: str,
    seat_preference: tuple[str, ...] | list[str] | None = None,
) -> dict[str, Any] | None:
    """Parse one pipe-delimited 12306 leftTicket record into a clean structured dict."""
    parts = raw.split("|")
    if len(parts) < 35:
        return None

    train_code = parts[3].strip()
    if not train_code:
        return None

    from_code = parts[6].strip()
    to_code = parts[7].strip()
    depart_time = parts[8].strip()
    arrive_time = parts[9].strip()
    duration = parts[10].strip()
    can_buy = parts[11].strip() == "Y"
    yp_info_new = parts[39].strip() if len(parts) > 39 else ""

    prices = parse_12306_price_chunks(yp_info_new)
    seats: dict[str, dict[str, Any]] = {}
    for seat_key, idx, label in SEAT_FIELDS:
        avail_raw = parts[idx].strip() if idx < len(parts) else ""
        price = prices.get(seat_key)
        if not avail_raw and price is None:
            continue
        if avail_raw == "--" and price is None:
            continue
        seats[seat_key] = {
            "label": label,
            "availability": avail_raw or ("无" if price is not None else "--"),
            "available": _is_seat_available(avail_raw),
            "price": price,
        }

    pref_order = tuple(seat_preference) if seat_preference else DEFAULT_SEAT_PREFERENCE
    preferred_seat = ""
    preferred_price: float | None = None
    # Prefer available seat in preference order, then any priced seat in preference order
    for sk in pref_order:
        info = seats.get(sk)
        if info and info["available"] and info["price"] is not None:
            preferred_seat = sk
            preferred_price = info["price"]
            break
    if not preferred_seat:
        for sk in pref_order:
            info = seats.get(sk)
            if info and info["price"] is not None:
                preferred_seat = sk
                preferred_price = info["price"]
                break

    all_prices = [s["price"] for s in seats.values() if s["price"] is not None]
    avail_prices = [s["price"] for s in seats.values() if s["available"] and s["price"] is not None]
    has_available = any(s["available"] for s in seats.values())

    train_type = train_code[0].upper() if train_code and train_code[0].isalpha() else "OTHER"
    return {
        "train_code": train_code,
        "train_type": train_type,
        "depart_date": depart_date,
        "from_station": station_map.get(from_code, from_code),
        "from_code": from_code,
        "to_station": station_map.get(to_code, to_code),
        "to_code": to_code,
        "depart_time": depart_time,
        "arrive_time": arrive_time,
        "duration": duration,
        "duration_min": _parse_duration_min(duration),
        "can_buy": can_buy,
        "has_available": has_available,
        "seats": seats,
        "preferred_seat": preferred_seat,
        "preferred_seat_label": seats[preferred_seat]["label"] if preferred_seat in seats else "",
        "preferred_price": preferred_price,
        "lowest_price": min(all_prices) if all_prices else None,
        "lowest_available_price": min(avail_prices) if avail_prices else None,
    }


def _fetch_raw_12306(from_code: str, to_code: str, depart_date: str, timeout: int = 10) -> dict[str, Any]:
    """Fetch live leftTicket JSON from 12306 public endpoint using stdlib cookies."""
    cj = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
    opener.addheaders = [
        ("User-Agent", DEFAULT_UA),
        ("Referer", INIT_URL),
        ("Accept-Language", "zh-CN,zh;q=0.9"),
    ]

    init_html = ""
    with opener.open(INIT_URL, timeout=timeout) as resp:
        init_html = resp.read().decode("utf-8", errors="ignore")

    query_paths: list[str] = []
    match = re.search(r"CLeftTicketUrl\s*=\s*['\"]([^'\"]+)['\"]", init_html)
    if match:
        query_paths.append(match.group(1).lstrip("/"))
    for p in FALLBACK_QUERY_PATHS:
        if p not in query_paths:
            query_paths.append(p)

    params = urllib.parse.urlencode(
        {
            "leftTicketDTO.train_date": depart_date,
            "leftTicketDTO.from_station": from_code,
            "leftTicketDTO.to_station": to_code,
            "purpose_codes": "ADULT",
        }
    )

    last_err = "12306 返回了非 JSON 响应"
    for qpath in query_paths:
        url = f"https://kyfw.12306.cn/otn/{qpath}?{params}"
        try:
            with opener.open(url, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="ignore").strip()
            if not raw.startswith("{"):
                last_err = f"{qpath} 返回非 JSON（可能触发临时限流）"
                continue
            data = json.loads(raw)
            if isinstance(data, dict) and isinstance(data.get("data"), dict):
                return data
            last_err = str(data.get("messages") or data.get("status") or last_err)
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError) as exc:
            last_err = str(exc)

    raise RuntimeError(last_err)


def _priced_trains(trains: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A price from a sold-out seat cannot stand in for a seat with no price."""
    priced = []
    for train in trains:
        if train.get("can_buy") is False or train.get("has_available") is False:
            continue
        seats = train.get("seats")
        fare = train.get("preferred_price")
        if seats:
            seat = seats.get(train.get("preferred_seat"))
            if not seat or not seat.get("available") or seat.get("price") != fare:
                continue
        elif fare is None:
            # Older callers may pass a summary without a seat breakdown.
            fare = train.get("lowest_price")
        if type(fare) in (int, float) and 0 < fare < math.inf:
            priced.append(train if train.get("preferred_price") is not None else {**train, "preferred_price": fare})
    return priced


def _train_to_quote(
    train: dict[str, Any],
    tag: str,
    deep_link: str,
    costs: dict[str, float],
    times: dict[str, int],
) -> dict[str, Any]:
    seat_label = train.get("preferred_seat_label") or "席别待核"
    seat_key = train.get("preferred_seat") or ""
    avail = (train.get("seats") or {}).get(seat_key, {}).get("availability", "")
    avail_note = f"{seat_label}余票:{avail}" if avail else seat_label
    prefix = f"[{tag}] " if tag else ""
    breakdown = dict(times)
    if train.get("duration_min"):
        breakdown["main_leg_min"] = train["duration_min"]
    return {
        "id": f"12306-{train['train_code'].lower()}-{train['depart_date']}",
        "label": f"{prefix}12306 {train['train_code']} ({train['from_station']}→{train['to_station']} {train['depart_time']}-{train['arrive_time']})",
        "platform": "12306",
        "mode": "train",
        "source": "12306_live",
        "from_stop": train["from_station"],
        "to_stop": train["to_station"],
        "base_fare": train["preferred_price"],
        "hidden_cash_costs": dict(costs),
        "time_breakdown": breakdown,
        "refund_policy": "开车前8天免费退",
        "notes": f"{avail_note}｜历时{train['duration']}",
        "url": deep_link,
    }


def trains_to_quotes(
    trains: list[dict[str, Any]],
    deep_link: str = "",
    train_codes: list[str] | None = None,
    origin_transfer_cny: float | None = None,
    dest_transfer_cny: float | None = None,
    origin_transfer_min: int | None = None,
    dest_transfer_min: int | None = None,
    buffer_min: int | None = None,
) -> list[dict[str, Any]]:
    """Convert selected or representative trains into transparent `compare_quotes` entries."""
    costs = {}
    for key, value in (("origin_transfer", origin_transfer_cny), ("dest_transfer", dest_transfer_cny)):
        if value is not None:
            if type(value) not in (int, float) or not 0 <= value < math.inf or round(value, 2) != value:
                raise ValueError("接驳费须为非负人民币金额，保留至多两位小数。")
            costs[key] = value
    times = {}
    for key, value in (("origin_transfer_min", origin_transfer_min), ("dest_transfer_min", dest_transfer_min),
                       ("buffer_min", buffer_min)):
        if value is not None:
            if type(value) is not int or value < 0:
                raise ValueError("接驳与候车时间须为非负整数分钟。")
            times[key] = value

    pool = _priced_trains(trains)
    if not pool:
        return []

    picked: list[tuple[str, dict[str, Any]]] = []
    seen: set[str] = set()

    if train_codes:
        wanted = {c.strip().upper() for c in train_codes if c.strip()}
        for t in pool:
            if t["train_code"].upper() in wanted and t["train_code"] not in seen:
                seen.add(t["train_code"])
                picked.append(("指定车次", t))
    else:
        fastest = min(pool, key=lambda x: (x["duration_min"] or 10**9, x["preferred_price"]))
        picked.append(("最快直达", fastest))
        seen.add(fastest["train_code"])

        cheapest = min(pool, key=lambda x: (x["preferred_price"], x["duration_min"] or 10**9))
        if cheapest["train_code"] not in seen:
            picked.append(("票价最低", cheapest))
            seen.add(cheapest["train_code"])

        # Pick a daytime HSR/EMU balanced option if available and distinct
        daytime_hsr = [
            t
            for t in pool
            if t["train_code"] not in seen
            and t["train_type"] in ("G", "D", "C")
            and "08:00" <= t["depart_time"] <= "19:00"
        ]
        if daytime_hsr:
            balanced = min(
                daytime_hsr,
                key=lambda x: (x["preferred_price"] + (x["duration_min"] or 0) * 0.5),
            )
            picked.append(("黄金时段推荐", balanced))
            seen.add(balanced["train_code"])

    return [_train_to_quote(t, tag, deep_link, costs, times) for tag, t in picked]


def merge_quotes_into_trip(trip: dict[str, Any], new_quotes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Merge new quotes into trip['price_quotes'] by id without clobbering other quotes."""
    existing = list(trip.get("price_quotes") or [])
    by_id = {q.get("id"): idx for idx, q in enumerate(existing) if q.get("id")}
    for q in new_quotes:
        qid = q.get("id")
        if qid and qid in by_id:
            existing[by_id[qid]] = q
        else:
            if qid:
                by_id[qid] = len(existing)
            existing.append(q)
    trip["price_quotes"] = existing
    return existing


def query_12306_trains(
    origin: str,
    destination: str,
    depart_date: str,
    train_types: list[str] | None = None,
    depart_after: str = "",
    depart_before: str = "",
    only_available: bool = False,
    sort_by: str = "depart",
    limit: int = 15,
    seat_preference: list[str] | None = None,
    to_quotes: bool = False,
    quote_train_codes: list[str] | None = None,
    origin_transfer_cny: float | None = None,
    dest_transfer_cny: float | None = None,
    origin_transfer_min: int | None = None,
    dest_transfer_min: int | None = None,
    buffer_min: int | None = None,
    timeout: int = 10,
) -> dict[str, Any]:
    """Query live 12306 direct trains with seat availability, exact fares, and optional compare quotes."""
    links = generate_links(origin, destination, depart_date, scope="domestic")
    deep_link = links["transport"]["12306_train"]

    try:
        target_d = dt.date.fromisoformat(depart_date)
    except ValueError:
        return {
            "ok": False,
            "reason": "invalid_date",
            "message": f"日期格式无效：{depart_date}，请使用 YYYY-MM-DD。",
            "deep_link": deep_link,
        }

    today = dt.date.today()
    days_ahead = (target_d - today).days
    if days_ahead < 0:
        return {
            "ok": False,
            "reason": "past_date",
            "message": f"出发日期 {depart_date} 已早于今天 ({today.isoformat()})。",
            "deep_link": deep_link,
        }
    if days_ahead > 14:
        release_date = (target_d - dt.timedelta(days=14)).isoformat()
        return {
            "ok": False,
            "reason": "beyond_presale_window",
            "message": f"{depart_date} 超出 12306 提前 15 天预售期（含当日），预计 {release_date} 起售。可先查近期同星期车次参考时刻与票价，并写入飞书放票提醒。",
            "presale_release_date": release_date,
            "deep_link": deep_link,
        }

    from_name, from_code = resolve_station_code(origin)
    to_name, to_code = resolve_station_code(destination)
    if not from_code or not to_code:
        missing = []
        if not from_code:
            missing.append(f"出发站({origin})")
        if not to_code:
            missing.append(f"到达站({destination})")
        return {
            "ok": False,
            "reason": "station_not_found",
            "message": f"未匹配到 12306 车站电报码：{'、'.join(missing)}。请尝试使用规范城市或车站名。",
            "deep_link": deep_link,
        }

    try:
        raw_resp = _fetch_raw_12306(from_code, to_code, depart_date, timeout=timeout)
    except Exception as exc:
        return {
            "ok": False,
            "reason": "network_or_rate_limit",
            "message": f"12306 实时查询暂不可用（{exc}），已降级提供直达核价链接。",
            "deep_link": deep_link,
        }

    data = raw_resp.get("data") or {}
    station_map = data.get("map") or {}
    raw_rows = data.get("result") or []

    parsed: list[dict[str, Any]] = []
    for raw in raw_rows:
        item = parse_train_record(raw, station_map, depart_date, seat_preference=seat_preference)
        if item:
            parsed.append(item)

    filtered = list(parsed)
    if train_types:
        allowed = {t.strip().upper() for t in train_types if t.strip()}
        filtered = [t for t in filtered if t["train_type"] in allowed]
    if depart_after:
        filtered = [t for t in filtered if t["depart_time"] >= depart_after]
    if depart_before:
        filtered = [t for t in filtered if t["depart_time"] <= depart_before]
    if only_available:
        filtered = [t for t in filtered if t["has_available"]]

    if sort_by == "duration":
        filtered.sort(key=lambda x: (x["duration_min"] or 10**9, x["depart_time"]))
    elif sort_by == "price":
        filtered.sort(key=lambda x: (x["preferred_price"] if x["preferred_price"] is not None else 10**9, x["duration_min"] or 10**9))
    else:
        filtered.sort(key=lambda x: (x["depart_time"], x["duration_min"] or 10**9))

    fastest = min(filtered, key=lambda x: (x["duration_min"] or 10**9, x["depart_time"])) if filtered else None
    priced = _priced_trains(filtered)
    cheapest = (
        min(priced, key=lambda x: (x["preferred_price"], x["duration_min"] or 10**9))
        if priced
        else None
    )

    result: dict[str, Any] = {
        "ok": True,
        "source": "12306_live",
        "origin": from_name,
        "origin_code": from_code,
        "destination": to_name,
        "destination_code": to_code,
        "depart_date": depart_date,
        "deep_link": deep_link,
        "summary": {
            "total_trains": len(parsed),
            "filtered_trains": len(filtered),
            "available_trains": sum(1 for t in filtered if t["has_available"]),
            "fastest": (
                {
                    "train_code": fastest["train_code"],
                    "from_station": fastest["from_station"],
                    "to_station": fastest["to_station"],
                    "depart_time": fastest["depart_time"],
                    "arrive_time": fastest["arrive_time"],
                    "duration": fastest["duration"],
                    "preferred_seat": fastest["preferred_seat_label"],
                    "preferred_price": fastest["preferred_price"],
                }
                if fastest
                else None
            ),
            "cheapest": (
                {
                    "train_code": cheapest["train_code"],
                    "from_station": cheapest["from_station"],
                    "to_station": cheapest["to_station"],
                    "depart_time": cheapest["depart_time"],
                    "arrive_time": cheapest["arrive_time"],
                    "duration": cheapest["duration"],
                    "preferred_seat": cheapest["preferred_seat_label"],
                    "preferred_price": cheapest["preferred_price"],
                }
                if cheapest
                else None
            ),
        },
        "trains": filtered[: max(1, int(limit))] if limit and limit > 0 else filtered,
    }

    if to_quotes or quote_train_codes:
        # Search full filtered list (or full parsed list if explicit train codes requested)
        source_pool = parsed if quote_train_codes else filtered
        result["compare_quotes"] = trains_to_quotes(
            source_pool,
            deep_link=deep_link,
            train_codes=quote_train_codes,
            origin_transfer_cny=origin_transfer_cny,
            dest_transfer_cny=dest_transfer_cny,
            origin_transfer_min=origin_transfer_min,
            dest_transfer_min=dest_transfer_min,
            buffer_min=buffer_min,
        )

    return result
