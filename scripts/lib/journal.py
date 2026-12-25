"""Warm vertical mobile travel journal poster generator (pure Python 3 stdlib).

Generates crisp 2x Retina 430px-wide vertical mobile editorial posters (one per day)
with real destination/attraction/food photography, embedded route map, transit times,
and sticky-note rainy Plan B — ready to send directly to Feishu or embed inside
Feishu Cloud Docs and save to phone photo album.
"""

from __future__ import annotations

import json
import re
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

from .deeplinks import build_stop_nav_links
from .photos import enrich_stops_with_photos
from .pricing import compare_quotes, selected_budget
from .routemap import (
    _find_headless_browser,
    _render_fallback_png,
    enrich_stops,
    extract_stops_from_trip,
)
from .storage import (
    format_item_time,
    now_iso,
    resolve_planning_style,
    trip_path,
)

JOURNAL_TEMPLATE_PATH = Path(__file__).resolve().parent.parent.parent / "assets" / "mobile-journal-template.html"

_COMPANION_LABELS: dict[str, str] = {
    "solo": "独自漫游",
    "couple": "双人同行",
    "parents": "带父母慢游",
    "kids": "亲子出游",
    "friends": "朋友结伴",
    "group": "多人同行",
    "commando": "高效特种兵",
}

_POSTER_HEIGHT_RE = re.compile(r'data-poster-height="(\d+)"')


def _estimate_poster_height(day: dict[str, Any]) -> int:
    """Accurate fallback height estimate (CSS px at 430px width) when DOM measurement is skipped."""
    h = 470  # masthead + unified cover + metadata strip + map card + footer
    stops = day.get("stops") or []
    transit_types = {"station", "train", "airport", "flight"}
    for s in stops:
        has_photo = bool(s.get("photo_src") or s.get("photo_url"))
        if s.get("type") in transit_types and not has_photo:
            h += 76
        else:
            h += 108
            if has_photo:
                h += 144
        if s.get("note"):
            note_lines = max(1, (len(str(s["note"])) + 20) // 21)
            h += 10 + note_lines * 18
        h += 24  # connector
    if day.get("plan_b"):
        h += 96
    return max(860, min(6400, h))


def _render_file(cmd: list[str], target: Path, *, png: bool, timeout: int) -> bool:
    """Chrome can leave helpers running after writing the complete DOM or PNG."""
    end = time.monotonic() + timeout
    suffix = bytes.fromhex("0000000049454e44ae426082") if png else b"</html>"
    with target.with_suffix(".stdout").open("wb") as output:
        proc = subprocess.Popen(cmd, stdout=output, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)
        try:
            while True:
                done = proc.poll() is not None
                path = target if png else Path(output.name)
                if path.exists() and path.stat().st_size > 256:
                    with path.open("rb") as stream:
                        if not png or stream.read(8) == b"\x89PNG\r\n\x1a\n":
                            stream.seek(-64, 2)
                            tail = stream.read()
                            if (tail if png else tail.rstrip()).endswith(suffix):
                                return True
                if done or time.monotonic() >= end:
                    return False
                time.sleep(0.1)
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()


def capture_vertical_poster_png(
    html_path: Path, png_path: Path, *, width: int = 430, estimated_height: int = 1600,
) -> tuple[bool, str]:
    """Only accept fresh, complete output from a private headless profile."""
    browser = _find_headless_browser()
    if not browser:
        return False, "未检测到本机 Chrome/Edge/Chromium，已降级为纯 Python 路线图。"
    try:
        png_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=png_path.parent, ignore_cleanup_errors=True) as temp:
            work = Path(temp)
            url = html_path.resolve().as_uri()
            flags = ["--disable-gpu", "--no-first-run", "--no-default-browser-check", "--disable-background-networking"]
            measure = [browser, "--headless=new", *flags, f"--user-data-dir={work / 'measure'}",
                       f"--window-size={width},2400", "--virtual-time-budget=2500", "--dump-dom", url]
            height = estimated_height
            if _render_file(measure, work / "page", png=False, timeout=18):
                match = _POSTER_HEIGHT_RE.search((work / "page.stdout").read_text(encoding="utf-8"))
                if match:
                    height = max(860, min(6800, int(match.group(1))))
            for mode in ("--headless=new", "--headless"):
                target = work / ("poster.png" if mode.endswith("new") else "legacy.png")
                cmd = [browser, mode, *flags, f"--user-data-dir={work / target.stem}",
                       "--hide-scrollbars", f"--window-size={width},{height}", "--force-device-scale-factor=2",
                       "--virtual-time-budget=8000", f"--screenshot={target}", url]
                if _render_file(cmd, target, png=True, timeout=30):
                    target.replace(png_path)
                    return True, f"chrome_headless_poster ({Path(browser).name}, {width}x{height}@2x)"
        return False, "浏览器未生成完整海报"
    except (OSError, ValueError) as exc:
        return False, f"海报截图异常：{exc}"


