#!/usr/bin/env python3
"""Rebuild watchlist.json from public aircraft registries.

Sources (downloaded into data/ on first run):
  - FAA Releasable Aircraft database (US N-registered aircraft, owner names)
  - ADS-B Exchange basic aircraft database (global; owner/operator mainly for CA, AU)
  - SEC EDGAR (every US-listed company, its revenue rank and HQ address; see sec_companies.py)

Owners are matched in two passes:
  1. the curated table in tools/companies.py (hand-written owner patterns, keywords, HQ city);
  2. every SEC-listed company, by exact legal name ("WALMART INC" == "Walmart Inc."), or by a
     flight-department name ("JOHNSON & JOHNSON AVIATION LLC") when the company name is
     distinctive enough that unrelated owners don't share it.
Entries in watchlist.json without "source": "registry" are hand-curated (e.g. billionaires' jets
held through LLCs) and are kept; registry finds for the same company are merged into them.

Writes data/coverage.txt: which of the top 500 US companies by revenue (a Fortune 500 stand-in)
have jets found, and which don't.

Run: python3 tools/build_watchlist.py
"""
import collections
import csv
import gzip
import io
import json
import os
import re
import sys
import time
import urllib.request
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sec_companies as sec  # noqa: E402
from companies import CITIES, COMPANIES, SEC_OWNERS  # noqa: E402

DATA = os.path.join(ROOT, "data")
WATCHLIST = os.path.join(ROOT, "watchlist.json")
FAA_URL = "https://registry.faa.gov/database/ReleasableAircraft.zip"
ADSBX_URL = "http://downloads.adsbexchange.com/downloads/basic-ac-db.json.gz"
UA = "Mozilla/5.0 (flight-tracker-dashboard)"

# Business-jet models only: drops freighters, airliners, trainers, warbirds, drones.
# 737s count (corporate 737s carry ordinary customer codes); airlines are dropped by owner instead.
FAA_BIZJET = re.compile(
    r"GULFSTREAM|G280|BD-700|BD-100|CL-600-2B16|CL-600-2B19|CL-600-2D24|FALCON|MYSTERE|EMB-550|EMB-545|"
    r"EMB-505|EMBRAER EXECUTIVE|LEARJET|HA-420|HAWKER|PC-24|CESSNA (525|560XL|650|680|700|750)|"
    r"TEXTRON AVIATION INC (525|560XL|680|700)|RAYTHEON AIRCRAFT COMPANY 390|BOEING 737-7|BBJ")
ICAO_BIZJET = re.compile(
    r"^(GLF[4-6]|GA[5-8]C|GL5T|GL7T|GL8T|GLEX|G280|CL30|CL35|CL60|F900|FA[5-8]X|F2TH|FA10|E55P|E545|E550|"
    r"E50P|E35L|LJ[3-7]\d|C25[ABC]|C56X|C650|C680|C68A|C700|C750|HDJT|H25B|PC24|BBJ\d?)$")
# Manufacturers' demo/test fleets, airlines, and trustee registrations (owner hidden) aren't executives.
SKIP_OWNER = re.compile(r"TRUSTEE|\bTRUST CO\b|TEXTRON AVIATION|GULFSTREAM AEROSPACE|BOMBARDIER|DASSAULT|"
                        r"EMBRAER|HONDA AIRCRAFT|BOEING|LEARJET|PILATUS|AIR ?LINES\b")
# What's left of an owner name after the company name when it's the company's flight department:
# at least one aviation word, plus optional filler.
AVIATION_WORDS = {"AVIATION", "AIR", "AIRCRAFT", "FLIGHT", "FLIGHTS", "JET", "JETS", "AIRWAYS", "LEASING"}
DEPT_FILLER = {"OPERATIONS", "OPS", "TRANSPORT", "TRANSPORTATION", "SERVICES", "I", "II", "III", "IV", "V",
               "1", "2", "3", "4", "5"}
