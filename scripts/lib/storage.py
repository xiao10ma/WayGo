"""Local storage for WayGo user profile, config, trips, and price snapshots.

All personal data and credentials are stored outside the skill directory under
WAYGO_HOME (default: ~/.config/waygo/) so the skill itself stays shareable.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
from pathlib import Path
from typing import Any

VALID_PLANNING_STYLES = ("j", "flexible", "p")
DEFAULT_PLANNING_STYLE = "flexible"
HARD_TIME_STOP_TYPES = frozenset({"station", "airport", "train", "flight"})
_CLOCK_TIME_RE = re.compile(
    r"^\s*(\d{1,2})\s*[:：]\s*(\d{2})(?:\s*[-–~～至到]\s*\d{1,2}\s*[:：]\s*\d{2})?\s*$"
)

DEFAULT_PROFILE: dict[str, Any] = {
    "home_city": "",
    "default_pace": "balanced",  # relaxed | balanced | commando
    "planning_style": DEFAULT_PLANNING_STYLE,  # j | flexible | p
    "default_companion": "solo",  # solo | couple | parents | kids | friends | commando
    "dietary_restrictions": [],
    "airline_memberships": [],
    "hotel_memberships": [],
    "visited_cities": [],
    "liked_tags": [],
    "avoided_tags": [],
    "trip_reviews": [],
    "updated_at": "",
}

DEFAULT_CONFIG: dict[str, Any] = {
    "amap_api_key": "",
    "feishu": {
        "app_id": "",
        "app_secret": "",
        "calendar_id": "primary",
        "chat_id": "",
        "receive_id_type": "chat_id",
        "folder_token": "",
        "base_url": "https://open.feishu.cn",
    },
    "publish": {
        "provider": "",  # edgeone | custom
        "edgeone_project": "waygo-trips-pub",
        "edgeone_env": "production",
        "edgeone_area": "overseas",  # overseas gives permanent token-free *.edgeone.dev URL with zero custom domain!
        "edgeone_token": "",
        "custom_command": "",
        "base_url": "",
    },
}


def get_waygo_home() -> Path:
    """Return the local state directory for WayGo."""
    override = os.environ.get("WAYGO_HOME")
    base = Path(override).expanduser() if override else Path.home() / ".config" / "waygo"
    base.mkdir(parents=True, exist_ok=True)
    (base / "trips").mkdir(parents=True, exist_ok=True)
    return base


def _read_json(path: Path, default: dict[str, Any]) -> dict[str, Any]:
    if not path.exists():
        return json.loads(json.dumps(default))
    with path.open("r", encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        return json.loads(json.dumps(default))
    return data


def _write_json(path: Path, data: dict[str, Any], private: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
    tmp.replace(path)
    if private:
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass


def now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def sanitize_trip_id(raw: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", raw.strip()).strip("-").lower()
    if not slug:
        slug = f"trip-{dt.datetime.now().strftime('%Y%m%d-%H%M%S')}"
    return slug[:64]


def normalize_planning_style(style: str | None, default: str = DEFAULT_PLANNING_STYLE) -> str:
    """Normalize MBTI J/P planning style into canonical 'j' | 'flexible' | 'p'."""
    if style is None or str(style).strip() == "":
        return default
    raw = str(style).strip().lower()
    aliases = {
        "j": "j",
        "judging": "j",
        "j人": "j",
        "strict": "j",
        "schedule": "j",
        "flexible": "flexible",
        "jp": "flexible",
        "hybrid": "flexible",
        "mixed": "flexible",
        "balanced": "flexible",
        "混合": "flexible",
        "混合型": "flexible",
        "p": "p",
        "perceiving": "p",
        "p人": "p",
        "spontaneous": "p",
        "casual": "p",
    }
    if raw in aliases:
        return aliases[raw]
    raise ValueError(f"不支持的排程风格：{style}（可选：j / flexible / p）")


def resolve_planning_style(trip: dict[str, Any] | None = None, override: str | None = None) -> str:
    """Resolve effective planning style: explicit override > trip setting > profile default."""
    if override is not None and str(override).strip() != "":
        return normalize_planning_style(override)
    if trip and trip.get("planning_style"):
        return normalize_planning_style(trip["planning_style"])
    prof = load_profile()
    return normalize_planning_style(prof.get("planning_style"), default=DEFAULT_PLANNING_STYLE)


def is_hard_time_item(item: dict[str, Any]) -> bool:
    """Return True if an itinerary item carries a non-negotiable hard time anchor."""
    if "hard_time" in item and item["hard_time"] is not None:
        return bool(item["hard_time"])
    kind = str(item.get("type") or "").strip().lower()
    if kind in HARD_TIME_STOP_TYPES:
        return True
    reserve = item.get("reservation")
    if isinstance(reserve, dict) and any(v not in (None, "", False) for v in reserve.values()):
        return True
    if isinstance(reserve, (str, bool)) and reserve:
        return True
    return False


def clock_time_to_coarse_period(raw_time: str) -> str:
    """Collapse an exact clock time (e.g. '14:30' or '09:30-11:30') to a coarse period label."""
    text = str(raw_time or "").strip()
    if not text:
        return ""
    m = _CLOCK_TIME_RE.match(text)
    if not m:
        return text
    hour = int(m.group(1))
    minute = int(m.group(2))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return text
    total_min = hour * 60 + minute
    if 5 * 60 <= total_min < 11 * 60 + 30:
        return "上午"
    if 11 * 60 + 30 <= total_min < 14 * 60:
        return "中午"
    if 14 * 60 <= total_min < 17 * 60:
        return "下午"
    if 17 * 60 <= total_min < 19 * 60 + 30:
        return "傍晚"
    return "晚上"


def format_item_time(item: dict[str, Any], planning_style: str | None = None) -> str:
    """Format an itinerary item's display time based on J / flexible / P planning style."""
    style = normalize_planning_style(planning_style)
    raw_time = str(item.get("time") or "").strip()
    if not raw_time:
        return ""
    if style == "j":
        return raw_time
    if is_hard_time_item(item):
        return raw_time
    if style == "p":
        return ""
    return clock_time_to_coarse_period(raw_time)


