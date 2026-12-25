"""Calibration and paper-trading performance metrics over settled markets.

Only markets for which **every** bracket has a settlement row are included.
For those markets this module joins ``scan_rows``, ``forecast_runs``,
``paper_orders`` and ``settlements`` to produce:

* proper scoring rules (Brier score and log loss) for both the model and the
  market-implied probability (mid, falling back to the available book side),
* a 10-bin reliability table,
* exact-``Decimal`` paper-trading P&L and edge-bucket realization,
* forecast sigma / METAR mismatch diagnostics,
* a deterministic cluster bootstrap over settled city-days.

Standard library only (plus lazy use of a caller-supplied SQLite connection).
No network calls, wallet keys, or authenticated endpoints are involved.
"""

from __future__ import annotations

import math
import random
import re
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal

from wedge.rules import high_matches_bounds
from wedge.stations import STATIONS

_ZERO = Decimal("0")
_HUNDRED = Decimal("100")
_LOG_LOSS_EPS = 1e-6
_DEFAULT_ITERATIONS = 1000
_DEFAULT_SEED = 42
_CONFIDENCE = 0.95
_RELIABILITY_BINS = 10
_COLLAPSED_ASK_THRESHOLD = Decimal("0.03")
_FILL_BASIS_ASK_RE = re.compile(r"(?:^|[;\s,])best_ask=([0-9]+(?:\.[0-9]+)?)")

_BUCKET_ORDER = ("<10%", "10-15%", "15-20%", "20%+")
_DEFAULT_EDGE_BUCKETS = ("10-15%", "15-20%", "20%+")


# --------------------------------------------------------------------------
# Public data types
# --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ReliabilityBin:
    """One probability bin in the reliability table."""

    low: float
    high: float
    count: int
    mean_p_model: float | None
    mean_p_market: float | None
    realized_frequency: float | None

    @property
    def label(self) -> str:
        closing = "]" if math.isclose(self.high, 1.0) else ")"
        return f"[{self.low:.1f}, {self.high:.1f}{closing}"


@dataclass(frozen=True, slots=True)
class ScoreMetrics:
    """Proper scoring rules and reliability across graded scan rows."""

    n_rows: int
    brier_model: float | None
    brier_market: float | None
    log_loss_model: float | None
    log_loss_market: float | None
    reliability: tuple[ReliabilityBin, ...]

    @property
    def brier_improvement(self) -> float | None:
        """``Brier_market - Brier_model``; positive means model beats market."""
        if self.brier_market is None or self.brier_model is None:
            return None
        return self.brier_market - self.brier_model

    @property
    def log_loss_improvement(self) -> float | None:
        """``LogLoss_market - LogLoss_model``; positive means model wins."""
        if self.log_loss_market is None or self.log_loss_model is None:
            return None
        return self.log_loss_market - self.log_loss_model


@dataclass(frozen=True, slots=True)
class PaperPerformance:
    """Paper-trading outcome across orders in settled markets."""

    total_orders: int
    filled_orders: int
    fill_rate: float
    wins: int
    losses: int
    win_rate: float
    total_filled_cost: Decimal
    realized_net_pnl: Decimal
    roi_pct: Decimal
    mean_time_to_fill_minutes: float | None
    collapsed_ask_fills: int = 0
    clean_filled_orders: int = 0
    clean_wins: int = 0
    clean_losses: int = 0
    clean_total_filled_cost: Decimal = _ZERO
    clean_realized_net_pnl: Decimal = _ZERO
    clean_roi_pct: Decimal = _ZERO


@dataclass(frozen=True, slots=True)
class EdgeBucket:
    """Claimed versus realized edge for one filled-order edge bucket."""

    label: str
    count: int
    wins: int
    mean_claimed_edge: Decimal | None
    mean_limit_price: Decimal | None
    realized_win_rate: Decimal | None
    realized_edge: Decimal | None


@dataclass(frozen=True, slots=True)
class UnitDiagnostics:
    """Forecast/observation diagnostics for a single native temperature unit."""

    unit: str
    settled_city_days: int
    sigma_days: int
    mean_sigma_final: float | None
    mean_bias: float | None
    realized_rmse: float | None


@dataclass(frozen=True, slots=True)
class Diagnostics:
    """Forecast/observation diagnostics over settled city-days."""

    settled_city_days: int
    resolution_mismatches: int
    sigma_days: int
    mean_sigma_final: float | None
    realized_rmse: float | None
    by_unit: tuple[UnitDiagnostics, ...] = ()


@dataclass(frozen=True, slots=True)
class BootstrapResult:
    """Cluster-bootstrap 95% intervals for market-minus-model improvements."""

    iterations: int
    seed: int
    brier_improvement_ci: tuple[float, float] | None
    log_loss_improvement_ci: tuple[float, float] | None
    brier_gate_passed: bool
    log_loss_gate_passed: bool
    gate_passed: bool


