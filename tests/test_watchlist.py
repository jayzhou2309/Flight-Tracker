"""Owner-to-company matching used by tools/build_watchlist.py, on small fixtures (no downloads).
Run: python3 -m unittest discover tests
"""
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
sys.path.insert(0, ROOT)
import build_watchlist as B  # noqa: E402
import sec_companies as sec  # noqa: E402
import server  # noqa: E402


def company(cik, name, rank=None, state="TX", street="1 Main St", zipcode="75001"):
    return {"cik": cik, "name": name, "display": sec.display(name), "ticker": "T%d" % cik, "revenue": 1,
            "key": sec.norm(name), "loose": sec.loose(name), "rank": rank,
            "_hq": {"city": "X", "state": state, "lat": 1, "lon": 2, "street": street, "zip": zipcode}}


PUBLIC = [
    company(1, "Leidos Holdings, Inc.", state="VA"),
    company(2, "Kestrel Group Ltd", state="TX"),
    company(3, "ZIMMER BIOMET HOLDINGS, INC.", state="IN"),
    company(4, "NORTHERN TRUST CORP", state="IL"),
    company(5, "Dick's Sporting Goods, Inc.", rank=300, state="PA", street="345 Court Street", zipcode="15108"),
    company(6, "KKR & Co. Inc.", rank=150, state="NY", street="30 Hudson Yards", zipcode="10001"),
    company(7, "QUANTUM CORP /DE/", state="CA"),
]
OWNERS = ["LEIDOS INC", "ZIMMER BIOMET LEASING LLC", "NORTHERN HOLDINGS LLC", "DSG FINANCE LLC",
          "QUANTUM AVIATION LLC"] + ["KESTREL %d LLC" % i for i in range(10)] + ["QUANTUM %d LLC" % i for i in range(5)]


class MatcherTest(unittest.TestCase):
    def setUp(self):
        self.real_sec_owners, B.SEC_OWNERS = B.SEC_OWNERS, {}  # the real table names tickers not in PUBLIC
        self.addCleanup(setattr, B, "SEC_OWNERS", self.real_sec_owners)
        self.m = B.Matcher(PUBLIC, OWNERS, places=None)
        self.m.hq = {c["cik"]: c["_hq"] for c in PUBLIC}  # no SEC requests

    def name(self, *a):
        hit = self.m(*a)
        return hit and hit[0]

    def test_holding_company_matches_operating_company_in_its_home_state(self):
        self.assertEqual(self.name("LEIDOS INC", "VA"), "Leidos")
        self.assertIsNone(self.name("LEIDOS INC", "OH"))

    def test_flight_department_needs_an_aviation_word(self):
        self.assertEqual(self.name("ZIMMER BIOMET LEASING LLC", "IN"), "Zimmer Biomet")
        self.assertIsNone(self.name("ZIMMER BIOMET SERVICES LLC", "IN"))

    def test_identity_words_are_not_stripped(self):
        self.assertIsNone(self.name("NORTHERN HOLDINGS LLC", "IL"))  # not Northern Trust

    def test_common_name_needs_more_than_a_shared_prefix(self):
        self.assertIsNone(self.name("KESTREL INC", "TX"))
        self.assertIsNone(self.name("QUANTUM AVIATION LLC", "CA"))

    def test_hand_checked_owner_pattern(self):
        B.SEC_OWNERS = {"T8": (r"^HP INC$", "checked")}
        m = B.Matcher(PUBLIC + [company(8, "HP INC", state="CA")], OWNERS, places=None)
        self.assertEqual(m("HP INC", "TX")[0], "HP")  # any state: the pattern was checked by hand

    def test_real_owner_table_tickers_are_listed(self):
        tickers = {c["ticker"] for c in sec.load()}
        self.assertEqual(set(self.real_sec_owners) - tickers, set())

    def test_address_match_needs_a_related_owner_name(self):
        self.assertEqual(self.name("DSG FINANCE LLC", "PA", "345 Court St", "15108-1234"), "Dick's Sporting Goods")
        self.assertIsNone(self.name("RELATED 2019 LLC", "NY", "30 Hudson Yards", "10001"))  # tenant, not KKR


class NamesTest(unittest.TestCase):
    def test_display(self):
        for raw, want in [("COSTCO WHOLESALE CORP /NEW", "Costco Wholesale"), ("AMAZON COM INC", "Amazon.com"),
                          ("JPMORGAN CHASE & CO", "Jpmorgan Chase"), ("BANC OF CALIFORNIA, INC.", "Banc of California"),
                          ("AES CORP", "AES"), ("ACUITY INC. (DE)", "Acuity"), ("Meta Platforms, Inc.", "Meta Platforms")]:
            self.assertEqual(sec.display(raw), want, raw)

    def test_norm_matches_registry_spellings(self):
        self.assertEqual(sec.norm("Walmart Inc."), sec.norm("WALMART INC"))
        self.assertEqual(sec.norm("JPMORGAN CHASE & CO"), "JPMORGAN CHASE")
        self.assertEqual(sec.loose("Leidos Holdings, Inc."), "LEIDOS")

    def test_address_key(self):
        self.assertEqual(B.address_key("1 Customer Drive, Suite 4", "72716-0001"), ("1 CUSTOMER DR", "72716"))
        self.assertIsNone(B.address_key("PO Box 9", "72716"))

    def test_airlines_are_skipped_by_owner_not_model(self):
        self.assertTrue(B.FAA_BIZJET.search("BOEING 737-7EL"))  # Las Vegas Sands' corporate 737
        for airline in ("SOUTHWEST AIRLINES CO", "DELTA AIR LINES INC", "AMERICAN AIRLINES INC"):
            self.assertTrue(B.SKIP_OWNER.search(airline), airline)


class TailHexTest(unittest.TestCase):
    def test_registry_hex_first_then_n_number(self):
        watch = [{"company": "A", "tails": ["C-GABC", "N628TS", "G-XYZW"],
                  "fleet": [{"tail": "C-GABC", "hex": "C0FFEE"}]}]
        by_hex, other = server.tail_hexes(watch)
        self.assertEqual(by_hex["c0ffee"][0], "C-GABC")
        self.assertEqual(by_hex["a835af"][0], "N628TS")
        self.assertEqual([t for t, _ in other], ["G-XYZW"])


if __name__ == "__main__":
    unittest.main()
