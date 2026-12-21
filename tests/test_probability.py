import json
import math
import statistics
from pathlib import Path

import pytest

from wedge.forecast import EnsembleForecast, parse_ensemble_payload
from wedge.gamma import parse_event
from wedge.probability import (
    ForecastDistribution,
    GaussianModelV1,
    ProbabilityModel,
    bracket_prob,
    norm_cdf,
)
from wedge.rules import ParsedBracket, parse_bracket_label
from wedge.stations import STATIONS

FIXTURES = Path(__file__).parent / "fixtures"
KLGA = STATIONS["KLGA"]
EGLC = STATIONS["EGLC"]


def make_forecast(
    station,
    ecmwf: list[float],
    gfs: list[float],
    *,
    target_date: str = "2026-12-21",
) -> EnsembleForecast:
    return EnsembleForecast(
        icao=station.icao,
        target_date_local=target_date,
        unit=station.unit,
        ecmwf_maxes=list(ecmwf),
        gfs_maxes=list(gfs),
        fetched_at="2026-12-21T15:00:00Z",
        model_run_time=None,
        n_hours=24,
    )


def load_event_brackets(fixture_name: str):
    raw = json.loads((FIXTURES / fixture_name).read_text(encoding="utf-8"))
    spec = parse_event(raw)
    return spec.station, [m.bracket for m in spec.brackets]


# --------------------------------------------------------------------------
# norm_cdf
# --------------------------------------------------------------------------


def test_norm_cdf_known_values_and_symmetry():
    assert norm_cdf(0.0) == 0.5
    assert norm_cdf(-math.inf) == 0.0
    assert norm_cdf(math.inf) == 1.0
    assert norm_cdf(1.96) == pytest.approx(0.9750021048517795, abs=1e-15)
    for x in (-3.5, -1.0, -0.25, 0.75, 2.2, 6.0):
        assert norm_cdf(x) + norm_cdf(-x) == pytest.approx(1.0, abs=1e-15)


# --------------------------------------------------------------------------
# Continuity correction checks
# --------------------------------------------------------------------------


def test_continuity_correction_2f_range():
    mu, sigma = 70.0, 2.0
    p = bracket_prob(mu, sigma, 70, 71, "closed")
    expected = norm_cdf((71 + 0.5 - mu) / sigma) - norm_cdf((70 - 0.5 - mu) / sigma)
    assert p == pytest.approx(expected, abs=1e-15)
    # also explicitly [69.5, 71.5] != continuity-uncorrected [70, 71]
    explicit = norm_cdf((71.5 - mu) / sigma) - norm_cdf((69.5 - mu) / sigma)
    assert p == pytest.approx(explicit, abs=1e-15)
    uncorrected = norm_cdf((71 - mu) / sigma) - norm_cdf((70 - mu) / sigma)
    assert abs(p - uncorrected) > 1e-2


def test_continuity_correction_1c_singleton():
    mu, sigma = 4.0, 1.0
    p = bracket_prob(mu, sigma, 4, 4, "closed")
    expected = norm_cdf((4 + 0.5 - mu) / sigma) - norm_cdf((4 - 0.5 - mu) / sigma)
    assert p == pytest.approx(expected, abs=1e-15)
    assert p == pytest.approx(2.0 * norm_cdf(0.5) - 1.0, abs=1e-15)
    assert p == pytest.approx(0.38292492254802624, abs=1e-12)


def test_continuity_correction_lower_and_upper():
    mu, sigma = 37.0, 2.0
    lower = bracket_prob(mu, sigma, None, 37, "lower")
    assert lower == pytest.approx(norm_cdf((37 + 0.5 - mu) / sigma), abs=1e-15)
    upper = bracket_prob(mu, sigma, 38, None, "upper")
    assert upper == pytest.approx(
        1.0 - norm_cdf((38 - 0.5 - mu) / sigma), abs=1e-15
    )
    # boundary split at 37.5: lower + upper partition 1
    assert lower + upper == pytest.approx(1.0, abs=1e-15)


