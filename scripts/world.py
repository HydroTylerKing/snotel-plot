"""Snow stations outside the United States, fetched alongside NRCS and Synoptic sites.

Each fetcher returns (stations, hourly) in the same form as the Synoptic sites in update_snow_depth.py:
  stations: [{"t": "ID:CC:NET", "n": name, "s": region code, "lat", "lon", "e": elevation in ft,
              "tz": standard-time UTC offset in hours, "src": network code, "daily": bool}]
  hourly:   {trip: {"SNWD"|"WTEQ"|"TOBS"|"WSPD"|"WDIR": {local standard datetime: value}}}
with snow depth and SWE in inches, temperature in deg F and wind in mph, keyed to the hour.

Networks (all free and open; attribution on the Info page):
  SLF    Switzerland: WSL Institute for Snow and Avalanche Research SLF, IMIS stations (CC BY 4.0)
  GEO    Austria: GeoSphere Austria TAWES stations (Data Hub)
  BC     British Columbia: Automated Snow Weather Stations (Open Government Licence - BC)
  ECCC   Western Canada: Environment and Climate Change Canada SWOB observations (OGL - Canada)
  JMA    Japan: Japan Meteorological Agency AMeDAS (Public Data License 1.0)
  AEMET  Spain: AEMET OpenData (needs AEMET_API_KEY; free)
  GHCN   Elsewhere: NOAA NCEI GHCN-Daily, daily snow depth (often a week behind)
  DMC    Chile: Dirección Meteorológica de Chile automatic stations (weather only, no snow depth;
         needs METEOCHILE_USER and METEOCHILE_TOKEN; data are public, cite DMC)

Each network keeps its own cache and its own time budget, and a failing network only drops its
own sites for that run.
"""
from __future__ import annotations

import csv
import io
import json
import math
import os
import re
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

UA = "snotel-plot (https://hydrotylerking.github.io/snotel-plot/)"
CM_IN = 1 / 2.54
NETS = ("SLF", "GEO", "BC", "ECCC", "JMA", "AEMET", "GHCN", "DMC", "CRYO", "NWS", "RAWS", "CDEC", "COCO", "NOHRSC")
NET_NAMES = {"SLF": "SLF IMIS", "GEO": "GeoSphere Austria", "BC": "BC snow pillow", "ECCC": "ECCC",
             "JMA": "JMA AMeDAS", "AEMET": "AEMET", "GHCN": "NOAA GHCN", "DMC": "DMC Chile",
             "CRYO": "Boise State CryoGARS", "NWS": "NWS API",
             "RAWS": "RAWS (NWS API)", "CDEC": "California CDEC",
             "COCO": "CoCoRaHS", "NOHRSC": "NOAA NOHRSC"}
SLF_API = os.environ.get("SLF_API", "https://measurement-api.slf.ch/public/api")
GEO_API = os.environ.get("GEO_API", "https://dataset.api.hub.geosphere.at/v1")
BC_CSV = os.environ.get("BC_ASWS", "https://www.env.gov.bc.ca/wsd/data_searches/snow/asws/data")
BC_WFS = os.environ.get("BC_WFS", "https://openmaps.gov.bc.ca/geo/pub/wfs")
ECCC_API = os.environ.get("ECCC_API", "https://api.weather.gc.ca")
JMA_API = os.environ.get("JMA_API", "https://www.jma.go.jp/bosai/amedas")
AEMET_API = os.environ.get("AEMET_API", "https://opendata.aemet.es/opendata/api")
AEMET_KEY = os.environ.get("AEMET_API_KEY", "").strip()
DMC_API = os.environ.get("DMC_API", "https://climatologia.meteochile.gob.cl/application/servicios")
DMC_USER = os.environ.get("METEOCHILE_USER", "").strip()
DMC_TOKEN = os.environ.get("METEOCHILE_TOKEN", "").strip()
GHCN_API = os.environ.get("GHCN_API", "https://www.ncei.noaa.gov/access/services/data/v1")
ECCC_BBOX = "-141,48,-110,70"        # BC, Alberta west of 110 W, Yukon, western NWT

# GHCN stations picked from ghcnd-inventory (snow depth reported in 2026, outside the networks above,
# at least 800 m up, or 400 m in Norway, Sweden and Finland, poleward of 25 degrees). Written by
# scripts/pick_ghcn.py into ghcn_stations.json next to this file.
GHCN_FILE = os.path.join(os.path.dirname(__file__), "ghcn_stations.json")
# Region codes double as the map's state filter, so countries use 3-letter ISO codes (2-letter ones
# clash with US states: DE, MN, ME, AR, CA ...)
FIPS_ISO = {"NO": "NOR", "SW": "SWE", "FI": "FIN", "MG": "MNG", "CH": "CHN", "GM": "DEU", "AM": "ARM", "TI": "TJK",
            "KZ": "KAZ", "TU": "TUR", "KG": "KGZ", "MX": "MEX", "UZ": "UZB", "AG": "DZA", "AR": "ARG", "AY": "ATA",
            "BK": "BIH", "EZ": "CZE", "GG": "GEO", "IT": "ITA", "MJ": "MNE", "PK": "PAK", "RO": "ROU", "SI": "SVN",
            "CI": "CHL", "NZ": "NZL", "FR": "FRA", "PL": "POL", "IR": "IRN", "AF": "AFG", "IN": "IND", "NP": "NPL"}


def _get(url, timeout=60, tries=3, headers=None, raw=False, retry_4xx=False):
    err = None
    for k in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, **(headers or {})})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                b = r.read()
            if raw:
                return b
            try:
                return json.loads(b)
            except UnicodeDecodeError:
                return json.loads(b.decode("latin-1"))
        except urllib.error.HTTPError as e:
            err = e
            if e.code in (400, 401, 403, 404) and not retry_4xx:
                break
            time.sleep(3 * (k + 1))
        except Exception as e:  # noqa: BLE001
            err = e
            time.sleep(3 * (k + 1))
    raise RuntimeError(f"{url.split('?')[0]}: {err}")


def _hour_pick(series, local, value):
    """Keep the reading closest to the top of the hour for each local hour."""
    if value is None:
        return
    hour = (local + timedelta(minutes=29)).replace(minute=0, second=0, microsecond=0)   # :30 goes to the earlier hour
    dist = abs((local - hour).total_seconds())
    old = series.get(hour)
    if old is None or dist < old[0]:
        series[hour] = (dist, value)


def _finish(raw):
    return {code: {h: round(v, 2) for h, (_, v) in s.items()} for code, s in raw.items() if s}


def f_from_c(c):
    return None if c is None else c * 9 / 5 + 32


