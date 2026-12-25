"""Feishu OpenAPI integration (Calendar, Interactive Card, Cloud Doc, Bitable).

Features:
- Pure Python 3 standard library (urllib.request + json)
- Mandatory Dry-run preview support before writing
- Idempotent tracking per trip_id (update existing calendar events, avoid duplicate docs/bitables)
- Rollback/cleanup support for calendar events tied to a trip_id
"""

from __future__ import annotations

import datetime as dt
import json
import mimetypes
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any

from .ledger import settle_expenses, tally_votes
from .pricing import compare_quotes, current_quotes


class FeishuError(RuntimeError):
    """Raised when Feishu OpenAPI returns a non-zero error code or network failure."""


class FeishuClient:
    def __init__(self, app_id: str, app_secret: str, base_url: str = "https://open.feishu.cn"):
        self.app_id = app_id
        self.app_secret = app_secret
        self.base_url = base_url.rstrip("/")
        self._token: str | None = None

    def _request(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        auth: bool = True,
        query: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        if query:
            url += "?" + urllib.parse.urlencode(query)
        headers = {"Content-Type": "application/json; charset=utf-8"}
        if auth:
            headers["Authorization"] = f"Bearer {self.get_tenant_token()}"
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                parsed = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise FeishuError(f"Feishu HTTP {exc.code} on {method} {path}: {detail}") from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            raise FeishuError(f"Feishu network error on {method} {path}: {exc}") from exc

        if parsed.get("code", 0) != 0:
            raise FeishuError(
                f"Feishu API error {parsed.get('code')} on {method} {path}: {parsed.get('msg', '')}"
            )
        return parsed.get("data") or {}

    def get_tenant_token(self) -> str:
        if self._token:
            return self._token
        url = f"{self.base_url}/open-apis/auth/v3/tenant_access_token/internal"
        payload = json.dumps({"app_id": self.app_id, "app_secret": self.app_secret}).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=payload,
            headers={"Content-Type": "application/json; charset=utf-8"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                parsed = json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            raise FeishuError(f"Failed to get tenant_access_token: {exc}") from exc
        if parsed.get("code", 0) != 0 or not parsed.get("tenant_access_token"):
            raise FeishuError(f"Token error: {parsed}")
        self._token = parsed["tenant_access_token"]
        return self._token

    # ---- Calendar ----
    def upsert_calendar_event(
        self,
        calendar_id: str,
        reminder: dict[str, Any],
        existing_event_id: str = "",
    ) -> str:
        start_ts = str(int(dt.datetime.fromisoformat(reminder["start_time"]).timestamp()))
        end_ts = str(int(dt.datetime.fromisoformat(reminder["end_time"]).timestamp()))
        body = {
            "summary": reminder["title"],
            "description": reminder.get("description", ""),
            "start_time": {"timestamp": start_ts},
            "end_time": {"timestamp": end_ts},
            "reminders": [{"minutes": int(reminder.get("alert_before_min", 15))}],
        }
        if existing_event_id:
            self._request(
                "PATCH",
                f"/open-apis/calendar/v4/calendars/{calendar_id}/events/{existing_event_id}",
                body=body,
            )
            return existing_event_id
        data = self._request(
            "POST",
            f"/open-apis/calendar/v4/calendars/{calendar_id}/events",
            body=body,
        )
        event = data.get("event") or {}
        return event.get("event_id", "")

    def delete_calendar_event(self, calendar_id: str, event_id: str) -> None:
        self._request("DELETE", f"/open-apis/calendar/v4/calendars/{calendar_id}/events/{event_id}")

    # ---- Interactive Bot Card & Image Messages ----
    def send_card(self, receive_id: str, receive_id_type: str, card: dict[str, Any]) -> dict[str, Any]:
        return self._request(
            "POST",
            "/open-apis/im/v1/messages",
            query={"receive_id_type": receive_id_type},
            body={
                "receive_id": receive_id,
                "msg_type": "interactive",
                "content": json.dumps(card, ensure_ascii=False),
            },
        )

    def upload_image(self, image_path: str | Path, image_type: str = "message") -> str:
        """Upload a local PNG/JPG image to Feishu and return `image_key` (pure stdlib multipart)."""
        path = Path(image_path)
        if not path.is_file():
            raise FeishuError(f"待上传的图片文件不存在：{path}")
        raw_bytes = path.read_bytes()
        mime_type = mimetypes.guess_type(path.name)[0] or "image/png"
        boundary = f"----WayGoBoundary{uuid.uuid4().hex}"

        parts = [
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="image_type"\r\n\r\n'
            f"{image_type}\r\n".encode("utf-8"),
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="image"; filename="{path.name}"\r\n'
            f"Content-Type: {mime_type}\r\n\r\n".encode("utf-8"),
            raw_bytes,
            f"\r\n--{boundary}--\r\n".encode("utf-8"),
        ]
        payload = b"".join(parts)
        url = f"{self.base_url}/open-apis/im/v1/images"
        req = urllib.request.Request(
            url,
            data=payload,
            headers={
                "Authorization": f"Bearer {self.get_tenant_token()}",
                "Content-Type": f"multipart/form-data; boundary={boundary}",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=25) as resp:
                parsed = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise FeishuError(f"Feishu HTTP {exc.code} on POST /open-apis/im/v1/images: {detail}") from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            raise FeishuError(f"Feishu network error uploading image: {exc}") from exc

        if parsed.get("code", 0) != 0:
            raise FeishuError(f"Feishu image upload error {parsed.get('code')}: {parsed.get('msg', '')}")
        image_key = (parsed.get("data") or {}).get("image_key", "")
        if not image_key:
            raise FeishuError("Feishu image upload did not return image_key.")
        return image_key

    def send_image(self, receive_id: str, receive_id_type: str, image_key: str) -> dict[str, Any]:
        return self._request(
            "POST",
            "/open-apis/im/v1/messages",
            query={"receive_id_type": receive_id_type},
            body={
                "receive_id": receive_id,
                "msg_type": "image",
                "content": json.dumps({"image_key": image_key}, ensure_ascii=False),
            },
        )

    # ---- Cloud Doc (Docx) ----
    def create_document(self, title: str, folder_token: str = "") -> tuple[str, str]:
        body: dict[str, Any] = {"title": title}
        if folder_token:
            body["folder_token"] = folder_token
        data = self._request("POST", "/open-apis/docx/v1/documents", body=body)
        doc = data.get("document") or {}
        doc_id = doc.get("document_id", "")
        url = f"https://feishu.cn/docx/{doc_id}" if doc_id else ""
        return doc_id, url

    def append_doc_paragraphs(self, doc_id: str, lines: list[str]) -> None:
        # Batch blocks in chunks of 40 to respect Feishu API limits
        children = []
        for line in lines:
            if not line.strip():
                continue
            if line.startswith("## "):
                children.append(
                    {
                        "block_type": 4,  # heading2
                        "heading2": {"elements": [{"text_run": {"content": line[3:].strip()}}]},
                    }
                )
            elif line.startswith("### "):
                children.append(
                    {
                        "block_type": 5,  # heading3
                        "heading3": {"elements": [{"text_run": {"content": line[4:].strip()}}]},
                    }
                )
            else:
                children.append(
                    {
                        "block_type": 2,  # text
                        "text": {"elements": [{"text_run": {"content": line}}]},
                    }
                )
        for idx in range(0, len(children), 40):
            self._request(
                "POST",
                f"/open-apis/docx/v1/documents/{doc_id}/blocks/{doc_id}/children",
                body={"children": children[idx : idx + 40]},
            )

    # ---- Bitable ----
    def create_bitable_app(self, name: str, folder_token: str = "") -> tuple[str, str]:
        body: dict[str, Any] = {"name": name}
        if folder_token:
            body["folder_token"] = folder_token
        data = self._request("POST", "/open-apis/bitable/v1/apps", body=body)
        app = data.get("app") or {}
        token = app.get("app_token", "")
        url = app.get("url") or (f"https://feishu.cn/base/{token}" if token else "")
        return token, url

    def create_bitable_table(self, app_token: str, table_name: str, fields: list[dict[str, Any]]) -> str:
        data = self._request(
            "POST",
            f"/open-apis/bitable/v1/apps/{app_token}/tables",
            body={"table": {"name": table_name, "fields": fields}},
        )
        return data.get("table_id", "")

    def add_bitable_records(self, app_token: str, table_id: str, records: list[dict[str, Any]]) -> int:
        if not records:
            return 0
        payload = {"records": [{"fields": r} for r in records]}
        self._request(
            "POST",
            f"/open-apis/bitable/v1/apps/{app_token}/tables/{table_id}/records/batch_create",
            body=payload,
        )
        return len(records)


# ---------------------------------------------------------------------------
# Payload Builders & Sync Orchestrator
# ---------------------------------------------------------------------------

def _collect_route_map_images(trip: dict[str, Any]) -> list[dict[str, Any]]:
    """Collect per-day (preferred) or legacy single route map PNG entries for a trip."""
    rmap = trip.get("route_map") or {}
    days = rmap.get("days")
    if isinstance(days, list) and days:
        out: list[dict[str, Any]] = []
        for idx, d in enumerate(days, start=1):
            p = d.get("png_path", "")
            if p:
                out.append(
                    {
                        "day_index": d.get("day_index") or idx,
                        "day_label": d.get("day_label") or f"Day {d.get('day_index') or idx}",
                        "png_path": p,
                    }
                )
        if out:
            return out
    single = rmap.get("png_path", "")
    if single:
        return [{"day_index": 1, "day_label": "行程动线地图", "png_path": single}]
    return []


def build_trip_card(
    trip: dict[str, Any],
    extra_note: str = "",
    image_key: str = "",
    image_keys: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build a Feishu interactive message card for trip overview or monitor alerts."""
    comparison = compare_quotes(current_quotes(trip))
    cheapest = comparison.get("lowest_true_cash")
    fastest = comparison.get("fastest_door_to_door")
    sync = trip.get("feishu_sync") or {}

    summary_lines = [
        f"**路线**：{trip.get('origin', '-')} → {trip.get('destination', '-')}（{'境内' if trip.get('scope') == 'domestic' else '境外'}）",
        f"**日期**：{trip.get('start_date', '-')} 至 {trip.get('end_date', '-')}",
        f"**同行与预算**：{trip.get('companion', 'solo')}｜成员 {', '.join(trip.get('travelers') or ['我'])}"
        + (f"｜总预算 ¥{trip['budget_cny']:.0f}" if trip.get("budget_cny") else ""),
    ]
    if cheapest and cheapest["mode"] != "hotel":
        summary_lines.append(
            f"**已核算方案中的最低落地价**：{cheapest['label']}（{cheapest['cash_display']}，门到门 {cheapest['door_to_door_display']}）"
        )
    base = comparison.get("lowest_base_fare")
    if base and base["true_cash_total"] is None:
        summary_lines.append(f"**最低票面价**：{base['label']}（¥{base['base_fare']:g}，接驳费待补）")
    hotel = comparison.get("lowest_hotel")
    if hotel:
        summary_lines.append(f"**最低住宿报价**：{hotel['label']}（{hotel['cash_display']}）")
    if fastest and (not cheapest or fastest["label"] != cheapest["label"]):
        summary_lines.append(
            f"**门到门最快**：{fastest['label']}（{fastest['door_to_door_display']}，{fastest['cash_display']}）"
        )

    upcoming = (trip.get("reminders") or [])[:5]
    if upcoming:
        summary_lines.append("\n**近期关键节点**：")
        for r in upcoming:
            summary_lines.append(f"- `{r['start_time'][:16].replace('T', ' ')}` {r['title']}")

    if extra_note:
        summary_lines.append(f"\n**动态提醒**：\n{extra_note}")

    links = []
    if sync.get("doc_url"):
        links.append(f"[行程云文档]({sync['doc_url']})")
    if sync.get("bitable_url"):
        links.append(f"[投票/比价/记账多维表格]({sync['bitable_url']})")
    if links:
        summary_lines.append("\n**快捷入口**：" + " ｜ ".join(links))

    elements: list[dict[str, Any]] = [
        {"tag": "markdown", "content": "\n".join(summary_lines)},
    ]
    key_entries = list(image_keys or [])
    if not key_entries and image_key:
        key_entries = [{"day_label": f"{trip.get('title', trip['trip_id'])} 动线可视化地图", "image_key": image_key}]
    for entry in key_entries:
        ikey = entry.get("image_key", "")
        if not ikey:
            continue
        label = entry.get("day_label") or f"Day {entry.get('day_index', 1)} 动线地图"
        if len(key_entries) > 1:
            elements.append({"tag": "markdown", "content": f"**🗺️ {label}**"})
        elements.append(
            {
                "tag": "img",
                "img_key": ikey,
                "alt": {"tag": "plain_text", "content": label},
            }
        )

    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "title": {"tag": "plain_text", "content": f"WayGo 行程同步｜{trip.get('title', trip['trip_id'])}"},
            "template": "blue",
        },
        "elements": elements,
    }


def build_doc_lines(trip: dict[str, Any]) -> list[str]:
    """Build structured sections for the Feishu Cloud Doc."""
    lines = [
        f"## 行程总览：{trip.get('title', trip['trip_id'])}",
        f"出发地：{trip.get('origin', '-')} → 目的地：{trip.get('destination', '-')}（{trip.get('start_date')} 至 {trip.get('end_date')}）",
        f"同行画像：{trip.get('companion', 'solo')}｜成员：{', '.join(trip.get('travelers') or ['我'])}",
    ]
    if trip.get("budget_cny") is not None:
        lines.append(f"预算目标：¥{trip['budget_cny']:.0f}")

    comp = compare_quotes(current_quotes(trip))
    if comp["items"]:
        lines.append("## 跨平台透明比价（真实落地总现金 vs 门到门耗时）")
        for it in comp["items"]:
            lines.append(
                f"- {it['label']} ({it['platform'] or '-'} / {it['mode']})："
                f"裸价 ¥{it['base_fare']:.0f} + 隐性现金 ¥{it['hidden_cash_total']:.0f} - 优惠 ¥{it['discount_total']:.0f} "
                f"｜ 落地总额 {it['cash_display']} ｜ 门到门耗时 {it['door_to_door_display']}"
            )
        for w in comp["warnings"]:
            lines.append(f"提示：{w}")

    if trip.get("itinerary"):
        lines.append("## 每日动线与雨天 Plan B")
        for idx, day in enumerate(trip["itinerary"], start=1):
            lines.append(f"### Day {idx} ({day.get('date', '')}) {day.get('theme', '')}")
            for item in day.get("items", []):
                t = item.get("time", "")
                title = item.get("title", "")
                note = item.get("note", "")
                lines.append(f"- {t} {title}" + (f"（{note}）" if note else ""))
            if day.get("plan_b"):
                lines.append(f"- 雨天/闭馆室内 Plan B：{day['plan_b']}")

    if trip.get("reminders"):
        lines.append("## 关键抢票、预约与出发节点")
        for r in trip["reminders"]:
            lines.append(f"- {r['start_time'][:16].replace('T', ' ')}｜{r['title']}：{r.get('description', '').splitlines()[0]}")

    if trip.get("packing_checklist"):
        lines.append("## 行前智能打包与证件 Checklist")
        for group, items in trip["packing_checklist"].items():
            lines.append(f"### {group}")
            for it in items:
                mark = "[x]" if it.get("done") else "[ ]"
                lines.append(f"- {mark} {it.get('item', '')}")

    return lines


def build_bitable_payload(trip: dict[str, Any]) -> dict[str, Any]:
    """Prepare the 3 structured Bitable tables (Quotes, Votes, Expenses)."""
    comp = compare_quotes(current_quotes(trip))
    votes = tally_votes(trip.get("candidates") or [])
    settlement = settle_expenses(
        trip.get("expenses") or [],
        travelers=trip.get("travelers"),
        budget_cny=trip.get("budget_cny"),
    )

    return {
        "app_name": f"WayGo｜{trip.get('title', trip['trip_id'])}",
        "tables": {
            "quotes": {
                "name": "跨平台比价表",
                "fields": [
                    {"field_name": "方案名称", "type": 1},
                    {"field_name": "平台", "type": 1},
                    {"field_name": "方式", "type": 1},
                    {"field_name": "票面裸价", "type": 2},
                    {"field_name": "硬性隐性现金", "type": 2},
                    {"field_name": "真实落地总现金", "type": 2},
                    {"field_name": "门到门耗时", "type": 1},
                    {"field_name": "退改与备注", "type": 1},
                ],
                "records": [
                    {
                        "方案名称": it["label"],
                        "平台": it["platform"],
                        "方式": it["mode"],
                        "票面裸价": it["base_fare"],
                        "硬性隐性现金": it["hidden_cash_total"],
                        **({"真实落地总现金": it["true_cash_total"]} if it["true_cash_total"] is not None else {}),
                        "门到门耗时": it["door_to_door_display"],
                        "退改与备注": " / ".join(x for x in (
                            it["refund_policy"], it["notes"], it["cash_display"] if it["true_cash_total"] is None else ""
                        ) if x),
                    }
                    for it in comp["items"]
                ],
            },
            "votes": {
                "name": "多人候选投票表",
                "fields": [
                    {"field_name": "候选点", "type": 1},
                    {"field_name": "类别", "type": 1},
                    {"field_name": "总分", "type": 2},
                    {"field_name": "赞成人数", "type": 2},
                    {"field_name": "否决人", "type": 1},
                    {"field_name": "状态", "type": 1},
                ],
                "records": [
                    {
                        "候选点": v["name"],
                        "类别": v["category"],
                        "总分": v["score"],
                        "赞成人数": v["approvals"],
                        "否决人": ", ".join(v["vetoes"]),
                        "状态": "全员共识" if v["consensus"] else "待协商",
                    }
                    for v in votes
                ],
            },
            "expenses": {
                "name": "行程记账与AA分账",
                "fields": [
                    {"field_name": "消费项", "type": 1},
                    {"field_name": "分类", "type": 1},
                    {"field_name": "金额", "type": 2},
                    {"field_name": "付款人", "type": 1},
                    {"field_name": "参与分摊", "type": 1},
                    {"field_name": "备注", "type": 1},
                ],
                "records": [
                    {
                        "消费项": e.get("title", ""),
                        "分类": e.get("category", "other"),
                        "金额": float(e.get("amount", 0)),
                        "付款人": e.get("payer", ""),
                        "参与分摊": ", ".join(e.get("participants") or trip.get("travelers") or []),
                        "备注": e.get("note", ""),
                    }
                    for e in (trip.get("expenses") or [])
                ],
            },
        },
        "settlement_summary": settlement,
    }


def build_sync_plan(trip: dict[str, Any], targets: list[str], extra_note: str = "") -> dict[str, Any]:
    """Generate a complete Dry-run preview before touching Feishu APIs."""
    sync_state = trip.get("feishu_sync") or {}
    existing_events = sync_state.get("calendar_events") or {}
    plan: dict[str, Any] = {
        "trip_id": trip["trip_id"],
        "dry_run": True,
        "targets": targets,
        "actions": {},
    }

    if "calendar" in targets:
        cal_actions = []
        for r in trip.get("reminders") or []:
            ex_id = existing_events.get(r["key"], "")
            cal_actions.append(
                {
                    "op": "update" if ex_id else "create",
                    "key": r["key"],
                    "event_id": ex_id or "(new)",
                    "start_time": r["start_time"],
                    "title": r["title"],
                    "alert_before_min": r.get("alert_before_min", 15),
                }
            )
        plan["actions"]["calendar"] = {"count": len(cal_actions), "events": cal_actions}

    if "doc" in targets:
        doc_lines = build_doc_lines(trip)
        plan["actions"]["doc"] = {
            "op": "append_existing" if sync_state.get("doc_id") else "create_new",
            "doc_id": sync_state.get("doc_id") or "(new)",
            "block_count": len([ln for ln in doc_lines if ln.strip()]),
            "preview_headings": [ln for ln in doc_lines if ln.startswith("## ")],
        }

    if "bitable" in targets:
        bt = build_bitable_payload(trip)
        plan["actions"]["bitable"] = {
            "op": "reuse_existing" if sync_state.get("bitable_app_token") else "create_new",
            "app_token": sync_state.get("bitable_app_token") or "(new)",
            "tables": {k: {"name": v["name"], "row_count": len(v["records"])} for k, v in bt["tables"].items()},
        }

    if "card" in targets:
        map_entries = _collect_route_map_images(trip)
        plan["actions"]["card"] = {
            "op": "send_message",
            "includes_route_map_image": bool(map_entries),
            "route_map_count": len(map_entries),
            "card_preview": build_trip_card(trip, extra_note=extra_note),
        }

    if "map" in targets:
        map_entries = _collect_route_map_images(trip)
        plan["actions"]["map"] = {
            "op": "upload_and_send_daily_images",
            "count": len(map_entries),
            "days": [
                {
                    "day_index": e["day_index"],
                    "day_label": e["day_label"],
                    "png_path": e["png_path"],
                    "ready": Path(e["png_path"]).is_file(),
                }
                for e in map_entries
            ],
            "png_path": map_entries[0]["png_path"] if map_entries else "",
            "ready": bool(map_entries) and all(Path(e["png_path"]).is_file() for e in map_entries),
        }

    return plan


def sync_trip_to_feishu(
    trip: dict[str, Any],
    feishu_cfg: dict[str, Any],
    targets: list[str],
    dry_run: bool = True,
    extra_note: str = "",
) -> dict[str, Any]:
    """Execute dry-run or live idempotent sync to Feishu Calendar / Doc / Bitable / Card."""
    if dry_run:
        return build_sync_plan(trip, targets=targets, extra_note=extra_note)

    app_id = feishu_cfg.get("app_id", "")
    app_secret = feishu_cfg.get("app_secret", "")
    if not app_id or not app_secret:
        raise FeishuError(
            "未配置飞书凭证（FEISHU_APP_ID / FEISHU_APP_SECRET）。"
            "请先运行 `waygo.py config set --feishu-app-id ... --feishu-app-secret ...` 或设置环境变量。"
        )

    client = FeishuClient(app_id, app_secret, base_url=feishu_cfg.get("base_url", "https://open.feishu.cn"))
    sync_state = trip.setdefault(
        "feishu_sync",
        {
            "calendar_events": {},
            "doc_id": "",
            "doc_url": "",
            "bitable_app_token": "",
            "bitable_url": "",
            "bitable_tables": {},
            "last_synced_at": "",
        },
    )
    results: dict[str, Any] = {"trip_id": trip["trip_id"], "dry_run": False, "synced": {}}

    if "calendar" in targets:
        cal_id = feishu_cfg.get("calendar_id") or "primary"
        created = updated = 0
        for r in trip.get("reminders") or []:
            ex_id = sync_state["calendar_events"].get(r["key"], "")
            ev_id = client.upsert_calendar_event(cal_id, r, existing_event_id=ex_id)
            if ev_id:
                sync_state["calendar_events"][r["key"]] = ev_id
            if ex_id:
                updated += 1
            else:
                created += 1
        results["synced"]["calendar"] = {"calendar_id": cal_id, "created": created, "updated": updated}

    if "doc" in targets:
        doc_id = sync_state.get("doc_id", "")
        doc_url = sync_state.get("doc_url", "")
        if not doc_id:
            doc_id, doc_url = client.create_document(
                f"WayGo行程｜{trip.get('title', trip['trip_id'])}",
                folder_token=feishu_cfg.get("folder_token", ""),
            )
            sync_state["doc_id"] = doc_id
            sync_state["doc_url"] = doc_url
        doc_lines = build_doc_lines(trip)
        client.append_doc_paragraphs(doc_id, doc_lines)
        results["synced"]["doc"] = {"doc_id": doc_id, "doc_url": doc_url, "lines_written": len(doc_lines)}

    if "bitable" in targets:
        bt = build_bitable_payload(trip)
        app_token = sync_state.get("bitable_app_token", "")
        app_url = sync_state.get("bitable_url", "")
        if not app_token:
            app_token, app_url = client.create_bitable_app(
                bt["app_name"], folder_token=feishu_cfg.get("folder_token", "")
            )
            sync_state["bitable_app_token"] = app_token
            sync_state["bitable_url"] = app_url
        table_summary: dict[str, Any] = {}
        for tkey, tdef in bt["tables"].items():
            table_id = sync_state["bitable_tables"].get(tkey, "")
            if not table_id:
                table_id = client.create_bitable_table(app_token, tdef["name"], tdef["fields"])
                sync_state["bitable_tables"][tkey] = table_id
            inserted = client.add_bitable_records(app_token, table_id, tdef["records"])
            table_summary[tkey] = {"table_id": table_id, "inserted": inserted}
        results["synced"]["bitable"] = {"app_token": app_token, "url": app_url, "tables": table_summary}

    uploaded_map_keys: list[dict[str, Any]] = []
    map_entries = [e for e in _collect_route_map_images(trip) if Path(e["png_path"]).is_file()]
    if ("map" in targets or "card" in targets) and map_entries:
        try:
            for entry in map_entries:
                ikey = client.upload_image(entry["png_path"], image_type="message")
                uploaded_map_keys.append(
                    {
                        "day_index": entry["day_index"],
                        "day_label": entry["day_label"],
                        "png_path": entry["png_path"],
                        "image_key": ikey,
                    }
                )
            sync_state["map_image_keys"] = uploaded_map_keys
            sync_state["map_image_key"] = uploaded_map_keys[0]["image_key"]
        except FeishuError as exc:
            if "map" in targets:
                raise
            results["synced"]["map_warning"] = f"地图图片上传跳过（卡片仍正常发送）：{exc}"

    if "map" in targets:
        chat_id = feishu_cfg.get("chat_id", "")
        if not chat_id:
            raise FeishuError("发送飞书地图图片需要配置 FEISHU_CHAT_ID（或个人 open_id）。")
        if not uploaded_map_keys:
            raise FeishuError("尚未生成行程动线地图 PNG，请先运行 `waygo.py map --trip <trip_id>`。")
        sent_maps = []
        for entry in uploaded_map_keys:
            resp = client.send_image(chat_id, feishu_cfg.get("receive_id_type", "chat_id"), entry["image_key"])
            sent_maps.append(
                {
                    "day_index": entry["day_index"],
                    "day_label": entry["day_label"],
                    "image_key": entry["image_key"],
                    "message_id": resp.get("message_id", ""),
                }
            )
        results["synced"]["map"] = {
            "count": len(sent_maps),
            "sent": sent_maps,
            "image_key": sent_maps[0]["image_key"],
            "message_id": sent_maps[0]["message_id"],
            "receive_id": chat_id,
        }

    if "card" in targets:
        chat_id = feishu_cfg.get("chat_id", "")
        if not chat_id:
            raise FeishuError("发送飞书卡片需要配置 FEISHU_CHAT_ID（或 receive_id）。")
        card = build_trip_card(trip, extra_note=extra_note, image_keys=uploaded_map_keys)
        resp = client.send_card(chat_id, feishu_cfg.get("receive_id_type", "chat_id"), card)
        results["synced"]["card"] = {
            "message_id": resp.get("message_id", ""),
            "receive_id": chat_id,
            "with_map_image": bool(uploaded_map_keys),
            "map_image_count": len(uploaded_map_keys),
        }

    sync_state["last_synced_at"] = dt.datetime.now().astimezone().isoformat(timespec="seconds")
    return results


def send_map_images_to_feishu(
    images: list[dict[str, Any] | str | Path],
    feishu_cfg: dict[str, Any],
    dry_run: bool = True,
) -> dict[str, Any]:
    """Upload and send one or more (per-day) route map PNG images to Feishu in order."""
    normalized: list[dict[str, Any]] = []
    for idx, item in enumerate(images, start=1):
        if isinstance(item, dict):
            p = Path(item.get("png_path", ""))
            normalized.append(
                {
                    "day_index": item.get("day_index") or idx,
                    "day_label": item.get("day_label") or f"Day {item.get('day_index') or idx}",
                    "png_path": str(p),
                    "exists": p.is_file(),
                }
            )
        else:
            p = Path(item)
            normalized.append(
                {
                    "day_index": idx,
                    "day_label": f"Day {idx}",
                    "png_path": str(p),
                    "exists": p.is_file(),
                }
            )

    chat_id = feishu_cfg.get("chat_id", "")
    recv_type = feishu_cfg.get("receive_id_type", "chat_id")
    if dry_run:
        return {
            "dry_run": True,
            "op": "upload_and_send_daily_images",
            "count": len(normalized),
            "images": normalized,
            "receive_id": chat_id,
            "receive_id_type": recv_type,
            "notice": "安全保护：当前为 Dry-run 预览，确认无误后请加上 --confirm 按天依次发送地图图片到飞书。",
        }

    app_id = feishu_cfg.get("app_id", "")
    app_secret = feishu_cfg.get("app_secret", "")
    if not app_id or not app_secret:
        raise FeishuError("未配置飞书凭证，请先完成飞书扫码绑定。")
    if not chat_id:
        raise FeishuError("未配置飞书接收对象（chat_id / open_id）。")
    if not normalized:
        raise FeishuError("没有可发送的地图 PNG 文件。")

    client = FeishuClient(app_id, app_secret, base_url=feishu_cfg.get("base_url", "https://open.feishu.cn"))
    sent: list[dict[str, Any]] = []
    for entry in normalized:
        image_key = client.upload_image(entry["png_path"], image_type="message")
        resp = client.send_image(chat_id, recv_type, image_key)
        sent.append(
            {
                "day_index": entry["day_index"],
                "day_label": entry["day_label"],
                "png_path": entry["png_path"],
                "image_key": image_key,
                "message_id": resp.get("message_id", ""),
            }
        )
    return {
        "dry_run": False,
        "ok": True,
        "count": len(sent),
        "sent": sent,
        "image_key": sent[0]["image_key"],
        "message_id": sent[0]["message_id"],
        "receive_id": chat_id,
    }


def send_map_image_to_feishu(
    image_path: str | Path,
    feishu_cfg: dict[str, Any],
    dry_run: bool = True,
) -> dict[str, Any]:
    """Upload a route map PNG and send it as a Feishu image message (Dry-run by default)."""
    path = Path(image_path)
    chat_id = feishu_cfg.get("chat_id", "")
    recv_type = feishu_cfg.get("receive_id_type", "chat_id")
    if dry_run:
        return {
            "dry_run": True,
            "op": "upload_and_send_image",
            "png_path": str(path),
            "exists": path.is_file(),
            "receive_id": chat_id,
            "receive_id_type": recv_type,
            "notice": "安全保护：当前为 Dry-run 预览，确认无误后请加上 --confirm 发送地图图片到飞书。",
        }
    app_id = feishu_cfg.get("app_id", "")
    app_secret = feishu_cfg.get("app_secret", "")
    if not app_id or not app_secret:
        raise FeishuError("未配置飞书凭证，请先完成飞书扫码绑定。")
    if not chat_id:
        raise FeishuError("未配置飞书接收对象（chat_id / open_id）。")
    client = FeishuClient(app_id, app_secret, base_url=feishu_cfg.get("base_url", "https://open.feishu.cn"))
    image_key = client.upload_image(path, image_type="message")
    resp = client.send_image(chat_id, recv_type, image_key)
    return {
        "dry_run": False,
        "ok": True,
        "image_key": image_key,
        "message_id": resp.get("message_id", ""),
        "receive_id": chat_id,
    }


def cleanup_feishu_calendar(
    trip: dict[str, Any],
    feishu_cfg: dict[str, Any],
    dry_run: bool = True,
) -> dict[str, Any]:
    """Delete Feishu Calendar events previously created for this trip_id."""
    sync_state = trip.get("feishu_sync") or {}
    events: dict[str, str] = dict(sync_state.get("calendar_events") or {})
    if dry_run:
        return {
            "trip_id": trip["trip_id"],
            "dry_run": True,
            "events_to_delete": [{"key": k, "event_id": v} for k, v in events.items()],
        }

    app_id = feishu_cfg.get("app_id", "")
    app_secret = feishu_cfg.get("app_secret", "")
    if not app_id or not app_secret:
        raise FeishuError("未配置飞书凭证，无法撤销日历事件。")

    client = FeishuClient(app_id, app_secret, base_url=feishu_cfg.get("base_url", "https://open.feishu.cn"))
    cal_id = feishu_cfg.get("calendar_id") or "primary"
    deleted = []
    failed = []
    for key, ev_id in events.items():
        try:
            client.delete_calendar_event(cal_id, ev_id)
            deleted.append(key)
            sync_state["calendar_events"].pop(key, None)
        except FeishuError as exc:
            failed.append({"key": key, "event_id": ev_id, "error": str(exc)})
    return {"trip_id": trip["trip_id"], "dry_run": False, "deleted": deleted, "failed": failed}
