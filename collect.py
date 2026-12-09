#!/usr/bin/env python3
"""Store Environment Agency archive readings for the Kennet catchment as daily CSV files.

Uses only the Python standard library.
  python collect.py --recent 7            fill any missing days in the last 7 days
  python collect.py --backfill-days 365   fill any missing days going back a year
"""
import argparse
import csv
import datetime as dt
import io
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.request

API = "https://environment.data.gov.uk/flood-monitoring"
CENTRE = (51.43, -1.46)   # centre of the Kennet catchment
SEARCH_KM = 45            # stations are searched within this radius
MARGIN_M = 5000           # keep stations up to 5 km outside the boundary (e.g. the Pang)
HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "data")
THAMES = re.compile(r"^(the )?(river )?thames$", re.I)


def fetch(url, timeout=120):
    """Open a URL, retrying on temporary errors. A 404 is raised straight away."""
    last = None
    for attempt in range(4):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "kennet-river-history (personal project)"})
            return urllib.request.urlopen(req, timeout=timeout)
        except urllib.error.HTTPError as e:
            if e.code in (400, 404):
                raise
            last = e
        except Exception as e:  # network trouble
            last = e
        time.sleep(5 * (attempt + 1))
    raise last


def get_json(url):
    with fetch(url) as r:
        return json.load(r)


def first(v):
    return v[0] if isinstance(v, list) and v else v


def num(v):
    try:
        return float(first(v))
    except (TypeError, ValueError):
        return None


def tail(u):
    return str(u).split("/measures/")[-1]


# ---- geometry (same method as the dashboard) -------------------------------
def ring_has(r, lat, lon):
    inside, j = False, len(r) - 1
    for i in range(len(r)):
        yi, xi = r[i]
        yj, xj = r[j]
        if (yi > lat) != (yj > lat) and lon < (xj - xi) * (lat - yi) / (yj - yi) + xi:
            inside = not inside
        j = i
    return inside


def seg_m(lat, lon, a, b):
    k = math.cos(math.radians(lat)) * 111320
    x, y = (lon - a[1]) * k, (lat - a[0]) * 110574
    dx, dy = (b[1] - a[1]) * k, (b[0] - a[0]) * 110574
    l = dx * dx + dy * dy
    t = max(0.0, min(1.0, (x * dx + y * dy) / l)) if l else 0.0
    return math.hypot(x - t * dx, y - t * dy)


def distance_m(cat, lat, lon):
    """0 if the point is inside the catchment, otherwise metres to the nearest edge."""
    for c in cat:
        inside = False
        for r in c["p"]:
            if ring_has(r, lat, lon):
                inside = not inside
        if inside:
            return 0.0
    best = 1e12
    for c in cat:
        for r in c["p"]:
            for i in range(1, len(r)):
                best = min(best, seg_m(lat, lon, r[i - 1], r[i]))
    return best


# ---- stations --------------------------------------------------------------
def build_stations(cat):
    query = f"lat={CENTRE[0]}&long={CENTRE[1]}&dist={SEARCH_KM}&_limit=3000"
    found = {}
    for extra in ("", "&parameter=rainfall"):
        for it in get_json(f"{API}/id/stations?{query}{extra}").get("items", []):
            ref = first(it.get("stationReference")) or first(it.get("notation"))
            lat, lon = num(it.get("lat")), num(it.get("long"))
            river = first(it.get("riverName")) or ""
            if not ref or ref in found or lat is None or lon is None or THAMES.match(river):
                continue
            d = distance_m(cat, lat, lon)
            if d > MARGIN_M:
                continue
            ms = it.get("measures") or []
            if isinstance(ms, dict):
                ms = [ms]
            found[ref] = {
                "ref": ref,
                "label": first(it.get("label")) or "",
                "river": river,
                "town": first(it.get("town")) or "",
                "lat": lat,
                "lon": lon,
                "status": re.sub(r"^.*status", "", str(first(it.get("status")) or ""), flags=re.I) or "Active",
                "in_catchment": d <= 150,
                "edge_m": round(d),
                "measures": sorted({tail(m["@id"]) for m in ms if m.get("@id")}),
            }
    return sorted(found.values(), key=lambda s: s["ref"])