# ---------------------------------------------------------------------------
# User Profile
# ---------------------------------------------------------------------------

def load_profile() -> dict[str, Any]:
    path = get_waygo_home() / "profile.json"
    data = _read_json(path, DEFAULT_PROFILE)
    merged = json.loads(json.dumps(DEFAULT_PROFILE))
    merged.update(data)
    merged["planning_style"] = normalize_planning_style(merged.get("planning_style"), default=DEFAULT_PLANNING_STYLE)
    return merged


def save_profile(profile: dict[str, Any]) -> Path:
    profile["updated_at"] = now_iso()
    path = get_waygo_home() / "profile.json"
    _write_json(path, profile)
    return path


def update_profile(patch: dict[str, Any], append_lists: bool = True) -> dict[str, Any]:
    profile = load_profile()
    list_fields = {
        "dietary_restrictions",
        "airline_memberships",
        "hotel_memberships",
        "visited_cities",
        "liked_tags",
        "avoided_tags",
    }
    for key, val in patch.items():
        if val is None:
            continue
        if key == "planning_style":
            profile[key] = normalize_planning_style(val)
        elif key in list_fields and isinstance(val, list) and append_lists:
            existing = list(profile.get(key, []))
            for item in val:
                if item and item not in existing:
                    existing.append(item)
            profile[key] = existing
        else:
            profile[key] = val
    save_profile(profile)
    return profile


