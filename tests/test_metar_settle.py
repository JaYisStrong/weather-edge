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
    get_or_create_scan,
    get_paper_order,
    get_settlement,
    init_db,
    insert_observation,
    insert_paper_order,
    insert_scan_row,
    list_brackets,
    list_observations,
)
from wedge.gamma import ingest_event
from wedge.metar import (
    MetarFetchError,
    celsius_to_fahrenheit,
    fetch_observations,
    local_day_bounds_utc,
    observed_high,
    parse_body_temperature,
    parse_metar_line,
    parse_metar_lines,
    parse_t_group,
    reported_temperature,
    round_half_up,
)
from wedge.settle import (
    high_matches_bracket,
    incomplete_market_ids,
    parse_resolved_event,
    run_settlement,
)
from wedge.stations import STATIONS

FIXTURES = Path(__file__).parent / "fixtures"
KLGA_RAW = (FIXTURES / "metar_klga.txt").read_text(encoding="utf-8")
EGLC_RAW = (FIXTURES / "metar_eglc.txt").read_text(encoding="utf-8")
KLGA_LINES = KLGA_RAW.splitlines()
EGLC_LINES = EGLC_RAW.splitlines()
RESOLVED_EVENT = json.loads(
    (FIXTURES / "gamma_event_resolved.json").read_text(encoding="utf-8")
)

NOW = datetime(2026, 12, 22, 12, 0, 0, tzinfo=timezone.utc)
KLGA = STATIONS["KLGA"]
EGLC = STATIONS["EGLC"]


@pytest.fixture()
def conn():
    c = connect(":memory:")
    init_db(c)
    yield c
    c.close()


# --------------------------------------------------------------------------
# Saved live fixture shape
# --------------------------------------------------------------------------


def test_live_fixtures_contain_expected_report_shapes():
    assert len(KLGA_LINES) == 25
    assert sum(1 for line in KLGA_LINES if line.startswith("SPECI ")) == 1
    assert any(" COR " in line for line in KLGA_LINES)
    assert any("T00441056" in line for line in KLGA_LINES)

    assert len(EGLC_LINES) == 48
    assert all(line.startswith("METAR EGLC ") for line in EGLC_LINES)
    assert all(parse_t_group(line) is None for line in EGLC_LINES)
    assert any("08/04" in line for line in EGLC_LINES)

    assert RESOLVED_EVENT["id"] == "1585808"
    assert RESOLVED_EVENT["closed"] is True
    assert len(RESOLVED_EVENT["markets"]) == 11
    assert all(m["closed"] is True for m in RESOLVED_EVENT["markets"])
    winners = []
    for market in RESOLVED_EVENT["markets"]:
        outcomes = json.loads(market["outcomes"])
        prices = json.loads(market["outcomePrices"])
        yes_price = Decimal(prices[outcomes.index("Yes")])
        if yes_price >= Decimal("0.99"):
            winners.append((market["groupItemTitle"], yes_price))
    assert winners == [("52°F to 53°F", Decimal("1"))]


# --------------------------------------------------------------------------
# METAR parsing, unit conversion and half-up rounding
# --------------------------------------------------------------------------


def test_parse_t_group_positive_and_negative_tenths():
    assert parse_t_group("METAR KLGA 221051Z RMK T01220089") == Decimal("12.2")
    assert parse_t_group("METAR KORD 221051Z RMK T10340089") == Decimal("-3.4")
    assert parse_t_group("METAR KLGA 221051Z RMK T00000000") == Decimal("0.0")
    assert parse_t_group("METAR KLGA 221051Z RMK AO2") is None
    assert parse_t_group("METAR KLGA 221051Z T12345") is None


def test_body_temperature_fallback_handles_positive_and_negative():
    assert parse_body_temperature(
        "METAR EGLC 221120Z AUTO 29010KT 9999 NCD 12/08 Q1009"
    ) == Decimal("12")
    assert parse_body_temperature(
        "METAR EGLC 221120Z AUTO 29010KT 9999 NCD M03/M05 Q1009"
    ) == Decimal("-3")


