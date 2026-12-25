#!/usr/bin/env python3
"""WayGo OpenAPI HTTP Bridge (pure Python 3 stdlib).

Exposes WayGo capabilities as a minimal JSON HTTP API + OpenAPI 3.0 spec so
mobile personal agents (e.g., Coze 扣子 custom plugin, Ant LingGuang HTTP tool,
OpenAI Actions / Dots / Muse) can call WayGo tools remotely.

Security:
- Defaults to 127.0.0.1 binding only.
- Refuses to bind to a non-loopback address unless WAYGO_BRIDGE_TOKEN is set.
- All /api/* endpoints require `Authorization: Bearer <token>` when token is set.
"""

from __future__ import annotations

import argparse
import hmac
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from lib import __version__
from lib.amap import MAP_PROVIDER, estimate_route, search_poi
from lib.deeplinks import generate_links
from lib import decision
from lib.domestic import PROVIDERS, SEARCH_FIELDS, domestic_search
from lib.feishu import FeishuError, sync_trip_to_feishu
from lib.guides import GUIDE_FIELDS, travel_guides
from lib.itinerary import patch_itinerary
from lib.pricing import compare_offpeak_windows, compare_quotes, diff_price_snapshots, previous_prices, render_comparison_markdown
from lib.quick import QUICK_FIELDS, SOURCES, quick_search
from lib.rail12306 import merge_quotes_into_trip, query_12306_trains
from lib.reminders import generate_packing_checklist, generate_reminders
from lib.storage import capability_status, load_config, load_trip, now_iso, save_trip
from lib.weather import fetch_weather


SEARCH_PATHS = {"/api/links", "/api/domestic", "/api/guides", "/api/quick", "/api/decide", "/api/compare", "/api/offpeak"}
_UPSTREAM_SLOTS = threading.BoundedSemaphore(4)


def _search_schema(operation: str, summary: str, fields: dict, required: list[str]) -> dict:
    schema = {"type": "object", "properties": fields, "required": required, "additionalProperties": False}
    return {"post": {
        "operationId": operation, "summary": summary,
        "requestBody": {"required": True, "content": {"application/json": {"schema": schema}}},
        "responses": {"200": {"description": "Read-only results and verification links"}},
    }}


