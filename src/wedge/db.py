"""SQLite schema and typed, idempotent helpers for the wedge logging store.

Design notes
------------
* Plain ``sqlite3`` only. Every connection opened via :func:`connect` has
  ``PRAGMA foreign_keys = ON``.
* All timestamps are UTC ISO-8601 strings (``YYYY-MM-DDTHH:MM:SSZ``).
* Prices / share quantities are persisted as ``TEXT`` holding exact decimal
  strings and surfaced as :class:`decimal.Decimal`, so no float rounding drift
  creeps into order-book or sizing values. Model probabilities and weather
  measurements (``p_model``, ``mu``, ``sigma_*``, ``temp_c``, ``observed_high``)
  stay ``REAL``.
* ``init_db(conn)`` is idempotent and versioned via ``PRAGMA user_version``.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

Unit = Literal["F", "C"]
BracketKind = Literal["closed", "lower", "upper"]
OrderStatus = Literal["open", "filled", "unfilled", "cancelled"]
Outcome = Literal["yes", "no"]

SCHEMA_VERSION = 1

_SCHEMA_V1 = """
CREATE TABLE IF NOT EXISTS markets (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id          TEXT    NOT NULL UNIQUE,
    city              TEXT    NOT NULL,
    icao              TEXT    NOT NULL,
    target_date_local TEXT    NOT NULL,
    unit              TEXT    NOT NULL CHECK (unit IN ('F', 'C')),
    rules_text        TEXT    NOT NULL,
    rules_hash        TEXT    NOT NULL,
    resolution_ok     INTEGER CHECK (resolution_ok IN (0, 1))
);

CREATE TABLE IF NOT EXISTS brackets (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    market_id     INTEGER NOT NULL REFERENCES markets(id) ON DELETE CASCADE,
    token_id_yes  TEXT    NOT NULL UNIQUE,
    label         TEXT    NOT NULL,
    low           INTEGER,
    high          INTEGER,
    kind          TEXT    NOT NULL CHECK (kind IN ('closed', 'lower', 'upper')),
    CHECK (
        (kind = 'closed' AND low IS NOT NULL AND high IS NOT NULL) OR
        (kind = 'lower'  AND low IS NULL     AND high IS NOT NULL) OR
        (kind = 'upper'  AND low IS NOT NULL AND high IS NULL)
    ),
    CHECK (low IS NULL OR high IS NULL OR low <= high)
);

CREATE TABLE IF NOT EXISTS scans (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    market_id   INTEGER NOT NULL REFERENCES markets(id) ON DELETE CASCADE,
    scan_bucket TEXT    NOT NULL,
    scanned_at  TEXT    NOT NULL,
    UNIQUE (market_id, scan_bucket)
);

CREATE TABLE IF NOT EXISTS forecast_runs (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    scan_id        INTEGER NOT NULL REFERENCES scans(id) ON DELETE CASCADE,
    market_id      INTEGER NOT NULL REFERENCES markets(id) ON DELETE CASCADE,
    fetched_at     TEXT    NOT NULL,
    model_run_time TEXT,
    mu             REAL    NOT NULL,
    sigma_ens      REAL    NOT NULL,
    sigma_final    REAL    NOT NULL,
    n_ecmwf        INTEGER NOT NULL,
    n_gfs          INTEGER NOT NULL,
    running_max    REAL
);

CREATE TABLE IF NOT EXISTS scan_rows (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    scan_id         INTEGER NOT NULL REFERENCES scans(id) ON DELETE CASCADE,
    bracket_id      INTEGER NOT NULL REFERENCES brackets(id) ON DELETE CASCADE,
    p_model         REAL,
    best_bid        TEXT,
    best_ask        TEXT,
    mid             TEXT,
    spread          TEXT,
    depth_at_bid    TEXT,
    tick_size       TEXT,
    qualifies       INTEGER NOT NULL CHECK (qualifies IN (0, 1)),
    reason_rejected TEXT,
    UNIQUE (scan_id, bracket_id),
    CHECK (qualifies = 1 OR reason_rejected IS NOT NULL)
);

