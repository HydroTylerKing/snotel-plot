#!/usr/bin/env python3
"""Build the site's SNOTEL data files from the NRCS AWDB REST API.

Writes, under the output folder (default: data/):
  stations.json         every active SNOTEL site (name, state, location, elevation)
  snow_depth.json       last 7 days of hourly snow depth for all sites on one UTC grid (map.html)
  sites/<num>_<ST>.json per-site hourly (last 31 days) and daily (last 400 days) snow depth,
                        SWE, air temperature and, where measured, wind speed (mph) and direction
                        (degrees, the direction the wind blows from), and for sites without snow
                        depth, precipitation accumulation (inches), in station local standard time

Optional Synoptic Data sites: when the SYNOPTIC_TOKEN environment variable is set (a GitHub
secret), the job also adds Synoptic stations that report snow depth: the IDs in SYNOPTIC_STIDS
plus every active non-SNOTEL station with snow depth in SYNOPTIC_STATES (comma-separated). They get 31 days of hourly data (daily
values are averaged from it). The token is never printed.

Usage: python scripts/update_snow_depth.py [output_folder]
Only the Python standard library is needed.
"""

from __future__ import annotations

import gzip
import json
import math
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path as _P

sys.path.insert(0, str(_P(__file__).resolve().parent))
import stability  # noqa: E402  experimental weather-based stability index (same rules as plot.html)
import world  # noqa: E402  snow stations outside the US (Switzerland, Austria, Canada, Japan, Spain, NOAA GHCN)
from datetime import datetime, timedelta, timezone
from pathlib import Path

API = os.environ.get("AWDB_API", "https://wcc.sc.egov.usda.gov/awdbRestApi/services/v1")
MAP_HOURS = 168       # map history (7 days)
HOURLY_DAYS = 31      # per-site hourly history
DAILY_DAYS = 400      # per-site daily history
BATCH = 40            # stations per data request
WORKERS = 4           # parallel requests (kept small to be polite to NRCS)
UA = "snotel-plot (github.com/HydroTylerKing/snotel-plot)"

# Between runs the job keeps what it already downloaded (GitHub Actions cache), so each run only
# asks for recent data: 3 days hourly, 10 days daily, 7 days Synoptic. Once a week (or with no
# cache) it re-downloads everything, which also picks up corrections to older data.
CACHE_DIR = Path(os.environ.get("DATA_CACHE", ".cache"))
FULL_REFRESH_DAYS = 7
EPOCH = datetime(2000, 1, 1)

SYN_API = os.environ.get("SYNOPTIC_API", "https://api.synopticdata.com/v2")
SYN_TOKEN = os.environ.get("SYNOPTIC_TOKEN", "").strip()
SYN_STIDS = [x.strip() for x in os.environ.get("SYNOPTIC_STIDS", "BSU01,MRKI1,BSU04").split(",") if x.strip()]
SYN_STATES = os.environ.get("SYNOPTIC_STATES", "ID")
SYN_SNOTEL_NETWORK = "25"   # Synoptic's network ID for NRCS SNOTEL (already on the map from NRCS)
SYN_BATCH = 20
# Synoptic is asked at most every 2 hours (about 100 requests each time); in between, and when a
# request fails, the map keeps the cached Synoptic sites.
SYN_EVERY_H = float(os.environ.get("SYN_EVERY_H", "2"))


# Modeled wind (Open-Meteo forecast API, free for non-commercial use, CC BY 4.0): 80-m wind speed and
# direction at each site with at least 10 cm of snow, for the wind red flag and loaded aspects. Fetched
# every WIND_EVERY_H hours with the next 24 h of model forecast, which stands in for the hours until the
# next fetch; kept in the cache between runs. Sized to stay well inside Open-Meteo's free limits
# (600 calls/min, 10,000/day): ~1,100 sites x 4 fetches a day, 14 days of history on the weekly refresh.
OM_API = os.environ.get("OPEN_METEO_API", "https://api.open-meteo.com/v1")
WIND_EVERY_H = 6
WIND_FULL_DAYS = 14
OM_BATCH = 100
OM_PAUSE_S = float(os.environ.get("OM_PAUSE_S", "8"))
OM_BUDGET_S = float(os.environ.get("OM_BUDGET_S", "180"))      # never let model wind hold up the data job for more than ~3 minutes


