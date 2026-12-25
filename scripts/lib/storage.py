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

DEFAULT_PROFILE: dict[str, Any] = {
    "home_city": "",
    "default_pace": "balanced",  # relaxed | balanced | commando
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


# ---------------------------------------------------------------------------
# User Profile
# ---------------------------------------------------------------------------

def load_profile() -> dict[str, Any]:
    path = get_waygo_home() / "profile.json"
    data = _read_json(path, DEFAULT_PROFILE)
    merged = json.loads(json.dumps(DEFAULT_PROFILE))
    merged.update(data)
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
        if key in list_fields and isinstance(val, list) and append_lists:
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
    feishu_ready = bool(feishu.get("app_id") and feishu.get("app_secret"))
    return {
        "waygo_home": str(get_waygo_home()),
        "core_tier": True,
        "weather_tier": "open-meteo (zero-key)",
        "amap_tier": bool(cfg.get("amap_api_key")),
        "feishu_tier": feishu_ready,
        "feishu_app_id": mask_secret(feishu.get("app_id", "")),
        "feishu_chat_configured": bool(feishu.get("chat_id")),
        "feishu_calendar_id": feishu.get("calendar_id", "primary"),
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
) -> dict[str, Any]:
    tid = sanitize_trip_id(trip_id or f"{start_date}-{destination}")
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
        "travelers": travelers or ["我"],
        "budget_cny": budget_cny,
        "status": "planning",  # planning | booked | ongoing | completed
        "candidates": [],
        "price_quotes": [],
        "price_snapshots": [],
        "itinerary": [],
        "reminders": [],
        "packing_checklist": [],
        "expenses": [],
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
        "travelers",
        "budget_cny",
        "status",
    }
    for key, val in patch.items():
        if key in allowed and val is not None:
            trip[key] = val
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
