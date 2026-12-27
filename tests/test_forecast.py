import copy
import json
import logging
import math
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from wedge.forecast import (
    ForecastClient,
    ForecastFetchError,
    ForecastParseError,
    expected_local_day_hours,
    fetch_ensemble,
    parse_ensemble_payload,
    select_local_day_indices,
    split_member_keys,
)
from wedge.stations import STATIONS

FIXTURE = Path(__file__).parent / "fixtures" / "open_meteo_klga.json"
KLGA = STATIONS["KLGA"]
EGLC = STATIONS["EGLC"]
KORD = STATIONS["KORD"]

ECMWF_SUFFIX = "ecmwf_ifs025_ensemble"
GFS_SUFFIX = "ncep_gefs025"


def load_fixture() -> dict:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def ecmwf_key(i: int) -> str:
    return f"temperature_2m_member{i:02d}_{ECMWF_SUFFIX}"


def gfs_key(i: int) -> str:
    return f"temperature_2m_member{i:02d}_{GFS_SUFFIX}"


def naive_times(day: str, n: int = 24) -> list[str]:
    return [f"{day}T{h:02d}:00" for h in range(n)]


def make_payload(
    times: list[str],
    *,
    ecmwf: dict[int, list] | None = None,
    gfs: dict[int, list] | None = None,
    controls: dict[str, list] | None = None,
    timezone_name: str | None = "America/New_York",
    model_run_time: str | None = None,
) -> dict:
    hourly: dict = {"time": list(times)}
    for i, vals in (ecmwf or {}).items():
        hourly[ecmwf_key(i)] = list(vals)
    for i, vals in (gfs or {}).items():
        hourly[gfs_key(i)] = list(vals)
    for k, vals in (controls or {}).items():
        hourly[k] = list(vals)
    payload: dict = {"hourly": hourly}
    if timezone_name is not None:
        payload["timezone"] = timezone_name
    if model_run_time is not None:
        payload["model_run_time"] = model_run_time
    return payload


def local_day_offset_iso_times(station, target_date: str) -> list[str]:
    """All hourly instants in station-local day, as offset-aware ISO strings."""
    d = date.fromisoformat(target_date)
    tz = station.zone
    start = datetime(d.year, d.month, d.day, 0, 0, tzinfo=tz).astimezone(timezone.utc)
    nd = d + timedelta(days=1)
    end = datetime(nd.year, nd.month, nd.day, 0, 0, tzinfo=tz).astimezone(timezone.utc)
    out: list[str] = []
    t = start
    while t < end:
        out.append(t.astimezone(tz).isoformat())
        t += timedelta(hours=1)
    return out


def local_day_naive_times(station, target_date: str) -> list[str]:
    return [
        datetime.fromisoformat(ts).replace(tzinfo=None).strftime("%Y-%m-%dT%H:%M")
        for ts in local_day_offset_iso_times(station, target_date)
    ]


def _fixture_expected(raw: dict, day: str, suffix: str) -> list[float]:
    hourly = raw["hourly"]
    idx = [i for i, t in enumerate(hourly["time"]) if t.startswith(day + "T")]
    keys = [
        k
        for k in hourly
        if k.startswith("temperature_2m_member") and k.endswith(suffix)
    ]
    keys.sort(key=lambda k: int(k.split("_member")[1].split("_")[0]))
    return [max(hourly[k][i] for i in idx) for k in keys]


# --------------------------------------------------------------------------
# Fixture observations
# --------------------------------------------------------------------------


def test_live_fixture_shape_and_key_names():
    raw = load_fixture()
    hourly = raw["hourly"]
    assert raw["timezone"] == "America/New_York"
    assert raw["hourly_units"]["time"] == "iso8601"
    # local naive timestamps, 3 days x 24 h
    assert len(hourly["time"]) == 72
    assert hourly["time"][0] == "2026-12-21T00:00"
    assert hourly["time"][-1] == "2026-12-23T23:00"

    # Observed deterministic control columns (no memberNN segment)
    assert "temperature_2m_ecmwf_ifs025_ensemble" in hourly
    assert "temperature_2m_ncep_gefs025" in hourly  # requested gfs025 -> ncep_gefs025
    # 50 ECMWF members + 30 GFS/GEFS members + time + 2 controls = 83 keys
    assert len(hourly) == 83
    ecmwf_keys, gfs_keys = split_member_keys(hourly.keys())
    assert len(ecmwf_keys) == 50
    assert len(gfs_keys) == 30
    assert all(k.endswith("_" + ECMWF_SUFFIX) for k in ecmwf_keys)
    assert all(k.endswith("_" + GFS_SUFFIX) for k in gfs_keys)
    assert "temperature_2m_ecmwf_ifs025_ensemble" not in ecmwf_keys
    assert "temperature_2m_ncep_gefs025" not in gfs_keys
    # sorted by member number ascending
    assert ecmwf_keys[0] == ecmwf_key(1) and ecmwf_keys[-1] == ecmwf_key(50)
    assert gfs_keys[0] == gfs_key(1) and gfs_keys[-1] == gfs_key(30)
    # no model run timestamp field in live response
    assert "model_run_time" not in raw


