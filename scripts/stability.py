"""Experimental weather-based snowpack stability index for one site.

Uses only hourly snow depth, SWE (when measured) and air temperature, the way an avalanche
forecaster reads a weather-station plot. It looks for the meteorological "red flags" that the
avalanche literature links to instability, and turns them into a 0-100 instability score (0 = no
warning signs, counting up as red flags add up):

  * new-snow load: 24-h new snow >= ~30 cm, or >= ~25 mm (1 in) SWE, is the classic critical
    amount (Avalanche Canada "critical loading"; avalanche.org loading; Schweizer et al. 2003 found
    1-3 d totals of 30-50 cm raise avalanche probability sharply). Load counts less as it ages,
    because storm snow settles and gains strength within a day or two.
  * loading rate: >= 2.5 cm/h of snow or >= 2.5 mm/h of water (Atwater/LaChapelle at Alta;
    avalanche.org snowfall rates).
  * rain on snow: SWE rising with no depth gain while the air is above freezing; avalanche
    activity often starts within hours of rain beginning (Conway & Raymond 1993).
  * warming / melt: 3-day sum of positive air temperature (Baggi & Schweizer 2009; Peitzsch et
    al. 2012) and nights that stay above freezing (no refreeze).
  * rapid warming on recent snow (Schweizer & Jamieson 2010 discuss the evidence).
  * faceting: (0 degC - air temperature) / snow depth > 10 degC/m over a shallow pack grows weak
    faceted grains (Colbeck 1982; McClung & Schaerer); later loading of that base is the classic
    persistent-slab setup (Marienthal et al. 2015).

A point station cannot see wind loading, aspect, terrain or the layers in the snowpack, so this is
an indicator of weather that tends to make snow unstable, not an avalanche forecast.

The same rules are implemented in JavaScript in plot.html (stabilityOf); keep the two in step.
"""
from __future__ import annotations

import math


def _r(x):
    """Round half up (matches JavaScript Math.round)."""
    return int(math.floor(x + 0.5))

# Instability categories (upper bound inclusive)
CATS = [(20, "stable", "Few signs"), (40, "some", "Some concern"),
        (60, "unstable", "Unstable signs"), (100, "very", "Very unstable signs")]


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


def category(score):
    for hi, code, label in CATS:
        if score <= hi:
            return code, label
    return CATS[-1][1], CATS[-1][2]


def analyze(d_in, w_in, a_f, latest_only=False):
    """d_in: snow depth (in), w_in: SWE (in), a_f: air temperature (degF), hourly lists (None = missing).
    Returns {"score": [...], "events": [...], "latest": {...} or None}. With latest_only, only the
    last week is worked out (enough for the latest score) and no events are returned."""
    n = len(d_in)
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

    def factors(i):
        f = {}
        storm = 0.0; peak = None
        for j in range(max(0, i - 72), i + 1):
            L = max(_depth_pts(hn24[j]), _swe_pts(ds24[j]) if (hn24[j] or 0) >= 5 else 0)
            if L:
                v = L * _decay(i - j)
                if v > storm:
                    storm, peak = v, j
        if storm:
            f["storm"] = (storm, peak)
        if any(rate[max(0, i - 6): i + 1]):
            f["rate"] = 1.0
        if any(rain[max(0, i - 24): i + 1]):
            f["rain"] = 3.0
        elif any(rain[max(0, i - 48): i + 1]):
            f["rain"] = 1.5
        if hs[i] is not None and hs[i] >= 20:
            if pdd3[i] is not None and pdd3[i] >= 6:
                f["wet"] = 2.0
            elif pdd3[i] is not None and pdd3[i] >= 3:
                f["wet"] = 1.0
            if tmin24[i] is not None and tmin24[i] > 0:
                f["nofreeze"] = 1.5
        if (hn72[i] or 0) >= 15 and ((tmax24[i] is not None and tmax24[i] >= 0) or (rise24[i] or 0) >= 8):
            f["warm"] = 1.0
        fdays = (pf[i + 1] - pf[max(0, i - 720)]) / 24
        if fdays >= 5:
            f["facet"] = 1.0
            if (hn72[i] or 0) >= 25 or ((ds72[i] or 0) >= 20 and (hn72[i] or 0) >= 5) or any(rain[max(0, i - 48): i + 1]):
                f["pwl"] = 1.0
        return f, fdays

    score = [None] * n
    for i in range(max(start, 0 if not latest_only else n - 8), n):
        if hs[i] is None or hs[i] < 10:
            continue
        f, _ = factors(i)
        pts = min(10.0, sum(v[0] if isinstance(v, tuple) else v for v in f.values()))
        score[i] = _r(min(100.0, 15 * pts))

    # Events for annotating the plot: runs of flagged hours (gaps <= 3 h merged)
    flags = {
        "storm": [(hn24[i] or 0) >= 20 or ((ds24[i] or 0) >= 15 and (hn24[i] or 0) >= 5) for i in range(n)],
        "rate": rate,
        "rain": rain,
        "wet": [hs[i] is not None and hs[i] >= 20 and ((tmin24[i] is not None and tmin24[i] > 0)
                or (pdd3[i] is not None and pdd3[i] >= 3)) for i in range(n)],
        "facet": facet,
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
            if j - i >= 1 or k == "rain":
                ev = {"k": k, "i0": i, "i1": j}
                if k == "storm":
                    ev["hn"] = _r(max((hn24[x] or 0) for x in range(i, j + 1)))
                    sw = [ds24[x] for x in range(i, j + 1) if ds24[x] is not None]
                    if sw:
                        ev["swe"] = _r(max(sw))
                events.append(ev)
            i = j + 1
    events.sort(key=lambda e: e["i0"])

    latest = None
    last = max((i for i in range(n) if score[i] is not None), default=None)
    if last is not None and last >= n - 7:
        f, fdays = factors(last)
        code, _ = category(score[last])
        info = {"v": score[last], "c": code, "f": sorted(f, key=lambda k: -(f[k][0] if isinstance(f[k], tuple) else f[k]))}
        if "storm" in f:
            info["hn"] = _r(hn24[f["storm"][1]] or 0)
            if ds24[f["storm"][1]] is not None:
                info["swe"] = _r(ds24[f["storm"][1]])
            info["age"] = last - f["storm"][1]
        if fdays:
            info["fd"] = math.floor(fdays * 10 + 0.5) / 10
        latest = info
    return {"score": score, "events": events, "latest": latest}
