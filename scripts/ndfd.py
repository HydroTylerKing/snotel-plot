"""NWS forecast snowfall (NDFD, continental US, 2.5 km) as map layers.

Downloads the NDFD snow amount grids for days 1-3 (6-hour periods), sums them into the next 24 h,
24-48 h, 48-72 h and the 72-hour total, and writes colored Web Mercator PNGs to <out>/ndfd/:
  snow_d1.png, snow_d2.png, snow_d3.png, snow_72.png, meta.json
Rebuilt when NWS issues a new forecast (about hourly); the last good set is kept in the cache.

usage: python scripts/ndfd.py OUT_DIR CACHE_DIR
"""
from datetime import timedelta
import json
import math
import os
import shutil
import sys
import tempfile
import urllib.request
from pathlib import Path

import numpy as np
import pygrib
from PIL import Image
from pyproj import Proj

URL = os.environ.get("NDFD_SNOW_URL",
                     "https://tgftp.nws.noaa.gov/SL.us008001/ST.opnl/DF.gr2/DC.ndfd/AR.conus/VP.001-003/ds.snow.bin")
UA = {"User-Agent": "snotel-plot (https://hydrotylerking.github.io/snotel-plot/)"}
WEST, EAST, SOUTH, NORTH = -125.0, -66.5, 24.5, 50.0      # image extent (continental US)
WIDTH = 2000
# forecast snowfall, upper edges in inches (amounts under 0.1 in are clear)
BINS = [(1, (215, 227, 238)), (2, (181, 202, 255)), (3, (143, 179, 255)), (4, (127, 151, 255)),
        (6, (171, 207, 99)), (8, (232, 245, 158)), (12, (255, 250, 20)), (18, (255, 209, 33)),
        (24, (255, 163, 10)), (36, (255, 76, 0)), (1e9, (200, 0, 160))]


def mercator_grid():
    my = lambda lat: math.log(math.tan(math.pi / 4 + math.radians(lat) / 2))
    top, bot = my(NORTH), my(SOUTH)
    h = round(WIDTH * (top - bot) / math.radians(EAST - WEST))
    ys = top - (np.arange(h) + 0.5) / h * (top - bot)
    lats = np.degrees(2 * np.arctan(np.exp(ys)) - math.pi / 2)
    lons = WEST + (np.arange(WIDTH) + 0.5) / WIDTH * (EAST - WEST)
    return np.meshgrid(lons, lats)


def colorize(a):
    rgba = np.zeros(a.shape + (4,), dtype=np.uint8)
    lo = 0.1
    for hi, col in BINS:
        m = (a >= lo) & (a < hi) if lo == 0.1 else (a >= lo) & (a < hi)
        rgba[m, :3] = col
        rgba[m, 3] = 235
        lo = hi
    return Image.fromarray(rgba, "RGBA")


