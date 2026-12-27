"""Feishu OpenAPI integration (Calendar, Interactive Card, Cloud Doc, Bitable).

Features:
- Pure Python 3 standard library (urllib.request + json)
- Mandatory Dry-run preview support before writing
- Idempotent tracking per trip_id (update existing calendar events, avoid duplicate docs/bitables)
- Rollback/cleanup support for calendar events tied to a trip_id
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import mimetypes
import re
import struct
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any

from .deeplinks import build_stop_nav_links
from .photos import is_xiaohongshu_post_url, normalize_xhs_post_url, resolve_stop_xhs_post
from .pricing import compare_quotes, current_quotes, selected_budget
from .storage import format_item_time, resolve_planning_style


def _read_image_dimensions(path: Path) -> tuple[int, int] | None:
    """Read (width, height) from PNG, JPEG, or WebP headers using stdlib only."""
    try:
        data = path.read_bytes()
    except OSError:
        return None
    if len(data) < 24:
        return None
    # PNG: 8-byte signature + IHDR chunk (width, height at bytes 16..24)
    if data[:8] == b"\x89PNG\r\n\x1a\n" and data[12:16] == b"IHDR":
        w, h = struct.unpack(">II", data[16:24])
        return (w, h) if w > 0 and h > 0 else None
    # WebP: RIFF....WEBP
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP" and len(data) >= 30:
        chunk = data[12:16]
        if chunk == b"VP8X" and len(data) >= 30:
            w = 1 + int.from_bytes(data[24:27], "little")
            h = 1 + int.from_bytes(data[27:30], "little")
            return (w, h) if w > 0 and h > 0 else None
        if chunk == b"VP8 " and len(data) >= 30:
            w, h = struct.unpack("<HH", data[26:30])
            w &= 0x3FFF
            h &= 0x3FFF
            return (w, h) if w > 0 and h > 0 else None
        if chunk == b"VP8L" and len(data) >= 25:
            bits = int.from_bytes(data[21:25], "little")
            w = (bits & 0x3FFF) + 1
            h = ((bits >> 14) & 0x3FFF) + 1
            return (w, h) if w > 0 and h > 0 else None
    # JPEG: walk SOF markers
    if data[:2] == b"\xff\xd8":
        i = 2
        n = len(data)
        while i + 9 < n:
            if data[i] != 0xFF:
                i += 1
                continue
            while i < n and data[i] == 0xFF:
                i += 1
            if i >= n:
                break
            marker = data[i]
            i += 1
            if marker in (0xD8, 0xD9, 0x01) or (0xD0 <= marker <= 0xD7):
                continue
            if i + 2 > n:
                break
            seg_len = struct.unpack(">H", data[i : i + 2])[0]
            if seg_len < 2 or i + seg_len > n:
                break
            if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                if i + 7 <= n:
                    h, w = struct.unpack(">HH", data[i + 3 : i + 7])
                    return (w, h) if w > 0 and h > 0 else None
            i += seg_len
    return None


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

    def add_calendar_event_attendees(
        self,
        calendar_id: str,
        event_id: str,
        attendees: list[dict[str, Any]],
        *,
        user_id_type: str = "open_id",
        need_notification: bool = True,
    ) -> dict[str, Any]:
        """Invite the user (`open_id`) or trip group (`chat_id`) to a bot-created calendar event.

        Crucial: with `tenant_access_token`, `primary` is the bot's own private calendar.
        Without adding the user/group as attendee, events stay invisible in the user's Feishu Calendar.
        """
        if not attendees:
            return {}
        return self._request(
            "POST",
            f"/open-apis/calendar/v4/calendars/{calendar_id}/events/{event_id}/attendees",
            query={"user_id_type": user_id_type},
            body={"attendees": attendees, "need_notification": bool(need_notification)},
        )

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
            if '"code":234007' in detail or "App does not enable bot feature" in detail:
                console = "https://open.larksuite.com" if "larksuite" in self.base_url else "https://open.feishu.cn"
                raise FeishuError(
                    f"飞书应用尚未激活机器人能力（code=234007，常见原因：所在企业/学校租户把初始 1.0.0 版本卡在「待管理员审批」）。"
                    f"请运行 `waygo.py feishu-auth check` 查看审批状态，或打开 {console}/app/{self.app_id}/version 催审/发布，"
                    f"也可改用个人飞书或免审团队重新授权。"
                ) from exc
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

    @property
    def web_base_url(self) -> str:
        return "https://larksuite.com" if "larksuite" in self.base_url else "https://feishu.cn"

    # ---- Cloud Doc / Bitable Collaborator Permission ----
    def grant_doc_permission(
        self,
        token: str,
        doc_type: str,
        receive_id: str,
        receive_id_type: str = "open_id",
        perm: str = "",
    ) -> dict[str, Any]:
        """Grant edit/manage permission on a bot-created Docx or Bitable to the user or chat.

        Without this call, documents created via tenant_access_token are owned solely by the bot
        and appear read-only to the user (preventing them from checking off Todo items or editing).
        Requires `docs:permission.member:create` (or `drive:drive` / `docs:doc`).
        """
        rid = str(receive_id or "").strip()
        if not token or not rid:
            return {"granted": False, "skipped": True}
        rtype = str(receive_id_type or "open_id").strip()
        if rtype == "open_id" or rid.startswith("ou_"):
            member_type = "openid"
            default_perm = "full_access"
        elif rtype == "user_id":
            member_type = "userid"
            default_perm = "full_access"
        elif rtype == "email":
            member_type = "email"
            default_perm = "full_access"
        elif rtype == "chat_id" or rid.startswith("oc_"):
            member_type = "openchat"
            default_perm = "edit"
        else:
            return {"granted": False, "skipped": True}

        final_perm = perm or default_perm
        data = self._request(
            "POST",
            f"/open-apis/drive/v1/permissions/{token}/members",
            query={"type": doc_type, "need_notification": "false"},
            body={
                "member_type": member_type,
                "member_id": rid,
                "perm": final_perm,
            },
        )
        return {
            "granted": True,
            "member_type": member_type,
            "perm": final_perm,
            "member": data.get("member") or {},
        }

    # ---- Cloud Doc (Docx) ----
    def create_document(self, title: str, folder_token: str = "") -> tuple[str, str]:
        body: dict[str, Any] = {"title": title}
        if folder_token:
            body["folder_token"] = folder_token
        data = self._request("POST", "/open-apis/docx/v1/documents", body=body)
        doc = data.get("document") or {}
        doc_id = doc.get("document_id", "")
        url = f"{self.web_base_url}/docx/{doc_id}" if doc_id else ""
        return doc_id, url

    def list_doc_children(self, doc_id: str) -> list[dict[str, Any]]:
        """List direct child blocks of the document root (page block)."""
        items: list[dict[str, Any]] = []
        page_token = ""
        while True:
            query: dict[str, str] = {"page_size": "500"}
            if page_token:
                query["page_token"] = page_token
            data = self._request(
                "GET",
                f"/open-apis/docx/v1/documents/{doc_id}/blocks/{doc_id}/children",
                query=query,
            )
            items.extend(data.get("items") or [])
            if not data.get("has_more") or not data.get("page_token"):
                break
            page_token = data["page_token"]
        return items

    def clear_document_blocks(self, doc_id: str) -> int:
        """Delete all existing top-level blocks so re-syncing updates the same doc cleanly."""
        children = self.list_doc_children(doc_id)
        count = len(children)
        if count <= 0:
            return 0
        self._request(
            "DELETE",
            f"/open-apis/docx/v1/documents/{doc_id}/blocks/{doc_id}/children/batch_delete",
            body={"start_index": 0, "end_index": count},
        )
        return count

    def append_doc_blocks(self, doc_id: str, blocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Append flat Docx blocks in batches of 40 and return created block objects."""
        created: list[dict[str, Any]] = []
        for idx in range(0, len(blocks), 40):
            data = self._request(
                "POST",
                f"/open-apis/docx/v1/documents/{doc_id}/blocks/{doc_id}/children",
                body={"children": blocks[idx : idx + 40]},
            )
            created.extend(data.get("children") or [])
        return created

    def append_doc_callout(
        self,
        doc_id: str,
        child_blocks: list[dict[str, Any]],
        *,
        background_color: int = 5,
        border_color: int = 5,
        emoji_id: str = "bulb",
    ) -> bool:
        """Create a colored Callout block containing rich text/bullet children via descendant API.

        Falls back cleanly to styled flat blocks if the tenant rejects descendant/callout params.
        """
        if not child_blocks:
            return False

        def _post_descendant(include_emoji: bool) -> None:
            callout_id = f"wg_co_{uuid.uuid4().hex[:10]}"
            child_ids: list[str] = []
            descendants: list[dict[str, Any]] = []
            callout_body: dict[str, Any] = {
                "background_color": background_color,
                "border_color": border_color,
            }
            if include_emoji and emoji_id:
                callout_body["emoji_id"] = emoji_id
            for idx, blk in enumerate(child_blocks):
                cid = f"wg_c_{idx}_{uuid.uuid4().hex[:8]}"
                child_ids.append(cid)
                node = dict(blk)
                node["block_id"] = cid
                node["children"] = []
                descendants.append(node)
            root_node = {
                "block_id": callout_id,
                "block_type": 19,
                "callout": callout_body,
                "children": child_ids,
            }
            self._request(
                "POST",
                f"/open-apis/docx/v1/documents/{doc_id}/blocks/{doc_id}/descendant",
                body={
                    "children_id": [callout_id],
                    "descendants": [root_node, *descendants],
                },
            )

        try:
            _post_descendant(include_emoji=True)
            return True
        except FeishuError:
            if emoji_id:
                try:
                    _post_descendant(include_emoji=False)
                    return True
                except FeishuError:
                    pass
            # Graceful fallback: append child blocks directly so sync never fails
            self.append_doc_blocks(doc_id, child_blocks)
            return False

    def upload_doc_media(
        self,
        image_path: str | Path,
        parent_node: str,
        parent_type: str = "docx_image",
    ) -> str:
        """Upload a local image to Feishu Drive media endpoint and return `file_token`."""
        path = Path(image_path)
        if not path.is_file():
            raise FeishuError(f"待插入云文档的图片不存在：{path}")
        raw_bytes = path.read_bytes()
        mime_type = mimetypes.guess_type(path.name)[0] or "image/png"
        boundary = f"----WayGoMediaBoundary{uuid.uuid4().hex}"

        def _field(name: str, value: str) -> bytes:
            return (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                f"{value}\r\n"
            ).encode("utf-8")

        parts = [
            _field("file_name", path.name[:240]),
            _field("parent_type", parent_type),
            _field("parent_node", parent_node),
            _field("size", str(len(raw_bytes))),
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="file"; filename="{path.name}"\r\n'
                f"Content-Type: {mime_type}\r\n\r\n"
            ).encode("utf-8"),
            raw_bytes,
            f"\r\n--{boundary}--\r\n".encode("utf-8"),
        ]
        payload = b"".join(parts)
        url = f"{self.base_url}/open-apis/drive/v1/medias/upload_all"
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
            raise FeishuError(f"Feishu HTTP {exc.code} on POST /open-apis/drive/v1/medias/upload_all: {detail}") from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            raise FeishuError(f"Feishu network error uploading doc media: {exc}") from exc

        if parsed.get("code", 0) != 0:
            raise FeishuError(f"Feishu doc media upload error {parsed.get('code')}: {parsed.get('msg', '')}")
        file_token = (parsed.get("data") or {}).get("file_token", "")
        if not file_token:
            raise FeishuError("Feishu doc media upload did not return file_token.")
        return file_token

    def append_doc_image(
        self,
        doc_id: str,
        image_path: str | Path,
        *,
        width: int | None = None,
        max_height: int | None = None,
        align: int = 1,
    ) -> str:
        """Insert a local image into a Feishu Docx with exact proportional width & height."""
        created = self.append_doc_blocks(doc_id, [{"block_type": 27, "image": {}}])
        image_block_id = (created[0] or {}).get("block_id", "") if created else ""
        if not image_block_id:
            raise FeishuError("创建云文档图片占位块失败，未返回 block_id。")
        try:
            file_token = self.upload_doc_media(image_path, parent_node=image_block_id, parent_type="docx_image")
            replace_payload: dict[str, Any] = {"token": file_token}
            dims = _read_image_dimensions(Path(image_path))
            if width and int(width) > 0 and dims:
                orig_w, orig_h = dims
                target_w = min(int(width), orig_w) if orig_w > 0 else int(width)
                target_h = max(1, round(target_w * orig_h / orig_w))
                if max_height and target_h > int(max_height):
                    target_h = int(max_height)
                    target_w = max(1, round(target_h * orig_w / orig_h))
                replace_payload["width"] = target_w
                replace_payload["height"] = target_h
            if align in (1, 2, 3):
                replace_payload["align"] = int(align)
            try:
                self._request(
                    "PATCH",
                    f"/open-apis/docx/v1/documents/{doc_id}/blocks/{image_block_id}",
                    body={"replace_image": replace_payload},
                )
            except FeishuError:
                if len(replace_payload) > 1:
                    self._request(
                        "PATCH",
                        f"/open-apis/docx/v1/documents/{doc_id}/blocks/{image_block_id}",
                        body={"replace_image": {"token": file_token}},
                    )
                else:
                    raise
            return file_token
        except FeishuError:
            # Best-effort cleanup so failed media uploads do not leave an empty image placeholder
            try:
                children = self.list_doc_children(doc_id)
                for idx, ch in enumerate(children):
                    if ch.get("block_id") == image_block_id:
                        self._request(
                            "DELETE",
                            f"/open-apis/docx/v1/documents/{doc_id}/blocks/{doc_id}/children/batch_delete",
                            body={"start_index": idx, "end_index": idx + 1},
                        )
                        break
            except FeishuError:
                pass
            raise

    def write_rich_doc(
        self,
        doc_id: str,
        doc_spec: dict[str, Any],
        *,
        replace_existing: bool = False,
    ) -> dict[str, Any]:
        """Write a structured mobile-friendly travel handbook into a Feishu Docx."""
        replaced_existing = False
        warnings: list[str] = []

        if replace_existing:
            try:
                self.clear_document_blocks(doc_id)
                replaced_existing = True
            except FeishuError as exc:
                warnings.append(f"旧内容自动覆写跳过（已改为追加最新修订版）：{exc}")
                stamp = dt.datetime.now().astimezone().strftime("%Y-%m-%d %H:%M")
                self.append_doc_blocks(
                    doc_id,
                    [
                        _doc_divider_block(),
                        _doc_heading_block(f"🔄 行程更新（{stamp}）", level=2),
                    ],
                )

        pending_blocks: list[dict[str, Any]] = []
        blocks_written = 0
        callouts_written = 0
        todos_written = 0
        images_embedded = 0

        def _flush() -> None:
            nonlocal blocks_written
            if pending_blocks:
                self.append_doc_blocks(doc_id, pending_blocks)
                blocks_written += len(pending_blocks)
                pending_blocks.clear()

        for op in doc_spec.get("ops") or []:
            kind = op.get("kind")
            if kind == "block":
                blk = op["block"]
                pending_blocks.append(blk)
                if blk.get("block_type") == 17:
                    todos_written += 1
            elif kind == "callout":
                _flush()
                ok_co = self.append_doc_callout(
                    doc_id,
                    op.get("children") or [],
                    background_color=int(op.get("background_color", 5)),
                    border_color=int(op.get("border_color", 5)),
                    emoji_id=str(op.get("emoji_id", "")),
                )
                if ok_co:
                    callouts_written += 1
                blocks_written += len(op.get("children") or [])
            elif kind == "image":
                img_path = op.get("png_path", "")
                if not img_path or not Path(img_path).is_file():
                    continue
                _flush()
                try:
                    self.append_doc_image(
                        doc_id,
                        img_path,
                        width=op.get("width"),
                        max_height=op.get("max_height"),
                        align=int(op.get("align", 1)),
                    )
                    images_embedded += 1
                    blocks_written += 1
                except FeishuError as exc:
                    warnings.append(
                        f"云文档内嵌地图图片跳过（{op.get('label', '动线图')}，卡片中仍会展示大图；"
                        f"重新授权或开通 docs:document.media:upload 即可文档内嵌）：{exc}"
                    )

        _flush()
        return {
            "blocks_written": blocks_written,
            "callouts_written": callouts_written,
            "todos_written": todos_written,
            "images_embedded": images_embedded,
            "replaced_existing": replaced_existing,
            "warnings": warnings,
        }

    def append_doc_paragraphs(self, doc_id: str, lines: list[str]) -> None:
        # Legacy plain-line writer retained for compatibility
        children = []
        for line in lines:
            if not line.strip():
                continue
            if line.startswith("## "):
                children.append(_doc_heading_block(line[3:].strip(), level=2))
            elif line.startswith("### "):
                children.append(_doc_heading_block(line[4:].strip(), level=3))
            else:
                children.append(_doc_text_block([_doc_run(line)]))
        self.append_doc_blocks(doc_id, children)

    # ---- Bitable ----
    def create_bitable_app(self, name: str, folder_token: str = "") -> tuple[str, str]:
        body: dict[str, Any] = {"name": name}
        if folder_token:
            body["folder_token"] = folder_token
        data = self._request("POST", "/open-apis/bitable/v1/apps", body=body)
        app = data.get("app") or {}
        token = app.get("app_token", "")
        url = app.get("url") or (f"{self.web_base_url}/base/{token}" if token else "")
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
# Rich Docx Block Helpers & Mobile Travel Handbook Builder
# ---------------------------------------------------------------------------

