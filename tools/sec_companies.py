"""Every US-listed company from SEC EDGAR, ranked by reported revenue, with its HQ location.

Used by build_watchlist.py to match public companies against aircraft registries. The top 500
by revenue stand in for the Fortune 500 (the official list isn't freely downloadable).

Sources, cached in data/ (no API keys; SEC asks for a User-Agent naming the caller, set
SEC_USER_AGENT to override the default):
  - company_tickers_exchange.json: CIK, name, ticker, exchange
  - XBRL frames for calendar-year revenue
  - per-company submissions JSON: business address (only for companies that own jets)
  - GeoNames cities1000: city coordinates for the business address
"""
import csv
import io
import json
import os
import re
import time
import urllib.request
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data")
SEC_UA = os.environ.get("SEC_USER_AGENT", "jet-flow-dashboard research tool admin@example.com")
REVENUE_TAGS = ("Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax", "SalesRevenueNet")
REVENUE_YEAR = time.gmtime().tm_year - 1
TOP_N = 500

_LEGAL = r"\b(INCORPORATED|INC|CORPORATION|CORP|COMPANY|CO|LLC|L L C|LTD|LIMITED|PLC|LP|L P|THE|NV|N V|SA|S A|AG|SE|DE|DEL|NEW)\b"
_HOLDING = r"\b(HOLDINGS?|GROUP)\b"


def norm(name):
    """Legal-name key shared by SEC and registry names: 'Walmart Inc.' == 'WALMART INC' -> 'WALMART'."""
    s = name.upper().replace("'", "").replace("&", " AND ").replace(".COM", " COM")
    s = re.sub(r"/[A-Z]{2,3}/?$", " ", s)  # EDGAR state tags such as /DE/
    s = re.sub(r"[^A-Z0-9 ]", " ", s)
    return re.sub(r"( AND)+$", "", " ".join(re.sub(_LEGAL, " ", s).split()))


def loose(name):
    """norm() without holding-company words: 'Leidos Holdings, Inc.' -> 'LEIDOS'."""
    return " ".join(re.sub(_HOLDING, " ", norm(name)).split())


def display(name):
    """'COSTCO WHOLESALE CORP /NEW' -> 'Costco Wholesale'; keeps mixed-case names as written."""
    s = re.sub(r"\s*\([^)]*\)|\s*/[A-Za-z]{2,3}/?\s*$", "", name).strip()
    s = re.sub(r"([,.]?\s+(Inc|Corp|Corporation|Co|Company|Ltd|LLC|plc|N\.?V|S\.?A|Holdings?|Group)\.?)+$", "", s, flags=re.I)
    s = re.sub(r"^The\s+", "", s, flags=re.I).strip(" ,&")
    if s.upper() == s:
        s = " ".join(w.lower() if w in ("OF", "AND", "THE", "FOR") else w if len(w) <= 3 or not re.search(r"[AEIOUY]", w)
                     else w.capitalize() for w in s.split())
    return re.sub(r"(\s+|\.)COM$", ".com", s, flags=re.I)


def _get(url, path, keep=None, timeout=120):
    """GET JSON once and cache it; keep() trims what's cached."""
    if not os.path.exists(path):
        req = urllib.request.Request(url, headers={"User-Agent": SEC_UA})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            d = json.load(r)
        with open(path + ".tmp", "w", encoding="utf-8") as f:
            json.dump(keep(d) if keep else d, f)
        os.replace(path + ".tmp", path)
        time.sleep(0.15)  # SEC fair-access limit is 10 requests/s
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def load():
    """All listed companies, largest revenue first: dicts with cik, name, display, ticker, rank, key."""
    os.makedirs(DATA, exist_ok=True)
    tickers = _get("https://www.sec.gov/files/company_tickers_exchange.json",
                   os.path.join(DATA, "sec_tickers.json"))["data"]
    revenue = {}
    for tag in REVENUE_TAGS:
        try:
            frame = _get("https://data.sec.gov/api/xbrl/frames/us-gaap/%s/USD/CY%d.json" % (tag, REVENUE_YEAR),
                         os.path.join(DATA, "sec_revenue_%s_%d.json" % (tag, REVENUE_YEAR)))
        except OSError:
            continue  # a tag nobody reported this year
        for row in frame["data"]:
            revenue[row["cik"]] = max(revenue.get(row["cik"], 0), row["val"])
    seen, out = set(), []
    for cik, name, ticker, _exchange in tickers:
        if cik in seen:  # one row per share class; the first is the primary ticker
            continue
        seen.add(cik)
        out.append({"cik": cik, "name": name, "display": display(name), "ticker": ticker,
                    "revenue": revenue.get(cik, 0), "key": norm(name), "loose": loose(name)})
    out.sort(key=lambda c: -c["revenue"])
    for i, c in enumerate(out):
        c["rank"] = i + 1 if i < TOP_N and c["revenue"] else None
    return out


class Places:
    """City name + US state (or ISO country) -> (lat, lon), from GeoNames cities1000."""

    def __init__(self):
        path = os.path.join(DATA, "geonames_cities1000.zip")
        if not os.path.exists(path):
            req = urllib.request.Request("https://download.geonames.org/export/dump/cities1000.zip",
                                         headers={"User-Agent": SEC_UA})
            with urllib.request.urlopen(req, timeout=600) as r, open(path + ".tmp", "wb") as f:
                f.write(r.read())
            os.replace(path + ".tmp", path)
        self.best = {}
        with zipfile.ZipFile(path) as z, z.open("cities1000.txt") as f:
            for row in csv.reader(io.TextIOWrapper(f, encoding="utf-8"), delimiter="\t", quoting=csv.QUOTE_NONE):
                region = row[10] if row[8] == "US" else row[8]
                pop = int(row[14] or 0)
                for name in {row[1], row[2]}:
                    key = (_city(name), region)
                    if key not in self.best or pop > self.best[key][2]:
                        self.best[key] = (float(row[4]), float(row[5]), pop)

    def find(self, city, region):
        hit = self.best.get((_city(city), region))
        return hit[:2] if hit else None


def _city(name):
    s = re.sub(r"[^A-Z ]", " ", name.upper().replace("SAINT ", "ST ").replace("ST. ", "ST "))
    return " ".join(s.split())


def headquarters(cik, places):
    """{'city': 'Bentonville', 'state': 'AR', 'lat': .., 'lon': ..} from the SEC business address.
    None for a foreign or missing address; lat/lon are None when the city isn't in GeoNames."""
    path = os.path.join(DATA, "sec_submissions", "%010d.json" % cik)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    d = _get("https://data.sec.gov/submissions/CIK%010d.json" % cik, path,
             keep=lambda d: {"name": d.get("name"), "addresses": d.get("addresses")})
    a = (d.get("addresses") or {}).get("business") or {}
    city, state = (a.get("city") or "").strip(), (a.get("stateOrCountry") or "").strip()
    if not city or a.get("isForeignLocation"):
        return None
    lat, lon = places.find(city, state) or (None, None)
    return {"city": city.title(), "state": state, "lat": lat, "lon": lon,
            "street": a.get("street1") or "", "zip": (a.get("zipCode") or "")[:5]}
