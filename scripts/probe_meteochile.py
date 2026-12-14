"""Temporary probe of Dirección Meteorológica de Chile web services (credentials never written out).

Lists every element name the manned-station (SACLIM) and station-metadata services report, so snow
elements are found whether they appear as field names or as values. Writes <out>/meteochile_probe.json.
"""
import collections, json, os, sys, time, urllib.parse, urllib.request

B = "https://climatologia.meteochile.gob.cl/application"
U = os.environ.get("METEOCHILE_USER", "").strip()
T = os.environ.get("METEOCHILE_TOKEN", "").strip()
out = {"when": time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime()), "errors": [], "raw_heads": {}}
clean = lambda x: str(x).replace(T, "***").replace(U, "***") if T and U else str(x)


def get(path):
    url = f"{B}/{path}?" + urllib.parse.urlencode({"usuario": U, "token": T})
    try:
        with urllib.request.urlopen(url, timeout=90) as r:
            raw = r.read()
    except Exception as e:
        out["errors"].append(clean(f"{path}: {e}")[:200]); return None
    for enc in ("utf-8", "latin-1"):
        try:
            return json.loads(raw.decode(enc).lstrip("﻿"))
        except (UnicodeDecodeError, ValueError):
            pass
    if len(out["raw_heads"]) < 4:
        out["raw_heads"][path.split("/")[1]] = clean(raw[:300].decode("latin-1"))
    return None


def strings(o):
    if isinstance(o, dict):
        for k, v in o.items():
            yield str(k)
            yield from strings(v)
    elif isinstance(o, list):
        for v in o:
            yield from strings(v)
    elif isinstance(o, str):
        yield o


SNOW = ("niev", "snow", "nival", "espesor")
issnow = lambda x: any(s in x.lower() for s in SNOW)

if U and T:
    cat = get("geoservicios/getCatastroEstacionesGeo") or {}
    st = []
    for f in cat.get("features", []):
        f = f.get("features") if isinstance(f.get("features"), dict) else f
        p = f.get("properties") or {}
        st.append(dict(code=p.get("CodigoNacional"), name=p.get("nombreEstacion"), alt=p.get("altitud"),
                       lat=p.get("latitud"), lon=p.get("longitud"), tipo=p.get("tipoEstacion"), clas=p.get("tipoClasificacion")))
    out["catastro_count"] = len(st)
    out["tipos"] = dict(collections.Counter(f"{s['tipo']}/{s['clas']}" for s in st))
    # Mountain and southern stations first (where snow is likely), then the rest, within a time budget
    st.sort(key=lambda s: -((s.get("alt") or 0) + (2000 if (s.get("lat") or 0) < -36 else 0)))
    el_saclim, el_meta, hits = collections.Counter(), collections.Counter(), []
    t0 = time.time(); n = 0
    for s in st:
        if time.time() - t0 > 240 or not s["code"]:
            break
        n += 1
        r = get(f"servicios/getRecientesSaclim/{s['code']}")
        m = get(f"servicios/getEstacion/{s['code']}")
        sr = set(strings(r or {})); sm = set(strings(m or {}))
        for x in sr:
            if len(x) < 60: el_saclim[x] += 1
        for x in sm:
            if len(x) < 60: el_meta[x] += 1
        snow_r = sorted(x for x in sr if issnow(x)); snow_m = sorted(x for x in sm if issnow(x))
        if snow_r or snow_m:
            ex = None
            if r:   # example record mentioning snow
                txt = json.dumps(r, ensure_ascii=False); i = max(txt.lower().find("niev"), 0)
                ex = txt[max(0, i - 400): i + 600]
            hits.append(dict(s, saclim=snow_r[:8], meta=snow_m[:8], example=ex))
    out["checked"] = n
    out["snow_stations"] = hits
    out["saclim_strings_top"] = [k for k, _ in el_saclim.most_common(250)]
    out["meta_strings_top"] = [k for k, _ in el_meta.most_common(250)]
else:
    out["errors"].append("METEOCHILE_USER / METEOCHILE_TOKEN not set")

os.makedirs(sys.argv[1], exist_ok=True)
json.dump(out, open(os.path.join(sys.argv[1], "meteochile_probe.json"), "w"), ensure_ascii=False, indent=1)
print("meteochile probe:", out.get("checked"), "checked;", len(out.get("snow_stations", [])), "with snow;", len(out["errors"]), "errors")
