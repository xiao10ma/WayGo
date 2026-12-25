"""Unit & integration tests for WayGo travel planning skill (pure Python stdlib)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SKILL_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = SKILL_ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from lib.deeplinks import generate_links
from lib.feishu import (
    FeishuClient,
    build_sync_plan,
    cleanup_feishu_calendar,
    send_map_image_to_feishu,
    send_map_images_to_feishu,
    sync_trip_to_feishu,
)
from lib import feishu_auth
from lib.ledger import settle_expenses, tally_votes
from lib.pricing import compare_offpeak_windows, compare_quotes, diff_price_snapshots, render_comparison_markdown
from lib.reminders import generate_packing_checklist, generate_reminders
from lib.routemap import detect_backtracking, render_route_map, wgs84_to_gcj02
from lib.storage import add_trip_review, create_trip, load_config, load_profile, load_trip, save_trip, update_profile
from lib.weather import evaluate_date_change_options, evaluate_plan_b, fetch_weather
import http_bridge
import mcp_server


class WayGoTestSuite(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._old_home = os.environ.get("WAYGO_HOME")
        os.environ["WAYGO_HOME"] = self._tmp.name

    def tearDown(self) -> None:
        if self._old_home is None:
            os.environ.pop("WAYGO_HOME", None)
        else:
            os.environ["WAYGO_HOME"] = self._old_home
        self._tmp.cleanup()

    def test_profile_and_post_trip_review(self) -> None:
        p = update_profile({"home_city": "上海", "liked_tags": ["美食", "松弛"]})
        self.assertEqual(p["home_city"], "上海")
        self.assertIn("美食", p["liked_tags"])

        after = add_trip_review(
            trip_id="cd-2026",
            destination="成都",
            actual_spend_cny=2850,
            rating=5,
            highlights=["茶馆", "火锅"],
            pitfalls=["周末宽窄巷子太挤"],
        )
        self.assertIn("成都", after["visited_cities"])
        self.assertIn("茶馆", after["liked_tags"])
        self.assertIn("周末宽窄巷子太挤", after["avoided_tags"])
        self.assertEqual(load_profile()["trip_reviews"][0]["actual_spend_cny"], 2850)

    def test_deeplinks_domestic_and_international(self) -> None:
        dom = generate_links("上海", "成都", "2026-05-10", "2026-05-13", scope="domestic", adults=2)
        self.assertIn("12306_train", dom["transport"])
        self.assertIn("ctrip_flight", dom["transport"])
        self.assertIn("fliggy_flight", dom["transport"])
        self.assertIn("meituan_hotel", dom["hotels"])
        self.assertIn("xiaohongshu_pitfalls", dom["social_and_maps"])
        self.assertIn("SHA".lower(), dom["transport"]["ctrip_flight"])

        intl = generate_links("上海", "东京", "2026-10-01", "2026-10-06", scope="international", adults=2)
        self.assertIn("google_flights", intl["transport"])
        self.assertIn("trip_com_flight", intl["transport"])
        self.assertIn("booking", intl["hotels"])
        self.assertIn("agoda", intl["hotels"])
        self.assertIn("google_maps", intl["social_and_maps"])

    def test_pricing_hidden_cash_inversion_and_independent_time(self) -> None:
        quotes = [
            {
                "id": "budget-flight",
                "label": "携程春秋红眼直飞",
                "platform": "携程",
                "mode": "flight",
                "base_fare": 480,
                "hidden_cash_costs": {
                    "origin_transfer": 140,
                    "dest_transfer": 120,
                    "baggage_fee": 130,
                    "extra_hotel_night": 220,
                },
                "discounts": {"coupon_discount": 20},
                "time_breakdown": {
                    "origin_transfer_min": 55,
                    "buffer_min": 100,
                    "main_leg_min": 150,
                    "dest_transfer_min": 50,
                },
            },
            {
                "id": "hsr",
                "label": "12306 高铁二等座",
                "platform": "12306",
                "mode": "train",
                "base_fare": 685,
                "hidden_cash_costs": {"origin_transfer": 25, "dest_transfer": 20},
                "time_breakdown": {
                    "origin_transfer_min": 30,
                    "buffer_min": 35,
                    "main_leg_min": 310,
                    "dest_transfer_min": 20,
                },
            },
        ]
        res = compare_quotes(quotes)
        self.assertEqual(res["lowest_base_fare"]["id"], "budget-flight")
        self.assertEqual(res["lowest_true_cash"]["id"], "hsr")
        self.assertEqual(res["lowest_true_cash"]["true_cash_total"], 730.0)
        self.assertEqual(res["fastest_door_to_door"]["id"], "budget-flight")
        self.assertEqual(res["fastest_door_to_door"]["door_to_door_min"], 355)
        self.assertEqual(len(res["warnings"]), 1)
        md = render_comparison_markdown(res)
        self.assertIn("真实落地总现金", md)
        self.assertIn("门到门总耗时", md)

    def test_offpeak_and_price_snapshot_diff(self) -> None:
        off = compare_offpeak_windows(
            [
                {"label": "五一正期", "start_date": "2026-05-01", "end_date": "2026-05-04", "transport_total": 1800, "hotel_total": 2400},
                {"label": "节后错峰", "start_date": "2026-05-06", "end_date": "2026-05-09", "transport_total": 1100, "hotel_total": 1300},
            ]
        )
        self.assertEqual(off["best_offpeak"]["label"], "节后错峰")
        self.assertEqual(off["max_savings"], 1800.0)

        diff = diff_price_snapshots(
            previous=[{"key": "酒店A", "price": 620}],
            current=[{"key": "酒店A", "price": 490, "target_price": 500}],
        )
        self.assertTrue(diff["changes"][0]["hit_target"])
        self.assertEqual(diff["changes"][0]["delta"], -130.0)
        self.assertEqual(len(diff["alerts"]), 1)

    def test_weather_plan_b_and_nearby_date_change_options(self) -> None:
        plan_b = evaluate_plan_b(
            [
                {"date": "2026-05-10", "weather": "中雨", "temp_max": 26, "temp_min": 13, "precip_sum_mm": 12.5, "precip_prob_max": 80},
                {"date": "2026-05-11", "weather": "晴", "temp_max": 24, "temp_min": 16, "precip_sum_mm": 0.0, "precip_prob_max": 10},
            ]
        )
        self.assertTrue(plan_b["needs_plan_b"])
        self.assertEqual(len(plan_b["alerts"]), 1)
        self.assertTrue(any("雨具" in h for h in plan_b["packing_hints"]))

        # Rainy single-day trip with drier nearby days should ask user before continuing
        week = [
            {"date": "2026-05-08", "weather_code": 2, "weather": "多云", "temp_max": 23, "temp_min": 15, "precip_sum_mm": 0.2, "precip_prob_max": 20},
            {"date": "2026-05-09", "weather_code": 61, "weather": "小雨", "temp_max": 21, "temp_min": 14, "precip_sum_mm": 4.5, "precip_prob_max": 60},
            {"date": "2026-05-10", "weather_code": 63, "weather": "中雨", "temp_max": 20, "temp_min": 14, "precip_sum_mm": 14.0, "precip_prob_max": 85},
            {"date": "2026-05-11", "weather_code": 0, "weather": "晴", "temp_max": 25, "temp_min": 15, "precip_sum_mm": 0.0, "precip_prob_max": 5},
            {"date": "2026-05-12", "weather_code": 1, "weather": "大部晴朗", "temp_max": 26, "temp_min": 16, "precip_sum_mm": 0.0, "precip_prob_max": 10},
        ]
        adv = evaluate_date_change_options(week, "2026-05-10", "2026-05-10")
        self.assertTrue(adv["should_confirm_date"])
        self.assertEqual(adv["rainy_dates"][0]["date"], "2026-05-10")
        self.assertEqual(adv["alternative_windows"][0]["start_date"], "2026-05-11")
        actions = [o["action"] for o in adv["suggested_options"]]
        self.assertIn("reschedule", actions)
        self.assertIn("keep_date", actions)
        self.assertIn("change_destination", actions)

        # Sunny target date should not force date-change confirmation
        sunny_adv = evaluate_date_change_options(week, "2026-05-11", "2026-05-12")
        self.assertFalse(sunny_adv["should_confirm_date"])
        self.assertEqual(sunny_adv["suggested_options"], [])

        # End-to-end fetch_weather with mocked Open-Meteo verifies nearby expansion
        import datetime as _dt
        today = _dt.date.today()
        target = today + _dt.timedelta(days=2)
        mock_dates = [(today + _dt.timedelta(days=i)).isoformat() for i in range(0, 7)]
        mock_raw = {
            "daily": {
                "time": mock_dates,
                "weather_code": [0, 2, 63, 0, 1, 2, 0],
                "temperature_2m_max": [24, 23, 19, 25, 26, 24, 25],
                "temperature_2m_min": [15, 14, 13, 15, 16, 15, 16],
                "precipitation_sum": [0.0, 0.0, 11.2, 0.0, 0.0, 0.4, 0.0],
                "precipitation_probability_max": [10, 20, 80, 5, 10, 25, 10],
            }
        }
        with (
            mock.patch("lib.weather.geocode_city", return_value={"name": "杭州", "latitude": 30.25, "longitude": 120.16, "timezone": "Asia/Shanghai"}),
            mock.patch("lib.weather._http_get_json", return_value=mock_raw),
        ):
            res = fetch_weather("杭州", target.isoformat(), target.isoformat(), nearby_days=3)
            self.assertTrue(res["ok"])
            self.assertEqual(len(res["days"]), 1)
            self.assertEqual(len(res["nearby_days"]), 7)
            self.assertTrue(res["date_change_advisory"]["should_confirm_date"])
            self.assertEqual(res["date_change_advisory"]["alternative_windows"][0]["start_date"], (target + _dt.timedelta(days=1)).isoformat())

    def test_reminders_and_packing_checklist(self) -> None:
        trip = create_trip(
            title="上海→成都4日游",
            origin="上海",
            destination="成都",
            start_date="2026-05-10",
            end_date="2026-05-13",
            scope="domestic",
            companion="parents",
            travelers=["我", "妈妈"],
            budget_cny=5000,
            trip_id="sh-cd-test",
        )
        trip["itinerary"] = [
            {
                "date": "2026-05-10",
                "theme": "抵达",
                "plan_b": "室内茶馆",
                "items": [
                    {"time": "09:10", "type": "train", "title": "G1234", "transfer_min": 35},
                    {"time": "14:00", "type": "spot", "title": "三星堆博物馆", "reservation": {"advance_days": 5, "release_time": "20:00", "channel": "小程序"}},
                    {"time": "18:30", "type": "food", "title": "老火锅", "queue_advance_min": 90},
                ],
            }
        ]
        rems = generate_reminders(trip)
        keys = {r["key"] for r in rems}
        self.assertIn("train-release-outbound", keys)
        self.assertIn("pretrip-d3-recheck", keys)
        self.assertIn("d1-i1-depart-station", keys)
        self.assertIn("d1-i2-reserve", keys)
        self.assertIn("d1-i3-queue", keys)

        cl = generate_packing_checklist(scope="international", companion="parents", days=5, tags=["beach"])
        self.assertIn("同行人专属", cl)
        self.assertIn("玩法装备", cl)
        self.assertTrue(any("护照" in x["item"] for x in cl["证件与金融"]))

    def test_voting_and_minimum_transfer_aa_settlement(self) -> None:
        votes = tally_votes(
            [
                {"name": "宽窄巷子", "category": "spot", "votes": {"Alice": 1, "Bob": -1}},
                {"name": "人民公园喝茶", "category": "spot", "votes": {"Alice": 2, "Bob": 1, "Carol": 1}},
            ]
        )
        self.assertEqual(votes[0]["name"], "人民公园喝茶")
        self.assertTrue(votes[0]["consensus"])
        self.assertFalse(votes[1]["consensus"])

        settlement = settle_expenses(
            expenses=[
                {"title": "酒店", "category": "hotel", "payer": "Alice", "amount": 900, "participants": ["Alice", "Bob", "Carol"]},
                {"title": "火锅", "category": "food", "payer": "Bob", "amount": 300, "participants": ["Alice", "Bob", "Carol"]},
            ],
            travelers=["Alice", "Bob", "Carol"],
            budget_cny=2000,
        )
        self.assertEqual(settlement["total_spend"], 1200.0)
        self.assertEqual(settlement["budget_remaining"], 800.0)
        self.assertEqual(settlement["per_person"]["Alice"]["net_balance"], 500.0)
        self.assertEqual(settlement["per_person"]["Bob"]["net_balance"], -100.0)
        self.assertEqual(settlement["per_person"]["Carol"]["net_balance"], -400.0)
        self.assertEqual(len(settlement["transfers"]), 2)
        total_transferred = sum(t["amount"] for t in settlement["transfers"])
        self.assertEqual(total_transferred, 500.0)

    def test_feishu_dry_run_and_idempotent_mock_sync(self) -> None:
        trip = create_trip("测试行程", "北京", "西安", "2026-06-01", "2026-06-03", trip_id="bj-xa")
        trip["reminders"] = generate_reminders(trip)
        save_trip(trip)

        preview = build_sync_plan(trip, targets=["calendar", "doc", "bitable", "card"])
        self.assertTrue(preview["dry_run"])
        self.assertGreater(preview["actions"]["calendar"]["count"], 0)
        self.assertEqual(preview["actions"]["doc"]["op"], "create_new")

        cfg = {"app_id": "cli_test", "app_secret": "sec_test", "calendar_id": "primary", "chat_id": "oc_123"}
        with (
            mock.patch.object(FeishuClient, "upsert_calendar_event", side_effect=lambda cid, r, existing_event_id="": existing_event_id or f"ev_{r['key']}") as m_cal,
            mock.patch.object(FeishuClient, "create_document", return_value=("doc_1", "https://feishu.cn/docx/doc_1")),
            mock.patch.object(FeishuClient, "append_doc_paragraphs", return_value=None),
            mock.patch.object(FeishuClient, "create_bitable_app", return_value=("app_1", "https://feishu.cn/base/app_1")),
            mock.patch.object(FeishuClient, "create_bitable_table", side_effect=["tbl_1", "tbl_2", "tbl_3"]),
            mock.patch.object(FeishuClient, "add_bitable_records", return_value=0),
            mock.patch.object(FeishuClient, "send_card", return_value={"message_id": "msg_1"}),
            mock.patch.object(FeishuClient, "delete_calendar_event", return_value=None) as m_del,
        ):
            res1 = sync_trip_to_feishu(trip, cfg, targets=["calendar", "doc", "bitable", "card"], dry_run=False)
            self.assertEqual(res1["synced"]["calendar"]["updated"], 0)
            created_n = res1["synced"]["calendar"]["created"]
            self.assertGreater(created_n, 0)

            # Second sync must update existing calendar events idempotently
            res2 = sync_trip_to_feishu(trip, cfg, targets=["calendar"], dry_run=False)
            self.assertEqual(res2["synced"]["calendar"]["created"], 0)
            self.assertEqual(res2["synced"]["calendar"]["updated"], created_n)
            self.assertEqual(m_cal.call_count, created_n * 2)

            # Cleanup deletes all tracked events
            cl_res = cleanup_feishu_calendar(trip, cfg, dry_run=False)
            self.assertEqual(len(cl_res["deleted"]), created_n)
            self.assertEqual(m_del.call_count, created_n)
            self.assertEqual(trip["feishu_sync"]["calendar_events"], {})

    def test_mcp_server_protocol_and_http_bridge_openapi(self) -> None:
        init_resp = mcp_server.handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        self.assertEqual(init_resp["result"]["serverInfo"]["name"], "waygo-mcp")

        list_resp = mcp_server.handle_rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        names = {t["name"] for t in list_resp["result"]["tools"]}
        self.assertIn("waygo_compare_quotes", names)
        self.assertIn("waygo_monitor_trip", names)
        self.assertIn("waygo_feishu_sync", names)

        call_resp = mcp_server.handle_rpc(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "waygo_generate_links",
                    "arguments": {"origin": "上海", "destination": "杭州", "depart_date": "2026-05-01"},
                },
            }
        )
        self.assertFalse(call_resp["result"]["isError"])
        body = json.loads(call_resp["result"]["content"][0]["text"])
        self.assertIn("12306_train", body["transport"])

        spec = http_bridge.build_openapi_spec("https://waygo.example.com")
        self.assertEqual(spec["openapi"], "3.0.3")
        self.assertIn("/api/monitor", spec["paths"])
        self.assertIn("/api/compare", spec["paths"])

        # Bridge refuses non-loopback bind without WAYGO_BRIDGE_TOKEN
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("WAYGO_BRIDGE_TOKEN", None)
            rc = http_bridge.main(["--host", "0.0.0.0", "--port", "8765"])
            self.assertEqual(rc, 2)

    def test_cli_end_to_end(self) -> None:
        env = dict(os.environ, WAYGO_HOME=self._tmp.name)
        cli = [sys.executable, str(SCRIPTS_DIR / "waygo.py")]

        r1 = subprocess.run(cli + ["status"], env=env, capture_output=True, text=True, check=True)
        self.assertTrue(json.loads(r1.stdout)["core_tier"])

        r2 = subprocess.run(
            cli + ["trip", "create", "--origin", "杭州", "--destination", "厦门", "--start", "2026-05-10", "--end", "2026-05-13", "--trip-id", "hz-xm"],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(json.loads(r2.stdout)["trip_id"], "hz-xm")

        r2b = subprocess.run(
            cli + ["trip", "update", "--trip", "hz-xm", "--start", "2026-05-12", "--end", "2026-05-15"],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(json.loads(r2b.stdout)["start_date"], "2026-05-12")

        r3 = subprocess.run(cli + ["reminders", "--trip", "hz-xm", "--save"], env=env, capture_output=True, text=True, check=True)
        self.assertGreater(json.loads(r3.stdout)["count"], 0)

        r4 = subprocess.run(cli + ["feishu", "preview", "--trip", "hz-xm"], env=env, capture_output=True, text=True, check=True)
        self.assertTrue(json.loads(r4.stdout)["dry_run"])

    def test_feishu_qr_registration_flow_and_secret_masking(self) -> None:
        responses = [
            (200, {"nonce": "v1:nonce", "supported_auth_methods": ["client_secret"]}),
            (
                200,
                {
                    "device_code": "v1:devcode",
                    "user_code": "ABCD-1234",
                    "verification_uri_complete": "https://open.feishu.cn/page/launcher?user_code=ABCD-1234",
                    "expires_in": 600,
                    "interval": 5,
                },
            ),
            (400, {"error": "authorization_pending"}),
            (
                200,
                {
                    "client_id": "cli_a1b2c3d4e5",
                    "client_secret": "super_secret_should_never_echo",
                    "user_info": {"open_id": "ou_1234567890", "tenant_brand": "feishu"},
                },
            ),
        ]
        with mock.patch.object(feishu_auth, "_post_form", side_effect=responses):
            started = feishu_auth.begin_qr_registration()
            self.assertTrue(started["ok"])
            self.assertEqual(started["user_code"], "ABCD-1234")
            self.assertTrue(started["scopes_preloaded"])
            self.assertIn("open.feishu.cn/page/launcher", started["verification_uri_complete"])
            self.assertIn("name=WayGo", started["verification_uri_complete"])
            self.assertIn("addons=", started["verification_uri_complete"])
            self.assertIn("createOnly=true", started["verification_uri_complete"])
            self.assertIn("█", started["qr_terminal"])

            pending = feishu_auth.poll_qr_registration(wait=False)
            self.assertFalse(pending["ok"])
            self.assertEqual(pending["status"], "pending")

            done = feishu_auth.poll_qr_registration(wait=False)
            self.assertTrue(done["ok"])
            self.assertEqual(done["status"], "authorized")
            # Ensure plaintext secret is NEVER returned in output
            self.assertNotIn("super_secret_should_never_echo", json.dumps(done))

            saved = load_config()
            self.assertEqual(saved["feishu"]["app_id"], "cli_a1b2c3d4e5")
            self.assertEqual(saved["feishu"]["app_secret"], "super_secret_should_never_echo")
            self.assertEqual(saved["feishu"]["chat_id"], "ou_1234567890")
            self.assertEqual(saved["feishu"]["receive_id_type"], "open_id")

    def test_route_map_backtracking_and_feishu_image_push(self) -> None:
        # 1. Verify WGS-84 -> GCJ-02 shifts China coords and preserves overseas coords
        cn_lat, cn_lng = wgs84_to_gcj02(28.85, 121.12)
        self.assertNotEqual((round(cn_lat, 5), round(cn_lng, 5)), (28.85, 121.12))
        jp_lat, jp_lng = wgs84_to_gcj02(35.68, 139.76)
        self.assertEqual((jp_lat, jp_lng), (35.68, 139.76))

        # 2. Render offline multi-day route maps (default: one clean map per day) with intentional backtracking on Day 1
        stops = [
            {"day_index": 1, "day_date": "2026-12-28", "day_theme": "江南长城日落", "time": "10:30", "type": "station", "name": "上海虹桥站", "lat": 31.194, "lng": 121.320},
            {"day_index": 1, "day_date": "2026-12-28", "day_theme": "江南长城日落", "time": "13:00", "type": "station", "name": "临海站", "lat": 28.875, "lng": 121.028},
            {"day_index": 1, "day_date": "2026-12-28", "day_theme": "江南长城日落", "time": "13:25", "type": "hotel", "name": "古城紫阳街酒店", "lat": 28.847, "lng": 121.122},
            # Deliberate zigzag: jump far east -> back west -> far east again
            {"day_index": 1, "day_date": "2026-12-28", "day_theme": "江南长城日落", "time": "14:30", "type": "spot", "name": "东侧景点", "lat": 28.850, "lng": 121.180},
            {"day_index": 1, "day_date": "2026-12-28", "day_theme": "江南长城日落", "time": "16:00", "type": "spot", "name": "西侧古城门", "lat": 28.852, "lng": 121.115},
            {"day_index": 1, "day_date": "2026-12-28", "day_theme": "江南长城日落", "time": "18:00", "type": "food", "name": "东侧晚餐", "lat": 28.849, "lng": 121.178},
            {"day_index": 1, "day_date": "2026-12-28", "day_theme": "江南长城日落", "time": "20:00", "type": "hotel", "name": "回酒店", "lat": 28.847, "lng": 121.122},
            # Day 2 stops
            {"day_index": 2, "day_date": "2026-12-29", "day_theme": "东湖与博物馆返程", "time": "09:30", "type": "hotel", "name": "古城紫阳街酒店", "lat": 28.847, "lng": 121.122},
            {"day_index": 2, "day_date": "2026-12-29", "day_theme": "东湖与博物馆返程", "time": "10:15", "type": "spot", "name": "东湖公园", "lat": 28.849, "lng": 121.132},
            {"day_index": 2, "day_date": "2026-12-29", "day_theme": "东湖与博物馆返程", "time": "13:30", "type": "spot", "name": "临海市博物馆", "lat": 28.841, "lng": 121.147},
            {"day_index": 2, "day_date": "2026-12-29", "day_theme": "东湖与博物馆返程", "time": "16:45", "type": "station", "name": "临海站", "lat": 28.875, "lng": 121.028},
        ]
        # Force stdlib fallback PNG in unit test so tests stay fast and hermetic
        with mock.patch("lib.routemap.capture_html_screenshot", return_value=(False, "test_mock")):
            res = render_route_map(
                title="上海→临海2日动线测试",
                stops=stops,
                origin="上海",
                destination="临海",
                start_date="2026-12-28",
                end_date="2026-12-29",
                allow_network_geocode=False,
                render_png=True,
            )
        self.assertTrue(res["ok"])
        self.assertTrue(res["per_day"])
        self.assertEqual(res["day_count"], 2)
        self.assertEqual(len(res["days"]), 2)
        self.assertEqual(len(res["png_paths"]), 2)
        self.assertTrue(res["has_hotel_anchor"])
        # Each day restarts local numbering from 1 and has its own HTML & PNG
        self.assertEqual(res["days"][0]["stops"][0]["seq"], 1)
        self.assertEqual(res["days"][1]["stops"][0]["seq"], 1)
        self.assertEqual(res["days"][0]["stops"][-1]["leg_to_next"], "")
        for d in res["days"]:
            self.assertTrue(Path(d["html_path"]).is_file())
            self.assertTrue(Path(d["png_path"]).read_bytes().startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertTrue(any("折返" in w for w in res["warnings"]))
        # Suburban station (~9.9 km outside city core) should be flagged as suburban hub so core city stays zoomed in
        html_txt = Path(res["days"][0]["html_path"]).read_text(encoding="utf-8")
        self.assertIn('"is_suburban_hub": true', html_txt)
        self.assertIn("wprd0{s}.is.autonavi.com", html_txt)

        # 3. Verify Feishu per-day image batch dry-run and live mocked upload+send (1 image per day)
        cfg = {"app_id": "cli_test", "app_secret": "sec_test", "chat_id": "ou_123", "receive_id_type": "open_id"}
        dry_batch = send_map_images_to_feishu(res["days"], cfg, dry_run=True)
        self.assertTrue(dry_batch["dry_run"])
        self.assertEqual(dry_batch["count"], 2)
        self.assertTrue(all(x["exists"] for x in dry_batch["images"]))

        with (
            mock.patch.object(FeishuClient, "upload_image", side_effect=["img_v3_day1", "img_v3_day2"]) as m_up,
            mock.patch.object(FeishuClient, "send_image", side_effect=[{"message_id": "om_img_1"}, {"message_id": "om_img_2"}]) as m_send,
        ):
            live = send_map_images_to_feishu(res["days"], cfg, dry_run=False)
            self.assertTrue(live["ok"])
            self.assertEqual(live["count"], 2)
            self.assertEqual(len(live["sent"]), 2)
            self.assertEqual(m_up.call_count, 2)
            self.assertEqual(m_send.call_count, 2)


if __name__ == "__main__":
    unittest.main()