# --------------------------------------------------------------------------
# Full tiled market sums
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "fixture_name, members",
    [
        ("gamma_event_nyc_2026-12-21.json", [50.0, 51.0, 52.0, 53.0, 54.0]),
        ("gamma_event_chicago_2026-12-21.json", [43.0, 44.0, 45.0, 46.0, 47.0]),
        ("gamma_event_london_2026-12-21.json", [8.5, 9.0, 9.5, 10.0, 10.5]),
    ],
)
def test_tiled_market_probabilities_sum_to_one(fixture_name, members):
    station, brackets = load_event_brackets(fixture_name)
    forecast = make_forecast(station, members[:3], members[3:])
    dist = GaussianModelV1().predict(forecast, station, brackets)
    assert len(dist.probabilities) == len(brackets) >= 10
    assert all(math.isfinite(p) and 0.0 <= p <= 1.0 for p in dist.probabilities)
    assert sum(dist.probabilities) == pytest.approx(1.0, abs=1e-12)


def test_tiled_us_2f_sum_with_real_klga_ensemble_fixture():
    raw = json.loads(
        (FIXTURES / "open_meteo_klga.json").read_text(encoding="utf-8")
    )
    forecast = parse_ensemble_payload(
        raw, KLGA, "2026-12-21", fetched_at="2026-12-21T15:00:00Z"
    )
    station, brackets = load_event_brackets("gamma_event_nyc_2026-12-21.json")
    dist = GaussianModelV1().predict(forecast, station, brackets)
    assert dist.n_members == 80
    assert dist.n_ecmwf == 50
    assert dist.n_gfs == 30
    assert sum(dist.probabilities) == pytest.approx(1.0, abs=1e-12)


@pytest.mark.parametrize("extreme_mu", [0.0, 150.0])
def test_tiled_market_sum_still_one_at_extreme_mu(extreme_mu):
    station, brackets = load_event_brackets("gamma_event_nyc_2026-12-21.json")
    forecast = make_forecast(station, [extreme_mu] * 3, [extreme_mu] * 2)
    dist = GaussianModelV1().predict(forecast, station, brackets)
    assert all(math.isfinite(p) and 0.0 <= p <= 1.0 for p in dist.probabilities)
    assert sum(dist.probabilities) == pytest.approx(1.0, abs=1e-12)


# --------------------------------------------------------------------------
# Monotonicity in mu
# --------------------------------------------------------------------------


def test_lower_tail_decreases_and_upper_tail_increases_with_mu():
    lower_mus = [25.0, 30.0, 33.0, 35.0, 37.0, 39.0, 41.0]
    lower = [bracket_prob(m, 2.0, None, 37, "lower") for m in lower_mus]
    assert all(a > b for a, b in zip(lower, lower[1:]))

    upper_mus = [34.0, 36.0, 38.0, 40.0, 42.0, 45.0, 50.0]
    upper = [bracket_prob(m, 2.0, 38, None, "upper") for m in upper_mus]
    assert all(a < b for a, b in zip(upper, upper[1:]))

    # closed bracket probability is unimodal: rises to its center then falls
    closed_mus = [44.0, 46.0, 48.0, 50.5, 53.0, 55.0, 57.0]
    closed = [bracket_prob(m, 1.5, 50, 51, "closed") for m in closed_mus]
    peak = max(range(len(closed_mus)), key=lambda i: closed[i])
    assert closed_mus[peak] == 50.5
    assert all(a < b for a, b in zip(closed[:peak], closed[1 : peak + 1]))
    assert all(a > b for a, b in zip(closed[peak:], closed[peak + 1 :]))


# --------------------------------------------------------------------------
# Symmetry around bracket midpoints
# --------------------------------------------------------------------------