def test_t_group_takes_precedence_over_body_temperature():
    line = (
        "METAR KLGA 221051Z 30012KT 10SM SCT250 04/M06 A3022 "
        "RMK AO2 SLP233 T00441056"
    )
    parsed = parse_metar_line(line, reference_time=NOW)
    assert parsed is not None
    assert parsed.icao == "KLGA"
    assert parsed.obs_time == "2026-12-22T10:51:00Z"
    assert parsed.temp_c == Decimal("4.4")
    assert parsed.is_speci is False

    # No T-group on this line -> body 08/04 governs.
    eglc = parse_metar_line(
        "METAR EGLC 221120Z AUTO 29010KT 9999 NCD 08/04 Q1009",
        reference_time=NOW,
    )
    assert eglc is not None
    assert eglc.icao == "EGLC"
    assert eglc.obs_time == "2026-12-22T11:20:00Z"
    assert eglc.temp_c == Decimal("8")


def test_celsius_to_fahrenheit_and_half_up_rounding_boundaries():
    assert celsius_to_fahrenheit(Decimal("0")) == Decimal("32")
    assert celsius_to_fahrenheit(Decimal("100")) == Decimal("212")
    assert celsius_to_fahrenheit(Decimal("-40")) == Decimal("-40")

    assert round_half_up(Decimal("69.5")) == 70
    assert round_half_up(Decimal("69.4")) == 69
    # 20.9C = 69.62F -> 70F; 20.8C = 69.44F -> 69F
    assert reported_temperature(Decimal("20.9"), "F") == 70
    assert reported_temperature(Decimal("20.8"), "F") == 69
    assert reported_temperature(Decimal("12.5"), "C") == 13
    assert reported_temperature(Decimal("12.4"), "C") == 12


def test_speci_reports_excluded_by_default_but_can_be_flagged_for_audit():
    speci_line = next(line for line in KLGA_LINES if line.startswith("SPECI "))
    assert parse_metar_line(speci_line, reference_time=NOW) is None
    flagged = parse_metar_line(speci_line, reference_time=NOW, include_speci=True)
    assert flagged is not None
    assert flagged.is_speci is True
    assert flagged.obs_time == "2026-12-22T02:44:00Z"

    routine = parse_metar_lines(KLGA_LINES, reference_time=NOW)
    assert len(routine) == 24
    assert all(not item.is_speci for item in routine)
    # Corrected routine report still counts.
    assert any(item.obs_time == "2026-12-21T17:51:00Z" for item in routine)

    with_speci = parse_metar_lines(KLGA_LINES, reference_time=NOW, include_speci=True)
    assert len(with_speci) == 25
    assert sum(item.is_speci for item in with_speci) == 1


def test_saved_klga_and_eglc_fixtures_parse_cleanly():
    klga = parse_metar_lines(KLGA_LINES, reference_time=NOW)
    assert len(klga) == 24
    by_time = {item.obs_time: item for item in klga}
    # T-group 4.4°C on the newest routine report.
    assert by_time["2026-12-22T10:51:00Z"].temp_c == Decimal("4.4")
    # COR METAR line accepted with T-group 11.1°C.
    assert by_time["2026-12-21T17:51:00Z"].temp_c == Decimal("11.1")

    eglc = parse_metar_lines(EGLC_LINES, reference_time=NOW)
    assert len(eglc) == 48
    assert all(item.icao == "EGLC" for item in eglc)
    assert all(item.temp_c == item.temp_c.to_integral_value() for item in eglc)
    assert eglc[0].obs_time == "2026-12-22T11:20:00Z"
    assert eglc[0].temp_c == Decimal("8")


# --------------------------------------------------------------------------
# Fetch, retry, 204 handling, idempotent persistence, observed highs
# --------------------------------------------------------------------------


def make_fetch_transport(raw_text: str, seen: dict | None = None) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen["url"] = str(request.url)
            seen["params"] = dict(request.url.params)
            seen["headers"] = dict(request.headers)
        return httpx.Response(200, text=raw_text)

    return httpx.MockTransport(handler)


