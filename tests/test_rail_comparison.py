"""The original live 12306 tool must never rank a guessed transfer or a missing fare."""

import datetime as dt
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import http_bridge
import mcp_server
import waygo
from lib import rail12306
from lib.feishu import build_bitable_payload
from lib.pricing import compare_quotes, render_comparison_markdown
from lib.storage import create_trip, load_trip


def row(code, price="O010000021", available="有", can_buy="Y"):
    parts = [""] * 40
    parts[3] = code
    parts[6:12] = ["AOH", "HGH", "08:00", "09:00", "01:00", can_buy]
    parts[30], parts[39] = available, price
    return "|".join(parts)


class RailComparisonTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.date = (dt.date.today() + dt.timedelta(days=2)).isoformat()
        self.query = dict(origin="上海", destination="杭州", depart_date=self.date, to_quotes=True)
        self.rows = [row("G1"), row("G2", ""), row("G3", available="无"), row("G4", can_buy="N")]
        data = {"data": {"result": self.rows, "map": {"AOH": "上海虹桥", "HGH": "杭州东"}}}
        for mocked in (patch.dict(os.environ, {"WAYGO_HOME": temp.name}),
                       patch.object(rail12306, "_load_12306_stations", return_value={}),
                       patch.object(rail12306, "_fetch_raw_12306", return_value=data),
                       patch("socket.create_connection", side_effect=AssertionError("unexpected network"))):
            mocked.start()
            self.addCleanup(mocked.stop)

    def cli(self, *extra):
        argv = ["12306", "--origin", "上海", "--destination", "杭州", "--date", self.date, "--to-quotes", *extra]
        with patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertEqual(waygo.main(argv), 0)
            return json.loads(out.getvalue())

    def test_all_entry_points_keep_only_the_ticket_price(self):
        for res in (rail12306.query_12306_trains(**self.query), self.cli(),
                    mcp_server.dispatch_tool("waygo_12306_query", self.query),
                    http_bridge.handle_api_post("/api/12306/query", self.query)):
            self.assertEqual(len(res["trains"]), 4)
            q, = res["compare_quotes"]
            self.assertEqual(q["base_fare"], 100)
            self.assertEqual(q["hidden_cash_costs"], {})
            self.assertEqual(q["time_breakdown"], {"main_leg_min": 60})
            comp = compare_quotes([q])
            self.assertIsNone(comp["lowest_true_cash"])
            self.assertIsNone(comp["fastest_door_to_door"])
            self.assertEqual(comp["items"][0]["cash_display"], "接驳费待补")
            transfers = {"上海虹桥": {"cash": 0, "minutes": 10, "buffer_min": 20},
                         "杭州东": {"cash": 3.25, "minutes": 15}}
            full = compare_quotes([q], transfers)
            self.assertEqual(full["lowest_true_cash"]["true_cash_total"], 103.25)
            self.assertEqual(full["fastest_door_to_door"]["door_to_door_min"], 105)

    def test_missing_fares_never_create_or_save_a_quote(self):
        self.rows[:] = [row("G2", ""), row("G3", "O000000012"), row("G4", "O010000021", available="无")]
        trip = create_trip("周末", "上海", "杭州", self.date, self.date, trip_id="no-fare")
        for codes in ([], ["G2", "G3", "G4"]):
            args = dict(self.query, quote_train_codes=codes, save_to_trip=trip["trip_id"])
            res = mcp_server.dispatch_tool("waygo_12306_query", args)
            self.assertEqual(len(res["trains"]), 3)
            self.assertIsNone(res["summary"]["cheapest"])
            self.assertEqual(res["compare_quotes"], [])
            self.assertNotIn("saved_to_trip", res)
            self.assertEqual(load_trip(trip["trip_id"]), trip)

    def test_explicit_costs_and_partial_inputs(self):
        args = dict(self.query, origin_transfer_cny=0, dest_transfer_cny=5.25)
        for result in (self.cli("--origin-transfer", "0", "--dest-transfer", "5.25"),
                       mcp_server.dispatch_tool("waygo_12306_query", args),
                       http_bridge.handle_api_post("/api/12306/query", args)):
            comp = compare_quotes(result["compare_quotes"])
            self.assertEqual(comp["lowest_true_cash"]["true_cash_total"], 105.25)
            self.assertIsNone(comp["fastest_door_to_door"])
        partial = rail12306.query_12306_trains(**self.query, origin_transfer_cny=0)
        self.assertIsNone(compare_quotes(partial["compare_quotes"])["lowest_true_cash"])
        for value in (True, -1, float("inf"), float("nan"), 1.234):
            with self.subTest(value=value), self.assertRaises(ValueError):
                mcp_server.dispatch_tool("waygo_12306_query", dict(self.query, dest_transfer_cny=value))

    def test_no_schema_injects_transfers(self):
        tool = next(t for t in mcp_server.TOOLS if t["name"] == "waygo_12306_query")
        post = http_bridge.build_openapi_spec()["paths"]["/api/12306/query"]["post"]
        for schema in (tool["inputSchema"], post["requestBody"]["content"]["application/json"]["schema"]):
            for key in ("origin_transfer_cny", "dest_transfer_cny", "origin_transfer_min", "dest_transfer_min", "buffer_min"):
                self.assertNotIn("default", schema["properties"][key])

    def test_saved_ticket_keeps_pending_costs_until_station_inputs_are_provided(self):
        trip = create_trip("周末", "上海", "杭州", self.date, self.date, trip_id="rail")
        result = mcp_server.dispatch_tool("waygo_12306_query", dict(self.query, save_to_trip=trip["trip_id"]))
        self.assertEqual(result["trip_total_quotes"], 1)
        saved = load_trip(trip["trip_id"])
        record, = build_bitable_payload(saved)["tables"]["quotes"]["records"]
        self.assertNotIn("硬性隐性现金", record)
        self.assertNotIn("真实落地总现金", record)
        self.assertIn("接驳费待补", record["退改与备注"])
        comp = mcp_server.dispatch_tool("waygo_compare_quotes", dict(
            trip_id=trip["trip_id"], transfers={"上海虹桥": {"cash": 0}, "杭州东": {"cash": 5.25}}))
        self.assertIn("¥5.25", comp["markdown"])
        self.assertEqual(comp["lowest_true_cash"]["true_cash_total"], 105.25)
        self.assertEqual(load_trip(trip["trip_id"]), saved)

    def test_pre_upgrade_quotes_do_not_reintroduce_assumed_costs(self):
        old = dict(id="12306-g1-2030-01-01", label="[最快直达] 12306 G1 (上海虹桥→杭州东 08:00-09:00)",
                   platform="12306", mode="train", base_fare=100,
                   hidden_cash_costs={"origin_transfer": 25, "dest_transfer": 20})
        for item in (old, dict(old, base_fare=0), dict(old, source="12306_live", base_fare=None)):
            result = compare_quotes([item])
            self.assertIsNone(result["lowest_true_cash"])
            self.assertIn("重新查票", render_comparison_markdown(result))
        manual = dict(old, id="manual", label="已核实车票", base_fare=200)
        self.assertEqual(compare_quotes([old, manual])["lowest_true_cash"]["id"], "manual")
        self.assertEqual(old["hidden_cash_costs"], {"origin_transfer": 25, "dest_transfer": 20})

    def test_available_seat_with_unknown_price_cannot_borrow_a_sold_out_fare(self):
        # Second class is available but only first class has a price.
        fields = row("G8", "M011700000").split("|")
        fields[31] = "无"
        self.rows[:] = ["|".join(fields)]
        result = rail12306.query_12306_trains(**self.query, quote_train_codes=["G8"])
        self.assertTrue(result["trains"][0]["has_available"])
        self.assertIsNone(result["summary"]["cheapest"])
        self.assertEqual(result["compare_quotes"], [])
