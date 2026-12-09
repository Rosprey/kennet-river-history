import csv
import json
import math
import os
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
DAILY = DATA / "daily"
CATCHMENT_FILE = ROOT / "catchment.json"
STATIONS_FILE = DATA / "stations.json"
UNAVAIL_FILE = DATA / "unavailable.json"

FM_ARCHIVE_BASE = "https://environment.data.gov.uk/flood-monitoring/archive"
FM_API_BASE = "https://environment.data.gov.uk/flood-monitoring"
HYDRO_API_BASE = "https://environment.data.gov.uk/hydrology"

# Centre roughly between Kennet & Pang catchments; 55 km covers outer edges + margin
CENTRE_LAT, CENTRE_LON = 51.43, -1.46
SEARCH_KM = 55
MARGIN_M = 5000
RECENT_ARCHIVE_DAYS = 25


def parse_cli_args(argv):
    days_back = 30
    max_minutes = 300
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--backfill-days" and i + 1 < len(argv):
            days_back = int(argv[i + 1])
            i += 2
        elif arg.startswith("--backfill-days="):
            days_back = int(arg.split("=", 1)[1])
            i += 1
        elif arg == "--max-minutes" and i + 1 < len(argv):
            max_minutes = int(argv[i + 1])
            i += 2
        elif arg.startswith("--max-minutes="):
            max_minutes = int(arg.split("=", 1)[1])
            i += 1
        elif arg.isdigit():
            days_back = int(arg)
            i += 1
        else:
            i += 1
    return days_back, max_minutes


def http_get_json(url: str, retries: int = 4, timeout: int = 60):
    req = Request(
        url,
        headers={
            "User-Agent": "kennet-pang-hydro-logger/1.0",
            "Accept": "application/json",
        },
    )
    for attempt in range(retries):
        try:
            with urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except HTTPError as e:
            if e.code in (400, 404):
                raise
            if attempt == retries - 1:
                raise
            time.sleep(2 ** attempt)
        except (URLError, TimeoutError, json.JSONDecodeError):
            if attempt == retries - 1:
                raise
            time.sleep(2 ** attempt)


def http_get_text(url: str, retries: int = 4, timeout: int = 60) -> str:
    req = Request(url, headers={"User-Agent": "kennet-pang-hydro-logger/1.0"})
    for attempt in range(retries):
        try:
            with urlopen(req, timeout=timeout) as resp:
                return resp.read().decode("utf-8", errors="replace")
        except HTTPError as e:
            if e.code in (400, 404):
                raise
            if attempt == retries - 1:
                raise
            time.sleep(2 ** attempt)
        except (URLError, TimeoutError):
            if attempt == retries - 1:
                raise
            time.sleep(2 ** attempt)


def load_catchment_rings(path: Path):
    if not path.exists():
        return []
    raw = json.loads(path.read_text(encoding="utf-8"))
    rings = []

    def extract_rings(geom):
        if not geom:
            return
        gtype = geom.get("type")
        coords = geom.get("coordinates")
        if gtype == "Polygon" and coords:
            rings.append(coords[0])
        elif gtype == "MultiPolygon" and coords:
            for poly in coords:
                if poly:
                    rings.append(poly[0])
        elif gtype == "Feature":
            extract_rings(geom.get("geometry"))
        elif gtype == "FeatureCollection":
            for feat in geom.get("features", []):
                extract_rings(feat.get("geometry"))

    extract_rings(raw)
    return rings


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def point_in_ring(lat: float, lon: float, ring) -> bool:
    inside = False
    n = len(ring)
    if n < 3:
        return False
    j = n - 1
    for i in range(n):
        xi, yi = ring[i][0], ring[i][1]
        xj, yj = ring[j][0], ring[j][1]
        intersect = ((yi > lat) != (yj > lat)) and (
            lon < (xj - xi) * (lat - yi) / ((yj - yi) or 1e-12) + xi
        )
        if intersect:
            inside = not inside
        j = i
    return inside


def distance_to_catchment_m(lat: float, lon: float, rings) -> float:
    if not rings:
        return 0.0
    for ring in rings:
        if point_in_ring(lat, lon, ring):
            return 0.0
    best = float("inf")
    for ring in rings:
        for pt in ring:
            d = haversine_m(lat, lon, pt[1], pt[0])
            if d < best:
                best = d
    return best


