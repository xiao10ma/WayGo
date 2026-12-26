#!/usr/bin/env python3
"""WayGo CLI — Pure Python 3 stdlib toolkit for the WayGo travel planning skill."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from pathlib import Path
from typing import Any

# Allow running from any working directory
SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from lib.amap import MAP_PROVIDER, estimate_route, search_poi
from lib.deeplinks import generate_links
from lib.domestic import domestic_search, domestic_status
from lib.feishu import (
    FeishuError,
    auto_send_map_images_to_personal_dm,
    build_trip_card,
    cleanup_feishu_calendar,
    record_sent_day_hashes,
    select_incremental_day_images,
    send_map_image_to_feishu,
    send_map_images_to_feishu,
    sync_trip_to_feishu,
)
from lib.feishu_auth import begin_qr_registration, check_current_feishu_status, poll_qr_registration
from lib.guides import travel_guides
from lib.itinerary import patch_itinerary
from lib.journal import render_trip_journal
from lib.pricing import (
    compare_offpeak_windows,
    compare_quotes,
    current_quotes,
    diff_price_snapshots,
    previous_prices,
    render_comparison_markdown,
)
from lib import decision, provider_auth
from lib.apply_plan import apply_plan
from lib.quick import QUICK_FIELDS, quick_search
from lib.rail import rail_configured, train_quotes
from lib.rail12306 import merge_quotes_into_trip, query_12306_trains
from lib.reminders import generate_packing_checklist, generate_reminders
from lib.routemap import render_route_map, render_trip_route_map, transfer_route
from lib.storage import (
    add_trip_review,
    capability_status,
    create_trip,
    list_trips,
    load_config,
    load_profile,
    load_trip,
    now_iso,
    save_config,
    save_trip,
    update_profile,
    update_trip,
)
from lib.weather import fetch_weather
from lib.wego import wego_quotes
from lib.wizard import run_interactive_menu


def _emit(data: Any, as_json: bool = True) -> None:
    if as_json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        print(data)


def _read_json_arg(file_path: str | None, inline_json: str | None) -> Any:
    if file_path:
        with open(file_path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    if inline_json:
        return json.loads(inline_json)
    if not sys.stdin.isatty():
        return json.load(sys.stdin)
    raise ValueError("请提供 --file、--json 或通过 stdin 传入 JSON 数据。")


def _split_csv(val: str | None) -> list[str] | None:
    if val is None:
        return None
    return [x.strip() for x in val.split(",") if x.strip()]


# ---------------------------------------------------------------------------
# Subcommand handlers
# ---------------------------------------------------------------------------

def cmd_status(_args: argparse.Namespace) -> None:
    status = capability_status()
    status["rail_mcp_configured"] = rail_configured()
    auth = provider_auth.status()
    status["domestic"] = domestic_status(auth)
    status["provider_auth"] = {k: auth[k] for k in ("offer_setup", "skipped")}
    profile = load_profile()
    status["profile_initialized"] = bool(profile.get("home_city") or profile.get("updated_at"))
    status["home_city"] = profile.get("home_city", "")
    status["planning_style"] = profile.get("planning_style", "flexible")
    status["saved_trips"] = len(list_trips())
    _emit(status)


def cmd_profile(args: argparse.Namespace) -> None:
    if args.action == "show":
        _emit(load_profile())
    elif args.action == "set":
        patch = {
            "home_city": args.home_city,
            "default_pace": args.pace,
            "planning_style": args.planning_style,
            "default_companion": args.companion,
            "dietary_restrictions": _split_csv(args.dietary),
            "airline_memberships": _split_csv(args.airlines),
            "hotel_memberships": _split_csv(args.hotels),
            "visited_cities": _split_csv(args.visited),
            "liked_tags": _split_csv(args.liked),
            "avoided_tags": _split_csv(args.avoided),
        }
        updated = update_profile(patch, append_lists=not args.replace_lists)
        _emit(updated)
    elif args.action == "review":
        updated = add_trip_review(
            trip_id=args.trip,
            destination=args.destination,
            actual_spend_cny=args.actual_spend,
            rating=args.rating,
            highlights=_split_csv(args.highlights) or [],
            pitfalls=_split_csv(args.pitfalls) or [],
            notes=args.notes or "",
        )
        _emit({"ok": True, "trip_reviews_count": len(updated["trip_reviews"]), "profile": updated})


def cmd_config(args: argparse.Namespace) -> None:
    if args.action == "show":
        _emit(capability_status())
    elif args.action == "set":
        cfg = load_config()
        if args.amap_key is not None:
            cfg["amap_api_key"] = args.amap_key
        if args.feishu_app_id is not None:
            cfg["feishu"]["app_id"] = args.feishu_app_id
        if args.feishu_app_secret is not None:
            cfg["feishu"]["app_secret"] = args.feishu_app_secret
        if args.feishu_calendar_id is not None:
            cfg["feishu"]["calendar_id"] = args.feishu_calendar_id
        if args.feishu_chat_id is not None:
            cfg["feishu"]["chat_id"] = args.feishu_chat_id
        if args.feishu_receive_id_type is not None:
            cfg["feishu"]["receive_id_type"] = args.feishu_receive_id_type
        if args.feishu_folder_token is not None:
            cfg["feishu"]["folder_token"] = args.feishu_folder_token
        path = save_config(cfg)
        _emit({"ok": True, "saved_to": str(path), "status": capability_status()})


def cmd_trip(args: argparse.Namespace) -> None:
    if args.action == "create":
        profile = load_profile()
        origin = args.origin or profile.get("home_city") or ""
        if not origin:
            raise ValueError("请指定 --origin，或先在 profile 中设置 home_city。")
        trip = create_trip(
            title=args.title or f"{origin}→{args.destination}出行计划",
            origin=origin,
            destination=args.destination,
            start_date=args.start,
            end_date=args.end,
            scope=args.scope,
            companion=args.companion or profile.get("default_companion", "solo"),
            travelers=_split_csv(args.travelers) or ["我"],
            budget_cny=args.budget,
            trip_id=args.trip_id,
            currency=args.currency,
            planning_style=args.planning_style,
        )
        _emit(trip)
    elif args.action == "list":
        _emit(list_trips())
    elif args.action == "show":
        _emit(load_trip(args.trip))
    elif args.action == "update":
        updated = update_trip(
            args.trip,
            {
                "title": args.title,
                "origin": args.origin,
                "destination": args.destination,
                "start_date": args.start,
                "end_date": args.end,
                "scope": args.scope,
                "companion": args.companion,
                "planning_style": args.planning_style,
                "travelers": _split_csv(args.travelers),
                "budget_cny": args.budget,
                "status": args.status,
            },
        )
        _emit(updated)
    elif args.action == "import-itinerary":
        trip = load_trip(args.trip)
        payload = _read_json_arg(args.file, args.json)
        if isinstance(payload, dict) and "itinerary" in payload:
            itin = payload["itinerary"]
        elif isinstance(payload, list):
            itin = payload
        else:
            raise ValueError("行程 JSON 需为数组或包含 'itinerary' 键的对象。")
        res = patch_itinerary(trip, "import", itinerary=itin)
        save_trip(trip)
        res["days"] = res["total_days"]
        _emit(res)
    elif args.action == "patch-itinerary":
        trip = load_trip(args.trip)
        payload = _read_json_arg(args.file, args.json) if (args.file or args.json) else None
        op = args.op
        kwargs: dict[str, Any] = {
            "day_index": args.day,
            "item_id": args.item_id or "",
            "item_index": args.item_index,
            "title": args.title or "",
            "position": args.position,
            "target_day_index": args.target_day,
            "target_position": args.target_position,
            "restore_plan_a": bool(args.restore_plan_a),
        }
        if op == "replace_day":
            kwargs["day_data"] = payload
        elif op == "add_item":
            kwargs["item"] = payload
        elif op == "update_item":
            kwargs["patch"] = payload
        elif op == "switch_plan_b" and payload is not None:
            kwargs["plan_b_items"] = payload.get("plan_b_items") if isinstance(payload, dict) else payload
        res = patch_itinerary(trip, op, **kwargs)
        save_trip(trip)
        _emit(res)


def cmd_links(args: argparse.Namespace) -> None:
    if args.trip:
        trip = load_trip(args.trip)
        res = generate_links(
            origin=trip["origin"],
            destination=trip["destination"],
            depart_date=trip["start_date"],
            return_date=trip["end_date"],
            scope=trip.get("scope", "domestic"),
            adults=max(1, len(trip.get("travelers") or [1])),
        )
    else:
        if not (args.origin and args.destination and args.depart):
            raise ValueError("请指定 --trip，或同时提供 --origin、--destination 和 --depart。")
        res = generate_links(
            origin=args.origin,
            destination=args.destination,
            depart_date=args.depart,
            return_date=args.return_date or "",
            scope=args.scope,
            adults=args.adults,
        )
    _emit(res)


def cmd_quick(args: argparse.Namespace) -> None:
    _emit(quick_search({k: getattr(args, k) for k in QUICK_FIELDS if getattr(args, k) is not None}))


def cmd_decide(args: argparse.Namespace) -> None:
    _emit(decision.decide_trip({k: getattr(args, k) for k in decision.FIELDS if getattr(args, k) is not None}))


def cmd_apply_plan(args: argparse.Namespace) -> None:
    result = json.load(sys.stdin) if args.file == "-" else _read_json_arg(args.file, None)
    _emit(apply_plan(result, args.plan_index, confirm=args.confirm, posters=not args.no_poster))


def cmd_domestic(args: argparse.Namespace) -> None:
    providers = _split_csv(args.providers) if args.providers is not None else None
    result = domestic_search(
        args.kind, trip_id=args.trip, origin=args.origin, destination=args.destination, start_date=args.start,
        end_date=args.end, adults=args.adults, providers=providers, limit=args.limit, save=args.save,
    )
    _emit(result)
    if not result["ok"]:
        raise SystemExit(1)


def cmd_guides(args: argparse.Namespace) -> None:
    notes = _read_json_arg(args.file, args.json) if args.file or args.json else None
    _emit(travel_guides(trip_id=args.trip, destination=args.destination, topic=args.topic, notes=notes, save=args.save))


def cmd_trains(args: argparse.Namespace) -> None:
    result = train_quotes(
        trip_id=args.trip, origin=args.origin, destination=args.destination, depart_date=args.depart,
        seat=args.seat, limit=args.limit, save=args.save,
    )
    _emit(result)
    if not result["ok"]:
        raise SystemExit(1)


def cmd_wego(args: argparse.Namespace) -> None:
    result = wego_quotes(
        args.kind, trip_id=args.trip, destination=args.destination, start_date=args.start,
        origin=getattr(args, "origin", ""), end_date=getattr(args, "end", ""),
        adults=getattr(args, "adults", 1), limit=args.limit, save=args.save,
    )
    _emit(result)
    if not result["ok"]:
        raise SystemExit(1)


def cmd_transfer(args: argparse.Namespace) -> None:
    _emit(transfer_route(args.city, args.origin, args.destination, args.scope))


def cmd_compare(args: argparse.Namespace) -> None:
    inline = args.json
    if not args.file and not inline and not sys.stdin.isatty():
        inline = sys.stdin.read().strip()
    if args.file or inline:
        data = _read_json_arg(args.file, inline)
        if isinstance(data, dict) and data.get("ok") is False:
            raise ValueError("查询失败，未更新报价。")
        quotes = data.get("quotes") if isinstance(data, dict) else data
        if not isinstance(quotes, list) or not all(isinstance(q, dict) for q in quotes):
            raise ValueError("报价应为数组或包含 quotes 数组的对象。")
        if args.trip and isinstance(data, dict) and "price_snapshot" in data:
            raise ValueError("请在查价命令上使用 --trip <id> --save，避免覆盖已有报价。")
    elif args.trip:
        trip = load_trip(args.trip)
        quotes = current_quotes(trip)
    else:
        raise ValueError("请通过 --trip 或 --file/--json 提供待比价方案。")

    transfers = json.loads(args.transfers) if args.transfers else None
    res = compare_quotes(quotes, transfers)
    if args.trip and (args.file or inline):
        trip = load_trip(args.trip)
        trip["price_quotes"] = quotes
        save_trip(trip)
    if args.format == "markdown":
        _emit(render_comparison_markdown(res), as_json=False)
    else:
        _emit(res)


def cmd_offpeak(args: argparse.Namespace) -> None:
    windows = _read_json_arg(args.file, args.json)
    if isinstance(windows, dict) and "windows" in windows:
        windows = windows["windows"]
    _emit(compare_offpeak_windows(windows))


def cmd_weather(args: argparse.Namespace) -> None:
    nearby_days = max(0, int(args.nearby_days))
    if args.trip:
        trip = load_trip(args.trip)
        res = fetch_weather(trip["destination"], trip["start_date"], trip["end_date"], nearby_days=nearby_days)
    else:
        if not (args.city and args.start and args.end):
            raise ValueError("请指定 --trip，或同时提供 --city、--start 和 --end。")
        res = fetch_weather(args.city, args.start, args.end, nearby_days=nearby_days)
    _emit(res)


def cmd_reminders(args: argparse.Namespace) -> None:
    trip = load_trip(args.trip)
    rems = generate_reminders(trip, tz_offset=args.tz)
    if args.save:
        trip["reminders"] = rems
        save_trip(trip)
    _emit({"trip_id": trip["trip_id"], "count": len(rems), "saved": args.save, "reminders": rems})


def cmd_checklist(args: argparse.Namespace) -> None:
    if args.trip:
        trip = load_trip(args.trip)
        d0 = dt.date.fromisoformat(trip["start_date"])
        d1 = dt.date.fromisoformat(trip["end_date"])
        days = max(1, (d1 - d0).days + 1)
        scope = trip.get("scope", "domestic")
        companion = trip.get("companion", "solo")
    else:
        trip = None
        days = args.days
        scope = args.scope
        companion = args.companion

    cl = generate_packing_checklist(
        scope=scope,
        companion=companion,
        days=days,
        tags=_split_csv(args.tags) or [],
        weather_hints=_split_csv(args.weather_hints) or [],
    )
    if trip and args.save:
        trip["packing_checklist"] = cl
        save_trip(trip)
    _emit(cl)


def cmd_12306(args: argparse.Namespace) -> None:
    trip = load_trip(args.trip) if args.trip else None
    origin = args.origin or (trip["origin"] if trip else "")
    destination = args.destination or (trip["destination"] if trip else "")
    depart_date = args.date or (trip["start_date"] if trip else "")
    if not (origin and destination and depart_date):
        raise ValueError("请指定 --trip，或同时提供 --origin、--destination 和 --date。")

    save_trip_id = args.save_to_trip or (args.trip if args.save_quotes else "")
    need_quotes = bool(args.to_quotes or args.train_codes or save_trip_id)
    res = query_12306_trains(
        origin=origin,
        destination=destination,
        depart_date=depart_date,
        train_types=_split_csv(args.types),
        depart_after=args.after or "",
        depart_before=args.before or "",
        only_available=bool(args.only_available),
        sort_by=args.sort,
        limit=args.limit,
        seat_preference=_split_csv(args.seat),
        to_quotes=need_quotes,
        quote_train_codes=_split_csv(args.train_codes),
        origin_transfer_cny=args.origin_transfer,
        dest_transfer_cny=args.dest_transfer,
        origin_transfer_min=args.origin_transfer_min,
        dest_transfer_min=args.dest_transfer_min,
        buffer_min=args.buffer_min,
    )
    if save_trip_id and res.get("ok") and res.get("compare_quotes"):
        target_trip = trip if (trip and trip["trip_id"] == save_trip_id) else load_trip(save_trip_id)
        merged = merge_quotes_into_trip(target_trip, res["compare_quotes"])
        save_trip(target_trip)
        res["saved_to_trip"] = target_trip["trip_id"]
        res["trip_total_quotes"] = len(merged)
    _emit(res)


def cmd_amap(args: argparse.Namespace) -> None:
    if args.action == "poi":
        res = search_poi(
            keywords=args.keywords,
            map_provider=args.map_provider or "auto",
            city=args.city or "",
            types=args.types or "",
            limit=args.limit,
        )
        _emit(res)
    elif args.action == "route":
        res = estimate_route(
            origin=args.origin,
            destination=args.destination,
            city=args.city or "",
            dest_city=args.dest_city or "",
            mode=args.mode,
            map_provider=args.map_provider or "auto",
        )
        _emit(res)


def cmd_monitor(args: argparse.Namespace) -> None:
    """Manual on-demand re-check: weather + optional price snapshot diff."""
    trip = load_trip(args.trip)
    report: dict[str, Any] = {
        "trip_id": trip["trip_id"],
        "checked_at": now_iso(),
        "weather": None,
        "price_diff": None,
        "alerts": [],
    }

    if not args.skip_weather:
        w = fetch_weather(trip["destination"], trip["start_date"], trip["end_date"], nearby_days=3)
        report["weather"] = w
        if w.get("ok") and w.get("plan_b", {}).get("needs_plan_b"):
            for al in w["plan_b"]["alerts"]:
                report["alerts"].append(f"[天气预警 {al['date']}] {al['weather']}：{'；'.join(al['reasons'])}")
        advisory = w.get("date_change_advisory") if w.get("ok") else None
        if advisory and advisory.get("should_confirm_date") and advisory.get("alternative_windows"):
            best = advisory["alternative_windows"][0]
            span = best["start_date"] if best["start_date"] == best["end_date"] else f"{best['start_date']}~{best['end_date']}"
            report["alerts"].append(f"[改期参考] 附近更佳天气窗口：{span}（{best['shift_label']}，{best['summary']}）")

    if args.snapshot_file or args.snapshot_json:
        current_items = _read_json_arg(args.snapshot_file, args.snapshot_json)
        if isinstance(current_items, dict):
            # Accept full provider results without mixing dates or routes.
            hotel = current_items.get("source") in ("wego/hotel", "domestic/hotel")
            matches = (
                current_items.get("destination") == trip["destination"].strip()
                and current_items.get("depart_date") == trip["start_date"]
                and (current_items.get("check_out") == trip["end_date"] if hotel
                     else current_items.get("origin") == trip["origin"].strip())
            )
            if current_items.get("ok") is not True or not matches or not current_items.get("price_snapshot"):
                raise ValueError("查询无有效报价或路线日期与行程不符，未记录快照。")
            current_items = current_items["price_snapshot"]
        if not isinstance(current_items, list) or not all(isinstance(item, dict) for item in current_items):
            raise ValueError("价格快照应为数组或查价命令的完整结果。")
        snapshots = trip.setdefault("price_snapshots", [])
        prev_items = previous_prices(snapshots, current_items)
        diff = diff_price_snapshots(prev_items, current_items, target_price=args.target_price)
        report["price_diff"] = diff
        report["alerts"].extend(diff["alerts"])
        snapshots.append({"recorded_at": now_iso(), "items": current_items})
        save_trip(trip)

    if args.push_feishu:
        cfg = load_config()
        extra = "\n".join(f"- {a}" for a in report["alerts"]) or "天气与价格均无异常波动。"
        if args.confirm:
            report["feishu_push"] = sync_trip_to_feishu(
                trip, cfg["feishu"], targets=["card"], dry_run=False, extra_note=extra
            )
            save_trip(trip)
        else:
            report["feishu_push"] = {
                "dry_run": True,
                "hint": "添加 --confirm 后才会实际推送飞书卡片。",
                "card": build_trip_card(trip, extra_note=extra),
            }

    _emit(report)


def cmd_map(args: argparse.Namespace) -> None:
    override_stops = None
    if args.file or args.json:
        raw = _read_json_arg(args.file, args.json)
        override_stops = raw["stops"] if isinstance(raw, dict) and "stops" in raw else raw

    split_by_day = not bool(getattr(args, "combined", False))
    day_filter = getattr(args, "day", None)
    planning_style = getattr(args, "planning_style", None)

    if args.trip:
        trip = load_trip(args.trip)
        res = render_trip_route_map(
            trip,
            override_stops=override_stops,
            allow_network_geocode=not args.no_geocode,
            render_png=not args.no_png,
            split_by_day=split_by_day,
            day_filter=day_filter,
            planning_style=planning_style,
        )
        trip["route_map"] = {
            "per_day": res.get("per_day", True),
            "html_path": res["html_path"],
            "png_path": res["png_path"],
            "days": [
                {
                    "day_index": d["day_index"],
                    "day_label": d["day_label"],
                    "html_path": d["html_path"],
                    "png_path": d["png_path"],
                }
                for d in res.get("days", [])
            ],
            "updated_at": now_iso(),
        }
        save_trip(trip)
    else:
        if override_stops is None:
            raise ValueError("请指定 --trip，或通过 --file / --json 提供动线站点数组。")
        res = render_route_map(
            title=args.title or "WayGo 行程动线可视化地图",
            stops=override_stops,
            origin=args.origin or "",
            destination=args.destination or "",
            start_date=args.start or "",
            end_date=args.end or "",
            scope=args.scope,
            output_stem=args.output_stem or "waygo-route-map",
            allow_network_geocode=not args.no_geocode,
            render_png=not args.no_png,
            split_by_day=split_by_day,
            day_filter=day_filter,
            planning_style=planning_style,
        )

    cfg = load_config()
    day_entries = [d for d in res.get("days", []) if d.get("png_path")]
    if args.send_feishu:
        if day_entries:
            res["feishu_send"] = send_map_images_to_feishu(
                day_entries,
                cfg["feishu"],
                dry_run=not args.confirm,
            )
        else:
            res["feishu_send"] = send_map_image_to_feishu(
                res["png_path"],
                cfg["feishu"],
                dry_run=not args.confirm,
            )
    elif not getattr(args, "no_feishu", False) and not args.no_png:
        targets_to_push = day_entries or ([res["png_path"]] if res.get("png_path") else [])
        auto_res = auto_send_map_images_to_personal_dm(targets_to_push, cfg["feishu"])
        if auto_res is not None:
            res["feishu_send"] = auto_res

    _emit(res)


def cmd_journal(args: argparse.Namespace) -> None:
    """Generate warm per-day vertical mobile photo journal posters and push changed days to Feishu."""
    trip = load_trip(args.trip)
    cfg = load_config()
    res = render_trip_journal(
        trip,
        allow_network_geocode=not args.no_geocode,
        allow_network_photos=not args.no_photos,
        render_posters=not args.no_poster,
        day_filter=args.day,
        planning_style=args.planning_style,
    )
    save_trip(trip)

    # Incremental delivery to Feishu: only push changed days on subsequent updates!
    poster_entries = [p for p in res.get("posters", []) if p.get("png_path")]
    day_filter_list = [args.day] if args.day else None
    all_days_flag = bool(getattr(args, "all_days", False))
    to_send_posters, _sent_days, is_inc = select_incremental_day_images(
        trip, poster_entries, day_filter=day_filter_list, all_days=all_days_flag
    )
    if args.send_feishu:
        if to_send_posters:
            res["feishu_send"] = send_map_images_to_feishu(
                to_send_posters,
                cfg["feishu"],
                dry_run=not args.confirm,
            )
            res["feishu_send"]["incremental_only"] = is_inc
            if args.confirm and res["feishu_send"].get("ok"):
                record_sent_day_hashes(trip, [int(e["day_index"]) for e in to_send_posters])
                save_trip(trip)
        elif is_inc:
            res["feishu_send"] = {
                "ok": True,
                "count": 0,
                "skipped_unchanged": True,
                "message": "各天行程无变动，跳过重复发图（强制全量重发请加 --all-days）。",
            }
    elif not getattr(args, "no_feishu", False) and poster_entries:
        if to_send_posters:
            auto_res = auto_send_map_images_to_personal_dm(to_send_posters, cfg["feishu"])
            if auto_res is not None:
                auto_res["incremental_only"] = is_inc
                res["feishu_send"] = auto_res
                if auto_res.get("ok"):
                    record_sent_day_hashes(trip, [int(e["day_index"]) for e in to_send_posters])
                    save_trip(trip)
        elif is_inc:
            res["feishu_send"] = {
                "ok": True,
                "auto": True,
                "count": 0,
                "skipped_unchanged": True,
                "message": "各天行程无变动，未重复向飞书发图。",
            }

    _emit(res)


def cmd_feishu(args: argparse.Namespace) -> None:
    trip = load_trip(args.trip)
    cfg = load_config()
    targets = _split_csv(args.targets) or ["calendar", "doc", "bitable", "card"]
    day_filter = [int(x) for x in _split_csv(getattr(args, "days", None)) or []] or None
    all_days = bool(getattr(args, "all_days", False))

    if args.action == "preview":
        plan = sync_trip_to_feishu(
            trip,
            cfg["feishu"],
            targets=targets,
            dry_run=True,
            extra_note=args.note or "",
            day_filter=day_filter,
            all_days=all_days,
        )
        _emit(plan)
    elif args.action == "sync":
        if not args.confirm:
            plan = sync_trip_to_feishu(
                trip,
                cfg["feishu"],
                targets=targets,
                dry_run=True,
                extra_note=args.note or "",
                day_filter=day_filter,
                all_days=all_days,
            )
            plan["notice"] = "安全保护：当前为 Dry-run 预览，确认无误后请加上 --confirm 执行实际写入。"
            _emit(plan)
            return
        res = sync_trip_to_feishu(
            trip,
            cfg["feishu"],
            targets=targets,
            dry_run=False,
            extra_note=args.note or "",
            day_filter=day_filter,
            all_days=all_days,
        )
        save_trip(trip)
        _emit(res)
    elif args.action == "cleanup":
        res = cleanup_feishu_calendar(trip, cfg["feishu"], dry_run=not args.confirm)
        if args.confirm:
            save_trip(trip)
        _emit(res)


def cmd_feishu_auth(args: argparse.Namespace) -> None:
    if args.action == "begin":
        res = begin_qr_registration(
            brand=args.brand,
            app_name=args.app_name,
            open_browser=True,
        )
        if res.get("ok"):
            if res.get("browser_opened"):
                print("\n已自动在默认浏览器打开飞书官方授权页（已预填日历/云文档/多维表格/消息与发图权限）。", file=sys.stderr)
            if res.get("qr_terminal"):
                print("备用终端二维码（手机飞书扫一扫）：", file=sys.stderr)
                print(res["qr_terminal"], file=sys.stderr)
            if res.get("qr_page_path"):
                print(f"高清二维码页：{res['qr_page_path']}", file=sys.stderr)
            print(f"备用链接：{res['verification_uri_complete']}", file=sys.stderr)
            if res.get("user_code"):
                print(f"确认码：{res['user_code']}\n", file=sys.stderr)
        # Omit qr_terminal from JSON stdout so LLMs never re-type & corrupt block chars
        _emit({k: v for k, v in res.items() if k != "qr_terminal"})
    elif args.action == "poll":
        _emit(
            poll_qr_registration(
                device_code=args.device_code or "",
                brand=args.brand or "",
                wait=args.wait,
                timeout_sec=args.timeout,
            )
        )
    elif args.action == "check":
        _emit(check_current_feishu_status())
    elif args.action == "qr":
        started = begin_qr_registration(
            brand=args.brand,
            app_name=args.app_name,
            open_browser=False,
        )
        if not started.get("ok"):
            _emit(started)
            return
        print("\n请打开手机飞书扫一扫下方二维码完成创建与一键授权：", file=sys.stderr)
        if started.get("qr_terminal"):
            print(started["qr_terminal"], file=sys.stderr)
        print(f"备用链接：{started['verification_uri_complete']}", file=sys.stderr)
        if started.get("user_code"):
            print(f"确认码：{started['user_code']}", file=sys.stderr)
        print("等待手机飞书扫码确认授权中...", file=sys.stderr)
        _emit(poll_qr_registration(wait=True, timeout_sec=args.timeout))


def cmd_setup(args: argparse.Namespace) -> None:
    raise SystemExit(run_interactive_menu(first_run=not args.menu_only))


def cmd_auth(args: argparse.Namespace) -> None:
    _emit(provider_auth.manage(args.action, args.provider, args.confirm, terminal=args.terminal))


# ---------------------------------------------------------------------------
# Argument Parser
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="waygo.py", description="WayGo 出行规划 Skill 工具集（纯 Python 标准库）")
    sub = p.add_subparsers(dest="command", required=True)

    # status
    s_status = sub.add_parser("status", help="查看本地配置、能力层级和行程数")
    s_status.set_defaults(func=cmd_status)

    auth = sub.add_parser("auth", help="本机查价授权管理，密钥只能在弹窗或交互终端中输入")
    auth.add_argument("action", choices=provider_auth.ACTIONS, nargs="?", default="status")
    auth.add_argument("provider", choices=list(provider_auth.TARGETS), nargs="?")
    auth.add_argument("--confirm", action="store_true", help="用户明确同意本次操作")
    auth.add_argument("--terminal", action="store_true", help="connect 时改用本人终端隐藏输入")
    auth.set_defaults(func=cmd_auth)

    # profile
    s_prof = sub.add_parser("profile", help="管理个人旅行偏好档案与行后复盘")
    prof_sub = s_prof.add_subparsers(dest="action", required=True)
    p_show = prof_sub.add_parser("show")
    p_show.set_defaults(func=cmd_profile)

    p_set = prof_sub.add_parser("set")
    p_set.add_argument("--home-city")
    p_set.add_argument("--pace", choices=["relaxed", "balanced", "commando"])
    p_set.add_argument(
        "--planning-style",
        choices=["j", "flexible", "p"],
        help="MBTI 排程风格：j（J人精准时刻表）/ flexible（混合型模糊时段）/ p（P人随性顺路单）",
    )
    p_set.add_argument("--companion", choices=["solo", "couple", "parents", "kids", "friends", "commando"])
    p_set.add_argument("--dietary", help="逗号分隔饮食禁忌")
    p_set.add_argument("--airlines", help="逗号分隔航司会员")
    p_set.add_argument("--hotels", help="逗号分隔酒店会员")
    p_set.add_argument("--visited", help="逗号分隔已去城市")
    p_set.add_argument("--liked", help="逗号分隔偏好标签")
    p_set.add_argument("--avoided", help="逗号分隔避雷标签")
    p_set.add_argument("--replace-lists", action="store_true")
    p_set.set_defaults(func=cmd_profile)

    p_rev = prof_sub.add_parser("review")
    p_rev.add_argument("--trip", required=True)
    p_rev.add_argument("--destination", required=True)
    p_rev.add_argument("--actual-spend", type=float)
    p_rev.add_argument("--rating", type=int, default=5)
    p_rev.add_argument("--highlights", help="逗号分隔高分宝藏标签")
    p_rev.add_argument("--pitfalls", help="逗号分隔踩雷标签")
    p_rev.add_argument("--notes")
    p_rev.set_defaults(func=cmd_profile)

    # config
    s_cfg = sub.add_parser("config", help="管理本地外部集成配置（飞书/高德）")
    cfg_sub = s_cfg.add_subparsers(dest="action", required=True)
    c_show = cfg_sub.add_parser("show")
    c_show.set_defaults(func=cmd_config)

    c_set = cfg_sub.add_parser("set")
    c_set.add_argument("--amap-key")
    c_set.add_argument("--feishu-app-id")
    c_set.add_argument("--feishu-app-secret")
    c_set.add_argument("--feishu-calendar-id")
    c_set.add_argument("--feishu-chat-id")
    c_set.add_argument("--feishu-receive-id-type", choices=["chat_id", "open_id", "user_id", "email"])
    c_set.add_argument("--feishu-folder-token")
    c_set.set_defaults(func=cmd_config)

    # trip
    s_trip = sub.add_parser("trip", help="创建与查看行程状态")
    trip_sub = s_trip.add_subparsers(dest="action", required=True)
    t_create = trip_sub.add_parser("create")
    t_create.add_argument("--title")
    t_create.add_argument("--origin")
    t_create.add_argument("--destination", required=True)
    t_create.add_argument("--start", required=True, help="YYYY-MM-DD")
    t_create.add_argument("--end", required=True, help="YYYY-MM-DD")
    t_create.add_argument("--scope", choices=["domestic", "international"], default="domestic")
    t_create.add_argument("--companion", choices=["solo", "couple", "parents", "kids", "friends", "commando"])
    t_create.add_argument(
        "--planning-style",
        choices=["j", "flexible", "p"],
        help="覆盖个人档案的 MBTI 排程风格（j / flexible / p）",
    )
    t_create.add_argument("--travelers", help="逗号分隔同行人姓名")
    t_create.add_argument("--budget", type=float)
    t_create.add_argument("--trip-id")
    t_create.add_argument("--currency", default="CNY")
    t_create.set_defaults(func=cmd_trip)

    t_list = trip_sub.add_parser("list")
    t_list.set_defaults(func=cmd_trip)

    t_show = trip_sub.add_parser("show")
    t_show.add_argument("--trip", required=True)
    t_show.set_defaults(func=cmd_trip)

    t_upd = trip_sub.add_parser("update", help="修改已有行程日期/目的地/预算/状态")
    t_upd.add_argument("--trip", required=True)
    t_upd.add_argument("--title")
    t_upd.add_argument("--origin")
    t_upd.add_argument("--destination")
    t_upd.add_argument("--start", help="YYYY-MM-DD")
    t_upd.add_argument("--end", help="YYYY-MM-DD")
    t_upd.add_argument("--scope", choices=["domestic", "international"])
    t_upd.add_argument("--companion", choices=["solo", "couple", "parents", "kids", "friends", "commando"])
    t_upd.add_argument(
        "--planning-style",
        choices=["j", "flexible", "p"],
        help="更新本行程的 MBTI 排程风格（j / flexible / p）",
    )
    t_upd.add_argument("--travelers", help="逗号分隔同行人姓名")
    t_upd.add_argument("--budget", type=float)
    t_upd.add_argument("--status", choices=["planning", "booked", "ongoing", "completed"])
    t_upd.set_defaults(func=cmd_trip)

    t_imp = trip_sub.add_parser("import-itinerary", help="整份导入行程并自动分配稳定 item_id")
    t_imp.add_argument("--trip", required=True)
    t_imp.add_argument("--file")
    t_imp.add_argument("--json")
    t_imp.set_defaults(func=cmd_trip)

    t_patch = trip_sub.add_parser("patch-itinerary", help="增量编辑行程（按天替换 / 单站增改删调序 / 一键切换雨天 Plan B）")
    t_patch.add_argument("--trip", required=True)
    t_patch.add_argument(
        "--op",
        required=True,
        choices=["replace_day", "add_item", "update_item", "remove_item", "move_item", "switch_plan_b"],
    )
    t_patch.add_argument("--day", type=int, required=True, help="目标天数（从 1 开始）")
    t_patch.add_argument("--item-id", help="站点稳定 item_id")
    t_patch.add_argument("--item-index", type=int, help="站点当日序号（从 1 开始，兼容旧无 ID 数据）")
    t_patch.add_argument("--title", help="按站点标题匹配定位")
    t_patch.add_argument("--position", type=int, help="add_item 插入位置（从 1 开始）")
    t_patch.add_argument("--target-day", type=int, help="move_item 目标天数（默认当天）")
    t_patch.add_argument("--target-position", type=int, help="move_item 目标位置（从 1 开始）")
    t_patch.add_argument("--restore-plan-a", action="store_true", help="switch_plan_b 时恢复原行程 Plan A")
    t_patch.add_argument("--file", help="day_data / item / patch / plan_b_items JSON 文件")
    t_patch.add_argument("--json", help="内联 JSON")
    t_patch.set_defaults(func=cmd_trip)

    # links
    s_links = sub.add_parser("links", help="生成各平台预填直达查价与攻略深链")
    s_links.add_argument("--trip")
    s_links.add_argument("--origin")
    s_links.add_argument("--destination")
    s_links.add_argument("--depart")
    s_links.add_argument("--return", dest="return_date")
    s_links.add_argument("--scope", choices=["domestic", "international"], default="domestic")
    s_links.add_argument("--adults", type=int, default=1)
    s_links.set_defaults(func=cmd_links)

    decide = sub.add_parser("decide", help="1 至 9 位成人往返方案，比较票价、住宿、预算和游玩时间")
    for field, spec in decision.FIELDS.items():
        flag = {"start_date": "start", "end_date": "end"}.get(field, field.replace("_", "-"))
        options = {"dest": field, "required": field in decision.REQUIRED, "help": spec.get("description")}
        if spec["type"] == "boolean":
            options["action"] = "store_true"
        else:
            options["type"] = {"object": json.loads, "array": json.loads, "number": float, "integer": int}.get(spec["type"], str)
            options["choices"] = spec.get("enum")
        decide.add_argument("--" + flag, **options)
    decide.set_defaults(func=cmd_decide)

    apply = sub.add_parser("apply-plan", help="预览或确认选中的往返方案，生成本地行程和手账")
    apply.add_argument("--file", required=True, help="本次 decide 原始输出，- 表示标准输入")
    apply.add_argument("--plan-index", required=True, type=int, help="方案序号，从 0 开始")
    apply.add_argument("--confirm", action="store_true", help="用户确认后新建行程，不发送飞书")
    apply.add_argument("--no-poster", action="store_true", help="仅生成本地手账页面，跳过 PNG")
    apply.set_defaults(func=cmd_apply_plan)

    quick = sub.add_parser("quick", help="免配置查天气、余票和机票，比较含接驳和机建燃油的总价或耗时")
    quick.add_argument("--guide-topic")
    quick.add_argument("--depth", choices=QUICK_FIELDS["depth"]["enum"])
    quick.add_argument("--origin-place")
    quick.add_argument("--destination-place")
    quick.add_argument("--transfer-mode", choices=QUICK_FIELDS["transfer_mode"]["enum"])
    quick.add_argument("--origin")
    quick.add_argument("--destination", required=True)
    quick.add_argument("--start", dest="start_date", required=True)
    quick.add_argument("--end", dest="end_date")
    quick.add_argument("--kind", choices=QUICK_FIELDS["kind"]["enum"])
    quick.add_argument("--preference", choices=QUICK_FIELDS["preference"]["enum"])
    quick.add_argument("--adults", type=int, choices=range(1, 10))
    quick.add_argument("--rooms", type=int, choices=range(1, 10))
    quick.add_argument("--keep-dates", action="store_true", help="用户已确认保留有降雨风险的日期")
    quick.add_argument("--transfers", type=json.loads, help="按站点提供接驳费 JSON，默认每人，整车用 scope=party")
    quick.add_argument("--flight-fees", type=json.loads, help="按报价 ID 或航班号提供已核实的机建燃油 JSON")
    quick.add_argument("--checkouts", type=json.loads, help="用户确认的飞猪、携程或美团结算价 JSON 数组，不含个人信息")
    quick.add_argument("--map-provider", choices=MAP_PROVIDER["enum"], help="open 仅使用开源地图，跳过高德")
    quick.set_defaults(func=cmd_quick)

    domestic = sub.add_parser("domestic", help="查询国内平台，分开返回可比票价和待核候选")
    domestic.add_argument("kind", choices=["flight", "train", "hotel"])
    domestic.add_argument("--trip", default="")
    domestic.add_argument("--origin", default="")
    domestic.add_argument("--destination", default="")
    domestic.add_argument("--start", default="")
    domestic.add_argument("--end", default="")
    domestic.add_argument("--adults", type=int, default=1)
    domestic.add_argument("--providers", help="逗号分隔 fliggy,fliggy_top,ctrip,meituan,tuniu，空字符串只生成链接")
    domestic.add_argument("--limit", type=int, default=5)
    domestic.add_argument("--save", action="store_true", help="只更新有明确票价的来源")
    domestic.set_defaults(func=cmd_domestic)

    guides = sub.add_parser("guides", help="生成小红书攻略搜索，整理主动分享的笔记")
    guides.add_argument("--trip", default="")
    guides.add_argument("--destination", default="")
    guides.add_argument("--topic", default="")
    guides.add_argument("--file", help="笔记数组，每条含 url，可选 summary 和 published")
    guides.add_argument("--json")
    guides.add_argument("--save", action="store_true")
    guides.set_defaults(func=cmd_guides)

    s_trains = sub.add_parser("trains", help="通过本机 12306 MCP 查询有余票的直达车次和单人票面价")
    s_trains.add_argument("--trip")
    s_trains.add_argument("--origin")
    s_trains.add_argument("--destination")
    s_trains.add_argument("--depart")
    s_trains.add_argument("--seat", default="二等座")
    s_trains.add_argument("--limit", type=int, default=5)
    s_trains.add_argument("--save", action="store_true", help="更新行程中的自动车票报价，保留手动报价")
    s_trains.set_defaults(func=cmd_trains)

    for kind, help_text in (("flight", "查询单人单程直飞经济舱票价"), ("hotel", "查询一间房全程含税房价")):
        query = sub.add_parser(kind + "s", help=help_text)
        query.add_argument("--trip", default="")
        query.add_argument("--destination", default="")
        query.add_argument("--start", default="")
        if kind == "flight":
            query.add_argument("--origin", default="")
        else:
            query.add_argument("--end", default="", help="退房日期")
            query.add_argument("--adults", type=int, choices=[1, 2], default=1)
        query.add_argument("--limit", type=int, default=5)
        query.add_argument("--save", action="store_true", help="仅更新行程中的该来源报价")
        query.set_defaults(func=cmd_wego, kind=kind)

    s_transfer = sub.add_parser("transfer", help="查询市内接驳路线距离和估时")
    s_transfer.add_argument("--city", required=True)
    s_transfer.add_argument("--origin", required=True)
    s_transfer.add_argument("--destination", required=True)
    s_transfer.add_argument("--scope", choices=["domestic", "international"], default="domestic")
    s_transfer.set_defaults(func=cmd_transfer)

    # compare
    s_cmp = sub.add_parser("compare", help="计算真实落地总现金并对比门到门耗时")
    s_cmp.add_argument("--trip")
    s_cmp.add_argument("--file")
    s_cmp.add_argument("--json")
    s_cmp.add_argument("--transfers", help="本次比价的接驳 JSON，按车站或机场代码提供 cash、minutes 和出发前 buffer_min")
    s_cmp.add_argument("--format", choices=["json", "markdown"], default="json")
    s_cmp.set_defaults(func=cmd_compare)

    # offpeak
    s_off = sub.add_parser("offpeak", help="多日期窗口错峰省钱测算")
    s_off.add_argument("--file")
    s_off.add_argument("--json")
    s_off.set_defaults(func=cmd_offpeak)

    # weather
    s_w = sub.add_parser("weather", help="Open-Meteo 零 Key 天气查询、附近晴天改期建议与 Plan B 评估")
    s_w.add_argument("--trip")
    s_w.add_argument("--city")
    s_w.add_argument("--start")
    s_w.add_argument("--end")
    s_w.add_argument("--nearby-days", type=int, default=3, help="同时查看前后几天天气用于改期对比（默认 3 天，设为 0 关闭）")
    s_w.set_defaults(func=cmd_weather)

    # reminders
    s_rem = sub.add_parser("reminders", help="反推放票/抢票/值机/取号/行前复查节点")
    s_rem.add_argument("--trip", required=True)
    s_rem.add_argument("--tz", default="+08:00")
    s_rem.add_argument("--save", action="store_true")
    s_rem.set_defaults(func=cmd_reminders)

    # checklist
    s_cl = sub.add_parser("checklist", help="生成智能打包与办证清单")
    s_cl.add_argument("--trip")
    s_cl.add_argument("--scope", choices=["domestic", "international"], default="domestic")
    s_cl.add_argument("--companion", default="solo")
    s_cl.add_argument("--days", type=int, default=3)
    s_cl.add_argument("--tags", help="逗号分隔玩法标签，如 beach,hiking,snow")
    s_cl.add_argument("--weather-hints", help="逗号分隔气候提示")
    s_cl.add_argument("--save", action="store_true")
    s_cl.set_defaults(func=cmd_checklist)

    # 12306 live query
    s_rail = sub.add_parser("12306", help="12306 零 Key 实时余票、时刻与全席别票价查询（支持一键转透明比价）")
    s_rail.add_argument("--trip", help="已建档的 trip_id（自动读取出发地、目的地与出发日期）")
    s_rail.add_argument("--origin", help="出发城市或车站名（如 上海 / 上海虹桥）")
    s_rail.add_argument("--destination", help="到达城市或车站名（如 杭州 / 成都东）")
    s_rail.add_argument("--date", help="出发日期 YYYY-MM-DD")
    s_rail.add_argument("--types", help="逗号分隔车型过滤，如 G,D,C")
    s_rail.add_argument("--after", help="最早出发时间，如 08:00")
    s_rail.add_argument("--before", help="最晚出发时间，如 18:00")
    s_rail.add_argument("--only-available", action="store_true", help="仅显示有余票车次")
    s_rail.add_argument("--sort", choices=["depart", "duration", "price"], default="depart")
    s_rail.add_argument("--limit", type=int, default=15)
    s_rail.add_argument("--seat", help="逗号分隔优先席别，如 ze,zy,yw")
    s_rail.add_argument("--to-quotes", action="store_true", help="自动提炼代表车次转为 compare 透明比价格式")
    s_rail.add_argument("--train-codes", help="逗号分隔指定要转为比价方案的车次号，如 G12,D3201")
    s_rail.add_argument("--save-to-trip", help="将生成的比价方案合并保存到指定 trip_id")
    s_rail.add_argument("--save-quotes", action="store_true", help="配合 --trip 使用，直接合并保存到该行程")
    s_rail.add_argument("--origin-transfer", type=float, help="已确认的出发站接驳费（元），免费填 0，未知留空")
    s_rail.add_argument("--dest-transfer", type=float, help="已确认的到达站接驳费（元），免费填 0，未知留空")
    s_rail.add_argument("--origin-transfer-min", type=int, help="到出发站的接驳分钟数")
    s_rail.add_argument("--dest-transfer-min", type=int, help="离开到达站的接驳分钟数")
    s_rail.add_argument("--buffer-min", type=int, help="预留进站及候车分钟数")
    s_rail.set_defaults(func=cmd_12306)

    # amap POI & multi-modal commute route
    s_amap = sub.add_parser("amap", help="高德 POI 核验与多模式通勤耗时/打车估价测算（无 Key 自动优雅降级）")
    amap_sub = s_amap.add_subparsers(dest="action", required=True)
    a_poi = amap_sub.add_parser("poi", help="搜索并核验景点/餐厅/酒店真实位置、评分、人均与营业时间")
    a_poi.add_argument("--keywords", required=True, help="搜索关键词")
    a_poi.add_argument("--city", help="限定城市（如 成都 / 临海）")
    a_poi.add_argument("--types", help="高德 POI 类型码（可选）")
    a_poi.add_argument("--limit", type=int, default=5)
    a_poi.add_argument("--map-provider", choices=MAP_PROVIDER["enum"], help="open 仅使用开源地图，跳过高德")
    a_poi.set_defaults(func=cmd_amap)

    a_route = amap_sub.add_parser("route", help="测算两点间步行/公交地铁/驾车（含打车估价）耗时与距离")
    a_route.add_argument("--origin", required=True, help="起点地名或 lng,lat 坐标")
    a_route.add_argument("--destination", required=True, help="终点地名或 lng,lat 坐标")
    a_route.add_argument("--city", help="起点所在城市")
    a_route.add_argument("--dest-city", help="终点所在城市（跨城公交时使用）")
    a_route.add_argument("--mode", choices=["all", "walking", "transit", "driving"], default="all")
    a_route.add_argument("--map-provider", choices=MAP_PROVIDER["enum"], help="open 仅使用开源地图，跳过高德")
    a_route.set_defaults(func=cmd_amap)

    # monitor
    s_mon = sub.add_parser("monitor", help="手动触发天气复查与价格快照涨跌检测")
    s_mon.add_argument("--trip", required=True)
    s_mon.add_argument("--skip-weather", action="store_true")
    s_mon.add_argument("--snapshot-file")
    s_mon.add_argument("--snapshot-json")
    s_mon.add_argument("--target-price", type=float)
    s_mon.add_argument("--push-feishu", action="store_true")
    s_mon.add_argument("--confirm", action="store_true")
    s_mon.set_defaults(func=cmd_monitor)

    # map (visual route map HTML + PNG screenshot + optional Feishu image push)
    s_map = sub.add_parser("map", help="按天生成动线可视化地图（默认每天一张 HTML + PNG，含车站/酒店/景点顺序，并可按天直发飞书）")
    s_map.add_argument("--trip", help="已建档的 trip_id（优先读取该行程动线并持久化地图路径）")
    s_map.add_argument("--file", help="站点 JSON 文件（数组或含 stops 键的对象）")
    s_map.add_argument("--json", help="内联站点 JSON")
    s_map.add_argument("--title", help="地图标题（未传 --trip 时使用）")
    s_map.add_argument("--origin")
    s_map.add_argument("--destination")
    s_map.add_argument("--start")
    s_map.add_argument("--end")
    s_map.add_argument("--scope", choices=["domestic", "international"], default="domestic")
    s_map.add_argument("--output-stem", help="输出文件名前缀")
    s_map.add_argument("--day", type=int, help="仅生成并发送指定天数（如 --day 1）")
    s_map.add_argument("--combined", action="store_true", help="将多天合并画到一张总图（默认按每天一张分开生成）")
    s_map.add_argument(
        "--planning-style",
        choices=["j", "flexible", "p"],
        help="覆盖本次动线地图的时间展示风格（默认继承行程或个人档案）",
    )
    s_map.add_argument("--no-geocode", action="store_true", help="跳过在线地理编码，仅使用已有 lat/lng")
    s_map.add_argument("--no-png", action="store_true", help="仅生成交互式 HTML，不截 PNG 图")
    s_map.add_argument("--no-feishu", action="store_true", help="跳过自动推送到飞书个人私聊（默认已绑个人飞书时自动发图）")
    s_map.add_argument("--send-feishu", action="store_true", help="显式按天将地图 PNG 上传并依次发送到飞书（群聊默认 Dry-run，加 --confirm 执行）")
    s_map.add_argument("--confirm", action="store_true", help="确认发送地图图片到飞书")
    s_map.set_defaults(func=cmd_map)

    # journal (warm per-day vertical mobile photo journal posters for Feishu)
    s_jrn = sub.add_parser(
        "journal",
        help="生成带景点/美食实拍图的暖色竖屏漫游手账海报（按天出图，默认增量仅推变动天数到飞书）",
    )
    s_jrn.add_argument("--trip", required=True, help="已建档的 trip_id")
    s_jrn.add_argument("--day", type=int, help="仅生成指定天数的竖屏海报（如 --day 1）")
    s_jrn.add_argument(
        "--planning-style",
        choices=["j", "flexible", "p"],
        help="覆盖本次手账的时间展示风格",
    )
    s_jrn.add_argument("--no-photos", action="store_true", help="跳过在线拉取景点/美食实拍图")
    s_jrn.add_argument("--no-poster", action="store_true", help="跳过重新截 PNG 海报")
    s_jrn.add_argument("--no-geocode", action="store_true", help="跳过在线地理编码")
    s_jrn.add_argument("--no-feishu", action="store_true", help="跳过自动推送手账海报到飞书个人私聊")
    s_jrn.add_argument("--send-feishu", action="store_true", help="显式按天推送竖屏手账海报到飞书（加 --confirm 执行）")
    s_jrn.add_argument("--all-days", action="store_true", help="强制推送全部天数（默认增量仅推有变动的当天，避免刷屏）")
    s_jrn.add_argument("--confirm", action="store_true", help="确认发送到飞书")
    s_jrn.set_defaults(func=cmd_journal)

    # feishu
    s_fs = sub.add_parser("feishu", help="飞书三件套 Dry-run 预览、幂等增量同步与清理")
    fs_sub = s_fs.add_subparsers(dest="action", required=True)
    for act in ("preview", "sync", "cleanup"):
        sub_p = fs_sub.add_parser(act)
        sub_p.add_argument("--trip", required=True)
        sub_p.add_argument("--targets", help="逗号分隔：calendar,doc,bitable,card,map")
        sub_p.add_argument("--days", help="仅推送指定天数，逗号分隔如 2 或 2,3（默认首次全量，后续增量仅推变动天数）")
        sub_p.add_argument("--all-days", action="store_true", help="强制推送全部天数海报/地图（忽略增量差异过滤）")
        sub_p.add_argument("--note")
        if act in ("sync", "cleanup"):
            sub_p.add_argument("--confirm", action="store_true")
        sub_p.set_defaults(func=cmd_feishu)

    # feishu-auth (official registration: browser first -> QR fallback -> link fallback)
    s_fa = sub.add_parser("feishu-auth", help="飞书官方一键绑定（默认自动打开授权网页，其次二维码，再其次备用链接）")
    fa_sub = s_fa.add_subparsers(dest="action", required=True)
    fa_begin = fa_sub.add_parser("begin", help="发起飞书授权：默认自动打开浏览器授权页，同时生成高清二维码页与备用链接")
    fa_begin.add_argument("--brand", choices=["feishu", "lark"], default="feishu")
    fa_begin.add_argument("--app-name", default="WayGo")
    fa_begin.set_defaults(func=cmd_feishu_auth)

    fa_poll = fa_sub.add_parser("poll", help="检查或轮询扫码确认状态，成功后自动保存至本地 600 配置")
    fa_poll.add_argument("--device-code")
    fa_poll.add_argument("--brand", choices=["feishu", "lark"])
    fa_poll.add_argument("--wait", action="store_true")
    fa_poll.add_argument("--timeout", type=int, default=180)
    fa_poll.set_defaults(func=cmd_feishu_auth)

    fa_chk = fa_sub.add_parser("check", help="检测当前飞书应用的机器人激活状态、企业审批状态与关键权限")
    fa_chk.set_defaults(func=cmd_feishu_auth)

    fa_qr = fa_sub.add_parser("qr", help="一步式终端打印飞书二维码（预填全部权限）并等待扫码确认（同 botmux 体验）")
    fa_qr.add_argument("--brand", choices=["feishu", "lark"], default="feishu")
    fa_qr.add_argument("--app-name", default="WayGo")
    fa_qr.add_argument("--timeout", type=int, default=300)
    fa_qr.set_defaults(func=cmd_feishu_auth)

    # setup (interactive terminal wizard)
    s_setup = sub.add_parser("setup", help="打开交互式配置向导与控制菜单")
    s_setup.add_argument("--menu-only", action="store_true")
    s_setup.set_defaults(func=cmd_setup)

    return p


def main(argv: list[str] | None = None) -> int:
    raw_argv = sys.argv[1:] if argv is None else argv
    if not raw_argv and sys.stdin.isatty():
        return run_interactive_menu(first_run=False)
    parser = build_parser()
    args = parser.parse_args(raw_argv)
    try:
        args.func(args)
        return 0
    except (ValueError, FileNotFoundError, FeishuError, json.JSONDecodeError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
