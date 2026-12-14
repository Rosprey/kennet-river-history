#!/usr/bin/env python3
"""Kennet and Pang river history logger (Environment Agency Hydrology API).

Only gauges inside the Kennet catchment, or the Pang and Sulham Brook catchments, are kept (see boundaries.json).

  python collect.py                          daily update (also the default)
  python collect.py --backfill-days 365      fetch a year of history, then keep updating
  python collect.py --backfill-days 365 --clean-legacy   also delete the old data/readings and data/daily folders
  python collect.py --prune                  also delete stored files for gauges that are no longer in scope

Readings are stored once, as small monthly files per gauge measure:
  data/series/<measure id>/<YYYY-MM>.csv       dateTime,value   (UTC)
  data/manifest.json     what has been stored for each measure, and how far back
  data/stations.json     the gauges (with their live Flood Monitoring partners)
  data/summary.json      counts for the dashboard
  data/last_run.json     what the most recent run did, including any errors
"""
import argparse, csv, datetime as dt, io, json, math, os, re, shutil, sys, time
import urllib.error, urllib.parse, urllib.request

FM = "https://environment.data.gov.uk/flood-monitoring"
HY = "https://environment.data.gov.uk/hydrology"
CENTRE = (51.43, -1.46)      # between the Kennet and Pang catchments
SEARCH_KM = 45
INSIDE_M = 300               # a gauge within this distance of a boundary counts as inside it
OVERLAP_DAYS = 7             # re-fetch this much each run, to pick up late or corrected readings
DEAD_LOOKBACK_DAYS = 90      # never re-fetch further back than this for a silent measure
NEW_MEASURE_DAYS = 30
CHUNK_DAYS = 366
PAUSE = 0.4                  # seconds between requests (the service allows about 3 a second)
ACTIVE_DAYS = 30
HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "data")
SERIES = os.path.join(DATA, "series")
WANTED = re.compile(r"-(level-i-900|flow-i-900|rainfall-t-900|gw-logged-i|gw-dipped-i)-.*qualified$")
THAMES = re.compile(r"^(the )?(river )?thames$", re.I)
TIME_OK = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
KIND_ORDER = {"level": 0, "flow": 1, "rain": 2, "gw": 3}
SEEN = {"header": None}


def utcnow():
    return dt.datetime.now(dt.timezone.utc)


def fetch(url, timeout=120):
    last = None
    for attempt in range(4):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "kennet-pang-river-history (personal project)"})
            return urllib.request.urlopen(req, timeout=timeout)
        except urllib.error.HTTPError as e:
            if e.code in (400, 404):
                raise
            last = e
        except Exception as e:
            last = e
        time.sleep(4 * (attempt + 1))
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
    return str(u).rstrip("/").split("/")[-1]


def safe(name):
    return re.sub(r"[^A-Za-z0-9._-]", "_", name)


def kind_of(mid):
    for k, pat in (("level", "-level-i-900-"), ("flow", "-flow-i-900-"), ("rain", "-rainfall-t-900-"), ("gw", "-gw-")):
        if pat in mid:
            return k
    return None


# ---- catchment boundaries (boundaries.json) ---------------------------------
def load_boundaries(path):
    with open(path) as f:
        raw = json.load(f)
    return [(c["g"], c["n"], [[(p[0], p[1]) for p in ring] for ring in c["p"]]) for c in raw["catchments"]]


def ring_has(r, lat, lon):
    inside, j = False, len(r) - 1
    for i in range(len(r)):
        yi, xi = r[i]
        yj, xj = r[j]
        if (yi > lat) != (yj > lat) and lon < (xj - xi) * (lat - yi) / ((yj - yi) or 1e-12) + xi:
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


def classify(bounds, lat, lon):
    """(group, water body name, distance in metres) for a point, or (None, None, distance) if outside everything."""
    for group, name, poly in bounds:
        inside = False
        for ring in poly:
            if ring_has(ring, lat, lon):
                inside = not inside
        if inside:
            return group, name, 0.0
    best, hit = 1e12, None
    for group, name, poly in bounds:
        for ring in poly:
            for i in range(1, len(ring)):
                d = seg_m(lat, lon, ring[i - 1], ring[i])
                if d < best:
                    best, hit = d, (group, name)
    return (hit[0], hit[1], best) if hit and best <= INSIDE_M else (None, None, best)


def hav_m(a, b, c, d):
    t = math.radians
    h = math.sin(t(c - a) / 2) ** 2 + math.cos(t(a)) * math.cos(t(c)) * math.sin(t(d - b) / 2) ** 2
    return 12742000 * math.asin(math.sqrt(h))


# ---- gauge inventory ---------------------------------------------------------
def norm(s):
    return re.sub(r"[^a-z0-9]", "", str(s or "").lower())


