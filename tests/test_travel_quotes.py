"""Deterministic provider and pricing tests. No network or private config required."""

from __future__ import annotations

import datetime as dt
import io
import json
import os
import sys
import tempfile
import unittest
from email.message import Message
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import mcp_server
from lib import routemap, wego
from lib.feishu import build_bitable_payload, build_doc_lines, build_trip_card
from lib.pricing import compare_quotes, current_quotes, render_comparison_markdown
from lib.storage import create_trip, load_trip, save_trip, update_trip


class TravelQuoteTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = mock.patch.dict(os.environ, {"WAYGO_HOME": tmp.name, "AMAP_API_KEY": ""})
        env.start()
        self.addCleanup(env.stop)
        self.start = (dt.date.today() + dt.timedelta(days=6)).isoformat()
        self.end = (dt.date.today() + dt.timedelta(days=8)).isoformat()
        self.trip = create_trip("测试", "上海", "北京", self.start, self.end, trip_id="weekend",
                                travelers=["PRIVATE NAME"])
        self.trip["price_quotes"] = [{"id": "manual", "mode": "train", "base_fare": 700}]
        save_trip(self.trip)
        self.flight = {
            "status": "complete",
            "search": {"id": "F", "resultUrl": "https://www.wego.cn/flights", "legs": [{
                "departureCityCode": "SHA", "arrivalCityCode": "BJS", "date": self.start,
            }]},
            "trips": [{"pricePerPerson": 500, "taxInclusive": True, "currencySymbol": "CNY", "legs": [{
                "departureAirportCode": "PVG", "arrivalAirportCode": "PKX", "durationMinutes": 145,
                "departureTime": "22:00", "arrivalTime": "00:25", "dayOffset": 1, "stopsCount": 0,
                "airlineName": "Example", "airlineCode": "XY",
            }]}],
        }
        self.hotel = {
            "status": "complete", "searchId": "H",
            "search": {"city": {"code": "BJS"}, "checkIn": self.start, "checkOut": self.end,
                       "roomsCount": 1, "guestsCount": 2},
            "hotels": [{"id": 2, "name": "Example", "currencyCode": "CNY",
                        "price": {"amountPerNight": 150, "taxInclusive": True, "taxAmountPerNight": 10}}],
        }

    def provider(self, tool, **params):
        if tool == "places_find_location":
            return {"results": [{"type": "city", "cityCode": params["query"]}]}
        if tool == "flights_search":
            if "newSearch" in params:
                return {"search": {"id": "F"}, "status": "created", "pollAgainInSeconds": 0}
            self.assertEqual(params["searchId"], "F")
            self.assertEqual(params["filters"]["stops"], [0])
            return self.flight
        if tool == "hotels_search":
            return self.hotel
        if tool == "hotels_get_search_link":
            return {"searchUrl": "https://www.wego.cn/hotels"}
        self.fail(f"Unexpected MCP call {tool}")

    def test_http_sse_and_json(self):
        body = json.dumps({"id": 1, "result": {"structuredContent": {"status": "created"}}}).encode()
        for content_type, payload in (("application/json", body), ("text/event-stream", b"event: message\ndata: " + body + b"\n\n")):
            response = io.BytesIO(payload)
            response.headers = Message()
            response.headers["Content-Type"] = content_type
            with mock.patch("urllib.request.urlopen", return_value=response):
                self.assertEqual(wego._call("flights_search")["status"], "created")

    def test_search_save_compare_and_reschedule(self):
        with mock.patch.object(wego, "_call", side_effect=self.provider) as calls:
            call = mcp_server.dispatch_tool
            flight = call("waygo_flight_quotes", {"trip_id": "weekend"})
            self.assertEqual(self.trip, load_trip("weekend"))
            self.assertEqual(flight["quotes"][0]["arrival_day_offset"], 1)
            self.hotel["hotels"].extend([
                {"currencyCode": "USD", "price": {"amountPerNight": 1, "taxInclusive": True}},
                {"currencyCode": "CNY", "price": {"amountPerNight": 1, "taxInclusive": False}},
            ])
            stay = call("waygo_hotel_quotes", {"trip_id": "weekend", "adults": 2, "save": True})
            self.assertEqual(stay["count"], 1)
            self.assertEqual(stay["quotes"][0]["base_fare"], 300)
            self.assertEqual(stay["price_snapshot"][0]["price"], 300)
            for _ in range(2):
                call("waygo_flight_quotes", {"trip_id": "weekend", "save": True})
            self.assertNotIn("PRIVATE NAME", str(calls.call_args_list))
            self.assertNotIn("weekend", str(calls.call_args_list))

        trip = load_trip("weekend")
        self.assertEqual(len(trip["price_quotes"]), 3)
        self.assertEqual(trip["price_quotes"][0]["id"], "manual")
        result = call("waygo_compare_quotes", {"trip_id": "weekend"})
        self.assertEqual(result["lowest_hotel"]["true_cash_total"], 300)
        self.assertEqual(result["lowest_base_fare"]["base_fare"], 500)
        self.assertEqual(result["lowest_true_cash"]["id"], "manual")
        self.assertIn("接驳费待补", result["markdown"])
        self.assertIn("接驳费待补", str(build_trip_card(trip)))
        self.assertIn("接驳费待补", str(build_doc_lines(trip)))
        records = build_bitable_payload(trip)["tables"]["quotes"]["records"]
        self.assertNotIn("真实落地总现金", next(r for r in records if r["方式"] == "flight"))
        updated = update_trip("weekend", {"destination": "杭州"})
        self.assertEqual(current_quotes(updated), [self.trip["price_quotes"][0]])
        self.assertEqual(len(updated["price_quotes"]), 3)

    def test_partial_wrong_route_and_failures_preserve_file(self):
        self.flight.update(status="incomplete", pollAgainInSeconds=0)
        with mock.patch.object(wego, "_call", side_effect=self.provider):
            partial = wego.wego_quotes("flight", trip_id="weekend", save=True)
            self.assertFalse(partial["complete"])
            self.assertFalse(partial["saved"])
            self.assertEqual(partial["price_snapshot"], [])
            self.flight["search"]["legs"][0]["date"] = self.end
            self.assertFalse(wego.wego_quotes("flight", trip_id="weekend", save=True)["ok"])
        with mock.patch.object(wego, "_call", side_effect=TimeoutError):
            failed = wego.wego_quotes("hotel", trip_id="weekend", save=True)
            self.assertIn("ctrip_hotel", failed["links"])
        self.assertEqual(load_trip("weekend"), self.trip)

    def test_reject_ambiguous_or_invalid_queries(self):
        with mock.patch.object(wego, "_call") as request:
            for fields in ({"save": "true"}, {"limit": 0}, {"adults": 3}, {"end_date": self.start}):
                with self.assertRaises(ValueError):
                    wego.wego_quotes("hotel", trip_id="weekend", **fields)
            request.assert_not_called()

    def test_station_specific_transfers_are_read_only(self):
        with mock.patch.object(wego, "_call", side_effect=self.provider):
            quotes = wego.wego_quotes("flight", trip_id="weekend")["quotes"]
        unpriced = compare_quotes(quotes)
        self.assertIsNone(unpriced["lowest_true_cash"])
        self.assertIsNone(unpriced["fastest_door_to_door"])
        self.assertIn("待补", render_comparison_markdown(unpriced))
        access = {"PVG": {"cash": 0, "minutes": 45, "buffer_min": 90}, "PKX": {"cash": 85, "minutes": 40}}
        result = compare_quotes(quotes, access)
        self.assertEqual(result["lowest_true_cash"]["true_cash_total"], 585)
        self.assertEqual(result["fastest_door_to_door"]["door_to_door_min"], 320)
        self.assertEqual(quotes[0]["hidden_cash_costs"], {"ticket_fees": 0})
        del access["PVG"]["buffer_min"]
        self.assertIsNone(compare_quotes(quotes, access)["fastest_door_to_door"])
        access["PVG"]["cash"] = -1
        with self.assertRaises(ValueError):
            compare_quotes(quotes, access)

    def test_price_monitor_matches_across_other_searches(self):
        def record(key, price):
            return mcp_server.dispatch_tool("waygo_monitor_trip", {
                "trip_id": "weekend", "skip_weather": True, "price_snapshot": [{"key": key, "price": price}],
            })["price_diff"]["changes"][0]
        record("rail", 400)
        record("rail", 380)
        record("hotel", 90)
        self.assertEqual(record("rail", 300)["delta"], -80)

    def test_map_provider_fallback_and_no_guessed_fare(self):
        points = [{"coord_sys": "wgs84", "lat": 31.23, "lng": 121.47},
                  {"coord_sys": "wgs84", "lat": 31.20, "lng": 121.32}]
        leg = {"distance_km": 20.0, "duration_min": 30, "source": "osrm", "mode": "driving"}
        with (mock.patch("lib.routemap.load_config", return_value={"amap_api_key": "dummy"}),
              mock.patch("lib.routemap._geocode_amap", side_effect=TimeoutError),
              mock.patch("lib.routemap._geocode_photon", side_effect=points),
              mock.patch("lib.routemap._fetch_amap_leg", side_effect=TimeoutError),
              mock.patch("lib.routemap._fetch_osrm_leg", return_value=leg)):
            route = routemap.transfer_route("上海", "人民广场", "上海虹桥站")
        self.assertEqual(route["minutes"], 30)
        self.assertIsNone(route["cash"])
        self.assertNotIn("dummy", str(route))
        lat, lng = routemap.wgs84_to_gcj02(31.23, 121.47)
        gps = routemap._gps({"lat": lat, "lng": lng, "coord_sys": "gcj02"})
        self.assertAlmostEqual(gps[0], 31.23, places=5)
        self.assertAlmostEqual(gps[1], 121.47, places=5)


if __name__ == "__main__":
    unittest.main()
