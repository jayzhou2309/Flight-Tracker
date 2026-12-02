#!/usr/bin/env python3
"""Flight Tracker dashboard: CEO jet positions (adsb.lol) + prediction markets
(Polymarket, Kalshi) + "deal flow" signals when a jet lands near another
watched company's site.

Standard library only, Python 3.9+. Run:  python3 server.py  -> http://localhost:8000
"""
import csv
import json
import math
import os
import re
import shutil
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(ROOT, "data")
STATIC = os.path.join(ROOT, "static")
WATCHLIST = os.path.join(ROOT, "watchlist.json")
PORT = int(os.environ.get("PORT", "8000"))
UA = "flight-tracker-dashboard/0.1"

ADSB_POLL_SECS = 30          # how often each watched tail is polled
MARKETS_REFRESH_SECS = 600   # Polymarket/Kalshi snapshot refresh
KALSHI_INDEX_SECS = 3600     # full Kalshi open-event index refresh
POLY_SEARCH_TTL = 1800       # a Polymarket keyword search is reused this long
POLY_MIN_GAP = 1.0           # seconds between Polymarket request starts (it rate-limits bursts)
KALSHI_MIN_GAP = 0.2         # seconds between Kalshi market request starts
LOST_AFTER_SECS = 600        # airborne plane silent this long -> resolve as landed/lost
LOW_ALT_FT = 6000            # last seen below this before going silent -> probably landed
GROUND_GAP_SECS = 3600       # parked and unseen longer than this -> it may have flown unseen legs
MAX_FLIGHT_SECS = 16 * 3600  # in flight and unseen longer than this -> it can't still be the same flight
SITE_RADIUS_KM = 60          # on the ground within this of a company site = home area, not away
SIGNAL_RADIUS_KM = 30        # landing within this of another company's site = signal (every HQ but one has a jet field within 28 km)
TRAIL_MAX = 3000
EVENTS_MAX = 50000           # takeoff/landing history kept on disk
BROADCAST_SECS = 300         # seen within this long = currently broadcasting
HEX_BATCH = 100              # aircraft per adsb.lol request (120 measured to work)

os.makedirs(DATA, exist_ok=True)


# ---------------------------------------------------------------- helpers

def http_json(url, timeout=25):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def haversine_km(lat1, lon1, lat2, lon2):
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 6371.0 * 2 * math.asin(math.sqrt(a))


def bearing_deg(lat1, lon1, lat2, lon2):
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    x = math.sin(dl) * math.cos(p2)
    y = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return (math.degrees(math.atan2(x, y)) + 360) % 360


def angle_diff(a, b):
    return abs((a - b + 180) % 360 - 180)


def read_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def write_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f)
    os.replace(tmp, path)


def load_watchlist():
    return read_json(WATCHLIST, [])


def kw_regex(keywords):
    words = [re.escape(k) for k in keywords if k.strip()]
    if not words:
        return None
    return re.compile(r"\b(" + "|".join(words) + r")\b", re.IGNORECASE)


def log(msg):
    print(time.strftime("%H:%M:%S"), msg, flush=True)


# US N-number -> ICAO 24-bit address. Deterministic FAA allocation; verified against
# every registration in the FAA database (319,645 aircraft, 0 mismatches).
_NCHARS = "ABCDEFGHJKLMNPQRSTUVWXYZ"  # no I or O
_SUFFIX = 1 + len(_NCHARS) * (1 + len(_NCHARS))
_B4 = 1 + len(_NCHARS) + 10
_B3 = 10 * _B4 + _SUFFIX
_B2 = 10 * _B3 + _SUFFIX
_B1 = 10 * _B2 + _SUFFIX


