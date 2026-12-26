"""Contract and isolation tests for WayGo's additional public flight/hotel searches."""

import datetime as dt
import io
import json
import os
import sys
import unittest
from email.message import Message
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import http_bridge
from lib import quick, supplier_mcp, suppliers


class SupplierTests(unittest.TestCase):
    def setUp(self):
        start = dt.date.today() + dt.timedelta(days=9)
        self.day = start.isoformat()
        self.end = (start + dt.timedelta(days=2)).isoformat()
        self.flight = dict(kind="flight", origin="上海市", destination="北京", start_date=self.day)
        self.hotel = dict(kind="hotel", destination="北京", start_date=self.day, end_date=self.end, adults=2)
        self.dep = self.day + "T17:50"
        self.arr = self.day + "T20:15"
        self.segment = {"from": "PVG", "to": "PKX", "departureTime": self.dep, "arrivalTime": self.arr,
                        "flightNumber": "HO1253", "durationSeconds": 8700, "cabinClass": "Economy"}
        self.out = dict(self.segment, segments=[self.segment], stops=0)
        self.item = dict(outbound=self.out, tripType="oneway", price=600, bookingUrl="https://kiwi.com/u/sample")
        self.kiwi = dict(currency="CNY", passengers={"adults": 1, "children": 0, "infants": 0}, itineraries=[self.item])
        self.mock_call = patch.object(suppliers, "call")
        self.call = self.mock_call.start()
        self.addCleanup(self.mock_call.stop)

    def test_same_seller_verified_on_two_channels_no_auto_tax(self):
        route = dict(origin="PVG", destination="PKX", departure_date=self.day, cabin="economy", stops=0,
                     legs=[{"from": "PVG", "to": "PKX", "departure": self.dep, "arrival": self.arr,
                            "flight_number": "HO 1253", "duration_minutes": 145}],
                     passengers={"adults": 1}, price_scope="party", price={"currency": "CNY", "amount": 612},
                     offer_id="private", booking_url="https://routeanyday.com/go/example")

        def respond(provider, tool, **args):
            if provider == "kiwi":
                return self.kiwi
            if tool == "get_offer_details":
                return dict(vertical="flight", offer_id="private", quotes=[
                    dict(price_scope="party", price=route["price"], seller="Kiwi.com")])
            return dict(currency="CNY", vertical="flight", results=[route, dict(route, stops=1)])

        self.call.side_effect = respond
        r = quick.quick_search(dict(self.flight, transfers={"PVG": {"cash": 10}, "PKX": {"cash": 39}}),
                               sources={"kiwi", "routeanyday"})
        self.assertEqual(r["offers_checked"], 2)
        a, b = r["flight_comparisons"][0]["offers"]
        self.assertEqual(a["quote_id"], b["same_seller_as"])
        self.assertNotEqual(a["display_price"], b["display_price"])
        self.assertEqual(len({x["url"] for x in r["quotes"]}), 2)
        for row in r["quotes"]:
            self.assertIsNone(row["cost"]["total"])
            self.assertEqual(row["cost"]["fee_basis"], "unknown")
        self.assertNotIn("private", str(r))

    def test_fastest_card_needs_no_subtotal_when_only_slower_fare_has_confirmed_fees(self):
        slow = dict(self.segment, arrivalTime=self.day + "T20:30", durationSeconds=9600, flightNumber="HO1255")
        self.kiwi["itineraries"].append(dict(self.item, outbound=dict(slow, segments=[slow], stops=0)))
        self.call.return_value = self.kiwi
        request = dict(self.flight, preference="time", transfers={"PVG": {"cash": 10}},
                       flight_fees={"HO1255": {"included": True}})
        r = quick.quick_search(request, sources={"kiwi", "fuel"})
        rec = r["recommendation"]
        self.assertIn("HO1253", rec["pick"])
        self.assertIn("HO1255", rec["lowest_verified_flight"])
        self.assertEqual(rec["amount_by_mode"]["flight"], 610)
        self.assertIn("费用未齐", rec["message"])
        self.assertNotIn("小计 ¥", rec["message"])

    def test_reject_inconsistent_flight_date_amount_cabin_airport_and_url(self):
        self.kiwi["itineraries"] += [
            dict(self.item, price="3xx"), dict(self.item, price=float("inf")),
            dict(self.item, bookingUrl="https://kiwi.com.evil.invalid/u/abc"),
            dict(self.item, bookingUrl="https://kiwi.com/u/abc?session=private"),
            dict(self.item, outbound=dict(self.out, segments=[self.segment] * 2)),
            dict(self.item, inbound=self.out),
        ]
        for change in [{"to": "CTU"}, {"departureTime": self.end + "T17:50"}, {"cabinClass": "First"}]:
            seg = {**self.segment, **change}
            self.kiwi["itineraries"].append(dict(self.item, outbound=dict(seg, stops=0, segments=[seg])))
        self.call.return_value = self.kiwi
        r = quick.quick_search(self.flight, sources={"kiwi"})
        self.assertEqual(r["offers_checked"], 1)
        self.assertEqual(self.call.call_args.kwargs["flyTo"], "BJS")
        self.kiwi["currency"] = "USD"
        self.assertFalse(quick.quick_search(self.flight, sources={"kiwi"})["quotes"])

    def test_obo_resolves_one_room_preserving_its_own_total_and_dated_hotel_link(self):
        link = f"https://onebookingonline.com/hotel/sample?check_in={self.day}&check_out={self.end}&adults=2&rooms=1&cur=CNY"
        stay = dict(check_in=self.day, check_out=self.end, nights=2, currency="CNY",
                    occupancy=dict(adults=2, children=0, rooms=1))
        listing = dict(hotel_id="1", name="Hotel", city="Beijing", country_code="CN", currency="CNY",
                       cheapest_offer_summary={"on_request": False}, price={"total": {"currency": "CNY", "amount": 220}},
                       total_price=220, booking_url=link)
        search = dict(stay, country="CN", destination="Beijing",
                      results=[listing, dict(listing, booking_url=link + "&%70ick=private"),
                               dict(listing, name="Jinjiang Inn Kunshan", hotel={"address": "Kunshan, Suzhou"})])
        offer = dict(listing, rooms=[dict(room_name="Double", adults=2, children=0)], availability={"status": "available"},
                     on_request=False, cancellation={"kind": "non_refundable"}, meal_plan="room_only",
                     booking_url=link + "&pick=private#rooms", total_price=241, price={"total": {"currency": "CNY", "amount": 241}})
        detail = dict(stay, hotel={"hotel_id": "1"}, offers=[dict(offer, hotel_id="other"), offer])
        self.call.side_effect = [search, detail, search, dict(detail, hotel={"hotel_id": "2"})]
        r = quick.quick_search(self.hotel, sources={"onebooking"})
        self.assertEqual(r["status"], "reference_prices")
        row, = r["market_offers"]["onebooking"]
        self.assertEqual((row["price"], row["room"], row["url"]), (241, "Double", link))
        self.assertNotIn("private", str(r))
        self.assertNotIn("origin", self.call.call_args_list[0].kwargs)
        self.assertFalse(r["quotes"])
        fallback = quick.quick_search(self.hotel, sources={"onebooking"})["market_offers"]["onebooking"][0]
        self.assertEqual(fallback["price"], 220)
        self.assertNotIn("room", fallback)
        offer["price"].update(taxes_included=True, fees_included=True, extra_charges=[])
        self.call.side_effect = [search, detail]
        confirmed = quick.quick_search(self.hotel, sources={"onebooking"})
        self.assertEqual(confirmed["recommendation"]["basis"], "stay_total")
        self.assertEqual(confirmed["quotes"][0]["base_fare"], 241)
        offer["price"]["extra_charges"] = [{"name": "city tax"}]
        self.call.side_effect = [search, detail]
        self.assertFalse(quick.quick_search(self.hotel, sources={"onebooking"})["quotes"])

    def test_obo_limited_inventory_and_independent_property_lookups(self):
        stay = dict(check_in=self.day, check_out=self.end, nights=2, currency="CNY",
                    occupancy=dict(adults=2, children=0, rooms=1))

        def listing(i):
            link = (f"https://onebookingonline.com/hotel/{i}?check_in={self.day}&check_out={self.end}"
                    "&adults=2&rooms=1&cur=CNY")
            return dict(hotel_id=i, name=f"Hotel {i}", city="Beijing", country_code="CN", currency="CNY",
                        cheapest_offer_summary={"on_request": False}, price={"total": {"currency": "CNY", "amount": 99}},
                        total_price=99, booking_url=link)

        def detail(provider, tool, **params):
            if tool == "search_hotels":
                return dict(stay, country="CN", destination="Beijing", results=[listing(i) for i in range(1, 5)])
            i = params["hotel_id"]
            if i == 1:
                raise TimeoutError()

            def room(n, amount, tax=True, status="limited"):
                return dict(listing(i), rooms=[dict(room_name="Twin", adults=2, children=0)],
                            availability={"status": status, "rooms_left": n}, on_request=False,
                            cancellation={"kind": "free"}, meal_plan="room_only", total_price=amount,
                            price={"total": {"currency": "CNY", "amount": amount}, "taxes_included": tax,
                                   "fees_included": tax, "extra_charges": []})

            return dict(stay, hotel={"hotel_id": i}, live_prices="ok", available=True, offers=[
                room(0, 10), room(0, 20, status="available"), room(None, 21), room(True, 25), room(2, 50, None),
                room(1, 230 + i), room(2, 280), room(3, 40, status="sold_out")])

        self.call.side_effect = detail
        result = quick.quick_search(self.hotel, sources={"onebooking"})
        self.assertEqual(self.call.call_count, 4)
        self.assertEqual([q["base_fare"] for q in result["quotes"]], [232, 233])
        self.assertEqual(result["quotes"][0]["hotel"], "Hotel 2")
        self.assertEqual(result["market_offers"]["onebooking"][0]["price"], 50)
        self.assertEqual(result["recommendation"]["basis"], "stay_total")

    def test_hotel_bases_do_not_mix(self):
        code = "gdh_BJS_day_offer"
        route = dict(guests={"adults": 2}, check_in=self.day, check_out=self.end, nights=2, property_type="hotel",
                     price_scope="entire_stay", price={"amount": 400, "currency": "CNY"}, offer_id=code, name="Hotel",
                     booking_url="https://routeanyday.com/go/" + code)
        pilot = dict(city="Beijing", country="cn", name="Hotel", price=190, currency="CNY",
                     url=f"https://pilotplans.com/stays/test?checkInDate={self.day}&checkOutDate={self.end}&rooms=1&currency=CNY")
        path = f"/{self.day}/{self.end}"
        skip = dict(name="Hotel", price={"amount": 180, "currency": "CNY"},
                    deepLink="https://skiplagged.com/hotel/1/test" + path)
        responses = {"routeanyday": dict(vertical="hotel", currency="CNY", results=[route, dict(route, nights=1)]),
                     "pilot": dict(currency="CNY", hotels=[pilot, dict(pilot, city="Shanghai")]),
                     "skiplagged": dict(pricing={"currency": "CNY"}, results=[skip, dict(skip, deepLink=skip["deepLink"]+"1")],
                                        searchUrl="https://skiplagged.com/hotels/1/beijing-china-hotels" + path)}
        self.call.side_effect = lambda provider, tool, **kwargs: responses[provider]
        result = quick.quick_search(self.hotel, sources=set(responses))
        self.assertEqual(result["quotes"], [])
        self.assertEqual({n: [(x["price"], x["basis"]) for x in v] for n, v in result["market_offers"].items()},
                         {"routeanyday": [(400, "stay")], "pilot": [(190, "display")], "skiplagged": [(180, "night")]})

    def test_skip_excludes_hidden_city_and_approximate_fares_from_rank(self):
        url = "https://skiplagged.com/flights/view/start?quantity=1&quantityChild=0&quantityInfantsLap=0&quantityInfantsSeat=0"
        item = dict(airlines="Test", attributes=["standard", "nonstop"], layovers=0, duration="2h 25m",
                    departure={"airport": "PVG", "dateTime": self.dep}, arrival={"airport": "PKX", "dateTime": self.arr},
                    price={"amount": 291, "currency": "CNY"}, deepLink=url)
        self.call.return_value = dict(searchUrl=f"https://skiplagged.com/flights/SHA/BJS/{self.day}",
                                      pricing={"currency": "CNY"}, flights=[item, dict(item, attributes=["hiddenCity"])])
        r = quick.quick_search(self.flight, sources={"skiplagged"})
        self.assertFalse(self.call.call_args.kwargs["includeHiddenCity"])
        row, = r["market_offers"]["skiplagged"]
        self.assertTrue(row["approximate"])
        self.assertNotIn("pick", r["recommendation"])

    @patch("lib.suppliers.time.sleep")
    def test_pricewin_usd_and_poll_isolation(self, sleep):
        header = dict(sessionId="private", origin="SHA", destination="PEK", departureDate=self.day,
                      adults=1, cabin="economy", tripType="one_way")
        seller = dict(agent="Example", price=71.4, pricePerTraveler=71.4, currency="USD",
                      bookingUrl="https://www.price.win/go/abc")
        flight = dict(departure=dict(airport="SHA", date=self.day, time="17:50"),
                      arrival=dict(airport="PEK", date=self.day, time="20:15"), duration=145, stops=0,
                      cabin="economy", flightNumber="1253", airlineCode="HO", offers=[seller, dict(seller, price=1)])
        start = dict(header, status="pending")
        done = dict(header, status="completed", outboundFlights=[flight, dict(flight, stops=1)])
        self.call.side_effect = [start, done, start, dict(done, sessionId="other"), start, start, start, start]
        result = quick.quick_search(self.flight, sources={"pricewin"})
        self.assertNotIn("private", str(result))
        self.assertEqual(result["quotes"], [])
        row, = result["market_offers"]["pricewin"]
        price, = row["offers"]
        self.assertEqual((price["seller"], price["currency"], price["price"]), ("Example", "USD", 71.4))
        self.assertEqual(quick.quick_search(self.flight, sources={"pricewin"})["sources"]["pricewin"], "unavailable")
        self.assertEqual(quick.quick_search(self.flight, sources={"pricewin"})["sources"]["pricewin"], "timeout")
        self.assertEqual(sleep.call_count, 5)

    @patch("lib.suppliers.time.sleep")
    def test_pricewin_hotel_requires_same_occupancy(self, sleep):
        header = dict(city="Beijing", checkIn=self.day, checkOut=self.end, adults=2, rooms=1, status="completed")
        context = dict(priceBasis="whole_stay_all_rooms", adults=2, rooms=1, childAges=[])
        item = dict(name="Hotel", location="Beijing, China",
                    prices={"agoda": {"price": 42, "currency": "USD", "url": "https://www.price.win/go/test"}})
        data = dict(header, comparisonContext=context, nights=2, hotels=[item])
        self.call.side_effect = [data, dict(data, comparisonContext=dict(context, adults=1))]
        r = quick.quick_search(self.hotel, sources={"pricewin"})
        row, = r["market_offers"]["pricewin"]
        self.assertEqual((row["basis"], row["offers"][0]["price"]), ("stay_from", 42))
        self.assertNotIn("market_offers", quick.quick_search(self.hotel, sources={"pricewin"}))
        sleep.assert_not_called()

    def test_scope_and_failures(self):
        with patch.dict(os.environ, {"WAYGO_BRIDGE_PROVIDERS": "kiwi"}):
            self.call.return_value = self.kiwi
            invoke = http_bridge.handle_api_post
            for fields in ({"kind": "train"}, {"depth": "fast"}):
                invoke("/api/quick", dict(self.flight, **fields), search_only=True)
            self.call.assert_not_called()
            r = invoke("/api/quick", self.flight, search_only=True)
            self.assertEqual(r["sources"], {"kiwi": "quoted"})
            self.assertEqual(self.call.call_count, 1)
            self.assertNotIn("api_key", self.call.call_args.kwargs)

        def respond(name, tool, **args):
            if name == "kiwi":
                return self.kiwi
            raise {"routeanyday": TimeoutError, "pricewin": PermissionError, "skiplagged": BlockingIOError}[name]("private")

        self.call.side_effect = respond
        result = quick.quick_search(dict(self.flight, origin_place="私人地址"), sources=set(suppliers.SUPPLIERS))
        self.assertEqual(result["sources"]["kiwi"], "quoted")
        self.assertEqual(result["sources"]["routeanyday"], "timeout")
        self.assertEqual(result["sources"]["pricewin"], "authorization_required")
        self.assertEqual(result["sources"]["skiplagged"], "rate_limited")
        self.assertNotIn("私人地址", str(self.call.call_args_list))
        self.assertNotIn("private", str(result))


