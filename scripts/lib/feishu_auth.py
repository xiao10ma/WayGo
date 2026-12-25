"""Feishu/Lark official app registration (RFC 8628 Device Flow).

Uses Feishu's official endpoint `https://accounts.feishu.cn/oauth/v1/app/registration`
(and `https://accounts.larksuite.com/oauth/v1/app/registration` for international Lark)
with pure Python 3 stdlib — zero third-party packages required.

3-tier authorization priority (works seamlessly inside collapsed AI Agent TUIs):
1. Default: automatically open the Feishu official authorization page in the OS browser
   (1-click confirm if logged in, or Feishu's own official login QR code).
2. Fallback QR: generate a crisp standalone local SVG QR page (`feishu-qr.html`,
   auto-deleted after authorization) plus terminal QR for direct CLI runs.
3. Fallback URL: return the full `verification_uri_complete` and `user_code`.

Pre-fills all 14 fine-grained WayGo tenant scopes (`addons` + `createOnly=true`)
in a single authorization step so users get calendar, rich mobile docx handbook
(with inline route map upload, automatic edit/manage permission grant & in-place
updates), bitable, bot card & image upload ready out of the box with zero manual
Developer Console setup.

Security guarantee:
- `client_secret` returned by Feishu is written directly to ~/.config/waygo/config.json
  (mode 0600) and is NEVER printed or returned in plaintext to chat logs.
"""

from __future__ import annotations

import base64
import gzip
import html
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from pathlib import Path
from typing import Any

from .qrcode_gen import render_svg, render_terminal
from .storage import get_waygo_home, load_config, mask_secret, now_iso, save_config

ACCOUNTS_ORIGINS: dict[str, str] = {
    "feishu": "https://accounts.feishu.cn",
    "lark": "https://accounts.larksuite.com",
}

OPENAPI_ORIGINS: dict[str, str] = {
    "feishu": "https://open.feishu.cn",
    "lark": "https://open.larksuite.com",
}

DEFAULT_APP_NAME = "WayGo"
DEFAULT_APP_DESC = "WayGo Travel Copilot"

# Exact fine-grained tenant scopes accepted by Feishu PersonalAgent registration.
# `preset: True` automatically enables the Bot capability (`ability: {"bot": {}}`),
# card callbacks (`card.action.trigger`), and base bot messaging scopes on creation.
# (Note: legacy coarse scopes like `bitable:app`, `docx:document`, `calendar:calendar` are web-only)
WAYGO_FEISHU_ADDONS: dict[str, Any] = {
    "preset": True,
    "scopes": {
        "tenant": [
            "im:message:send_as_bot",
            "im:resource",
            "calendar:calendar:read",
            "calendar:calendar.event:create",
            "calendar:calendar.event:update",
            "calendar:calendar.event:delete",
            "docx:document:create",
            "docx:document:readonly",
            "docx:document:write_only",
            "docs:document.media:upload",
            "docs:permission.member:create",
            "base:app:create",
            "base:table:create",
            "base:record:create",
        ],
        "user": [],
    },
}


def _pending_file() -> Path:
    return get_waygo_home() / ".pending_feishu_auth.json"


def _qr_page_file() -> Path:
    return get_waygo_home() / "feishu-qr.html"


