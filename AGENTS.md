# AGENTS.md — Standing Rules for `weather-edge`

## Core Constraints
- **Stack:** Python 3.11+, core `wedge` CLI/scanner dependencies remain strictly stdlib + `httpx` (with `pytest` for tests). `streamlit` and `plotly` are allowed **only** as optional dependencies in the `[dashboard]` extra and may be imported **only** by `src/wedge/dashboard.py` for the read-only dashboard. Do not add other third-party packages (`scipy`, `pandas`, `pydantic`, etc.) without explicit approval.
- **Paper Trading Only:** Never import `py-clob-client` or `web3`. Never read, write, or request wallet private keys, mnemonics, or authenticated Polymarket CLOB credentials. The dashboard must connect to SQLite in read-only URI mode and never mutate trading state.
- **One Phase Per Session:** Implement only the requested phase. Run `pytest`, verify a clean diff, commit, and stop for approval before starting the next phase.

## API & Fixture Discipline
- **Never Guess Response Shapes:** Before writing any parser (`gamma.py`, `forecast.py`, `clob.py`, `metar.py`), fetch live responses from the real endpoint, save raw JSON into `tests/fixtures/`, and show the observed fields.
- **Explicit Sorting:** Never trust API array ordering (especially Polymarket CLOB bids/asks). Sort bids descending and asks ascending explicitly.
- **Rate Limits & Headers:**
  - Always include a descriptive `User-Agent` header on HTTP requests (required by `aviationweather.gov`).
  - Batch Open-Meteo `/v1/ensemble` (`ecmwf_ifs025`, `gfs025`) requests **once per `(icao, target_date_local)` per scan**, never once per bracket.
  - Every network call must enforce timeouts, exponential backoff retries, and structured error logging.

## Math, Time & Database Integrity
- **Pure Functions First:** Keep probability (`probability.py`) and pricing/sizing (`pricing.py`) as pure, deterministic functions with zero I/O.
- **Exact Math:** Use `math.erf` for `norm_cdf` and `Decimal` (or integer ticks) for order-book prices to avoid floating-point rounding drift.
- **Gaussian Bracket Formula:** For integer degree bounds `[low, high]`, use continuity-corrected bounds:
  - `closed`: `norm_cdf((high + 0.5 - mu) / sigma) - norm_cdf((low - 0.5 - mu) / sigma)`
  - `lower`: `norm_cdf((high + 0.5 - mu) / sigma)`
  - `upper`: `1.0 - norm_cdf((low - 0.5 - mu) / sigma)`
- **Timestamps & Timezones:** Store all database timestamps as UTC ISO-8601 strings. Slice hourly forecasts and METAR daily highs using each station's IANA `zoneinfo` local midnight-to-midnight day (`[00:00, 24:00)`).
- **METAR Parsing:** Exclude `SPECI` reports. Support North American `T-group` tenths-of-°C remarks converted to °F (half-up rounding) as well as international whole-degree °C reports.
- **Full Logging & Idempotency:** Every scan must insert a `scan_rows` record for **every** bracket (both qualified and rejected, with `reason_rejected`). Enforce `UNIQUE(market_id, scan_bucket)` so repeated scans in the same bucket are idempotent.

## Target Repository Layout
```text
weather-edge/
├── AGENTS.md
├── pyproject.toml
├── src/wedge/
│   ├── __init__.py
│   ├── config.py        # constants, risk thresholds, paths
│   ├── stations.py      # ICAO map, lat/lon, IANA tz, unit F/C, sigma floor
│   ├── db.py            # SQLite schema + idempotent helpers
│   ├── gamma.py         # Gamma market discovery
│   ├── rules.py         # bracket label parser, tiling check, rules sha256
│   ├── forecast.py      # Open-Meteo ensemble ingestion
│   ├── probability.py   # pure: Gaussian bracket probabilities
│   ├── clob.py          # order book fetch + canonicalization
│   ├── pricing.py       # pure: maker bid, sizing, edge filters
│   ├── paper.py         # conservative paper order + fill simulation
│   ├── metar.py         # aviationweather.gov observed truth + running max
│   ├── settle.py        # Gamma resolution + METAR mismatch check
│   ├── calibration.py   # Brier score, log loss, reliability, bootstrap CI
│   ├── dashboard.py     # optional read-only Streamlit + Plotly dashboard
│   └── cli.py           # scan | settle | backup | report
└── tests/
    ├── fixtures/        # recorded real API JSON
    └── test_*.py
```
