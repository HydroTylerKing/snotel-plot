# SNOTEL Snow Plotter

Interactive plots of snow depth, SWE, snow density and air temperature for any
NRCS SNOTEL site. A single static page (`index.html`) that loads data straight
from the NRCS AWDB REST API in the browser. If the API can't be reached, it falls
back to pasting the NRCS report text.

- Density (%) = SWE ÷ snow depth × 100, shown only where depth ≥ the minimum (default 2 in)
- Link to a site with `#978-ID-SNTL` at the end of the URL
- Times are station local standard time; data are provisional

## Hosting
Settings → Pages → Build and deployment → Deploy from a branch → `main` / `(root)`.