@dataclass(frozen=True, slots=True)
class RegimeScore:
    """Proper scoring rules for one timing regime (pre-day vs same-day)."""

    regime: str
    n_rows: int
    n_truncated_rows: int
    brier_model: float | None
    brier_market: float | None
    log_loss_model: float | None
    log_loss_market: float | None

    @property
    def brier_improvement(self) -> float | None:
        if self.brier_market is None or self.brier_model is None:
            return None
        return self.brier_market - self.brier_model

    @property
    def log_loss_improvement(self) -> float | None:
        if self.log_loss_market is None or self.log_loss_model is None:
            return None
        return self.log_loss_market - self.log_loss_model


@dataclass(frozen=True, slots=True)
class CalibrationReport:
    """Complete Phase 9 scorecard for ``wedge report``."""

    settled_markets: int
    graded_rows: int
    scores: ScoreMetrics
    paper: PaperPerformance
    edge_buckets: tuple[EdgeBucket, ...]
    diagnostics: Diagnostics
    bootstrap: BootstrapResult
    regime_scores: tuple[RegimeScore, ...] = ()


@dataclass(frozen=True, slots=True)
class ScoredObservation:
    """A single graded scan row used by proper scoring and bootstrap."""

    market_id: int
    p_model: float
    p_market: float
    y: float
    regime: str = "pre_day"
    truncated: bool = False


@dataclass(frozen=True, slots=True)
class _SettledOrder:
    limit_price: Decimal
    shares: Decimal
    status: str
    created_at: str
    filled_at: str | None
    outcome: str
    p_model: float | None
    fill_basis: str | None = None


@dataclass(frozen=True, slots=True)
class _ClusterValues:
    """Precomputed per-row score contributions for one city-day cluster."""

    n: int
    brier_model_sum: float
    brier_market_sum: float
    log_loss_model_sum: float
    log_loss_market_sum: float


# --------------------------------------------------------------------------
# Pure metric helpers
# --------------------------------------------------------------------------


def _outcome_value(outcome: str | bool | int | float) -> float:
    if isinstance(outcome, str):
        lowered = outcome.strip().lower()
        if lowered == "yes":
            return 1.0
        if lowered == "no":
            return 0.0
        raise ValueError(f"invalid outcome: {outcome!r}")
    if isinstance(outcome, bool):
        return 1.0 if outcome else 0.0
    if outcome in (0, 0.0, 1, 1.0):
        return float(outcome)
    raise ValueError(f"invalid outcome: {outcome!r}")


def _clamp_probability(probability: float) -> float:
    p = float(probability)
    if p < _LOG_LOSS_EPS:
        return _LOG_LOSS_EPS
    if p > 1.0 - _LOG_LOSS_EPS:
        return 1.0 - _LOG_LOSS_EPS
    return p


def brier_score(
    probabilities: Sequence[float],
    outcomes: Sequence[str | bool | int | float],
) -> float | None:
    """Mean ``(p - y)^2``; returns ``None`` for an empty input."""
    if len(probabilities) != len(outcomes):
        raise ValueError("probabilities and outcomes must have the same length")
    if not probabilities:
        return None
    terms = [
        (float(p) - _outcome_value(y)) ** 2
        for p, y in zip(probabilities, outcomes)
    ]
    return math.fsum(terms) / len(terms)


def log_loss(
    probabilities: Sequence[float],
    outcomes: Sequence[str | bool | int | float],
) -> float | None:
    """Mean negative log likelihood with probabilities clamped to 1e-6."""
    if len(probabilities) != len(outcomes):
        raise ValueError("probabilities and outcomes must have the same length")
    if not probabilities:
        return None
    terms: list[float] = []
    for raw_p, outcome in zip(probabilities, outcomes):
        p = _clamp_probability(raw_p)
        y = _outcome_value(outcome)
        terms.append(-(y * math.log(p) + (1.0 - y) * math.log(1.0 - p)))
    return math.fsum(terms) / len(terms)


def _bin_index(probability: float) -> int:
    idx = math.floor(float(probability) * _RELIABILITY_BINS)
    if idx < 0:
        return 0
    if idx >= _RELIABILITY_BINS:
        return _RELIABILITY_BINS - 1
    return idx


