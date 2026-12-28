#!/usr/bin/env python3
"""Probe public API availability for weather-edge research (read-only).

Saves complete responses before any parser work. No DB writes, no auth.
"""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent
RAW = ROOT / "raw_v2"
RAW.mkdir(parents=True, exist_ok=True)
HEADERS = {"User-Agent": "weather-edge-research/0.2 (+paper-trading research)"}


def safe_json(resp: httpx.Response):
    try:
        return resp.json()
    except Exception:
        return {"_text_head": resp.text[:20000], "_json_error": True}


def fetch(name: str, url: str, params: dict | None = None) -> None:
    last = None
    for attempt in range(3):
        try:
            r = httpx.get(url, params=params, headers=HEADERS, timeout=30.0, follow_redirects=True)
            out = {
                "meta": {
                    "url": str(r.url),
                    "status": r.status_code,
                    "content_type": r.headers.get("content-type"),
                    "fetched_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                },
                "body": safe_json(r),
            }
            (RAW / name).write_text(json.dumps(out, ensure_ascii=False, indent=2))
            print(name, r.status_code, len(r.content))
            return
        except Exception as exc:  # noqa: BLE001
            last = exc
            time.sleep(0.5 * (2**attempt))
    (RAW / name).write_text(json.dumps({"error": repr(last), "url": url, "params": params}, indent=2))
    print(name, "ERROR", repr(last))


def db():
    conn = sqlite3.connect("file:data/wedge.db?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def main() -> None:
    conn = db()
    row = conn.execute(
        """select b.token_id_yes, m.event_id, m.icao, m.target_date_local
           from brackets b join markets m on m.id=b.market_id
           where m.icao='KLGA' and m.target_date_local='2026-12-22'
           order by b.id limit 1"""
    ).fetchone()
    token = row["token_id_yes"]
    event_id = row["event_id"]
    # Known conditionId from the saved Gamma event sample; fallback to DB event.
    gamma = json.loads((ROOT / "raw/gamma_event_known.json").read_text())["body"]
    condition = gamma["markets"][0]["conditionId"]

    # Gamma series/event enumeration.
    fetch("gamma_series_nyc.json", "https://gamma-api.polymarket.com/series/10005")
    fetch(
        "gamma_events_series_nyc_closed.json",
        "https://gamma-api.polymarket.com/events",
        {"series_id": "10005", "closed": "true", "limit": 100, "offset": 0, "order": "endDate", "ascending": "true"},
    )
    fetch(
        "gamma_events_tag_weather_closed.json",
        "https://gamma-api.polymarket.com/events",
        {"tag_id": "84", "closed": "true", "limit": 20, "offset": 0, "order": "endDate", "ascending": "true"},
    )
    fetch("gamma_event_id_known.json", f"https://gamma-api.polymarket.com/events/{event_id}")

    # Polymarket price history variants (same token, different query shapes).
    fetch("prices_v2_max.json", "https://data-api.polymarket.com/v2/prices-history", {"token_id": token, "interval": "max"})
    fetch("prices_v2_1h.json", "https://data-api.polymarket.com/v2/prices-history", {"token_id": token, "interval": "1h"})
    fetch(
        "prices_v2_window.json",
        "https://data-api.polymarket.com/v2/prices-history",
        {"token_id": token, "startTs": 1797724800, "endTs": 1797900000, "fidelity": 60},
    )
    fetch(
        "prices_v2_startend.json",
        "https://data-api.polymarket.com/v2/prices-history",
        {"token_id": token, "startTs": 1797724800, "endTs": 1797900000},
    )
    fetch(
        "prices_v1_legacy.json",
        "https://data-api.polymarket.com/prices-history",
        {"market": token, "interval": "max", "fidelity": 60},
    )

    # Public trade prints / market endpoints.
    fetch("trades_by_market.json", "https://data-api.polymarket.com/trades", {"market": condition, "limit": 20})
    fetch(
        "trades_by_market_time.json",
        "https://data-api.polymarket.com/trades",
        {"market": condition, "limit": 20, "takerOnly": "false"},
    )
    fetch("trades_by_token.json", "https://data-api.polymarket.com/trades", {"asset": token, "limit": 20})
    fetch("data_api_docs_prices.html", "https://docs.polymarket.com/market-data/prices-order-books")
    fetch("data_api_docs_trades.html", "https://docs.polymarket.com/market-data/trade-history")

    # NWS archived observations / points.
    fetch(
        "nws_obs_klga_window.json",
        "https://api.weather.gov/stations/KLGA/observations",
        {"start": "2026-12-22T00:00:00Z", "end": "2026-12-23T00:00:00Z"},
    )
    fetch(
        "nws_obs_klga_limit500.json",
        "https://api.weather.gov/stations/KLGA/observations",
        {"limit": 500},
    )
    fetch("nws_points_klga_grid.json", "https://api.weather.gov/points/40.7769,-73.8740")

    # Open-Meteo historical forecast / previous-runs variants.
    base = "https://historical-forecast-api.open-meteo.com/v1/forecast"
    prev = "https://previous-runs-api.open-meteo.com/v1/forecast"
    common = {
        "latitude": 40.776927,
        "longitude": -73.873966,
        "hourly": "temperature_2m",
        "temperature_unit": "fahrenheit",
        "timezone": "America/New_York",
    }
    fetch(
        "om_hist_models_broad.json",
        base,
        {**common, "start_date": "2026-12-20", "end_date": "2026-12-22", "models": "ecmwf_ifs025,gfs025,ncep_nbm_conus,ncep_hrrr_conus"},
    )
    fetch(
        "om_prev_window_models.json",
        prev,
        {**common, "start_date": "2026-12-20", "end_date": "2026-12-22", "models": "gfs_seamless,ncep_nbm_conus,ncep_hrrr_conus"},
    )
    fetch(
        "om_prev_models_gfs_hrrr.json",
        prev,
        {**common, "past_days": 10, "forecast_days": 1, "models": "gfs_seamless,ncep_hrrr_conus,ncep_nbm_conus"},
    )
    fetch("om_models_list.json", "https://api.open-meteo.com/v1/models")

    # IEM archived observations and MOS/NBM discovery pages.
    fetch(
        "iem_asos_klga_20261222.json",
        "https://mesonet.agron.iastate.edu/cgi-bin/request/asos.py",
        {
            "station": "LGA",
            "data": "tmpf",
            "year1": 2026,
            "month1": 12,
            "day1": 22,
            "year2": 2026,
            "month2": 12,
            "day2": 23,
            "tz": "America/New_York",
            "format": "json",
        },
    )
    fetch("iem_mos_page.html", "https://mesonet.agron.iastate.edu/mos/")
    fetch("iem_nws_mos_docs.html", "https://mesonet.agron.iastate.edu/request/mos/")
    fetch("iem_afos_page.html", "https://mesonet.agron.iastate.edu/afos/")
    fetch("iem_api_1_nws.json", "https://mesonet.agron.iastate.edu/api/1/nws/")
    fetch("nomads_nbm_page.html", "https://nomads.ncep.noaa.gov/pub/data/nccf/com/blend/prod/")
    fetch("nomads_hrrr_page.html", "https://nomads.ncep.noaa.gov/pub/data/nccf/com/hrrr/prod/")
    conn.close()


if __name__ == "__main__":
    main()
