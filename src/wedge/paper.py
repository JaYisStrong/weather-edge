"""End-to-end scan loop and conservative paper-order fill simulation.

High-level flow per scan bucket
-------------------------------
1. Fetch active weather events from Gamma and ingest markets/brackets
   idempotently. Events that fail resolution verification are logged and
   skipped before any forecast or order-book work.
2. Fetch each active station's 3-day ensemble payload at most once per scan
   and parse each market's ``target_date_local`` from that cached payload,
   run the probability model, and persist one ``forecast_runs`` row per
   market. For same-day markets only, fetch recent METAR observations at most
   once per station per scan, compute the station-native running observed
   high from routine ``METAR`` reports only (excluding ``SPECI``), and
   truncate impossible brackets before logging.
3. Prefetch the live CLOB books for all target brackets concurrently, then
   process markets and brackets sequentially on the main thread:
   * use the prefetched CLOB book,
   * update existing ``open`` paper orders (conservative fill first, then
     expiration to ``unfilled`` if the station-local target date has passed or
     the market is closed),
   * evaluate qualification with current city-day and daily exposure plus a
     duplicate-bracket guard,
   * log a ``scan_rows`` row for **every** bracket, and insert an ``open``
     ``paper_orders`` row only for qualifiers.
4. If a market already has ``scan_rows`` in the current ``scan_bucket`` the
   market is skipped cleanly so repeated scans in the same bucket are
   completely idempotent (no extra forecasts, book calls, rows, or orders).

Paper trading only: no wallet keys, no signed CLOB requests, no live orders.
"""

from __future__ import annotations

import concurrent.futures
import json
import logging
import sqlite3
import time as time_module
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import httpx

from wedge.clob import ClobFetchError, ClobParseError, OrderBook, fetch_book
from wedge.config import (
    HTTP_BACKOFF_BASE_SECONDS,
    HTTP_MAX_RETRIES,
    HTTP_TIMEOUT_SECONDS,
    MAX_CITY_DAY_EXPOSURE_USD,
    MAX_DAILY_EXPOSURE_USD,
)
from wedge.db import (
    Bracket,
    Market,
    PaperOrder,
    get_market,
    get_or_create_scan,
    get_scan,
    insert_forecast_run,
    insert_paper_order,
    insert_scan_row,
    list_brackets,
    list_forecast_runs,
    list_scan_rows,
    to_utc_iso,
    update_paper_order_fill,
)
from wedge.forecast import ForecastClient, ForecastFetchError, ForecastParseError
from wedge.gamma import (
    EventSpec,
    GammaFetchError,
    GammaParseError,
    UnsupportedEventError,
    fetch_events,
    ingest_event,
    parse_event,
)
from wedge.metar import fetch_observations, running_high_from_observations
from wedge.pricing import BracketDecision, evaluate_bracket
from wedge.probability import (
    GaussianModelV1,
    ProbabilityModel,
    truncate_probabilities_for_running_max,
)
from wedge.rules import ParsedBracket
from wedge.runtime import (
    coerce_utc_datetime as _coerce_utc_datetime,
    log_struct as _log_struct,
    metar_hours_needed,
)
from wedge.stations import STATIONS, Station

logger = logging.getLogger("wedge.paper")

DEFAULT_SCAN_INTERVAL_MINUTES = 30
COLLAPSED_ASK_THRESHOLD = Decimal("0.03")
_ZERO = Decimal("0")


@dataclass(frozen=True, slots=True)
class ScanSummary:
    """Counters describing one ``run_scan`` execution.

    ``fills_updated`` counts existing open paper orders whose state was updated
    by the fill simulation (filled or expired); ``orders_filled`` and
    ``orders_expired`` provide the breakdown.
    """

    scan_bucket: str
    scanned_at: str
    markets_seen: int = 0
    markets_scanned: int = 0
    markets_skipped_resolution: int = 0
    markets_skipped_idempotent: int = 0
    markets_failed: int = 0
    brackets_logged: int = 0
    brackets_qualified: int = 0
    fills_updated: int = 0
    orders_filled: int = 0
    orders_expired: int = 0
    new_orders_placed: int = 0
    unsupported_events_skipped: int = 0