_STOP_TYPE_TAGS: dict[str, str] = {
    "station": "铁路",
    "train": "高铁",
    "airport": "机场",
    "flight": "航班",
    "hotel": "住宿",
    "food": "食味",
    "spot": "漫游",
}

_COMPANION_LABELS: dict[str, str] = {
    "solo": "独自出行",
    "couple": "情侣/双人",
    "parents": "带父母",
    "kids": "亲子游",
    "friends": "朋友结伴",
    "group": "多人同行",
    "commando": "特种兵",
}


def _doc_run(
    content: str,
    *,
    bold: bool = False,
    italic: bool = False,
    link_url: str = "",
    text_color: int | None = None,
) -> dict[str, Any]:
    style: dict[str, Any] = {}
    if bold:
        style["bold"] = True
    if italic:
        style["italic"] = True
    if text_color is not None:
        style["text_color"] = text_color
    if link_url:
        # Feishu Docx v1 requires percent-encoded URLs inside text_element_style.link.url
        style["link"] = {"url": urllib.parse.quote(link_url, safe="")}
    run: dict[str, Any] = {"content": content}
    if style:
        run["text_element_style"] = style
    return {"text_run": run}


def _doc_text_block(elements: list[dict[str, Any]]) -> dict[str, Any]:
    return {"block_type": 2, "text": {"elements": elements}}


