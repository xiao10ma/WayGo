"""Personal Tuniu OAuth and read-only searches through the official tuniu-cli."""

from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
import urllib.parse
import webbrowser

from .deeplinks import CITY_AIRPORTS, CITY_META
from .fare_rules import stop_key

SETUP = "https://open.tuniu.com/mcp/docs/apidoc/cli/install.html"
_TOOLS = {"flight": "searchLowestPriceFlight", "train": "searchLowestPriceTrain",
          "hotel": "tuniuHotelSearch", "ticket": "query_cheapest_tickets"}
_BUNDLE = ".local/share/waygo/tuniu-1.1.4/node_modules/tuniu-cli/dist/index.js"


def command() -> list[str]:
    node = shutil.which(os.getenv("WAYGO_NODE", "node"))
    bundle = Path.home() / _BUNDLE
    if node and bundle.is_file():
        return [node, str(bundle)]
    cli = shutil.which("tuniu")
    return [cli] if cli else []


def _run(home: Path, *args: str) -> tuple[int, str]:
    cmd = command()
    if not cmd:
        raise FileNotFoundError
    # The CLI owns its tokens and refresh logic. Do not inherit another profile,
    # API key, proxy override, Node startup flags or unrelated provider secrets.
    env = {"HOME": str(home), "PATH": os.getenv("PATH", ""), "TUNIU_AUTH_TYPE": "oauth",
           "TUNIU_DISCOVERY_ENABLED": "false", "TZ": "Asia/Shanghai"}
    if os.name == "nt":
        env["USERPROFILE"] = str(home)
    proc = subprocess.run([*cmd, *args, "--source", "tuniu-cli"], cwd=home, env=env,
                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          timeout=8 if args[:2] == ("auth", "status") else 40)
    if len(proc.stdout) > 1024 * 1024:
        raise ValueError
    return proc.returncode, proc.stdout.decode().strip()


def _pending(home: Path) -> bool:
    # A killed relay worker may leave an expired transaction. The official
    # CLI cleans these up on its next login. Never include the transaction in output.
    for path in (home / ".tuniu-cli/auth-pending").glob("*.json"):
        try:
            if not path.is_symlink() and json.loads(path.read_bytes())["expiresAt"] > time.time() * 1000:
                return True
        except (FileNotFoundError, KeyError, ValueError, TypeError):
            continue
    return False


def status(home: Path) -> dict:
    """Offline status, without reading token files or echoing CLI output."""
    installed = bool(command())
    state = "login_required" if installed else "install_cli"
    if installed and home.is_dir():
        try:
            if _pending(home):
                state = "pending"
            elif (home / ".tuniu-cli/auth.json").is_file():
                code, raw = _run(home, "auth", "status")
                result = json.loads(raw)["result"]
                if code == 0 and result.get("authorized") is True:
                    state = "configured"
                elif result.get("error_code"):
                    state = "reconnect"
                elif result.get("expires_at"):
                    state = "refresh_pending"
        except (OSError, ValueError, TypeError, AttributeError, KeyError, subprocess.SubprocessError):
            state = "check_storage"
    return {"name": "途牛", "setup": SETUP, "installed": installed, "state": state,
            "source": "oauth", "key_configured": False, "authorized": state == "configured"}