def station_items(url):
    out = []
    for it in get_json(url).get("items", []):
        lat, lon = num(it.get("lat")), num(it.get("long"))
        if lat is None or lon is None:
            continue
        ms = it.get("measures") or []
        if isinstance(ms, dict):
            ms = [ms]
        out.append({"key": str(first(it.get("notation")) or first(it.get("stationReference")) or tail(it.get("@id", ""))),
                    "label": str(first(it.get("label")) or ""), "river": str(first(it.get("riverName")) or ""),
                    "catchment": str(first(it.get("catchmentName")) or ""), "lat": lat, "lon": lon,
                    "ref": str(first(it.get("stationReference")) or ""), "wiski": str(first(it.get("wiskiID")) or ""),
                    "rloi": str(first(it.get("RLOIid")) or ""), "measures": sorted({tail(m["@id"]) for m in ms if m.get("@id")})})
    return out


def match_stations(hs, fs):
    """Pair each hydrology gauge with at most one live (Flood Monitoring) gauge."""
    pair, used = {}, set()
    for field in ("ref", "wiski", "rloi"):
        idx = {}
        for f in fs:
            if f[field] and f["key"] not in used:
                idx.setdefault(f[field], f)
        for h in hs:
            f = idx.get(h[field]) if h[field] else None
            if f and h["key"] not in pair and f["key"] not in used:
                pair[h["key"]] = (f, {"ref": "stationReference", "wiski": "wiskiID", "rloi": "RLOIid"}[field])
                used.add(f["key"])
    for h in hs:
        if h["key"] in pair:
            continue
        cands = sorted(((hav_m(h["lat"], h["lon"], f["lat"], f["lon"]), f) for f in fs if f["key"] not in used), key=lambda x: x[0])
        for d, f in cands[:3]:
            a, b = norm(h["label"]), norm(f["label"])
            if d < 300 and a and b and (a == b or a in b or b in a):
                pair[h["key"]] = (f, "name+distance")
                used.add(f["key"])
                break
        else:
            if cands and cands[0][0] < 100:
                pair[h["key"]] = (cands[0][1], "distance")
                used.add(cands[0][1]["key"])
    return pair


def build_inventory(bounds):
    q = f"lat={CENTRE[0]}&long={CENTRE[1]}&dist={SEARCH_KM}&_limit=3000"
    hs = [h for h in station_items(f"{HY}/id/stations?{q}")]
    fs, seen = [], set()
    for extra in ("", "&parameter=rainfall"):
        for f in station_items(f"{FM}/id/stations?{q}{extra}"):
            if f["key"] not in seen:
                seen.add(f["key"])
                fs.append(f)
    for s in hs + fs:
        s["group"], s["sub"], s["edge"] = classify(bounds, s["lat"], s["lon"])
    hs = [h for h in hs if h["group"] and any(WANTED.search(m) for m in h["measures"])]
    fs = [f for f in fs if f["group"]]
    pair = match_stations(hs, fs)
    stations, matched_fm = [], set()
    for h in hs:
        f, how = pair.get(h["key"], (None, "none"))
        river = h["river"] or (f["river"] if f else "")
        if THAMES.match(river):
            matched_fm.add(f["key"] if f else None)
            continue
        if f:
            matched_fm.add(f["key"])
        stations.append(make_station(h, f, how, river))
    for f in fs:
        if f["key"] not in matched_fm and not THAMES.match(f["river"]):
            stations.append(make_station(None, f, "live only", f["river"]))
    stations.sort(key=lambda s: s["label"].lower())
    return stations


def make_station(h, f, how, river):
    base = h or f
    ms = [{"id": m, "kind": kind_of(m)} for m in (h["measures"] if h else []) if WANTED.search(m)]
    ms.sort(key=lambda m: (KIND_ORDER.get(m["kind"], 9), m["id"]))
    return {"key": base["key"], "label": base["label"] or (f or base)["label"], "river": river, "lat": base["lat"], "lon": base["lon"],
            "edge_m": round(base["edge"]), "area": base["group"], "sub": base["sub"], "hydro_ref": h["key"] if h else None, "fm_ref": f["key"] if f else None,
            "fm_measures": f["measures"] if f else [], "match": how, "measures": ms}