def test_fetch_klga_fixture_persists_idempotently_and_computes_highs(conn):
    seen = {}
    transport = make_fetch_transport(KLGA_RAW, seen)

    first = fetch_observations(conn, "KLGA", now=NOW, transport=transport)
    assert len(first) == 25
    stored = list_observations(conn, "KLGA")
    assert len(stored) == 25
    assert sum(o.is_speci for o in stored) == 1

    assert seen["params"]["ids"] == "KLGA"
    assert seen["params"]["format"] == "raw"
    assert seen["params"]["hours"] == "24"
    assert "weather-edge" in seen["headers"]["user-agent"]

    assert observed_high(conn, KLGA, "2026-12-21") == 53
    assert observed_high(conn, "KLGA", "2026-12-22") == 42

    second = fetch_observations(conn, "KLGA", now=NOW, transport=transport)
    assert len(second) == 25
    assert len(list_observations(conn, "KLGA")) == 25
    assert observed_high(conn, "KLGA", "2026-12-21") == 53


def test_fetch_eglc_fixture_uses_whole_degree_body_temperatures(conn):
    transport = make_fetch_transport(EGLC_RAW)
    fetched = fetch_observations(conn, "EGLC", now=NOW, transport=transport)
    assert len(fetched) == 48
    assert observed_high(conn, EGLC, "2026-12-21") == 9
    assert observed_high(conn, EGLC, "2026-12-22") == 8


def test_fetch_handles_http_204_as_empty_list(conn):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(204)

    result = fetch_observations(
        conn, "KLGA", now=NOW, transport=httpx.MockTransport(handler)
    )
    assert result == []
    assert list_observations(conn, "KLGA") == []


def test_fetch_retries_429_5xx_with_exponential_backoff_and_logs(conn, caplog):
    statuses = iter([500, 429, 200])
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        code = next(statuses)
        if code == 200:
            return httpx.Response(200, text=KLGA_RAW)
        return httpx.Response(code, text="busy")

    with caplog.at_level(logging.WARNING, logger="wedge.metar"):
        result = fetch_observations(
            conn,
            "KLGA",
            now=NOW,
            transport=httpx.MockTransport(handler),
            max_retries=2,
            backoff_base=0.25,
            sleep=sleeps.append,
        )
    assert len(result) == 25
    assert sleeps == [0.25, 0.5]
    assert "metar_fetch_retry" in caplog.text


def test_fetch_retries_transport_errors_then_succeeds(conn):
    attempts = {"n": 0}
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise httpx.ConnectError("boom", request=request)
        return httpx.Response(200, text=KLGA_RAW)

    result = fetch_observations(
        conn,
        "KLGA",
        now=NOW,
        transport=httpx.MockTransport(handler),
        max_retries=1,
        backoff_base=0.1,
        sleep=sleeps.append,
    )
    assert len(result) == 25
    assert attempts["n"] == 2
    assert sleeps == [0.1]


def test_fetch_gives_up_after_retries(conn, caplog):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="down")

    with caplog.at_level(logging.ERROR, logger="wedge.metar"):
        with pytest.raises(MetarFetchError):
            fetch_observations(
                conn,
                "KLGA",
                now=NOW,
                transport=httpx.MockTransport(handler),
                max_retries=1,
                backoff_base=0.1,
                sleep=lambda _seconds: None,
            )
    assert "metar_fetch_failed" in caplog.text


def test_observed_high_filters_station_local_midnight_and_speci(conn):
    assert local_day_bounds_utc(KLGA, "2026-12-21") == (
        datetime(2026, 12, 21, 5, 0, tzinfo=timezone.utc),
        datetime(2026, 12, 22, 5, 0, tzinfo=timezone.utc),
    )

    def add(obs_time: str, temp_c: float, *, speci: bool = False) -> None:
        insert_observation(
            conn,
            icao="KLGA",
            obs_time=obs_time,
            temp_c=temp_c,
            raw=obs_time,
            is_speci=speci,
        )

    # Outside the local day's half-open [05:00Z, 05:00Z next day) bounds.
    add("2026-12-21T04:59:00Z", 40.0)
    add("2026-12-22T05:00:00Z", 45.0)
    # Inside the local day; 12°C -> 53.6°F -> 54°F.
    add("2026-12-21T05:00:00Z", 10.0)
    add("2026-12-22T04:59:00Z", 12.0)
    # A much hotter SPECI inside the day must not affect the high.
    add("2026-12-21T18:00:00Z", 50.0, speci=True)

    assert observed_high(conn, KLGA, "2026-12-21") == 54
    # 04:59Z is 23:59 EST on Dec 20, so it belongs to the previous local day.
    assert observed_high(conn, KLGA, "2026-12-20") == 104
    assert observed_high(conn, KLGA, "2026-12-19") is None

    # A day with only a SPECI observation lacks sufficient routine data.
    add("2026-12-23T18:00:00Z", 50.0, speci=True)
    assert observed_high(conn, KLGA, "2026-12-23") is None


