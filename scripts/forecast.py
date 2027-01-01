"""7-day forecast snowfall at each snow site, from Open-Meteo (best-match model blend, free tier).

Run after update_snow_depth.py. Each site is refreshed about every 12 hours, oldest first, up to
FC_PER_RUN sites per run in batches (Open-Meteo's free tier allows 600 locations a minute and 10,000
a day, shared with the modeled wind). CoCoRaHS sites are left out (too many, and in towns).
Run after ndfd.py: for sites on the NWS grid (continental US) the first 72 hours come from the NWS
forecast (data/ndfd/snow_{24,48,72}_v.png sampled at the site), so the site numbers match the map
layer; Open-Meteo then supplies the day 4-7 outlook. Outside the NWS grid, all 7 days are Open-Meteo.
Writes to <out>/:
  forecast.json      {"nws": {"issued", "start"}, "sites": {trip: {"s": first hour (UTC ISO), "h": 3,
                      "sf": [3-hour Open-Meteo snowfall, mm], "nws": [0-24, 24-48, 48-72 h NWS snowfall, mm]}}}
  forecast_sum.json  {trip: [next 24 h, 48 h, 72 h, 7 days snowfall in mm, 1 if NWS else 0]}

usage: python scripts/forecast.py OUT_DIR CACHE_DIR
"""
import json
import math
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

API = os.environ.get("OPEN_METEO_API", "https://api.open-meteo.com/v1") + "/forecast"
PER_RUN = int(os.environ.get("FC_PER_RUN", "300"))
EVERY_H = float(os.environ.get("FC_EVERY_H", "12"))
BATCH = 100
UA = {"User-Agent": "snotel-plot (https://hydrotylerking.github.io/snotel-plot/)"}


