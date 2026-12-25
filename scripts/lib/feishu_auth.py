"""Feishu/Lark official QR-code & one-click link app registration (RFC 8628 Device Flow).

Uses Feishu's official endpoint `https://accounts.feishu.cn/oauth/v1/app/registration`
(and `https://accounts.larksuite.com/oauth/v1/app/registration` for international Lark)
with pure Python 3 stdlib — zero third-party packages required.

Security guarantee:
- `client_secret` returned by Feishu is written directly to ~/.config/waygo/config.json
  (mode 0600) and is NEVER printed or returned in plaintext to chat logs.
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from .storage import get_waygo_home, load_config, mask_secret, now_iso, save_config

ACCOUNTS_ORIGINS: dict[str, str] = {
    "feishu": "https://accounts.feishu.cn",
    "lark": "https://accounts.larksuite.com",
}

OPENAPI_ORIGINS: dict[str, str] = {
    "feishu": "https://open.feishu.cn",
    "lark": "https://open.larksuite.com",
}


def _pending_file() -> Path:
    return get_waygo_home() / ".pending_feishu_auth.json"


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
    path = _pending_file()
    try:
        if path.exists():
            path.unlink()
    except OSError:
        pass


def begin_qr_registration(brand: str = "feishu") -> dict[str, Any]:
    """Start Feishu/Lark QR-code one-click app registration (non-blocking).

    Saves the temporary device_code under ~/.config/waygo/.pending_feishu_auth.json
    so an AI Agent can show the link/user_code in chat without passing long codes
    back and forth, then call `poll_qr_registration()` once the user confirms.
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
    verify_url = data.get("verification_uri_complete") or data.get("verification_uri") or ""
    if not device_code or not verify_url:
        return {
            "ok": False,
            "error": data.get("error", f"http_{status}"),
            "message": data.get("error_description") or "飞书注册接口未返回确认链接，请稍后重试或改用手动配置。",
        }

    expires_in = int(data.get("expires_in") or data.get("expire_in") or 600)
    interval = int(data.get("interval") or 5)
    user_code = data.get("user_code", "")

    _save_pending(
        {
            "brand": brand_key,
            "device_code": device_code,
            "user_code": user_code,
            "verification_uri_complete": verify_url,
            "interval": interval,
            "expires_at": int(time.time()) + expires_in,
            "created_at": now_iso(),
        }
    )

    return {
        "ok": True,
        "brand": brand_key,
        "user_code": user_code,
        "verification_uri_complete": verify_url,
        "expires_in_minutes": max(1, round(expires_in / 60)),
        "interval": interval,
        "next_step": "请点击上述链接或在飞书手机端打开确认，完成后运行 `feishu-auth poll` 自动拉取并加密保存凭证。",
    }


def _poll_once(brand_key: str, device_code: str) -> tuple[int, dict[str, Any]]:
    endpoint = f"{ACCOUNTS_ORIGINS[brand_key]}/oauth/v1/app/registration"
    return _post_form(endpoint, {"action": "poll", "device_code": device_code})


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

    return {
        "ok": True,
        "status": "authorized",
        "brand": final_brand,
        "app_id_masked": mask_secret(client_id),
        "app_secret_saved": True,
        "receive_id_type": cfg["feishu"]["receive_id_type"],
        "user_open_id_masked": mask_secret(open_id) if open_id else "",
        "config_path": str(path),
        "message": "飞书扫码授权成功！App ID、App Secret 与个人接收 ID 已直接加密写入本地 600 权限配置文件（对话中不回显明文密钥）。",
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
            "message": "未找到进行中的扫码会话，请先运行 `feishu-auth begin` 生成飞书确认链接。",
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
                    "message": "尚未检测到飞书端确认。请在手机飞书/浏览器点击确认授权后再次检查。",
                    "verification_uri_complete": pending.get("verification_uri_complete", ""),
                    "user_code": pending.get("user_code", ""),
                }
            time.sleep(min(interval, max(1, int(deadline - time.time()))))
            continue

        if err == "expired_token":
            _clear_pending()
            return {"ok": False, "status": "expired", "message": "确认链接已过期，请重新发起扫码注册。"}

        if err == "access_denied":
            _clear_pending()
            return {"ok": False, "status": "denied", "message": "你已取消本次飞书授权。"}

        return {
            "ok": False,
            "status": err or f"http_{status}",
            "message": data.get("error_description") or f"飞书轮询返回异常：{err or status}",
        }