def mph(ms):
    return None if ms is None else ms * 2.23694


def _station(t, n, s, lat, lon, elev_m, tz, src, daily=False):
    return {"t": t, "n": n, "s": s, "lat": round(float(lat), 5), "lon": round(float(lon), 5),
            "e": round(elev_m * 3.28084) if elev_m is not None else None, "tz": tz, "src": src.lower(),
            **({"daily": True} if daily else {})}


# ---------------------------------------------------------------- Switzerland (SLF IMIS)
def fetch_slf(utc_now, full, budget_s=150):
    t0 = time.monotonic()
    meta = _get(f"{SLF_API}/imis/stations", timeout=60)
    stations, raw = [], {}
    for m in meta:
        if m.get("lat") is None:
            continue
        cc = m.get("country_code") or "CH"
        trip = f"{m['code']}:{cc}:SLF"
        stations.append(_station(trip, m.get("label") or m["code"], cc, m["lat"], m["lon"], m.get("elevation"), 1.0, "slf"))
    recs = []
    if full:      # last 7 days per station (once a week, or when the cache is new)
        for st in stations:
            if time.monotonic() - t0 > budget_s:
                print("SLF: time budget used; remaining stations get the last 24 h only", flush=True)
                break
            code = st["t"].split(":")[0]
            try:
                recs += _get(f"{SLF_API}/imis/station/{code}/measurements?period_in_days=7", timeout=60)
            except Exception as e:  # noqa: BLE001
                print(f"SLF: {code}: {e}", flush=True)
    recs += _get(f"{SLF_API}/imis/measurements", timeout=120)      # all stations, last 24 h
    for r in recs:
        trip = next((s["t"] for s in stations if s["t"].startswith(r["station_code"] + ":")), None)
        if not trip:
            continue
        t = datetime.strptime(r["measure_date"][:16], "%Y-%m-%dT%H:%M") + timedelta(hours=1)
        s = raw.setdefault(trip, {"SNWD": {}, "TOBS": {}, "WSPD": {}, "WDIR": {}})
        hs = r.get("HS")
        _hour_pick(s["SNWD"], t, max(hs, 0) * CM_IN if hs is not None else None)
        _hour_pick(s["TOBS"], t, f_from_c(r.get("TA_30MIN_MEAN")))
        _hour_pick(s["WSPD"], t, mph(r.get("VW_30MIN_MEAN")))
        _hour_pick(s["WDIR"], t, r.get("DW_30MIN_MEAN"))
    return stations, {k: _finish(v) for k, v in raw.items()}


# ---------------------------------------------------------------- Austria (GeoSphere TAWES)
def fetch_geo(utc_now, since, budget_s=120):
    t0 = time.monotonic()
    meta = _get(f"{GEO_API}/station/historical/tawes-v1-10min/metadata", timeout=60)
    act = {s["id"]: s for s in meta["stations"] if s.get("is_active")}
    cur = _get(f"{GEO_API}/station/current/tawes-v1-10min?" + urllib.parse.urlencode(
        {"parameters": "SCHNEE", "station_ids": ",".join(act)}), timeout=60)
    snow = [f["properties"]["station"] for f in cur["features"]
            if any(v is not None for v in f["properties"]["parameters"]["SCHNEE"]["data"])]
    stations = [_station(f"{i}:AT:GEO", act[i]["name"].title(), "AT", act[i]["lat"], act[i]["lon"],
                         act[i].get("altitude"), 1.0, "geo") for i in snow]
    raw = {}
    start = since
    while start < utc_now and time.monotonic() - t0 < budget_s:
        end = min(start + timedelta(days=7), utc_now)
        q = {"parameters": "SCHNEE,TL,FF,DD", "station_ids": ",".join(snow), "output_format": "geojson",
             "start": start.strftime("%Y-%m-%dT%H:%M"), "end": end.strftime("%Y-%m-%dT%H:%M")}
        d = _get(f"{GEO_API}/station/historical/tawes-v1-10min?" + urllib.parse.urlencode(q), timeout=180)
        times = [datetime.strptime(x[:16], "%Y-%m-%dT%H:%M") + timedelta(hours=1) for x in d["timestamps"]]
        for f in d["features"]:
            trip = f"{f['properties']['station']}:AT:GEO"
            p = f["properties"]["parameters"]
            s = raw.setdefault(trip, {"SNWD": {}, "TOBS": {}, "WSPD": {}, "WDIR": {}})
            for i, t in enumerate(times):
                if t.minute not in (0, 50, 10):
                    continue
                v = p["SCHNEE"]["data"][i]
                _hour_pick(s["SNWD"], t, max(v, 0) * CM_IN if v is not None else None)
                _hour_pick(s["TOBS"], t, f_from_c(p["TL"]["data"][i]))
                _hour_pick(s["WSPD"], t, mph(p["FF"]["data"][i]))
                _hour_pick(s["WDIR"], t, p["DD"]["data"][i])
        start = end
    return stations, {k: _finish(v) for k, v in raw.items()}


# ---------------------------------------------------------------- British Columbia (snow pillows)
def fetch_bc(utc_now, since):
    try:
        loc = _get(f"{BC_WFS}?" + urllib.parse.urlencode(
            {"service": "WFS", "version": "2.0.0", "request": "GetFeature", "outputFormat": "json",
             "typeName": "pub:WHSE_WATER_MANAGEMENT.SSL_SNOW_ASWS_STNS_SP", "srsName": "EPSG:4326"}), timeout=90,
            tries=4, retry_4xx=True)   # this service sometimes answers 400 for a moment
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"station locations: {e}")
    where = {}
    for f in loc.get("features", []):
        p = f.get("properties") or {}
        sid = str(p.get("LOCATION_ID") or p.get("SNOW_ASWS_STN_ID") or "").strip()
        g = f.get("geometry") or {}
        if sid and g.get("type") == "Point":
            lon, lat = g["coordinates"][:2]
            el = p.get("ELEVATION")
            where[sid] = (lat, lon, float(el) if el not in (None, "") else None, (p.get("LOCATION_NAME") or "").strip())
    raw, names = {}, {}
    for code, fname, conv in (("SNWD", "SD", lambda v: v * CM_IN), ("WTEQ", "SW", lambda v: v / 25.4),
                              ("TOBS", "TA", f_from_c)):
        text = _get(f"{BC_CSV}/{fname}.csv", timeout=120, raw=True).decode("utf-8", "replace")
        rows = list(csv.reader(io.StringIO(text)))
        head = rows[0]
        for row in rows[1:]:
            try:
                t = datetime.strptime(row[0][:16], "%Y-%m-%d %H:%M")
            except ValueError:
                continue
            if t < since:
                continue
            local = t - timedelta(hours=8)          # BC snow pillows: Pacific standard time
            for j, v in enumerate(row[1:], 1):
                if not v.strip() or j >= len(head):
                    continue
                sid, _, nm = head[j].partition(" ")
                names[sid] = nm.strip()
                try:
                    x = float(v)
                except ValueError:
                    continue
                if code in ("SNWD", "WTEQ") and x < 0:
                    x = 0.0
                raw.setdefault(f"{sid}:BC:BC", {}).setdefault(code, {})[local] = (0, conv(x))
    stations = []
    for trip in list(raw):
        sid = trip.split(":")[0]
        if sid not in where:
            raw.pop(trip)
            continue
        lat, lon, el, nm = where[sid]
        stations.append(_station(trip, (names.get(sid) or nm or sid).title(), "BC", lat, lon, el, -8.0, "bc"))
    return stations, {k: _finish(v) for k, v in raw.items()}


