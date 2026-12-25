"""Warm mobile travel journal H5 & vertical poster generator + EdgeOne Pages publisher.

Route A (zero extra accounts, ready out of the box):
- Generates crisp 2x Retina 430px-wide vertical mobile editorial posters (one per day)
  with real destination/attraction/food photography, embedded route map, transit times,
  and sticky-note rainy Plan B — ready to send directly to Feishu or save to phone album.

Route B (true interactive mobile H5 hosted in mainland China via Tencent Cloud EdgeOne Pages):
- Generates a standalone interactive mobile travel journal H5 (`<trip_id>-journal.html`)
  with Day tabs, zoomable map, real attraction/food photos, one-tap Amap/Baidu/Google nav,
  one-tap Xiaohongshu real-photo search, local-persisted packing checklist, reminders & quotes.
- Publishes via Tencent Cloud EdgeOne Pages CLI (or a custom upload command) into a
  persistent multi-trip staging directory so existing trip links remain live and updates
  overwrite the same URL cleanly.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import secrets
import shlex
import shutil
import subprocess
import urllib.parse
from pathlib import Path
from typing import Any

from .deeplinks import build_stop_nav_links
from .photos import enrich_stops_with_photos
from .pricing import compare_quotes
from .routemap import (
    _find_headless_browser,
    _render_fallback_png,
    enrich_stops,
    extract_stops_from_trip,
)
from .storage import (
    format_item_time,
    get_waygo_home,
    load_config,
    now_iso,
    resolve_planning_style,
    save_config,
    trip_path,
)

JOURNAL_TEMPLATE_PATH = Path(__file__).resolve().parent.parent.parent / "assets" / "mobile-journal-template.html"

_COMPANION_LABELS: dict[str, str] = {
    "solo": "独自漫游",
    "couple": "双人同行",
    "parents": "带父母慢游",
    "kids": "亲子出游",
    "friends": "朋友结伴",
    "commando": "高效特种兵",
}

_URL_RE = re.compile(r"https://[a-zA-Z0-9._-]+(?:\.[a-zA-Z]{2,})(?:/[^\s\"'<>)]*)?")
_POSTER_HEIGHT_RE = re.compile(r'data-poster-height="(\d+)"')


def _ics_escape(text: str) -> str:
    return (
        str(text or "")
        .replace("\\", "\\\\")
        .replace("\r\n", "\n")
        .replace("\n", "\\n")
        .replace(",", "\\,")
        .replace(";", "\\;")
    )


def _iso_to_ics_utc(iso_str: str) -> str:
    if not iso_str:
        return ""
    try:
        parsed = dt.datetime.fromisoformat(iso_str)
    except ValueError:
        return ""
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone(dt.timedelta(hours=8)))
    utc = parsed.astimezone(dt.timezone.utc)
    return utc.strftime("%Y%m%dT%H%M%SZ")


def build_trip_ics(trip: dict[str, Any]) -> str:
    """Build a standard RFC 5545 .ics calendar file for zero-permission mobile calendar import.

    Includes all trip reminders (ticket release, reservations, station departure,
    pre-trip weather check) with native VALARM pop-up alerts, plus full-day itinerary
    summary events so iOS / Android / Feishu / Google Calendar work out of the box.
    """
    now_stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    cal_name = trip.get("title") or f"{trip.get('destination', 'WayGo')} 行程提醒"
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//WayGo//Mobile Travel Journal//ZH",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        f"X-WR-CALNAME:{_ics_escape(cal_name)}",
    ]

    for idx, r in enumerate(trip.get("reminders") or []):
        dt_start = _iso_to_ics_utc(str(r.get("start_time") or ""))
        dt_end = _iso_to_ics_utc(str(r.get("end_time") or "")) or dt_start
        if not dt_start:
            continue
        alert_min = max(1, int(r.get("alert_before_min") or 15))
        uid = f"waygo-{trip.get('trip_id', 'trip')}-{r.get('key') or idx}@waygo"
        title = str(r.get("title") or "WayGo 行程提醒")
        desc = str(r.get("description") or "")
        lines.extend(
            [
                "BEGIN:VEVENT",
                f"UID:{uid}",
                f"DTSTAMP:{now_stamp}",
                f"DTSTART:{dt_start}",
                f"DTEND:{dt_end}",
                f"SUMMARY:{_ics_escape(title)}",
                f"DESCRIPTION:{_ics_escape(desc)}",
                "BEGIN:VALARM",
                "ACTION:DISPLAY",
                f"TRIGGER:-PT{alert_min}M",
                f"DESCRIPTION:{_ics_escape(title)}",
                "END:VALARM",
                "END:VEVENT",
            ]
        )

    lines.append("END:VCALENDAR")
    return "\r\n".join(lines) + "\r\n"


def _estimate_poster_height(day: dict[str, Any]) -> int:
    """Accurate fallback height estimate (CSS px at 430px width) when DOM measurement is skipped."""
    h = 540  # hero + day banner + map card + footer
    stops = day.get("stops") or []
    for s in stops:
        h += 145
        if s.get("photo_src") or s.get("photo_url"):
            h += 155
        if s.get("note"):
            note_lines = max(1, (len(str(s["note"])) + 19) // 20)
            h += 24 + note_lines * 19
        h += 26  # connector
    if day.get("plan_b"):
        h += 120
    return max(920, min(6400, h))


def _measure_poster_height(browser: str, html_path: Path, fallback_height: int) -> int:
    """Ask headless Chrome to render the poster DOM and return exact `.app-shell` height."""
    url = html_path.resolve().as_uri()
    cmd = [
        browser,
        "--headless=new",
        "--disable-gpu",
        "--window-size=430,2400",
        "--virtual-time-budget=2500",
        "--dump-dom",
        url,
    ]
    try:
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=18, text=True)
        if res.returncode == 0 and res.stdout:
            m = _POSTER_HEIGHT_RE.search(res.stdout)
            if m:
                measured = int(m.group(1))
                return max(860, min(6800, measured))
    except (OSError, subprocess.TimeoutExpired, ValueError):
        pass
    return fallback_height


def capture_vertical_poster_png(
    html_path: Path,
    png_path: Path,
    *,
    width: int = 430,
    estimated_height: int = 1600,
) -> tuple[bool, str]:
    """Capture a crisp 2x Retina vertical mobile journal poster PNG via headless Chrome/Edge."""
    browser = _find_headless_browser()
    if not browser:
        return False, "未检测到本机 Chrome/Edge/Chromium，已降级为纯 Python 路线图。"

    height = _measure_poster_height(browser, html_path, fallback_height=estimated_height)
    png_path.parent.mkdir(parents=True, exist_ok=True)
    url = html_path.resolve().as_uri()
    cmd = [
        browser,
        "--headless=new",
        "--disable-gpu",
        "--hide-scrollbars",
        f"--window-size={width},{height}",
        "--force-device-scale-factor=2",
        "--virtual-time-budget=8000",
        f"--screenshot={png_path.resolve()}",
        url,
    ]
    try:
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
        if res.returncode == 0 and png_path.exists() and png_path.stat().st_size > 2000:
            return True, f"chrome_headless_poster ({Path(browser).name}, {width}x{height}@2x)"
        cmd[1] = "--headless"
        res2 = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
        if res2.returncode == 0 and png_path.exists() and png_path.stat().st_size > 2000:
            return True, f"chrome_headless_legacy_poster ({Path(browser).name}, {width}x{height}@2x)"
        return False, f"海报截图失败 (code={res2.returncode})"
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"海报截图异常：{exc}"


def _build_journal_payload(
    trip: dict[str, Any],
    *,
    allow_network_geocode: bool = True,
    allow_network_photos: bool = True,
    planning_style: str | None = None,
) -> tuple[dict[str, Any], list[str], dict[str, Any]]:
    """Build complete data payload for both interactive mobile H5 and per-day vertical posters."""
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

    # Group stops by day & preserve plan_b + theme from original itinerary
    itinerary = trip.get("itinerary") or []
    day_groups: dict[int, list[dict[str, Any]]] = {}
    for s in enriched:
        d_idx = int(s.get("day_index") or 1)
        day_groups.setdefault(d_idx, []).append(s)

    days_payload: list[dict[str, Any]] = []
    hotel_anchor = ""
    for d_idx in sorted(day_groups.keys()):
        raw_day_stops = day_groups[d_idx]
        itin_day = itinerary[d_idx - 1] if 0 <= d_idx - 1 < len(itinerary) else {}
        day_stops: list[dict[str, Any]] = []
        day_cover = ""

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

        # Prefer a scenic landmark (`spot`) for the hero cover over a food close-up
        day_cover = next(
            (s["photo_src"] for s in day_stops if s.get("photo_src") and s.get("type") == "spot"),
            next((s["photo_src"] for s in day_stops if s.get("photo_src") and s.get("type") == "food"), ""),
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
        "hotel_anchor": hotel_anchor,
        "day_count": len(days_payload),
        "cover_photo_src": photo_summary.get("cover_photo_src", ""),
        "days": days_payload,
        "packing_checklist": trip.get("packing_checklist") or {},
        "reminders": trip.get("reminders") or [],
        "price_quotes": comp["items"],
        "price_summary": {
            "lowest_id": (comp.get("lowest_true_cash") or {}).get("id", ""),
            "fastest_id": (comp.get("fastest_door_to_door") or {}).get("id", ""),
        },
        "poster_mode": False,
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
    """Generate the warm interactive mobile H5 + per-day vertical mobile journal posters."""
    payload, warnings, photo_summary = _build_journal_payload(
        trip,
        allow_network_geocode=allow_network_geocode,
        allow_network_photos=allow_network_photos,
        planning_style=planning_style,
    )

    out_dir = output_dir or trip_path(trip["trip_id"]).parent
    out_dir.mkdir(parents=True, exist_ok=True)
    template = JOURNAL_TEMPLATE_PATH.read_text(encoding="utf-8")

    # 1. Interactive full multi-day mobile journal H5 + companion RFC 5545 .ics calendar file
    h5_path = out_dir / f"{trip['trip_id']}-journal.html"
    ics_path = out_dir / f"{trip['trip_id']}-reminders.ics"
    has_ics = bool(trip.get("reminders"))
    if has_ics:
        ics_path.write_text(build_trip_ics(trip), encoding="utf-8")
        # For local file viewing, omit ics_href so JS uses Blob download; static publish sets ./reminders.ics
        payload["ics_href"] = ""
    h5_json = json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")
    h5_path.write_text(template.replace("__WAYGO_JOURNAL_DATA__", h5_json), encoding="utf-8")

    # 2. Per-day vertical mobile editorial posters (Route A — ready to push straight to Feishu!)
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

    # Collect compact stop photo map so Feishu Cloud Doc can also embed real attraction/food photos
    stop_photos: list[dict[str, Any]] = []
    for day in payload["days"]:
        for s in day["stops"]:
            if s.get("photo_local_path") or s.get("photo_url"):
                stop_photos.append(
                    {
                        "day_index": day["day_index"],
                        "seq": s["seq"],
                        "name": s["name"],
                        "type": s.get("type", "spot"),
                        "photo_url": s.get("photo_url", ""),
                        "photo_local_path": s.get("photo_local_path", ""),
                        "xhs_url": s.get("xhs_url", ""),
                    }
                )

    existing_journal = trip.get("journal") or {}
    trip["journal"] = {
        "html_path": str(h5_path),
        "ics_path": str(ics_path) if has_ics else "",
        "posters": [
            {
                "day_index": p["day_index"],
                "day_label": p["day_label"],
                "html_path": p["html_path"],
                "png_path": p["png_path"],
            }
            for p in posters
        ],
        "stop_photos": stop_photos,
        "photos_attached": photo_summary.get("photos_attached", 0),
        "share_token": existing_journal.get("share_token") or secrets.token_urlsafe(8).replace("-", "").replace("_", "")[:10].lower(),
        "published_url": existing_journal.get("published_url", ""),
        "published_provider": existing_journal.get("published_provider", ""),
        "updated_at": now_iso(),
    }

    return {
        "ok": True,
        "trip_id": trip["trip_id"],
        "html_path": str(h5_path),
        "ics_path": str(ics_path) if has_ics else "",
        "day_count": len(posters),
        "photos_attached": photo_summary.get("photos_attached", 0),
        "posters": posters,
        "poster_png_paths": [p["png_path"] for p in posters if p.get("png_path")],
        "published_url": trip["journal"]["published_url"],
        "warnings": warnings,
    }


# ---------------------------------------------------------------------------
# Route B: Tencent Cloud EdgeOne Pages (Mainland China CDN) & Custom Publisher
# ---------------------------------------------------------------------------

def detect_edgeone_cli() -> dict[str, Any]:
    """Detect whether Tencent Cloud EdgeOne CLI (`edgeone`) or `npx` is installed."""
    eo = shutil.which("edgeone")
    npx = shutil.which("npx")
    return {
        "installed": bool(eo),
        "edgeone_bin": eo or "",
        "npx_available": bool(npx),
        "npx_bin": npx or "",
    }


def _extract_https_urls(text: str) -> list[str]:
    urls: list[str] = []
    for m in _URL_RE.finditer(text or ""):
        u = m.group(0).rstrip(".,;:!?\"')")
        if u not in urls:
            urls.append(u)
    return urls


def _pick_deployed_base_url(output_text: str) -> str:
    """Pick the live deployed EdgeOne site URL from CLI output."""
    urls = _extract_https_urls(output_text)
    # Prefer direct edgeone / pages / custom live URLs over console/docs links
    preferred_domains = ("edgeone.dev", "edgeone.app", "edgeone.run", "edgeone.cool", "edgeone.site", "pages.dev")
    for u in urls:
        lower = u.lower()
        if any(dom in lower for dom in preferred_domains):
            return u.rstrip("/")
    for u in urls:
        lower = u.lower()
        if not any(skip in lower for skip in ("console.cloud.tencent.com", "github.com", "npmjs.com", "edgeone.ai/document")):
            return u.rstrip("/")
    return urls[0].rstrip("/") if urls else ""


def setup_publish_provider(
    provider: str = "edgeone",
    *,
    edgeone_project: str = "",
    edgeone_env: str = "production",
    edgeone_area: str = "overseas",
    edgeone_token: str = "",
    custom_command: str = "",
    base_url: str = "",
    run_login: bool = False,
) -> dict[str, Any]:
    """Configure static H5 publishing (Tencent Cloud EdgeOne Pages or custom upload command)."""
    prov = provider.strip().lower()
    if prov not in ("edgeone", "custom"):
        raise ValueError(f"不支持的托管发布方式：{provider}（可选：edgeone / custom）")

    cfg = load_config()
    pub = cfg.setdefault("publish", {})
    pub["provider"] = prov

    if prov == "edgeone":
        cli_info = detect_edgeone_cli()
        proj = edgeone_project.strip() or pub.get("edgeone_project") or "waygo-trips-pub"
        pub["edgeone_project"] = proj
        pub["edgeone_env"] = edgeone_env.strip() or "production"
        pub["edgeone_area"] = edgeone_area.strip() or "overseas"
        if edgeone_token:
            pub["edgeone_token"] = edgeone_token.strip()
        if base_url:
            pub["base_url"] = base_url.strip().rstrip("/")
        path = save_config(cfg)

        login_result = None
        if run_login and cli_info["installed"]:
            proc = subprocess.run(
                [cli_info["edgeone_bin"], "login", "--site", "china", "--interaction", "auto", "--browser"],
                timeout=180,
            )
            login_result = {"returncode": proc.returncode, "ok": proc.returncode == 0}

        return {
            "ok": True,
            "provider": "edgeone",
            "edgeone_project": proj,
            "edgeone_env": pub["edgeone_env"],
            "cli": cli_info,
            "login_result": login_result,
            "config_path": str(path),
            "next_steps": (
                [
                    "Agent 可直接后台执行 `npm install -g edgeone` 安装腾讯云 EdgeOne CLI；",
                    "随后执行 `edgeone login --site china --interaction auto --browser` 自动弹出浏览器让用户微信扫码登录（中国站）；",
                    "最后运行 `waygo.py journal --trip <trip_id> --publish` 一键发布国内秒开手机手账网页！",
                ]
                if not cli_info["installed"]
                else [
                    "若尚未登录腾讯云，Agent 可直接执行 `edgeone login --site china --interaction auto --browser` 自动弹出浏览器供用户微信扫码登录；",
                    "之后运行 `waygo.py journal --trip <trip_id> --publish` 即可一键生成并发布国内秒开手机手账网页。",
                ]
            ),
        }

    # Custom upload command (e.g. scp / coscmd / ossutil)
    if not custom_command.strip() or not base_url.strip():
        raise ValueError("配置 custom 发布方式时必须同时提供 --custom-command 和 --base-url。")
    pub["custom_command"] = custom_command.strip()
    pub["base_url"] = base_url.strip().rstrip("/")
    path = save_config(cfg)
    return {
        "ok": True,
        "provider": "custom",
        "custom_command": pub["custom_command"],
        "base_url": pub["base_url"],
        "config_path": str(path),
    }


def _stage_publish_directory(trip: dict[str, Any], html_path: Path) -> tuple[Path, str]:
    """Copy the trip's mobile journal HTML into ~/.config/waygo/publish_site/t/<token>/index.html."""
    journal = trip.setdefault("journal", {})
    token = str(journal.get("share_token") or "").strip()
    if not token:
        token = secrets.token_urlsafe(8).replace("-", "").replace("_", "")[:10].lower()
        journal["share_token"] = token

    site_dir = get_waygo_home() / "publish_site"
    trip_dir = site_dir / "t" / token
    photos_dir = trip_dir / "photos"
    trip_dir.mkdir(parents=True, exist_ok=True)
    photos_dir.mkdir(parents=True, exist_ok=True)

    html_text = html_path.read_text(encoding="utf-8")

    # Externalize inlined base64 photos into ./photos/<hash>.<ext> so hosted index.html is ~35 KB
    # and loads instantaneously on mobile 4G/5G while images stream in parallel!
    import base64
    import hashlib

    _DATA_URI_RE = re.compile(r"data:image/(jpeg|png|webp);base64,([A-Za-z0-9+/=]+)")
    _ext_map = {"jpeg": ".jpg", "png": ".png", "webp": ".webp"}

    def _externalize_photo(m: re.Match[str]) -> str:
        fmt, b64 = m.group(1), m.group(2)
        if len(b64) < 256:
            return m.group(0)
        digest = hashlib.sha256(b64[:2048].encode("ascii")).hexdigest()[:14]
        fname = f"{digest}{_ext_map.get(fmt, '.jpg')}"
        out_img = photos_dir / fname
        if not out_img.exists():
            try:
                out_img.write_bytes(base64.b64decode(b64))
            except Exception:
                return m.group(0)
        return f"./photos/{fname}"

    html_text = _DATA_URI_RE.sub(_externalize_photo, html_text)

    if trip.get("reminders"):
        ics_content = build_trip_ics(trip)
        (trip_dir / "reminders.ics").write_text(ics_content, encoding="utf-8")
        (site_dir / "reminders.ics").write_text(ics_content, encoding="utf-8")
        # Hosted HTTPS .ics file lets iOS Safari / Feishu mobile WebView open native "Add to Calendar" directly
        html_text = html_text.replace('"ics_href": ""', '"ics_href": "./reminders.ics"', 1)
    (trip_dir / "index.html").write_text(html_text, encoding="utf-8")

    # Mirror the latest trip directly at site root (`index.html` + `photos/`) so signed
    # EdgeOne `*.edgeone.run?eo_token=...` URLs render directly on HTTP 200 with ZERO
    # redirect (avoiding iOS / Feishu WebView cookie drop 401s on `<meta refresh>`).
    root_photos = site_dir / "photos"
    root_photos.mkdir(parents=True, exist_ok=True)
    for img_file in photos_dir.iterdir():
        if img_file.is_file():
            shutil.copyfile(img_file, root_photos / img_file.name)
    (site_dir / "index.html").write_text(html_text, encoding="utf-8")
    return site_dir, token