def main(out, cache):
    out, cache = Path(out), Path(cache) / "forecast"
    cache.mkdir(parents=True, exist_ok=True)
    cf = cache / "fc.json"
    try:
        fc = json.loads(cf.read_text())
    except Exception:  # noqa: BLE001
        fc = {}
    try:
        m = json.loads((out / "snow_depth.json").read_text())
    except Exception as e:  # noqa: BLE001
        print(f"Forecast: no map data ({e})", flush=True)
        return
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    sites = [s for s in m.get("stations", []) if s.get("src") != "coco" and s.get("lat") is not None]
    keep = {s["t"] for s in sites}
    fc = {t: v for t, v in fc.items() if t in keep}
    age = lambda s: datetime.strptime(fc[s["t"]]["at"], "%Y-%m-%dT%H:%M") if s["t"] in fc else datetime(2000, 1, 1)
    due = sorted((s for s in sites if now - age(s) >= timedelta(hours=EVERY_H)), key=age)[:PER_RUN]
    done = 0
    for i in range(0, len(due), BATCH):
        grp = due[i:i + BATCH]
        q = {"latitude": ",".join(f"{s['lat']:.4f}" for s in grp),
             "longitude": ",".join(f"{s['lon']:.4f}" for s in grp),
             "elevation": ",".join(str(round((s.get("e") or 0) * 0.3048)) if s.get("e") else "nan" for s in grp),
             "hourly": "snowfall", "forecast_days": 7, "timezone": "GMT"}
        try:
            req = urllib.request.Request(f"{API}?{urllib.parse.urlencode(q)}", headers=UA)
            with urllib.request.urlopen(req, timeout=120) as r:
                d = json.load(r)
        except urllib.error.HTTPError as e:
            print(f"Forecast: Open-Meteo {e.code}; stopping for this run", flush=True)
            break
        except Exception as e:  # noqa: BLE001
            print(f"Forecast: {e}; stopping for this run", flush=True)
            break
        d = d if isinstance(d, list) else [d]
        for s, x in zip(grp, d):
            h = x.get("hourly") or {}
            t0, sf = (h.get("time") or [None])[0], h.get("snowfall") or []
            if not t0:
                continue
            three = [round(sum((v or 0) for v in sf[k:k + 3]) * 10, 1) for k in range(0, len(sf), 3)]   # cm -> mm
            fc[s["t"]] = {"at": now.strftime("%Y-%m-%dT%H:%M"), "s": t0 + "Z", "h": 3, "sf": three}
            done += 1
        if i + BATCH < len(due):
            time.sleep(12)      # stay under 600 locations a minute
    cf.write_text(json.dumps(fc, separators=(",", ":")))
    print(f"Forecast: refreshed {done} of {len(due)} due sites; {len(fc)} sites have a forecast", flush=True)

    nws, nws_meta = nws_at_sites(out / "ndfd", sites), None
    try:
        nm = json.loads((out / "ndfd" / "meta.json").read_text())
        nws_meta = {"issued": nm["issued"], "start": nm["spans"]["24"][0]}
    except Exception:  # noqa: BLE001
        nws = {}
    nws_start = datetime.strptime(nws_meta["start"], "%Y-%m-%dT%H:%MZ") if nws_meta else None
    print(f"Forecast: NWS snowfall sampled at {len(nws)} sites", flush=True)

    # outputs: drop hours already past
    sites_out, summ = {}, {}
    for t in set(fc) | set(nws):
        v = fc.get(t)
        if not v:
            c = nws[t]
            sites_out[t] = {"nws": [c[0], round(c[1] - c[0], 1), round(c[2] - c[1], 1)]}
            summ[t] = c + [c[2], 1]
            continue
        start = datetime.strptime(v["s"], "%Y-%m-%dT%H:%MZ")
        skip = max(0, int((now - start).total_seconds() // (3 * 3600)))
        sf = v["sf"][skip:]
        if len(sf) < 8:
            continue
        s0 = start + timedelta(hours=3 * skip)
        sites_out[t] = {"s": s0.strftime("%Y-%m-%dT%H:%MZ"), "h": 3, "sf": sf}
        if t in nws:
            c = nws[t]
            sites_out[t]["nws"] = [c[0], round(c[1] - c[0], 1), round(c[2] - c[1], 1)]
            # Open-Meteo outlook for 72-168 h after the NWS forecast start
            lo, hi = nws_start + timedelta(hours=72), nws_start + timedelta(hours=168)
            late = sum(x for k, x in enumerate(sf) if lo <= s0 + timedelta(hours=3 * k) < hi)
            summ[t] = c + [round(c[2] + late, 1), 1]
        else:
            summ[t] = [round(sum(sf[:n]), 1) for n in (8, 16, 24)] + [round(sum(sf), 1), 0]
    (out / "forecast.json").write_text(json.dumps({"model": "Open-Meteo best match", "nws": nws_meta, "sites": sites_out}, separators=(",", ":")))
    (out / "forecast_sum.json").write_text(json.dumps(summ, separators=(",", ":")))


def nws_at_sites(d, sites):
    """Cumulative NWS snowfall (mm) at 24, 48, 72 h for each site inside the NWS grid, read from the
    lossless value images ndfd.py writes (mm in red*256 + green; alpha 0 outside the grid)."""
    try:
        from PIL import Image
        meta = json.loads((d / "meta.json").read_text())
        ims = [Image.open(d / f"snow_{k}_v.png").convert("RGBA") for k in ("24", "48", "72")]
    except Exception as e:  # noqa: BLE001
        print(f"Forecast: no NWS grid ({e})", flush=True)
        return {}
    (S, W), (N, E) = meta["bounds"]
    w, h = ims[0].size
    px = [im.load() for im in ims]
    my = lambda lat: math.log(math.tan(math.pi / 4 + math.radians(lat) / 2))
    res = {}
    for s in sites:
        lat, lon = s["lat"], s["lon"]
        if not (S < lat < N and W < lon < E):
            continue
        x = min(w - 1, int((lon - W) / (E - W) * w))
        y = min(h - 1, int((my(N) - my(lat)) / (my(N) - my(S)) * h))
        v = [p[x, y] for p in px]
        if any(q[3] == 0 for q in v):
            continue
        res[s["t"]] = [round(q[0] * 256 + q[1], 1) for q in v]
    return res


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
