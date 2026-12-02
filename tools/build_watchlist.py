#!/usr/bin/env python3
"""Rebuild watchlist.json from public aircraft registries.

Sources (downloaded into data/ on first run):
  - FAA Releasable Aircraft database (US N-registered aircraft, owner names)
  - ADS-B Exchange basic aircraft database (global; owner/operator mainly for CA, AU)

For each company in tools/companies.py, finds business jets registered to it. Entries in
watchlist.json without "source": "registry" are hand-curated (e.g. billionaires' jets held
through LLCs) and are kept; registry finds for the same company are merged into them.

Run: python3 tools/build_watchlist.py
"""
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
from companies import CITIES, COMPANIES  # noqa: E402

DATA = os.path.join(ROOT, "data")
WATCHLIST = os.path.join(ROOT, "watchlist.json")
FAA_URL = "https://registry.faa.gov/database/ReleasableAircraft.zip"
ADSBX_URL = "http://downloads.adsbexchange.com/downloads/basic-ac-db.json.gz"
UA = "Mozilla/5.0 (flight-tracker-dashboard)"

# Business-jet models only: drops freighters, airliners, trainers, warbirds, drones.
FAA_BIZJET = re.compile(
    r"GULFSTREAM|G280|BD-700|BD-100|CL-600-2B16|CL-600-2B19|CL-600-2D24|FALCON|MYSTERE|EMB-550|EMB-545|"
    r"EMB-505|EMBRAER EXECUTIVE|LEARJET|HA-420|HAWKER|PC-24|CESSNA (525|560XL|650|680|700|750)|"
    r"TEXTRON AVIATION INC (525|560XL|680|700)|RAYTHEON AIRCRAFT COMPANY 390|BOEING 737-7|BBJ")
ICAO_BIZJET = re.compile(
    r"^(GLF[4-6]|GA[5-8]C|GL5T|GL7T|GL8T|GLEX|G280|CL30|CL35|CL60|F900|FA[5-8]X|F2TH|FA10|E55P|E545|E550|"
    r"E50P|E35L|LJ[3-7]\d|C25[ABC]|C56X|C650|C680|C68A|C700|C750|HDJT|H25B|PC24|BBJ\d?|B737)$")
# Manufacturers' demo/test fleets, cargo airlines, and trustee registrations (owner hidden) aren't executives.
SKIP_OWNER = re.compile(r"TRUSTEE|\bTRUST CO\b|TEXTRON AVIATION|GULFSTREAM AEROSPACE|BOMBARDIER|DASSAULT|"
                        r"EMBRAER|HONDA AIRCRAFT|BOEING|LEARJET|PILATUS")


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


def company_matchers():
    out = []
    for name, city, owner_rx, keywords, exclude in COMPANIES:
        if city not in CITIES:
            raise SystemExit("unknown city %r for %s: add it to CITIES" % (city, name))
        rx = owner_rx or r"\b%s\b" % re.escape(name.upper())
        out.append((re.compile(rx), name, city, keywords or [name], exclude))
    return out


def match(matchers, owner):
    owner = owner.upper()
    if not owner or SKIP_OWNER.search(owner):
        return None
    for m in matchers:
        if m[0].search(owner):
            return m
    return None


def scan_faa(matchers, hits, wanted):
    zpath = os.path.join(DATA, "faa_registry.zip")
    fetch(FAA_URL, zpath)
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
                if r.get("TYPE ENGINE") not in ("4", "5"):  # turbojet / turbofan
                    continue
                model = ref.get(r["MFR MDL CODE"], "")
                tail = "N" + r["N-NUMBER"]
                if tail in wanted:  # hand-curated tail: record its details whoever the owner is
                    wanted[tail] = {"type": model.title(), "owner": r["NAME"].title() or "(withheld)",
                                    "registry": "FAA (US)", "base": ("%s %s" % (r["CITY"].title(), r["STATE"])).strip()}
                if not FAA_BIZJET.search(model):
                    continue
                m = match(matchers, r["NAME"])
                if m:
                    hits.setdefault(m[1], {})["N" + r["N-NUMBER"]] = {
                        "type": model.title(), "owner": r["NAME"].title(), "registry": "FAA (US)",
                        "base": ("%s %s" % (r["CITY"].title(), r["STATE"])).strip()}


def scan_adsbx(matchers, hits):
    path = os.path.join(DATA, "adsbx-basic-ac-db.json.gz")
    fetch(ADSBX_URL, path)
    with gzip.open(path, "rt", encoding="utf-8") as f:
        for line in f:
            a = json.loads(line)
            reg, own = (a.get("reg") or "").upper(), a.get("ownop") or ""
            if not reg or reg.startswith("N") or not own or not ICAO_BIZJET.match(a.get("icaotype") or ""):
                continue
            m = match(matchers, own)
            if m:
                hits.setdefault(m[1], {})[reg] = {
                    "type": " ".join(x for x in (a.get("manufacturer"), a.get("model")) if x) or a["icaotype"],
                    "owner": own, "registry": "ADS-B Exchange db", "base": ""}


def main():
    os.makedirs(DATA, exist_ok=True)
    matchers = company_matchers()
    by_name = {m[1]: m for m in matchers}
    old = json.load(open(WATCHLIST)) if os.path.exists(WATCHLIST) else []
    manual = [w for w in old if w.get("source") != "registry"]
    wanted = {t.upper(): None for w in manual for t in w.get("tails", [])}
    hits = {}
    scan_faa(matchers, hits, wanted)
    scan_adsbx(matchers, hits)
    out = []
    for w in manual:
        found = hits.pop(w["company"], {})
        fleet = {t: dict(wanted[t.upper()], tail=t) for t in w["tails"] if wanted.get(t.upper())}
        for tail, info in found.items():
            if tail not in w["tails"]:
                w["tails"].append(tail)
            fleet[tail] = dict(info, tail=tail)
        if fleet:
            w["fleet"] = list(fleet.values())
        out.append(w)
    today = time.strftime("%Y-%m-%d")
    for name in sorted(hits):
        _, _, city, keywords, exclude = by_name[name]
        lat, lon = CITIES[city]
        tails = sorted(hits[name])
        entry = {"company": name, "person": "Corporate fleet", "tails": tails, "keywords": keywords,
                 "sites": [{"name": "%s HQ, %s" % (name, city), "lat": lat, "lon": lon}],
                 "fleet": [dict(hits[name][t], tail=t) for t in tails],
                 "source": "registry",
                 "notes": "Registered to the company in public registries (checked %s). Company-owned, so any "
                          "executive may be aboard." % today}
        if exclude:
            entry["exclude"] = exclude
        out.append(entry)

    with open(WATCHLIST, "w", encoding="utf-8") as f:
        f.write("[\n" + ",\n".join("  " + json.dumps(w, ensure_ascii=False) for w in out) + "\n]\n")
    n_tails = sum(len(w["tails"]) for w in out)
    print("watchlist: %d companies, %d aircraft (%d hand-curated entries kept)" % (len(out), n_tails, len(manual)))
    for w in out:
        print("  %-28s %3d  %s" % (w["company"], len(w["tails"]), " ".join(w["tails"][:8]) + (" ..." if len(w["tails"]) > 8 else "")))


if __name__ == "__main__":
    main()