# ---------------------------------------------------------------- Western Canada (ECCC SWOB)
def _swob_val(p, key):
    v = p.get(key)
    if v in (None, "", "MSNG"):
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def fetch_eccc(utc_now, since, budget_s=150, max_hours=36):
    t0 = time.monotonic()
    hours = []
    t = since.replace(minute=0, second=0, microsecond=0)
    while t <= utc_now - timedelta(minutes=20):
        hours.append(t)
        t += timedelta(hours=1)
    hours = hours[-max_hours:]
    stations, raw = {}, {}
    for h in reversed(hours):                                  # newest first, so a short budget keeps "now"
        if time.monotonic() - t0 > budget_s:
            print(f"ECCC: time budget used after {len(hours) - hours.index(h) - 1} of {len(hours)} hours", flush=True)
            break
        q = {"f": "json", "limit": "10000", "bbox": ECCC_BBOX, "datetime": h.strftime("%Y-%m-%dT%H:%M:%SZ")}
        try:
            d = _get(f"{ECCC_API}/collections/swob-realtime/items?" + urllib.parse.urlencode(q), timeout=120)
        except Exception as e:  # noqa: BLE001
            print(f"ECCC: {h:%Y-%m-%d %H}Z: {e}", flush=True)
            continue
        for f in d.get("features", []):
            p = f.get("properties") or {}
            hs = _swob_val(p, "snw_dpth")
            if hs is None:
                hs = _swob_val(p, "avg_snw_dpth_pst5mts")
            sid = str(p.get("msc_id-value") or p.get("clim_id-value") or p.get("tc_id-value") or "").strip()
            g = f.get("geometry") or {}
            if not sid or g.get("type") != "Point":
                continue
            trip = f"{sid}:CAN:ECCC"
            if hs is None and trip not in raw:
                continue
            lon, lat = g["coordinates"][:2]
            el = g["coordinates"][2] if len(g["coordinates"]) > 2 else None
            tz = -7.0 if lon > -120 or lat >= 60 else -8.0
            stations.setdefault(trip, _station(trip, (p.get("stn_nam-value") or sid).title(), "CAN", lat, lon, el, tz, "eccc"))
            local = h + timedelta(hours=tz)
            s = raw.setdefault(trip, {"SNWD": {}, "TOBS": {}, "WSPD": {}, "WDIR": {}})
            if hs is not None:
                s["SNWD"][local] = (0, max(hs, 0) * CM_IN)
            ta = _swob_val(p, "air_temp")
            if ta is not None:
                s["TOBS"][local] = (0, f_from_c(ta))
            ws = _swob_val(p, "avg_wnd_spd_10m_pst10mts")
            if ws is not None:
                unit = str(p.get("avg_wnd_spd_10m_pst10mts-uom") or "km/h")
                s["WSPD"][local] = (0, ws * 0.621371 if "km" in unit else mph(ws))
            wd = _swob_val(p, "avg_wnd_dir_10m_pst10mts")
            if wd is not None:
                s["WDIR"][local] = (0, wd % 360)
    return list(stations.values()), {k: _finish(v) for k, v in raw.items()}


# ---------------------------------------------------------------- Japan (JMA AMeDAS)
def fetch_jma(utc_now, since, budget_s=150):
    t0 = time.monotonic()
    tab = _get(f"{JMA_API}/const/amedastable.json", timeout=60)
    snow = {k: v for k, v in tab.items() if len(v.get("elems", "")) > 5 and v["elems"][5] == "1"}
    stations = [_station(f"{k}:JP:JMA", v.get("enName") or v.get("kjName") or k, "JP",
                         v["lat"][0] + v["lat"][1] / 60, v["lon"][0] + v["lon"][1] / 60, v.get("alt"), 9.0, "jma")
                for k, v in snow.items()]
    latest = _get(f"{JMA_API}/data/latest_time.txt", raw=True, timeout=30).decode().strip()
    t_last = datetime.fromisoformat(latest).astimezone(timezone(timedelta(hours=9))).replace(tzinfo=None, minute=0, second=0)
    t = max(since + timedelta(hours=9), t_last - timedelta(days=9)).replace(minute=0, second=0, microsecond=0)
    raw = {}
    times = []
    while t <= t_last:
        times.append(t)
        t += timedelta(hours=1)
    for tt in reversed(times):
        if time.monotonic() - t0 > budget_s:
            print("JMA: time budget used; older hours come on later runs", flush=True)
            break
        try:
            snap = _get(f"{JMA_API}/data/map/{tt:%Y%m%d%H%M%S}.json", timeout=30, tries=2)
        except Exception as e:  # noqa: BLE001
            print(f"JMA: {tt:%Y-%m-%d %H}: {e}", flush=True)
            continue
        for k, v in snap.items():
            if k not in snow:
                continue
            s = raw.setdefault(f"{k}:JP:JMA", {"SNWD": {}, "TOBS": {}, "WSPD": {}, "WDIR": {}})
            ok = lambda x: x is not None and len(x) > 1 and x[1] == 0 and x[0] is not None   # quality flag 0 = normal
            if ok(v.get("snow")):
                s["SNWD"][tt] = (0, max(v["snow"][0], 0) * CM_IN)
            if ok(v.get("temp")):
                s["TOBS"][tt] = (0, f_from_c(v["temp"][0]))
            if ok(v.get("wind")):
                s["WSPD"][tt] = (0, mph(v["wind"][0]))
            if ok(v.get("windDirection")) and v["windDirection"][0]:
                s["WDIR"][tt] = (0, (v["windDirection"][0] * 22.5) % 360)   # 16 points, 16 = north
    return stations, {k: _finish(v) for k, v in raw.items()}


