"""Gamma resolution settlement and independent METAR mismatch checks.

Observed resolved-event fields (live ``GET /events?slug=...`` fixture saved as
``tests/fixtures/gamma_event_resolved.json``):

* Each raw market has JSON-encoded ``outcomes``, ``clobTokenIds`` and
  ``outcomePrices``; ``outcomes`` is ``["Yes", "No"]`` and the Yes token is
  selected by outcome name.
* A resolved daily-high event has ``closed: true`` and each market's
  ``closed: true``. The winning bracket has Yes price ``"1"`` and the losing
  brackets have Yes price ``"0"`` (sometimes ``umaResolutionStatus`` is
  ``null`` even though ``resolvedBy`` and the final prices are present, so
  resolution is determined from ``closed`` + the decoded outcome prices).
* Settlement stores a row for **every** bracket in the market, not only the
  winner or traded brackets, and is idempotent across repeated runs.

Paper trading only: no wallet keys or authenticated endpoints are used here.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import time as time_module
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, time, timezone
from decimal import Decimal
from typing import Any

import httpx

from wedge.config import (
    HTTP_BACKOFF_BASE_SECONDS,
    HTTP_MAX_RETRIES,
    HTTP_TIMEOUT_SECONDS,
    USER_AGENT,
)
from wedge.db import (
    Bracket,
    Market,
    Outcome,
    get_market,
    get_settlement,
    insert_settlement,
    list_brackets,
    to_utc_iso,
    update_paper_order_fill,
)
from wedge.metar import (
    MetarFetchError,
    fetch_observations,
    observed_high,
)
from wedge.stations import STATIONS, Station

GAMMA_BASE_URL = "https://gamma-api.polymarket.com"
GAMMA_EVENTS_PATH = "/events"

_YES_THRESHOLD = Decimal("0.99")
_NO_THRESHOLD = Decimal("0.01")
_ZERO = Decimal("0")
_RETRYABLE_STATUS = {429, 500, 502, 503, 504}

logger = logging.getLogger("wedge.settle")


class SettleFetchError(RuntimeError):
    """Raised when Gamma resolution data cannot be fetched."""


@dataclass(frozen=True, slots=True)
class BracketResolution:
    """One raw Gamma market's settlement state, keyed by Yes token in parser."""

    token_id_yes: str
    gamma_market_id: str | None
    label: str | None
    closed: bool
    yes_price: Decimal | None
    outcome: Outcome | None


@dataclass(frozen=True, slots=True)
class SettleSummary:
    """Counters describing one :func:`run_settlement` execution."""

    graded_at: str
    markets_checked: int = 0
    markets_newly_settled: int = 0
    markets_skipped_unresolved: int = 0
    markets_failed: int = 0
    brackets_graded: int = 0
    resolution_mismatches: int = 0
    orders_expired: int = 0
    paper_trade_wins: int = 0
    paper_trade_losses: int = 0
    net_pnl_usd: Decimal = _ZERO


def _log_struct(log: logging.Logger, level: int, event: str, **fields: Any) -> None:
    log.log(level, "%s %s", event, json.dumps(fields, sort_keys=True, default=str))