@dataclass(frozen=True, slots=True)
class _PendingMarket:
    market: Market
    station: Station
    brackets: tuple[Bracket, ...]
    logged_bracket_ids: frozenset[int]
    scan_id: int


@dataclass(frozen=True, slots=True)
class _PreparedMarket:
    pending: _PendingMarket
    model_probabilities: tuple[Any, ...]


# --------------------------------------------------------------------------
# Time / bucket helpers
# --------------------------------------------------------------------------


def floor_scan_bucket(
    now: datetime | str | None = None,
    interval_minutes: int = DEFAULT_SCAN_INTERVAL_MINUTES,
) -> str:
    """Floor aware ``now`` (converted to UTC) to the scan interval boundary.

    Returns the UTC ISO-8601 ``YYYY-MM-DDTHH:MM:SSZ`` bucket timestamp.
    """
    if (
        isinstance(interval_minutes, bool)
        or not isinstance(interval_minutes, int)
        or interval_minutes <= 0
    ):
        raise ValueError(f"interval_minutes must be a positive int, got {interval_minutes!r}")
    dt = _coerce_utc_datetime(now)
    day_start = dt.replace(hour=0, minute=0, second=0, microsecond=0)
    elapsed_seconds = int((dt - day_start).total_seconds())
    interval_seconds = interval_minutes * 60
    floored_seconds = elapsed_seconds - (elapsed_seconds % interval_seconds)
    bucket_dt = day_start + timedelta(seconds=floored_seconds)
    return bucket_dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _target_date_passed(now_dt: datetime, station: Station, target_date_local: str) -> bool:
    target = date.fromisoformat(target_date_local)
    local_today = now_dt.astimezone(station.zone).date()
    return local_today > target


def _same_day_metar_hours(now_dt: datetime, station: Station) -> int:
    """Choose enough recent METAR hours to cover the station's current local day."""
    local_today = now_dt.astimezone(station.zone).date()
    return metar_hours_needed(station, local_today, now_dt)


def _resolve_running_max(
    conn: sqlite3.Connection,
    *,
    station: Station,
    target_date_local: str,
    now_dt: datetime,
    transport: httpx.BaseTransport | None,
    timeout: float,
    max_retries: int,
    backoff_base: float,
    sleep: Callable[[float], None],
    cache: dict[str, int | None],
    log: logging.Logger,
) -> int | None:
    """Fetch once per station/scan and compute the station-native running high."""
    if station.icao in cache:
        return cache[station.icao]
    try:
        observations = fetch_observations(
            conn,
            station.icao,
            hours=_same_day_metar_hours(now_dt, station),
            timeout=timeout,
            max_retries=max_retries,
            backoff_base=backoff_base,
            transport=transport,
            sleep=sleep,
            now=now_dt,
            log=log,
        )
        running_max = running_high_from_observations(
            observations, station, target_date_local
        )
    except Exception as exc:  # noqa: BLE001 - METAR is best-effort for scans
        running_max = None
        _log_struct(
            log,
            logging.WARNING,
            "scan_running_max_fallback",
            station=station.icao,
            target_date_local=target_date_local,
            reason="metar_fetch_failed",
            error=f"{type(exc).__name__}: {exc}",
        )
    else:
        if running_max is None:
            _log_struct(
                log,
                logging.INFO,
                "scan_running_max_fallback",
                station=station.icao,
                target_date_local=target_date_local,
                reason="no_same_day_observations",
            )
    cache[station.icao] = running_max
    return running_max


# --------------------------------------------------------------------------
# Raw-event closed-market tracking
# --------------------------------------------------------------------------


def _collect_closed_markets(
    raw_events: list[dict[str, Any]],
) -> tuple[set[str], set[str]]:
    """Return ``(closed_event_ids, closed_token_ids)`` from raw Gamma events."""
    closed_events: set[str] = set()
    closed_tokens: set[str] = set()
    for raw in raw_events:
        if not isinstance(raw, dict):
            continue
        event_id = raw.get("id")
        event_id_s = "" if event_id is None else str(event_id)
        event_closed = bool(raw.get("closed"))
        if event_closed and event_id_s:
            closed_events.add(event_id_s)
        markets = raw.get("markets")
        if not isinstance(markets, list):
            continue
        for market in markets:
            if not isinstance(market, dict):
                continue
            if not (event_closed or bool(market.get("closed"))):
                continue
            raw_tokens = market.get("clobTokenIds")
            if isinstance(raw_tokens, str):
                try:
                    tokens = json.loads(raw_tokens)
                except json.JSONDecodeError:
                    tokens = []
            elif isinstance(raw_tokens, list):
                tokens = raw_tokens
            else:
                tokens = []
            if isinstance(tokens, list):
                for token in tokens:
                    if token is not None:
                        closed_tokens.add(str(token))
    return closed_events, closed_tokens


