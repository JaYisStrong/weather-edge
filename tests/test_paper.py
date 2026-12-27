import copy
import concurrent.futures
import json
import logging
import threading
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

import wedge.paper as paper_module
from wedge.db import (
    connect,
    get_bracket_by_token,
    get_market_by_event_id,
    get_paper_order,
    get_scan,
    get_scan_row,
    init_db,
    insert_paper_order,
    insert_scan_row,
    list_brackets,
    list_forecast_runs,
    list_paper_orders,
    list_scan_rows,
)
from wedge.forecast import ForecastClient, parse_ensemble_payload
from wedge.gamma import ingest_event, parse_event
from wedge.paper import floor_scan_bucket, run_scan
from wedge.probability import GaussianModelV1
from wedge.rules import ParsedBracket
from wedge.stations import STATIONS

FIXTURES = Path(__file__).parent / "fixtures"
NYC_EVENT = json.loads(
    (FIXTURES / "gamma_event_nyc_2026-12-21.json").read_text(encoding="utf-8")
)
CHICAGO_EVENT = json.loads(
    (FIXTURES / "gamma_event_chicago_2026-12-21.json").read_text(encoding="utf-8")
)
FORECAST_RAW = json.loads(
    (FIXTURES / "open_meteo_klga.json").read_text(encoding="utf-8")
)
CLOB_SAMPLE = json.loads(
    (FIXTURES / "clob_book_sample.json").read_text(encoding="utf-8")
)

NYC_SPEC = parse_event(copy.deepcopy(NYC_EVENT))
TOKEN_BY_LABEL = {m.label: m.token_id_yes for m in NYC_SPEC.brackets}
TARGET_LABEL = "48°F to 49°F"
TARGET_TOKEN = TOKEN_BY_LABEL[TARGET_LABEL]
FIXTURE_TOKEN = CLOB_SAMPLE["asset_id"]
assert FIXTURE_TOKEN == TOKEN_BY_LABEL["52°F to 53°F"]
KLGA = STATIONS["KLGA"]

_SPEC_PARSED_BRACKETS = [
    ParsedBracket(m.bracket.low, m.bracket.high, m.bracket.kind, m.bracket.unit)
    for m in NYC_SPEC.brackets
]
_EXPECTED_DIST = GaussianModelV1().predict(
    parse_ensemble_payload(
        FORECAST_RAW, KLGA, "2026-12-21", fetched_at="2026-12-21T23:47:00Z"
    ),
    KLGA,
    _SPEC_PARSED_BRACKETS,
)
EXPECTED_P_BY_LABEL = {
    m.label: p for m, p in zip(NYC_SPEC.brackets, _EXPECTED_DIST.probabilities)
}

T_SCAN_1 = datetime(2026, 12, 21, 23, 47, 0, tzinfo=timezone.utc)
T_SCAN_2 = datetime(2026, 12, 22, 0, 17, 0, tzinfo=timezone.utc)  # still Dec 21 in NYC


@pytest.fixture()
def conn():
    c = connect(":memory:")
    init_db(c)
    yield c
    c.close()


# --------------------------------------------------------------------------
# Fixture / MockTransport helpers
# --------------------------------------------------------------------------


def empty_book(token: str) -> dict:
    raw = copy.deepcopy(CLOB_SAMPLE)
    raw["asset_id"] = token
    raw["bids"] = []
    raw["asks"] = []
    raw["tick_size"] = "0.01"
    raw["min_order_size"] = "5"
    return raw


def qualifying_book(
    token: str,
    *,
    bid: str = "0.20",
    ask: str = "0.22",
    bid_size: str = "10",
    ask_size: str = "10",
) -> dict:
    """CLOB fixture shape with a tight, deep, in-band book around 0.20/0.22."""
    raw = copy.deepcopy(CLOB_SAMPLE)
    raw["asset_id"] = token
    raw["bids"] = [{"price": bid, "size": bid_size}]
    raw["asks"] = [{"price": ask, "size": ask_size}]
    raw["tick_size"] = "0.01"
    raw["min_order_size"] = "5"
    return raw


