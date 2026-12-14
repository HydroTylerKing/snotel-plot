"""Experimental weather-based instability for one site: a count of avalanche red flags.

Uses hourly snow depth, SWE (when measured) and air temperature from the station, plus modeled wind
80 m above the ground (Open-Meteo, HRRR in the lower 48). Each red flag is a yes/no test on the
record; the site's instability is how many are up (0-9). The flags and their thresholds were
chosen and tuned against three winters (2023-24 to 2025-26) of avalanche center forecasts from the
avalanche.org map layer, paired with 144 SNOTEL sites: they were fitted on the first two winters and
checked on the third. See stability.html for the results.

  new72     >= 10 cm of new snow in 72 h
  water72   >= 15 mm of water gained in 72 h (with at least 5 cm of new snow)
  big24     >= 30 cm of new snow in 24 h, within the last 48 h
  rate      precipitation >= 1 mm of water an hour (3-h average) in the last 12 h
  gain7     snow depth up >= 20 cm in 7 days
  wind      modeled 80-m wind >= 14 m/s (31 mph) in at least one hour of the last 48 h, with >= 2 cm of
            new snow in 72 h (strong enough to drift new snow into wind slabs and cornices)
  facet     buried facet-forming layer: from the season's daily record, a spell of >= 5 facet-forming
            days (gradient > 10 degC/m over a pack < 150 cm) on the snow surface, then buried by >= 15 cm
            of new snow, in the last 60 days and with < 100 cm of snow on top
  facetload a buried facet-forming layer (above) plus >= 15 mm of water gained in 72 h (with new snow)
  basalload load on a basal layer with potential for facets (depth hoar): this season, >= 10 days when
            the pack was 5-100 cm deep and (0 degC - daily mean air temperature) / depth > 20 degC/m
            (ground assumed at 0 degC; soil sensors under snow average ~0.5 degC, so they changed
            nothing in the test), then >= 20 mm of water added in 7 days. The basal layer is kept all
            season (until melt-out), unlike the buried surface layers above.

The facet flags describe weather favorable for faceting; a station can't show whether facets formed.

Counts line up with forecast danger as: 0-2 flags most often Moderate, 3-7 Considerable, 8-9 High.

Loaded aspects: the downwind direction of the last 48 h of drifting wind (80-m wind >= 8 m/s, each hour
weighted by (speed - 8 + 0.5)^3). Slabs and cornices build on slopes facing that way (lee slopes).
In the test this direction was one of the forecasters' wind-slab aspects 95% of the time, but always
guessing "north" scored 94% (centers usually list 5-6 aspects), so it shows no added skill there; it
is physically based guidance, not a validated aspect forecast.
Rain on snow, melt and no-refreeze are still detected for the plot notes but are not counted: in the
test they were no better than chance against the forecasts. A point station cannot see wind loading,
terrain or what is in the snowpack, and the modeled wind is a ~3 km grid value, so this is not an
avalanche forecast.

The same rules are implemented in JavaScript in plot.html (stabilityOf); keep the two in step.
"""
from __future__ import annotations

import math
from datetime import date as _date, datetime as _datetime, timedelta as _td


def _r(x):
    """Round half up (matches JavaScript Math.round)."""
    return int(math.floor(x + 0.5))

FLAGS = ["new72", "water72", "big24", "rate", "gain7", "wind", "facet", "facetload", "basalload"]
BASAL_HS_CM, BASAL_GRAD, BASAL_DAYS, BASAL_LOAD7_MM = 100, 20, 10, 20
WIND_FLAG_MS, WIND_DRIFT_MS = 14.0, 8.0
# Count bands (upper bound inclusive) and the forecast danger most often issued at that count
CATS = [(0, "stable", "No red flags"), (2, "some", "1-2 red flags"),
        (7, "unstable", "3-7 red flags"), (9, "very", "8-9 red flags")]
