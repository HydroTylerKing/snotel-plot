"""NOAA NOHRSC SNODAS snow depth as map layers.

Once a day, downloads the newest SNODAS grids (NSIDC G02158, masked continental US, 1 km) for that day
and the day before, and writes to <out>/snodas/:
  depth.png   snow depth, colored, transparent where there is no snow
  change.png  24-hour change in snow depth
  meta.json   date, image bounds and the color scales (shared with the map's legend)
Images are reprojected to Web Mercator at about 2 km, so Leaflet can place them with plain bounds.
The finished files are kept in the cache and copied out on every run, so the map always has a layer.

usage: python scripts/snodas.py OUT_DIR CACHE_DIR
"""
import gzip
import io
import json
import math
import os
import shutil
import sys
import tarfile
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
from PIL import Image

BASE = os.environ.get("SNODAS_BASE", "https://noaadata.apps.nsidc.org/NOAA/G02158/masked")
COLS, ROWS = 6935, 3351
WEST, EAST, SOUTH, NORTH = -124.733333333328, -66.9416666666640, 24.9499999999990, 52.8749999999979
UA = {"User-Agent": "snotel-plot (https://hydrotylerking.github.io/snotel-plot/)"}

# color scales: (upper edge in inches, rgb); values at or below 0 are transparent
DEPTH_BINS = [(1, (226, 236, 248)), (3, (198, 219, 239)), (6, (158, 202, 225)), (12, (107, 174, 214)),
              (24, (66, 146, 198)), (36, (33, 113, 181)), (48, (8, 81, 156)), (72, (84, 39, 143)),
              (96, (122, 1, 119)), (1e9, (73, 0, 106))]
CHANGE_BINS = [(-12, (140, 81, 10)), (-6, (191, 129, 45)), (-3, (223, 194, 125)), (-1, (246, 232, 195)),
               (1, None), (3, (199, 234, 229)), (6, (128, 205, 193)), (12, (53, 151, 143)), (1e9, (1, 102, 94))]


# Same diverging ramp (inches) the map uses for the stations' measured change (index.html RAMP), so the
# modeled and observed change share one color scale. Changes within +/-CHANGE_CLEAR inches are left clear.
RAMP = [(-12, (142, 27, 27)), (-6, (214, 66, 45)), (-2, (244, 165, 130)), (0, (226, 226, 226)),
        (2, (146, 197, 222)), (6, (59, 139, 194)), (12, (18, 63, 122))]
CHANGE_CLEAR = 1.0


def colorize_ramp(a):
    xs = [r[0] for r in RAMP]
    x = np.clip(np.nan_to_num(a), xs[0], xs[-1])
    rgba = np.zeros(a.shape + (4,), dtype=np.uint8)
    for j in range(3):
        rgba[..., j] = np.rint(np.interp(x, xs, [r[1][j] for r in RAMP]))
    rgba[..., 3] = np.where(np.isfinite(a) & (np.abs(np.nan_to_num(a)) >= CHANGE_CLEAR), 255, 0)
    return Image.fromarray(rgba, "RGBA")


def url_for(day):
    return f"{BASE}/{day:%Y}/{day:%m_%b}/SNODAS_{day:%Y%m%d}.tar"


def fetch(day):
    req = urllib.request.Request(url_for(day), headers=UA)
    with urllib.request.urlopen(req, timeout=300) as r:
        return r.read()


def depth_grid(tar_bytes):
    """Snow depth (product 1036) in inches, NaN where there is no data."""
    with tarfile.open(fileobj=io.BytesIO(tar_bytes)) as tf:
        name = next(n for n in tf.getnames() if "11036" in n and n.endswith(".dat.gz"))
        raw = gzip.decompress(tf.extractfile(name).read())
    a = np.frombuffer(raw, dtype=">i2").reshape(ROWS, COLS).astype(np.float32)
    a[a == -9999] = np.nan
    return a / 25.4            # mm -> in