def make_state(
    events: list[dict] | None = None, books: dict | None = None
) -> dict:
    merged_books = {FIXTURE_TOKEN: copy.deepcopy(CLOB_SAMPLE)}
    if books:
        merged_books.update(books)
    return {
        "gamma_events": events if events is not None else [copy.deepcopy(NYC_EVENT)],
        "books": merged_books,
        "gamma_calls": 0,
        "forecast_calls": 0,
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
            return httpx.Response(200, json=copy.deepcopy(state["gamma_events"]))

        if host == "ensemble-api.open-meteo.com" and path == "/v1/ensemble":
            state["forecast_calls"] += 1
            payload = copy.deepcopy(FORECAST_RAW)
            payload["timezone"] = request.url.params.get("timezone", payload["timezone"])
            return httpx.Response(200, json=payload)

        if host == "clob.polymarket.com" and path == "/book":
            token = request.url.params.get("token_id")
            state["clob_calls"].append(token)
            entry = state["books"].get(token)
            if callable(entry):
                entry = entry(request)
            if entry is None:
                entry = empty_book(token)
            if isinstance(entry, httpx.Response):
                return entry
            return httpx.Response(200, json=copy.deepcopy(entry))

        return httpx.Response(404, json={"error": "unexpected route", "url": str(request.url)})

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


def next_day_nyc_event() -> dict:
    """Clone the NYC fixture as a distinct, still-active market for Dec 22."""
    raw = copy.deepcopy(NYC_EVENT)
    raw["id"] = "1585809"
    raw["slug"] = raw["slug"].replace("december-21", "december-22")
    raw["title"] = raw["title"].replace("December 21", "December 22")
    raw["description"] = raw["description"].replace("on 21 Dec '26", "on 22 Dec '26")
    raw["eventDate"] = "2026-12-22"
    raw["endDate"] = "2026-12-22T12:00:00Z"
    for market in raw["markets"]:
        market["id"] = str(int(market["id"]) + 10000)
        market["question"] = market["question"].replace(
            "December 21", "December 22"
        )
        market["slug"] = market["slug"].replace("december-21", "december-22")
        tokens = json.loads(market["clobTokenIds"])
        market["clobTokenIds"] = json.dumps([f"{token}9" for token in tokens])
    return raw


def ingest_market_fixture(conn, path_or_event):
    raw = (
        json.loads(path_or_event.read_text(encoding="utf-8"))
        if isinstance(path_or_event, Path)
        else path_or_event
    )
    result = ingest_event(conn, raw)
    market = get_market_by_event_id(conn, result.event_id)
    assert market is not None
    return market, list_brackets(conn, market.id)


def seed_order(
    conn,
    *,
    market_id: int,
    bracket_id: int,
    limit_price: Decimal,
    shares: Decimal,
    status: str = "filled",
    bucket: str = "2026-12-21T22:30:00Z",
    scanned_at: str = "2026-12-21T22:30:00Z",
) -> int:
    scan_id = get_or_create_scan_for_seed(conn, market_id, bucket, scanned_at)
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


def get_or_create_scan_for_seed(conn, market_id, bucket, scanned_at) -> int:
    from wedge.db import get_or_create_scan

    return get_or_create_scan(
        conn, market_id=market_id, scan_bucket=bucket, scanned_at=scanned_at
    )


def scan_rows_by_label(conn, scan_id: int) -> dict:
    labels = {
        b.id: b.label for b in list_brackets(conn, _market_id_for_scan(conn, scan_id))
    }
    return {labels[row.bracket_id]: row for row in list_scan_rows(conn, scan_id)}


def structured_paper_events(caplog, event: str) -> list[dict]:
    payloads: list[dict] = []
    prefix = f"{event} "
    for record in caplog.records:
        if record.name != "wedge.paper":
            continue
        message = record.getMessage()
        if message.startswith(prefix):
            payloads.append(json.loads(message[len(prefix) :]))
    return payloads


def _market_id_for_scan(conn, scan_id: int) -> int:
    row = conn.execute("SELECT market_id FROM scans WHERE id = ?", (scan_id,)).fetchone()
    return int(row[0])


# --------------------------------------------------------------------------
# Scan bucket flooring
# --------------------------------------------------------------------------


def test_floor_scan_bucket_default_thirty_minutes_utc():
    assert (
        floor_scan_bucket(datetime(2026, 12, 21, 23, 47, 15, 999999, tzinfo=timezone.utc))
        == "2026-12-21T23:30:00Z"
    )
    assert (
        floor_scan_bucket(datetime(2026, 12, 21, 23, 30, 0, tzinfo=timezone.utc))
        == "2026-12-21T23:30:00Z"
    )
    assert (
        floor_scan_bucket(datetime(2026, 12, 21, 23, 29, 59, tzinfo=timezone.utc))
        == "2026-12-21T23:00:00Z"
    )


def test_floor_scan_bucket_custom_interval_and_timezone_conversion():
    assert (
        floor_scan_bucket(
            datetime(2026, 12, 21, 23, 47, tzinfo=timezone.utc), interval_minutes=15
        )
        == "2026-12-21T23:45:00Z"
    )
    assert (
        floor_scan_bucket(
            datetime(2026, 12, 21, 23, 47, tzinfo=timezone.utc), interval_minutes=60
        )
        == "2026-12-21T23:00:00Z"
    )
    # 01:47+02:00 == 23:47Z previous day -> 23:30Z
    tz_plus_two = timezone(timedelta(hours=2))
    assert (
        floor_scan_bucket(datetime(2026, 12, 22, 1, 47, tzinfo=tz_plus_two))
        == "2026-12-21T23:30:00Z"
    )
    # ISO-8601 string accepted
    assert floor_scan_bucket("2026-12-21T23:47:00Z") == "2026-12-21T23:30:00Z"


@pytest.mark.parametrize("bad_interval", [0, -1, -30])
def test_floor_scan_bucket_rejects_non_positive_interval(bad_interval):
    with pytest.raises(ValueError):
        floor_scan_bucket(datetime(2026, 12, 21, 23, 47, tzinfo=timezone.utc), bad_interval)


# --------------------------------------------------------------------------
# Full end-to-end scan
# --------------------------------------------------------------------------


def test_full_scan_end_to_end_logs_all_brackets_and_orders_only_qualifiers(conn):
    state = make_state(books={TARGET_TOKEN: qualifying_book(TARGET_TOKEN)})

    summary = run_scan_mocked(conn, state, T_SCAN_1)

    assert summary.scan_bucket == "2026-12-21T23:30:00Z"
    assert summary.scanned_at == "2026-12-21T23:47:00Z"
    assert summary.markets_seen == 1
    assert summary.markets_scanned == 1
    assert summary.markets_skipped_resolution == 0
    assert summary.markets_skipped_idempotent == 0
    assert summary.markets_failed == 0
    assert summary.brackets_logged == 11
    assert summary.brackets_qualified == 1
    assert summary.fills_updated == 0
    assert summary.new_orders_placed == 1

    # HTTP call shape: Gamma once, ensemble once, CLOB once for every bracket.
    assert state["gamma_calls"] == 1
    assert state["forecast_calls"] == 1
    assert len(state["clob_calls"]) == 11
    assert set(state["clob_calls"]) == set(TOKEN_BY_LABEL.values())

    market = get_market_by_event_id(conn, "1585808")
    assert market is not None
    scan = get_scan(conn, market_id=market.id, scan_bucket="2026-12-21T23:30:00Z")
    assert scan is not None and scan.scanned_at == "2026-12-21T23:47:00Z"

    rows = list_scan_rows(conn, scan.id)
    assert len(rows) == 11
    brackets = list_brackets(conn, market.id)
    assert {r.bracket_id for r in rows} == {b.id for b in brackets}
    assert all(r.reason_rejected is not None for r in rows if not r.qualifies)
    assert all(r.reason_rejected is None for r in rows if r.qualifies)

    by_label = scan_rows_by_label(conn, scan.id)
    target_row = by_label[TARGET_LABEL]
    assert target_row.qualifies is True
    assert target_row.p_model == pytest.approx(EXPECTED_P_BY_LABEL[TARGET_LABEL])
    assert target_row.best_bid == Decimal("0.20")
    assert target_row.best_ask == Decimal("0.22")
    assert target_row.mid == Decimal("0.21")
    assert target_row.spread == Decimal("0.02")
    assert target_row.depth_at_bid == Decimal("10")
    assert target_row.tick_size == Decimal("0.01")

    # 52-53°F bracket uses the exact saved live CLOB fixture: 0.73/0.82 spread 0.09
    fixture_row = by_label["52°F to 53°F"]
    assert fixture_row.qualifies is False
    assert fixture_row.reason_rejected == "spread_too_wide"
    assert fixture_row.best_bid == Decimal("0.73")
    assert fixture_row.best_ask == Decimal("0.82")
    assert fixture_row.depth_at_bid == Decimal("5")

    # all non-target brackets returned empty books in this mock
    assert by_label["37°F or below"].reason_rejected == "empty_book"

    # Only the qualifying bracket has a paper order.
    orders = conn.execute("SELECT id FROM paper_orders ORDER BY id").fetchall()
    assert len(orders) == 1
    target_orders = list_paper_orders(conn, target_row.id)
    assert len(target_orders) == 1
    order = target_orders[0]
    assert order.limit_price == Decimal("0.21")
    assert order.shares == Decimal("5")  # ceil($1.00 / 0.21) == 5, min 5
    assert order.status == "open"
    assert order.created_at == "2026-12-21T23:47:00Z"
    assert order.filled_at is None and order.fill_basis is None
    for row in rows:
        if row.id != target_row.id:
            assert list_paper_orders(conn, row.id) == []

    runs = list_forecast_runs(conn, scan.id)
    assert len(runs) == 1
    run = runs[0]
    assert run.market_id == market.id
    assert run.fetched_at == "2026-12-21T23:47:00Z"
    assert run.model_run_time is None
    assert run.mu == pytest.approx(_EXPECTED_DIST.mu)
    assert run.sigma_ens == pytest.approx(_EXPECTED_DIST.sigma_ens)
    assert run.sigma_final == pytest.approx(_EXPECTED_DIST.sigma_final)
    assert run.n_ecmwf == 50
    assert run.n_gfs == 30


# --------------------------------------------------------------------------
# Idempotency in the same scan bucket
# --------------------------------------------------------------------------


def test_repeated_scan_same_bucket_is_fully_idempotent(conn):
    state = make_state(books={TARGET_TOKEN: qualifying_book(TARGET_TOKEN)})

    first = run_scan_mocked(conn, state, T_SCAN_1)
    assert first.new_orders_placed == 1
    assert state["forecast_calls"] == 1
    assert len(state["clob_calls"]) == 11

    counts_before = {
        table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        for table in ("markets", "brackets", "scans", "forecast_runs", "scan_rows", "paper_orders")
    }

    # 23:58 is still inside the same 23:30 UTC scan bucket.
    second = run_scan_mocked(
        conn, state, datetime(2026, 12, 21, 23, 58, 0, tzinfo=timezone.utc)
    )

    assert second.scan_bucket == "2026-12-21T23:30:00Z"
    assert second.markets_seen == 1
    assert second.markets_scanned == 0
    assert second.markets_skipped_idempotent == 1
    assert second.brackets_logged == 0
    assert second.fills_updated == 0
    assert second.new_orders_placed == 0

    # Gamma still fetched for discovery, but no new forecast/CLOB work happened.
    assert state["gamma_calls"] == 2
    assert state["forecast_calls"] == 1
    assert len(state["clob_calls"]) == 11

    counts_after = {
        table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        for table in counts_before
    }
    assert counts_after == counts_before
    assert counts_after["scans"] == 1
    assert counts_after["forecast_runs"] == 1
    assert counts_after["scan_rows"] == 11
    assert counts_after["paper_orders"] == 1

    # Original scan timestamp preserved (not overwritten by second run).
    market = get_market_by_event_id(conn, "1585808")
    scan = get_scan(conn, market_id=market.id, scan_bucket="2026-12-21T23:30:00Z")
    assert scan.scanned_at == "2026-12-21T23:47:00Z"
    order_id = conn.execute("SELECT id FROM paper_orders").fetchone()[0]
    order = get_paper_order(conn, order_id)
    assert order.created_at == "2026-12-21T23:47:00Z"


# --------------------------------------------------------------------------
# Conservative fill simulation across sequential buckets
# --------------------------------------------------------------------------


def test_open_order_on_scan1_fills_on_scan2_when_best_ask_crosses_limit(conn):
    state = make_state(books={TARGET_TOKEN: qualifying_book(TARGET_TOKEN)})

    first = run_scan_mocked(conn, state, T_SCAN_1)
    assert first.new_orders_placed == 1
    assert first.fills_updated == 0
    order_id = conn.execute("SELECT id FROM paper_orders").fetchone()[0]
    order = get_paper_order(conn, order_id)
    assert order.status == "open"
    assert order.limit_price == Decimal("0.21")

    # Next bucket: best ask drops to 0.21 <= limit 0.21 -> conservative fill.
    # T_SCAN_2 is Dec 22 UTC but still Dec 21 in New York, so it is not expired.
    state["books"][TARGET_TOKEN] = qualifying_book(
        TARGET_TOKEN, bid="0.20", ask="0.21"
    )
    second = run_scan_mocked(conn, state, T_SCAN_2)

    assert second.scan_bucket == "2026-12-22T00:00:00Z"
    assert second.markets_scanned == 1
    assert second.brackets_logged == 11
    assert second.fills_updated == 1
    assert second.orders_filled == 1
    assert second.orders_expired == 0
    assert second.new_orders_placed == 0

    filled = get_paper_order(conn, order_id)
    assert filled.status == "filled"
    assert filled.filled_at == "2026-12-22T00:17:00Z"
    assert filled.fill_basis == "best_ask=0.21<=limit=0.21"

    # No duplicate order placed; the bracket is rejected as existing.
    market = get_market_by_event_id(conn, "1585808")
    scan2 = get_scan(conn, market_id=market.id, scan_bucket=second.scan_bucket)
    target_row = scan_rows_by_label(conn, scan2.id)[TARGET_LABEL]
    assert target_row.qualifies is False
    assert target_row.reason_rejected == "existing_bracket_order"

    assert conn.execute("SELECT COUNT(*) FROM paper_orders").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM scans").fetchone()[0] == 2
    assert conn.execute("SELECT COUNT(*) FROM forecast_runs").fetchone()[0] == 2
    assert conn.execute("SELECT COUNT(*) FROM scan_rows").fetchone()[0] == 22


@pytest.mark.parametrize("ask", ["0.001", "0.02"])
def test_collapsed_ask_never_places_new_order(conn, caplog, ask):
    state = make_state(
        books={TARGET_TOKEN: qualifying_book(TARGET_TOKEN, bid="0.20", ask=ask)}
    )

    with caplog.at_level(logging.WARNING, logger="wedge.paper"):
        summary = run_scan_mocked(conn, state, T_SCAN_1)

    assert summary.new_orders_placed == 0
    assert summary.brackets_qualified == 0
    assert conn.execute("SELECT COUNT(*) FROM paper_orders").fetchone()[0] == 0

    market = get_market_by_event_id(conn, "1585808")
    target_bracket = get_bracket_by_token(conn, TARGET_TOKEN)
    scan = get_scan(conn, market_id=market.id, scan_bucket=summary.scan_bucket)
    target_row = scan_rows_by_label(conn, scan.id)[TARGET_LABEL]
    assert target_row.qualifies is False
    assert target_row.reason_rejected == "collapsed_ask"

    skipped = structured_paper_events(caplog, "order_skipped_collapsed_ask")
    assert len(skipped) == 1
    payload = skipped[0]
    assert payload["market_id"] == market.id
    assert payload["bracket_id"] == target_bracket.id
    assert payload["best_ask"] == ask
    assert "limit_price" in payload


@pytest.mark.parametrize("ask", ["0.001", "0.02"])
def test_collapsed_ask_never_fills_existing_resting_order(conn, caplog, ask):
    state = make_state(books={TARGET_TOKEN: qualifying_book(TARGET_TOKEN)})
    first = run_scan_mocked(conn, state, T_SCAN_1)
    assert first.new_orders_placed == 1
    order_id = conn.execute("SELECT id FROM paper_orders").fetchone()[0]
    assert get_paper_order(conn, order_id).status == "open"

    state["books"][TARGET_TOKEN] = qualifying_book(
        TARGET_TOKEN, bid="0.20", ask=ask
    )
    with caplog.at_level(logging.WARNING, logger="wedge.paper"):
        second = run_scan_mocked(conn, state, T_SCAN_2)

    assert second.fills_updated == 0
    assert second.orders_filled == 0
    assert second.orders_expired == 0
    assert second.new_orders_placed == 0
    order = get_paper_order(conn, order_id)
    assert order.status == "open"
    assert order.filled_at is None
    assert order.fill_basis is None
    assert conn.execute("SELECT COUNT(*) FROM paper_orders").fetchone()[0] == 1

    market = get_market_by_event_id(conn, "1585808")
    target_bracket = get_bracket_by_token(conn, TARGET_TOKEN)
    skipped = structured_paper_events(caplog, "fill_skipped_collapsed_ask")
    assert len(skipped) == 1
    payload = skipped[0]
    assert payload["order_id"] == order_id
    assert payload["market_id"] == market.id
    assert payload["bracket_id"] == target_bracket.id
    assert payload["best_ask"] == ask
    assert payload["limit_price"] == "0.21"


def test_valid_ask_fills_passively_at_limit_price(conn, caplog):
    state = make_state(books={TARGET_TOKEN: qualifying_book(TARGET_TOKEN)})
    run_scan_mocked(conn, state, T_SCAN_1)
    order_id = conn.execute("SELECT id FROM paper_orders").fetchone()[0]

    state["books"][TARGET_TOKEN] = qualifying_book(
        TARGET_TOKEN, bid="0.19", ask="0.20"
    )
    with caplog.at_level(logging.INFO, logger="wedge.paper"):
        second = run_scan_mocked(conn, state, T_SCAN_2)

    assert second.orders_filled == 1
    filled = get_paper_order(conn, order_id)
    assert filled.status == "filled"
    assert filled.limit_price == Decimal("0.21")
    assert filled.fill_basis == "best_ask=0.20<=limit=0.21"

    events = structured_paper_events(caplog, "paper_order_filled")
    assert len(events) == 1
    assert events[0]["best_ask"] == "0.20"
    assert events[0]["execution_price"] == "0.21"


# --------------------------------------------------------------------------
# Expiration: local target date passes / market closed
# --------------------------------------------------------------------------


def test_open_order_expires_to_unfilled_once_local_target_date_passes(conn, caplog):
    state = make_state(books={TARGET_TOKEN: qualifying_book(TARGET_TOKEN)})
    run_scan_mocked(conn, state, T_SCAN_1)
    order_id = conn.execute("SELECT id FROM paper_orders").fetchone()[0]
    assert get_paper_order(conn, order_id).status == "open"
    forecast_calls_before = state["forecast_calls"]
    clob_calls_before = len(state["clob_calls"])

    # 06:00Z on Dec 22 is 01:00 local in New York on Dec 22 > target 2026-12-21.
    # Past-day check must expire open orders immediately without creating a
    # scan row or calling Open-Meteo / CLOB.
    past_date = datetime(2026, 12, 22, 6, 0, 0, tzinfo=timezone.utc)
    with caplog.at_level(logging.INFO, logger="wedge.paper"):
        second = run_scan_mocked(conn, state, past_date)

    assert second.scan_bucket == "2026-12-22T06:00:00Z"
    assert second.markets_scanned == 0
    assert second.brackets_logged == 0
    assert second.fills_updated == 1
    assert second.orders_filled == 0
    assert second.orders_expired == 1
    assert second.new_orders_placed == 0
    assert state["forecast_calls"] == forecast_calls_before
    assert len(state["clob_calls"]) == clob_calls_before

    expired = get_paper_order(conn, order_id)
    assert expired.status == "unfilled"
    assert expired.filled_at is None
    assert expired.fill_basis is None

    market = get_market_by_event_id(conn, "1585808")
    assert get_scan(conn, market_id=market.id, scan_bucket=second.scan_bucket) is None
    assert conn.execute("SELECT COUNT(*) FROM scans").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM paper_orders").fetchone()[0] == 1

    expired_events = structured_paper_events(caplog, "scan_market_expired_local_date")
    assert len(expired_events) == 1
    assert expired_events[0]["event_id"] == "1585808"
    assert expired_events[0]["market_id"] == market.id
    assert expired_events[0]["orders_expired"] == 1


def test_partial_scan_bucket_resumes_missing_brackets_without_duplicating_forecast(conn):
    market, brackets = ingest_market_fixture(conn, NYC_EVENT)
    assert len(brackets) == 11
    scan_bucket = floor_scan_bucket(T_SCAN_1)
    scan_id = get_or_create_scan_for_seed(conn, market.id, scan_bucket, "2026-12-21T23:47:00Z")
    # Simulate an interrupted scan that logged only 3 of 11 brackets.
    for bracket in brackets[:3]:
        insert_scan_row(
            conn,
            scan_id=scan_id,
            bracket_id=bracket.id,
            p_model=0.05,
            qualifies=False,
            reason_rejected="empty_book",
        )

    state = make_state(books={TARGET_TOKEN: qualifying_book(TARGET_TOKEN)})
    summary = run_scan_mocked(conn, state, T_SCAN_1)

    assert summary.markets_skipped_idempotent == 0
    assert summary.markets_scanned == 1
    assert summary.brackets_logged == 8
    rows = list_scan_rows(conn, scan_id)
    assert len(rows) == 11
    assert {r.bracket_id for r in rows} == {b.id for b in brackets}
    assert len(list_forecast_runs(conn, scan_id)) == 1
    # Only the 8 missing brackets should trigger CLOB calls.
    assert len(state["clob_calls"]) == 8

    # Once all 11 brackets are present, a third run skips idempotently.
    third = run_scan_mocked(conn, state, T_SCAN_1)
    assert third.markets_skipped_idempotent == 1
    assert third.markets_scanned == 0
    assert third.brackets_logged == 0
    assert len(list_forecast_runs(conn, scan_id)) == 1


def test_unsupported_events_log_at_debug_and_increment_summary_count(conn, caplog):
    unsupported = {
        "id": "quake-1",
        "slug": "major-earthquake-2026",
        "title": "Major earthquake in 2026?",
        "description": "Unrelated weather event.",
        "markets": [],
    }
    state = make_state(events=[unsupported, copy.deepcopy(NYC_EVENT)])

    with caplog.at_level(logging.DEBUG, logger="wedge.paper"):
        summary = run_scan_mocked(conn, state, T_SCAN_1)

    assert summary.unsupported_events_skipped == 1
    assert summary.markets_scanned == 1
    skipped_records = [
        r for r in caplog.records
        if r.name == "wedge.paper" and "scan_event_skipped" in r.getMessage()
    ]
    assert len(skipped_records) == 1
    assert skipped_records[0].levelno == logging.DEBUG


@pytest.mark.parametrize("close_level", ["event", "market"])
def test_open_order_expires_when_market_is_closed(conn, close_level):
    state = make_state(books={TARGET_TOKEN: qualifying_book(TARGET_TOKEN)})
    run_scan_mocked(conn, state, T_SCAN_1)
    order_id = conn.execute("SELECT id FROM paper_orders").fetchone()[0]
    assert get_paper_order(conn, order_id).status == "open"

    closed_event = copy.deepcopy(NYC_EVENT)
    if close_level == "event":
        closed_event["closed"] = True
    else:
        for market_raw in closed_event["markets"]:
            tokens = json.loads(market_raw["clobTokenIds"])
            if TARGET_TOKEN in tokens:
                market_raw["closed"] = True
                break
    state["gamma_events"] = [closed_event]

    # Local date is still Dec 21, but the market is marked closed.
    second = run_scan_mocked(conn, state, T_SCAN_2)
    assert second.orders_expired == 1
    assert second.new_orders_placed == 0

    expired = get_paper_order(conn, order_id)
    assert expired.status == "unfilled"
    assert expired.filled_at is None

    market = get_market_by_event_id(conn, "1585808")
    scan2 = get_scan(conn, market_id=market.id, scan_bucket=second.scan_bucket)
    target_row = scan_rows_by_label(conn, scan2.id)[TARGET_LABEL]
    assert target_row.qualifies is False
    assert target_row.reason_rejected == "market_closed"
    assert conn.execute("SELECT COUNT(*) FROM paper_orders").fetchone()[0] == 1


# --------------------------------------------------------------------------
# Duplicate-bracket guard
# --------------------------------------------------------------------------


def test_duplicate_bracket_guard_rejects_second_order_for_open_position(conn):
    state = make_state(books={TARGET_TOKEN: qualifying_book(TARGET_TOKEN)})
    run_scan_mocked(conn, state, T_SCAN_1)
    order_id = conn.execute("SELECT id FROM paper_orders").fetchone()[0]

    # Same ask 0.22 > limit 0.21: open order stays open, still blocks duplicate.
    second = run_scan_mocked(conn, state, T_SCAN_2)
    assert second.fills_updated == 0
    assert second.new_orders_placed == 0

    order = get_paper_order(conn, order_id)
    assert order.status == "open"
    assert conn.execute("SELECT COUNT(*) FROM paper_orders").fetchone()[0] == 1

    market = get_market_by_event_id(conn, "1585808")
    scan2 = get_scan(conn, market_id=market.id, scan_bucket=second.scan_bucket)
    target_row = scan_rows_by_label(conn, scan2.id)[TARGET_LABEL]
    assert target_row.qualifies is False
    assert target_row.reason_rejected == "existing_bracket_order"


# --------------------------------------------------------------------------
# City-day and daily exposure caps across brackets
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("seed_limit", "seed_shares", "expect_qualified"),
    [
        # 2.50 + 1.05 = 3.55 > 3.50 city-day cap
        ("0.25", "10", False),
        # 2.45 + 1.05 = 3.50 exactly at cap -> allowed
        ("0.35", "7", True),
    ],
)
def test_city_day_exposure_cap_across_brackets(
    conn, seed_limit, seed_shares, expect_qualified
):
    market, brackets = ingest_market_fixture(conn, NYC_EVENT)
    target_bracket = next(b for b in brackets if b.label == TARGET_LABEL)
    other_bracket = next(b for b in brackets if b.label != TARGET_LABEL)
    seed_order(
        conn,
        market_id=market.id,
        bracket_id=other_bracket.id,
        limit_price=Decimal(seed_limit),
        shares=Decimal(seed_shares),
        status="filled",
    )

    state = make_state(books={TARGET_TOKEN: qualifying_book(TARGET_TOKEN)})
    summary = run_scan_mocked(conn, state, T_SCAN_1)

    assert summary.markets_scanned == 1
    scan = get_scan(conn, market_id=market.id, scan_bucket=summary.scan_bucket)
    target_row = scan_rows_by_label(conn, scan.id)[TARGET_LABEL]
    assert target_row.bracket_id == target_bracket.id
    if expect_qualified:
        assert target_row.qualifies is True
        assert summary.new_orders_placed == 1
        assert conn.execute("SELECT COUNT(*) FROM paper_orders").fetchone()[0] == 2
    else:
        assert target_row.qualifies is False
        assert target_row.reason_rejected == "city_day_exposure_exceeded"
        assert summary.new_orders_placed == 0
        assert conn.execute("SELECT COUNT(*) FROM paper_orders").fetchone()[0] == 1


