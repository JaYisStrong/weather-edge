from decimal import Decimal

import pytest
import sqlite3

from wedge.db import (
    connect,
    get_bracket,
    get_bracket_by_token,
    get_forecast_run,
    get_market,
    get_market_by_event_id,
    get_observation,
    get_or_create_scan,
    get_paper_order,
    get_scan,
    get_scan_by_id,
    get_scan_row,
    get_settlement,
    init_db,
    insert_bracket,
    insert_forecast_run,
    insert_market,
    insert_observation,
    insert_paper_order,
    insert_scan,
    insert_scan_row,
    insert_settlement,
    list_brackets,
    list_forecast_runs,
    list_observations,
    list_paper_orders,
    list_scan_rows,
    to_utc_iso,
    update_paper_order_fill,
    utc_now_iso,
)

T0 = "2026-12-21T15:00:00Z"
BUCKET = "2026-12-21T15:00Z"


@pytest.fixture()
def conn():
    c = connect(":memory:")
    init_db(c)
    yield c
    c.close()


def make_market(conn, event_id="evt-klga-2026-12-21"):
    return insert_market(
        conn,
        event_id=event_id,
        city="New York",
        icao="KLGA",
        target_date_local="2026-12-21",
        unit="F",
        rules_text="Highest temperature at LaGuardia on Dec 21",
        rules_hash="abc123",
    )


def make_brackets(conn, market_id):
    lower = insert_bracket(
        conn, market_id=market_id, token_id_yes="tok-low", label="<=35", low=None, high=35, kind="lower"
    )
    closed = insert_bracket(
        conn, market_id=market_id, token_id_yes="tok-36-37", label="36-37", low=36, high=37, kind="closed"
    )
    upper = insert_bracket(
        conn, market_id=market_id, token_id_yes="tok-high", label=">=38", low=38, high=None, kind="upper"
    )
    return lower, closed, upper


# --------------------------------------------------------------------------
# schema / migration
# --------------------------------------------------------------------------


def test_init_db_creates_all_tables(conn):
    tables = {
        r["name"]
        for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }
    assert {
        "markets",
        "brackets",
        "scans",
        "forecast_runs",
        "scan_rows",
        "paper_orders",
        "observations",
        "settlements",
    } <= tables


def test_init_db_is_idempotent(conn):
    before = conn.execute("PRAGMA user_version").fetchone()[0]
    init_db(conn)
    init_db(conn)
    after = conn.execute("PRAGMA user_version").fetchone()[0]
    assert before == after == 1
    # Existing data survives re-running init_db.
    mid = make_market(conn)
    init_db(conn)
    assert get_market(conn, mid) is not None


def test_init_db_creates_scan_rows_bracket_id_index(conn):
    indexes = {
        row["name"]
        for row in conn.execute("PRAGMA index_list(scan_rows)").fetchall()
    }
    assert "idx_scan_rows_bracket_id" in indexes
    columns = [
        row["name"]
        for row in conn.execute(
            "PRAGMA index_info(idx_scan_rows_bracket_id)"
        ).fetchall()
    ]
    assert columns == ["bracket_id", "id"]


def test_init_db_rejects_future_schema_version(conn):
    conn.execute("PRAGMA user_version = 99")
    with pytest.raises(RuntimeError):
        init_db(conn)


def test_init_db_enables_wal_mode_on_file_db(tmp_path):
    db_path = tmp_path / "wal.db"
    c = connect(db_path)
    try:
        init_db(c)
        mode = c.execute("PRAGMA journal_mode").fetchone()[0]
        assert str(mode).lower() == "wal"
    finally:
        c.close()


def test_init_db_adds_running_max_column_to_legacy_v1_db(tmp_path):
    db_path = tmp_path / "legacy.db"
    c = connect(db_path)
    try:
        c.executescript(
            """
            CREATE TABLE forecast_runs (
                id             INTEGER PRIMARY KEY AUTOINCREMENT,
                scan_id        INTEGER NOT NULL,
                market_id      INTEGER NOT NULL,
                fetched_at     TEXT    NOT NULL,
                model_run_time TEXT,
                mu             REAL    NOT NULL,
                sigma_ens      REAL    NOT NULL,
                sigma_final    REAL    NOT NULL,
                n_ecmwf        INTEGER NOT NULL,
                n_gfs          INTEGER NOT NULL
            );
            CREATE TABLE scan_rows (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                scan_id         INTEGER NOT NULL,
                bracket_id      INTEGER NOT NULL,
                p_model         REAL,
                best_bid        TEXT,
                best_ask        TEXT,
                mid             TEXT,
                spread          TEXT,
                depth_at_bid    TEXT,
                qualifies       INTEGER NOT NULL,
                reason_rejected TEXT
            );
            PRAGMA user_version = 1;
            """
        )
        c.commit()
        init_db(c)
        init_db(c)  # idempotent
        fr_cols = {row[1] for row in c.execute("PRAGMA table_info(forecast_runs)").fetchall()}
        sr_cols = {row[1] for row in c.execute("PRAGMA table_info(scan_rows)").fetchall()}
        assert "running_max" in fr_cols
        assert "tick_size" in sr_cols
        index_columns = [
            row[2]
            for row in c.execute(
                "PRAGMA index_info(idx_scan_rows_bracket_id)"
            ).fetchall()
        ]
        assert index_columns == ["bracket_id", "id"]
    finally:
        c.close()


