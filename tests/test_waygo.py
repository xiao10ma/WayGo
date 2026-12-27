"""Unit & integration tests for WayGo travel planning skill (pure Python stdlib)."""

from __future__ import annotations

import datetime as dt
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

from lib import amap, feishu_auth, journal, photos, rail12306
from lib.deeplinks import build_stop_nav_links, generate_links
from lib.feishu import (
    FeishuClient,
    FeishuError,
    auto_send_map_images_to_personal_dm,
    build_doc_lines,
    build_rich_doc_spec,
    build_sync_plan,
    build_trip_card,
    cleanup_feishu_calendar,
    send_map_image_to_feishu,
    send_map_images_to_feishu,
    sync_trip_to_feishu,
)
from lib.itinerary import patch_itinerary
from lib.pricing import compare_offpeak_windows, compare_quotes, diff_price_snapshots, render_comparison_markdown
from lib.reminders import generate_packing_checklist, generate_reminders
from lib.routemap import detect_backtracking, render_route_map, render_trip_route_map, wgs84_to_gcj02
from lib.storage import (
    add_trip_review,
    create_trip,
    format_item_time,
    load_config,
    load_profile,
    load_trip,
    normalize_planning_style,
    save_trip,
    update_profile,
    update_trip,
)
from lib.weather import evaluate_date_change_options, evaluate_plan_b, fetch_weather
from lib import wizard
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

    def test_12306_parsing_filtering_presale_and_quotes_merge(self) -> None:
        # 1. Verify yp_info_new chunk price decoding including standing (>= 3000)
        prices = rail12306.parse_12306_price_chunks("O007300021M0117000159023300004O007303012")
        self.assertEqual(prices["ze"], 73.0)
        self.assertEqual(prices["zy"], 117.0)
        self.assertEqual(prices["swz"], 233.0)
        self.assertEqual(prices["wz"], 73.0)

        # 2. Verify beyond 15-day pre-sale window graceful guidance
        far_date = (dt.date.today() + dt.timedelta(days=25)).isoformat()
        beyond = rail12306.query_12306_trains("上海", "杭州", far_date)
        self.assertFalse(beyond["ok"])
        self.assertEqual(beyond["reason"], "beyond_presale_window")
        self.assertIn("presale_release_date", beyond)
        self.assertIn("12306.cn", beyond["deep_link"])

        # 3. Verify live query parsing, filtering, sorting, quote conversion & non-destructive trip merge
        near_date = (dt.date.today() + dt.timedelta(days=2)).isoformat()

        def _make_row(code: str, fcode: str, tcode: str, dep: str, arr: str, dur: str, ze: str, zy: str, yz: str, yp: str) -> str:
            cols = [""] * 40
            cols[3] = code
            cols[6] = fcode
            cols[7] = tcode
            cols[8] = dep
            cols[9] = arr
            cols[10] = dur
            cols[11] = "Y"
            cols[29] = yz
            cols[30] = ze
            cols[31] = zy
            cols[39] = yp
            return "|".join(cols)

        mock_resp = {
            "data": {
                "map": {"AOH": "上海虹桥", "SNH": "上海南", "HGH": "杭州东", "HZH": "杭州"},
                "result": [
                    _make_row("G7501", "AOH", "HGH", "08:00", "08:48", "00:48", "有", "有", "", "O007300021M011700015"),
                    _make_row("D5481", "SNH", "HZH", "09:15", "10:55", "01:40", "12", "有", "", "O004900012M007700020"),
                    _make_row("K1805", "SNH", "HZH", "14:00", "16:20", "02:20", "", "", "有", "1002450050"),
                    _make_row("G7599", "AOH", "HGH", "21:30", "22:25", "00:55", "无", "无", "", "O007300000M011700000"),
                ],
            }
        }
        with mock.patch.object(rail12306, "_fetch_raw_12306", return_value=mock_resp):
            res = rail12306.query_12306_trains(
                "上海",
                "杭州",
                near_date,
                train_types=["G", "D"],
                only_available=True,
                sort_by="duration",
                to_quotes=True,
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["summary"]["total_trains"], 4)
            self.assertEqual(res["summary"]["filtered_trains"], 2)
            self.assertEqual(res["trains"][0]["train_code"], "G7501")
            self.assertEqual(res["trains"][0]["preferred_price"], 73.0)
            self.assertEqual(res["trains"][1]["train_code"], "D5481")
            self.assertEqual(res["trains"][1]["preferred_price"], 49.0)
            self.assertEqual(len(res["compare_quotes"]), 2)

            # Verify quote merge preserves existing flight quotes
            trip = create_trip("沪杭测试", "上海", "杭州", near_date, near_date, trip_id="sh-hz")
            trip["price_quotes"] = [{"id": "flight-1", "label": "航班A", "mode": "flight", "base_fare": 500}]
            merged = rail12306.merge_quotes_into_trip(trip, res["compare_quotes"])
            self.assertEqual(len(merged), 3)
            self.assertEqual(merged[0]["id"], "flight-1")
            # Re-merging updates by id rather than duplicating
            merged2 = rail12306.merge_quotes_into_trip(trip, res["compare_quotes"])
            self.assertEqual(len(merged2), 3)

    def test_amap_poi_and_route_with_key_and_zero_key_fallback(self) -> None:
        # 1. With AMAP_API_KEY: full POI verification + multi-modal transit/driving/walking
        mock_v5_poi = {
            "status": "1",
            "pois": [
                {
                    "id": "B001",
                    "name": "白塔桥饭店",
                    "type": "餐饮服务;中餐厅",
                    "address": "紫阳街376号",
                    "cityname": "台州市",
                    "adname": "临海市",
                    "location": "121.1234,28.8476",
                    "business": {
                        "business_area": "古城",
                        "rating": "4.7",
                        "cost": "78",
                        "opentime_today": "10:30-20:30",
                        "opentime_week": "周一至周日 10:30-20:30",
                        "tel": "0576-85110000",
                    },
                }
            ],
        }
        with mock.patch.object(amap, "_http_json", return_value=mock_v5_poi):
            poi_res = amap.search_poi("白塔桥饭店", city="临海", amap_key="test_amap_key")
        self.assertTrue(poi_res["ok"])
        self.assertEqual(poi_res["source"], "amap_v5")
        self.assertFalse(poi_res["degraded"])
        self.assertEqual(poi_res["pois"][0]["rating"], 4.7)
        self.assertEqual(poi_res["pois"][0]["avg_cost_cny"], 78.0)
        self.assertEqual(poi_res["pois"][0]["open_time_today"], "10:30-20:30")

        # Mocked multi-modal Amap route
        def _fake_route_http(url: str, timeout: int = 8) -> dict:
            if "/direction/walking" in url:
                return {"status": "1", "route": {"paths": [{"distance": "1200", "cost": {"duration": "960"}}]}}
            if "/direction/driving" in url:
                return {"status": "1", "route": {"taxi_cost": "38", "paths": [{"distance": "12500", "cost": {"duration": "1500", "tolls": "0"}}]}}
            if "/direction/transit/integrated" in url:
                return {
                    "status": "1",
                    "route": {
                        "taxi_cost": "38",
                        "transits": [
                            {
                                "distance": "14000",
                                "duration": "2100",
                                "walking_distance": "450",
                                "cost": "5",
                                "segments": [{"bus": {"buslines": [{"name": "地铁2号线(虹桥火车站--浦东国际机场)"}]}}],
                            }
                        ],
                    },
                }
            return {}

        with mock.patch.object(amap, "_http_json", side_effect=_fake_route_http):
            route_res = amap.estimate_route("121.320,31.194", "121.473,31.230", city="上海", mode="all", amap_key="test_amap_key")
        self.assertTrue(route_res["ok"])
        self.assertFalse(route_res["degraded"])
        self.assertEqual(route_res["modes"]["driving"]["taxi_cost_cny"], 38.0)
        self.assertEqual(route_res["modes"]["transit"]["cost_cny"], 5.0)
        self.assertEqual(route_res["modes"]["transit"]["duration_min"], 35)
        self.assertIn("地铁2号线", route_res["modes"]["transit"]["lines"][0])

        # 2. Without AMAP_API_KEY: graceful zero-key degradation + upgrade hint
        fake_photon = {
            "features": [
                {
                    "properties": {"osm_id": 99, "name": "外滩", "city": "上海", "osm_value": "attraction"},
                    "geometry": {"coordinates": [121.4903, 31.2400]},
                }
            ]
        }
        with (
            mock.patch.dict(os.environ, {}, clear=False),
            mock.patch.object(amap, "_http_json", return_value=fake_photon),
        ):
            os.environ.pop("AMAP_API_KEY", None)
            fb_poi = amap.search_poi("外滩", city="上海")
            self.assertTrue(fb_poi["ok"])
            self.assertTrue(fb_poi["degraded"])
            self.assertIn("AMAP_API_KEY", fb_poi["upgrade_hint"])

        with (
            mock.patch.dict(os.environ, {}, clear=False),
            mock.patch.object(amap, "_fetch_osrm_leg", return_value={"distance_km": 2.1, "duration_min": 8, "mode": "driving", "points": [], "source": "osrm"}),
        ):
            os.environ.pop("AMAP_API_KEY", None)
            fb_route = amap.estimate_route("121.470,31.230", "121.490,31.240", city="上海", mode="all")
            self.assertTrue(fb_route["ok"])
            self.assertTrue(fb_route["degraded"])
            self.assertTrue(fb_route["modes"]["driving"]["available"])
            self.assertFalse(fb_route["modes"]["transit"]["available"])
            self.assertTrue(fb_route["modes"]["transit"]["requires_amap_key"])
            self.assertIn("AMAP_API_KEY", fb_route["upgrade_hint"])

    def test_incremental_itinerary_patch_and_plan_b_switch(self) -> None:
        trip = create_trip("临海慢游", "上海", "临海", "2026-12-28", "2026-12-29", trip_id="lh-inc")
        trip["reminders"] = generate_reminders(trip)

        # 1. Import assigns stable item_ids
        imp = patch_itinerary(
            trip,
            "import",
            itinerary=[
                {
                    "date": "2026-12-28",
                    "theme": "古城日落",
                    "plan_b": "临海市博物馆 + 老茶馆",
                    "items": [
                        {"time": "13:00", "type": "station", "title": "抵达临海站", "place": "临海站"},
                        {"time": "13:30", "type": "hotel", "title": "古城酒店放行李", "place": "紫阳街"},
                        {"time": "15:00", "type": "spot", "title": "台州府城墙", "place": "揽胜门"},
                    ],
                },
                {
                    "date": "2026-12-29",
                    "theme": "东湖返程",
                    "items": [{"time": "10:00", "type": "spot", "title": "东湖公园", "place": "临海东湖"}],
                },
            ],
        )
        self.assertTrue(imp["ok"])
        self.assertEqual(imp["total_days"], 2)
        self.assertIn("reminders", imp["stale_hints"])
        wall_id = trip["itinerary"][0]["items"][2]["item_id"]
        self.assertTrue(wall_id.startswith("d1-"))

        # 2. Add item at specific position
        added = patch_itinerary(
            trip,
            "add_item",
            day_index=1,
            position=4,
            item={"time": "17:30", "type": "food", "title": "白塔桥饭店", "place": "白塔桥饭店"},
        )
        dinner_id = added["affected_item"]["item_id"]
        self.assertEqual(len(trip["itinerary"][0]["items"]), 4)

        # 3. Update item by stable item_id
        upd = patch_itinerary(trip, "update_item", day_index=1, item_id=dinner_id, patch={"time": "18:00", "note": "提前半小时取号"})
        self.assertEqual(upd["affected_item"]["time"], "18:00")
        self.assertEqual(upd["affected_item"]["note"], "提前半小时取号")

        # 4. Move item across days (move 东湖公园 from Day 2 -> Day 1 position 3)
        moved = patch_itinerary(trip, "move_item", day_index=2, title="东湖公园", target_day_index=1, target_position=3)
        self.assertEqual(moved["day_index"], 1)
        self.assertEqual(trip["itinerary"][0]["items"][2]["title"], "东湖公园")
        self.assertEqual(len(trip["itinerary"][1]["items"]), 0)

        # 5. Remove item by 1-based item_index (backward-compatible)
        removed = patch_itinerary(trip, "remove_item", day_index=1, item_index=3)
        self.assertEqual(removed["affected_item"]["title"], "东湖公园")

        # 6. Switch Day 1 to rainy-day Plan B (preserves station & hotel anchors!)
        sw = patch_itinerary(
            trip,
            "switch_plan_b",
            day_index=1,
            plan_b_items=[
                {"time": "14:30", "type": "spot", "title": "临海市博物馆", "place": "临海市博物馆"},
                {"time": "17:00", "type": "food", "title": "古城室内老茶馆", "place": "紫阳街"},
            ],
        )
        self.assertEqual(sw["day"]["active_plan"], "plan_b")
        titles = [it["title"] for it in sw["day"]["items"]]
        self.assertEqual(titles, ["抵达临海站", "古城酒店放行李", "临海市博物馆", "古城室内老茶馆"])

        # 7. Restore Plan A cleanly
        restored = patch_itinerary(trip, "switch_plan_b", day_index=1, restore_plan_a=True)
        self.assertEqual(restored["day"]["active_plan"], "plan_a")
        self.assertEqual([it["title"] for it in restored["day"]["items"]], ["抵达临海站", "古城酒店放行李", "台州府城墙", "白塔桥饭店"])

        # 8. Replace Day 2
        rep = patch_itinerary(
            trip,
            "replace_day",
            day_index=2,
            day_data={"theme": "慢逛返程", "items": [{"time": "14:00", "type": "station", "title": "临海站返程"}]},
        )
        self.assertEqual(rep["day"]["date"], "2026-12-29")
        self.assertEqual(rep["day"]["items"][0]["title"], "临海站返程")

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
            mock.patch.object(FeishuClient, "add_calendar_event_attendees", return_value={"attendees": [{"type": "chat"}]}) as m_att,
            mock.patch.object(FeishuClient, "create_document", return_value=("doc_1", "https://feishu.cn/docx/doc_1")),
            mock.patch.object(
                FeishuClient,
                "write_rich_doc",
                return_value={
                    "blocks_written": 12,
                    "callouts_written": 2,
                    "todos_written": 0,
                    "images_embedded": 0,
                    "replaced_existing": False,
                    "warnings": [],
                },
            ) as m_rich_doc,
            mock.patch.object(FeishuClient, "create_bitable_app", return_value=("app_1", "https://feishu.cn/base/app_1")),
            mock.patch.object(FeishuClient, "create_bitable_table", side_effect=["tbl_1", "tbl_2"]),
            mock.patch.object(FeishuClient, "add_bitable_records", return_value=0),
            mock.patch.object(FeishuClient, "grant_doc_permission", return_value={"granted": True, "member_type": "openchat", "perm": "edit"}) as m_perm,
            mock.patch.object(FeishuClient, "send_card", return_value={"message_id": "msg_1"}) as m_card,
            mock.patch.object(FeishuClient, "delete_calendar_event", return_value=None) as m_del,
        ):
            res1 = sync_trip_to_feishu(trip, cfg, targets=["calendar", "doc", "bitable", "card"], dry_run=False)
            self.assertEqual(res1["synced"]["calendar"]["updated"], 0)
            created_n = res1["synced"]["calendar"]["created"]
            self.assertGreater(created_n, 0)
            self.assertEqual(res1["synced"]["calendar"]["invited"], created_n)
            self.assertEqual(m_att.call_count, created_n)
            self.assertEqual(res1["synced"]["doc"]["format"], "mobile_rich_handbook")
            self.assertTrue(res1["synced"]["doc"]["permission"]["granted"])
            self.assertTrue(res1["synced"]["bitable"]["permission"]["granted"])
            self.assertEqual(m_perm.call_count, 2)
            self.assertEqual(m_rich_doc.call_count, 1)
            # Card sent after doc+bitable includes mobile handbook primary button
            sent_card = m_card.call_args[0][2]
            action_blocks = [el for el in sent_card["elements"] if el.get("tag") == "action"]
            self.assertEqual(len(action_blocks), 1)
            btn_texts = [b["text"]["content"] for b in action_blocks[0]["actions"]]
            self.assertIn("📱 打开手机行程手账", btn_texts)
            self.assertIn("📊 比价与行程多维表", btn_texts)

            # Second sync with unchanged reminders skips all calendar API writes (zero spam!)
            res2 = sync_trip_to_feishu(trip, cfg, targets=["calendar"], dry_run=False)
            self.assertEqual(res2["synced"]["calendar"]["created"], 0)
            self.assertEqual(res2["synced"]["calendar"]["updated"], 0)
            self.assertEqual(res2["synced"]["calendar"]["unchanged"], created_n)
            self.assertEqual(m_cal.call_count, created_n)

            # Mutating ONLY the first reminder updates ONLY that 1 event
            trip["reminders"][0]["title"] += "（已调整）"
            res3 = sync_trip_to_feishu(trip, cfg, targets=["calendar"], dry_run=False)
            self.assertEqual(res3["synced"]["calendar"]["created"], 0)
            self.assertEqual(res3["synced"]["calendar"]["updated"], 1)
            self.assertEqual(res3["synced"]["calendar"]["unchanged"], created_n - 1)
            self.assertEqual(m_cal.call_count, created_n + 1)

            # Incremental day poster push: first push sends Day 1 & Day 2; editing Day 2 pushes ONLY Day 2
            trip["itinerary"] = [
                {"date": "2026-06-01", "theme": "Day 1", "items": [{"time": "10:00", "type": "spot", "title": "兵马俑"}]},
                {"date": "2026-06-02", "theme": "Day 2", "items": [{"time": "10:00", "type": "spot", "title": "大雁塔"}]},
            ]
            p1 = Path(self._tmp.name) / "p1.png"
            p2 = Path(self._tmp.name) / "p2.png"
            p1.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
            p2.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
            trip["journal"] = {
                "posters": [
                    {"day_index": 1, "day_label": "Day 1", "png_path": str(p1)},
                    {"day_index": 2, "day_label": "Day 2", "png_path": str(p2)},
                ]
            }
            with (
                mock.patch.object(FeishuClient, "upload_image", side_effect=["img_1", "img_2", "img_2_new"]) as m_up,
                mock.patch.object(FeishuClient, "send_image", return_value={"message_id": "om_p"}) as m_si,
            ):
                m1 = sync_trip_to_feishu(trip, cfg, targets=["map"], dry_run=False)
                self.assertEqual(m1["synced"]["map"]["count"], 2)
                # Second push with no edits skips sending completely
                m2 = sync_trip_to_feishu(trip, cfg, targets=["map"], dry_run=False)
                self.assertEqual(m2["synced"]["map"]["count"], 0)
                self.assertTrue(m2["synced"]["map"]["skipped_unchanged"])
                # Edit ONLY Day 2 -> pushes ONLY Day 2 poster (never Day 1!)
                trip["itinerary"][1]["items"][0]["title"] = "陕西历史博物馆"
                m3 = sync_trip_to_feishu(trip, cfg, targets=["map"], dry_run=False)
                self.assertEqual(m3["synced"]["map"]["count"], 1)
                self.assertEqual(m3["synced"]["map"]["sent"][0]["day_index"], 2)
                self.assertEqual(m_up.call_count, 3)
                self.assertEqual(m_si.call_count, 3)

            # Cleanup deletes all tracked events
            cl_res = cleanup_feishu_calendar(trip, cfg, dry_run=False)
            self.assertEqual(len(cl_res["deleted"]), created_n)
            self.assertEqual(m_del.call_count, created_n)
            self.assertEqual(trip["feishu_sync"]["calendar_events"], {})

    def test_feishu_mobile_rich_handbook_nav_links_images_and_fallback(self) -> None:
        # 1. One-tap mobile navigation deep links (domestic Amap/Baidu & international Google Maps)
        nav_dom_coords = build_stop_nav_links("台州府城墙", place="揽胜门", city="临海", lat=28.852, lng=121.115, scope="domestic")
        self.assertEqual(nav_dom_coords["primary_label"], "高德导航")
        self.assertIn("uri.amap.com/marker", nav_dom_coords["primary_url"])
        self.assertIn("callnative=1", nav_dom_coords["primary_url"])
        self.assertIn("api.map.baidu.com/marker", nav_dom_coords["baidu"])
        self.assertIn("coord_type=gcj02", nav_dom_coords["baidu"])

        nav_dom_kw = build_stop_nav_links("白塔桥饭店", city="临海", scope="domestic")
        self.assertIn("uri.amap.com/search", nav_dom_kw["primary_url"])

        nav_intl = build_stop_nav_links("浅草寺", city="东京", scope="international")
        self.assertEqual(nav_intl["primary_label"], "Google 导航")
        self.assertIn("google.com/maps/search/", nav_intl["primary_url"])

        # 2. Build rich mobile handbook spec with embedded daily maps, callouts, nav links & native todos
        trip = create_trip(
            "上海→临海2日手账",
            "上海",
            "临海",
            "2026-12-28",
            "2026-12-29",
            companion="couple",
            travelers=["我", "搭子"],
            budget_cny=2600,
            trip_id="lh-handbook",
            planning_style="flexible",
        )
        trip["itinerary"] = [
            {
                "date": "2026-12-28",
                "theme": "古城日落",
                "plan_b": "临海市博物馆 + 老茶馆",
                "items": [
                    {"time": "13:00", "type": "station", "title": "临海站", "lat": 28.875, "lng": 121.028},
                    {"time": "13:30", "type": "hotel", "title": "紫阳街酒店", "place": "紫阳街", "lat": 28.847, "lng": 121.122},
                    {
                        "time": "15:00",
                        "type": "spot",
                        "title": "台州府城墙",
                        "place": "揽胜门",
                        "note": "17:00停止入园",
                        "lat": 28.852,
                        "lng": 121.115,
                        "xhs_url": "https://www.xiaohongshu.com/explore/68fa00880000000003018d8f",
                        "xhs_title": "台州府城墙日落机位实拍",
                    },
                ],
            }
        ]
        trip["price_quotes"] = [
            {
                "id": "hsr-1",
                "label": "12306 高铁二等座",
                "platform": "12306",
                "mode": "train",
                "base_fare": 168,
                "hidden_cash_costs": {"origin_transfer": 20, "dest_transfer": 15},
                "time_breakdown": {"origin_transfer_min": 25, "buffer_min": 30, "main_leg_min": 145, "dest_transfer_min": 20},
            }
        ]
        trip["reminders"] = generate_reminders(trip)
        trip["packing_checklist"] = {
            "证件": [{"item": "身份证", "done": True}, {"item": "充电宝", "done": False}],
        }
        fake_png = Path(self._tmp.name) / "day1.png"
        fake_png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 64)
        trip["route_map"] = {
            "per_day": True,
            "days": [{"day_index": 1, "day_label": "Day 1｜2026-12-28", "png_path": str(fake_png)}],
        }

        spec = build_rich_doc_spec(trip, bitable_url="https://feishu.cn/base/app_demo")
        self.assertEqual(spec["format"], "mobile_rich_handbook")
        self.assertGreaterEqual(spec["stats"]["callout_count"], 4)  # overview, plan_b, reminders, price
        self.assertEqual(spec["stats"]["todo_count"], 2)
        self.assertEqual(spec["stats"]["embedded_map_count"], 1)
        self.assertGreaterEqual(spec["stats"]["nav_link_count"], 4)  # hotel anchor + 3 stops

        # Verify links in Docx runs are properly percent-encoded for Feishu Docx v1 API
        # and Xiaohongshu links use REAL post URLs (never `/search_result`)
        spec_json = json.dumps(spec, ensure_ascii=False)
        self.assertIn("https%3A%2F%2Furi.amap.com%2F", spec_json)
        self.assertIn("https%3A%2F%2Fwww.xiaohongshu.com%2Fexplore%2F68fa00880000000003018d8f", spec_json)
        self.assertNotIn("xiaohongshu.com%2Fsearch_result", spec_json)
        self.assertEqual(spec["stats"]["xhs_post_link_count"], 1)
        self.assertIn("https%3A%2F%2Ffeishu.cn%2Fbase%2Fapp_demo", spec_json)
        # Verify native Todo blocks preserve done states
        todo_blocks = [op["block"] for op in spec["ops"] if op["kind"] == "block" and op["block"].get("block_type") == 17]
        self.assertEqual([b["todo"]["style"]["done"] for b in todo_blocks], [True, False])

        # Verify booked-status doc omits obsolete quotes, booking reminders, and station/hotel rows
        booked_trip = json.loads(json.dumps(trip))
        booked_trip["status"] = "booked"
        booked_rems = generate_reminders(
            booked_trip,
            now=dt.datetime.fromisoformat("2026-12-26T10:00:00+08:00"),
        )
        booked_rem_keys = [r["key"] for r in booked_rems]
        self.assertNotIn("train-release-outbound", booked_rem_keys)
        self.assertNotIn("train-release-return", booked_rem_keys)
        # Also verify past reminders are dropped for upcoming unbooked trips
        upcoming_rems = generate_reminders(
            trip,
            now=dt.datetime.fromisoformat("2026-12-26T10:00:00+08:00"),
        )
        self.assertNotIn("train-release-outbound", [r["key"] for r in upcoming_rems])
        self.assertIn("pretrip-d1-packing", [r["key"] for r in upcoming_rems])
        booked_spec = build_rich_doc_spec(booked_trip, bitable_url="https://feishu.cn/base/app_demo")
        booked_json = json.dumps(booked_spec, ensure_ascii=False)
        self.assertNotIn("跨平台比价与预算摘要", booked_json)
        self.assertNotIn("临海站", booked_json)
        self.assertNotIn("紫阳街酒店", booked_json)
        self.assertIn("台州府城墙", booked_json)
        self.assertIn("https%3A%2F%2Fwww.xiaohongshu.com%2Fexplore%2F68fa00880000000003018d8f", booked_json)

        # Verify card preview contains day digest & mobile handbook button once doc_url is set
        trip["feishu_sync"] = {"doc_url": "https://feishu.cn/docx/doc_demo", "bitable_url": "https://feishu.cn/base/app_demo"}
        card = build_trip_card(trip)
        card_json = json.dumps(card, ensure_ascii=False)
        self.assertIn("每日路线速览", card_json)
        self.assertIn("临海站 → 紫阳街酒店 → 台州府城墙", card_json)
        self.assertIn("📱 打开手机行程手账", card_json)
        self.assertEqual(card["header"]["template"], "orange")

        # 3. Exercise FeishuClient.write_rich_doc (idempotent clear + callout + 3-step image + graceful fallback)
        client = FeishuClient("cli_demo", "sec_demo")
        calls: list[tuple[str, str]] = []

        def _fake_request(method: str, path: str, body=None, auth: bool = True, query=None):
            calls.append((method, path))
            if method == "GET" and path.endswith("/children"):
                return {"items": [{"block_id": "old_1"}, {"block_id": "old_2"}], "has_more": False}
            if method == "POST" and path.endswith("/children"):
                blocks = (body or {}).get("children") or []
                return {"children": [{"block_id": f"blk_{i}"} for i in range(len(blocks))]}
            return {}

        with (
            mock.patch.object(client, "_request", side_effect=_fake_request),
            mock.patch.object(client, "upload_doc_media", return_value="file_tok_day1") as m_up,
        ):
            w_res = client.write_rich_doc("doc_demo", spec, replace_existing=True)
        self.assertTrue(w_res["replaced_existing"])
        self.assertEqual(w_res["images_embedded"], 1)
        self.assertEqual(w_res["todos_written"], 2)
        self.assertGreaterEqual(w_res["callouts_written"], 4)
        self.assertEqual(w_res["warnings"], [])
        self.assertEqual(m_up.call_count, 1)
        self.assertTrue(any(m == "DELETE" and "batch_delete" in p for m, p in calls))
        self.assertTrue(any(m == "POST" and p.endswith("/descendant") for m, p in calls))
        self.assertTrue(any(m == "PATCH" and p.endswith("/blocks/blk_0") for m, p in calls))

        # Graceful degradation when older token lacks docx read & drive:file:upload
        def _fake_restricted_request(method: str, path: str, body=None, auth: bool = True, query=None):
            if method == "GET" and path.endswith("/children"):
                raise FeishuError("missing docx:document:readonly")
            if method == "POST" and path.endswith("/children"):
                blocks = (body or {}).get("children") or []
                return {"children": [{"block_id": f"blk_{i}"} for i in range(len(blocks))]}
            return {}

        with (
            mock.patch.object(client, "_request", side_effect=_fake_restricted_request),
            mock.patch.object(client, "upload_doc_media", side_effect=FeishuError("missing drive:file:upload")),
        ):
            w_fallback = client.write_rich_doc("doc_demo", spec, replace_existing=True)
        self.assertFalse(w_fallback["replaced_existing"])
        self.assertEqual(w_fallback["images_embedded"], 0)
        self.assertEqual(w_fallback["todos_written"], 2)
        self.assertEqual(len(w_fallback["warnings"]), 2)

        # Verify QR registration URL with 14 scopes still fits inside 450-char QR payload budget
        qr_url = feishu_auth.decorate_registration_url("https://open.feishu.cn/page/launcher?user_code=ABCD-1234")
        self.assertLessEqual(len(qr_url), 450)
        self.assertIn("docs:document.media:upload", feishu_auth.WAYGO_FEISHU_ADDONS["scopes"]["tenant"])
        self.assertIn("docs:permission.member:create", feishu_auth.WAYGO_FEISHU_ADDONS["scopes"]["tenant"])
        self.assertIn("docx:document:readonly", feishu_auth.WAYGO_FEISHU_ADDONS["scopes"]["tenant"])

        # 4. Bidirectional pull-before-push: user checks off Todo & adds notes in Feishu Doc -> preserved!
        from lib.feishu import pull_user_edits_from_doc

        trip["feishu_sync"]["last_written_doc_lines"] = spec["written_text_lines"]
        fake_remote_blocks = [
            {"block_type": 4, "heading2": {"elements": [{"text_run": {"content": "🗓️ 每日漫游手账（附实拍与导航）"}}]}},
            {"block_type": 5, "heading3": {"elements": [{"text_run": {"content": "Day 1｜2026-12-28 · 古城日落"}}]}},
            {"block_type": 2, "text": {"elements": [{"text_run": {"content": "记得顺路买蛋清羊尾！"}}]}},
            {"block_type": 4, "heading2": {"elements": [{"text_run": {"content": "🧳 行前打包与证件清单（手机可直接勾选）"}}]}},
            {"block_type": 17, "todo": {"elements": [{"text_run": {"content": "身份证"}}], "style": {"done": True}}},
            {"block_type": 17, "todo": {"elements": [{"text_run": {"content": "充电宝"}}], "style": {"done": True}}},
            {"block_type": 17, "todo": {"elements": [{"text_run": {"content": "带墨镜"}}], "style": {"done": False}}},
            {"block_type": 4, "heading2": {"elements": [{"text_run": {"content": "📝 我的随手记（修改行程时自动保留）"}}]}},
            {"block_type": 12, "bullet": {"elements": [{"text_run": {"content": "想在紫阳街多逛半小时"}}]}},
        ]
        with mock.patch.object(client, "list_doc_children", return_value=fake_remote_blocks):
            pull_res = pull_user_edits_from_doc(client, "doc_demo", trip)
        self.assertTrue(pull_res["pulled"])
        self.assertEqual(pull_res["todos_updated"], 1)  # 充电宝 flipped False -> True
        self.assertEqual(pull_res["todos_added"], 1)  # 带墨镜 added into 我的补充清单
        self.assertEqual(pull_res["inline_edits_captured"], 1)  # 记得顺路买蛋清羊尾！
        self.assertTrue(trip["packing_checklist"]["证件"][1]["done"])
        self.assertEqual(trip["packing_checklist"]["我的补充清单"][0]["item"], "带墨镜")
        self.assertIn("想在紫阳街多逛半小时", trip["feishu_sync"]["user_doc_notes"])
        self.assertTrue(any("蛋清羊尾" in n for n in trip["feishu_sync"]["user_doc_notes"]))

        # Rebuilding the doc spec preserves the newly checked Todo state & user notes
        spec_after = build_rich_doc_spec(trip)
        todo_after = {
            b["todo"]["elements"][0]["text_run"]["content"]: b["todo"]["style"]["done"]
            for op in spec_after["ops"]
            if op["kind"] == "block" and op["block"].get("block_type") == 17
            for b in [op["block"]]
        }
        self.assertEqual(todo_after["身份证"], True)
        self.assertEqual(todo_after["充电宝"], True)
        self.assertEqual(todo_after["带墨镜"], False)
        spec_after_json = json.dumps(spec_after, ensure_ascii=False)
        self.assertIn("想在紫阳街多逛半小时", spec_after_json)
        self.assertIn("蛋清羊尾", spec_after_json)

    def test_mcp_server_protocol_and_http_bridge_openapi(self) -> None:
        init_resp = mcp_server.handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        self.assertEqual(init_resp["result"]["serverInfo"]["name"], "waygo-mcp")

        list_resp = mcp_server.handle_rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        names = {t["name"] for t in list_resp["result"]["tools"]}
        self.assertIn("waygo_compare_quotes", names)
        self.assertIn("waygo_monitor_trip", names)
        self.assertIn("waygo_feishu_sync", names)
        self.assertIn("waygo_trip_get", names)
        self.assertIn("waygo_trip_itinerary_patch", names)
        self.assertIn("waygo_12306_query", names)
        self.assertIn("waygo_amap_poi", names)
        self.assertIn("waygo_amap_route", names)
        self.assertNotIn("waygo_settle_expenses", names)
        self.assertNotIn("waygo_tally_votes", names)

        # Verify MCP trip_create -> trip_itinerary_patch -> trip_get flow
        create_trip("MCP测试", "上海", "杭州", "2026-05-01", "2026-05-02", trip_id="mcp-t1")
        patch_resp = mcp_server.handle_rpc(
            {
                "jsonrpc": "2.0",
                "id": 21,
                "method": "tools/call",
                "params": {
                    "name": "waygo_trip_itinerary_patch",
                    "arguments": {
                        "trip_id": "mcp-t1",
                        "operation": "add_item",
                        "day_index": 1,
                        "item": {"time": "10:00", "type": "spot", "title": "西湖断桥"},
                    },
                },
            }
        )
        self.assertFalse(patch_resp["result"]["isError"])
        get_resp = mcp_server.handle_rpc(
            {"jsonrpc": "2.0", "id": 22, "method": "tools/call", "params": {"name": "waygo_trip_get", "arguments": {"trip_id": "mcp-t1"}}}
        )
        self.assertFalse(get_resp["result"]["isError"])
        trip_data = json.loads(get_resp["result"]["content"][0]["text"])
        self.assertEqual(trip_data["itinerary"][0]["items"][0]["title"], "西湖断桥")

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
        self.assertIn("/api/12306/query", spec["paths"])
        self.assertIn("/api/amap/poi", spec["paths"])
        self.assertIn("/api/amap/route", spec["paths"])
        self.assertIn("/api/trip/get", spec["paths"])
        self.assertIn("/api/trip/itinerary/patch", spec["paths"])
        self.assertNotIn("/api/settle", spec["paths"])
        self.assertEqual(http_bridge.handle_api_post("/api/trip/get", {"trip_id": "mcp-t1"})["trip_id"], "mcp-t1")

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

        r2c = subprocess.run(
            cli + ["trip", "patch-itinerary", "--trip", "hz-xm", "--op", "add_item", "--day", "1", "--json", '{"time":"14:00","type":"spot","title":"鼓浪屿"}'],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(json.loads(r2c.stdout)["affected_item"]["title"], "鼓浪屿")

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
        with (
            mock.patch.object(feishu_auth, "_post_form", side_effect=responses),
            mock.patch.object(feishu_auth, "_open_url_in_browser", return_value=(True, "mock_open")) as m_open,
            mock.patch.object(
                feishu_auth,
                "inspect_feishu_bot_status",
                return_value={
                    "checked": True,
                    "bot_enabled": True,
                    "bot_activate_status": 2,
                    "pending_audit": False,
                    "has_im_resource": True,
                    "has_doc_media_upload": True,
                    "developer_console_url": "https://open.feishu.cn/app/cli_a1b2c3d4e5/version",
                    "bot_settings_url": "https://open.feishu.cn/app/cli_a1b2c3d4e5/bot",
                    "hint": "机器人能力已上线激活",
                },
            ),
        ):
            started = feishu_auth.begin_qr_registration()
            self.assertTrue(started["ok"])
            self.assertTrue(started["browser_opened"])
            self.assertEqual(started["auth_priority"], ["browser_page", "qr_code", "fallback_link"])
            self.assertEqual(started["user_code"], "ABCD-1234")
            self.assertTrue(started["scopes_preloaded"])
            self.assertIn("open.feishu.cn/page/launcher", started["verification_uri_complete"])
            self.assertIn("name=WayGo", started["verification_uri_complete"])
            self.assertIn("addons=", started["verification_uri_complete"])
            self.assertIn("createOnly=true", started["verification_uri_complete"])
            self.assertIn("█", started["qr_terminal"])
            m_open.assert_called_once_with(started["verification_uri_complete"])
            qr_page = Path(started["qr_page_path"])
            self.assertTrue(qr_page.is_file())
            self.assertIn("<svg", qr_page.read_text(encoding="utf-8"))

            pending = feishu_auth.poll_qr_registration(wait=False)
            self.assertFalse(pending["ok"])
            self.assertEqual(pending["status"], "pending")

            done = feishu_auth.poll_qr_registration(wait=False)
            self.assertTrue(done["ok"])
            self.assertEqual(done["status"], "authorized")
            # Temporary QR HTML page is cleaned up once auth completes
            self.assertFalse(qr_page.exists())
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

        # 4. Verify auto-push triggers ONLY for personal DM (open_id), skips group chat_id, and degrades gracefully
        group_cfg = {"app_id": "cli_test", "app_secret": "sec_test", "chat_id": "oc_group", "receive_id_type": "chat_id"}
        self.assertIsNone(auto_send_map_images_to_personal_dm(res["days"], group_cfg))
        with (
            mock.patch.object(FeishuClient, "upload_image", side_effect=["img_a", "img_b"]),
            mock.patch.object(FeishuClient, "send_image", side_effect=[{"message_id": "m1"}, {"message_id": "m2"}]),
        ):
            auto_ok = auto_send_map_images_to_personal_dm(res["days"], cfg)
            self.assertIsNotNone(auto_ok)
            self.assertTrue(auto_ok["ok"])
            self.assertTrue(auto_ok["auto"])
            self.assertEqual(auto_ok["count"], 2)
        with mock.patch.object(FeishuClient, "upload_image", side_effect=FeishuError("missing im:resource")):
            auto_fb = auto_send_map_images_to_personal_dm(res["days"], cfg)
            self.assertIsNotNone(auto_fb)
            self.assertFalse(auto_fb["ok"])
            self.assertTrue(auto_fb["skipped"])

        # 5. Verify multi-target feishu sync gracefully skips calendar permission errors so doc/bitable/card still succeed
        cal_trip = create_trip("日历降级测试", "上海", "泉州", "2027-01-04", "2027-01-07", trip_id="qz-cal-fb")
        cal_trip["reminders"] = [{"key": "r1", "title": "出发", "start_time": "2027-01-04T10:00:00+08:00"}]
        with (
            mock.patch.object(FeishuClient, "upsert_calendar_event", side_effect=FeishuError("calendar scope pending")),
            mock.patch.object(FeishuClient, "create_document", return_value=("doc_ok", "https://feishu.cn/docx/doc_ok")),
            mock.patch.object(FeishuClient, "write_rich_doc", return_value={"blocks_written": 3, "images_embedded": 0, "images_skipped": 0, "replaced_existing": False}),
            mock.patch.object(FeishuClient, "create_bitable_app", return_value=("bt_ok", "https://feishu.cn/base/bt_ok")),
            mock.patch.object(FeishuClient, "create_bitable_table", return_value="tbl_1"),
            mock.patch.object(FeishuClient, "add_bitable_records", return_value=0),
            mock.patch.object(FeishuClient, "send_card", return_value={"message_id": "om_card_ok"}),
        ):
            partial = sync_trip_to_feishu(cal_trip, cfg, targets=["calendar", "doc", "bitable", "card"], dry_run=False)
            self.assertTrue(partial["synced"]["calendar"]["skipped"])
            self.assertEqual(partial["synced"]["doc"]["doc_id"], "doc_ok")
            self.assertEqual(partial["synced"]["bitable"]["app_token"], "bt_ok")
            self.assertEqual(partial["synced"]["card"]["message_id"], "om_card_ok")

    def test_mbti_planning_style_inheritance_formatting_map_and_feishu_doc(self) -> None:
        # 1. Default profile style is 'flexible' (also covers legacy profiles without the key)
        self.assertEqual(load_profile()["planning_style"], "flexible")
        self.assertEqual(normalize_planning_style("J人"), "j")
        self.assertEqual(normalize_planning_style("混合型"), "flexible")
        self.assertEqual(normalize_planning_style("P人"), "p")
        with self.assertRaises(ValueError):
            normalize_planning_style("unknown")

        # 2. Profile default propagates to new trips and supports per-trip override
        update_profile({"home_city": "上海", "planning_style": "p"})
        self.assertEqual(load_profile()["planning_style"], "p")

        trip_p = create_trip("上海→临海", "上海", "临海", "2026-12-28", "2026-12-28", trip_id="style-p")
        self.assertEqual(trip_p["planning_style"], "p")

        trip_j = create_trip(
            "上海→临海(J)",
            "上海",
            "临海",
            "2026-12-28",
            "2026-12-28",
            trip_id="style-j",
            planning_style="j",
        )
        self.assertEqual(trip_j["planning_style"], "j")

        # 3. Time formatting rules: J (exact), flexible (coarse soft + exact hard), P (hidden soft + exact hard)
        soft_spot = {"time": "14:40", "type": "spot", "title": "台州府城墙"}
        soft_food = {"time": "18:00", "type": "food", "title": "白塔桥饭店"}
        soft_hotel = {"time": "13:25", "type": "hotel", "title": "紫阳街酒店"}
        coarse_spot = {"time": "上午", "type": "spot", "title": "东湖公园"}
        hard_train = {"time": "10:30", "type": "station", "title": "上海虹桥站"}
        hard_reserved = {
            "time": "15:00",
            "type": "spot",
            "title": "临海市博物馆",
            "reservation": {"advance_days": 3, "release_time": "20:00"},
        }
        hard_omakase = {"time": "19:00", "type": "food", "title": "预约制日料", "hard_time": True}
        soft_override_station = {"time": "13:00", "type": "station", "title": "到达站", "hard_time": False}

        self.assertEqual(format_item_time(soft_spot, "j"), "14:40")
        self.assertEqual(format_item_time(soft_spot, "flexible"), "下午")
        self.assertEqual(format_item_time(soft_spot, "p"), "")

        self.assertEqual(format_item_time(soft_food, "flexible"), "傍晚")
        self.assertEqual(format_item_time(soft_food, "p"), "")
        self.assertEqual(format_item_time(soft_hotel, "flexible"), "中午")
        self.assertEqual(format_item_time(soft_hotel, "p"), "")
        self.assertEqual(format_item_time(coarse_spot, "flexible"), "上午")
        self.assertEqual(format_item_time(coarse_spot, "p"), "")

        for item, expected in (
            (hard_train, "10:30"),
            (hard_reserved, "15:00"),
            (hard_omakase, "19:00"),
        ):
            self.assertEqual(format_item_time(item, "j"), expected)
            self.assertEqual(format_item_time(item, "flexible"), expected)
            self.assertEqual(format_item_time(item, "p"), expected)
        self.assertEqual(format_item_time(soft_override_station, "p"), "")

        # 4. Non-destructive route map & Feishu doc rendering across P -> flexible -> J
        trip_p["itinerary"] = [
            {
                "date": "2026-12-28",
                "theme": "古城漫游",
                "plan_b": "临海市博物馆",
                "items": [
                    {"time": "10:30", "type": "station", "title": "临海站", "lat": 28.875, "lng": 121.028, "note": "高铁抵达"},
                    {"time": "13:25", "type": "hotel", "title": "紫阳街酒店", "lat": 28.847, "lng": 121.122, "note": "放行李"},
                    {"time": "14:40", "type": "spot", "title": "台州府城墙", "lat": 28.852, "lng": 121.115, "note": "17:00停止入园"},
                    {
                        "time": "16:00",
                        "type": "spot",
                        "title": "临海市博物馆",
                        "lat": 28.841,
                        "lng": 121.147,
                        "reservation": {"advance_days": 3, "release_time": "20:00"},
                        "note": "周一闭馆",
                    },
                    {"time": "18:00", "type": "food", "title": "白塔桥饭店", "lat": 28.849, "lng": 121.125, "note": "顺路吃晚饭"},
                ],
            }
        ]
        save_trip(trip_p)

        with mock.patch("lib.routemap.capture_html_screenshot", return_value=(False, "test_mock")):
            map_p = render_trip_route_map(trip_p, allow_network_geocode=False, render_png=True)
            map_flex = render_trip_route_map(trip_p, allow_network_geocode=False, render_png=True, planning_style="flexible")
            map_j = render_trip_route_map(trip_p, allow_network_geocode=False, render_png=True, planning_style="j")

        self.assertEqual([s["time"] for s in map_p["stops"]], ["10:30", "", "", "16:00", ""])
        self.assertEqual([s["time"] for s in map_flex["stops"]], ["10:30", "中午", "下午", "16:00", "傍晚"])
        self.assertEqual([s["time"] for s in map_j["stops"]], ["10:30", "13:25", "14:40", "16:00", "18:00"])
        # Raw trip itinerary remains untouched (non-destructive)
        self.assertEqual(trip_p["itinerary"][0]["items"][2]["time"], "14:40")

        # Feishu Cloud Doc reflects P / flexible / J silently without J/P badge text
        doc_p = "\n".join(build_doc_lines(trip_p))
        self.assertIn("1. 10:30 临海站（高铁抵达）", doc_p)
        self.assertIn("3. 台州府城墙（17:00停止入园）", doc_p)
        self.assertIn("4. 16:00 临海市博物馆（周一闭馆）", doc_p)
        self.assertNotIn("14:40", doc_p)
        self.assertNotIn("P人随性版", doc_p)

        update_trip("style-p", {"planning_style": "flexible"})
        doc_flex = "\n".join(build_doc_lines(load_trip("style-p")))
        self.assertIn("- 10:30 临海站（高铁抵达）", doc_flex)
        self.assertIn("- 下午 台州府城墙（17:00停止入园）", doc_flex)
        self.assertIn("- 16:00 临海市博物馆（周一闭馆）", doc_flex)
        self.assertIn("- 傍晚 白塔桥饭店（顺路吃晚饭）", doc_flex)

        # 5. CLI, MCP, and interactive wizard onboarding
        env = dict(os.environ, WAYGO_HOME=self._tmp.name)
        cli = [sys.executable, str(SCRIPTS_DIR / "waygo.py")]
        subprocess.run(cli + ["profile", "set", "--planning-style", "j"], env=env, capture_output=True, text=True, check=True)
        st_cli = json.loads(subprocess.run(cli + ["status"], env=env, capture_output=True, text=True, check=True).stdout)
        self.assertEqual(st_cli["planning_style"], "j")

        mcp_upd = mcp_server.handle_rpc(
            {
                "jsonrpc": "2.0",
                "id": 21,
                "method": "tools/call",
                "params": {"name": "waygo_profile_update", "arguments": {"planning_style": "p"}},
            }
        )
        self.assertFalse(mcp_upd["result"]["isError"])
        self.assertEqual(json.loads(mcp_upd["result"]["content"][0]["text"])["planning_style"], "p")

        mcp_st = mcp_server.handle_rpc(
            {"jsonrpc": "2.0", "id": 22, "method": "tools/call", "params": {"name": "waygo_status", "arguments": {}}}
        )
        self.assertEqual(json.loads(mcp_st["result"]["content"][0]["text"])["planning_style"], "p")

        # Interactive onboarding wizard saves home_city + pace + planning_style
        with mock.patch("builtins.input", side_effect=["北京", "1", "3", "不吃香菜"]):
            wizard.run_profile_setup()
        prof_after = load_profile()
        self.assertEqual(prof_after["home_city"], "北京")
        self.assertEqual(prof_after["default_pace"], "relaxed")
        self.assertEqual(prof_after["planning_style"], "p")
        self.assertIn("不吃香菜", prof_after["dietary_restrictions"])

    def test_photos_and_mobile_journal_posters(self) -> None:
        # 1. Clean query extraction & strict real Xiaohongshu post URL validation
        qs = photos.extract_photo_queries("返回古城吃斯丹姜母鸭（总店）", place="泉州斯丹姜母鸭", city="泉州")
        self.assertTrue(any("姜母鸭" in q for q in qs))
        xhs_search = photos.build_xiaohongshu_search_url("泉州开元寺", city="泉州")
        self.assertIn("xiaohongshu.com/search_result", xhs_search)
        self.assertFalse(photos.is_xiaohongshu_post_url(xhs_search))
        self.assertTrue(photos.is_xiaohongshu_post_url("https://www.xiaohongshu.com/explore/68ef1a6b0000000004029fc2"))
        self.assertTrue(photos.is_xiaohongshu_post_url("https://www.xiaohongshu.com/discovery/item/68ef1a6b0000000004029fc2"))
        self.assertTrue(photos.is_xiaohongshu_post_url("https://xhslink.com/a/abc123"))
        self.assertEqual(
            photos.normalize_xhs_post_url("https://www.xiaohongshu.com/discovery/item/68ef1a6b0000000004029fc2"),
            "https://www.xiaohongshu.com/explore/68ef1a6b0000000004029fc2",
        )

        # Verify mobile journal template uses bespoke SVG icons with zero emoji
        tpl_text = journal.JOURNAL_TEMPLATE_PATH.read_text(encoding="utf-8")
        self.assertIn("const ICON_PATHS", tpl_text)
        self.assertIn("<svg class=\"ic\"", tpl_text)
        for banned_emoji in ("✨", "🧭", "🗺️", "📅", "👥", "💰", "🏨", "📌", "☔", "📕", "🧳", "⏰", "🚄"):
            self.assertNotIn(banned_emoji, tpl_text)

        # 2. Build per-day vertical mobile journal posters with mocked real photo fetch
        trip = create_trip(
            "上海→泉州漫游",
            "上海",
            "泉州",
            "2027-01-04",
            "2027-01-05",
            companion="couple",
            travelers=["我", "搭子"],
            budget_cny=3200,
            trip_id="qz-journal-test",
        )
        trip["itinerary"] = [
            {
                "date": "2027-01-04",
                "theme": "古城夜色与炖牛排",
                "plan_b": "非遗馆 + 老茶馆听南音",
                "items": [
                    {"time": "16:42", "type": "station", "title": "泉州南站", "lat": 24.81, "lng": 118.59},
                    {
                        "time": "18:00",
                        "type": "spot",
                        "title": "泉州开元寺",
                        "place": "泉州开元寺",
                        "note": "看东西双塔",
                        "lat": 24.914,
                        "lng": 118.582,
                        "xhs_url": "https://www.xiaohongshu.com/explore/68ef1a6b0000000004029fc2",
                    },
                    {"time": "19:30", "type": "food", "title": "斯丹姜母鸭", "place": "泉州斯丹姜母鸭", "note": "麻油老姜慢炖", "lat": 24.908, "lng": 118.587},
                ],
            },
            {
                "date": "2027-01-05",
                "theme": "西街慢逛与簪花",
                "plan_b": "海外交通史博物馆",
                "items": [
                    {"time": "09:30", "type": "spot", "title": "西街", "place": "泉州西街", "lat": 24.913, "lng": 118.584},
                ],
            },
        ]
        trip["packing_checklist"] = {"证件": [{"item": "身份证", "done": False}]}
        trip["reminders"] = generate_reminders(trip)
        save_trip(trip)

        fake_jpg_path = Path(self._tmp.name) / "kaiyuan.jpg"
        fake_jpg_bytes = b"\xff\xd8\xff\xe0" + b"\x00" * 1200
        fake_jpg_path.write_bytes(fake_jpg_bytes)
        fake_photo = {
            "url": "https://bkimg.cdn.bcebos.com/pic/demo.jpg",
            "source": "baike",
            "matched_title": "泉州开元寺",
            "local_path": str(fake_jpg_path),
            "data_uri": "data:image/jpeg;base64,/9j/4AAQ",
        }
        with (
            mock.patch.object(photos, "resolve_stop_photo", return_value=fake_photo),
            mock.patch.object(photos, "_fetch_xhs_posts_from_public_search", return_value=([], False)),
            mock.patch.object(journal, "capture_vertical_poster_png", return_value=(False, "test_mock")),
        ):
            j_res = journal.render_trip_journal(
                trip,
                allow_network_geocode=False,
                allow_network_photos=True,
                render_posters=True,
            )
        self.assertTrue(j_res["ok"])
        self.assertEqual(j_res["day_count"], 2)
        self.assertGreaterEqual(j_res["photos_attached"], 3)
        self.assertEqual(j_res["xhs_posts_attached"], 1)
        self.assertNotIn("ics_path", j_res)
        self.assertNotIn("html_path", j_res)
        poster_html = Path(j_res["posters"][0]["html_path"]).read_text(encoding="utf-8")
        self.assertIn("data:image/jpeg;base64,/9j/4AAQ", poster_html)
        self.assertIn("xiaohongshu.com/explore/68ef1a6b0000000004029fc2", poster_html)
        self.assertNotIn("xiaohongshu.com/search_result", poster_html)
        self.assertIn("uri.amap.com/marker", poster_html)
        self.assertTrue(Path(j_res["posters"][0]["png_path"]).read_bytes().startswith(b"\x89PNG\r\n\x1a\n"))

        # 3. Single-day re-render (--day 2) preserves Day 1 poster metadata in trip["journal"]["posters"]
        with (
            mock.patch.object(photos, "resolve_stop_photo", return_value=fake_photo),
            mock.patch.object(photos, "_fetch_xhs_posts_from_public_search", return_value=([], False)),
            mock.patch.object(journal, "capture_vertical_poster_png", return_value=(False, "test_mock")),
        ):
            j_day2 = journal.render_trip_journal(
                trip,
                allow_network_geocode=False,
                allow_network_photos=True,
                render_posters=True,
                day_filter=2,
            )
        self.assertEqual(j_day2["day_count"], 1)
        self.assertEqual(j_day2["posters"][0]["day_index"], 2)
        self.assertEqual([p["day_index"] for p in trip["journal"]["posters"]], [1, 2])


if __name__ == "__main__":
    unittest.main()
