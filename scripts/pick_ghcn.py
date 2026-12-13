"""Pick the NOAA GHCN-Daily stations shown on the map (run by hand now and then; writes ghcn_stations.json).

Stations that reported snow depth this year, outside the networks the site already covers (US, Canada,
Switzerland, Austria, Japan, Spain), poleward of 25 degrees, and at least 800 m up (400 m in Norway,
Sweden and Finland, where snow reaches lower).
"""
import collections, json, os, sys, urllib.request
from datetime import date
BASE = "https://www.ncei.noaa.gov/pub/data/ghcn/daily"
SKIP = {"US", "CA", "SZ", "AU", "JA", "SP"}            # FIPS codes: AU = Austria, SZ = Switzerland
def main(year=date.today().year):
    inv = collections.defaultdict(dict)
    for l in urllib.request.urlopen(f"{BASE}/ghcnd-inventory.txt", timeout=300).read().decode().splitlines():
        inv[l[0:11]][l[31:35]] = int(l[41:45])
    st = {l[0:11]: (float(l[12:20]), float(l[21:30]), float(l[31:37]), l[41:71].strip())
          for l in urllib.request.urlopen(f"{BASE}/ghcnd-stations.txt", timeout=300).read().decode().splitlines()}
    out = []
    for sid, els in inv.items():
        if els.get("SNWD", 0) < year or sid[:2] in SKIP or sid not in st:
            continue
        lat, lon, el, nm = st[sid]
        if abs(lat) < 25 or not (el >= 800 or (sid[:2] in ("NO", "SW", "FI") and el >= 400)):
            continue
        out.append({"id": sid, "lat": lat, "lon": lon, "elev": el, "name": nm})
    json.dump(out, open(os.path.join(os.path.dirname(__file__), "ghcn_stations.json"), "w"), separators=(",", ":"))
    print(len(out), "stations")
if __name__ == "__main__":
    main(*(int(a) for a in sys.argv[1:]))
