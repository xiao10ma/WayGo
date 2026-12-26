"""Offline contract tests for WayGo's local Tuniu OAuth and price reads."""

import datetime as dt
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import http_bridge
import mcp_server
from lib import decision, domestic, provider_auth, quick, tuniu


class TuniuTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        env = patch.dict(os.environ, {"HOME": tmp.name, "WAYGO_HOME": str(self.root / "state"),
                                      "TUNIU_API_KEY": "outside-key", "WAYGO_BRIDGE_PROVIDERS": "tuniu"})
        env.start()
        self.addCleanup(env.stop)
        cmd = patch.object(tuniu, "command", return_value=["tuniu"])
        self.command = cmd.start()
        self.addCleanup(cmd.stop)
        start = dt.date.today() + dt.timedelta(days=5)
        self.day = start.isoformat()
        self.end = (start + dt.timedelta(days=2)).isoformat()
        self.route = {"origin": "南京", "destination": "成都", "start_date": self.day}
        self.flight = {"flightNumber": "ZH9561", "departureAirport": "禄口", "arrivalAirport": "天府",
                       "departureTime": self.day + " 07:20", "arrivalTime": self.day + " 09:55",
                       "basePrice": "710", "totalTax": "50", "remainingSeats": "9", "type": "直飞",
                       "cabinClass": "经济舱", "departureTerminal": "T1"}
        self.hotel = {"success": True, "cityInfo": {"cityName": "成都"},
                      "hotels": [{"hotelName": "示例酒店", "lowestPrice": 320, "preBookParam": "sensitive"}]}
        self.url = ("https://openapi.tuniu.cn/oauth2/hydra/auth?response_type=code&client_id=test&"
                    "redirect_uri=https%3A%2F%2Fopenapi.tuniu.cn%2Fcallback&state=test&"
                    "code_challenge=example&code_challenge_method=S256")

    def auth(self, action="status", **args):
        if action != "status":
            args["provider"] = "tuniu"
        return mcp_server.dispatch_tool("waygo_provider_auth", {"action": action, **args})

    def enable(self):
        home = provider_auth.tuniu_home(create=True)
        (home / ".tuniu-cli").mkdir()
        (home / ".tuniu-cli/auth.json").write_text("{}")
        return home

    def test_oauth_is_explicit_isolated_and_does_not_echo_cli_output(self):
        with patch("subprocess.run") as run, patch.object(tuniu.webbrowser, "open", return_value=True) as browser:
            self.assertEqual(self.auth()["providers"]["tuniu"]["state"], "login_required")
            with self.assertRaises(ValueError):
                self.auth("begin")
            with self.assertRaises(ValueError):
                self.auth("connect", confirm=True)
            run.assert_not_called()
            self.assertFalse((self.root / "state").exists())
            run.return_value = subprocess.CompletedProcess([], 0, ("sign in\n" + self.url).encode())
            begin = self.auth("begin", confirm=True)
            browser.assert_called_once_with(self.url)
            self.assertEqual(begin["state"], "pending")
            self.assertNotIn("challenge", str(begin))
            argv = run.call_args.args[0]
            self.assertEqual(argv[1:5], ["auth", "login", "--daemon", "--no-browser"])
            env = run.call_args.kwargs["env"]
            self.assertNotIn("outside-key", str(env))
            self.assertEqual(env["TUNIU_DISCOVERY_ENABLED"], "false")
            self.assertEqual(env["TUNIU_AUTH_TYPE"], "oauth")
            home = Path(env["HOME"])
            self.assertEqual(home, provider_auth.tuniu_home())
            self.assertNotEqual(home, self.root)
            (home / ".tuniu-cli").mkdir()
            (home / ".tuniu-cli/auth.json").write_text("{}")
            run.return_value = subprocess.CompletedProcess([], 0, b'{"result":{"authorized":true,"token":"private"}}')
            status = self.auth()["providers"]["tuniu"]
            self.assertTrue(status["authorized"])
            self.assertNotIn("private", str(status))
            self.assertNotIn("--daemon", run.call_args.args[0])
            run.return_value = subprocess.CompletedProcess([], 0, b"TUNIU_AUTH_LOGGED_OUT")
            self.assertTrue(self.auth("remove", confirm=True)["ok"])
            self.assertNotIn("--all", run.call_args.args[0])

    def test_oauth_rejects_unknown_urls_and_repeated_login(self):
        with patch.object(tuniu.webbrowser, "open") as browser, patch.object(tuniu, "_run") as run:
            for url in (self.url.replace(".cn/", ".cn.example.org/"), self.url.replace("S256", "plain"),
                        self.url + "&access_token=example", self.url.replace("https:", "http:")):
                run.return_value = (0, url)
                with self.assertRaisesRegex(ValueError, "未完成"):
                    self.auth("begin", confirm=True)
            browser.assert_not_called()
            pending = provider_auth.tuniu_home() / ".tuniu-cli/auth-pending"
            pending.mkdir(parents=True)
            tx = pending / "transaction.json"
            tx.write_text('{"expiresAt":9999999999999}')
            self.assertEqual(self.auth("begin", confirm=True)["state"], "pending")
            browser.assert_not_called()
            tx.write_text('{"expiresAt":1}')
            run.return_value = (0, self.url)
            browser.return_value = False
            self.assertEqual(self.auth("begin", confirm=True)["setup"], self.url)

    def test_flight_mcp_json_fee_and_no_unrelated_parameters(self):
        self.enable()
        payload = {"successCode": True, "data": [self.flight], "queryId": "private"}
        raw = json.dumps({"success": True, "result": {"content": [{"type": "text", "text": json.dumps(payload)}]}})
        with patch.object(tuniu, "_run", return_value=(0, raw)) as run:
            result = quick.quick_search(dict(self.route, kind="flight", transfers={
                "NKG": {"cash": 20}, "TFU": {"cash": 30}}), sources={"tuniu"})
        self.assertEqual(result["sources"]["tuniu"], "quoted")
        self.assertNotIn("private", str(result))
        args = run.call_args.args
        self.assertEqual(args[1:4], ("call", "flight", "searchLowestPriceFlight"))
        self.assertEqual(json.loads(args[-1]), {"departureCityName": "南京", "arrivalCityName": "成都",
                                                "departureDate": self.day})
        row, = result["quotes"]
        self.assertEqual((row["from_stop"], row["to_stop"], row["main_leg_min"]), ("NKG", "TFU", 155))
        self.assertEqual(row["ticket_total"], 760)
        self.assertEqual(row["cost"]["fee_detail"], "aggregate")
        self.assertEqual(row["cost"]["total"], 810)
        self.assertIn("税费合计", result["recommendation"]["message"])
        self.assertNotIn("airport_fee", row)

    def test_unconfirmed_tax_and_invalid_inventory_never_win(self):
        bad = [{"remainingSeats": "0"}, {"departureAirport": "浦东"}, {"arrivalTime": self.day + " 05:10"},
               {"departureTime": self.end + " 07:20"}, {"type": "经停"}, {"basePrice": "1xx"},
               {"cabinClass": "商务舱"}, {"currency": "USD"}, {"totalTax": "待定"}, {"flightNumber": "?"}]
        data = [dict(self.flight, **change) for change in bad] + [dict(self.flight, totalTax=None)]
        with patch.object(tuniu, "_call", return_value={"data": data}):
            result = quick.quick_search(self.route, sources={"tuniu"})
        row, = result["quotes"]
        self.assertNotIn("ticket_total", row)
        self.assertEqual(row["cost"]["fee_basis"], "unknown")
        self.assertIsNone(result["recommendation"]["lowest_total"])

    def test_train_second_class_only_and_integration_with_12306(self):
        row = {"trainNum": "G102", "departStationName": "南京南", "destStationName": "上海虹桥",
               "trainType": "direct", "departureTime": self.day + " 08:00", "arrivalTime": self.day + " 09:36",
               "price": {"edzPrice": "135.5"}, "seatAvailable": {"edzNum": 4}}
        with patch.object(tuniu, "_call", return_value={"data": [row, dict(row, trainNum="G111", seatAvailable={"edzNum": 0})]}) as call, \
                patch.object(provider_auth, "tuniu_status", return_value={"state": "configured"}), \
                patch.object(quick, "direct_rail_quotes", return_value={"status": "unavailable", "quotes": []}):
            r = quick.quick_search(dict(self.route, destination="上海", kind="train"), sources={"tuniu", "12306"})
        self.assertEqual(call.call_args.args[1], "train")
        q, = r["quotes"]
        self.assertEqual((q["source"], q["number"], q["base_fare"]), ("tuniu/train", "G102", 135.5))

    def test_hotel_prices_remain_independent_of_room_totals(self):
        self.enable()
        raw = json.dumps({"success": True, "result": {"structuredContent": self.hotel}})
        with patch.object(tuniu, "_run", return_value=(0, raw)) as run:
            r = quick.quick_search(dict(self.route, kind="hotel", end_date=self.end, adults=2), sources={"tuniu"})
            self.assertEqual(json.loads(run.call_args.args[-1]), {
                "cityName": "成都", "checkIn": self.day, "checkOut": self.end, "adultNum": 2})
            self.assertFalse(r["quotes"])
            self.assertEqual(r["status"], "reference_prices")
            self.assertEqual(r["unverified"]["tuniu"][0]["price_display"], "¥320起")
            self.assertNotIn("sensitive", str(r))
            group = quick.quick_search(dict(self.route, adults=2), sources={"tuniu"})
            self.assertEqual(group["sources"]["tuniu"], "unsupported_party")
            run.assert_called_once()

    def test_round_trip_includes_tuniu_but_does_not_assume_hotel_cost(self):
        def query(home, kind, params):
            if kind == "hotel":
                return self.hotel
            if params["departureDate"] == self.day:
                return {"data": [self.flight]}
            return {"data": [dict(self.flight, departureAirport="天府", arrivalAirport="禄口",
                                  departureTime=self.end + " 16:00", arrivalTime=self.end + " 18:30")]}
        with patch.object(tuniu, "_call", side_effect=query):
            result = decision.decide_trip(dict(self.route, end_date=self.end, stay="private"), sources={"tuniu"})
        self.assertEqual(result["plans"][0]["outbound"]["source"], "tuniu/flight")
        self.assertEqual(result["plans"][0]["return"]["source"], "tuniu/flight")
        self.assertIsNone(result["plans"][0]["cash"]["planned_total"])
        self.assertEqual(result["hotel_starting_prices"]["tuniu"][0]["basis"], "starting_price")

    def test_tickets_starting_price_has_its_own_date(self):
        self.enable()
        ticket = {"startDate": self.day, "endDate": self.end, "departsDate": self.end,
                  "ticketTypeName": "成人票", "startPrice": "50", "resId": "private"}
        data = {"scenic_name": "南京中山陵", "tickets": [ticket, dict(ticket, startDate=self.end)]}
        with patch.object(tuniu, "_run", return_value=(0, json.dumps({"success": True, "result": data}))) as run, \
                patch.object(quick, "discover", return_value={"places": [], "indexed_notes": []}):
            r = quick.quick_search(dict(kind="explore", destination="南京", guide_topic="中山陵",
                                        start_date=self.day), sources={"tuniu"})
        self.assertEqual(run.call_args.args[2:4], ("ticket", "query_cheapest_tickets"))
        self.assertEqual(json.loads(run.call_args.args[-1]), {"scenic_name": "南京中山陵", "depart_date": self.day})
        offer, = r["ticket_offers"]["tuniu"]
        self.assertEqual((offer["price_display"], offer["lowest_price_date"]), ("¥50起", self.end))
        self.assertNotIn("private", str(r))
        self.assertFalse(r["quotes"])

    def test_no_login_no_browser_no_public_credentials(self):
        with patch.object(tuniu, "_run") as run, patch.object(tuniu.webbrowser, "open") as browser:
            result = mcp_server.dispatch_tool("waygo_domestic_search",
                                              dict(self.route, kind="flight", providers=["tuniu"]))
            self.assertEqual(result["provider_auth"]["suggestions"]["tuniu"]["action"], "begin")
            self.assertFalse((self.root / "state").exists())
            self.enable()
            for path, args in (("domestic", dict(self.route, kind="flight")), ("quick", self.route),
                               ("decide", dict(self.route, end_date=self.end))):
                data = http_bridge.handle_api_post("/api/" + path, args, search_only=True)
                self.assertNotIn("provider_auth", data)
                self.assertNotIn("tuniu", str(data.get("sources", data.get("providers"))))
            run.assert_not_called()
            browser.assert_not_called()

    def test_expiry_timeout_and_invalid_response(self):
        self.enable()
        for code in (110, 111, 112):
            with patch.object(tuniu, "_run", return_value=(code, "not-for-chat")), \
                    patch.object(provider_auth, "tuniu_status", return_value={"state": "reconnect"}):
                result = domestic.domestic_search("flight", providers=["tuniu"], **self.route)
                self.assertEqual(result["provider_auth"]["suggestions"]["tuniu"]["action"], "reconnect")
                self.assertNotIn("not-for-chat", str(result))
        for failure in (subprocess.TimeoutExpired("private", 40), (0, '{"success":true,"result":{"isError":true}}')):
            with patch.object(tuniu, "_run", side_effect=[failure]):
                result = domestic.domestic_search("flight", providers=["tuniu"], **self.route)
                self.assertEqual(result["providers"]["tuniu"]["status"], "unavailable")
                self.assertNotIn("private", str(result))
                self.assertNotIn("provider_auth", result)


if __name__ == "__main__":
    unittest.main()