TYPICAL = {0: "Moderate", 1: "Moderate", 2: "Moderate", 3: "Considerable", 4: "Considerable", 5: "Considerable",
           6: "Considerable", 7: "Considerable", 8: "High", 9: "High"}


def lee_direction(mu, md, i, hours=48):
    """Downwind direction (deg, 0 = north) of the drifting wind over the hours ending at i, and the
    share of transport it holds (1 = all from one direction); None without drifting wind."""
    x = y = tot = 0.0
    for j in range(max(0, i - hours + 1), i + 1):
        u, d = mu[j], md[j]
        if u is None or d is None or u < WIND_DRIFT_MS:
            continue
        q = (u - WIND_DRIFT_MS + 0.5) ** 3
        a = math.radians(d) + math.pi          # wind blows FROM d; snow lands downwind
        x += q * math.sin(a); y += q * math.cos(a); tot += q
    if tot <= 0:
        return None
    return (math.degrees(math.atan2(x, y)) + 360) % 360, math.hypot(x, y) / tot


def _median5(x):
    out = [None] * len(x)
    for i, v in enumerate(x):
        if v is None:
            continue
        w = sorted(y for y in x[max(0, i - 2): i + 3] if y is not None)
        out[i] = w[len(w) // 2] if len(w) >= 3 else v
    return out


def _wmin(x, i, n):
    vals = [y for y in x[max(0, i - n): i + 1] if y is not None]
    return min(vals) if vals else None


def _wmax(x, i, n):
    vals = [y for y in x[max(0, i - n): i + 1] if y is not None]
    return max(vals) if vals else None


def _depth_pts(h):
    return 0 if h is None or h < 10 else 1 if h < 20 else 2 if h < 30 else 3 if h < 50 else 4


def _swe_pts(s):
    return 0 if s is None or s < 8 else 1 if s < 15 else 2 if s < 25 else 3 if s < 45 else 4


def _decay(age):
    return 1.0 if age <= 12 else 0.6 if age <= 36 else 0.3 if age <= 60 else 0.15


# Sites without a SWE sensor (most outside the US) can't raise the four water-based flags, so their
# counts run lower; their bands were fitted separately on Swiss and Austrian forecasts (2023-24, 2024-25,
# with modeled wind) and checked on 2025-26.
TYPICAL_DEPTH_ONLY = {0: "Moderate", 1: "Moderate"} | {k: "Considerable" for k in range(2, 10)}


def typical(score, depth_only=False):
    return (TYPICAL_DEPTH_ONLY if depth_only else TYPICAL)[score]


def category(score, depth_only=False):
    if depth_only:
        return (("stable", "No red flags") if score == 0 else ("some", "1 red flag") if score == 1
                else ("unstable", "2 or more red flags"))
    for hi, code, label in CATS:
        if score <= hi:
            return code, label
    return CATS[-1][1], CATS[-1][2]


# Season-long facet-forming history (daily). Tuned on 2023-24 and 2024-25 forecasts.
LAYER_SPELL, LAYER_BURY_CM, LAYER_MAX_AGE, LAYER_MAX_DEPTH_CM = 5, 15, 60, 100


def season_layers(d_in, a_f):
    """Daily snow depth (in) and mean air temperature (degF) from the start of the season.
    Returns, for each day, None (no depth that day) or (active layers, burials that day) where each
    layer is (facet-forming days in its spell, day index it was buried, snow height under it in cm)."""
    hs = [None if v is None else v * 2.54 for v in d_in]
    ta = [None if v is None else (v - 32) * 5 / 9 for v in a_f]
    out = []; surf = 0; acc = 0.0; layers = []; prev = None
    for k in range(len(hs)):
        h = hs[k]
        if h is None:
            out.append(None); continue
        if h < 5:                                  # no snowpack: start over
            surf = 0; acc = 0.0; layers = []; prev = h; out.append(([], [])); continue
        g = (h - prev) if prev is not None else 0.0
        if g >= 2:
            acc += g                               # new snow piling up on the current surface
        t = ta[k]
        if t is not None and g < 2 and acc < LAYER_BURY_CM and h < 150 and (0 - t) / (h / 100) > 10:
            surf += 1                              # a facet-forming day on the surface
        new = []
        if acc >= LAYER_BURY_CM:                   # the surface is buried
            if surf >= LAYER_SPELL:
                new = [(surf, k, h - acc)]
                layers = layers + new
            surf = 0; acc = 0.0
        layers = [L for L in layers if k - L[1] <= LAYER_MAX_AGE and h - L[2] <= LAYER_MAX_DEPTH_CM and h > L[2] + 5]
        prev = h
        out.append((layers, new))
    return out


def basal_days(d_in, a_f):
    """For each day: days so far this season (reset at melt-out) favorable for basal facets (depth hoar):
    a thin pack (5-100 cm) under cold air, (0 degC - daily mean air temperature) / depth > 20 degC/m."""
    out = []; c = 0
    for v, a in zip(d_in, a_f):
        h = None if v is None else v * 2.54
        t = None if a is None else (a - 32) * 5 / 9
        if h is None:
            out.append(c); continue
        if h < 5:
            c = 0; out.append(0); continue
        if t is not None and h < BASAL_HS_CM and (0 - t) / (h / 100) > BASAL_GRAD:
            c += 1
        out.append(c)
    return out


def _season_daily(d_in, a_f, start, daily, w_in=None):
    """Daily depth, temperature and SWE for the season: the daily record, gaps filled from the hourly grid.
    Returns (first date, d list, a list, w list) or None when the hourly grid has no start time."""
    if not start:
        return None
    t0 = _datetime.strptime(start, "%Y-%m-%d %H:%M")
    byday = {}
    for i, v in enumerate(d_in):                   # from hourly: first depth / SWE of the day, mean temperature
        day = (t0 + _td(hours=i)).date()
        e = byday.setdefault(day, [None, 0.0, 0, None])
        if e[0] is None and v is not None:
            e[0] = v
        if a_f and a_f[i] is not None:
            e[1] += a_f[i]; e[2] += 1
        if e[3] is None and w_in and w_in[i] is not None:
            e[3] = w_in[i]
    hd = {k: (e[0], e[1] / e[2] if e[2] >= 12 else None, e[3]) for k, e in byday.items()}
    dd = {}
    if daily and daily.get("start") and daily.get("d"):
        d0 = _date.fromisoformat(daily["start"])
        for k, v in enumerate(daily["d"]):
            av = daily["a"][k] if daily.get("a") and k < len(daily["a"]) else None
            wv = daily["w"][k] if daily.get("w") and k < len(daily["w"]) else None
            dd[d0 + _td(days=k)] = (v, av, wv)
    days = sorted(set(dd) | set(hd))
    if not days:
        return None
    first, last = days[0], days[-1]
    n = (last - first).days + 1
    D = [None] * n; Aa = [None] * n; Wd = [None] * n
    for k in range(n):
        day = first + _td(days=k)
        v, av, wv = dd.get(day, (None, None, None))
        hv, ha, hw = hd.get(day, (None, None, None))
        D[k] = v if v is not None else hv
        Aa[k] = av if av is not None else ha
        Wd[k] = wv if wv is not None else hw
    return first, D, Aa, Wd


def analyze(d_in, w_in, a_f, latest_only=False, start=None, daily=None, mu=None, md=None, keep_flags=False):
    """d_in: snow depth (in), w_in: SWE (in), a_f: air temperature (degF), hourly lists (None = missing).
    start = the hourly grid's first time ("YYYY-MM-DD HH:MM", station standard time) and daily = the
    site's daily record {"start", "d", "a"} carry the season-long facet-forming history. mu / md:
    modeled 80-m wind speed (m/s) and direction (deg) on the same hourly grid.
    Returns {"score": [...], "events": [...], "latest": {...} or None}. With latest_only, only the
    last week is worked out (enough for the latest score) and no events are returned."""
    n = len(d_in)
    mu = mu if mu and len(mu) == n else [None] * n
    md = md if md and len(md) == n else [None] * n
    t_start = start
    sd = _season_daily(d_in, a_f, t_start, daily, w_in)
    lay = season_layers(sd[1], sd[2]) if sd else []
    bas = basal_days(sd[1], sd[2]) if sd else []

    def basal_at(i):
        """(basal facet-potential days, SWE gained in the last 7 days in mm) through the previous day."""
        if not sd or t0h is None:
            return 0, 0.0
        k = ((t0h + _td(hours=i)).date() - _td(days=1) - sd[0]).days
        if not 0 <= k < len(bas):
            return 0, 0.0
        W = sd[3]
        w7 = [x for x in W[max(0, k - 6): k + 1] if x is not None]
        l7 = (w7[-1] - min(w7)) * 25.4 if len(w7) >= 2 and W[k] is not None else 0.0
        return bas[k], l7
    t0h = _datetime.strptime(t_start, "%Y-%m-%d %H:%M") if t_start else None

    def layers_at(i):
        # layers known at hour i: from the season record through the previous complete day
        if not sd or t0h is None:
            return None
        k = ((t0h + _td(hours=i)).date() - _td(days=1) - sd[0]).days
        return lay[k] if 0 <= k < len(lay) else None
    start = max(0, n - 160) if latest_only else 0
    hs = _median5([None if v is None else v * 2.54 for v in d_in])            # cm
    swe = _median5([None if v is None else v * 25.4 for v in (w_in or [None] * n)])  # mm
    ta = [None if v is None else (v - 32) * 5 / 9 for v in (a_f or [None] * n)]      # degC

    hn24 = [None] * n; hn72 = [None] * n; ds24 = [None] * n; ds72 = [None] * n
    rate = [False] * n; rain = [False] * n; facet = [False] * n
    tmax24 = [None] * n; tmin24 = [None] * n; pdd3 = [None] * n; rise24 = [None] * n
    # 24-h mean air temperature for every hour via running sums (faceting looks back 30 days)
    ps, pc = [0.0] * (n + 1), [0] * (n + 1)
    for i in range(n):
        ps[i + 1] = ps[i] + (ta[i] if ta[i] is not None else 0.0)
        pc[i + 1] = pc[i] + (1 if ta[i] is not None else 0)
    for i in range(n):
        c = pc[i + 1] - pc[max(0, i - 23)]
        if c >= 12 and hs[i] is not None and 5 <= hs[i] < 150:
            tmean = (ps[i + 1] - ps[max(0, i - 23)]) / c
            if (0 - tmean) / (hs[i] / 100) > 10:
                facet[i] = True
    for i in range(start, n):
        if hs[i] is not None:
            hn24[i] = max(0.0, hs[i] - _wmin(hs, i, 24))
            hn72[i] = max(0.0, hs[i] - _wmin(hs, i, 72))
        if swe[i] is not None:
            ds24[i] = max(0.0, swe[i] - _wmin(swe, i, 24))
            ds72[i] = max(0.0, swe[i] - _wmin(swe, i, 72))
        if i >= 3:
            if hs[i] is not None and hs[i - 3] is not None and (hs[i] - hs[i - 3]) / 3 >= 2.5:
                rate[i] = True
            if swe[i] is not None and swe[i - 3] is not None and (swe[i] - swe[i - 3]) / 3 >= 2.5:
                rate[i] = True
        # Rain on snow: SWE up >= 5 mm in 6 h (two 0.1-in pillow steps) with no depth gain while the
        # air is above freezing, and the gain holds 3 h later (when that reading exists)
        if (i >= 6 and ta[i] is not None and ta[i] > 0.5 and swe[i] is not None and swe[i - 6] is not None
                and swe[i] - swe[i - 6] >= 5 and hs[i] is not None and hs[i - 6] is not None
                and hs[i] - hs[i - 6] <= 1 and hs[i] >= 10
                and (i + 3 >= n or swe[i + 3] is None or swe[i + 3] >= swe[i - 6] + 4)):
            rain[i] = True
        tw = [y for y in ta[max(0, i - 23): i + 1] if y is not None]
        if len(tw) >= 12:
            tmax24[i], tmin24[i] = max(tw), min(tw)
        t3 = [y for y in ta[max(0, i - 71): i + 1] if y is not None]
        if len(t3) >= 36:
            pdd3[i] = sum(max(y, 0) for y in t3) / 24 * (72 / len(t3))
        if ta[i] is not None:
            lo = _wmin(ta, i, 24)
            rise24[i] = ta[i] - lo if lo is not None else None

    # faceting hours in the last 30 days (prefix sums)
    pf = [0] * (n + 1)
    for i in range(n):
        pf[i + 1] = pf[i] + (1 if facet[i] else 0)

    def redflags(i):
        """The red flags up at hour i, in FLAGS order, plus details for the notes."""
        g = lambda x: x if x is not None else 0
        hn24max48 = max(g(hn24[j]) for j in range(max(0, i - 48), i + 1))
        srate12 = 0.0
        for j in range(max(3, i - 12), i + 1):
            if swe[j] is not None and swe[j - 3] is not None:
                srate12 = max(srate12, (swe[j] - swe[j - 3]) / 3)
        gain7 = hs[i] - hs[i - 168] if i >= 168 and hs[i] is not None and hs[i - 168] is not None else None
        fdays = (pf[i + 1] - pf[max(0, i - 720)]) / 24
        L = layers_at(i)
        nb, l7 = basal_at(i)
        wwin = [mu[j] for j in range(max(0, i - 47), i + 1) if mu[j] is not None]
        wmax = max(wwin) if wwin else None
        up = {
            "new72": g(hn72[i]) >= 10,
            "water72": g(ds72[i]) >= 15 and g(hn72[i]) >= 5,
            "big24": hn24max48 >= 30,
            "rate": srate12 >= 1,
            "gain7": gain7 is not None and gain7 >= 20,
            "wind": wmax is not None and wmax >= WIND_FLAG_MS and g(hn72[i]) >= 2,
            "facet": bool(L and L[0]),
            "facetload": bool(L and L[0]) and g(ds72[i]) >= 15 and g(hn72[i]) >= 5,
            "basalload": nb >= BASAL_DAYS and l7 >= BASAL_LOAD7_MM,
        }
        det = {"layers": (L[0] if L else []), "hs": hs[i],
               "hn72": g(hn72[i]), "ds72": g(ds72[i]), "hn24max48": hn24max48, "srate12": srate12,
               "gain7": gain7, "fdays": fdays, "wmax": wmax, "nb": nb, "l7": l7}
        return [k for k in FLAGS if up[k]], det

    score = [None] * n
    kept = [None] * n if keep_flags else None      # per-hour flag lists, for testing
    for i in range(max(start, 0 if not latest_only else n - 8), n):
        if hs[i] is None or hs[i] < 10:
            continue
        f_i = redflags(i)[0]
        score[i] = len(f_i)
        if keep_flags:
            kept[i] = f_i

    # Events for annotating the plot: runs of flagged hours (gaps <= 3 h merged)
    flags = {
        "storm": [(hn24[i] or 0) >= 20 or ((ds24[i] or 0) >= 15 and (hn24[i] or 0) >= 5) for i in range(n)],
        "rate": rate,
        "rain": rain,
        "wet": [hs[i] is not None and hs[i] >= 20 and ((tmin24[i] is not None and tmin24[i] > 0)
                or (pdd3[i] is not None and pdd3[i] >= 3 - 1e-9)) for i in range(n)],
        "facet": facet,
        "wind": [mu[i] is not None and mu[i] >= WIND_FLAG_MS for i in range(n)],
        "settle": [hs[i] is not None and i >= 24 and hs[i - 24] is not None and hs[i] < hs[i - 24] - 2
                   and tmax24[i] is not None and tmax24[i] < 0 for i in range(n)],
    }
    events = []
    for k, fl in ({} if latest_only else flags).items():
        i = 0
        while i < n:
            if not fl[i]:
                i += 1
                continue
            j = i
            while j + 1 < n and (fl[j + 1] or any(fl[j + 1: j + 5])):
                j += 1
            while not fl[j]:
                j -= 1
            if j - i >= 1 or k in ("rain", "wind"):
                ev = {"k": k, "i0": i, "i1": j}
                if k == "wind":
                    ev["mx"] = round(max(mu[x] for x in range(i, j + 1) if mu[x] is not None), 1)
                    ld = lee_direction(mu, md, j, j - i + 1)
                    if ld:
                        ev["lee"] = _r(ld[0])
                if k == "storm":
                    ev["hn"] = _r(max((hn24[x] or 0) for x in range(i, j + 1)))
                    sw = [ds24[x] for x in range(i, j + 1) if ds24[x] is not None]
                    if sw:
                        ev["swe"] = _r(max(sw))
                events.append(ev)
            i = j + 1
    if not latest_only and sd and t0h is not None:   # a basal layer with potential for facets is established
        for k in range(len(bas)):
            if bas[k] == BASAL_DAYS and (k == 0 or bas[k - 1] < BASAL_DAYS):
                day0 = _datetime.combine(sd[0] + _td(days=k), _datetime.min.time())
                i0 = int(round((day0 - t0h).total_seconds() / 3600))
                if 0 <= i0 < n:
                    events.append({"k": "basal", "i0": i0, "i1": i0})
    if not latest_only and sd and t0h is not None:   # burials of facet-forming surfaces
        for k, x in enumerate(lay):
            for spell, _, _ in (x[1] if x else []):
                day0 = _datetime.combine(sd[0] + _td(days=k), _datetime.min.time())
                i0 = int(round((day0 - t0h).total_seconds() / 3600))
                if 0 <= i0 < n:
                    events.append({"k": "bury", "i0": i0, "i1": i0, "fd": spell})
    events.sort(key=lambda e: e["i0"])

    latest = None
    last = max((i for i in range(n) if score[i] is not None), default=None)
    if last is not None and last >= n - 7:
        up, det = redflags(last)
        depth_only = all(v is None for v in w_in)
        code, _ = category(score[last], depth_only)
        info = {"v": score[last], "c": code, "f": up,
                **({"do": 1} if depth_only else {}),
                "hn": _r(det["hn72"]), "fd": _r(det["fdays"])}
        if swe[last] is not None:
            info["swe"] = _r(det["ds72"])
        if "big24" in up:
            info["big"] = _r(det["hn24max48"])
        if det["gain7"] is not None:
            info["g7"] = _r(det["gain7"])
        if det["nb"]:
            info["bd"] = det["nb"]
        if det["nb"] >= BASAL_DAYS:
            info["l7"] = _r(det["l7"])
        if det["wmax"] is not None:
            info["wmx"] = round(det["wmax"], 1)                    # m/s, 80 m, last 48 h
            ld = lee_direction(mu, md, last)
            if ld:
                info["lee"], info["lst"] = _r(ld[0]), _r(ld[1] * 100) / 100
        if det["layers"]:
            top = max(det["layers"], key=lambda x: x[1])          # the most recently buried layer
            k_now = ((t0h + _td(hours=last)).date() - _td(days=1) - sd[0]).days
            info["ly"] = len(det["layers"])
            info["lfd"] = max(x[0] for x in det["layers"])
            info["lage"] = k_now - top[1]
            if det["hs"] is not None:
                info["ldep"] = _r(max(0.0, det["hs"] - top[2]))
        latest = info
    out = {"score": score, "events": events, "latest": latest}
    if keep_flags:
        out["flags"] = kept
    return out