def normalize_id(uri_or_id: str) -> str:
    return uri_or_id.rstrip("/").split("/")[-1]


def build_stations(rings):
    """Fetch stations from Flood Monitoring + Hydrology APIs and filter to catchment."""
    stations_by_ref = {}

    for query in [
        f"{FM_API_BASE}/id/stations?lat={CENTRE_LAT}&long={CENTRE_LON}&dist={SEARCH_KM}&_limit=3000",
        f"{FM_API_BASE}/id/stations?parameter=rainfall&lat={CENTRE_LAT}&long={CENTRE_LON}&dist={SEARCH_KM}&_limit=3000",
    ]:
        data = http_get_json(query)
        for item in data.get("items", []):
            lat = item.get("lat")
            lon = item.get("long")
            if lat is None or lon is None:
                continue
            dist_m = distance_to_catchment_m(float(lat), float(lon), rings)
            if rings and dist_m > MARGIN_M:
                continue

            ref = str(
                item.get("notation")
                or item.get("stationReference")
                or normalize_id(item.get("@id", ""))
            )
            if not ref:
                continue

            measures = item.get("measures", [])
            if isinstance(measures, dict):
                measures = [measures]
            m_ids = [normalize_id(m.get("@id", "")) for m in measures if m.get("@id")]

            entry = stations_by_ref.setdefault(
                ref,
                {
                    "ref": ref,
                    "label": item.get("label", ref),
                    "river": item.get("riverName", ""),
                    "catchment": item.get("catchmentName", ""),
                    "lat": float(lat),
                    "lon": float(lon),
                    "edge_m": round(dist_m, 1),
                    "fm_measures": [],
                    "hydro_measures": [],
                },
            )
            for mid in m_ids:
                if mid and mid not in entry["fm_measures"]:
                    entry["fm_measures"].append(mid)

    hydro_url = (
        f"{HYDRO_API_BASE}/id/stations?lat={CENTRE_LAT}&long={CENTRE_LON}"
        f"&dist={SEARCH_KM}&_limit=3000"
    )
    hydro_data = http_get_json(hydro_url)
    for item in hydro_data.get("items", []):
        lat = item.get("lat")
        lon = item.get("long")
        if lat is None or lon is None:
            continue
        dist_m = distance_to_catchment_m(float(lat), float(lon), rings)
        if rings and dist_m > MARGIN_M:
            continue

        ref = str(item.get("notation") or normalize_id(item.get("@id", "")))
        if not ref:
            continue

        measures = item.get("measures", [])
        if isinstance(measures, dict):
            measures = [measures]
        h_ids = [normalize_id(m.get("@id", "")) for m in measures if m.get("@id")]

        entry = stations_by_ref.setdefault(
            ref,
            {
                "ref": ref,
                "label": item.get("label", ref),
                "river": item.get("riverName", ""),
                "catchment": item.get("catchmentName", ""),
                "lat": float(lat),
                "lon": float(lon),
                "edge_m": round(dist_m, 1),
                "fm_measures": [],
                "hydro_measures": [],
            },
        )
        for hid in h_ids:
            if hid and hid not in entry["hydro_measures"]:
                entry["hydro_measures"].append(hid)

    stations = sorted(stations_by_ref.values(), key=lambda s: s["label"].lower())
    STATIONS_FILE.write_text(json.dumps(stations, indent=2), encoding="utf-8")
    return stations


def write_csv_atomic(out_path: Path, rows):
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_suffix(".csv.tmp")
    rows_sorted = sorted(rows, key=lambda r: (r[0], r[1]))
    with tmp_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(["dateTime", "measure", "value"])
        writer.writerows(rows_sorted)
    os.replace(tmp_path, out_path)


def fetch_recent_archive_day(day: date, target_measures: set):
    url = f"{FM_ARCHIVE_BASE}/readings-{day.isoformat()}.csv"
    text = http_get_text(url)
    reader = csv.DictReader(text.splitlines())
    rows = []
    for r in reader:
        dt = (r.get("dateTime") or "").strip()
        m_raw = (r.get("measure") or "").strip()
        val = (r.get("value") or "").strip()
        if not dt or not m_raw or val == "":
            continue
        m_id = normalize_id(m_raw)
        if target_measures and m_id not in target_measures:
            continue
        rows.append((dt, m_id, val))
    return rows