def _doc_heading_block(text: str, level: int = 2) -> dict[str, Any]:
    if level == 3:
        return {"block_type": 5, "heading3": {"elements": [_doc_run(text)]}}
    return {"block_type": 4, "heading2": {"elements": [_doc_run(text)]}}


def _doc_bullet_block(elements: list[dict[str, Any]]) -> dict[str, Any]:
    return {"block_type": 12, "bullet": {"elements": elements}}


def _doc_todo_block(elements: list[dict[str, Any]], done: bool = False) -> dict[str, Any]:
    return {"block_type": 17, "todo": {"elements": elements, "style": {"done": bool(done)}}}


def _doc_divider_block() -> dict[str, Any]:
    return {"block_type": 22, "divider": {}}


def _collect_journal_posters(trip: dict[str, Any]) -> list[dict[str, Any]]:
    """Collect per-day vertical mobile journal poster PNGs when generated."""
    journal = trip.get("journal") or {}
    posters = journal.get("posters")
    if isinstance(posters, list) and posters:
        out: list[dict[str, Any]] = []
        for idx, p in enumerate(posters, start=1):
            png = p.get("png_path", "")
            if png:
                out.append(
                    {
                        "day_index": p.get("day_index") or idx,
                        "day_label": p.get("day_label") or f"Day {p.get('day_index') or idx} 漫游手账",
                        "png_path": png,
                        "kind": "poster",
                    }
                )
        if out:
            return out
    return []


def _collect_route_map_images(trip: dict[str, Any], prefer_posters: bool = True) -> list[dict[str, Any]]:
    """Collect per-day vertical journal posters (preferred) or route map PNG entries for a trip."""
    if prefer_posters:
        posters = _collect_journal_posters(trip)
        if posters:
            return posters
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
                        "kind": "route_map",
                    }
                )
        if out:
            return out
    single = rmap.get("png_path", "")
    if single:
        return [{"day_index": 1, "day_label": "行程动线地图", "png_path": single, "kind": "route_map"}]
    return []


def _extract_hotel_anchor(trip: dict[str, Any]) -> str:
    for day in trip.get("itinerary") or []:
        for item in day.get("items") or []:
            if item.get("type") == "hotel":
                return str(item.get("place") or item.get("title") or "").strip()
    return ""


def _trip_day_count(trip: dict[str, Any]) -> int:
    if trip.get("itinerary"):
        return len(trip["itinerary"])
    try:
        d0 = dt.date.fromisoformat(str(trip.get("start_date", "")))
        d1 = dt.date.fromisoformat(str(trip.get("end_date", "")))
        return max(1, (d1 - d0).days + 1)
    except ValueError:
        return 1