def build_openapi_spec(server_url: str = "https://your-waygo-host.example.com", *, search_only: bool = False) -> dict[str, Any]:
    """Build an OpenAPI 3.0.3 schema ready to import into Coze (扣子) or OpenAI Actions."""
    spec = {
        "openapi": "3.0.3",
        "info": {
            "title": "WayGo Travel Planner Plugin API",
            "version": __version__,
            "description": "Cross-platform domestic & international travel planning plugin (12306 live train query, Amap POI & multi-modal commute estimation, deep links, true landed cash comparison, off-peak savings, Open-Meteo weather Plan B, incremental itinerary editing, checklist, and Feishu sync).",
        },
        "servers": [{"url": server_url}],
        "components": {
            "securitySchemes": {
                "BearerAuth": {"type": "http", "scheme": "bearer"}
            }
        },
        "security": [{"BearerAuth": []}],
        "paths": {
            "/api/decide": _search_schema(
                "decideTrip", "Plan a domestic round trip for 1–9 adults. Show group and per-person amounts. Respect confirm_dates. Confirm hotel preferences "
                "before searching stays. Return the selected itinerary in chat. No persistence. Never invent fees or call a subtotal a total.",
                decision.FIELDS, decision.REQUIRED,
            ),
            "/api/quick": _search_schema(
                "quickTravelSearch", "Compare same-flight fares, tax and transfers. Keep market_offers and room_offers out of total rankings. "
                "Use guide_topic for POIs and notes. Check weather first.",
                QUICK_FIELDS, ["destination", "start_date"],
            ),
            "/api/domestic": _search_schema(
                "searchDomesticTravel", "Check domestic flights, trains or hotels. Only quotes are comparable.",
                SEARCH_FIELDS, ["kind", "destination", "start_date"],
            ),
            "/api/guides": _search_schema(
                "organizeTravelGuides", "Build Xiaohongshu searches and review shared notes without saving.",
                GUIDE_FIELDS, ["destination"],
            ),
            "/api/links": {
                "post": {
                    "operationId": "generateTravelLinks",
                    "summary": "Generate pre-filled price-check & guide deep links (12306, Ctrip, Fliggy, Meituan, Xiaohongshu, Booking, Agoda, Trip.com, Google Flights).",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "required": ["origin", "destination", "depart_date"],
                                    "properties": {
                                        "origin": {"type": "string"},
                                        "destination": {"type": "string"},
                                        "depart_date": {"type": "string", "description": "YYYY-MM-DD"},
                                        "return_date": {"type": "string"},
                                        "scope": {"type": "string", "enum": ["domestic", "international"], "default": "domestic"},
                                        "adults": {"type": "integer", "default": 1},
                                    },
                                }
                            }
                        },
                    },
                    "responses": {"200": {"description": "Categorized platform URLs"}},
                }
            },
            "/api/compare": {
                "post": {
                    "operationId": "compareTravelQuotes",
                    "summary": "Calculate true landed cash cost (base fare + hard hidden cash costs - discounts) and separate door-to-door time.",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "required": ["quotes"],
                                    "properties": {"quotes": {"type": "array", "items": {"type": "object"}},
                                                   "transfers": {"type": "object"}},
                                }
                            }
                        },
                    },
                    "responses": {"200": {"description": "Ranked quotes and Markdown table"}},
                }
            },
            "/api/offpeak": {
                "post": {
                    "operationId": "compareOffpeakWindows",
                    "summary": "Compare costs across peak vs off-peak date windows.",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "required": ["windows"],
                                    "properties": {"windows": {"type": "array", "items": {"type": "object"}}},
                                }
                            }
                        },
                    },
                    "responses": {"200": {"description": "Off-peak savings analysis"}},
                }
            },
            "/api/weather": {
                "post": {
                    "operationId": "checkTravelWeather",
                    "summary": "Fetch Open-Meteo daily forecast (plus nearby days), evaluate rain/temperature Plan B triggers, and suggest drier nearby date options.",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "required": ["city", "start_date", "end_date"],
                                    "properties": {
                                        "city": {"type": "string"},
                                        "start_date": {"type": "string"},
                                        "end_date": {"type": "string"},
                                        "nearby_days": {"type": "integer", "default": 3},
                                    },
                                }
                            }
                        },
                    },
                    "responses": {"200": {"description": "Daily forecast, nearby weather, date-change options, and Plan B alerts"}},
                }
            },
            "/api/checklist": {
                "post": {
                    "operationId": "generatePackingChecklist",
                    "summary": "Generate tailored pre-trip packing and document checklist.",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {
                                        "scope": {"type": "string", "enum": ["domestic", "international"]},
                                        "companion": {"type": "string"},
                                        "days": {"type": "integer"},
                                        "tags": {"type": "array", "items": {"type": "string"}},
                                        "weather_hints": {"type": "array", "items": {"type": "string"}},
                                    },
                                }
                            }
                        },
                    },
                    "responses": {"200": {"description": "Categorized checklist"}},
                }
            },
            "/api/12306/query": {
                "post": {
                    "operationId": "query12306Trains",
                    "summary": "Query live 12306 direct trains (schedule, availability, exact seat fares) and optionally convert to transparent compare quotes.",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {
                                        "trip_id": {"type": "string"},
                                        "origin": {"type": "string"},
                                        "destination": {"type": "string"},
                                        "depart_date": {"type": "string", "description": "YYYY-MM-DD"},
                                        "train_types": {"type": "array", "items": {"type": "string"}},
                                        "depart_after": {"type": "string"},
                                        "depart_before": {"type": "string"},
                                        "only_available": {"type": "boolean", "default": False},
                                        "sort_by": {"type": "string", "enum": ["depart", "duration", "price"], "default": "depart"},
                                        "limit": {"type": "integer", "default": 15},
                                        "to_quotes": {"type": "boolean", "default": False},
                                        "quote_train_codes": {"type": "array", "items": {"type": "string"}},
                                        "save_to_trip": {"type": "string"},
                                    },
                                }
                            }
                        },
                    },
                    "responses": {"200": {"description": "12306 live trains, summary, and optional compare quotes"}},
                }
            },
            "/api/amap/poi": {
                "post": {
                    "operationId": "searchAmapPoi",
                    "summary": "Search and verify POIs via Amap (with zero-key OSM fallback when AMAP_API_KEY is unset).",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "required": ["keywords"],
                                    "properties": {
                                        "keywords": {"type": "string"},
                                        "city": {"type": "string"},
                                        "map_provider": MAP_PROVIDER,
                                        "types": {"type": "string"},
                                        "limit": {"type": "integer", "default": 5},
                                    },
                                }
                            }
                        },
                    },
                    "responses": {"200": {"description": "Verified POI list"}},
                }
            },
            "/api/amap/route": {
                "post": {
                    "operationId": "estimateAmapRoute",
                    "summary": "Estimate walking, transit/metro, and driving/taxi commute time & cost via Amap (with zero-key OSRM fallback).",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "required": ["origin", "destination"],
                                    "properties": {
                                        "origin": {"type": "string"},
                                        "destination": {"type": "string"},
                                        "city": {"type": "string"},
                                        "dest_city": {"type": "string"},
                                        "map_provider": MAP_PROVIDER,
                                        "mode": {"type": "string", "enum": ["all", "walking", "transit", "driving"], "default": "all"},
                                    },
                                }
                            }
                        },
                    },
                    "responses": {"200": {"description": "Multi-modal commute estimates"}},
                }
            },
            "/api/trip/get": {
                "post": {
                    "operationId": "getTrip",
                    "summary": "Read the full persisted state of a saved trip.",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "required": ["trip_id"],
                                    "properties": {"trip_id": {"type": "string"}},
                                }
                            }
                        },
                    },
                    "responses": {"200": {"description": "Full trip JSON"}},
                }
            },
            "/api/trip/itinerary/patch": {
                "post": {
                    "operationId": "patchTripItinerary",
                    "summary": "Import or incrementally update a trip itinerary (replace_day, add_item, update_item, remove_item, move_item, switch_plan_b).",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "required": ["trip_id", "operation"],
                                    "properties": {
                                        "trip_id": {"type": "string"},
                                        "operation": {
                                            "type": "string",
                                            "enum": ["import", "replace_day", "add_item", "update_item", "remove_item", "move_item", "switch_plan_b"],
                                        },
                                        "itinerary": {"type": "array", "items": {"type": "object"}},
                                        "day_index": {"type": "integer"},
                                        "day_data": {"type": "object"},
                                        "item": {"type": "object"},
                                        "item_id": {"type": "string"},
                                        "item_index": {"type": "integer"},
                                        "title": {"type": "string"},
                                        "patch": {"type": "object"},
                                        "position": {"type": "integer"},
                                        "target_day_index": {"type": "integer"},
                                        "target_position": {"type": "integer"},
                                        "plan_b_items": {"type": "array", "items": {"type": "object"}},
                                        "restore_plan_a": {"type": "boolean", "default": False},
                                    },
                                }
                            }
                        },
                    },
                    "responses": {"200": {"description": "Updated itinerary day and stale hints"}},
                }
            },
            "/api/monitor": {
                "post": {
                    "operationId": "monitorTripStatus",
                    "summary": "Scheduled trigger endpoint for mobile personal agents (Coze/LingGuang/OpenAI). Checks weather Plan B alerts and optional price drops, returning should_notify and concise mobile push text.",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "required": ["trip_id"],
                                    "properties": {
                                        "trip_id": {"type": "string"},
                                        "skip_weather": {"type": "boolean", "default": False},
                                        "price_snapshot": {"type": "array", "items": {"type": "object"}},
                                        "target_price": {"type": "number"},
                                    },
                                }
                            }
                        },
                    },
                    "responses": {"200": {"description": "Alert flag, summary, and quick actions"}},
                }
            },
            "/api/feishu/sync": {
                "post": {
                    "operationId": "syncTripToFeishu",
                    "summary": "Preview (confirm=false) or idempotently sync a saved trip to Feishu Calendar, Doc, Bitable, and Card.",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "required": ["trip_id"],
                                    "properties": {
                                        "trip_id": {"type": "string"},
                                        "targets": {"type": "array", "items": {"type": "string"}},
                                        "confirm": {"type": "boolean", "default": False},
                                        "extra_note": {"type": "string"},
                                    },
                                }
                            }
                        },
                    },
                    "responses": {"200": {"description": "Dry-run preview or sync result"}},
                }
            },
        },
    }
    if search_only:
        spec["paths"] = {k: v for k, v in spec["paths"].items() if k in SEARCH_PATHS}
        spec["info"]["description"] = "Read-only WayGo search, travel guides and price comparison."
    return spec


