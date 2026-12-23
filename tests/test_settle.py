import copy
import json
import logging
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest

from wedge.db import connect, get_market_by_event_id, init_db
from wedge.gamma import ingest_event
from wedge.settle import _metar_hours_needed, _resolve_metar_high, run_settlement
from wedge.stations import STATIONS

FIXTURES = Path(__file__).parent / "fixtures"
KLGA_RAW = (FIXTURES / "metar_klga.txt").read_text(encoding="utf-8")
RESOLVED_EVENT = json.loads(
    (FIXTURES / "gamma_event_resolved.json").read_text(encoding="utf-8")
)

NOW = datetime(2026, 12, 22, 12, 0, 0, tzinfo=timezone.utc)
KLGA = STATIONS["KLGA"]


@pytest.fixture()
def conn():
    c = connect(":memory:")
    init_db(c)
    yield c
    c.close()


def _make_transport(seen: dict) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        if host == "gamma-api.polymarket.com" and request.url.path == "/events":
            return httpx.Response(200, json=copy.deepcopy(RESOLVED_EVENT))
        if host == "aviationweather.gov" and request.url.path == "/api/data/metar":
            seen["metar_params"] = dict(request.url.params)
            return httpx.Response(200, text=KLGA_RAW)
        return httpx.Response(
            404, json={"error": "unexpected route", "url": str(request.url)}
        )

    return httpx.MockTransport(handler)


def test_resolve_metar_high_with_metar_hours_none_uses_dynamic_hours(conn):
    ingest_event(conn, RESOLVED_EVENT)
    market = get_market_by_event_id(conn, "1585808")
    assert market is not None

    expected_hours = _metar_hours_needed(KLGA, market.target_date_local, NOW)
    assert expected_hours == 37

    seen: dict = {}
    observed, error = _resolve_metar_high(
        conn,
        market=market,
        station=KLGA,
        now_dt=NOW,
        metar_hours=None,
        transport=_make_transport(seen),
        timeout=5.0,
        max_retries=0,
        backoff_base=0.0,
        sleep=lambda _seconds: None,
        cache={},
        log=logging.getLogger("wedge.settle"),
    )

    assert error is None
    assert observed == 53
    assert seen["metar_params"]["ids"] == "KLGA"
    assert seen["metar_params"]["hours"] == str(expected_hours)


def test_run_settlement_with_metar_hours_none_exercises_metar_hours_needed(conn):
    ingest_event(conn, RESOLVED_EVENT)
    market = get_market_by_event_id(conn, "1585808")
    assert market is not None

    expected_hours = _metar_hours_needed(KLGA, market.target_date_local, NOW)
    seen: dict = {}
    summary = run_settlement(
        conn,
        now=NOW,
        transport=_make_transport(seen),
        metar_hours=None,
        sleep=lambda _seconds: None,
        max_retries=0,
        backoff_base=0.0,
    )

    assert summary.markets_checked == 1
    assert summary.markets_newly_settled == 1
    assert summary.brackets_graded == 11
    assert summary.resolution_mismatches == 0
    assert seen["metar_params"]["hours"] == str(expected_hours)
