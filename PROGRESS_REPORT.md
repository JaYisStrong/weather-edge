# weather-edge — Overall Progress Report

**Date:** 2026-12-22  
**Repository:** https://github.com/JaYisStrong/weather-edge  
**Branch:** `main` (tracking `origin/main`)  
**Latest commit:** `80cd199 feat(paper): end-to-end scan loop, paper fills, scan CLI (Phase 7)`

## Executive Summary

`weather-edge` has a complete, tested **Phase 0–7** foundation for paper-trading Polymarket airport daily-high temperature markets. The end-to-end scan loop is operational: it discovers active weather events, ingests markets/brackets, fetches ensemble forecasts once per `(ICAO, target_date_local)` per scan, evaluates exact-Decimal maker bids and exposure caps, simulates conservative paper fills/expirations, and logs every bracket outcome idempotently.

- **Completed phases:** Phases 0 through 7 (8 commits)
- **Test suite:** **239 passed** in ~0.29s (`.venv/bin/pytest -v`)
- **Working tree:** clean; local `main` synced with `origin/main`
- **Trading mode:** paper-only; no wallet keys, live orders, or authenticated CLOB calls
- **Remaining scope:** METAR observation ingestion, settlement/mismatch checks, calibration/report metrics, and final CLI commands (`settle`, `report`)

## Phase Progress

| Phase | Commit | Status | Delivered |
|---|---|---|---|
| 0 | `799b793` | Complete | Project scaffold, `pyproject.toml`, CLI entrypoint, 8 airport station definitions |
| 1 | `fe51f8b` | Complete | SQLite schema, idempotent `init_db`, typed DB helpers, foreign-key enforcement |
| 2 | `149dead` | Complete | Gamma event fetching/parsing/ingestion, bracket label parser, tiling check, rules hash, resolution-source verification |
| 3 | `2a8e6e9` | Complete | Open-Meteo ensemble fetch/client cache, local-day slicing, per-member daily maxima |
| 4 | `639c381` | Complete | Pure Gaussian bracket probabilities with continuity correction and v1 forecast model |
| 5 | `9bb870d` | Complete | Polymarket CLOB book fetch, explicit bid/ask sorting, Decimal canonicalization |
| 6 | `6023c51` | Complete | Pure pricing/sizing: maker bid, exact shares, edge/filter/risk checks |
| 7 | `80cd199` | Complete | End-to-end `run_scan` loop, idempotent scan buckets, conservative paper fills/expiration, exposure/duplicate guards, `wedge scan` CLI |

## Implemented Modules

### Core Models and Data
- `src/wedge/config.py` — shared constants, HTTP defaults, exact-Decimal strategy/risk limits.
- `src/wedge/stations.py` — ICAO metadata, coordinates, timezone zones, native units, sigma floors.
- `src/wedge/db.py` — SQLite schema and typed helpers for markets, brackets, scans, forecast runs, scan rows, paper orders.

### Market and Forecast Inputs
- `src/wedge/gamma.py` — Gamma weather-event discovery; parses JSON-encoded fields, identifies Yes tokens by outcome name, verifies resolution source.
- `src/wedge/rules.py` — bracket label parser, contiguous tiling validation, deterministic rules hash.
- `src/wedge/forecast.py` — Open-Meteo `/v1/ensemble` client for `ecmwf_ifs025` and `gfs025`, per-key cache, station-local-day slicing.
- `src/wedge/clob.py` — CLOB `/book` retrieval with explicit sorting (bids descending, asks ascending), Decimal prices/sizes, retry/timeout handling.

### Probability, Pricing, and Paper Execution
- `src/wedge/probability.py` — pure `norm_cdf`, Gaussian closed/lower/upper bracket probabilities, `GaussianModelV1`.
- `src/wedge/pricing.py` — pure maker-bid pricing, shares sizing, edge/price/spread/depth/exposure evaluation returning `BracketDecision`.
- `src/wedge/paper.py` — scan orchestration:
  - scans floored into UTC buckets (default 30 minutes),
  - skips `resolution_ok is False` markets with structured logging,
  - caches forecasts per `(icao, target_date_local)` within a scan,
  - logs every bracket to `scan_rows` (qualified and rejected),
  - fills open orders when `best_ask <= limit_price`,
  - expires open orders when station-local target date has passed or market is closed,
  - blocks duplicate bracket orders and enforces city-day and daily exposure,
  - skips markets with existing rows in the same scan bucket for full idempotency.
- `src/wedge/cli.py` — `wedge scan --db data/wedge.db --interval-minutes 30`; `settle` and `report` remain labeled stubs.

## Test Coverage

The 239 passing tests cover:

- Station map and validation
- DB schema, constraints, helpers, cascade behavior, and idempotent initialization
- Gamma parsing/ingestion rules and bracket tiling against live-shape fixtures
- Ensemble parsing, local-day slicing, model/member splits, and caching
- Gaussian probabilities, continuity correction, and model output behavior
- CLOB response shape, unsorted live arrays, Decimal parsing, error cases
- Pricing maker bid, share sizing, all qualification/rejection conditions, exposure limits
- Paper scan end-to-end flow, same-bucket idempotency, two-bucket fill simulation, expiration by local date or market closure, duplicate guard, city-day/daily caps, resolution skip logging, forecast batching, and CLOB failure handling
- CLI parser/defaults, scan command DB initialization, summary output, and stub commands

All HTTP behavior in tests uses recorded real API shapes under `tests/fixtures/` and mocked transports. No live authenticated trading path exists.

## Operational Constraints Verified

- **Paper trading only:** no `py-clob-client` or `web3` imports; no wallet keys or signed orders.
- **Fixture discipline:** API response shapes are anchored to saved fixtures instead of guessed schemas.
- **Deterministic math:** Gaussian probabilities use `math.erf`; prices/sizes/exposure use exact `Decimal` arithmetic.
- **Time handling:** UTC ISO-8601 timestamps in storage; station-local dates for expiry and daily slicing.
- **Network discipline:** descriptive `User-Agent`, timeouts, exponential backoff/retries, structured logging.
- **Idempotency:** `UNIQUE(market_id, scan_bucket)` plus skip-on-existing-scan-rows prevents duplicate forecast runs, scan rows, and paper orders.
- **Auditability:** every bracket gets a `scan_rows` record; rejections carry a `reason_rejected`.

## Remaining Work

### Not Yet Implemented
- `src/wedge/metar.py` — aviationweather.gov observed truth, SPECI exclusion, T-group/North-American handling, daily running max.
- `src/wedge/settle.py` — Gamma resolution checks and METAR mismatch detection.
- `src/wedge/calibration.py` — Brier score, log loss, reliability curves, bootstrap confidence intervals.
- `src/wedge/cli.py` — wire `wedge settle` and `wedge report` commands.

### Recommended Next Steps
1. Implement and verify METAR parsing + running daily highs against saved live fixtures.
2. Implement settlement flow and mismatch checks, logging resolved outcomes by bracket.
3. Implement calibration/report metrics over settled paper orders.
4. Run a real-data paper scan/settle/report cycle into `data/wedge.db` and inspect logged outcomes.
5. Add operational documentation and optional scheduling guidance for repeated scans.

## Overall Status

Core research and paper-execution pipeline is **complete through Phase 7** and pushed to GitHub. Remaining work is the observation/settlement/reporting tail needed to close the loop and measure paper-trading performance.
