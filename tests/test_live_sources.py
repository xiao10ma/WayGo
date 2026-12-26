"""Network-free contracts for opt-in sources and Wego's per-seller prices."""

import datetime as dt
import io
import json
import os
import sys
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import http_bridge
from lib import access, amap, discovery, domestic, fliggy_top, quick, routemap, wego
from lib.pricing import evaluate_quote


class LiveSourceTests(unittest.TestCase):
    def setUp(self):
        self.day = (dt.date.today() + dt.timedelta(days=3)).isoformat()
        self.req = {"origin": "上海", "destination": "北京", "start_date": self.day}
        self.flight = {"mode": "flight", "platform": "示例", "number": "HO1253", "label": "HO1253",
                       "id": "air", "source": "fliggy/flight", "from_stop": "PVG", "to_stop": "PKX",
                       "main_leg_min": 145, "base_fare": 570, "departure": "17:50", "arrival": "20:15",
                       "hidden_cash_costs": {"ticket_fees": 0}}
        empty = mock.patch.dict(os.environ, {key: "" for key in (*fliggy_top._FIELDS, "TAVILY_API_KEY",
                                                               "AMAP_API_KEY", "WAYGO_BRIDGE_PROVIDERS")})
        empty.start()
        self.addCleanup(empty.stop)

    def test_open_maps_skip_config_and_use_operator_endpoints(self):
        def lookup(url, **kwargs):
            self.assertTrue(url.startswith("https://geo.example/api/?"))
            name = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["q"][0].split()[-1]
            return {"features": [{"properties": {"name": name, "city": "杭州市"},
                                  "geometry": {"coordinates": [120.123456 if name == "甲" else 120.131234, 30.1]}}]}

        env = {"AMAP_API_KEY": "secret", "WAYGO_PHOTON_URL": "https://geo.example/api/",
               "WAYGO_OSRM_DRIVING_URL": "https://route.example/route/v1/driving/"}
        with mock.patch.dict(os.environ, env), mock.patch.object(amap, "_get_amap_key") as credential, \
             mock.patch.object(amap, "_http_json", side_effect=lookup), \
             mock.patch.object(routemap, "_http_json", return_value={"routes": [{"duration": 300, "distance": 1330}]}) as route:
            result = http_bridge.handle_api_post("/api/amap/route", dict(
                city="杭州", origin="甲", destination="乙", mode="driving", map_provider="open"))
            credential.assert_not_called()
            self.assertTrue(route.call_args.args[0].startswith("https://route.example/route/v1/driving/120.123456,"))
        self.assertNotIn("secret", str(result))
        self.assertEqual(result["modes"]["driving"]["duration_min"], 5)
        self.assertIsNone(result["modes"]["driving"]["taxi_cost_cny"])
        self.assertIn("OpenStreetMap", result["attribution"])

    def test_point_precision_ambiguous_matches_and_safe_errors(self):
        pois = {"status": "1", "pois": [{"name": "甲", "location": "120.123456,30.987654"}]}
        with mock.patch.object(amap, "_http_json", return_value=pois):
            result = amap.search_poi("甲", city="杭州", amap_key="secret")
            self.assertEqual(result["pois"][0]["lng"], 120.123456)
        point = {"name": "甲", "city": "杭州市", "lat": 30.1, "lng": 120.1}
        with mock.patch.object(amap, "_fallback_poi_osm", return_value=[point, dict(point, lng=120.9)]), \
             mock.patch.object(amap, "_http_json", side_effect=OSError("key=secret")):
            self.assertIsNone(amap.open_point("杭州", "甲"))
            self.assertIsNone(amap.open_point("北京", "甲"))
            self.assertNotIn("secret", str(amap.search_poi("甲", city="杭州", amap_key="secret")))

    def test_wego_details_match_flight_date_price_scope_and_sellers(self):
        leg = {"from": "PVG", "to": "PKX", "transportType": "FLIGHT", "flightNumber": "HO1253",
               "departsAt": self.day + "T17:50:00+08:00", "arrivesAt": self.day + "T20:15:00+08:00"}
        offer = {"total": 570, "currency": "CNY", "scope": "party", "includesFees": True}
        detail = {"tripId": "T1", "outbound": {"segments": [leg], "stops": 0}, "fares": [
            {"providerName": name, "price": price, "handoffUrl": "private"} for name, price in [
                ("A", offer), ("B", dict(offer, total=600)), ("A", dict(offer, total=589)),
                ("C", dict(offer, includesFees=False, total=100)), ("D", dict(offer, total=20, currency="USD"))]]}
        q = dict(self.flight, arrival_day_offset=0, base_fare=430)
        del q["hidden_cash_costs"]
        with mock.patch.object(wego, "_call", return_value=detail):
            row = wego._fare_detail("S1", "T1", q, self.day)
            self.assertEqual((row["seller"], row["base_fare"], row["seller_count"]), ("A", 570, 2))
            self.assertNotIn("private", str(row))
            self.assertEqual(row["hidden_cash_costs"]["ticket_fees"], 0)
            for obj, key, value in [(leg, "from", "SHA"), (leg, "departsAt", "2024-12-12T17:50:00+08:00"),
                                    (detail, "tripId", "T2")]:
                with mock.patch.dict(obj, {key: value}):
                    self.assertIs(wego._fare_detail("S1", "T1", q, self.day), q)
        self.assertIsNone(evaluate_quote(dict(q, source="wego/flight"), {"PVG": {"cash": 2}, "PKX": {"cash": 7}})["true_cash_total"])

    def test_fliggy_top_read_only_itemized_and_no_credentials_in_responses(self):
        seg = {"marketing_flight_no": "HO1253", "dep_time": self.day + " 17:50:00",
               "arr_time": self.day + " 20:15:00", "dep_airport": "PVG", "arr_airport": "PKX", "id": "S"}
        price = {"sell_price": 327, "ticket_price": 345, "build_price": 50, "oil_price": 150, "tax": 200}
        seat = {"flight_segment_id": "S", "cabin_class": "Y", "cabin_quantity": "A"}
        adult = {"passenger_type": "ADT", "flight_segment_item_list": {"flight_segment_item": [seat]},
                 "flight_price": price}
        item = {"flight_route": {"trip_type": 1, "flight_journey_list": {"flight_journey": [
            {"flight_segment_list": {"flight_segment": [seg]}}]}},
                "passenger_price_list": {"flight_passenger_item": [adult]}}
        reply = {"alitrip_flight_service_search_response": {"search_flight_info_res": {
            "is_success": "true", "flight_group_item_list": {"flight_group_item": [{}, item]}}}}
        args = dict(self.req, kind="flight")
        with mock.patch("urllib.request.build_opener") as build:
            self.assertFalse(quick.quick_search(args, sources={"fliggy_top"})["quotes"])
            build.assert_not_called()
            build.return_value.open.return_value = io.BytesIO(json.dumps(reply).encode())
            env = {k: "test-only-" + k for k in fliggy_top._FIELDS}
            with mock.patch.dict(os.environ, env):
                result = quick.quick_search(args, sources={"fliggy_top"})
            req = build.return_value.open.call_args.args[0]
            form = urllib.parse.parse_qs(req.data.decode())
            self.assertEqual(form["method"], ["alitrip.flight.service.search"])
            self.assertEqual(json.loads(form["search_flight_info_req"][0])["search_mode"], 0)
            self.assertNotIn(env["FLIGGY_TOP_APP_SECRET"], str(form))
            self.assertNotIn("test-only", str(result))
            self.assertEqual(result["recommendation"]["verified_flight_price"], 527)
            cost = result["quotes"][0]["cost"]
            self.assertEqual((cost["airport_fee"], cost["fuel_surcharge"], cost["total"]), (50, 150, 576))
            self.assertEqual(cost["fee_basis"], "provider")
        for obj, key, value in [(price, "tax", 0), (seat, "flight_segment_id", "wrong"),
                                (seat, "cabin_quantity", "0"), (item, "passenger_restrict", {"member_restrict": {"member_type": 0}})]:
            with mock.patch.dict(obj, {key: value}):
                self.assertIsNone(fliggy_top._offer(item, self.day))

    @staticmethod
    def point(name, city, *args, **kwargs):
        return [{"id": name, "city": city, "name": name, "lng": 120.13, "lat": 31.25, "open_time_today": "09:00-17:00"}]

    def test_map_reuse_direction_privacy_and_timing(self):
        request = dict(self.req, origin_place="甲广场", destination_place="乙酒店", transfer_mode="auto")
        rows = [self.flight, dict(self.flight, id="other", base_fare=630)]
        transit = {"cost_cny": 6, "duration_min": 45, "source": "amap_v3", "lines": ["机场线"]}
        with mock.patch.dict(os.environ, {"AMAP_API_KEY": "not-public"}), \
             mock.patch.object(amap, "_amap_poi_v5", side_effect=self.point) as pois, \
             mock.patch.object(amap, "_amap_transit", return_value=transit) as route, \
             mock.patch.object(quick, "domestic_search", return_value={"providers": {}, "quotes": rows}) as tickets, \
             mock.patch.object(quick, "wego_quotes", return_value={"ok": False}) as wego_call:
            data = quick.quick_search(request, sources={"fliggy", "wego", "amap"})
            self.assertEqual((pois.call_count, route.call_count, wego_call.call_count), (4, 2, 1))
            self.assertNotIn("甲广场", str(tickets.call_args) + str(wego_call.call_args))
            self.assertNotIn("乙酒店", str(tickets.call_args) + str(wego_call.call_args))
            self.assertNotIn("not-public", str(data))
            q = data["quotes"][0]
            self.assertEqual((q["access"]["from"]["from"], q["access"]["to"]["to"]), ("甲广场", "乙酒店"))
            self.assertEqual((q["cost"]["total"], q["cost"]["door_to_door_min"]), (582, 365))
            self.assertEqual(q["cost"]["status"], "estimated")
            self.assertEqual(data["recommendation"]["time_basis"], "door_to_door")
            route.side_effect = TimeoutError
            with mock.patch.object(amap, "_amap_driving", return_value={"taxi_cost_cny": 80, "source": "amap_v5", "duration_min": 50}):
                data = quick.quick_search(request, sources={"fliggy", "amap"})
                self.assertEqual(data["quotes"][0]["cost"]["total"], 730)
            data = quick.quick_search(request, sources={"fliggy"})
            self.assertIsNone(data["quotes"][0]["cost"]["total"])

    def test_optional_guides_deduplicate_filter_and_match_pois(self):
        def lookup(name, city, *args, **kwargs):
            if kwargs.get("around"):
                return [{"id": "museum", "distance_m": 300, "name": "市博物馆"}]
            return self.point(name, city)
        url = "https://www.xiaohongshu.com/explore/" + "a" * 24
        entries = [{"url": url + "?token=PRIVATE", "content": "故宫预约排队"}, {"url": url, "content": "重复"},
                   {"url": "https://other.invalid/" + url, "content": "故宫"},
                   {"url": url[:-1] + "b", "content": "故宫广告合作"}]
        with mock.patch.dict(os.environ, {"TAVILY_API_KEY": "secret-test", "AMAP_API_KEY": "test-map"}), \
             mock.patch("urllib.request.build_opener") as opener, mock.patch.object(amap, "_amap_poi_v5", side_effect=lookup) as pois:
            args = dict(self.req, guide_topic="故宫", kind="explore")
            data = http_bridge.handle_api_post("/api/quick", args, search_only=True)
            self.assertEqual(data["status"], "no_verified_places")
            opener.assert_not_called()
            pois.assert_not_called()
            opener.return_value.open.return_value = io.BytesIO(json.dumps({"results": entries}).encode())
            with mock.patch.dict(os.environ, {"WAYGO_BRIDGE_PROVIDERS": "amap,tavily"}):
                data = http_bridge.handle_api_post("/api/quick", args, search_only=True)
            guide = data["guides"]
            self.assertEqual(len(guide["indexed_notes"]), 2)
            self.assertEqual(guide["places"][0]["mentions"], [url])
            self.assertEqual(guide["nearby_indoor"][0]["distance_m"], 300)
            self.assertNotIn("PRIVATE", str(data))
            self.assertNotIn("secret-test", str(data))
            self.assertNotIn("上海", str(opener.return_value.open.call_args.args[0].data))

    def test_no_automatic_fuel_even_with_legacy_bridge_setting(self):
        flight = dict(self.flight)
        flight.pop("hidden_cash_costs", None)
        with mock.patch.dict(os.environ, {"WAYGO_BRIDGE_PROVIDERS": "fliggy,fuel"}), \
             mock.patch.object(quick, "domestic_search", return_value={"providers": {}, "quotes": [flight]}), \
             mock.patch("urllib.request.urlopen") as network:
            result = http_bridge.handle_api_post("/api/quick", self.req, search_only=True)
        network.assert_not_called()
        self.assertEqual(result["recommendation"]["basis"], "display_only")
        cost = result["quotes"][0]["cost"]
        self.assertEqual(cost["fee_detail"], "unknown")
        self.assertIsNone(cost["total"])
        self.assertIsNone(cost["ticket_fees"])
        self.assertNotIn("airport_fee", cost)


if __name__ == "__main__":
    unittest.main()