def main(out, cache):
    out, cache = Path(out) / "ndfd", Path(cache) / "ndfd"
    cache.mkdir(parents=True, exist_ok=True)
    meta_c = cache / "meta.json"
    try:
        m0 = json.loads(meta_c.read_text())
        have = m0.get("issued") if m0.get("cum") else None
    except Exception:  # noqa: BLE001
        have = None
    try:
        with urllib.request.urlopen(urllib.request.Request(URL, headers=UA), timeout=180) as r:
            data = r.read()
        with tempfile.NamedTemporaryFile(suffix=".bin") as f:
            f.write(data); f.flush()
            g = pygrib.open(f.name)
            msgs = list(g)
            issued = msgs[0].analDate
            if have != issued.strftime("%Y-%m-%dT%H:%MZ"):
                m0 = msgs[0]
                p = Proj(m0.projparams)
                x0, y0 = p(m0["longitudeOfFirstGridPointInDegrees"] - 360, m0["latitudeOfFirstGridPointInDegrees"])
                dx, nx, ny = m0["DxInMetres"], m0["Nx"], m0["Ny"]
                lon, lat = mercator_grid()
                x, y = p(lon, lat)
                ii = np.rint((x - x0) / dx).astype(int)
                jj = np.rint((y - y0) / dx).astype(int)
                inside = (ii >= 0) & (ii < nx) & (jj >= 0) & (jj < ny)
                ii, jj = np.clip(ii, 0, nx - 1), np.clip(jj, 0, ny - 1)
                sums = {k: np.zeros((ny, nx), np.float32) for k in ("d1", "d2", "d3")}
                seen = {k: 0 for k in sums}
                span = {}
                for m in msgs:
                    # end of the 6-h period in hours after issuance; endStep is in hours or, with newer
                    # eccodes, a string like "450m" (minutes)
                    es = str(m["endStep"])
                    end = float(es[:-1]) / 60 if es.endswith("m") else float(es)
                    # keep the standard periods ending at 00/06/12/18Z (skips an overlapping partial period)
                    if (issued + timedelta(hours=end)).hour % 6 or (issued + timedelta(hours=end)).minute:
                        continue
                    # 6-h periods start on 00/06/12/18Z, so allow up to 3 h past each 24-h mark
                    k = "d1" if end <= 27 else "d2" if end <= 51 else "d3" if end <= 75 else None
                    if k is None:
                        continue
                    v = np.ma.filled(m.values.astype(np.float32), np.nan) / 0.0254      # m -> in
                    sums[k] += np.nan_to_num(v)
                    t1 = issued + timedelta(hours=end)
                    a0, a1 = span.get(k, (t1 - timedelta(hours=6), t1))
                    span[k] = (min(a0, t1 - timedelta(hours=6)), max(a1, t1))
                    seen[k] += 1
                # cumulative snowfall over the next 24, 48 and 72 hours
                cum = {"24": sums["d1"], "48": sums["d1"] + sums["d2"], "72": sums["d1"] + sums["d2"] + sums["d3"]}
                for f in cache.glob("snow_*.png"):
                    f.unlink()
                for k, a in cum.items():
                    img = a[jj, ii]
                    img[~inside] = 0
                    colorize(img).quantize(colors=16, method=Image.Quantize.FASTOCTREE).save(cache / f"snow_{k}.png")
                    # lossless values for map taps: mm as 16 bits in red (high) and green (low); alpha 0 outside
                    v = np.clip(np.rint(img * 25.4), 0, 65535).astype(np.uint16)
                    rgba = np.zeros(img.shape + (4,), np.uint8)
                    rgba[..., 0], rgba[..., 1], rgba[..., 3] = v >> 8, v & 255, np.where(inside, 255, 0)
                    Image.fromarray(rgba, "RGBA").save(cache / f"snow_{k}_v.png", optimize=True)
                meta = {"issued": issued.strftime("%Y-%m-%dT%H:%MZ"), "bounds": [[SOUTH, WEST], [NORTH, EAST]],
                        "periods": {k: seen[k] for k in ("d1", "d2", "d3")},
                        "cum": True, "values": {"units": "mm"},
                        "spans": {k: [min(span[d][0] for d in ds if d in span).strftime("%Y-%m-%dT%H:%MZ"),
                                      max(span[d][1] for d in ds if d in span).strftime("%Y-%m-%dT%H:%MZ")]
                                  for k, ds in (("24", ["d1"]), ("48", ["d1", "d2"]), ("72", ["d1", "d2", "d3"]))
                                  if any(d in span for d in ds)},
                        "bins": [b[0] for b in BINS[:-1]], "colors": [b[1] for b in BINS],
                        "credit": "NWS National Digital Forecast Database (NDFD) snow amount"}
                meta_c.write_text(json.dumps(meta))
                print(f"NDFD: forecast snowfall layers for the forecast issued {meta['issued']}", flush=True)
            else:
                print(f"NDFD: forecast issued {have} is still the newest", flush=True)
    except Exception as e:  # noqa: BLE001
        print(f"NDFD: could not build layers: {e}", flush=True)
    if meta_c.exists():
        out.mkdir(parents=True, exist_ok=True)
        for f in cache.iterdir():
            shutil.copy2(f, out / f.name)


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
