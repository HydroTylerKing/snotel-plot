"""One-off probe of Dirección Meteorológica de Chile web services.

Writes a summary (station names, field names, latest snow values and their times; never the
credentials) to <out>/meteochile_probe.json so we can see which stations report snow depth and
how current the readings are. Credentials come from METEOCHILE_USER / METEOCHILE_TOKEN.
"""
import json, os, sys, time, urllib.parse, urllib.request

B = "https://climatologia.meteochile.gob.cl/application"
U = os.environ.get("METEOCHILE_USER", "").strip()
T = os.environ.get("METEOCHILE_TOKEN", "").strip()
out = {"when": time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime()), "errors": []}


def get(path):
    url = f"{B}/{path}?" + urllib.parse.urlencode({"usuario": U, "token": T})
    try:
        with urllib.request.urlopen(url, timeout=90) as r:
            raw = r.read()
        try:
            return json.loads(raw.decode("utf-8"))
        except UnicodeDecodeError:
            return json.loads(raw.decode("latin-1"))
    except Exception as e:
        out["errors"].append(f"{path.split('?')[0]}: {str(e).replace(T, '***').replace(U, '***')[:200]}")
        return None


def walk(o, pre="", lim=3):
    """Yield (path, value) for every leaf (first `lim` items of each list)."""
    if isinstance(o, dict):
        for k, v in o.items():
            yield from walk(v, f"{pre}.{k}" if pre else k, lim)
    elif isinstance(o, list):
        for v in o[:lim]:
            yield from walk(v, pre + "[]", lim)
    else:
        yield pre, o


SNOW = ("niev", "nieve", "snow")
issnow = lambda k: any(s in k.lower() for s in SNOW)

if not (U and T):
    out["errors"].append("METEOCHILE_USER / METEOCHILE_TOKEN not set")
else:
    def shape(o, n=1500):
        return json.dumps(o, ensure_ascii=False)[:n].replace(T, "***").replace(U, "***") if o is not None else None
    cat = get("geoservicios/getCatastroEstacionesGeo")
    out["catastro_sample"] = shape({k: (v[:2] if isinstance(v, list) else v) for k, v in (cat or {}).items()})
    st = []
    if cat:
        for f in cat.get("features", []):
            f = f.get("features") if isinstance(f.get("features"), dict) else f   # catastro nests each feature
            p = f.get("properties", {}) or {}
            p = {k: v for k, v in walk(p)} | p; g = (f.get("geometry") or {}).get("coordinates") or [None, None]
            st.append(dict(code=p.get("CodigoNacional") or p.get("codigoNacional"), name=p.get("nombreEstacion") or p.get("NombreEstacion"),
                           alt=p.get("altitud") or p.get("altura") or p.get("Altura"), lon=g[0], lat=g[1] if g[1] is not None else p.get("latitud")))
        out["catastro_count"] = len(st)
        out["catastro_props"] = sorted((cat.get("features") or [{}])[0].get("properties", {}).keys())
    red = get("servicios/getDatosRecientesRedEma")
    out["redema_sample"] = shape(red)
    out["estacionesredema_sample"] = shape(get("servicios/getEstacionesRedEma"))
    if red:
        keys = sorted({k for k, _ in walk(red, lim=10**6)})
        out["redema_keys"] = keys[:200]
        out["redema_snow_keys"] = [k for k in keys if issnow(k)]
        hits = []
        for e in (red.get("datosEstaciones") or red.get("estaciones") or []):
            snow = {k: v for k, v in walk(e) if issnow(k) and v not in (None, "", "null")}
            if snow:
                info = e.get("estacion") or {}
                hits.append(dict(code=info.get("codigoNacional"), name=info.get("nombreEstacion"), alt=info.get("altura"),
                                 snow=dict(list(snow.items())[:6]),
                                 last=((e.get("datos") or [{}])[0]).get("momento")))
        out["redema_with_snow"] = hits
    # metadata + manned-station (SACLIM) data for high or southern stations
    cand = [s for s in st if s.get("code") and (s.get("alt") or 0) >= 900 or (s.get("lat") or 0) < -40][:45]
    meta = []
    for s in cand:
        m = get(f"servicios/getEstacion/{s['code']}")
        els = [v for k, v in walk(m or {}) if isinstance(v, str) and issnow(v)]
        r = get(f"servicios/getRecientesSaclim/{s['code']}")
        sk = {k: v for k, v in walk(r or {}) if issnow(k)}
        times = [v for k, v in walk(r or {}) if k.endswith("momento") or k.lower().endswith("fecha")][:2]
        if els or sk:
            meta.append(dict(s, elementos=els[:6], saclim_snow=dict(list(sk.items())[:6]), saclim_time=times))
        time.sleep(0.3)
    out["checked"] = len(cand)
    out["token_check"] = (red or {}).get("mensaje")
    bol = get("servicios/getBoletinClimatologicoDiario")
    bk = sorted({k for k, _ in walk(bol or {}, lim=10**6)})
    out["boletin_keys"] = bk[:150]
    out["boletin_snow"] = [dict(v) for v in []]
    hits = []
    for e in (bol or {}).get("datos", bol or {}).get("estaciones", []) if isinstance(bol, dict) else []:
        sn = {k: v for k, v in walk(e, lim=10**6) if issnow(k) and v not in (None, "", "null", 0)}
        if sn: hits.append(dict(name=str(e)[:120], snow=dict(list(sn.items())[:5])))
    out["boletin_snow"] = hits[:30]
    out["boletin_sample"] = shape(bol, 2500)
    out["stations_with_snow"] = meta

os.makedirs(sys.argv[1], exist_ok=True)
json.dump(out, open(os.path.join(sys.argv[1], "meteochile_probe.json"), "w"), ensure_ascii=False, indent=1)
print("meteochile probe:", {k: (len(v) if isinstance(v, list) else v) for k, v in out.items() if k != "catastro_props"})