@pytest.mark.parametrize(
    ("seed_limit", "seed_shares", "expect_qualified"),
    [
        # 9.00 + 1.05 = 10.05 > 10.00 daily cap (different market, same target date)
        ("0.90", "10", False),
        # 8.95 + 1.05 = 10.00 exactly at cap -> allowed
        ("0.895", "10", True),
    ],
)
def test_daily_exposure_cap_across_markets(
    conn, seed_limit, seed_shares, expect_qualified
):
    nyc_market, nyc_brackets = ingest_market_fixture(conn, NYC_EVENT)
    chicago_market, chicago_brackets = ingest_market_fixture(conn, CHICAGO_EVENT)
    assert nyc_market.target_date_local == chicago_market.target_date_local == "2026-12-21"
    seed_order(
        conn,
        market_id=chicago_market.id,
        bracket_id=chicago_brackets[0].id,
        limit_price=Decimal(seed_limit),
        shares=Decimal(seed_shares),
        status="filled",
    )

    # Only the NYC event is discovered this scan; the seeded Chicago order still
    # contributes to daily exposure for target_date_local 2026-12-21.
    state = make_state(books={TARGET_TOKEN: qualifying_book(TARGET_TOKEN)})
    summary = run_scan_mocked(conn, state, T_SCAN_1)

    assert summary.markets_seen == 1
    scan = get_scan(conn, market_id=nyc_market.id, scan_bucket=summary.scan_bucket)
    target_row = scan_rows_by_label(conn, scan.id)[TARGET_LABEL]
    if expect_qualified:
        assert target_row.qualifies is True
        assert summary.new_orders_placed == 1
        assert conn.execute("SELECT COUNT(*) FROM paper_orders").fetchone()[0] == 2
    else:
        assert target_row.qualifies is False
        assert target_row.reason_rejected == "daily_exposure_exceeded"
        assert summary.new_orders_placed == 0
        assert conn.execute("SELECT COUNT(*) FROM paper_orders").fetchone()[0] == 1