DISTINCT_MAX = 3  # a name more than this many registrants start with is too generic to match on alone
# Words too common in company and owner names to show two names are related.
GENERIC = AVIATION_WORDS | DEPT_FILLER | {
    "AMERICA", "AMERICAN", "INTERNATIONAL", "NATIONAL", "GLOBAL", "UNITED", "GENERAL", "FIRST", "ENERGY",
    "FINANCIAL", "FINANCE", "CAPITAL", "HEALTH", "HEALTHCARE", "SYSTEMS", "TECHNOLOGIES", "TECHNOLOGY",
    "INDUSTRIES", "ENTERPRISES", "PARTNERS", "MANAGEMENT", "RESOURCES", "PRODUCTS", "BRANDS", "COMPANIES",
    "CORPORATE", "ASSETS", "PROPERTIES", "INVESTMENTS", "EQUIPMENT", "SOLUTIONS", "WORLDWIDE", "AND", "OF",
    "THE", "USA", "US", "NORTH", "SOUTH", "EAST", "WEST", "NEW"}
STREET_ABBR = {"STREET": "ST", "AVENUE": "AVE", "DRIVE": "DR", "ROAD": "RD", "BOULEVARD": "BLVD",
               "PARKWAY": "PKWY", "PLACE": "PL", "COURT": "CT", "LANE": "LN", "HIGHWAY": "HWY", "CIRCLE": "CIR",
               "PLAZA": "PLZ", "SQUARE": "SQ", "CENTER": "CTR", "NORTH": "N", "SOUTH": "S", "EAST": "E",
               "WEST": "W", "ONE": "1", "TWO": "2", "THREE": "3"}


def address_key(street, zipcode):
    """('1 CUSTOMER DR', '72716') from '1 Customer Drive, Suite 4' + '72716-0001'; None without a street number."""
    s = re.sub(r"[^A-Z0-9 ]", " ", (street or "").upper())
    s = re.split(r"\b(SUITE|STE|FL|FLOOR|UNIT|BLDG|ROOM)\b", s)[0]
    words = [STREET_ABBR.get(w, w) for w in s.split()]
    zip5 = (zipcode or "")[:5]
    return (" ".join(words), zip5) if words and words[0][0].isdigit() and len(zip5) == 5 else None


def related(owner, company):
    """Owner name shares a distinctive word with the company ('HCA SQUARED' / 'HCA Healthcare') or
    starts with its initials ('DSG FINANCE' / "Dick's Sporting Goods")."""
    o, c = sec.loose(owner).split(), [w for w in sec.loose(company).split() if w not in ("AND", "OF", "THE")]
    if {w for w in o if len(w) >= 3} & {w for w in c if len(w) >= 3} - GENERIC:
        return True
    initials = "".join(w[0] for w in c)
    return bool(o) and len(initials) >= 2 and o[0].startswith(initials)


def fetch(url, path):
    if os.path.exists(path):
        return
    print("downloading", url)
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=600) as r, open(path + ".tmp", "wb") as f:
        while True:
            chunk = r.read(1 << 20)
            if not chunk:
                break
            f.write(chunk)
    os.replace(path + ".tmp", path)


