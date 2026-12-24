"""Pure Gaussian bracket probabilities and the v1 forecast-distribution model.

Zero I/O, deterministic, standard library only (``math.erf`` / ``statistics``).

Gaussian bracket formula with continuity correction for integer temperatures:

* ``closed`` ``[low, high]``: ``Phi((high + 0.5 - mu) / sigma) - Phi((low - 0.5 - mu) / sigma)``
  (covers 2°F ranges such as ``[70, 71] -> [69.5, 71.5]`` and 1°C singletons
  such as ``[4, 4] -> [3.5, 4.5]``).
* ``lower`` ``<= high``: ``Phi((high + 0.5 - mu) / sigma)``
* ``upper`` ``>= low``: ``1 - Phi((low - 0.5 - mu) / sigma)``
"""

from __future__ import annotations

import math
import statistics
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext
from typing import TYPE_CHECKING, Any, ClassVar, Iterator, Protocol, Sequence, runtime_checkable

if TYPE_CHECKING:
    from wedge.forecast import EnsembleForecast
    from wedge.rules import ParsedBracket
    from wedge.stations import Station

_SQRT2 = math.sqrt(2.0)


def norm_cdf(x: float) -> float:
    """Standard normal CDF via ``math.erf`` (no scipy)."""
    return 0.5 * (1.0 + math.erf(x / _SQRT2))


def _clamp01(p: float) -> float:
    if p < 0.0:
        return 0.0
    if p > 1.0:
        return 1.0
    return p


def bracket_prob(
    mu: float,
    sigma: float,
    low: float | None,
    high: float | None,
    kind: str,
) -> float:
    """Probability a Gaussian daily high falls in one integer bracket.

    Continuity-corrected bounds are applied per ``kind`` in ``{"closed",
    "lower", "upper"}``. Raises ``ValueError`` for non-finite ``mu`` or
    ``sigma <= 0``, missing/contradictory bounds, or unknown ``kind``.
    """
    if not math.isfinite(mu):
        raise ValueError(f"mu must be finite, got {mu!r}")
    if not math.isfinite(sigma) or sigma <= 0.0:
        raise ValueError(f"sigma must be finite and > 0, got {sigma!r}")

    if kind == "closed":
        if low is None or high is None:
            raise ValueError("closed bracket requires both low and high")
        if low > high:
            raise ValueError(f"closed bracket low {low} > high {high}")
        upper = norm_cdf((high + 0.5 - mu) / sigma)
        lower = norm_cdf((low - 0.5 - mu) / sigma)
        return _clamp01(upper - lower)

    if kind == "lower":
        if high is None:
            raise ValueError("lower bracket requires high")
        return _clamp01(norm_cdf((high + 0.5 - mu) / sigma))

    if kind == "upper":
        if low is None:
            raise ValueError("upper bracket requires low")
        return _clamp01(1.0 - norm_cdf((low - 0.5 - mu) / sigma))

    raise ValueError(f"unknown bracket kind: {kind!r}")


# 18 decimal places keeps normalized probabilities exact under Decimal's
# default 28-digit context while avoiding float rounding drift.
_PROB_QUANTUM = Decimal("0.000000000000000001")


@dataclass(frozen=True, slots=True)
class RunningMaxTruncation:
    """Result of applying an observed same-day running maximum to brackets.

    ``probabilities`` is aligned with the input bracket sequence and uses
    :class:`decimal.Decimal` values. Zeroed impossible brackets carry exactly
    ``Decimal(0)``; surviving probabilities sum to exactly ``Decimal(1)`` when
    ``adjusted`` is true. When ``fallback_reason`` is set, ``probabilities``
    contains the original untruncated forecast probabilities.
    """

    probabilities: tuple[Decimal, ...]
    brackets_zeroed: int
    adjusted: bool
    fallback_reason: str | None = None

    def __iter__(self) -> Iterator[Decimal]:
        return iter(self.probabilities)

    def __len__(self) -> int:
        return len(self.probabilities)

    def __getitem__(self, index: int | slice) -> Decimal | tuple[Decimal, ...]:
        return self.probabilities[index]


def _probability_decimal(value: Any, field: str) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{field} must be a decimal probability, got {value!r}")
    try:
        result = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"{field} is not a valid decimal: {value!r}") from exc
    if not result.is_finite() or result < 0:
        raise ValueError(f"{field} must be finite and >= 0, got {value!r}")
    return result


