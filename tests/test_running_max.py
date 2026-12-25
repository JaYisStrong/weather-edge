"""Tests for same-day METAR running-max probability truncation."""

import copy
import json
import logging
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

from wedge.db import (
    connect,
    get_market_by_event_id,
    get_scan,
    init_db,
    insert_observation,
    list_brackets,
    list_scan_rows,
)
from wedge.forecast import EnsembleForecast
from wedge.gamma import parse_event
from wedge.metar import (
    observed_high,
    parse_metar_lines,
    running_high_from_observations,
    running_observed_high,
)
from wedge.paper import run_scan
from wedge.probability import GaussianModelV1, truncate_probabilities_for_running_max
from wedge.rules import parse_bracket_label
from wedge.stations import STATIONS

FIXTURES = Path(__file__).parent / "fixtures"
LONDON_EVENT = json.loads(
    (FIXTURES / "gamma_event_london_2026-12-21.json").read_text(encoding="utf-8")
)

KATL_LABELS = [
    "68°F or below",
    "69°F to 70°F",
    "71°F to 72°F",
    "73°F to 74°F",
    "75°F or higher",
]
KATL_ECMWF = [69.0, 70.0, 71.0]
KATL_GFS = [72.0, 73.0]
EGLC_ECMWF = [10.0, 10.5, 11.0]
EGLC_GFS = [11.5, 12.0]


@pytest.fixture()
def conn():
    c = connect(":memory:")
    init_db(c)
    yield c
    c.close()


def make_forecast(
    station,
    ecmwf: list[float],
    gfs: list[float],
    *,
    target_date: str = "2026-12-21",
) -> EnsembleForecast:
    return EnsembleForecast(
        icao=station.icao,
        target_date_local=target_date,
        unit=station.unit,
        ecmwf_maxes=list(ecmwf),
        gfs_maxes=list(gfs),
        fetched_at="2026-12-21T12:00:00Z",
        model_run_time=None,
        n_hours=24,
    )


def make_payload(
    station,
    ecmwf: list[float],
    gfs: list[float],
    *,
    target_date: str = "2026-12-21",
) -> dict:
    times = [f"{target_date}T{hour:02d}:00" for hour in range(24)]
    hourly: dict[str, list] = {"time": times}
    for idx, member in enumerate(ecmwf, start=1):
        hourly[f"temperature_2m_member{idx:02d}_ecmwf_ifs025_ensemble"] = [
            member
        ] * len(times)
    for idx, member in enumerate(gfs, start=1):
        hourly[f"temperature_2m_member{idx:02d}_ncep_gefs025"] = [member] * len(times)
    return {"timezone": station.tz, "hourly": hourly}


def make_katl_event(event_id: str = "katl-2026-12-21") -> dict:
    markets = []
    for idx, label in enumerate(KATL_LABELS):
        suffix = f"{event_id}-{idx}"
        markets.append(
            {
                "id": suffix,
                "groupItemTitle": label,
                "question": f"Will the highest temperature in Atlanta be {label} on December 21?",
                "outcomes": json.dumps(["Yes", "No"]),
                "outcomePrices": json.dumps(["0.5", "0.5"]),
                "clobTokenIds": json.dumps(
                    [f"yes-{suffix}", f"no-{suffix}"]
                ),
                "closed": False,
                "active": True,
            }
        )
    return {
        "id": event_id,
        "slug": "highest-temperature-in-atlanta-on-december-21-2026",
        "title": "Highest temperature in Atlanta on December 21?",
        "description": (
            "This market will resolve to the temperature range that contains "
            "the highest temperature reported at Hartsfield-Jackson Atlanta "
            "International Airport (KATL) on 21 Dec '26."
        ),
        "resolutionSource": "https://aviationweather.gov/api/data/metar?ids=KATL&format=raw",
        "eventDate": "2026-12-21",
        "closed": False,
        "markets": markets,
    }


def make_state(
    *,
    events: list[dict],
    payloads_by_tz: dict[str, dict],
    metar_response=None,
) -> dict:
    return {
        "events": events,
        "payloads_by_tz": payloads_by_tz,
        "metar_response": metar_response,
        "gamma_calls": 0,
        "forecast_calls": 0,
        "metar_calls": 0,
        "metar_params": [],
        "clob_calls": [],
        "requests": [],
    }