# ---- readings ----------------------------------------------------------------
def fetch_readings(mid, start, end):
    q = {"mineq-date": start.isoformat(), "_limit": 2000000}
    if end:
        q["maxeq-date"] = end.isoformat()
    url = f"{HY}/id/measures/{urllib.parse.quote(mid)}/readings.csv?{urllib.parse.urlencode(q)}"
    rows = []
    with fetch(url, 300) as resp:
        rd = csv.reader(io.TextIOWrapper(resp, encoding="utf-8-sig", newline=""))
        head = next(rd, None)
        if not head:
            return rows
        h = [x.strip() for x in head]
        if SEEN["header"] is None:
            SEEN["header"] = ",".join(h)
        it = h.index("dateTime") if "dateTime" in h else None
        idt = h.index("date") if "date" in h else None
        iv = h.index("value") if "value" in h else None
        if iv is None or (it is None and idt is None):
            raise RuntimeError("unexpected columns: " + ",".join(h[:8]))
        for row in rd:
            try:
                t = row[it].strip() if it is not None else row[idt].strip() + "T00:00:00"
                v = row[iv].strip()
            except IndexError:
                continue
            t = t.replace(" ", "T")
            if not t.endswith("Z"):
                t += "Z"
            if TIME_OK.match(t) and v and (num(v) is not None) and math.isfinite(num(v)):
                rows.append((t, v))
    return rows


def merge(mid, rows):
    """Add readings to the monthly files. Returns (new readings, earliest time, latest time)."""
    by = {}
    for t, v in rows:
        by.setdefault(t[:7], {})[t] = v
    added = 0
    for month, new in by.items():
        p = os.path.join(SERIES, safe(mid), month + ".csv")
        cur, old = {}, None
        if os.path.exists(p):
            with open(p) as f:
                old = f.read()
            for line in old.splitlines()[1:]:
                a, _, b = line.partition(",")
                if b:
                    cur[a] = b
        added += sum(1 for k in new if k not in cur)
        cur.update(new)
        text = "dateTime,value\n" + "".join(f"{k},{cur[k]}\n" for k in sorted(cur))
        if text != old:
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p + ".tmp", "w") as f:
                f.write(text)
            os.replace(p + ".tmp", p)
    times = [t for t, _ in rows]
    return added, (min(times) if times else None), (max(times) if times else None)


def chunks(start, end):
    """Date ranges of at most CHUNK_DAYS, newest first. end=None means 'up to now'."""
    hi, out = end or utcnow().date(), []
    while True:
        lo = max(start, hi - dt.timedelta(days=CHUNK_DAYS - 1))
        out.append((lo, None if (not out and end is None) else hi))
        if lo <= start:
            return out
        hi = lo - dt.timedelta(days=1)


def do_task(mid, start, end, entry, run):
    for cs, ce in chunks(start, end):
        rows = fetch_readings(mid, cs, ce)
        added, lo, hi = merge(mid, rows)
        run["rows_added"] += added
        if lo and (not entry.get("first") or lo < entry["first"]):
            entry["first"] = lo
        if hi and (not entry.get("last") or hi > entry["last"]):
            entry["last"] = hi
        if not entry.get("covered_from") or cs.isoformat() < entry["covered_from"]:
            entry["covered_from"] = cs.isoformat()
        time.sleep(PAUSE)