def build_rich_doc_spec(
    trip: dict[str, Any],
    planning_style: str | None = None,
    bitable_url: str = "",
) -> dict[str, Any]:
    """Build a mobile-first rich Feishu Cloud Doc travel handbook specification.

    Features:
    - Colored Callout overview card (route, dates, hotel anchor, budget, Bitable shortcut)
    - Day-by-day headings (auto-indexed by Feishu mobile TOC drawer)
    - Embedded per-day route map PNG images right under each Day header
    - One-tap mobile navigation links (Amap/Baidu for domestic, Google Maps for international)
      respecting the user's `j / flexible / p` planning style silently
    - Colored Callout blocks for Rainy-Day Plan B, key booking reminders & price winners
    - Native interactive Todo checkboxes (`block_type: 17`) for the packing checklist
    """
    style = resolve_planning_style(trip=trip, override=planning_style)
    scope = trip.get("scope", "domestic")
    dest = trip.get("destination", "")
    sync = trip.get("feishu_sync") or {}
    bt_url = bitable_url or sync.get("bitable_url", "")
    comp = compare_quotes(current_quotes(trip))
    cheapest = comp.get("lowest_true_cash")
    fastest = comp.get("fastest_door_to_door")

    ops: list[dict[str, Any]] = []
    headings: list[str] = []
    callout_count = 0
    todo_count = 0
    nav_link_count = 0
    xhs_post_link_count = 0
    embedded_map_count = 0

    def _add_block(blk: dict[str, Any]) -> None:
        nonlocal todo_count
        ops.append({"kind": "block", "block": blk})
        if blk.get("block_type") == 17:
            todo_count += 1

    def _add_heading(text: str, level: int = 2) -> None:
        if level == 2:
            headings.append(f"## {text}")
        _add_block(_doc_heading_block(text, level=level))

    def _add_callout(
        children: list[dict[str, Any]],
        *,
        background_color: int,
        border_color: int,
        emoji_id: str,
    ) -> None:
        nonlocal callout_count
        if not children:
            return
        callout_count += 1
        ops.append(
            {
                "kind": "callout",
                "background_color": background_color,
                "border_color": border_color,
                "emoji_id": emoji_id,
                "children": children,
            }
        )

    # 1. Top Mobile Handbook Overview Callout (Light Blue)
    day_cnt = _trip_day_count(trip)
    is_booked = str(trip.get("status") or "").strip().lower() == "booked"
    comp_key = str(trip.get("companion", "solo"))
    comp_zh = _COMPANION_LABELS.get(comp_key, comp_key)
    travelers = ", ".join(trip.get("travelers") or ["我"])
    hotel_anchor = _extract_hotel_anchor(trip)

    overview_blocks: list[dict[str, Any]] = [
        _doc_text_block(
            [
                _doc_run(f"{trip.get('title', trip['trip_id'])}", bold=True),
                _doc_run(f"（{'境内' if scope == 'domestic' else '境外'} · 共 {day_cnt} 天）"),
            ]
        ),
        _doc_text_block(
            [
                _doc_run("路线与日期：", bold=True),
                _doc_run(
                    f"{trip.get('origin', '-')} → {dest or '-'} ｜ "
                    f"{trip.get('start_date', '-')} 至 {trip.get('end_date', '-')}"
                ),
            ]
        ),
        _doc_text_block(
            [
                _doc_run("同行与预算：", bold=True),
                _doc_run(
                    f"{comp_zh}（{travelers}）"
                    + (f" ｜ 预算目标 ¥{trip['budget_cny']:.0f}" if trip.get("budget_cny") is not None else "")
                ),
            ]
        ),
    ]
    budget_note = selected_budget(trip)
    if budget_note and not is_booked:
        overview_blocks.append(_doc_text_block([_doc_run(budget_note)]))
    if hotel_anchor and not is_booked:
        hotel_nav = build_stop_nav_links(hotel_anchor, place=hotel_anchor, city=dest, scope=scope)
        nav_link_count += 1
        overview_blocks.append(
            _doc_text_block(
                [
                    _doc_run("住宿锚点：", bold=True),
                    _doc_run(hotel_anchor + "  "),
                    _doc_run(hotel_nav["primary_label"], bold=True, link_url=hotel_nav["primary_url"]),
                ]
            )
        )
    journal = trip.get("journal") or {}
    if bt_url:
        overview_blocks.append(
            _doc_text_block(
                [
                    _doc_run("协作明细表：", bold=True),
                    _doc_run("比价与每日行程多维表格", bold=True, link_url=bt_url),
                ]
            )
        )
    overview_blocks.append(
        _doc_text_block(
            [
                _doc_run(
                    "使用提示：右下角目录可按天快切 · 每站附地图一键导航与小红书真实笔记 · 底部打包清单支持直接勾选",
                    italic=True,
                )
            ]
        )
    )
    _add_callout(overview_blocks, background_color=2, border_color=2, emoji_id="")

    # 2. Day-by-Day Itinerary: Overview Route Map + Native Stop List with Per-Stop Preview Photos & Real XHS Links
    map_entries = _collect_route_map_images(trip, prefer_posters=False)
    if not map_entries:
        map_entries = _collect_route_map_images(trip, prefer_posters=True)
    map_by_day: dict[int, dict[str, Any]] = {}
    for entry in map_entries:
        d_idx = int(entry.get("day_index") or 1)
        if d_idx not in map_by_day:
            map_by_day[d_idx] = entry

    stop_meta_lookup: dict[tuple[int, int], dict[str, Any]] = {}
    for sp in journal.get("stop_photos") or []:
        stop_meta_lookup[(int(sp.get("day_index") or 1), int(sp.get("seq") or 0))] = sp

    itinerary = trip.get("itinerary") or []
    if itinerary:
        _add_block(_doc_divider_block())
        _add_heading("每日漫游手账（导航与实拍笔记）", level=2)

        for idx, day in enumerate(itinerary, start=1):
            date_str = day.get("date", "")
            short_date = date_str[5:] if len(date_str) == 10 else date_str
            theme = day.get("theme", "")
            day_title = f"Day {idx}" + (f" · {short_date}" if short_date else "") + (f"｜{theme}" if theme else "")
            _add_block(_doc_divider_block())
            _add_heading(day_title, level=2)

            # Overview: embed this day's clean route map PNG right under the Day header
            day_map = map_by_day.get(idx)
            if day_map and day_map.get("png_path"):
                ops.append(
                    {
                        "kind": "image",
                        "day_index": idx,
                        "label": day_map.get("day_label") or day_title,
                        "png_path": day_map["png_path"],
                        "width": 640,
                        "align": 2,
                    }
                )
                embedded_map_count += 1

            visible_entries = [
                (orig_seq, it)
                for orig_seq, it in enumerate(day.get("items") or [], start=1)
                if not (is_booked and str(it.get("type") or "spot") in ("station", "airport", "train", "flight", "hotel"))
            ]
            for stop_idx, (orig_seq, item) in enumerate(visible_entries, start=1):
                t = format_item_time(item, style)
                title = str(item.get("title") or item.get("name") or "").strip()
                place = str(item.get("place") or "").strip()
                note = str(item.get("note") or "").strip()
                itype = str(item.get("type") or "spot")
                type_tag = _STOP_TYPE_TAGS.get(itype, "站点")

                # Clean editorial numbered sub-heading (indexed in Feishu TOC for 1-tap jump)
                heading_label = f"{stop_idx:02d} · {title}"
                if place and place != title and place not in title:
                    heading_label += f"（{place}）"
                _add_heading(heading_label, level=3)

                # Compact action bar: Time (if shown) ｜ Map Nav · Xiaohongshu (no redundant 漫游/食味 labels)
                meta_runs: list[dict[str, Any]] = []
                if t:
                    meta_runs.append(_doc_run(t, bold=True))

                nav_query = place or title
                sp = stop_meta_lookup.get((idx, orig_seq)) or {}
                if nav_query:
                    nav = build_stop_nav_links(
                        title or nav_query,
                        place=nav_query,
                        city=str(item.get("city") or dest),
                        lat=item.get("lat"),
                        lng=item.get("lng"),
                        coord_sys=str(item.get("coord_sys") or "wgs84"),
                        scope=scope,
                    )
                    nav_link_count += 1
                    if meta_runs:
                        meta_runs.append(_doc_run("  ｜  "))
                    meta_runs.append(_doc_run(nav["primary_label"], bold=True, link_url=nav["primary_url"]))
                    if itype not in ("station", "train", "airport", "flight"):
                        raw_xhs = str(
                            item.get("xhs_url")
                            or item.get("xhs_note_url")
                            or item.get("xiaohongshu_url")
                            or sp.get("xhs_url")
                            or ""
                        ).strip()
                        real_xhs_url = normalize_xhs_post_url(raw_xhs) if is_xiaohongshu_post_url(raw_xhs) else ""
                        if not real_xhs_url:
                            cached_post = resolve_stop_xhs_post(
                                title or nav_query,
                                place=place,
                                city=str(item.get("city") or dest),
                                allow_network=False,
                            )
                            if cached_post and is_xiaohongshu_post_url(cached_post.get("url", "")):
                                real_xhs_url = normalize_xhs_post_url(cached_post["url"])
                        if real_xhs_url:
                            xhs_post_link_count += 1
                            meta_runs.append(_doc_run(" · "))
                            meta_runs.append(_doc_run("小红书实拍", link_url=real_xhs_url))

                _add_block(_doc_text_block(meta_runs))

                if note:
                    _add_block(_doc_text_block([_doc_run(note)]))

                # Compact per-stop preview photo (proportional width<=360px, height<=260px, zero whitespace)
                if sp.get("photo_local_path") and Path(sp["photo_local_path"]).is_file():
                    ops.append(
                        {
                            "kind": "image",
                            "day_index": idx,
                            "label": title,
                            "png_path": sp["photo_local_path"],
                            "width": 360,
                            "max_height": 260,
                            "align": 1,
                        }
                    )
                    embedded_map_count += 1

            if day.get("plan_b"):
                _add_callout(
                    [
                        _doc_text_block(
                            [
                                _doc_run("雨天 / 闭馆室内备选：", bold=True),
                                _doc_run(str(day["plan_b"])),
                            ]
                        )
                    ],
                    background_color=2,
                    border_color=2,
                    emoji_id="",
                )

    # 3. Key Booking / Ticket-Release / Departure Reminders
    reminders = trip.get("reminders") or []
    if is_booked:
        reminders = [r for r in reminders if str(r.get("category") or "") != "booking"]
    if reminders:
        _add_block(_doc_divider_block())
        _add_heading("抢票、预约与出发提醒", level=2)
        rem_blocks: list[dict[str, Any]] = []
        for r in reminders:
            ts = str(r.get("start_time", ""))[5:16].replace("T", " ")
            clean_title = re.sub(r"^\[WayGo[^\]]*\]\s*", "", str(r.get("title", ""))).strip()
            desc_first = str(r.get("description") or "").splitlines()[0] if r.get("description") else ""
            runs = [_doc_run(f"{ts}  ", bold=True), _doc_run(clean_title, bold=True)]
            if desc_first:
                runs.append(_doc_run(f" — {desc_first}"))
            rem_blocks.append(_doc_bullet_block(runs))
        _add_callout(rem_blocks, background_color=1, border_color=1, emoji_id="")

    # 4. Transparent Price Comparison Summary (omit once transport & hotel are already booked)
    if comp["items"] and not is_booked:
        _add_block(_doc_divider_block())
        _add_heading("跨平台比价与预算摘要", level=2)
        summary_children: list[dict[str, Any]] = []
        hotel = comp.get("lowest_hotel")
        if hotel:
            summary_children.append(_doc_text_block([
                _doc_run("最低住宿报价：", bold=True),
                _doc_run(f"{hotel['label']}（{hotel['cash_display']}）"),
            ]))
        if cheapest and cheapest["mode"] != "hotel":
            summary_children.append(
                _doc_text_block(
                    [
                        _doc_run("最低真实落地价：", bold=True),
                        _doc_run(
                            f"{cheapest['label']}（¥{cheapest['true_cash_total']:.0f}，门到门 {cheapest['door_to_door_display']}）"
                        ),
                    ]
                )
            )
        if fastest and (not cheapest or fastest["label"] != cheapest["label"]):
            summary_children.append(
                _doc_text_block(
                    [
                        _doc_run("门到门最快：", bold=True),
                        _doc_run(
                            f"{fastest['label']}（{fastest['door_to_door_display']}，{fastest['cash_display']}）"
                        ),
                    ]
                )
            )
        for w in comp["warnings"]:
            summary_children.append(_doc_text_block([_doc_run("提示：", bold=True), _doc_run(w)]))
        if summary_children:
            _add_callout(summary_children, background_color=4, border_color=4, emoji_id="")

        for it in comp["items"]:
            _add_block(
                _doc_bullet_block(
                    [
                        _doc_run(f"{it['label']}（{it['platform'] or '-'} / {it['mode']}）：", bold=True),
                        _doc_run(
                            f"裸价 ¥{it['base_fare']:.2f} ｜ 隐性现金 {it['hidden_cash_display']}"
                            + (f" ｜ 优惠 ¥{it['discount_total']:.2f}" if it["discount_total"] else "")
                            + f" ｜ 落地总额 {it['cash_display']} ｜ 门到门 {it['door_to_door_display']}"
                        ),
                    ]
                )
            )

    # 5. Interactive Packing Checklist (Native Feishu Todo Checkboxes!)
    checklist = trip.get("packing_checklist") or {}
    if checklist:
        _add_block(_doc_divider_block())
        _add_heading("行前打包与证件清单（手机可直接勾选）", level=2)
        for group, items in checklist.items():
            _add_heading(str(group), level=3)
            for it in items:
                label = str(it.get("item", "")).strip()
                if not label:
                    continue
                _add_block(_doc_todo_block([_doc_run(label)], done=bool(it.get("done"))))

    # Capture normalized plain-text lines written by WayGo before the user-notes section
    # so pull_user_edits_from_doc() can detect any inline edits the user made anywhere in the doc.
    written_text_lines = sorted(
        {
            txt
            for op in ops
            if op["kind"] == "block" and op["block"].get("block_type") in (2, 12, 13, 15)
            for txt in [_extract_block_plain_text(op["block"])]
            if txt
        }
    )

    # 6. Dedicated User Notes Section (Always Preserved Across Refreshes!)
    _add_block(_doc_divider_block())
    _add_heading(_USER_NOTES_HEADING, level=2)
    _add_block(_doc_text_block([_doc_run(_USER_NOTES_HINT, italic=True)]))
    user_notes = ((trip.get("feishu_sync") or {}).get("user_doc_notes") or [])
    for note in user_notes:
        text = str(note or "").strip()
        if text:
            _add_block(_doc_bullet_block([_doc_run(text)]))

    flat_block_count = sum(
        len(op.get("children") or []) if op["kind"] == "callout" else 1
        for op in ops
    )
    return {
        "format": "mobile_rich_handbook",
        "ops": ops,
        "written_text_lines": written_text_lines,
        "stats": {
            "block_count": flat_block_count,
            "callout_count": callout_count,
            "todo_count": todo_count,
            "nav_link_count": nav_link_count,
            "xhs_post_link_count": xhs_post_link_count,
            "embedded_map_count": embedded_map_count,
            "headings": headings,
        },
    }