def n_to_icao(tail):
    """'N628TS' -> 'a835af'; None for non-US or malformed registrations."""
    t = tail.strip().upper()
    if not re.fullmatch(r"N[1-9][0-9A-HJ-NP-Z]{0,4}", t):
        return None
    n = t[1:]

    def suffix(s):
        if len(s) > 2 or not s.isalpha():
            raise ValueError
        out = _NCHARS.index(s[0]) * (len(_NCHARS) + 1) + 1
        return out + (_NCHARS.index(s[1]) + 1 if len(s) == 2 else 0)

    try:
        out = 0xA00001 + (int(n[0]) - 1) * _B1
        for i, size in ((1, _B2), (2, _B3), (3, _B4)):
            if len(n) == i:
                return "%06x" % out
            if n[i].isalpha():
                return "%06x" % (out + suffix(n[i:]))
            out += int(n[i]) * size + _SUFFIX
        if len(n) == 4:
            return "%06x" % out
        c = n[4]
        return "%06x" % (out + (1 + _NCHARS.index(c) if c.isalpha() else 1 + len(_NCHARS) + int(c)))
    except ValueError:
        return None  # e.g. letters followed by digits: not a valid N-number


# ---------------------------------------------------------------- airports

class Airports:
    URL = "https://davidmegginson.github.io/ourairports-data/airports.csv"
    TYPES = {"large_airport": 0, "medium_airport": 2, "small_airport": 6}  # km penalty when ranking

    def __init__(self):
        self.rows = []

    def load(self):
        path = os.path.join(DATA, "airports.csv")
        if not os.path.exists(path):
            log("downloading OurAirports database (~12 MB, first run only)...")
            req = urllib.request.Request(self.URL, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=120) as r, open(path + ".tmp", "wb") as f:
                f.write(r.read())
            os.replace(path + ".tmp", path)
        with open(path, newline="", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                if r.get("type") not in self.TYPES:
                    continue
                code = r.get("icao_code") or r.get("gps_code") or r.get("ident")
                if r["type"] == "small_airport" and not re.fullmatch(r"[A-Z]{4}", code or ""):
                    continue  # private strips (JY43, FD38) have local codes; jets land at ICAO-coded fields
                try:
                    lat, lon = float(r["latitude_deg"]), float(r["longitude_deg"])
                except (KeyError, ValueError):
                    continue
                self.rows.append({
                    "code": code, "iata": r.get("iata_code") or "", "name": r.get("name", ""),
                    "city": r.get("municipality", ""), "country": r.get("iso_country", ""),
                    "type": r["type"], "lat": lat, "lon": lon,
                })
        log("loaded %d airports" % len(self.rows))

    def _candidates(self, lat, lon, max_km, types):
        dlat = max_km / 111.0 + 0.1
        dlon = dlat / max(math.cos(math.radians(lat)), 0.1)
        for a in self.rows:
            if a["type"] not in types or abs(a["lat"] - lat) > dlat or abs(a["lon"] - lon) > dlon:
                continue
            d = haversine_km(lat, lon, a["lat"], a["lon"])
            if d <= max_km:
                yield a, d

    def nearest(self, lat, lon, max_km=40):
        """Nearest airport, preferring bigger fields a bizjet would use."""
        best, best_score = None, None
        for a, d in self._candidates(lat, lon, max_km, self.TYPES):
            score = d + self.TYPES[a["type"]]
            if best_score is None or score < best_score:
                best, best_score = dict(a, km=round(d, 1)), score
        return best

    def ahead(self, lat, lon, track, max_km=300, cone=25):
        """Nearest large/medium airport roughly along the current track."""
        best = None
        for a, d in self._candidates(lat, lon, max_km, ("large_airport", "medium_airport")):
            if d < 5 or angle_diff(bearing_deg(lat, lon, a["lat"], a["lon"]), track) > cone:
                continue
            if best is None or d < best["km"]:
                best = dict(a, km=round(d, 1))
        return best


# ---------------------------------------------------------------- flights

class Tracker:
    def __init__(self, airports):
        self.airports = airports
        self.lock = threading.Lock()
        saved = read_json(os.path.join(DATA, "state.json"), {})
        self.planes = saved.get("planes", {})
        self.events = saved.get("events", [])
        self.last_poll = None
        self.errors = {}

    def save(self):
        with self.lock:
            write_json(os.path.join(DATA, "state.json"), {"planes": self.planes, "events": self.events})

    def _event(self, kind, st, airport, ts, probable=False):
        ev = {"ts": ts, "type": kind, "tail": st["tail"], "person": st.get("person"),
              "company": st.get("company"), "airport": airport, "probable": probable}
        self.events.append(ev)
        del self.events[:-EVENTS_MAX]
        log("%s %s %s" % (kind.upper(), st["tail"], airport and airport.get("code")))

    def update(self, tail, entry, ac, now):
        with self.lock:
            st = self.planes.setdefault(tail, {"tail": tail, "status": "not_seen", "trail": [],
                                               "last": None, "last_seen": None})
            st["person"], st["company"] = entry.get("person"), entry.get("company")
            prev = st["status"]

            if ac is None:
                if prev == "airborne" and st["last_seen"] is not None and now - st["last_seen"] > LOST_AFTER_SECS:
                    last = st["last"] or {}
                    alt = last.get("alt")
                    if alt is not None and alt < LOW_ALT_FT:
                        apt = self.airports.nearest(last["lat"], last["lon"], 40)
                        self._event("landing", st, apt, st["last_seen"], probable=True)
                        st.update(status="ground", at_airport=apt, last_trail=st["trail"], trail=[],
                                  dest_guess=None)
                    else:
                        st["status"] = "lost"  # out of receiver coverage at altitude (e.g. oceanic)
                return

            on_ground = ac.get("alt_baro") == "ground"
            alt = 0 if on_ground else ac.get("alt_baro")
            if not isinstance(alt, (int, float)):
                alt = ac.get("alt_geom")
            pos = {"lat": ac["lat"], "lon": ac["lon"], "alt": alt, "gs": ac.get("gs"),
                   "track": ac.get("track"), "rate": ac.get("baro_rate") or ac.get("geom_rate"),
                   "callsign": (ac.get("flight") or "").strip(), "type": ac.get("t"),
                   "hex": ac.get("hex"), "ts": now}

            # Unseen too long to link this fix to the last one: whatever happened in
            # between wasn't observed, so log nothing for it and start fresh.
            gap = now - st["last_seen"] if st["last_seen"] is not None else 0
            flying = prev in ("airborne", "lost")
            if prev != "not_seen" and gap > (MAX_FLIGHT_SECS if flying else GROUND_GAP_SECS):
                if flying:
                    st["last_trail"], st["trail"] = st["trail"], []
                prev = "not_seen"

            if on_ground:
                apt = self.airports.nearest(pos["lat"], pos["lon"], 15)
                if prev in ("airborne", "lost"):
                    self._event("landing", st, apt, now)
                    st["last_trail"], st["trail"] = st["trail"], []
                st.update(status="ground", at_airport=apt, dest_guess=None)
            else:
                if prev in ("ground", "not_seen"):
                    low_climb = alt is not None and alt < 5000 and (pos["rate"] or 0) > 0
                    origin = st.get("at_airport") if prev == "ground" else None
                    if origin is None and low_climb:
                        origin = self._departure_airport(st, pos)
                    if prev == "ground" or low_climb:
                        self._event("takeoff", st, origin, now)
                    st.update(trail=[], origin=origin)
                st["status"] = "airborne"
                st["trail"].append([round(pos["lat"], 4), round(pos["lon"], 4), alt])
                del st["trail"][:-TRAIL_MAX]
                st["dest_guess"] = self._guess_dest(pos)
            st["last"], st["last_seen"] = pos, now

    def _departure_airport(self, st, pos):
        """Where a jet seen climbing out just left: the field it was last parked at, if close."""
        parked = st.get("at_airport")
        if parked and haversine_km(pos["lat"], pos["lon"], parked["lat"], parked["lon"]) <= 30:
            return parked
        return self.airports.nearest(pos["lat"], pos["lon"], 30)

    def _guess_dest(self, pos):
        alt, rate, track = pos["alt"], pos["rate"] or 0, pos["track"]
        if track is None or alt is None or alt > 20000 or rate > -300:
            return None  # only guess once clearly descending
        return self.airports.ahead(pos["lat"], pos["lon"], track)

    def poll_once(self):
        by_hex, other = tail_hexes(load_watchlist())

        # every tail with a known ICAO address: one request per HEX_BATCH aircraft
        hexes = list(by_hex)
        for i in range(0, len(hexes), HEX_BATCH):
            chunk = hexes[i:i + HEX_BATCH]
            try:
                d = http_json("https://api.adsb.lol/v2/hex/" + ",".join(chunk))
            except Exception as e:  # network blip: keep last state, report it
                limited = isinstance(e, urllib.error.HTTPError) and e.code == 429
                for h in (hexes[i:] if limited else chunk):
                    self.errors[by_hex[h][0]] = str(e)
                if limited:  # rate-limited: the rest of this round would be refused too
                    break
                continue
            seen = {a.get("hex", "").lower(): a for a in d.get("ac", []) if "lat" in a and "lon" in a}
            now = time.time()
            for h in chunk:
                tail, entry = by_hex[h]
                self.update(tail, entry, seen.get(h), now)
                self.errors.pop(tail, None)
            time.sleep(0.5)

        # registrations with no known address: look up one by one
        for tail, entry in other:
            try:
                d = http_json("https://api.adsb.lol/v2/reg/" + urllib.parse.quote(tail))
                ac = next((a for a in d.get("ac", []) if "lat" in a and "lon" in a), None)
                self.update(tail, entry, ac, time.time())
                self.errors.pop(tail, None)
            except Exception as e:
                self.errors[tail] = str(e)
            time.sleep(0.5)
        self.last_poll = time.time()
        self.save()

    def run(self):
        while True:
            try:
                self.poll_once()
            except Exception:
                traceback.print_exc()
            time.sleep(ADSB_POLL_SECS)


def tail_hexes(watch):
    """({icao hex: (tail, entry)}, [(tail, entry) with no known hex]). The hex comes from the
    watchlist's registry data, else is derived from a US N-number."""
    by_hex, other = {}, []
    for entry in watch:
        known = {f["tail"].upper(): f.get("hex") for f in entry.get("fleet", [])}
        for tail in entry.get("tails", []):
            tail = tail.strip().upper()
            h = known.get(tail) or n_to_icao(tail)
            if h:
                by_hex[h.lower()] = (tail, entry)
            else:
                other.append((tail, entry))
    return by_hex, other


# ---------------------------------------------------------------- markets

class Pacer:
    """At most one request start per `gap` seconds across threads; requests may overlap."""

    def __init__(self, gap):
        self.gap, self.next, self.lock = gap, 0.0, threading.Lock()

    def wait(self):
        with self.lock:
            start = max(time.time(), self.next)
            self.next = start + self.gap
        time.sleep(max(0.0, start - time.time()))


class Markets:
    def __init__(self):
        self.lock = threading.Lock()
        cached = read_json(os.path.join(DATA, "kalshi_events.json"), {})
        self.kalshi_events = cached.get("events", [])
        self.kalshi_ts = cached.get("ts", 0)
        self.kalshi_status = "ready" if self.kalshi_events else "indexing"
        self.snapshot = {"ts": None, "markets": []}
        self.errors = {}     # source -> last failure in the latest refresh
        self.failures = {}   # filled during a refresh
        self.cache = {}      # (source, key) -> (fetched at, value)
        self.pace = {"polymarket": Pacer(POLY_MIN_GAP), "kalshi": Pacer(KALSHI_MIN_GAP)}

    def _fetch(self, source, key, ttl, url, pick):
        """pick(JSON at url), cached for ttl and paced per source. On error: the last good value,
        else [], and the failure is recorded for this refresh."""
        hit = self.cache.get((source, key))
        if hit and time.time() - hit[0] < ttl:
            return hit[1]
        self.pace[source].wait()
        try:
            value = pick(http_json(url))
        except Exception as e:
            self.failures[source] = str(e)
            return hit[1] if hit else []
        self.cache[(source, key)] = (time.time(), value)
        return value

    # --- Kalshi: no search endpoint, so index every open event's title and match locally
    def index_kalshi(self):
        events, cursor = [], None
        while True:
            url = "https://api.elections.kalshi.com/trade-api/v2/events?status=open&limit=200"
            if cursor:
                url += "&cursor=" + urllib.parse.quote(cursor)
            for attempt in range(5):  # ~60 pages: a shared IP (CI) gets rate-limited partway
                self.pace["kalshi"].wait()
                try:
                    d = http_json(url)
                    break
                except urllib.error.HTTPError as e:
                    if e.code != 429 or attempt == 4:
                        raise
                    time.sleep(5 * 2 ** attempt)
            for e in d.get("events", []):
                if e.get("category") == "Sports":
                    continue
                events.append({"event_ticker": e["event_ticker"], "series_ticker": e.get("series_ticker", ""),
                               "title": e.get("title", ""), "sub_title": e.get("sub_title", ""),
                               "category": e.get("category")})
            cursor = d.get("cursor")
            if not cursor:
                break
        with self.lock:
            self.kalshi_events, self.kalshi_ts, self.kalshi_status = events, time.time(), "ready"
        write_json(os.path.join(DATA, "kalshi_events.json"), {"ts": self.kalshi_ts, "events": events})
        log("kalshi index: %d open non-sports events" % len(events))

    def kalshi_markets(self, rx):
        out = []
        with self.lock:
            hits = [e for e in self.kalshi_events if rx.search(e["title"] + " " + e["sub_title"])][:15]

        def fetch(tk):
            return self._fetch("kalshi", tk, MARKETS_REFRESH_SECS,
                               "https://api.elections.kalshi.com/trade-api/v2/markets?event_ticker=" + tk,
                               lambda d: d.get("markets", []))

        with ThreadPoolExecutor(max_workers=3) as pool:
            fetched = list(pool.map(fetch, [e["event_ticker"] for e in hits]))
        for e, ms in zip(hits, fetched):
            for m in ms:
                if m.get("status") not in ("active", "open"):
                    continue
                price = _f(m.get("last_price_dollars"))
                bid, ask = _f(m.get("yes_bid_dollars")), _f(m.get("yes_ask_dollars"))
                if bid is not None and ask is not None and ask > 0:
                    price = (bid + ask) / 2
                q = m.get("title") or e["title"]
                sub = m.get("yes_sub_title")
                if sub and sub.lower() not in q.lower():
                    q = "%s — %s" % (q, sub)
                out.append({"source": "Kalshi", "event": e["title"], "question": q, "yes": price,
                            "volume": _f(m.get("volume_fp")), "volume_unit": "contracts",
                            "end": m.get("close_time"),
                            "url": "https://kalshi.com/markets/" + e["series_ticker"].lower()})
        return out

    # --- Polymarket: has a public search endpoint (indexing every open event is ~1.3 GB)
    def polymarket_markets(self, keyword, rx):
        q = urllib.parse.urlencode({"q": keyword, "limit_per_type": 20})
        out = []
        for e in self._fetch("polymarket", keyword, POLY_SEARCH_TTL,
                             "https://gamma-api.polymarket.com/public-search?" + q, lambda d: d.get("events") or []):
            if e.get("closed"):
                continue
            for m in e.get("markets") or []:
                if m.get("closed") or not m.get("active", True):
                    continue
                text = "%s %s" % (e.get("title", ""), m.get("question", ""))
                if not rx.search(text):
                    continue
                try:
                    outcomes = json.loads(m.get("outcomes") or "[]")
                    prices = json.loads(m.get("outcomePrices") or "[]")
                except ValueError:
                    continue
                yes = _f(prices[outcomes.index("Yes")]) if "Yes" in outcomes and prices else None
                out.append({"source": "Polymarket", "event": e.get("title"), "question": m.get("question"),
                            "yes": yes, "volume": _f(m.get("volume")), "volume_unit": "USD",
                            "end": m.get("endDate") or e.get("endDate"),
                            "url": "https://polymarket.com/event/" + (e.get("slug") or "")})
        return out

    def refresh(self):
        watch = load_watchlist()
        regexes = {w["company"]: kw_regex(w.get("keywords", [])) for w in watch}
        excludes = {w["company"]: kw_regex(w.get("exclude", [])) for w in watch}

        def matches(company, text):
            r, ex = regexes[company], excludes[company]
            return bool(r and r.search(text)) and not (ex and ex.search(text))

        def fetch_company(w):
            rx = regexes[w["company"]]
            if rx is None:
                return []
            found = []
            for kw in w.get("keywords", []):
                found += self.polymarket_markets(kw, rx)
            return found + self.kalshi_markets(rx)

        self.failures = {}
        with ThreadPoolExecutor(max_workers=4) as pool:
            per_company = list(pool.map(fetch_company, watch))

        seen, markets = set(), []
        for w, found in zip(watch, per_company):
            for m in found:
                key = (m["source"], m["question"])
                text = "%s %s" % (m["event"], m["question"])
                if key in seen or not matches(w["company"], text):
                    continue
                seen.add(key)
                m["companies"] = [c for c in regexes if matches(c, text)]
                markets.append(m)
        markets.sort(key=lambda m: -(m["volume"] or 0))
        with self.lock:
            self.snapshot = {"ts": time.time(), "markets": markets}
            self.errors = dict(self.failures)
        log("markets snapshot: %d markets%s" % (len(markets), " (errors: %s)" % self.errors if self.errors else ""))

    def run(self):
        def kalshi_loop():
            while True:
                if time.time() - self.kalshi_ts > KALSHI_INDEX_SECS or not self.kalshi_events:
                    try:
                        self.index_kalshi()
                        self.refresh()  # pick up Kalshi matches as soon as the index exists
                    except Exception:
                        traceback.print_exc()
                time.sleep(60)

        threading.Thread(target=kalshi_loop, daemon=True).start()
        while True:
            try:
                self.refresh()
            except Exception:
                traceback.print_exc()
            time.sleep(MARKETS_REFRESH_SECS)


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------- signals

def build_signals(tracker, markets_snapshot):
    """A watched jet landing near ANOTHER watched company's site, away from its own company's home area."""
    watch = load_watchlist()
    sites = [(w["company"], s) for w in watch for s in w.get("sites", [])]
    by_company = {}
    for m in markets_snapshot["markets"]:
        for c in m["companies"]:
            by_company.setdefault(c, []).append(m)

    def nearby(apt, own):
        hits = {}
        for company, s in sites:
            if company == own:
                continue
            d = haversine_km(apt["lat"], apt["lon"], s["lat"], s["lon"])
            if d <= SIGNAL_RADIUS_KM and (company not in hits or d < hits[company]["km"]):
                hits[company] = {"company": company, "site": s.get("name"), "km": round(d, 1)}
        return sorted(hits.values(), key=lambda h: h["km"])

    signals = []
    with tracker.lock:
        landings = [e for e in tracker.events if e["type"] == "landing" and e.get("airport")]
    for ev in reversed(landings[-50:]):
        own_home = any(haversine_km(ev["airport"]["lat"], ev["airport"]["lon"], s["lat"], s["lon"]) <= SITE_RADIUS_KM
                       for c, s in sites if c == ev["company"])
        near = [] if own_home else nearby(ev["airport"], ev["company"])
        if not near:
            continue
        joint, related = [], []
        for n in near:
            for m in by_company.get(n["company"], []):
                (joint if ev["company"] in m["companies"] else related).append(m)
        signals.append({"event": ev, "nearby": near,
                        "joint_markets": joint[:8], "related_markets": related[:8]})
    return signals


def enrich_planes(tracker, watch, now):
    """Every watched tail (seen or not) with fleet details, last event, and home/away status."""
    fleet = {}
    for w in watch:
        info = {f["tail"].upper(): f for f in w.get("fleet", [])}
        for t in w.get("tails", []):
            fleet[t.strip().upper()] = (w, info.get(t.strip().upper(), {}))
    with tracker.lock:
        states = {k: dict(v) for k, v in tracker.planes.items()}
        last_ev, landings = {}, {}
        for e in tracker.events:
            last_ev[e["tail"]] = e
            if e["type"] == "landing" and e.get("airport"):
                landings.setdefault(e["tail"], []).append(e["airport"]["code"])
    out = []
    for tail, (w, info) in fleet.items():
        st = states.get(tail) or {"tail": tail, "status": "not_seen", "last": None, "last_seen": None}
        st.pop("last_trail", None)  # served by /api/plane
        if st.get("status") != "airborne":
            st["trail"] = []
        st.update(person=w.get("person"), company=w["company"], ticker=w.get("ticker"), rank=w.get("rank"),
                  aircraft=info.get("type"),
                  owner=info.get("owner"), registry=info.get("registry"), reg_base=info.get("base"),
                  last_event=last_ev.get(tail))
        st["broadcasting"] = bool(st.get("last_seen") and now - st["last_seen"] < BROADCAST_SECS)
        # home = company sites plus the airport this jet has landed at most often (needs 2+ landings)
        home_codes = set()
        codes = landings.get(tail, [])
        if codes:
            top = max(set(codes), key=codes.count)
            if codes.count(top) >= 2:
                home_codes.add(top)
        st["home_airport"] = next(iter(home_codes), None)
        apt = st.get("at_airport") if st.get("status") == "ground" else None
        st["away_km"] = None
        if apt and w.get("sites"):
            d = min(haversine_km(apt["lat"], apt["lon"], s["lat"], s["lon"]) for s in w["sites"])
            st["away_km"] = None if (d <= SITE_RADIUS_KM or apt.get("code") in home_codes) else round(d)
        out.append(st)
    return out


# ---------------------------------------------------------------- http

class App:
    tracker = None
    markets = None


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=STATIC, **kw)

    def log_message(self, fmt, *args):
        pass

    def _json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urllib.parse.unquote(self.path.partition("?")[0])
        if path == "/api/state.json":
            return self._json(state_payload(App.tracker, App.markets, poll_secs=ADSB_POLL_SECS))
        if path.startswith("/api/plane/") and path.endswith(".json"):
            return self._json(plane_payload(App.tracker, path[len("/api/plane/"):-len(".json")].upper()))
        return super().do_GET()


