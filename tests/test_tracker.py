"""Simulated flights through the tracker state machine and signal builder.
Run: python3 -m unittest discover tests
"""
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import server  # noqa: E402

AIRPORTS = [  # small fixture instead of the 12 MB OurAirports file
    {"code": "KAUS", "iata": "AUS", "name": "Austin-Bergstrom", "city": "Austin", "country": "US",
     "type": "large_airport", "lat": 30.1945, "lon": -97.6699},
    {"code": "KSJC", "iata": "SJC", "name": "San Jose Mineta", "city": "San Jose", "country": "US",
     "type": "large_airport", "lat": 37.3626, "lon": -121.9290},
    {"code": "KLAS", "iata": "LAS", "name": "Harry Reid", "city": "Las Vegas", "country": "US",
     "type": "large_airport", "lat": 36.0840, "lon": -115.1537},
]
WATCH = [
    {"company": "Tesla", "person": "Elon Musk", "tails": ["N1"], "keywords": ["Tesla"],
     "sites": [{"name": "Austin", "lat": 30.2218, "lon": -97.6170}]},
    {"company": "Nvidia", "person": "Jensen Huang", "tails": [], "keywords": ["Nvidia"],
     "sites": [{"name": "Santa Clara", "lat": 37.3707, "lon": -121.9638}]},
]


def ac(lat, lon, alt, rate=0, track=270):
    return {"lat": lat, "lon": lon, "alt_baro": alt, "baro_rate": rate, "track": track, "gs": 400, "t": "GLF6"}


class TrackerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        server.DATA = self.tmp
        server.WATCHLIST = os.path.join(self.tmp, "watchlist.json")
        with open(server.WATCHLIST, "w") as f:
            json.dump(WATCH, f)
        apts = server.Airports()
        apts.rows = AIRPORTS
        self.t = server.Tracker(apts)
        self.entry = WATCH[0]

    def feed(self, ac_or_none, ts):
        self.t.update("N1", self.entry, ac_or_none, ts)
        return self.t.planes["N1"]

    def test_takeoff_landing_and_signal(self):
        st = self.feed(ac(30.195, -97.67, "ground"), 0)
        self.assertEqual(st["status"], "ground")
        self.assertEqual(st["at_airport"]["code"], "KAUS")

        st = self.feed(ac(30.2, -97.7, 2000, rate=2000), 60)
        self.assertEqual(st["status"], "airborne")
        self.assertEqual(st["origin"]["code"], "KAUS")

        # descending west of SJC, heading east-ish toward it -> destination guess
        st = self.feed(ac(37.3, -122.6, 9000, rate=-1500, track=85), 3600)
        self.assertEqual(st["dest_guess"]["code"], "KSJC")

        st = self.feed(ac(37.363, -121.93, "ground"), 4000)
        self.assertEqual(st["status"], "ground")
        self.assertEqual([e["type"] for e in self.t.events], ["takeoff", "landing"])

        sigs = server.build_signals(self.t, {"markets": [
            {"source": "Polymarket", "question": "Tesla buys Nvidia stake?", "event": "", "companies": ["Tesla", "Nvidia"]},
            {"source": "Kalshi", "question": "Nvidia above $5T?", "event": "", "companies": ["Nvidia"]},
        ]})
        self.assertEqual(sigs[0]["nearby"][0]["company"], "Nvidia")
        self.assertEqual(len(sigs[0]["joint_markets"]), 1)
        self.assertEqual(len(sigs[0]["related_markets"]), 1)

    def test_silent_at_low_altitude_is_probable_landing(self):
        self.feed(ac(36.2, -115.3, 3000, rate=-800, track=100), 0)
        st = self.feed(None, 100)
        self.assertEqual(st["status"], "airborne")  # not long enough yet
        st = self.feed(None, 100 + server.LOST_AFTER_SECS)
        self.assertEqual(st["status"], "ground")
        self.assertTrue(self.t.events[-1]["probable"])
        self.assertEqual(self.t.events[-1]["airport"]["code"], "KLAS")

    def test_silent_at_cruise_is_lost_then_lands(self):
        self.feed(ac(35, -110, 41000), 0)
        st = self.feed(None, server.LOST_AFTER_SECS + 1)
        self.assertEqual(st["status"], "lost")
        st = self.feed(ac(36.085, -115.15, "ground"), 5000)
        self.assertEqual(st["status"], "ground")
        self.assertEqual(self.t.events[-1]["type"], "landing")

    def test_picked_up_mid_flight_is_not_a_takeoff(self):
        self.feed(ac(35, -110, 41000), 0)
        self.assertEqual(self.t.events, [])

    def test_events_are_timestamped_when_observed(self):
        self.feed(ac(30.195, -97.67, "ground"), 0)
        self.feed(ac(30.2, -97.7, 2000, rate=2000), 60)
        self.assertEqual(self.t.events[-1]["ts"], 60)
        # a probable landing happened around the last fix, not when we gave up waiting
        self.feed(ac(36.2, -115.3, 3000, rate=-800, track=100), 3000)
        self.feed(None, 3000 + server.LOST_AFTER_SECS + 1)
        self.assertEqual(self.t.events[-1]["ts"], 3000)

    def test_parked_then_seen_at_cruise_days_later_logs_no_takeoff(self):
        self.feed(ac(30.195, -97.67, "ground"), 0)  # parked at Austin
        st = self.feed(ac(36.5, -114, 41000), 2 * 86400)  # it flew unseen in between
        self.assertEqual(st["status"], "airborne")
        self.assertIsNone(st["origin"])
        self.assertEqual(self.t.events, [])

    def test_parked_overnight_then_climbing_out_is_a_takeoff(self):
        self.feed(ac(30.195, -97.67, "ground"), 0)  # transponder off overnight
        st = self.feed(ac(30.2, -97.7, 2000, rate=2000), 12 * 3600)
        self.assertEqual(st["origin"]["code"], "KAUS")
        self.assertEqual([(e["type"], e["ts"]) for e in self.t.events], [("takeoff", 12 * 3600)])

    def test_reappearing_airborne_days_later_starts_a_new_flight(self):
        self.feed(ac(35, -110, 41000), 0)
        self.feed(None, server.LOST_AFTER_SECS + 1)  # lost at cruise
        st = self.feed(ac(37.3, -122.6, 30000), 2 * 86400)
        self.assertEqual(st["status"], "airborne")
        self.assertEqual(len(st["trail"]), 1)  # not stitched onto the old flight
        self.assertEqual(st["last_trail"][0][:2], [35, -110])
        self.assertIsNone(st["origin"])
        self.assertEqual(self.t.events, [])

    def test_lost_then_on_ground_days_later_logs_no_landing(self):
        self.feed(ac(35, -110, 41000), 0)
        self.feed(None, server.LOST_AFTER_SECS + 1)
        st = self.feed(ac(36.085, -115.15, "ground"), 2 * 86400)  # landed some time we didn't see
        self.assertEqual(st["status"], "ground")
        self.assertEqual(st["at_airport"]["code"], "KLAS")
        self.assertEqual(self.t.events, [])

    def test_enrich_marks_away_from_home_and_broadcasting(self):
        self.feed(ac(36.085, -115.15, "ground"), 1000)  # Las Vegas, ~1,750 km from the Austin site
        planes = {p["tail"]: p for p in server.enrich_planes(self.t, WATCH, 1100)}
        self.assertTrue(planes["N1"]["broadcasting"])
        self.assertGreater(planes["N1"]["away_km"], 1000)
        planes = {p["tail"]: p for p in server.enrich_planes(self.t, WATCH, 1000 + server.BROADCAST_SECS + 1)}
        self.assertFalse(planes["N1"]["broadcasting"])

    def test_enrich_home_area_is_not_away(self):
        self.feed(ac(30.195, -97.67, "ground"), 0)  # Austin, next to the company site
        self.assertIsNone(server.enrich_planes(self.t, WATCH, 10)[0]["away_km"])

    def signal_companies(self, lat, lon, company="Tesla"):
        apt = {"code": "XXXX", "name": "", "lat": lat, "lon": lon}
        self.t.events = [{"ts": 0, "type": "landing", "tail": "N1", "company": company, "airport": apt}]
        return [[n["company"] for n in s["nearby"]] for s in server.build_signals(self.t, {"markets": []})]

    def test_landing_in_own_home_area_is_not_a_signal(self):
        oracle = {"company": "Oracle", "tails": [], "sites": [{"name": "Austin", "lat": 30.2423, "lon": -97.7206}]}
        with open(server.WATCHLIST, "w") as f:
            json.dump(WATCH + [oracle], f)
        # Nvidia's jet lands at Austin: a signal for Tesla and Oracle. Tesla's own jet landing there is not.
        self.assertEqual(self.signal_companies(30.195, -97.67, company="Nvidia"), [["Tesla", "Oracle"]])
        self.assertEqual(self.signal_companies(30.195, -97.67), [])

    def test_landing_in_the_wider_metro_is_not_a_signal(self):
        self.assertEqual(self.signal_companies(37.3707, -121.70), [["Nvidia"]])  # ~23 km east of Nvidia's HQ
        self.assertEqual(self.signal_companies(37.3707, -121.40), [])  # ~50 km east: same metro, not a signal


