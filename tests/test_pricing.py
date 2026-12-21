from dataclasses import FrozenInstanceError
from decimal import Decimal

import pytest

from wedge.config import (
    BANKROLL_USD,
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
from wedge.pricing import BracketDecision, evaluate_bracket, maker_bid, shares_for

D = Decimal
TICK = Decimal("0.01")


def eval_kwargs(**overrides):
    kwargs = dict(
        resolution_ok=True,
        best_bid=Decimal("0.20"),
        best_ask=Decimal("0.22"),
        tick=Decimal("0.01"),
        depth_at_best_bid=Decimal("10"),
        p_model=0.50,
        current_city_day_exposure=Decimal("0"),
        current_daily_exposure=Decimal("0"),
    )
    kwargs.update(overrides)
    return kwargs


# --------------------------------------------------------------------------
# Config constants
# --------------------------------------------------------------------------


def test_strategy_constants_are_exact_decimals():
    for value, expected in [
        (MIN_PRICE, "0.15"),
        (MAX_PRICE, "0.35"),
        (MIN_EDGE, "0.10"),
        (MIN_BID_DEPTH, "5"),
        (BANKROLL_USD, "50.00"),
        (MAX_CITY_DAY_EXPOSURE_USD, "3.50"),
        (MAX_DAILY_EXPOSURE_USD, "10.00"),
        (DEFAULT_MIN_SHARES, "5"),
        (MIN_NOTIONAL_USD, "1.00"),
    ]:
        assert isinstance(value, Decimal)
        assert value == Decimal(expected)
    assert isinstance(MAX_SPREAD_TICKS, int)
    assert MAX_SPREAD_TICKS == 4


# --------------------------------------------------------------------------
# maker_bid
# --------------------------------------------------------------------------


def test_maker_bid_joins_top_of_book_on_one_tick_spread():
    assert maker_bid(D("0.20"), D("0.21"), TICK) == D("0.20")
    # spread less than one tick also joins best bid
    assert maker_bid(D("0.20"), D("0.205"), TICK) == D("0.20")


def test_maker_bid_improves_by_one_tick_on_multi_tick_spread():
    assert maker_bid(D("0.20"), D("0.25"), TICK) == D("0.21")
    assert maker_bid(D("0.20"), D("0.22"), TICK) == D("0.21")
    assert maker_bid(D("0.20"), D("0.70"), TICK) == D("0.21")
    # smaller tick size and custom tick values
    assert maker_bid(D("0.732"), D("0.734"), D("0.001")) == D("0.733")


def test_maker_bid_returns_none_for_empty_sides():
    assert maker_bid(None, None, TICK) is None
    assert maker_bid(D("0.20"), None, TICK) is None
    assert maker_bid(None, D("0.21"), TICK) is None


def test_maker_bid_returns_none_for_locked_or_crossed_book():
    assert maker_bid(D("0.20"), D("0.20"), TICK) is None  # locked
    assert maker_bid(D("0.25"), D("0.20"), TICK) is None  # crossed
    assert maker_bid(D("0.205"), D("0.20"), TICK) is None  # crossed


def test_maker_bid_returns_none_if_improved_bid_non_positive():
    # bid -0.02, ask 0.10, tick 0.02 => candidate = 0.00 not > 0
    assert maker_bid(D("-0.02"), D("0.10"), D("0.02")) is None
    # negative bid with larger tick => candidate negative
    assert maker_bid(D("-0.05"), D("0.10"), TICK) is None


@pytest.mark.parametrize("bad_tick", [D("0"), D("-0.01"), D("NaN"), D("Infinity")])
def test_maker_bid_rejects_invalid_tick(bad_tick):
    with pytest.raises(ValueError):
        maker_bid(D("0.20"), D("0.25"), bad_tick)


# --------------------------------------------------------------------------
# shares_for
# --------------------------------------------------------------------------


def test_shares_for_exact_boundary_math():
    # $0.20 -> 5 shares = $1.00 exactly
    assert shares_for(D("0.20")) == 5
    assert D("0.20") * shares_for(D("0.20")) == D("1.00")

    # $0.15 -> ceil(6.666...) = 7 shares = $1.05
    assert shares_for(D("0.15")) == 7
    assert D("0.15") * shares_for(D("0.15")) == D("1.05")

    # $0.35 -> ceil(2.857...) = 3, but min_shares=5 dominates -> 5 shares = $1.75
    assert shares_for(D("0.35")) == 5
    assert D("0.35") * shares_for(D("0.35")) == D("1.75")


def test_shares_for_more_exact_decimal_cases():
    assert shares_for(D("0.10")) == 10  # exactly $1.00
    assert shares_for(D("0.25")) == 5  # notional ceil 4, min_shares 5
    assert shares_for(D("0.50")) == 5  # min_shares dominates
    # exact integer ratio must not drift up by one from division rounding
    assert shares_for(D("0.30"), min_notional=D("3.00")) == 10
    assert shares_for(D("0.03"), min_notional=D("0.90")) == 30
    assert shares_for(D("0.15"), min_notional=D("1.05")) == 7
    # repeating decimals round upward correctly
    assert shares_for(D("0.07"), min_notional=D("1.00")) == 15
    # custom minimums
    assert shares_for(D("0.50"), min_shares=D("2"), min_notional=D("1.00")) == 2
    assert shares_for(D("0.20"), min_shares=D("10"), min_notional=D("1.00")) == 10
    assert shares_for(D("0.20"), min_shares=D("5.1"), min_notional=D("1.00")) == 6
    assert shares_for(D("0.20"), min_shares=D("5"), min_notional=D("0")) == 5


@pytest.mark.parametrize("bad_bid", [D("0"), D("-0.10"), D("NaN"), D("Infinity")])
def test_shares_for_rejects_invalid_bid(bad_bid):
    with pytest.raises(ValueError):
        shares_for(bad_bid)


def test_shares_for_rejects_negative_minimums():
    with pytest.raises(ValueError):
        shares_for(D("0.20"), min_shares=D("-1"))
    with pytest.raises(ValueError):
        shares_for(D("0.20"), min_notional=D("-0.01"))


# --------------------------------------------------------------------------
# evaluate_bracket — qualifying path
# --------------------------------------------------------------------------


def test_qualifying_bracket_path():
    decision = evaluate_bracket(**eval_kwargs())
    assert isinstance(decision, BracketDecision)
    assert decision.qualifies is True
    assert decision.reason_rejected is None
    assert decision.maker_bid == D("0.21")
    # ceil(1.00 / 0.21) = ceil(4.7619) = 5; min_shares 5
    assert decision.shares == 5
    assert decision.cost_usd == D("1.05")
    assert decision.edge == D("0.29")  # 0.50 - 0.21
    with pytest.raises(FrozenInstanceError):
        decision.qualifies = False  # type: ignore[misc]


def test_qualifying_boundaries_inclusive():
    # maker_bid exactly MIN_PRICE (0.15): bid 0.14 ask 0.18 spread=4 ticks => +tick = 0.15
    at_min = evaluate_bracket(
        **eval_kwargs(best_bid=D("0.14"), best_ask=D("0.18"), p_model=0.50)
    )
    assert at_min.qualifies is True and at_min.maker_bid == D("0.15")
    assert at_min.shares == 7 and at_min.cost_usd == D("1.05")
    assert at_min.edge == D("0.35")

    # maker_bid exactly MAX_PRICE (0.35): bid 0.34 ask 0.38 spread=4 ticks => +tick = 0.35
    at_max = evaluate_bracket(
        **eval_kwargs(best_bid=D("0.34"), best_ask=D("0.38"), p_model=0.45)
    )
    assert at_max.qualifies is True and at_max.maker_bid == D("0.35")
    assert at_max.shares == 5 and at_max.cost_usd == D("1.75")
    assert at_max.edge == D("0.10")  # exactly MIN_EDGE

    # spread exactly MAX_SPREAD_TICKS * tick passes
    at_spread = evaluate_bracket(
        **eval_kwargs(best_bid=D("0.18"), best_ask=D("0.22"), p_model=0.50)
    )
    assert at_spread.qualifies is True and at_spread.maker_bid == D("0.19")

    # depth exactly MIN_BID_DEPTH passes
    at_depth = evaluate_bracket(**eval_kwargs(depth_at_best_bid=D("5")))
    assert at_depth.qualifies is True

    # edge exactly MIN_EDGE passes (0.31 - 0.21 == 0.10)
    at_edge = evaluate_bracket(**eval_kwargs(p_model=0.31))
    assert at_edge.qualifies is True and at_edge.edge == D("0.10")

    # exposure exactly at caps passes (cost 1.05)
    at_city = evaluate_bracket(
        **eval_kwargs(current_city_day_exposure=D("2.45"))
    )
    assert at_city.qualifies is True
    at_daily = evaluate_bracket(
        **eval_kwargs(current_daily_exposure=D("8.95"))
    )
    assert at_daily.qualifies is True


# --------------------------------------------------------------------------
# evaluate_bracket — every rejection reason individually
# --------------------------------------------------------------------------


def test_reject_resolution_not_ok():
    d = evaluate_bracket(**eval_kwargs(resolution_ok=False))
    assert d.qualifies is False
    assert d.reason_rejected == "resolution_not_ok"


@pytest.mark.parametrize(
    "book_overrides",
    [
        {"best_bid": None, "best_ask": D("0.22")},
        {"best_bid": D("0.20"), "best_ask": None},
        {"best_bid": None, "best_ask": None},
    ],
)
def test_reject_empty_book(book_overrides):
    d = evaluate_bracket(**eval_kwargs(**book_overrides))
    assert d.qualifies is False
    assert d.reason_rejected == "empty_book"
    assert d.maker_bid is None
    assert d.shares == 0
    assert d.cost_usd == D("0")
    assert d.edge is None


def test_reject_spread_too_wide():
    # spread 0.05 > 4 * 0.01; maker_bid would be 0.18 (in band) if spread passed
    d = evaluate_bracket(
        **eval_kwargs(best_bid=D("0.17"), best_ask=D("0.22"), p_model=0.50)
    )
    assert d.qualifies is False
    assert d.reason_rejected == "spread_too_wide"
    # larger tick widens allowed spread: 0.05 <= 4 * 0.02
    d_wide_tick = evaluate_bracket(
        **eval_kwargs(
            best_bid=D("0.17"), best_ask=D("0.22"), tick=D("0.02"), p_model=0.50
        )
    )
    assert d_wide_tick.qualifies is True


def test_reject_insufficient_depth():
    d = evaluate_bracket(**eval_kwargs(depth_at_best_bid=D("4.99")))
    assert d.qualifies is False
    assert d.reason_rejected == "insufficient_depth"
    d_zero = evaluate_bracket(**eval_kwargs(depth_at_best_bid=D("0")))
    assert d_zero.reason_rejected == "insufficient_depth"


@pytest.mark.parametrize(
    "best_bid, best_ask",
    [(D("0.22"), D("0.22")), (D("0.25"), D("0.20")), (D("0.21"), D("0.21"))],
)
def test_reject_no_valid_maker_bid(best_bid, best_ask):
    d = evaluate_bracket(
        **eval_kwargs(best_bid=best_bid, best_ask=best_ask, p_model=0.50)
    )
    assert d.qualifies is False
    assert d.reason_rejected == "no_valid_maker_bid"
    assert d.maker_bid is None
    assert d.shares == 0
    assert d.cost_usd == D("0")
    assert d.edge is None


def test_reject_price_out_of_band():
    # maker_bid 0.11 < 0.15; spread 0.04 <= 4 ticks
    too_low = evaluate_bracket(
        **eval_kwargs(best_bid=D("0.10"), best_ask=D("0.14"), p_model=0.50)
    )
    assert too_low.qualifies is False
    assert too_low.reason_rejected == "price_out_of_band"
    assert too_low.maker_bid == D("0.11")

    # maker_bid 0.36 > 0.35; spread 0.04 <= 4 ticks
    too_high = evaluate_bracket(
        **eval_kwargs(best_bid=D("0.35"), best_ask=D("0.39"), p_model=0.50)
    )
    assert too_high.qualifies is False
    assert too_high.reason_rejected == "price_out_of_band"
    assert too_high.maker_bid == D("0.36")


def test_reject_edge_too_small():
    # edge = 0.30 - 0.21 = 0.09 < 0.10
    d = evaluate_bracket(**eval_kwargs(p_model=0.30))
    assert d.qualifies is False
    assert d.reason_rejected == "edge_too_small"
    assert d.edge == D("0.09")
    # edge exactly 0.10 qualifies (tested above), just below fails
    d2 = evaluate_bracket(**eval_kwargs(p_model=0.309))
    assert d2.reason_rejected == "edge_too_small"


def test_reject_city_day_exposure_exceeded():
    # cost is 1.05; 2.46 + 1.05 = 3.51 > 3.50
    d = evaluate_bracket(**eval_kwargs(current_city_day_exposure=D("2.46")))
    assert d.qualifies is False
    assert d.reason_rejected == "city_day_exposure_exceeded"
    assert d.cost_usd == D("1.05")


def test_reject_daily_exposure_exceeded():
    # cost is 1.05; 8.96 + 1.05 = 10.01 > 10.00
    d = evaluate_bracket(**eval_kwargs(current_daily_exposure=D("8.96")))
    assert d.qualifies is False
    assert d.reason_rejected == "daily_exposure_exceeded"
    assert d.cost_usd == D("1.05")


# --------------------------------------------------------------------------
# Deterministic rule precedence when multiple rules fail
# --------------------------------------------------------------------------


def test_rejection_reason_follows_deterministic_rule_order():
    # 1. resolution_not_ok beats empty_book / everything else
    d = evaluate_bracket(
        **eval_kwargs(
            resolution_ok=False,
            best_bid=None,
            best_ask=None,
            depth_at_best_bid=D("0"),
        )
    )
    assert d.reason_rejected == "resolution_not_ok"

    # 2. empty_book beats spread/depth
    d = evaluate_bracket(
        **eval_kwargs(best_bid=None, best_ask=None, depth_at_best_bid=D("0"))
    )
    assert d.reason_rejected == "empty_book"

    # 3. spread_too_wide beats insufficient_depth
    d = evaluate_bracket(
        **eval_kwargs(
            best_bid=D("0.17"), best_ask=D("0.22"), depth_at_best_bid=D("0")
        )
    )
    assert d.reason_rejected == "spread_too_wide"

    # 4. insufficient_depth beats no_valid_maker_bid
    d = evaluate_bracket(
        **eval_kwargs(
            best_bid=D("0.22"), best_ask=D("0.22"), depth_at_best_bid=D("1")
        )
    )
    assert d.reason_rejected == "insufficient_depth"

    # 5. no_valid_maker_bid beats price_out_of_band / edge
    d = evaluate_bracket(
        **eval_kwargs(
            best_bid=D("0.25"), best_ask=D("0.20"), p_model=0.25
        )
    )
    assert d.reason_rejected == "no_valid_maker_bid"

    # 6. price_out_of_band beats edge_too_small
    d = evaluate_bracket(
        **eval_kwargs(best_bid=D("0.10"), best_ask=D("0.14"), p_model=0.01)
    )
    assert d.reason_rejected == "price_out_of_band"

    # 7. edge_too_small beats exposure caps
    d = evaluate_bracket(
        **eval_kwargs(
            p_model=0.25,
            current_city_day_exposure=D("100"),
            current_daily_exposure=D("100"),
        )
    )
    assert d.reason_rejected == "edge_too_small"

    # 8. city_day_exposure_exceeded beats daily_exposure_exceeded
    d = evaluate_bracket(
        **eval_kwargs(
            current_city_day_exposure=D("100"),
            current_daily_exposure=D("100"),
        )
    )
    assert d.reason_rejected == "city_day_exposure_exceeded"

    # 9. only daily fails
    d = evaluate_bracket(
        **eval_kwargs(
            current_city_day_exposure=D("0"),
            current_daily_exposure=D("100"),
        )
    )
    assert d.reason_rejected == "daily_exposure_exceeded"