# ---------------------------------------------------------------- Spain (AEMET)
def fetch_aemet(utc_now):
    if not AEMET_KEY:
        raise RuntimeError("no AEMET_API_KEY set")
    hdr = {"api_key": AEMET_KEY, "cache-control": "no-cache"}
    meta = _get(f"{AEMET_API}/observacion/convencional/todas", headers=hdr, timeout=60)
    if not isinstance(meta, dict) or not meta.get("datos"):
        raise RuntimeError(f"no data link ({str(meta.get('descripcion') if isinstance(meta, dict) else meta)[:80]})")
    obs = _get(meta["datos"], timeout=120)
    stations, raw = {}, {}
    for o in obs:
        sid = str(o.get("idema") or "").strip()
        if not sid or o.get("lat") is None:
            continue
        trip = f"{sid}:ES:AEMET"
        try:
            t = datetime.strptime(str(o["fint"])[:16], "%Y-%m-%dT%H:%M")
        except (KeyError, ValueError):
            continue
        tz = 0.0 if float(o["lon"]) < -12 else 1.0             # Canary Islands
        local = t + timedelta(hours=tz)
        s = raw.setdefault(trip, {"SNWD": {}, "TOBS": {}, "WSPD": {}, "WDIR": {}})
        if o.get("nieve") is not None:
            s["SNWD"][local] = (0, max(float(o["nieve"]), 0) * CM_IN)
        if o.get("ta") is not None:
            s["TOBS"][local] = (0, f_from_c(float(o["ta"])))
        if o.get("vv") is not None:
            s["WSPD"][local] = (0, mph(float(o["vv"])))
        if o.get("dv") is not None:
            s["WDIR"][local] = (0, float(o["dv"]) % 360)
        stations.setdefault(trip, _station(trip, str(o.get("ubi") or sid).title(), "ES", o["lat"], o["lon"],
                                           o.get("alt"), tz, "aemet"))
    keep = [t for t, s in raw.items() if s["SNWD"]]          # only stations that measure snow depth
    return [stations[t] for t in keep], {t: _finish(raw[t]) for t in keep}


# ---------------------------------------------------------------- Elsewhere (NOAA GHCN-Daily)
def fetch_ghcn(utc_now, days=45, batch=50):
    try:
        picks = json.load(open(GHCN_FILE))
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"{GHCN_FILE}: {e}")
    stations, raw = [], {}
    meta = {p["id"]: p for p in picks}
    for p in picks:
        cc = FIPS_ISO.get(p["id"][:2], "XXX")
        tz = float(round(p["lon"] / 15))
        stations.append(_station(f"{p['id']}:{cc}:GHCN", p["name"].title(), cc, p["lat"], p["lon"], p.get("elev"), tz, "ghcn", daily=True))
    start = (utc_now - timedelta(days=days)).strftime("%Y-%m-%d")
    end = utc_now.strftime("%Y-%m-%d")
    ids = [p["id"] for p in picks]
    for i in range(0, len(ids), batch):
        q = {"dataset": "daily-summaries", "stations": ",".join(ids[i:i + batch]), "dataTypes": "SNWD,TAVG,TMAX,TMIN",
             "startDate": start, "endDate": end, "format": "json", "units": "metric"}
        try:
            rows = _get(f"{GHCN_API}?" + urllib.parse.urlencode(q), timeout=180)
        except Exception as e:  # noqa: BLE001
            print(f"GHCN: batch {i // batch + 1}: {e}", flush=True)
            continue
        for r in rows:
            sid = r.get("STATION")
            if sid not in meta:
                continue
            cc = FIPS_ISO.get(sid[:2], "XXX")
            day = datetime.strptime(r["DATE"], "%Y-%m-%d").replace(hour=7)     # read once a day, morning
            s = raw.setdefault(f"{sid}:{cc}:GHCN", {"SNWD": {}, "TOBS": {}})
            num = lambda k: float(r[k]) if r.get(k) not in (None, "") else None
            sn = num("SNWD")
            if sn is not None:
                s["SNWD"][day] = (0, max(sn, 0) / 25.4)                         # mm
            ta = num("TAVG")
            if ta is None and num("TMAX") is not None and num("TMIN") is not None:
                ta = (num("TMAX") + num("TMIN")) / 2
            if ta is not None:
                s["TOBS"][day] = (0, f_from_c(ta))
    keep = {t for t, s in raw.items() if s["SNWD"]}
    return [s for s in stations if s["t"] in keep], {t: _finish(raw[t]) for t in keep}


# ---------------------------------------------------------------- Chile (DMC automatic stations)
def _num(v):
    """Numbers come as numbers or strings, sometimes with units ("12.3 °C")."""
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return float(str(v).strip().split()[0].replace(",", "."))
    except (ValueError, IndexError):
        return None


def fetch_dmc(utc_now):
    if not (DMC_USER and DMC_TOKEN):
        raise RuntimeError("no METEOCHILE_USER / METEOCHILE_TOKEN set")
    auth = urllib.parse.urlencode({"usuario": DMC_USER, "token": DMC_TOKEN})
    meta = _get(f"{DMC_API}/getEstacionesRedEma?{auth}", timeout=90)
    regions = {str(m.get("codigoNacional")): m for m in (meta or {}).get("datosEstacion") or []}
    d = _get(f"{DMC_API}/getDatosRecientesRedEma?{auth}", timeout=180)
    if not isinstance(d, dict) or not d.get("datosEstaciones"):
        raise RuntimeError(f"no data ({str((d or {}).get('mensaje', ''))[:80]})")
    stations, raw = [], {}
    for e in d["datosEstaciones"]:
        info = e.get("estacion") or {}
        code = str(info.get("codigoNacional") or "")
        lat, lon = _num(info.get("latitud")), _num(info.get("longitud"))
        if not code or lat is None or lon is None:
            continue
        reg = _num((regions.get(code) or {}).get("region"))
        tz = -3.0 if reg in (11, 12) or (reg is None and lat < -43.5) else -4.0   # Aysén and Magallanes: UTC-3
        trip = f"{code}:CHL:DMC"
        s = raw.setdefault(trip, {"TOBS": {}, "WSPD": {}, "WDIR": {}})
        for r in e.get("datos") or []:
            try:
                t = datetime.strptime(str(r["momento"])[:16], "%Y-%m-%d %H:%M")   # UTC
            except (KeyError, ValueError):
                continue
            local = t + timedelta(hours=tz)
            _hour_pick(s["TOBS"], local, f_from_c(_num(r.get("temperatura"))))
            kt = _num(r.get("fuerzaDelVientoPromedio10Minutos"))
            _hour_pick(s["WSPD"], local, None if kt is None else kt * 1.15078)
            dd = _num(r.get("direccionDelVientoPromedio10Minutos"))
            _hour_pick(s["WDIR"], local, None if dd is None else dd % 360)
        name = str(info.get("nombreEstacion") or code).strip()
        stations.append(_station(trip, name, "CHL", lat, lon, _num(info.get("altura")), tz, "dmc"))
    keep = {t for t, s in raw.items() if any(s.values())}
    return [s for s in stations if s["t"] in keep], {t: _finish(raw[t]) for t in keep}