def _build_journal_payload(
    trip: dict[str, Any],
    *,
    allow_network_geocode: bool = True,
    allow_network_photos: bool = True,
    planning_style: str | None = None,
) -> tuple[dict[str, Any], list[str], dict[str, Any]]:
    """Build complete data payload for per-day vertical mobile editorial journal posters."""
    effective_style = resolve_planning_style(trip=trip, override=planning_style)
    scope = trip.get("scope", "domestic")
    dest = trip.get("destination", "")
    raw_stops = extract_stops_from_trip(trip)
    if not raw_stops:
        raise ValueError("该行程尚无可用景点/美食站点，请先导入行程（trip import-itinerary）。")

    enriched, warnings = enrich_stops(
        raw_stops,
        destination=dest,
        scope=scope,
        allow_network_geocode=allow_network_geocode,
    )

    photo_summary = enrich_stops_with_photos(
        enriched,
        destination=dest,
        scope=scope,
        allow_network=allow_network_photos,
        inline_data_uri=True,
    )

    # Keep draft days with no visits (free time or conflicts) without inventing map pins.
    itinerary = trip.get("itinerary") or []
    day_groups: dict[int, list[dict[str, Any]]] = {
        i: [] for i, day in enumerate(itinerary, 1) if "stops_source" in day
    }
    for s in enriched:
        d_idx = int(s.get("day_index") or 1)
        day_groups.setdefault(d_idx, []).append(s)

    days_payload: list[dict[str, Any]] = []
    hotel_anchor = ""
    for d_idx in sorted(day_groups.keys()):
        raw_day_stops = day_groups[d_idx]
        itin_day = itinerary[d_idx - 1] if 0 <= d_idx - 1 < len(itinerary) else {}
        day_stops: list[dict[str, Any]] = []

        for local_seq, s in enumerate(raw_day_stops, start=1):
            item = dict(s)
            item["seq"] = local_seq
            item["time"] = format_item_time(item, effective_style)
            if local_seq == len(raw_day_stops):
                item.pop("dist_to_next_km", None)
                item.pop("leg_to_next", None)
                item.pop("leg_to_next_short", None)
                item.pop("route_polyline", None)
            if item.get("type") == "hotel" and not hotel_anchor:
                hotel_anchor = str(item.get("place") or item.get("name") or "")

            nav = build_stop_nav_links(
                str(item.get("name") or ""),
                place=str(item.get("place") or ""),
                city=str(item.get("city") or dest),
                lat=item.get("lat"),
                lng=item.get("lng"),
                coord_sys=str(item.get("coord_sys") or "wgs84"),
                scope=scope,
            )
            item["nav"] = nav
            day_stops.append(item)

        # Prefer a scenic landmark (`spot`) from this day for the cover; otherwise fall back to trip scenic cover
        day_cover = next(
            (s["photo_src"] for s in day_stops if s.get("photo_src") and s.get("type") == "spot"),
            "",
        )
        if not day_cover:
            day_cover = photo_summary.get("cover_photo_src", "") or next(
                (s["photo_src"] for s in day_stops if s.get("photo_src") and s.get("type") == "food"),
                "",
            )

        day_date = str(itin_day.get("date") or (day_stops[0].get("day_date") if day_stops else ""))
        day_theme = str(itin_day.get("theme") or (day_stops[0].get("day_theme") if day_stops else ""))
        day_label = f"Day {d_idx}" + (f"｜{day_date}" if day_date else "") + (f" · {day_theme}" if day_theme else "")
        days_payload.append(
            {
                "day_index": d_idx,
                "date": day_date,
                "theme": day_theme,
                "day_label": day_label,
                "plan_b": str(itin_day.get("plan_b") or ""),
                "warning": str(itin_day.get("warning") or ""),
                "cover_photo_src": day_cover or photo_summary.get("cover_photo_src", ""),
                "stops": day_stops,
            }
        )

    comp = compare_quotes(trip.get("price_quotes") or [])
    comp_key = str(trip.get("companion") or "solo")
    comp_zh = _COMPANION_LABELS.get(comp_key, comp_key)
    travelers = ", ".join(trip.get("travelers") or ["我"])

    payload = {
        "trip_id": trip["trip_id"],
        "title": trip.get("title") or f"{trip.get('origin', '')}→{dest} 漫游手账",
        "origin": trip.get("origin", ""),
        "destination": dest,
        "start_date": trip.get("start_date", ""),
        "end_date": trip.get("end_date", ""),
        "scope": scope,
        "use_amap_tiles": scope == "domestic",
        "companion_label": f"{comp_zh}（{travelers}）",
        "budget_cny": trip.get("budget_cny"),
        "selected_budget": selected_budget(trip),
        "hotel_anchor": hotel_anchor,
        "day_count": len(days_payload),
        "cover_photo_src": photo_summary.get("cover_photo_src", ""),
        "days": days_payload,
        "packing_checklist": {},
        "reminders": [],
        "price_quotes": comp["items"],
        "poster_mode": True,
        "poster_day_index": 1,
    }
    return payload, warnings, photo_summary