def _build_live_trip_url(deployed_root: str, token: str) -> tuple[str, bool]:
    """Compose the live trip URL, preserving EdgeOne signed query URLs (`?eo_token=...`).

    Returns `(live_url, is_signed_temp_url)`.
    - For signed `*.edgeone.run?eo_token=...` URLs, the token only validates on the exact
      root URL (which sets the session cookie and immediately redirects to `./t/<token>/`).
    - For clean custom/permanent domains without `eo_token`, appends `/t/<token>/` safely.
    """
    parsed = urllib.parse.urlsplit(deployed_root.strip())
    if "eo_token=" in parsed.query:
        return deployed_root.strip(), True
    base_path = parsed.path.rstrip("/")
    new_path = f"{base_path}/t/{token}/"
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, new_path, parsed.query, parsed.fragment)), False


def publish_trip_journal(
    trip: dict[str, Any],
    html_path: str | Path,
    publish_cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Publish the generated mobile travel journal H5 to Tencent Cloud EdgeOne Pages or custom host."""
    src = Path(html_path)
    if not src.is_file():
        raise FileNotFoundError(f"手账网页文件不存在：{src}")

    cfg = publish_cfg if publish_cfg is not None else (load_config().get("publish") or {})
    provider = str(cfg.get("provider") or "").strip().lower()
    if not provider:
        return {
            "ok": False,
            "needs_setup": True,
            "message": (
                "尚未配置手机手账网页托管（当前仍可直接发送高清竖屏手账海报图到飞书，零配置即用）。"
                "如需国内手机秒开的独立互动网页，请运行 `waygo.py publish setup --provider edgeone` 配置腾讯云 EdgeOne Pages。"
            ),
        }

    site_dir, token = _stage_publish_directory(trip, src)

    if provider == "edgeone":
        cli_info = detect_edgeone_cli()
        if cli_info["installed"]:
            base_cmd = [cli_info["edgeone_bin"]]
        elif cli_info["npx_available"]:
            base_cmd = [cli_info["npx_bin"], "--yes", "edgeone"]
        else:
            return {
                "ok": False,
                "needs_setup": True,
                "message": "未检测到 `edgeone` 或 `npx`，请先安装 Node.js 并运行 `npm install -g edgeone && edgeone login`。",
            }

        project = str(cfg.get("edgeone_project") or "waygo-trips-pub").strip()
        env_name = str(cfg.get("edgeone_env") or "production").strip()
        area_name = str(cfg.get("edgeone_area") or "overseas").strip()
        eo_token = str(cfg.get("edgeone_token") or os.environ.get("EDGEONE_API_TOKEN") or "").strip()

        # Prefer modern `edgeone makers deploy -a overseas --json` for permanent token-free *.edgeone.dev URL
        attempts = [
            base_cmd + ["makers", "deploy", str(site_dir), "-n", project, "-e", env_name, "-a", area_name, "--json"],
            base_cmd + ["pages", "deploy", str(site_dir), "-n", project, "-e", env_name, "-a", area_name],
        ]
        if eo_token:
            attempts = [c + ["-t", eo_token] for c in attempts]

        last_out = ""
        last_rc = 1
        for cmd in attempts:
            try:
                proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=120)
                combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
                last_out = combined.strip()
                last_rc = proc.returncode
                if proc.returncode == 0:
                    deployed_root = str(cfg.get("base_url") or "").strip().rstrip("/")
                    if not deployed_root:
                        # Try parsing JSON line from `--json` output first
                        for raw_line in reversed((proc.stdout or "").splitlines()):
                            line = raw_line.strip()
                            if line.startswith("{") and line.endswith("}"):
                                try:
                                    jdata = json.loads(line)
                                    for key in ("url", "deployUrl", "previewUrl", "productionUrl", "domain", "siteUrl"):
                                        val = str(jdata.get(key) or (jdata.get("data") or {}).get(key) or "").strip()
                                        if val.startswith("http"):
                                            deployed_root = val.rstrip("/")
                                            break
                                        if val and "." in val and " " not in val:
                                            deployed_root = f"https://{val}".rstrip("/")
                                            break
                                except json.JSONDecodeError:
                                    pass
                            if deployed_root:
                                break
                    if not deployed_root:
                        deployed_root = _pick_deployed_base_url(combined)
                    if deployed_root:
                        live_url, is_signed_temp = _build_live_trip_url(deployed_root, token)
                        trip.setdefault("journal", {})["published_url"] = live_url
                        trip["journal"]["published_provider"] = "edgeone"
                        trip["journal"]["published_at"] = now_iso()
                        res_obj: dict[str, Any] = {
                            "ok": True,
                            "provider": "edgeone",
                            "project": project,
                            "share_token": token,
                            "url": live_url,
                            "site_root_url": deployed_root,
                            "is_temp_signed_url": is_signed_temp,
                        }
                        if is_signed_temp:
                            res_obj["notice"] = (
                                "当前使用的是 EdgeOne 默认临时体验链接（含 eo_token，有效期约 3 小时）；"
                                "如需出行全程永久有效，在腾讯云 EdgeOne 控制台为 waygo-trips 项目绑定自定义域名即可，或出发前再执行一次 --publish 刷新链接。"
                            )
                        return res_obj
                    return {
                        "ok": False,
                        "provider": "edgeone",
                        "message": "EdgeOne 部署命令已成功，但未能自动解析返回的访问域名；请补充 `--base-url` 或查看控制台域名。",
                        "output_excerpt": last_out[-500:],
                    }
                # If failure is clearly auth-related, stop retrying alternate subcommand
                if any(k in combined.lower() for k in ("login", "unauthorized", "token", "auth")):
                    break
            except (OSError, subprocess.TimeoutExpired) as exc:
                last_out = str(exc)

        return {
            "ok": False,
            "provider": "edgeone",
            "needs_login": any(k in last_out.lower() for k in ("login", "unauthorized", "auth", "token")),
            "returncode": last_rc,
            "message": (
                "EdgeOne Pages 部署未完成（如首次使用，请先在终端运行 `edgeone login` 用微信/腾讯云扫码登录并选择 China 中国站）。"
            ),
            "output_excerpt": last_out[-600:],
        }

    if provider == "custom":
        tmpl = str(cfg.get("custom_command") or "").strip()
        base_url = str(cfg.get("base_url") or "").strip().rstrip("/")
        if not tmpl or not base_url:
            raise ValueError("custom 发布缺少 custom_command 或 base_url 配置。")
        formatted = tmpl.format(
            dir=shlex.quote(str(site_dir)),
            html=shlex.quote(str(site_dir / "t" / token / "index.html")),
            slug=shlex.quote(token),
            trip_id=shlex.quote(trip["trip_id"]),
        )
        proc = subprocess.run(formatted, shell=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=120)
        if proc.returncode != 0:
            return {
                "ok": False,
                "provider": "custom",
                "returncode": proc.returncode,
                "message": "自定义发布命令执行失败。",
                "output_excerpt": ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()[-500:],
            }
        live_url = f"{base_url}/t/{token}/"
        trip.setdefault("journal", {})["published_url"] = live_url
        trip["journal"]["published_provider"] = "custom"
        trip["journal"]["published_at"] = now_iso()
        return {
            "ok": True,
            "provider": "custom",
            "share_token": token,
            "url": live_url,
        }

    raise ValueError(f"不支持的托管发布方式：{provider}")
