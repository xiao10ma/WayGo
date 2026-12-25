"""Normalize train quotes from the built-in 12306 client or an optional local MCP."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import math
import os
import re
import shutil
from contextlib import suppress
from pathlib import Path
from typing import Any

from . import __version__
from .deeplinks import generate_links
from .pricing import save_live_quotes
from .rail12306 import query_12306_trains
from .storage import load_trip, now_iso

_DEFAULT_SERVER = Path.home() / ".local/share/waygo/12306-mcp-0.3.11/node_modules/12306-mcp/build/index.js"
_SOURCE = "12306-mcp/get-tickets"
_TIMEOUT = 25


def _command() -> list[str] | None:
    node = shutil.which(os.environ.get("WAYGO_NODE", "node"))
    server = Path(os.environ.get("WAYGO_12306_MCP", _DEFAULT_SERVER)).expanduser()
    if node and server.is_absolute() and server.is_file():
        return [node, str(server)]
    return None


def rail_configured() -> bool:
    """Local installation check only. Never start Node during status checks."""
    return _command() is not None


async def _get_tickets(command: list[str], arguments: dict[str, str]) -> list[dict[str, Any]]:
    # Only pass the query, never the trip record or WayGo/Feishu credentials.
    proc = await asyncio.create_subprocess_exec(
        *command, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL, limit=4 * 1024 * 1024,
        env={"PATH": os.environ.get("PATH", ""), "TZ": "Asia/Shanghai"},
    )

    async def rpc(method: str, params: dict[str, Any], request_id: int | None = None) -> Any:
        msg = {"jsonrpc": "2.0", "method": method, "params": params}
        if request_id is not None:
            msg["id"] = request_id
        proc.stdin.write(json.dumps(msg).encode() + b"\n")
        await proc.stdin.drain()
        if request_id is None:
            return
        while line := await proc.stdout.readline():
            response = json.loads(line)
            if not isinstance(response, dict) or response.get("jsonrpc") != "2.0":
                raise ValueError("Invalid MCP response")
            if "id" not in response and str(response.get("method", "")).startswith("notifications/"):
                continue
            if response.get("id") != request_id or "error" in response:
                raise ValueError("MCP request failed")
            return response["result"]
        raise ValueError("MCP server disconnected")

    try:
        init = await rpc("initialize", {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "waygo", "version": __version__},
        }, 1)
        if init["protocolVersion"] != "2025-06-18" or "tools" not in init["capabilities"]:
            raise ValueError("Incompatible MCP server")
        await rpc("notifications/initialized", {})
        result = await rpc("tools/call", {"name": "get-tickets", "arguments": arguments}, 2)
        if not isinstance(result, dict) or result.get("isError") or result["content"][0]["type"] != "text":
            raise ValueError("MCP tool failed")
        # The provider also returns plain text on some failures, even without isError.
        tickets = json.loads(result["content"][0]["text"])
        if not isinstance(tickets, list) or not all(isinstance(t, dict) for t in tickets):
            raise ValueError("Invalid ticket list")
        return tickets
    finally:
        proc.stdin.close()
        try:
            await asyncio.wait_for(proc.wait(), timeout=0.5)
        except asyncio.TimeoutError:
            with suppress(ProcessLookupError):
                proc.kill()
            # Drain unread output so wait() also finishes after an oversized response.
            await proc.communicate()


def _available_quotes(
    tickets: list[dict[str, Any]], date: str, seat: str, url: str, checked_at: str,
    *, source: str = _SOURCE,
) -> list[dict[str, Any]]:
    fields = ("start_train_code", "from_station", "to_station", "start_time", "arrive_time", "lishi")
    quotes = {}
    for train in tickets:
        if train["start_date"] != date or not isinstance(train["prices"], list):
            raise ValueError("Unexpected ticket data")
        if not all(isinstance(train[k], str) and train[k].strip() for k in fields):
            raise ValueError("Incomplete ticket data")
        code, origin, dest = train["start_train_code"], train["from_station"], train["to_station"]
        for fare in train["prices"]:
            if not isinstance(fare, dict):
                raise ValueError("Invalid fare")
            if fare["seat_name"] != seat:
                continue
            left = str(fare.get("num", ""))
            if left not in ("有", "充足") and not re.fullmatch(r"[1-9][0-9]*", left):
                continue
            price = fare.get("price")
            if type(price) not in (int, float) or not math.isfinite(price) or price <= 0:
                continue
            key = f"12306:{date}:{code}:{origin}:{dest}:{seat}"
            duration = re.fullmatch(r"([0-9]+):([0-5][0-9])", train["lishi"])
            if not duration:
                raise ValueError("Invalid train duration")
            quotes[key] = {
                "id": key, "source": source, "checked_at": checked_at,
                "number": code, "label": f"{code} {origin}→{dest} {seat}（单人）",
                "from_stop": origin, "to_stop": dest,
                "main_leg_min": 60 * int(duration[1]) + int(duration[2]),
                "platform": "12306", "mode": "train",
                "base_fare": price, "currency": "CNY", "availability": left,
                "departure": train["start_time"], "arrival": train["arrive_time"],
                "duration": train["lishi"], "url": url,
                "notes": f"{date} {train['start_time']}→{train['arrive_time']}，车程 {train['lishi']}",
            }
    return sorted(quotes.values(), key=lambda q: (q["base_fare"], q["departure"], q["id"]))


def direct_rail_quotes(origin: str, destination: str, date: str) -> dict[str, Any]:
    """Use the native client once. Do not copy its illustrative access costs into live quotes."""
    response = query_12306_trains(
        origin, destination, date, train_types=["G", "D", "C"], only_available=True,
        seat_preference=["ze"], sort_by="price", limit=0, timeout=6,
    )
    if not response.get("ok"):
        return {"status": response.get("reason", "unavailable"), "quotes": [],
                "release_date": response.get("presale_release_date")}
    tickets = []
    for train in response["trains"]:
        seat = train["seats"].get("ze")
        if not train["can_buy"] or not seat or not seat["available"]:
            continue
        tickets.append({
            "start_train_code": train["train_code"], "start_date": train["depart_date"],
            "from_station": train["from_station"], "to_station": train["to_station"],
            "start_time": train["depart_time"], "arrive_time": train["arrive_time"],
            "lishi": train["duration"], "prices": [
                {"seat_name": seat["label"], "num": seat["availability"], "price": seat["price"]},
            ],
        })
    rows = _available_quotes(tickets, date, "二等座", response["deep_link"], now_iso(), source="12306_live")
    for row in rows:
        hour, minute = map(int, row["departure"].split(":"))
        row["arrival_day_offset"] = (hour * 60 + minute + row["main_leg_min"]) // 1440
    return {"status": "quoted" if rows else "no_matching_seat", "quotes": rows}


def train_quotes(
    *, trip_id: str = "", origin: str = "", destination: str = "", depart_date: str = "",
    seat: str = "二等座", limit: int = 5, save: bool = False,
) -> dict[str, Any]:
    """Return comparison inputs and monitor snapshots. Persist only on explicit request."""
    if trip_id is not None and not isinstance(trip_id, str):
        raise ValueError("行程编号须为字符串。")
    if type(save) is not bool or (save and not trip_id):
        raise ValueError("保存车票报价需要指定行程和布尔值 save。")
    if type(limit) is not int or not 1 <= limit <= 20 or not isinstance(seat, str) or not seat.strip():
        raise ValueError("请指定席别，返回数量须为 1 到 20 的整数。")
    if trip_id:
        if origin or destination or depart_date:
            raise ValueError("使用行程查询时不能同时指定其他路线或日期。")
        trip = load_trip(trip_id)
        if trip.get("scope") != "domestic":
            raise ValueError("12306 查询仅支持境内行程。")
        origin, destination, depart_date = trip["origin"], trip["destination"], trip["start_date"]
    if not all(isinstance(x, str) and x.strip() for x in (origin, destination, depart_date)):
        raise ValueError("请指定行程，或同时提供出发地、目的地和出发日期。")
    date = dt.date.fromisoformat(depart_date).isoformat()
    origin, destination, seat = origin.strip(), destination.strip(), seat.strip()
    url = generate_links(origin, destination, date)["transport"]["12306_train"]
    result = {
        "ok": False, "source": _SOURCE, "url": url, "saved": False,
        "origin": origin, "destination": destination, "depart_date": date, "seat": seat,
    }
    command = _command()
    if not command:
        return {**result, "error": "未配置 Node.js 或 12306-mcp，请使用直达链接核价。"}
    arguments = {
        "date": date, "fromStation": origin.removesuffix("市"),
        "toStation": destination.removesuffix("市"), "format": "json",
    }
    try:
        tickets = asyncio.run(asyncio.wait_for(_get_tickets(command, arguments), timeout=_TIMEOUT))
        checked_at = now_iso()
        quotes = _available_quotes(tickets, date, seat, url, checked_at)[:limit]
    except (OSError, asyncio.TimeoutError, ValueError, KeyError, IndexError, TypeError, OverflowError):
        return {**result, "error": "12306 查询失败或返回数据不完整，请打开直达链接核价，遇到验证请手动完成。"}

    snapshot = [
        {"key": q["id"], "platform": "12306", "price": q["base_fare"], "availability": q["availability"]}
        for q in quotes
    ]
    result.update(ok=True, checked_at=checked_at, count=len(quotes), quotes=quotes, price_snapshot=snapshot)
    if not quotes:
        result["message"] = "未查到符合条件且有余票的有效报价，原报价未更新，请在 12306 核实。"
    elif save:
        save_live_quotes(trip, _SOURCE, quotes)
        result["saved"] = True
    return result