# --------------------------------------------------------------------------
# DB queries local to the scan loop
# --------------------------------------------------------------------------


def _paper_order_from_row(row: sqlite3.Row) -> PaperOrder:
    return PaperOrder(
        id=int(row["id"]),
        scan_row_id=int(row["scan_row_id"]),
        limit_price=Decimal(row["limit_price"]),
        shares=Decimal(row["shares"]),
        status=row["status"],
        created_at=row["created_at"],
        filled_at=row["filled_at"],
        fill_basis=row["fill_basis"],
    )


def _open_orders_for_bracket(conn: sqlite3.Connection, bracket_id: int) -> list[PaperOrder]:
    rows = conn.execute(
        """
        SELECT po.id, po.scan_row_id, po.limit_price, po.shares, po.status,
               po.created_at, po.filled_at, po.fill_basis
        FROM paper_orders po
        JOIN scan_rows sr ON sr.id = po.scan_row_id
        WHERE sr.bracket_id = ? AND po.status = 'open'
        ORDER BY po.id
        """,
        (bracket_id,),
    ).fetchall()
    return [_paper_order_from_row(row) for row in rows]


def _has_active_order_for_bracket(conn: sqlite3.Connection, bracket_id: int) -> bool:
    row = conn.execute(
        """
        SELECT 1
        FROM paper_orders po
        JOIN scan_rows sr ON sr.id = po.scan_row_id
        WHERE sr.bracket_id = ? AND po.status IN ('open', 'filled')
        LIMIT 1
        """,
        (bracket_id,),
    ).fetchone()
    return row is not None


def _sum_exposure(conn: sqlite3.Connection, joined_query: str, params: tuple[Any, ...]) -> Decimal:
    rows = conn.execute(joined_query, params).fetchall()
    total = _ZERO
    for row in rows:
        total += Decimal(row["limit_price"]) * Decimal(row["shares"])
    return total


def _city_day_exposure(conn: sqlite3.Connection, market_id: int) -> Decimal:
    return _sum_exposure(
        conn,
        """
        SELECT po.limit_price, po.shares
        FROM paper_orders po
        JOIN scan_rows sr ON sr.id = po.scan_row_id
        JOIN scans s ON s.id = sr.scan_id
        WHERE s.market_id = ? AND po.status IN ('open', 'filled')
        """,
        (market_id,),
    )


def _daily_exposure(conn: sqlite3.Connection, target_date_local: str) -> Decimal:
    return _sum_exposure(
        conn,
        """
        SELECT po.limit_price, po.shares
        FROM paper_orders po
        JOIN scan_rows sr ON sr.id = po.scan_row_id
        JOIN scans s ON s.id = sr.scan_id
        JOIN markets m ON m.id = s.market_id
        WHERE m.target_date_local = ? AND po.status IN ('open', 'filled')
        """,
        (target_date_local,),
    )


# --------------------------------------------------------------------------
# Existing-open-order updates
# --------------------------------------------------------------------------


