"""Checkout totals are local evidence, never credentials or supplier verification."""

import datetime as dt
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import http_bridge
import mcp_server
from lib import decision, domestic, provider_auth, quick


class CheckoutTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, {"HOME": tmp.name, "WAYGO_HOME": tmp.name, "MEITUAN_HT_TOKEN": ""})
        env.start()
        self.addCleanup(env.stop)
        start = dt.date.today() + dt.timedelta(days=26)
        self.start = start.isoformat()
        self.end = (start + dt.timedelta(days=2)).isoformat()
        self.route = dict(origin="上海", destination="北京", start_date=self.start, adults=2)
        self.trip = dict(self.route, end_date=self.end, stay="private", rooms=1)
        self.out = dict(self.route, provider="fliggy", currency="CNY", kind="flight", confirmed=True,
                        all_in=True, number="AB1234", from_stop="PVG", to_stop="PKX", nonstop=True,
                        cabin="economy", departure="10:10", arrival="12:40", total=765.45)
        self.back = dict(self.out, provider="ctrip", start_date=self.end, number="AB1235", origin="北京",
                         destination="上海", from_stop="PKX", to_stop="PVG", departure="17:00", arrival="19:10",
                         total=839.26, base_fare=710.05, tax_total=129.21)
        self.hotel = dict(kind="hotel", destination="北京", start_date=self.start, end_date=self.end,
                          adults=2, rooms=1)
        self.stay = dict(self.hotel, confirmed=True, all_in=True, total=512.36, currency="CNY",
                         provider="meituan", hotel="示例酒店", room="舒适双床房")

    def test_party_round_trip_and_stay_not_multiplied_or_filled(self):
        req = dict(self.trip, checkouts=[self.out, self.back, self.stay],
                   outbound_transfers={"PVG": {"cash": 8}, "PKX": {"cash": 23, "scope": "party"}},
                   return_transfers={"PKX": {"cash": 12}, "PVG": {"cash": 18, "scope": "party"}})
        result = decision.decide_trip(req, sources=set())
        plan = result["plans"][result["recommended"]]
        self.assertEqual(plan["cash"]["subtotal"], 2198.07)
        self.assertIsNone(plan["cash"]["planned_total"])
        self.assertEqual(plan["hotel"]["basis"], "tax_inclusive")
        self.assertEqual(plan["hotel"]["amount"], 512.36)
        self.assertEqual(plan["outbound"]["cost"]["fee_detail"], "included")
        self.assertEqual(plan["return"]["cost"]["fee_detail"], "aggregate")
        self.assertEqual(plan["return"]["cost"]["ticket_fees"], 129.21)
        self.assertEqual(plan["return"]["ticket_total"], 839.26)
        for key in ("hotel", "outbound", "return"):
            self.assertEqual(plan[key]["price_origin"], "user_checkout")
        self.assertFalse(result["saved"])

    def test_checkout_cannot_confirm_a_different_sellers_fees(self):
        card = dict(id="display", mode="flight", number="AB1234", label="AB1234", from_stop="PVG", to_stop="PKX",
                    departure="10:10", arrival="12:40", main_leg_min=150, base_fare=278, platform="携程",
                    source="ctrip/flight", url="https://m.ctrip.com/")
        req = dict(self.route, adults=1, kind="flight", checkouts=[dict(self.out, adults=1)])
        with patch.object(quick, "domestic_search", return_value={"quotes": [card], "providers": {}}) as upstream:
            result = quick.quick_search(req, sources={"ctrip"})
        self.assertNotIn("checkouts", upstream.call_args.kwargs)
        self.assertNotIn("765.45", str(upstream.call_args))
        group, = result["flight_comparisons"]
        self.assertEqual(group["unpriced_fees"], ["display"])
        self.assertEqual(group["lowest_inclusive"], result["recommendation"]["pick"])
        self.assertIn("用户确认", result["recommendation"]["message"])
        offers = {o["platform"]: o for o in group["offers"]}
        self.assertIsNone(offers["携程"]["ticket_total"])
        self.assertEqual(offers["飞猪"]["fee_basis"], "checkout")
        self.assertEqual(offers["飞猪"]["ticket_total"], 765.45)

    def test_checkout_must_match_before_any_network_access(self):
        bad = [dict(self.out, **change) for change in (
            {"confirmed": False}, {"all_in": 1}, {"total": 0}, {"total": 1.001}, {"total": True},
            {"total": float("nan")}, {"total": "约300"}, {"currency": "USD"}, {"origin": "广州"},
            {"from_stop": "PEK"}, {"start_date": self.end}, {"cabin": "business"}, {"nonstop": False},
            {"provider": "other"}, {"arrival": "08:00"}, {"number": "abc?"}, {"tax_total": 15},
            {"adults": 1}, {"kind": "hotel"}, {"token": "secret"})]
        bad.extend([dict(self.back, total=839.27), dict(self.stay, end_date=self.start), dict(self.stay, rooms=2),
                    dict(self.stay, hotel="https://example.com"), dict(self.stay, room="待定"),
                    dict(self.stay, screenshot="private"), dict(self.stay, destination="杭州")])
        with patch.object(quick, "_forecast") as weather, patch.object(quick, "domestic_search") as network:
            for item in bad:
                with self.subTest(fields=list(item)), self.assertRaises(ValueError):
                    decision.decide_trip(dict(self.trip, checkouts=[item]))
            for value in (None, [], "test", [self.stay] * 13):
                with self.assertRaises(ValueError):
                    quick.quick_search(dict(self.hotel, checkouts=value))
            with self.assertRaises(ValueError):
                decision.decide_trip(dict(self.route, end_date=self.end, checkouts=[self.stay]))
            network.assert_not_called()
            weather.assert_not_called()

    def test_hotel_checkout_and_filtered_public_schema(self):
        req = dict(self.hotel, checkouts=[self.stay])
        with patch.object(mcp_server, "quick_search", side_effect=lambda args: quick.quick_search(args, sources=set())):
            result = mcp_server.dispatch_tool("waygo_quick_search", req)
        self.assertNotIn("url", result["quotes"][0])
        self.assertEqual(result["quotes"][0]["base_fare"], self.stay["total"])
        self.assertIn("美团", result["recommendation"]["message"])
        self.assertNotIn("checkouts", json.dumps(http_bridge.build_openapi_spec(search_only=True)))
        for path, payload in (("/api/quick", req), ("/api/decide", dict(self.trip, checkouts=[self.stay]))):
            with self.assertRaises(ValueError):
                http_bridge.handle_api_post(path, payload, search_only=True)

    def test_nightly_projection_stays_out_of_confirmed_totals(self):
        nightly = dict(id="h", hotel="示例", platform="Wego", label="示例", mode="hotel", source="wego/hotel",
                       currency="CNY", nightly_cny=50, base_fare=100, url="https://www.wego.com/", checked_at="now")
        with patch.object(quick, "wego_quotes", return_value={"ok": True, "complete": True, "quotes": [nightly]}):
            result = quick.quick_search(dict(self.hotel, checkouts=[self.stay]), sources={"wego"})
        self.assertEqual(result["market_offers"]["wego"][0]["price"], 50)
        self.assertEqual(result["offers_checked"], 1)
        self.assertEqual(result["quotes"][0]["platform"], "美团")

    def test_fast_flight_search_seeks_inclusive_evidence_after_bare_fare(self):
        card = dict(id="one", mode="flight", base_fare=123, platform="携程", source="ctrip/flight",
                    label="AB123", main_leg_min=120)
        total = dict(card, id="two", base_fare=314, source="wego/flight", platform="Wego",
                     hidden_cash_costs={"ticket_fees": 0})
        with patch.object(quick, "domestic_search", return_value={"quotes": [card], "providers": {}}), \
                patch.object(quick, "wego_quotes", return_value={"ok": True, "complete": True, "quotes": [total]}) as w:
            result = quick.quick_search(dict(self.route, adults=1, depth="fast", kind="flight"), sources={"ctrip", "wego"})
        w.assert_called_once()
        self.assertEqual(result["recommendation"]["verified_flight_price"], 314)
        self.assertEqual(result["recommendation"]["lowest_verified_flight"], "two")


class MeituanTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, {"HOME": tmp.name, "WAYGO_HOME": tmp.name, "MEITUAN_HT_TOKEN": "test+token",
                                     "WAYGO_BRIDGE_PROVIDERS": "meituan"})
        env.start()
        self.addCleanup(env.stop)
        self.req = dict(kind="hotel", destination="北京", start_date="2099-02-01", end_date="2099-02-03", adults=2)

    def test_managed_key_without_cli_stays_local(self):
        with patch.object(provider_auth, "_prompt", return_value="local-test-only"), \
                patch.object(provider_auth, "command", return_value=[]), patch("urllib.request.build_opener") as opener:
            provider_auth.manage("connect", "meituan", True)
            response = opener.return_value.open.return_value.__enter__.return_value
            response.read.return_value = b'{"code":401}'
            r = quick.quick_search(self.req, sources={"meituan"})
            self.assertEqual(r["provider_auth"]["suggestions"]["meituan"]["action"], "reconnect")
            self.assertEqual(opener.return_value.open.call_count, 1)
            self.assertEqual(opener.return_value.open.call_args.args[0].get_header("Authorization"), "local-test-only")
            with patch.dict(os.environ, {"MEITUAN_HT_TOKEN": ""}):
                http_bridge.handle_api_post("/api/quick", self.req, search_only=True)
                self.assertEqual(opener.return_value.open.call_count, 1)
            http_bridge.handle_api_post("/api/quick", self.req, search_only=True)
            self.assertEqual(opener.return_value.open.call_args.args[0].get_header("Authorization"), "test+token")

    def test_official_token_direct_query_no_cli_or_user_profile(self):
        with patch.object(provider_auth, "command", return_value=[]), patch("subprocess.run") as run, \
                patch("urllib.request.build_opener") as opener:
            response = opener.return_value.open.return_value.__enter__.return_value
            response.read.return_value = json.dumps({"code": 0, "data": "参考价 360 元 https://example.com/private"}).encode()
            state = provider_auth.status()["providers"]["meituan"]
            self.assertEqual((state["state"], state["source"]), ("configured", "environment"))
            r = http_bridge.handle_api_post("/api/quick", self.req, search_only=True)
            request = opener.return_value.open.call_args.args[0]
            self.assertEqual(request.full_url, domestic._MEITUAN)
            self.assertEqual(request.get_header("Authorization"), "test+token")
            self.assertEqual(json.loads(request.data).keys(), {"city", "query", "channel"})
            self.assertNotIn("test+token", str(request.data))
            self.assertIsInstance(opener.call_args.args[0], type)
            self.assertIsNone(opener.call_args.args[0]().redirect_request(None))
            run.assert_not_called()
            self.assertNotIn("test+token", str(r))
            self.assertNotIn("private", str(r))
            self.assertNotIn("provider_auth", r)
            self.assertIn("参考价", str(r["unverified"]["meituan"]))
            self.assertEqual(r["quotes"], [])
            self.assertFalse(list(Path(os.environ["HOME"]).iterdir()))

    def test_no_token_no_call_and_invalid_responses_never_echo(self):
        with patch("urllib.request.build_opener") as opener:
            with patch.dict(os.environ, {"MEITUAN_HT_TOKEN": ""}):
                data = quick.quick_search(self.req, sources={"meituan"})
                self.assertEqual(data["sources"]["meituan"], "authorization_required")
                opener.assert_not_called()
            response = opener.return_value.open.return_value.__enter__.return_value
            for reply, expected in [({"code": 401, "msg": "test+token"}, "authorization_required"),
                                    ({"code": 0, "data": "无效的访问令牌"}, "authorization_required"),
                                    ({"code": 0, "data": "test+token"}, "unavailable"),
                                    ({"code": 0, "data": "test%2Btoken"}, "unavailable"),
                                    ({"code": False, "data": "error"}, "unavailable")]:
                response.read.return_value = json.dumps(reply).encode()
                r = quick.quick_search(self.req, sources={"meituan"})
                self.assertEqual(r["sources"]["meituan"], expected)
                self.assertNotIn("test+token", str(r))
