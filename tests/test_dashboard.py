import ast
import sqlite3
from decimal import Decimal
from pathlib import Path

import pytest

from wedge import dashboard
from wedge.dashboard import (
    connect_readonly,
    empty_dashboard_data,
    filter_orders,
    load_bracket_ladder,
    load_dashboard_data,
    parse_scan_log_status,
    prepare_bracket_chart,
    prepare_edge_buckets,
    prepare_ladder_table,
    prepare_orders_table,
    prepare_reliability_curve,
    prepare_score_summary,
    query_bracket_ladder,
    query_city_days,
    query_kpis,
    query_paper_orders,
    resolve_refresh_interval,
)
from wedge.db import (
    connect,
    get_or_create_scan,
    init_db,
    insert_bracket,
    insert_forecast_run,
    insert_market,
    insert_paper_order,
    insert_scan_row,
    insert_settlement,
)


# --------------------------------------------------------------------------
# Seeding helpers
# --------------------------------------------------------------------------


def _add_market(conn, event_id: str, city: str, icao: str, target_date: str):
    return insert_market(
        conn,
        event_id=event_id,
        city=city,
        icao=icao,
        target_date_local=target_date,
        unit="F",
        rules_text="Highest temperature at the station.",
        rules_hash=f"hash-{event_id}",
        resolution_ok=True,
    )


def _add_bracket(
    conn,
    market_id: int,
    token: str,
    label: str,
    *,
    low: int | None = None,
    high: int | None = None,
    kind: str = "closed",
) -> int:
    return insert_bracket(
        conn,
        market_id=market_id,
        token_id_yes=token,
        label=label,
        low=low,
        high=high,
        kind=kind,
    )


def _add_scan(conn, market_id: int, bucket: str, *, mu=50.0, sigma=2.5):
    scan_id = get_or_create_scan(
        conn,
        market_id=market_id,
        scan_bucket=bucket,
        scanned_at=bucket,
    )
    insert_forecast_run(
        conn,
        scan_id=scan_id,
        market_id=market_id,
        fetched_at=bucket,
        model_run_time=None,
        mu=mu,
        sigma_ens=sigma,
        sigma_final=sigma,
        n_ecmwf=3,
        n_gfs=3,
    )
    return scan_id


def _add_row(
    conn,
    scan_id: int,
    bracket_id: int,
    *,
    p_model: float,
    best_bid: Decimal | None,
    best_ask: Decimal | None,
    mid: Decimal | None,
    qualifies: bool,
    reason_rejected: str | None = None,
) -> int:
    return insert_scan_row(
        conn,
        scan_id=scan_id,
        bracket_id=bracket_id,
        p_model=p_model,
        best_bid=best_bid,
        best_ask=best_ask,
        mid=mid,
        spread=(
            None
            if best_bid is None or best_ask is None
            else best_ask - best_bid
        ),
        depth_at_bid=Decimal("20") if best_bid is not None else None,
        qualifies=qualifies,
        reason_rejected=reason_rejected,
    )