def handle_api_post(path: str, payload: dict[str, Any], *, search_only: bool = False) -> dict[str, Any]:
    if search_only and path not in SEARCH_PATHS:
        raise KeyError("Unknown endpoint")
    if not isinstance(payload, dict):
        raise ValueError("请求须为 JSON 对象。")
    if path in ("/api/quick", "/api/decide"):
        allowed = SOURCES.intersection(s.strip() for s in os.getenv("WAYGO_BRIDGE_PROVIDERS", "").split(","))
        search = quick_search if path == "/api/quick" else decision.decide_trip
        slots = 1 if path == "/api/quick" else 2 + int(payload.get("stay") in ("private", "shared_ok"))
        acquired = 0
        try:
            if allowed:
                for _ in range(slots):
                    if not _UPSTREAM_SLOTS.acquire(blocking=False):
                        return search(payload, sources=frozenset())
                    acquired += 1
            return search(payload, sources=allowed)
        finally:
            for _ in range(acquired):
                _UPSTREAM_SLOTS.release()
    if path in ("/api/domestic", "/api/guides"):
        fields = SEARCH_FIELDS if path == "/api/domestic" else GUIDE_FIELDS
        if payload.keys() - fields.keys() or "destination" not in payload:
            raise ValueError("只读查询需指定目的地，且只接受查询条件。")
        if path == "/api/guides":
            return travel_guides(**payload)
        if not {"kind", "start_date"} <= payload.keys():
            raise ValueError("请指定查价类别和日期。")
        # The operator alone decides which upstream services may receive a query.
        enabled = {s.strip() for s in os.getenv("WAYGO_BRIDGE_PROVIDERS", "").split(",")}
        providers = [p for p in PROVIDERS if p in enabled]
        if not providers or not _UPSTREAM_SLOTS.acquire(blocking=False):
            result = domestic_search(**payload, providers=[])
            result["message"] = "实时查询繁忙，请先打开平台核价。" if providers else "请选择平台查看实时价格。"
            return result
        try:
            result = domestic_search(**payload, providers=providers)
        finally:
            _UPSTREAM_SLOTS.release()
        if not result["ok"]:
            result.update(mode="links_only", message="暂未取得实时结果，请打开平台核价。")
        return result
    if path == "/api/links":
        return generate_links(
            origin=payload["origin"],
            destination=payload["destination"],
            depart_date=payload["depart_date"],
            return_date=payload.get("return_date", ""),
            scope=payload.get("scope", "domestic"),
            adults=int(payload.get("adults", 1)),
            lookup_stations=not search_only,
        )
    if path == "/api/compare":
        res = compare_quotes(payload["quotes"], payload.get("transfers"))
        res["markdown"] = render_comparison_markdown(res)
        return res
    if path == "/api/offpeak":
        return compare_offpeak_windows(payload["windows"])
    if path == "/api/weather":
        return fetch_weather(
            payload["city"],
            payload["start_date"],
            payload["end_date"],
            nearby_days=int(payload.get("nearby_days", 3)),
        )
    if path == "/api/checklist":
        return generate_packing_checklist(
            scope=payload.get("scope", "domestic"),
            companion=payload.get("companion", "solo"),
            days=int(payload.get("days", 3)),
            tags=payload.get("tags"),
            weather_hints=payload.get("weather_hints"),
        )
    if path == "/api/12306/query":
        trip = load_trip(payload["trip_id"]) if payload.get("trip_id") else None
        origin = payload.get("origin") or (trip["origin"] if trip else "")
        destination = payload.get("destination") or (trip["destination"] if trip else "")
        depart_date = payload.get("depart_date") or (trip["start_date"] if trip else "")
        if not (origin and destination and depart_date):
            raise ValueError("Provide trip_id or origin + destination + depart_date.")
        save_to_trip = payload.get("save_to_trip") or ""
        need_quotes = bool(payload.get("to_quotes") or payload.get("quote_train_codes") or save_to_trip)
        res = query_12306_trains(
            origin=origin,
            destination=destination,
            depart_date=depart_date,
            train_types=payload.get("train_types"),
            depart_after=payload.get("depart_after", ""),
            depart_before=payload.get("depart_before", ""),
            only_available=bool(payload.get("only_available", False)),
            sort_by=payload.get("sort_by", "depart"),
            limit=int(payload.get("limit", 15)),
            seat_preference=payload.get("seat_preference"),
            to_quotes=need_quotes,
            quote_train_codes=payload.get("quote_train_codes"),
            origin_transfer_cny=float(payload.get("origin_transfer_cny", 25.0)),
            dest_transfer_cny=float(payload.get("dest_transfer_cny", 20.0)),
            origin_transfer_min=int(payload.get("origin_transfer_min", 30)),
            dest_transfer_min=int(payload.get("dest_transfer_min", 25)),
            buffer_min=int(payload.get("buffer_min", 35)),
        )
        if save_to_trip and res.get("ok") and res.get("compare_quotes"):
            target_trip = trip if (trip and trip["trip_id"] == save_to_trip) else load_trip(save_to_trip)
            merged = merge_quotes_into_trip(target_trip, res["compare_quotes"])
            save_trip(target_trip)
            res["saved_to_trip"] = target_trip["trip_id"]
            res["trip_total_quotes"] = len(merged)
        return res
    if path == "/api/amap/poi":
        return search_poi(
            keywords=payload["keywords"],
            city=payload.get("city", ""),
            types=payload.get("types", ""),
            map_provider=payload.get("map_provider", "auto"),
            limit=int(payload.get("limit", 5)),
        )
    if path == "/api/amap/route":
        return estimate_route(
            origin=payload["origin"],
            destination=payload["destination"],
            city=payload.get("city", ""),
            dest_city=payload.get("dest_city", ""),
            mode=payload.get("mode", "all"),
            map_provider=payload.get("map_provider", "auto"),
        )
    if path == "/api/trip/get":
        return load_trip(payload["trip_id"])
    if path == "/api/trip/itinerary/patch":
        trip = load_trip(payload["trip_id"])
        res = patch_itinerary(
            trip,
            payload["operation"],
            itinerary=payload.get("itinerary"),
            day_index=payload.get("day_index"),
            day_data=payload.get("day_data"),
            item=payload.get("item"),
            item_id=payload.get("item_id", ""),
            item_index=payload.get("item_index"),
            title=payload.get("title", ""),
            patch=payload.get("patch"),
            position=payload.get("position"),
            target_day_index=payload.get("target_day_index"),
            target_position=payload.get("target_position"),
            plan_b_items=payload.get("plan_b_items"),
            restore_plan_a=bool(payload.get("restore_plan_a", False)),
        )
        save_trip(trip)
        return res
    if path == "/api/reminders":
        trip = load_trip(payload["trip_id"])
        rems = generate_reminders(trip)
        if payload.get("save", False):
            trip["reminders"] = rems
            save_trip(trip)
        return {"trip_id": trip["trip_id"], "reminders": rems}
    if path == "/api/monitor":
        trip = load_trip(payload["trip_id"])
        alerts: list[str] = []
        weather_res = None
        should_offer_reschedule = False
        if not payload.get("skip_weather", False):
            weather_res = fetch_weather(trip["destination"], trip["start_date"], trip["end_date"], nearby_days=3)
            if weather_res.get("ok") and weather_res.get("plan_b", {}).get("needs_plan_b"):
                for al in weather_res["plan_b"]["alerts"]:
                    alerts.append(f"天气预警 {al['date']}({al['weather']})：{'；'.join(al['reasons'])}")
            advisory = weather_res.get("date_change_advisory") if weather_res.get("ok") else None
            if advisory and advisory.get("should_confirm_date"):
                should_offer_reschedule = True
                if advisory.get("alternative_windows"):
                    best = advisory["alternative_windows"][0]
                    span = best["start_date"] if best["start_date"] == best["end_date"] else f"{best['start_date']}~{best['end_date']}"
                    alerts.append(f"改期参考：附近更佳天气窗口 {span}（{best['shift_label']}）")
        price_diff = None
        if payload.get("price_snapshot"):
            snaps = trip.setdefault("price_snapshots", [])
            prev = previous_prices(snaps, payload["price_snapshot"])
            price_diff = diff_price_snapshots(prev, payload["price_snapshot"], target_price=payload.get("target_price"))
            alerts.extend(price_diff["alerts"])
            snaps.append({"recorded_at": now_iso(), "items": payload["price_snapshot"]})
            save_trip(trip)
        quick_actions = ["切换雨天 Plan B", "同步最新行程到飞书", "微调今日行程动线"]
        if should_offer_reschedule:
            quick_actions.insert(0, "改期到附近晴天日期")
        return {
            "trip_id": trip["trip_id"],
            "should_notify": len(alerts) > 0,
            "notification_title": f"WayGo 行程动态｜{trip.get('title', trip['trip_id'])}",
            "notification_summary": "\n".join(f"- {a}" for a in alerts) if alerts else "天气与票价平稳，无需调整。",
            "alerts": alerts,
            "weather": weather_res,
            "price_diff": price_diff,
            "quick_actions": quick_actions,
        }
    if path == "/api/feishu/sync":
        trip = load_trip(payload["trip_id"])
        cfg = load_config()
        targets = payload.get("targets") or ["calendar", "doc", "bitable", "card"]
        confirm = bool(payload.get("confirm", False))
        res = sync_trip_to_feishu(
            trip,
            cfg["feishu"],
            targets=targets,
            dry_run=not confirm,
            extra_note=payload.get("extra_note", ""),
        )
        if confirm:
            save_trip(trip)
        return res
    raise KeyError(f"Unknown endpoint: {path}")