_USER_NOTES_HEADING = "我的随手记（修改行程时自动保留）"
_USER_NOTES_HINT = "可在此自由记录改动想法、备忘或打卡心得；下次 WayGo 更新行程时，你在上方勾选的打包清单状态和这里的笔记都会自动保留。"
_LEGACY_USER_NOTES_HINTS = {
    _USER_NOTES_HINT,
    "💬 可在此自由记录改动想法、备忘或打卡心得；下次 WayGo 更新行程时，你在上方勾选的打包清单状态和这里的笔记都会自动保留。",
}
_BLOCK_TEXT_FIELD_BY_TYPE: dict[int, str] = {
    2: "text",
    3: "heading1",
    4: "heading2",
    5: "heading3",
    6: "heading4",
    7: "heading5",
    8: "heading6",
    9: "heading7",
    10: "heading8",
    11: "heading9",
    12: "bullet",
    13: "ordered",
    15: "quote",
    17: "todo",
}


def _extract_block_plain_text(block: dict[str, Any]) -> str:
    """Extract normalized plain text from a Feishu Docx v1 block dict."""
    if not isinstance(block, dict):
        return ""
    btype = block.get("block_type")
    field = _BLOCK_TEXT_FIELD_BY_TYPE.get(btype) if isinstance(btype, int) else None
    container = block.get(field) if field else None
    if not isinstance(container, dict):
        return ""
    parts: list[str] = []
    for el in container.get("elements") or []:
        if not isinstance(el, dict):
            continue
        tr = el.get("text_run")
        if isinstance(tr, dict) and tr.get("content"):
            parts.append(str(tr["content"]))
    return "".join(parts).strip()


def pull_user_edits_from_doc(
    client: FeishuClient,
    doc_id: str,
    trip: dict[str, Any],
) -> dict[str, Any]:
    """Pull user edits (Todo checkboxes, custom notes, inline additions) from Feishu Doc before refreshing.

    Ensures user changes made on mobile/desktop Feishu are persisted back into local `trip.json`
    and never wiped when WayGo updates the itinerary:
    1. All `todo` (block_type=17) checked/unchecked states sync bidirectionally into `trip["packing_checklist"]`.
       Brand-new Todo items added by the user are appended under `"我的补充清单"`.
    2. All lines under `📝 我的随手记` sync verbatim into `trip["feishu_sync"]["user_doc_notes"]`.
    3. Any text/bullet lines the user edited or added elsewhere in the doc (compared against
       `feishu_sync["last_written_doc_lines"]`) are safely captured into `user_doc_notes` with context.
    """
    summary: dict[str, Any] = {
        "pulled": False,
        "todos_updated": 0,
        "todos_added": 0,
        "notes_preserved": 0,
        "inline_edits_captured": 0,
    }
    if not doc_id:
        return summary

    try:
        blocks = client.list_doc_children(doc_id)
    except FeishuError as exc:
        summary["warning"] = f"未能回读飞书文档已有勾选/笔记（将继续更新）：{exc}"
        return summary

    summary["pulled"] = True
    sync_state = trip.setdefault("feishu_sync", {})
    checklist = trip.setdefault("packing_checklist", {})

    # Build lookup of existing packing checklist items by stripped label
    item_lookup: dict[str, list[dict[str, Any]]] = {}
    for group_items in checklist.values():
        if not isinstance(group_items, list):
            continue
        for it in group_items:
            if isinstance(it, dict):
                lbl = str(it.get("item") or "").strip()
                if lbl:
                    item_lookup.setdefault(lbl, []).append(it)

    seen_notes_section = False
    section_notes: list[str] = []
    inline_edits: list[str] = []
    current_heading = ""
    known_written = set(sync_state.get("last_written_doc_lines") or [])

    for blk in blocks:
        if not isinstance(blk, dict):
            continue
        btype = blk.get("block_type")
        txt = _extract_block_plain_text(blk)

        # Heading blocks (heading1..heading9 => block_type 3..11)
        if isinstance(btype, int) and 3 <= btype <= 11:
            if "我的随手记" in txt:
                seen_notes_section = True
            elif seen_notes_section and btype <= 4:
                seen_notes_section = False
            current_heading = txt
            continue

        # Native Todo blocks (block_type == 17)
        if btype == 17:
            if not txt:
                continue
            done_val = bool(((blk.get("todo") or {}).get("style") or {}).get("done"))
            matched = item_lookup.get(txt)
            if matched:
                for it in matched:
                    if bool(it.get("done")) != done_val:
                        it["done"] = done_val
                        summary["todos_updated"] += 1
            else:
                extra_bucket = checklist.setdefault("我的补充清单", [])
                new_entry = {"item": txt, "done": done_val}
                extra_bucket.append(new_entry)
                item_lookup.setdefault(txt, []).append(new_entry)
                summary["todos_added"] += 1
            continue

        # Text / bullet / ordered / quote blocks
        if btype in (2, 12, 13, 15):
            if not txt or txt in _LEGACY_USER_NOTES_HINTS:
                continue
            if seen_notes_section:
                section_notes.append(txt)
            elif known_written and txt not in known_written:
                prefix = f"[{current_heading}] " if current_heading else ""
                inline_edits.append(f"{prefix}{txt}")

    existing_notes = list(sync_state.get("user_doc_notes") or [])
    merged_notes = section_notes if seen_notes_section else existing_notes
    for ed in inline_edits:
        if ed not in merged_notes:
            merged_notes.append(ed)
            summary["inline_edits_captured"] += 1

    sync_state["user_doc_notes"] = merged_notes
    summary["notes_preserved"] = len(merged_notes)
    return summary


def _build_card_day_digest(trip: dict[str, Any], max_days: int = 5) -> list[str]:
    """Build compact per-day route chains for mobile Feishu card skimming."""
    lines: list[str] = []
    itinerary = trip.get("itinerary") or []
    for idx, day in enumerate(itinerary[:max_days], start=1):
        stops = [str(it.get("title") or it.get("name") or "").strip() for it in (day.get("items") or [])]
        stops = [s for s in stops if s]
        if not stops:
            continue
        date_short = str(day.get("date", ""))[5:] if len(str(day.get("date", ""))) >= 10 else str(day.get("date", ""))
        chain = " → ".join(stops[:5]) + (" …" if len(stops) > 5 else "")
        head = f"Day {idx}" + (f" ({date_short})" if date_short else "")
        lines.append(f"- **{head}**：{chain}")
    if len(itinerary) > max_days:
        lines.append(f"- … 其余 {len(itinerary) - max_days} 天详见手机行程手账")
    return lines


