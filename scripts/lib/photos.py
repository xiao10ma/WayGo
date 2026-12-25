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
import html as html_lib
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

_SKIP_PHOTO_TYPES = frozenset({"station", "train", "airport", "flight", "hotel"})

# Common famous Chinese local dishes / travel subjects that often appear inside longer stop titles
_FOOD_OR_LANDMARK_RE = re.compile(
    r"([\u4e00-\u9fff]{2,8}(?:寺|庙|宫|塔|山|湖|湾|海|滩|村|传统村落|古村|古镇|古城|古卫城|卫城|古厝|老街|西街|钟楼|城墙|博物馆|公园|海岸|栈道|码头|大桥|书店|茶馆|夜市|"
    r"姜母鸭|面线糊|牛肉羹|炖牛排|牛排|醋肉|肉粽|润饼|四果汤|石花膏|土笋冻|满煎糕|簪花围|簪花|火锅|烤鸭|小笼包|生煎|煲仔饭|肠粉|早茶|米线|螺蛳粉|烧烤|海鲜|咖啡|拉面|寿司|烤肉))"
)

_SUB_REGION_PREFIXES = ("晋江", "石狮", "泉州", "丰泽", "鲤城", "洛江", "惠安", "安溪", "永春", "德化", "南安")


_XHS_NOTE_RE = re.compile(
    r"^https?://(?:www\.)?xiaohongshu\.com/(?:explore|discovery/item)/([0-9a-fA-F]{24})(?:[/?#].*)?$"
)
_XHS_SHORT_RE = re.compile(r"^https?://xhslink\.com/[A-Za-z0-9/_-]+(?:[/?#].*)?$")
_XHS_ANY_NOTE_RE = re.compile(
    r"https?://(?:www\.)?xiaohongshu\.com/(?:explore|discovery/item)/([0-9a-fA-F]{24})"
)


def build_xiaohongshu_search_url(query: str, city: str = "") -> str:
    """Build a Xiaohongshu search URL (for Stage 2-3 manual research, not per-stop real post links)."""
    q = query.strip()
    c = city.strip()
    full = f"{c} {q}".strip() if (c and c not in q) else q
    return f"https://www.xiaohongshu.com/search_result?keyword={urllib.parse.quote(full, safe='')}"


def is_xiaohongshu_post_url(url: str) -> bool:
    """Return True only for real Xiaohongshu post/note URLs (never `/search_result` links)."""
    u = str(url or "").strip()
    if not u or "/search_result" in u:
        return False
    return bool(_XHS_NOTE_RE.match(u) or _XHS_SHORT_RE.match(u))


def extract_xhs_note_id(url: str) -> str:
    """Extract the 24-hex Xiaohongshu note ID from a real post URL if present."""
    m = _XHS_NOTE_RE.match(str(url or "").strip())
    return m.group(1) if m else ""


def normalize_xhs_post_url(url: str) -> str:
    """Normalize a real Xiaohongshu post URL while preserving `xsec_token` and `xhslink.com` links."""
    u = str(url or "").strip()
    if not is_xiaohongshu_post_url(u):
        return ""
    if _XHS_SHORT_RE.match(u) or "xsec_token=" in u:
        return u
    nid = extract_xhs_note_id(u)
    return f"https://www.xiaohongshu.com/explore/{nid}" if nid else u


def _xhs_post_cache_path() -> Path:
    return get_waygo_home() / ".xhs_post_cache.json"


def _load_xhs_post_cache() -> dict[str, dict[str, Any]]:
    path = _xhs_post_cache_path()
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _save_xhs_post_cache(cache: dict[str, dict[str, Any]]) -> None:
    path = _xhs_post_cache_path()
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _clean_xhs_title(raw: str) -> str:
    t = html_lib.unescape(re.sub(r"<[^>]+>", "", raw or ""))
    t = re.sub(r"\s+", " ", t).strip()
    t = re.sub(r"\s*[-–—|_]\s*小红书\s*$", "", t)
    t = t.replace("\ufffd", "")
    t = "".join(ch for ch in t if not (0xD800 <= ord(ch) <= 0xDFFF) and ord(ch) >= 32)
    return t.strip()


