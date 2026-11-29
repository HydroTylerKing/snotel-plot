# SNOTEL Snow Plotter

Two pages for NRCS SNOTEL snow data:

- **Map** (`index.html`, the home page): every SNOTEL site colored by snow depth change over the last
  X hours (default 24, up to 168), with the biggest gains and losses listed.
- **Site plots** (`plot.html`): snow depth, SWE, snow density and air temperature for any site.
  Pick a site by state and name, star favorites, and tap the paperclip to copy a link that
  reproduces the exact view. Data comes from files the hourly job publishes; older periods
  are requested from NRCS directly, with a paste fallback.

Density (%) = SWE ÷ snow depth × 100, shown only where depth ≥ the minimum (default 2 in).
Times are station local standard time; data are provisional.

## Hourly data job
`.github/workflows/update-and-deploy.yml` runs every 30 minutes (and on every push); GitHub often delays
or skips scheduled runs, so twice an hour keeps the data close to hourly. It runs
`scripts/update_snow_depth.py`, which writes `data/stations.json` (all active SNOTEL sites),
`data/snow_depth.json` (7 days of hourly depth for the map) and `data/sites/*.json` (31 days hourly
and 400 days daily depth, SWE and air temperature per site), then publishes the site and data to
GitHub Pages. The pages read these files from the site itself, so they don't depend on NRCS allowing
browser requests. The data file is not committed, so the repo stays small.

Run it by hand from **Actions → Update snow depth and deploy site → Run workflow**.

## Setup
Settings → Pages → Build and deployment → Source: **GitHub Actions**.

Note: GitHub pauses scheduled workflows in public repos after 60 days with no repository activity.
If the map's "Data updated" time goes stale, re-enable the workflow from the Actions tab.

## Run locally
    python scripts/update_snow_depth.py data/snow_depth.json
    python -m http.server