def render_trip_journal(
    trip: dict[str, Any],
    *,
    allow_network_geocode: bool = True,
    allow_network_photos: bool = True,
    render_posters: bool = True,
    day_filter: int | None = None,
    planning_style: str | None = None,
    output_dir: Path | None = None,
) -> dict[str, Any]:
    """Generate per-day vertical mobile editorial journal posters (430px @ 2x PNG) for Feishu."""
    payload, warnings, photo_summary = _build_journal_payload(
        trip,
        allow_network_geocode=allow_network_geocode,
        allow_network_photos=allow_network_photos,
        planning_style=planning_style,
    )

    out_dir = output_dir or trip_path(trip["trip_id"]).parent
    out_dir.mkdir(parents=True, exist_ok=True)
    template = JOURNAL_TEMPLATE_PATH.read_text(encoding="utf-8")

    target_days = payload["days"]
    if day_filter is not None:
        target_days = [d for d in target_days if d["day_index"] == day_filter]
        if not target_days:
            raise ValueError(f"行程中未找到 Day {day_filter}")

    posters: list[dict[str, Any]] = []
    for day in target_days:
        d_idx = day["day_index"]
        poster_html = out_dir / f"{trip['trip_id']}-poster-day{d_idx}.html"
        poster_png = out_dir / f"{trip['trip_id']}-poster-day{d_idx}.png"

        poster_payload = dict(payload)
        poster_payload["poster_mode"] = True
        poster_payload["poster_day_index"] = d_idx
        poster_payload["days"] = [day]
        poster_payload["packing_checklist"] = {}
        poster_payload["reminders"] = []
        poster_payload["price_quotes"] = []
        p_json = json.dumps(poster_payload, ensure_ascii=False).replace("</", "<\\/")
        poster_html.write_text(template.replace("__WAYGO_JOURNAL_DATA__", p_json), encoding="utf-8")

        png_path_str = ""
        engine = "skipped"
        if render_posters:
            est_h = _estimate_poster_height(day)
            ok, eng = capture_vertical_poster_png(poster_html, poster_png, width=430, estimated_height=est_h)
            if ok:
                png_path_str = str(poster_png)
                engine = eng
            elif not any("map_lat" in stop for stop in day["stops"]):
                engine = "text_only"
                warnings.append(f"第 {d_idx} 天缺少截图工具或截图失败，且没有坐标。请直接展示当日行程。")
            else:
                _render_fallback_png(day["stops"], poster_png, width=860, height=1120)
                png_path_str = str(poster_png)
                engine = f"stdlib_fallback ({eng})"
        elif poster_png.is_file():
            png_path_str = str(poster_png)
            engine = "reused_existing"

        posters.append(
            {
                "day_index": d_idx,
                "day_label": day["day_label"],
                "html_path": str(poster_html),
                "png_path": png_path_str,
                "png_engine": engine,
                "photo_count": sum(1 for s in day["stops"] if s.get("photo_src") or s.get("photo_url")),
            }
        )

    stop_photos: list[dict[str, Any]] = []
    for day in payload["days"]:
        for s in day["stops"]:
            if s.get("photo_local_path") or s.get("photo_url") or s.get("xhs_url"):
                stop_photos.append(
                    {
                        "day_index": day["day_index"],
                        "seq": s["seq"],
                        "name": s["name"],
                        "type": s.get("type", "spot"),
                        "photo_url": s.get("photo_url", ""),
                        "photo_local_path": s.get("photo_local_path", ""),
                        "xhs_url": s.get("xhs_url", ""),
                        "xhs_title": s.get("xhs_title", ""),
                        "xhs_is_post": bool(s.get("xhs_is_post")),
                    }
                )

    # Preserve untouched days' posters when rendering a single day via `--day N`
    existing_posters = {
        int(p.get("day_index") or 0): p
        for p in ((trip.get("journal") or {}).get("posters") or [])
        if p.get("day_index")
    }
    for p in posters:
        existing_posters[int(p["day_index"])] = {
            "day_index": p["day_index"],
            "day_label": p["day_label"],
            "html_path": p["html_path"],
            "png_path": p["png_path"],
        }
    merged_posters = [existing_posters[k] for k in sorted(existing_posters.keys())]

    trip["journal"] = {
        "posters": merged_posters,
        "stop_photos": stop_photos,
        "photos_attached": photo_summary.get("photos_attached", 0),
        "xhs_posts_attached": photo_summary.get("xhs_posts_attached", 0),
        "updated_at": now_iso(),
    }

    return {
        "ok": True,
        "trip_id": trip["trip_id"],
        "day_count": len(posters),
        "photos_attached": photo_summary.get("photos_attached", 0),
        "xhs_posts_attached": photo_summary.get("xhs_posts_attached", 0),
        "posters": posters,
        "poster_png_paths": [p["png_path"] for p in posters if p.get("png_path")],
        "warnings": warnings,
    }
