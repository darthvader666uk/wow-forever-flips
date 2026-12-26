"""Hourly pull of the WoW Forever (EU) auction houses from the Blizzard API into data/ah-<house>.sqlite,
plus a report for re-ranking the snipe list. Runs hourly on GitHub Actions
(.github/workflows/pull.yml), which pushes data/ah_summary-<house>.json to the ah-data branch.

  python3 ah_pull.py                       store the latest snapshot of every house (skips ones already stored)
  python3 ah_pull.py report [cap] [house]  snipe-list check, the best items not on it (cap in copper, default 1g)
                                           and snipe deals: where listings under the cap actually turn up

Blizzard has no sales data, so sales are estimated from listings that vanish between hourly
pulls while they still had 2h+ left (bought or cancelled, not expired). Treat it as a guide.
"""

import base64
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import time
import traceback
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from email.utils import parsedate_to_datetime

import blizzard

# Forever has one auction house per realm type and faction. The ruleset in the URL makes no
# difference (every ruleset lists the same 15 houses), so 2 is used for all of them. Mapping from
# Umbral Market, and 111 matched TSM's Normal-Alliance data exactly 2026-11-20. The Blackwater
# (neutral) houses and the empty reserved ones are skipped. The addon has the same table (HOUSES).
RULESET = 2
HOUSES = {111: "Normal Alliance", 114: "Normal Horde", 110: "PvP Alliance", 113: "PvP Horde",
          119: "RP Alliance", 120: "RP Horde", 123: "RP-PvP Alliance", 124: "RP-PvP Horde"}
DEFAULT = 111  # pulled first: the other houses copy its vendor prices, and the report uses it
DATA = blizzard.HERE / "data"


def db_path(house):
    return DATA / f"ah-{house}.sqlite"


def summary_path(house):
    return DATA / f"ah_summary-{house}.json"


def deals_path(house, private=False):
    return DATA / f"deals-{house}.{'enc' if private else 'json'}"