def reliability_table(
    p_model: Sequence[float],
    p_market: Sequence[float],
    outcomes: Sequence[str | bool | int | float],
) -> tuple[ReliabilityBin, ...]:
    """Aggregate rows into ten model-probability reliability bins."""
    if not (len(p_model) == len(p_market) == len(outcomes)):
        raise ValueError("p_model, p_market and outcomes must have equal length")

    buckets: list[list[tuple[float, float, float]]] = [
        [] for _ in range(_RELIABILITY_BINS)
    ]
    for model_p, market_p, outcome in zip(p_model, p_market, outcomes):
        buckets[_bin_index(model_p)].append(
            (float(model_p), float(market_p), _outcome_value(outcome))
        )

    result: list[ReliabilityBin] = []
    for i, rows in enumerate(buckets):
        count = len(rows)
        if count == 0:
            result.append(
                ReliabilityBin(
                    low=i / _RELIABILITY_BINS,
                    high=(i + 1) / _RELIABILITY_BINS,
                    count=0,
                    mean_p_model=None,
                    mean_p_market=None,
                    realized_frequency=None,
                )
            )
            continue
        result.append(
            ReliabilityBin(
                low=i / _RELIABILITY_BINS,
                high=(i + 1) / _RELIABILITY_BINS,
                count=count,
                mean_p_model=math.fsum(r[0] for r in rows) / count,
                mean_p_market=math.fsum(r[1] for r in rows) / count,
                realized_frequency=math.fsum(r[2] for r in rows) / count,
            )
        )
    return tuple(result)


def _score_observations(
    observations: Sequence[ScoredObservation],
) -> ScoreMetrics:
    p_model = [obs.p_model for obs in observations]
    p_market = [obs.p_market for obs in observations]
    outcomes = [obs.y for obs in observations]
    return ScoreMetrics(
        n_rows=len(observations),
        brier_model=brier_score(p_model, outcomes),
        brier_market=brier_score(p_market, outcomes),
        log_loss_model=log_loss(p_model, outcomes),
        log_loss_market=log_loss(p_market, outcomes),
        reliability=reliability_table(p_model, p_market, outcomes),
    )


# --------------------------------------------------------------------------
# Deterministic city-day cluster bootstrap
# --------------------------------------------------------------------------


def _percentile(sorted_values: Sequence[float], q: float) -> float:
    if len(sorted_values) == 1:
        return sorted_values[0]
    pos = (len(sorted_values) - 1) * q
    lower = math.floor(pos)
    upper = math.ceil(pos)
    if lower == upper:
        return sorted_values[lower]
    frac = pos - lower
    return sorted_values[lower] * (1.0 - frac) + sorted_values[upper] * frac


def _cluster_values(rows: Sequence[ScoredObservation]) -> _ClusterValues:
    brier_model = 0.0
    brier_market = 0.0
    log_model = 0.0
    log_market = 0.0
    for obs in rows:
        y = obs.y
        brier_model += (obs.p_model - y) ** 2
        brier_market += (obs.p_market - y) ** 2
        pm = _clamp_probability(obs.p_model)
        pk = _clamp_probability(obs.p_market)
        log_model += -(y * math.log(pm) + (1.0 - y) * math.log(1.0 - pm))
        log_market += -(y * math.log(pk) + (1.0 - y) * math.log(1.0 - pk))
    return _ClusterValues(
        n=len(rows),
        brier_model_sum=brier_model,
        brier_market_sum=brier_market,
        log_loss_model_sum=log_model,
        log_loss_market_sum=log_market,
    )


def cluster_bootstrap(
    clusters: Sequence[Sequence[ScoredObservation]],
    *,
    iterations: int = _DEFAULT_ITERATIONS,
    seed: int = _DEFAULT_SEED,
) -> BootstrapResult:
    """Bootstrap ``market - model`` proper-score improvements by city-day.

    Each element of ``clusters`` is one settled city-day's graded rows.
    Resampling is with replacement at the city-day level, using
    :class:`random.Random` seeded with ``seed`` for reproducibility. Positive
    differences mean the model beats the market.
    """
    if iterations <= 0:
        raise ValueError(f"iterations must be > 0, got {iterations!r}")
    usable = [tuple(rows) for rows in clusters if rows]
    if not usable:
        return BootstrapResult(
            iterations=iterations,
            seed=seed,
            brier_improvement_ci=None,
            log_loss_improvement_ci=None,
            brier_gate_passed=False,
            log_loss_gate_passed=False,
            gate_passed=False,
        )

    prepared = [_cluster_values(rows) for rows in usable]
    rng = random.Random(seed)
    n_clusters = len(prepared)
    brier_diffs: list[float] = []
    log_loss_diffs: list[float] = []

    for _ in range(iterations):
        brier_model_sum = 0.0
        brier_market_sum = 0.0
        log_model_sum = 0.0
        log_market_sum = 0.0
        total_rows = 0
        for _ in range(n_clusters):
            cluster = prepared[rng.randrange(n_clusters)]
            total_rows += cluster.n
            brier_model_sum += cluster.brier_model_sum
            brier_market_sum += cluster.brier_market_sum
            log_model_sum += cluster.log_loss_model_sum
            log_market_sum += cluster.log_loss_market_sum
        brier_model_mean = brier_model_sum / total_rows
        brier_market_mean = brier_market_sum / total_rows
        log_model_mean = log_model_sum / total_rows
        log_market_mean = log_market_sum / total_rows
        brier_diffs.append(brier_market_mean - brier_model_mean)
        log_loss_diffs.append(log_market_mean - log_model_mean)

    alpha = (1.0 - _CONFIDENCE) / 2.0
    brier_sorted = sorted(brier_diffs)
    log_sorted = sorted(log_loss_diffs)
    brier_ci = (
        _percentile(brier_sorted, alpha),
        _percentile(brier_sorted, 1.0 - alpha),
    )
    log_ci = (
        _percentile(log_sorted, alpha),
        _percentile(log_sorted, 1.0 - alpha),
    )
    brier_gate = brier_ci[0] > 0.0
    log_gate = log_ci[0] > 0.0
    return BootstrapResult(
        iterations=iterations,
        seed=seed,
        brier_improvement_ci=brier_ci,
        log_loss_improvement_ci=log_ci,
        brier_gate_passed=brier_gate,
        log_loss_gate_passed=log_gate,
        gate_passed=brier_gate and log_gate,
    )