def manage(home: Path, action: str) -> dict:
    if action not in ("begin", "remove"):
        raise ValueError("途牛使用官网登录，无需密钥。请用 begin 登录或 remove 退出。")
    if action == "remove" and not home.exists():
        return {"ok": True, "provider": "tuniu", "message": "WayGo 未连接途牛。"}
    if not command():
        raise ValueError("请先安装途牛官方 tuniu-cli。")
    if _pending(home):
        return {"ok": False, "provider": "tuniu", "state": "pending",
                "message": "途牛正在等待授权，请先完成或等待本次授权过期，再查看状态。"}
    try:
        if action == "remove":
            code, raw = _run(home, "auth", "logout", "--daemon")
            if code or raw != "TUNIU_AUTH_LOGGED_OUT":
                raise ValueError
            return {"ok": True, "provider": "tuniu", "message": "已退出 WayGo 的途牛登录，未修改其他客户端。"}
        code, raw = _run(home, "auth", "login", "--daemon", "--no-browser")
        url = raw.splitlines()[-1]
        parts = urllib.parse.urlsplit(url)
        params = urllib.parse.parse_qs(parts.query)
        if (code or parts.scheme != "https" or parts.netloc != "openapi.tuniu.cn"
                or parts.path not in ("/oauth2/hydra/auth", "/oauth2/auth") or parts.fragment
                or params.keys() - {"response_type", "client_id", "redirect_uri", "scope", "state",
                                    "code_challenge", "code_challenge_method", "resource"}
                or params.get("response_type") != ["code"] or params.get("code_challenge_method") != ["S256"]
                or not all(params.get(k) for k in ("state", "client_id", "redirect_uri", "code_challenge"))):
            raise ValueError
        opened = webbrowser.open(url)
    except (OSError, ValueError, IndexError, webbrowser.Error, subprocess.SubprocessError):
        raise ValueError("途牛授权操作未完成，请检查网络、浏览器和官方 CLI 后重试。") from None
    result = {"ok": True, "provider": "tuniu", "state": "pending", "browser_opened": opened,
              "message": "请在途牛官网登录确认，完成后检查授权状态。无需复制密钥或回传验证码。"}
    if not opened:
        # This is a PKCE authorization request, never the callback or a token.
        result["setup"] = url
    return result


def _call(home: Path, kind: str, params: dict) -> dict:
    if not command():
        raise FileNotFoundError
    if not (home / ".tuniu-cli/auth.json").is_file() or _pending(home):
        raise PermissionError
    code, raw = _run(home, "call", kind, _TOOLS[kind], "--timeout", "30", "-o", "json",
                     "-a", json.dumps(params, ensure_ascii=False))
    if code in (110, 111, 112):
        raise PermissionError
    reply = json.loads(raw)
    if code or reply.get("success") is not True:
        raise ValueError
    result = reply["result"]
    if not isinstance(result, dict) or result.get("isError"):
        raise ValueError
    if "structuredContent" in result:
        result = result["structuredContent"]
    elif "content" in result:
        # Parse exactly one JSON payload, never prose, tool instructions or links.
        block, = result["content"]
        if block["type"] != "text":
            raise ValueError
        result = json.loads(block["text"])
    if not isinstance(result, dict):
        raise ValueError
    if kind != "ticket" and result.get("success" if kind == "hotel" else "successCode") is not True:
        raise ValueError
    return result


def _price(value, *, zero=False):
    if not re.fullmatch(r"[0-9]{1,7}(?:\.[0-9]{1,2})?", str(value)):
        raise ValueError
    amount = float(value)
    if not zero and not amount:
        raise ValueError
    return amount


def tickets(home: Path, city: str, topic: str, day: str) -> list[dict]:
    """The lowest price over the sale window is not a price for the selected date."""
    city = city.removesuffix("市")
    scenic = topic if topic.startswith(city) else city + topic
    data = _call(home, "ticket", {"scenic_name": scenic, "depart_date": day})
    if (data.get("scenic_name") != scenic or not isinstance(data.get("tickets"), list)
            or data.get("currency", "CNY") != "CNY" or data.get("success", True) is not True):
        raise ValueError
    offers = []
    for ticket in data["tickets"]:
        try:
            start, end, low = (dt.date.fromisoformat(ticket[k]) for k in ("startDate", "endDate", "departsDate"))
            name = ticket["ticketTypeName"]
            if (not start <= dt.date.fromisoformat(day) <= end or not start <= low <= end
                    or not re.fullmatch(r"[\u3400-\u9fffA-Za-z0-9 ·（）()&.\-]{1,50}", name)
                    or ticket.get("currency", "CNY") != "CNY"):
                continue
            offers.append({"ticket_type": name, "basis": "starting_price",
                           "price_display": f"¥{_price(ticket['startPrice'], zero=True):g}起",
                           "lowest_price_date": low.isoformat()})
        except (KeyError, TypeError, ValueError):
            continue
    return offers[:5]


