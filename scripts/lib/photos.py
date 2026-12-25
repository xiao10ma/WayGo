"""Real attraction, landmark & local food photo fetcher with local cache (pure Python 3 stdlib).

Photo resolution priority (never bypasses login walls or anti-bot gates):
1. Explicit `image_url` / `photo_url` on the stop item
2. Amap POI API v5 (`show_fields=photos`, official high-res shop/POI photos when AMAP_API_KEY is set)
3. Baidu Baike OpenAPI (`BaikeLemmaCardApi`, zero-key, fast mainland China CDN `bkimg.cdn.bcebos.com`)
4. Chinese/English Wikipedia REST `pageimages` with strict title relevance check (ideal for overseas landmarks)

Also builds one-tap Xiaohongshu (小红书) real-photo / review search links for every stop.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from .storage import get_waygo_home, load_config

_NOISE_PREFIXES = (
    "抵达",
    "到达",
    "返回",
    "回到",
    "退房",
    "出发",
    "前往",
    "入住",
    "放行李",
    "打卡",
    "逛",
    "吃",
    "去",
    "坐高铁",
    "乘高铁",
    "乘",
    "顺路",
    "古城",
    "本地",
    "地道",
    "网红",
)

_SKIP_PHOTO_TYPES = frozenset({"station", "train", "airport", "flight"})

# Common famous Chinese local dishes / travel subjects that often appear inside longer stop titles
_FOOD_OR_LANDMARK_RE = re.compile(
    r"([\u4e00-\u9fff]{2,8}(?:寺|庙|宫|塔|山|湖|湾|海|滩|村|传统村落|古村|古镇|古城|古卫城|卫城|古厝|老街|西街|钟楼|城墙|博物馆|公园|海岸|栈道|码头|大桥|书店|茶馆|夜市|"
    r"姜母鸭|面线糊|牛肉羹|炖牛排|牛排|醋肉|肉粽|润饼|四果汤|石花膏|土笋冻|满煎糕|簪花围|簪花|火锅|烤鸭|小笼包|生煎|煲仔饭|肠粉|早茶|米线|螺蛳粉|烧烤|海鲜|咖啡|拉面|寿司|烤肉))"
)

_SUB_REGION_PREFIXES = ("晋江", "石狮", "泉州", "丰泽", "鲤城", "洛江", "惠安", "安溪", "永春", "德化", "南安")


def build_xiaohongshu_search_url(query: str, city: str = "") -> str:
    """Build a one-tap Xiaohongshu search URL for real user photos & latest reviews."""
    q = query.strip()
    c = city.strip()
    full = f"{c} {q}".strip() if (c and c not in q) else q
    return f"https://www.xiaohongshu.com/search_result?keyword={urllib.parse.quote(full, safe='')}"


def _photo_cache_dir() -> Path:
    d = get_waygo_home() / ".photo_cache"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _photo_meta_path() -> Path:
    return get_waygo_home() / ".photo_meta_cache.json"


def _load_photo_meta() -> dict[str, dict[str, Any]]:
    path = _photo_meta_path()
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _save_photo_meta(meta: dict[str, dict[str, Any]]) -> None:
    path = _photo_meta_path()
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _clean_candidate(text: str) -> str:
    t = re.sub(r"[（(][^）)]*[）)]", "", text or "")
    t = re.sub(r"[·•\-—–/|+&＆→]+", " ", t)
    t = re.sub(r"\s+", " ", t).strip()
    return t


def extract_photo_queries(name: str, place: str = "", city: str = "") -> list[str]:
    """Generate ordered, clean lookup keywords from a possibly conversational stop title."""
    candidates: list[str] = []

    def _push(val: str) -> None:
        v = val.strip()
        if len(v) >= 2 and v not in candidates:
            candidates.append(v)

    clean_place = _clean_candidate(place)
    clean_name = _clean_candidate(name)
    city_c = city.strip().rstrip("市")

    # 1. Exact place & stripped city/district forms
    if clean_place:
        _push(clean_place)
        for pref in (city_c, *_SUB_REGION_PREFIXES):
            if pref and clean_place.startswith(pref) and len(clean_place) > len(pref) + 1:
                _push(clean_place[len(pref) :].strip())

    # 2. Cleaned stop title
    if clean_name:
        _push(clean_name)
        for pref in (city_c, *_SUB_REGION_PREFIXES):
            if pref and clean_name.startswith(pref) and len(clean_name) > len(pref) + 1:
                _push(clean_name[len(pref) :].strip())
        if city_c and city_c not in clean_name and len(clean_name) <= 10:
            _push(f"{city_c}{clean_name}")

    # 3. Extract iconic food / landmark sub-phrases early (e.g. "姜母鸭", "面线糊", "梧林传统村落", "洛伽寺")
    raw_combined = f"{place} {name}"
    for m in _FOOD_OR_LANDMARK_RE.finditer(raw_combined):
        phrase = m.group(1).strip()
        # Strip leading verbs/brand prefixes to expose canonical dish/landmark names
        for dish_kw in (
            "姜母鸭", "面线糊", "牛肉羹", "炸醋肉", "醋肉", "肉粽", "润饼菜", "润饼",
            "石花膏", "四果汤", "土笋冻", "满煎糕", "簪花围", "蟳埔村", "梧林传统村落",
            "永宁古卫城", "永宁卫城", "黄金海岸", "红塔湾", "洛伽寺", "开元寺", "承天禅寺",
            "清净寺", "关岳庙", "天后宫", "泉州西街", "泉州钟楼",
        ):
            if dish_kw in phrase:
                _push(dish_kw)
        for pref in ("吃", "逛", "看", "去", "本地", "地道", city_c, *_SUB_REGION_PREFIXES):
            if pref and phrase.startswith(pref) and len(phrase) > len(pref) + 1:
                _push(phrase[len(pref) :])
        _push(phrase)

    # 4. Split compound titles like "石狮黄金海岸 & 红塔湾" or "中山路骑楼 → 府文庙 → 清净寺"
    for seg in re.split(r"[→&＆+/、，,\s]+", _clean_candidate(raw_combined)):
        seg = seg.strip()
        for pref in (*_NOISE_PREFIXES, *_SUB_REGION_PREFIXES):
            if seg.startswith(pref) and len(seg) > len(pref) + 1:
                seg = seg[len(pref) :].strip()
        if 2 <= len(seg) <= 14:
            _push(seg)

    return candidates[:14]


def _http_json(url: str, timeout: int = 6, retries: int = 2) -> Any:
    last_err: Exception | None = None
    for attempt in range(retries):
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) WayGo/1.0",
                "Accept": "application/json,text/plain,*/*",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8", errors="replace"))
        except (urllib.error.URLError, TimeoutError, ssl.SSLError, ValueError, OSError) as exc:
            last_err = exc
            if attempt + 1 < retries:
                time.sleep(0.25)
    if last_err:
        raise last_err
    return {}


def _fetch_amap_photo(query: str, city: str, api_key: str) -> dict[str, Any] | None:
    params = urllib.parse.urlencode(
        {
            "key": api_key,
            "keywords": query,
            "region": city,
            "page_size": 3,
            "show_fields": "photos",
        }
    )
    url = f"https://restapi.amap.com/v5/place/text?{params}"
    data = _http_json(url, timeout=6, retries=1)
    for poi in data.get("pois") or []:
        for ph in poi.get("photos") or []:
            purl = str(ph.get("url") or "").strip()
            if purl.startswith("http"):
                return {
                    "url": purl,
                    "source": "amap",
                    "matched_title": poi.get("name") or query,
                }
    return None


def _fetch_baike_photo(query: str) -> dict[str, Any] | None:
    url = (
        "https://baike.baidu.com/api/openapi/BaikeLemmaCardApi?scope=103&format=json&appid=379020"
        f"&bk_key={urllib.parse.quote(query, safe='')}&bk_length=300"
    )
    data = _http_json(url, timeout=5, retries=2)
    img = str(data.get("image") or "").strip()
    if img.startswith("http") and "default" not in img.lower():
        # Strip query params on bkimg.cdn.bcebos.com to obtain the clean direct JPEG reliably
        if "bkimg.cdn.bcebos.com" in img and "?" in img:
            img = img.split("?", 1)[0]
        return {
            "url": img,
            "source": "baike",
            "matched_title": str(data.get("title") or query),
        }
    return None


def _fetch_wikipedia_photo(query: str, lang: str = "zh") -> dict[str, Any] | None:
    params = urllib.parse.urlencode(
        {
            "action": "query",
            "generator": "search",
            "gsrsearch": query,
            "gsrlimit": 3,
            "prop": "pageimages",
            "piprop": "thumbnail",
            "pithumbsize": 720,
            "format": "json",
        }
    )
    url = f"https://{lang}.wikipedia.org/w/api.php?{params}"
    data = _http_json(url, timeout=5, retries=1)
    pages = (data.get("query") or {}).get("pages") or {}
    q_norm = re.sub(r"\s+", "", query).lower()
    for page in pages.values():
        title = str(page.get("title") or "")
        t_norm = re.sub(r"[\s()（）]+", "", title).lower()
        thumb = str((page.get("thumbnail") or {}).get("source") or "").strip()
        if not thumb:
            continue
        # Strict relevance check so unrelated animal/city pages are never attached
        if q_norm in t_norm or t_norm in q_norm:
            return {"url": thumb, "source": f"wikipedia_{lang}", "matched_title": title}
    return None


def _detect_image_mime(raw: bytes) -> str | None:
    if len(raw) < 1024:
        return None
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw.startswith(b"RIFF") and raw[8:12] == b"WEBP":
        return "image/webp"
    return None


def download_and_cache_photo(url: str, timeout: int = 8) -> dict[str, Any] | None:
    """Download a photo URL to ~/.config/waygo/.photo_cache and return local path + data URI."""
    if not url or not url.startswith("http"):
        return None
    h = hashlib.sha256(url.encode("utf-8")).hexdigest()[:20]
    cache_dir = _photo_cache_dir()
    for ext, mime in ((".jpg", "image/jpeg"), (".png", "image/png"), (".webp", "image/webp")):
        existing = cache_dir / f"{h}{ext}"
        if existing.is_file() and existing.stat().st_size > 1024:
            raw = existing.read_bytes()
            return {
                "local_path": str(existing),
                "mime": mime,
                "data_uri": f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}",
                "bytes": len(raw),
            }

    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/126.0 Safari/537.36",
            "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read(3 * 1024 * 1024)  # Cap at 3 MB per image
    except (urllib.error.URLError, TimeoutError, ssl.SSLError, OSError):
        return None

    mime = _detect_image_mime(raw)
    if not mime:
        return None
    ext = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp"}[mime]
    out_path = cache_dir / f"{h}{ext}"
    tmp = out_path.with_suffix(ext + ".tmp")
    tmp.write_bytes(raw)
    tmp.replace(out_path)
    return {
        "local_path": str(out_path),
        "mime": mime,
        "data_uri": f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}",
        "bytes": len(raw),
    }


def resolve_stop_photo(
    name: str,
    *,
    place: str = "",
    city: str = "",
    stop_type: str = "spot",
    scope: str = "domestic",
    explicit_url: str = "",
    allow_network: bool = True,
    inline_data_uri: bool = True,
    meta_cache: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """Resolve and cache a real photo for an attraction/food/hotel stop."""
    if stop_type in _SKIP_PHOTO_TYPES and not explicit_url:
        return None

    # 1. Explicit URL supplied on stop item
    if explicit_url:
        found = {"url": explicit_url, "source": "explicit", "matched_title": name}
        if allow_network and inline_data_uri:
            dl = download_and_cache_photo(explicit_url)
            if dl:
                found.update(dl)
        return found

    cache_key = f"{scope}|{city}|{place or name}".strip()
    own_cache = meta_cache is None
    cache = _load_photo_meta() if own_cache else meta_cache
    if cache_key in cache:
        cached = dict(cache[cache_key])
        if not cached.get("url"):
            return None
        if inline_data_uri and allow_network:
            dl = download_and_cache_photo(cached["url"])
            if dl:
                cached.update(dl)
        elif cached.get("local_path") and Path(cached["local_path"]).is_file() and inline_data_uri:
            raw = Path(cached["local_path"]).read_bytes()
            mime = _detect_image_mime(raw) or "image/jpeg"
            cached["data_uri"] = f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}"
        return cached

    if not allow_network:
        return None

    cfg = load_config()
    amap_key = cfg.get("amap_api_key", "")
    queries = extract_photo_queries(name, place=place, city=city)
    found: dict[str, Any] | None = None

    # 2. Amap POI v5 official photos (when AMAP_API_KEY is configured, domestic China)
    if amap_key and scope == "domestic":
        for q in queries[:2]:
            try:
                found = _fetch_amap_photo(q, city=city, api_key=amap_key)
                if found:
                    break
            except Exception:
                continue

    # 3. Baidu Baike OpenAPI (zero-key, China CDN, great for attractions & Chinese dishes)
    if not found:
        for q in queries:
            try:
                found = _fetch_baike_photo(q)
                if found:
                    break
            except Exception:
                continue

    # 4. Wikipedia pageimages with strict relevance match (ideal for international & major landmarks)
    if not found:
        for q in queries[:3]:
            try:
                found = _fetch_wikipedia_photo(q, lang="zh")
                if found:
                    break
                if scope == "international":
                    found = _fetch_wikipedia_photo(q, lang="en")
                    if found:
                        break
            except Exception:
                continue

    if found:
        if inline_data_uri:
            dl = download_and_cache_photo(found["url"])
            if dl:
                found.update(dl)
            else:
                # Never expose a broken un-downloadable image URL in offline H5 or posters
                found = None
        if found:
            cache[cache_key] = {
                "url": found["url"],
                "source": found["source"],
                "matched_title": found.get("matched_title", ""),
                "local_path": found.get("local_path", ""),
            }
        else:
            cache[cache_key] = {"url": ""}
    else:
        cache[cache_key] = {"url": ""}

    if own_cache:
        _save_photo_meta(cache)
    return found


def enrich_stops_with_photos(
    stops: list[dict[str, Any]],
    *,
    destination: str = "",
    scope: str = "domestic",
    allow_network: bool = True,
    inline_data_uri: bool = True,
) -> dict[str, Any]:
    """Attach real photo metadata (`photo_url`, `photo_src`, `photo_local_path`, `xhs_url`) to stops."""
    meta_cache = _load_photo_meta()
    fetched = 0
    cover_src = ""
    cover_local = ""

    for stop in stops:
        title = str(stop.get("name") or stop.get("title") or "")
        place = str(stop.get("place") or "")
        city = str(stop.get("city") or destination)
        stype = str(stop.get("type") or "spot")

        # Always attach one-tap Xiaohongshu real-photo/review link for non-transit stops
        if stype not in _SKIP_PHOTO_TYPES and (place or title):
            xhs_q = _clean_candidate(place or title)
            stop["xhs_url"] = build_xiaohongshu_search_url(xhs_q, city=city)

        explicit = str(stop.get("image_url") or stop.get("photo_url") or "").strip()
        photo = resolve_stop_photo(
            title,
            place=place,
            city=city,
            stop_type=stype,
            scope=scope,
            explicit_url=explicit,
            allow_network=allow_network,
            inline_data_uri=inline_data_uri,
            meta_cache=meta_cache,
        )
        if photo and photo.get("url"):
            stop["photo_url"] = photo["url"]
            stop["photo_source"] = photo.get("source", "")
            stop["photo_local_path"] = photo.get("local_path", "")
            # Prefer inlined data URI so offline H5 & Chrome headless posters never fail hotlinking
            stop["photo_src"] = photo.get("data_uri") or photo["url"]
            fetched += 1
            if not cover_src and stype in ("spot", "food"):
                cover_src = stop["photo_src"]
                cover_local = stop["photo_local_path"]

    # Destination cover photo fallback if no stop photo was picked
    if not cover_src and destination and allow_network:
        dest_photo = resolve_stop_photo(
            destination,
            place=destination,
            city=destination,
            stop_type="spot",
            scope=scope,
            allow_network=allow_network,
            inline_data_uri=inline_data_uri,
            meta_cache=meta_cache,
        )
        if dest_photo and dest_photo.get("url"):
            cover_src = dest_photo.get("data_uri") or dest_photo["url"]
            cover_local = dest_photo.get("local_path", "")

    _save_photo_meta(meta_cache)
    return {
        "photos_attached": fetched,
        "cover_photo_src": cover_src,
        "cover_photo_local_path": cover_local,
    }