# --------------------------------------------------------------------------
# Database loading
# --------------------------------------------------------------------------


def _settled_markets(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        """
        SELECT m.id, m.city, m.icao, m.target_date_local, m.unit
        FROM markets m
        WHERE EXISTS (SELECT 1 FROM brackets b WHERE b.market_id = m.id)
          AND (
              SELECT COUNT(*) FROM brackets b WHERE b.market_id = m.id
          ) = (
              SELECT COUNT(*)
              FROM settlements s
              JOIN brackets b ON b.id = s.bracket_id
              WHERE b.market_id = m.id
          )
        ORDER BY m.id
        """
    ).fetchall()


def _market_price(row: sqlite3.Row) -> float | None:
    for column in ("mid", "best_bid", "best_ask"):
        value = row[column]
        if value is not None:
            return float(Decimal(str(value)))
    return None


def _load_market_observations(
    conn: sqlite3.Connection, market: sqlite3.Row
) -> list[ScoredObservation]:
    market_id = int(market["id"])
    station = STATIONS.get(str(market["icao"]).upper())
    target_date_local = str(market["target_date_local"])
    rows = conn.execute(
        """
        SELECT sr.id AS scan_row_id, sr.p_model, sr.mid, sr.best_bid, sr.best_ask,
               sc.scanned_at, s.outcome,
               (
                   SELECT fr.running_max
                   FROM forecast_runs fr
                   WHERE fr.scan_id = sc.id
                   ORDER BY fr.id DESC
                   LIMIT 1
               ) AS running_max
        FROM scan_rows sr
        JOIN scans sc ON sc.id = sr.scan_id
        JOIN brackets b ON b.id = sr.bracket_id AND b.market_id = sc.market_id
        JOIN settlements s ON s.bracket_id = b.id
        WHERE sc.market_id = ?
        ORDER BY sc.scan_bucket, sr.id
        """,
        (market_id,),
    ).fetchall()

    observations: list[ScoredObservation] = []
    for row in rows:
        if row["p_model"] is None:
            continue
        market_price = _market_price(row)
        if market_price is None:
            continue
        scanned_dt = _parse_utc(row["scanned_at"])
        if station is not None and scanned_dt is not None:
            local_date = scanned_dt.astimezone(station.zone).date().isoformat()
            regime = "pre_day" if local_date < target_date_local else "same_day"
        else:
            regime = "pre_day"
        truncated = row["running_max"] is not None
        observations.append(
            ScoredObservation(
                market_id=market_id,
                p_model=float(row["p_model"]),
                p_market=market_price,
                y=1.0 if row["outcome"] == "yes" else 0.0,
                regime=regime,
                truncated=truncated,
            )
        )
    return observations


def _load_market_orders(
    conn: sqlite3.Connection, market_id: int
) -> list[_SettledOrder]:
    rows = conn.execute(
        """
        SELECT po.id, po.limit_price, po.shares, po.status, po.created_at,
               po.filled_at, po.fill_basis, s.outcome, sr.p_model
        FROM paper_orders po
        JOIN scan_rows sr ON sr.id = po.scan_row_id
        JOIN scans sc ON sc.id = sr.scan_id
        JOIN brackets b ON b.id = sr.bracket_id AND b.market_id = sc.market_id
        JOIN settlements s ON s.bracket_id = b.id
        WHERE sc.market_id = ?
        ORDER BY po.id
        """,
        (market_id,),
    ).fetchall()
    return [
        _SettledOrder(
            limit_price=Decimal(str(row["limit_price"])),
            shares=Decimal(str(row["shares"])),
            status=row["status"],
            created_at=row["created_at"],
            filled_at=row["filled_at"],
            outcome=row["outcome"],
            p_model=None if row["p_model"] is None else float(row["p_model"]),
            fill_basis=row["fill_basis"],
        )
        for row in rows
    ]