# --------------------------------------------------------------------------
# Resolution failures, batching, and book failures
# --------------------------------------------------------------------------


def test_resolution_not_ok_market_is_ingested_but_skipped_and_logged(conn, caplog):
    bad = copy.deepcopy(NYC_EVENT)
    bad["resolutionSource"] = "https://example.com/api/data/metar?ids=KLGA"
    state = make_state(
        events=[bad], books={TARGET_TOKEN: qualifying_book(TARGET_TOKEN)}
    )

    with caplog.at_level(logging.WARNING, logger="wedge.paper"):
        summary = run_scan_mocked(conn, state, T_SCAN_1)

    assert summary.markets_seen == 1
    assert summary.markets_scanned == 0
    assert summary.markets_skipped_resolution == 1
    assert summary.brackets_logged == 0
    assert summary.new_orders_placed == 0
    assert state["gamma_calls"] == 1
    assert state["forecast_calls"] == 0
    assert state["clob_calls"] == []

    market = get_market_by_event_id(conn, "1585808")
    assert market is not None and market.resolution_ok is False
    assert conn.execute("SELECT COUNT(*) FROM brackets").fetchone()[0] == 11
    assert conn.execute("SELECT COUNT(*) FROM scans").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM forecast_runs").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM scan_rows").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM paper_orders").fetchone()[0] == 0

    msg = caplog.text
    assert "resolution_not_ok" in msg
    assert "resolution_source_bad_host" in msg