def test_symmetric_distribution_around_midpoints():
    mu, sigma = 10.0, 1.5
    # [8, 9] has corrected bounds [7.5, 9.5], center 8.5;
    # mirror around 10 is [10.5, 12.5] -> [11, 12]
    p_left = bracket_prob(mu, sigma, 8, 9, "closed")
    p_right = bracket_prob(mu, sigma, 11, 12, "closed")
    assert p_left == pytest.approx(p_right, abs=1e-15)
    # lower <= 9 cuts at 9.5; mirror upper >= 11 cuts at 10.5
    assert bracket_prob(mu, sigma, None, 9, "lower") == pytest.approx(
        bracket_prob(mu, sigma, 11, None, "upper"), abs=1e-15
    )
    # closed bracket centered on mu: [4, 5] -> [3.5, 5.5] center 4.5
    centered = bracket_prob(4.5, 1.0, 4, 5, "closed")
    assert centered == pytest.approx(2.0 * norm_cdf(1.0) - 1.0, abs=1e-15)
    # lower and upper at the split point mu=9.5 are exact halves
    split = 9.5
    assert bracket_prob(split, sigma, None, 9, "lower") == pytest.approx(
        0.5, abs=1e-15
    )
    assert bracket_prob(split, sigma, 10, None, "upper") == pytest.approx(
        0.5, abs=1e-15
    )
    assert bracket_prob(mu, sigma, None, 9, "lower") == pytest.approx(
        norm_cdf((9.5 - mu) / sigma), abs=1e-15
    )


def test_london_tiled_probabilities_mirror_around_mu_8():
    station, brackets = load_event_brackets("gamma_event_london_2026-12-21.json")
    assert station.unit == "C"
    by_key = {(b.kind, b.low, b.high): b for b in brackets}
    mu, sigma = 8.0, 1.5
    probs = {
        key: bracket_prob(mu, sigma, b.low, b.high, b.kind)
        for key, b in by_key.items()
    }
    # market spans corrected cutoff boundaries 3.5 .. 12.5, centered at 8.0
    assert probs[("lower", None, 3)] == pytest.approx(
        probs[("upper", 13, None)], abs=1e-15
    )
    for low_k, mirror_low in [(4, 12), (5, 11), (6, 10), (7, 9)]:
        assert probs[("closed", low_k, low_k)] == pytest.approx(
            probs[("closed", mirror_low, mirror_low)], abs=1e-14
        )
    # center singleton around its midpoint: [7.5, 8.5] at mu=8
    assert probs[("closed", 8, 8)] == pytest.approx(
        2.0 * norm_cdf(0.5 / sigma) - 1.0, abs=1e-15
    )
    assert sum(probs.values()) == pytest.approx(1.0, abs=1e-12)


# --------------------------------------------------------------------------
# Very small sigma and validation errors
# --------------------------------------------------------------------------


def test_very_small_sigma_is_finite_and_bounded():
    sigma = 1e-6
    cases = [
        bracket_prob(70.0, sigma, 70, 71, "closed"),
        bracket_prob(72.0, sigma, 70, 71, "closed"),
        bracket_prob(69.5, sigma, 70, 71, "closed"),
        bracket_prob(70.0, sigma, None, 37, "lower"),
        bracket_prob(70.0, sigma, 38, None, "upper"),
        bracket_prob(1e9, sigma, None, 1, "lower"),
        bracket_prob(-1e9, sigma, None, 1, "lower"),
        bracket_prob(1e9, sigma, 0, None, "upper"),
    ]
    assert all(math.isfinite(p) for p in cases)
    assert all(0.0 <= p <= 1.0 for p in cases)
    assert cases[0] == 1.0
    assert cases[1] == 0.0
    assert cases[3] == 0.0
    assert cases[4] == 1.0
    assert cases[5] == 0.0
    assert cases[6] == 1.0
    assert cases[7] == 1.0


@pytest.mark.parametrize("bad_sigma", [0.0, -1.0, -1e-9, math.nan, math.inf, -math.inf])
def test_bracket_prob_rejects_non_positive_or_non_finite_sigma(bad_sigma):
    with pytest.raises(ValueError):
        bracket_prob(70.0, bad_sigma, 70, 71, "closed")


@pytest.mark.parametrize("bad_mu", [math.nan, math.inf, -math.inf])
def test_bracket_prob_rejects_non_finite_mu(bad_mu):
    with pytest.raises(ValueError):
        bracket_prob(bad_mu, 1.0, 70, 71, "closed")


def test_bracket_prob_validates_bounds_and_kind():
    with pytest.raises(ValueError):
        bracket_prob(70.0, 1.0, None, 71, "closed")
    with pytest.raises(ValueError):
        bracket_prob(70.0, 1.0, 70, None, "closed")
    with pytest.raises(ValueError):
        bracket_prob(70.0, 1.0, 72, 71, "closed")
    with pytest.raises(ValueError):
        bracket_prob(70.0, 1.0, None, None, "lower")
    with pytest.raises(ValueError):
        bracket_prob(70.0, 1.0, None, None, "upper")
    with pytest.raises(ValueError):
        bracket_prob(70.0, 1.0, 70, 71, "interval")