def _parse_utc(value: str | None) -> datetime | None:
    if not value:
        return None
    raw = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _classify_edge(edge: Decimal) -> str:
    if edge >= Decimal("0.20"):
        return "20%+"
    if edge >= Decimal("0.15"):
        return "15-20%"
    if edge >= Decimal("0.10"):
        return "10-15%"
    return "<10%"


def _is_collapsed_ask_fill(fill_basis: str | None) -> bool:
    """Return True when a filled order's recorded best_ask was < 0.03."""
    if not fill_basis:
        return False
    match = _FILL_BASIS_ASK_RE.search(fill_basis)
    if match is None:
        return False
    return Decimal(match.group(1)) < _COLLAPSED_ASK_THRESHOLD


def _paper_and_edge_metrics(
    orders: Sequence[_SettledOrder],
) -> tuple[PaperPerformance, tuple[EdgeBucket, ...]]:
    total_orders = len(orders)
    filled = [order for order in orders if order.status == "filled"]
    fill_rate = len(filled) / total_orders if total_orders else 0.0

    wins = 0
    losses = 0
    total_cost = _ZERO
    net_pnl = _ZERO
    collapsed_ask_fills = 0
    clean_wins = 0
    clean_losses = 0
    clean_total_cost = _ZERO
    clean_net_pnl = _ZERO
    fill_minutes: list[float] = []
    bucket_rows: dict[str, list[tuple[Decimal, Decimal, bool]]] = {
        label: [] for label in _BUCKET_ORDER
    }

    for order in filled:
        cost = order.limit_price * order.shares
        total_cost += cost
        is_collapsed = _is_collapsed_ask_fill(order.fill_basis)
        if is_collapsed:
            collapsed_ask_fills += 1
        else:
            clean_total_cost += cost
        if order.outcome == "yes":
            wins += 1
            pnl = order.shares - cost
            net_pnl += pnl
            if not is_collapsed:
                clean_wins += 1
                clean_net_pnl += pnl
            won = True
        else:
            losses += 1
            net_pnl -= cost
            if not is_collapsed:
                clean_losses += 1
                clean_net_pnl -= cost
            won = False

        created = _parse_utc(order.created_at)
        filled_at = _parse_utc(order.filled_at)
        if created is not None and filled_at is not None:
            fill_minutes.append((filled_at - created).total_seconds() / 60.0)

        if order.p_model is not None:
            claimed_edge = Decimal(str(order.p_model)) - order.limit_price
            bucket_rows[_classify_edge(claimed_edge)].append(
                (claimed_edge, order.limit_price, won)
            )

    filled_count = len(filled)
    win_rate = wins / filled_count if filled_count else 0.0
    roi_pct = (
        (net_pnl / total_cost) * _HUNDRED if total_cost != _ZERO else _ZERO
    )
    clean_filled_count = filled_count - collapsed_ask_fills
    clean_roi_pct = (
        (clean_net_pnl / clean_total_cost) * _HUNDRED
        if clean_total_cost != _ZERO
        else _ZERO
    )
    mean_fill = math.fsum(fill_minutes) / len(fill_minutes) if fill_minutes else None

    performance = PaperPerformance(
        total_orders=total_orders,
        filled_orders=filled_count,
        fill_rate=fill_rate,
        wins=wins,
        losses=losses,
        win_rate=win_rate,
        total_filled_cost=total_cost,
        realized_net_pnl=net_pnl,
        roi_pct=roi_pct,
        mean_time_to_fill_minutes=mean_fill,
        collapsed_ask_fills=collapsed_ask_fills,
        clean_filled_orders=clean_filled_count,
        clean_wins=clean_wins,
        clean_losses=clean_losses,
        clean_total_filled_cost=clean_total_cost,
        clean_realized_net_pnl=clean_net_pnl,
        clean_roi_pct=clean_roi_pct,
    )

    labels: list[str] = []
    if bucket_rows["<10%"]:
        labels.append("<10%")
    labels.extend(_DEFAULT_EDGE_BUCKETS)

    bucket_metrics: list[EdgeBucket] = []
    for label in labels:
        rows = bucket_rows[label]
        count = len(rows)
        if count == 0:
            bucket_metrics.append(
                EdgeBucket(
                    label=label,
                    count=0,
                    wins=0,
                    mean_claimed_edge=None,
                    mean_limit_price=None,
                    realized_win_rate=None,
                    realized_edge=None,
                )
            )
            continue
        bucket_wins = sum(1 for _, _, won in rows if won)
        mean_claimed = (
            sum((row[0] for row in rows), _ZERO) / Decimal(count)
        )
        mean_limit = (
            sum((row[1] for row in rows), _ZERO) / Decimal(count)
        )
        realized_win_rate = Decimal(bucket_wins) / Decimal(count)
        bucket_metrics.append(
            EdgeBucket(
                label=label,
                count=count,
                wins=bucket_wins,
                mean_claimed_edge=mean_claimed,
                mean_limit_price=mean_limit,
                realized_win_rate=realized_win_rate,
                realized_edge=realized_win_rate - mean_limit,
            )
        )
    return performance, tuple(bucket_metrics)


