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
from lib import fare_rules, quick, rail, transport_cost
from lib.feishu import build_rich_doc_spec


class QuickSearchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.start = (dt.date.today() + dt.timedelta(days=5)).isoformat()
        self.end = (dt.date.today() + dt.timedelta(days=7)).isoformat()
        self.args = {"depth": "fast", "origin": "上海", "destination": "北京", "start_date": self.start}
        env = mock.patch.dict(os.environ, {"WAYGO_HOME": tmp.name, "WAYGO_BRIDGE_PROVIDERS": ""})
        env.start()
        self.addCleanup(env.stop)
        for name, module, method in [
            ("fuel", transport_cost, "fuel_schedule"), ("weather", quick, "fetch_weather"), ("rail", rail, "query_12306_trains"),
            ("domestic", quick, "domestic_search"), ("wego", quick, "wego_quotes"),
            ("tourmind", quick, "tourmind_quotes"),
            ("supplier", quick, "supplier_search"),
        ]:
            patch = mock.patch.object(module, method)
            setattr(self, name, patch.start())
            self.addCleanup(patch.stop)
        self.fuel.return_value = fare_rules._FUEL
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
        self.tourmind.return_value = {"status": "unavailable", "quotes": []}
        self.supplier.return_value = {"status": "unavailable", "quotes": []}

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

    def priced_flight(self, **changes):
        flight = dict(self.flight, number="HO1253", from_stop="PVG", to_stop="PKX",
                      departure="17:50", arrival="20:15", base_fare=327)
        flight.update(changes)
        self.domestic.return_value["quotes"] = [flight]
        return flight

    def test_total_reverses_lowest_fare_and_keeps_inclusive_scenario(self):
        self.seat["price"] = 344
        self.priced_flight()
        data = mcp_server.dispatch_tool("waygo_quick_search", dict(self.args, preference="price"))
        rec = data["recommendation"]
        self.assertEqual(rec["lowest_fare"], "flight-1")
        self.assertEqual(rec["price_basis"], "total")
        self.assertEqual(rec["amount_by_mode"], {"flight": 576, "train": 357})
        self.assertEqual(rec["pick"], rec["lowest_total"])
        self.assertIn("D32", rec["pick"])
        self.assertEqual(rec["if_included"]["pick"], rec["pick"])
        self.assertEqual(rec["if_included"]["flight_amount"], 376)
        air = next(q for q in data["quotes"] if q["mode"] == "flight")
        self.assertNotIn("hidden_cash_costs", air)
        self.assertIsNone(quick.compare_quotes(data["quotes"])["lowest_true_cash"])
        cost = air["cost"]
        self.assertEqual(cost["status"], "estimated")
        self.assertEqual((cost["airport_fee"], cost["fuel_surcharge"]), (50, 150))
        self.assertEqual((cost["origin_transfer"], cost["dest_transfer"]), (10, 39))
        self.assertEqual(cost["metro_anchors"], {"origin": "上海人民广场", "dest": "北京西单"})
        self.assertEqual(cost["total_if_included"], 376)
        self.assertIn("¥219", rec["message"])
        self.assertNotIn("transfers", self.domestic.call_args.kwargs)
        self.assertEqual(list(self.home.iterdir()), [])
        # With the same quotes, a time-sensitive traveler might switch if the fare is inclusive.
        default = quick.quick_search(self.args)["recommendation"]
        self.assertIn("D32", default["pick"])
        self.assertEqual(default["if_included"]["pick"], "flight-1")

    def test_default_full_prefers_verified_air_fees_but_keeps_estimates(self):
        q = self.priced_flight(base_fare=200)
        self.wego.return_value = {"ok": True, "complete": True, "quotes": [
            dict(q, id="official", platform="Wego", source="wego/flight", base_fare=570,
                 hidden_cash_costs={"ticket_fees": 0})]}
        result = quick.quick_search(dict(self.args, depth="full", preference="price"))
        self.wego.assert_called_once()
        rec = result["recommendation"]
        self.assertTrue(rec["requires_verified_fees"])
        self.assertEqual(rec["verified_flight_price"], 570)
        self.assertEqual(rec["amount_by_mode"]["flight"], 619)
        self.assertEqual(rec["if_included"]["flight_amount"], 249)
        self.assertEqual(rec["if_included"]["pick"], q["id"])
        self.assertEqual(rec["lowest_verified_flight"], "official")

    def test_confirmed_transfers_fees_and_door_to_door_time(self):
        self.priced_flight(from_stop="上海 浦东T2", to_stop="北京 大兴")
        legs = {"PVG": {"cash": 0, "minutes": 60, "buffer_min": 120}, "PKX": {"cash": 5, "minutes": 40},
                "上海松江": {"cash": 45, "minutes": 25, "buffer_min": 30}, "北京": {"cash": 10, "minutes": 15}}
        args = dict(self.args, preference="price", transfers=legs, flight_fees={"HO1253": {"included": True}})
        with mock.patch.dict(os.environ, {"WAYGO_BRIDGE_PROVIDERS": "12306,fliggy"}):
            data = http_bridge.handle_api_post("/api/quick", args, search_only=True)
        cost = next(q["cost"] for q in data["quotes"] if q["mode"] == "flight")
        self.assertEqual((cost["total"], cost["ticket_fees"], cost["status"]), (332, 0, "complete"))
        self.assertEqual(cost["door_to_door_min"], 365)
        self.assertEqual(data["recommendation"]["time_basis"], "door_to_door")
        self.assertEqual(data["recommendation"]["pick"], "flight-1")
        self.assertNotIn("if_included", data["recommendation"])
        self.assertNotIn("PVG", str(self.domestic.call_args))
        self.assertNotIn("flight_fees", self.domestic.call_args.kwargs)
        legs["PVG"]["estimated"] = True
        args["flight_fees"]["flight-1"] = {"airport_fee": 50, "fuel_surcharge": 80}
        data = quick.quick_search(args)
        self.assertIn("D32", data["recommendation"]["pick"])
        cost = next(q["cost"] for q in data["quotes"] if q["mode"] == "flight")
        self.assertEqual((cost["total"], cost["status"]), (462, "estimated"))
        self.fuel.assert_not_called()

    def test_cli_explicit_fees_and_provider_zero_are_not_added_twice(self):
        flight = self.priced_flight()
        options = ["quick", "--origin", "上海", "--destination", "北京", "--start", self.start, "--kind", "flight",
                   "--transfers", '{"PVG":{"cash":0},"PKX":{"cash":0}}',
                   "--flight-fees", '{"HO1253":{"airport_fee":50,"fuel_surcharge":150}}']
        for total in (527, 327):
            with mock.patch.object(sys, "stdout", new_callable=io.StringIO) as stream:
                self.assertEqual(waygo.main(options), 0)
            cost = json.loads(stream.getvalue())["quotes"][0]["cost"]
            self.assertEqual(cost["total"], total)
            self.assertNotIn("total_if_included", cost)
            flight["hidden_cash_costs"] = {"ticket_fees": 0}
        self.fuel.assert_not_called()

    def test_missing_transfers_use_only_shared_components(self):
        self.priced_flight(departure="06:40")
        data = quick.quick_search(dict(self.args, preference="price"))
        rec = data["recommendation"]
        self.assertEqual(rec["price_basis"], "subtotal")
        self.assertEqual(rec["components"], ["ticket_fees", "dest_transfer"])
        self.assertEqual(rec["amount_by_mode"], {"flight": 566, "train": 343})
        self.assertIsNone(rec["lowest_total"])
        self.assertIn("暂不能判定", rec["message"])
        cost = next(q["cost"] for q in data["quotes"] if q["mode"] == "flight")
        self.assertIsNone(cost["total"])
        self.assertEqual(cost["missing"], ["origin_transfer"])
        # A personal quote must not be mixed with a different starting point for rail.
        data = quick.quick_search(dict(self.args, transfers={"PVG": {"cash": 10}}))
        self.assertTrue(all(q["cost"]["total"] is None for q in data["quotes"]))
        self.assertTrue(all(not q["cost"]["metro_anchors"] for q in data["quotes"]))

    def test_no_stale_or_international_tax_and_no_incomplete_winner(self):
        flight = self.priced_flight()
        self.fuel.return_value = None
        data = quick.quick_search(dict(self.args, kind="flight"))
        self.assertEqual(data["quotes"][0]["cost"]["missing"], ["ticket_fees"])
        self.assertIsNone(data["recommendation"]["lowest_total"])
        self.fuel.return_value = fare_rules._FUEL
        flight.update(to_stop="HKG")
        data = quick.quick_search(dict(self.args, destination="香港", kind="flight"))
        self.assertIsNone(data["quotes"][0]["cost"]["ticket_fees"])
        flight.update(to_stop="PKX", departure="06:00", base_fare=1)
        self.domestic.return_value["quotes"].append(dict(flight, id="day", departure="12:00", base_fare=330))
        data = quick.quick_search(dict(self.args, preference="price"))
        self.assertIn("D32", data["recommendation"]["pick"])
        self.assertEqual(data["recommendation"]["lowest_by_mode"]["flight"], "day")

    def test_reject_bad_costs_before_any_lookup(self):
        for extra in ({"transfers": {"北京": {"cash": x}}} for x in (-1, True, float("inf"), float("nan"), 0.001, "5")):
            with self.assertRaises(ValueError):
                quick.quick_search(dict(self.args, **extra))
        for extra in ({"included": 1}, {"included": False}, {"airport_fee": 50},
                      {"included": True, "airport_fee": 50, "fuel_surcharge": 30},
                      {"airport_fee": 0, "fuel_surcharge": -20}):
            with self.assertRaises(ValueError):
                quick.quick_search(dict(self.args, flight_fees={"CA1234": extra}))
        self.weather.assert_not_called()
        self.domestic.assert_not_called()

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
        self.tourmind.side_effect = TimeoutError("never print this")
        self.weather.side_effect = TimeoutError("never print this")
        self.domestic.side_effect = OSError("never print this")
        self.wego.return_value = {"ok": True, "complete": False, "quotes": [self.flight]}
        result = quick.quick_search(self.args)
        self.assertEqual(result["weather"]["status"], "unavailable")
        self.assertEqual(result["sources"]["tourmind"], "timeout")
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