def _update_open_orders_for_bracket(
    conn: sqlite3.Connection,
    bracket_id: int,
    *,
    market_id: int,
    book: OrderBook | None,
    scanned_at: str,
    expired: bool,
    log: logging.Logger,
) -> tuple[int, int]:
    """Apply conservative fill then expiration rules to open orders.

    Resting maker orders fill passively at their ``limit_price`` when a valid
    ask crosses them. A collapsed ask (``best_ask < 0.03``) never fills and is
    logged as ``fill_skipped_collapsed_ask``.

    Returns ``(filled_count, expired_count)``.
    """
    open_orders = _open_orders_for_bracket(conn, bracket_id)
    filled = 0
    expired_count = 0
    remaining: list[PaperOrder] = []
    collapsed_ask = (
        book is not None
        and book.best_ask is not None
        and book.best_ask < COLLAPSED_ASK_THRESHOLD
    )
    for order in open_orders:
        if (
            book is not None
            and book.best_ask is not None
            and book.best_ask <= order.limit_price
        ):
            if collapsed_ask:
                _log_struct(
                    log,
                    logging.WARNING,
                    "fill_skipped_collapsed_ask",
                    order_id=order.id,
                    market_id=market_id,
                    bracket_id=bracket_id,
                    best_ask=str(book.best_ask),
                    limit_price=str(order.limit_price),
                )
                remaining.append(order)
                continue
            basis = f"best_ask={book.best_ask}<=limit={order.limit_price}"
            execution_price = order.limit_price
            update_paper_order_fill(
                conn,
                order.id,
                status="filled",
                filled_at=scanned_at,
                fill_basis=basis,
            )
            filled += 1
            _log_struct(
                log,
                logging.INFO,
                "paper_order_filled",
                order_id=order.id,
                bracket_id=bracket_id,
                best_ask=str(book.best_ask),
                limit_price=str(order.limit_price),
                execution_price=str(execution_price),
                fill_basis=basis,
            )
        else:
            remaining.append(order)

    if expired:
        for order in remaining:
            update_paper_order_fill(
                conn,
                order.id,
                status="unfilled",
                filled_at=None,
                fill_basis=None,
            )
            expired_count += 1
            _log_struct(
                log,
                logging.INFO,
                "paper_order_expired",
                order_id=order.id,
                bracket_id=bracket_id,
            )
    return filled, expired_count


# --------------------------------------------------------------------------
# Main scan orchestrator
# --------------------------------------------------------------------------