# --------------------------------------------------------------------------
# ProbabilityModel interface and v1 pooling / sigma floor math
# --------------------------------------------------------------------------


def test_model_interface_and_v1_pooled_distribution():
    model = GaussianModelV1()
    assert model.version == "v1"
    assert isinstance(model, ProbabilityModel)

    brackets = [
        parse_bracket_label("37°F or below"),
        parse_bracket_label("50°F to 51°F"),
        parse_bracket_label("56°F or higher"),
    ]
    forecast = make_forecast(KLGA, [70.0, 72.0], [74.0])
    dist = model.predict(forecast, KLGA, brackets)

    assert isinstance(dist, ForecastDistribution)
    assert dist.model_version == "v1"
    assert dist.icao == "KLGA"
    assert dist.target_date_local == "2026-12-21"
    members = [70.0, 72.0, 74.0]
    assert dist.mu == pytest.approx(statistics.fmean(members), abs=1e-15)
    assert dist.sigma_ens == pytest.approx(statistics.pstdev(members), abs=1e-15)
    assert dist.sigma_final == pytest.approx(
        math.hypot(statistics.pstdev(members), KLGA.sigma_floor), abs=1e-15
    )
    assert KLGA.sigma_floor == 1.25
    assert dist.n_members == 3
    assert dist.n_ecmwf == 2
    assert dist.n_gfs == 1
    assert isinstance(dist.probabilities, tuple)
    assert len(dist.probabilities) == 3
    for bracket, p in zip(brackets, dist.probabilities):
        assert p == pytest.approx(
            bracket_prob(dist.mu, dist.sigma_final, bracket.low, bracket.high, bracket.kind),
            abs=1e-15,
        )


def test_v1_celsius_station_uses_celsius_sigma_floor():
    brackets = [
        parse_bracket_label("3°C or below"),
        parse_bracket_label("4°C"),
        parse_bracket_label("13°C or higher"),
    ]
    forecast = make_forecast(EGLC, [8.0, 9.0], [10.0])
    dist = GaussianModelV1().predict(forecast, EGLC, brackets)
    assert dist.sigma_final == pytest.approx(
        math.hypot(statistics.pstdev([8.0, 9.0, 10.0]), EGLC.sigma_floor), abs=1e-15
    )
    assert EGLC.sigma_floor == 0.75
    assert all(math.isfinite(p) and 0.0 <= p <= 1.0 for p in dist.probabilities)

    london_station, london_brackets = load_event_brackets(
        "gamma_event_london_2026-12-21.json"
    )
    full = GaussianModelV1().predict(
        make_forecast(london_station, [8.0, 9.0], [10.0]),
        london_station,
        london_brackets,
    )
    assert sum(full.probabilities) == pytest.approx(1.0, abs=1e-12)


def test_model_rejects_empty_members_and_bad_values():
    brackets = [parse_bracket_label("37°F or below")]
    with pytest.raises(ValueError):
        GaussianModelV1().predict(make_forecast(KLGA, [], []), KLGA, brackets)
    with pytest.raises(ValueError):
        GaussianModelV1().predict(
            make_forecast(KLGA, [70.0, math.nan], []), KLGA, brackets
        )
    with pytest.raises(ValueError):
        GaussianModelV1().predict(
            make_forecast(KLGA, [70.0, math.inf], []), KLGA, brackets
        )


def test_model_rejects_unit_mismatch():
    brackets = [parse_bracket_label("37°F or below")]
    # EGLC is °C but brackets/forecast built for °F
    with pytest.raises(ValueError):
        GaussianModelV1().predict(make_forecast(KLGA, [70.0], []), EGLC, brackets)
    # bracket unit mismatch against station
    wrong_bracket = [ParsedBracket(low=None, high=37, kind="lower", unit="C")]
    with pytest.raises(ValueError):
        GaussianModelV1().predict(make_forecast(KLGA, [70.0], []), KLGA, wrong_bracket)
