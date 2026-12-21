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
from typing import TYPE_CHECKING, ClassVar, Protocol, Sequence, runtime_checkable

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