def fetch_model_wind(sites, utc_now, oldest):
    """sites: [{"t","lat","lon","e"(ft)}]. Returns {trip: {"MU": {utc datetime: m/s}, "MD": {...: deg}}}
    from the cache, refreshed when it is WIND_EVERY_H hours old (31 days on the weekly full refresh)."""
    cached, full_at = load_cache("model_wind", 1)
    meta_f = CACHE_DIR / "model_wind_meta.json"
    try:
        fetched = {t: datetime.fromisoformat(v) for t, v in json.loads(meta_f.read_text()).get("sites", {}).items()}
    except Exception:  # noqa: BLE001
        fetched = {}
    cached = cached or {}
    want = [s for s in sites if s.get("lat") is not None and s.get("lon") is not None]
    full = full_at is None or utc_now - full_at > timedelta(days=FULL_REFRESH_DAYS)
    if full:
        fetched = {}
    # Each run refreshes the sites whose wind is oldest (never-fetched first), as many as the budget allows
    due = [s for s in want if s["t"] not in cached or s["t"] not in fetched
           or utc_now - fetched[s["t"]] >= timedelta(hours=WIND_EVERY_H)]
    if not due:
        print(f"Model wind: cache is current for all {len(want)} sites", flush=True)
        return merge_series(cached, {}, oldest)
    due.sort(key=lambda s: (s["t"] in cached, fetched.get(s["t"], EPOCH)))
    new_sites = [s for s in due if s["t"] not in cached]
    old_sites = [s for s in due if s["t"] in cached]
    # Never-seen sites need history (14 days); the rest only the last 2 days. Ask for them separately.
    todo = new_sites + old_sites
    past_of = lambda s: WIND_FULL_DAYS if (full or s["t"] not in cached) else 2
    new, failed, t_start, stop = {}, 0, time.monotonic(), None
    batches = [b for grp in (new_sites, old_sites) for b in (grp[i:i + OM_BATCH] for i in range(0, len(grp), OM_BATCH))]
    for i, batch in enumerate(batches):
        if stop or time.monotonic() - t_start > OM_BUDGET_S:
            failed += len(batch)
            stop = stop or "time budget used up"
            continue
        past = past_of(batch[0])
        q = {"latitude": ",".join(f"{s['lat']:.4f}" for s in batch),
             "longitude": ",".join(f"{s['lon']:.4f}" for s in batch),
             "elevation": ",".join(str(round(s["e"] * 0.3048)) if s.get("e") is not None else "nan" for s in batch),
             "hourly": "wind_speed_80m,wind_direction_80m", "wind_speed_unit": "ms", "timezone": "GMT",
             "past_days": past, "forecast_days": 1}
        url = f"{OM_API}/forecast?{urllib.parse.urlencode(q)}"
        res = None
        if i:
            time.sleep(OM_PAUSE_S)                 # stay under the per-minute limit
        for k in range(2):
            try:
                with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": UA}), timeout=60) as r:
                    res = json.load(r)
                break
            except Exception as e:  # noqa: BLE001
                err = e
                if "429" in str(e):        # rate limited: stop asking this run; cached wind is kept
                    stop = "rate limited (HTTP 429)"
                    break
                time.sleep(5 * (k + 1))
        if res is None:
            failed += len(batch)
            print(f"Model wind: batch {i + 1} failed ({err}); keeping cached wind", flush=True)
            if stop:
                print(f"Model wind: {stop}; remaining sites keep cached wind and are retried next run", flush=True)
            continue
        if isinstance(res, dict):
            res = [res]
        for s, x in zip(batch, res):
            h = x.get("hourly") or {}
            mu, md = {}, {}
            for t, u, d in zip(h.get("time", []), h.get("wind_speed_80m", []), h.get("wind_direction_80m", [])):
                tt = datetime.fromisoformat(t)
                if tt > utc_now + timedelta(hours=24):
                    continue
                if u is not None:
                    mu[tt] = round(u, 1)
                if d is not None:
                    md[tt] = round(d)
            if mu:
                new[s["t"]] = {"MU": mu, "MD": md}
                fetched[s["t"]] = utc_now
    merged = merge_series({} if full else cached, new, oldest)
    if failed and full:
        merged = merge_series(cached, merged, oldest)
    try:
        save_cache("model_wind", merged, utc_now if full else (full_at or utc_now), 1)
        meta_f.write_text(json.dumps({"sites": {t: v.isoformat() for t, v in fetched.items() if t in merged}}))
    except Exception as e:  # noqa: BLE001
        print(f"Cache: could not save model wind: {e}", flush=True)
    print(f"Model wind: {len(new)} of {len(due)} due sites refreshed from Open-Meteo ({len(want)} sites in all)"
          + (f"; {failed} left for the next run ({stop})" if failed else ""), flush=True)
    return merged


# NRCS request patience: generous for the weekly full download; short for incremental runs,
# where a failed site simply keeps its cached data (set in main()).
NRCS_TIMEOUT, NRCS_TRIES = 180, 4


def get_json(endpoint: str, params: dict, tries: int | None = None):
    url = f"{API}/{endpoint}?{urllib.parse.urlencode(params)}"
    tries = tries or NRCS_TRIES
    for attempt in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=NRCS_TIMEOUT) as r:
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


def fetch_elements(stations, elements, duration, begin, end, label, budget_s=None):
    """Return {triplet: {element: {local_datetime: value}}}. Requests not started within
    budget_s seconds are skipped (those sites keep their cached data)."""
    chunks = [stations[i:i + BATCH] for i in range(0, len(stations), BATCH)]
    out, failed = {}, 0
    deadline = time.time() + budget_s if budget_s else None

    def one(chunk):
        if deadline and time.time() > deadline:
            raise TimeoutError("time budget used up; keeping cached data")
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


