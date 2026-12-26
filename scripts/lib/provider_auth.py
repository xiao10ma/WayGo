"""Personal price sources for local CLI/stdio only. Never accept a key in a tool call."""

from __future__ import annotations

import getpass
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import warnings
import webbrowser

from . import tuniu

# The CLIs read their own config format under HOME. Give each managed key a
# private HOME, so replacing/removing it never modifies another app's config.
PROVIDERS = {
    "ctrip": ("携程问道", "https://www.ctrip.com/wendao/openclaw", "config.json", "key"),
    "fliggy": ("飞猪 FlyAI", "https://flyai.open.fliggy.com/", ".flyai/config.json", "FLYAI_API_KEY"),
    "meituan": ("美团酒旅", "https://developer.meituan.com/zh/v2/dev/token", ".config/meituan-travel/config.json", "key"),
}
BUNDLES = {
    "fliggy": "flyai-1.0.16/node_modules/@fly-ai/flyai-cli/dist/flyai-bundle.cjs",
    "meituan": "mttravel-1.0.16/node_modules/@meituan-travel/travel-cli/mttravel-bundle.cjs",
}
ACTIONS = ("status", "begin", "connect", "remove", "skip", "resume")
TARGETS = (*PROVIDERS, "tuniu")


def command(provider: str) -> list[str]:
    node = shutil.which(os.environ.get("WAYGO_NODE", "node"))
    bundle = Path.home() / ".local/share/waygo" / BUNDLES[provider]
    if node and bundle.is_file():
        return [node, str(bundle)]
    cli = shutil.which("flyai" if provider == "fliggy" else "mttravel")
    return [cli] if cli else []


def _root() -> Path:
    # Do not initialize a profile, create directories or mark prompts on search.
    home = os.getenv("WAYGO_HOME")
    return (Path(home).expanduser().absolute() if home else Path.home() / ".config/waygo") / "provider-auth"


def provider_home(provider: str) -> Path:
    return _root() / provider


def _private(path: Path, *, create=False, directory=False) -> Path:
    """Reject symlinks and insecure permissions within the managed tree."""
    root = _root()
    if create:
        root.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    current = root.parent
    for part in path.relative_to(root.parent).parts:
        current = current / part
        if create and (directory or current != path):
            current.mkdir(mode=0o700, exist_ok=True)
        try:
            info = current.lstat()
        except FileNotFoundError:
            break
        expected = stat.S_ISREG if current == path and not directory else stat.S_ISDIR
        if (not expected(info.st_mode) or (os.name == "posix" and
                (info.st_uid != os.getuid() or info.st_mode & 0o077))):
            raise PermissionError
    return path


def _write(path: Path, data: dict) -> None:
    _private(path, create=True)
    temp = tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False)
    try:
        with temp as f:
            json.dump(data, f)
        os.replace(temp.name, path)
    finally:
        Path(temp.name).unlink(missing_ok=True)


def _key(path: Path, field: str) -> str:
    data = json.loads(path.read_text(encoding="utf-8"))
    value = data.get(field) if isinstance(data, dict) else None
    return value.strip() if isinstance(value, str) else ""


def credential(provider: str, *, local=True) -> tuple[str, str]:
    """Return key and origin internally. A broken managed file must not select another account."""
    _, _, relative, field = PROVIDERS[provider]
    if local:
        try:
            key = _key(_private(provider_home(provider) / relative), field)
            return (key, "waygo") if key else ("", "unreadable")
        except FileNotFoundError:
            pass
        except (OSError, ValueError, RecursionError):
            return "", "unreadable"
    if provider == "ctrip":
        key = os.getenv("WENDAO_API_KEY") or os.getenv("TRIPAI_API_KEY") or ""
        return (key, "environment") if key else ("", "none")
    if provider == "meituan" and (key := os.getenv("MEITUAN_HT_TOKEN", "").strip()):
        return key, "environment"
    try:
        key = _key(Path.home() / relative, field)
        if key:
            return key, "cli"
    except (OSError, ValueError, RecursionError):
        pass
    return "", "none"


def _skipped() -> bool:
    try:
        return _private(_root() / "skip").is_file()
    except OSError:
        return False


def tuniu_home(*, create=False) -> Path:
    home = _private(provider_home("tuniu"), create=create, directory=True)
    for path in (".tuniu-cli", ".tuniu-cli/auth.json", ".tuniu-cli/auth-pending", ".tuniu-mcp", ".tuniu-mcp/config.json"):
        if (home / path).is_symlink():
            raise PermissionError
    return home


def tuniu_status() -> dict:
    try:
        return tuniu.status(tuniu_home())
    except OSError:
        return {"name": "途牛", "setup": tuniu.SETUP, "installed": bool(tuniu.command()),
                "state": "check_storage", "source": "oauth", "key_configured": False, "authorized": False}


def status() -> dict:
    providers = {}
    for p, (label, url, _, _) in PROVIDERS.items():
        key, source = credential(p)
        installed = p != "fliggy" or bool(command(p))
        if source == "unreadable":
            state = "check_storage"
        elif not installed:
            state = "install_cli"
        elif key:
            state = "configured"
        else:
            state = "key_required" if p == "meituan" else "trial"
        providers[p] = {
            "name": label, "setup": url, "installed": installed, "key_configured": bool(key),
            "source": source, "state": state,
        }
    providers["tuniu"] = tuniu_status()
    skipped = _skipped()
    return {"ok": True, "providers": providers, "skipped": skipped,
            "offer_setup": not skipped and any(v["state"] not in ("configured", "refresh_pending", "pending")
                                                for v in providers.values()),
            "message": "仅检查本机配置，实际权限以查价结果为准。请勿把密钥发进聊天。"}


