"""One Agent call, no credentials, network, personal profile or HTML."""

from __future__ import annotations

import datetime as dt
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import http_bridge
import mcp_server
import waygo
from lib import quick, rail
from lib.feishu import build_rich_doc_spec


class QuickSearchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.start = (dt.date.today() + dt.timedelta(days=5)).isoformat()
        self.end = (dt.date.today() + dt.timedelta(days=7)).isoformat()
        self.args = {"origin": "上海", "destination": "北京", "start_date": self.start}
        env = mock.patch.dict(os.environ, {"WAYGO_HOME": tmp.name, "WAYGO_BRIDGE_PROVIDERS": ""})
        env.start()
        self.addCleanup(env.stop)
        for name, module, method in [
            ("weather", quick, "fetch_weather"), ("rail", rail, "query_12306_trains"),
            ("domestic", quick, "domestic_search"), ("wego", quick, "wego_quotes"),
        ]:
            patch = mock.patch.object(module, method)
            setattr(self, name, patch.start())
            self.addCleanup(patch.stop)
        self.weather.return_value = {"ok": True, "days": [{"date": self.start}], "plan_b": {"packing_hints": []},
                                     "date_change_advisory": {"should_confirm_date": False}}
        self.seat = {"label": "二等座", "price": 340, "availability": "有", "available": True}
        self.train = {"depart_date": self.start, "train_code": "D32", "can_buy": True,
                      "from_station": "上海松江", "to_station": "北京", "seats": {"ze": self.seat},
                      "depart_time": "21:14", "arrive_time": "09:40", "duration": "12:26"}
        self.rail.return_value = {"ok": True, "deep_link": "https://kyfw.12306.cn/", "trains": [self.train]}
        self.flight = {"id": "flight-1", "platform": "飞猪", "source": "fliggy/flight", "mode": "flight",
                       "label": "EX100", "base_fare": 350, "main_leg_min": 145}
        self.domestic.return_value = {"ok": True, "providers": {"fliggy": {"status": "quoted"}},
                                      "quotes": [self.flight, dict(self.flight, id="express", base_fare=550, main_leg_min=120)]}
        self.wego.return_value = {"ok": False}

    def test_mobile_handbook_with_incomplete_fares(self):
        trip = dict(self.args, trip_id="test", end_date=self.end, price_quotes=[self.flight])
        spec = build_rich_doc_spec(trip, planning_style="flexible")
        self.assertIn("税费待核", str(spec))
        self.assertNotIn("最低真实落地价", str(spec))
        self.flight["trip_query"] = {"destination": "深圳"}
        self.assertNotIn("EX100", str(build_rich_doc_spec(trip, planning_style="flexible")))

    def test_agent_selects_best_without_setup_or_double_query(self):
        result = mcp_server.handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "waygo_quick_search", "arguments": self.args}})
        self.assertFalse(result["result"]["isError"])
        data = json.loads(result["result"]["content"][0]["text"])
        self.assertEqual(data["status"], "results")
        self.assertEqual(data["offers_checked"], 3)
        rec = data["recommendation"]
        self.assertEqual(rec["pick"], "flight-1")
        self.assertEqual(rec["fastest_leg"], "express")
        self.assertIn("¥10", rec["message"])
        cheapest = next(q for q in data["quotes"] if q["id"] == rec["lowest_fare"])
        self.assertEqual(cheapest["arrival_day_offset"], 1)
        self.assertNotIn("hidden_cash_costs", cheapest)
        self.assertIsNone(quick.compare_quotes(data["quotes"])["lowest_true_cash"])
        self.assertFalse(data["saved"])
        self.assertEqual(list(self.home.iterdir()), [])
        self.rail.assert_called_once()
        self.domestic.assert_called_once()
        self.wego.assert_not_called()

    def test_preference_and_seat_checks(self):
        r = quick.quick_search(dict(self.args, preference="time"))
        self.assertEqual(r["recommendation"]["pick"], "express")
        r = quick.quick_search(dict(self.args, preference="price"))
        self.assertEqual(r["recommendation"]["pick"], r["recommendation"]["lowest_fare"])
        for seat in [dict(self.seat, available=False), dict(self.seat, price="3xx"), dict(self.seat, availability="无")]:
            self.train["seats"]["ze"] = seat
            r = quick.quick_search(dict(self.args, kind="train"))
            self.assertEqual(r["quotes"], [])
        self.assertEqual(self.domestic.call_count, 2)
        self.wego.assert_not_called()

    def test_rain_gates_search_until_confirmed(self):
        self.weather.return_value["date_change_advisory"]["should_confirm_date"] = True
        r = quick.quick_search(self.args)
        self.assertEqual(r["status"], "confirm_dates")
        self.rail.assert_not_called()
        self.domestic.assert_not_called()
        self.wego.assert_not_called()
        r = quick.quick_search(dict(self.args, keep_dates=True))
        self.assertEqual(r["status"], "results")

    def test_failed_sources_do_not_hide_other_results(self):
        self.weather.side_effect = TimeoutError("never print this")
        self.domestic.side_effect = OSError("never print this")
        self.wego.return_value = {"ok": True, "complete": False, "quotes": [self.flight]}
        result = quick.quick_search(self.args)
        self.assertEqual(result["weather"]["status"], "unavailable")
        self.assertEqual(result["sources"]["wego"], "partial")
        self.assertEqual(len(result["quotes"]), 1)
        self.assertNotIn("never print this", str(result))
        self.wego.return_value = {"ok": True, "complete": True, "quotes": [dict(self.flight, platform="Wego", source="wego/flight")]}
        result = quick.quick_search(self.args)
        self.assertEqual(result["sources"]["wego"], "quoted")

    def test_hotel_does_not_share_origin_or_rank_masked_rates(self):
        self.domestic.return_value = {"quotes": [], "providers": {"fliggy": {
            "status": "reference", "candidates": [{"name": "旅店", "price_display": "¥3x"}]}}}
        self.wego.return_value = {"ok": True, "complete": True, "quotes": [{
            "id": "room", "mode": "hotel", "platform": "Wego", "label": "酒店两晚",
            "base_fare": 600, "source": "wego/hotel"}]}
        r = quick.quick_search(dict(self.args, kind="hotel", end_date=self.end, adults=2))
        self.assertEqual(r["recommendation"]["basis"], "stay_total")
        self.assertEqual(r["offers_checked"], 1)
        self.assertIn("¥3x", str(r["unverified"]))
        self.assertNotIn("上海", str(self.domestic.call_args) + str(self.wego.call_args))
        self.rail.assert_not_called()

    def test_host_controls_upstreams_and_rejects_private_parameters(self):
        post = http_bridge.handle_api_post
        r = post("/api/quick", self.args, search_only=True)
        self.assertEqual(r["status"], "no_verified_prices")
        self.assertEqual(r["sources"], {})
        for extra in ({"trip_id": "sample"}, {"save": True}, {"keep_dates": "yes"}, {"sources": ["wego"]},
                      {"providers": ["ctrip"]}, {"origin": "上海;查询其他信息"}, {"kind": "hotel"}):
            with self.assertRaises(ValueError):
                post("/api/quick", dict(self.args, **extra), search_only=True)
        self.weather.assert_not_called()
        self.rail.assert_not_called()
        with mock.patch.dict(os.environ, {"WAYGO_BRIDGE_PROVIDERS": "weather,12306"}):
            data = post("/api/quick", self.args, search_only=True)
            self.assertEqual(list(data["sources"]), ["12306"])
        self.domestic.assert_not_called()
        self.wego.assert_not_called()

    def test_cli_presale_and_no_flight_for_train_only(self):
        self.rail.return_value = {"ok": False, "reason": "beyond_presale_window", "presale_release_date": self.end}
        with mock.patch.object(sys, "stdout", new_callable=io.StringIO) as stream:
            self.assertEqual(waygo.main(["quick", "--origin", "上海", "--destination", "北京",
                                        "--start", self.start, "--kind", "train"]), 0)
            r = json.loads(stream.getvalue())
        self.assertEqual(r["rail_release_date"], self.end)
        self.assertIn("12306_train", r["links"])
        self.domestic.assert_not_called()
        self.wego.assert_not_called()


if __name__ == "__main__":
    unittest.main()