def make_transport(state: dict) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        path = request.url.path
        state["requests"].append((host, path, dict(request.url.params)))

        if host == "gamma-api.polymarket.com" and path == "/events":
            state["gamma_calls"] += 1
            return httpx.Response(200, json=copy.deepcopy(state["events"]))

        if host == "ensemble-api.open-meteo.com" and path == "/v1/ensemble":
            state["forecast_calls"] += 1
            tz = request.url.params.get("timezone", "")
            return httpx.Response(
                200, json=copy.deepcopy(state["payloads_by_tz"][tz])
            )

        if host == "aviationweather.gov" and path == "/api/data/metar":
            state["metar_calls"] += 1
            state["metar_params"].append(dict(request.url.params))
            response = state["metar_response"]
            if callable(response):
                response = response(request)
            if isinstance(response, BaseException):
                raise response
            if isinstance(response, httpx.Response):
                return response
            if response is None:
                return httpx.Response(204)
            return httpx.Response(200, text=response)

        if host == "clob.polymarket.com" and path == "/book":
            token = request.url.params.get("token_id", "")
            state["clob_calls"].append(token)
            return httpx.Response(
                200,
                json={
                    "asset_id": token,
                    "bids": [],
                    "asks": [],
                    "tick_size": "0.01",
                    "min_order_size": "5",
                },
            )

        return httpx.Response(404, json={"error": "unexpected route"})

    return httpx.MockTransport(handler)


def run_scan_mocked(conn, state: dict, now: datetime, **kwargs):
    return run_scan(
        conn,
        now=now,
        transport=make_transport(state),
        sleep=lambda _seconds: None,
        max_retries=0,
        backoff_base=0.0,
        **kwargs,
    )


def models_by_label(conn, event_id: str, summary) -> dict[str, float]:
    market = get_market_by_event_id(conn, event_id)
    assert market is not None
    scan = get_scan(conn, market_id=market.id, scan_bucket=summary.scan_bucket)
    assert scan is not None
    labels = {b.id: b.label for b in list_brackets(conn, market.id)}
    return {
        labels[row.bracket_id]: row.p_model
        for row in list_scan_rows(conn, scan.id)
    }


# --------------------------------------------------------------------------
# Pure truncation helper
# --------------------------------------------------------------------------


def test_truncate_fahrenheit_katl_renormalizes_with_decimal_precision():
    station = STATIONS["KATL"]
    brackets = [parse_bracket_label(label) for label in KATL_LABELS]
    forecast = make_forecast(station, KATL_ECMWF, KATL_GFS)
    original = GaussianModelV1().predict(forecast, station, brackets)
    assert all(p > 0.0 for p in original.probabilities)

    result = truncate_probabilities_for_running_max(
        original.probabilities, brackets, 72
    )

    assert result.adjusted is True
    assert result.fallback_reason is None
    assert result.brackets_zeroed == 2
    assert len(result.probabilities) == len(brackets)
    assert all(isinstance(p, Decimal) for p in result.probabilities)
    assert result.probabilities[0] == Decimal("0")
    assert result.probabilities[1] == Decimal("0")
    assert result.probabilities[2] > 0
    assert sum(result.probabilities) == Decimal("1")

    survivors = [2, 3, 4]
    total = sum(Decimal(str(original.probabilities[i])) for i in survivors)
    for idx in survivors:
        expected = Decimal(str(original.probabilities[idx])) / total
        assert float(result.probabilities[idx]) == pytest.approx(
            float(expected), abs=1e-15
        )