def _open_url_in_browser(url: str) -> tuple[bool, str]:
    """Open `url` in the OS default browser without blocking; gracefully skip on headless hosts."""
    if os.environ.get("WAYGO_NO_BROWSER") == "1":
        return False, "disabled"
    try:
        if sys.platform == "darwin":
            subprocess.Popen(["open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True, "macos_open"
        if sys.platform == "win32":
            os.startfile(url)  # type: ignore[attr-defined]
            return True, "windows_startfile"
        if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
            return False, "headless"
        xdg = shutil.which("xdg-open")
        if xdg:
            subprocess.Popen([xdg, url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True, "xdg_open"
        opened = webbrowser.open(url)
        return bool(opened), "webbrowser" if opened else "unavailable"
    except OSError as exc:
        return False, str(exc)


def _write_qr_page(verify_url: str, qr_target_url: str, user_code: str, expires_in_min: int) -> Path:
    """Write a crisp standalone local SVG QR fallback page (auto-deleted after auth completes)."""
    svg = render_svg(qr_target_url, border=4, ecc="L")
    safe_url = html.escape(verify_url, quote=True)
    safe_code = html.escape(user_code or "-")
    page_html = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>WayGo · 飞书一键授权</title>
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{
    font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", "Microsoft YaHei", sans-serif;
    background: linear-gradient(145deg, #faf5ee 0%, #f4ebe0 100%);
    color: #2f2520;
    min-height: 100vh;
    display: flex;
    align-items: center;
    justify-content: center;
    padding: 24px;
  }}
  .card {{
    background: #fffdf9;
    border: 1px solid #eadcc9;
    border-radius: 22px;
    padding: 30px 32px 26px;
    max-width: 420px;
    width: 100%;
    text-align: center;
    box-shadow: 0 18px 46px rgba(102, 66, 38, 0.12);
  }}
  .badge {{
    display: inline-block;
    background: #de755a;
    color: #fff;
    font-size: 12px;
    font-weight: 700;
    padding: 4px 12px;
    border-radius: 999px;
    margin-bottom: 12px;
  }}
  h1 {{ font-size: 20px; margin-bottom: 8px; }}
  .sub {{ font-size: 13px; color: #756256; line-height: 1.5; margin-bottom: 18px; }}
  .qr-box {{
    width: 280px;
    height: 280px;
    margin: 0 auto 16px;
    padding: 12px;
    background: #fff;
    border: 1px solid #ece0d1;
    border-radius: 16px;
    box-shadow: 0 6px 20px rgba(86, 56, 34, 0.08);
  }}
  .qr-box svg {{ width: 100%; height: 100%; display: block; }}
  .code-pill {{
    display: inline-block;
    background: #f8efe4;
    border: 1px solid #ecd8c2;
    color: #5c4132;
    font-size: 13px;
    font-weight: 700;
    padding: 6px 14px;
    border-radius: 999px;
    margin-bottom: 16px;
    letter-spacing: 0.04em;
  }}
  .btn {{
    display: block;
    width: 100%;
    background: #3370ff;
    color: #fff;
    text-decoration: none;
    font-size: 14px;
    font-weight: 700;
    padding: 12px 16px;
    border-radius: 12px;
    margin-bottom: 14px;
  }}
  .btn:hover {{ background: #245bdb; }}
  .note {{ font-size: 12px; color: #8c7a6e; line-height: 1.55; }}
</style>
</head>
<body>
  <div class="card">
    <div class="badge">✦ WayGo 飞书一键绑定</div>
    <h1>手机飞书扫一扫完成授权</h1>
    <p class="sub">已自动预填日历、云文档、多维表格与机器人发图权限，扫码确认后回到对话告知 AI 即可自动落盘。</p>
    <div class="qr-box">{svg}</div>
    <div class="code-pill">确认码：{safe_code} · 约 {expires_in_min} 分钟内有效</div>
    <a class="btn" href="{safe_url}">电脑已登录飞书？点此直接网页授权 →</a>
    <p class="note">凭证仅写入本机 600 权限配置文件（~/.config/waygo/config.json），授权完成后此临时页面自动删除。</p>
  </div>
</body>
</html>
"""
    path = _qr_page_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(page_html, encoding="utf-8")
    tmp.replace(path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return path


def encode_addons(addons: dict[str, Any]) -> str:
    """Encode Feishu registration addons matching `@larksuiteoapi/node-sdk` (gzip + base64url)."""
    raw = json.dumps(addons, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    compressed = gzip.compress(raw, compresslevel=9, mtime=0)
    return base64.urlsafe_b64encode(compressed).decode("ascii").rstrip("=")


def decorate_registration_url(
    base_verify_url: str,
    app_name: str = DEFAULT_APP_NAME,
) -> str:
    """Attach Feishu official SDK preset params (`from`, `source`, `tp`, `name`, `createOnly`, `addons`).

    Always pre-fills all 13 fine-grained WayGo tenant scopes so they are granted
    during the single QR scan with zero manual Developer Console clicks.
    """
    parsed = urllib.parse.urlsplit(base_verify_url)
    params = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    param_map = dict(params)
    param_map["from"] = "sdk"
    param_map["source"] = "waygo"
    param_map["tp"] = "sdk"
    if app_name:
        param_map["name"] = app_name
    param_map["createOnly"] = "true"
    param_map["addons"] = encode_addons(WAYGO_FEISHU_ADDONS)
    query = urllib.parse.urlencode(param_map)
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, query, parsed.fragment))


def _post_form(url: str, form: dict[str, str], timeout: int = 15) -> tuple[int, dict[str, Any]]:
    data = urllib.parse.urlencode(form).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": "WayGo-Skill/1.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            return resp.status, json.loads(body) if body else {}
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(body) if body else {}
        except json.JSONDecodeError:
            parsed = {"error": f"http_{exc.code}", "error_description": body[:300]}
        return exc.code, parsed
    except (urllib.error.URLError, TimeoutError) as exc:
        return 0, {"error": "network_error", "error_description": str(exc)}


def _save_pending(data: dict[str, Any]) -> Path:
    path = _pending_file()
    tmp = path.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
    tmp.replace(path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return path


def _load_pending() -> dict[str, Any] | None:
    path = _pending_file()
    if not path.exists():
        return None
    try:
        with path.open("r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, json.JSONDecodeError):
        return None


def _clear_pending() -> None:
    for path in (_pending_file(), _qr_page_file()):
        try:
            if path.exists():
                path.unlink()
        except OSError:
            pass


def begin_qr_registration(
    brand: str = "feishu",
    app_name: str = DEFAULT_APP_NAME,
    open_browser: bool = True,
) -> dict[str, Any]:
    """Start Feishu/Lark app registration (non-blocking) with 3-tier UX:

    1. Default (`open_browser=True`): automatically open the official Feishu
       authorization URL in the user's browser (1-click confirm or Feishu native QR).
    2. Fallback QR: write a crisp local SVG QR page (`feishu-qr.html`) + render
       terminal QR for direct CLI usage.
    3. Fallback URL: return `verification_uri_complete` and `user_code`.

    Pre-requests all 14 WayGo fine-grained scopes (calendar, rich docx + drive
    media upload + collaborator permission grant, base/bitable, bot message &
    image upload) right during authorization.
    """
    brand_key = "lark" if brand == "lark" else "feishu"
    origin = ACCOUNTS_ORIGINS[brand_key]
    endpoint = f"{origin}/oauth/v1/app/registration"

    # Step 1: init (verifies endpoint & supported methods)
    init_status, init_data = _post_form(endpoint, {"action": "init"})
    if init_status == 0:
        return {"ok": False, "error": "network_error", "message": init_data.get("error_description", "网络不可达")}

    # Step 2: begin
    status, data = _post_form(
        endpoint,
        {
            "action": "begin",
            "archetype": "PersonalAgent",
            "auth_method": "client_secret",
            "request_user_info": "open_id tenant_brand",
        },
    )
    device_code = data.get("device_code", "")
    raw_verify_url = data.get("verification_uri_complete") or data.get("verification_uri") or ""
    if not device_code or not raw_verify_url:
        return {
            "ok": False,
            "error": data.get("error", f"http_{status}"),
            "message": data.get("error_description") or "飞书注册接口未返回授权链接，请稍后重试或改用手动配置。",
        }

    verify_url = decorate_registration_url(
        raw_verify_url,
        app_name=app_name,
    )
    expires_in = int(data.get("expires_in") or data.get("expire_in") or 600)
    expires_min = max(1, round(expires_in / 60))
    interval = int(data.get("interval") or 5)
    user_code = data.get("user_code", "")

    qr_target_url = verify_url if len(verify_url) <= 450 else raw_verify_url
    qr_terminal = render_terminal(qr_target_url, border=2, invert=True, ecc="L")
    qr_page_path = _write_qr_page(verify_url, qr_target_url, user_code, expires_min)

    browser_opened = False
    browser_method = "skipped"
    if open_browser:
        browser_opened, browser_method = _open_url_in_browser(verify_url)

    _save_pending(
        {
            "brand": brand_key,
            "device_code": device_code,
            "user_code": user_code,
            "verification_uri_complete": verify_url,
            "qr_page_path": str(qr_page_path),
            "interval": interval,
            "expires_at": int(time.time()) + expires_in,
            "created_at": now_iso(),
        }
    )

    if browser_opened:
        next_step = (
            "已自动用默认浏览器打开飞书官方授权页（已一次性预填全部所需权限）；"
            "请提示用户直接在浏览器确认授权（未登录时飞书页自带扫码登录）。"
            "如用户更习惯直接手机扫码，可帮其打开本地高清二维码页 `qr_page_path`；"
            "如需附备用链接请用独立纯文本代码块展示避免折行断链，严禁模型手抄字符块二维码。"
            "用户确认后调用 `feishu-auth poll` 自动加密保存凭证。"
        )
    else:
        next_step = (
            "当前环境未能自动拉起浏览器（如远程无桌面环境）；"
            "请优先告知用户可在可见终端运行 `waygo.py feishu-auth qr` 扫码或打开 `qr_page_path`，"
            "其次用独立纯文本代码块展示备用链接 `verification_uri_complete` 与确认码 `user_code` 供手动打开。"
            "严禁模型手抄字符块二维码。用户确认后调用 `feishu-auth poll` 自动加密保存凭证。"
        )

    return {
        "ok": True,
        "brand": brand_key,
        "scopes_preloaded": True,
        "auth_priority": ["browser_page", "qr_code", "fallback_link"],
        "browser_opened": browser_opened,
        "browser_method": browser_method,
        "qr_page_path": str(qr_page_path),
        "user_code": user_code,
        "verification_uri_complete": verify_url,
        "qr_terminal": qr_terminal,
        "expires_in_minutes": expires_min,
        "interval": interval,
        "next_step": next_step,
    }


def _poll_once(brand_key: str, device_code: str) -> tuple[int, dict[str, Any]]:
    endpoint = f"{ACCOUNTS_ORIGINS[brand_key]}/oauth/v1/app/registration"
    return _post_form(endpoint, {"action": "poll", "device_code": device_code})


def inspect_feishu_bot_status(
    app_id: str,
    app_secret: str,
    base_url: str = "https://open.feishu.cn",
) -> dict[str, Any]:
    """Probe the newly/currently bound Feishu app to verify Bot activation & audit status.

    Detects the common enterprise/campus tenant trap where `PersonalAgent` creates
    v1.0.0 with Bot capability already attached (`ability: {"bot": {}}`), yet the
    tenant requires admin approval so `bot.activate_status` stays `0` (causing 234007).
    """
    origin = base_url.rstrip("/")
    console_origin = "https://open.larksuite.com" if "larksuite" in origin else "https://open.feishu.cn"
    result: dict[str, Any] = {
        "checked": False,
        "bot_enabled": False,
        "bot_activate_status": None,
        "pending_audit": False,
        "has_im_resource": False,
        "has_doc_media_upload": False,
        "has_doc_permission_grant": False,
        "developer_console_url": f"{console_origin}/app/{app_id}/version" if app_id else f"{console_origin}/app",
        "bot_settings_url": f"{console_origin}/app/{app_id}/bot" if app_id else f"{console_origin}/app",
        "hint": "",
    }
    if not app_id or not app_secret:
        result["hint"] = "尚未配置飞书凭证。"
        return result

    try:
        tok_req = urllib.request.Request(
            f"{origin}/open-apis/auth/v3/tenant_access_token/internal",
            data=json.dumps({"app_id": app_id, "app_secret": app_secret}).encode("utf-8"),
            headers={"Content-Type": "application/json; charset=utf-8"},
            method="POST",
        )
        with urllib.request.urlopen(tok_req, timeout=8) as resp:
            tok_data = json.loads(resp.read().decode("utf-8"))
        token = str(tok_data.get("tenant_access_token") or "")
        if not token:
            return result
    except Exception:
        return result

    headers = {"Authorization": f"Bearer {token}"}
    result["checked"] = True

    # 1. Check /open-apis/bot/v3/info -> activate_status (2 == enabled, 0 == pending install/publish)
    try:
        req_bot = urllib.request.Request(f"{origin}/open-apis/bot/v3/info", headers=headers, method="GET")
        with urllib.request.urlopen(req_bot, timeout=8) as resp:
            bot_data = json.loads(resp.read().decode("utf-8"))
        bot = bot_data.get("bot") or {}
        if "activate_status" in bot:
            st = int(bot["activate_status"])
            result["bot_activate_status"] = st
            result["bot_enabled"] = st == 2
            result["bot_app_name"] = str(bot.get("app_name") or "")
    except Exception:
        pass

    # 2. Check /open-apis/application/v6/applications/{app_id} -> unaudit_version_id & granted scopes
    try:
        req_app = urllib.request.Request(
            f"{origin}/open-apis/application/v6/applications/{app_id}?lang=zh_cn",
            headers=headers,
            method="GET",
        )
        with urllib.request.urlopen(req_app, timeout=8) as resp:
            app_data = json.loads(resp.read().decode("utf-8"))
        app = (app_data.get("data") or {}).get("app") or {}
        if app.get("unaudit_version_id"):
            result["pending_audit"] = True
            result["unaudit_version_id"] = app["unaudit_version_id"]
        if app.get("online_version_id"):
            result["online_version_id"] = app["online_version_id"]
        scopes = {str(s.get("scope") or "") for s in (app.get("scopes") or []) if isinstance(s, dict)}
        result["has_im_resource"] = "im:resource" in scopes
        result["has_doc_media_upload"] = bool(scopes & {"docs:document.media:upload", "drive:drive", "docs:doc"})
        result["has_doc_permission_grant"] = bool(
            scopes & {"docs:permission.member:create", "drive:drive", "drive:file", "docs:doc"}
        )
    except Exception:
        pass

    if result["bot_enabled"]:
        result["hint"] = "机器人能力已上线激活，可直接发送手机手账海报、交互卡片与云文档。"
    elif result["pending_audit"]:
        result["hint"] = (
            "机器人能力已自动随 1.0.0 版本创建，但当前企业/学校租户开启了应用审核，1.0.0 正在等待管理员审批"
            "（通过前发图/卡片会触发 234007）。请前往版本管理页催审，或改用个人飞书/免审团队重新授权即可免审秒通："
            f"{result['developer_console_url']}"
        )
    else:
        result["hint"] = (
            "机器人能力尚未激活上线（activate_status != 2），请打开开发者后台启用「机器人」能力并发布一个版本："
            f"{result['bot_settings_url']}"
        )
    return result


def check_current_feishu_status() -> dict[str, Any]:
    """Check bot activation, pending audit, and key scopes for the currently configured Feishu app."""
    cfg = load_config().get("feishu") or {}
    app_id = str(cfg.get("app_id") or "")
    app_secret = str(cfg.get("app_secret") or "")
    base_url = str(cfg.get("base_url") or "https://open.feishu.cn")
    st = inspect_feishu_bot_status(app_id, app_secret, base_url=base_url)
    return {
        "ok": bool(app_id and app_secret and st.get("checked")),
        "app_id_masked": mask_secret(app_id),
        "receive_id_type": cfg.get("receive_id_type", ""),
        **st,
    }


def _persist_credentials(data: dict[str, Any], brand_key: str) -> dict[str, Any]:
    client_id = str(data.get("client_id") or "")
    client_secret = str(data.get("client_secret") or "")
    user_info = data.get("user_info") or {}
    open_id = str(user_info.get("open_id") or "")
    tenant_brand = str(user_info.get("tenant_brand") or brand_key)
    final_brand = "lark" if tenant_brand == "lark" else "feishu"

    cfg = load_config()
    cfg["feishu"]["app_id"] = client_id
    cfg["feishu"]["app_secret"] = client_secret
    cfg["feishu"]["base_url"] = OPENAPI_ORIGINS[final_brand]
    if open_id.startswith("ou_"):
        cfg["feishu"]["chat_id"] = open_id
        cfg["feishu"]["receive_id_type"] = "open_id"
    if not cfg["feishu"].get("calendar_id"):
        cfg["feishu"]["calendar_id"] = "primary"
    path = save_config(cfg)
    _clear_pending()

    bot_status = inspect_feishu_bot_status(client_id, client_secret, base_url=OPENAPI_ORIGINS[final_brand])
    if bot_status.get("checked") and not bot_status.get("bot_enabled"):
        msg = (
            "飞书授权已保存，但检测到机器人尚未激活上线："
            + (bot_status.get("hint") or "请在开发者后台启用机器人能力并发布版本。")
        )
    else:
        msg = "飞书授权成功！App ID、App Secret 与个人接收 ID 已直接加密写入本地 600 权限配置文件（已自动附带机器人能力，对话中不回显明文密钥）。"

    return {
        "ok": True,
        "status": "authorized",
        "brand": final_brand,
        "app_id_masked": mask_secret(client_id),
        "app_secret_saved": True,
        "receive_id_type": cfg["feishu"]["receive_id_type"],
        "user_open_id_masked": mask_secret(open_id) if open_id else "",
        "config_path": str(path),
        "bot_status": bot_status,
        "message": msg,
    }


def poll_qr_registration(
    device_code: str = "",
    brand: str = "",
    wait: bool = False,
    timeout_sec: int = 180,
) -> dict[str, Any]:
    """Poll Feishu/Lark once (for Agent chat) or loop until confirmed (for terminal)."""
    pending = _load_pending() or {}
    code = device_code or pending.get("device_code", "")
    brand_key = brand or pending.get("brand", "feishu")
    interval = max(2, int(pending.get("interval") or 5))

    if not code:
        return {
            "ok": False,
            "status": "no_pending_session",
            "message": "未找到进行中的扫码会话，请先运行 `feishu-auth begin` 生成飞书二维码。",
        }

    deadline = time.time() + max(1, timeout_sec)
    while True:
        status, data = _poll_once(brand_key, code)

        # Handle international Lark tenant auto-switch
        user_info = data.get("user_info") or {}
        if data.get("error") == "domain_switched" or (
            not data.get("client_id") and user_info.get("tenant_brand") == "lark" and brand_key != "lark"
        ):
            brand_key = "lark"
            status, data = _poll_once(brand_key, code)

        if data.get("client_id") and data.get("client_secret"):
            return _persist_credentials(data, brand_key)

        err = str(data.get("error") or "")
        if err in ("authorization_pending", "slow_down"):
            if err == "slow_down":
                interval += 2
            if not wait or time.time() >= deadline:
                return {
                    "ok": False,
                    "status": "pending",
                    "message": "尚未检测到飞书端确认。请用手机飞书扫码并点击确认授权后再次检查。",
                    "verification_uri_complete": pending.get("verification_uri_complete", ""),
                    "user_code": pending.get("user_code", ""),
                }
            time.sleep(min(interval, max(1, int(deadline - time.time()))))
            continue

        if err == "expired_token":
            _clear_pending()
            return {"ok": False, "status": "expired", "message": "二维码已过期，请重新发起扫码注册。"}

        if err == "access_denied":
            _clear_pending()
            return {"ok": False, "status": "denied", "message": "你已取消本次飞书扫码授权。"}

        return {
            "ok": False,
            "status": err or f"http_{status}",
            "message": data.get("error_description") or f"飞书轮询返回异常：{err or status}",
        }
