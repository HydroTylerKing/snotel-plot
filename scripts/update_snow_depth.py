#!/usr/bin/env python3
"""Build the site's SNOTEL data files from the NRCS AWDB REST API.

Writes, under the output folder (default: data/):
  stations.json         every active SNOTEL site (name, state, location, elevation)
  snow_depth.json       last 7 days of hourly snow depth for all sites on one UTC grid (map.html)
  sites/<num>_<ST>.json per-site hourly (last 31 days) and daily (last 400 days) snow depth,
                        SWE and air temperature, in station local standard time (index.html)

Usage: python scripts/update_snow_depth.py [output_folder]
Only the Python standard library is needed.
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

API = os.environ.get("AWDB_API", "https://wcc.sc.egov.usda.gov/awdbRestApi/services/v1")
MAP_HOURS = 168       # map history (7 days)
HOURLY_DAYS = 31      # per-site hourly history
DAILY_DAYS = 400      # per-site daily history
BATCH = 40            # stations per data request
WORKERS = 4           # parallel requests (kept small to be polite to NRCS)
UA = "snotel-plot (github.com/HydroTylerKing/snotel-plot)"


def get_json(endpoint: str, params: dict, tries: int = 4):
    url = f"{API}/{endpoint}?{urllib.parse.urlencode(params)}"
    for attempt in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=180) as r:
                return json.load(r)
        except Exception as e:  # noqa: BLE001
            if attempt == tries - 1:
                raise
            wait = 5 * (attempt + 1)
            print(f"  retry {attempt + 1} after error: {e} (waiting {wait}s)", flush=True)
            time.sleep(wait)


def parse_local(s):
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(s, fmt)
        except (TypeError, ValueError):
            continue
    return None


def compact(v):
    if v is None:
        return None
    v = round(float(v), 1)
    return int(v) if v.is_integer() else v


def fetch_elements(stations, elements, duration, begin, end, label):
    """Return {triplet: {element: {local_datetime: value}}}."""
    chunks = [stations[i:i + BATCH] for i in range(0, len(stations), BATCH)]
    out, failed = {}, 0

    def one(chunk):
        return get_json("data", {
            "stationTriplets": ",".join(s["t"] for s in chunk),
            "elements": ",".join(elements),
            "duration": duration,
            "beginDate": begin,
            "endDate": end,
        })

    with ThreadPoolExecutor(WORKERS) as pool:
        futures = [(c, pool.submit(one, c)) for c in chunks]
        for n, (chunk, fut) in enumerate(futures, 1):
            try:
                data = fut.result()
            except Exception as e:  # noqa: BLE001
                failed += len(chunk)
                print(f"  {label} batch {n} failed: {e}", flush=True)
                continue
            for st in data or []:
                trip = st.get("stationTriplet")
                for el in st.get("data") or []:
                    meta = el.get("stationElement") or {}
                    code = meta.get("elementCode")
                    if code not in elements or meta.get("ordinal", 1) != 1:
                        continue
                    series = out.setdefault(trip, {}).setdefault(code, {})
                    for v in el.get("values") or []:
                        t = parse_local(v.get("date"))
                        if t is not None and v.get("value") is not None and t not in series:
                            series[t] = v["value"]
    print(f"  {label}: {len(chunks)} requests, {len(out)} sites with data, {failed} sites in failed requests", flush=True)
    return out


def main(out_dir: str) -> int:
    out = Path(out_dir)
    (out / "sites").mkdir(parents=True, exist_ok=True)
    utc_now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0, tzinfo=None)
    generated = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    print("Loading station list…", flush=True)
    raw = get_json("stations", {"stationTriplets": "*:*:SNTL", "activeOnly": "true"})
    print(f"  {len(raw)} stations returned", flush=True)
    stations = []
    for s in raw:
        trip = s.get("stationTriplet") or ""
        if not trip.endswith(":SNTL") or s.get("latitude") is None or s.get("longitude") is None:
            continue  # SNOTEL only, even if the service ignores the filter
        stations.append({
            "t": trip,
            "n": s.get("name") or trip,
            "s": s.get("stateCode") or "",
            "lat": round(float(s["latitude"]), 5),
            "lon": round(float(s["longitude"]), 5),
            "e": round(float(s["elevation"])) if s.get("elevation") is not None else None,
            "tz": float(s["dataTimeZone"]) if s.get("dataTimeZone") is not None else -8.0,
        })
    stations.sort(key=lambda s: (s["s"], s["n"]))
    print(f"  {len(stations)} SNOTEL stations", flush=True)
    if not stations:
        return 1

    # Ranges are interpreted in each station's local standard time; pad generously.
    h_begin = (utc_now - timedelta(days=HOURLY_DAYS, hours=12)).strftime("%Y-%m-%d %H:%M")
    h_end = (utc_now + timedelta(hours=1)).strftime("%Y-%m-%d %H:%M")
    today = utc_now.date()
    d_begin = (today - timedelta(days=DAILY_DAYS)).strftime("%Y-%m-%d")
    d_end = today.strftime("%Y-%m-%d")

    hourly = fetch_elements(stations, ["SNWD", "WTEQ", "TOBS"], "HOURLY", h_begin, h_end, "hourly")
    daily = fetch_elements(stations, ["SNWD", "WTEQ", "TAVG"], "DAILY", d_begin, d_end, "daily")

    map_start = utc_now - timedelta(hours=MAP_HOURS)
    map_n = MAP_HOURS + 1
    map_rows, n_sites = [], 0
    h_len = HOURLY_DAYS * 24 + 1

    for s in stations:
        hv, dv = hourly.get(s["t"], {}), daily.get(s["t"], {})
        site = {"t": s["t"], "n": s["n"], "s": s["s"], "tz": s["tz"], "generated": generated}

        # Hourly, on the station's local standard-time grid ending at its current hour
        local_end = utc_now + timedelta(hours=s["tz"])
        h0 = local_end - timedelta(hours=h_len - 1)
        grid = {k: [None] * h_len for k in ("d", "w", "a")}
        for key, code in (("d", "SNWD"), ("w", "WTEQ"), ("a", "TOBS")):
            for t, v in hv.get(code, {}).items():
                k = int(round((t - h0).total_seconds() / 3600))
                if 0 <= k < h_len:
                    grid[key][k] = compact(v)
        if any(v is not None for arr in grid.values() for v in arr):
            site["hourly"] = {"start": h0.strftime("%Y-%m-%d %H:%M"), **grid}

        # Daily
        d0 = today - timedelta(days=DAILY_DAYS)
        d_len = DAILY_DAYS + 1
        dgrid = {k: [None] * d_len for k in ("d", "w", "a")}
        for key, code in (("d", "SNWD"), ("w", "WTEQ"), ("a", "TAVG")):
            for t, v in dv.get(code, {}).items():
                k = (t.date() - d0).days
                if 0 <= k < d_len:
                    dgrid[key][k] = compact(v)
        if any(v is not None for arr in dgrid.values() for v in arr):
            site["daily"] = {"start": d0.strftime("%Y-%m-%d"), **dgrid}

        if "hourly" in site or "daily" in site:
            n_sites += 1
            num, st = s["t"].split(":")[:2]
            (out / "sites" / f"{num}_{st}.json").write_text(json.dumps(site, separators=(",", ":")))

        # Map: hourly snow depth shifted to UTC
        md = [None] * map_n
        for t, v in hv.get("SNWD", {}).items():
            k = int(round(((t - timedelta(hours=s["tz"])) - map_start).total_seconds() / 3600))
            if 0 <= k < map_n:
                md[k] = compact(v)
        if any(v is not None for v in md):
            map_rows.append({k: s[k] for k in ("t", "n", "s", "lat", "lon", "e", "tz")} | {"d": md})

    (out / "stations.json").write_text(json.dumps(
        {"generated": generated,
         "stations": [{k: s[k] for k in ("t", "n", "s", "lat", "lon", "e")} for s in stations]},
        separators=(",", ":")))
    (out / "snow_depth.json").write_text(json.dumps(
        {"generated": generated, "start": map_start.strftime("%Y-%m-%dT%H:00:00Z"), "step_hours": 1,
         "hours": map_n, "units": "in", "stations": map_rows},
        separators=(",", ":")))

    size = sum(p.stat().st_size for p in (out / "sites").glob("*.json")) / 1e6
    print(f"Wrote stations.json ({len(stations)}), snow_depth.json ({len(map_rows)} sites), "
          f"{n_sites} site files ({size:.1f} MB)", flush=True)
    return 0 if map_rows or n_sites else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "data"))