def hints(*feeds: dict) -> dict:
    """Only suggest sources relevant to this search. Combine repeated round-trip failures."""
    suggestions = {}
    skipped = _skipped()
    for p, (label, url, _, _) in PROVIDERS.items():
        observed = {feed.get(p) for feed in feeds}
        if not observed.intersection({"authorization_required", "not_installed", "quoted", "reference"}):
            continue
        if "not_installed" in observed:
            action = "install_cli"
        else:
            key, source = credential(p)
            if source == "unreadable":
                action = "check_storage"
            elif key:
                if "authorization_required" not in observed:
                    continue
                action = "reconnect"
            else:
                action = "connect"
        if not skipped or action in ("reconnect", "check_storage"):
            suggestions[p] = {"name": label, "action": action, "setup": url}
    observed = {feed.get("tuniu") for feed in feeds}
    if observed.intersection({"authorization_required", "not_installed"}):
        state = tuniu_status()["state"]
        action = {"login_required": "begin", "install_cli": "install_cli",
                  "check_storage": "check_storage"}.get(state, "reconnect")
        if state != "pending" and (not skipped or action in ("reconnect", "check_storage")):
            suggestions["tuniu"] = {"name": "途牛", "action": action, "method": "oauth", "setup": tuniu.SETUP}
    if not suggestions:
        return {}
    return {"provider_auth": {"optional": True, "suggestions": suggestions,
            "message": "先给查价结果。可选接入更多渠道或跳过。已有凭证遭拒时提示检查授权，勿索要密钥。"}}


def _prompt(provider: str, terminal: bool) -> str:
    """Only a human at this machine sees the prompt. Never read MCP stdin."""
    name = PROVIDERS[provider][0]
    message = f"WayGo · {name} — 输入官方 API Key 或授权码。将替换本机副本，文件未加密。不要输入账号密码。"
    if terminal:
        if not sys.stdin.isatty() or not sys.stderr.isatty():
            raise ValueError("请在本机终端交互输入，不能从管道读取密钥。")
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("error", getpass.GetPassWarning)
                return getpass.getpass(message + " ")
        except (KeyboardInterrupt, EOFError):
            return ""
        except getpass.GetPassWarning:
            raise ValueError("无法隐藏输入，请改用本机弹窗。") from None
    if sys.platform == "darwin":
        # The secret travels only over the private child pipe, never argv or tool stdout.
        script = ('on run argv\ntry\nset d to display dialog (item 1 of argv) default answer "" '
                  'with hidden answer buttons {"取消", "保存"} default button "保存" cancel button "取消" '
                  'giving up after 120\nif not (gave up of d) then return text returned of d\n'
                  'on error number -128\nreturn ""\nend try\nreturn ""\nend run')
        try:
            result = subprocess.run(["/usr/bin/osascript", "-e", script, message],
                                    stdin=subprocess.DEVNULL, capture_output=True, timeout=130)
            if result.returncode == 0:
                return result.stdout.decode().rstrip("\r\n")
        except (OSError, subprocess.TimeoutExpired, UnicodeError):
            pass
    else:
        try:
            import tkinter as tk
            from tkinter import simpledialog
            try:
                root = tk.Tk()
                root.withdraw()
                try:
                    return simpledialog.askstring("WayGo", message, show="*", parent=root) or ""
                finally:
                    root.destroy()
            except tk.TclError:
                pass
        except ImportError:
            pass
    raise ValueError("本机无法显示安全输入框。请在个人终端使用 auth connect 加 --terminal --confirm，勿发送密钥。")


def manage(action="status", provider=None, confirm=False, *, terminal=False) -> dict:
    targeted = action in ("begin", "connect", "remove")
    if (action not in ACTIONS or type(confirm) is not bool or (terminal and action != "connect")
            or (targeted and (not isinstance(provider, str) or provider not in TARGETS))
            or (not targeted and provider is not None)):
        raise ValueError("请选择有效操作和对应的查价平台。")
    if action == "status":
        return status()
    if not confirm:
        raise ValueError("请先征得用户明确同意，再传 confirm=true。")
    try:
        if provider == "tuniu":
            return tuniu.manage(tuniu_home(create=action == "begin"), action)
        if action in ("skip", "resume"):
            path = _root() / "skip"
            if action == "skip":
                _write(path, {})
            else:
                _private(path).unlink(missing_ok=True)
            return status()

        name, url, relative, field = PROVIDERS[provider]
        if action == "begin":
            try:
                opened = webbrowser.open(url)
            except (OSError, webbrowser.Error):
                opened = False
            return {"ok": True, "browser_opened": opened, "setup": url, "provider": provider,
                    "message": f"在{name}官网申请授权码或 API Key。准备好后再在本机隐藏输入框填写，请勿发到聊天里。"}
        path = provider_home(provider) / relative
        if action == "remove":
            _private(path).unlink(missing_ok=True)
            message = "WayGo 本地副本已移除。环境变量或官方 CLI 中的原配置仍可能生效，平台撤销需到官网操作。"
        else:
            key = _prompt(provider, terminal).strip()
            if not key:
                return {"ok": False, "cancelled": True, "message": "已取消，原配置未改动。"}
            if len(key) > 4096 or not key.isascii() or not key.isprintable() or " " in key:
                raise ValueError("授权码格式有误，请在本机重新输入。")
            _write(path, {field: key})
            message = "已保存到本机，尚未联网验证。请用原查价请求核实。"
        return {"ok": True, "provider": provider, "status": status()["providers"][provider], "message": message}
    except OSError:
        raise ValueError("无法读写本机授权配置，请检查目录、文件所有权及权限。") from None
