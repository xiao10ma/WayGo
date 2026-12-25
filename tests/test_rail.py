"""Offline tests for the optional rail provider and the WayGo data flow."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import mcp_server
from lib import rail
from lib.storage import create_trip, load_trip, save_trip, update_trip


def ticket(code="G1", price=57, left="有", seat="二等座"):
    return {
        "start_date": "2030-05-01", "start_train_code": code,
        "from_station": "上海虹桥", "to_station": "杭州东",
        "start_time": "08:00", "arrive_time": "09:03", "lishi": "01:03",
        "prices": [{"seat_name": seat, "num": left, "price": price}],
    }


class RailTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.server = Path(tmp.name) / "fake provider.py"
        env = mock.patch.dict(os.environ, {
            "WAYGO_HOME": tmp.name, "WAYGO_NODE": sys.executable,
            "WAYGO_12306_MCP": str(self.server), "FEISHU_APP_SECRET": "fake-secret",
        })
        env.start()
        self.addCleanup(env.stop)
        self.trip = create_trip("周末", "上海", "杭州", "2030-05-01", "2030-05-02", trip_id="test")
        self.manual = {"id": "manual", "base_fare": 120, "mode": "flight"}
        self.trip["price_quotes"] = [self.manual]
        save_trip(self.trip)

    def provider(self, text):
        # Use Python as the optional child process to test real stdio without npm or network.
        self.server.write_text("""
import json, os
assert "FEISHU_APP_SECRET" not in os.environ
def send(**msg):
    print(json.dumps(dict(jsonrpc="2.0", **msg)), flush=True)