def _coerce_utc_datetime(now: datetime | str | None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if isinstance(now, str):
        raw = now[:-1] + "+00:00" if now.endswith("Z") else now
        dt = datetime.fromisoformat(raw)
    elif isinstance(now, datetime):
        dt = now
    else:
        raise TypeError(f"now must be datetime, str, or None; got {type(now).__name__}")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _decode_json_array(raw: Any, field: str) -> list[Any]:
    if isinstance(raw, str):
        value = json.loads(raw)
    elif isinstance(raw, list):
        value = raw
    else:
        raise ValueError(f"{field} must be a JSON-encoded array or list")
    if not isinstance(value, list):
        raise ValueError(f"{field} decoded to {type(value).__name__}, expected list")
    return value


def _is_true(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in {"true", "1", "yes"}
    return False


# --------------------------------------------------------------------------
# Gamma resolved-event parsing
# --------------------------------------------------------------------------


def parse_resolved_event(raw_event: dict[str, Any]) -> dict[str, BracketResolution]:
    """Parse raw Gamma markets into resolutions keyed by Yes token id.

    Malformed markets are skipped; callers treat a missing DB bracket token as
    unresolved and leave the market for a later run.
    """
    if not isinstance(raw_event, dict):
        return {}
    raw_markets = raw_event.get("markets")
    if not isinstance(raw_markets, list):
        return {}

    parsed: dict[str, BracketResolution] = {}
    for raw_market in raw_markets:
        if not isinstance(raw_market, dict):
            continue
        try:
            outcomes = _decode_json_array(raw_market.get("outcomes"), "outcomes")
            tokens = _decode_json_array(raw_market.get("clobTokenIds"), "clobTokenIds")
            prices_raw = raw_market.get("outcomePrices")
            prices = (
                _decode_json_array(prices_raw, "outcomePrices")
                if prices_raw is not None
                else []
            )
        except (ValueError, json.JSONDecodeError):
            continue
        if len(outcomes) != len(tokens):
            continue
        try:
            yes_index = next(
                i
                for i, name in enumerate(outcomes)
                if str(name).strip().lower() == "yes"
            )
        except StopIteration:
            continue
        token_yes = str(tokens[yes_index])
        if not token_yes:
            continue

        yes_price: Decimal | None = None
        if yes_index < len(prices):
            try:
                yes_price = Decimal(str(prices[yes_index]))
            except Exception:
                yes_price = None

        outcome: Outcome | None = None
        if yes_price is not None:
            if yes_price >= _YES_THRESHOLD:
                outcome = "yes"
            elif yes_price <= _NO_THRESHOLD:
                outcome = "no"

        status = raw_market.get("umaResolutionStatus")
        status_ok = status is None or str(status).strip().lower() in {"", "resolved"}
        closed = _is_true(raw_market.get("closed")) and status_ok
        parsed[token_yes] = BracketResolution(
            token_id_yes=token_yes,
            gamma_market_id=(
                None if raw_market.get("id") is None else str(raw_market.get("id"))
            ),
            label=(
                None
                if raw_market.get("groupItemTitle") is None
                else str(raw_market.get("groupItemTitle"))
            ),
            closed=closed,
            yes_price=yes_price,
            outcome=outcome,
        )
    return parsed


# --------------------------------------------------------------------------
# Gamma fetch (single event by id)
# --------------------------------------------------------------------------


def fetch_event_by_id(
    event_id: str,
    *,
    timeout: float = HTTP_TIMEOUT_SECONDS,
    max_retries: int = HTTP_MAX_RETRIES,
    backoff_base: float = HTTP_BACKOFF_BASE_SECONDS,
    transport: httpx.BaseTransport | None = None,
    sleep: Callable[[float], None] = time_module.sleep,
    log: logging.Logger = logger,
) -> dict[str, Any] | None:
    """Fetch one Gamma event by id; returns ``None`` for an empty/404 result."""
    url = f"{GAMMA_BASE_URL}{GAMMA_EVENTS_PATH}"
    params = {"id": str(event_id)}
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
        "Accept-Encoding": "gzip",
    }
    last_error = "unknown"
    with httpx.Client(timeout=timeout, headers=headers, transport=transport) as client:
        for attempt in range(max_retries + 1):
            try:
                resp = client.get(url, params=params)
                if resp.status_code == 404:
                    _log_struct(
                        log,
                        logging.WARNING,
                        "gamma_event_not_found",
                        event_id=str(event_id),
                        status=404,
                    )
                    return None
                if resp.status_code == 200:
                    data = resp.json()
                    if isinstance(data, list):
                        for item in data:
                            if isinstance(item, dict) and str(item.get("id")) == str(event_id):
                                return item
                        if len(data) == 1 and isinstance(data[0], dict):
                            return data[0]
                        return None
                    if isinstance(data, dict):
                        if data.get("id") is None or str(data.get("id")) == str(event_id):
                            return data
                        return None
                    raise SettleFetchError(
                        f"expected JSON list/object from {url}, got {type(data).__name__}"
                    )
                last_error = f"http_status={resp.status_code}"
                if resp.status_code not in _RETRYABLE_STATUS or attempt == max_retries:
                    _log_struct(
                        log,
                        logging.ERROR,
                        "gamma_settle_fetch_failed",
                        url=url,
                        event_id=str(event_id),
                        attempt=attempt + 1,
                        status=resp.status_code,
                    )
                    raise SettleFetchError(
                        f"GET {url} for event {event_id} failed with status {resp.status_code}"
                    )
            except httpx.HTTPError as exc:
                last_error = f"{type(exc).__name__}: {exc}"
                if attempt == max_retries:
                    _log_struct(
                        log,
                        logging.ERROR,
                        "gamma_settle_fetch_failed",
                        url=url,
                        event_id=str(event_id),
                        attempt=attempt + 1,
                        error=last_error,
                    )
                    raise SettleFetchError(
                        f"GET {url} for event {event_id} failed after retries: {last_error}"
                    ) from exc
            except (json.JSONDecodeError, ValueError) as exc:
                _log_struct(
                    log,
                    logging.ERROR,
                    "gamma_settle_fetch_bad_json",
                    url=url,
                    event_id=str(event_id),
                    attempt=attempt + 1,
                    error=str(exc),
                )
                raise SettleFetchError(f"GET {url} returned invalid JSON") from exc

            delay = backoff_base * (2**attempt)
            _log_struct(
                log,
                logging.WARNING,
                "gamma_settle_fetch_retry",
                url=url,
                event_id=str(event_id),
                attempt=attempt + 1,
                error=last_error,
                sleep_seconds=delay,
            )
            sleep(delay)
    raise SettleFetchError(f"GET {url} failed: {last_error}")  # pragma: no cover


# --------------------------------------------------------------------------
# Candidate queries / pure bracket comparison
# --------------------------------------------------------------------------


def incomplete_market_ids(conn: sqlite3.Connection) -> list[int]:
    """Return market ids that have brackets but not a settlement for every one."""
    rows = conn.execute(
        """
        SELECT m.id
        FROM markets m
        WHERE EXISTS (SELECT 1 FROM brackets b WHERE b.market_id = m.id)
          AND (
              SELECT COUNT(*) FROM brackets b WHERE b.market_id = m.id
          ) > (
              SELECT COUNT(*)
              FROM settlements s
              JOIN brackets b ON b.id = s.bracket_id
              WHERE b.market_id = m.id
          )
        ORDER BY m.id
        """
    ).fetchall()
    return [int(row[0]) for row in rows]


def high_matches_bracket(
    bracket: Bracket,
    observed_high: int | float | Decimal | None,
) -> bool:
    """Check whether a station-unit observed high falls in a winning bracket."""
    if observed_high is None:
        return False
    value = Decimal(str(observed_high))
    if bracket.kind == "lower":
        return bracket.high is not None and value <= Decimal(bracket.high)
    if bracket.kind == "upper":
        return bracket.low is not None and value >= Decimal(bracket.low)
    if bracket.kind == "closed":
        return (
            bracket.low is not None
            and bracket.high is not None
            and Decimal(bracket.low) <= value <= Decimal(bracket.high)
        )
    return False


def _open_orders_for_market(conn: sqlite3.Connection, market_id: int) -> list[int]:
    rows = conn.execute(
        """
        SELECT po.id
        FROM paper_orders po
        JOIN scan_rows sr ON sr.id = po.scan_row_id
        JOIN scans s ON s.id = sr.scan_id
        WHERE s.market_id = ? AND po.status = 'open'
        ORDER BY po.id
        """,
        (market_id,),
    ).fetchall()
    return [int(row[0]) for row in rows]


def _expire_open_orders_for_market(
    conn: sqlite3.Connection,
    market_id: int,
    *,
    event_id: str,
    log: logging.Logger,
) -> int:
    order_ids = _open_orders_for_market(conn, market_id)
    for order_id in order_ids:
        update_paper_order_fill(
            conn,
            order_id,
            status="unfilled",
            filled_at=None,
            fill_basis=None,
        )
        _log_struct(
            log,
            logging.INFO,
            "paper_order_unfilled_on_settlement",
            order_id=order_id,
            market_id=market_id,
            event_id=event_id,
        )
    return len(order_ids)


def _settled_paper_pnl(conn: sqlite3.Connection) -> tuple[int, int, Decimal]:
    """Return ``(wins, losses, net_pnl)`` across filled settled paper orders."""
    rows = conn.execute(
        """
        SELECT po.limit_price, po.shares, s.outcome
        FROM paper_orders po
        JOIN scan_rows sr ON sr.id = po.scan_row_id
        JOIN settlements s ON s.bracket_id = sr.bracket_id
        WHERE po.status = 'filled'
        ORDER BY po.id
        """
    ).fetchall()
    wins = 0
    losses = 0
    net = _ZERO
    for row in rows:
        price = Decimal(str(row[0]))
        shares = Decimal(str(row[1]))
        outcome = row[2]
        cost = price * shares
        if outcome == "yes":
            wins += 1
            net += shares - cost
        elif outcome == "no":
            losses += 1
            net -= cost
    return wins, losses, net


def _metar_hours_needed(
    station: Station,
    target_date_local: str,
    now_dt: datetime,
) -> int:
    """Choose enough recent METAR hours to cover the station-local target day."""
    target = date.fromisoformat(target_date_local)
    start_local = datetime.combine(target, time.min, tzinfo=station.zone)
    start_utc = start_local.astimezone(timezone.utc)
    elapsed_hours = (now_dt - start_utc).total_seconds() / 3600.0
    if elapsed_hours <= 0:
        return 24
    return max(24, int(elapsed_hours) + 6)


def _resolve_metar_high(
    conn: sqlite3.Connection,
    *,
    market: Market,
    station: Station,
    now_dt: datetime,
    metar_hours: int | None,
    transport: httpx.BaseTransport | None,
    timeout: float,
    max_retries: int,
    backoff_base: float,
    sleep: Callable[[float], None],
    cache: dict[tuple[str, str], tuple[int | None, str | None]],
    log: logging.Logger,
) -> tuple[int | None, str | None]:
    key = (station.icao, market.target_date_local)
    if key in cache:
        return cache[key]
    hours = metar_hours if metar_hours is not None else _metar_hours_needed(
        station, market.target_date_local, now_dt
    )
    try:
        fetch_observations(
            conn,
            station.icao,
            hours=hours,
            timeout=timeout,
            max_retries=max_retries,
            backoff_base=backoff_base,
            transport=transport,
            sleep=sleep,
            now=now_dt,
            log=log,
        )
        high = observed_high(conn, station, market.target_date_local)
        result: tuple[int | None, str | None] = (high, None)
    except (MetarFetchError, ValueError, KeyError, OSError) as exc:
        error = f"{type(exc).__name__}: {exc}"
        _log_struct(
            log,
            logging.ERROR,
            "settle_metar_fetch_failed",
            icao=station.icao,
            target_date_local=market.target_date_local,
            error=error,
        )
        result = (None, error)
    cache[key] = result
    return result


# --------------------------------------------------------------------------
# Main settlement orchestrator
# --------------------------------------------------------------------------


def run_settlement(
    conn: sqlite3.Connection,
    *,
    now: datetime | str | None = None,
    transport: httpx.BaseTransport | None = None,
    gamma_transport: httpx.BaseTransport | None = None,
    metar_transport: httpx.BaseTransport | None = None,
    sleep: Callable[[float], None] = time_module.sleep,
    timeout: float = HTTP_TIMEOUT_SECONDS,
    max_retries: int = HTTP_MAX_RETRIES,
    backoff_base: float = HTTP_BACKOFF_BASE_SECONDS,
    metar_hours: int | None = None,
    log: logging.Logger = logger,
) -> SettleSummary:
    """Settle all resolved markets that do not yet have complete settlements.

    ``transport`` can route both Gamma and aviationweather requests through a
    single mocked transport; explicit ``gamma_transport`` / ``metar_transport``
    override it per source.
    """
    now_dt = _coerce_utc_datetime(now)
    graded_at = to_utc_iso(now_dt)
    gt = gamma_transport if gamma_transport is not None else transport
    mt = metar_transport if metar_transport is not None else transport

    candidate_ids = incomplete_market_ids(conn)
    markets_checked = 0
    markets_newly_settled = 0
    markets_skipped_unresolved = 0
    markets_failed = 0
    brackets_graded = 0
    resolution_mismatches = 0
    orders_expired = 0
    metar_cache: dict[tuple[str, str], tuple[int | None, str | None]] = {}

    for market_id in candidate_ids:
        market = get_market(conn, market_id)
        if market is None:  # pragma: no cover - defensive against DB corruption
            continue
        markets_checked += 1

        try:
            raw_event = fetch_event_by_id(
                market.event_id,
                timeout=timeout,
                max_retries=max_retries,
                backoff_base=backoff_base,
                transport=gt,
                sleep=sleep,
                log=log,
            )
        except SettleFetchError as exc:
            markets_failed += 1
            _log_struct(
                log,
                logging.ERROR,
                "settlement_market_failed",
                event_id=market.event_id,
                market_id=market.id,
                stage="gamma",
                error=f"{type(exc).__name__}: {exc}",
            )
            continue

        if raw_event is None:
            markets_skipped_unresolved += 1
            _log_struct(
                log,
                logging.INFO,
                "settlement_market_skipped",
                event_id=market.event_id,
                market_id=market.id,
                reason="gamma_event_not_found",
            )
            continue

        resolutions = parse_resolved_event(raw_event)
        brackets = list_brackets(conn, market.id)
        bracket_resolutions: list[tuple[Bracket, BracketResolution]] = []
        unresolved_reason: str | None = None
        for bracket in brackets:
            resolution = resolutions.get(bracket.token_id_yes)
            if resolution is None:
                unresolved_reason = f"missing_gamma_market:{bracket.token_id_yes}"
                break
            if not resolution.closed:
                unresolved_reason = f"market_not_closed:{bracket.token_id_yes}"
                break
            if resolution.outcome is None:
                unresolved_reason = f"outcome_price_unresolved:{bracket.token_id_yes}"
                break
            bracket_resolutions.append((bracket, resolution))

        if unresolved_reason is None:
            winners = [
                (bracket, resolution)
                for bracket, resolution in bracket_resolutions
                if resolution.outcome == "yes"
            ]
            if len(winners) != 1:
                unresolved_reason = f"winner_count:{len(winners)}"

        if unresolved_reason is not None:
            markets_skipped_unresolved += 1
            _log_struct(
                log,
                logging.INFO,
                "settlement_market_skipped",
                event_id=market.event_id,
                market_id=market.id,
                reason=unresolved_reason,
            )
            continue

        winner_bracket, _winner_resolution = winners[0]
        station = STATIONS.get(market.icao.upper())
        if station is None:
            observed: int | None = None
            metar_error: str | None = f"unknown_station:{market.icao}"
            _log_struct(
                log,
                logging.ERROR,
                "settle_unknown_station",
                event_id=market.event_id,
                market_id=market.id,
                icao=market.icao,
            )
        else:
            observed, metar_error = _resolve_metar_high(
                conn,
                market=market,
                station=station,
                now_dt=now_dt,
                metar_hours=metar_hours,
                transport=mt,
                timeout=timeout,
                max_retries=max_retries,
                backoff_base=backoff_base,
                sleep=sleep,
                cache=metar_cache,
                log=log,
            )

        mismatch_reason: str | None = None
        if observed is None:
            mismatch_reason = "metar_high_unavailable"
        elif not high_matches_bracket(winner_bracket, observed):
            mismatch_reason = "observed_high_outside_winning_bracket"

        if mismatch_reason is not None:
            resolution_mismatches += 1
            _log_struct(
                log,
                logging.WARNING,
                "resolution_mismatch",
                event_id=market.event_id,
                market_id=market.id,
                icao=market.icao,
                target_date_local=market.target_date_local,
                observed_high=observed,
                metar_error=metar_error,
                winner_bracket_id=winner_bracket.id,
                winner_label=winner_bracket.label,
                winner_low=winner_bracket.low,
                winner_high=winner_bracket.high,
                winner_kind=winner_bracket.kind,
                reason=mismatch_reason,
            )

        orders_expired += _expire_open_orders_for_market(
            conn,
            market.id,
            event_id=market.event_id,
            log=log,
        )

        inserted_here = 0
        for bracket, resolution in bracket_resolutions:
            if get_settlement(conn, bracket.id) is not None:
                continue
            assert resolution.outcome in ("yes", "no")
            insert_settlement(
                conn,
                bracket_id=bracket.id,
                outcome=resolution.outcome,
                observed_high=float(observed) if observed is not None else None,
                graded_at=graded_at,
            )
            inserted_here += 1
        brackets_graded += inserted_here
        markets_newly_settled += 1
        _log_struct(
            log,
            logging.INFO,
            "settlement_market_settled",
            event_id=market.event_id,
            market_id=market.id,
            brackets_graded=inserted_here,
            observed_high=observed,
            winner_label=winner_bracket.label,
            mismatch=mismatch_reason is not None,
        )

    wins, losses, net = _settled_paper_pnl(conn)
    return SettleSummary(
        graded_at=graded_at,
        markets_checked=markets_checked,
        markets_newly_settled=markets_newly_settled,
        markets_skipped_unresolved=markets_skipped_unresolved,
        markets_failed=markets_failed,
        brackets_graded=brackets_graded,
        resolution_mismatches=resolution_mismatches,
        orders_expired=orders_expired,
        paper_trade_wins=wins,
        paper_trade_losses=losses,
        net_pnl_usd=net,
    )