def seal(text, passphrase):
    """AES-256-GCM, keyed by PBKDF2-SHA256 (200,000 rounds) of the passphrase: what docs/index.html undoes in
    the browser with WebCrypto. JSON of base64 salt, iv and data (ciphertext with its tag on the end)."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    salt, iv = os.urandom(16), os.urandom(12)
    key = hashlib.pbkdf2_hmac("sha256", passphrase.encode(), salt, 200_000, 32)
    b64 = lambda b: base64.b64encode(b).decode()
    return json.dumps({"salt": b64(salt), "iv": b64(iv), "data": b64(AESGCM(key).encrypt(iv, text.encode(), None))})


KEEP_DAYS = 14
STILL_LIVE = {"LONG", "VERY_LONG"}
CAP = 0.7  # snipe caps are this share of the market price (sync_lists.py), deals are listings under it
MAX_GAP = 90 * 60  # longer gap between pulls (PC off) and LONG listings may have expired, so no sales estimate


def fetch(house, path, since):
    """(Last-Modified epoch, auctions) or None if Blizzard says nothing changed."""
    url = f"{blizzard.API}/ruleset/{RULESET}/auctions/{house}{path}?namespace=dynamic-forever-eu"
    headers = {"Authorization": "Bearer " + blizzard.token()}
    if since:
        headers["If-Modified-Since"] = time.strftime("%a, %d %b %Y %H:%M:%S GMT", time.gmtime(since))
    try:
        r = urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=60)
    except urllib.error.HTTPError as e:
        if e.code == 304:
            return None
        raise
    body = json.load(r)
    if "auctions" not in body:  # fail loudly if Blizzard changes the shape
        raise RuntimeError(f"no 'auctions' in {path or 'items'} response, keys: {list(body)}")
    return int(parsedate_to_datetime(r.headers["Last-Modified"]).timestamp()), body["auctions"]


def connect(house):
    old = DATA / "ah.sqlite"  # the single-house name, still used by the seed release
    if house == DEFAULT and old.exists() and not db_path(house).exists():
        old.rename(db_path(house))
    db = sqlite3.connect(db_path(house))
    db.executescript("""
        CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value INTEGER);
        CREATE TABLE IF NOT EXISTS snap (ts INTEGER, item INTEGER, min INTEGER, median INTEGER, qty INTEGER, n INTEGER,
                                         PRIMARY KEY (ts, item));
        CREATE TABLE IF NOT EXISTS sold (ts INTEGER, item INTEGER, qty INTEGER, value INTEGER, PRIMARY KEY (ts, item));
        CREATE TABLE IF NOT EXISTS seen (id INTEGER PRIMARY KEY, item INTEGER, qty INTEGER, unit INTEGER, time_left TEXT);
        CREATE TABLE IF NOT EXISTS vendor (item INTEGER PRIMARY KEY, price INTEGER, commodity INTEGER);
        CREATE TABLE IF NOT EXISTS vdeal (ts INTEGER, item INTEGER, listings INTEGER, lasted INTEGER, lasted_profit INTEGER,
                                          PRIMARY KEY (ts, item));
        CREATE TABLE IF NOT EXISTS sdeal (ts INTEGER, item INTEGER, units INTEGER, profit INTEGER, lasted INTEGER,
                                          lasted_profit INTEGER, taken INTEGER, PRIMARY KEY (ts, item));
    """)
    # Older databases: seen.old marks a listing already counted as a lasting vendor deal, seen.snipe_old
    # the same for a snipe deal
    for column in ("old", "snipe_old"):
        try:
            db.execute(f"ALTER TABLE seen ADD COLUMN {column} INTEGER DEFAULT 0")
        except sqlite3.OperationalError:
            pass
    try:  # snap.exit: the price that undercuts 3/4 of the listed units (exit_price)
        db.execute("ALTER TABLE snap ADD COLUMN exit INTEGER")
    except sqlite3.OperationalError:
        pass
    if house != DEFAULT and db_path(DEFAULT).exists():  # vendor prices are the same everywhere
        db.execute("ATTACH ? AS src", (str(db_path(DEFAULT)),))
        db.execute("INSERT OR IGNORE INTO vendor SELECT * FROM src.vendor")
        db.commit()
        db.execute("DETACH src")
    return db


def vendor_prices(db, items, commodity_items):
    """Vendor sell price per item, from the Blizzard item API once, then from the vendor table."""
    known = dict(db.execute("SELECT item, price FROM vendor"))
    missing = [i for i in items if i not in known]
    if not missing:
        return known
    blizzard.token()  # fetch the token once, before the threads share it

    def look(item):
        for attempt in range(4):
            try:
                return item, blizzard._get(f"item/{item}").get("sell_price", 0)
            except urllib.error.HTTPError as e:
                if e.code == 404:  # some IDs are missing from the Forever namespace
                    return item, 0
                if e.code != 429:
                    break
                time.sleep(1 + attempt)  # Blizzard allows 100 requests a second
            except OSError:
                break
        return item, None  # network trouble: leave it for the next run

    with ThreadPoolExecutor(8) as pool:
        found = [(i, p) for i, p in pool.map(look, missing) if p is not None]
    db.executemany("INSERT OR REPLACE INTO vendor VALUES (?,?,?)", [(i, p, int(i in commodity_items)) for i, p in found])
    known.update(found)
    print(f"looked up {len(found)} of {len(missing)} new vendor prices")
    return known


def exit_price(listings, total):
    """What a resale has to undercut: the price reached a quarter of the way through this hour's
    listed units (at least 20 units in, the addon's thin-listing guard), cheapest first. A 24h
    market or median listing can sit far above it: Blasted Boar Lung read 56s-1g 55s while ~500
    were listed at 30-45s, so its 47s cap bought lungs that resold at 32s."""
    want, run = max(total / 4, min(20, total)), 0
    for unit, qty in listings:
        run += qty
        if run >= want:
            return unit
    return listings[-1][0]


def pull(house, db):
    last = (db.execute("SELECT value FROM meta WHERE key='last_modified'").fetchone() or [0])[0]
    times = [time.time()]
    items, commodities = fetch(house, "", last), fetch(house, "/commodities", last)
    times.append(time.time())
    if items is None or commodities is None or max(items[0], commodities[0]) <= last:
        print(f"{HOUSES[house]}: no new snapshot since", time.strftime("%H:%M", time.localtime(last)))
        return
    ts = max(items[0], commodities[0])
    rows = [(a["id"], a["item"]["id"], a["quantity"], a["buyout"] // a["quantity"], a["time_left"])
            for a in items[1] if a.get("buyout")]  # bid-only listings have no buyout
    rows += [(a["id"], a["item"]["id"], a["quantity"], a["unit_price"], a["time_left"]) for a in commodities[1]]
    # Blizzard's snapshot sometimes lists an auction id twice, which broke the seen table's primary key
    unique = list({r[0]: r for r in rows}.values())
    if len(unique) < len(rows):
        print(f"{HOUSES[house]}: dropped {len(rows) - len(unique)} duplicate auction ids")
    rows = unique

    by_item = {}
    for _, item, qty, unit, _ in rows:
        by_item.setdefault(item, []).append((unit, qty))
    summary = []
    for item, listings in by_item.items():
        listings.sort()
        total, half, run = sum(q for _, q in listings), sum(q for _, q in listings) / 2, 0
        for unit, qty in listings:  # quantity-weighted median
            run += qty
            if run >= half:
                break
        summary.append((ts, item, listings[0][0], unit, total, len(listings), exit_price(listings, total)))
    db.executemany("INSERT OR REPLACE INTO snap (ts, item, min, median, qty, n, exit) VALUES (?,?,?,?,?,?,?)", summary)
    before_vendor = time.time()
    vendor = vendor_prices(db, by_item, {a["item"]["id"] for a in commodities[1]})
    lookups = time.time() - before_vendor

    # Listings under vendor price, and which of them were already there an hour ago: a deal
    # that lasts an hour is on an item nobody is camping.
    fresh = last and ts - last <= MAX_GAP
    before = {aid: old for aid, item, unit, old in db.execute("SELECT id, item, unit, old FROM seen")
              if unit < (vendor.get(item) or 0)} if fresh else {}
    deals = {}  # item -> [listings, lasted, profit from the lasting ones]
    for aid, item, qty, unit, _ in rows:
        v = vendor.get(item) or 0
        if unit < v:
            d = deals.setdefault(item, [0, 0, 0])
            d[0] += 1
            if aid in before and not before[aid]:  # count each listing once, the hour it first lasts
                d[1] += 1
                d[2] += (v - unit) * qty
    db.executemany("INSERT OR REPLACE INTO vdeal VALUES (?,?,?,?,?)", [(ts, i, *d) for i, d in deals.items()])

    # Snipe deals: listings under the snipe cap (CAP x the 24h market), which is what the snipe list
    # should be picked by, not sales alone. Units new under the cap this hour, units still there an
    # hour later (nobody camps that item, so you can win them) and units gone within the hour (someone
    # sniped them, or cancelled). Profit is reselling at the market after the 5% cut. Deals listed and
    # bought between two pulls are never seen, so these are lower bounds. The market is also capped at
    # this hour's median listing, or a price that fell today makes every listing look like a deal.
    median = {r[1]: min(r[3], r[6]) for r in summary}  # and the exit price, what a buy can really be resold at
    market = {i: min(m, median[i]) for i, m in day_market(db, ts - 86400).items() if i in median}
    first = not db.execute("SELECT 1 FROM sdeal LIMIT 1").fetchone()  # backlog is noted, not counted
    cap = {i: m * CAP for i, m in market.items()}
    prev = {r[0]: r[1:] for r in db.execute("SELECT id, item, qty, unit, time_left, snipe_old FROM seen")} if fresh else {}
    live = {r[0]: r for r in rows}
    # seen.snipe_old per listing: 0 not a deal, 1 a deal, 2 a deal already counted as lasting
    sdeals, state = {}, {}  # item -> [units, profit, lasted units, lasted profit, taken units]
    for aid, item, qty, unit, _ in rows:
        if unit >= cap.get(item, 0):
            continue
        d = sdeals.setdefault(item, [0, 0, 0, 0, 0])
        profit = round((market[item] * 0.95 - unit) * qty)
        was = prev[aid][4] if aid in prev else 0
        if first:
            state[aid] = 2  # already listed when tracking started: noted, never counted
        elif was == 0:  # new, or the cap moved up to it
            d[0] += qty
            d[1] += profit
            state[aid] = 1
        else:
            if was == 1:  # still there an hour later, counted once
                d[2] += qty
                d[3] += profit
            state[aid] = 2
    for aid, (item, qty, unit, left, was) in prev.items():
        gone = qty - (live[aid][2] if aid in live else 0)  # a commodity stack can be partly bought
        if gone > 0 and was and left in STILL_LIVE:
            sdeals.setdefault(item, [0, 0, 0, 0, 0])[4] += gone
    db.executemany("INSERT OR REPLACE INTO sdeal VALUES (?,?,?,?,?,?,?)", [(ts, i, *d) for i, d in sdeals.items()])

    if fresh:
        now = {r[0]: r[2] for r in rows}
        gone = {}  # item -> [qty, copper]
        for aid, item, qty, unit, left in db.execute("SELECT id, item, qty, unit, time_left FROM seen"):
            if left in STILL_LIVE and now.get(aid, 0) < qty:  # vanished, or a commodity stack partly bought
                g = gone.setdefault(item, [0, 0])
                g[0] += qty - now.get(aid, 0)
                g[1] += (qty - now.get(aid, 0)) * unit
        db.executemany("INSERT OR REPLACE INTO sold VALUES (?,?,?,?)", [(ts, i, q, v) for i, (q, v) in gone.items()])
    db.execute("DELETE FROM seen")
    db.executemany("INSERT INTO seen VALUES (?,?,?,?,?,?,?)", [(*r, int(r[0] in before), state.get(r[0], 0)) for r in rows])
    db.execute("INSERT OR REPLACE INTO meta VALUES ('last_modified', ?)", (ts,))
    cutoff = ts - KEEP_DAYS * 86400
    db.execute("DELETE FROM snap WHERE ts < ?", (cutoff,))
    db.execute("DELETE FROM sold WHERE ts < ?", (cutoff,))
    db.execute("DELETE FROM vdeal WHERE ts < ?", (cutoff,))
    db.execute("DELETE FROM sdeal WHERE ts < ?", (cutoff,))
    db.commit()
    times.append(time.time())
    summarise(db, house)
    times.append(time.time())
    download, store, summing = (b - a for a, b in zip(times, times[1:]))
    print(f"{HOUSES[house]}:", time.strftime("%Y-%m-%d %H:%M", time.localtime(ts)),
          f"{len(rows)} listings, {len(summary)} items stored (download {download:.0f}s, vendor lookups {lookups:.0f}s, "
          f"database {store - lookups:.0f}s, summary and names {summing:.0f}s)")


def day_market(db, since, until=None):
    """Per item that sold between `since` and `until` (now by default): the lower of its median listing
    (median of the hourly medians) and its sold-at price, as sold at counts cancelled pricey listings
    and can read high."""
    window = (since, until or 2**62)
    listed = {}
    for item, meds in db.execute("SELECT item, GROUP_CONCAT(median) FROM snap WHERE ts > ? AND ts <= ? GROUP BY item",
                                 window):
        meds = sorted(map(int, meds.split(",")))
        listed[item] = meds[len(meds) // 2]
    return {item: min(listed[item], round(v / q)) for item, q, v in db.execute(
        "SELECT item, SUM(qty), SUM(value) FROM sold WHERE ts > ? AND ts <= ? GROUP BY item", window)
        if item in listed and q}


def snipe_names():
    """Item names on the Flip Snipe list in lists.txt."""
    line = next(l for l in blizzard.HERE.joinpath("lists.txt").read_text().splitlines() if l.startswith("Flip Snipe^"))
    return [n.split(";")[0].strip('"') for n in line.split("^")[1:] if n]


def deal_rows(items, snipe, hours):
    """Snipe tracker ranking, best first: (profit a day, item, units a day, share taken, share lasted).
    Profit a day counts only as many units as the item sells a day, as more cannot be resold quickly."""
    rows = []
    for i, (units, profit, lasted, _, taken) in snipe.items():
        if units and i in items:
            per_day = units * 24 / hours
            rows.append((min(per_day, items[i][3]) * profit / units, i, per_day, taken / units, lasted / units))
    return sorted(rows, reverse=True)


def rising_rows(items, top=20):
    """Prices rising fast, best first: (gold a day the rise is worth, item, week price, 24h price, sold a day).
    The 24h price 30%+ over the week's, on items selling 100+ a day (the crates went 2s to 70s in 12 days).
    Shared by the Pages site and the addon's Flip Rising list and tooltip."""
    rows = []
    for i, v in items.items():
        week = min(v[0], v[1]) if v[0] and v[1] else 0
        day = v[4] if len(v) > 4 else None
        if week and day and v[3] >= 100 and day >= week * 1.3:
            rows.append(((day - week) * v[3], i, week, day, v[3]))
    return sorted(rows, reverse=True)[:top]


def falling_rows(items):
    """Prices falling fast, biggest drop first: (drop, item, week price, 24h price, sold a day). The 24h price
    40%+ under the week's, on items selling 100+ a day (Sealed Expert's Writ went 64s to 15s in a day). Week is
    the lower of listed and sold at, like rising_rows (sold at counts cancelled pricey listings).
    Shared by the Pages site and the addon's warning on what you hold."""
    rows = []
    for i, v in items.items():
        week = min(v[0], v[1]) if v[0] and v[1] else 0
        day = v[4] if len(v) > 4 else None
        if week and day and v[3] >= 100 and day <= week * 0.6:
            rows.append((1 - day / week, i, week, day, v[3]))
    return sorted(rows, reverse=True)


def write_deals(db, house, items, snipe, hours, recent):
    """deals-<house>.json on the ah-data branch, for the Pages site (docs/index.html): the snipe tracker
    ranking and prices rising fast. Listings under the snipe cap in the latest pull (buy now) are the
    maintainer's edge, so they go only into deals-<house>.enc, sealed with the DEALS_KEY secret."""
    latest = db.execute("SELECT MAX(ts) FROM snap").fetchone()[0]
    median = dict(db.execute("SELECT item, median FROM snap WHERE ts = ?", (latest,)))
    name = blizzard.item_name
    # One row per item: its listings under the cap, cheapest first. Profit counts only the units the item
    # sells in a day (cheapest first), as more than that cannot be resold quickly.
    under = {}
    for item, qty, unit, state in db.execute("SELECT item, qty, unit, snipe_old FROM seen WHERE snipe_old > 0"):
        market = min(recent.get(item) or 0, median.get(item) or 0)
        if market and unit < market * CAP and item in items:
            under.setdefault(item, []).append((unit, qty, state == 2))
    buy = []
    for item, rows in under.items():
        rows.sort()
        market = min(recent[item], median[item])
        left, profit = items[item][3] or sum(q for _, q, _ in rows), 0
        for unit, qty, _ in rows:
            take = min(qty, left)
            profit, left = profit + take * (market * 0.95 - unit), left - take
        buy.append((profit, item, rows, market))
    buy = [{"id": i, "name": name(i), "unit": rows[0][0], "top": rows[-1][0], "n": len(rows), "qty": sum(q for _, q, _ in rows),
            "market": m, "each": round(m * 0.95 - rows[0][0]), "lasted": any(l for *_, l in rows)}
           for _, i, rows, m in sorted(buy, key=lambda b: -b[0])[:40]]
    on_list = {i for n in snipe_names() for i in blizzard.item_ids(n)}
    rows = deal_rows(items, snipe, hours) if hours else []
    tracker = [{"id": i, "name": name(i), "on_list": i in on_list, "per_day": round(per_day), "taken": round(taken, 2),
                "lasted": round(lasted, 2), "profit": round(p)} for p, i, per_day, taken, lasted in rows[:30]]
    dealt = {r[1] for r in rows}
    idle = [n for n in snipe_names() if not dealt & set(blizzard.item_ids(n))] if hours else []
    rising = [{"id": i, "name": name(i), "week": week, "day": day, "per_day": round(per_day)}
              for _, i, week, day, per_day in rising_rows(items)]
    falling = [{"id": i, "name": name(i), "week": week, "day": day, "per_day": round(per_day)}
               for _, i, week, day, per_day in falling_rows(items)[:40]]
    deals_path(house).write_text(json.dumps({"updated": latest, "house": house, "name": HOUSES[house], "cap": CAP,
                                             "deal_hours": hours, "tracker": tracker, "idle": idle, "rising": rising,
                                             "falling": falling},
                                            separators=(",", ":")))
    if os.environ.get("DEALS_KEY"):
        deals_path(house, True).write_text(seal(json.dumps({"updated": latest, "house": house, "buy_now": buy},
                                                           separators=(",", ":")), os.environ["DEALS_KEY"]))


def summarise(db, house):
    """Per-item figures for the last 7 days, written to the house's summary: the small file the report
    (and later an addon) reads, so the database itself can stay on GitHub."""
    week = time.time() - 7 * 86400
    snaps = db.execute("SELECT COUNT(DISTINCT ts) FROM snap WHERE ts >= ?", (week,)).fetchone()[0]
    sale_hours = db.execute("SELECT COUNT(DISTINCT ts) FROM sold WHERE ts >= ?", (week,)).fetchone()[0]
    latest = db.execute("SELECT MAX(ts) FROM snap").fetchone()[0]
    items = {}  # id -> [listed (median of hourly medians), sold at, now (lowest), sold per day, last 24h, now (median), exit,
    #                   daily swing]
    for item, meds in db.execute("SELECT item, GROUP_CONCAT(median) FROM snap WHERE ts >= ? GROUP BY item", (week,)):
        meds = sorted(map(int, meds.split(",")))
        items[item] = [meds[len(meds) // 2], None, None, 0]
    for item, low in db.execute("SELECT item, min FROM snap WHERE ts = ?", (latest,)):
        items[item][2] = low
    for item, q, v in db.execute("SELECT item, SUM(qty), SUM(value) FROM sold WHERE ts >= ? GROUP BY item", (week,)):
        if item in items:
            items[item][1], items[item][3] = round(v / q), round(q * 24 / sale_hours, 1)
    # The last 24 hours as well (the lower of listed and sold at), so caps follow a market that moved
    # this week. Waylaid Crate: Expert Parts went 2s to 70s in 12 days and the week figures kept its cap
    # at 23s, under every listing. None when nothing sold in the last day: the week figures are used.
    # The same market for each of the last 7 days, for the daily swing: the dearest day over the
    # cheapest, None under 3 days. Flip Snipe leaves out items over 2.2 (sync_lists.SWING_MAX):
    # Lightning Eel scored 13, Chillwind E'ko 2.5 and Sealed Expert's Writ 10-17 when they cost us in
    # December, every Power Crystal 1.9 or less.
    days = [day_market(db, latest - (d + 1) * 86400, latest - d * 86400) for d in range(7)]
    recent = days[0]
    # This hour's median listing too: the snipe caps use it rather than the single cheapest listing,
    # which dragged 70 of 81 caps to 41-47% of market (same guard as the snipe deal tracker).
    median, exits = {}, {}
    for item, med, ex in db.execute("SELECT item, median, exit FROM snap WHERE ts = ?", (latest,)):
        median[item], exits[item] = med, ex
    for item, v in items.items():
        seen = [m for m in (day.get(item) for day in days) if m]
        swing = round(max(seen) / min(seen), 2) if len(seen) >= 3 else None
        v += [recent.get(item), median.get(item), exits.get(item), swing]
    deal_hours = db.execute("SELECT COUNT(DISTINCT ts) FROM sdeal WHERE ts >= ?", (week,)).fetchone()[0]
    snipe = {item: d for item, *d in db.execute(
        "SELECT item, SUM(units), SUM(profit), SUM(lasted), SUM(lasted_profit), SUM(taken) FROM sdeal "
        "WHERE ts >= ? GROUP BY item", (week,))}
    vendor = {}  # id -> [vendor price, commodity 0/1, listings under vendor, lasted an hour, profit from lasting]
    for item, price, comm, n, lasted, profit in db.execute(
            "SELECT d.item, v.price, v.commodity, SUM(listings), SUM(lasted), SUM(lasted_profit) FROM vdeal d "
            "JOIN vendor v ON v.item = d.item WHERE ts >= ? GROUP BY d.item", (week,)):
        vendor[item] = [price, comm, n, lasted, profit]
    summary_path(house).write_text(json.dumps({"updated": latest, "snapshots": snaps, "sale_hours": sale_hours, "items": items,
                                   "vendor": vendor, "deal_hours": deal_hours, "snipe": snipe},
                                  separators=(",", ":")))
    write_deals(db, house, items, snipe, deal_hours, recent)


_fetched = False


def load_summary(house=DEFAULT):
    """The newer of the GitHub Action's summary (ah-data branch) and the local timer's file."""
    global _fetched
    found = []
    try:
        if not _fetched:
            _fetched = True
            subprocess.run(["git", "-C", blizzard.HERE, "fetch", "-q", "origin", "ah-data"], check=True, capture_output=True)
        found.append((subprocess.run(["git", "-C", blizzard.HERE, "show", f"origin/ah-data:{summary_path(house).name}"],
                                     check=True, capture_output=True, text=True).stdout, "GitHub (ah-data branch)"))
    except subprocess.CalledProcessError:
        pass
    old = DATA / "ah_summary.json"  # the single-house name
    if house == DEFAULT and old.exists() and not summary_path(house).exists():
        old.rename(summary_path(house))
    if summary_path(house).exists():
        found.append((summary_path(house).read_text(), "local"))
    if not found:
        return None, None
    data, source = max(((json.loads(t), src) for t, src in found), key=lambda f: (f[0]["updated"], f[0]["snapshots"]))
    data["items"] = {int(k): v for k, v in data["items"].items()}
    return data, source


def report(cap, house):
    data, source = load_summary(house)
    if not data:
        print("no summary yet, run: python3 ah_pull.py")
        return
    items = data["items"]
    print(f"{HOUSES[house]} {source}, snapshot {time.strftime('%a %H:%M', time.localtime(data['updated']))}: "
          f"{data['snapshots']} snapshots, {data['sale_hours']} with sales estimates (firms up after a day or two)")
    print("listed = median listing price, sold at = average price of listings that sold\n")
    import sync_lists  # here, not at the top: sync_lists imports this file
    names = [t.split(";")[0].strip('"') for t in sync_lists.flip_snipe(data)]
    on_list = set()
    money = lambda c: blizzard.money(c) if c is not None else "-"
    print("Flip Snipe as the next release builds it: lists.txt pins, then the automatic picks."
          "\nswing = dearest day this week over the cheapest, picks need 2.2 or under")
    print(f"{'Flip Snipe':32} {'listed':>9} {'sold at':>9} {'now':>9} {'sold/day':>9} {'swing':>6}")
    for name in names:
        ids = [i for i in blizzard.item_ids(name) if i in items]
        on_list.update(blizzard.item_ids(name))
        if not ids:
            print(f"{name[:32]:32} {'not listed this week':>39}")
            continue
        v = items[max(ids, key=lambda x: items[x][3])]
        listed, sold_at, now, per_day = v[:4]
        swing = f"{v[7]:.1f}" if len(v) > 7 and v[7] else "-"
        print(f"{name[:32]:32} {money(listed):>9} {money(sold_at):>9} {money(now):>9} {per_day:>9.0f} {swing:>6}")

    # Price = the lower of listed and sold at: cancelled or reposted pricey listings count
    # as sales, so sold at alone can read 10x high (Silverleaf: listed 35c, sold at 3s 52c)
    price = {i: min(v[0], v[1]) if v[0] else v[1] for i, v in items.items() if v[1]}
    print(f"\nBest items NOT on the list, selling at up to {blizzard.money(cap)}, ranked by gold sold per day")
    ranked = sorted((items[i][3] * p, i) for i, p in price.items() if p <= cap and i not in on_list)
    print(f"{'item':32} {'price':>9} {'sold/day':>9} {'gold/day':>9}")
    for turnover, i in reversed(ranked[-15:]):
        print(f"{blizzard.item_name(i)[:32]:32} {blizzard.money(price[i]):>9} {items[i][3]:>9.0f} {blizzard.money(turnover):>9}")

    # Snipe deals: what the snipe list should be picked by (deal_rows)
    snipe, hours = {int(k): v for k, v in data.get("snipe", {}).items()}, data.get("deal_hours", 0)
    if hours:
        rows = deal_rows(items, snipe, hours)
        print(f"\nSnipe deals over {hours} hours (listings under {CAP:.0%} of the 24h market), ranked by profit a day"
              "\ntaken = gone within the hour (someone camps it), lasted = still there an hour later (yours to win)")
        print(f"{'item':32} {'list':>4} {'units/day':>9} {'taken':>6} {'lasted':>6} {'profit/day':>10}")
        for profit, i, per_day, taken, lasted in rows[:25]:
            print(f"{blizzard.item_name(i)[:32]:32} {'yes' if i in on_list else '':>4} {per_day:>9.0f} "
                  f"{taken:>6.0%} {lasted:>6.0%} {blizzard.money(int(profit)):>10}")
        dealt = {i for _, i, *_ in rows}
        idle = [n for n in names if not dealt & set(blizzard.item_ids(n))]
        print(f"\nOn the snipe list with no deals in {hours} hours ({len(idle)}): {', '.join(idle) or 'none'}")

    # Vendor deals still there an hour later sit on items nobody camps: the ones you can win.
    # Check an item really sells to a merchant before buying lots (rogue poisons do not).
    vendor = {int(k): v for k, v in data.get("vendor", {}).items()}
    for title, comm in (("one-click buys (gear and other non-stackables)", 0), ("commodities (two-step buys)", 1)):
        print(f"\nVendor deals that lasted an hour: {title}")
        print(f"{'item':32} {'vendor':>9} {'under vendor':>12} {'lasted':>7} {'profit':>9} {'each':>7}")
        for profit, i in sorted(((v[4], i) for i, v in vendor.items() if v[1] == comm and v[3]), reverse=True)[:10]:
            price, _, n, lasted, _ = vendor[i]
            print(f"{blizzard.item_name(i)[:32]:32} {blizzard.money(price):>9} {n:>12} {lasted:>7} {blizzard.money(profit):>9} "
                  f"{blizzard.money(profit / lasted):>7}")


if __name__ == "__main__":
    if sys.argv[1:2] == ["report"]:
        report(int(sys.argv[2]) if len(sys.argv) > 2 else 10000, int(sys.argv[3]) if len(sys.argv) > 3 else DEFAULT)
    else:
        failed = []
        for h in HOUSES:
            try:  # closing rolls back a half-done house, so it cannot lock the next one out
                with closing(connect(h)) as db:
                    pull(h, db)
            except Exception:
                failed.append(HOUSES[h])
                traceback.print_exc()
        if failed:
            sys.exit("failed: " + ", ".join(failed))
