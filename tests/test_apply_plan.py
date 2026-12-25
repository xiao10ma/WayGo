"""No external network or credentials. Run the installed CLI and the real MCP dispatcher."""

import datetime as dt
from functools import partial
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import http_bridge
import mcp_server
from lib import decision, journal, quick
from lib.apply_plan import apply_plan
from lib.itinerary import patch_itinerary
from lib.pricing import selected_budget
from lib.storage import load_trip, save_trip
from lib.trip_draft import build_itinerary, snapshot_id


def rail_feed(origin, destination, date, *, home="北京"):
    outbound = origin == home
    a, b = (origin + "南", destination + "东") if outbound else (origin + "东", destination + "南")
    dep, arr = ("07:00", "12:00") if outbound else ("16:00", "21:00")
    number = "G101" if outbound else "G102"
    quote = dict(id=date + number, number=number, platform="12306", source="12306_live", mode="train",
                 currency="CNY", from_stop=a, to_stop=b, departure=dep, arrival=arr, main_leg_min=300,
                 availability="有", base_fare=500, label=number)
    return {"status": "quoted", "quotes": [quote]}


class ApplyTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.env = {"HOME": str(self.home), "PATH": os.environ["PATH"], "WAYGO_HOME": str(self.home / "state")}
        for mocked in [patch.dict(os.environ, self.env, clear=True),
                       patch.dict(mcp_server._DECISIONS, clear=True),
                       patch.object(quick, "direct_rail_quotes", side_effect=rail_feed),
                       patch("socket.create_connection", side_effect=AssertionError("unexpected network access"))]:
            mocked.start()
            self.addCleanup(mocked.stop)
        start = dt.date.today() + dt.timedelta(days=7)
        self.dates = [(start + dt.timedelta(days=i)).isoformat() for i in range(3)]
        self.req = dict(origin="北京", destination="杭州", start_date=self.dates[0], end_date=self.dates[2],
                        adults=2, budget=2300, budget_scope="per_person", map_provider="open")

    def decide(self, **updates):
        return decision.decide_trip(dict(self.req, **updates), sources={"12306"})

    def test_mcp_preview_confirm_retry_does_not_overwrite_edits(self):
        first = dict(date=self.dates[0], stops=["甲园", "乙园"], plan_b="室内展厅")
        with patch.object(decision, "decide_trip", side_effect=partial(decision.decide_trip, sources={"12306"})):
            result = mcp_server.dispatch_tool("waygo_decide_trip", dict(self.req, days=[first]))
        args = dict(decision_id=result["decision_id"], plan_index=result["recommended"], posters=False)
        apply = lambda **opts: mcp_server.dispatch_tool("waygo_apply_plan", dict(args, **opts))
        self.assertFalse(apply()["saved"])
        for invalid in (dict(confirm="false"), dict(plan_index=-1), dict(plan_index=True),
                        dict(decision_id="missing"), dict(trip_id="existing"), dict(send_feishu=True)):
            with self.assertRaises(ValueError):
                apply(**invalid)
        self.assertFalse((self.home / "state").exists())
        saved = apply(confirm=True)
        self.assertFalse(saved["sent"] or saved["booked"])
        self.assertTrue(saved["feishu_preview"]["dry_run"])
        self.assertIn("已计小计", str(saved["feishu_preview"]))
        self.assertEqual(saved["journal"]["day_count"], 3)
        trip = load_trip(saved["trip_id"])
        self.assertEqual(trip["budget_cny"], 4600)
        self.assertEqual(trip["selected_plan"]["cash"], result["plans"][0]["cash"])
        self.assertEqual(len(trip["travelers"]), 2)
        self.assertTrue(trip["reminders"] and trip["packing_checklist"])
        self.assertIn("G101", str(trip["itinerary"][0]))
        self.assertIn("G102", str(trip["itinerary"][-1]))
        self.assertTrue(all(s.get("item_id") for d in trip["itinerary"] for s in d["items"]))
        patch_itinerary(trip, "switch_plan_b", day_index=1)
        self.assertEqual(trip["itinerary"][0]["items"][0]["type"], "train")
        self.assertEqual(trip["itinerary"][0]["items"][-1]["title"], first["plan_b"])
        trip["title"] = "用户已编辑"
        save_trip(trip)
        with self.assertRaises(ValueError):
            apply(confirm=True)
        self.assertEqual(load_trip(trip["trip_id"])["title"], "用户已编辑")
        self.assertFalse(selected_budget(dict(trip, destination="上海")))
        self.assertNotIn("/api/apply-plan", http_bridge.build_openapi_spec(search_only=True)["paths"])

    def test_reject_changed_expired_or_unavailable_snapshot(self):
        result = self.decide()
        result["plans"][0]["cash"]["subtotal"] = 1
        with self.assertRaises(ValueError):
            apply_plan(result, 0, confirm=True)
        result = self.decide()
        result["checked_at"] = (dt.datetime.now().astimezone() - dt.timedelta(hours=1)).isoformat()
        result["decision_id"] = snapshot_id(result)
        with self.assertRaises(ValueError):
            apply_plan(result, 0, confirm=True)
        for invalid in (self.decide(budget=1), {"status": "confirm_dates"}, {}, None):
            with self.assertRaises(ValueError):
                apply_plan(invalid, 0, confirm=True)
        self.assertFalse((self.home / "state").exists())

    def test_partial_route_only_marks_open_days_for_planning(self):
        middle = dict(date=self.dates[1], stops=["甲园", "乙园"], plan_b="室内展厅")
        result = self.decide(days=[middle, dict(date=self.dates[2], cash=12, commute_min=600)])
        days = result["plans"][0]["itinerary"]
        self.assertEqual([s["title"] for s in days[1]["items"]], middle["stops"])
        self.assertEqual(days[1]["plan_b_items"][0]["title"], "室内展厅")
        self.assertEqual([d["date"] for d in days if d.get("needs_stops")], self.dates[:1])
        self.assertFalse(any(s["type"] == "spot" for d in (days[0], days[-1]) for s in d["items"]))
        with self.assertRaises(ValueError):
            self.decide(days=[dict(middle, plan_b="")])

    def test_all_cities_leave_visits_to_the_agent(self):
        quick.direct_rail_quotes.side_effect = partial(rail_feed, home="南京")
        for city in ("杭州", "北京", "上海", "成都", "广州", "深圳", "泉州"):
            with self.subTest(city=city):
                result = self.decide(origin="南京", destination=city)
                days = result["plans"][0]["itinerary"]
                self.assertTrue(all(d.get("needs_stops") for d in days))
                self.assertTrue(all(d["stops_source"] == "free" and "plan_b_items" not in d for d in days))
                self.assertEqual([[s["type"] for s in d["items"]] for d in days],
                                 [["train", "station"], ["free"], ["train", "station"]])

    def test_agent_can_fill_a_free_day_without_replacing_transport_or_prices(self):
        saved = apply_plan(self.decide(destination="泉州"), 0, confirm=True, posters=False)
        before = load_trip(saved["trip_id"])
        payload, warnings, _ = journal._build_journal_payload(
            before, allow_network_geocode=False, allow_network_photos=False)
        self.assertEqual(payload["days"][1]["stops"], [])
        self.assertFalse(any("自由安排" in w for w in warnings))

        day = dict(theme="慢游", items=[dict(type="food", title="甲餐厅", time="12:30"),
                                       dict(type="spot", title="乙展厅", note="需预约")])
        mcp_server.dispatch_tool("waygo_trip_itinerary_patch", dict(
            trip_id=saved["trip_id"], operation="replace_day", day_index=2, day_data=day))
        after = load_trip(saved["trip_id"])
        self.assertEqual(after["selected_plan"], before["selected_plan"])
        self.assertEqual(after["itinerary"][::2], before["itinerary"][::2])
        self.assertNotIn("needs_stops", after["itinerary"][1])
        payload, _, _ = journal._build_journal_payload(
            after, allow_network_geocode=False, allow_network_photos=False, planning_style="j")
        stops = payload["days"][1]["stops"]
        self.assertEqual([(s["type"], s["name"]) for s in stops], [("food", "甲餐厅"), ("spot", "乙展厅")])
        self.assertEqual(stops[0]["time"], "12:30")

    def test_no_play_time_keeps_conflicting_visits_out_of_the_itinerary(self):
        stops = ["甲园", "乙园"]
        result = self.decide(days=[dict(date=self.dates[-1], stops=stops, plan_b="室内展厅")])
        plan = result["plans"][0]
        plan["days"][-1]["play_upper_min"] = 0
        last = build_itinerary(result, plan)[-1]
        self.assertEqual(last["unscheduled_stops"], stops)
        self.assertNotIn("needs_stops", last)
        self.assertNotIn("plan_b_items", last)
        self.assertEqual([s["type"] for s in last["items"]], ["train", "station"])

    def test_render_failure_preserves_trip(self):
        with patch("lib.apply_plan.render_trip_journal", side_effect=OSError("render failed")):
            saved = apply_plan(self.decide(), 0, confirm=True)
        self.assertEqual(saved["status"], "saved_without_journal")
        self.assertEqual(len(load_trip(saved["trip_id"])["itinerary"]), 3)

    @unittest.skipUnless(shutil.which("bash") and os.name == "posix", "Bash installer")
    def test_fresh_install_to_local_handbook(self):
        def run(*cmd, data=None):
            p = subprocess.run(cmd, cwd=self.home, env=self.env, text=True, input=data,
                               capture_output=True, timeout=20)
            self.assertEqual(p.returncode, 0, p.stderr)
            return p.stdout

        run("bash", str(ROOT / "install.sh"), "-y")
        skill = self.home / ".claude" / "skills" / "waygo"
        cli = [sys.executable, "-S", str(skill / "scripts/waygo.py")]
        self.assertFalse(json.loads(run(*cli, "status"))["profile_initialized"])
        # Exercise actual argument parsing and ranking with fixed external feeds.
        harness = """
import sys
sys.path[:0] = sys.argv[1:3]
del sys.argv[1:3]
from test_apply_plan import rail_feed
import waygo
from lib import quick, decision
quick.direct_rail_quotes = rail_feed
decide = decision.decide_trip
decision.decide_trip = lambda req: decide(req, sources={'12306'})
raise SystemExit(waygo.main())
"""
        snapshot = run(sys.executable, "-S", "-c", harness, str(skill / "scripts"), str(skill / "tests"),
                       "decide", "--origin", "北京", "--destination", "杭州",
                       "--start", self.dates[0], "--end", self.dates[2], "--adults", "2")
        plan = json.loads(snapshot)
        self.assertEqual(plan["status"], "transport_only")
        args = [*cli, "apply-plan", "--plan-index", str(plan["recommended"]), "--file", "-", "--no-poster"]
        self.assertFalse(json.loads(run(*args, data=snapshot))["saved"])
        saved = json.loads(run(*args, "--confirm", data=snapshot))
        self.assertEqual(saved["status"], "saved")
        self.assertTrue(saved["feishu_preview"]["dry_run"])
        self.assertEqual(len(saved["journal"]["posters"]), 3)
        for poster in saved["journal"]["posters"]:
            page = Path(poster["html_path"]).read_text()
            self.assertIn("选定时全员", page)
            self.assertNotIn("行程站点定位中", page)
        trip = json.loads(run(*cli, "trip", "show", "--trip", saved["trip_id"]))
        self.assertEqual(trip["selected_plan"]["outbound"]["id"], plan["plans"][0]["outbound"]["id"])

    def test_concurrent_edit_is_preserved_during_render(self):
        def edit(trip, **kwargs):
            changed = load_trip(trip["trip_id"])
            changed["title"] = "另一位用户的编辑"
            save_trip(changed)
            return {"ok": True}
        with patch("lib.apply_plan.render_trip_journal", side_effect=edit):
            result = apply_plan(self.decide(), 0, confirm=True)
        self.assertEqual(result["status"], "trip_changed")
        self.assertEqual(load_trip(result["trip_id"])["title"], "另一位用户的编辑")

    def test_taxi_reference_is_a_separate_scenario(self):
        inputs = dict(self.req, transfer_mode="taxi", days=[dict(date=self.dates[1], stops=["甲", "乙"])])
        a, b = dict(name="甲", lat=30.25, lng=120.16), dict(name="乙", lat=30.26, lng=120.2)
        with patch("lib.amap.open_point", side_effect=[a, b]), \
             patch("lib.amap._fetch_osrm_leg", return_value=dict(distance_km=12, duration_min=30)):
            result = decision.decide_trip(inputs, sources={"12306", "photon", "osrm"})
        cash = result["plans"][0]["cash"]
        self.assertIsNone(cash["planned_total"])
        self.assertEqual(cash["subtotal"], 2000)
        self.assertEqual(cash["taxi_distance_scenario"]["subtotal_with_distance"], 2038)
        self.assertFalse(cash["taxi_distance_scenario"]["used_for_ranking"])