@pytest.fixture()
def populated_db(tmp_path):
    db_path = tmp_path / "populated.db"
    conn = connect(db_path)
    init_db(conn)

    # Active market (not settled) with an open order.
    active_market = _add_market(
        conn, "active-event", "New York", "KLGA", "2026-12-23"
    )
    active_lower = _add_bracket(
        conn,
        active_market,
        "active-lower",
        "48°F or below",
        high=48,
        kind="lower",
    )
    active_closed = _add_bracket(
        conn,
        active_market,
        "active-closed",
        "49°F to 50°F",
        low=49,
        high=50,
    )
    active_upper = _add_bracket(
        conn,
        active_market,
        "active-upper",
        "51°F or above",
        low=51,
        kind="upper",
    )
    active_scan = _add_scan(
        conn,
        active_market,
        "2026-12-22T16:30:00Z",
        mu=50.25,
        sigma=2.4,
    )
    _add_row(
        conn,
        active_scan,
        active_lower,
        p_model=0.20,
        best_bid=Decimal("0.19"),
        best_ask=Decimal("0.21"),
        mid=Decimal("0.20"),
        qualifies=False,
        reason_rejected="edge_too_small",
    )
    active_order_row = _add_row(
        conn,
        active_scan,
        active_closed,
        p_model=0.50,
        best_bid=Decimal("0.19"),
        best_ask=Decimal("0.21"),
        mid=Decimal("0.20"),
        qualifies=True,
    )
    insert_paper_order(
        conn,
        scan_row_id=active_order_row,
        limit_price=Decimal("0.20"),
        shares=Decimal("10"),
        status="open",
        created_at="2026-12-22T16:30:00Z",
    )
    _add_row(
        conn,
        active_scan,
        active_upper,
        p_model=0.30,
        best_bid=Decimal("0.29"),
        best_ask=Decimal("0.31"),
        mid=Decimal("0.30"),
        qualifies=False,
        reason_rejected="edge_too_small",
    )

    # Fully settled market with one filled winner and one unfilled loser.
    settled_market = _add_market(
        conn, "settled-event", "Chicago", "KORD", "2026-12-21"
    )
    settled_winner = _add_bracket(
        conn,
        settled_market,
        "settled-winner",
        "49°F to 50°F",
        low=49,
        high=50,
    )
    settled_loser = _add_bracket(
        conn,
        settled_market,
        "settled-loser",
        "51°F or above",
        low=51,
        kind="upper",
    )
    settled_scan = _add_scan(
        conn,
        settled_market,
        "2026-12-21T22:30:00Z",
        mu=50.0,
        sigma=2.0,
    )
    winner_row = _add_row(
        conn,
        settled_scan,
        settled_winner,
        p_model=0.70,
        best_bid=Decimal("0.54"),
        best_ask=Decimal("0.56"),
        mid=Decimal("0.55"),
        qualifies=True,
    )
    loser_row = _add_row(
        conn,
        settled_scan,
        settled_loser,
        p_model=0.30,
        best_bid=Decimal("0.44"),
        best_ask=Decimal("0.46"),
        mid=Decimal("0.45"),
        qualifies=False,
        reason_rejected="edge_too_small",
    )
    insert_paper_order(
        conn,
        scan_row_id=winner_row,
        limit_price=Decimal("0.30"),
        shares=Decimal("10"),
        status="filled",
        created_at="2026-12-21T22:00:00Z",
        filled_at="2026-12-21T22:30:00Z",
        fill_basis="best_ask<=limit",
    )
    insert_paper_order(
        conn,
        scan_row_id=loser_row,
        limit_price=Decimal("0.15"),
        shares=Decimal("5"),
        status="unfilled",
        created_at="2026-12-21T22:00:00Z",
    )
    insert_settlement(
        conn,
        bracket_id=settled_winner,
        outcome="yes",
        observed_high=50.0,
        graded_at="2026-12-22T12:00:00Z",
    )
    insert_settlement(
        conn,
        bracket_id=settled_loser,
        outcome="no",
        observed_high=50.0,
        graded_at="2026-12-22T12:00:00Z",
    )
    conn.close()

    log_path = tmp_path / "wedge.log"
    log_path.write_text(
        "\n".join(
            [
                (
                    "2026-12-22T16:00:00Z WARNING wedge.cli command_lock_busy "
                    '{"command": "settle", "db": "data/wedge.db"}'
                ),
                (
                    "2026-12-22T16:30:00Z INFO wedge.cli scan_complete "
                    '{"markets_scanned": 1, "markets_seen": 1, '
                    '"scan_bucket": "2026-12-22T16:30:00Z"}'
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    return db_path, log_path


# --------------------------------------------------------------------------
# Read-only connection and empty/missing DB handling
# --------------------------------------------------------------------------


def test_connect_readonly_blocks_writes_and_sets_short_busy_timeout(tmp_path):
    db_path = tmp_path / "ro.db"
    conn = connect(db_path)
    init_db(conn)
    conn.close()

    ro = connect_readonly(db_path)
    try:
        assert ro.execute("PRAGMA query_only").fetchone()[0] == 1
        assert ro.execute("PRAGMA busy_timeout").fetchone()[0] == 500
        assert ro.execute("SELECT COUNT(*) FROM markets").fetchone()[0] == 0
        with pytest.raises(sqlite3.OperationalError):
            ro.execute(
                """
                INSERT INTO markets
                    (event_id, city, icao, target_date_local, unit,
                     rules_text, rules_hash)
                VALUES ('x', 'X', 'KX', '2026-12-22', 'F', 'r', 'h')
                """
            )
    finally:
        ro.close()


def test_load_dashboard_data_handles_missing_and_uninitialized_db(tmp_path):
    missing = tmp_path / "missing.db"
    missing_data = load_dashboard_data(missing, log_path=tmp_path / "missing.log")
    assert "not found" in (missing_data.error_message or "").lower()
    assert missing_data.kpis.active_markets == 0
    assert missing_data.kpis.open_exposure_usd == Decimal("0")
    assert missing_data.calibration.settled_markets == 0
    assert missing_data.city_days == ()
    assert missing_data.orders == ()
    assert missing_data.scan_status.status == "unavailable"

    blank = tmp_path / "blank.db"
    sqlite3.connect(blank).close()
    blank_data = load_dashboard_data(blank, log_path=tmp_path / "missing.log")
    assert "schema" in (blank_data.error_message or "").lower()
    assert blank_data.calibration.settled_markets == 0


def test_empty_initialized_db_prepares_zeroed_data_without_crashing(tmp_path):
    db_path = tmp_path / "empty.db"
    conn = connect(db_path)
    init_db(conn)
    conn.close()
    log_path = tmp_path / "wedge.log"
    log_path.write_text("", encoding="utf-8")

    data = load_dashboard_data(db_path, log_path=log_path)

    assert data.error_message is None
    assert data.kpis.active_markets == 0
    assert data.kpis.total_scan_rows == 0
    assert data.kpis.open_orders == 0
    assert data.kpis.open_exposure_usd == Decimal("0")
    assert data.kpis.filled_orders == 0
    assert data.kpis.settled_net_pnl_usd == Decimal("0")
    assert data.kpis.roi_pct == Decimal("0")
    assert data.city_days == ()
    assert data.orders == ()
    assert data.calibration.settled_markets == 0
    assert data.scan_status.timestamp is None

    assert prepare_reliability_curve(data.calibration).points == ()
    assert prepare_edge_buckets(data.calibration) == ()
    score_rows = prepare_score_summary(data.calibration)
    assert len(score_rows) == 2
    assert all(row.improvement is None and row.ci_95 is None for row in score_rows)

    empty = empty_dashboard_data(db_path, log_path=log_path)
    assert empty.error_message is None
    assert empty.kpis.latest_scan_status == "unavailable"


# --------------------------------------------------------------------------
# Populated DB: KPIs, ladder, orders, calibration
# --------------------------------------------------------------------------


def test_populated_dashboard_kpis_and_ladders(populated_db):
    db_path, log_path = populated_db
    data = load_dashboard_data(db_path, log_path=log_path)

    assert data.error_message is None
    kpis = data.kpis
    assert kpis.active_markets == 1
    assert kpis.total_scan_rows == 5
    assert kpis.open_orders == 1
    assert kpis.open_exposure_usd == Decimal("2.00")
    assert kpis.filled_orders == 1
    assert kpis.settled_net_pnl_usd == Decimal("7.00")
    assert float(kpis.roi_pct) == pytest.approx(233.3333, rel=1e-4)
    assert kpis.latest_scan_timestamp == "2026-12-22T16:30:00Z"
    assert kpis.latest_scan_status == "ok"
    assert kpis.latest_scan_event == "scan_complete"
    assert data.scan_status.detail == (
        "scan_bucket=2026-12-22T16:30:00Z, markets_seen=1"
    )

    assert [option.city for option in data.city_days] == ["New York", "Chicago"]
    assert data.city_days[0].key == ("New York", "KLGA", "2026-12-23")
    assert "New York (KLGA)" in data.city_days[0].label

    # Query directly through an open connection as well as through the loader.
    conn = connect_readonly(db_path)
    try:
        options = query_city_days(conn)
        assert options == data.city_days
        ladder = query_bracket_ladder(conn, "New York", "KLGA", "2026-12-23")
        assert ladder is not None
        # query_kpis is callable without precomputing a report.
        direct_kpis = query_kpis(conn, scan_status=data.scan_status)
        assert direct_kpis.active_markets == 1
    finally:
        conn.close()

    loaded_ladder = load_bracket_ladder(db_path, "New York", "KLGA", "2026-12-23")
    assert loaded_ladder == ladder
    assert ladder.scan_bucket == "2026-12-22T16:30:00Z"
    assert ladder.forecast.mu == 50.25
    assert ladder.forecast.sigma_final == 2.4
    assert ladder.forecast.n_members == 6

    assert [row.label for row in ladder.rows] == [
        "48°F or below",
        "49°F to 50°F",
        "51°F or above",
    ]
    open_row = ladder.rows[1]
    assert open_row.p_model == 0.50
    assert open_row.maker_bid == Decimal("0.20")
    assert open_row.best_bid == Decimal("0.19")
    assert open_row.best_ask == Decimal("0.21")
    assert open_row.edge == Decimal("0.30")
    assert open_row.market_implied_prob == Decimal("0.20")
    assert open_row.qualifies is True
    assert ladder.rows[0].reason_rejected == "edge_too_small"
    # Rejected rows derive maker_bid from the book when no order exists.
    assert ladder.rows[0].maker_bid == Decimal("0.20")
    assert ladder.rows[2].maker_bid == Decimal("0.30")

    chart = prepare_bracket_chart(ladder)
    assert chart.labels == (
        "48°F or below",
        "49°F to 50°F",
        "51°F or above",
    )
    assert chart.p_model == (0.20, 0.50, 0.30)
    assert chart.market_implied == pytest.approx((0.20, 0.20, 0.30))

    table = prepare_ladder_table(ladder)
    assert table[1]["maker_bid"] == pytest.approx(0.20)
    assert table[1]["edge"] == pytest.approx(0.30)
    assert table[0]["reason_rejected"] == "edge_too_small"

    missing_ladder = load_bracket_ladder(db_path, "Miami", "KMIA", "2026-12-23")
    assert missing_ladder is None


def test_populated_dashboard_orders_filters_and_settlements(populated_db):
    db_path, log_path = populated_db
    data = load_dashboard_data(db_path, log_path=log_path)

    assert len(data.orders) == 3
    assert len(filter_orders(data.orders, ["open"])) == 1
    assert len(filter_orders(data.orders, ["filled"])) == 1
    assert len(filter_orders(data.orders, ["unfilled"])) == 1
    assert filter_orders(data.orders, []) == ()

    conn = connect_readonly(db_path)
    try:
        open_orders = query_paper_orders(conn, ["open"])
        assert len(open_orders) == 1
        open_order = open_orders[0]
        assert open_order.city == "New York"
        assert open_order.label == "49°F to 50°F"
        assert open_order.unit == "F"
        assert open_order.cost_usd == Decimal("2.00")
        assert open_order.edge == Decimal("0.30")
        assert open_order.outcome is None
        assert open_order.winning_bracket is None
        assert open_order.observed_high is None
        assert open_order.realized_pnl_usd is None
        assert query_paper_orders(conn, []) == ()
    finally:
        conn.close()

    filled = filter_orders(data.orders, ["filled"])[0]
    assert filled.city == "Chicago"
    assert filled.status == "filled"
    assert filled.fill_basis == "best_ask<=limit"
    assert filled.cost_usd == Decimal("3.00")
    assert filled.outcome == "yes"
    assert filled.winning_bracket == "49°F to 50°F"
    assert filled.observed_high == pytest.approx(50.0)
    assert filled.realized_pnl_usd == Decimal("7.00")

    unfilled = filter_orders(data.orders, ["unfilled"])[0]
    assert unfilled.label == "51°F or above"
    assert unfilled.outcome == "no"
    assert unfilled.winning_bracket == "49°F to 50°F"
    assert unfilled.observed_high == pytest.approx(50.0)
    assert unfilled.realized_pnl_usd is None

    table = prepare_orders_table(data.orders)
    assert len(table) == 3
    assert set(table[0]) == {
        "city",
        "target_date_local",
        "Bet",
        "status",
        "limit_price",
        "shares",
        "cost_usd",
        "Result",
        "Winning Bracket",
        "Observed High",
        "p_model",
        "edge",
        "fill_basis",
        "realized_pnl_usd",
    }
    rows = {(row["city"], row["status"]): row for row in table}
    active = rows[("New York", "open")]
    assert active["Bet"] == "YES on 49°F to 50°F"
    assert active["Result"] == "PENDING"
    assert active["Winning Bracket"] == "Pending"
    assert active["Observed High"] == "Pending"

    winner = rows[("Chicago", "filled")]
    assert winner["Bet"] == "YES on 49°F to 50°F"
    assert winner["Result"] == "WON"
    assert winner["Winning Bracket"] == "49°F to 50°F"
    assert winner["Observed High"] == "50.0°F"

    loser = rows[("Chicago", "unfilled")]
    assert loser["Bet"] == "YES on 51°F or above"
    assert loser["Result"] == "LOST"
    assert loser["Winning Bracket"] == "49°F to 50°F"
    assert loser["Observed High"] == "50.0°F"


def test_populated_dashboard_calibration_and_chart_prep(populated_db):
    db_path, log_path = populated_db
    data = load_dashboard_data(db_path, log_path=log_path)

    report = data.calibration
    assert report.settled_markets == 1
    assert report.graded_rows == 2
    assert report.scores.brier_model is not None
    assert report.scores.brier_market is not None
    assert report.scores.brier_improvement is not None
    assert report.scores.log_loss_improvement is not None
    assert report.bootstrap.brier_improvement_ci is not None
    assert report.bootstrap.log_loss_improvement_ci is not None
    assert report.paper.total_orders == 2
    assert report.paper.filled_orders == 1
    assert report.paper.realized_net_pnl == Decimal("7.00")
    assert report.diagnostics.settled_city_days == 1
    assert report.diagnostics.resolution_mismatches == 0

    scores = prepare_score_summary(report)
    assert [row.metric for row in scores] == ["Brier score", "Log loss"]
    for row in scores:
        assert row.improvement is not None
        assert row.ci_95 is not None
        assert isinstance(row.gate_passed, bool)

    curve = prepare_reliability_curve(report)
    assert len(curve.points) == 2
    assert [point.bin_label for point in curve.points] == [
        "[0.3, 0.4)",
        "[0.7, 0.8)",
    ]
    assert curve.mean_p_model == pytest.approx((0.3, 0.7))
    assert curve.realized_frequency == pytest.approx((0.0, 1.0))
    assert all(point.count == 1 for point in curve.points)

    buckets = prepare_edge_buckets(report)
    assert len(buckets) == 1
    bucket = buckets[0]
    assert bucket.label == "20%+"
    assert bucket.count == 1
    assert bucket.wins == 1
    assert bucket.mean_claimed_edge_pct == pytest.approx(40.0)
    assert bucket.realized_win_rate_pct == pytest.approx(100.0)
    assert bucket.realized_edge_pct == pytest.approx(70.0)


# --------------------------------------------------------------------------
# Structured log parsing
# --------------------------------------------------------------------------


def test_parse_scan_log_status_tracks_latest_scan_event(tmp_path):
    log_path = tmp_path / "wedge.log"
    log_path.write_text(
        "\n".join(
            [
                (
                    "2026-12-22T16:00:00Z WARNING wedge.cli scan_zero_markets "
                    '{"active_markets": 0, "detail": "0 active markets"}'
                ),
                (
                    "2026-12-22T16:05:00Z WARNING wedge.cli command_lock_busy "
                    '{"command": "settle", "detail": "another instance"}'
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    status = parse_scan_log_status(log_path)
    assert status.timestamp == "2026-12-22T16:00:00Z"
    assert status.status == "warning"
    assert status.event == "scan_zero_markets"
    assert status.detail == "0 active markets"
    assert status.label == "WARNING"

    with log_path.open("a", encoding="utf-8") as handle:
        handle.write(
            "2026-12-22T16:10:00Z WARNING wedge.cli command_lock_busy "
            '{"command": "scan", "db": "data/wedge.db"}\n'
        )
    busy = parse_scan_log_status(log_path)
    assert busy.status == "busy"
    assert busy.timestamp == "2026-12-22T16:10:00Z"
    assert busy.detail == "another instance is already running"

    missing = parse_scan_log_status(tmp_path / "absent.log")
    assert missing.status == "unavailable"
    assert missing.timestamp is None


def test_parse_scan_log_status_only_reads_log_tail(tmp_path, monkeypatch):
    log_path = tmp_path / "wedge.log"
    noise = (
        "2026-12-22T16:20:00Z INFO wedge.paper scan_bracket_rejected "
        '{"reason": "noise", "detail": "' + ("x" * 1024) + '"}\n'
    )
    old_event = (
        "2026-12-22T16:00:00Z ERROR wedge.cli scan_market_failed "
        '{"error": "old failure outside the tail"}\n'
    )
    latest_event = (
        "2026-12-22T16:30:00Z INFO wedge.cli scan_complete "
        '{"markets_scanned": 2, "markets_seen": 2, '
        '"scan_bucket": "2026-12-22T16:30:00Z"}\n'
    )
    log_path.write_text(
        old_event + (noise * 200) + latest_event,
        encoding="utf-8",
    )
    assert log_path.stat().st_size > dashboard._LOG_TAIL_BYTES * 3

    original_open = Path.open
    chars_read = 0

    class TrackingFile:
        def __init__(self, handle):
            self._handle = handle

        def read(self, *args, **kwargs):
            nonlocal chars_read
            data = self._handle.read(*args, **kwargs)
            chars_read += len(data)
            return data

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, traceback):
            self._handle.close()
            return False

        def __getattr__(self, name):
            return getattr(self._handle, name)

    def tracking_open(path, *args, **kwargs):
        handle = original_open(path, *args, **kwargs)
        if path.resolve() == log_path.resolve():
            return TrackingFile(handle)
        return handle

    monkeypatch.setattr(Path, "open", tracking_open)
    status = parse_scan_log_status(log_path)

    assert status.timestamp == "2026-12-22T16:30:00Z"
    assert status.event == "scan_complete"
    assert status.status == "ok"
    assert chars_read <= dashboard._LOG_TAIL_BYTES + 1
    assert chars_read < log_path.stat().st_size


# --------------------------------------------------------------------------
# Auto-refresh controls and lazy optional imports
# --------------------------------------------------------------------------


def test_resolve_refresh_interval_mapping_and_disable():
    assert resolve_refresh_interval(True, "30s") == 30
    assert resolve_refresh_interval(True, "1m") == 60
    assert resolve_refresh_interval(True, "5m") == 300

    assert resolve_refresh_interval(False, "30s") is None
    assert resolve_refresh_interval(False, "1m") is None
    assert resolve_refresh_interval(False, "5m") is None
    assert resolve_refresh_interval(False, "unknown") is None

    with pytest.raises(ValueError, match="Unsupported refresh interval"):
        resolve_refresh_interval(True, "15s")


def test_dashboard_has_no_top_level_streamlit_or_plotly_imports():
    source_path = Path(dashboard.__file__)
    tree = ast.parse(source_path.read_text(encoding="utf-8"))

    top_level_modules: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            top_level_modules.update(
                alias.name.split(".")[0] for alias in node.names
            )
        elif isinstance(node, ast.ImportFrom) and node.module:
            top_level_modules.add(node.module.split(".")[0])

    assert "streamlit" not in top_level_modules
    assert "plotly" not in top_level_modules


def test_bracket_ladder_uses_stored_sub_penny_tick_size():
    conn = connect(":memory:")
    try:
        init_db(conn)
        m = insert_market(
            conn,
            event_id="tick-evt",
            city="New York",
            icao="KLGA",
            target_date_local="2026-12-25",
            unit="F",
            rules_text="rules",
            rules_hash="h",
            resolution_ok=True,
        )
        b = insert_bracket(
            conn,
            market_id=m,
            token_id_yes="tok-tick",
            label="50°F to 51°F",
            low=50,
            high=51,
            kind="closed",
        )
        scan_id = get_or_create_scan(
            conn,
            market_id=m,
            scan_bucket="2026-12-25T15:00:00Z",
            scanned_at="2026-12-25T15:00:00Z",
        )
        insert_scan_row(
            conn,
            scan_id=scan_id,
            bracket_id=b,
            p_model=0.30,
            best_bid=Decimal("0.010"),
            best_ask=Decimal("0.020"),
            mid=Decimal("0.015"),
            spread=Decimal("0.010"),
            depth_at_bid=Decimal("50"),
            tick_size=Decimal("0.001"),
            qualifies=False,
            reason_rejected="collapsed_ask",
        )
        ladder = query_bracket_ladder(conn, "New York", "KLGA", "2026-12-25")
        assert ladder is not None
        assert len(ladder.rows) == 1
        assert ladder.rows[0].maker_bid == Decimal("0.011")
    finally:
        conn.close()


def test_parse_scan_log_status_reads_only_tail_of_large_log(tmp_path, monkeypatch):
    log_path = tmp_path / "wedge.log"
    early = (
        "2026-01-01T00:00:00Z INFO wedge.cli scan_complete "
        '{"scan_bucket":"2026-01-01T00:00:00Z","markets_seen":1}\n'
    )
    filler_line = "2026-01-01T00:00:01Z INFO wedge.other noise " + ("x" * 180) + "\n"
    filler = filler_line * 4000
    late = (
        "2026-12-22T16:10:00Z INFO wedge.cli scan_complete "
        '{"scan_bucket":"2026-12-22T16:00:00Z","markets_seen":2,"markets_scanned":2,'
        '"brackets_logged":11,"fills_updated":0,"new_orders_placed":1}\n'
    )
    log_path.write_text(early + filler + late, encoding="utf-8")
    assert log_path.stat().st_size > 128 * 1024

    read_sizes: list[int] = []
    real_open = Path.open

    def tracked_open(self, mode="r", *args, **kwargs):
        handle = real_open(self, mode, *args, **kwargs)
        if self == log_path and "b" in mode:
            real_read = handle.read

            def tracked_read(size=-1):
                data = real_read(size)
                read_sizes.append(len(data))
                return data

            handle.read = tracked_read  # type: ignore[method-assign]
        return handle

    monkeypatch.setattr(Path, "open", tracked_open)
    status = parse_scan_log_status(log_path)

    assert status.event == "scan_complete"
    assert status.timestamp == "2026-12-22T16:10:00Z"
    assert status.detail is not None
    assert "scan_bucket=2026-12-22T16:00:00Z" in status.detail
    # Should read only the ~64KB tail (+ a 1-byte boundary probe), not the whole file.
    assert sum(read_sizes) <= 70 * 1024
    assert sum(read_sizes) < log_path.stat().st_size // 2