def run_scan(
    conn: sqlite3.Connection,
    *,
    now: datetime | str | None = None,
    interval_minutes: int = DEFAULT_SCAN_INTERVAL_MINUTES,
    transport: httpx.BaseTransport | None = None,
    gamma_transport: httpx.BaseTransport | None = None,
    forecast_transport: httpx.BaseTransport | None = None,
    clob_transport: httpx.BaseTransport | None = None,
    metar_transport: httpx.BaseTransport | None = None,
    forecast_client: ForecastClient | None = None,
    clob_client: httpx.Client | None = None,
    model: ProbabilityModel | None = None,
    sleep: Callable[[float], None] = time_module.sleep,
    timeout: float = HTTP_TIMEOUT_SECONDS,
    max_retries: int = HTTP_MAX_RETRIES,
    backoff_base: float = HTTP_BACKOFF_BASE_SECONDS,
    max_city_day_exposure: Decimal = MAX_CITY_DAY_EXPOSURE_USD,
    max_daily_exposure: Decimal = MAX_DAILY_EXPOSURE_USD,
    log: logging.Logger = logger,
) -> ScanSummary:
    """Run one idempotent scan bucket and return a :class:`ScanSummary`.

    ``transport`` can route all HTTP sources (Gamma, Open-Meteo, CLOB, METAR)
    through a single mocked transport; explicit ``gamma_transport``,
    ``forecast_transport``, ``clob_transport``, and ``metar_transport`` override
    it per source. Caller-supplied ``forecast_client`` / ``clob_client`` are
    used as-is and not closed by this function.
    """
    now_dt = _coerce_utc_datetime(now)
    scan_bucket = floor_scan_bucket(now_dt, interval_minutes)
    scanned_at = to_utc_iso(now_dt)

    if forecast_client is None:
        ft = forecast_transport if forecast_transport is not None else transport
        forecast_client = ForecastClient(
            timeout=timeout,
            max_retries=max_retries,
            backoff_base=backoff_base,
            transport=ft,
            sleep=sleep,
            now=lambda: now_dt,
            log=log,
        )
    probability_model: ProbabilityModel = model if model is not None else GaussianModelV1()

    gt = gamma_transport if gamma_transport is not None else transport
    mt = metar_transport if metar_transport is not None else transport
    raw_events = fetch_events(
        transport=gt,
        timeout=timeout,
        max_retries=max_retries,
        backoff_base=backoff_base,
        sleep=sleep,
        log=log,
    )
    closed_event_ids, closed_token_ids = _collect_closed_markets(raw_events)

    markets_seen = 0
    markets_scanned = 0
    markets_skipped_resolution = 0
    markets_skipped_idempotent = 0
    markets_failed = 0
    brackets_logged = 0
    brackets_qualified = 0
    fills_updated = 0
    orders_filled = 0
    orders_expired = 0
    new_orders_placed = 0
    unsupported_events_skipped = 0
    running_max_cache: dict[str, int | None] = {}

    created_clob_client = False
    if clob_client is None:
        ct = clob_transport if clob_transport is not None else transport
        clob_client = httpx.Client(timeout=timeout, transport=ct)
        created_clob_client = True

    try:
        pending_markets: list[_PendingMarket] = []
        for raw_event in raw_events:
            markets_seen += 1
            if not isinstance(raw_event, dict):
                _log_struct(
                    log,
                    logging.WARNING,
                    "scan_event_skipped",
                    reason="event_not_a_dict",
                    type=type(raw_event).__name__,
                )
                continue

            try:
                spec: EventSpec = parse_event(raw_event)
            except UnsupportedEventError as exc:
                unsupported_events_skipped += 1
                _log_struct(
                    log,
                    logging.DEBUG,
                    "scan_event_skipped",
                    reason=f"{type(exc).__name__}: {exc}",
                )
                continue
            except GammaParseError as exc:
                _log_struct(
                    log,
                    logging.WARNING,
                    "scan_event_skipped",
                    reason=f"{type(exc).__name__}: {exc}",
                )
                continue

            try:
                ingest_result = ingest_event(conn, raw_event, log=log)
            except UnsupportedEventError as exc:
                unsupported_events_skipped += 1
                _log_struct(
                    log,
                    logging.DEBUG,
                    "scan_event_skipped",
                    event_id=spec.event_id,
                    reason=f"{type(exc).__name__}: {exc}",
                )
                continue
            except GammaParseError as exc:
                _log_struct(
                    log,
                    logging.WARNING,
                    "scan_event_skipped",
                    event_id=spec.event_id,
                    reason=f"{type(exc).__name__}: {exc}",
                )
                continue

            if not ingest_result.resolution_ok:
                markets_skipped_resolution += 1
                _log_struct(
                    log,
                    logging.WARNING,
                    "scan_market_skipped",
                    event_id=ingest_result.event_id,
                    icao=ingest_result.station_icao,
                    reason="resolution_not_ok",
                    resolution_reasons=list(spec.resolution_reasons),
                )
                continue

            market: Market | None = get_market(conn, ingest_result.market_id)
            if market is None:  # pragma: no cover - defensive against DB corruption
                markets_failed += 1
                _log_struct(
                    log,
                    logging.ERROR,
                    "scan_market_failed",
                    event_id=ingest_result.event_id,
                    reason="market_missing_after_ingest",
                )
                continue

            station = STATIONS.get(market.icao)
            if station is None:
                markets_failed += 1
                _log_struct(
                    log,
                    logging.ERROR,
                    "scan_market_failed",
                    event_id=market.event_id,
                    market_id=market.id,
                    reason=f"unknown_station:{market.icao}",
                )
                continue

            brackets: list[Bracket] = list_brackets(conn, market.id)
            target_date_passed = _target_date_passed(
                now_dt, station, market.target_date_local
            )
            if target_date_passed:
                market_orders_expired = 0
                for bracket in brackets:
                    filled, expired_count = _update_open_orders_for_bracket(
                        conn,
                        bracket.id,
                        market_id=market.id,
                        book=None,
                        scanned_at=scanned_at,
                        expired=True,
                        log=log,
                    )
                    fills_updated += filled + expired_count
                    orders_filled += filled
                    orders_expired += expired_count
                    market_orders_expired += expired_count
                _log_struct(
                    log,
                    logging.INFO,
                    "scan_market_expired_local_date",
                    event_id=market.event_id,
                    market_id=market.id,
                    icao=market.icao,
                    target_date_local=market.target_date_local,
                    orders_expired=market_orders_expired,
                )
                continue

            existing_scan = get_scan(
                conn, market_id=market.id, scan_bucket=scan_bucket
            )
            existing_rows = (
                list_scan_rows(conn, existing_scan.id)
                if existing_scan is not None
                else []
            )
            logged_bracket_ids = {row.bracket_id for row in existing_rows}
            if existing_scan is not None and (
                not brackets
                or all(b.id in logged_bracket_ids for b in brackets)
            ):
                markets_skipped_idempotent += 1
                _log_struct(
                    log,
                    logging.INFO,
                    "scan_market_skipped",
                    event_id=market.event_id,
                    market_id=market.id,
                    scan_bucket=scan_bucket,
                    reason="already_scanned",
                )
                continue

            scan_id = get_or_create_scan(
                conn,
                market_id=market.id,
                scan_bucket=scan_bucket,
                scanned_at=scanned_at,
            )
            markets_scanned += 1

            pending_markets.append(
                _PendingMarket(
                    market=market,
                    station=station,
                    brackets=tuple(brackets),
                    logged_bracket_ids=frozenset(logged_bracket_ids),
                    scan_id=scan_id,
                )
            )

        prepared_markets: list[_PreparedMarket] = []
        loaded_forecast_stations: set[str] = set()
        failed_forecast_stations: dict[str, ForecastFetchError] = {}
        fetch_for_date_from_cache = getattr(
            forecast_client, "fetch_for_date_from_cache", None
        )
        for pending in pending_markets:
            market = pending.market
            station = pending.station
            # One Open-Meteo 3-day payload fetch per station ICAO per scan;
            # additional target dates are parsed from the cached payload.
            try:
                if station.icao in failed_forecast_stations:
                    raise failed_forecast_stations[station.icao]
                if station.icao not in loaded_forecast_stations:
                    try:
                        forecast = forecast_client.fetch(
                            station, market.target_date_local
                        )
                    except ForecastFetchError as exc:
                        failed_forecast_stations[station.icao] = exc
                        raise
                    except (ForecastParseError, ValueError):
                        # The payload was fetched; only this target date failed
                        # to parse, so other dates may still use it.
                        loaded_forecast_stations.add(station.icao)
                        raise
                    loaded_forecast_stations.add(station.icao)
                elif callable(fetch_for_date_from_cache):
                    forecast = fetch_for_date_from_cache(
                        station, market.target_date_local
                    )
                else:
                    forecast = forecast_client.fetch(
                        station, market.target_date_local
                    )
            except (ForecastFetchError, ForecastParseError, ValueError) as exc:
                markets_failed += 1
                _log_struct(
                    log,
                    logging.ERROR,
                    "scan_market_failed",
                    event_id=market.event_id,
                    market_id=market.id,
                    stage="forecast",
                    error=f"{type(exc).__name__}: {exc}",
                )
                continue

            parsed_brackets = [
                ParsedBracket(
                    low=bracket.low,
                    high=bracket.high,
                    kind=bracket.kind,
                    unit=market.unit,
                )
                for bracket in pending.brackets
            ]
            try:
                distribution = probability_model.predict(
                    forecast, station, parsed_brackets
                )
            except ValueError as exc:
                markets_failed += 1
                _log_struct(
                    log,
                    logging.ERROR,
                    "scan_market_failed",
                    event_id=market.event_id,
                    market_id=market.id,
                    stage="model",
                    error=f"{type(exc).__name__}: {exc}",
                )
                continue

            model_probabilities: tuple[Any, ...] = distribution.probabilities
            running_max_used: float | None = None
            target_date = date.fromisoformat(market.target_date_local)
            local_today = now_dt.astimezone(station.zone).date()
            if target_date == local_today:
                running_max = _resolve_running_max(
                    conn,
                    station=station,
                    target_date_local=market.target_date_local,
                    now_dt=now_dt,
                    transport=mt,
                    timeout=timeout,
                    max_retries=max_retries,
                    backoff_base=backoff_base,
                    sleep=sleep,
                    cache=running_max_cache,
                    log=log,
                )
                if running_max is not None:
                    running_max_used = float(running_max)
                    truncation = truncate_probabilities_for_running_max(
                        distribution.probabilities,
                        parsed_brackets,
                        running_max,
                    )
                    if truncation.adjusted:
                        model_probabilities = truncation.probabilities
                        _log_struct(
                            log,
                            logging.INFO,
                            "running_max_truncation_applied",
                            station=station.icao,
                            market_id=market.id,
                            target_date_local=market.target_date_local,
                            running_max=running_max,
                            unit=station.unit,
                            brackets_zeroed=truncation.brackets_zeroed,
                        )
                    elif truncation.fallback_reason is not None:
                        _log_struct(
                            log,
                            logging.DEBUG,
                            "running_max_truncation_skipped",
                            station=station.icao,
                            market_id=market.id,
                            target_date_local=market.target_date_local,
                            running_max=running_max,
                            unit=station.unit,
                            reason=truncation.fallback_reason,
                        )

            if not list_forecast_runs(conn, pending.scan_id):
                insert_forecast_run(
                    conn,
                    scan_id=pending.scan_id,
                    market_id=market.id,
                    fetched_at=forecast.fetched_at,
                    model_run_time=forecast.model_run_time,
                    mu=distribution.mu,
                    sigma_ens=distribution.sigma_ens,
                    sigma_final=distribution.sigma_final,
                    n_ecmwf=distribution.n_ecmwf,
                    n_gfs=distribution.n_gfs,
                    running_max=running_max_used,
                )
            prepared_markets.append(
                _PreparedMarket(
                    pending=pending,
                    model_probabilities=tuple(model_probabilities),
                )
            )

        token_ids: list[str] = []
        seen_token_ids: set[str] = set()
        for prepared in prepared_markets:
            for bracket in prepared.pending.brackets:
                if bracket.id in prepared.pending.logged_bracket_ids:
                    continue
                token_id = bracket.token_id_yes
                if token_id not in seen_token_ids:
                    seen_token_ids.add(token_id)
                    token_ids.append(token_id)

        prefetched_books: dict[str, OrderBook] = {}
        prefetched_book_errors: dict[str, str] = {}
        if token_ids:
            with concurrent.futures.ThreadPoolExecutor(max_workers=10) as executor:
                futures_by_token = {
                    token_id: executor.submit(
                        fetch_book,
                        clob_client,
                        token_id,
                        timeout=timeout,
                        max_retries=max_retries,
                        backoff_base=backoff_base,
                        sleep=sleep,
                        log=log,
                    )
                    for token_id in token_ids
                }
                for token_id, future in futures_by_token.items():
                    try:
                        prefetched_books[token_id] = future.result()
                    except (ClobFetchError, ClobParseError) as exc:
                        prefetched_book_errors[token_id] = (
                            f"{type(exc).__name__}: {exc}"
                        )

        for prepared in prepared_markets:
            pending = prepared.pending
            market = pending.market
            for bracket, p_model in zip(
                pending.brackets, prepared.model_probabilities
            ):
                if bracket.id in pending.logged_bracket_ids:
                    continue
                bracket_closed = (
                    market.event_id in closed_event_ids
                    or bracket.token_id_yes in closed_token_ids
                )
                expired = bracket_closed

                book: OrderBook | None = None
                book_error: str | None = None
                token_id = bracket.token_id_yes
                if token_id in prefetched_book_errors:
                    book_error = prefetched_book_errors[token_id]
                    _log_struct(
                        log,
                        logging.ERROR,
                        "scan_bracket_book_failed",
                        market_id=market.id,
                        bracket_id=bracket.id,
                        token_id_yes=token_id,
                        error=book_error,
                    )
                else:
                    book = prefetched_books.get(token_id)
                    if book is None:
                        try:
                            book = fetch_book(
                                clob_client,
                                token_id,
                                timeout=timeout,
                                max_retries=max_retries,
                                backoff_base=backoff_base,
                                sleep=sleep,
                                log=log,
                            )
                        except (ClobFetchError, ClobParseError) as exc:
                            book_error = f"{type(exc).__name__}: {exc}"
                            _log_struct(
                                log,
                                logging.ERROR,
                                "scan_bracket_book_failed",
                                market_id=market.id,
                                bracket_id=bracket.id,
                                token_id_yes=token_id,
                                error=book_error,
                            )

                filled, expired_count = _update_open_orders_for_bracket(
                    conn,
                    bracket.id,
                    market_id=market.id,
                    book=book,
                    scanned_at=scanned_at,
                    expired=expired,
                    log=log,
                )
                fills_updated += filled + expired_count
                orders_filled += filled
                orders_expired += expired_count

                best_bid = book.best_bid if book is not None else None
                best_ask = book.best_ask if book is not None else None
                mid = book.mid if book is not None else None
                spread = book.spread if book is not None else None
                depth_at_bid = book.depth_at_best_bid if book is not None else None
                tick_size = book.tick_size if book is not None else None

                decision: BracketDecision | None = None
                if book_error is not None:
                    qualifies = False
                    reason_rejected: str | None = "clob_fetch_failed"
                elif expired:
                    qualifies = False
                    reason_rejected = (
                        "market_closed" if bracket_closed else "market_expired"
                    )
                elif _has_active_order_for_bracket(conn, bracket.id):
                    qualifies = False
                    reason_rejected = "existing_bracket_order"
                else:
                    assert book is not None
                    city_day_exposure = _city_day_exposure(conn, market.id)
                    daily_exposure = _daily_exposure(
                        conn, market.target_date_local
                    )
                    decision = evaluate_bracket(
                        True,
                        book.best_bid,
                        book.best_ask,
                        book.tick_size,
                        book.depth_at_best_bid,
                        p_model,
                        city_day_exposure,
                        daily_exposure,
                        max_city_day_exposure=max_city_day_exposure,
                        max_daily_exposure=max_daily_exposure,
                    )
                    if best_ask is not None and best_ask < COLLAPSED_ASK_THRESHOLD:
                        qualifies = False
                        reason_rejected = "collapsed_ask"
                        _log_struct(
                            log,
                            logging.WARNING,
                            "order_skipped_collapsed_ask",
                            market_id=market.id,
                            bracket_id=bracket.id,
                            best_ask=str(best_ask),
                            limit_price=(
                                None
                                if decision.maker_bid is None
                                else str(decision.maker_bid)
                            ),
                        )
                    else:
                        qualifies = decision.qualifies
                        reason_rejected = decision.reason_rejected

                scan_row_id = insert_scan_row(
                    conn,
                    scan_id=pending.scan_id,
                    bracket_id=bracket.id,
                    p_model=float(p_model),
                    best_bid=best_bid,
                    best_ask=best_ask,
                    mid=mid,
                    spread=spread,
                    depth_at_bid=depth_at_bid,
                    tick_size=tick_size,
                    qualifies=qualifies,
                    reason_rejected=reason_rejected,
                )
                brackets_logged += 1

                if qualifies:
                    assert decision is not None
                    assert decision.maker_bid is not None
                    order_id = insert_paper_order(
                        conn,
                        scan_row_id=scan_row_id,
                        limit_price=decision.maker_bid,
                        shares=Decimal(decision.shares),
                        status="open",
                        created_at=scanned_at,
                    )
                    brackets_qualified += 1
                    new_orders_placed += 1
                    _log_struct(
                        log,
                        logging.INFO,
                        "paper_order_placed",
                        order_id=order_id,
                        market_id=market.id,
                        bracket_id=bracket.id,
                        limit_price=str(decision.maker_bid),
                        shares=decision.shares,
                        cost_usd=str(decision.cost_usd),
                        edge=str(decision.edge),
                    )
                else:
                    _log_struct(
                        log,
                        logging.DEBUG,
                        "scan_bracket_rejected",
                        market_id=market.id,
                        bracket_id=bracket.id,
                        reason=reason_rejected,
                    )
    finally:
        if created_clob_client and clob_client is not None:
            clob_client.close()

    return ScanSummary(
        scan_bucket=scan_bucket,
        scanned_at=scanned_at,
        markets_seen=markets_seen,
        markets_scanned=markets_scanned,
        markets_skipped_resolution=markets_skipped_resolution,
        markets_skipped_idempotent=markets_skipped_idempotent,
        markets_failed=markets_failed,
        brackets_logged=brackets_logged,
        brackets_qualified=brackets_qualified,
        fills_updated=fills_updated,
        orders_filled=orders_filled,
        orders_expired=orders_expired,
        new_orders_placed=new_orders_placed,
        unsupported_events_skipped=unsupported_events_skipped,
    )