def _high_matches_bracket(row: sqlite3.Row, observed_high: float) -> bool:
    return high_matches_bounds(row["kind"], row["low"], row["high"], observed_high)


def _compute_diagnostics(
    conn: sqlite3.Connection, settled_markets: Sequence[sqlite3.Row]
) -> Diagnostics:
    """Check mismatches and compare sigma to realized residuals.

    The latest ``forecast_runs`` row (by ``fetched_at``, then id) supplies the
    city-day's ``mu`` and ``sigma_final`` when a market has multiple scans.
    """
    mismatches = 0
    sigmas: list[float] = []
    squared_errors: list[float] = []
    unit_counts: dict[str, int] = {"F": 0, "C": 0}
    unit_sigmas: dict[str, list[float]] = {"F": [], "C": []}
    unit_errors: dict[str, list[float]] = {"F": [], "C": []}
    unit_sq_errors: dict[str, list[float]] = {"F": [], "C": []}

    for market in settled_markets:
        unit = str(market["unit"]).upper()
        if unit in unit_counts:
            unit_counts[unit] += 1
        bracket_rows = conn.execute(
            """
            SELECT b.id, b.label, b.low, b.high, b.kind,
                   s.outcome, s.observed_high
            FROM brackets b
            JOIN settlements s ON s.bracket_id = b.id
            WHERE b.market_id = ?
            ORDER BY b.id
            """,
            (market["id"],),
        ).fetchall()
        winners = [row for row in bracket_rows if row["outcome"] == "yes"]
        observed: float | None = None
        matches = False
        if len(winners) == 1:
            winner = winners[0]
            observed = (
                None
                if winner["observed_high"] is None
                else float(winner["observed_high"])
            )
            if observed is not None:
                matches = _high_matches_bracket(winner, observed)
        if not matches:
            mismatches += 1

        if observed is None:
            continue
        forecast = conn.execute(
            """
            SELECT mu, sigma_final
            FROM forecast_runs
            WHERE market_id = ?
            ORDER BY fetched_at DESC, id DESC
            LIMIT 1
            """,
            (market["id"],),
        ).fetchone()
        if forecast is None:
            continue
        sigma_val = float(forecast["sigma_final"])
        error = observed - float(forecast["mu"])
        sigmas.append(sigma_val)
        squared_errors.append(error * error)
        if unit in unit_sigmas:
            unit_sigmas[unit].append(sigma_val)
            unit_errors[unit].append(error)
            unit_sq_errors[unit].append(error * error)

    if sigmas:
        mean_sigma = math.fsum(sigmas) / len(sigmas)
        rmse = math.sqrt(math.fsum(squared_errors) / len(squared_errors))
    else:
        mean_sigma = None
        rmse = None

    by_unit: list[UnitDiagnostics] = []
    for unit in ("F", "C"):
        u_sigmas = unit_sigmas[unit]
        u_errors = unit_errors[unit]
        u_sq = unit_sq_errors[unit]
        by_unit.append(
            UnitDiagnostics(
                unit=unit,
                settled_city_days=unit_counts[unit],
                sigma_days=len(u_sigmas),
                mean_sigma_final=(
                    math.fsum(u_sigmas) / len(u_sigmas) if u_sigmas else None
                ),
                mean_bias=(
                    math.fsum(u_errors) / len(u_errors) if u_errors else None
                ),
                realized_rmse=(
                    math.sqrt(math.fsum(u_sq) / len(u_sq)) if u_sq else None
                ),
            )
        )

    return Diagnostics(
        settled_city_days=len(settled_markets),
        resolution_mismatches=mismatches,
        sigma_days=len(sigmas),
        mean_sigma_final=mean_sigma,
        realized_rmse=rmse,
        by_unit=tuple(by_unit),
    )


# --------------------------------------------------------------------------
# Report orchestration
# --------------------------------------------------------------------------


