"""Public flight and room searches, without a network, account or local setup."""

import datetime as dt
import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import http_bridge
from lib import domestic, quick, tourmind


class TourMindTests(unittest.TestCase):
    def setUp(self):
        self.start = (dt.date.today() + dt.timedelta(days=4)).isoformat()
        self.end = (dt.date.today() + dt.timedelta(days=6)).isoformat()
        self.flight = dict(kind="flight", origin="上海市", destination="北京", start_date=self.start)
        self.hotel = dict(kind="hotel", destination="北京", start_date=self.start, end_date=self.end, adults=2)
        self.segment = dict(departure_airport="PVG", arrival_airport="PKX", duration_minutes=145, departure_terminal="T2",
                            departure_time=self.start + " 17:50", arrival_time=self.start + " 20:15",
                            airline="HO", flight_no="1253", cabin_class="Y", available_seats=5)
        self.offer = dict(offer_id="private", currency="CNY", adult_fare="351.05", adult_tax="200",
                          total_price="551.05", adults=1, children=0, infants=0, segments=[self.segment],
                          journeys=[dict(departure_airport="PVG", arrival_airport="PKX", transfer_count=0)])

    def test_deduplicate_by_airports_and_times_and_charge_tax_once(self):
        seg = self.segment
        invalid = [dict(self.offer, **bad) for bad in [
            {"segments": [seg, seg]}, {"currency": "USD"}, {"total_price": "351.05"}, {"adult_tax": "NaN"},
            {"adults": 2}, {"segments": [dict(seg, departure_time=self.end + " 17:50")]},
            {"segments": [dict(seg, available_seats=0)]}, {"segments": [dict(seg, cabin_class="C")]},
            {"segments": [dict(seg, departure_airport="SZX")], "journeys": [
                dict(departure_airport="SZX", arrival_airport="PKX", transfer_count=0)]},
        ]]
        baggage = [dict(passenger_type="adult", segment_index=1, type="checked", pieces=0, weight_kg=20)]
        offers = invalid + [dict(self.offer, total_price="555", adult_fare="355"), dict(self.offer, baggage=baggage)]
        with mock.patch.object(tourmind, "_post", side_effect=[TimeoutError(), {"offers": offers}]) as call:
            q = quick.quick_search(dict(self.flight, transfers={"PVG": {"cash": 10}, "PKX": {"cash": 39}},
                                        flight_fees={"HO1253": {"included": True}}), sources={"tourmind"})
        self.assertEqual(call.call_args.kwargs["legs"], [dict(departure="SHA", arrival="PEK", departure_date=self.start)])
        self.assertEqual(q["offers_checked"], 1)
        row, = q["quotes"]
        self.assertEqual((row["number"], row["base_fare"], row["cost"]["ticket_fees"]), ("HO1253", 351.05, 200))
        self.assertEqual((row["ticket_total"], row["cost"]["total"]), (551.05, 600.05))
        self.assertEqual(row["cost"]["fee_detail"], "aggregate")
        self.assertNotIn("airport_fee", row["cost"])
        self.assertEqual(str(row["fee_evidence"]["adult_tax"]), str(self.offer["adult_tax"]))
        self.assertEqual(row["baggage"], {"checked": {"weight_kg": 20}})
        self.assertEqual(q["recommendation"]["verified_flight_price"], 551.05)
        self.assertNotIn("private", str(q))
        self.assertNotIn("url", row)
        self.assertIsNone(quick.compare_quotes([row])["lowest_true_cash"])

    def test_party_flight_requires_echoed_count_capacity_and_exact_taxed_total(self):
        valid = dict(self.offer, adults=4, total_price="2204.20")
        for bad in (self.offer, dict(valid, total_price="551.05"),
                    dict(valid, segments=[dict(self.segment, available_seats=3)]), dict(valid, children=1)):
            self.assertIsNone(tourmind._flight(bad, ["PVG"], ["PKX"], self.start, 4))
        with mock.patch.object(tourmind, "_post", side_effect=[{}, {"offers": [valid]}]) as call, \
             mock.patch.object(quick, "domestic_search") as domestic, mock.patch.object(quick, "wego_quotes") as wego:
            result = quick.quick_search(dict(self.flight, adults=4), sources={"tourmind", "fliggy", "wego"})
        self.assertEqual(call.call_args.kwargs["adults"], 4)
        domestic.assert_not_called()
        wego.assert_not_called()
        self.assertEqual(result["sources"]["wego"], "unsupported_party")
        q, = result["quotes"]
        self.assertEqual((q["base_fare"], q["cost"]["ticket_fees"], q["ticket_total"]), (1404.2, 800, 2204.2))
        self.assertEqual(q["fee_evidence"]["adult_tax"], "200")
        self.assertEqual(result["recommendation"]["verified_flight_price"], 2204.2)

    def test_multiroom_total_is_already_for_every_room_and_night(self):
        rate = dict(currency="CNY", total_price="989.64", per_night_price="247.41", is_on_request=False)
        product = dict(max_occupancy=2, rate=rate)
        products = [dict(product, rate=dict(rate, total_price=494.82)), dict(product, max_occupancy=1), product]
        rooms = dict(room_types=[dict(name_cn="双床房", products=products)])
        replies = [{}, {"regions": [dict(name_cn="北京", country="China", region_type="City", region_id=569)]},
                   {"hotels": [dict(hotel_name_cn="甲酒店", hotel_id="1")]},
                   {"results": [dict(hotel_id="1", ok=True, data=rooms)]}]
        with mock.patch.object(tourmind, "_post", side_effect=replies) as call:
            result = quick.quick_search(dict(self.hotel, adults=4, rooms=2), sources={"tourmind"})
        for req in call.call_args_list[-2:]:
            self.assertEqual((req.kwargs["adults"], req.kwargs["room_count"]), (2, 2))
        room, = result["room_offers"]
        self.assertEqual((room["room_total"], room["adults"], room["adults_per_room"]), (989.64, 4, 2))
        self.assertEqual(result["links"], {})

    def test_match_only_same_flight_preserving_price_and_platform_link(self):
        card = {"from_stop": "上海 浦东T2", "to_stop": "北京 大兴", "mode": "flight", "main_leg_min": 145,
                "id": "ct", "number": "HO1253", "label": "HO1253", "departure": "17:50", "arrival": "20:15",
                "base_fare": 345, "platform": "携程", "source": "ctrip/flight", "url": "https://m.ctrip.com/"}
        fly = dict(card, platform="飞猪", source="fliggy/flight", id="fg", base_fare=327, from_stop="PVG",
                   to_stop="PKX", url="https://router.feizhu.com/ws/test")
        rows = [dict(card, id="different", from_stop="上海 虹桥T1", base_fare=120),
                dict(card, id="overnight", arrival_day_offset=1, base_fare=100),
                dict(card, id="later", departure="18:50", base_fare=150), card, fly]
        with mock.patch.object(tourmind, "_post", side_effect=[{}, {"offers": [self.offer]}]), \
                mock.patch.object(quick, "domestic_search", return_value={"providers": {}, "quotes": rows}):
            q = quick.quick_search(self.flight, sources={"fliggy", "ctrip", "tourmind"})
        match, = q["flight_comparisons"]
        self.assertEqual(match["number"], "HO1253")
        offers = {o["platform"]: o for o in match["offers"]}
        self.assertEqual(len(match["offers"]), 3)
        self.assertIsNone(offers["携程"]["ticket_total"])
        self.assertIsNone(offers["飞猪"]["ticket_total"])
        self.assertNotIn("estimated_ticket_total", str(offers))
        self.assertEqual(offers["TourMind"]["ticket_total"], 551.05)
        self.assertEqual(q["recommendation"]["domestic_lowest_display"], {"飞猪": "fg", "携程": "overnight"})
        ids = {r["id"]: r.get("url") for r in q["quotes"]}
        self.assertEqual([ids[offers[k]["quote_id"]] for k in ("携程", "飞猪", "TourMind")],
                         [card["url"], fly["url"], None])

    def test_hotel_batch_matches_stay_and_skips_on_request_or_wrong_occupancy(self):
        rate = dict(currency="CNY", total_price=300.12, per_night_price=150.06, is_on_request=False,
                    rate_code="private", stripe_payment_fee=dict(currency="CNY", fee_amount=10.5, payable_amount=310.62))
        product = dict(max_occupancy=2, meal_type="2", rate=rate, cancellation_policy={"effective_non_refundable": True})
        products = [dict(product, rate=dict(rate, total_price=1, is_on_request=True)),
                    dict(product, rate=dict(rate, total_price=2), max_occupancy=1),
                    dict(product, rate=dict(rate, total_price=3, currency="USD")), product]
        rooms = dict(room_types=[dict(name_cn="标准间", products=products)], web_url="private")
        values = [{}, {"regions": [dict(name_cn="北京", country=c, region_type="City", region_id=n)
                                   for c, n in [("Poland", 10), ("China", 569)]]},
                  {"hotels": [dict(hotel_name_cn="甲酒店", hotel_id="1", min_price=1)]},
                  {"results": [dict(hotel_id="2", ok=True, data=rooms), dict(hotel_id="1", ok=True, data=rooms)]}]
        with mock.patch.object(tourmind, "_post", side_effect=values) as call:
            result = quick.quick_search(self.hotel, sources={"tourmind"})
        self.assertEqual(call.call_args_list[2].kwargs["region_id"], 569)
        self.assertEqual(call.call_args.kwargs, dict(hotel_ids=["1"], adults=2, children=0, children_ages=[],
                                                    room_count=1, check_in_date=self.start, check_out_date=self.end))
        self.assertEqual(result["status"], "room_rates")
        room, = result["room_offers"]
        self.assertEqual((room["hotel"], room["room_total"], room["if_paid_by_stripe"]), ("甲酒店", 300.12, 310.62))
        self.assertEqual((room["breakfast_count"], room["cancellation"]), (2, "不可退款"))
        self.assertIsNone(room["tax_inclusive"])
        self.assertNotIn("private", str(result))
        self.assertEqual(result["quotes"], [])

    def test_ctrip_hotel_discards_wrong_date_wrong_nights_and_tracking(self):
        day = self.start.replace("-", "")
        link = f"https://m.ctrip.com/webapp/hotels/detail?hotelid=123&atime={day}&days=2&token=private"
        text = f"### 北京甲酒店\n- **价格**：约100元\n- [预定链接](<{link}>)"
        self.assertEqual(domestic._ctrip_hotels(text.replace(day, "20010101"), self.start, self.end), [])
        self.assertEqual(domestic._ctrip_hotels(text.replace("days=2", "days=1"), self.start, self.end), [])
        self.assertEqual(domestic._ctrip_hotels(text.replace("days=2", "days=1&days=2"), self.start, self.end), [])
        candidate, = domestic._ctrip_hotels(text, self.start, self.end)
        self.assertEqual(candidate["url"], link.split("&token")[0])
        self.assertNotIn("100", str(candidate))

    def test_host_opt_in_and_guest_endpoint_limits(self):
        with mock.patch.dict(os.environ, {"WAYGO_BRIDGE_PROVIDERS": ""}), \
                mock.patch.object(tourmind, "_post", side_effect=TimeoutError("private")) as call:
            post = http_bridge.handle_api_post
            post("/api/quick", self.flight, search_only=True)
            os.environ["WAYGO_BRIDGE_PROVIDERS"] = "tourmind"
            post("/api/quick", dict(self.flight, kind="train"), search_only=True)
            call.assert_not_called()
            result = post("/api/quick", self.flight, search_only=True)
            self.assertEqual(result["sources"], {"tourmind": "timeout"})
            self.assertNotIn("private", str(result))
        with mock.patch.object(tourmind.urllib.request, "build_opener") as build:
            opener = build.return_value
            response = opener.open.return_value.__enter__.return_value
            response.read.return_value = b'{"code":401,"data":{"offers":[]}}'
            with self.assertRaises(ValueError):
                tourmind._post("search_flights", adults=1)
            req = opener.open.call_args.args[0]
            self.assertEqual(req.full_url, "https://airxapi.hlzinterface.cn/skill/flight/v1/search_flights")
            self.assertEqual(json.loads(req.data), {"adults": 1})
            self.assertNotIn("X-Skill-Token", dict(req.header_items()))
            with self.assertRaises(ValueError):
                tourmind._post("create_booking")
            self.assertEqual(opener.open.call_count, 1)