def test_parse_klga_fixture_daily_maxes_and_separation():
    raw = load_fixture()
    result = parse_ensemble_payload(
        raw, KLGA, "2026-12-21", fetched_at="2026-12-21T15:30:00Z"
    )
    assert result.icao == "KLGA"
    assert result.target_date_local == "2026-12-21"
    assert result.unit == "F"
    assert result.fetched_at == "2026-12-21T15:30:00Z"
    assert result.model_run_time is None
    assert result.n_hours == 24

    assert len(result.ecmwf_maxes) == 50
    assert len(result.gfs_maxes) == 30
    assert result.ecmwf_maxes == _fixture_expected(raw, "2026-12-21", ECMWF_SUFFIX)
    assert result.gfs_maxes == _fixture_expected(raw, "2026-12-21", GFS_SUFFIX)

    # another local day slices different timestamps
    day2 = parse_ensemble_payload(raw, KLGA, "2026-12-22")
    assert day2.n_hours == 24
    assert day2.ecmwf_maxes == _fixture_expected(raw, "2026-12-22", ECMWF_SUFFIX)
    assert day2.gfs_maxes == _fixture_expected(raw, "2026-12-22", GFS_SUFFIX)
    assert day2.ecmwf_maxes != result.ecmwf_maxes
    # default fetched_at is a UTC ISO-8601 Z string
    assert re.match(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$", day2.fetched_at)


def test_control_columns_are_excluded():
    times = naive_times("2026-12-21")
    payload = make_payload(
        times,
        ecmwf={1: [50.0] * 24},
        gfs={1: [40.0] * 24},
        controls={
            "temperature_2m_ecmwf_ifs025_ensemble": [999.0] * 24,
            "temperature_2m_ncep_gefs025": [888.0] * 24,
        },
    )
    result = parse_ensemble_payload(payload, KLGA, "2026-12-21", fetched_at="t")
    assert result.ecmwf_maxes == [50.0]
    assert result.gfs_maxes == [40.0]
    assert 999.0 not in result.ecmwf_maxes
    assert 888.0 not in result.gfs_maxes
    assert result.model_run_time is None


def test_model_run_time_returned_when_present():
    payload = make_payload(
        naive_times("2026-12-21"),
        ecmwf={1: [50.0] * 24},
        gfs={1: [40.0] * 24},
        model_run_time="2026-12-21T12:00:00Z",
    )
    result = parse_ensemble_payload(payload, KLGA, "2026-12-21", fetched_at="t")
    assert result.model_run_time == "2026-12-21T12:00:00Z"


# --------------------------------------------------------------------------
# Missing / NaN values and insufficient hours
# --------------------------------------------------------------------------


def test_missing_nan_and_insufficient_member_handling(caplog):
    times = naive_times("2026-12-21")
    m1 = [50.0] * 24
    m1[0] = 60.0
    m1[1] = None
    m1[2] = float("nan")
    m1[3] = float("inf")
    m1[23] = 70.0  # valid max after ignoring None/NaN/inf

    m2 = [None] * 24  # zero valid -> skipped

    m3 = [100.0] * 17 + [None] * 7  # 17 valid < 18 threshold -> skipped

    m4 = [80.0] * 18 + [None] * 6  # exactly 18 valid threshold -> kept

    g1 = [50.0] * 24
    g1[5] = float("nan")
    g1[6] = None
    g1[7] = 65.0  # max

    payload = make_payload(
        times,
        ecmwf={1: m1, 2: m2, 3: m3, 4: m4},
        gfs={1: g1},
    )
    with caplog.at_level(logging.WARNING, logger="wedge.forecast"):
        result = parse_ensemble_payload(payload, KLGA, "2026-12-21", fetched_at="t")

    assert result.ecmwf_maxes == [70.0, 80.0]
    assert result.gfs_maxes == [65.0]
    skipped_msgs = [
        r.getMessage()
        for r in caplog.records
        if "forecast_member_insufficient_hours" in r.getMessage()
    ]
    assert len(skipped_msgs) == 2
    assert any("member02" in m for m in skipped_msgs)
    assert any("member03" in m for m in skipped_msgs)


def test_all_members_insufficient_returns_empty_lists():
    times = naive_times("2026-12-21")
    payload = make_payload(
        times,
        ecmwf={1: [None] * 24},
        gfs={1: [float("nan")] * 24},
    )
    result = parse_ensemble_payload(payload, KLGA, "2026-12-21", fetched_at="t")
    assert result.ecmwf_maxes == []
    assert result.gfs_maxes == []


# --------------------------------------------------------------------------
# DST local-day slicing (23h spring-forward, 25h fall-back)
# --------------------------------------------------------------------------


def test_expected_local_day_hours():
    assert expected_local_day_hours("2026-12-21", KLGA) == 24
    assert expected_local_day_hours("2026-03-08", KLGA) == 23  # US spring forward
    assert expected_local_day_hours("2026-11-01", KLGA) == 25  # US fall back
    assert expected_local_day_hours("2026-03-29", EGLC) == 23  # UK spring forward
    assert expected_local_day_hours("2026-10-25", EGLC) == 25  # UK fall back


def test_spring_forward_23_hour_day_no_midnight_leakage():
    times = local_day_naive_times(KLGA, "2026-03-08")
    assert len(times) == 23
    assert not any(t.startswith("2026-03-08T02:00") for t in times)
    assert times[0] == "2026-03-08T00:00"
    assert times[-1] == "2026-03-08T23:00"

    all_times = ["2026-03-07T23:00"] + times + ["2026-03-09T00:00"]
    day_vals = [40.0 + i for i in range(23)]
    day_vals[10] = 72.5
    ecmwf_vals = [99.0] + day_vals + [98.0]
    gfs_vals = [99.0] + [60.0 + i for i in range(23)] + [98.0]
    payload = make_payload(all_times, ecmwf={1: ecmwf_vals}, gfs={1: gfs_vals})

    result = parse_ensemble_payload(
        payload, KLGA, "2026-03-08", fetched_at="t", min_valid_hours=23
    )
    assert result.n_hours == 23
    assert result.ecmwf_maxes == [72.5]
    # neighbors (99 at 23:00 previous day, 98 at 00:00 next day) excluded
    assert 99.0 not in result.ecmwf_maxes and 98.0 not in result.ecmwf_maxes
    assert result.gfs_maxes == [82.0]


def test_fall_back_25_hour_day_no_midnight_leakage():
    times = local_day_offset_iso_times(KLGA, "2026-11-01")
    assert len(times) == 25
    # repeated local 01:00 appears twice with different UTC offsets
    one_am = [t for t in times if t.startswith("2026-11-01T01:00")]
    assert len(one_am) == 2
    assert one_am[0].endswith("-04:00")
    assert one_am[1].endswith("-05:00")
    assert times[0].startswith("2026-11-01T00:00:00-04:00")
    assert times[-1].startswith("2026-11-01T23:00:00-05:00")

    all_times = ["2026-10-31T23:00:00-04:00"] + times + ["2026-11-02T00:00:00-05:00"]
    day_vals = [40.0] * 25
    day_vals[2] = 81.5  # 01:00 EST (second occurrence)
    ecmwf_vals = [99.0] + day_vals + [98.0]
    gfs_vals = [99.0] + [50.0] * 25 + [98.0]
    payload = make_payload(all_times, ecmwf={1: ecmwf_vals}, gfs={1: gfs_vals})

    result = parse_ensemble_payload(
        payload, KLGA, "2026-11-01", fetched_at="t", min_valid_hours=25
    )
    assert result.n_hours == 25
    assert result.ecmwf_maxes == [81.5]
    assert 99.0 not in result.ecmwf_maxes and 98.0 not in result.ecmwf_maxes


def test_fall_back_naive_duplicate_hour_is_not_deduplicated():
    times = local_day_naive_times(KLGA, "2026-11-01")
    assert len(times) == 25
    dup_positions = [i for i, t in enumerate(times) if t == "2026-11-01T01:00"]
    assert len(dup_positions) == 2

    all_times = ["2026-10-31T23:00"] + times + ["2026-11-02T00:00"]
    vals = [50.0] * len(all_times)
    vals[1 + dup_positions[0]] = 40.0
    vals[1 + dup_positions[1]] = 85.0  # max at second 01:00
    vals[0] = 99.0  # previous-day 23:00 must not leak
    vals[-1] = 98.0  # next-day 00:00 must not leak
    payload = make_payload(all_times, ecmwf={1: vals}, gfs={1: [30.0] * len(all_times)})

    result = parse_ensemble_payload(
        payload, KLGA, "2026-11-01", fetched_at="t", min_valid_hours=25
    )
    assert result.n_hours == 25
    assert result.ecmwf_maxes == [85.0]


def test_select_local_day_indices_handles_utc_z_timestamps():
    station = KLGA
    # 2026-12-22T03:00Z is 2026-12-21T22:00 local; 2026-12-22T05:00Z is Dec 22 00:00 local
    times = ["2026-12-22T03:00:00Z", "2026-12-22T04:00:00Z", "2026-12-22T05:00:00Z"]
    idx = select_local_day_indices(times, station, "2026-12-21")
    assert idx == [0, 1]


# --------------------------------------------------------------------------
# HTTP fetch params, retries, and per-scan cache
# --------------------------------------------------------------------------


def test_fetch_ensemble_params_and_headers():
    raw = load_fixture()
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["params"] = dict(request.url.params)
        seen["ua"] = request.headers.get("user-agent")
        return httpx.Response(200, json=raw)

    result = fetch_ensemble(
        KLGA,
        "2026-12-21",
        transport=httpx.MockTransport(handler),
        now=lambda: datetime(2026, 12, 21, 15, 30, tzinfo=timezone.utc),
    )
    assert "ensemble-api.open-meteo.com/v1/ensemble" in seen["url"]
    p = seen["params"]
    assert float(p["latitude"]) == pytest.approx(40.776927)
    assert float(p["longitude"]) == pytest.approx(-73.873966)
    assert p["hourly"] == "temperature_2m"
    assert p["models"] == "ecmwf_ifs025,gfs025"
    assert p["temperature_unit"] == "fahrenheit"
    assert p["timezone"] == "America/New_York"
    assert p["forecast_days"] == "3"
    assert seen["ua"] and "weather-edge" in seen["ua"]
    assert result.fetched_at == "2026-12-21T15:30:00Z"
    assert len(result.ecmwf_maxes) == 50 and len(result.gfs_maxes) == 30


def test_fetch_ensemble_celsius_for_metric_station():
    times = naive_times("2026-12-21")
    payload = make_payload(
        times,
        ecmwf={1: [10.0] * 24},
        gfs={1: [11.0] * 24},
        timezone_name="Europe/London",
    )
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["params"] = dict(request.url.params)
        return httpx.Response(200, json=payload)

    result = fetch_ensemble(
        EGLC, "2026-12-21", transport=httpx.MockTransport(handler), now=lambda: datetime.now(timezone.utc)
    )
    assert seen["params"]["temperature_unit"] == "celsius"
    assert seen["params"]["timezone"] == "Europe/London"
    assert float(seen["params"]["latitude"]) == pytest.approx(51.505278)
    assert float(seen["params"]["longitude"]) == pytest.approx(0.055278)
    assert result.unit == "C"
    assert result.ecmwf_maxes == [10.0]
    assert result.gfs_maxes == [11.0]


def test_fetch_ensemble_retries_with_backoff(caplog):
    times = naive_times("2026-12-21")
    payload = make_payload(times, ecmwf={1: [10.0] * 24}, gfs={1: [11.0] * 24})
    statuses = iter([429, 500, 200])
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        code = next(statuses)
        if code == 200:
            return httpx.Response(200, json=payload)
        return httpx.Response(code, json={"error": "busy"})

    with caplog.at_level(logging.WARNING, logger="wedge.forecast"):
        result = fetch_ensemble(
            KLGA,
            "2026-12-21",
            transport=httpx.MockTransport(handler),
            max_retries=3,
            backoff_base=0.5,
            sleep=sleeps.append,
            now=lambda: datetime(2026, 12, 21, 15, 30, tzinfo=timezone.utc),
        )
    assert result.ecmwf_maxes == [10.0]
    assert sleeps == [0.5, 1.0]
    assert "forecast_fetch_retry" in caplog.text


def test_fetch_ensemble_gives_up_after_retries(caplog):
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"error": "down"})

    with caplog.at_level(logging.ERROR, logger="wedge.forecast"):
        with pytest.raises(ForecastFetchError):
            fetch_ensemble(
                KLGA,
                "2026-12-21",
                transport=httpx.MockTransport(handler),
                max_retries=2,
                backoff_base=0.25,
                sleep=sleeps.append,
            )
    assert sleeps == [0.25, 0.5]
    assert "forecast_fetch_failed" in caplog.text