class Matcher:
    """Registered owner name (+ state) -> company, curated table first, then SEC-listed companies.

    SEC matches, from strongest to weakest:
      exact    'WALMART INC' == 'Walmart Inc.'               rare name, or owner state == HQ state
      loose    'LEIDOS INC' ~ 'Leidos Holdings, Inc.'        rare name and owner state == HQ state
      dept     'ZIMMER BIOMET LEASING LLC' ~ 'Zimmer Biomet'  rare name and owner state == HQ state
      address  'DSG FINANCE LLC' at Dick's HQ address       top-500 company alone at that address,
                                                             owner name related() to it
    """

    def __init__(self, public, owner_names, places):
        self.places, self.hq = places, {}
        self.top = [c for c in public if c["rank"]]
        self.at_address = None  # built on first use: address_key -> top-500 companies there
        self.curated = []
        for name, city, owner_rx, keywords, exclude in COMPANIES:
            if city not in CITIES:
                raise SystemExit("unknown city %r for %s: add it to CITIES" % (city, name))
            rx = owner_rx or r"\b%s\b" % re.escape(name.upper())
            self.curated.append((re.compile(rx), name))
        # SEC companies the curated table already covers are folded into the curated name
        curated_keys = {sec.norm(name): name for _, name in self.curated}
        self.exact, self.loose, self.alias = {}, {}, {}
        by_ticker = {c["ticker"]: c for c in public}
        missing = sorted(set(SEC_OWNERS) - set(by_ticker))
        if missing:
            raise SystemExit("SEC_OWNERS tickers not listed by the SEC: %s" % ", ".join(missing))
        self.hand = [(re.compile(rx), by_ticker[tk]) for tk, (rx, _note) in SEC_OWNERS.items()]
        for c in public:  # largest revenue first, so it wins a shared key
            if len(c["loose"]) < 3:
                continue
            self.exact.setdefault(c["key"], c)
            self.loose.setdefault(c["loose"], c)
            hit = curated_keys.get(c["key"]) or next((n for rx, n in self.curated if rx.search(c["name"].upper())), None)
            self.alias[c["cik"]] = hit or c["display"]
        self.prefixes = collections.Counter()  # registrants whose name starts with each word prefix
        for owner in owner_names:
            words = sec.loose(owner).split()
            for i in range(1, len(words) + 1):
                self.prefixes[" ".join(words[:i])] += 1

    def headquarters(self, c):
        if c["cik"] not in self.hq:
            self.hq[c["cik"]] = sec.headquarters(c["cik"], self.places)
        return self.hq[c["cik"]]

    def by_address(self, owner, street, zipcode):
        if self.at_address is None:
            self.at_address = collections.defaultdict(list)
            for c in self.top:
                hq = self.headquarters(c)
                k = hq and address_key(hq["street"], hq["zip"])
                if k:
                    self.at_address[k].append(c)
        here = self.at_address.get(address_key(street, zipcode)) or []
        if len(here) != 1 or sec.norm(owner) in self.exact:  # shared tower, or the owner is another listed company
            return None
        return here[0] if related(owner, here[0]["name"]) else None

    def __call__(self, owner, state=None, street=None, zipcode=None):
        """(company name, SEC company or None) for an owner name, or None."""
        up = owner.upper()
        if not up or SKIP_OWNER.search(up):
            return None
        for rx, name in self.curated:
            if rx.search(up):
                return name, None
        for rx, c in self.hand:
            if rx.search(up):
                return self.alias.get(c["cik"], c["display"]), c

        def home_state(c):
            hq = self.headquarters(c)
            return bool(state and hq and hq["state"] == state)

        key, lkey = sec.norm(up), sec.loose(up)
        c = self.exact.get(key)
        if c and (self.prefixes[c["loose"]] <= DISTINCT_MAX or home_state(c)):
            return self.alias[c["cik"]], c
        candidates = [lkey]
        words = lkey.split()
        for i in range(len(words) - 1, 0, -1):
            rest = words[i:]
            if any(w in AVIATION_WORDS for w in rest) and all(w in AVIATION_WORDS | DEPT_FILLER for w in rest):
                candidates.append(" ".join(words[:i]))
        for k in candidates:
            c = self.loose.get(k)
            if c and self.prefixes[k] <= DISTINCT_MAX and home_state(c):
                return self.alias[c["cik"]], c
        c = street and self.by_address(up, street, zipcode)
        return (self.alias[c["cik"]], c) if c else None


