# Weather-Edge Research Report (Paper-Only)

## Scope / constraints
- Read-only research session. No `src/` edits, no live orders, no wallet keys.
- DB opened read-only: `data/wedge.db` (`file:data/wedge.db?mode=ro`).
- Raw API samples saved under `research/raw/`.
- Allowed deps used: Python stdlib + existing `httpx` in `.venv`.
- This is **not** proof of edge. Small sample.

## Data available

### Local settled data (real scans)
- 71 markets total, 9 target dates present, 8 cities.
- **47 settled city-days across 6 dates** (2026-12-22 through 2026-12-27; 2026-12-27 KSEA unsettled in DB at time of read).
- 517 settled brackets (47 x 11).
- 22,695 settled scan rows with a market mid price (`best_bid` and `best_ask` present).
- 3,761 forecast-run rows on settled markets; 787 same-day rows with `running_max`.
- Paper orders (all settled or open, no live trading): 37 filled / 5 unfilled / 2 open. Filled settled P&L -$12.05 on $31.05 cost (3W/24L). Unfilled settled would-have P&L +$17.16 on $5.84 cost (4W/1L) — strong selection effect.

### Public API availability (Step 1)
Saved samples in `research/raw/`:
- Gamma event endpoint works for known event (`gamma_event_known.json`).
- Old CLOB `https://clob.polymarket.com/prices-history` is **retired** (410, migration message to `https://data-api.polymarket.com/v2/prices-history`).
- New Data API `v2/prices-history` works (`data_api_prices_history_sample.json`, `data_api_prices_history_recent.json`) but returns **sparse** history (5–7 points for tested tokens) with coarse `resolution_seconds` (e.g. 43200). Not enough for intraday executable backtests.
- Current CLOB book for old settled tokens returns 404 (expected).
- Open-Meteo Historical Forecast API works (`openmeteo_historical_forecast_sample.json`) and returns deterministic `temperature_2m_ecmwf_ifs025` and `temperature_2m_gfs025` for requested past dates. It does **not** return ensemble member columns (`memberNN`) used by the live model.
- Open-Meteo Previous Runs API responds (`openmeteo_previous_runs_sample.json`) but sample was recent-window oriented and not the same as archived ensemble members.
- NWS points/observations endpoints respond (`nws_points_klga.json`, `nws_stations_klga_obs.json`).

**Backfill conclusion:** Usable executable intraday bid/ask history is only available from local DB scans (6 settled dates). Public price history is too sparse for fillable reconstruction. Historical deterministic forecasts are partially available (Open-Meteo), but not equivalent to the live ensemble-member distribution. A larger backtest would require collecting future scans and/or a richer price archive.

## Hypotheses and pass/fail rules

### A) Better forecasts / bias-corrected forecast
- **Hypothesis:** Bias-correcting forecast mean (or using better forecast source) improves decision quality enough for positive EV after costs.
- **Pass rule (pre-registered):** On untouched later dates, bias-corrected signal gives positive net P&L after ask/conservative fill + fees, 95% date-resampled interval above zero, not driven by one city/date.
- **Evidence (local):** Forecast mean error was ~-1.73°F on F stations (n=2921 scan-forecast rows), ~-0.65°C on C stations (n=840), with MAE 2.88°F / 0.81°C. Bias persisted across lead buckets.
- **Walk-forward (small):** Train dates 2026-12-22..2026-12-25 (32 market-days), test 2026-12-26..2026-12-27 (15 market-days). Train mean mu-observed bias = -1.256 (native units mixed F/C; crude). Test mean error improved from -1.429 to -0.172; MAE improved 1.429 to 0.988.
- **Result:** **FAIL / INCONCLUSIVE (insufficient for edge claim).** Bias correction helps point forecast error, but sample is only 2 test dates / 15 market-days, mixed units, no executable trading rule shown positive after costs, no untouched final block beyond those 2 dates. Not enough to claim tradable edge.