def add_trip_review(
    trip_id: str,
    destination: str,
    actual_spend_cny: float | None,
    rating: int,
    highlights: list[str] | None = None,
    pitfalls: list[str] | None = None,
    notes: str = "",
) -> dict[str, Any]:
    """Record a post-trip review and fold learnings into the user's profile."""
    profile = load_profile()
    review = {
        "trip_id": trip_id,
        "destination": destination,
        "actual_spend_cny": actual_spend_cny,
        "rating": max(1, min(5, int(rating))),
        "highlights": highlights or [],
        "pitfalls": pitfalls or [],
        "notes": notes,
        "recorded_at": now_iso(),
    }
    reviews = list(profile.get("trip_reviews", []))
    reviews = [r for r in reviews if r.get("trip_id") != trip_id]
    reviews.append(review)
    profile["trip_reviews"] = reviews

    if destination and destination not in profile["visited_cities"]:
        profile["visited_cities"].append(destination)
    for tag in highlights or []:
        if tag not in profile["liked_tags"]:
            profile["liked_tags"].append(tag)
    for tag in pitfalls or []:
        if tag not in profile["avoided_tags"]:
            profile["avoided_tags"].append(tag)

    save_profile(profile)
    return profile


# ---------------------------------------------------------------------------
# External Integration Config (Feishu / Amap)
# ---------------------------------------------------------------------------

def load_config() -> dict[str, Any]:
    """Load config from ~/.config/waygo/config.json with env var overrides."""
    path = get_waygo_home() / "config.json"
    stored = _read_json(path, DEFAULT_CONFIG)
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    cfg["amap_api_key"] = stored.get("amap_api_key", "")
    if isinstance(stored.get("feishu"), dict):
        cfg["feishu"].update(stored["feishu"])
    if isinstance(stored.get("publish"), dict):
        cfg["publish"].update(stored["publish"])

    # Environment variable overrides take highest precedence.
    env_map = {
        "AMAP_API_KEY": ("amap_api_key",),
        "FEISHU_APP_ID": ("feishu", "app_id"),
        "FEISHU_APP_SECRET": ("feishu", "app_secret"),
        "FEISHU_CALENDAR_ID": ("feishu", "calendar_id"),
        "FEISHU_CHAT_ID": ("feishu", "chat_id"),
        "FEISHU_RECEIVE_ID_TYPE": ("feishu", "receive_id_type"),
        "FEISHU_FOLDER_TOKEN": ("feishu", "folder_token"),
        "FEISHU_BASE_URL": ("feishu", "base_url"),
        "WAYGO_PUBLISH_PROVIDER": ("publish", "provider"),
        "WAYGO_EDGEONE_PROJECT": ("publish", "edgeone_project"),
        "WAYGO_EDGEONE_ENV": ("publish", "edgeone_env"),
        "EDGEONE_API_TOKEN": ("publish", "edgeone_token"),
        "WAYGO_PUBLISH_BASE_URL": ("publish", "base_url"),
    }
    for env_key, keys in env_map.items():
        val = os.environ.get(env_key)
        if val:
            if len(keys) == 1:
                cfg[keys[0]] = val
            else:
                cfg[keys[0]][keys[1]] = val
    return cfg


def save_config(cfg: dict[str, Any]) -> Path:
    path = get_waygo_home() / "config.json"
    _write_json(path, cfg, private=True)
    return path


def mask_secret(secret: str) -> str:
    if not secret:
        return ""
    if len(secret) <= 6:
        return "***"
    return f"{secret[:3]}...{secret[-3:]}"


def capability_status() -> dict[str, Any]:
    """Inspect which progressive capability tiers are currently enabled."""
    cfg = load_config()
    feishu = cfg.get("feishu", {})
    pub = cfg.get("publish", {})
    feishu_ready = bool(feishu.get("app_id") and feishu.get("app_secret"))
    publish_provider = str(pub.get("provider") or "").strip()
    return {
        "waygo_home": str(get_waygo_home()),
        "core_tier": True,
        "weather_tier": "open-meteo (zero-key)",
        "amap_tier": bool(cfg.get("amap_api_key")),
        "feishu_tier": feishu_ready,
        "feishu_app_id": mask_secret(feishu.get("app_id", "")),
        "feishu_chat_configured": bool(feishu.get("chat_id")),
        "feishu_calendar_id": feishu.get("calendar_id", "primary"),
        "publish_tier": bool(publish_provider),
        "publish_provider": publish_provider,
        "publish_project": pub.get("edgeone_project", "") if publish_provider == "edgeone" else "",
        "publish_base_url": pub.get("base_url", ""),
    }