class MCPTransportTests(unittest.TestCase):
    def test_allowlist_size_and_tool_error(self):
        with patch("urllib.request.build_opener") as build:
            with self.assertRaises(ValueError):
                supplier_mcp.call("pricewin", "request_booking")
            build.assert_not_called()
            response = build.return_value.open.return_value.__enter__.return_value
            response.headers = Message()
            response.read.return_value = b'{"id":1,"result":{"isError":true,"structuredContent":{"price":10}}}'
            with self.assertRaises(ValueError):
                supplier_mcp.call("kiwi", "search-flight")
            response.read.return_value = b" " * (supplier_mcp._MAX_BYTES + 1)
            with self.assertRaises(ValueError):
                supplier_mcp.call("kiwi", "search-flight")
            request = build.return_value.open.call_args.args[0]
            self.assertEqual(request.full_url, "https://mcp.kiwi.com")
            self.assertEqual(json.loads(request.data)["method"], "tools/call")
            self.assertFalse(request.has_header("Authorization"))

    def test_sse_read_only_uses_matching_id(self):
        stream = io.BytesIO(b'event: message\ndata: {"id":2}\n\ndata: {"id":1,"result":{"structuredContent":{"quotes":[]}}}\n')
        stream.headers = Message()
        stream.headers["Content-Type"] = "text/event-stream"
        self.assertEqual(supplier_mcp._read(stream)["id"], 1)