def truncate_probabilities_for_running_max(
    probabilities: Sequence[float | int | str | Decimal],
    brackets: Sequence[ParsedBracket],
    running_max: int | float | str | Decimal,
) -> RunningMaxTruncation:
    """Zero brackets impossible given a same-day observed running high.

    ``running_max`` is in the same native unit as the bracket bounds. A
    ``closed`` or ``lower`` bracket is strictly impossible when its finite
    upper bound is below the already-observed high (``high < M``); an
    ``upper`` tail remains possible because the day's high can still rise.
    Surviving probabilities are renormalized with :class:`decimal.Decimal` so
    their sum is exactly ``1``.

    Fallback cases return the original probabilities untruncated and
    ``adjusted=False``: no finite bracket bounds, ``running_max`` greater than
    every finite bracket bound, or no remaining probability mass to normalize.
    """
    if len(probabilities) != len(brackets):
        raise ValueError(
            f"probabilities length {len(probabilities)} != brackets length {len(brackets)}"
        )
    if isinstance(running_max, bool) or running_max is None:
        raise ValueError(f"running_max must be a number, got {running_max!r}")
    try:
        running_max_dec = (
            running_max if isinstance(running_max, Decimal) else Decimal(str(running_max))
        )
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"running_max is not a valid decimal: {running_max!r}") from exc
    if not running_max_dec.is_finite():
        raise ValueError(f"running_max must be finite, got {running_max!r}")

    original = tuple(
        _probability_decimal(p, f"probabilities[{i}]")
        for i, p in enumerate(probabilities)
    )

    def _fallback(reason: str) -> RunningMaxTruncation:
        return RunningMaxTruncation(
            probabilities=original,
            brackets_zeroed=0,
            adjusted=False,
            fallback_reason=reason,
        )

    finite_bounds: list[Decimal] = []
    for bracket in brackets:
        if bracket.low is not None:
            finite_bounds.append(Decimal(str(bracket.low)))
        if bracket.high is not None:
            finite_bounds.append(Decimal(str(bracket.high)))
    if not finite_bounds:
        return _fallback("no_finite_bracket_bounds")
    if running_max_dec > max(finite_bounds):
        return _fallback("running_max_exceeds_all_finite_bounds")

    zeroed_indices: list[int] = []
    for i, bracket in enumerate(brackets):
        if bracket.kind == "upper":
            continue
        if bracket.kind not in ("closed", "lower"):
            raise ValueError(f"unknown bracket kind: {bracket.kind!r}")
        if bracket.high is None:
            raise ValueError(f"{bracket.kind} bracket requires a finite high bound")
        if Decimal(str(bracket.high)) < running_max_dec:
            zeroed_indices.append(i)

    if not zeroed_indices:
        return RunningMaxTruncation(
            probabilities=original,
            brackets_zeroed=0,
            adjusted=False,
            fallback_reason=None,
        )

    zeroed = set(zeroed_indices)
    remaining_total = sum(
        (p for i, p in enumerate(original) if i not in zeroed),
        Decimal(0),
    )
    if remaining_total <= 0:
        return _fallback("no_remaining_probability_mass")

    with localcontext() as ctx:
        ctx.prec = 60
        raw_normalized = [
            Decimal(0) if i in zeroed else (p / remaining_total)
            for i, p in enumerate(original)
        ]
    survivors = [i for i, p in enumerate(raw_normalized) if p > 0]
    if not survivors:
        return _fallback("no_remaining_probability_mass")

    anchor = max(survivors, key=lambda i: raw_normalized[i])
    normalized = [Decimal(0)] * len(original)
    for i in survivors:
        if i == anchor:
            continue
        quantized = raw_normalized[i].quantize(_PROB_QUANTUM, rounding=ROUND_HALF_UP)
        normalized[i] = quantized if quantized > 0 else Decimal(0)
    other_total = sum(
        (normalized[i] for i in survivors if i != anchor),
        Decimal(0),
    )
    anchor_value = Decimal(1) - other_total
    if anchor_value < 0:
        return _fallback("no_remaining_probability_mass")
    normalized[anchor] = anchor_value

    return RunningMaxTruncation(
        probabilities=tuple(normalized),
        brackets_zeroed=len(zeroed_indices),
        adjusted=True,
        fallback_reason=None,
    )


# Short alias for callers that prefer the concise name.
truncate_for_running_max = truncate_probabilities_for_running_max


@dataclass(frozen=True, slots=True)
class ForecastDistribution:
    """Result of one model prediction for a station/day bracket set.

    ``probabilities`` is aligned by index with the input ``brackets`` sequence
    so multiple model versions (``model_version``) can be logged side-by-side.
    """

    model_version: str
    icao: str
    target_date_local: str
    mu: float
    sigma_ens: float
    sigma_final: float
    n_members: int
    n_ecmwf: int
    n_gfs: int
    probabilities: tuple[float, ...]


@runtime_checkable
class ProbabilityModel(Protocol):
    """Interface for pluggable forecast-to-bracket probability models."""

    version: str

    def predict(
        self,
        forecast: EnsembleForecast,
        station: Station,
        brackets: Sequence[ParsedBracket],
    ) -> ForecastDistribution: ...


class GaussianModelV1:
    """v1: pooled ECMWF+GFS ensemble Gaussian with station sigma floor."""

    version: ClassVar[str] = "v1"

    def predict(
        self,
        forecast: EnsembleForecast,
        station: Station,
        brackets: Sequence[ParsedBracket],
    ) -> ForecastDistribution:
        if forecast.unit != station.unit:
            raise ValueError(
                f"forecast unit {forecast.unit!r} does not match station unit {station.unit!r}"
            )
        members = [*forecast.ecmwf_maxes, *forecast.gfs_maxes]
        if not members:
            raise ValueError(
                f"no ensemble members for {station.icao} on {forecast.target_date_local}"
            )
        for value in members:
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
            ):
                raise ValueError(f"invalid ensemble member value: {value!r}")

        mu = statistics.fmean(members)
        sigma_ens = statistics.pstdev(members)
        sigma_final = math.hypot(sigma_ens, station.sigma_floor)
        if not math.isfinite(sigma_final) or sigma_final <= 0.0:
            raise ValueError(f"invalid sigma_final: {sigma_final!r}")

        probabilities: list[float] = []
        for bracket in brackets:
            if bracket.unit != station.unit:
                raise ValueError(
                    f"bracket unit {bracket.unit!r} does not match station unit "
                    f"{station.unit!r} for {station.icao}"
                )
            probabilities.append(
                bracket_prob(
                    mu,
                    sigma_final,
                    bracket.low,
                    bracket.high,
                    bracket.kind,
                )
            )

        return ForecastDistribution(
            model_version=self.version,
            icao=forecast.icao,
            target_date_local=forecast.target_date_local,
            mu=mu,
            sigma_ens=sigma_ens,
            sigma_final=sigma_final,
            n_members=len(members),
            n_ecmwf=len(forecast.ecmwf_maxes),
            n_gfs=len(forecast.gfs_maxes),
            probabilities=tuple(probabilities),
        )