def test_connect_enables_foreign_keys(conn):
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1


# --------------------------------------------------------------------------
# foreign keys
# --------------------------------------------------------------------------


def test_bracket_requires_existing_market(conn):
    with pytest.raises(sqlite3.IntegrityError):
        insert_bracket(
            conn, market_id=999, token_id_yes="t", label="36-37", low=36, high=37, kind="closed"
        )


def test_scan_requires_existing_market(conn):
    with pytest.raises(sqlite3.IntegrityError):
        insert_scan(conn, market_id=999, scan_bucket=BUCKET, scanned_at=T0)


def test_forecast_run_requires_existing_scan_and_market(conn):
    mid = make_market(conn)
    scan_id = insert_scan(conn, market_id=mid, scan_bucket=BUCKET, scanned_at=T0)
    with pytest.raises(sqlite3.IntegrityError):
        insert_forecast_run(
            conn,
            scan_id=999,
            market_id=mid,
            fetched_at=T0,
            model_run_time=None,
            mu=36.5,
            sigma_ens=1.6,
            sigma_final=1.6,
            n_ecmwf=50,
            n_gfs=30,
        )
    with pytest.raises(sqlite3.IntegrityError):
        insert_forecast_run(
            conn,
            scan_id=scan_id,
            market_id=999,
            fetched_at=T0,
            model_run_time=None,
            mu=36.5,
            sigma_ens=1.6,
            sigma_final=1.6,
            n_ecmwf=50,
            n_gfs=30,
        )


def test_scan_row_and_order_require_parent_rows(conn):
    mid = make_market(conn)
    (_, closed, _) = make_brackets(conn, mid)
    scan_id = insert_scan(conn, market_id=mid, scan_bucket=BUCKET, scanned_at=T0)
    with pytest.raises(sqlite3.IntegrityError):
        insert_scan_row(conn, scan_id=scan_id, bracket_id=999, p_model=0.2, qualifies=False, reason_rejected="x")
    with pytest.raises(sqlite3.IntegrityError):
        insert_scan_row(conn, scan_id=999, bracket_id=closed, p_model=0.2, qualifies=False, reason_rejected="x")

    row_id = insert_scan_row(conn, scan_id=scan_id, bracket_id=closed, p_model=0.2, qualifies=True)
    with pytest.raises(sqlite3.IntegrityError):
        insert_paper_order(
            conn, scan_row_id=999, limit_price=Decimal("0.10"), shares=Decimal("10"), created_at=T0
        )
    with pytest.raises(sqlite3.IntegrityError):
        insert_settlement(conn, bracket_id=999, outcome="yes", observed_high=36.0, graded_at=T0)
    assert row_id > 0


def test_delete_market_cascades(conn):
    mid = make_market(conn)
    (_, closed, _) = make_brackets(conn, mid)
    scan_id = insert_scan(conn, market_id=mid, scan_bucket=BUCKET, scanned_at=T0)
    row_id = insert_scan_row(conn, scan_id=scan_id, bracket_id=closed, p_model=0.2, qualifies=True)
    insert_paper_order(
        conn, scan_row_id=row_id, limit_price=Decimal("0.10"), shares=Decimal("10"), created_at=T0
    )
    insert_settlement(conn, bracket_id=closed, outcome="yes", observed_high=36.0, graded_at=T0)
    conn.execute("DELETE FROM markets WHERE id = ?", (mid,))
    conn.commit()
    assert conn.execute("SELECT COUNT(*) FROM brackets").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM scans").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM scan_rows").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM paper_orders").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM settlements").fetchone()[0] == 0


# --------------------------------------------------------------------------
# markets / brackets helpers
# --------------------------------------------------------------------------


