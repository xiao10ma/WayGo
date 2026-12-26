"""Read-only domestic searches. Only validated fares enter comparisons or local storage."""

from __future__ import annotations

import datetime as dt
import http.client
import json
import os
import re
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from . import fliggy_top, provider_auth, tuniu
from .deeplinks import CITY_META, generate_links
from .pricing import save_live_batches
from .storage import load_trip, now_iso

PROVIDERS = {"fliggy": "飞猪", "fliggy_top": "飞猪京杭", "ctrip": "携程", "meituan": "美团", "tuniu": "途牛"}
SEARCH_FIELDS = {
    "kind": {"type": "string", "enum": ["flight", "train", "hotel"]},
    "origin": {"type": "string", "description": "Chinese city name, required for flights and trains"},
    "destination": {"type": "string", "description": "Chinese city name"},
    "start_date": {"type": "string", "format": "date"},
    "end_date": {"type": "string", "format": "date", "description": "Hotel checkout only"},
    "adults": {"type": "integer", "enum": [1, 2], "default": 1},
    "limit": {"type": "integer", "minimum": 1, "maximum": 20, "default": 5},
}
_ENDPOINT = "https://wendao-skill-prod.ctrip.com/skill/query"
_MEITUAN = "https://mcp-open-cater.meituan.com/v1/api/voyage/openapi/query"
_MAX_BYTES = 1024 * 1024


def domestic_status(auth=None) -> dict:
    """Check local setup without calling any remote service or revealing credentials."""
    return {
        **(auth or provider_auth.status())["providers"],
        "fliggy_top": {"configured": fliggy_top.configured(), "setup": "https://open.fliggy.com/docs/api.htm?apiId=61643"},
        "xiaohongshu": {"indexed_search": bool(os.getenv("TAVILY_API_KEY")), "mode": "public_index_or_shared_notes"},
    }


_AUTH_ERROR = re.compile(
    r"验证码|人机验证|鉴权失败|请先登录|(?:token|api[ _-]?key|授权码|令牌).{0,12}(?:失效|无效|过期|invalid|expired)"
    r"|(?:invalid|expired)[ _-]+(?:token|api[ _-]?key)|unauthorized|无效的访问令牌|authorization failed", re.I)


def _check_auth_error(text: str) -> None:
    """Inspect error envelopes without forwarding their raw text to the agent."""
    if text.lstrip().startswith("{"):
        try:
            data = json.loads(text)
        except ValueError:
            pass
        else:
            if any(str(data.get(field)) in ("401", "403") for field in ("status", "code")):
                raise PermissionError
            # Ignore mentions of login or verification in ordinary product descriptions.
            text = " ".join(str(data.get(k, "")) for k in ("message", "msg", "error", "systemMessage"))
    if _AUTH_ERROR.search(text):
        raise PermissionError


def _run(provider: str, args: list[str], *, local: bool) -> str:
    token, source = provider_auth.credential(provider, local=local)
    if source == "unreadable" or (provider == "meituan" and not token):
        raise PermissionError
    command = provider_auth.command(provider)
    if provider == "meituan" and (source == "environment" or not command):
        return _meituan(*args, token)
    if not command:
        raise FileNotFoundError
    home = provider_auth.provider_home(provider) if source == "waygo" else Path.home()
    env = {"PATH": os.environ.get("PATH", ""), "HOME": str(home), "TZ": "Asia/Shanghai"}
    proc = subprocess.run(command + args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, env=env, timeout=40, cwd=home)
    if proc.returncode == 3:
        raise PermissionError
    if proc.returncode:
        for stream in (proc.stderr, proc.stdout):
            _check_auth_error(stream[:4096].decode(errors="ignore"))
        raise ValueError
    if not proc.stdout.strip() or len(proc.stdout) > _MAX_BYTES:
        raise ValueError
    text = proc.stdout.decode()
    _check_auth_error(text)
    if token and token in text:
        raise ValueError
    return text


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None  # Never forward a credential-bearing POST to another endpoint.