# --------------------------------------------------------------------------
# Resolved Gamma fixture parsing + pure comparison helper
# --------------------------------------------------------------------------


def test_parse_resolved_gamma_fixture():
    resolutions = parse_resolved_event(RESOLVED_EVENT)
    assert len(resolutions) == 11
    winners = [r for r in resolutions.values() if r.outcome == "yes"]
    losers = [r for r in resolutions.values() if r.outcome == "no"]
    assert len(winners) == 1
    assert len(losers) == 10
    assert winners[0].label == "52°F to 53°F"
    assert winners[0].yes_price == Decimal("1")
    assert winners[0].closed is True
    assert all(r.closed for r in resolutions.values())
    assert all(r.outcome is not None for r in resolutions.values())


def test_high_matches_bracket_kinds():
    c = connect(":memory:")
    try:
        init_db(c)
        from wedge.db import get_bracket, insert_bracket, insert_market

        market_id = insert_market(
            c,
            event_id="x",
            city="New York",
            icao="KLGA",
            target_date_local="2026-12-21",
            unit="F",
            rules_text="r",
            rules_hash="h",
        )
        b_lower = insert_bracket(
            c, market_id=market_id, token_id_yes="1", label="37°F or below",
            low=None, high=37, kind="lower",
        )
        b_closed = insert_bracket(
            c, market_id=market_id, token_id_yes="2", label="38°F to 39°F",
            low=38, high=39, kind="closed",
        )
        b_upper = insert_bracket(
            c, market_id=market_id, token_id_yes="3", label="56°F or higher",
            low=56, high=None, kind="upper",
        )
        lower_b = get_bracket(c, b_lower)
        closed_b = get_bracket(c, b_closed)
        upper_b = get_bracket(c, b_upper)
    finally:
        c.close()
    assert lower_b is not None and closed_b is not None and upper_b is not None
    assert high_matches_bracket(lower_b, 37) is True
    assert high_matches_bracket(lower_b, 38) is False
    assert high_matches_bracket(closed_b, 38) is True
    assert high_matches_bracket(closed_b, 39) is True
    assert high_matches_bracket(closed_b, 40) is False
    assert high_matches_bracket(upper_b, 56) is True
    assert high_matches_bracket(upper_b, 55) is False
    assert high_matches_bracket(closed_b, None) is False


# --------------------------------------------------------------------------
# Settlement: all brackets, idempotency, open-order expiration, P&L
# --------------------------------------------------------------------------


def make_settle_transport(
    state: dict,
) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        path = request.url.path
        state["requests"].append((host, path, dict(request.url.params)))
        if host == "gamma-api.polymarket.com" and path == "/events":
            state["gamma_calls"] += 1
            response = state["gamma_response"]
            if callable(response):
                response = response(request)
            if isinstance(response, httpx.Response):
                return response
            return httpx.Response(200, json=copy.deepcopy(response))
        if host == "aviationweather.gov" and path == "/api/data/metar":
            state["metar_calls"] += 1
            response = state["metar_response"]
            if callable(response):
                response = response(request)
            if isinstance(response, httpx.Response):
                return response
            return httpx.Response(200, text=response)
        return httpx.Response(
            404, json={"error": "unexpected route", "url": str(request.url)}
        )

    return httpx.MockTransport(handler)


def make_settle_state(**overrides) -> dict:
    state = {
        "gamma_response": [RESOLVED_EVENT],
        "metar_response": KLGA_RAW,
        "gamma_calls": 0,
        "metar_calls": 0,
        "requests": [],
    }
    state.update(overrides)
    return state