def test_market_insert_and_query(conn):
    mid = make_market(conn)
    m = get_market(conn, mid)
    assert m is not None
    assert m.id == mid
    assert m.event_id == "evt-klga-2026-12-21"
    assert m.city == "New York"
    assert m.icao == "KLGA"
    assert m.target_date_local == "2026-12-21"
    assert m.unit == "F"
    assert m.rules_hash == "abc123"
    assert m.resolution_ok is None
    assert get_market_by_event_id(conn, "evt-klga-2026-12-21") == m
    assert get_market(conn, 999) is None
    assert get_market_by_event_id(conn, "nope") is None


def test_market_event_id_unique(conn):
    make_market(conn)
    with pytest.raises(sqlite3.IntegrityError):
        make_market(conn)


def test_market_resolution_ok_roundtrip(conn):
    mid = insert_market(
        conn,
        event_id="evt-1",
        city="London",
        icao="EGLC",
        target_date_local="2026-12-21",
        unit="C",
        rules_text="r",
        rules_hash="h",
        resolution_ok=True,
    )
    assert get_market(conn, mid).resolution_ok is True
    mid2 = insert_market(
        conn,
        event_id="evt-2",
        city="London",
        icao="EGLC",
        target_date_local="2026-12-22",
        unit="C",
        rules_text="r",
        rules_hash="h",
        resolution_ok=False,
    )
    assert get_market(conn, mid2).resolution_ok is False


def test_market_rejects_bad_unit(conn):
    with pytest.raises(sqlite3.IntegrityError):
        insert_market(
            conn,
            event_id="evt-bad",
            city="X",
            icao="KLGA",
            target_date_local="2026-12-21",
            unit="K",
            rules_text="r",
            rules_hash="h",
        )


def test_bracket_helpers_and_checks(conn):
    mid = make_market(conn)
    low_id, closed_id, high_id = make_brackets(conn, mid)
    brackets = list_brackets(conn, mid)
    assert [b.id for b in brackets] == [low_id, closed_id, high_id]
    assert [b.kind for b in brackets] == ["lower", "closed", "upper"]
    assert brackets[0].low is None and brackets[0].high == 35
    assert brackets[1].low == 36 and brackets[1].high == 37
    assert brackets[2].low == 38 and brackets[2].high is None
    assert get_bracket(conn, closed_id) == brackets[1]
    assert get_bracket_by_token(conn, "tok-high") == brackets[2]
    assert get_bracket_by_token(conn, "missing") is None

    # token_id_yes is globally unique
    with pytest.raises(sqlite3.IntegrityError):
        insert_bracket(conn, market_id=mid, token_id_yes="tok-high", label="dup", low=40, high=None, kind="upper")
    # bound/kind consistency
    with pytest.raises(sqlite3.IntegrityError):
        insert_bracket(conn, market_id=mid, token_id_yes="bad1", label="bad", low=36, high=37, kind="lower")
    with pytest.raises(sqlite3.IntegrityError):
        insert_bracket(conn, market_id=mid, token_id_yes="bad2", label="bad", low=None, high=None, kind="closed")
    with pytest.raises(sqlite3.IntegrityError):
        insert_bracket(conn, market_id=mid, token_id_yes="bad3", label="bad", low=38, high=37, kind="closed")


# --------------------------------------------------------------------------
# scan idempotency
# --------------------------------------------------------------------------


def test_scan_bucket_unique_constraint(conn):
    mid = make_market(conn)
    first = insert_scan(conn, market_id=mid, scan_bucket=BUCKET, scanned_at=T0)
    assert get_scan_by_id(conn, first).scan_bucket == BUCKET
    with pytest.raises(sqlite3.IntegrityError):
        insert_scan(conn, market_id=mid, scan_bucket=BUCKET, scanned_at="2026-12-21T15:01:00Z")
    assert conn.execute("SELECT COUNT(*) FROM scans").fetchone()[0] == 1


def test_scan_bucket_uniqueness_is_per_market(conn):
    mid_a = make_market(conn, "evt-a")
    mid_b = make_market(conn, "evt-b")
    insert_scan(conn, market_id=mid_a, scan_bucket=BUCKET, scanned_at=T0)
    insert_scan(conn, market_id=mid_b, scan_bucket=BUCKET, scanned_at=T0)
    insert_scan(conn, market_id=mid_a, scan_bucket="2026-12-21T15:05Z", scanned_at=T0)
    assert conn.execute("SELECT COUNT(*) FROM scans").fetchone()[0] == 3