### B) Late-day observations (METAR) price lag
- **Hypothesis:** After running max / new METAR information, market prices lag and a trade is fillable at stale prices.
- **Pass rule:** Demonstrable lag where executable bids/asks remain stale after observation update; profitable after costs on untouched dates, robust by date/city.
- **Evidence:** 787 same-day scan rows had `running_max`; 86 running-max transitions observed. In inspected example (KATL 2026-12-25, running max 45->46 at 19:55:52Z scan): bracket 44-45°F became impossible by running max but was already repriced to ask 0.001 / no bid by that scan (prev scan had bid 0.11 ask 0.22 while running max was 45). No executable stale-price opportunity in that example.
- **Limitation:** 30-minute scan cadence cannot detect sub-30-minute lag; no order-book history between scans.
- **Result:** **FAIL (no evidence).** No demonstrated executable lag edge in available data. Cadence is too coarse to rule out very short-lived lag, but also too coarse to trade it safely.

### C) Market mispricing with no weather model (longshots / NO)
- **Hypothesis:** Longshots are overpriced enough that buying NO (selling YES at bid) pays after costs.
- **Pass rule:** Positive net P&L on untouched dates, 95% date-resampled interval above zero, robust by city/date, after executable prices + fees.
- **Evidence (executable YES bid/ask, settled scan rows):**
  - Sell YES when bid >= 0.90 (buy NO <= 0.10): n=479 scan-rows, P&L -12.91, cost 12.91, 0W/479L, 5 dates. Mean/trade -0.027. Date-bootstrap 95% CI mean/trade [-0.0282, -0.0250].
  - Buy YES ask <= 0.05: n=12,311, P&L -147.29, cost 174.29, 27W/12,284L, 6 dates. Mean/trade -0.0120. 95% CI [-0.0173, -0.0103].
  - Buy YES ask 0.15-0.35 (no model): n=3,217, P&L -99.09, cost 772.09, 673W/2,544L, 6 dates. Mean/trade -0.0308. 95% CI [-0.0901, +0.0709] (wide; one lucky date).
- **Result:** **FAIL.** No tested no-model mispricing rule showed positive net P&L. The only near-ambiguous case (ask 0.15-0.35 band) is highly date-dependent and negative overall.

### D) Bracket consistency / locked profit
- **Hypothesis:** YES/NO prices across one market allow locked profit at executable size.
- **Pass rule:** Buy-all-YES cost < $1 or buy-all-NO cost < $10 at executable bid/ask with sufficient depth.
- **Evidence:** 581 settled scan snapshots with complete 11-bracket books. Buy-all-YES minimum cost = 1.019 (never < 1). Buy-all-NO minimum cost = 10.002 (never < 10). Profitable cases at depth>=5: 0 / 0. Sum of mid prices mean 1.043 (min 0.9055, max 1.325).
- **Result:** **FAIL.** No executable bracket arbitrage observed.

## Known-so-far claims (verified from DB)
- Model vs market (mid): overall Brier 0.1164 (model) vs 0.0680 (market), log loss 0.4005 vs 0.2127. Market better in every lead bucket (`>48h`, `24-48h`, `12-24h`, `6-12h`, `0-6h`).
- Forecast cold bias: ~1.73°F mean (mu-observed) on F, ~0.65°C on C.
- Same-day running max: mu was on average 1.90 above running max but observed ended 3.32 above running max; 371/787 same-day rows warmed after scan. (Row-level count; correlated.)
- Unfilled winners: 4W/1L would-have among unfilled settled orders vs 3W/24L filled settled — confirms adverse selection / fill bias.

## Costs / realism notes
- Strategies evaluated on executable YES bid/ask where possible.
- No Polymarket fee model is stored in codebase; results assume 0 fees. Adding fees would worsen all negative results.
- Scan-row counts are correlated (many scans per market/day). Date-resampled bootstrap used for C; still only 6 dates.
- Maker-fill realism: placing a bid is not the same as a fill; local paper fills are conservative cross-of-ask events and still lost money.

## Bottom line (plain language)
**No edge found.** On the 47 settled city-days we have, the market prices were much better than our weather model at every lead time. Simple no-model trades (buy cheap YES, buy NO on longshots) also lost money after using executable bid/ask prices. There was no bracket arbitrage. Bias correction improved forecast error a little on the last 2 dates, but that is far too small a sample to claim tradable profit.

## Recommendation
- **Do not trade this strategy live.** Keep paper-only.
- If continuing research, collect more settled dates (aim 60+ dates / 400+ city-days) before any forward test.
- Best next paper test (only if you continue): a **single pre-registered rule** on bias-corrected probabilities, evaluated on future scans only, with date-resampled reporting and zero-fee/fee scenarios. Do not optimize on the 6 existing dates.
- If no new data collection is planned, stop; current evidence is negative and sample is too small to rescue.