def load_stations(cat, force):
    path = os.path.join(DATA, "stations.json")
    stale = not os.path.exists(path) or time.time() - os.path.getmtime(path) > 7 * 86400
    if force or stale:
        try:
            stations = build_stations(cat)
            if not stations:
                raise RuntimeError("the station search returned nothing")
            os.makedirs(DATA, exist_ok=True)
            with open(path, "w") as f:
                json.dump({"updated": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
                           "stations": stations}, f, indent=1)
            print(f"Station list refreshed: {len(stations)} stations")
        except Exception as e:
            if not os.path.exists(path):
                raise
            print(f"Could not refresh stations ({e}); using the saved list")
    with open(path) as f:
        return json.load(f)["stations"]


# ---- archive days ----------------------------------------------------------
def day_path(day):
    return os.path.join(DATA, "readings", str(day.year), f"{day.isoformat()}.csv")


def fetch_day(day, wanted):
    url = f"{API}/data/readings.csv?date={day.isoformat()}"
    rows = []
    with fetch(url, timeout=300) as resp:
        reader = csv.reader(io.TextIOWrapper(resp, encoding="utf-8", newline=""))
        header = [h.strip() for h in (next(reader, None) or [])]
        try:
            i_t, i_m, i_v = header.index("dateTime"), header.index("measure"), header.index("value")
        except ValueError:
            raise RuntimeError(f"unexpected archive columns: {header[:6]}")
        for row in reader:
            if len(row) > max(i_t, i_m, i_v):
                m = tail(row[i_m])
                if m in wanted:
                    rows.append((m, row[i_t], row[i_v]))
    rows.sort()
    path = day_path(day)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["dateTime", "measure", "value"])
        for m, t, v in rows:
            w.writerow([t, m, v])
    os.replace(tmp, path)
    return len(rows)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--recent", type=int, default=7, help="check this many recent days")
    ap.add_argument("--backfill-days", type=int, default=0, help="go back this many days")
    ap.add_argument("--max-minutes", type=float, default=300, help="stop after this long")
    ap.add_argument("--refresh-stations", action="store_true")
    a = ap.parse_args()
    started = time.time()

    with open(os.path.join(HERE, "catchment.json")) as f:
        cat = json.load(f)
    stations = load_stations(cat, a.refresh_stations)
    wanted = {m for s in stations for m in s["measures"]}
    print(f"{len(stations)} stations, {len(wanted)} measures")

    unavailable_path = os.path.join(DATA, "unavailable.json")
    unavailable = set()
    if os.path.exists(unavailable_path):
        with open(unavailable_path) as f:
            unavailable = set(json.load(f).get("dates", []))

    today = dt.datetime.now(dt.timezone.utc).date()
    newest = today - dt.timedelta(days=2)   # the archive for a day appears after 22:00 the next day
    days = [newest - dt.timedelta(days=i) for i in range(max(a.recent, a.backfill_days))]

    done = failed = skipped = 0
    for day in days:
        if os.path.exists(day_path(day)):
            continue
        old = (today - day).days > 10
        if old and day.isoformat() in unavailable:
            skipped += 1
            continue
        if (time.time() - started) / 60 > a.max_minutes:
            print("Time limit reached; run again to carry on.")
            break
        try:
            n = fetch_day(day, wanted)
            done += 1
            print(f"{day}: {n} readings")
        except urllib.error.HTTPError as e:
            if e.code == 404 and old:
                unavailable.add(day.isoformat())
                print(f"{day}: not in the archive")
            else:
                failed += 1
                print(f"{day}: HTTP {e.code}, will retry next run")
        except Exception as e:
            failed += 1
            print(f"{day}: failed ({e}), will retry next run")
        time.sleep(1)

    if unavailable:
        os.makedirs(DATA, exist_ok=True)
        with open(unavailable_path, "w") as f:
            json.dump({"dates": sorted(unavailable)}, f, indent=1)
    print(f"Finished: {done} days added, {skipped} known gaps skipped, {failed} failed")
    if failed and not done:
        sys.exit(1)


if __name__ == "__main__":
    main()
