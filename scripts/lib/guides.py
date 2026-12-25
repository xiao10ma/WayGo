"""Build Xiaohongshu searches and organize notes the traveler explicitly shares."""

from __future__ import annotations

import datetime as dt
import re
import urllib.parse

from .storage import load_trip, save_trip

GUIDE_FIELDS = {
    "destination": {"type": "string"},
    "topic": {"type": "string"},
    "notes": {"type": "array", "maxItems": 30, "items": {
        "type": "object", "required": ["url"], "properties": {
            "url": {"type": "string"}, "summary": {"type": "string", "maxLength": 500},
            "published": {"type": "string", "format": "date"},
        },
    }},
}

_SHARE = re.compile(
    r"https?://(?:(?:www\.)?xiaohongshu\.com/(?:explore|discovery/item)/([0-9a-f]{24})"
    r"|xhslink\.com/((?:[a-z]/)?[a-z0-9_-]{4,64}))(?=$|[?#\s，。！,])", re.I
)


def _note(item: dict) -> dict:
    if not isinstance(item, dict) or not isinstance(item.get("url"), str):
        raise ValueError("每条笔记须提供小红书链接或含链接的分享文字。")
    match = _SHARE.search(item["url"])
    if not match:
        raise ValueError("只接受小红书笔记或 xhslink.com 分享链接。")
    url = ("https://www.xiaohongshu.com/explore/" + match[1].lower() if match[1]
           else "https://xhslink.com/" + match[2])
    summary = item.get("summary", "")
    published = item.get("published", "")
    if not isinstance(summary, str) or len(summary) > 500 or not isinstance(published, str):
        raise ValueError("笔记摘要最多 500 字，发布日期请用 YYYY-MM-DD。")
    if published and dt.date.fromisoformat(published) > dt.date.today():
        raise ValueError("发布日期不能晚于今天。")
    return {"url": url, "summary": summary.strip(), "published": published}


def travel_guides(*, destination: str = "", trip_id: str = "", topic: str = "",
                  notes: list[dict] | None = None, save: bool = False) -> dict:
    if not isinstance(trip_id, str) or bool(trip_id) == bool(destination):
        raise ValueError("请提供行程或目的地，二选一。")
    if type(save) is not bool or (save and (not trip_id or not notes)):
        raise ValueError("保存需要提供行程和分享笔记。")
    if notes is not None and (not isinstance(notes, list) or len(notes) > 30):
        raise ValueError("每次最多导入 30 条笔记。")
    existing = []
    if trip_id:
        trip = load_trip(trip_id)
        destination = trip["destination"]
        existing = trip.get("guide_notes", {}).get(destination, [])
    if not all(isinstance(x, str) and len(x) <= 60 for x in (destination, topic)) or not destination.strip():
        raise ValueError("请输入目的地和可选主题，每项不超过 60 字。")
    indexed = {n["url"]: n for n in existing}
    for item in notes or []:
        note = _note(item)
        old = indexed.setdefault(note["url"], note)
        indexed[note["url"]] = {k: old[k] or v for k, v in note.items()}
    if save:
        trip.setdefault("guide_notes", {})[destination] = list(indexed.values())
        save_trip(trip)
    place = (destination + " " + topic).strip()
    searches = {"route": "不走回头路 路线", "food": "本地美食", "pitfalls": "避雷 真实评价", "crowds": "错峰 排队"}
    links = {k: "https://www.xiaohongshu.com/search_result?" + urllib.parse.urlencode({"keyword": place + " " + q})
             for k, q in searches.items()}
    links["amap"] = "https://ditu.amap.com/search?" + urllib.parse.urlencode({"query": place})
    results = []
    for note in indexed.values():
        date = note["published"]
        stale = (dt.date.today() - dt.date.fromisoformat(date)).days > 180 if date else None
        results.append({**note, "older_than_180_days": stale,
                        "check_promotion": bool(re.search(r"推广|赞助|广告|合作|闭眼入", note["summary"]))})
    return {"ok": True, "source": "xiaohongshu", "destination": destination, "links": links,
            "notes": sorted(results, key=lambda n: n["published"], reverse=True), "saved": save,
            "message": "仅整理主动分享的笔记，不读取登录态。请按地图或官方信息核实开放时间、价格和排队情况。"}