def to_mercator(a, step=2):
    """Block-average by `step`, then resample rows so the image is evenly spaced in Web Mercator."""
    r, c = (a.shape[0] // step) * step, (a.shape[1] // step) * step
    b = a[:r, :c].reshape(r // step, step, c // step, step)
    with np.errstate(invalid="ignore"):
        b = np.nanmean(np.nanmean(b, axis=3), axis=1)
    h_src, w = b.shape
    my = lambda lat: math.log(math.tan(math.pi / 4 + math.radians(lat) / 2))
    top, bot = my(NORTH), my(SOUTH)
    h = round(w * (top - bot) / math.radians(EAST - WEST))
    ys = top - (np.arange(h) + 0.5) / h * (top - bot)
    lats = np.degrees(2 * np.arctan(np.exp(ys)) - math.pi / 2)
    rows = np.clip(((NORTH - lats) / (NORTH - SOUTH) * h_src).astype(int), 0, h_src - 1)
    return b[rows]


def colorize(a, bins, zero_clear=True):
    rgba = np.zeros(a.shape + (4,), dtype=np.uint8)
    lo = -np.inf
    for hi, col in bins:
        m = (a > lo) & (a <= hi) & np.isfinite(a)
        if col is not None:
            rgba[m, :3] = col
            rgba[m, 3] = 255
        lo = hi
    if zero_clear:
        rgba[~(a > 0.05)] = 0
    return Image.fromarray(rgba, "RGBA")


def save_values(a, path, offset=0):
    """Lossless value grid for map clicks: mm (+offset) as a 16-bit number in red (high byte) and
    green (low byte); alpha 0 where there is no data. The page reads a pixel back from a canvas."""
    v = np.where(np.isfinite(a), np.round(a * 25.4) + offset, -1)
    ok = (v >= 0) & (v <= 65535)
    v = np.clip(v, 0, 65535).astype(np.uint16)
    rgba = np.zeros(a.shape + (4,), dtype=np.uint8)
    rgba[..., 0] = v >> 8
    rgba[..., 1] = v & 255
    rgba[..., 3] = np.where(ok, 255, 0)
    rgba[~ok, :3] = 0
    Image.fromarray(rgba, "RGBA").save(path, optimize=True)


def save_png(img, path):
    img.quantize(colors=16, method=Image.Quantize.FASTOCTREE).save(path, optimize=False)


def main(out, cache):
    out, cache = Path(out) / "snodas", Path(cache) / "snodas"
    cache.mkdir(parents=True, exist_ok=True)
    meta_c = cache / "meta.json"
    have = None
    try:
        m = json.loads(meta_c.read_text())
        if m.get("ramp") == "station" and (cache / "depth_v.png").exists():
            have = m.get("date")
    except Exception:  # noqa: BLE001
        pass
    today = datetime.now(timezone.utc).date()
    newest = None
    for k in range(0, 4):
        day = today - timedelta(days=k)
        if have and day.isoformat() <= have:
            break
        try:
            cur = fetch(day)
            newest = day
            break
        except Exception:  # noqa: BLE001
            continue
    if newest:
        try:
            d1 = depth_grid(cur)
            d0 = None
            try:
                d0 = depth_grid(fetch(newest - timedelta(days=1)))
            except Exception as e:  # noqa: BLE001
                print(f"SNODAS: no previous day for the change layer ({e})", flush=True)
            dm = to_mercator(d1)
            save_png(colorize(dm, DEPTH_BINS), cache / "depth.png")
            save_values(dm, cache / "depth_v.png")
            if d0 is not None:
                ch = to_mercator(d1 - d0)
                ch[~(np.isfinite(ch))] = np.nan
                colorize_ramp(ch).quantize(colors=64, method=Image.Quantize.FASTOCTREE).save(cache / "change.png")
                save_values(ch, cache / "change_v.png", offset=32768)
            meta = {"date": newest.isoformat(), "valid": f"{newest.isoformat()}T06:00Z",
                    "bounds": [[SOUTH, WEST], [NORTH, EAST]], "change": d0 is not None, "values": {"units": "mm", "change_offset": 32768}, "ramp": "station", "change_clear": CHANGE_CLEAR,
                    "depth_bins": [b[0] for b in DEPTH_BINS[:-1]], "depth_colors": [b[1] for b in DEPTH_BINS],
                    "change_bins": [b[0] for b in CHANGE_BINS[:-1]], "change_colors": [b[1] for b in CHANGE_BINS],
                    "credit": "NOAA NOHRSC SNODAS via NSIDC (G02158)"}
            meta_c.write_text(json.dumps(meta))
            print(f"SNODAS: layers for {newest} written", flush=True)
        except Exception as e:  # noqa: BLE001
            print(f"SNODAS: could not build layers: {e}", flush=True)
    elif have:
        print(f"SNODAS: {have} is still the newest", flush=True)
    if meta_c.exists():
        out.mkdir(parents=True, exist_ok=True)
        for f in ("depth.png", "change.png", "depth_v.png", "change_v.png", "meta.json"):
            if (cache / f).exists():
                shutil.copy2(cache / f, out / f)


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