def _fetch_xhs_posts_from_public_search(query: str, timeout: int = 8) -> tuple[list[dict[str, str]], bool]:
    """Respectfully fetch indexed real Xiaohongshu post URLs from public search (zero anti-bot bypass).

    Returns `(posts, blocked)`. If any verification/CAPTCHA page is returned, immediately signals
    `blocked=True` so the caller stops querying for the rest of the run.
    """
    url = "https://www.so.com/s?" + urllib.parse.urlencode({"q": f"site:xiaohongshu.com {query}"})
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
            "Accept-Language": "zh-CN,zh;q=0.9",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", errors="ignore")
    except (urllib.error.URLError, TimeoutError, ssl.SSLError, OSError):
        return [], False

    if "安全验证" in body or "验证码" in body or "antispider" in body.lower():
        return [], True

    blocks = re.findall(r'<li[^>]*class="[^"]*res-list[^"]*"[^>]*>(.*?)</li>', body, re.S)
    results: list[dict[str, str]] = []
    seen: set[str] = set()
    for blk in blocks:
        m_url = _XHS_ANY_NOTE_RE.search(blk)
        if not m_url:
            continue
        nid = m_url.group(1)
        if nid in seen:
            continue
        seen.add(nid)
        m_h3 = re.search(r"<h3[^>]*>(.*?)</h3>", blk, re.S)
        title = _clean_xhs_title(m_h3.group(1) if m_h3 else "")
        snippet = _clean_xhs_title(blk)
        results.append(
            {
                "note_id": nid,
                "url": f"https://www.xiaohongshu.com/explore/{nid}",
                "title": title,
                "snippet": snippet,
            }
        )
    return results, False


