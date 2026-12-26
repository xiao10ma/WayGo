"""Fare evidence, partial coverage and group pricing."""

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from lib import access, amap, decision, fare_rules, transport_cost


class FareEvidenceTests(unittest.TestCase):
    def test_explicit_station_pairs_are_not_live_timetables(self):
        with patch.object(amap, "open_point", side_effect=AssertionError):
            res = amap.estimate_route("定安路站", "杭州东站", city="杭州市", mode="transit", map_provider="open")
        self.assertEqual(res["metro_reference"]["cash"], 4)
        self.assertFalse(res["metro_reference"]["timetable_checked"])
        self.assertIsNone(fare_rules.metro_pair("杭州", "定安路口酒店", "杭州东站"))
        req = dict(destination="杭州", transfer_mode="transit", map_provider="open", adults=3,
                   days=[dict(date="2027-01-01", stops=["萧山国际机场", "定安路", "火车东站"])])
        day = decision._local_days(req, set())["2027-01-01"]
        self.assertEqual(day["cash"], 33)
        self.assertNotIn("commute_min", day)
        req["days"][0]["stops"].append("未知")
        self.assertNotIn("cash", decision._local_days(req, set())["2027-01-01"])

    def test_no_metro_at_night_or_for_arbitrary_addresses(self):
        row = dict(id="F2", mode="flight", source="tourmind/flight", base_fare=600,
                   from_stop="PEK", to_stop="HGH", departure="10:00", arrival="12:00",
                   hidden_cash_costs={"ticket_fees": 30})
        def price(arrival="12:00", **opts):
            req = dict(origin="北京", destination="杭州", adults=2, **opts)
            return transport_cost.cost_quotes([dict(row, arrival=arrival)], req)[0]["cost"]
        cost = price()
        self.assertEqual(cost["dest_transfer"], 14)
        self.assertEqual(cost["status"], "estimated")
        self.assertIn("trip.com", cost["metro_evidence"]["dest"]["source_url"])
        self.assertIsNone(price("23:10")["dest_transfer"])
        self.assertIsNone(price(destination_place="某酒店")["dest_transfer"])
        self.assertIsNone(price(transfer_mode="taxi")["dest_transfer"])

    def test_meter_is_distance_only_and_uses_vehicle_count(self):
        a = {"name": "甲", "lat": 30.25, "lng": 120.16}
        b = {"name": "乙", "lat": 30.26, "lng": 120.2}
        for distance, expected in [(2, 13), (4, 16), (10, 31), (12, 38)]:
            ref = fare_rules.taxi_reference("杭州", a, b, distance, 5)
            self.assertEqual(ref["cash"], 2 * expected)
            self.assertFalse(ref["included_in_total"])
        self.assertIsNone(fare_rules.taxi_reference("杭州", a, dict(b, lng=119.6), 5))
        self.assertIsNone(fare_rules.taxi_reference("北京", a, b, 5))
        with patch.object(amap, "open_point", side_effect=[a, b]), \
             patch.object(amap, "_fetch_osrm_leg", return_value={"distance_km": 12, "duration_min": 30}):
            task = ("杭州", "甲", "乙", "driving")
            leg = access.open_routes([task], 5)[task]
            self.assertIsNone(leg["cash"])
            self.assertEqual(leg["taxi_reference"]["cash"], 76)

    def test_reject_inconsistent_prices_before_ranking(self):
        row = dict(mode="flight", base_fare=100.12, hidden_cash_costs={"ticket_fees": 10.03},
                   airport_fee=8, fuel_surcharge=2.03, ticket_total=110.15)
        self.assertTrue(transport_cost.valid_transport_price(row, 1))
        for changes in [dict(base_fare=float("nan")), dict(airport_fee=7), dict(ticket_total=111),
                        dict(base_fare=True), dict(currency="USD"), dict(approximate=True),
                        dict(unit_fare=9), dict(hidden_cash_costs={"ticket_fees": -1})]:
            self.assertFalse(transport_cost.valid_transport_price(dict(row, **changes), 1))
