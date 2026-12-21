"""Polymarket CLOB order-book fetch and canonicalization.

Observed live response shape (``tests/fixtures/clob_book_sample.json``,
``GET https://clob.polymarket.com/book?token_id=<YES token>``):

* Top-level keys: ``market``, ``asset_id``, ``timestamp``, ``hash``, ``bids``,
  ``asks``, ``min_order_size``, ``tick_size``, ``neg_risk``,
  ``last_trade_price``, ``version``.
* ``bids`` and ``asks`` are arrays of ``{"price": str, "size": str}`` levels.
  The live API returned bids in **ascending** price order (worst to best) and
  asks in **descending** price order (worst to best), so callers must never
  trust array ordering: this module always sorts bids descending and asks
  ascending explicitly.
* ``tick_size`` and ``min_order_size`` arrive as decimal strings; defaults are
  ``Decimal("0.01")`` and ``Decimal("5")`` when absent.

All prices and sizes are handled as :class:`decimal.Decimal`.
"""

from __future__ import annotations

import json
import logging
import time as time_module
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Callable

import httpx

from wedge.config import (
    HTTP_BACKOFF_BASE_SECONDS,
    HTTP_MAX_RETRIES,
    HTTP_TIMEOUT_SECONDS,
    USER_AGENT,
)

CLOB_BOOK_URL = "https://clob.polymarket.com/book"
DEFAULT_TICK_SIZE = Decimal("0.01")
DEFAULT_MIN_ORDER_SIZE = Decimal("5")
_RETRYABLE_STATUS = {429, 500, 502, 503, 504}

logger = logging.getLogger("wedge.clob")


class ClobFetchError(RuntimeError):
    """Raised when the Polymarket CLOB book endpoint cannot be fetched."""


class ClobParseError(ValueError):
    """Raised when a CLOB book payload has unexpected shape or values."""


@dataclass(frozen=True, slots=True)
class PriceLevel:
    price: Decimal
    size: Decimal


@dataclass(frozen=True, slots=True)
class OrderBook:
    bids: tuple[PriceLevel, ...] = ()
    asks: tuple[PriceLevel, ...] = ()
    tick_size: Decimal = DEFAULT_TICK_SIZE
    min_order_size: Decimal = DEFAULT_MIN_ORDER_SIZE
    market: str | None = None
    asset_id: str | None = None
    timestamp: str | None = None
    hash: str | None = None
    neg_risk: bool | None = None
    last_trade_price: Decimal | None = None
    version: str | None = None

    @property
    def best_bid(self) -> Decimal | None:
        return self.bids[0].price if self.bids else None

    @property
    def best_ask(self) -> Decimal | None:
        return self.asks[0].price if self.asks else None

    @property
    def mid(self) -> Decimal | None:
        bb, ba = self.best_bid, self.best_ask
        if bb is None or ba is None:
            return None
        return (bb + ba) / Decimal(2)

    @property
    def spread(self) -> Decimal | None:
        bb, ba = self.best_bid, self.best_ask
        if bb is None or ba is None:
            return None
        return ba - bb

    def depth_at(self, price: Decimal | int | str) -> Decimal:
        """Total resting size at the exact ``price`` across both sides."""
        p = price if isinstance(price, Decimal) else Decimal(str(price))
        total = Decimal(0)
        for level in self.bids:
            if level.price == p:
                total += level.size
        for level in self.asks:
            if level.price == p:
                total += level.size
        return total

    @property
    def depth_at_best_bid(self) -> Decimal:
        return self.bids[0].size if self.bids else Decimal(0)

    @property
    def depth_at_best_ask(self) -> Decimal:
        return self.asks[0].size if self.asks else Decimal(0)


def _log_struct(log: logging.Logger, level: int, event: str, **fields: Any) -> None:
    log.log(level, "%s %s", event, json.dumps(fields, sort_keys=True, default=str))


def _parse_decimal(value: Any, field: str) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise ClobParseError(f"{field} must be a decimal value, got {value!r}")
    try:
        if isinstance(value, Decimal):
            d = value
        else:
            d = Decimal(str(value).strip())
    except (InvalidOperation, ValueError) as exc:
        raise ClobParseError(f"{field} is not a valid decimal: {value!r}") from exc
    if not d.is_finite():
        raise ClobParseError(f"{field} must be finite, got {value!r}")
    return d


def _parse_levels(raw_levels: Any, side: str) -> list[PriceLevel]:
    if raw_levels is None:
        return []
    if not isinstance(raw_levels, list):
        raise ClobParseError(f"{side} must be a list, got {type(raw_levels).__name__}")
    levels: list[PriceLevel] = []
    for i, entry in enumerate(raw_levels):
        if not isinstance(entry, dict):
            raise ClobParseError(
                f"{side}[{i}] must be an object, got {type(entry).__name__}"
            )
        if "price" not in entry or "size" not in entry:
            raise ClobParseError(f"{side}[{i}] missing price or size")
        price = _parse_decimal(entry["price"], f"{side}[{i}].price")
        size = _parse_decimal(entry["size"], f"{side}[{i}].size")
        # Ignore zero (or non-positive) size levels so they never become best.
        if size <= 0:
            continue
        levels.append(PriceLevel(price=price, size=size))
    return levels