def test_fetch_ensemble_retries_transport_error():
    times = naive_times("2026-12-21")
    payload = make_payload(times, ecmwf={1: [10.0] * 24}, gfs={1: [11.0] * 24})
    attempts = {"n": 0}
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise httpx.ConnectError("boom", request=request)
        return httpx.Response(200, json=payload)

    result = fetch_ensemble(
        KLGA,
        "2026-12-21",
        transport=httpx.MockTransport(handler),
        max_retries=1,
        backoff_base=0.1,
        sleep=sleeps.append,
        now=lambda: datetime.now(timezone.utc),
    )
    assert result.ecmwf_maxes == [10.0]
    assert attempts["n"] == 2
    assert sleeps == [0.1]


def test_forecast_client_reuses_station_payload_across_target_dates():
    raw = load_fixture()
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        tz = params["timezone"]
        calls.append((tz, params["latitude"]))
        payload = copy.deepcopy(raw)
        payload["timezone"] = tz
        return httpx.Response(200, json=payload)

    client = ForecastClient(
        transport=httpx.MockTransport(handler),
        sleep=lambda _s: None,
        now=lambda: datetime(2026, 12, 21, 15, 30, tzinfo=timezone.utc),
    )
    r1 = client.fetch(KLGA, "2026-12-21")
    r2 = client.fetch(KLGA, "2026-12-21")
    assert r1 is r2
    assert len(calls) == 1

    r3 = client.fetch_for_date_from_cache(KLGA, "2026-12-22")
    assert r3 is not r1
    assert len(calls) == 1
    assert client.fetch(KLGA, "2026-12-22") is r3
    assert client.fetch_for_date_from_cache(KLGA, "2026-12-21") is r1
    assert len(calls) == 1

    r4 = client.fetch(EGLC, "2026-12-21")
    assert r4.icao == "EGLC"
    assert len(calls) == 2

    # repeat of first key stays cached
    assert client.fetch(KLGA, "2026-12-21") is r1
    assert len(calls) == 2