def test_truncate_celsius_eglc_renormalizes_exactly():
    spec = parse_event(copy.deepcopy(LONDON_EVENT))
    station = spec.station
    brackets = [m.bracket for m in spec.brackets]
    forecast = make_forecast(station, EGLC_ECMWF, EGLC_GFS)
    original = GaussianModelV1().predict(forecast, station, brackets)

    result = truncate_probabilities_for_running_max(
        original.probabilities, brackets, 10
    )

    assert result.adjusted is True
    assert result.brackets_zeroed == 7
    assert sum(result.probabilities) == Decimal("1")
    for market_spec, probability in zip(spec.brackets, result.probabilities):
        bracket = market_spec.bracket
        if bracket.high is not None and bracket.high < 10:
            assert probability == Decimal("0")
        else:
            assert probability > 0
    by_label = {
        market_spec.label: probability
        for market_spec, probability in zip(spec.brackets, result.probabilities)
    }
    assert by_label["9°C"] == Decimal("0")
    assert by_label["10°C"] > 0


def test_truncate_falls_back_when_running_max_exceeds_all_finite_bounds():
    spec = parse_event(copy.deepcopy(LONDON_EVENT))
    station = spec.station
    brackets = [m.bracket for m in spec.brackets]
    original = GaussianModelV1().predict(
        make_forecast(station, EGLC_ECMWF, EGLC_GFS), station, brackets
    )

    result = truncate_probabilities_for_running_max(
        original.probabilities, brackets, 14
    )

    assert result.adjusted is False
    assert result.brackets_zeroed == 0
    assert result.fallback_reason == "running_max_exceeds_all_finite_bounds"
    assert result.probabilities == tuple(
        Decimal(str(p)) for p in original.probabilities
    )


# --------------------------------------------------------------------------
# METAR observed high with and without SPECI
# --------------------------------------------------------------------------


def test_running_high_excludes_speci_like_settlement_observed_high(conn):
    insert_observation(
        conn,
        icao="EGLC",
        obs_time="2026-12-21T10:20:00Z",
        temp_c=9.0,
        raw="METAR EGLC 211020Z 29010KT 9999 NCD 09/07 Q1009",
        is_speci=False,
    )
    insert_observation(
        conn,
        icao="EGLC",
        obs_time="2026-12-21T11:20:00Z",
        temp_c=10.0,
        raw="SPECI EGLC 211120Z 29010KT 9999 NCD 10/08 Q1009",
        is_speci=True,
    )
    assert observed_high(conn, "EGLC", "2026-12-21") == 9
    assert observed_high(conn, "EGLC", "2026-12-21", include_speci=True) == 10
    assert running_observed_high(conn, "EGLC", "2026-12-21") == 9

    parsed = parse_metar_lines(
        [
            "METAR EGLC 211020Z 29010KT 9999 NCD 09/07 Q1009",
            "SPECI EGLC 211120Z 29010KT 9999 NCD 10/08 Q1009",
        ],
        reference_time=datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc),
        include_speci=True,
    )
    assert running_high_from_observations(parsed, "EGLC", "2026-12-21") == 9
    assert (
        running_high_from_observations(
            [obs for obs in parsed if obs.is_speci], "EGLC", "2026-12-21"
        )
        is None
    )


# --------------------------------------------------------------------------
# Scan integration: same-day truncation
# --------------------------------------------------------------------------


def test_scan_same_day_katl_fahrenheit_truncates_and_renormalizes(conn, caplog):
    station = STATIONS["KATL"]
    event = make_katl_event()
    state = make_state(
        events=[event],
        payloads_by_tz={station.tz: make_payload(station, KATL_ECMWF, KATL_GFS)},
        metar_response=(
            "METAR KATL 211851Z 00000KT 10SM CLR 22/10 A3000 "
            "RMK AO2 T02220000\n"
        ),
    )
    now = datetime(2026, 12, 21, 23, 0, tzinfo=timezone.utc)

    with caplog.at_level(logging.INFO, logger="wedge.paper"):
        summary = run_scan_mocked(conn, state, now)

    assert summary.markets_scanned == 1
    assert summary.markets_failed == 0
    assert summary.brackets_logged == 5
    assert state["metar_calls"] == 1
    assert state["metar_params"][0]["ids"] == "KATL"

    models = models_by_label(conn, event["id"], summary)
    assert models["68°F or below"] == 0.0
    assert models["69°F to 70°F"] == 0.0
    assert models["71°F to 72°F"] > 0.0
    assert sum(models.values()) == pytest.approx(1.0)
    assert all(0.0 <= value <= 1.0 for value in models.values())

    applied = [
        record.getMessage()
        for record in caplog.records
        if record.name == "wedge.paper"
        and record.getMessage().startswith("running_max_truncation_applied")
    ]
    assert len(applied) == 1
    payload = json.loads(applied[0].split(" ", 1)[1])
    assert payload["station"] == "KATL"
    assert payload["target_date_local"] == "2026-12-21"
    assert payload["running_max"] == 72
    assert payload["unit"] == "F"
    assert payload["brackets_zeroed"] == 2
    from wedge.db import list_forecast_runs

    market = get_market_by_event_id(conn, event["id"])
    scan = get_scan(conn, market_id=market.id, scan_bucket=summary.scan_bucket)
    runs = list_forecast_runs(conn, scan.id)
    assert len(runs) == 1
    assert runs[0].running_max == 72.0


