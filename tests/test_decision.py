"""Network-free round trip scenarios through the real MCP, CLI and bridge entry points."""

import datetime as dt
import io
import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import http_bridge
import mcp_server
import waygo
from lib import access, decision, quick, rail12306, transport_cost


class TripTests(unittest.TestCase):
    def setUp(self):
        start = dt.date.today() + dt.timedelta(days=3)
        self.dates = [(start + dt.timedelta(days=i)).isoformat() for i in range(3)]
        self.req = dict(origin="北京", destination="杭州", start_date=self.dates[0], end_date=self.dates[-1])
        self.out = [self.train("G539", "07:44", "12:19", 661), self.train("G557", "19:04", "23:29", 578)]
        self.back = [self.train("G554", "16:33", "21:20", 673, True), self.train("G32", "09:33", "13:58", 630, True)]
        self.rail = self.mock(quick, "direct_rail_quotes")
        self.rail.side_effect = lambda a, b, d: {"status": "quoted", "quotes": self.out if a == "北京" else self.back}
        self.tm = self.mock(quick, "tourmind_quotes")
        self.rooms = []
        self.air = []
        self.tm.side_effect = self.tourmind
        self.sources = {"12306", "tourmind"}

    def mock(self, obj, key):
        p = patch.object(obj, key)
        self.addCleanup(p.stop)
        return p.start()

    def tourmind(self, product, **kw):
        if product == "hotel":
            return {"status": "room_rates", "quotes": [], "room_offers": self.rooms, "hotels_priced": len(self.rooms)}
        return {"status": "quoted", "quotes": self.air if kw["origin"] == "北京" else []}

    def train(self, number, dep, arr, price, back=False):
        stops = ("杭州东", "北京南") if back else ("北京南", "杭州西")
        diff = dt.datetime.strptime(arr, "%H:%M") - dt.datetime.strptime(dep, "%H:%M")
        return dict(id=number, label=number, source="12306_live", platform="12306", mode="train", currency="CNY",
                    base_fare=price, availability="有", from_stop=stops[0], to_stop=stops[1],
                    departure=dep, arrival=arr, arrival_day_offset=int(arr < dep), main_leg_min=diff.seconds // 60)

    def room(self, name, amount):
        return dict(platform="TourMind", hotel="杭州甲酒店", room=name, room_total=amount, tax_inclusive=None,
                    check_in_date=self.dates[0], check_out_date=self.dates[-1],
                    currency="CNY", room_count=1, adults=1, children=0)

    def decide(self, **opts):
        return decision.decide_trip(dict(self.req, **opts), sources=self.sources)

    def test_full_inventory_strategy_and_hard_limits(self):
        # Do not shortlist to the two cheapest from a single provider before ranking.
        self.out += [self.train("late", "15:00", "21:45", 590), self.train("late2", "16:00", "21:50", 601)]
        self.back.append(self.train("night", "19:36", "09:40", 378, True))
        r = self.decide()
        self.assertEqual(r["status"], "transport_only")
        self.assertEqual(r["excluded"]["overnight"], 1)
        self.assertEqual(r["pairs_checked"], 8)
        self.assertEqual({s for p in r["plans"] for s in p["strategies"]}, {"price", "balanced", "comfort"})
        selected = r["plans"][r["recommended"]]
        self.assertEqual((selected["outbound"]["id"], selected["return"]["id"]), ("G539", "G554"))
        self.assertIsNone(selected["cash"]["planned_total"])
        self.assertIsNone(selected["cash"]["remaining"])
        self.assertIsNone(selected["play_min"])
        self.assertEqual(self.decide(strategy="price")["plans"][0]["outbound"]["id"], "G557")
        self.assertEqual(self.decide(arrive_by="11:00")["missing_legs"], ["outbound"])
        only, = self.decide(arrive_by="14:00", return_after="15:00")["plans"]
        self.assertEqual(len(only["strategies"]), 3)
        self.assertNotIn("hotel", r["sources"])

    def test_private_room_filters_and_no_tax_invention(self):
        self.rooms = [self.room("Standard Shared Dormitory", 42), self.room("单人床位", 60),
                      self.room("其它", 80), self.room("标准大床房", 494.82),
                      dict(self.room("大床房", 99), adults=2), dict(self.room("大床房", 80), currency="USD"),
                      dict(self.room("大床房", 55), check_in_date=self.dates[1])]
        r = self.decide(stay="private", budget=2500, max_nightly=250, hotel_keyword="甲酒店")
        for plan in r["plans"]:
            self.assertEqual(plan["hotel"]["room"], "标准大床房")
            self.assertEqual(plan["cash"]["lodging"], 494.82)
            self.assertIn("hotel_taxes_and_charges", plan["cash"]["missing"])
            self.assertEqual(plan["cash"]["budget_status"], "unknown")
        self.assertEqual(self.decide(stay="private", max_nightly=240)["status"], "transport_only")
        self.assertEqual(self.decide(stay="shared_ok")["plans"][0]["hotel"]["room_type"], "shared")
        self.assertTrue(any(c.args[0] == "hotel" and c.kwargs["origin"] == "" for c in self.tm.call_args_list))

    def test_amounts_in_fen_and_daily_windows(self):
        days = [dict(date=d, commute_min=30, cash=10) for d in self.dates]
        req = dict(stay="arranged", stay_cost=458.12, other_budget=500, budget=2500.12, days=days,
                   arrive_by="13:00", return_after="15:00",
                   outbound_transfers={"北京南": {"cash": 3}, "杭州西": {"cash": 9, "minutes": 42}},
                   return_transfers={"杭州东": {"cash": 5, "minutes": 23}, "北京南": {"cash": 3}})
        p, = self.decide(**req)["plans"]
        self.assertEqual(p["cash"]["tickets"], 1334)
        self.assertEqual(p["cash"]["planned_total"], 2342.12)
        self.assertEqual(p["cash"]["remaining"], 158)
        self.assertEqual([day["play_min"] for day in p["days"]], [379, 630, 365])
        self.assertEqual(p["play_min"], 1374)
        r = self.decide(**dict(req, budget=2300))
        self.assertEqual((r["status"], r["recommended"], r["plans"]), ("over_budget", None, []))
        self.assertEqual(r["closest"]["cash"]["over_by"], 42.12)
        del days[0]["cash"]
        self.assertIsNone(self.decide(**req)["plans"][0]["cash"]["remaining"])

    def test_verified_air_only_and_no_overnight(self):
        self.out.clear()
        def flight(code, dep, arr, price, **kw):
            return dict(self.train(code, dep, arr, price), mode="flight", source="tourmind/flight",
                        platform="TourMind", from_stop="PKX", to_stop="HGH", **kw)
        self.air.extend([flight("JD5908", "22:20", "00:25", 241.73, hidden_cash_costs={"ticket_fees": 200}),
                         flight("unknown", "10:30", "12:15", 5),
                         flight("bad", "09:00", "11:00", 20, ticket_total=21, hidden_cash_costs={"ticket_fees": 100})])
        self.assertEqual(self.decide()["status"], "no_round_trip")
        self.air.append(flight("MU5190", "18:30", "20:35", 507.52, hidden_cash_costs={"ticket_fees": 200},
                               ticket_total=707.52))
        r = self.decide()
        self.assertEqual(r["excluded"], {"overnight": 1, "unverified_flight_fees": 1, "invalid_quote": 1})
        for p in r["plans"]:
            self.assertEqual(p["outbound"]["ticket_total"], 707.52)
            self.assertEqual(p["outbound"]["cost"]["fee_detail"], "aggregate")

    def test_never_share_fees_across_two_sellers(self):
        a = dict(self.out[0], mode="flight", number="MU5190", source="fliggy/flight")
        b = dict(a, source="ctrip/flight", id="second")
        req = dict(self.req, flight_fees={"MU5190": {"included": True}, a["id"]: {"airport_fee": 50, "fuel_surcharge": 150}})
        first, second = transport_cost.cost_quotes([a, b], req)
        self.assertEqual(first["cost"]["ticket_fees"], 200)
        self.assertIsNone(second["cost"]["ticket_fees"])
        self.assertIsNone(second["cost"]["fee_source"])

    def test_rain_blocks_all_searches_and_query_injection(self):
        forecast = self.mock(quick, "_forecast")
        forecast.return_value = {"advisory": {"should_confirm_date": True}}
        self.sources.add("weather")
        for opts in ({"stay_cost": 10}, {"budget": True}, {"budget": float("nan")}, {"days": [{"date": "xx"}]},
                     {"days": [{"date": self.dates[0], "stops": ["a"]}]}, {"arrive_by": "27:45"},
                     {"providers": ["wego"]}, {"trip_weather": {}}, {"save": True}, {"adults": 2},
                     {"end_date": self.dates[0]}, {"flight_fees": {"test": {"included": True}}}):
            with self.assertRaises(ValueError):
                self.decide(**opts)
        forecast.assert_not_called()
        self.assertEqual(self.decide(stay="private")["status"], "confirm_dates")
        forecast.assert_called_once_with("杭州", self.dates[0], self.dates[-1])
        self.rail.assert_not_called()
        self.tm.assert_not_called()
        self.decide(keep_dates=True)
        self.assertEqual(self.rail.call_count, 2)

    def test_mcp_http_and_cli_host_limits(self):
        with patch.dict(os.environ, {"WAYGO_BRIDGE_PROVIDERS": "12306"}):
            r = http_bridge.handle_api_post("/api/decide", self.req, search_only=True)
            self.assertEqual(r["sources"]["outbound"], {"12306": "quoted"})
            self.tm.assert_not_called()
            self.assertIn("/api/decide", http_bridge.build_openapi_spec(search_only=True)["paths"])
            with patch.object(quick, "_forecast", return_value={"advisory": {"should_confirm_date": True}}):
                output = mcp_server.dispatch_tool("waygo_decide_trip", self.req)
                self.assertEqual(output["status"], "confirm_dates")
                with patch.object(sys, "stdout", new_callable=io.StringIO) as buf:
                    waygo.main(["decide", "--origin", "北京", "--destination", "杭州", "--start", self.dates[0],
                                "--end", self.dates[-1], "--budget", "2500", "--stay", "private"])
                self.assertEqual(json.loads(buf.getvalue())["status"], "confirm_dates")
        self.assertEqual(self.rail.call_count, 2)

    def test_daily_route_privacy_reverse_anchors_and_partial(self):
        self.sources.add("amap")
        points = self.mock(access, "_resolve")
        points.return_value = {"id": "test"}
        routes = self.mock(access, "_route")
        routes.side_effect = [{"minutes": 17, "cash": 4}, {"minutes": 9, "cash": 2}]
        with patch.object(quick, "access_routes", side_effect=lambda rows, req, key: (rows, "partial")) as arms, \
             patch.dict(os.environ, {"AMAP_API_KEY": "local-test"}):
            r = self.decide(origin_place="甲广场", destination_place="乙酒店",
                            days=[{"date": self.dates[1], "stops": ["乙酒店", "断桥", "白堤"]}])
        self.assertNotIn("乙酒店", str(self.tm.call_args_list))
        self.assertNotIn("甲广场", str(self.rail.call_args_list))
        self.assertTrue(any(c.args[1]["origin_place"] == "乙酒店" for c in arms.call_args_list))
        d = r["plans"][0]["days"][1]
        self.assertEqual((d["commute_min"], d["cash"], d["play_min"]), (26, 6, 634))
        self.assertIsNone(r["plans"][0]["days"][0]["commute_min"])

    def test_rail_price_raw_samples_and_invalid_count(self):
        for raw, amount in [("O066100021O066103000", 661), ("O067300021O067303036", 673)]:
            self.assertEqual(rail12306.parse_12306_price_chunks(raw)["ze"], amount)
        self.assertNotIn("ze", rail12306.parse_12306_price_chunks("O00001bad!"))


if __name__ == "__main__":
    unittest.main()