def canonical_book(raw: dict[str, Any]) -> OrderBook:
    """Canonicalize a raw CLOB book response into an :class:`OrderBook`.

    Bids are sorted descending (best bid first) and asks ascending (best ask
    first) regardless of the API array ordering. Zero-size levels are ignored.
    Missing/empty sides are allowed and yield empty tuples.
    """
    if not isinstance(raw, dict):
        raise ClobParseError(f"book payload must be dict, got {type(raw).__name__}")

    bids = _parse_levels(raw.get("bids"), "bids")
    asks = _parse_levels(raw.get("asks"), "asks")
    bids.sort(key=lambda level: level.price, reverse=True)
    asks.sort(key=lambda level: level.price)

    tick_raw = raw.get("tick_size")
    if tick_raw is None or tick_raw == "":
        tick_size = DEFAULT_TICK_SIZE
    else:
        tick_size = _parse_decimal(tick_raw, "tick_size")
        if tick_size <= 0:
            raise ClobParseError(f"tick_size must be > 0, got {tick_raw!r}")

    min_raw = raw.get("min_order_size")
    if min_raw is None or min_raw == "":
        min_order_size = DEFAULT_MIN_ORDER_SIZE
    else:
        min_order_size = _parse_decimal(min_raw, "min_order_size")
        if min_order_size < 0:
            raise ClobParseError(
                f"min_order_size must be >= 0, got {min_raw!r}"
            )

    last_raw = raw.get("last_trade_price")
    last_trade_price = (
        _parse_decimal(last_raw, "last_trade_price")
        if last_raw is not None and last_raw != ""
        else None
    )

    def _opt_str(key: str) -> str | None:
        value = raw.get(key)
        return str(value) if value is not None else None

    neg_risk_raw = raw.get("neg_risk")
    neg_risk = neg_risk_raw if isinstance(neg_risk_raw, bool) else None

    return OrderBook(
        bids=tuple(bids),
        asks=tuple(asks),
        tick_size=tick_size,
        min_order_size=min_order_size,
        market=_opt_str("market"),
        asset_id=_opt_str("asset_id"),
        timestamp=_opt_str("timestamp"),
        hash=_opt_str("hash"),
        neg_risk=neg_risk,
        last_trade_price=last_trade_price,
        version=_opt_str("version"),
    )


def fetch_book(
    client: httpx.Client,
    token_id: str,
    *,
    timeout: float = HTTP_TIMEOUT_SECONDS,
    max_retries: int = HTTP_MAX_RETRIES,
    backoff_base: float = HTTP_BACKOFF_BASE_SECONDS,
    sleep: Callable[[float], None] = time_module.sleep,
    log: logging.Logger = logger,
) -> OrderBook:
    """Fetch and canonicalize one CLOB order book via ``client``.

    Sends ``User-Agent`` and per-request timeout, retries 429/5xx/transport
    errors with exponential backoff, and logs structured errors.
    """
    if not isinstance(token_id, str) or not token_id.strip():
        raise ValueError("token_id must be a non-empty string")

    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
        "Accept-Encoding": "gzip",
    }
    last_error = "unknown"
    for attempt in range(max_retries + 1):
        try:
            resp = client.get(
                CLOB_BOOK_URL,
                params={"token_id": token_id},
                headers=headers,
                timeout=timeout,
            )
            if resp.status_code == 200:
                try:
                    data = resp.json()
                except ValueError as exc:
                    _log_struct(
                        log,
                        logging.ERROR,
                        "clob_fetch_bad_json",
                        token_id=token_id,
                        attempt=attempt + 1,
                        error=str(exc),
                    )
                    raise ClobFetchError(
                        f"GET {CLOB_BOOK_URL} returned invalid JSON for token {token_id}"
                    ) from exc
                if not isinstance(data, dict):
                    raise ClobFetchError(
                        f"expected JSON object from {CLOB_BOOK_URL}, got {type(data).__name__}"
                    )
                return canonical_book(data)

            last_error = f"http_status={resp.status_code}"
            if resp.status_code not in _RETRYABLE_STATUS or attempt == max_retries:
                _log_struct(
                    log,
                    logging.ERROR,
                    "clob_fetch_failed",
                    token_id=token_id,
                    attempt=attempt + 1,
                    status=resp.status_code,
                )
                raise ClobFetchError(
                    f"GET {CLOB_BOOK_URL} failed with status {resp.status_code} "
                    f"for token {token_id}"
                )
        except httpx.HTTPError as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            if attempt == max_retries:
                _log_struct(
                    log,
                    logging.ERROR,
                    "clob_fetch_failed",
                    token_id=token_id,
                    attempt=attempt + 1,
                    error=last_error,
                )
                raise ClobFetchError(
                    f"GET {CLOB_BOOK_URL} failed after retries for token {token_id}: "
                    f"{last_error}"
                ) from exc

        delay = backoff_base * (2 ** attempt)
        _log_struct(
            log,
            logging.WARNING,
            "clob_fetch_retry",
            token_id=token_id,
            attempt=attempt + 1,
            error=last_error,
            sleep_seconds=delay,
        )
        sleep(delay)
    raise ClobFetchError(f"GET {CLOB_BOOK_URL} failed: {last_error}")  # pragma: no cover