def seed_order(
    conn,
    *,
    market_id: int,
    bracket_id: int,
    limit_price: Decimal,
    shares: Decimal,
    status: str = "filled",
    bucket: str = "2026-12-21T22:30:00Z",
) -> int:
    scanned_at = "2026-12-21T22:30:00Z"
    scan_id = get_or_create_scan(
        conn,
        market_id=market_id,
        scan_bucket=bucket,
        scanned_at=scanned_at,
    )
    row_id = insert_scan_row(
        conn,
        scan_id=scan_id,
        bracket_id=bracket_id,
        p_model=0.5,
        best_bid=Decimal("0.20"),
        best_ask=Decimal("0.22"),
        mid=Decimal("0.21"),
        spread=Decimal("0.02"),
        depth_at_bid=Decimal("10"),
        qualifies=True,
    )
    return insert_paper_order(
        conn,
        scan_row_id=row_id,
        limit_price=limit_price,
        shares=shares,
        status=status,
        created_at=scanned_at,
        filled_at=scanned_at if status == "filled" else None,
        fill_basis="seed" if status == "filled" else None,
    )


def test_settle_grades_all_brackets_idempotently_expires_orders_and_computes_pnl(conn):
    result = ingest_event(conn, RESOLVED_EVENT)
    market = get_market_by_event_id(conn, "1585808")
    assert market is not None and market.id == result.market_id
    brackets = list_brackets(conn, market.id)
    by_label = {b.label: b for b in brackets}
    assert len(brackets) == 11
    assert incomplete_market_ids(conn) == [market.id]

    winning_order = seed_order(
        conn,
        market_id=market.id,
        bracket_id=by_label["52°F to 53°F"].id,
        limit_price=Decimal("0.25"),
        shares=Decimal("5"),
        status="filled",
    )
    losing_order = seed_order(
        conn,
        market_id=market.id,
        bracket_id=by_label["48°F to 49°F"].id,
        limit_price=Decimal("0.20"),
        shares=Decimal("5"),
        status="filled",
    )
    open_order = seed_order(
        conn,
        market_id=market.id,
        bracket_id=by_label["50°F to 51°F"].id,
        limit_price=Decimal("0.22"),
        shares=Decimal("5"),
        status="open",
        bucket="2026-12-21T23:00:00Z",
    )

    state = make_settle_state()
    summary = run_settlement(
        conn,
        now=NOW,
        transport=make_settle_transport(state),
        metar_hours=24,
        sleep=lambda _seconds: None,
        max_retries=0,
        backoff_base=0.0,
    )

    assert summary.graded_at == "2026-12-22T12:00:00Z"
    assert summary.markets_checked == 1
    assert summary.markets_newly_settled == 1
    assert summary.brackets_graded == 11
    assert summary.resolution_mismatches == 0
    assert summary.orders_expired == 1
    assert summary.paper_trade_wins == 1
    assert summary.paper_trade_losses == 1
    assert summary.net_pnl_usd == Decimal("2.75")
    assert state["gamma_calls"] == 1
    assert state["metar_calls"] == 1
    assert incomplete_market_ids(conn) == []

    settlements = {}
    for bracket in brackets:
        settlement = get_settlement(conn, bracket.id)
        assert settlement is not None
        assert settlement.graded_at == "2026-12-22T12:00:00Z"
        assert settlement.observed_high == pytest.approx(53.0)
        settlements[bracket.label] = settlement
    assert sum(s.outcome == "yes" for s in settlements.values()) == 1
    assert settlements["52°F to 53°F"].outcome == "yes"
    assert all(
        s.outcome == "no"
        for label, s in settlements.items()
        if label != "52°F to 53°F"
    )

    assert get_paper_order(conn, open_order).status == "unfilled"
    assert get_paper_order(conn, open_order).filled_at is None
    assert get_paper_order(conn, open_order).fill_basis is None
    assert get_paper_order(conn, winning_order).status == "filled"
    assert get_paper_order(conn, losing_order).status == "filled"

    # Re-running settle is fully idempotent and does no new network work.
    second = run_settlement(
        conn,
        now=NOW,
        transport=make_settle_transport(state),
        metar_hours=24,
        sleep=lambda _seconds: None,
        max_retries=0,
        backoff_base=0.0,
    )
    assert second.markets_checked == 0
    assert second.markets_newly_settled == 0
    assert second.brackets_graded == 0
    assert second.resolution_mismatches == 0
    assert second.orders_expired == 0
    assert second.paper_trade_wins == 1
    assert second.paper_trade_losses == 1
    assert second.net_pnl_usd == Decimal("2.75")
    assert state["gamma_calls"] == 1
    assert state["metar_calls"] == 1
    assert conn.execute("SELECT COUNT(*) FROM settlements").fetchone()[0] == 11