class AirportsTest(unittest.TestCase):
    def test_private_strips_are_not_candidates(self):
        tmp = tempfile.mkdtemp()
        server.DATA = tmp
        rows = [("KTEB", "medium_airport", 40.850, -74.061), ("JY43", "small_airport", 41.083, -74.339),
                ("KMMU", "small_airport", 40.799, -74.415)]
        with open(os.path.join(tmp, "airports.csv"), "w") as f:
            f.write("ident,type,name,latitude_deg,longitude_deg,gps_code,municipality,iso_country\n")
            for code, kind, lat, lon in rows:
                f.write("%s,%s,%s field,%s,%s,%s,,US\n" % (code, kind, code, lat, lon, code))
        a = server.Airports()
        a.load()
        self.assertEqual(sorted(r["code"] for r in a.rows), ["KMMU", "KTEB"])
        self.assertEqual(a.nearest(41.08, -74.33, 40)["code"], "KTEB")  # a jet field, not the strip underneath


class MarketFetchTest(unittest.TestCase):
    def test_cached_then_last_good_result_on_error(self):
        m, calls = server.Markets(), []
        event = {"title": "Tesla", "slug": "t", "markets": [
            {"question": "Tesla above $500?", "outcomes": '["Yes", "No"]', "outcomePrices": '["0.4", "0.6"]'}]}

        def fake(url, timeout=25):
            calls.append(url)
            if len(calls) > 1:
                raise OSError("HTTP Error 429")
            return {"events": [event]}
        orig, server.http_json = server.http_json, fake
        m.pace["polymarket"] = server.Pacer(0)
        rx = server.kw_regex(["Tesla"])
        try:
            self.assertEqual(m.polymarket_markets("Tesla", rx)[0]["yes"], 0.4)
            m.polymarket_markets("Tesla", rx)
            self.assertEqual(len(calls), 1)  # second call served from cache
            m.cache[("polymarket", "Tesla")] = (0, m.cache[("polymarket", "Tesla")][1])  # expire it
            self.assertEqual(m.polymarket_markets("Tesla", rx)[0]["yes"], 0.4)  # 429 -> last good result
            self.assertEqual(m.failures, {"polymarket": "HTTP Error 429"})
            self.assertEqual(m.polymarket_markets("Nvidia", server.kw_regex(["Nvidia"])), [])  # no cache: empty
        finally:
            server.http_json = orig


class NNumberTest(unittest.TestCase):
    def test_known_registrations(self):
        # values from the FAA registry's MODE S CODE HEX column
        for tail, hexcode in [("N628TS", "a835af"), ("N8628", "abd9b5"), ("N68885", "a9247d"),
                              ("N11AF", "a029e0"), ("N2N", "a18e7d"), ("N1", "a00001")]:
            self.assertEqual(server.n_to_icao(tail), hexcode, tail)

    def test_non_us_and_malformed(self):
        for tail in ["C-GABC", "G-LCYA", "N0ABC", "N12AB3", "NIO", ""]:
            self.assertIsNone(server.n_to_icao(tail), tail)


if __name__ == "__main__":
    unittest.main()