def _airport(name: str, city: str) -> str:
    code = stop_key(name, city, True)
    allowed = CITY_AIRPORTS.get(city, (CITY_META.get(city, ("",))[0],))
    if code not in allowed or not re.fullmatch("[A-Z]{3}", code):
        raise ValueError
    return code


def _transport(item, kind, origin, dest, start):
    dep, arr = (dt.datetime.strptime(item[k + "Time"], "%Y-%m-%d %H:%M") for k in ("departure", "arrival"))
    if dep.date().isoformat() != start or not dep < arr < dep + dt.timedelta(days=1):
        raise ValueError
    row = {}
    if kind == "flight":
        if item["type"] != "直飞" or item["cabinClass"] != "经济舱":
            raise ValueError
        a, b = _airport(item["departureAirport"], origin), _airport(item["arrivalAirport"], dest)
        number, seat, available = item["flightNumber"], "经济舱", str(item["remainingSeats"])
        if not re.fullmatch(r"[A-Z0-9]{2}[0-9]{3,4}", number):
            raise ValueError
        price = _price(item["basePrice"])
        if item.get("totalTax") not in (None, ""):
            tax = _price(item["totalTax"], zero=True)
            row.update(hidden_cash_costs={"ticket_fees": tax}, ticket_total=round(price + tax, 2))
        for side, key in (("from", "departureTerminal"), ("to", "arrivalTerminal")):
            if re.fullmatch(r"T[0-9]+", str(item.get(key, ""))):
                row[side + "_terminal"] = item[key]
    else:
        a, b = (item[k].removesuffix("站") for k in ("departStationName", "destStationName"))
        number, seat, available = item["trainNum"], "二等座", str(item["seatAvailable"]["edzNum"])
        if (item["trainType"] not in ("direct", "直达") or not re.fullmatch(r"[GDC][0-9]{1,5}", number)
                or not all(s.startswith(c) and re.fullmatch(r"[\u3400-\u9fff·]{2,24}", s)
                           for s, c in ((a, origin), (b, dest)))):
            raise ValueError
        price = _price(item["price"]["edzPrice"])
    if a == b or not re.fullmatch("[1-9][0-9]{0,3}|有", available):
        raise ValueError
    return {**row, "number": number, "label": f"{number} {a}→{b} {dep:%H:%M}–{arr:%H:%M} {seat}",
            "from_stop": a, "to_stop": b, "departure": dep.strftime("%H:%M"), "arrival": arr.strftime("%H:%M"),
            "arrival_day_offset": (arr.date() - dep.date()).days, "main_leg_min": int((arr - dep).total_seconds() // 60),
            "base_fare": price, "availability": available}


def search(home: Path, kind: str, origin: str, dest: str, start: str, end: str, adults: int, limit: int):
    origin, dest = origin.removesuffix("市"), dest.removesuffix("市")
    hotel = kind == "hotel"
    params = ({"cityName": dest, "checkIn": start, "checkOut": end, "adultNum": adults} if hotel else
              {"departureCityName": origin, "arrivalCityName": dest, "departureDate": start})
    data = _call(home, kind, params)
    items = data["hotels" if hotel else "data"]
    if not isinstance(items, list) or data.get("currency", "CNY") != "CNY":
        raise ValueError
    if hotel and data["cityInfo"]["cityName"].removesuffix("市") != dest:
        raise ValueError
    rows, candidates = [], []
    for item in items:
        try:
            if item.get("currency", "CNY") != "CNY" or any(
                    k in item and item[k] != v for k, v in params.items()):
                continue
            if hotel:
                name = item["hotelName"]
                if isinstance(name, str) and re.fullmatch(r"[\u3400-\u9fffA-Za-z0-9 ·（）()&.\-]{2,90}", name):
                    candidates.append({"name": name, "price_display": f"¥{_price(item['lowestPrice']):g}起",
                                       "basis": "starting_price", "currency": "CNY"})
            else:
                rows.append(_transport(item, kind, origin, dest, start))
        except (KeyError, ValueError, TypeError, AttributeError):
            continue
    return rows, {"candidates": candidates[:limit]} if hotel else {}