CREATE TABLE IF NOT EXISTS paper_orders (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    scan_row_id  INTEGER NOT NULL REFERENCES scan_rows(id) ON DELETE CASCADE,
    limit_price  TEXT    NOT NULL,
    shares       TEXT    NOT NULL,
    status       TEXT    NOT NULL CHECK (status IN ('open', 'filled', 'unfilled', 'cancelled')),
    created_at   TEXT    NOT NULL,
    filled_at    TEXT,
    fill_basis   TEXT
);

CREATE TABLE IF NOT EXISTS observations (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    icao      TEXT    NOT NULL,
    obs_time  TEXT    NOT NULL,
    temp_c    REAL    NOT NULL,
    raw       TEXT    NOT NULL,
    is_speci  INTEGER NOT NULL CHECK (is_speci IN (0, 1)),
    UNIQUE (icao, obs_time, is_speci)
);

CREATE TABLE IF NOT EXISTS settlements (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    bracket_id    INTEGER NOT NULL UNIQUE REFERENCES brackets(id) ON DELETE CASCADE,
    outcome       TEXT    NOT NULL CHECK (outcome IN ('yes', 'no')),
    observed_high REAL,
    graded_at     TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_brackets_market_id   ON brackets(market_id);
CREATE INDEX IF NOT EXISTS idx_scans_market_id      ON scans(market_id);
CREATE INDEX IF NOT EXISTS idx_forecast_runs_scan   ON forecast_runs(scan_id);
CREATE INDEX IF NOT EXISTS idx_scan_rows_scan       ON scan_rows(scan_id);
CREATE INDEX IF NOT EXISTS idx_scan_rows_bracket_id ON scan_rows(bracket_id, id);
CREATE INDEX IF NOT EXISTS idx_paper_orders_row     ON paper_orders(scan_row_id);
CREATE INDEX IF NOT EXISTS idx_observations_icao    ON observations(icao, obs_time);
"""


# --------------------------------------------------------------------------
# Row types
# --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Market:
    id: int
    event_id: str
    city: str
    icao: str
    target_date_local: str
    unit: Unit
    rules_text: str
    rules_hash: str
    resolution_ok: bool | None


@dataclass(frozen=True, slots=True)
class Bracket:
    id: int
    market_id: int
    token_id_yes: str
    label: str
    low: int | None
    high: int | None
    kind: BracketKind


@dataclass(frozen=True, slots=True)
class Scan:
    id: int
    market_id: int
    scan_bucket: str
    scanned_at: str


@dataclass(frozen=True, slots=True)
class ForecastRun:
    id: int
    scan_id: int
    market_id: int
    fetched_at: str
    model_run_time: str | None
    mu: float
    sigma_ens: float
    sigma_final: float
    n_ecmwf: int
    n_gfs: int
    running_max: float | None = None


@dataclass(frozen=True, slots=True)
class ScanRow:
    id: int
    scan_id: int
    bracket_id: int
    p_model: float | None
    best_bid: Decimal | None
    best_ask: Decimal | None
    mid: Decimal | None
    spread: Decimal | None
    depth_at_bid: Decimal | None
    qualifies: bool
    reason_rejected: str | None
    tick_size: Decimal | None = None


@dataclass(frozen=True, slots=True)
class PaperOrder:
    id: int
    scan_row_id: int
    limit_price: Decimal
    shares: Decimal
    status: OrderStatus
    created_at: str
    filled_at: str | None
    fill_basis: str | None


@dataclass(frozen=True, slots=True)
class Observation:
    id: int
    icao: str
    obs_time: str
    temp_c: float
    raw: str
    is_speci: bool


@dataclass(frozen=True, slots=True)
class Settlement:
    id: int
    bracket_id: int
    outcome: Outcome
    observed_high: float | None
    graded_at: str


# --------------------------------------------------------------------------
# Connection / migration / time helpers
# --------------------------------------------------------------------------


def connect(db_path: str | Path = ":memory:") -> sqlite3.Connection:
    """Open a connection with foreign keys enforced and dict-like rows."""
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _ensure_optional_columns(conn: sqlite3.Connection) -> None:
    """Idempotently add nullable columns introduced after initial v1 rollout."""
    migrations = (
        ("forecast_runs", "running_max", "REAL"),
        ("scan_rows", "tick_size", "TEXT"),
    )
    changed = False
    for table, column, col_type in migrations:
        columns = {
            row[1]
            for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
        }
        if not columns:
            continue
        if column not in columns:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {col_type}")
            changed = True
    if changed:
        conn.commit()


def init_db(conn: sqlite3.Connection) -> None:
    """Create the schema if missing. Safe to call repeatedly.

    Enables WAL journal mode on file-backed databases so read-only readers
    (such as the dashboard) do not block or get blocked by active writers.
    Versioned through ``PRAGMA user_version`` so future phases can append
    migrations without recreating tables.
    """
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version == 0:
        conn.executescript(_SCHEMA_V1)
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        conn.commit()
    elif version == SCHEMA_VERSION:
        _ensure_optional_columns(conn)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_scan_rows_bracket_id "
            "ON scan_rows(bracket_id, id)"
        )
        conn.commit()
        return
    elif version > SCHEMA_VERSION:
        raise RuntimeError(
            f"database schema version {version} is newer than supported {SCHEMA_VERSION}"
        )
    else:
        raise RuntimeError(f"no migration path from schema version {version}")


def utc_now_iso() -> str:
    """Current UTC time as ISO-8601, second precision, trailing ``Z``."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def to_utc_iso(dt: datetime) -> str:
    """Normalize an aware datetime to the stored UTC ISO-8601 form."""
    if dt.tzinfo is None:
        raise ValueError("datetime must be timezone-aware")
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# --------------------------------------------------------------------------
# Internal conversion helpers
# --------------------------------------------------------------------------


def _dec_to_db(value: Decimal | None) -> str | None:
    if value is None:
        return None
    if not isinstance(value, Decimal):
        raise TypeError(f"expected Decimal, got {type(value).__name__}")
    return format(value, "f")


def _db_to_dec(value: Any) -> Decimal | None:
    return None if value is None else Decimal(value)


def _bool_to_db(value: bool | None) -> int | None:
    return None if value is None else int(bool(value))


def _ensure_rows(conn: sqlite3.Connection) -> None:
    if conn.row_factory is None:
        conn.row_factory = sqlite3.Row


def _one(conn: sqlite3.Connection, sql: str, params: tuple[Any, ...]) -> sqlite3.Row | None:
    _ensure_rows(conn)
    return conn.execute(sql, params).fetchone()


def _all(conn: sqlite3.Connection, sql: str, params: tuple[Any, ...]) -> list[sqlite3.Row]:
    _ensure_rows(conn)
    return conn.execute(sql, params).fetchall()


def _market(row: sqlite3.Row) -> Market:
    return Market(
        id=row["id"],
        event_id=row["event_id"],
        city=row["city"],
        icao=row["icao"],
        target_date_local=row["target_date_local"],
        unit=row["unit"],
        rules_text=row["rules_text"],
        rules_hash=row["rules_hash"],
        resolution_ok=None if row["resolution_ok"] is None else bool(row["resolution_ok"]),
    )


def _bracket(row: sqlite3.Row) -> Bracket:
    return Bracket(
        id=row["id"],
        market_id=row["market_id"],
        token_id_yes=row["token_id_yes"],
        label=row["label"],
        low=row["low"],
        high=row["high"],
        kind=row["kind"],
    )


def _scan(row: sqlite3.Row) -> Scan:
    return Scan(
        id=row["id"],
        market_id=row["market_id"],
        scan_bucket=row["scan_bucket"],
        scanned_at=row["scanned_at"],
    )


def _forecast_run(row: sqlite3.Row) -> ForecastRun:
    return ForecastRun(
        id=row["id"],
        scan_id=row["scan_id"],
        market_id=row["market_id"],
        fetched_at=row["fetched_at"],
        model_run_time=row["model_run_time"],
        mu=row["mu"],
        sigma_ens=row["sigma_ens"],
        sigma_final=row["sigma_final"],
        n_ecmwf=row["n_ecmwf"],
        n_gfs=row["n_gfs"],
        running_max=row["running_max"],
    )


def _scan_row(row: sqlite3.Row) -> ScanRow:
    return ScanRow(
        id=row["id"],
        scan_id=row["scan_id"],
        bracket_id=row["bracket_id"],
        p_model=row["p_model"],
        best_bid=_db_to_dec(row["best_bid"]),
        best_ask=_db_to_dec(row["best_ask"]),
        mid=_db_to_dec(row["mid"]),
        spread=_db_to_dec(row["spread"]),
        depth_at_bid=_db_to_dec(row["depth_at_bid"]),
        qualifies=bool(row["qualifies"]),
        reason_rejected=row["reason_rejected"],
        tick_size=_db_to_dec(row["tick_size"]),
    )


def _paper_order(row: sqlite3.Row) -> PaperOrder:
    return PaperOrder(
        id=row["id"],
        scan_row_id=row["scan_row_id"],
        limit_price=Decimal(row["limit_price"]),
        shares=Decimal(row["shares"]),
        status=row["status"],
        created_at=row["created_at"],
        filled_at=row["filled_at"],
        fill_basis=row["fill_basis"],
    )


def _observation(row: sqlite3.Row) -> Observation:
    return Observation(
        id=row["id"],
        icao=row["icao"],
        obs_time=row["obs_time"],
        temp_c=row["temp_c"],
        raw=row["raw"],
        is_speci=bool(row["is_speci"]),
    )


def _settlement(row: sqlite3.Row) -> Settlement:
    return Settlement(
        id=row["id"],
        bracket_id=row["bracket_id"],
        outcome=row["outcome"],
        observed_high=row["observed_high"],
        graded_at=row["graded_at"],
    )


# --------------------------------------------------------------------------
# markets
# --------------------------------------------------------------------------


def insert_market(
    conn: sqlite3.Connection,
    *,
    event_id: str,
    city: str,
    icao: str,
    target_date_local: str,
    unit: Unit,
    rules_text: str,
    rules_hash: str,
    resolution_ok: bool | None = None,
) -> int:
    cur = conn.execute(
        """
        INSERT INTO markets
            (event_id, city, icao, target_date_local, unit, rules_text, rules_hash, resolution_ok)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            event_id,
            city,
            icao,
            target_date_local,
            unit,
            rules_text,
            rules_hash,
            _bool_to_db(resolution_ok),
        ),
    )
    conn.commit()
    return int(cur.lastrowid)


def get_market(conn: sqlite3.Connection, market_id: int) -> Market | None:
    row = _one(conn, "SELECT * FROM markets WHERE id = ?", (market_id,))
    return _market(row) if row else None


def get_market_by_event_id(conn: sqlite3.Connection, event_id: str) -> Market | None:
    row = _one(conn, "SELECT * FROM markets WHERE event_id = ?", (event_id,))
    return _market(row) if row else None


# --------------------------------------------------------------------------
# brackets
# --------------------------------------------------------------------------


def insert_bracket(
    conn: sqlite3.Connection,
    *,
    market_id: int,
    token_id_yes: str,
    label: str,
    low: int | None,
    high: int | None,
    kind: BracketKind,
) -> int:
    cur = conn.execute(
        """
        INSERT INTO brackets (market_id, token_id_yes, label, low, high, kind)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (market_id, token_id_yes, label, low, high, kind),
    )
    conn.commit()
    return int(cur.lastrowid)


def get_bracket(conn: sqlite3.Connection, bracket_id: int) -> Bracket | None:
    row = _one(conn, "SELECT * FROM brackets WHERE id = ?", (bracket_id,))
    return _bracket(row) if row else None


def get_bracket_by_token(conn: sqlite3.Connection, token_id_yes: str) -> Bracket | None:
    row = _one(conn, "SELECT * FROM brackets WHERE token_id_yes = ?", (token_id_yes,))
    return _bracket(row) if row else None


def list_brackets(conn: sqlite3.Connection, market_id: int) -> list[Bracket]:
    rows = _all(
        conn,
        """
        SELECT * FROM brackets
        WHERE market_id = ?
        ORDER BY CASE kind WHEN 'lower' THEN 0 WHEN 'closed' THEN 1 ELSE 2 END,
                 low IS NULL, low, high, id
        """,
        (market_id,),
    )
    return [_bracket(r) for r in rows]


# --------------------------------------------------------------------------
# scans
# --------------------------------------------------------------------------


def insert_scan(
    conn: sqlite3.Connection,
    *,
    market_id: int,
    scan_bucket: str,
    scanned_at: str,
) -> int:
    """Insert a scan row; raises ``sqlite3.IntegrityError`` if the bucket exists."""
    cur = conn.execute(
        "INSERT INTO scans (market_id, scan_bucket, scanned_at) VALUES (?, ?, ?)",
        (market_id, scan_bucket, scanned_at),
    )
    conn.commit()
    return int(cur.lastrowid)


def get_or_create_scan(
    conn: sqlite3.Connection,
    *,
    market_id: int,
    scan_bucket: str,
    scanned_at: str,
) -> int:
    """Return the scan id for ``(market_id, scan_bucket)``, creating it once."""
    existing = get_scan(conn, market_id=market_id, scan_bucket=scan_bucket)
    if existing is not None:
        return existing.id
    cur = conn.execute(
        "INSERT INTO scans (market_id, scan_bucket, scanned_at) VALUES (?, ?, ?) "
        "ON CONFLICT (market_id, scan_bucket) DO NOTHING",
        (market_id, scan_bucket, scanned_at),
    )
    conn.commit()
    if cur.lastrowid:
        return int(cur.lastrowid)
    row = get_scan(conn, market_id=market_id, scan_bucket=scan_bucket)
    assert row is not None
    return row.id


def get_scan(
    conn: sqlite3.Connection,
    *,
    market_id: int,
    scan_bucket: str,
) -> Scan | None:
    row = _one(
        conn,
        "SELECT * FROM scans WHERE market_id = ? AND scan_bucket = ?",
        (market_id, scan_bucket),
    )
    return _scan(row) if row else None


def get_scan_by_id(conn: sqlite3.Connection, scan_id: int) -> Scan | None:
    row = _one(conn, "SELECT * FROM scans WHERE id = ?", (scan_id,))
    return _scan(row) if row else None


# --------------------------------------------------------------------------
# forecast_runs
# --------------------------------------------------------------------------


def insert_forecast_run(
    conn: sqlite3.Connection,
    *,
    scan_id: int,
    market_id: int,
    fetched_at: str,
    model_run_time: str | None,
    mu: float,
    sigma_ens: float,
    sigma_final: float,
    n_ecmwf: int,
    n_gfs: int,
    running_max: float | None = None,
) -> int:
    cur = conn.execute(
        """
        INSERT INTO forecast_runs
            (scan_id, market_id, fetched_at, model_run_time, mu, sigma_ens,
             sigma_final, n_ecmwf, n_gfs, running_max)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            scan_id,
            market_id,
            fetched_at,
            model_run_time,
            mu,
            sigma_ens,
            sigma_final,
            n_ecmwf,
            n_gfs,
            running_max,
        ),
    )
    conn.commit()
    return int(cur.lastrowid)


def get_forecast_run(conn: sqlite3.Connection, run_id: int) -> ForecastRun | None:
    row = _one(conn, "SELECT * FROM forecast_runs WHERE id = ?", (run_id,))
    return _forecast_run(row) if row else None


def list_forecast_runs(conn: sqlite3.Connection, scan_id: int) -> list[ForecastRun]:
    rows = _all(
        conn,
        "SELECT * FROM forecast_runs WHERE scan_id = ? ORDER BY id",
        (scan_id,),
    )
    return [_forecast_run(r) for r in rows]


# --------------------------------------------------------------------------
# scan_rows
# --------------------------------------------------------------------------


def insert_scan_row(
    conn: sqlite3.Connection,
    *,
    scan_id: int,
    bracket_id: int,
    p_model: float | None,
    best_bid: Decimal | None = None,
    best_ask: Decimal | None = None,
    mid: Decimal | None = None,
    spread: Decimal | None = None,
    depth_at_bid: Decimal | None = None,
    tick_size: Decimal | None = None,
    qualifies: bool,
    reason_rejected: str | None = None,
) -> int:
    cur = conn.execute(
        """
        INSERT INTO scan_rows
            (scan_id, bracket_id, p_model, best_bid, best_ask, mid, spread,
             depth_at_bid, tick_size, qualifies, reason_rejected)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            scan_id,
            bracket_id,
            p_model,
            _dec_to_db(best_bid),
            _dec_to_db(best_ask),
            _dec_to_db(mid),
            _dec_to_db(spread),
            _dec_to_db(depth_at_bid),
            _dec_to_db(tick_size),
            _bool_to_db(qualifies),
            reason_rejected,
        ),
    )
    conn.commit()
    return int(cur.lastrowid)