# ---------------------------------------------------------------- Idaho (Boise State CryoGARS)
# Four Boise State CryoGARS stations, published every 15 minutes as monthly CSVs (MST, raw, not
# quality controlled). The catalog has no coordinates, so they are listed here (public station
# listings, Dec 2026).
CRYO_BASE = os.environ.get("CRYO_BASE", "https://tvanderweide.github.io/cryogars-wx")
CRYO_SITES = {   # repo id: (name, lat, lon, elevation ft)
    "BogusWx": ("Clear Creek (Bogus Basin)", 43.7572, -116.0909, 6752),
    "BrundageWx": ("Lakeview (Brundage)", 44.9991, -116.1334, 7382),
    "FreemanWx": ("Freeman (Mores Creek Summit)", 43.9409, -115.7019, 7858),
    "SummitCreekWx": ("Summit Creek (Mores Creek Summit)", 43.9485, -115.6786, 7559),
}


def fetch_cryo(utc_now, full):
    import csv, io
    cat = _get(f"{CRYO_BASE}/index.json", timeout=60)
    tz = float(cat.get("utc_offset_hours", -7))
    local_now = utc_now + timedelta(hours=tz)
    months = sorted({(local_now - timedelta(days=d)).strftime("%Y-%m") for d in ((0, 2, 33) if full else (0, 2))})
    stations, out = [], {}
    for st in cat.get("stations") or []:
        sid = st.get("id")
        if sid not in CRYO_SITES:
            continue
        name, lat, lon, eft = CRYO_SITES[sid]
        trip = f"{sid.upper()}:ID:CRYO"
        raw = {"SNWD": {}, "TOBS": {}, "WSPD": {}, "WDIR": {}, "WTEQ": {}, "PREC": {}}
        for mo in months:
            if mo not in (st.get("months") or {}):
                continue
            ver = st["months"][mo]
            txt = _get(f"{CRYO_BASE}/data/{sid}/{mo}.csv?v={ver}", timeout=90, raw=True).decode("utf-8", "replace")
            for r in csv.DictReader(io.StringIO(txt)):
                try:
                    local = datetime.strptime(r["time"][:16], "%Y-%m-%d %H:%M")
                except (KeyError, ValueError):
                    continue

                def val(k, lo, hi):
                    v = _num(r.get(k))
                    return v if v is not None and lo <= v <= hi else None   # drops 7999-type fill values
                d = val("snow_depth_1", -0.2, 8)
                _hour_pick(raw["SNWD"], local, None if d is None else max(d, 0) / 0.0254)
                _hour_pick(raw["TOBS"], local, f_from_c(val("air_temp_avg", -50, 45)))
                _hour_pick(raw["WSPD"], local, mph(val("wind_speed", 0, 80)))
                _hour_pick(raw["WDIR"], local, val("wind_dir", 0, 360))
                w = val("swe", 0, 5000)
                _hour_pick(raw["WTEQ"], local, None if w is None else w / 25.4)
                pa = val("precip_accum", 0, 20000)
                _hour_pick(raw["PREC"], local, None if pa is None else pa / 25.4)
        hv = _finish(raw)
        if hv:
            out[trip] = hv
            stations.append(_station(trip, name, "ID", lat, lon, eft / 3.28084, tz, "cryo"))
    return stations, out


# ---------------------------------------------------------------- Individual stations from the NWS API
# Hand-picked stations the NWS API serves (api.weather.gov, free, no key). Add more by ID.
NWS_API = os.environ.get("NWS_API", "https://api.weather.gov")
NWS_STATIONS = {   # station id: (name shown on the map, state, standard UTC offset)
    # (Pilot Peak, LLFI1, now comes with all the other RAWS below)
    "SW2ID": ("Shaw Twin", "ID", -7.0),   # Payette-area avalanche-network station (MesoWest via NWS); no snow depth here
}