# --------------------------------------------------------------------------
# Parse error handling
# --------------------------------------------------------------------------


def test_parse_errors_on_bad_shape():
    times = naive_times("2026-12-21")
    good = make_payload(times, ecmwf={1: [10.0] * 24}, gfs={1: [11.0] * 24})

    with pytest.raises(ForecastParseError):
        parse_ensemble_payload("not a dict", KLGA, "2026-12-21")  # type: ignore[arg-type]

    no_hourly = make_payload(times, ecmwf={1: [10.0] * 24}, gfs={1: [11.0] * 24})
    del no_hourly["hourly"]
    with pytest.raises(ForecastParseError):
        parse_ensemble_payload(no_hourly, KLGA, "2026-12-21")

    # no GFS member keys
    no_gfs = make_payload(times, ecmwf={1: [10.0] * 24})
    with pytest.raises(ForecastParseError):
        parse_ensemble_payload(no_gfs, KLGA, "2026-12-21")

    # timezone mismatch
    wrong_tz = copy.deepcopy(good)
    wrong_tz["timezone"] = "Europe/London"
    with pytest.raises(ForecastParseError):
        parse_ensemble_payload(wrong_tz, KLGA, "2026-12-21")

    # member array length mismatch
    bad_len = copy.deepcopy(good)
    bad_len["hourly"][ecmwf_key(1)] = [10.0] * 23
    with pytest.raises(ForecastParseError):
        parse_ensemble_payload(bad_len, KLGA, "2026-12-21")

    # bad target date
    with pytest.raises(ForecastParseError):
        parse_ensemble_payload(good, KLGA, "not-a-date")


def test_fetch_ensemble_raises_on_non_dict_json():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[1, 2, 3])

    with pytest.raises(ForecastFetchError):
        fetch_ensemble(KLGA, "2026-12-21", transport=httpx.MockTransport(handler))