def test_ensemble_forecast_fetched_once_per_station_date_per_scan(conn):
    second_event = copy.deepcopy(NYC_EVENT)
    second_event["id"] = "1585809"
    for market_raw in second_event["markets"]:
        tokens = json.loads(market_raw["clobTokenIds"])
        market_raw["clobTokenIds"] = json.dumps([tok + "9" for tok in tokens])
    state = make_state(events=[copy.deepcopy(NYC_EVENT), second_event])

    summary = run_scan_mocked(conn, state, T_SCAN_1)

    assert summary.markets_seen == 2
    assert summary.markets_scanned == 2
    assert summary.brackets_logged == 22
    # Both markets share (KLGA, 2026-12-21): one ensemble HTTP call total.
    assert state["forecast_calls"] == 1
    assert len(state["clob_calls"]) == 22
    assert conn.execute("SELECT COUNT(*) FROM markets").fetchone()[0] == 2
    assert conn.execute("SELECT COUNT(*) FROM scans").fetchone()[0] == 2
    assert conn.execute("SELECT COUNT(*) FROM forecast_runs").fetchone()[0] == 2
    assert conn.execute("SELECT COUNT(*) FROM scan_rows").fetchone()[0] == 22


def test_scan_two_dates_same_station_fetches_forecast_once(conn):
    state = make_state(events=[copy.deepcopy(NYC_EVENT), next_day_nyc_event()])
    fetch_calls: list[tuple[str, str]] = []

    class CountingForecastClient(ForecastClient):
        def fetch(self, station, target_date_local):
            fetch_calls.append((station.icao, target_date_local))
            return super().fetch(station, target_date_local)

    forecast_client = CountingForecastClient(
        transport=make_transport(state),
        sleep=lambda _seconds: None,
        now=lambda: T_SCAN_1,
        max_retries=0,
        backoff_base=0.0,
    )
    summary = run_scan_mocked(
        conn, state, T_SCAN_1, forecast_client=forecast_client
    )

    assert summary.markets_seen == 2
    assert summary.markets_scanned == 2
    assert summary.markets_failed == 0
    assert summary.brackets_logged == 22
    assert fetch_calls == [("KLGA", "2026-12-21")]
    assert state["forecast_calls"] == 1
    assert len(state["clob_calls"]) == 22
    assert conn.execute("SELECT COUNT(*) FROM forecast_runs").fetchone()[0] == 2

    for event_id, target_date in (
        ("1585808", "2026-12-21"),
        ("1585809", "2026-12-22"),
    ):
        market = get_market_by_event_id(conn, event_id)
        assert market is not None and market.target_date_local == target_date
        scan = get_scan(conn, market_id=market.id, scan_bucket=summary.scan_bucket)
        assert scan is not None
        runs = list_forecast_runs(conn, scan.id)
        assert len(runs) == 1
        run = runs[0]
        assert run.fetched_at == "2026-12-21T23:47:00Z"
        assert run.running_max is None

        parsed_brackets = [
            ParsedBracket(b.low, b.high, b.kind, market.unit)
            for b in list_brackets(conn, market.id)
        ]
        forecast = parse_ensemble_payload(
            FORECAST_RAW,
            KLGA,
            target_date,
            fetched_at="2026-12-21T23:47:00Z",
        )
        expected = GaussianModelV1().predict(forecast, KLGA, parsed_brackets)
        assert run.mu == pytest.approx(expected.mu)
        assert run.sigma_ens == pytest.approx(expected.sigma_ens)
        assert run.sigma_final == pytest.approx(expected.sigma_final)
        assert run.n_ecmwf == expected.n_ecmwf
        assert run.n_gfs == expected.n_gfs


