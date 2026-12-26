"""Restricted, stateless MCP client for public guest price searches only."""

from __future__ import annotations

import http.client
import json
import urllib.error
import urllib.request

_ENDPOINTS = {
    "kiwi": ("https://mcp.kiwi.com", {"search-flight"}),
    "routeanyday": ("https://routeanyday.com/mcp", {"search_flights", "search_hotels", "get_offer_details"}),
    "onebooking": ("https://onebookingonline.com/mcp", {"search_hotels", "get_hotel_offers"}),
    "pilot": ("https://mcp.pilotplans.com/mcp", {"search_hotels"}),
    "skiplagged": ("https://mcp.skiplagged.com/mcp", {"sk_flights_search", "sk_hotels_search"}),
    "pricewin": ("https://mcp.price.win/mcp", {"search_flights_live", "poll_flight_results",
                                                "search_hotels_live", "poll_search_results"}),
}
_MAX_BYTES = 3 * 1024 * 1024
SOURCE_ERRORS = (OSError, http.client.HTTPException, KeyError, IndexError, ValueError, TypeError,
                 AttributeError, OverflowError, RecursionError)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def _read(response):
    if response.headers.get_content_type() == "text/event-stream":
        remaining = _MAX_BYTES
        while remaining > 0:
            line = response.readline(remaining + 1)
            remaining -= len(line)
            if not line or remaining < 0:
                break
            if line.startswith(b"data:"):
                event = json.loads(line[5:])
                if event.get("id") == 1:
                    return event
        raise ValueError("Missing search result")
    raw = response.read(_MAX_BYTES + 1)
    if len(raw) > _MAX_BYTES:
        raise ValueError("Oversized search response")
    return json.loads(raw)


def call(provider, tool, **args):
    url, allowed = _ENDPOINTS[provider]
    if tool not in allowed:
        raise ValueError("Unsupported search")
    payload = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}}
    request = urllib.request.Request(url, data=json.dumps(payload).encode(), headers={
        "Content-Type": "application/json", "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": "2025-06-18", "User-Agent": "WayGo/1.0",
    })
    timeout = {"pricewin": 9, "onebooking": 16, "skiplagged": 16}.get(provider, 10)
    try:
        with urllib.request.build_opener(_NoRedirect).open(request, timeout=timeout) as response:
            reply = _read(response)
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            raise PermissionError from None
        if exc.code == 429:
            raise BlockingIOError from None
        raise
    if reply.get("id") != 1 or "error" in reply or reply["result"].get("isError"):
        raise ValueError("Price search failed")
    result = reply["result"]
    data = result.get("structuredContent")
    if data is None and provider == "pricewin":
        # Some deployments provide a JSON document as a single content item.
        item, = result["content"]
        data = json.loads(item["text"])
    if not isinstance(data, dict) or data.get("error"):
        raise ValueError("Missing structured prices")
    return data