def test_scan_same_day_eglc_celsius_excludes_speci_and_renormalizes(conn, caplog):
    station = STATIONS["EGLC"]
    event = copy.deepcopy(LONDON_EVENT)
    state = make_state(
        events=[event],
        payloads_by_tz={station.tz: make_payload(station, EGLC_ECMWF, EGLC_GFS)},
        metar_response=(
            "METAR EGLC 210820Z AUTO 29010KT 9999 NCD 09/07 Q1009\n"
            "SPECI EGLC 211020Z AUTO 29010KT 9999 NCD 10/08 Q1009\n"
        ),
    )
    now = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)

    with caplog.at_level(logging.INFO, logger="wedge.paper"):
        summary = run_scan_mocked(conn, state, now)

    assert summary.markets_scanned == 1
    assert summary.markets_failed == 0
    assert summary.brackets_logged == 11
    assert state["metar_calls"] == 1
    assert state["metar_params"][0]["ids"] == "EGLC"

    models = models_by_label(conn, event["id"], summary)
    assert len(models) == 11
    for label, value in models.items():
        bracket = parse_bracket_label(label)
        if bracket.high is not None and bracket.high < 9:
            assert value == 0.0
        else:
            assert value > 0.0
    # Routine reports alone peak at 9°C; the 10°C SPECI must be ignored.
    assert models["9°C"] > 0.0
    assert models["10°C"] > 0.0
    assert sum(models.values()) == pytest.approx(1.0)

    applied = [
        record.getMessage()
        for record in caplog.records
        if record.name == "wedge.paper"
        and record.getMessage().startswith("running_max_truncation_applied")
    ]
    assert len(applied) == 1
    payload = json.loads(applied[0].split(" ", 1)[1])
    assert payload["station"] == "EGLC"
    assert payload["target_date_local"] == "2026-12-21"
    assert payload["running_max"] == 9
    assert payload["unit"] == "C"
    assert payload["brackets_zeroed"] == 6
    from wedge.db import list_forecast_runs

    market = get_market_by_event_id(conn, event["id"])
    scan = get_scan(conn, market_id=market.id, scan_bucket=summary.scan_bucket)
    runs = list_forecast_runs(conn, scan.id)
    assert len(runs) == 1
    assert runs[0].running_max == 9.0


def test_scan_fetches_metar_once_per_station_per_scan(conn):
    station = STATIONS["KATL"]
    first_event = make_katl_event("katl-2026-12-21-a")
    second_event = make_katl_event("katl-2026-12-21-b")
    state = make_state(
        events=[first_event, second_event],
        payloads_by_tz={station.tz: make_payload(station, KATL_ECMWF, KATL_GFS)},
        metar_response=(
            "METAR KATL 211851Z 00000KT 10SM CLR 22/10 A3000 "
            "RMK AO2 T02220000\n"
        ),
    )
    now = datetime(2026, 12, 21, 23, 0, tzinfo=timezone.utc)

    summary = run_scan_mocked(conn, state, now)

    assert summary.markets_scanned == 2
    assert summary.brackets_logged == 10
    assert state["forecast_calls"] == 1
    assert state["metar_calls"] == 1
    assert len(state["metar_params"]) == 1


# --------------------------------------------------------------------------
# Scan integration: day-ahead skip and graceful fallbacks
# --------------------------------------------------------------------------