def test_scan_forecast_fetch_failure_is_reused_without_station_retry(conn, caplog):
    state = make_state(events=[copy.deepcopy(NYC_EVENT), next_day_nyc_event()])
    forecast_calls = 0

    def failing_forecast(_request):
        nonlocal forecast_calls
        forecast_calls += 1
        return httpx.Response(503, json={"error": "ensemble down"})

    forecast_client = ForecastClient(
        transport=httpx.MockTransport(failing_forecast),
        sleep=lambda _seconds: None,
        now=lambda: T_SCAN_1,
        max_retries=0,
        backoff_base=0.0,
    )
    with caplog.at_level(logging.ERROR, logger="wedge.paper"):
        summary = run_scan_mocked(
            conn, state, T_SCAN_1, forecast_client=forecast_client
        )

    assert summary.markets_seen == 2
    assert summary.markets_scanned == 2
    assert summary.markets_failed == 2
    assert summary.brackets_logged == 0
    assert summary.new_orders_placed == 0
    assert forecast_calls == 1
    assert state["clob_calls"] == []
    assert conn.execute("SELECT COUNT(*) FROM forecast_runs").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM scan_rows").fetchone()[0] == 0
    failures = structured_paper_events(caplog, "scan_market_failed")
    assert len(failures) == 2
    assert all(failure["stage"] == "forecast" for failure in failures)


