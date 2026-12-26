"""Local consent, credentials and read-only search boundaries. No real accounts or GUI."""

import datetime as dt
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import http_bridge
import mcp_server
import waygo
from lib import decision, domestic, provider_auth as auth, quick, wizard


class ProviderAuthTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.state = self.home / "state"
        env = mock.patch.dict(os.environ, {"HOME": tmp.name, "WAYGO_HOME": str(self.state),
                                          "WENDAO_API_KEY": "", "TRIPAI_API_KEY": "",
                                          "WAYGO_BRIDGE_PROVIDERS": "ctrip"})
        env.start()
        self.addCleanup(env.stop)
        start = dt.date.today() + dt.timedelta(days=30)
        self.route = {"origin": "上海", "destination": "北京", "start_date": start.isoformat()}
        self.trip = dict(self.route, end_date=(start + dt.timedelta(days=2)).isoformat())

    def call(self, **args):
        return mcp_server.dispatch_tool("waygo_provider_auth", args)

    def connect(self, provider, key):
        with mock.patch.object(auth, "_prompt", return_value=key):
            result = self.call(action="connect", provider=provider, confirm=True)
        if key:
            self.assertNotIn(key, str(result))
        return result

    def test_status_and_hints_are_offline_and_read_only(self):
        with mock.patch.object(auth, "command", return_value=[]), mock.patch.object(auth, "_prompt") as prompt, \
                mock.patch.object(auth.webbrowser, "open") as browser:
            st = self.call()
            self.assertTrue(st["offer_setup"])
            self.assertEqual(st["providers"]["ctrip"]["state"], "trial")
            self.assertEqual(st["providers"]["fliggy"]["state"], "install_cli")
            with mock.patch.object(domestic, "_wendao", return_value="暂无报价"):
                result = quick.quick_search(self.route, sources={"ctrip", "meituan"})
            actions = result["provider_auth"]["suggestions"]
            self.assertEqual(actions["ctrip"]["action"], "connect")
            self.assertEqual(actions["meituan"]["action"], "install_cli")
            self.assertFalse(self.state.exists())
            browser.assert_not_called()
            prompt.assert_not_called()

    def test_consent_and_strict_mcp_arguments(self):
        with mock.patch.object(auth.webbrowser, "open", return_value=False) as browser, \
                mock.patch.object(auth, "_prompt") as prompt:
            for action in ("begin", "connect", "remove", "skip", "resume"):
                for flag in (False, 1, "true"):
                    with self.assertRaises(ValueError):
                        self.call(action=action, provider=None if action in ("skip", "resume") else "ctrip",
                                  confirm=flag)
            for provider in ("fliggy_top", "../outside", [], None):
                with self.assertRaises(ValueError):
                    self.call(action="connect", provider=provider, confirm=True)
            for field in ("key", "token", "terminal", "url"):
                rpc = mcp_server.handle_rpc({"method": "tools/call", "id": 1, "params": {
                    "name": "waygo_provider_auth", "arguments": {
                        "provider": "ctrip", "action": "connect", "confirm": True, field: "hidden-value"}}})
                self.assertTrue(rpc["result"]["isError"])
                self.assertNotIn("hidden-value", str(rpc))
            prompt.assert_not_called()
            browser.assert_not_called()
            start = self.call(action="begin", provider="ctrip", confirm=True)
            browser.assert_called_once_with("https://www.ctrip.com/wendao/openclaw")
            self.assertFalse(start["browser_opened"])
            self.assertFalse(self.state.exists())

    def test_save_replace_cancel_remove_and_external_fallback(self):
        with mock.patch.dict(os.environ, {"TRIPAI_API_KEY": "original-env"}):
            self.assertEqual(self.call()["providers"]["ctrip"]["source"], "environment")
            result = self.connect("ctrip", "personal-key-1")
            self.assertEqual(result["status"]["source"], "waygo")
            path = auth.provider_home("ctrip") / "config.json"
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
                self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
            self.assertTrue(self.connect("ctrip", "")["cancelled"])
            with self.assertRaises(ValueError):
                self.connect("ctrip", "two\nlines")
            self.assertEqual(auth.credential("ctrip"), ("personal-key-1", "waygo"))
            self.connect("ctrip", "personal-key-2")
            with mock.patch("os.replace", side_effect=OSError("do not expose this")):
                with self.assertRaisesRegex(ValueError, "无法读写"):
                    self.connect("ctrip", "personal-key-3")
            self.assertEqual(auth.credential("ctrip"), ("personal-key-2", "waygo"))
            self.assertEqual(list(path.parent.iterdir()), [path])
            for status in (self.call(), mcp_server.dispatch_tool("waygo_status", {})):
                self.assertNotIn("personal-key", str(status))
                self.assertNotIn("original-env", str(status))
            result = self.call(action="remove", provider="ctrip", confirm=True)
            self.assertFalse(path.exists())
            self.assertEqual(result["status"]["source"], "environment")
            self.assertEqual(auth.credential("ctrip"), ("original-env", "environment"))

    def test_cli_private_homes_preserve_existing_configs_and_reject_echo(self):
        for provider, relative, field in (("meituan", ".config/meituan-travel/config.json", "key"),
                                          ("fliggy", ".flyai/config.json", "FLYAI_API_KEY")):
            existing = self.home / relative
            existing.parent.mkdir(parents=True)
            existing.write_text(json.dumps({field: "external-key", "unrelated": 123}))
            self.assertEqual(auth.credential(provider), ("external-key", "cli"))
            key = "managed-" + provider
            self.connect(provider, key)
            with mock.patch.object(auth, "command", return_value=["cli"]), mock.patch("subprocess.run") as run:
                run.return_value = subprocess.CompletedProcess([], 0, b"example", b"")
                self.assertEqual(domestic._run(provider, ["test"], local=True), "example")
                self.assertNotIn(key, str(run.call_args))
                private = Path(run.call_args.kwargs["env"]["HOME"])
                self.assertEqual(json.loads((private / relative).read_text()), {field: key})
                self.assertNotEqual(private, self.home)
                run.return_value = subprocess.CompletedProcess([], 0, key.encode(), b"")
                with self.assertRaises(ValueError):
                    domestic._run(provider, ["test"], local=True)
                run.return_value = subprocess.CompletedProcess([], 1, b"", b"invalid API key")
                with self.assertRaises(PermissionError):
                    domestic._run(provider, ["test"], local=True)
                run.return_value = subprocess.CompletedProcess([], 0, b"example", b"")
                domestic._run(provider, ["test"], local=False)
                self.assertEqual(Path(run.call_args.kwargs["env"]["HOME"]), self.home)
            self.call(action="remove", provider=provider, confirm=True)
            self.assertEqual(json.loads(existing.read_text()), {field: "external-key", "unrelated": 123})

    def test_skip_resume_and_expired_key_on_round_trip(self):
        self.call(action="skip", confirm=True)
        self.assertFalse(self.call()["offer_setup"])
        self.assertFalse(auth.hints({"fliggy": "not_installed", "ctrip": "authorization_required"}))
        self.connect("ctrip", "expired-key")
        with mock.patch("urllib.request.build_opener") as opener:
            response = opener.return_value.open.return_value.__enter__.return_value
            response.read.return_value = "Token 已过期".encode()
            response.headers.get_content_type.return_value = "text/plain"
            r = decision.decide_trip(self.trip, sources={"ctrip"})
            self.assertEqual(r["sources"]["outbound"]["ctrip"], "authorization_required")
            self.assertEqual(r["sources"]["return"]["ctrip"], "authorization_required")
            self.assertEqual(list(r["provider_auth"]["suggestions"]), ["ctrip"])
            self.assertEqual(r["provider_auth"]["suggestions"]["ctrip"]["action"], "reconnect")
            self.assertNotIn("expired-key", str(r))
            self.assertEqual(json.loads(opener.return_value.open.call_args.args[0].data)["token"], "expired-key")
            opener.return_value.open.side_effect = TimeoutError
            failed = quick.quick_search(self.route, sources={"ctrip"})
            self.assertNotIn("provider_auth", failed)
        self.assertTrue(self.call(action="resume", confirm=True)["offer_setup"])
        self.assertFalse(auth.hints({"ctrip": "quoted", "meituan": "unsupported_party"}))

    def test_error_envelopes_do_not_leak_credentials_or_confuse_product_notes(self):
        self.connect("ctrip", "test-personal-token")
        with mock.patch("urllib.request.build_opener") as opener:
            response = opener.return_value.open.return_value.__enter__.return_value
            response.headers.get_content_type.return_value = "application/json"
            response.read.return_value = b'{"code":401,"msg":"test-personal-token"}'
            result = domestic.domestic_search("flight", providers=["ctrip"], **self.route)
            self.assertEqual(result["provider_auth"]["suggestions"]["ctrip"]["action"], "reconnect")
            self.assertNotIn("test-personal-token", str(result))
            response.read.return_value = b'{"code":429,"msg":"rate limit"}'
            limited = domestic.domestic_search("flight", providers=["ctrip"], **self.route)
            self.assertNotIn("provider_auth", limited)
        domestic._check_auth_error('{"status":0,"data":{"description":"入住时出示验证码"}}')
        with self.assertRaises(PermissionError):
            domestic._check_auth_error('{"status":403}')

    def test_http_never_selects_managed_credentials_or_exposes_setup(self):
        self.connect("ctrip", "local-only")
        with mock.patch("urllib.request.build_opener") as opener:
            response = opener.return_value.open.return_value.__enter__.return_value
            response.read.return_value = b"ok"
            response.headers.get_content_type.return_value = "text/plain"
            for path, req in (("domestic", dict(self.route, kind="flight")), ("quick", self.route),
                              ("decide", self.trip)):
                endpoint = "/api/" + path
                result = http_bridge.handle_api_post(endpoint, req, search_only=True)
                self.assertNotIn("provider_auth", result)
                self.assertNotIn("unavailable", str(result.get("sources", result.get("providers"))))
                with self.assertRaises(ValueError):
                    http_bridge.handle_api_post(endpoint, dict(req, local_auth=True), search_only=True)
            self.assertEqual(opener.return_value.open.call_count, 4)
            for call in opener.return_value.open.call_args_list:
                self.assertEqual(json.loads(call.args[0].data)["token"], "")
        self.assertNotIn("/api/auth", http_bridge.build_openapi_spec()["paths"])

    @unittest.skipUnless(os.name == "posix", "POSIX permissions")
    def test_unreadable_or_symlinked_file_does_not_silently_switch_accounts(self):
        self.connect("ctrip", "managed-key")
        path = auth.provider_home("ctrip") / "config.json"
        path.chmod(0o644)
        with mock.patch.dict(os.environ, {"WENDAO_API_KEY": "fallback"}):
            self.assertEqual(auth.credential("ctrip"), ("", "unreadable"))
            with self.assertRaises(PermissionError):
                domestic._wendao("test")
            path.unlink()
            target = self.home / "untouched"
            target.write_text("unchanged")
            path.symlink_to(target)
            self.assertEqual(self.call()["providers"]["ctrip"]["state"], "check_storage")
            with self.assertRaises(ValueError):
                self.connect("ctrip", "replacement")
            with self.assertRaises(ValueError):
                self.call(action="remove", provider="ctrip", confirm=True)
            self.assertEqual(target.read_text(), "unchanged")

    def test_cli_refuses_piped_key_and_wizard_allows_skip(self):
        with mock.patch.object(sys, "stdin", io.StringIO("do-not-read")), \
                mock.patch.object(sys, "stderr", io.StringIO()) as err:
            self.assertEqual(waygo.main(["auth", "connect", "ctrip", "--terminal", "--confirm"]), 1)
            self.assertEqual(sys.stdin.tell(), 0)
            self.assertNotIn("do-not-read", err.getvalue())
        with mock.patch.object(wizard, "_ask_choice", return_value="0"), \
                mock.patch.object(auth, "_prompt") as prompt:
            wizard.run_provider_setup()
            prompt.assert_not_called()
            self.assertFalse(self.state.exists())

    def test_wizard_opens_only_selected_site_then_connects_and_removes(self):
        with mock.patch.object(wizard, "_ask_choice", side_effect=["1", "1", "1", "2", "1", "3", "0"]), \
                mock.patch.object(wizard, "_ask", return_value="y"), \
                mock.patch.object(auth.webbrowser, "open", return_value=True) as browser, \
                mock.patch.object(auth, "_prompt", return_value="dialog-secret") as prompt, \
                mock.patch.object(sys, "stdout", io.StringIO()) as out:
            wizard.run_provider_setup()
            browser.assert_called_once_with("https://www.ctrip.com/wendao/openclaw")
            prompt.assert_called_once_with("ctrip", True)
            self.assertNotIn("dialog-secret", out.getvalue())
            self.assertIn("已移除", out.getvalue())
            self.assertFalse(self.call()["providers"]["ctrip"]["key_configured"])


if __name__ == "__main__":
    unittest.main()