def _regime_scores(
    observations: Sequence[ScoredObservation],
) -> tuple[RegimeScore, ...]:
    result: list[RegimeScore] = []
    for regime in ("pre_day", "same_day"):
        subset = [obs for obs in observations if obs.regime == regime]
        p_model = [obs.p_model for obs in subset]
        p_market = [obs.p_market for obs in subset]
        outcomes = [obs.y for obs in subset]
        result.append(
            RegimeScore(
                regime=regime,
                n_rows=len(subset),
                n_truncated_rows=sum(1 for obs in subset if obs.truncated),
                brier_model=brier_score(p_model, outcomes),
                brier_market=brier_score(p_market, outcomes),
                log_loss_model=log_loss(p_model, outcomes),
                log_loss_market=log_loss(p_market, outcomes),
            )
        )
    return tuple(result)


def compute_report(
    conn: sqlite3.Connection,
    *,
    seed: int = _DEFAULT_SEED,
    bootstrap_iterations: int = _DEFAULT_ITERATIONS,
) -> CalibrationReport:
    """Compute the full calibration and paper-trading scorecard."""
    markets = _settled_markets(conn)
    observations: list[ScoredObservation] = []
    orders: list[_SettledOrder] = []
    clusters: list[list[ScoredObservation]] = []

    for market in markets:
        market_id = int(market["id"])
        market_observations = _load_market_observations(conn, market)
        observations.extend(market_observations)
        clusters.append(market_observations)
        orders.extend(_load_market_orders(conn, market_id))

    scores = _score_observations(observations)
    regime_scores = _regime_scores(observations)
    paper, edge_buckets = _paper_and_edge_metrics(orders)
    diagnostics = _compute_diagnostics(conn, markets)
    bootstrap = cluster_bootstrap(
        clusters, iterations=bootstrap_iterations, seed=seed
    )
    return CalibrationReport(
        settled_markets=len(markets),
        graded_rows=len(observations),
        scores=scores,
        paper=paper,
        edge_buckets=edge_buckets,
        diagnostics=diagnostics,
        bootstrap=bootstrap,
        regime_scores=regime_scores,
    )


# --------------------------------------------------------------------------
# Formatting
# --------------------------------------------------------------------------


def _fmt_float(value: float | None, digits: int = 4) -> str:
    if value is None:
        return "n/a"
    return f"{value:.{digits}f}"


def _fmt_signed(value: float | None, digits: int = 4) -> str:
    if value is None:
        return "n/a"
    if abs(value) < 0.5 * (10 ** -digits):
        value = 0.0
    return f"{value:+.{digits}f}"


def _fmt_ci(ci: tuple[float, float] | None) -> str:
    if ci is None:
        return "n/a"
    return f"[{ci[0]:+.4f}, {ci[1]:+.4f}]"


def _fmt_pct(value: float | None) -> str:
    if value is None:
        return "n/a"
    return f"{value * 100.0:.2f}%"


def _fmt_decimal_pct(value: Decimal | None) -> str:
    if value is None:
        return "n/a"
    return f"{value * _HUNDRED:.2f}%"


def _fmt_decimal(value: Decimal | None, digits: int = 4) -> str:
    if value is None:
        return "n/a"
    return f"{value:.{digits}f}"


def _fmt_usd(value: Decimal) -> str:
    if value < 0:
        return f"-${-value:.2f}"
    return f"${value:.2f}"