# ---------------------------------------------------------------------------
# Trip Persistence
# ---------------------------------------------------------------------------

def trip_path(trip_id: str) -> Path:
    return get_waygo_home() / "trips" / f"{sanitize_trip_id(trip_id)}.json"


def create_trip(
    title: str,
    origin: str,
    destination: str,
    start_date: str,
    end_date: str,
    scope: str = "domestic",
    companion: str = "solo",
    travelers: list[str] | None = None,
    budget_cny: float | None = None,
    trip_id: str | None = None,
    currency: str = "CNY",
    planning_style: str | None = None,
) -> dict[str, Any]:
    tid = sanitize_trip_id(trip_id or f"{start_date}-{destination}")
    resolved_style = resolve_planning_style(override=planning_style)
    trip = {
        "trip_id": tid,
        "title": title or f"{origin}→{destination}出行计划",
        "origin": origin,
        "destination": destination,
        "start_date": start_date,
        "end_date": end_date,
        "scope": scope,  # domestic | international
        "currency": currency,
        "companion": companion,
        "planning_style": resolved_style,  # j | flexible | p
        "travelers": travelers or ["我"],
        "budget_cny": budget_cny,
        "status": "planning",  # planning | booked | ongoing | completed
        "price_quotes": [],
        "price_snapshots": [],
        "itinerary": [],
        "reminders": [],
        "packing_checklist": [],
        "feishu_sync": {
            "calendar_events": {},  # reminder_key -> event_id
            "doc_id": "",
            "doc_url": "",
            "bitable_app_token": "",
            "bitable_url": "",
            "bitable_tables": {},
            "last_synced_at": "",
        },
        "created_at": now_iso(),
        "updated_at": now_iso(),
    }
    save_trip(trip)
    return trip


def load_trip(trip_id: str) -> dict[str, Any]:
    path = trip_path(trip_id)
    if not path.exists():
        raise FileNotFoundError(f"Trip not found: {trip_id} ({path})")
    with path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def save_trip(trip: dict[str, Any]) -> Path:
    trip["updated_at"] = now_iso()
    path = trip_path(trip["trip_id"])
    _write_json(path, trip)
    return path


def update_trip(trip_id: str, patch: dict[str, Any]) -> dict[str, Any]:
    """Update mutable metadata fields on an existing trip (e.g. rescheduling dates)."""
    trip = load_trip(trip_id)
    allowed = {
        "title",
        "origin",
        "destination",
        "start_date",
        "end_date",
        "scope",
        "companion",
        "planning_style",
        "travelers",
        "budget_cny",
        "status",
    }
    for key, val in patch.items():
        if key in allowed and val is not None:
            trip[key] = normalize_planning_style(val) if key == "planning_style" else val
    save_trip(trip)
    return trip


def list_trips() -> list[dict[str, Any]]:
    trips_dir = get_waygo_home() / "trips"
    results: list[dict[str, Any]] = []
    for path in sorted(trips_dir.glob("*.json")):
        try:
            with path.open("r", encoding="utf-8") as fh:
                t = json.load(fh)
            results.append(
                {
                    "trip_id": t.get("trip_id", path.stem),
                    "title": t.get("title", ""),
                    "origin": t.get("origin", ""),
                    "destination": t.get("destination", ""),
                    "start_date": t.get("start_date", ""),
                    "end_date": t.get("end_date", ""),
                    "scope": t.get("scope", "domestic"),
                    "status": t.get("status", "planning"),
                    "budget_cny": t.get("budget_cny"),
                }
            )
        except (OSError, json.JSONDecodeError):
            continue
    return results