def plan(measures, manifest, today, backfill_days):
    tasks = []
    for mid, sid, kind in measures:
        e = manifest["measures"].get(mid)
        if e and e.get("missing") and not e.get("covered_from") and (today - dt.date.fromisoformat(e["missing"])).days < 14:
            continue   # the service said this measure does not exist; try again in two weeks
        if not e or not e.get("covered_from"):
            tasks.append((mid, "fwd", today - dt.timedelta(days=max(backfill_days, NEW_MEASURE_DAYS)), None))
            continue
        last = dt.date.fromisoformat(e["last"][:10]) if e.get("last") else None
        start = (last - dt.timedelta(days=OVERLAP_DAYS)) if last else dt.date.fromisoformat(e["covered_from"])
        start = max(start, today - dt.timedelta(days=DEAD_LOOKBACK_DAYS), dt.date.fromisoformat(e["covered_from"]))
        tasks.append((mid, "fwd", start, None))
        goal = today - dt.timedelta(days=backfill_days)
        cf = dt.date.fromisoformat(e["covered_from"])
        if backfill_days and goal < cf:
            tasks.append((mid, "back", goal, cf - dt.timedelta(days=1)))
    return tasks


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--backfill-days", type=int, default=0)
    ap.add_argument("--recent", type=int, default=0, help="old option, now just runs the normal update")
    ap.add_argument("--max-minutes", type=float, default=300)
    ap.add_argument("--clean-legacy", action="store_true")
    ap.add_argument("--prune", action="store_true")
    a = ap.parse_args(argv)
    started, now = time.time(), utcnow()
    today = now.date()
    run = {"started": now.isoformat(timespec="seconds"), "mode": f"backfill {a.backfill_days} days" if a.backfill_days else "update",
           "ok": 0, "failed": 0, "rows_added": 0, "errors": [], "stopped_early": False}
    os.makedirs(DATA, exist_ok=True)
    if a.clean_legacy:
        for p in ("readings", "daily"):
            shutil.rmtree(os.path.join(DATA, p), ignore_errors=True)
        if os.path.exists(os.path.join(DATA, "unavailable.json")):
            os.remove(os.path.join(DATA, "unavailable.json"))
    bounds = load_boundaries(os.path.join(HERE, "boundaries.json"))
    stations = build_inventory(bounds)
    print(f"{len(stations)} gauges, {sum(len(s['measures']) for s in stations)} stored measures")
    mpath = os.path.join(DATA, "manifest.json")
    manifest = {"measures": {}}
    if os.path.exists(mpath):
        with open(mpath) as f:
            manifest = json.load(f)
    measures = sorted(((m["id"], s["key"], m["kind"]) for s in stations for m in s["measures"]), key=lambda x: (KIND_ORDER.get(x[2], 9), x[0]))
    if a.prune:
        ids = {m[0] for m in measures}
        for name in os.listdir(SERIES) if os.path.isdir(SERIES) else []:
            if os.path.isdir(os.path.join(SERIES, name)) and name not in {safe(i) for i in ids}:
                shutil.rmtree(os.path.join(SERIES, name))
                run["pruned"] = run.get("pruned", 0) + 1
        manifest["measures"] = {k: v for k, v in manifest["measures"].items() if k in ids}
    tasks = plan(measures, manifest, today, a.backfill_days)
    kinds = {m[0]: m[2] for m in measures}
    owner = {m[0]: m[1] for m in measures}
    tasks.sort(key=lambda t: (t[1] == "back", KIND_ORDER.get(kinds[t[0]], 9)))
    print(f"{len(tasks)} requests planned")
    for i, (mid, how, start, end) in enumerate(tasks):
        if (time.time() - started) / 60 > a.max_minutes:
            run["stopped_early"] = True
            print("Time limit reached; run again to carry on.")
            break
        entry = manifest["measures"].setdefault(mid, {"station": owner[mid], "kind": kinds[mid]})
        try:
            do_task(mid, start, end, entry, run)
            run["ok"] += 1
        except urllib.error.HTTPError as e:
            if e.code == 404 and not entry.get("covered_from"):
                entry["missing"] = today.isoformat()
                run["not_found"] = run.get("not_found", 0) + 1
                if len(run["errors"]) < 15:
                    run["errors"].append(f"{mid}: not found (404), will not retry for 14 days")
            else:
                run["failed"] += 1
                if len(run["errors"]) < 15:
                    run["errors"].append(f"{mid} {how} {start}: {e}")
        except Exception as e:
            run["failed"] += 1
            if len(run["errors"]) < 15:
                run["errors"].append(f"{mid} {how} {start}: {e}")
            print(f"{mid}: failed ({e})")
        if i % 25 == 24:
            save(mpath, manifest)
    for mid in [m for m, e in manifest["measures"].items() if not e.get("covered_from") and not e.get("first") and not e.get("missing")]:
        del manifest["measures"][mid]
    manifest["updated"] = utcnow().isoformat(timespec="seconds")
    save(mpath, manifest)
    active = inactive = 0
    for s in stations:
        lasts = [manifest["measures"][m["id"]]["last"] for m in s["measures"] if m["id"] in manifest["measures"] and manifest["measures"][m["id"]].get("last")]
        s["last"] = max(lasts) if lasts else None
        s["active"] = bool(s["last"] and (now - dt.datetime.fromisoformat(s["last"].replace("Z", "+00:00"))).days <= ACTIVE_DAYS)
        if s["measures"]:
            active += s["active"]
            inactive += not s["active"]
    save(os.path.join(DATA, "stations.json"), {"updated": manifest["updated"], "stations": stations})
    months = sorted({f[:-4] for r, _, fs in os.walk(SERIES) for f in fs if re.match(r"^\d{4}-\d{2}\.csv$", f)})
    save(os.path.join(SERIES, "index.json"), {"months": months, "updated": manifest["updated"]})
    save(os.path.join(DATA, "summary.json"), {"updated": manifest["updated"], "gauges_with_history": active + inactive, "active_30d": active, "inactive_30d": inactive,
         "by_area": {k: {"gauges": sum(1 for s in stations if s["area"] == k and s["measures"]), "active_30d": sum(1 for s in stations if s["area"] == k and s["measures"] and s["active"])} for k in ("kennet", "pang")}, "live_only": sum(1 for s in stations if not s["measures"])})
    run.update(csv_header=SEEN["header"], minutes=round((time.time() - started) / 60, 1))
    save(os.path.join(DATA, "last_run.json"), run)
    print(f"Done: {run['ok']} requests ok, {run['failed']} failed, {run['rows_added']} readings added")
    if run["failed"] and not run["ok"]:
        sys.exit(1)


def save(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".tmp", "w") as f:
        json.dump(obj, f, indent=1)
    os.replace(path + ".tmp", path)


if __name__ == "__main__":
    main()