def state_payload(t, m, poll_secs):
    with m.lock:
        snap = m.snapshot
        kalshi = {"status": m.kalshi_status, "events_indexed": len(m.kalshi_events), "indexed_at": m.kalshi_ts}
    with t.lock:
        events = list(reversed(t.events[-300:]))
    watch = load_watchlist()
    return {
        "now": time.time(),
        "watchlist": [{k: v for k, v in w.items() if k != "fleet"} for w in watch],
        "planes": enrich_planes(t, watch, time.time()),
        "events": events,
        "markets": snap,
        "signals": build_signals(t, snap),
        "status": {"adsb_last_poll": t.last_poll, "adsb_errors": t.errors,
                   "market_errors": m.errors, "kalshi": kalshi, "poll_secs": poll_secs},
    }


def plane_payload(t, tail):
    """Full history for one tail: every recorded takeoff/landing plus current and last trail."""
    with t.lock:
        st = json.loads(json.dumps(t.planes.get(tail, {})))
        history = [e for e in t.events if e["tail"] == tail]
    return {"tail": tail, "history": list(reversed(history)),
            "trail": st.get("trail") or [], "last_trail": st.get("last_trail") or []}


def snapshot(out, minutes, every_secs):
    """One scheduled run for a static host: poll for `minutes` while markets refresh, then write the
    page plus the same JSON the live server answers with. data/ carries state between runs."""
    os.makedirs(DATA, exist_ok=True)
    airports = Airports()
    airports.load()
    t, m = Tracker(airports), Markets()

    def markets():
        if time.time() - m.kalshi_ts > KALSHI_INDEX_SECS or not m.kalshi_events:
            try:
                m.index_kalshi()
            except Exception as e:  # keep last run's index, or none; Polymarket still refreshes
                log("kalshi index failed: %s" % e)
        m.refresh()
    worker = threading.Thread(target=markets)
    worker.start()
    end = time.time() + minutes * 60
    while True:
        t.poll_once()
        if time.time() + ADSB_POLL_SECS > end:
            break
        time.sleep(ADSB_POLL_SECS)
    worker.join()

    shutil.copytree(STATIC, out, dirs_exist_ok=True)
    os.makedirs(os.path.join(out, "api", "plane"), exist_ok=True)
    write_json(os.path.join(out, "api", "state.json"), state_payload(t, m, poll_secs=every_secs))
    for tail in tail_list(load_watchlist()):
        write_json(os.path.join(out, "api", "plane", tail + ".json"), plane_payload(t, tail))
    log("snapshot written to %s" % out)


def tail_list(watch):
    return sorted({x.strip().upper() for w in watch for x in w.get("tails", [])})


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "--snapshot":
        # server.py --snapshot OUT_DIR MINUTES SCHEDULE_SECS
        return snapshot(sys.argv[2], float(sys.argv[3]), int(sys.argv[4]))
    airports = Airports()
    airports.load()
    App.tracker, App.markets = Tracker(airports), Markets()
    threading.Thread(target=App.tracker.run, daemon=True).start()
    threading.Thread(target=App.markets.run, daemon=True).start()
    log("dashboard on http://localhost:%d" % PORT)
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