def make_handler(token: str, public_url: str, *, search_only: bool = False) -> type[BaseHTTPRequestHandler]:
    class WayGoHandler(BaseHTTPRequestHandler):
        def _send_json(self, status: int, data: Any) -> None:
            body = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _authorized(self) -> bool:
            if not token:
                return True
            auth = self.headers.get("Authorization", "")
            expected = f"Bearer {token}"
            return hmac.compare_digest(auth, expected)

        def do_GET(self) -> None:
            if self.path == "/health":
                health = {"ok": True, "version": __version__}
                if not search_only:
                    health["status"] = capability_status()
                self._send_json(200, health)
                return
            if self.path == "/openapi.json":
                self._send_json(200, build_openapi_spec(public_url, search_only=search_only))
                return
            self._send_json(404, {"ok": False, "error": "Not found"})

        def do_POST(self) -> None:
            if not self._authorized():
                self._send_json(401, {"ok": False, "error": "Unauthorized"})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if search_only and not 0 <= length <= 128 * 1024:
                    self._send_json(413, {"ok": False, "error": "Invalid request size"})
                    return
                raw = self.rfile.read(length) if length > 0 else b"{}"
                payload = json.loads(raw.decode("utf-8"))
                result = handle_api_post(self.path, payload, search_only=search_only)
                self._send_json(200, result)
            except KeyError as exc:
                self._send_json(404, {"ok": False, "error": str(exc)})
            except (ValueError, FileNotFoundError, FeishuError, TypeError, AttributeError, OverflowError) as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})

        def log_message(self, fmt: str, *args: Any) -> None:
            sys.stderr.write(f"[waygo-bridge] {self.address_string()} - {fmt % args}\n")

    return WayGoHandler


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="WayGo OpenAPI HTTP Bridge for mobile personal agents")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--public-url", default="", help="Public HTTPS base URL to embed in OpenAPI spec")
    parser.add_argument("--dump-openapi", action="store_true", help="Print OpenAPI 3.0 JSON to stdout and exit")
    parser.add_argument("--search-only", action="store_true", help="Only expose stateless search and comparison endpoints")
    args = parser.parse_args(argv)

    public_url = args.public_url or f"http://{args.host}:{args.port}"
    if args.dump_openapi:
        print(json.dumps(build_openapi_spec(public_url, search_only=args.search_only), ensure_ascii=False, indent=2))
        return 0

    token = os.environ.get("WAYGO_BRIDGE_TOKEN", "")
    if args.host not in ("127.0.0.1", "localhost", "::1") and not token:
        sys.stderr.write(
            "安全拒绝：绑定非本机地址时必须设置环境变量 WAYGO_BRIDGE_TOKEN（Bearer 鉴权令牌）。\n"
        )
        return 2

    server = ThreadingHTTPServer((args.host, args.port), make_handler(token, public_url, search_only=args.search_only))
    sys.stderr.write(f"WayGo HTTP Bridge listening on http://{args.host}:{args.port} (OpenAPI: /openapi.json)\n")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