def build_trip_card(
    trip: dict[str, Any],
    extra_note: str = "",
    image_key: str = "",
    image_keys: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build a mobile-first Feishu interactive card linking straight to the rich travel handbook."""
    comparison = compare_quotes(current_quotes(trip))
    cheapest = comparison.get("lowest_true_cash")
    fastest = comparison.get("fastest_door_to_door")
    sync = trip.get("feishu_sync") or {}

    comp_key = str(trip.get("companion", "solo"))
    comp_zh = _COMPANION_LABELS.get(comp_key, comp_key)
    hotel_anchor = _extract_hotel_anchor(trip)

    summary_lines = [
        f"**路线**：{trip.get('origin', '-')} → {trip.get('destination', '-')}（{'境内' if trip.get('scope') == 'domestic' else '境外'} · {_trip_day_count(trip)} 天）",
        f"**日期**：{trip.get('start_date', '-')} 至 {trip.get('end_date', '-')}",
        f"**同行与预算**：{comp_zh}｜成员 {', '.join(trip.get('travelers') or ['我'])}"
        + (f"｜总预算 ¥{trip['budget_cny']:.0f}" if trip.get("budget_cny") else ""),
    ]
    budget_note = selected_budget(trip)
    if budget_note:
        summary_lines.append(budget_note)
    if hotel_anchor:
        summary_lines.append(f"**住宿锚点**：{hotel_anchor}")
    if cheapest and cheapest["mode"] != "hotel":
        summary_lines.append(
            f"**已核算方案中的最低落地价**：{cheapest['label']}（{cheapest['cash_display']}，门到门 {cheapest['door_to_door_display']}）"
        )
    base = comparison.get("lowest_base_fare")
    if base and base["true_cash_total"] is None:
        summary_lines.append(f"**最低票面价**：{base['label']}（¥{base['base_fare']:g}，{base['cash_display']}）")
    hotel = comparison.get("lowest_hotel")
    if hotel:
        summary_lines.append(f"**最低住宿报价**：{hotel['label']}（{hotel['cash_display']}）")
    if fastest and (not cheapest or fastest["label"] != cheapest["label"]):
        summary_lines.append(
            f"**门到门最快**：{fastest['label']}（{fastest['door_to_door_display']}，{fastest['cash_display']}）"
        )

    day_digest = _build_card_day_digest(trip)
    if day_digest:
        summary_lines.append("\n**🗓️ 每日路线速览**：")
        summary_lines.extend(day_digest)

    upcoming = (trip.get("reminders") or [])[:5]
    if upcoming:
        summary_lines.append("\n**⏰ 近期关键节点**：")
        for r in upcoming:
            summary_lines.append(f"- `{r['start_time'][:16].replace('T', ' ')}` {r['title']}")

    if extra_note:
        summary_lines.append(f"\n**📌 动态提醒**：\n{extra_note}")

    elements: list[dict[str, Any]] = [
        {"tag": "markdown", "content": "\n".join(summary_lines)},
    ]

    # Prominent mobile-friendly action buttons (open directly in Feishu mobile app!)
    actions: list[dict[str, Any]] = []
    if sync.get("doc_url"):
        actions.append(
            {
                "tag": "button",
                "text": {"tag": "plain_text", "content": "📱 打开手机行程手账"},
                "type": "primary",
                "multi_url": {
                    "url": sync["doc_url"],
                    "pc_url": "",
                    "android_url": "",
                    "ios_url": "",
                },
            }
        )
    if sync.get("bitable_url"):
        actions.append(
            {
                "tag": "button",
                "text": {"tag": "plain_text", "content": "📊 比价与行程多维表"},
                "type": "default",
                "multi_url": {
                    "url": sync["bitable_url"],
                    "pc_url": "",
                    "android_url": "",
                    "ios_url": "",
                },
            }
        )
    if actions:
        elements.append({"tag": "hr"})
        elements.append({"tag": "action", "actions": actions})

    key_entries = list(image_keys or [])
    if not key_entries and image_key:
        key_entries = [{"day_label": f"{trip.get('title', trip['trip_id'])} 漫游手账海报", "image_key": image_key}]
    if key_entries:
        elements.append({"tag": "hr"})
    for entry in key_entries:
        ikey = entry.get("image_key", "")
        if not ikey:
            continue
        label = entry.get("day_label") or f"Day {entry.get('day_index', 1)} 漫游手账"
        if len(key_entries) > 1:
            elements.append({"tag": "markdown", "content": f"**✨ {label}**"})
        elements.append(
            {
                "tag": "img",
                "img_key": ikey,
                "alt": {"tag": "plain_text", "content": label},
            }
        )

    elements.append(
        {
            "tag": "note",
            "elements": [
                {
                    "tag": "plain_text",
                    "content": "✨ 实拍景点美食手账海报可长按存手机相册；点上方按钮直达导航、小红书实拍与行前勾选清单",
                }
            ],
        }
    )

    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "title": {"tag": "plain_text", "content": f"WayGo 漫游手账｜{trip.get('title', trip['trip_id'])}"},
            "template": "orange",
        },
        "elements": elements,
    }


def build_doc_lines(trip: dict[str, Any], planning_style: str | None = None) -> list[str]:
    """Build structured sections for the Feishu Cloud Doc."""
    style = resolve_planning_style(trip=trip, override=planning_style)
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
                f"裸价 ¥{it['base_fare']:.2f} ｜ 隐性现金 {it['hidden_cash_display']} ｜ 优惠 ¥{it['discount_total']:.2f} "
                f"｜ 落地总额 {it['cash_display']} ｜ 门到门耗时 {it['door_to_door_display']}"
            )
        for w in comp["warnings"]:
            lines.append(f"提示：{w}")

    if trip.get("itinerary"):
        lines.append("## 每日动线与雨天 Plan B")
        for idx, day in enumerate(trip["itinerary"], start=1):
            lines.append(f"### Day {idx} ({day.get('date', '')}) {day.get('theme', '')}")
            for stop_idx, item in enumerate(day.get("items", []), start=1):
                t = format_item_time(item, style)
                title = item.get("title", "")
                note = item.get("note", "")
                suffix = f"（{note}）" if note else ""
                if style == "p":
                    prefix = f"{stop_idx}. " + (f"{t} " if t else "")
                    lines.append(f"{prefix}{title}{suffix}")
                else:
                    prefix = f"- {t} " if t else "- "
                    lines.append(f"{prefix}{title}{suffix}")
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
    """Prepare structured Bitable tables (Quotes and Daily Itinerary)."""
    comp = compare_quotes(current_quotes(trip))
    itinerary_records: list[dict[str, Any]] = []
    for d_idx, day in enumerate(trip.get("itinerary") or [], start=1):
        day_label = f"Day {d_idx}"
        day_date = day.get("date", "")
        day_plan_b = day.get("plan_b", "")
        for item in day.get("items") or []:
            itinerary_records.append(
                {
                    "天数": day_label,
                    "日期": day_date,
                    "时间": item.get("time", ""),
                    "类型": item.get("type", "spot"),
                    "站点": item.get("title") or item.get("name") or "",
                    "地点": item.get("place", ""),
                    "备注": item.get("note", ""),
                    "当日雨天备选": day_plan_b,
                }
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
                        **({"硬性隐性现金": it["hidden_cash_total"], "真实落地总现金": it["true_cash_total"]}
                           if it["true_cash_total"] is not None else {}),
                        "门到门耗时": it["door_to_door_display"],
                        "退改与备注": " / ".join(x for x in (
                            it["refund_policy"], it["notes"], it["cash_display"] if it["true_cash_total"] is None else ""
                        ) if x),
                    }
                    for it in comp["items"]
                ],
            },
            "itinerary": {
                "name": "每日行程与备选表",
                "fields": [
                    {"field_name": "天数", "type": 1},
                    {"field_name": "日期", "type": 1},
                    {"field_name": "时间", "type": 1},
                    {"field_name": "类型", "type": 1},
                    {"field_name": "站点", "type": 1},
                    {"field_name": "地点", "type": 1},
                    {"field_name": "备注", "type": 1},
                    {"field_name": "当日雨天备选", "type": 1},
                ],
                "records": itinerary_records,
            },
        },
    }


def _reminder_fingerprint(reminder: dict[str, Any]) -> str:
    payload = json.dumps(
        {
            "title": reminder.get("title", ""),
            "start_time": reminder.get("start_time", ""),
            "end_time": reminder.get("end_time", ""),
            "description": reminder.get("description", ""),
            "alert_before_min": int(reminder.get("alert_before_min", 15)),
        },
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()[:16]


def _day_fingerprint(day: dict[str, Any]) -> str:
    payload = json.dumps(day, sort_keys=True, ensure_ascii=False)
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()[:16]


def compute_trip_day_hashes(trip: dict[str, Any]) -> dict[str, str]:
    """Return `{str(day_index): sha1}` fingerprints for every day in the trip itinerary."""
    out: dict[str, str] = {}
    for idx, day in enumerate(trip.get("itinerary") or [], start=1):
        out[str(idx)] = _day_fingerprint(day)
    return out


def detect_changed_days(trip: dict[str, Any], sync_state: dict[str, Any] | None = None) -> list[int]:
    """Return 1-based day indices that changed since the last Feishu push (or all days on first push)."""
    state = sync_state if sync_state is not None else (trip.get("feishu_sync") or {})
    prev_hashes: dict[str, str] = dict(state.get("sent_day_hashes") or {})
    cur_hashes = compute_trip_day_hashes(trip)
    if not prev_hashes:
        return [int(k) for k in sorted(cur_hashes.keys(), key=int)]
    changed = [int(k) for k in sorted(cur_hashes.keys(), key=int) if prev_hashes.get(k) != cur_hashes[k]]
    return changed


def select_incremental_day_images(
    trip: dict[str, Any],
    images: list[dict[str, Any]],
    *,
    day_filter: list[int] | None = None,
    all_days: bool = False,
) -> tuple[list[dict[str, Any]], list[int], bool]:
    """Filter per-day poster/map entries to ONLY changed days on subsequent pushes.

    Returns `(selected_entries, selected_day_indices, is_incremental_subset)`.
    """
    if not images:
        return [], [], False
    if day_filter:
        wanted = set(int(d) for d in day_filter)
        sel = [e for e in images if int(e.get("day_index") or 1) in wanted]
        return sel, sorted(wanted), True
    if all_days:
        return list(images), [int(e.get("day_index") or i) for i, e in enumerate(images, start=1)], False

    sync_state = trip.get("feishu_sync") or {}
    if not sync_state.get("sent_day_hashes"):
        return list(images), [int(e.get("day_index") or i) for i, e in enumerate(images, start=1)], False

    changed = detect_changed_days(trip, sync_state)
    wanted = set(changed)
    sel = [e for e in images if int(e.get("day_index") or 1) in wanted]
    return sel, changed, True


def record_sent_day_hashes(trip: dict[str, Any], sent_day_indices: list[int] | None = None) -> None:
    """Persist fingerprints for days whose posters/maps have been pushed to Feishu."""
    cur_hashes = compute_trip_day_hashes(trip)
    sync_state = trip.setdefault("feishu_sync", {})
    sent_hashes = dict(sync_state.get("sent_day_hashes") or {})
    if sent_day_indices is None:
        sent_hashes.update(cur_hashes)
    else:
        for d in sent_day_indices:
            k = str(int(d))
            if k in cur_hashes:
                sent_hashes[k] = cur_hashes[k]
    sync_state["sent_day_hashes"] = sent_hashes


def build_sync_plan(
    trip: dict[str, Any],
    targets: list[str],
    extra_note: str = "",
    *,
    day_filter: list[int] | None = None,
    all_days: bool = False,
) -> dict[str, Any]:
    """Generate a complete Dry-run preview before touching Feishu APIs."""
    sync_state = trip.get("feishu_sync") or {}
    existing_events = sync_state.get("calendar_events") or {}
    existing_hashes = sync_state.get("calendar_event_hashes") or {}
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
            cur_h = _reminder_fingerprint(r)
            if ex_id and existing_hashes.get(r["key"]) == cur_h:
                op = "unchanged"
            elif ex_id:
                op = "update"
            else:
                op = "create"
            cal_actions.append(
                {
                    "op": op,
                    "key": r["key"],
                    "event_id": ex_id or "(new)",
                    "start_time": r["start_time"],
                    "title": r["title"],
                    "alert_before_min": r.get("alert_before_min", 15),
                }
            )
        plan["actions"]["calendar"] = {
            "count": len(cal_actions),
            "pending_changes": sum(1 for a in cal_actions if a["op"] != "unchanged"),
            "events": cal_actions,
        }

    if "doc" in targets:
        doc_spec = build_rich_doc_spec(trip)
        st = doc_spec["stats"]
        plan["actions"]["doc"] = {
            "op": "update_existing" if sync_state.get("doc_id") else "create_new",
            "format": doc_spec["format"],
            "doc_id": sync_state.get("doc_id") or "(new)",
            "block_count": st["block_count"],
            "callout_count": st["callout_count"],
            "todo_count": st["todo_count"],
            "nav_link_count": st["nav_link_count"],
            "xhs_post_link_count": st["xhs_post_link_count"],
            "embedded_map_count": st["embedded_map_count"],
            "preview_headings": st["headings"],
        }

    if "bitable" in targets:
        bt = build_bitable_payload(trip)
        plan["actions"]["bitable"] = {
            "op": "reuse_existing" if sync_state.get("bitable_app_token") else "create_new",
            "app_token": sync_state.get("bitable_app_token") or "(new)",
            "tables": {k: {"name": v["name"], "row_count": len(v["records"])} for k, v in bt["tables"].items()},
        }

    if "card" in targets:
        all_entries = _collect_route_map_images(trip)
        sel_entries, sel_days, is_inc = select_incremental_day_images(
            trip, all_entries, day_filter=day_filter, all_days=all_days
        )
        plan["actions"]["card"] = {
            "op": "send_message",
            "includes_route_map_image": bool(sel_entries),
            "route_map_count": len(sel_entries),
            "selected_days": sel_days,
            "incremental_only": is_inc,
            "card_preview": build_trip_card(trip, extra_note=extra_note),
        }

    if "map" in targets:
        all_entries = _collect_route_map_images(trip)
        sel_entries, sel_days, is_inc = select_incremental_day_images(
            trip, all_entries, day_filter=day_filter, all_days=all_days
        )
        plan["actions"]["map"] = {
            "op": "upload_and_send_changed_days" if is_inc else "upload_and_send_daily_images",
            "count": len(sel_entries),
            "selected_days": sel_days,
            "incremental_only": is_inc,
            "days": [
                {
                    "day_index": e["day_index"],
                    "day_label": e["day_label"],
                    "png_path": e["png_path"],
                    "ready": Path(e["png_path"]).is_file(),
                }
                for e in sel_entries
            ],
            "png_path": sel_entries[0]["png_path"] if sel_entries else "",
            "ready": bool(sel_entries) and all(Path(e["png_path"]).is_file() for e in sel_entries),
        }

    return plan


def sync_trip_to_feishu(
    trip: dict[str, Any],
    feishu_cfg: dict[str, Any],
    targets: list[str],
    dry_run: bool = True,
    extra_note: str = "",
    *,
    day_filter: list[int] | None = None,
    all_days: bool = False,
) -> dict[str, Any]:
    """Execute dry-run or live idempotent incremental sync to Feishu Calendar / Doc / Bitable / Card / Map / ICS."""
    if dry_run:
        return build_sync_plan(trip, targets=targets, extra_note=extra_note, day_filter=day_filter, all_days=all_days)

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
            "calendar_event_hashes": {},
            "sent_day_hashes": {},
            "doc_id": "",
            "doc_url": "",
            "bitable_app_token": "",
            "bitable_url": "",
            "bitable_tables": {},
            "last_synced_at": "",
        },
    )
    sync_state.setdefault("calendar_event_hashes", {})
    sync_state.setdefault("sent_day_hashes", {})
    results: dict[str, Any] = {"trip_id": trip["trip_id"], "dry_run": False, "synced": {}}

    if "calendar" in targets:
        cal_id = feishu_cfg.get("calendar_id") or "primary"
        chat_id = str(feishu_cfg.get("chat_id") or "").strip()
        recv_type = str(feishu_cfg.get("receive_id_type") or "chat_id").strip()
        attendee_list: list[dict[str, Any]] = []
        attendee_uid_type = "open_id"
        if chat_id:
            if recv_type == "open_id" or chat_id.startswith("ou_"):
                attendee_list = [{"type": "user", "user_id": chat_id}]
                attendee_uid_type = "open_id"
            elif recv_type == "user_id":
                attendee_list = [{"type": "user", "user_id": chat_id}]
                attendee_uid_type = "user_id"
            elif recv_type == "chat_id" or chat_id.startswith("oc_"):
                attendee_list = [{"type": "chat", "chat_id": chat_id}]

        created = updated = unchanged = invited = 0
        attendee_warnings: list[str] = []
        try:
            for r in trip.get("reminders") or []:
                ex_id = sync_state["calendar_events"].get(r["key"], "")
                cur_h = _reminder_fingerprint(r)
                if ex_id and sync_state["calendar_event_hashes"].get(r["key"]) == cur_h:
                    unchanged += 1
                    continue
                ev_id = client.upsert_calendar_event(cal_id, r, existing_event_id=ex_id)
                if ev_id:
                    sync_state["calendar_events"][r["key"]] = ev_id
                    sync_state["calendar_event_hashes"][r["key"]] = cur_h
                    if attendee_list and not ex_id:
                        try:
                            client.add_calendar_event_attendees(
                                cal_id,
                                ev_id,
                                attendee_list,
                                user_id_type=attendee_uid_type,
                                need_notification=True,
                            )
                            invited += 1
                        except FeishuError as att_exc:
                            attendee_warnings.append(f"{r['key']}: {att_exc}")
                if ex_id:
                    updated += 1
                else:
                    created += 1
            cal_res: dict[str, Any] = {
                "calendar_id": cal_id,
                "created": created,
                "updated": updated,
                "unchanged": unchanged,
                "invited": invited,
            }
            if attendee_warnings:
                cal_res["attendee_warnings"] = attendee_warnings
            results["synced"]["calendar"] = cal_res
        except FeishuError as exc:
            if len(targets) == 1:
                raise
            results["synced"]["calendar"] = {
                "ok": False,
                "skipped": True,
                "calendar_id": cal_id,
                "warning": f"飞书日历写入跳过（其余模块继续同步）：{exc}",
            }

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
        bt_perm_res: dict[str, Any] = {"granted": bool(sync_state.get("bitable_permission_granted_for"))}
        target_rid = str(feishu_cfg.get("chat_id") or "").strip()
        target_rtype = str(feishu_cfg.get("receive_id_type") or "chat_id").strip()
        if app_token and target_rid and sync_state.get("bitable_permission_granted_for") != target_rid:
            try:
                bt_perm_res = client.grant_doc_permission(app_token, "bitable", target_rid, target_rtype)
                if bt_perm_res.get("granted"):
                    sync_state["bitable_permission_granted_for"] = target_rid
            except FeishuError as exc:
                console = "https://open.larksuite.com" if "larksuite" in client.base_url else "https://open.feishu.cn"
                bt_perm_res = {
                    "granted": False,
                    "warning": (
                        f"未能自动授予多维表格编辑权限（需开通 docs:permission.member:create）："
                        f"{console}/app/{app_id}/auth?q=docs:permission.member:create&op_from=openapi&token_type=tenant"
                        f" （{exc}）"
                    ),
                }
        results["synced"]["bitable"] = {
            "app_token": app_token,
            "url": app_url,
            "tables": table_summary,
            "permission": bt_perm_res,
        }

    if "doc" in targets:
        doc_id = sync_state.get("doc_id", "")
        doc_url = sync_state.get("doc_url", "")
        existed = bool(doc_id)
        pulled_edits: dict[str, Any] = {}
        if existed:
            pulled_edits = pull_user_edits_from_doc(client, doc_id, trip)
        if not doc_id:
            doc_id, doc_url = client.create_document(
                f"WayGo手机行程手账｜{trip.get('title', trip['trip_id'])}",
                folder_token=feishu_cfg.get("folder_token", ""),
            )
            sync_state["doc_id"] = doc_id
            sync_state["doc_url"] = doc_url
        doc_spec = build_rich_doc_spec(trip, bitable_url=sync_state.get("bitable_url", ""))
        write_res = client.write_rich_doc(doc_id, doc_spec, replace_existing=existed)
        sync_state["last_written_doc_lines"] = doc_spec.get("written_text_lines") or []

        doc_perm_res: dict[str, Any] = {"granted": bool(sync_state.get("doc_permission_granted_for"))}
        target_rid = str(feishu_cfg.get("chat_id") or "").strip()
        target_rtype = str(feishu_cfg.get("receive_id_type") or "chat_id").strip()
        if doc_id and target_rid and sync_state.get("doc_permission_granted_for") != target_rid:
            try:
                doc_perm_res = client.grant_doc_permission(doc_id, "docx", target_rid, target_rtype)
                if doc_perm_res.get("granted"):
                    sync_state["doc_permission_granted_for"] = target_rid
            except FeishuError as exc:
                console = "https://open.larksuite.com" if "larksuite" in client.base_url else "https://open.feishu.cn"
                doc_perm_res = {
                    "granted": False,
                    "warning": (
                        f"未能自动授予云文档编辑权限（需开通 docs:permission.member:create）："
                        f"{console}/app/{app_id}/auth?q=docs:permission.member:create&op_from=openapi&token_type=tenant"
                        f" （{exc}）"
                    ),
                }
        doc_out: dict[str, Any] = {
            "doc_id": doc_id,
            "doc_url": doc_url,
            "format": doc_spec["format"],
            **write_res,
            "permission": doc_perm_res,
        }
        if pulled_edits:
            doc_out["user_edits_synced"] = pulled_edits
        results["synced"]["doc"] = doc_out

    uploaded_map_keys: list[dict[str, Any]] = []
    all_map_entries = [e for e in _collect_route_map_images(trip) if Path(e["png_path"]).is_file()]
    selected_entries, selected_days, is_incremental_days = select_incremental_day_images(
        trip, all_map_entries, day_filter=day_filter, all_days=all_days
    )
    if ("map" in targets or "card" in targets) and selected_entries:
        try:
            for entry in selected_entries:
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
        if not all_map_entries:
            raise FeishuError("尚未生成行程动线地图 PNG，请先运行 `waygo.py map --trip <trip_id>`。")
        if not uploaded_map_keys and is_incremental_days:
            results["synced"]["map"] = {
                "count": 0,
                "sent": [],
                "skipped_unchanged": True,
                "message": "各天行程均未变动，已跳过重复发送海报/地图（如需强制全量重发请加 --all-days）。",
                "receive_id": chat_id,
            }
        else:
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
            record_sent_day_hashes(trip, [int(e["day_index"]) for e in sent_maps])
            results["synced"]["map"] = {
                "count": len(sent_maps),
                "sent": sent_maps,
                "incremental_only": is_incremental_days,
                "image_key": sent_maps[0]["image_key"],
                "message_id": sent_maps[0]["message_id"],
                "receive_id": chat_id,
            }

    if "card" in targets:
        chat_id = feishu_cfg.get("chat_id", "")
        if not chat_id:
            raise FeishuError("发送飞书卡片需要配置 FEISHU_CHAT_ID（或 receive_id）。")
        card_note = extra_note
        if is_incremental_days and selected_days and not card_note:
            day_str = "、".join(f"Day {d}" for d in selected_days)
            card_note = f"✨ 仅推送本次有变动的行程：{day_str}（其余未改动天数不重复刷屏）。"
        card = build_trip_card(trip, extra_note=card_note, image_keys=uploaded_map_keys)
        resp = client.send_card(chat_id, feishu_cfg.get("receive_id_type", "chat_id"), card)
        if uploaded_map_keys:
            record_sent_day_hashes(trip, [int(e["day_index"]) for e in uploaded_map_keys])
        results["synced"]["card"] = {
            "message_id": resp.get("message_id", ""),
            "receive_id": chat_id,
            "with_map_image": bool(uploaded_map_keys),
            "map_image_count": len(uploaded_map_keys),
            "incremental_only": is_incremental_days,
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


def is_personal_feishu_dm_ready(feishu_cfg: dict[str, Any]) -> bool:
    """Return True when Feishu credentials are configured for the user's own private DM (`open_id`)."""
    app_id = str(feishu_cfg.get("app_id") or "").strip()
    app_secret = str(feishu_cfg.get("app_secret") or "").strip()
    chat_id = str(feishu_cfg.get("chat_id") or "").strip()
    recv_type = str(feishu_cfg.get("receive_id_type") or "").strip()
    return bool(app_id and app_secret and chat_id and recv_type == "open_id")


def auto_send_map_images_to_personal_dm(
    images: list[dict[str, Any] | str | Path],
    feishu_cfg: dict[str, Any],
) -> dict[str, Any] | None:
    """Automatically push generated daily route maps to the user's personal Feishu DM (`open_id`).

    Never sends to group chats (`chat_id`) without explicit confirmation, and degrades
    gracefully on API/permission errors so local map generation never fails.
    """
    if not images or not is_personal_feishu_dm_ready(feishu_cfg):
        return None
    try:
        res = send_map_images_to_feishu(images, feishu_cfg, dry_run=False)
        res["auto"] = True
        return res
    except FeishuError as exc:
        return {
            "ok": False,
            "auto": True,
            "skipped": True,
            "warning": f"自动发送动线图到飞书私聊跳过（本地地图已正常生成）：{exc}",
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