def format_report(report: CalibrationReport) -> str:
    """Render a :class:`CalibrationReport` as a deterministic text scorecard."""
    scores = report.scores
    paper = report.paper
    diag = report.diagnostics
    boot = report.bootstrap
    lines: list[str] = [
        "Weather-Edge Calibration Report",
        "=" * 31,
        f"Settled markets: {report.settled_markets}",
        f"Graded scan rows: {report.graded_rows}",
    ]
    if report.settled_markets == 0:
        lines.append("(no settled markets yet - waiting for settlement data)")

    lines.extend(
        [
            "",
            "Proper scoring rules (lower is better):",
            (
                "  Brier score   model: "
                f"{_fmt_float(scores.brier_model)}  "
                f"market: {_fmt_float(scores.brier_market)}  "
                f"delta (market-model): {_fmt_signed(scores.brier_improvement)}"
            ),
            (
                "  Log loss      model: "
                f"{_fmt_float(scores.log_loss_model)}  "
                f"market: {_fmt_float(scores.log_loss_market)}  "
                f"delta (market-model): {_fmt_signed(scores.log_loss_improvement)}"
            ),
        ]
    )
    if report.regime_scores:
        lines.append("By timing regime:")
        for reg in report.regime_scores:
            trunc_note = (
                f", truncated={reg.n_truncated_rows}"
                if reg.regime == "same_day"
                else ""
            )
            lines.append(
                f"  {reg.regime:<8} (n={reg.n_rows}{trunc_note})  "
                f"Brier model/mkt/delta: {_fmt_float(reg.brier_model)}/"
                f"{_fmt_float(reg.brier_market)}/{_fmt_signed(reg.brier_improvement)}  "
                f"LogLoss model/mkt/delta: {_fmt_float(reg.log_loss_model)}/"
                f"{_fmt_float(reg.log_loss_market)}/{_fmt_signed(reg.log_loss_improvement)}"
            )
    lines.extend(
        [
            "",
            "Reliability (binned by p_model):",
            "  Bin          N   Mean P(model)  Mean P(market)  Realized",
            "  ---------  ---  -------------  --------------  --------",
        ]
    )
    for bin_row in scores.reliability:
        lines.append(
            f"  {bin_row.label:<9}  {bin_row.count:>3}  "
            f"{_fmt_float(bin_row.mean_p_model):>13}  "
            f"{_fmt_float(bin_row.mean_p_market):>14}  "
            f"{_fmt_float(bin_row.realized_frequency):>8}"
        )

    lines.extend(
        [
            "",
            (
                f"Cluster bootstrap ({boot.iterations} iterations, seed={boot.seed}):"
            ),
            (
                "  Brier improvement (market-model) 95% CI: "
                f"{_fmt_ci(boot.brier_improvement_ci)}"
            ),
            (
                "  Log loss improvement (market-model) 95% CI: "
                f"{_fmt_ci(boot.log_loss_improvement_ci)}"
            ),
            (
                "  Model beats market gate (95% CI excludes zero): "
                f"{'PASS' if boot.gate_passed else 'FAIL'}"
            ),
            "",
            "Paper trading (settled markets):",
            f"  Total orders: {paper.total_orders}",
            (
                f"  Filled: {paper.filled_orders} "
                f"(fill rate: {_fmt_pct(paper.fill_rate)})"
            ),
            (
                f"  Wins: {paper.wins}, Losses: {paper.losses} "
                f"(win rate: {_fmt_pct(paper.win_rate)})"
            ),
            f"  Total filled cost: {_fmt_usd(paper.total_filled_cost)}",
            f"  Realized net P&L: {_fmt_usd(paper.realized_net_pnl)}",
            f"  ROI: {paper.roi_pct:.2f}%",
            (
                "  Excl. collapsed-ask fills (<0.03): "
                f"{paper.clean_filled_orders} filled "
                f"(excluded: {paper.collapsed_ask_fills}), "
                f"wins: {paper.clean_wins}, losses: {paper.clean_losses}, "
                f"cost: {_fmt_usd(paper.clean_total_filled_cost)}, "
                f"net P&L: {_fmt_usd(paper.clean_realized_net_pnl)}, "
                f"ROI: {paper.clean_roi_pct:.2f}%"
            ),
            (
                "  Mean time-to-fill: "
                f"{_fmt_float(paper.mean_time_to_fill_minutes, 2)} minutes"
            ),
            "",
            "Edge buckets (filled settled orders):",
            (
                "  Bucket    N   Claimed edge  Mean limit  "
                "Realized win  Realized edge"
            ),
            (
                "  -------  ---  ------------  ----------  "
                "------------  -------------"
            ),
        ]
    )
    for bucket in report.edge_buckets:
        lines.append(
            f"  {bucket.label:<7}  {bucket.count:>3}  "
            f"{_fmt_decimal_pct(bucket.mean_claimed_edge):>12}  "
            f"{_fmt_decimal(bucket.mean_limit_price):>10}  "
            f"{_fmt_decimal_pct(bucket.realized_win_rate):>12}  "
            f"{_fmt_decimal_pct(bucket.realized_edge):>13}"
        )

    lines.extend(
        [
            "",
            "Diagnostics:",
            f"  Settled city-days: {diag.settled_city_days}",
            f"  Resolution mismatches: {diag.resolution_mismatches}",
        ]
    )
    if diag.by_unit:
        for unit_diag in diag.by_unit:
            lines.append(
                f"  [{unit_diag.unit}] days={unit_diag.settled_city_days} "
                f"(sigma_days={unit_diag.sigma_days})  "
                f"mean_sigma_final: {_fmt_float(unit_diag.mean_sigma_final)}  "
                f"mean_bias (obs-mu): {_fmt_signed(unit_diag.mean_bias)}  "
                f"RMSE: {_fmt_float(unit_diag.realized_rmse)}"
            )
    else:
        lines.extend(
            [
                (
                    "  Mean predicted sigma_final: "
                    f"{_fmt_float(diag.mean_sigma_final)} "
                    f"(days={diag.sigma_days})"
                ),
                (
                    "  Realized RMSE(observed_high - mu): "
                    f"{_fmt_float(diag.realized_rmse)}"
                ),
            ]
        )
    return "\n".join(lines)