def test_scan_day_ahead_tomorrow_skips_metar_without_truncation(conn, caplog):
    station = STATIONS["KATL"]
    event = make_katl_event()
    state = make_state(
        events=[event],
        payloads_by_tz={station.tz: make_payload(station, KATL_ECMWF, KATL_GFS)},
        metar_response=(
            "METAR KATL 211851Z 00000KT 10SM CLR 22/10 A3000 "
            "RMK AO2 T02220000\n"
        ),
    )
    # 10:00 local in Atlanta on Dec 20; target 2026-12-21 is tomorrow.
    now = datetime(2026, 12, 20, 15, 0, tzinfo=timezone.utc)

    with caplog.at_level(logging.INFO, logger="wedge.paper"):
        summary = run_scan_mocked(conn, state, now)

    assert summary.markets_scanned == 1
    assert summary.markets_failed == 0
    assert state["metar_calls"] == 0
    assert state["metar_params"] == []

    brackets = [parse_bracket_label(label) for label in KATL_LABELS]
    original = GaussianModelV1().predict(
        make_forecast(station, KATL_ECMWF, KATL_GFS), station, brackets
    )
    expected = dict(zip(KATL_LABELS, original.probabilities))
    models = models_by_label(conn, event["id"], summary)
    for label, value in models.items():
        assert value == pytest.approx(expected[label])
        assert value > 0.0
    assert not any(
        "running_max_truncation_applied" in record.getMessage()
        for record in caplog.records
    )
    from wedge.db import list_forecast_runs

    market = get_market_by_event_id(conn, event["id"])
    scan = get_scan(conn, market_id=market.id, scan_bucket=summary.scan_bucket)
    runs = list_forecast_runs(conn, scan.id)
    assert len(runs) == 1
    assert runs[0].running_max is None


@pytest.mark.parametrize(
    ("metar_response", "reason"),
    [
        (httpx.Response(503, text="weather service down"), "metar_fetch_failed"),
        (None, "no_same_day_observations"),
        (
            "METAR KATL 201851Z 00000KT 10SM CLR 22/10 A3000 RMK AO2 T02220000\n",
            "no_same_day_observations",
        ),
    ],
)
def test_scan_metar_error_or_zero_same_day_observations_falls_back(
    conn, caplog, metar_response, reason
):
    station = STATIONS["KATL"]
    event = make_katl_event()
    state = make_state(
        events=[event],
        payloads_by_tz={station.tz: make_payload(station, KATL_ECMWF, KATL_GFS)},
        metar_response=metar_response,
    )
    now = datetime(2026, 12, 21, 23, 0, tzinfo=timezone.utc)

    with caplog.at_level(logging.INFO, logger="wedge.paper"):
        summary = run_scan_mocked(conn, state, now)

    assert summary.markets_scanned == 1
    assert summary.markets_failed == 0
    assert summary.brackets_logged == 5
    assert state["metar_calls"] == 1

    brackets = [parse_bracket_label(label) for label in KATL_LABELS]
    original = GaussianModelV1().predict(
        make_forecast(station, KATL_ECMWF, KATL_GFS), station, brackets
    )
    expected = dict(zip(KATL_LABELS, original.probabilities))
    models = models_by_label(conn, event["id"], summary)
    for label, value in models.items():
        assert value == pytest.approx(expected[label])
        assert value > 0.0
    assert not any(
        "running_max_truncation_applied" in record.getMessage()
        for record in caplog.records
    )
    from wedge.db import list_forecast_runs

    market = get_market_by_event_id(conn, event["id"])
    scan = get_scan(conn, market_id=market.id, scan_bucket=summary.scan_bucket)
    runs = list_forecast_runs(conn, scan.id)
    assert len(runs) == 1
    assert runs[0].running_max is None

    fallback = [
        record.getMessage()
        for record in caplog.records
        if record.name == "wedge.paper"
        and record.getMessage().startswith("scan_running_max_fallback")
    ]
    assert len(fallback) == 1
    payload = json.loads(fallback[0].split(" ", 1)[1])
    assert payload["station"] == "KATL"
    assert payload["target_date_local"] == "2026-12-21"
    assert payload["reason"] == reason
