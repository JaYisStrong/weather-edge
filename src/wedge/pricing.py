"""Pure, deterministic maker-bid pricing, sizing, and edge/risk filters.

Zero I/O. All prices, shares sizing math, costs, and edges use exact
:class:`decimal.Decimal` arithmetic (no float division drift).
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from wedge.config import (
    DEFAULT_MIN_SHARES,
    MAX_CITY_DAY_EXPOSURE_USD,
    MAX_DAILY_EXPOSURE_USD,
    MAX_PRICE,
    MAX_SPREAD_TICKS,
    MIN_BID_DEPTH,
    MIN_EDGE,
    MIN_NOTIONAL_USD,
    MIN_PRICE,
)

_ZERO = Decimal("0")


@dataclass(frozen=True, slots=True)
class BracketDecision:
    maker_bid: Decimal | None
    shares: int
    cost_usd: Decimal
    edge: Decimal | None
    qualifies: bool
    reason_rejected: str | None


def _decimal(value: Any, field: str) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{field} must be a decimal value, got {value!r}")
    if isinstance(value, Decimal):
        d = value
    else:
        try:
            d = Decimal(str(value))
        except (InvalidOperation, ValueError) as exc:
            raise ValueError(f"{field} is not a valid decimal: {value!r}") from exc
    if not d.is_finite():
        raise ValueError(f"{field} must be finite, got {value!r}")
    return d


def _ceil_ratio(numerator: Decimal, denominator: Decimal) -> int:
    """Exact integer ceiling of ``numerator / denominator`` via integer ratios."""
    n_num, n_den = numerator.as_integer_ratio()
    d_num, d_den = denominator.as_integer_ratio()
    # (n_num / n_den) / (d_num / d_den) = (n_num * d_den) / (n_den * d_num)
    num = n_num * d_den
    den = n_den * d_num  # denominator > 0 is validated by callers
    return -((-num) // den)


def _ceil_decimal(value: Decimal) -> int:
    num, den = value.as_integer_ratio()
    return -((-num) // den)


def maker_bid(
    best_bid: Decimal | None,
    best_ask: Decimal | None,
    tick: Decimal,
) -> Decimal | None:
    """Conservative maker bid one tick above best bid, joining at one-tick spread.

    Returns ``None`` when either side is missing, the book is locked/crossed
    (``best_bid >= best_ask``), or the improved bid would be non-positive.
    """
    tick_d = _decimal(tick, "tick")
    if tick_d <= 0:
        raise ValueError(f"tick must be > 0, got {tick!r}")
    if best_bid is None or best_ask is None:
        return None
    bid_d = _decimal(best_bid, "best_bid")
    ask_d = _decimal(best_ask, "best_ask")
    if bid_d >= ask_d:
        return None
    if ask_d - bid_d <= tick_d:
        return bid_d
    candidate = bid_d + tick_d
    if candidate < ask_d and candidate > _ZERO:
        return candidate
    return None


def shares_for(
    bid: Decimal,
    min_shares: Decimal = DEFAULT_MIN_SHARES,
    min_notional: Decimal = MIN_NOTIONAL_USD,
) -> int:
    """Whole shares satisfying both ``min_shares`` and ``ceil(min_notional / bid)``.

    Uses exact Decimal ratios rather than float or context-rounded division.
    """
    bid_d = _decimal(bid, "bid")
    if bid_d <= 0:
        raise ValueError(f"bid must be > 0, got {bid!r}")
    min_shares_d = _decimal(min_shares, "min_shares")
    min_notional_d = _decimal(min_notional, "min_notional")
    if min_shares_d < 0:
        raise ValueError(f"min_shares must be >= 0, got {min_shares!r}")
    if min_notional_d < 0:
        raise ValueError(f"min_notional must be >= 0, got {min_notional!r}")
    by_shares = _ceil_decimal(min_shares_d)
    by_notional = _ceil_ratio(min_notional_d, bid_d)
    return max(by_shares, by_notional)


def evaluate_bracket(
    resolution_ok: bool,
    best_bid: Decimal | None,
    best_ask: Decimal | None,
    tick: Decimal,
    depth_at_best_bid: Decimal,
    p_model: float | Decimal,
    current_city_day_exposure: Decimal = _ZERO,
    current_daily_exposure: Decimal = _ZERO,
    *,
    min_price: Decimal = MIN_PRICE,
    max_price: Decimal = MAX_PRICE,
    min_edge: Decimal = MIN_EDGE,
    max_spread_ticks: int = MAX_SPREAD_TICKS,
    min_bid_depth: Decimal = MIN_BID_DEPTH,
    max_city_day_exposure: Decimal = MAX_CITY_DAY_EXPOSURE_USD,
    max_daily_exposure: Decimal = MAX_DAILY_EXPOSURE_USD,
    min_shares: Decimal = DEFAULT_MIN_SHARES,
    min_notional: Decimal = MIN_NOTIONAL_USD,
) -> BracketDecision:
    """Evaluate one bracket in deterministic rule order and return its decision.

    Rules (first failure wins):
      1. ``resolution_ok is True`` -> ``resolution_not_ok``
      2. ``best_bid`` and ``best_ask`` exist -> ``empty_book``
      3. ``spread <= MAX_SPREAD_TICKS * tick`` -> ``spread_too_wide``
      4. ``depth_at_best_bid >= MIN_BID_DEPTH`` -> ``insufficient_depth``
      5. ``maker_bid`` exists -> ``no_valid_maker_bid``
      6. ``MIN_PRICE <= maker_bid <= MAX_PRICE`` -> ``price_out_of_band``
      7. ``edge = Decimal(str(p_model)) - maker_bid >= MIN_EDGE`` -> ``edge_too_small``
      8. ``current_city_day_exposure + cost_usd <= MAX_CITY_DAY_EXPOSURE_USD``
         -> ``city_day_exposure_exceeded``
      9. ``current_daily_exposure + cost_usd <= MAX_DAILY_EXPOSURE_USD``
         -> ``daily_exposure_exceeded``
    """
    tick_d = _decimal(tick, "tick")
    p_dec = _decimal(p_model, "p_model")
    city_exp = _decimal(current_city_day_exposure, "current_city_day_exposure")
    daily_exp = _decimal(current_daily_exposure, "current_daily_exposure")
    min_price_d = _decimal(min_price, "min_price")
    max_price_d = _decimal(max_price, "max_price")
    min_edge_d = _decimal(min_edge, "min_edge")
    min_bid_depth_d = _decimal(min_bid_depth, "min_bid_depth")
    max_city_d = _decimal(max_city_day_exposure, "max_city_day_exposure")
    max_daily_d = _decimal(max_daily_exposure, "max_daily_exposure")
    min_shares_d = _decimal(min_shares, "min_shares")
    min_notional_d = _decimal(min_notional, "min_notional")
    if depth_at_best_bid is None:
        depth_d = _ZERO
    else:
        depth_d = _decimal(depth_at_best_bid, "depth_at_best_bid")

    bid: Decimal | None = None
    if best_bid is not None and best_ask is not None:
        bid = maker_bid(best_bid, best_ask, tick_d)

    shares = 0
    cost_usd = _ZERO
    edge: Decimal | None = None
    if bid is not None and bid > _ZERO:
        shares = shares_for(bid, min_shares=min_shares_d, min_notional=min_notional_d)
        cost_usd = bid * shares
        edge = p_dec - bid

    def reject(reason: str) -> BracketDecision:
        return BracketDecision(
            maker_bid=bid,
            shares=shares,
            cost_usd=cost_usd,
            edge=edge,
            qualifies=False,
            reason_rejected=reason,
        )

    if resolution_ok is not True:
        return reject("resolution_not_ok")
    if best_bid is None or best_ask is None:
        return reject("empty_book")
    spread = _decimal(best_ask, "best_ask") - _decimal(best_bid, "best_bid")
    if spread > Decimal(max_spread_ticks) * tick_d:
        return reject("spread_too_wide")
    if depth_d < min_bid_depth_d:
        return reject("insufficient_depth")
    if bid is None:
        return reject("no_valid_maker_bid")
    if not (min_price_d <= bid <= max_price_d):
        return reject("price_out_of_band")
    assert edge is not None
    if edge < min_edge_d:
        return reject("edge_too_small")
    if city_exp + cost_usd > max_city_d:
        return reject("city_day_exposure_exceeded")
    if daily_exp + cost_usd > max_daily_d:
        return reject("daily_exposure_exceeded")

    return BracketDecision(
        maker_bid=bid,
        shares=shares,
        cost_usd=cost_usd,
        edge=edge,
        qualifies=True,
        reason_rejected=None,
    )