def _meituan(city: str, query: str, token: str) -> str:
    """Public ht-ai query contract. Send only WayGo's fixed search, never the conversation."""
    payload = {"city": city, "query": query, "channel": "default"}
    req = urllib.request.Request(_MEITUAN, data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json", "Authorization": token})
    try:
        with urllib.request.build_opener(_NoRedirect).open(req, timeout=40) as response:
            raw = response.read(_MAX_BYTES + 1)
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            raise PermissionError from None
        raise
    if len(raw) > _MAX_BYTES:
        raise ValueError
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError
    _check_auth_error(raw.decode())
    text = data.get("data")
    if type(data.get("code")) is not int or data["code"] != 0 or not isinstance(text, str) or not text.strip():
        raise ValueError
    _check_auth_error(text)
    if token in text or urllib.parse.quote(token, safe="") in text:
        raise ValueError
    return text


def _wendao(query: str, *, local=True) -> str:
    token, source = provider_auth.credential("ctrip", local=local)
    if source == "unreadable":
        raise PermissionError
    req = urllib.request.Request(_ENDPOINT, data=json.dumps({"query": query, "token": token}).encode(),
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.build_opener(_NoRedirect).open(req, timeout=40) as response:
            raw = response.read(_MAX_BYTES + 1)
            content_type = response.headers.get_content_type()
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            raise PermissionError from None
        raise
    if len(raw) > _MAX_BYTES:
        raise ValueError
    text = raw.decode().strip()
    _check_auth_error(text)
    if content_type not in ("text/markdown", "text/plain") or not text or (token and token in text):
        raise ValueError
    return text


def _amount(value: Any) -> float | None:
    # Never infer a price from a masked value, a range, a nightly rate or a "from" label.
    if not re.fullmatch(r"[0-9]{1,7}(?:\.[0-9]{1,2})?", str(value)):
        return None
    return float(value) or None


def _feizhu_url(url: str) -> str:
    if not isinstance(url, str):
        return ""
    p = urllib.parse.urlsplit(url)
    if p.scheme != "https" or p.netloc != "router.feizhu.com" or p.fragment:
        return ""
    if p.path == "/multi/webview":
        targets = urllib.parse.parse_qs(p.query).get("url", [])
        if len(targets) == 1 and re.fullmatch(r"https://router\.feizhu\.com/ws/[A-Za-z0-9_-]+", targets[0]):
            return "https://router.feizhu.com/multi/webview?" + urllib.parse.urlencode({"url": targets[0]})
    if re.fullmatch(r"/ws/[A-Za-z0-9_-]+", p.path):
        return "https://router.feizhu.com" + p.path
    return ""


def _fliggy(kind: str, origin: str, dest: str, start: str, end: str, limit: int, *, local: bool) -> tuple[list, dict]:
    seat = "经济舱" if kind == "flight" else "二等座"
    if kind == "hotel":
        args = ["search-hotel", "--dest-name", dest, "--check-in-date", start,
                "--check-out-date", end, "--sort", "price_asc"]
    else:
        args = ["search-" + kind, "--origin", origin, "--destination", dest, "--dep-date", start,
                "--journey-type", "1", "--seat-class-name", seat, "--sort-type", "3"]
    data = json.loads(_run("fliggy", args, local=local))
    if data["status"] != 0 or not isinstance(data["data"]["itemList"], list):
        raise ValueError
    rows, candidates = [], []
    for item in data["data"]["itemList"]:
        if kind == "hotel":
            # The CLI cannot specify occupancy and does not guarantee a tax-inclusive stay total.
            candidates.append({"name": item["name"], "address": item.get("address"),
                               "price_display": item.get("price"), "url": _feizhu_url(item.get("detailUrl"))})
            continue
        if len(item["journeys"]) != 1:
            continue
        journey = item["journeys"][0]
        if journey["journeyType"] != "直达" or len(journey["segments"]) != 1:
            continue
        seg = journey["segments"][0]
        flight = kind == "flight"
        if (seg.get("stopInfos") or seg["seatClassName"] != seat
                or seg["transportType"] != ("飞机" if flight else "火车")
                or seg["depCityName"].removesuffix("市") != origin.removesuffix("市")
                or seg["arrCityName"].removesuffix("市") != dest.removesuffix("市")):
            continue
        dep, arr = (dt.datetime.fromisoformat(seg[k + "DateTime"]) for k in ("dep", "arr"))
        if dep.date().isoformat() != start or arr <= dep:
            continue
        a, b = (seg[k + ("StationCode" if flight else "StationShortName")] for k in ("dep", "arr"))
        number = seg["marketingTransportNo"]
        if (not all(isinstance(s, str) and s.strip() for s in (a, b))
                or not re.fullmatch(r"[A-Z0-9]{2,10}", number)):
            continue
        value = item.get("ticketPrice" if flight else "price")
        price = _amount(value)
        url = _feizhu_url(item.get("jumpUrl"))
        label = f"{number} {a}→{b} {dep:%H:%M}–{arr:%H:%M} {seat}"
        available = str(seg.get("quantity", ""))
        if (not price or item.get("currency", "CNY") != "CNY" or not url
                or not re.fullmatch(r"[1-9]\d*|有", available)):
            candidates.append({"name": label, "price_display": value, "availability": seg.get("quantity"), "url": url})
            continue
        rows.append({"number": number, "label": label, "from_stop": a, "to_stop": b,
                     "base_fare": price, "departure": dep.strftime("%H:%M"), "arrival": arr.strftime("%H:%M"),
                     "arrival_day_offset": (arr.date() - dep.date()).days,
                     "main_leg_min": int((arr - dep).total_seconds() // 60), "url": url})
        if flight:
            for side, field in (("from", "depTerm"), ("to", "arrTerm")):
                if re.fullmatch(r"T\d+", str(seg.get(field, ""))):
                    rows[-1][side + "_terminal"] = seg[field]
            if item.get("taxInclusive") is True:
                rows[-1]["hidden_cash_costs"] = {"ticket_fees": 0}
    return rows, {"candidates": candidates[:limit], "trial": "体验模式" in (data.get("systemMessage") or "")}


def _ctrip_flights(text: str, origin: str, dest: str, start: str) -> list[dict]:
    """Only accept exact fares corroborated by the same dated, one-way Ctrip flight card."""
    src = CITY_META.get(origin.removesuffix("市"))
    dst = CITY_META.get(dest.removesuffix("市"))
    if not src or not dst:
        return []
    rows = []
    for block in re.split(r"(?m)^#{1,6} ", text):
        link = re.search(r"\]\(<(https://m\.ctrip\.com/html5/flight/pages/middle\?[^<>\s]+)>\)", block)
        shown = re.search(r"(?m)^- (价格|含税总价)：\*\*[¥￥]([\d.]+)\*\*\s*$", block)
        if not link or not shown:
            continue
        params = urllib.parse.parse_qs(urllib.parse.urlsplit(link[1]).query, keep_blank_values=True)
        check = {"ddate": start, "dcode": src[0], "acode": dst[0], "triptype": "1", "cabin": "ECONOMY"}
        if any(params.get(k) != [v] for k, v in check.items()) or any(len(v) != 1 for v in params.values()):
            continue
        price = _amount(shown[2])
        number = params.get("dfltno", [""])[0]
        if not price or price != _amount(params.get("price", [""])[0]) or not re.fullmatch(r"[A-Z0-9]{2}\d{3,4}", number):
            continue
        stops = re.findall(r"(?m)^- (起飞|到达)：([\u3400-\u9fff A-Za-z0-9]{2,40}) ((?:[01]\d|2[0-3]):[0-5]\d)$", block)
        if ([s[0] for s in stops] != ["起飞", "到达"] or not all(
                s[1].startswith(city.removesuffix("市")) for s, city in zip(stops, (origin, dest)))):
            continue
        (_, a, dep), (_, b, arr) = stops
        minutes = (dt.datetime.strptime(arr, "%H:%M") - dt.datetime.strptime(dep, "%H:%M")).seconds // 60
        duration = re.search(r"(?m)^- 飞行时间：(\d+)h(?:(\d+)m)?$", block)
        if not duration or not minutes or minutes != 60 * int(duration[1]) + int(duration[2] or 0):
            continue
        # Do not persist tracking fields, account data or unrelated query parameters.
        check.update(dfltno=number, price=shown[2], regionType="DOMESTIC")
        url = "https://m.ctrip.com/html5/flight/pages/middle?" + urllib.parse.urlencode(check)
        rows.append({"number": number, "label": f"{number} {a}→{b} {dep}–{arr} 经济舱",
                     "base_fare": price, "from_stop": a, "to_stop": b, "main_leg_min": minutes,
                     "departure": dep, "arrival": arr, "arrival_day_offset": int(arr < dep), "url": url})
        if shown[1] == "含税总价":
            rows[-1]["hidden_cash_costs"] = {"ticket_fees": 0}
    return rows


def _ctrip_hotels(text: str, start: str, end: str) -> list[dict]:
    """A hotel card can carry today's date even when its surrounding text says otherwise."""
    nights = (dt.date.fromisoformat(end) - dt.date.fromisoformat(start)).days
    expected = {"atime": start.replace("-", ""), "days": str(nights)}
    base = "https://m.ctrip.com/webapp/hotels/detail?"
    candidates = {}
    for block in re.split(r"(?m)^#{2,6} ", text)[1:]:
        name = block.partition("\n")[0].strip(" *")
        links = re.findall(r"\]\(<" + re.escape(base) + r"([^<>\s]+)>\)", block)
        if len(links) != 1 or not re.fullmatch(r"[\w·（）() 、，.\-]{2,90}", name):
            continue
        params = urllib.parse.parse_qs(links[0], keep_blank_values=True)
        if any(params.get(k) != [v] for k, v in expected.items()) or len(params.get("hotelid", [])) != 1:
            continue
        hotel_id = params["hotelid"][0]
        if re.fullmatch(r"[0-9]{1,16}", hotel_id):
            candidates[hotel_id] = {"name": name, "url": base + urllib.parse.urlencode(
                {"hotelid": hotel_id, **expected}), "notes": "房型、人数和含税全程价待核"}
    return list(candidates.values())


def _query(provider: str, kind: str, origin: str, dest: str, start: str, end: str,
           adults: int, limit: int, local: bool) -> tuple[list, dict]:
    if provider == "tuniu":
        if not local:
            raise PermissionError
        return tuniu.search(provider_auth.tuniu_home(), kind, origin, dest, start, end, adults, limit)
    if provider == "fliggy_top":
        return fliggy_top.search(origin, dest, start), {}
    if provider == "fliggy":
        return _fliggy(kind, origin, dest, start, end, limit, local=local)
    if kind == "hotel":
        prompt = f"查询{start}入住{end}退房{dest}1间房{adults}成人，列出房型、含税全程总价。只查价，不预订。"
    elif kind == "flight":
        prompt = (f"查询{start}{origin}到{dest}单程直飞经济舱机票，一位成人，"
                  f"按价格从低到高列出{PROVIDERS[provider]}航班卡片，附航班号、时刻、含税总价和核价入口。只查价，不下单。")
    else:
        prompt = f"查询{start}{origin}到{dest}直达火车二等座，一位成人，请列出车次、时刻、余票和票价。只查价，不预订。"
    if provider == "meituan":
        text = _run(provider, [origin or dest, prompt], local=local)
        # The service returns prose. Do not promote it to an offer or relay tracking links.
        return [], {"reference_text": re.sub(r"https?://[^\s<>）]+", "", text)[:4000]}
    text = _wendao(prompt, local=local)
    rows = _ctrip_flights(text, origin, dest, start) if kind == "flight" else []
    details = {"reference_text": re.sub(r"\[([^\]\n]*)\]\(<?https?://[^\n)]*\)", r"\1", text)}
    if kind == "hotel":
        details["candidates"] = _ctrip_hotels(text, start, end)[:limit]
    return rows, details


def domestic_search(
    kind: str, *, trip_id: str = "", origin: str = "", destination: str = "", start_date: str = "",
    end_date: str = "", adults: int = 1, limit: int = 5, providers: list[str] | None = None,
    save: bool = False, local_auth: bool = True,
) -> dict[str, Any]:
    """Run each selected source once, with independent fallback. An empty list means links only."""
    if providers is None:
        providers = list(PROVIDERS)
    if (not isinstance(providers, list) or any(not isinstance(p, str) or p not in PROVIDERS for p in providers)
            or len(set(providers)) != len(providers)):
        raise ValueError("请选择不重复的 fliggy、fliggy_top、ctrip、meituan、tuniu 来源。")
    if kind not in ("flight", "train", "hotel") or type(limit) is not int or not 1 <= limit <= 20:
        raise ValueError("请选择机票、火车或酒店，每个平台返回 1 到 20 个候选。")
    if type(adults) is not int or adults not in (1, 2) or (kind != "hotel" and adults != 1):
        raise ValueError("交通按单人查询，住宿支持一间房 1 到 2 位成人。")
    if type(save) is not bool or not isinstance(trip_id, str) or (save and not trip_id):
        raise ValueError("保存需提供 trip_id，save 须为布尔值。")
    if trip_id:
        if origin or destination or start_date or end_date:
            raise ValueError("使用行程时不能另选地点或日期。")
        trip = load_trip(trip_id)
        if trip["scope"] != "domestic":
            raise ValueError("境外行程请使用 Wego 或国际平台链接。")
        origin, destination, start_date = trip["origin"], trip["destination"], trip["start_date"]
        end_date = trip["end_date"] if kind == "hotel" else ""
    if kind == "hotel":
        origin = ""  # No need to send the departure city for accommodation.
    elif end_date:
        raise ValueError("交通仅支持单程。")
    for city in ([destination] if kind == "hotel" else [origin, destination]):
        if not isinstance(city, str) or not re.fullmatch(r"[\u3400-\u9fff·]{2,24}", city):
            raise ValueError("请使用中文城市名，如上海、北京。")
    for date in ([start_date, end_date] if kind == "hotel" else [start_date]):
        if not isinstance(date, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
            raise ValueError("请提供 YYYY-MM-DD 格式的日期。")
        if dt.date.fromisoformat(date) < dt.date.today():
            raise ValueError("出行日期不能早于今天。")
    if kind == "hotel" and end_date <= start_date:
        raise ValueError("退房日期须晚于入住日期。")
    links = generate_links(origin or destination, destination, start_date, end_date, adults=adults,
                           lookup_stations=False)
    urls = links["hotels" if kind == "hotel" else "transport"]
    results, batches = {}, {}
    if not local_auth:
        providers = [p for p in providers if p != "tuniu"]
    if kind != "flight":
        providers = [p for p in providers if p != "fliggy_top"]
    with ThreadPoolExecutor(max_workers=4) as pool:
        jobs = {p: pool.submit(_query, p, kind, origin, destination, start_date, end_date, adults, limit, local_auth)
                for p in providers}
        for p, job in jobs.items():
            try:
                rows, details = job.result()
            except FileNotFoundError:
                results[p] = {"status": "not_installed"}
                continue
            except PermissionError:
                results[p] = {"status": "authorization_required"}
                continue
            except (OSError, RuntimeError, ValueError, KeyError, IndexError, AttributeError, TypeError, OverflowError, RecursionError,
                    http.client.HTTPException, subprocess.SubprocessError):
                results[p] = {"status": "unavailable"}
                continue
            source = f"{p}/{kind}"
            chosen = {}
            for row in sorted(rows, key=lambda q: q["base_fare"]):
                key = f"{p}:{kind}:{start_date}:{row['number']}:{row['from_stop']}:{row['to_stop']}:{row['departure']}"
                row.update(id=key, source=source, platform=PROVIDERS[p], mode=kind, checked_at=now_iso(),
                           currency="CNY", notes="单人票面价，税费及行李额需核实" if kind == "flight" else "单人二等座")
                if p == "fliggy_top":
                    row["notes"] = "单人销售价，已取得机建燃油明细，行李额需核实"
                elif p == "tuniu" and "ticket_total" in row:
                    row["notes"] = "单人票面价，途牛另返回税费合计，未拆分机建和燃油费"
                elif row.get("hidden_cash_costs", {}).get("ticket_fees") == 0:
                    row["notes"] = "单人含税报价，行李额需核实"
                if kind == "flight" and (fees := row.get("hidden_cash_costs", {}).get("ticket_fees")) is not None:
                    row.setdefault("ticket_total", round(row["base_fare"] + fees, 2))
                chosen.setdefault(key, row)
            if chosen:
                batches[source] = list(chosen.values())[:limit]
            results[p] = {**details, "status": "quoted" if chosen else "reference",
                          "count": min(limit, len(chosen))}
    quotes = sorted((q for items in batches.values() for q in items), key=lambda q: q["base_fare"])
    if save and batches:
        save_live_batches(trip, batches)
    success = [r["status"] in ("quoted", "reference") for r in results.values()]
    return {
        **(provider_auth.hints({p: r["status"] for p, r in results.items()}) if local_auth else {}),
        "ok": not providers or any(success), "source": f"domestic/{kind}", "origin": origin,
        "destination": destination, "depart_date": start_date, "check_out": end_date, "adults": adults,
        "mode": "search" if providers else "links_only", "providers": results, "checked_at": now_iso(),
        "links": {k: v for k, v in urls.items() if k.endswith("_" + kind)},
        "platform_homepages": {"meituan": "https://www.meituan.com/", "fliggy": "https://www.fliggy.com/"},
        "quotes": quotes, "count": len(quotes), "saved": bool(save and batches),
        "price_snapshot": [{"key": q["id"], "price": q["base_fare"], "platform": q["platform"]} for q in quotes],
        "message": "仅供核价，候选、文字推荐和模糊价格不参与排名。请在平台核对日期、余票及最终应付金额。",
    }
