# Onchain Edge Index — independent rebuild

A self-contained local rebuild of the **Onchain Edge Index** that was published in the
Google Sheet (last update in the sheet: **2026-12-04**). It reproduces the scoring
methodology exactly, stores the full 2012→2026 history locally, fetches fresh daily
data from free public sources, and regenerates a dashboard that opens in any browser.

> Not financial advice. The index is a mechanical composite of three standard Bitcoin
> on-chain metrics; it is not a prediction.

## Live on GitHub

- Repository: **https://github.com/marnenibitmex1-maker/onchain-edge-index**
- Dashboard (GitHub Pages): **https://marnenibitmex1-maker.github.io/onchain-edge-index/**
- Daily update: GitHub Actions workflow `.github/workflows/update.yml` runs at
  **12:15 UTC** (07:15 EST / 08:15 EDT), fetches new days, commits the refreshed
  `data/onchain_edge_daily.csv`, `data/latest.json` and `dashboard.html`, and redeploys
  the Pages site. It can also be run manually from the repo's **Actions** tab
  ("Update Onchain Edge Index" → "Run workflow").

## Quick start (local copy)

```bash
cd ~/onchain-edge-index
python3 onchain_edge.py update     # fetch new days + rebuild dashboard.html / latest.json
python3 onchain_edge.py status     # print latest reading and freshness
open dashboard.html                # open the self-contained dashboard
```

No Python packages are needed (standard library only, Python 3.9+).

Reading from the latest run (2026-12-26, the newest day is intraday and gets revised
until UTC close — run `python3 onchain_edge.py status` for the current value):

| Field | Value |
|---|---|
| Index | **19.09** |
| Band | Very good time to buy (Low risk) |
| DCA factor | **+1.5** |
| BTC daily close | $49,027.25 |
| Puell Multiple → RF | 0.619 → 13.956 |
| NUPL → RF | -0.009 → 29.484 |
| MVRV → RF | 0.991 → 13.816 |

## Reverse-engineered methodology

Inputs per day: **Puell Multiple**, **NUPL**, **MVRV** (all standard daily on-chain metrics).

### 1. Risk factor mappings (0–100, clipped)

Each metric is converted to a 0–100 risk factor with a piecewise-linear function.
Boundaries are inclusive on the upper end (e.g. `x <= 0.5` uses the first branch).
Over the 5,300 reconstructed sheet rows the formulas reproduce the published risk
factors to within the rounding noise of the 3-decimal inputs (max difference 0.025,
apart from a handful of rows sitting exactly on a discontinuity where the sheet used
unrounded source values).

**Puell Multiple `p` → Puell Risk Factor**

| Range | Formula |
|---|---|
| `p <= 0.5` | `20p` |
| `0.5 < p <= 0.8` | `(100p - 20) / 3` |
| `0.8 < p <= 1.0` | `50p - 20` |
| `1.0 < p <= 1.3` | `(100p - 10) / 3` |
| `1.3 < p <= 2.0` | `(100p + 150) / 7` |
| `2.0 < p <= 2.5` | `20p + 10` |
| `2.5 < p < 4.0` | `(40p + 80) / 3` |
| `p >= 4.0` | `100` |

**NUPL `n` → NUPL Risk Factor**

| Range | Formula |
|---|---|
| `n <= -0.4` | `0` |
| `-0.4 < n <= -0.18` | `(500n + 310) / 11` |
| `-0.18 < n <= 0` | `(500n + 270) / 9` |
| `0 < n <= 0.5` | `20n + 30` |
| `0.5 < n <= 0.7` | `50n + 25` |
| `0.7 < n <= 0.8` | `100n` |
| `n > 0.8` | `(25n + 250) / 3` |

There are deliberate upward jumps at `n = 0.5` (+10), `0.7` (+10) and `0.8` (+10) in
the source methodology. Also note `NUPL = 1 - 1 / MVRV`; the sheet's own columns follow
that identity to rounding.

**MVRV `m` → MVRV Risk Factor**

| Range | Formula |
|---|---|
| `m <= 0` | `0` |
| `0 < m <= 0.8` | `12.5m` |
| `0.8 < m <= 1.3` | `20m - 6` |
| `1.3 < m <= 1.5` | `50m - 45` |
| `m > 1.5` | `20m` |

### 2. Composite index

```
New Onchain Edge Index = round( (PuellRF + NUPLRF + MVRVRF) / 3 , 2 )
```

### 3. DCA factor (uses the rounded index)

| Index (inclusive upper bound) | Label / risk | DCA factor |
|---|---|---|
| `0–10` | Extremely good time to buy — Extremely low risk | `+2` |
| `10–20` | Very good time to buy — Low risk | `+1.5` |
| `20–30` | Good time to buy — Moderate-low risk | `+0.5` |
| `30–60` | Neutral — Medium risk | `0` |
| `60–70` | Good time to sell — Moderate-high risk | `-0.5` |
| `70–80` | Very good time to sell — High risk | `-1.5` |
| `80–100` | Extremely good time to sell — Extremely high risk | `-2` |

The published sheet's "OEI Last value" box showed 23.03 (the previous day) alongside
the then-current price row on 2026-12-04; this rebuild always reports the latest daily
row and derives its band/DCA factor from that same row.

## Data and provenance

### Historical seed: `seed_history.csv` (2012-06-01 → 2026-12-04, 5,300 rows)