def get_scan_row(conn: sqlite3.Connection, scan_row_id: int) -> ScanRow | None:
    row = _one(conn, "SELECT * FROM scan_rows WHERE id = ?", (scan_row_id,))
    return _scan_row(row) if row else None


def list_scan_rows(conn: sqlite3.Connection, scan_id: int) -> list[ScanRow]:
    rows = _all(
        conn,
        "SELECT * FROM scan_rows WHERE scan_id = ? ORDER BY bracket_id, id",
        (scan_id,),
    )
    return [_scan_row(r) for r in rows]


# --------------------------------------------------------------------------
# paper_orders
# --------------------------------------------------------------------------


def insert_paper_order(
    conn: sqlite3.Connection,
    *,
    scan_row_id: int,
    limit_price: Decimal,
    shares: Decimal,
    status: OrderStatus = "open",
    created_at: str,
    filled_at: str | None = None,
    fill_basis: str | None = None,
) -> int:
    cur = conn.execute(
        """
        INSERT INTO paper_orders
            (scan_row_id, limit_price, shares, status, created_at, filled_at, fill_basis)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            scan_row_id,
            _dec_to_db(limit_price),
            _dec_to_db(shares),
            status,
            created_at,
            filled_at,
            fill_basis,
        ),
    )
    conn.commit()
    return int(cur.lastrowid)


def get_paper_order(conn: sqlite3.Connection, order_id: int) -> PaperOrder | None:
    row = _one(conn, "SELECT * FROM paper_orders WHERE id = ?", (order_id,))
    return _paper_order(row) if row else None


def list_paper_orders(conn: sqlite3.Connection, scan_row_id: int) -> list[PaperOrder]:
    rows = _all(
        conn,
        "SELECT * FROM paper_orders WHERE scan_row_id = ? ORDER BY id",
        (scan_row_id,),
    )
    return [_paper_order(r) for r in rows]


def update_paper_order_fill(
    conn: sqlite3.Connection,
    order_id: int,
    *,
    status: OrderStatus,
    filled_at: str | None = None,
    fill_basis: str | None = None,
) -> None:
    """Update a paper order's settlement state (fill status, timestamp, basis)."""
    cur = conn.execute(
        "UPDATE paper_orders SET status = ?, filled_at = ?, fill_basis = ? WHERE id = ?",
        (status, filled_at, fill_basis, order_id),
    )
    if cur.rowcount == 0:
        raise KeyError(f"paper order {order_id} not found")
    conn.commit()


# --------------------------------------------------------------------------
# observations
# --------------------------------------------------------------------------


def insert_observation(
    conn: sqlite3.Connection,
    *,
    icao: str,
    obs_time: str,
    temp_c: float,
    raw: str,
    is_speci: bool = False,
) -> int:
    cur = conn.execute(
        """
        INSERT INTO observations (icao, obs_time, temp_c, raw, is_speci)
        VALUES (?, ?, ?, ?, ?)
        """,
        (icao, obs_time, temp_c, raw, _bool_to_db(is_speci)),
    )
    conn.commit()
    return int(cur.lastrowid)


def get_observation(conn: sqlite3.Connection, obs_id: int) -> Observation | None:
    row = _one(conn, "SELECT * FROM observations WHERE id = ?", (obs_id,))
    return _observation(row) if row else None


def list_observations(conn: sqlite3.Connection, icao: str) -> list[Observation]:
    rows = _all(
        conn,
        "SELECT * FROM observations WHERE icao = ? ORDER BY obs_time, id",
        (icao,),
    )
    return [_observation(r) for r in rows]


# --------------------------------------------------------------------------
# settlements
# --------------------------------------------------------------------------


def insert_settlement(
    conn: sqlite3.Connection,
    *,
    bracket_id: int,
    outcome: Outcome,
    observed_high: float | None,
    graded_at: str,
) -> int:
    cur = conn.execute(
        """
        INSERT INTO settlements (bracket_id, outcome, observed_high, graded_at)
        VALUES (?, ?, ?, ?)
        """,
        (bracket_id, outcome, observed_high, graded_at),
    )
    conn.commit()
    return int(cur.lastrowid)


def get_settlement(conn: sqlite3.Connection, bracket_id: int) -> Settlement | None:
    row = _one(conn, "SELECT * FROM settlements WHERE bracket_id = ?", (bracket_id,))
    return _settlement(row) if row else None