def read_faa():
    """(bizjet rows, every registrant name) from the FAA registry."""
    zpath = os.path.join(DATA, "faa_registry.zip")
    fetch(FAA_URL, zpath)
    rows, names = [], set()
    with zipfile.ZipFile(zpath) as z:
        ref = {}
        with z.open("ACFTREF.txt") as f:
            for r in csv.reader(io.TextIOWrapper(f, encoding="utf-8-sig")):
                ref[r[0].strip()] = ("%s %s" % (r[1].strip(), r[2].strip())).strip()
        with z.open("MASTER.txt") as f:
            rd = csv.reader(io.TextIOWrapper(f, encoding="utf-8-sig"))
            hdr = [h.strip() for h in next(rd)]
            for row in rd:
                r = dict(zip(hdr, (x.strip() for x in row)))
                names.add(r["NAME"])
                if r.get("TYPE ENGINE") in ("4", "5"):  # turbojet / turbofan
                    r["MODEL"] = ref.get(r["MFR MDL CODE"], "")
                    rows.append(r)
    return rows, names


def scan_faa(rows, match, hits, wanted):
    for r in rows:
        tail = "N" + r["N-NUMBER"]
        info = {"type": r["MODEL"].title(), "owner": r["NAME"].title() or "(withheld)", "registry": "FAA (US)",
                "base": ("%s %s" % (r["CITY"].title(), r["STATE"])).strip(), "hex": r["MODE S CODE HEX"].lower()}
        if tail in wanted:  # hand-curated tail: record its details whoever the owner is
            wanted[tail] = info
        if not FAA_BIZJET.search(r["MODEL"]):
            continue
        m = match(r["NAME"], r["STATE"], r["STREET"], r["ZIP CODE"])
        if m:
            hits.setdefault(m[0], {"sec": m[1], "fleet": {}})["fleet"][tail] = info


def scan_adsbx(match, hits, wanted):
    path = os.path.join(DATA, "adsbx-basic-ac-db.json.gz")
    fetch(ADSBX_URL, path)
    with gzip.open(path, "rt", encoding="utf-8") as f:
        for line in f:
            a = json.loads(line)
            reg = (a.get("reg") or "").upper()
            if reg in wanted and wanted[reg] is None:  # non-US hand-curated tail: at least its hex
                wanted[reg] = {"type": " ".join(x for x in (a.get("manufacturer"), a.get("model")) if x),
                               "owner": a.get("ownop") or "", "registry": "ADS-B Exchange db", "base": "",
                               "hex": (a.get("icao") or "").lower()}
            own = a.get("ownop") or ""
            if not reg or reg.startswith("N") or not own or not ICAO_BIZJET.match(a.get("icaotype") or ""):
                continue
            m = match(own)
            if m:
                hits.setdefault(m[0], {"sec": m[1], "fleet": {}})["fleet"][reg] = {
                    "type": " ".join(x for x in (a.get("manufacturer"), a.get("model")) if x) or a["icaotype"],
                    "owner": own, "registry": "ADS-B Exchange db", "base": "", "hex": (a.get("icao") or "").lower()}


def common_words():
    try:
        with open("/usr/share/dict/words") as f:
            return {w.strip() for w in f if w.strip().islower()}
    except OSError:
        return set()


def market_keywords(display, words):
    """Whole-word market search terms for an SEC company; none for a plain English word ('Target')."""
    if display.lower() in words or len(display) < 3:
        return []
    out = [display]
    short = re.sub(r"\s+(Wholesale|Financial|Services|Industries|International|Brands|Technologies|Systems|"
                   r"Enterprises|Health|Healthcare|Energy|Resources|Partners|Communications|Entertainment|"
                   r"Pharmaceuticals|Therapeutics|Bancorporation|Bankshares|Worldwide|Global)\b.*$", "", display)
    if short != display and len(short) >= 4 and short.lower() not in words:
        out.append(short)
    return out


