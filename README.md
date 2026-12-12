# SNOTEL Snow Plotter

Two pages for NRCS SNOTEL snow data:

- **Map** (`index.html`, the home page): every SNOTEL site colored by snow depth change over the last
  X hours (default 24, up to 168), with the biggest gains and losses listed.
- **Site plots** (`plot.html`): snow depth, SWE, snow density and air temperature for any site.
  Pick a site by state and name, star favorites, and tap the paperclip to copy a link that
  reproduces the exact view. Data comes from files the hourly job publishes; older periods
  are requested from NRCS directly, with a paste fallback.
- **Red flags (experimental)**: how many of 9 weather red flags each site shows (recent snow, water
  load, a big storm, heavy precipitation rate, fast snowpack growth, strong wind with new snow, a buried
  layer with potential for facets, new load on it, load on a basal layer with potential for facets), tuned against three winters of avalanche center forecasts and their
  listed avalanche problems (0–2 flags most often Moderate, 3–7 Considerable, 8–9 High). Wind is modeled
  80-m wind from Open-Meteo (CC BY 4.0), which also gives likely loaded aspects. The Plots page adds a Red flags panel, an event strip and notes; the map
  can color sites by count. Rules: `scripts/stability.py` (map) and `stabilityOf` in plot.html (same
  rules); method, test results and references on the Info page (`info.html`; `stability.html` redirects there). Not an avalanche forecast.
- **Select sites** on the map with the select tool (dashed box button): tap sites or drag a box;
  selected sites get a yellow halo. Open them in the table, or plot up to 5 together.
- **Compare** up to 5 sites on the same plots, one color per site: tap **+ Compare** in a map
  popup (or **+ Compare with other sites** on the plot page), then **Plot N sites together**.
  The list is shared between pages; links carry it as `cmp=978:ID:SNTL,BSU01:ID:SYN,…`.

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

Each run keeps what it downloaded in the GitHub Actions cache and only asks NRCS for the last 3 days
of hourly and 10 days of daily data (Synoptic: 7 days). Once a week, or if the cache is missing, it
downloads everything again, which also picks up corrections to older data.

## Synoptic sites (optional)
With a Synoptic Data API token, the job also adds Synoptic stations: BSU01, MRKI1, BSU04, LLFI1 (Pilot Peak) and IDP12 (5 Corners PG), plus
every active non-SNOTEL station that reports snow depth in the SNOTEL states (WA, OR, CA, ID, MT, WY, UT,
CO, NV, AZ, NM, SD, AK) (31 days of hourly snow depth, SWE and
air temperature). Stations within 500 m of each other are merged (the one reporting most is kept), and
once-a-day sites such as COOP observers are hidden on the map unless turned on in the filter;
all Synoptic sites can be hidden there too. They're ringed in purple on the map and marked "Synoptic" in the table and the
site list. Change the station IDs or states in the workflow's `SYNOPTIC_STIDS` / `SYNOPTIC_STATES`.

1. Get a token: create an account at customer.synopticdata.com (Open Access needs a .edu email)
   and copy a token from Data Credentials.
2. In this repo: Settings → Secrets and variables → Actions → New repository secret,
   name `SYNOPTIC_TOKEN`, paste the token.
3. Run the workflow (Actions → Update snow depth and deploy site → Run workflow).

The token stays in GitHub's secret store and is never written to the site or the logs. The map's
refresh button updates SNOTEL sites only; Synoptic sites update with the job.

## Setup
Settings → Pages → Build and deployment → Source: **GitHub Actions**.

Note: GitHub pauses scheduled workflows in public repos after 60 days with no repository activity.
If the map's "Data updated" time goes stale, re-enable the workflow from the Actions tab.

## Run locally
    python scripts/update_snow_depth.py data/snow_depth.json
    python -m http.server
