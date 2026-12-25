"""Missing coordinates must not erase stops or break the rest of the trip."""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from lib import journal, routemap


class LocationTests(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        env = patch.dict(os.environ, WAYGO_HOME=home.name)
        env.start()
        self.addCleanup(env.stop)

    def test_three_unlocated_stops_still_make_three_days(self):
        trip = {"trip_id": "three", "destination": "杭州", "planning_style": "j",
                "itinerary": [{"date": f"2027-01-0{i}", "items": [{"title": name}]}
                              for i, name in enumerate(["西湖断桥", "灵隐寺", "京杭大运河"], 1)]}
        result = journal.render_trip_journal(trip, allow_network_geocode=False, allow_network_photos=False,
                                             render_posters=False)
        self.assertEqual(result["day_count"], 3)
        self.assertIn("灵隐寺", Path(result["posters"][1]["html_path"]).read_text())
        self.assertEqual(sum("未定位" in msg for msg in result["warnings"]), 3)

    def test_incomplete_and_bad_points_skip_only_adjacent_legs(self):
        good = dict(name="已知", lat=30, lng=120)
        for bad in ({"lat": None, "lng": None}, {"lat": 30}, {"lat": 91, "lng": 120},
                    {"lat": "NaN", "lng": True}, {"lat": "?", "lng": 30}):
            with self.subTest(bad=bad), patch.object(routemap, "geocode_place", return_value=None), \
                    patch.object(routemap, "fetch_route_leg", return_value=None):
                stops, warnings = routemap.enrich_stops([good, dict(name="未知", **bad), good, dict(good, lat=30.01)])
                self.assertTrue(any("未知" in msg for msg in warnings))
                self.assertNotIn("map_lat", stops[1])
                self.assertNotIn("lat", stops[1])
                self.assertNotIn("dist_to_next_km", stops[0])
                self.assertNotIn("dist_to_next_km", stops[1])
                self.assertGreater(stops[2]["dist_to_next_km"], 0)