def test_settle_skips_unresolved_market_without_partial_grading(conn):
    ingest_event(conn, RESOLVED_EVENT)
    market = get_market_by_event_id(conn, "1585808")
    assert market is not None

    unresolved = copy.deepcopy(RESOLVED_EVENT)
    unresolved["markets"][0]["closed"] = False
    state = make_settle_state(gamma_response=[unresolved])
    summary = run_settlement(
        conn,
        now=NOW,
        transport=make_settle_transport(state),
        metar_hours=24,
        sleep=lambda _seconds: None,
        max_retries=0,
        backoff_base=0.0,
    )
    assert summary.markets_checked == 1
    assert summary.markets_newly_settled == 0
    assert summary.markets_skipped_unresolved == 1
    assert summary.brackets_graded == 0
    assert state["metar_calls"] == 0
    assert conn.execute("SELECT COUNT(*) FROM settlements").fetchone()[0] == 0
    assert incomplete_market_ids(conn) == [market.id]


def test_settle_logs_mismatch_when_metar_high_outside_gamma_winner(conn, caplog):
    ingest_event(conn, RESOLVED_EVENT)
    mismatched = copy.deepcopy(RESOLVED_EVENT)
    for raw_market in mismatched["markets"]:
        raw_market["outcomePrices"] = json.dumps(["0", "1"])
    winner = next(
        m for m in mismatched["markets"] if m["groupItemTitle"] == "48°F to 49°F"
    )
    winner["outcomePrices"] = json.dumps(["1", "0"])

    state = make_settle_state(gamma_response=[mismatched])
    with caplog.at_level(logging.WARNING, logger="wedge.settle"):
        summary = run_settlement(
            conn,
            now=NOW,
            transport=make_settle_transport(state),
            metar_hours=24,
            sleep=lambda _seconds: None,
            max_retries=0,
            backoff_base=0.0,
        )

    assert summary.markets_newly_settled == 1
    assert summary.brackets_graded == 11
    assert summary.resolution_mismatches == 1
    assert "resolution_mismatch" in caplog.text
    assert "observed_high_outside_winning_bracket" in caplog.text
    assert '"observed_high": 53' in caplog.text
    assert '"winner_low": 48' in caplog.text
    assert '"winner_high": 49' in caplog.text

    # Gamma still determines outcomes; METAR observed_high is recorded alongside.
    by_label = {
        b.label: b
        for b in list_brackets(
            conn, get_market_by_event_id(conn, "1585808").id
        )
    }
    assert get_settlement(conn, by_label["48°F to 49°F"].id).outcome == "yes"
    assert get_settlement(conn, by_label["52°F to 53°F"].id).outcome == "no"
    assert get_settlement(conn, by_label["52°F to 53°F"].id).observed_high == 53.0


def test_settle_logs_mismatch_when_metar_high_unavailable(conn, caplog):
    ingest_event(conn, RESOLVED_EVENT)
    state = make_settle_state(metar_response=httpx.Response(204))
    with caplog.at_level(logging.WARNING, logger="wedge.settle"):
        summary = run_settlement(
            conn,
            now=NOW,
            transport=make_settle_transport(state),
            metar_hours=24,
            sleep=lambda _seconds: None,
            max_retries=0,
            backoff_base=0.0,
        )
    assert summary.markets_newly_settled == 1
    assert summary.brackets_graded == 11
    assert summary.resolution_mismatches == 1
    assert "resolution_mismatch" in caplog.text
    assert "metar_high_unavailable" in caplog.text
    assert conn.execute(
        "SELECT COUNT(*) FROM settlements WHERE observed_high IS NULL"
    ).fetchone()[0] == 11