def test_concurrent_book_prefetch_matches_sequential_scan_results(monkeypatch):
    class InlineExecutor:
        def __init__(self, max_workers=None):
            pass

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, traceback):
            return False

        def submit(self, fn, *args, **kwargs):
            future = concurrent.futures.Future()
            try:
                future.set_result(fn(*args, **kwargs))
            except BaseException as exc:
                future.set_exception(exc)
            return future

    def snapshot(conn):
        scan_rows = conn.execute(
            """
            SELECT s.scan_bucket, b.token_id_yes, sr.p_model, sr.best_bid,
                   sr.best_ask, sr.mid, sr.spread, sr.depth_at_bid,
                   sr.tick_size, sr.qualifies, sr.reason_rejected
            FROM scan_rows sr
            JOIN scans s ON s.id = sr.scan_id
            JOIN brackets b ON b.id = sr.bracket_id
            ORDER BY s.scan_bucket, b.token_id_yes
            """
        ).fetchall()
        orders = conn.execute(
            """
            SELECT s.scan_bucket, b.token_id_yes, po.limit_price, po.shares,
                   po.status, po.created_at, po.filled_at, po.fill_basis
            FROM paper_orders po
            JOIN scan_rows sr ON sr.id = po.scan_row_id
            JOIN scans s ON s.id = sr.scan_id
            JOIN brackets b ON b.id = sr.bracket_id
            ORDER BY s.scan_bucket, b.token_id_yes
            """
        ).fetchall()
        return (
            [tuple(row) for row in scan_rows],
            [tuple(row) for row in orders],
        )

    def run_sequence(*, parallel: bool):
        conn = connect(":memory:")
        init_db(conn)
        state = make_state(books={TARGET_TOKEN: qualifying_book(TARGET_TOKEN)})
        try:
            if parallel:
                original_fetch_book = paper_module.fetch_book
                real_executor = concurrent.futures.ThreadPoolExecutor
                barrier = threading.Barrier(2, timeout=5)
                lock = threading.Lock()
                thread_ids: set[int] = set()
                scan_fetch_calls = 0
                max_workers_seen: list[int | None] = []

                def recording_executor(*args, **kwargs):
                    max_workers_seen.append(
                        kwargs.get("max_workers", args[0] if args else None)
                    )
                    return real_executor(*args, **kwargs)

                def probing_fetch_book(client, token_id, **kwargs):
                    nonlocal scan_fetch_calls
                    with lock:
                        scan_fetch_calls += 1
                        should_wait = scan_fetch_calls <= 2
                        thread_ids.add(threading.get_ident())
                    if should_wait:
                        barrier.wait()
                    return original_fetch_book(client, token_id, **kwargs)

                with monkeypatch.context() as patch:
                    patch.setattr(
                        concurrent.futures,
                        "ThreadPoolExecutor",
                        recording_executor,
                    )
                    patch.setattr(
                        paper_module, "fetch_book", probing_fetch_book
                    )
                    first = run_scan_mocked(conn, state, T_SCAN_1)
                    state["books"][TARGET_TOKEN] = qualifying_book(
                        TARGET_TOKEN, ask="0.21"
                    )
                    scan_fetch_calls = 0
                    second = run_scan_mocked(conn, state, T_SCAN_2)
            else:
                with monkeypatch.context() as patch:
                    patch.setattr(
                        concurrent.futures,
                        "ThreadPoolExecutor",
                        InlineExecutor,
                    )
                    first = run_scan_mocked(conn, state, T_SCAN_1)
                    state["books"][TARGET_TOKEN] = qualifying_book(
                        TARGET_TOKEN, ask="0.21"
                    )
                    second = run_scan_mocked(conn, state, T_SCAN_2)

            if parallel:
                assert max_workers_seen == [10, 10]
                assert len(thread_ids) >= 2
            return snapshot(conn), (first, second)
        finally:
            conn.close()

    sequential = run_sequence(parallel=False)
    concurrent_result = run_sequence(parallel=True)

    # The concurrent run actually overlapped two /book fetches and bounded
    # the pool to 10 workers, then produced the same DB state and counters.
    assert concurrent_result[0] == sequential[0]
    assert concurrent_result[1] == sequential[1]
    scan_rows, orders = concurrent_result[0]
    assert len(scan_rows) == 22
    assert len(orders) == 1 and orders[0][4] == "filled"


def test_clob_book_fetch_failure_still_logs_every_bracket(conn, caplog):
    def fail_target(_request):
        return httpx.Response(503, json={"error": "book down"})

    state = make_state(books={TARGET_TOKEN: fail_target})

    with caplog.at_level(logging.ERROR, logger="wedge.paper"):
        summary = run_scan_mocked(conn, state, T_SCAN_1)

    assert summary.markets_scanned == 1
    assert summary.brackets_logged == 11
    assert summary.new_orders_placed == 0

    market = get_market_by_event_id(conn, "1585808")
    scan = get_scan(conn, market_id=market.id, scan_bucket=summary.scan_bucket)
    rows = list_scan_rows(conn, scan.id)
    assert len(rows) == 11
    target_bracket = get_bracket_by_token(conn, TARGET_TOKEN)
    target_row = get_scan_row(
        conn, next(r.id for r in rows if r.bracket_id == target_bracket.id)
    )
    assert target_row.qualifies is False
    assert target_row.reason_rejected == "clob_fetch_failed"
    assert target_row.best_bid is None and target_row.best_ask is None
    assert target_row.p_model == pytest.approx(EXPECTED_P_BY_LABEL[TARGET_LABEL])
    assert "scan_bracket_book_failed" in caplog.text