def resolve_stop_xhs_post(
    name: str,
    *,
    place: str = "",
    city: str = "",
    explicit_url: str = "",
    explicit_title: str = "",
    allow_network: bool = True,
    used_note_ids: set[str] | None = None,
    post_cache: dict[str, dict[str, Any]] | None = None,
    city_pool: list[dict[str, str]] | None = None,
    search_state: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Resolve a real Xiaohongshu post URL (never a search URL) for a stop.

    Priority:
    1. Explicit real post URL on the itinerary stop (`xhs_url` / `xhs_note_url` / `xiaohongshu_url`)
    2. Persistent local cache (`~/.config/waygo/.xhs_post_cache.json`)
    3. Polite, rate-limited public search pool (immediately stops on any verification challenge)
    """
    if explicit_url and is_xiaohongshu_post_url(explicit_url):
        norm = normalize_xhs_post_url(explicit_url)
        nid = extract_xhs_note_id(norm)
        if used_note_ids is not None and nid:
            used_note_ids.add(nid)
        return {
            "url": norm,
            "title": str(explicit_title or "").strip(),
            "note_id": nid,
            "is_real_post": True,
            "source": "explicit",
        }

    cache_key = f"{city}|{place or name}".strip()
    own_cache = post_cache is None
    cache = _load_xhs_post_cache() if own_cache else post_cache
    if cache_key in cache:
        cached = dict(cache[cache_key])
        if cached.get("url") and is_xiaohongshu_post_url(cached["url"]):
            nid = extract_xhs_note_id(cached["url"])
            if used_note_ids is not None and nid:
                used_note_ids.add(nid)
            cached["is_real_post"] = True
            return cached
        if not allow_network:
            return None

    if not allow_network:
        return None

    state = search_state if search_state is not None else {"queries": 0, "blocked": False, "max_queries": 2}
    candidates: list[dict[str, str]] = list(city_pool or [])

    if not candidates and not state.get("blocked") and state.get("queries", 0) < state.get("max_queries", 2):
        core_q = _clean_candidate(place or name)
        q_str = f"{city} {core_q}".strip() if (city and city not in core_q) else core_q
        if q_str:
            state["queries"] = state.get("queries", 0) + 1
            fetched, blocked = _fetch_xhs_posts_from_public_search(q_str)
            if blocked:
                state["blocked"] = True
            elif fetched:
                candidates.extend(fetched)
                if city_pool is not None:
                    existing_ids = {c["note_id"] for c in city_pool}
                    for item in fetched:
                        if item["note_id"] not in existing_ids:
                            city_pool.append(item)
                            existing_ids.add(item["note_id"])

    if not candidates:
        return None

    # Score candidate posts by city + stop keyword relevance while preferring distinct posts per stop
    city_c = city.strip().rstrip("市")
    stop_kws = extract_photo_queries(name, place=place, city=city)[:6]
    used = used_note_ids if used_note_ids is not None else set()
    scored: list[tuple[int, dict[str, str]]] = []
    for cand in candidates:
        title = cand.get("title", "")
        snippet = cand.get("snippet", "")
        combined = f"{title} {snippet}"
        if city_c and city_c not in combined:
            continue
        score = 1
        for kw in stop_kws:
            if kw in title:
                score += 12
                break
            if kw in snippet:
                score += 5
                break
        if cand.get("note_id") in used:
            score -= 8
        scored.append((score, cand))

    if not scored:
        return None
    scored.sort(key=lambda x: x[0], reverse=True)
    best_score, best = scored[0]
    if best_score <= 0 and best.get("note_id") in used:
        return None

    nid = best.get("note_id", "")
    if used_note_ids is not None and nid:
        used_note_ids.add(nid)
    resolved = {
        "url": best["url"],
        "title": best.get("title", ""),
        "note_id": nid,
        "is_real_post": True,
        "source": "public_search",
    }
    cache[cache_key] = {
        "url": resolved["url"],
        "title": resolved["title"],
        "note_id": nid,
        "source": resolved["source"],
    }
    if own_cache:
        _save_xhs_post_cache(cache)
    return resolved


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
    """Attach real photo metadata (`photo_url`, `photo_src`, `photo_local_path`) and real XHS post URLs."""
    meta_cache = _load_photo_meta()
    xhs_cache = _load_xhs_post_cache()
    xhs_cache_dirty = False
    used_note_ids: set[str] = set()
    city_pool: list[dict[str, str]] = []
    search_state: dict[str, Any] = {"queries": 0, "blocked": False, "max_queries": 2}
    fetched = 0
    xhs_posts_attached = 0
    cover_src = ""
    cover_local = ""

    # Pre-seed city-level real Xiaohongshu post pool with at most 2 polite queries when stops lack explicit post URLs
    needs_xhs_lookup = any(
        str(s.get("type") or "spot") not in _SKIP_PHOTO_TYPES
        and not is_xiaohongshu_post_url(
            str(s.get("xhs_url") or s.get("xhs_note_url") or s.get("xiaohongshu_url") or "")
        )
        and f"{str(s.get('city') or destination)}|{str(s.get('place') or s.get('name') or s.get('title') or '')}".strip()
        not in xhs_cache
        for s in stops
    )
    if allow_network and destination and needs_xhs_lookup:
        for suffix in ("攻略 实拍", "美食 打卡"):
            if search_state["blocked"] or search_state["queries"] >= search_state["max_queries"]:
                break
            search_state["queries"] += 1
            batch, blocked = _fetch_xhs_posts_from_public_search(f"{destination} {suffix}")
            if blocked:
                search_state["blocked"] = True
                break
            existing_ids = {c["note_id"] for c in city_pool}
            for item in batch:
                if item["note_id"] not in existing_ids:
                    city_pool.append(item)
                    existing_ids.add(item["note_id"])

    for stop in stops:
        title = str(stop.get("name") or stop.get("title") or "")
        place = str(stop.get("place") or "")
        city = str(stop.get("city") or destination)
        stype = str(stop.get("type") or "spot")

        # Attach real Xiaohongshu post URL (never a `/search_result` link)
        if stype not in _SKIP_PHOTO_TYPES and (place or title):
            explicit_xhs = str(
                stop.get("xhs_url") or stop.get("xhs_note_url") or stop.get("xiaohongshu_url") or ""
            ).strip()
            explicit_xhs_title = str(stop.get("xhs_title") or "").strip()
            before_cache_len = len(xhs_cache)
            post = resolve_stop_xhs_post(
                title,
                place=place,
                city=city,
                explicit_url=explicit_xhs,
                explicit_title=explicit_xhs_title,
                allow_network=allow_network,
                used_note_ids=used_note_ids,
                post_cache=xhs_cache,
                city_pool=city_pool,
                search_state=search_state,
            )
            if len(xhs_cache) != before_cache_len:
                xhs_cache_dirty = True
            if post and post.get("url"):
                stop["xhs_url"] = post["url"]
                stop["xhs_title"] = post.get("title", "")
                stop["xhs_is_post"] = True
                xhs_posts_attached += 1
            else:
                stop.pop("xhs_url", None)
                stop.pop("xhs_title", None)
                stop["xhs_is_post"] = False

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
    if xhs_cache_dirty:
        _save_xhs_post_cache(xhs_cache)
    return {
        "photos_attached": fetched,
        "xhs_posts_attached": xhs_posts_attached,
        "cover_photo_src": cover_src,
        "cover_photo_local_path": cover_local,
    }