def fetch_hydrology_day(day: date, hydro_measures):
    day_str = day.isoformat()
    rows = []
    for m_id in hydro_measures:
        qs = urlencode({"date": day_str, "_limit": 2000})
        url = f"{HYDRO_API_BASE}/id/measures/{m_id}/readings?{qs}"
        try:
            payload = http_get_json(url)
        except HTTPError as e:
            if e.code == 404:
                continue
            raise
        for item in payload.get("items", []):
            dt = item.get("dateTime") or item.get("date")
            val = item.get("value")
            if dt is not None and val is not None:
                rows.append((str(dt), m_id, str(val)))
    return rows


def clean_stale_404s_and_empty_csvs(unavail: set, today: date):
    cutoff = today - timedelta(days=RECENT_ARCHIVE_DAYS)
    for d_str in list(unavail):
        try:
            d = date.fromisoformat(d_str)
            if d < cutoff:
                unavail.remove(d_str)
        except ValueError:
            unavail.remove(d_str)

    if DAILY.exists():
        for csv_file in DAILY.glob("*.csv"):
            try:
                lines = csv_file.read_text(encoding="utf-8").splitlines()
                if len(lines) <= 1:
                    csv_file.unlink()
            except OSError:
                pass


def main():
    days_back, max_minutes = parse_cli_args(sys.argv[1:])
    deadline = time.monotonic() + max_minutes * 60

    DATA.mkdir(parents=True, exist_ok=True)
    DAILY.mkdir(parents=True, exist_ok=True)

    today = datetime.now(timezone.utc).date()
    newest = today - timedelta(days=1)
    oldest = today - timedelta(days=max(1, days_back))

    unavail = set()
    if UNAVAIL_FILE.exists():
        try:
            unavail = set(json.loads(UNAVAIL_FILE.read_text(encoding="utf-8")))
        except json.JSONDecodeError:
            unavail = set()

    clean_stale_404s_and_empty_csvs(unavail, today)

    rings = load_catchment_rings(CATCHMENT_FILE)
    stations = build_stations(rings)

    fm_measures = set()
    hydro_measures = []
    for st in stations:
        fm_measures.update(st.get("fm_measures", []))
        for hm in st.get("hydro_measures", []):
            if hm not in hydro_measures:
                hydro_measures.append(hm)

    print(
        f"Stations matched: {len(stations)} | FM measures: {len(fm_measures)} "
        f"| Hydrology measures: {len(hydro_measures)}"
    )
    print(f"Date range: {oldest.isoformat()} to {newest.isoformat()}")

    recent_cutoff = today - timedelta(days=RECENT_ARCHIVE_DAYS)
    cur = oldest
    fetched_count = 0
    skipped_count = 0

    while cur <= newest:
        if time.monotonic() >= deadline:
            print(f"Reached max runtime ({max_minutes}m); saving progress and exiting.")
            break

        d_str = cur.isoformat()
        out_csv = DAILY / f"{d_str}.csv"

        if out_csv.exists() and len(out_csv.read_text(encoding="utf-8").splitlines()) > 1:
            skipped_count += 1
            cur += timedelta(days=1)
            continue

        if d_str in unavail:
            skipped_count += 1
            cur += timedelta(days=1)
            continue

        try:
            if cur >= recent_cutoff:
                rows = fetch_recent_archive_day(cur, fm_measures)
            else:
                rows = fetch_hydrology_day(cur, hydro_measures)

            if rows:
                write_csv_atomic(out_csv, rows)
                fetched_count += 1
                print(f"[{d_str}] saved {len(rows)} rows")
            else:
                if (today - cur).days > 10:
                    unavail.add(d_str)
                print(f"[{d_str}] no data returned")
        except HTTPError as e:
            if e.code == 404:
                if (today - cur).days > 10:
                    unavail.add(d_str)
                print(f"[{d_str}] 404 not found")
            else:
                print(f"[{d_str}] HTTP error {e.code}")
        except Exception as e:
            print(f"[{d_str}] error: {e}")

        cur += timedelta(days=1)

    UNAVAIL_FILE.write_text(json.dumps(sorted(unavail), indent=2), encoding="utf-8")
    print(
        f"Done. Fetched {fetched_count} new day(s), "
        f"skipped {skipped_count} existing/unavailable day(s)."
    )


if __name__ == "__main__":
    main()
