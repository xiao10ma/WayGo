"""Optional public-index snippets and independent POI lookup for the Agent. No social login or scraping."""

from __future__ import annotations

import http.client
import json
import os
import re
import urllib.request
from concurrent.futures import ThreadPoolExecutor

from . import amap
from .domestic import _NoRedirect
from .guides import travel_guides

_ERRORS = (OSError, http.client.HTTPException, ValueError, TypeError, RuntimeError, KeyError, IndexError, AttributeError)


def _indexed_notes(city: str, topic: str, key: str) -> list[dict]:
    params = {"query": f"{city} {topic} 攻略 避雷 排队", "include_domains": ["xiaohongshu.com"],
              "time_range": "month", "max_results": 8, "search_depth": "basic",
              "include_raw_content": False, "include_answer": False}
    req = urllib.request.Request("https://api.tavily.com/search", data=json.dumps(params).encode(),
                                 headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"})
    with urllib.request.build_opener(_NoRedirect).open(req, timeout=8) as resp:
        raw = resp.read(512001)
    if len(raw) > 512000 or key.encode() in raw:
        raise ValueError
    notes = []
    for hit in json.loads(raw)["results"]:
        url = hit.get("url")
        if not isinstance(url, str) or not re.fullmatch(
                r"https://(?:www\.)?xiaohongshu\.com/(?:explore|discovery/item)/[0-9a-fA-F]{24}",
                url.split("?", 1)[0].split("#", 1)[0]):
            continue
        snippet = re.sub(r"\s+", " ", str(hit.get("title") or "") + " " + str(hit.get("content") or "")).strip()
        if not snippet or (topic not in snippet and city not in snippet):
            continue
        notes.append({"url": url, "summary": snippet[:320]})
    results = travel_guides(destination=city, topic=topic, notes=notes)["notes"]
    for note in results:
        note["flags"] = [t for t in ("闭馆", "预约", "排队", "停业", "限流", "避雷") if t in note["summary"]]
    return results


def _places(city, topic, key):
    results = amap._amap_poi_v5(topic, city, "", 5, key)
    places = [p for p in results if p["city"].removesuffix("市") == city.removesuffix("市")
              and p["lat"] is not None and p["lng"] is not None]
    if not places:
        return [], []
    try:
        nearby = amap._amap_poi_v5("博物馆", city, "", 5, key, around=places[0])
        indoor = [p for p in nearby if p["id"] != places[0]["id"] and p.get("distance_m") is not None
                  and 0 <= p["distance_m"] <= 2000]
    except _ERRORS:
        indoor = []
    return places, indoor


def discover(city: str, topic: str, key: str, sources: frozenset) -> dict:
    """Only explicit destination and topic leave the process. Never follow URLs retrieved from the web."""
    search_key = os.getenv("TAVILY_API_KEY", "").strip() if "tavily" in sources else ""
    out = {"topic": topic, "places": [], "nearby_indoor": [], "indexed_notes": [],
           "amap": "not_configured", "tavily": "not_configured"}
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = {}
        if search_key:
            jobs["tavily"] = pool.submit(_indexed_notes, city, topic, search_key)
        if key:
            jobs["amap"] = pool.submit(_places, city, topic, key)
        elif "photon" in sources:
            jobs["photon"] = pool.submit(amap._fallback_poi_osm, topic, city, 5, photon_only=True)
        for source, job in jobs.items():
            try:
                if source == "amap":
                    out["places"], out["nearby_indoor"] = job.result()
                    out[source] = "results" if out["places"] else "no_match"
                elif source == "photon":
                    out["places"] = [p for p in job.result() if city.removesuffix("市") in p["address"] + p["city"]]
                    out[source] = "results" if out["places"] else "no_match"
                    out["attribution"] = "© OpenStreetMap contributors, via Photon"
                else:
                    out["indexed_notes"] = job.result()
                    out[source] = "results" if out["indexed_notes"] else "no_match"
            except _ERRORS:
                out[source] = "unavailable"
    # Only link exact map names. A mention or an opening-hours field does not prove the venue is open.
    for place in out["places"]:
        place["mentions"] = [n["url"] for n in out["indexed_notes"]
                             if not n["check_promotion"] and place["name"] and place["name"] in n["summary"]]
    out["notice"] = "小红书仅查近月公开索引摘要，发布日期可能未知。标记为推广的摘要不计入地点提及。营业时间依高德返回，需留意临时闭馆。"
    return out
