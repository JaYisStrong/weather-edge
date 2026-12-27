"""Read-only Streamlit + Plotly dashboard for weather-edge paper trading.

The data/query/chart-preparation layer in this module is pure stdlib and can
be tested without Streamlit or Plotly installed. The optional dashboard
dependencies are imported lazily inside :func:`render_dashboard` only.

Run with::

    streamlit run src/wedge/dashboard.py

All database access uses a short-timeout SQLite read-only URI connection so
the dashboard cannot block or contend with the scheduled scanner.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from wedge import config
from wedge.calibration import (
    BootstrapResult,
    CalibrationReport,
    Diagnostics,
    EdgeBucket,
    PaperPerformance,
    ScoreMetrics,
    compute_report,
    reliability_table,
)
from wedge.clob import DEFAULT_TICK_SIZE
from wedge.pricing import maker_bid

_ZERO = Decimal("0")
_HUNDRED = Decimal("100")
_DEFAULT_LOG_TAIL_LINES = 500
_LOG_TAIL_BYTES = 64 * 1024
_REQUIRED_TABLES = {
    "markets",
    "brackets",
    "scans",
    "forecast_runs",
    "scan_rows",
    "paper_orders",
    "observations",
    "settlements",
}
_LOG_LINE_RE = re.compile(
    r"^(?P<timestamp>\S+)\s+(?P<level>[A-Z]+)\s+"
    r"(?P<logger>\S+)\s+(?P<event>\S+)(?:\s+(?P<fields>.*))?$"
)
_SCAN_LOG_EVENTS = {
    "scan_complete",
    "scan_zero_markets",
    "command_lock_busy",
    "gamma_fetch_failed",
    "gamma_fetch_bad_json",
    "gamma_fetch_max_pages",
    "scan_market_failed",
}
_EMPTY_EDGE_BUCKETS = ("10-15%", "15-20%", "20%+")
REFRESH_INTERVAL_OPTIONS = ("30s", "1m", "5m")
_REFRESH_INTERVAL_SECONDS = {"30s": 30, "1m": 60, "5m": 300}


# --------------------------------------------------------------------------
# Public data types
# --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ScanLogStatus:
    """Latest high-level scanner event parsed from ``logs/wedge.log``."""

    timestamp: str | None
    level: str | None
    event: str | None
    status: str
    detail: str | None

    @property
    def label(self) -> str:
        return self.status.upper()


@dataclass(frozen=True, slots=True)
class KpiStats:
    """Top-strip totals and latest scan status."""

    active_markets: int
    total_scan_rows: int
    open_orders: int
    open_exposure_usd: Decimal
    filled_orders: int
    settled_net_pnl_usd: Decimal
    roi_pct: Decimal
    latest_scan_timestamp: str | None
    latest_scan_status: str
    latest_scan_event: str | None


@dataclass(frozen=True, slots=True)
class CityDayOption:
    """Selectable city-day market key for the bracket ladder."""

    city: str
    icao: str
    target_date_local: str
    market_id: int

    @property
    def label(self) -> str:
        return f"{self.city} ({self.icao}) — {self.target_date_local}"

    @property
    def key(self) -> tuple[str, str, str]:
        return (self.city, self.icao, self.target_date_local)


@dataclass(frozen=True, slots=True)
class ForecastSummary:
    """Latest forecast metadata for a selected market scan."""

    mu: float | None
    sigma_final: float | None
    sigma_ens: float | None
    n_ecmwf: int
    n_gfs: int
    n_members: int
    fetched_at: str | None


@dataclass(frozen=True, slots=True)
class BracketLadderRow:
    """One bracket row in the latest scan for a city-day."""

    bracket_id: int
    label: str
    low: int | None
    high: int | None
    kind: str
    p_model: float | None
    market_implied_prob: Decimal | None
    maker_bid: Decimal | None
    best_bid: Decimal | None
    best_ask: Decimal | None
    mid: Decimal | None
    edge: Decimal | None
    qualifies: bool
    reason_rejected: str | None


@dataclass(frozen=True, slots=True)
class BracketChartData:
    """Chart-ready grouped-bar series for a bracket ladder."""

    labels: tuple[str, ...]
    p_model: tuple[float | None, ...]
    market_implied: tuple[float | None, ...]


@dataclass(frozen=True, slots=True)
class BracketLadderData:
    """Forecast, chart data, and table rows for one selected city-day."""

    market_id: int
    city: str
    icao: str
    target_date_local: str
    unit: str
    scan_id: int | None
    scan_bucket: str | None
    scanned_at: str | None
    forecast: ForecastSummary
    rows: tuple[BracketLadderRow, ...]

    def chart_data(self) -> BracketChartData:
        return prepare_bracket_chart(self)


@dataclass(frozen=True, slots=True)
class PaperOrderRow:
    """One paper order joined to bracket, market, and settlement data."""

    order_id: int
    city: str
    icao: str
    target_date_local: str
    label: str
    limit_price: Decimal
    shares: Decimal
    cost_usd: Decimal
    p_model: float | None
    edge: Decimal | None
    status: str
    fill_basis: str | None
    created_at: str
    filled_at: str | None
    outcome: str | None
    realized_pnl_usd: Decimal | None
    unit: str = "F"
    winning_bracket: str | None = None
    observed_high: float | None = None


@dataclass(frozen=True, slots=True)
class ReliabilityPoint:
    """One populated reliability bin."""

    bin_label: str
    count: int
    mean_p_model: float
    mean_p_market: float | None
    realized_frequency: float


@dataclass(frozen=True, slots=True)
class ReliabilityCurveData:
    """Populated reliability bins for the Plotly calibration curve."""

    points: tuple[ReliabilityPoint, ...]

    @property
    def mean_p_model(self) -> tuple[float, ...]:
        return tuple(p.mean_p_model for p in self.points)

    @property
    def realized_frequency(self) -> tuple[float, ...]:
        return tuple(p.realized_frequency for p in self.points)


@dataclass(frozen=True, slots=True)
class EdgeBucketPoint:
    """One populated edge-bucket realization row."""

    label: str
    count: int
    wins: int
    mean_claimed_edge: Decimal | None
    mean_limit_price: Decimal | None
    realized_win_rate: Decimal | None
    realized_edge: Decimal | None

    @property
    def mean_claimed_edge_pct(self) -> float | None:
        return _decimal_pct_float(self.mean_claimed_edge)

    @property
    def realized_edge_pct(self) -> float | None:
        return _decimal_pct_float(self.realized_edge)

    @property
    def realized_win_rate_pct(self) -> float | None:
        return _decimal_pct_float(self.realized_win_rate)


@dataclass(frozen=True, slots=True)
class ScoreMetricRow:
    """Brier or log-loss scorecard row with bootstrap CI."""

    metric: str
    model: float | None
    market: float | None
    improvement: float | None
    ci_95: tuple[float, float] | None
    gate_passed: bool | None


@dataclass(frozen=True, slots=True)
class DashboardData:
    """Complete pure data snapshot consumed by the Streamlit renderer."""

    db_path: str
    kpis: KpiStats
    city_days: tuple[CityDayOption, ...]
    orders: tuple[PaperOrderRow, ...]
    calibration: CalibrationReport
    scan_status: ScanLogStatus
    error_message: str | None = None

    @property
    def report(self) -> CalibrationReport:
        return self.calibration


# --------------------------------------------------------------------------
# Read-only connection and schema helpers
# --------------------------------------------------------------------------


def connect_readonly(
    db_path: str | Path,
    *,
    timeout: float = 0.5,
) -> sqlite3.Connection:
    """Open SQLite strictly read-only with a short busy timeout."""
    resolved = Path(db_path).expanduser().resolve()
    uri = f"file:{resolved}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=timeout)
    conn.row_factory = sqlite3.Row
    busy_ms = max(0, int(timeout * 1000))
    try:
        conn.execute(f"PRAGMA busy_timeout = {busy_ms}")
        conn.execute("PRAGMA query_only = ON")
    except sqlite3.Error:
        conn.close()
        raise
    return conn


def _ensure_rows(conn: sqlite3.Connection) -> None:
    if conn.row_factory is None:
        conn.row_factory = sqlite3.Row


def _has_schema(conn: sqlite3.Connection) -> bool:
    _ensure_rows(conn)
    try:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
    except sqlite3.Error:
        return False
    names = {row[0] for row in rows}
    return _REQUIRED_TABLES <= names


def _decimal(value: Any) -> Decimal | None:
    if value is None:
        return None
    return Decimal(str(value))


def _decimal_pct_float(value: Decimal | None) -> float | None:
    if value is None:
        return None
    return float(value * _HUNDRED)


def _empty_calibration_report(
    *,
    seed: int = 42,
    bootstrap_iterations: int = 1000,
) -> CalibrationReport:
    return CalibrationReport(
        settled_markets=0,
        graded_rows=0,
        scores=ScoreMetrics(
            n_rows=0,
            brier_model=None,
            brier_market=None,
            log_loss_model=None,
            log_loss_market=None,
            reliability=reliability_table([], [], []),
        ),
        paper=PaperPerformance(
            total_orders=0,
            filled_orders=0,
            fill_rate=0.0,
            wins=0,
            losses=0,
            win_rate=0.0,
            total_filled_cost=_ZERO,
            realized_net_pnl=_ZERO,
            roi_pct=_ZERO,
            mean_time_to_fill_minutes=None,
        ),
        edge_buckets=tuple(
            EdgeBucket(
                label=label,
                count=0,
                wins=0,
                mean_claimed_edge=None,
                mean_limit_price=None,
                realized_win_rate=None,
                realized_edge=None,
            )
            for label in _EMPTY_EDGE_BUCKETS
        ),
        diagnostics=Diagnostics(
            settled_city_days=0,
            resolution_mismatches=0,
            sigma_days=0,
            mean_sigma_final=None,
            realized_rmse=None,
        ),
        bootstrap=BootstrapResult(
            iterations=bootstrap_iterations,
            seed=seed,
            brier_improvement_ci=None,
            log_loss_improvement_ci=None,
            brier_gate_passed=False,
            log_loss_gate_passed=False,
            gate_passed=False,
        ),
    )


def empty_dashboard_data(
    db_path: str | Path,
    *,
    log_path: str | Path | None = None,
    seed: int = 42,
    bootstrap_iterations: int = 1000,
    error_message: str | None = None,
    scan_status: ScanLogStatus | None = None,
) -> DashboardData:
    """Construct a zeroed dashboard snapshot that renders gracefully."""
    status = scan_status or parse_scan_log_status(log_path)
    calibration = _empty_calibration_report(
        seed=seed, bootstrap_iterations=bootstrap_iterations
    )
    kpis = KpiStats(
        active_markets=0,
        total_scan_rows=0,
        open_orders=0,
        open_exposure_usd=_ZERO,
        filled_orders=0,
        settled_net_pnl_usd=_ZERO,
        roi_pct=_ZERO,
        latest_scan_timestamp=status.timestamp,
        latest_scan_status=status.status,
        latest_scan_event=status.event,
    )
    return DashboardData(
        db_path=str(db_path),
        kpis=kpis,
        city_days=(),
        orders=(),
        calibration=calibration,
        scan_status=status,
        error_message=error_message,
    )


# --------------------------------------------------------------------------
# Structured log status
# --------------------------------------------------------------------------


def _parse_log_fields(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _scan_status_for_event(
    event: str,
    level: str,
    fields: dict[str, Any],
    raw_fields: str | None,
) -> tuple[str, str | None]:
    if event == "command_lock_busy":
        return "busy", "another instance is already running"
    if event == "scan_complete":
        markets_seen = fields.get("markets_seen")
        bucket = fields.get("scan_bucket")
        detail_parts = []
        if bucket is not None:
            detail_parts.append(f"scan_bucket={bucket}")
        if markets_seen is not None:
            detail_parts.append(f"markets_seen={markets_seen}")
        return "ok" if level in {"INFO", "WARNING"} else "error", (
            ", ".join(detail_parts) or None
        )
    if event == "scan_zero_markets":
        return "warning", "0 active markets"
    if event == "gamma_fetch_max_pages":
        return "warning", "Gamma pagination reached max_pages guard"
    if event in {"gamma_fetch_failed", "gamma_fetch_bad_json", "scan_market_failed"}:
        error = fields.get("error") or fields.get("status")
        return "error", str(error) if error is not None else (raw_fields or "scan error")
    return "ok", None


def parse_scan_log_status(
    log_path: str | Path | None = None,
    *,
    max_lines: int = _DEFAULT_LOG_TAIL_LINES,
) -> ScanLogStatus:
    """Parse the latest scanner event from the structured log tail."""
    path = Path(log_path) if log_path is not None else config.LOG_PATH
    if not path.exists():
        return ScanLogStatus(
            timestamp=None,
            level=None,
            event=None,
            status="unavailable",
            detail=f"log file not found: {path}",
        )
    if max_lines <= 0:
        raise ValueError("max_lines must be positive")

    try:
        with path.open("rb") as handle:
            handle.seek(0, 2)
            file_size = handle.tell()
            start = max(0, file_size - _LOG_TAIL_BYTES)
            if start > 0:
                handle.seek(start - 1)
                preceding_byte = handle.read(1)
                handle.seek(start)
                raw_tail = handle.read(_LOG_TAIL_BYTES)
                if preceding_byte != b"\n":
                    newline_index = raw_tail.find(b"\n")
                    raw_tail = (
                        raw_tail[newline_index + 1 :]
                        if newline_index != -1
                        else b""
                    )
            else:
                handle.seek(0)
                raw_tail = handle.read(_LOG_TAIL_BYTES)
    except OSError as exc:
        return ScanLogStatus(
            timestamp=None,
            level=None,
            event=None,
            status="unavailable",
            detail=f"log read failed: {exc}",
        )

    lines = raw_tail.decode("utf-8", errors="replace").splitlines()
    tail = lines[-max_lines:]

    for line in reversed(tail):
        match = _LOG_LINE_RE.match(line.strip())
        if match is None:
            continue
        event = match.group("event")
        if event not in _SCAN_LOG_EVENTS:
            continue
        raw_fields = match.group("fields")
        fields = _parse_log_fields(raw_fields)
        if event == "command_lock_busy":
            command = fields.get("command")
            if command is not None and command != "scan":
                continue
        level = match.group("level")
        status, detail = _scan_status_for_event(event, level, fields, raw_fields)
        return ScanLogStatus(
            timestamp=match.group("timestamp"),
            level=level,
            event=event,
            status=status,
            detail=detail,
        )

    return ScanLogStatus(
        timestamp=None,
        level=None,
        event=None,
        status="unavailable",
        detail="no scanner events found in log",
    )


# --------------------------------------------------------------------------
# Pure query / preparation functions
# --------------------------------------------------------------------------


def query_kpis(
    conn: sqlite3.Connection,
    report: CalibrationReport | None = None,
    scan_status: ScanLogStatus | None = None,
) -> KpiStats:
    """Compute the top KPI strip from SQLite plus the calibration report."""
    _ensure_rows(conn)
    if report is None:
        report = compute_report(conn)
    active_row = conn.execute(
        """
        SELECT COUNT(*) AS n
        FROM markets m
        WHERE EXISTS (SELECT 1 FROM brackets b WHERE b.market_id = m.id)
          AND EXISTS (
              SELECT 1
              FROM brackets b
              WHERE b.market_id = m.id
                AND NOT EXISTS (
                    SELECT 1 FROM settlements s WHERE s.bracket_id = b.id
                )
          )
        """
    ).fetchone()
    active_markets = int(active_row["n"]) if active_row is not None else 0

    total_scan_rows = int(
        conn.execute("SELECT COUNT(*) AS n FROM scan_rows").fetchone()["n"]
    )
    open_rows = conn.execute(
        "SELECT limit_price, shares FROM paper_orders WHERE status = 'open'"
    ).fetchall()
    open_orders = len(open_rows)
    open_exposure = _ZERO
    for row in open_rows:
        price = _decimal(row["limit_price"])
        shares = _decimal(row["shares"])
        if price is not None and shares is not None:
            open_exposure += price * shares

    filled_orders = int(
        conn.execute(
            "SELECT COUNT(*) AS n FROM paper_orders WHERE status = 'filled'"
        ).fetchone()["n"]
    )
    status = scan_status or ScanLogStatus(
        timestamp=None,
        level=None,
        event=None,
        status="unavailable",
        detail=None,
    )
    return KpiStats(
        active_markets=active_markets,
        total_scan_rows=total_scan_rows,
        open_orders=open_orders,
        open_exposure_usd=open_exposure,
        filled_orders=filled_orders,
        settled_net_pnl_usd=report.paper.realized_net_pnl,
        roi_pct=report.paper.roi_pct,
        latest_scan_timestamp=status.timestamp,
        latest_scan_status=status.status,
        latest_scan_event=status.event,
    )


def query_city_days(conn: sqlite3.Connection) -> tuple[CityDayOption, ...]:
    """List distinct selectable city-day markets, newest first."""
    _ensure_rows(conn)
    rows = conn.execute(
        """
        SELECT MAX(id) AS market_id, city, icao, target_date_local
        FROM markets
        GROUP BY city, icao, target_date_local
        ORDER BY target_date_local DESC, city, icao
        """
    ).fetchall()
    return tuple(
        CityDayOption(
            city=row["city"],
            icao=row["icao"],
            target_date_local=row["target_date_local"],
            market_id=int(row["market_id"]),
        )
        for row in rows
    )


def query_bracket_ladder(
    conn: sqlite3.Connection,
    city: str,
    icao: str,
    target_date_local: str,
) -> BracketLadderData | None:
    """Build the latest-scan bracket ladder for one city-day market."""
    _ensure_rows(conn)
    market = conn.execute(
        """
        SELECT id, city, icao, target_date_local, unit
        FROM markets
        WHERE city = ? AND icao = ? AND target_date_local = ?
        ORDER BY id DESC
        LIMIT 1
        """,
        (city, icao, target_date_local),
    ).fetchone()
    if market is None:
        return None
    market_id = int(market["id"])

    scan = conn.execute(
        """
        SELECT id, scan_bucket, scanned_at
        FROM scans
        WHERE market_id = ?
        ORDER BY scan_bucket DESC, scanned_at DESC, id DESC
        LIMIT 1
        """,
        (market_id,),
    ).fetchone()
    scan_id = int(scan["id"]) if scan is not None else None
    scan_bucket = scan["scan_bucket"] if scan is not None else None
    scanned_at = scan["scanned_at"] if scan is not None else None

    forecast_row = None
    if scan_id is not None:
        forecast_row = conn.execute(
            """
            SELECT mu, sigma_final, sigma_ens, n_ecmwf, n_gfs, fetched_at
            FROM forecast_runs
            WHERE scan_id = ?
            ORDER BY fetched_at DESC, id DESC
            LIMIT 1
            """,
            (scan_id,),
        ).fetchone()
    if forecast_row is None:
        forecast = ForecastSummary(
            mu=None,
            sigma_final=None,
            sigma_ens=None,
            n_ecmwf=0,
            n_gfs=0,
            n_members=0,
            fetched_at=None,
        )
    else:
        n_ecmwf = int(forecast_row["n_ecmwf"])
        n_gfs = int(forecast_row["n_gfs"])
        forecast = ForecastSummary(
            mu=float(forecast_row["mu"]),
            sigma_final=float(forecast_row["sigma_final"]),
            sigma_ens=float(forecast_row["sigma_ens"]),
            n_ecmwf=n_ecmwf,
            n_gfs=n_gfs,
            n_members=n_ecmwf + n_gfs,
            fetched_at=forecast_row["fetched_at"],
        )

    bracket_rows = conn.execute(
        """
        SELECT b.id AS bracket_id, b.label, b.low, b.high, b.kind,
               sr.p_model, sr.best_bid, sr.best_ask, sr.mid, sr.tick_size,
               sr.qualifies, sr.reason_rejected,
               po.limit_price AS order_limit_price
        FROM brackets b
        LEFT JOIN scan_rows sr
          ON sr.bracket_id = b.id AND sr.scan_id = ?
        LEFT JOIN paper_orders po
          ON po.id = (
              SELECT MIN(po2.id)
              FROM paper_orders po2
              WHERE po2.scan_row_id = sr.id
          )
        WHERE b.market_id = ?
        ORDER BY
          CASE b.kind WHEN 'lower' THEN 0 WHEN 'closed' THEN 1 ELSE 2 END,
          b.low IS NULL, b.low, b.high, b.id
        """,
        (scan_id, market_id),
    ).fetchall()

    rows: list[BracketLadderRow] = []
    for row in bracket_rows:
        p_model = None if row["p_model"] is None else float(row["p_model"])
        best_bid = _decimal(row["best_bid"])
        best_ask = _decimal(row["best_ask"])
        mid = _decimal(row["mid"])
        tick_size = _decimal(row["tick_size"]) or DEFAULT_TICK_SIZE
        order_limit = _decimal(row["order_limit_price"])
        if order_limit is not None:
            bid = order_limit
        elif best_bid is not None and best_ask is not None:
            bid = maker_bid(best_bid, best_ask, tick_size)
        else:
            bid = None
        market_implied = mid if mid is not None else best_bid
        edge = (
            Decimal(str(p_model)) - bid
            if p_model is not None and bid is not None
            else None
        )
        rows.append(
            BracketLadderRow(
                bracket_id=int(row["bracket_id"]),
                label=row["label"],
                low=row["low"],
                high=row["high"],
                kind=row["kind"],
                p_model=p_model,
                market_implied_prob=market_implied,
                maker_bid=bid,
                best_bid=best_bid,
                best_ask=best_ask,
                mid=mid,
                edge=edge,
                qualifies=bool(row["qualifies"]),
                reason_rejected=row["reason_rejected"],
            )
        )

    return BracketLadderData(
        market_id=market_id,
        city=market["city"],
        icao=market["icao"],
        target_date_local=market["target_date_local"],
        unit=market["unit"],
        scan_id=scan_id,
        scan_bucket=scan_bucket,
        scanned_at=scanned_at,
        forecast=forecast,
        rows=tuple(rows),
    )


def prepare_bracket_chart(ladder: BracketLadderData) -> BracketChartData:
    """Convert a bracket ladder into ordered grouped-bar series."""
    return BracketChartData(
        labels=tuple(row.label for row in ladder.rows),
        p_model=tuple(row.p_model for row in ladder.rows),
        market_implied=tuple(
            None
            if row.market_implied_prob is None
            else float(row.market_implied_prob)
            for row in ladder.rows
        ),
    )


def prepare_ladder_table(ladder: BracketLadderData) -> list[dict[str, Any]]:
    """Render-ready latest-scan table rows for the bracket ladder."""
    table: list[dict[str, Any]] = []
    for row in ladder.rows:
        table.append(
            {
                "label": row.label,
                "p_model": row.p_model,
                "maker_bid": None if row.maker_bid is None else float(row.maker_bid),
                "best_bid": None if row.best_bid is None else float(row.best_bid),
                "best_ask": None if row.best_ask is None else float(row.best_ask),
                "edge": None if row.edge is None else float(row.edge),
                "reason_rejected": row.reason_rejected,
            }
        )
    return table


def query_paper_orders(
    conn: sqlite3.Connection,
    statuses: Sequence[str] | None = None,
) -> tuple[PaperOrderRow, ...]:
    """Join paper orders to markets, latest scan pricing, and settlements."""
    _ensure_rows(conn)
    params: list[Any] = []
    where = ""
    if statuses is not None:
        status_list = tuple(statuses)
        if not status_list:
            return ()
        placeholders = ", ".join("?" for _ in status_list)
        where = f"WHERE po.status IN ({placeholders})"
        params.extend(status_list)

    rows = conn.execute(
        f"""
        SELECT po.id AS order_id, po.limit_price, po.shares, po.status,
               po.created_at, po.filled_at, po.fill_basis,
               m.city, m.icao, m.target_date_local, m.unit,
               b.label, sr.p_model, s.outcome,
               wb.label AS winning_bracket,
               COALESCE(
                   ws.observed_high,
                   (
                       SELECT MAX(s3.observed_high)
                       FROM brackets b3
                       JOIN settlements s3 ON s3.bracket_id = b3.id
                       WHERE b3.market_id = m.id
                         AND s3.observed_high IS NOT NULL
                   )
               ) AS observed_high
        FROM paper_orders po
        JOIN scan_rows sr ON sr.id = po.scan_row_id
        JOIN scans sc ON sc.id = sr.scan_id
        JOIN markets m ON m.id = sc.market_id
        JOIN brackets b ON b.id = sr.bracket_id
        LEFT JOIN settlements s ON s.bracket_id = b.id
        LEFT JOIN brackets wb ON wb.id = (
            SELECT b2.id
            FROM brackets b2
            JOIN settlements s2 ON s2.bracket_id = b2.id
            WHERE b2.market_id = m.id AND s2.outcome = 'yes'
            ORDER BY b2.id
            LIMIT 1
        )
        LEFT JOIN settlements ws ON ws.bracket_id = wb.id
        {where}
        ORDER BY po.created_at DESC, po.id DESC
        """,
        params,
    ).fetchall()

    result: list[PaperOrderRow] = []
    for row in rows:
        limit_price = _decimal(row["limit_price"])
        shares = _decimal(row["shares"])
        assert limit_price is not None and shares is not None
        cost = limit_price * shares
        p_model = None if row["p_model"] is None else float(row["p_model"])
        edge = (
            Decimal(str(p_model)) - limit_price
            if p_model is not None
            else None
        )
        outcome = row["outcome"]
        observed_high = (
            None if row["observed_high"] is None else float(row["observed_high"])
        )
        realized: Decimal | None = None
        if row["status"] == "filled" and outcome is not None:
            realized = shares - cost if outcome == "yes" else -cost
        result.append(
            PaperOrderRow(
                order_id=int(row["order_id"]),
                city=row["city"],
                icao=row["icao"],
                target_date_local=row["target_date_local"],
                label=row["label"],
                limit_price=limit_price,
                shares=shares,
                cost_usd=cost,
                p_model=p_model,
                edge=edge,
                status=row["status"],
                fill_basis=row["fill_basis"],
                created_at=row["created_at"],
                filled_at=row["filled_at"],
                outcome=outcome,
                realized_pnl_usd=realized,
                unit=row["unit"],
                winning_bracket=row["winning_bracket"],
                observed_high=observed_high,
            )
        )
    return tuple(result)


def filter_orders(
    orders: Sequence[PaperOrderRow],
    statuses: Sequence[str],
) -> tuple[PaperOrderRow, ...]:
    """In-memory status filter used by the Streamlit order table."""
    allowed = set(statuses)
    return tuple(order for order in orders if order.status in allowed)


def _order_result(outcome: str | None) -> str:
    if outcome == "yes":
        return "WON"
    if outcome == "no":
        return "LOST"
    return "PENDING"


def _format_observed_high(observed_high: float | None, unit: str) -> str:
    if observed_high is None:
        return "Pending"
    return f"{observed_high:.1f}°{unit}"


def prepare_orders_table(orders: Sequence[PaperOrderRow]) -> list[dict[str, Any]]:
    """Render-ready paper orders and settlements table rows."""
    table: list[dict[str, Any]] = []
    for order in orders:
        table.append(
            {
                "city": order.city,
                "target_date_local": order.target_date_local,
                "Bet": f"YES on {order.label}",
                "status": order.status,
                "limit_price": float(order.limit_price),
                "shares": float(order.shares),
                "cost_usd": float(order.cost_usd),
                "Result": _order_result(order.outcome),
                "Winning Bracket": order.winning_bracket or "Pending",
                "Observed High": _format_observed_high(
                    order.observed_high, order.unit
                ),
                "p_model": order.p_model,
                "edge": None if order.edge is None else float(order.edge),
                "fill_basis": order.fill_basis,
                "realized_pnl_usd": (
                    None
                    if order.realized_pnl_usd is None
                    else float(order.realized_pnl_usd)
                ),
            }
        )
    return table


def prepare_reliability_curve(report: CalibrationReport) -> ReliabilityCurveData:
    """Extract populated reliability bins for the calibration curve."""
    points = tuple(
        ReliabilityPoint(
            bin_label=bin_row.label,
            count=bin_row.count,
            mean_p_model=bin_row.mean_p_model,
            mean_p_market=bin_row.mean_p_market,
            realized_frequency=bin_row.realized_frequency,
        )
        for bin_row in report.scores.reliability
        if bin_row.count > 0
        and bin_row.mean_p_model is not None
        and bin_row.realized_frequency is not None
    )
    return ReliabilityCurveData(points=points)


def prepare_edge_buckets(report: CalibrationReport) -> tuple[EdgeBucketPoint, ...]:
    """Extract populated edge buckets for the realization chart."""
    return tuple(
        EdgeBucketPoint(
            label=bucket.label,
            count=bucket.count,
            wins=bucket.wins,
            mean_claimed_edge=bucket.mean_claimed_edge,
            mean_limit_price=bucket.mean_limit_price,
            realized_win_rate=bucket.realized_win_rate,
            realized_edge=bucket.realized_edge,
        )
        for bucket in report.edge_buckets
        if bucket.count > 0
    )


def prepare_score_summary(report: CalibrationReport) -> tuple[ScoreMetricRow, ...]:
    """Build Brier/log-loss delta rows with 95% bootstrap CIs and gates."""
    scores = report.scores
    bootstrap = report.bootstrap
    return (
        ScoreMetricRow(
            metric="Brier score",
            model=scores.brier_model,
            market=scores.brier_market,
            improvement=scores.brier_improvement,
            ci_95=bootstrap.brier_improvement_ci,
            gate_passed=bootstrap.brier_gate_passed,
        ),
        ScoreMetricRow(
            metric="Log loss",
            model=scores.log_loss_model,
            market=scores.log_loss_market,
            improvement=scores.log_loss_improvement,
            ci_95=bootstrap.log_loss_improvement_ci,
            gate_passed=bootstrap.log_loss_gate_passed,
        ),
    )


# --------------------------------------------------------------------------
# Load orchestration
# --------------------------------------------------------------------------


def build_dashboard_data(
    conn: sqlite3.Connection,
    *,
    db_path: str | Path = ":memory:",
    log_path: str | Path | None = None,
    seed: int = 42,
    bootstrap_iterations: int = 1000,
) -> DashboardData:
    """Assemble the complete dashboard snapshot from an open connection."""
    scan_status = parse_scan_log_status(log_path)
    if not _has_schema(conn):
        return empty_dashboard_data(
            db_path,
            log_path=log_path,
            seed=seed,
            bootstrap_iterations=bootstrap_iterations,
            error_message="Database schema is not initialized.",
            scan_status=scan_status,
        )
    calibration = compute_report(
        conn, seed=seed, bootstrap_iterations=bootstrap_iterations
    )
    return DashboardData(
        db_path=str(db_path),
        kpis=query_kpis(conn, calibration, scan_status),
        city_days=query_city_days(conn),
        orders=query_paper_orders(conn),
        calibration=calibration,
        scan_status=scan_status,
        error_message=None,
    )


def load_dashboard_data(
    db_path: str | Path,
    *,
    log_path: str | Path | None = None,
    seed: int = 42,
    bootstrap_iterations: int = 1000,
) -> DashboardData:
    """Open ``db_path`` read-only and load a complete dashboard snapshot."""
    path = Path(db_path).expanduser()
    scan_status = parse_scan_log_status(log_path)
    if not path.exists():
        return empty_dashboard_data(
            path,
            log_path=log_path,
            seed=seed,
            bootstrap_iterations=bootstrap_iterations,
            error_message=f"Database not found: {path}",
            scan_status=scan_status,
        )
    try:
        conn = connect_readonly(path)
    except sqlite3.Error as exc:
        return empty_dashboard_data(
            path,
            log_path=log_path,
            seed=seed,
            bootstrap_iterations=bootstrap_iterations,
            error_message=f"Unable to open database read-only: {exc}",
            scan_status=scan_status,
        )
    try:
        return build_dashboard_data(
            conn,
            db_path=path,
            log_path=log_path,
            seed=seed,
            bootstrap_iterations=bootstrap_iterations,
        )
    except sqlite3.Error as exc:
        return empty_dashboard_data(
            path,
            log_path=log_path,
            seed=seed,
            bootstrap_iterations=bootstrap_iterations,
            error_message=f"Database query failed: {exc}",
            scan_status=scan_status,
        )
    finally:
        conn.close()


def load_bracket_ladder(
    db_path: str | Path,
    city: str,
    icao: str,
    target_date_local: str,
) -> BracketLadderData | None:
    """Read one bracket ladder with a fresh read-only connection."""
    path = Path(db_path).expanduser()
    if not path.exists():
        return None
    try:
        conn = connect_readonly(path)
    except sqlite3.Error:
        return None
    try:
        if not _has_schema(conn):
            return None
        return query_bracket_ladder(conn, city, icao, target_date_local)
    except sqlite3.Error:
        return None
    finally:
        conn.close()


# --------------------------------------------------------------------------
# Streamlit rendering (optional dependencies imported lazily)
# --------------------------------------------------------------------------


def _fmt_num(value: float | None, digits: int = 4) -> str:
    return "n/a" if value is None else f"{value:.{digits}f}"


def _fmt_signed(value: float | None, digits: int = 4) -> str:
    return "n/a" if value is None else f"{value:+.{digits}f}"


def _fmt_ci(ci: tuple[float, float] | None) -> str:
    if ci is None:
        return "95% CI: n/a"
    return f"95% CI: [{ci[0]:+.4f}, {ci[1]:+.4f}]"


def _fmt_usd(value: Decimal) -> str:
    return f"-${-value:.2f}" if value < _ZERO else f"${value:.2f}"


def _fmt_pct(value: Decimal) -> str:
    return f"{value:.2f}%"


def resolve_refresh_interval(enabled: bool, interval_label: str) -> int | None:
    """Map sidebar auto-refresh controls to a fragment interval in seconds."""
    if not enabled:
        return None
    try:
        return _REFRESH_INTERVAL_SECONDS[interval_label]
    except KeyError as exc:
        raise ValueError(f"Unsupported refresh interval: {interval_label!r}") from exc


def render_dashboard() -> None:
    """Render the full Streamlit dashboard (requires dashboard extra)."""
    try:
        import plotly.graph_objects as go
        import streamlit as st
    except ImportError as exc:  # pragma: no cover - optional extra
        raise RuntimeError(
            "Dashboard dependencies are not installed. "
            "Install with: pip install -e '.[dashboard]'"
        ) from exc

    st.set_page_config(
        page_title="Weather-Edge Dashboard",
        page_icon="🌤️",
        layout="wide",
    )

    st.sidebar.title("Weather-Edge")
    st.sidebar.caption("Read-only paper-trading research dashboard")
    db_path_input = st.sidebar.text_input(
        "Database path",
        value="data/wedge.db",
        help="SQLite file opened in strict read-only URI mode",
        key="db_path_input",
    )
    refresh = st.sidebar.button(
        "Refresh data",
        use_container_width=True,
        key="refresh_data_button",
    )
    auto_refresh = st.sidebar.toggle(
        "Auto-refresh",
        value=True,
        key="auto_refresh_toggle",
    )
    refresh_interval_label = st.sidebar.selectbox(
        "Refresh interval",
        options=list(REFRESH_INTERVAL_OPTIONS),
        index=1,
        key="refresh_interval_select",
    )
    last_updated_slot = st.sidebar.empty()
    st.sidebar.caption(f"Log: {config.LOG_PATH}")

    if refresh:
        st.toast("Refreshed data from disk")

    run_every = resolve_refresh_interval(auto_refresh, refresh_interval_label)

    @st.fragment(run_every=run_every)
    def render_live_body() -> None:
        with st.spinner("Loading read-only snapshot..."):
            data = load_dashboard_data(db_path_input)

        last_updated_slot.caption(
            f"Last updated: {datetime.now().strftime('%H:%M:%S')}"
        )
        if data.error_message:
            st.warning(data.error_message)

        st.title("Weather-Edge Paper Trading Dashboard")
        st.caption(
            f"Read-only snapshot · DB: `{data.db_path}` · "
            "trader and scanner never share write locks"
        )

        # ------------------------------------------------------------------
        # 1. Top KPI strip & exposure
        # ------------------------------------------------------------------
        st.subheader("Top KPI Strip & Exposure")
        kpis = data.kpis
        row1 = st.columns(4)
        row1[0].metric("Active markets", f"{kpis.active_markets:,}")
        row1[1].metric("Total scan rows", f"{kpis.total_scan_rows:,}")
        row1[2].metric("Open orders", f"{kpis.open_orders:,}")
        row1[3].metric("Open exposure", _fmt_usd(kpis.open_exposure_usd))

        row2 = st.columns(4)
        row2[0].metric("Filled orders", f"{kpis.filled_orders:,}")
        row2[1].metric("Settled net P&L", _fmt_usd(kpis.settled_net_pnl_usd))
        row2[2].metric("ROI", _fmt_pct(kpis.roi_pct))
        scan = data.scan_status
        row2[3].metric(
            "Latest scan status",
            scan.label if scan.timestamp is not None else "N/A",
            (
                f"{scan.timestamp} · {scan.event or scan.status}"
                if scan.timestamp is not None
                else (scan.detail or "no scan log entry")
            ),
        )

        # ------------------------------------------------------------------
        # 2. City-Day Bracket Ladder
        # ------------------------------------------------------------------
        st.subheader("City-Day Bracket Ladder")
        if not data.city_days:
            st.info("No city-day markets are available yet.")
        else:
            selected = st.selectbox(
                "Select city-day market",
                options=list(data.city_days),
                format_func=lambda option: option.label,
                key="city_day_select",
            )
            ladder = load_bracket_ladder(
                data.db_path,
                selected.city,
                selected.icao,
                selected.target_date_local,
            )
            if ladder is None:
                st.info("No bracket ladder data found for the selected market.")
            else:
                forecast = ladder.forecast
                fcols = st.columns(4)
                fcols[0].metric("mu", _fmt_num(forecast.mu, 2))
                fcols[1].metric("sigma_final", _fmt_num(forecast.sigma_final, 3))
                fcols[2].metric("n_members", f"{forecast.n_members:,}")
                fcols[3].metric("Latest scan bucket", ladder.scan_bucket or "n/a")

                chart = prepare_bracket_chart(ladder)
                if ladder.rows and any(
                    value is not None
                    for value in (*chart.p_model, *chart.market_implied)
                ):
                    fig = go.Figure(
                        data=[
                            go.Bar(
                                name="P(model)",
                                x=list(chart.labels),
                                y=list(chart.p_model),
                            ),
                            go.Bar(
                                name="Market implied",
                                x=list(chart.labels),
                                y=list(chart.market_implied),
                            ),
                        ]
                    )
                    fig.update_layout(
                        title=f"{ladder.city} ({ladder.icao}) · {ladder.target_date_local} ({ladder.unit})",
                        barmode="group",
                        xaxis_title="Bracket",
                        yaxis_title="Probability",
                        yaxis=dict(range=[0, 1]),
                        legend=dict(orientation="h"),
                        margin=dict(t=60, b=80),
                    )
                    st.plotly_chart(fig, use_container_width=True)
                else:
                    st.info("No forecast or order-book probabilities are stored for this scan.")

                st.caption("Latest scan bracket evaluation")
                st.dataframe(
                    prepare_ladder_table(ladder),
                    use_container_width=True,
                    hide_index=True,
                )

        # ------------------------------------------------------------------
        # 3. Paper Orders & Settlements
        # ------------------------------------------------------------------
        st.subheader("Paper Orders & Settlements")
        available_statuses = sorted(
            {"open", "filled", "unfilled"} | {order.status for order in data.orders}
        )
        selected_statuses = st.multiselect(
            "Order status filter",
            options=available_statuses,
            default=[status for status in available_statuses if status != "cancelled"],
            key="order_status_filter",
        )
        filtered_orders = filter_orders(data.orders, selected_statuses)
        if not filtered_orders:
            st.info("No paper orders match the selected status filter.")
        else:
            st.dataframe(
                prepare_orders_table(filtered_orders),
                use_container_width=True,
                hide_index=True,
            )

        # ------------------------------------------------------------------
        # 4. Calibration & Accuracy Scorecard
        # ------------------------------------------------------------------
        st.subheader("Calibration & Accuracy Scorecard")
        calibration = data.calibration
        if calibration.settled_markets == 0:
            st.info(
                "No settled markets yet — waiting for settlement data. "
                "Reliability, scoring deltas, and edge-bucket realization will "
                "appear once markets are fully settled."
            )
        else:
            score_cols = st.columns(2)
            for col, row in zip(score_cols, prepare_score_summary(calibration)):
                col.metric(
                    f"{row.metric} delta (market − model)",
                    _fmt_signed(row.improvement),
                    (
                        f"{_fmt_ci(row.ci_95)} · gate "
                        f"{'PASS' if row.gate_passed else 'FAIL'}"
                    ),
                )
                col.caption(
                    f"model={_fmt_num(row.model)} · market={_fmt_num(row.market)}"
                )

            reliability = prepare_reliability_curve(calibration)
            if not reliability.points:
                st.info("No graded scan rows are available for a reliability curve yet.")
            else:
                rel_fig = go.Figure()
                rel_fig.add_trace(
                    go.Scatter(
                        x=list(reliability.mean_p_model),
                        y=list(reliability.realized_frequency),
                        mode="lines+markers",
                        text=[point.bin_label for point in reliability.points],
                        textposition="top center",
                        name="Model reliability",
                    )
                )
                rel_fig.add_trace(
                    go.Scatter(
                        x=[0.0, 1.0],
                        y=[0.0, 1.0],
                        mode="lines",
                        line=dict(dash="dash"),
                        name="Perfect calibration (y = x)",
                    )
                )
                rel_fig.update_layout(
                    title="Reliability curve",
                    xaxis_title="Mean P(model)",
                    yaxis_title="Realized frequency",
                    xaxis=dict(range=[0, 1]),
                    yaxis=dict(range=[0, 1]),
                    legend=dict(orientation="h"),
                )
                st.plotly_chart(rel_fig, use_container_width=True)

            edge_points = prepare_edge_buckets(calibration)
            if not edge_points:
                st.info("No filled settled orders are available for edge-bucket realization.")
            else:
                edge_fig = go.Figure(
                    data=[
                        go.Bar(
                            name="Mean claimed edge",
                            x=[point.label for point in edge_points],
                            y=[point.mean_claimed_edge_pct for point in edge_points],
                        ),
                        go.Bar(
                            name="Realized edge",
                            x=[point.label for point in edge_points],
                            y=[point.realized_edge_pct for point in edge_points],
                        ),
                    ]
                )
                edge_fig.update_layout(
                    title="Edge-bucket realization (% of notional)",
                    barmode="group",
                    xaxis_title="Claimed edge bucket",
                    yaxis_title="Edge (%)",
                    legend=dict(orientation="h"),
                )
                st.plotly_chart(edge_fig, use_container_width=True)
                st.dataframe(
                    [
                        {
                            "bucket": point.label,
                            "count": point.count,
                            "wins": point.wins,
                            "mean_claimed_edge_pct": point.mean_claimed_edge_pct,
                            "realized_win_rate_pct": point.realized_win_rate_pct,
                            "realized_edge_pct": point.realized_edge_pct,
                        }
                        for point in edge_points
                    ],
                    use_container_width=True,
                    hide_index=True,
                )

    render_live_body()


def main() -> None:
    render_dashboard()


if __name__ == "__main__":
    main()