def test_get_or_create_scan_is_idempotent(conn):
    mid = make_market(conn)
    id1 = get_or_create_scan(conn, market_id=mid, scan_bucket=BUCKET, scanned_at=T0)
    id2 = get_or_create_scan(conn, market_id=mid, scan_bucket=BUCKET, scanned_at="2026-12-21T15:02:00Z")
    assert id1 == id2
    assert conn.execute("SELECT COUNT(*) FROM scans").fetchone()[0] == 1
    # original timestamp preserved
    assert get_scan_by_id(conn, id1).scanned_at == T0
    assert get_scan(conn, market_id=mid, scan_bucket=BUCKET).id == id1


# --------------------------------------------------------------------------
# full scan logging flow
# --------------------------------------------------------------------------


def test_forecast_run_and_scan_rows_flow(conn):
    mid = make_market(conn)
    low_id, closed_id, high_id = make_brackets(conn, mid)
    scan_id = get_or_create_scan(conn, market_id=mid, scan_bucket=BUCKET, scanned_at=T0)

    run_id = insert_forecast_run(
        conn,
        scan_id=scan_id,
        market_id=mid,
        fetched_at=T0,
        model_run_time="2026-12-21T12:00:00Z",
        mu=36.4,
        sigma_ens=1.5,
        sigma_final=1.5,
        n_ecmwf=51,
        n_gfs=31,
    )
    run = get_forecast_run(conn, run_id)
    assert run.scan_id == scan_id and run.market_id == mid
    assert run.mu == 36.4
    assert run.model_run_time == "2026-12-21T12:00:00Z"
    assert run.running_max is None
    assert [r.id for r in list_forecast_runs(conn, scan_id)] == [run_id]

    row_ok = insert_scan_row(
        conn,
        scan_id=scan_id,
        bracket_id=closed_id,
        p_model=0.18,
        best_bid=Decimal("0.10"),
        best_ask=Decimal("0.12"),
        mid=Decimal("0.11"),
        spread=Decimal("0.02"),
        depth_at_bid=Decimal("250.5"),
        qualifies=True,
    )
    row_rej = insert_scan_row(
        conn,
        scan_id=scan_id,
        bracket_id=high_id,
        p_model=0.41,
        qualifies=False,
        reason_rejected="edge_too_small",
    )

    ok = get_scan_row(conn, row_ok)
    assert ok.best_bid == Decimal("0.10")
    assert str(ok.best_bid) == "0.10"  # decimal string preserved exactly
    assert ok.best_ask == Decimal("0.12")
    assert ok.mid == Decimal("0.11")
    assert ok.spread == Decimal("0.02")
    assert ok.depth_at_bid == Decimal("250.5")
    assert ok.qualifies is True and ok.reason_rejected is None
    assert ok.p_model == 0.18

    rej = get_scan_row(conn, row_rej)
    assert rej.qualifies is False
    assert rej.reason_rejected == "edge_too_small"
    assert rej.best_bid is None and rej.depth_at_bid is None
    assert rej.p_model == 0.41

    assert [r.id for r in list_scan_rows(conn, scan_id)] == [row_ok, row_rej]
    # one row per bracket per scan
    with pytest.raises(sqlite3.IntegrityError):
        insert_scan_row(conn, scan_id=scan_id, bracket_id=closed_id, p_model=0.2, qualifies=True)


def test_rejected_scan_row_requires_reason(conn):
    mid = make_market(conn)
    (_, closed, _) = make_brackets(conn, mid)
    scan_id = insert_scan(conn, market_id=mid, scan_bucket=BUCKET, scanned_at=T0)
    with pytest.raises(sqlite3.IntegrityError):
        insert_scan_row(conn, scan_id=scan_id, bracket_id=closed, p_model=0.2, qualifies=False)


def test_scan_row_rejects_float_prices(conn):
    mid = make_market(conn)
    (_, closed, _) = make_brackets(conn, mid)
    scan_id = insert_scan(conn, market_id=mid, scan_bucket=BUCKET, scanned_at=T0)
    with pytest.raises(TypeError):
        insert_scan_row(
            conn, scan_id=scan_id, bracket_id=closed, p_model=0.2, best_bid=0.1, qualifies=True
        )


# --------------------------------------------------------------------------
# paper orders
# --------------------------------------------------------------------------