def load_cache(name, step_hours):
    """Return (series {trip: {code: {datetime: value}}}, full_at datetime) or (None, None)."""
    try:
        raw = json.loads(gzip.decompress((CACHE_DIR / f"{name}.json.gz").read_bytes()))
    except Exception:  # noqa: BLE001
        return None, None
    step = timedelta(hours=step_hours)
    data = {trip: {code: {EPOCH + int(k) * step: v for k, v in vals.items()} for code, vals in codes.items()}
            for trip, codes in raw.get("data", {}).items()}
    return data, datetime.fromisoformat(raw["full_at"])


def save_cache(name, data, full_at, step_hours):
    step = step_hours * 3600
    out = {trip: {code: {str(int((t - EPOCH).total_seconds() // step)): v for t, v in vals.items()}
                  for code, vals in codes.items() if vals} for trip, codes in data.items()}
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    (CACHE_DIR / f"{name}.json.gz").write_bytes(gzip.compress(json.dumps(
        {"full_at": full_at.isoformat(), "data": out}, separators=(",", ":")).encode(), 6))


def merge_series(old, new, oldest):
    """New values win; anything older than `oldest` is dropped."""
    merged = {}
    for trip in set(old) | set(new):
        codes = {}
        for code in set(old.get(trip, {})) | set(new.get(trip, {})):
            vals = {t: v for t, v in (old.get(trip, {}).get(code) or {}).items() if t >= oldest}
            vals.update({t: v for t, v in (new.get(trip, {}).get(code) or {}).items() if t >= oldest})
            if vals:
                codes[code] = vals
        if codes:
            merged[trip] = codes
    return merged


def syn_get(endpoint: str, params: dict, tries: int = 3):
    """Synoptic request; the token is added here and scrubbed from any error text."""
    url = f"{SYN_API}/{endpoint}?{urllib.parse.urlencode({**params, 'token': SYN_TOKEN})}"
    for attempt in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=180) as r:
                    j = json.load(r)
            except urllib.error.HTTPError as he:
                # keep Synoptic's own explanation (e.g. an expired account or a usage limit)
                raw = he.read().decode("utf-8", "replace")
                try:
                    body = json.loads(raw)
                    why = (body.get("SUMMARY") or {}).get("RESPONSE_MESSAGE") or str(body)[:300]
                except Exception:  # noqa: BLE001
                    why = " ".join(raw.split())[:300]
                why = why.replace(SYN_TOKEN, "***") if SYN_TOKEN else why
                if he.code in (401, 403):
                    raise RuntimeError(f"{he}: {why}" if why else str(he)) from None
                raise RuntimeError(f"{he}: {why}" if why else str(he)) from None
            code = (j.get("SUMMARY") or {}).get("RESPONSE_CODE")
            if code not in (1, 2):   # 2 = no stations matched
                raise RuntimeError(f"Synoptic response {code}: {(j.get('SUMMARY') or {}).get('RESPONSE_MESSAGE')}")
            return j
        except Exception as e:  # noqa: BLE001
            msg = str(e).replace(SYN_TOKEN, "***") if SYN_TOKEN else str(e)
            if attempt == tries - 1 or "HTTP Error 401" in msg or "HTTP Error 403" in msg:
                raise RuntimeError(msg) from None
            print(f"  Synoptic retry {attempt + 1}: {msg}", flush=True)
            time.sleep(5 * (attempt + 1))


def std_offset_hours(tzname: str) -> float:
    """Standard-time UTC offset for an IANA zone (what NRCS-style local standard time uses)."""
    try:
        from zoneinfo import ZoneInfo
        jan = datetime(2026, 1, 15, 12, tzinfo=ZoneInfo(tzname)).utcoffset()
        jul = datetime(2026, 7, 15, 12, tzinfo=ZoneInfo(tzname)).utcoffset()
        return min(jan, jul).total_seconds() / 3600
    except Exception:  # noqa: BLE001
        return -7.0


def to_inches(v, unit):
    u = (unit or "").lower()
    if "milli" in u or u == "mm":
        return v / 25.4
    if "centi" in u or u == "cm":
        return v / 2.54
    if u in ("m", "meters", "metres") or u.startswith("meter"):
        return v / 0.0254
    return v   # inches


def to_mph(v, unit):
    u = (unit or "").lower().replace(" ", "")
    if "knot" in u or u in ("kt", "kts"):
        return v * 1.15078
    if u in ("m/s", "meters/second", "meterspersecond") or "m/s" in u:
        return v * 2.23694
    if "km" in u:
        return v * 0.621371
    return v   # mph


def to_fahrenheit(v, unit):
    u = (unit or "").lower()
    return v * 9 / 5 + 32 if u.startswith("c") else v


def fetch_synoptic(utc_now, hourly_days):
    """Return (stations, hourly) in the same shapes the NRCS code uses; empty if no token."""
    if not SYN_TOKEN:
        print("Synoptic: no SYNOPTIC_TOKEN set, skipping Synoptic sites", flush=True)
        return [], {}
    meta = {}
    try:
        for params in ({"state": SYN_STATES, "vars": "snow_depth", "status": "active", "network": "!" + SYN_SNOTEL_NETWORK},
                       {"stid": ",".join(SYN_STIDS)}):
            for st in syn_get("stations/metadata", params).get("STATION") or []:
                if str(st.get("MNET_ID")) == SYN_SNOTEL_NETWORK and st.get("STID") not in SYN_STIDS:
                    continue
                if st.get("LATITUDE") in (None, "") or st.get("LONGITUDE") in (None, ""):
                    continue
                meta[st["STID"]] = st
    except Exception as e:  # noqa: BLE001
        print(f"Synoptic: station list failed: {e}", flush=True)
        hint = (" The token was rejected: make sure the secret holds a token (not the API key) and that "
                "your Synoptic account has Weather API access.") if "401" in str(e) or "-1" in str(e) else ""
        print(f"::warning title=Synoptic sites skipped::Synoptic request failed ({e}).{hint}", flush=True)
        return [], {}
    print(f"Synoptic: {len(meta)} stations ({', '.join(sorted(meta))[:300]})", flush=True)

    stations, hourly, failed = [], {}, 0
    start = (utc_now - timedelta(days=hourly_days, hours=12)).strftime("%Y%m%d%H%M")
    end = (utc_now + timedelta(hours=1)).strftime("%Y%m%d%H%M")
    ids = sorted(meta)
    for i in range(0, len(ids), SYN_BATCH):   # one request at a time (Open Access allows 1 at once)
        batch = ids[i:i + SYN_BATCH]
        try:
            j = syn_get("stations/timeseries", {"stid": ",".join(batch), "vars": "snow_depth,snow_water_equiv,air_temp,wind_speed,wind_direction,precip_accum",
                                               "start": start, "end": end, "units": "english", "obtimezone": "UTC"})
        except Exception as e:  # noqa: BLE001
            failed += len(batch)
            print(f"Synoptic: timeseries batch {i // SYN_BATCH + 1} failed: {e}", flush=True)
            continue
        if (i // SYN_BATCH + 1) % 10 == 0:
            print(f"Synoptic: {i // SYN_BATCH + 1} of {-(-len(ids) // SYN_BATCH)} requests done", flush=True)
        units = j.get("UNITS") or {}
        for st in j.get("STATION") or []:
            m = meta.get(st.get("STID"), st)
            obs = st.get("OBSERVATIONS") or {}
            times = obs.get("date_time") or []
            tz = std_offset_hours(m.get("TIMEZONE") or st.get("TIMEZONE") or "America/Boise")
            series = {}
            for code, var, conv in (("SNWD", "snow_depth", to_inches), ("WTEQ", "snow_water_equiv", to_inches),
                                    ("TOBS", "air_temp", to_fahrenheit), ("WSPD", "wind_speed", to_mph),
                                    ("WDIR", "wind_direction", lambda v, u: v % 360), ("PREC", "precip_accum", to_inches)):
                key = next((k for k in sorted(obs) if k.startswith(var + "_set_")), None)
                if not key:
                    continue
                best = {}   # local standard hour -> (minutes from the hour, value)
                for ts, v in zip(times, obs[key]):
                    if v is None:
                        continue
                    try:
                        t = datetime.strptime(ts[:16], "%Y-%m-%dT%H:%M")
                    except ValueError:
                        continue
                    local = t + timedelta(hours=tz)
                    hour = (local + timedelta(minutes=30)).replace(minute=0)
                    dist = abs((local - hour).total_seconds())
                    if hour not in best or dist < best[hour][0]:
                        best[hour] = (dist, conv(float(v), units.get(var)))
                series[code] = {h: round(v, 2) for h, (_, v) in best.items()}
            if not any(series.values()):
                continue
            trip = f"{st['STID']}:{(m.get('STATE') or 'ID').upper()}:SYN"
            hourly[trip] = series
            elev = m.get("ELEVATION")
            stations.append({
                "t": trip, "n": (m.get("NAME") or st["STID"]).strip(), "s": (m.get("STATE") or "ID").upper(),
                "lat": round(float(m["LATITUDE"]), 5), "lon": round(float(m["LONGITUDE"]), 5),
                "e": round(float(elev)) if elev not in (None, "") else None, "tz": tz, "src": "syn",
                "net": str(m.get("MNET_ID") or ""),
            })
    # Once-a-day sites (COOP observers and the like): under 4 hourly snow-depth readings per day on average
    for st in stations:
        sd = hourly[st["t"]].get("SNWD") or {}
        if sd:
            days = max(1.0, (max(sd) - min(sd)).total_seconds() / 86400)
            st["daily"] = len(sd) / days < 4
        else:
            st["daily"] = st["t"].upper().startswith("COOP")
    # Merge duplicates: stations within 500 m of each other are one site; keep the one reporting most
    def score(st):
        sr = hourly[st["t"]]
        return (len(sr.get("SNWD") or {}), sum(len(v) for v in sr.values()), st["t"] in [f"{x}:{st['s']}:SYN" for x in SYN_STIDS])
    def close(a, b):
        dy = (a["lat"] - b["lat"]) * 111.0
        dx = (a["lon"] - b["lon"]) * 111.0 * math.cos(math.radians(a["lat"]))
        return dx * dx + dy * dy < 0.25
    keep = []
    for st in sorted(stations, key=score, reverse=True):
        twin = next((k for k in keep if close(k, st)), None)
        if twin is None:
            keep.append(st)
        else:
            print(f"Synoptic: merged duplicate {st['t'].split(':')[0]} ({st['n']}) into {twin['t'].split(':')[0]}", flush=True)
            hourly.pop(st["t"], None)
    stations = keep
    print(f"Synoptic: {len(stations)} stations with snow depth, SWE or temperature data "
          f"({sum(1 for x in stations if x.get('daily'))} read about once a day); {failed} in failed requests", flush=True)
    if failed:
        print(f"::warning title=Some Synoptic sites skipped::{failed} Synoptic stations were in failed requests this run.", flush=True)
    return stations, hourly


def daily_from_hourly(series):
    """Daily means (local standard days) from hourly values, keyed like NRCS daily data."""
    out = {}
    for code, dcode in (("SNWD", "SNWD"), ("WTEQ", "WTEQ"), ("TOBS", "TAVG")):
        days = {}
        for t, v in (series.get(code) or {}).items():
            days.setdefault(t.replace(hour=0, minute=0), []).append(v)
        out[dcode] = {d: sum(vs) / len(vs) for d, vs in days.items() if len(vs) >= 12}
    spd, wdir = series.get("WSPD") or {}, series.get("WDIR") or {}
    sp_days, dir_days = {}, {}
    for t, v in spd.items():
        sp_days.setdefault(t.replace(hour=0, minute=0), []).append(v)
    for t, d in wdir.items():
        w = spd.get(t, 1.0) or 0.0          # weight by speed so calm hours don't swing the average
        dir_days.setdefault(t.replace(hour=0, minute=0), []).append((math.sin(math.radians(d)) * w, math.cos(math.radians(d)) * w))
    pr = series.get("PREC") or {}
    last = {}
    for t in sorted(pr):
        last[t.replace(hour=0, minute=0)] = pr[t]
    out["PREC"] = last
    out["WSPDV"] = {d: sum(vs) / len(vs) for d, vs in sp_days.items() if len(vs) >= 12}
    out["WDIRV"] = {d: math.degrees(math.atan2(sum(a for a, _ in vs), sum(b for _, b in vs))) % 360
                    for d, vs in dir_days.items() if len(vs) >= 12 and any(a or b for a, b in vs)}
    return out


def main(out_dir: str) -> int:
    out = Path(out_dir)
    (out / "sites").mkdir(parents=True, exist_ok=True)
    utc_now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0, tzinfo=None)
    generated = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    # Decide full vs incremental first: incremental runs reuse the cached station list
    c_hourly, full_h = load_cache("nrcs_hourly", 1)
    c_daily, full_d = load_cache("nrcs_daily", 24)
    c_syn, full_s = load_cache("syn_hourly", 1)
    full = (c_hourly is None or c_daily is None or full_h is None
            or utc_now - full_h > timedelta(days=FULL_REFRESH_DAYS))
    raw = None
    if not full:
        try:
            raw = json.loads(gzip.decompress((CACHE_DIR / "nrcs_stations_v3.json.gz").read_bytes()))
            print(f"Station list: {len(raw)} stations from cache", flush=True)
        except Exception:  # noqa: BLE001
            raw = None
    if raw is None:
        print("Loading station list…", flush=True)
        raw = get_json("stations", {"stationTriplets": "*:*:SNTL,*:*:SNTLT", "activeOnly": "true"})
        try:   # NRCS SCAN soil-climate stations that also measure snow depth
            raw += get_json("stations", {"stationTriplets": "*:*:SCAN", "activeOnly": "true", "elements": "SNWD"})
        except Exception as e:  # noqa: BLE001
            print(f"  SCAN station list failed: {e}", flush=True)
        print(f"  {len(raw)} stations returned", flush=True)
        try:
            CACHE_DIR.mkdir(parents=True, exist_ok=True)
            keep = ("stationTriplet", "name", "stateCode", "elevation", "latitude", "longitude", "dataTimeZone")
            (CACHE_DIR / "nrcs_stations_v3.json.gz").write_bytes(gzip.compress(json.dumps(
                [{k: st.get(k) for k in keep} for st in raw]).encode()))
        except Exception as e:  # noqa: BLE001
            print(f"Cache: could not save station list: {e}", flush=True)
    stations = []
    for s in raw:
        trip = s.get("stationTriplet") or ""
        if not trip.endswith((":SNTL", ":SNTLT", ":SCAN")) or s.get("latitude") is None or s.get("longitude") is None:
            continue  # SNOTEL and SNOTEL Lite only, even if the service ignores the filter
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
    print(f"  {len(stations)} SNOTEL stations ({sum(s['t'].endswith(':SNTLT') for s in stations)} SNOTEL Lite, {sum(s['t'].endswith(':SCAN') for s in stations)} SCAN)", flush=True)
    if not stations:
        return 1

    # Ranges are interpreted in each station's local standard time; pad generously.
    today = utc_now.date()
    print(f"Cache: {'full download' if full else f'incremental (last full download {full_h:%Y-%m-%d %H:%M} UTC)'}", flush=True)
    h_days, d_days = (HOURLY_DAYS, DAILY_DAYS) if full else (3, 10)
    h_begin = (utc_now - timedelta(days=h_days, hours=12)).strftime("%Y-%m-%d %H:%M")
    h_end = (utc_now + timedelta(hours=1)).strftime("%Y-%m-%d %H:%M")
    d_begin = (today - timedelta(days=d_days)).strftime("%Y-%m-%d")
    d_end = today.strftime("%Y-%m-%d")

    global NRCS_TIMEOUT, NRCS_TRIES
    if not full:
        NRCS_TIMEOUT, NRCS_TRIES = 60, 2
    hourly = fetch_elements(stations, ["SNWD", "WTEQ", "TOBS", "WSPDV", "WDIRV", "WSPD", "WDIR", "PREC"], "HOURLY",
                            h_begin, h_end, "hourly", None if full else 360)
    daily = fetch_elements(stations, ["SNWD", "WTEQ", "TAVG", "WSPDV", "WDIRV", "PREC"], "DAILY",
                           d_begin, d_end, "daily", None if full else 240)
    oldest_h = utc_now - timedelta(days=HOURLY_DAYS + 1)
    oldest_d = datetime.combine(today - timedelta(days=DAILY_DAYS + 1), datetime.min.time())
    if not full:
        hourly = merge_series(c_hourly, hourly, oldest_h)
        daily = merge_series(c_daily, daily, oldest_d)
    try:
        save_cache("nrcs_hourly", hourly, utc_now if full else full_h, 1)
        save_cache("nrcs_daily", daily, utc_now if full else full_d, 24)
    except Exception as e:  # noqa: BLE001
        print(f"Cache: could not save NRCS cache: {e}", flush=True)
    # Hourly wind: prefer the hour's average (WSPDV/WDIRV), else the observed value (WSPD/WDIR)
    for sr in hourly.values():
        for avg, obs in (("WSPDV", "WSPD"), ("WDIRV", "WDIR")):
            merged = dict(sr.get(obs) or {})
            merged.update(sr.get(avg) or {})
            if merged:
                sr[obs] = merged

    syn_full = c_syn is None or full_s is None or utc_now - full_s > timedelta(days=FULL_REFRESH_DAYS)
    syn_st_file, syn_last_file = CACHE_DIR / "syn_stations.json", CACHE_DIR / "syn_last_try.txt"
    try:
        syn_last = datetime.strptime(syn_last_file.read_text().strip(), "%Y-%m-%dT%H:%M")
    except Exception:  # noqa: BLE001
        syn_last = None
    # runs started by a push (code or settings changes) always try, so a new token is tested at once
    syn_due = (syn_last is None or os.environ.get("GITHUB_EVENT_NAME") == "push"
               or utc_now - syn_last >= timedelta(hours=SYN_EVERY_H) - timedelta(minutes=10))
    syn_stations, syn_hourly = [], {}
    if SYN_TOKEN and syn_due:
        try:
            CACHE_DIR.mkdir(parents=True, exist_ok=True)
            syn_last_file.write_text(utc_now.strftime("%Y-%m-%dT%H:%M"))   # successful or not, wait 2 h
        except Exception:  # noqa: BLE001
            pass
        # Synoptic: always ask for at least 7 days so sites that report rarely (e.g. once a day) stay listed
        syn_stations, syn_hourly = fetch_synoptic(utc_now, HOURLY_DAYS if syn_full else 7)
    elif SYN_TOKEN:
        print(f"Synoptic: last asked {syn_last:%Y-%m-%d %H:%M} UTC; using cached sites until {SYN_EVERY_H:g} h have passed", flush=True)
    fetched = bool(syn_stations)
    if fetched:
        try:
            syn_st_file.write_text(json.dumps(syn_stations, separators=(",", ":")))
        except Exception as e:  # noqa: BLE001
            print(f"Cache: could not save Synoptic station list: {e}", flush=True)
    elif SYN_TOKEN and c_syn:
        try:
            syn_stations = json.loads(syn_st_file.read_text())
            print(f"Synoptic: showing {len(syn_stations)} cached sites", flush=True)
        except Exception:  # noqa: BLE001
            syn_stations = []
    if SYN_TOKEN:
        # Keep building Synoptic history across runs (the token may only return the last few days)
        all_syn = merge_series({} if (syn_full and fetched) else (c_syn or {}), syn_hourly, oldest_h)
        if fetched:
            try:
                save_cache("syn_hourly", all_syn, utc_now if syn_full else (full_s or utc_now), 1)
            except Exception as e:  # noqa: BLE001
                print(f"Cache: could not save Synoptic cache: {e}", flush=True)
        syn_stations = [st for st in syn_stations if all_syn.get(st["t"])]
        syn_hourly = {st["t"]: all_syn[st["t"]] for st in syn_stations}
    # Where a Synoptic site is the same site as an NRCS one (within 0.75 km and 150 ft of elevation),
    # use the NRCS data source. Nearby sites at different elevations (e.g. BSU03 Clear Creek, 380 ft
    # above Bogus Basin) are kept.
    def near_km(a, b):
        dy = (a["lat"] - b["lat"]) * 111.0
        dx = (a["lon"] - b["lon"]) * 111.0 * math.cos(math.radians(a["lat"]))
        return (dx * dx + dy * dy) ** 0.5
    kept = []
    for st in syn_stations:
        def same_site(n):
            if abs(n["lat"] - st["lat"]) > 0.02 or near_km(n, st) > 0.75:
                return False
            if n.get("e") is None or st.get("e") is None:
                return near_km(n, st) < 0.3
            return abs(n["e"] - st["e"]) <= 150
        twin = next((n for n in stations if same_site(n)), None)
        if twin:
            print(f"Synoptic: {st['t'].split(':')[0]} ({st['n']}) is at NRCS {twin['t']} ({twin['n']}); using NRCS", flush=True)
            syn_hourly.pop(st["t"], None)
        else:
            kept.append(st)
    syn_stations = kept
    stations += syn_stations
    hourly.update(syn_hourly)
    daily.update({t: daily_from_hourly(v) for t, v in syn_hourly.items()})

    # Sites outside the US (each network keeps its own cache and time budget; see scripts/world.py)
    if os.environ.get("WORLD", "1") != "0":
        only = {x.strip().upper() for x in os.environ.get("WORLD_NETS", "").split(",") if x.strip()} or None
        w_stations, w_hourly = world.fetch_all(utc_now, load_cache, save_cache, merge_series, HOURLY_DAYS,
                                               FULL_REFRESH_DAYS, CACHE_DIR, only)
        stations += w_stations
        hourly.update(w_hourly)
        for st in w_stations:
            hv = w_hourly[st["t"]]
            if st.get("daily"):    # read once a day (GHCN): the daily record is that reading
                daily[st["t"]] = {"SNWD": {t.replace(hour=0): v for t, v in (hv.get("SNWD") or {}).items()},
                                  "TAVG": {t.replace(hour=0): v for t, v in (hv.get("TOBS") or {}).items()}}
            else:
                daily[st["t"]] = daily_from_hourly(hv)

    # Sites that can get a red-flag count: hourly snow depth of at least 10 cm (4 in) in the last 7 days
    recent_h = utc_now - timedelta(days=7)
    depth_sites = [s for s in stations if not s.get("daily")
                   and any(v is not None and v >= 4 for t, v in (hourly.get(s["t"], {}).get("SNWD") or {}).items()
                           if t >= recent_h + timedelta(hours=s["tz"]))]
    try:
        mwind = fetch_model_wind(depth_sites, utc_now, utc_now - timedelta(days=HOURLY_DAYS, hours=12))
    except Exception as e:  # noqa: BLE001  model wind is optional
        print(f"Model wind: skipped ({e})", flush=True)
        mwind = {}

    map_start = utc_now - timedelta(hours=MAP_HOURS)
    map_n = MAP_HOURS + 1
    map_rows, n_sites = [], 0
    other_rows = []   # sites with no snow depth: latest readings for grey map markers
    h_len = HOURLY_DAYS * 24 + 1

    for s in stations:
        hv, dv = hourly.get(s["t"], {}), daily.get(s["t"], {})
        site = {"t": s["t"], "n": s["n"], "s": s["s"], "tz": s["tz"], "generated": generated}
        if s.get("src"):
            site["src"] = s["src"]

        # Hourly, on the station's local standard-time grid ending at its current hour
        local_end = utc_now + timedelta(hours=s["tz"])
        h0 = local_end - timedelta(hours=h_len - 1)
        grid = {k: [None] * h_len for k in ("d", "w", "a", "s", "r", "p")}
        for key, code in (("d", "SNWD"), ("w", "WTEQ"), ("a", "TOBS"), ("s", "WSPD"), ("r", "WDIR"), ("p", "PREC")):
            for t, v in hv.get(code, {}).items():
                k = int(round((t - h0).total_seconds() / 3600))
                if 0 <= k < h_len:
                    grid[key][k] = compact(v)
        no_depth = all(v is None for v in grid["d"])
        mw = mwind.get(s["t"]) or {}
        if not no_depth and mw.get("MU"):
            grid["mu"], grid["md"] = [None] * h_len, [None] * h_len
            for key, code in (("mu", "MU"), ("md", "MD")):
                for t, v in mw.get(code, {}).items():
                    k = int(round((t + timedelta(hours=s["tz"]) - h0).total_seconds() / 3600))
                    if 0 <= k < h_len:
                        grid[key][k] = v
        for k in ("s", "r", "p"):                  # wind only where measured; precip only without snow depth
            if all(v is None for v in grid[k]) or (k == "p" and not no_depth):
                del grid[k]
        if any(v is not None for arr in grid.values() for v in arr):
            site["hourly"] = {"start": h0.strftime("%Y-%m-%d %H:%M"), **grid}

        # Daily
        d0 = today - timedelta(days=DAILY_DAYS)
        d_len = DAILY_DAYS + 1
        dgrid = {k: [None] * d_len for k in ("d", "w", "a", "s", "r", "p")}
        for key, code in (("d", "SNWD"), ("w", "WTEQ"), ("a", "TAVG"), ("s", "WSPDV"), ("r", "WDIRV"), ("p", "PREC")):
            for t, v in dv.get(code, {}).items():
                k = (t.date() - d0).days
                if 0 <= k < d_len:
                    dgrid[key][k] = compact(v)
        no_depth_d = all(v is None for v in dgrid["d"])
        for k in ("s", "r", "p"):
            if all(v is None for v in dgrid[k]) or (k == "p" and not no_depth_d):
                del dgrid[k]
        if any(v is not None for arr in dgrid.values() for v in arr):
            site["daily"] = {"start": d0.strftime("%Y-%m-%d"), **dgrid}

        stab = None
        if not no_depth and not s.get("daily"):
            try:
                stab = stability.analyze(grid["d"], grid["w"], grid["a"], latest_only=True,
                                         start=h0.strftime("%Y-%m-%d %H:%M"), daily=site.get("daily"),
                                         mu=grid.get("mu"), md=grid.get("md"))["latest"]
            except Exception as e:  # noqa: BLE001  never let the index break the data job
                print(f"Stability: {s['t']}: {e}", flush=True)

        if "hourly" in site or "daily" in site:
            n_sites += 1
            num, st, net = s["t"].split(":")[:3]
            name = f"{num}_{st}_{net}.json" if net == "SYN" or net in world.NETS else f"{num}_{st}.json"
            (out / "sites" / name).write_text(json.dumps(site, separators=(",", ":")))

        # Map: hourly snow depth shifted to UTC
        md = [None] * map_n
        for t, v in hv.get("SNWD", {}).items():
            k = int(round(((t - timedelta(hours=s["tz"])) - map_start).total_seconds() / 3600))
            if 0 <= k < map_n:
                md[k] = compact(v)
        # Once-a-day sites (GHCN) often report a week late: give the map their last 3 weeks of daily depth
        dd = None
        if s.get("daily") and site.get("daily"):
            dv_d = site["daily"]["d"][-21:]
            if any(v is not None for v in dv_d):
                dd = {"s": (today - timedelta(days=len(dv_d) - 1)).strftime("%Y-%m-%d"), "v": dv_d}
        if any(v is not None for v in md) or dd:
            map_rows.append({k: s[k] for k in ("t", "n", "s", "lat", "lon", "e", "tz")} | {"d": md}
                            | ({"dd": dd} if dd else {})
                            | ({"src": s["src"]} if s.get("src") else {}) | ({"daily": True} if s.get("daily") else {})
                            | ({"stab": stab} if stab else {}))
        elif not hv.get("SNWD"):
            # No snow depth at all: keep the latest temperature, wind and precipitation (last 3 days)
            recent = utc_now + timedelta(hours=s["tz"]) - timedelta(days=3)
            def latest(code):
                sr = {t: v for t, v in (hv.get(code) or {}).items() if t >= recent}
                return (max(sr), sr[max(sr)]) if sr else (None, None)
            la = {}
            for key, code in (("a", "TOBS"), ("s", "WSPD"), ("r", "WDIR"), ("p", "PREC")):
                t, v = latest(code)
                if v is not None:
                    la[key] = compact(v)
                    la["at"] = max(la.get("at", ""), (t - timedelta(hours=s["tz"])).strftime("%Y-%m-%dT%H:%M:00Z"))
            pr = hv.get("PREC") or {}
            if pr:
                t1 = max(pr)
                earlier = [t for t in pr if t <= t1 - timedelta(hours=24)]
                if earlier and t1 >= recent:
                    la["p24"] = compact(pr[t1] - pr[max(earlier)])
            if la:
                other_rows.append({k: s[k] for k in ("t", "n", "s", "lat", "lon", "e")} | {"latest": la}
                                  | ({"src": s["src"]} if s.get("src") else {}))

    (out / "stations.json").write_text(json.dumps(
        {"generated": generated,
         "stations": [{k: s[k] for k in ("t", "n", "s", "lat", "lon", "e")} | ({"src": s["src"]} if s.get("src") else {})
                      | ({"daily": True} if s.get("daily") else {}) for s in stations]},
        separators=(",", ":")))
    (out / "snow_depth.json").write_text(json.dumps(
        {"generated": generated, "start": map_start.strftime("%Y-%m-%dT%H:00:00Z"), "step_hours": 1,
         "hours": map_n, "units": "in", "stations": map_rows, "other": other_rows},
        separators=(",", ":")))

    size = sum(p.stat().st_size for p in (out / "sites").glob("*.json")) / 1e6
    print(f"Wrote stations.json ({len(stations)}, {len(syn_stations)} Synoptic), snow_depth.json ({len(map_rows)} sites "
          f"+ {len(other_rows)} without snow depth), "
          f"{n_sites} site files ({size:.1f} MB)", flush=True)
    return 0 if map_rows or n_sites else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "data"))