def main():
    os.makedirs(DATA, exist_ok=True)
    public = sec.load()
    faa_rows, faa_names = read_faa()
    places = sec.Places()
    match = Matcher(public, faa_names, places)
    old = json.load(open(WATCHLIST)) if os.path.exists(WATCHLIST) else []
    manual = [w for w in old if w.get("source") != "registry"]
    wanted = {t.upper(): None for w in manual for t in w.get("tails", [])}
    hits = {}
    scan_faa(faa_rows, match, hits, wanted)
    scan_adsbx(match, hits, wanted)
    listed = {}  # company name -> its largest SEC listing (curated names included)
    for c in public:
        listed.setdefault(match.alias.get(c["cik"], c["display"]), c)

    def listing(name, found):
        c = found or listed.get(name)
        return {"ticker": c["ticker"], "rank": c["rank"]} if c else {}

    out = []
    for w in manual:
        h = hits.pop(w["company"], {"sec": None, "fleet": {}})
        fleet = {t: dict(wanted[t.upper()], tail=t) for t in w["tails"] if wanted.get(t.upper())}
        for tail, info in h["fleet"].items():
            if tail not in w["tails"]:
                w["tails"].append(tail)
            fleet[tail] = dict(info, tail=tail)
        if fleet:
            w["fleet"] = list(fleet.values())
        w.update(listing(w["company"], h["sec"]))
        out.append(w)

    today = time.strftime("%Y-%m-%d")
    curated = {name: (city, keywords, exclude) for name, city, _, keywords, exclude in COMPANIES}
    words = common_words()
    for name in sorted(hits):
        h = hits[name]
        tails = sorted(h["fleet"])
        if name in curated:
            city, keywords, exclude = curated[name]
            sites = [{"name": "%s HQ, %s" % (name, city), "lat": CITIES[city][0], "lon": CITIES[city][1]}]
            keywords = keywords or [name]
        else:
            hq = match.headquarters(h["sec"])
            sites = ([{"name": "%s HQ, %s %s" % (name, hq["city"], hq["state"]), "lat": hq["lat"], "lon": hq["lon"]}]
                     if hq and hq["lat"] is not None else [])
            keywords, exclude = market_keywords(name, words), None
        hand = SEC_OWNERS.get((h["sec"] or {}).get("ticker"))
        notes = ("%s (checked %s)" % (hand[1], today) if hand else
                 "Registered to the company in public registries (checked %s). Company-owned, so any "
                 "executive may be aboard." % today)
        entry = {"company": name, "person": "Corporate fleet", "tails": tails, "keywords": keywords,
                 "sites": sites, "fleet": [dict(h["fleet"][t], tail=t) for t in tails], "source": "registry",
                 "notes": notes}
        entry.update(listing(name, h["sec"]))
        if exclude:
            entry["exclude"] = exclude
        out.append(entry)

    with open(WATCHLIST, "w", encoding="utf-8") as f:
        f.write("[\n" + ",\n".join("  " + json.dumps(w, ensure_ascii=False) for w in out) + "\n]\n")
    write_coverage(public, out)
    n_tails = sum(len(w["tails"]) for w in out)
    print("watchlist: %d companies, %d aircraft (%d hand-curated entries kept)" % (len(out), n_tails, len(manual)))


def write_coverage(public, out):
    """data/coverage.txt: each top-500 company by revenue, with its jets or a note that none were found."""
    jets = {w["ticker"]: len(w["tails"]) for w in out if w.get("ticker") and w["tails"]}
    top = [c for c in public if c["rank"]]
    found = [c for c in top if jets.get(c["ticker"])]
    lines = ["Top %d US-listed companies by %d revenue (Fortune 500 stand-in): %d with jets found, %d without."
             % (len(top), sec.REVENUE_YEAR, len(found), len(top) - len(found)),
             "Companies without jets may fly under a trust or LLC no registry ties to them; add an owner",
             "pattern for them in tools/companies.py.", ""]
    for c in top:
        lines.append("%4d  %-6s %-40s %s" % (c["rank"], c["ticker"], c["display"][:40],
                                             "%d jets" % jets[c["ticker"]] if jets.get(c["ticker"]) else "-"))
    with open(os.path.join(DATA, "coverage.txt"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    print(lines[0])


if __name__ == "__main__":
    main()