def test_paper_order_helpers(conn):
    mid = make_market(conn)
    (_, closed, _) = make_brackets(conn, mid)
    scan_id = insert_scan(conn, market_id=mid, scan_bucket=BUCKET, scanned_at=T0)
    row_id = insert_scan_row(conn, scan_id=scan_id, bracket_id=closed, p_model=0.2, qualifies=True)

    order_id = insert_paper_order(
        conn,
        scan_row_id=row_id,
        limit_price=Decimal("0.10"),
        shares=Decimal("25"),
        created_at=T0,
    )
    order = get_paper_order(conn, order_id)
    assert order.limit_price == Decimal("0.10")
    assert order.shares == Decimal("25")
    assert order.status == "open"
    assert order.created_at == T0
    assert order.filled_at is None and order.fill_basis is None
    assert [o.id for o in list_paper_orders(conn, row_id)] == [order_id]

    update_paper_order_fill(
        conn, order_id, status="filled", filled_at="2026-12-21T15:05:00Z", fill_basis="pessimistic"
    )
    filled = get_paper_order(conn, order_id)
    assert filled.status == "filled"
    assert filled.filled_at == "2026-12-21T15:05:00Z"
    assert filled.fill_basis == "pessimistic"

    with pytest.raises(KeyError):
        update_paper_order_fill(conn, 999, status="cancelled")
    with pytest.raises(sqlite3.IntegrityError):
        insert_paper_order(
            conn,
            scan_row_id=row_id,
            limit_price=Decimal("0.10"),
            shares=Decimal("1"),
            status="bogus",
            created_at=T0,
        )


# --------------------------------------------------------------------------
# observations / settlements
# --------------------------------------------------------------------------


def test_observation_helpers_and_uniqueness(conn):
    oid = insert_observation(
        conn, icao="KLGA", obs_time="2026-12-21T15:51:00Z", temp_c=2.2, raw="METAR KLGA ... T0222"
    )
    obs = get_observation(conn, oid)
    assert obs.icao == "KLGA"
    assert obs.temp_c == 2.2
    assert obs.is_speci is False
    assert "T0222" in obs.raw
    assert [o.id for o in list_observations(conn, "KLGA")] == [oid]
    assert list_observations(conn, "KORD") == []

    # same (icao, obs_time, is_speci) is rejected
    with pytest.raises(sqlite3.IntegrityError):
        insert_observation(
            conn, icao="KLGA", obs_time="2026-12-21T15:51:00Z", temp_c=2.2, raw="dup", is_speci=False
        )
    # a SPECI at the same timestamp is a distinct row
    speci_id = insert_observation(
        conn, icao="KLGA", obs_time="2026-12-21T15:51:00Z", temp_c=3.0, raw="SPECI ...", is_speci=True
    )
    assert get_observation(conn, speci_id).is_speci is True
    # another station at the same timestamp is allowed
    insert_observation(
        conn, icao="KORD", obs_time="2026-12-21T15:51:00Z", temp_c=0.0, raw="METAR KORD ..."
    )
    assert conn.execute("SELECT COUNT(*) FROM observations").fetchone()[0] == 3


def test_settlement_helpers_and_uniqueness(conn):
    mid = make_market(conn)
    (_, closed, _) = make_brackets(conn, mid)
    sid = insert_settlement(conn, bracket_id=closed, outcome="yes", observed_high=36.0, graded_at=T0)
    s = get_settlement(conn, closed)
    assert s.id == sid and s.bracket_id == closed
    assert s.outcome == "yes"
    assert s.observed_high == 36.0
    assert s.graded_at == T0

    # one settlement per bracket
    with pytest.raises(sqlite3.IntegrityError):
        insert_settlement(conn, bracket_id=closed, outcome="no", observed_high=36.0, graded_at=T0)
    # outcome domain
    upper2 = insert_bracket(
        conn, market_id=mid, token_id_yes="tok-40", label=">=40", low=40, high=None, kind="upper"
    )
    with pytest.raises(sqlite3.IntegrityError):
        insert_settlement(conn, bracket_id=upper2, outcome="maybe", observed_high=40.0, graded_at=T0)
    assert get_settlement(conn, upper2) is None


# --------------------------------------------------------------------------
# time helpers
# --------------------------------------------------------------------------


def test_time_helpers():
    from datetime import datetime, timedelta, timezone

    now = utc_now_iso()
    assert now.endswith("Z") and len(now) == 20
    dt = datetime(2026, 12, 21, 10, 0, 0, tzinfo=timezone(timedelta(hours=-5)))
    assert to_utc_iso(dt) == "2026-12-21T15:00:00Z"
    with pytest.raises(ValueError):
        to_utc_iso(datetime(2026, 12, 21, 10, 0, 0))
