import math
from decimal import Decimal

import pytest

from wedge.calibration import (
    ScoredObservation,
    brier_score,
    cluster_bootstrap,
    compute_report,
    format_report,
    log_loss,
    reliability_table,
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

GRADED_AT = "2026-12-22T12:00:00Z"


@pytest.fixture()
def conn():
    c = connect(":memory:")
    init_db(c)
    yield c
    c.close()


# --------------------------------------------------------------------------
# Seeding helpers
# --------------------------------------------------------------------------


def new_market(
    conn,
    event_id: str,
    *,
    icao: str = "KLGA",
    target_date_local: str = "2026-12-21",
    city: str = "New York",
    unit: str = "F",
) -> int:
    return insert_market(
        conn,
        event_id=event_id,
        city=city,
        icao=icao,
        target_date_local=target_date_local,
        unit=unit,
        rules_text="Highest temperature at the station.",
        rules_hash=f"hash-{event_id}",
        resolution_ok=True,
    )


def add_bracket(
    conn,
    market_id: int,
    token: str,
    *,
    label: str = "50°F to 51°F",
    low: int | None = 50,
    high: int | None = 51,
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


def add_scan(
    conn,
    market_id: int,
    *,
    bucket: str = "2026-12-21T22:30:00Z",
    scanned_at: str = "2026-12-21T22:30:00Z",
    forecast: tuple[float, float] | None = (50.0, 2.0),
) -> int:
    scan_id = get_or_create_scan(
        conn, market_id=market_id, scan_bucket=bucket, scanned_at=scanned_at
    )
    if forecast is not None:
        mu, sigma_final = forecast
        insert_forecast_run(
            conn,
            scan_id=scan_id,
            market_id=market_id,
            fetched_at=scanned_at,
            model_run_time=None,
            mu=mu,
            sigma_ens=sigma_final,
            sigma_final=sigma_final,
            n_ecmwf=1,
            n_gfs=1,
        )
    return scan_id


def add_row(
    conn,
    scan_id: int,
    bracket_id: int,
    *,
    p_model: float | None = 0.5,
    best_bid: Decimal | None = Decimal("0.49"),
    best_ask: Decimal | None = Decimal("0.51"),
    mid: Decimal | None = Decimal("0.50"),
) -> int:
    return insert_scan_row(
        conn,
        scan_id=scan_id,
        bracket_id=bracket_id,
        p_model=p_model,
        best_bid=best_bid,
        best_ask=best_ask,
        mid=mid,
        spread=None,
        depth_at_bid=None,
        qualifies=True,
    )


def add_order(
    conn,
    scan_row_id: int,
    *,
    limit_price: Decimal,
    shares: Decimal,
    status: str = "filled",
    created_at: str = "2026-12-21T22:00:00Z",
    filled_at: str | None = "2026-12-21T22:30:00Z",
) -> int:
    return insert_paper_order(
        conn,
        scan_row_id=scan_row_id,
        limit_price=limit_price,
        shares=shares,
        status=status,
        created_at=created_at,
        filled_at=filled_at if status == "filled" else None,
        fill_basis="test" if status == "filled" else None,
    )


def settle(
    conn,
    bracket_id: int,
    outcome: str,
    *,
    observed_high: float | None = 50.0,
) -> None:
    insert_settlement(
        conn,
        bracket_id=bracket_id,
        outcome=outcome,
        observed_high=observed_high,
        graded_at=GRADED_AT,
    )


# --------------------------------------------------------------------------
# Pure scoring / reliability
# --------------------------------------------------------------------------


def test_brier_score_hand_verified():
    # (0.8-1)^2 + (0.2-1)^2 + (0-1)^2 + (1-0)^2 = 0.04 + 0.64 + 1 + 1
    # mean over 4 rows = 2.68 / 4 = 0.67
    assert brier_score([0.8, 0.2, 0.0, 1.0], ["yes", "yes", "yes", "no"]) == pytest.approx(
        0.67
    )
    assert brier_score([], []) is None
    with pytest.raises(ValueError):
        brier_score([0.5], [])


def test_log_loss_hand_verified_with_zero_and_one_clamping():
    probs = [0.8, 0.2, 0.0, 1.0]
    outcomes = ["yes", "yes", "yes", "no"]
    expected = (
        -math.log(0.8)
        - math.log(0.2)
        - math.log(1e-6)
        - math.log(1e-6)
    ) / 4.0
    assert log_loss(probs, outcomes) == pytest.approx(expected)

    # p=0 and p=1 are clamped to [1e-6, 1-1e-6] before taking logs.
    assert log_loss([0.0], ["yes"]) == pytest.approx(-math.log(1e-6))
    assert log_loss([1.0], ["no"]) == pytest.approx(-math.log(1e-6))
    assert log_loss([0.0], ["no"]) == pytest.approx(-math.log(1.0 - 1e-6))
    assert log_loss([1.0], ["yes"]) == pytest.approx(-math.log(1.0 - 1e-6))
    assert log_loss([], []) is None


def test_reliability_table_ten_bins_includes_zero_and_one():
    p_model = [0.0, 0.05, 0.1, 0.95, 1.0]
    p_market = [0.2, 0.3, 0.4, 0.8, 0.9]
    outcomes = ["no", "yes", "no", "yes", "yes"]

    table = reliability_table(p_model, p_market, outcomes)
    assert len(table) == 10

    # [0.0, 0.1): two rows
    assert table[0].label == "[0.0, 0.1)"
    assert table[0].count == 2
    assert table[0].mean_p_model == pytest.approx(0.025)
    assert table[0].mean_p_market == pytest.approx(0.25)
    assert table[0].realized_frequency == pytest.approx(0.5)

    # [0.1, 0.2): one row
    assert table[1].count == 1
    assert table[1].mean_p_model == pytest.approx(0.1)
    assert table[1].mean_p_market == pytest.approx(0.4)
    assert table[1].realized_frequency == pytest.approx(0.0)

    # Empty middle bin
    assert table[5].count == 0
    assert table[5].mean_p_model is None
    assert table[5].mean_p_market is None
    assert table[5].realized_frequency is None

    # [0.9, 1.0] is closed at 1.0 and captures both 0.95 and 1.0
    assert table[9].label == "[0.9, 1.0]"
    assert table[9].count == 2
    assert table[9].mean_p_model == pytest.approx(0.975)
    assert table[9].mean_p_market == pytest.approx(0.85)
    assert table[9].realized_frequency == pytest.approx(1.0)


# --------------------------------------------------------------------------
# Database scoring, price fallback, paper P&L and edge buckets
# --------------------------------------------------------------------------


def test_market_price_falls_back_to_bid_then_ask_and_skips_missing(conn):
    market_id = new_market(conn, "fallback-event")
    bracket_id = add_bracket(conn, market_id, "fallback-token")

    scan_mid = add_scan(
        conn,
        market_id,
        bucket="2026-12-21T22:00:00Z",
        scanned_at="2026-12-21T22:00:00Z",
        forecast=None,
    )
    add_row(
        conn,
        scan_mid,
        bracket_id,
        p_model=0.9,
        best_bid=Decimal("0.59"),
        best_ask=Decimal("0.61"),
        mid=Decimal("0.60"),
    )

    scan_bid = add_scan(
        conn,
        market_id,
        bucket="2026-12-21T22:30:00Z",
        scanned_at="2026-12-21T22:30:00Z",
        forecast=None,
    )
    add_row(
        conn,
        scan_bid,
        bracket_id,
        p_model=0.9,
        best_bid=Decimal("0.40"),
        best_ask=None,
        mid=None,
    )

    scan_ask = add_scan(
        conn,
        market_id,
        bucket="2026-12-21T23:00:00Z",
        scanned_at="2026-12-21T23:00:00Z",
        forecast=None,
    )
    add_row(
        conn,
        scan_ask,
        bracket_id,
        p_model=0.9,
        best_bid=None,
        best_ask=Decimal("0.20"),
        mid=None,
    )

    # No market price at all -> excluded.
    scan_empty = add_scan(
        conn,
        market_id,
        bucket="2026-12-21T23:30:00Z",
        scanned_at="2026-12-21T23:30:00Z",
        forecast=None,
    )
    add_row(
        conn,
        scan_empty,
        bracket_id,
        p_model=0.9,
        best_bid=None,
        best_ask=None,
        mid=None,
    )

    # Missing model probability -> excluded.
    scan_no_model = add_scan(
        conn,
        market_id,
        bucket="2026-12-22T00:00:00Z",
        scanned_at="2026-12-22T00:00:00Z",
        forecast=None,
    )
    add_row(
        conn,
        scan_no_model,
        bracket_id,
        p_model=None,
        best_bid=Decimal("0.30"),
        best_ask=Decimal("0.32"),
        mid=Decimal("0.31"),
    )

    settle(conn, bracket_id, "yes", observed_high=50.0)
    report = compute_report(conn)

    assert report.settled_markets == 1
    assert report.graded_rows == 3
    assert report.scores.brier_model == pytest.approx(0.01)
    # market prices: 0.60, 0.40, 0.20 vs y=1
    assert report.scores.brier_market == pytest.approx(
        ((0.6 - 1) ** 2 + (0.4 - 1) ** 2 + (0.2 - 1) ** 2) / 3
    )


def test_paper_pnl_fill_rate_time_to_fill_and_edge_buckets(conn):
    market_id = new_market(conn, "paper-event")
    b0 = add_bracket(conn, market_id, "paper-tok-0", label="50°F to 51°F", low=50, high=51)
    b1 = add_bracket(conn, market_id, "paper-tok-1", label="52°F to 53°F", low=52, high=53)
    b2 = add_bracket(
        conn,
        market_id,
        "paper-tok-2",
        label="54°F or above",
        low=54,
        high=None,
        kind="upper",
    )

    scan_id = add_scan(conn, market_id)
    r0 = add_row(
        conn,
        scan_id,
        b0,
        p_model=0.30,
        best_bid=Decimal("0.14"),
        best_ask=Decimal("0.16"),
        mid=Decimal("0.15"),
    )
    r1 = add_row(
        conn,
        scan_id,
        b1,
        p_model=0.25,
        best_bid=Decimal("0.11"),
        best_ask=Decimal("0.13"),
        mid=Decimal("0.12"),
    )
    r2 = add_row(
        conn,
        scan_id,
        b2,
        p_model=0.46,
        best_bid=Decimal("0.19"),
        best_ask=Decimal("0.21"),
        mid=Decimal("0.20"),
    )

    # Filled winners/losers with three different claimed-edge buckets.
    add_order(
        conn,
        r0,
        limit_price=Decimal("0.15"),
        shares=Decimal("10"),
        filled_at="2026-12-21T22:30:00Z",  # 30 minutes
    )
    add_order(
        conn,
        r1,
        limit_price=Decimal("0.12"),
        shares=Decimal("10"),
        filled_at="2026-12-21T22:10:00Z",  # 10 minutes
    )
    add_order(
        conn,
        r2,
        limit_price=Decimal("0.20"),
        shares=Decimal("5"),
        filled_at="2026-12-21T22:20:00Z",  # 20 minutes
    )
    # One unfilled order counts in total_orders but not in cost/P&L.
    add_order(
        conn,
        r2,
        limit_price=Decimal("0.20"),
        shares=Decimal("5"),
        status="unfilled",
        created_at="2026-12-21T22:00:00Z",
        filled_at=None,
    )

    settle(conn, b0, "yes", observed_high=50.0)
    settle(conn, b1, "no", observed_high=50.0)
    settle(conn, b2, "no", observed_high=50.0)

    # An unsettled market's orders must not leak into the report.
    unsettled_id = new_market(conn, "unsettled-event")
    unsettled_bracket = add_bracket(conn, unsettled_id, "unsettled-tok")
    unsettled_scan = add_scan(conn, unsettled_id)
    unsettled_row = add_row(conn, unsettled_scan, unsettled_bracket)
    add_order(conn, unsettled_row, limit_price=Decimal("0.20"), shares=Decimal("99"))

    report = compute_report(conn)

    assert report.settled_markets == 1
    assert report.graded_rows == 3

    paper = report.paper
    assert paper.total_orders == 4
    assert paper.filled_orders == 3
    assert paper.fill_rate == pytest.approx(0.75)
    assert paper.wins == 1
    assert paper.losses == 2
    assert paper.win_rate == pytest.approx(1 / 3)
    # cost = 0.15*10 + 0.12*10 + 0.20*5 = 1.50 + 1.20 + 1.00 = 3.70
    assert paper.total_filled_cost == Decimal("3.70")
    # payout 10 on win; pnl = 10 - 3.70 = 6.30
    assert paper.realized_net_pnl == Decimal("6.30")
    assert paper.roi_pct == (Decimal("6.30") / Decimal("3.70")) * Decimal("100")
    assert paper.mean_time_to_fill_minutes == pytest.approx(20.0)

    buckets = {bucket.label: bucket for bucket in report.edge_buckets}
    assert set(buckets) == {"10-15%", "15-20%", "20%+"}

    b_10 = buckets["10-15%"]
    assert b_10.count == 1
    assert b_10.wins == 0
    assert b_10.mean_claimed_edge == Decimal("0.13")
    assert b_10.mean_limit_price == Decimal("0.12")
    assert b_10.realized_win_rate == Decimal("0")
    assert b_10.realized_edge == Decimal("-0.12")

    b_15 = buckets["15-20%"]
    assert b_15.count == 1
    assert b_15.wins == 1
    assert b_15.mean_claimed_edge == Decimal("0.15")
    assert b_15.mean_limit_price == Decimal("0.15")
    assert b_15.realized_win_rate == Decimal("1")
    assert b_15.realized_edge == Decimal("0.85")

    b_20 = buckets["20%+"]
    assert b_20.count == 1
    assert b_20.wins == 0
    assert b_20.mean_claimed_edge == Decimal("0.26")
    assert b_20.mean_limit_price == Decimal("0.20")
    assert b_20.realized_win_rate == Decimal("0")
    assert b_20.realized_edge == Decimal("-0.20")

    text = format_report(report)
    assert "Settled markets: 1" in text
    assert "Graded scan rows: 3" in text
    assert "Brier score" in text
    assert "Log loss" in text
    assert "Reliability" in text
    assert "Cluster bootstrap" in text
    assert "Paper trading" in text
    assert "Total orders: 4" in text
    assert "fill rate: 75.00%" in text
    assert "Realized net P&L: $6.30" in text
    assert "ROI: 170.27%" in text
    assert "Mean time-to-fill: 20.00 minutes" in text
    assert "15-20%" in text
    assert "85.00%" in text
    assert "Resolution mismatches: 0" in text


# --------------------------------------------------------------------------
# Diagnostics
# --------------------------------------------------------------------------


def test_sigma_rmse_versus_sigma_final_and_mismatch_count(conn):
    # Market 1: observed 50 inside [50, 51], mu=48 sigma=1.5 -> error +2
    m1 = new_market(conn, "diag-1", target_date_local="2026-12-21")
    b1 = add_bracket(conn, m1, "diag-tok-1", low=50, high=51)
    s1 = add_scan(conn, m1, forecast=(48.0, 1.5))
    add_row(conn, s1, b1)
    settle(conn, b1, "yes", observed_high=50.0)

    # Market 2: observed 43 outside [40, 41] -> mismatch; mu=41 sigma=2.5 -> error +2
    m2 = new_market(conn, "diag-2", target_date_local="2026-12-22")
    b2 = add_bracket(conn, m2, "diag-tok-2", low=40, high=41)
    s2 = add_scan(conn, m2, forecast=(41.0, 2.5))
    add_row(conn, s2, b2)
    settle(conn, b2, "yes", observed_high=43.0)

    # Market 3: observed_high None -> mismatch, excluded from RMSE.
    m3 = new_market(conn, "diag-3", target_date_local="2026-12-23")
    b3 = add_bracket(conn, m3, "diag-tok-3", low=30, high=31)
    s3 = add_scan(conn, m3, forecast=(32.0, 3.5))
    add_row(conn, s3, b3)
    settle(conn, b3, "yes", observed_high=None)

    report = compute_report(conn)
    diag = report.diagnostics
    assert diag.settled_city_days == 3
    assert diag.resolution_mismatches == 2
    assert diag.sigma_days == 2
    assert diag.mean_sigma_final == pytest.approx((1.5 + 2.5) / 2)
    # sqrt((2^2 + 2^2) / 2) = 2.0
    assert diag.realized_rmse == pytest.approx(2.0)


def test_diagnostics_split_by_unit_fahrenheit_and_celsius(conn):
    # F market 1: observed 52, mu 50, sigma 1.5 -> bias +2.0
    mf1 = new_market(conn, "diag-f1", icao="KLGA", unit="F", target_date_local="2026-12-21")
    bf1 = add_bracket(conn, mf1, "tok-f1", low=52, high=53)
    sf1 = add_scan(conn, mf1, forecast=(50.0, 1.5))
    add_row(conn, sf1, bf1)
    settle(conn, bf1, "yes", observed_high=52.0)

    # F market 2: observed 46, mu 45, sigma 2.5 -> bias +1.0
    mf2 = new_market(conn, "diag-f2", icao="KORD", unit="F", target_date_local="2026-12-22")
    bf2 = add_bracket(conn, mf2, "tok-f2", low=46, high=47)
    sf2 = add_scan(conn, mf2, forecast=(45.0, 2.5))
    add_row(conn, sf2, bf2)
    settle(conn, bf2, "yes", observed_high=46.0)

    # C market: observed 10, mu 9, sigma 0.8 -> bias +1.0
    mc1 = new_market(conn, "diag-c1", icao="EGLC", city="London", unit="C", target_date_local="2026-12-21")
    bc1 = add_bracket(conn, mc1, "tok-c1", label="10°C", low=10, high=10)
    sc1 = add_scan(conn, mc1, forecast=(9.0, 0.8))
    add_row(conn, sc1, bc1)
    settle(conn, bc1, "yes", observed_high=10.0)

    report = compute_report(conn)
    by_unit = {u.unit: u for u in report.diagnostics.by_unit}
    assert set(by_unit) == {"F", "C"}

    f_diag = by_unit["F"]
    assert f_diag.settled_city_days == 2
    assert f_diag.sigma_days == 2
    assert f_diag.mean_sigma_final == pytest.approx(2.0)
    assert f_diag.mean_bias == pytest.approx(1.5)
    assert f_diag.realized_rmse == pytest.approx(math.sqrt((4.0 + 1.0) / 2.0))

    c_diag = by_unit["C"]
    assert c_diag.settled_city_days == 1
    assert c_diag.sigma_days == 1
    assert c_diag.mean_sigma_final == pytest.approx(0.8)
    assert c_diag.mean_bias == pytest.approx(1.0)
    assert c_diag.realized_rmse == pytest.approx(1.0)

    text = format_report(report)
    assert "[F] days=2" in text
    assert "mean_bias (obs-mu): +1.5000" in text
    assert "[C] days=1" in text
    assert "mean_bias (obs-mu): +1.0000" in text


def test_paper_pnl_reports_clean_totals_excluding_collapsed_ask_fills(conn):
    m = new_market(conn, "pnl-clean-event")
    b_win = add_bracket(conn, m, "tok-win", label="50°F to 51°F", low=50, high=51)
    b_bad = add_bracket(conn, m, "tok-bad", label="52°F to 53°F", low=52, high=53)
    scan_id = add_scan(conn, m)
    r_win = add_row(conn, scan_id, b_win, p_model=0.35)
    r_bad = add_row(conn, scan_id, b_bad, p_model=0.45)

    # Normal fill: cost 0.20 * 5 = $1.00, wins -> +$4.00
    insert_paper_order(
        conn,
        scan_row_id=r_win,
        limit_price=Decimal("0.20"),
        shares=Decimal("5"),
        status="filled",
        created_at="2026-12-21T22:00:00Z",
        filled_at="2026-12-21T22:30:00Z",
        fill_basis="best_ask=0.19<=limit=0.20",
    )
    # Pre-fix collapsed ask fill: cost 0.34 * 5 = $1.70, loses -> -$1.70
    insert_paper_order(
        conn,
        scan_row_id=r_bad,
        limit_price=Decimal("0.34"),
        shares=Decimal("5"),
        status="filled",
        created_at="2026-12-21T22:00:00Z",
        filled_at="2026-12-21T22:30:00Z",
        fill_basis="best_ask=0.001<=limit=0.34",
    )
    settle(conn, b_win, "yes", observed_high=50.0)
    settle(conn, b_bad, "no", observed_high=50.0)

    report = compute_report(conn)
    paper = report.paper
    assert paper.filled_orders == 2
    assert paper.total_filled_cost == Decimal("2.70")
    assert paper.realized_net_pnl == Decimal("2.30")
    assert paper.collapsed_ask_fills == 1
    assert paper.clean_filled_orders == 1
    assert paper.clean_wins == 1
    assert paper.clean_losses == 0
    assert paper.clean_total_filled_cost == Decimal("1.00")
    assert paper.clean_realized_net_pnl == Decimal("4.00")
    assert paper.clean_roi_pct == Decimal("400.00")

    text = format_report(report)
    assert "Excl. collapsed-ask fills (<0.03): 1 filled (excluded: 1)" in text
    assert "net P&L: $4.00" in text


def test_regime_scores_split_pre_day_and_same_day_with_truncated_count(conn):
    m = new_market(conn, "regime-event", icao="KLGA", target_date_local="2026-12-21", unit="F")
    b = add_bracket(conn, m, "tok-reg", label="50°F to 51°F", low=50, high=51)

    # Pre-day in NYC (2026-12-20T22:00Z = 17:00 EST on Dec 20)
    pre_scan = add_scan(
        conn,
        m,
        bucket="2026-12-20T22:00:00Z",
        scanned_at="2026-12-20T22:00:00Z",
        forecast=(50.0, 2.0),
    )
    add_row(conn, pre_scan, b, p_model=0.6, best_bid=Decimal("0.49"), best_ask=Decimal("0.51"), mid=Decimal("0.50"))

    # Same-day in NYC (2026-12-21T16:00Z = 11:00 EST on Dec 21) with running_max set
    same_scan = get_or_create_scan(
        conn,
        market_id=m,
        scan_bucket="2026-12-21T16:00:00Z",
        scanned_at="2026-12-21T16:00:00Z",
    )
    insert_forecast_run(
        conn,
        scan_id=same_scan,
        market_id=m,
        fetched_at="2026-12-21T16:00:00Z",
        model_run_time=None,
        mu=50.0,
        sigma_ens=1.5,
        sigma_final=1.5,
        n_ecmwf=1,
        n_gfs=1,
        running_max=48.0,
    )
    add_row(conn, same_scan, b, p_model=0.9, best_bid=Decimal("0.79"), best_ask=Decimal("0.81"), mid=Decimal("0.80"))

    settle(conn, b, "yes", observed_high=50.0)
    report = compute_report(conn)
    by_regime = {r.regime: r for r in report.regime_scores}
    assert by_regime["pre_day"].n_rows == 1
    assert by_regime["pre_day"].n_truncated_rows == 0
    assert by_regime["pre_day"].brier_model == pytest.approx(0.16)
    assert by_regime["same_day"].n_rows == 1
    assert by_regime["same_day"].n_truncated_rows == 1
    assert by_regime["same_day"].brier_model == pytest.approx(0.01)

    text = format_report(report)
    assert "By timing regime:" in text
    assert "pre_day  (n=1)" in text
    assert "same_day (n=1, truncated=1)" in text


def test_partial_settlement_market_is_excluded_entirely(conn):
    market_id = new_market(conn, "partial-event")
    b0 = add_bracket(conn, market_id, "partial-tok-0", low=50, high=51)
    add_bracket(conn, market_id, "partial-tok-1", low=52, high=53)
    scan_id = add_scan(conn, market_id)
    row = add_row(conn, scan_id, b0, p_model=0.9)
    add_order(conn, row, limit_price=Decimal("0.20"), shares=Decimal("5"))
    settle(conn, b0, "yes", observed_high=50.0)
    # Second bracket intentionally left unsettled.

    report = compute_report(conn)
    assert report.settled_markets == 0
    assert report.graded_rows == 0
    assert report.paper.total_orders == 0
    assert report.scores.brier_model is None
    assert report.diagnostics.settled_city_days == 0


# --------------------------------------------------------------------------
# Bootstrap
# --------------------------------------------------------------------------


def test_cluster_bootstrap_deterministic_and_positive_when_model_beats_market():
    clusters = [
        [ScoredObservation(market_id=1, p_model=0.95, p_market=0.50, y=1.0)],
        [ScoredObservation(market_id=2, p_model=0.90, p_market=0.40, y=1.0)],
        [ScoredObservation(market_id=3, p_model=0.85, p_market=0.60, y=1.0)],
        [ScoredObservation(market_id=4, p_model=0.92, p_market=0.45, y=1.0)],
    ]

    first = cluster_bootstrap(clusters, iterations=1000, seed=7)
    second = cluster_bootstrap(clusters, iterations=1000, seed=7)
    assert first == second
    assert first.iterations == 1000
    assert first.seed == 7
    assert first.brier_improvement_ci is not None
    assert first.log_loss_improvement_ci is not None
    assert first.brier_improvement_ci[0] > 0.0
    assert first.log_loss_improvement_ci[0] > 0.0
    assert first.brier_gate_passed is True
    assert first.log_loss_gate_passed is True
    assert first.gate_passed is True

    worse = cluster_bootstrap(
        [
            [ScoredObservation(market_id=1, p_model=0.10, p_market=0.90, y=1.0)],
        ],
        iterations=200,
        seed=3,
    )
    assert worse.brier_improvement_ci is not None
    assert worse.log_loss_improvement_ci is not None
    assert worse.brier_improvement_ci[0] < 0.0
    assert worse.log_loss_improvement_ci[0] < 0.0
    assert worse.gate_passed is False


def test_compute_report_uses_settled_city_day_clusters_for_bootstrap(conn):
    # Four settled city-days where the model is much better than market mids.
    for i, (p_model, mid) in enumerate(
        [
            (0.95, Decimal("0.50")),
            (0.90, Decimal("0.40")),
            (0.85, Decimal("0.60")),
            (0.92, Decimal("0.45")),
        ]
    ):
        market_id = new_market(
            conn,
            f"boot-event-{i}",
            target_date_local=f"2026-12-2{i}",
        )
        bracket_id = add_bracket(
            conn,
            market_id,
            f"boot-tok-{i}",
            label="50°F to 51°F",
            low=50,
            high=51,
        )
        scan_id = add_scan(
            conn,
            market_id,
            bucket=f"2026-12-2{i}T22:30:00Z",
            scanned_at=f"2026-12-2{i}T22:30:00Z",
            forecast=(50.0, 2.0),
        )
        add_row(
            conn,
            scan_id,
            bracket_id,
            p_model=p_model,
            best_bid=mid - Decimal("0.01"),
            best_ask=mid + Decimal("0.01"),
            mid=mid,
        )
        settle(conn, bracket_id, "yes", observed_high=50.0)

    first = compute_report(conn, seed=42)
    second = compute_report(conn, seed=42)
    assert first.bootstrap == second.bootstrap
    assert first.bootstrap.iterations == 1000
    assert first.bootstrap.seed == 42
    assert first.bootstrap.brier_improvement_ci[0] > 0.0
    assert first.bootstrap.log_loss_improvement_ci[0] > 0.0
    assert first.bootstrap.gate_passed is True
    assert first.scores.brier_improvement > 0.0
    assert first.scores.log_loss_improvement > 0.0


# --------------------------------------------------------------------------
# Empty / zero-settled reports
# --------------------------------------------------------------------------


def test_empty_db_report_is_graceful(conn):
    report = compute_report(conn)
    assert report.settled_markets == 0
    assert report.graded_rows == 0
    assert report.scores.n_rows == 0
    assert report.scores.brier_model is None
    assert report.scores.brier_market is None
    assert report.scores.log_loss_model is None
    assert report.scores.log_loss_market is None
    assert len(report.scores.reliability) == 10
    assert all(bin_row.count == 0 for bin_row in report.scores.reliability)

    assert report.paper.total_orders == 0
    assert report.paper.filled_orders == 0
    assert report.paper.fill_rate == 0.0
    assert report.paper.wins == 0
    assert report.paper.losses == 0
    assert report.paper.win_rate == 0.0
    assert report.paper.total_filled_cost == Decimal("0")
    assert report.paper.realized_net_pnl == Decimal("0")
    assert report.paper.roi_pct == Decimal("0")
    assert report.paper.mean_time_to_fill_minutes is None

    assert [bucket.label for bucket in report.edge_buckets] == [
        "10-15%",
        "15-20%",
        "20%+",
    ]
    assert all(bucket.count == 0 for bucket in report.edge_buckets)
    assert all(bucket.mean_claimed_edge is None for bucket in report.edge_buckets)

    assert report.diagnostics.settled_city_days == 0
    assert report.diagnostics.resolution_mismatches == 0
    assert report.diagnostics.mean_sigma_final is None
    assert report.diagnostics.realized_rmse is None

    assert report.bootstrap.brier_improvement_ci is None
    assert report.bootstrap.log_loss_improvement_ci is None
    assert report.bootstrap.gate_passed is False

    text = format_report(report)
    assert "no settled markets" in text
    assert "Settled markets: 0" in text
    assert "Brier score" in text
    assert "Log loss" in text
    assert "Reliability" in text
    assert "Cluster bootstrap" in text
    assert "Paper trading" in text
    assert "Edge buckets" in text
    assert "Diagnostics" in text
    assert "Resolution mismatches: 0" in text
    assert "n/a" in text
