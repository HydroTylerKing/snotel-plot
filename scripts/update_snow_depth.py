#!/usr/bin/env python3
"""Fetch the last 7 days of hourly snow depth for every active SNOTEL site.

Writes a compact JSON file used by map.html. Station times (local standard
time) are shifted to UTC with each station's dataTimeZone, so every series
sits on one shared hourly UTC grid.

Usage: python scripts/update_snow_depth.py [output_path]
Only the Python standard library is needed.
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

API = os.environ.get("AWDB_API", "https://wcc.sc.egov.usda.gov/awdbRestApi/services/v1")
HOURS = 168          # history kept (7 days)
BATCH = 60           # stations per data request
UA = "snotel-plot-map (github.com/HydroTylerKing/snotel-plot)"


def get_json(endpoint: str, params: dict, tries: int = 4):
    url = f"{API}/{endpoint}?{urllib.parse.urlencode(params)}"
    for attempt in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=120) as r:
                return json.load(r)
        except Exception as e:  # noqa: BLE001
            if attempt == tries - 1:
                raise
            wait = 5 * (attempt + 1)
            print(f"  retry {attempt + 1} after error: {e} (waiting {wait}s)", flush=True)
            time.sleep(wait)


def parse_local(s: str) -> datetime | None:
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(s, fmt)
        except (TypeError, ValueError):
            continue
    return None


def main(out_path: str) -> int:
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0, tzinfo=None)
    start = now - timedelta(hours=HOURS)
    n = HOURS + 1

    print("Loading station list…", flush=True)
    raw = get_json("stations", {"stationTriplets": "*:*:SNTL", "activeOnly": "true"})
    print(f"  {len(raw)} stations returned", flush=True)
    stations = []
    for s in raw:
        trip = s.get("stationTriplet") or ""
        # Keep SNOTEL only, even if the service ignores the filter
        if not trip.endswith(":SNTL") or s.get("latitude") is None or s.get("longitude") is None:
            continue
        stations.append({
            "t": s["stationTriplet"],
            "n": s.get("name") or s["stationTriplet"],
            "s": s.get("stateCode") or "",
            "lat": round(float(s["latitude"]), 5),
            "lon": round(float(s["longitude"]), 5),
            "e": round(float(s["elevation"])) if s.get("elevation") is not None else None,
            "tz": float(s.get("dataTimeZone") if s.get("dataTimeZone") is not None else -8.0),
            "d": [None] * n,
        })
    by_trip = {s["t"]: s for s in stations}
    print(f"  {len(stations)} SNOTEL stations", flush=True)

    # Request a little extra on each side in local time; trimmed to the grid below.
    begin_local = (start - timedelta(hours=12)).strftime("%Y-%m-%d %H:%M")
    end_local = (now + timedelta(hours=1)).strftime("%Y-%m-%d %H:%M")

    failed = 0
    for i in range(0, len(stations), BATCH):
        chunk = stations[i:i + BATCH]
        try:
            data = get_json("data", {
                "stationTriplets": ",".join(s["t"] for s in chunk),
                "elements": "SNWD",
                "duration": "HOURLY",
                "beginDate": begin_local,
                "endDate": end_local,
            })
        except Exception as e:  # noqa: BLE001
            failed += len(chunk)
            print(f"  batch {i // BATCH + 1} failed: {e}", flush=True)
            continue
        for st in data or []:
            s = by_trip.get(st.get("stationTriplet"))
            if not s:
                continue
            for el in st.get("data") or []:
                meta = el.get("stationElement") or {}
                if meta.get("elementCode") != "SNWD" or meta.get("ordinal", 1) != 1:
                    continue
                for v in el.get("values") or []:
                    t = parse_local(v.get("date"))
                    val = v.get("value")
                    if t is None or val is None:
                        continue
                    utc = t - timedelta(hours=s["tz"])  # local standard time -> UTC
                    k = int(round((utc - start).total_seconds() / 3600))
                    if 0 <= k < n:
                        s["d"][k] = round(float(val), 1)
        print(f"  batch {i // BATCH + 1}/{-(-len(stations) // BATCH)} done", flush=True)

    with_data = [s for s in stations if any(v is not None for v in s["d"])]
    for s in with_data:
        del s["tz"]
        s["d"] = [int(v) if v is not None and float(v).is_integer() else v for v in s["d"]]

    out = {
        "generated": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "start": start.strftime("%Y-%m-%dT%H:00:00Z"),
        "step_hours": 1,
        "hours": n,
        "units": "in",
        "stations": with_data,
    }
    path = Path(out_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(out, separators=(",", ":")))
    print(f"Wrote {path} with {len(with_data)} stations ({path.stat().st_size / 1024:.0f} KB); "
          f"{failed} stations in failed batches", flush=True)
    # Fail the job only if nothing usable came back, so a partial outage still publishes.
    return 0 if with_data else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "data/snow_depth.json"))
