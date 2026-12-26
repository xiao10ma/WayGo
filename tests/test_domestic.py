"""Offline examples for the domestic search, guide and read-only bridge contracts."""

from __future__ import annotations

import datetime as dt
import http.client
import io
import json
import os
import sys
import tempfile
import threading
import unittest
from email.message import Message
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import http_bridge
import mcp_server
import waygo
from lib import domestic
from lib.feishu import build_trip_card
from lib.guides import travel_guides
from lib.pricing import compare_quotes, current_quotes
from lib.storage import create_trip, load_trip, save_trip, update_trip


class DomesticTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = mock.patch.dict(os.environ, {"WAYGO_HOME": tmp.name, "WAYGO_BRIDGE_PROVIDERS": "",
                                           "WENDAO_API_KEY": "", "TRIPAI_API_KEY": ""})
        env.start()
        self.addCleanup(env.stop)
        today = dt.date.today()
        self.start = (today + dt.timedelta(days=5)).isoformat()
        self.end = (today + dt.timedelta(days=7)).isoformat()
        self.trip = create_trip("PRIVATE", "上海", "北京", self.start, self.end, trip_id="sample",
                                travelers=["SENSITIVE"])
        self.trip["price_quotes"] = [{"id": "keep", "platform": "manual", "base_fare": 600}]
        save_trip(self.trip)
        self.segment = {
            "depCityName": "上海", "arrCityName": "北京", "depStationCode": "PVG", "arrStationCode": "PKX",
            "depDateTime": self.start + " 06:45:00", "arrDateTime": self.start + " 08:55:00",
            "transportType": "飞机", "marketingTransportNo": "CA8322", "seatClassName": "经济舱", "quantity": "8",
        }
        self.item = {"journeys": [{"journeyType": "直达", "segments": [self.segment]}],
                     "ticketPrice": "360.00", "jumpUrl": "https://router.feizhu.com/ws/abc123"}
        self.markdown = (
            f"##### [国航](<https://m.ctrip.com/html5/flight/pages/middle?triptype=1&dcode=SHA&acode=BJS"
            f"&ddate={self.start}&dfltno=CA8322&cabin=ECONOMY&price=350>)\n"
            "- 起飞：上海 浦东T2 06:45\n- 到达：北京 大兴 08:55\n- 飞行时间：2h10m\n- 价格：**￥350**\n"
        )

    def flyai(self, *items):
        return json.dumps({"status": 0, "systemMessage": "体验模式", "data": {"itemList": items}})

    def test_parallel_search_save_and_monitor(self):
        def cli(provider, args, *, local):
            self.assertTrue(local)
            if provider == "meituan":
                raise PermissionError("never print this")
            self.assertIn("--dep-date", args)
            return self.flyai(self.item, self.item)
        with mock.patch.object(domestic, "_run", side_effect=cli) as run, \
                mock.patch.object(domestic, "_wendao", return_value=self.markdown) as query:
            args = {"kind": "flight", "trip_id": "sample"}
            r = mcp_server.dispatch_tool("waygo_domestic_search", args)
            self.assertEqual(self.trip, load_trip("sample"))
            self.assertEqual([q["base_fare"] for q in r["quotes"]], [350, 360])
            self.assertEqual(r["providers"]["meituan"]["status"], "authorization_required")
            self.assertEqual(len(r["price_snapshot"]), 2)
            self.assertNotIn("never print this", str(r))
            self.assertNotIn("SENSITIVE", str(run.call_args_list))
            self.assertNotIn("PRIVATE", str(query.call_args_list))
            for _ in range(2):
                saved = domestic.domestic_search(**args, save=True)
                self.assertTrue(saved["saved"])
            with mock.patch.object(domestic, "_wendao", side_effect=TimeoutError):
                partial = domestic.domestic_search(**args, save=True)
                self.assertEqual([q["platform"] for q in partial["quotes"]], ["飞猪"])
            self.assertEqual(len(current_quotes(load_trip("sample"))), 3)
            with mock.patch.object(sys, "stdout", new_callable=io.StringIO) as out:
                waygo.main(["monitor", "--trip", "sample", "--skip-weather", "--snapshot-json", json.dumps(saved)])
                self.assertEqual(len(json.loads(out.getvalue())["price_diff"]["changes"]), 2)
        changed = update_trip("sample", {"start_date": self.end})
        self.assertEqual(current_quotes(changed), self.trip["price_quotes"])

    def test_fee_checks(self):
        with mock.patch.object(domestic, "_run", return_value=self.flyai(self.item)):
            q = domestic.domestic_search("flight", trip_id="sample", providers=["fliggy"])["quotes"][0]
        access = {"PVG": {"cash": 20, "buffer_min": 90, "minutes": 60}, "PKX": {"cash": 25, "minutes": 30}}
        self.assertIsNone(compare_quotes([q], access)["lowest_true_cash"])
        self.assertIn("税费待核", str(build_trip_card({**self.trip, "price_quotes": [q]})))
        q["hidden_cash_costs"] = {"ticket_fees": 70}
        self.assertIsNone(compare_quotes([q])["lowest_true_cash"])
        priced = compare_quotes([q], access)["lowest_true_cash"]
        self.assertEqual(priced["true_cash_total"], 475)
        self.assertEqual(priced["door_to_door_min"], 310)
        q["hidden_cash_costs"]["ticket_fees"] = -1
        with self.assertRaises(ValueError):
            compare_quotes([q], access)

    def test_masked_or_mismatched_items_are_not_prices(self):
        values = ["3xx", "350起", "约360", 0, -1, "NaN", True, "35.505", None]
        items = [dict(self.item, ticketPrice=v) for v in values]
        items.extend([dict(self.item, currency="USD"), dict(self.item, jumpUrl="https://router.feizhu.com.evil/")])
        for field, val in [("depCityName", "深圳"), ("depDateTime", self.end + " 07:15:00"),
                           ("quantity", "0"), ("seatClassName", "公务舱"), ("stopInfos", ["停靠"])]:
            items.append(dict(self.item, journeys=[{"journeyType": "直达", "segments": [dict(self.segment, **{field: val})]}]))
        with mock.patch.object(domestic, "_run", return_value=self.flyai(*items)):
            result = domestic.domestic_search("flight", trip_id="sample", providers=["fliggy"], save=True)
        self.assertFalse(result["saved"])
        self.assertEqual(result["price_snapshot"], [])
        self.assertEqual(result["providers"]["fliggy"]["candidates"][0]["price_display"], "3xx")
        self.assertEqual(self.trip, load_trip("sample"))
        for a, b in [(self.start, self.end), ("BJS", "CAN"), ("price=350", "price=5"),
                     ("￥350", "￥3XX"), ("m.ctrip.com", "m.ctrip.com.fake"), ("ECONOMY", "BUSINESS")]:
            self.assertEqual(domestic._ctrip_flights(self.markdown.replace(a, b), "上海", "北京", self.start), [])

    def test_train_and_hotel_reference_data(self):
        self.segment.update(transportType="火车", seatClassName="二等座", marketingTransportNo="G14",
                            depStationShortName="上海虹桥", arrStationShortName="北京南", quantity=None)
        self.item["price"] = "3xx"
        with mock.patch.object(domestic, "_run", return_value=self.flyai(self.item)):
            r = domestic.domestic_search("train", trip_id="sample", providers=["fliggy"])
            self.assertEqual(r["count"], 0)
            self.assertEqual(r["providers"]["fliggy"]["status"], "reference")
        self.item["price"] = "553.50"
        self.segment["quantity"] = "有"
        with mock.patch.object(domestic, "_run", return_value=self.flyai(self.item)):
            q = domestic.domestic_search("train", trip_id="sample", providers=["fliggy"])["quotes"][0]
            self.assertEqual(q["base_fare"], 553.50)
            self.assertIsNone(compare_quotes([q])["lowest_true_cash"])
        with mock.patch.object(domestic, "_run", return_value=self.flyai({"name": "酒店", "price": "¥3x"})), \
                mock.patch.object(domestic, "_wendao", return_value="约300元 [链接](<https://m.ctrip.com/?days=1>)") as get:
            r = domestic.domestic_search("hotel", trip_id="sample", providers=["fliggy", "ctrip"], adults=2, save=True)
            self.assertNotIn("上海", str(get.call_args))
            self.assertNotIn("days=1", str(r))
            self.assertIn(self.end, r["links"]["ctrip_hotel"])
            self.assertEqual(r["quotes"], [])
            self.assertFalse(r["saved"])

    def test_failure_and_concurrent_edit(self):
        with mock.patch.object(domestic, "_run", side_effect=FileNotFoundError), \
                mock.patch.object(domestic, "_wendao", side_effect=TimeoutError):
            result = mcp_server.handle_rpc({"method": "tools/call", "id": 1, "params": {
                "name": "waygo_domestic_search", "arguments": {"kind": "train", "trip_id": "sample", "save": True}}})
            self.assertTrue(result["result"]["isError"])
            self.assertIn("12306_train", str(result))
            self.assertEqual(self.trip, load_trip("sample"))

        def changed(*args, **kwargs):
            update_trip("sample", {"title": "changed"})
            return self.flyai(self.item)
        with mock.patch.object(domestic, "_run", side_effect=changed), self.assertRaises(ValueError):
            domestic.domestic_search("flight", trip_id="sample", save=True, providers=["fliggy"])
        self.assertEqual(load_trip("sample")["title"], "changed")

    def test_network_adapter_boundaries(self):
        response = io.BytesIO(self.markdown.encode())
        response.headers = Message()
        response.headers["Content-Type"] = "text/markdown"
        with mock.patch("urllib.request.build_opener") as opener:
            opener.return_value.open.return_value = response
            self.assertEqual(domestic._wendao("test"), self.markdown.strip())
            request = opener.return_value.open.call_args.args[0]
            self.assertEqual(json.loads(request.data), {"token": "", "query": "test"})
        with mock.patch.object(domestic.provider_auth, "command", return_value=["mttravel"]), \
                mock.patch.object(domestic.provider_auth, "credential", return_value=("fake-secret", "cli")), \
                mock.patch("subprocess.run") as run, mock.patch.dict(os.environ, {"WENDAO_API_KEY": "private"}):
            run.return_value = mock.Mock(returncode=0, stdout="¥4XX起".encode())
            r = domestic.domestic_search("hotel", trip_id="sample", providers=["meituan"])
            self.assertEqual(r["providers"]["meituan"]["reference_text"], "¥4XX起")
            self.assertNotIn("private", str(run.call_args))
            self.assertNotIn("fake-secret", str(run.call_args))
            self.assertFalse(r["quotes"])
            run.return_value = mock.Mock(returncode=3, stdout=b"fake-secret")
            failed = domestic.domestic_search("train", trip_id="sample", providers=["meituan"])
            self.assertFalse(failed["ok"])
            self.assertNotIn("fake-secret", str(failed))

    def test_invalid_requests_make_no_calls(self):
        with mock.patch.object(domestic, "_query") as call:
            for fields in [{"limit": True}, {"save": "true"}, {"start_date": self.start}, {"adults": 2},
                           {"providers": ["other"]}, {"providers": ["ctrip", "ctrip"]}]:
                with self.assertRaises(ValueError):
                    domestic.domestic_search("flight", trip_id="sample", **fields)
            call.assert_not_called()

    def test_public_mode_allowlist_and_no_storage(self):
        spec = http_bridge.build_openapi_spec(search_only=True)
        self.assertEqual(set(spec["paths"]), http_bridge.SEARCH_PATHS)
        payload = {"kind": "flight", "start_date": self.start, "origin": "上海", "destination": "北京"}
        post = http_bridge.handle_api_post
        with mock.patch.object(domestic, "_query") as call:
            result = post("/api/domestic", payload, search_only=True)
            self.assertEqual(result["mode"], "links_only")
            self.assertIn("ctrip_flight", result["links"])
            for extra in ({"providers": ["ctrip"]}, {"trip_id": "sample"}, {"save": True}, {"token": "secret"}):
                with self.assertRaises(ValueError):
                    post("/api/domestic", dict(payload, **extra), search_only=True)
            with self.assertRaises(ValueError):
                post("/api/guides", {"trip_id": "sample", "destination": "上海"}, search_only=True)
            for path in ["/api/monitor", "/api/feishu/sync", "/api/reminders", "/api/12306/query", "/api/amap/route"]:
                with self.assertRaises(KeyError):
                    post(path, {"trip_id": "sample"}, search_only=True)
            call.assert_not_called()
            with mock.patch.dict(os.environ, {"WAYGO_BRIDGE_PROVIDERS": "ctrip"}):
                call.return_value = ([], {"reference_text": "核价"})
                r = post("/api/domestic", payload, search_only=True)
                self.assertEqual(list(r["providers"]), ["ctrip"])
                with mock.patch.object(http_bridge, "_UPSTREAM_SLOTS", threading.Semaphore(0)):
                    busy = post("/api/domestic", payload, search_only=True)
                    self.assertEqual(busy["mode"], "links_only")
                    self.assertEqual(call.call_count, 1)
        self.assertEqual(self.trip, load_trip("sample"))

    def test_http_bridge_only_exposes_stateless_routes(self):
        handler = http_bridge.make_handler("service-test", "http://localhost", search_only=True)
        with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server, mock.patch.object(handler, "log_message"):
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
            thread.start()

            def request(path, payload=None, auth=True):
                client = http.client.HTTPConnection(*server.server_address, timeout=3)
                try:
                    headers = {"Authorization": "Bearer service-test"} if auth else {}
                    client.request("GET" if payload is None else "POST", path,
                                   None if payload is None else json.dumps(payload), headers)
                    reply = client.getresponse()
                    return reply.status, json.loads(reply.read())
                finally:
                    client.close()

            try:
                self.assertNotIn("status", request("/health")[1])
                self.assertNotIn("/api/monitor", request("/openapi.json")[1]["paths"])
                self.assertEqual(request("/api/feishu/sync", {"confirm": True})[0], 404)
                self.assertEqual(request("/api/domestic", {}, auth=False)[0], 401)
                self.assertEqual(request("/api/guides", {"destination": "北京", "save": True})[0], 400)
                data = {"kind": "flight", "origin": "上海", "destination": "北京", "start_date": self.start}
                status, result = request("/api/domestic", data)
                self.assertEqual(status, 200)
                self.assertEqual(result["mode"], "links_only")
            finally:
                server.shutdown()
                thread.join()

    def test_guide_import_deduplication_and_scope(self):
        short = {"url": "分享 http://xhslink.com/a/Example1?share_id=private", "summary": "广告合作",
                 "published": (dt.date.today() - dt.timedelta(days=181)).isoformat()}
        long = {"url": "https://www.xiaohongshu.com/discovery/item/" + "a" * 24 + "?xsec_token=private"}
        notes = [short, long, dict(long, summary="注意排队")]
        result = mcp_server.dispatch_tool("waygo_travel_guides", {"trip_id": "sample", "notes": notes})
        self.assertEqual(len(result["notes"]), 2)
        self.assertNotIn("private", str(result))
        self.assertTrue(result["notes"][0]["older_than_180_days"])
        self.assertTrue(result["notes"][0]["check_promotion"])
        self.assertEqual(result["notes"][1]["summary"], "注意排队")
        self.assertEqual(load_trip("sample"), self.trip)
        travel_guides(trip_id="sample", notes=notes, save=True)
        self.assertEqual(len(travel_guides(trip_id="sample")["notes"]), 2)
        update_trip("sample", {"destination": "杭州"})
        self.assertEqual(travel_guides(trip_id="sample")["notes"], [])
        with self.assertRaises(ValueError):
            travel_guides(destination="北京", notes=[{"url": "https://xhslink.com.example.org/a/12345"}])


if __name__ == "__main__":
    unittest.main()