def fetch_nws(utc_now, full):
    since = (utc_now - timedelta(days=7 if full else 2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    hdr = {"Accept": "application/geo+json"}
    stations, out = [], {}
    for sid, (name, state, tz) in NWS_STATIONS.items():
        meta = _get(f"{NWS_API}/stations/{sid}", timeout=60, headers=hdr)
        lon, lat = (meta.get("geometry") or {}).get("coordinates", [None, None])[:2]
        elev = ((meta.get("properties") or {}).get("elevation") or {}).get("value")
        obs = _get(f"{NWS_API}/stations/{sid}/observations?start={since}", timeout=90, headers=hdr)
        raw = {"TOBS": {}, "WSPD": {}, "WDIR": {}}
        for f in obs.get("features") or []:
            p = f.get("properties") or {}
            try:
                t = datetime.strptime(p["timestamp"][:19], "%Y-%m-%dT%H:%M:%S")   # UTC
            except (KeyError, TypeError, ValueError):
                continue
            local = t + timedelta(hours=tz)
            v = lambda k: (p.get(k) or {}).get("value")
            _hour_pick(raw["TOBS"], local, f_from_c(v("temperature")))
            ws = v("windSpeed")                       # km/h
            _hour_pick(raw["WSPD"], local, None if ws is None else ws / 1.609344)
            _hour_pick(raw["WDIR"], local, v("windDirection"))
        hv = _finish(raw)
        if hv and lat is not None:
            trip = f"{sid}:{state}:NWS"
            out[trip] = hv
            stations.append(_station(trip, name, state, lat, lon, elev, tz, "nws"))
    return stations, out


# ---------------------------------------------------------------- RAWS, every one the NWS API serves
# Interagency fire-weather stations (no snow depth). The station list (about 150 requests) is rebuilt
# weekly; observations take one request per station, so they are fetched every 2 hours, in parallel.
RAWS_EVERY_H = float(os.environ.get("RAWS_EVERY_H", "2"))
US_STATES = ("AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM "
             "NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY DC PR").split()


class NotDue(Exception):
    """A network that is fetched less often than every run; its cached sites are shown meanwhile."""


def _std_offset(tzname, default=-7.0):
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(tzname).utcoffset(datetime(2026, 1, 15)).total_seconds() / 3600
    except Exception:  # noqa: BLE001
        return default


def _raws_list(cache_dir, utc_now):
    f = cache_dir / "raws_list.json"
    try:
        j = json.loads(f.read_text())
        if utc_now - datetime.strptime(j["at"], "%Y-%m-%dT%H:%M") < timedelta(days=7):
            return j["stations"]
    except Exception:  # noqa: BLE001
        pass
    from concurrent.futures import ThreadPoolExecutor
    hdr = {"Accept": "application/geo+json"}

    def state(stc):
        # pages of 100: larger pages come back with stations missing (checked Dec 2026)
        url, rows = f"{NWS_API}/stations?state={stc}&limit=100", []
        for _ in range(200):
            d = _get(url, timeout=90, headers=hdr)
            feats = d.get("features") or []
            for ft in feats:
                p = ft.get("properties") or {}
                if p.get("provider") != "RAWS" and "RAWS" not in (p.get("dataProviders") or []):
                    continue
                c = (ft.get("geometry") or {}).get("coordinates") or [None, None]
                if c[0] is None:
                    continue
                rows.append({"id": p["stationIdentifier"], "n": (p.get("name") or p["stationIdentifier"]).strip(),
                             "s": stc, "lat": c[1], "lon": c[0], "e": (p.get("elevation") or {}).get("value"),
                             "tz": _std_offset(p.get("timeZone"))})
            nxt = (d.get("pagination") or {}).get("next")
            if not feats or not nxt:
                break
            url = nxt
        return rows

    out = []
    with ThreadPoolExecutor(max_workers=6) as ex:
        for rows in ex.map(state, US_STATES):
            out += rows
    seen, uniq = set(), []
    for r in out:
        if r["id"] not in seen:
            seen.add(r["id"]); uniq.append(r)
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps({"at": utc_now.strftime("%Y-%m-%dT%H:%M"), "stations": uniq}, separators=(",", ":")))
    except Exception:  # noqa: BLE001
        pass
    print(f"World: RAWS: station list rebuilt, {len(uniq)} stations", flush=True)
    return uniq


def fetch_raws(utc_now, since, cache_dir, budget_s=360, workers=8):
    from concurrent.futures import ThreadPoolExecutor
    mark = cache_dir / "raws_last_try.txt"
    try:
        last_try = datetime.strptime(mark.read_text().strip(), "%Y-%m-%dT%H:%M")
        if utc_now - last_try < timedelta(hours=RAWS_EVERY_H) - timedelta(minutes=10):
            raise NotDue(f"last fetched {last_try:%H:%M} UTC")
    except (OSError, ValueError):
        pass
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        mark.write_text(utc_now.strftime("%Y-%m-%dT%H:%M"))
    except OSError:
        pass
    lst = _raws_list(cache_dir, utc_now)
    start = max(since, utc_now - timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
    hdr = {"Accept": "application/geo+json"}
    t0 = time.monotonic()

    def one(r):
        if time.monotonic() - t0 > budget_s:
            return r, None
        try:
            obs = _get(f"{NWS_API}/stations/{r['id']}/observations?start={start}", timeout=60, tries=2, headers=hdr)
        except Exception:  # noqa: BLE001
            return r, None
        raw = {"TOBS": {}, "WSPD": {}, "WDIR": {}}
        for f in obs.get("features") or []:
            p = f.get("properties") or {}
            try:
                t = datetime.strptime(p["timestamp"][:19], "%Y-%m-%dT%H:%M:%S")
            except (KeyError, TypeError, ValueError):
                continue
            local = t + timedelta(hours=r["tz"])
            v = lambda k: (p.get(k) or {}).get("value")
            _hour_pick(raw["TOBS"], local, f_from_c(v("temperature")))
            ws = v("windSpeed")
            _hour_pick(raw["WSPD"], local, None if ws is None else ws / 1.609344)
            _hour_pick(raw["WDIR"], local, v("windDirection"))
        return r, _finish(raw)

    stations, out, done = [], {}, 0
    with ThreadPoolExecutor(max_workers=workers) as ex:
        for r, hv in ex.map(one, lst):
            trip = f"{r['id']}:{r['s']}:RAWS"
            stations.append(_station(trip, r["n"], r["s"], r["lat"], r["lon"], r["e"], r["tz"], "raws"))
            if hv:
                out[trip] = hv; done += 1
    print(f"World: RAWS: observations for {done} of {len(lst)} stations", flush=True)
    return stations, out


# ---------------------------------------------------------------- California (CDEC snow sensors)
# California Data Exchange Center (DWR): every active station with hourly snow depth (sensor 18).
# NRCS-operated stations are left out (they come from NRCS as SNOTEL). Times are Pacific Standard.
CDEC = os.environ.get("CDEC_BASE", "https://cdec.water.ca.gov/dynamicapp")
CDEC_SENSORS = {18: "SNWD", 3: "WTEQ", 4: "TOBS", 30: "TAVG", 9: "WSPD", 10: "WDIR"}


def _cdec_list():
    import html as _h
    url = (f"{CDEC}/staSearch?sta=&sensor_chk=on&sensor=18&collect=NONE+SPECIFIED&dur_chk=on&dur=H&active_chk=on"
           "&active=Y&loc_chk=on&lon1=&lon2=&lat1=&lat2=&elev1=-5&elev2=99000&nearby=&basin=NONE+SPECIFIED"
           "&hydro=NONE+SPECIFIED&county=NONE+SPECIFIED&agency_num=160&display=sta")
    page = _get(url, timeout=90, raw=True).decode("utf-8", "replace")
    out = []
    for row in re.findall(r"<tr[^>]*>(.*?)</tr>", page, re.S)[1:]:
        c = [re.sub(r"\s+", " ", _h.unescape(re.sub(r"<[^>]+>", "", x))).strip()
             for x in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", row, re.S)]
        if len(c) < 8 or not c[0]:
            continue
        try:
            lon, lat, eft = float(c[4]), float(c[5]), float(c[6].replace(",", ""))
        except ValueError:
            continue
        if "Natural Resources Conservation" in c[7] or eft < 2500:
            continue
        out.append({"id": c[0], "n": c[1].title(), "lat": lat, "lon": lon, "e": eft, "op": c[7]})
    return out


def fetch_cdec(utc_now, since):
    lst = _cdec_list()
    tz = -8.0
    start = (max(since, utc_now - timedelta(days=31)) + timedelta(hours=tz)).strftime("%Y-%m-%d")
    end = (utc_now + timedelta(hours=tz + 24)).strftime("%Y-%m-%d")
    raws = {r["id"]: {c: {} for c in set(CDEC_SENSORS.values())} for r in lst}
    for i in range(0, len(lst), 15):
        ids = ",".join(r["id"] for r in lst[i:i + 15])
        d = _get(f"{CDEC}/req/JSONDataServlet?Stations={ids}&SensorNums={','.join(map(str, CDEC_SENSORS))}"
                 f"&dur_code=H&Start={start}&End={end}", timeout=120)
        for r in d or []:
            v = r.get("value")
            code = CDEC_SENSORS.get(r.get("SENSOR_NUM"))
            if code is None or v is None or v <= -9998 or r.get("stationId") not in raws:
                continue
            try:
                local = datetime.strptime(r["date"], "%Y-%m-%d %H:%M")
            except (KeyError, ValueError):
                continue
            if code == "SNWD" and not (-2 <= v <= 400):
                continue
            if code in ("TOBS", "TAVG") and not (-50 <= v <= 120):
                continue
            _hour_pick(raws[r["stationId"]][code], local, float(v))
    stations, out = [], {}
    for r in lst:
        raw = raws[r["id"]]
        if not raw["TOBS"]:
            raw["TOBS"] = raw["TAVG"]
        raw.pop("TAVG", None)
        hv = _finish(raw)
        if hv.get("SNWD"):
            trip = f"{r['id']}:CA:CDEC"
            out[trip] = hv
            stations.append(_station(trip, r["n"], "CA", r["lat"], r["lon"], r["e"] / 3.28084, tz, "cdec"))
    return stations, out


# ---------------------------------------------------------------- CoCoRaHS (volunteer daily snow depth, US)
# Community Collaborative Rain, Hail & Snow Network: one morning report per observer. Reports with a
# total snow depth are kept. Fetched every 3 hours: today and yesterday for each state (a week at first).
COCO = os.environ.get("COCO_BASE", "https://data.cocorahs.org/export/exportreports.aspx")
COCO_EVERY_H = float(os.environ.get("COCO_EVERY_H", "3"))


def fetch_coco(utc_now, last, cache_dir):
    from concurrent.futures import ThreadPoolExecutor
    mark = cache_dir / "coco_last_try.txt"
    try:
        lt = datetime.strptime(mark.read_text().strip(), "%Y-%m-%dT%H:%M")
        if utc_now - lt < timedelta(hours=COCO_EVERY_H) - timedelta(minutes=10):
            raise NotDue(f"last fetched {lt:%H:%M} UTC")
    except (OSError, ValueError):
        pass
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        mark.write_text(utc_now.strftime("%Y-%m-%dT%H:%M"))
    except OSError:
        pass
    today = (utc_now - timedelta(hours=7)).date()
    ndays = 7 if last is None else 2
    jobs = [(stc, today - timedelta(days=k)) for stc in US_STATES for k in range(ndays)]

    def one(job):
        stc, day = job
        url = (f"{COCO}?ReportType=Daily&dtf=1&Format=CSV&State={stc}&ReportDateType=reportdate"
               f"&Date={day:%m/%d/%Y}&TimesInGMT=False")
        try:
            return stc, _get(url, timeout=90, tries=2, raw=True).decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            return stc, ""

    meta, raw = {}, {}
    with ThreadPoolExecutor(max_workers=6) as ex:
        for stc, txt in ex.map(one, jobs):
            for r in csv.DictReader(io.StringIO(txt)):
                r = {k.strip(): (v or "").strip() for k, v in r.items() if k}
                sd = r.get("TotalSnowDepth", "")
                if sd in ("", "NA"):
                    continue
                try:
                    depth = 0.0 if sd == "T" else float(sd)
                    lat, lon = float(r["Latitude"]), float(r["Longitude"])
                    t = datetime.strptime(f"{r['ObservationDate']} {r['ObservationTime']}", "%Y-%m-%d %I:%M %p")
                except (KeyError, ValueError):
                    continue
                if not (0 <= depth <= 400):
                    continue
                sid = r["StationNumber"].upper()
                trip = f"{sid}:{stc}:COCO"
                tz = float(max(-10, min(-5, round(lon / 15))))
                meta[trip] = _station(trip, r.get("StationName") or sid, stc, lat, lon, None, tz, "coco", daily=True)
                raw.setdefault(trip, {"SNWD": {}})["SNWD"][t.replace(hour=7, minute=0)] = (0, depth)
    return list(meta.values()), {t: _finish(v) for t, v in raw.items()}


# ---------------------------------------------------------------- NOAA NOHRSC daily snow depth reports
# NOHRSC's national table of snow depth observations. Kept: stations from mesonets (ids ending _MADIS:
# ski areas, avalanche centers, others) and other networks with short ids (e.g. Utah ski areas).
# SNOTEL, CoCoRaHS and the 5-character NWS ids (SNOTEL, COOP, CDEC) are left out: they come from their
# own sources here. The table gives each station's latest reading in a 24-hour window, and the window can
# end now, so asking every hour builds an hourly record (with gaps where a station is late). The first
# run also reads the past week's daily tables.
NOHRSC = os.environ.get("NOHRSC_BASE", "https://www.nohrsc.noaa.gov/nsa/reports.html")
NOHRSC_EVERY_H = float(os.environ.get("NOHRSC_EVERY_H", "1"))
_US_POLY = None
_US_TZ = {**{c: -8.0 for c in "WA OR CA NV".split()}, **{c: -7.0 for c in "MT ID WY UT CO AZ NM".split()},
          **{c: -6.0 for c in "ND SD NE KS OK TX MN IA MO AR LA WI IL MS AL TN".split()}, "AK": -9.0, "HI": -10.0}


def _state_of(lat, lon):
    """US state code for a point, from the bundled state outlines (None outside the US)."""
    global _US_POLY
    if _US_POLY is None:
        try:
            _US_POLY = json.loads((__import__("pathlib").Path(__file__).parent / "us_states.json").read_text())
        except Exception:  # noqa: BLE001
            _US_POLY = {}

    def inside(ring):
        c, j = False, len(ring) - 1
        for i in range(len(ring)):
            xi, yi = ring[i]; xj, yj = ring[j]
            if (yi > lat) != (yj > lat) and lon < (xj - xi) * (lat - yi) / (yj - yi + 1e-12) + xi:
                c = not c
            j = i
        return c
    for code, polys in _US_POLY.items():
        for poly in polys:
            if inside(poly[0]) and not any(inside(h) for h in poly[1:]):
                return code
    return None


def fetch_nohrsc(utc_now, last, cache_dir):
    mark = cache_dir / "nohrsc_last_try.txt"
    try:
        lt = datetime.strptime(mark.read_text().strip(), "%Y-%m-%dT%H:%M")
        if utc_now - lt < timedelta(hours=NOHRSC_EVERY_H) - timedelta(minutes=10):
            raise NotDue(f"last fetched {lt:%H:%M} UTC")
    except (OSError, ValueError):
        pass
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        mark.write_text(utc_now.strftime("%Y-%m-%dT%H:%M"))
    except OSError:
        pass
    pat = re.compile(r'<tr><td class="desc" title="\(([-\d.]+) N, ([-\d.]+) W\)"><a [^>]*station=([^"&]+)">[^<]*</a>'
                     r'</td><td>([^<]*)</td><td>([^<]*)</td><td>([^<]*)</td><td class="desc">([^<]*)</td>')
    meta, raw = {}, {}
    # window ending at the next 6-hour mark (so it reaches the latest readings), then past days at 06 UTC
    nxt = utc_now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=(6 - utc_now.hour % 6) % 6 or 6)
    ends = [nxt] + [(utc_now - timedelta(days=k)).replace(hour=6, minute=0, second=0, microsecond=0)
                    for k in range(1, 8 if last is None else 1)]
    for end in ends:
        page = _get(f"{NOHRSC}?region=National&var=snowdepth&dy={end.year}&dm={end.month}&dd={end.day}&dh={end.hour}"
                    f"&units=e&sort=value&filter=0", timeout=120, raw=True).decode("utf-8", "replace")
        for lat, lon, sid, when, val, elev, desc in pat.findall(page):
            if not (sid.endswith("_MADIS") or not (re.match(r"^[A-Z]{2,3}-[A-Z]{2}-\d+", sid)
                                                   or re.fullmatch(r"[A-Z]{4}\d", sid))):
                continue
            try:
                lat, lon, v = float(lat), float(lon), float(val)
                t = datetime.strptime(when.strip(), "%Y-%m-%d %H")
                e_ft = float(elev)
            except ValueError:
                continue
            if not (0 <= v <= 500):
                continue
            base = sid[:-6] if sid.endswith("_MADIS") else sid
            trip_key = base.upper()
            if trip_key not in meta:
                st = _state_of(lat, lon)
                if st is None:
                    if lon < -130 and lat > 54 and lon < -141:
                        st = "AK"
                    else:
                        meta[trip_key] = None      # Canada: BC pillows and ECCC come from their own sources
                        continue
                tz = _US_TZ.get(st, float(max(-10, min(-5, round(lon / 15)))))
                meta[trip_key] = (st, tz, desc.strip().title() or base, lat, lon, e_ft)
            if meta[trip_key] is None:
                continue
            st, tz, name, la, lo, e_ft = meta[trip_key]
            trip = f"{trip_key}:{st}:NOHRSC"
            raw.setdefault(trip, {"SNWD": {}})["SNWD"][(t + timedelta(hours=tz)).replace(minute=0)] = (0, v)
    stations = [_station(f"{k}:{m[0]}:NOHRSC", m[2], m[0], m[3], m[4], m[5] / 3.28084, m[1], "nohrsc")
                for k, m in meta.items() if m and f"{k}:{m[0]}:NOHRSC" in raw]
    return stations, {t: _finish(v) for t, v in raw.items()}


def fetch_all(utc_now, load_cache, save_cache, merge_series, hourly_days, full_refresh_days, cache_dir, only=None):
    """Fetch every network, merge with its cache, and return (stations, hourly). Never raises.

    New readings always merge into the cache (several networks only serve their last day or week, so
    history here is built up across runs). The weekly "full" pass only reaches further back."""
    stations, hourly = [], {}
    oldest = utc_now - timedelta(days=hourly_days, hours=12)
    for net in NETS:
        if only and net not in only:
            continue
        t0 = time.monotonic()
        name = f"world_{net.lower()}"
        cached, full_at = load_cache(name, 1)
        cached = cached or {}
        full = full_at is None or utc_now - full_at > timedelta(days=full_refresh_days)
        st_file = cache_dir / f"{name}_stations.json"
        try:
            last = max((max(v) for s in cached.values() for v in s.values() if v), default=None)
            # cache keys are local standard time (UTC+9 to UTC-8 here); start early enough for all of them
            since = (utc_now - timedelta(days=hourly_days)) if (full or last is None) else (last - timedelta(hours=15))
            if net == "SLF":
                # the all-station feed covers only 24 h; after a longer gap, fetch each station's last week
                gap = last is None or (utc_now + timedelta(hours=1)) - last > timedelta(hours=20)
                st, hv = fetch_slf(utc_now, full or gap)
            elif net == "GEO":
                st, hv = fetch_geo(utc_now, since)
            elif net == "BC":
                st, hv = fetch_bc(utc_now, since)
            elif net == "ECCC":
                st, hv = fetch_eccc(utc_now, max(since, utc_now - timedelta(days=3)))
            elif net == "JMA":
                st, hv = fetch_jma(utc_now, since)
            elif net == "AEMET":
                st, hv = fetch_aemet(utc_now)
            elif net == "DMC":
                st, hv = fetch_dmc(utc_now)
            elif net == "CRYO":
                st, hv = fetch_cryo(utc_now, full)
            elif net == "NWS":
                st, hv = fetch_nws(utc_now, full)
            elif net == "RAWS":
                st, hv = fetch_raws(utc_now, since, cache_dir)
            elif net == "CDEC":
                st, hv = fetch_cdec(utc_now, since)
            elif net == "COCO":
                st, hv = fetch_coco(utc_now, last, cache_dir)
            elif net == "NOHRSC":
                st, hv = fetch_nohrsc(utc_now, last, cache_dir)
            else:
                st, hv = fetch_ghcn(utc_now)
            ok = True
        except Exception as e:  # noqa: BLE001  one network failing must not stop the others
            if isinstance(e, NotDue):
                print(f"World: {net}: {e}; showing cached sites", flush=True)
            else:
                print(f"World: {net}: {e}; keeping cached data", flush=True)
            ok, hv = False, {}
            try:
                st = json.loads(st_file.read_text())
            except Exception:  # noqa: BLE001
                st = []
        merged = merge_series(cached, hv, oldest)
        try:
            save_cache(name, merged, utc_now if (full and ok) else (full_at or utc_now), 1)
            if ok and st:
                cache_dir.mkdir(parents=True, exist_ok=True)
                st_file.write_text(json.dumps(st, separators=(",", ":")))
        except Exception as e:  # noqa: BLE001
            print(f"Cache: could not save {net}: {e}", flush=True)
        have = [s for s in st if merged.get(s["t"])]
        stations += have
        hourly.update({s["t"]: merged[s["t"]] for s in have})
        print(f"World: {net}: {len(have)} stations ({time.monotonic() - t0:.0f} s)", flush=True)
    return stations, hourly