init = json.loads(input())
assert init["method"] == "initialize"
send(id=init["id"], result={"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}})
ready = json.loads(input())
assert ready["method"] == "notifications/initialized" and "id" not in ready
req = json.loads(input())
assert req["method"] == "tools/call" and req["params"]["name"] == "get-tickets"
assert req["params"]["arguments"] == {
    "date": "2030-05-01", "fromStation": "上海", "toStation": "杭州", "format": "json"
}
send(method="notifications/tools/list_changed")
send(id=req["id"], result={"content": [{"type": "text", "text": %r}]})
""" % text, encoding="utf-8")

    def cli(self, *args, stdin=""):
        return subprocess.run(
            [sys.executable, str(SCRIPTS / "waygo.py"), *args],
            text=True, input=stdin, capture_output=True, timeout=10,
        )

    def test_stdio_cli_and_mcp_comparison(self):
        self.provider(json.dumps([ticket("G1", 68), ticket("G2", 52, "7")]))
        res = self.cli("trains", "--trip", "test", "--limit", "1")
        self.assertEqual(res.returncode, 0, res.stderr)
        data = json.loads(res.stdout)
        self.assertFalse(data["saved"])
        self.assertEqual(load_trip("test"), self.trip)
        self.assertEqual([q["base_fare"] for q in data["quotes"]], [52])
        self.assertEqual(json.loads(self.cli("compare", stdin=res.stdout).stdout)["count"], 1)
        self.assertNotEqual(self.cli("compare", "--trip", "test", stdin=res.stdout).returncode, 0)
        self.assertEqual(load_trip("test"), self.trip)

        call = mcp_server.dispatch_tool
        for _ in range(2):
            saved = call("waygo_train_quotes", {"trip_id": "test", "save": True})
            self.assertTrue(saved["saved"])
        self.assertEqual(load_trip("test")["price_quotes"][0], self.manual)
        compared = call("waygo_compare_quotes", {"trip_id": "test"})
        self.assertEqual(compared["count"], 3)
        self.assertEqual(compared["lowest_base_fare"]["base_fare"], 52)
        self.assertIsNone(compared["fastest_door_to_door"])
        self.assertEqual(json.loads(self.cli("compare", "--trip", "test").stdout)["items"], compared["items"])
        snapshot = saved["price_snapshot"]
        self.assertEqual(snapshot[0]["key"], saved["quotes"][0]["id"])
        monitored = call("waygo_monitor_trip", {"trip_id": "test", "skip_weather": True, "price_snapshot": snapshot})
        self.assertEqual(monitored["price_diff"]["changes"][0]["current_price"], 52)
        preview = call("waygo_feishu_sync", {"trip_id": "test"})
        self.assertTrue(preview["dry_run"])
        self.assertEqual(preview["actions"]["bitable"]["tables"]["quotes"]["row_count"], 3)

    def test_filter_before_limit_and_preserve_empty(self):
        invalid = [ticket(left=left) for left in ("无", "0", "候补", "--", "", None)]
        invalid += [ticket(price=price) for price in (None, -1, 0, True, "待定")]
        invalid += [ticket(seat="一等座")]
        self.provider(json.dumps(invalid))
        empty = rail.train_quotes(trip_id="test", save=True)
        self.assertTrue(empty["ok"])
        self.assertEqual(empty["quotes"], [])
        self.assertFalse(empty["saved"])
        self.assertEqual(load_trip("test"), self.trip)
        self.provider(json.dumps(invalid + [ticket("G5"), ticket("G5")]))
        result = rail.train_quotes(origin="上海市", destination="杭州市", depart_date="2030-05-01")
        self.assertEqual(result["count"], 1)
        self.assertEqual(result["quotes"][0]["duration"], "01:03")

    def test_cli_monitor_accepts_matching_query_only(self):
        self.provider(json.dumps([ticket()]))
        raw = self.cli("trains", "--trip", "test").stdout
        cmd = ("monitor", "--trip", "test", "--skip-weather", "--snapshot-json")
        first = self.cli(*cmd, raw)
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(load_trip("test")["price_snapshots"][0]["items"], json.loads(raw)["price_snapshot"])
        update_trip("test", {"start_date": "2030-05-02"})
        self.assertNotEqual(self.cli(*cmd, raw).returncode, 0)
        self.assertEqual(len(load_trip("test")["price_snapshots"]), 1)

    def test_provider_errors_use_link_and_never_clear_quotes(self):
        self.assertFalse(rail.rail_configured())
        for text in (None, "Error: login required", "{}", "[null]", '[{"start_date":"2020-01-01"}]'):
            with self.subTest(text=text):
                if text is not None:
                    self.provider(text)
                response = mcp_server.handle_rpc({
                    "id": 1, "jsonrpc": "2.0", "method": "tools/call",
                    "params": {"name": "waygo_train_quotes", "arguments": {"trip_id": "test", "save": True}},
                })["result"]
                self.assertTrue(response["isError"])
                data = json.loads(response["content"][0]["text"])
                self.assertFalse(data["saved"])
                self.assertIn("kyfw.12306.cn", data["url"])
                self.assertEqual(load_trip("test"), self.trip)
        self.assertNotEqual(self.cli("compare", "--trip", "test", stdin=json.dumps(data)).returncode, 0)
        self.assertEqual(load_trip("test"), self.trip)

    def test_timeout_and_concurrent_trip_edit(self):
        self.server.write_text("import time; time.sleep(5)", encoding="utf-8")
        with mock.patch.object(rail, "_TIMEOUT", 0.1):
            self.assertFalse(rail.train_quotes(trip_id="test", save=True)["ok"])
        self.assertEqual(load_trip("test"), self.trip)

        async def change_destination(*args):
            update_trip("test", {"destination": "南京"})
            return [ticket()]

        with mock.patch.object(rail, "_get_tickets", change_destination):
            with self.assertRaisesRegex(ValueError, "已变更"):
                rail.train_quotes(trip_id="test", save=True)
        self.assertEqual(load_trip("test")["destination"], "南京")
        self.assertEqual(load_trip("test")["price_quotes"], [self.manual])

    def test_bad_requests_do_not_start_provider(self):
        for args in ({"limit": 0}, {"limit": 21}, {"save": "false"}, {"origin": "其他出发地"}):
            with self.assertRaises(ValueError):
                rail.train_quotes(trip_id="test", **args)
        with self.assertRaises(ValueError):
            rail.train_quotes(origin="上海", destination="杭州", depart_date="2030-05-01", save=True)
        update_trip("test", {"scope": "international"})
        with self.assertRaises(ValueError):
            rail.train_quotes(trip_id="test")

    def test_geocode_returns_map_input_without_key(self):
        point = {"lat": 30.25, "lng": 120.14, "coord_sys": "wgs84", "source": "photon"}
        with mock.patch("mcp_server.geocode_place", return_value=point):
            stop = mcp_server.dispatch_tool("waygo_geocode_place", {"place": "西湖", "city": "杭州"})
        self.assertEqual(stop, {"name": "西湖", "city": "杭州", **point})

    def test_tool_discovery_and_confirmation(self):
        for version in ("2024-11-05", "2025-06-18", "2025-11-25"):
            result = mcp_server.handle_rpc({"method": "initialize", "id": 1, "params": {"protocolVersion": version}})
            self.assertEqual(result["result"]["protocolVersion"], version)
        tools = mcp_server.handle_rpc({"method": "tools/list", "id": 2})["result"]["tools"]
        names = {t["name"] for t in tools}
        self.assertEqual(len(names), len(tools))
        self.assertTrue({"waygo_train_quotes", "waygo_geocode_place"} <= names)
        with mock.patch("mcp_server.sync_trip_to_feishu") as sync:
            for tool in ("waygo_feishu_sync", "waygo_render_route_map"):
                with self.assertRaisesRegex(ValueError, "confirm"):
                    mcp_server.dispatch_tool(tool, {"trip_id": "test", "confirm": "false"})
            sync.assert_not_called()


if __name__ == "__main__":
    unittest.main()