Reconstructed from all data tabs of the published sheet (Index, RAW, Historical data,
Sheet6, Historical Bull/Bear, Sheet7), de-duplicated and ordered by date. `Source` is
`sheet`. One internally inconsistent sheet row was repaired: on **2024-05-17** the
published index repeated the MVRV risk factor (`44.865`) instead of the mean of the
three risk factors (`39.08`); it is stored here as `39.08` (DCA factor unchanged at 0).

The original sheet stopped updating on 2026-12-04. Everything after that date is
fetched fresh by this tool.

### Daily updates: `data/onchain_edge_daily.csv`

- **Primary — Bitview** (free, no API key, full node):
  `https://bitview.space/api/series/price,mvrv,puell_multiple,nupl/day1/table`
  Data and charts CC BY 4.0 (https://bitview.space).
- **Fallback — Explore21** (free CSV downloads, CC BY 4.0):
  `https://charts.explore21.com/data/bitcoin-mvrv-ratio.csv` and
  `.../bitcoin-puell-multiple.csv`. NUPL is derived as `1 - 1/MVRV`.
  Attribution: Explore21 (https://charts.explore21.com), CC BY 4.0.
- **Display only — live spot price** from Coinbase (or CoinGecko fallback), stored in
  `latest.json` at build time; it is never used in the index.

If both update sources fail, `update` exits non-zero, leaves the stored CSV and
dashboard untouched, and reports the error. Each run refreshes the last 3 source-managed
days (to pick up revisions) and never overwrites the seed history through 2026-12-04.

Metrics come from different providers than the original sheet, so newly appended
values will not match other sites byte-for-byte; on the 2024–2026 overlap Bitview's
inputs give an index within ~1.2 points on average of the original sheet (median ~0.85).
Early history in the seed is the sheet's own published data.

## Files

| File | Purpose |
|---|---|
| `onchain_edge.py` | CLI: update, build, status, schedule install/uninstall; contains the formulas and fetchers |
| `dashboard_template.html` | Self-contained dashboard template (inline CSS/JS, canvas chart, no CDN calls) |
| `seed_history.csv` | Reconstructed original sheet history with `Source=sheet` |
| `data/onchain_edge_daily.csv` | Live working dataset (seed + all fetched days) |
| `data/latest.json` | Latest reading, components, band, sources, build metadata |
| `dashboard.html` | Generated dashboard (data embedded so it works from `file://`) |
| `logs/` | LaunchAgent logs (`update.log`, `update.err.log`) |

## Commands

```bash
python3 onchain_edge.py update [--source auto|bitview|explore21] [--no-live-price]
python3 onchain_edge.py build
python3 onchain_edge.py status
python3 onchain_edge.py install-schedule [--hour 7 --minute 15]
python3 onchain_edge.py uninstall-schedule
```

`install-schedule` writes `~/Library/LaunchAgents/com.onchainedge.index.plist` and
loads it, running `update` daily at the given local time (default 07:15; if the Mac is
asleep, launchd runs it on the next wake). To run once manually, use the `update`
command above. The installed job logs to `logs/update.log` and `logs/update.err.log`.

## Backtest and DCA simulator

Both panels are computed in the browser from the embedded daily history, so they update
automatically whenever `onchain_edge.py update` (or the GitHub Actions workflow) fetches
new data.

### Signal backtest

For every history day, the dashboard measures the forward BTC price return from that
day's close to the close 30, 90, 180 and 365 days later, and groups the results by the
band of that day's index (the same buckets as the DCA playbook). For each band and
horizon it shows:

- **Days** — number of starting days with a full forward window
- **Avg return** and **Median** — mean and median forward price return
- **Win rate** — share of starting days with a positive forward return
- **Worst drawdown** — largest decline from the starting day's price at any point inside
  the forward window (intra-window low ÷ entry price − 1)

An **All days** baseline row shows the same stats across every starting day. Returns are
price-only (no fees, slippage or taxes). Recent readings are excluded from a horizon
until that many days have elapsed.

### DCA simulator

Compares two weekly strategies over a selected window (1Y, 2Y, 4Y or All) for a chosen
normal weekly amount (default $100):

- **Flat DCA** buys the full amount every 7 days at that day's daily close.
- **DCA Factor** treats the published DCA factor as a signed multiplier on the weekly
  amount: positive factors buy `factor × amount`, `0` skips that week, and negative
  factors sell `|factor| × amount` from holdings (capped at what is held).

Sells are tracked as cash proceeds and not reinvested. The simulator reports, for both
strategies: total bought, total sold, net invested, final BTC stack, value at the latest
daily close, net cost basis (net invested ÷ BTC held), profit (value + sold − bought) and
return on buys (profit ÷ total cash spent buying). The same signed-multiplier reading is
used in the dashboard's DCA action text.

## Dashboard notes

- Open `dashboard.html` directly (double-click / `open`); no server or internet needed.
- Shows the latest score gauge, signal band, DCA factor, BTC price, 30-day change,
  component bars, interactive 90D/1Y/2Y/All chart with BTC price overlay (amber line,
  right log axis) and hover details, DCA playbook,
  last 12 readings, signal backtest, and DCA simulator.
- Footer carries the required data attributions (Bitview and/or Explore21 CC BY 4.0).
- Re-running `update` regenerates the file with the latest embedded data.