def test_two_active_dates_same_station_fetch_forecast_once_per_scan(conn):
    first = copy.deepcopy(NYC_EVENT)
    second = copy.deepcopy(NYC_EVENT)
    second["id"] = "1585809"
    second["slug"] = "highest-temperature-in-nyc-on-december-22-2026"
    second["title"] = "Highest temperature in NYC on December 22?"
    second["eventDate"] = "2026-12-22"
    second["endDate"] = "2026-12-22T12:00:00Z"
    second["description"] = second["description"].replace(
        "on 21 Dec '26", "on 22 Dec '26"
    ).replace(
        "date=2026-12-22T08:00:00Z&hours=30",
        "date=2026-12-23T08:00:00Z&hours=30",
    )
    for market_raw in second["markets"]:
        market_raw["id"] = str(int(market_raw["id"]) + 100000)
        market_raw["question"] = market_raw["question"].replace("December 21", "December 22")
        market_raw["slug"] = market_raw["slug"].replace("december-21-2026", "december-22-2026")
        market_raw["endDate"] = "2026-12-22T12:00:00Z"
        tokens = json.loads(market_raw["clobTokenIds"])
        market_raw["clobTokenIds"] = json.dumps([token + "22" for token in tokens])

    state = make_state(events=[first, second])
    forecast_fetch_calls: list[tuple[str, str]] = []

    class CountingForecastClient(ForecastClient):
        def fetch(self, station, target_date_local):
            forecast_fetch_calls.append((station.icao, target_date_local))
            return super().fetch(station, target_date_local)

    client = CountingForecastClient(
        transport=make_transport(state),
        sleep=lambda _s: None,
        now=lambda: T_SCAN_1,
    )
    summary = run_scan(
        conn,
        now=T_SCAN_1,
        transport=make_transport(state),
        forecast_client=client,
        sleep=lambda _s: None,
        max_retries=0,
        backoff_base=0.0,
    )

    assert summary.markets_seen == 2
    assert summary.markets_scanned == 2
    # One station-level fetch call in this scan; the second date is parsed from
    # the cached 3-day payload.
    assert forecast_fetch_calls == [("KLGA", "2026-12-21")]
    assert state["forecast_calls"] == 1
    assert len(state["clob_calls"]) == 22

    runs = conn.execute(
        """
        SELECT m.target_date_local, fr.fetched_at, fr.n_ecmwf, fr.n_gfs
        FROM forecast_runs fr
        JOIN markets m ON m.id = fr.market_id
        ORDER BY m.target_date_local
        """
    ).fetchall()
    assert [row["target_date_local"] for row in runs] == ["2026-12-21", "2026-12-22"]
    assert all(int(row["n_ecmwf"]) == 50 and int(row["n_gfs"]) == 30 for row in runs)


def test_concurrent_book_prefetch_produces_identical_scan_rows_and_orders(conn):
    import threading

    baseline_state = make_state(books={TARGET_TOKEN: qualifying_book(TARGET_TOKEN)})
    baseline_summary = run_scan_mocked(conn, baseline_state, T_SCAN_1)

    market = get_market_by_event_id(conn, "1585808")
    assert market is not None
    scan = get_scan(conn, market_id=market.id, scan_bucket=baseline_summary.scan_bucket)
    assert scan is not None
    baseline_rows = {
        label: {
            "p_model": row.p_model,
            "best_bid": row.best_bid,
            "best_ask": row.best_ask,
            "mid": row.mid,
            "spread": row.spread,
            "depth_at_bid": row.depth_at_bid,
            "tick_size": row.tick_size,
            "qualifies": row.qualifies,
            "reason_rejected": row.reason_rejected,
        }
        for label, row in scan_rows_by_label(conn, scan.id).items()
    }
    baseline_orders = [
        (
            row["label"],
            row["limit_price"],
            row["shares"],
            row["status"],
        )
        for row in conn.execute(
            """
            SELECT b.label, po.limit_price, po.shares, po.status
            FROM paper_orders po
            JOIN scan_rows sr ON sr.id = po.scan_row_id
            JOIN brackets b ON b.id = sr.bracket_id
            ORDER BY b.label, po.id
            """
        ).fetchall()
    ]

    concurrent_conn = connect(":memory:")
    init_db(concurrent_conn)
    try:
        state = make_state(books={TARGET_TOKEN: qualifying_book(TARGET_TOKEN)})
        lock = threading.Lock()
        in_flight = 0
        max_in_flight = 0
        release = threading.Event()

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal in_flight, max_in_flight
            host = request.url.host
            path = request.url.path
            state["requests"].append((host, path, dict(request.url.params)))
            if host == "gamma-api.polymarket.com" and path == "/events":
                state["gamma_calls"] += 1
                return httpx.Response(200, json=copy.deepcopy(state["gamma_events"]))
            if host == "ensemble-api.open-meteo.com" and path == "/v1/ensemble":
                state["forecast_calls"] += 1
                payload = copy.deepcopy(FORECAST_RAW)
                payload["timezone"] = request.url.params.get("timezone", payload["timezone"])
                return httpx.Response(200, json=payload)
            if host == "clob.polymarket.com" and path == "/book":
                token = request.url.params.get("token_id")
                state["clob_calls"].append(token)
                with lock:
                    in_flight += 1
                    max_in_flight = max(max_in_flight, in_flight)
                try:
                    # Block briefly so worker threads overlap when prefetching.
                    release.wait(timeout=0.2)
                    entry = state["books"].get(token)
                    if callable(entry):
                        entry = entry(request)
                    if entry is None:
                        entry = empty_book(token)
                    if isinstance(entry, httpx.Response):
                        return entry
                    return httpx.Response(200, json=copy.deepcopy(entry))
                finally:
                    with lock:
                        in_flight -= 1
                        if len(state["clob_calls"]) >= 11:
                            release.set()
            return httpx.Response(404, json={"error": "unexpected route", "url": str(request.url)})

        summary = run_scan(
            concurrent_conn,
            now=T_SCAN_1,
            transport=httpx.MockTransport(handler),
            sleep=lambda _s: None,
            max_retries=0,
            backoff_base=0.0,
        )

        market2 = get_market_by_event_id(concurrent_conn, "1585808")
        assert market2 is not None
        scan2 = get_scan(concurrent_conn, market_id=market2.id, scan_bucket=summary.scan_bucket)
        assert scan2 is not None
        rows = {
            label: {
                "p_model": row.p_model,
                "best_bid": row.best_bid,
                "best_ask": row.best_ask,
                "mid": row.mid,
                "spread": row.spread,
                "depth_at_bid": row.depth_at_bid,
                "tick_size": row.tick_size,
                "qualifies": row.qualifies,
                "reason_rejected": row.reason_rejected,
            }
            for label, row in scan_rows_by_label(concurrent_conn, scan2.id).items()
        }
        orders = [
            (
                row["label"],
                row["limit_price"],
                row["shares"],
                row["status"],
            )
            for row in concurrent_conn.execute(
                """
                SELECT b.label, po.limit_price, po.shares, po.status
                FROM paper_orders po
                JOIN scan_rows sr ON sr.id = po.scan_row_id
                JOIN brackets b ON b.id = sr.bracket_id
                ORDER BY b.label, po.id
                """
            ).fetchall()
        ]
    finally:
        concurrent_conn.close()

    assert max_in_flight > 1
    assert summary.scan_bucket == baseline_summary.scan_bucket
    assert summary.brackets_logged == baseline_summary.brackets_logged
    assert summary.new_orders_placed == baseline_summary.new_orders_placed
    assert rows == baseline_rows
    assert orders == baseline_orders
