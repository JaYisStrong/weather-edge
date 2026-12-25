"""Pure bracket-label parsing, tiling checks, and rules hashing.

Label formats observed in live Gamma weather event fixtures:

* lower bound:  ``"37°F or below"``, ``"3°C or below"``, ``"-2°C or below"``
* closed range: ``"38°F to 39°F"``
* closed single degree: ``"4°C"`` (means ``4 <= T <= 4``)
* upper bound:  ``"56°F or higher"``, ``"13°C or higher"``

No other label shapes appeared across active highest-temperature events when
this module was written; unrecognized labels raise :class:`BracketLabelError`
rather than being guessed at.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Iterable, Sequence

from wedge.db import BracketKind, Unit


class BracketLabelError(ValueError):
    """Raised when a bracket label does not match a known Gamma format."""


@dataclass(frozen=True, slots=True)
class ParsedBracket:
    low: int | None
    high: int | None
    kind: BracketKind
    unit: Unit

    def __post_init__(self) -> None:
        if self.kind == "closed":
            if self.low is None or self.high is None:
                raise ValueError("closed bracket requires both low and high")
            if self.low > self.high:
                raise ValueError(f"closed bracket low {self.low} > high {self.high}")
        elif self.kind == "lower":
            if self.low is not None or self.high is None:
                raise ValueError("lower bracket requires low=None and high set")
        elif self.kind == "upper":
            if self.low is None or self.high is not None:
                raise ValueError("upper bracket requires low set and high=None")
        else:  # pragma: no cover - defensive
            raise ValueError(f"unknown bracket kind {self.kind!r}")


@dataclass(frozen=True, slots=True)
class TilingResult:
    ok: bool
    issues: tuple[str, ...] = ()


_NUM = r"[+-]?\d+"
_UNIT = r"[FC]"
_LOWER_RE = re.compile(rf"^\s*(?P<n>{_NUM})\s*°\s*(?P<u>{_UNIT})\s+or\s+below\s*$", re.IGNORECASE)
_UPPER_RE = re.compile(rf"^\s*(?P<n>{_NUM})\s*°\s*(?P<u>{_UNIT})\s+or\s+higher\s*$", re.IGNORECASE)
_RANGE_RE = re.compile(
    rf"^\s*(?P<lo>{_NUM})\s*°\s*(?P<u1>{_UNIT})\s+to\s+(?P<hi>{_NUM})\s*°\s*(?P<u2>{_UNIT})\s*$",
    re.IGNORECASE,
)
_SINGLE_RE = re.compile(rf"^\s*(?P<n>{_NUM})\s*°\s*(?P<u>{_UNIT})\s*$", re.IGNORECASE)

# Characters that appear in live labels / API text.
_MINUS_EQUIVALENTS = str.maketrans({"\u2212": "-", "\u2012": "-", "\u00a0": " "})


def parse_bracket_label(label: str) -> ParsedBracket:
    """Parse one Gamma bracket label into ``(low, high, kind, unit)``.

    Bounds are integers in the label's native unit (°F or °C).
    Raises :class:`BracketLabelError` on any unrecognized or invalid label.
    """
    if not isinstance(label, str):
        raise BracketLabelError(f"label must be str, got {type(label).__name__}")
    text = label.translate(_MINUS_EQUIVALENTS).strip()
    if not text:
        raise BracketLabelError("empty bracket label")

    m = _LOWER_RE.match(text)
    if m:
        unit = m.group("u").upper()
        return ParsedBracket(low=None, high=int(m.group("n")), kind="lower", unit=unit)  # type: ignore[arg-type]

    m = _UPPER_RE.match(text)
    if m:
        unit = m.group("u").upper()
        return ParsedBracket(low=int(m.group("n")), high=None, kind="upper", unit=unit)  # type: ignore[arg-type]

    m = _RANGE_RE.match(text)
    if m:
        u1, u2 = m.group("u1").upper(), m.group("u2").upper()
        if u1 != u2:
            raise BracketLabelError(f"mixed units in range label: {label!r}")
        lo, hi = int(m.group("lo")), int(m.group("hi"))
        if lo > hi:
            raise BracketLabelError(f"reversed range in label: {label!r}")
        return ParsedBracket(low=lo, high=hi, kind="closed", unit=u1)  # type: ignore[arg-type]

    m = _SINGLE_RE.match(text)
    if m:
        unit = m.group("u").upper()
        n = int(m.group("n"))
        return ParsedBracket(low=n, high=n, kind="closed", unit=unit)  # type: ignore[arg-type]

    raise BracketLabelError(f"unrecognized bracket label: {label!r}")


def check_tiling(brackets: Iterable[ParsedBracket]) -> TilingResult:
    """Verify brackets partition the integer temperature line contiguously.

    A valid market has exactly one lower bracket (``<= H``), zero or more
    non-overlapping closed brackets, and exactly one upper bracket (``>= L``),
    all in the same unit, such that every integer belongs to exactly one
    bracket (no gaps, no overlaps).
    """
    items = list(brackets)
    issues: list[str] = []
    if not items:
        return TilingResult(ok=False, issues=("no brackets",))

    units = {b.unit for b in items}
    if len(units) > 1:
        issues.append(f"mixed units: {sorted(units)}")

    lowers = [b for b in items if b.kind == "lower"]
    uppers = [b for b in items if b.kind == "upper"]
    closeds = sorted(
        (b for b in items if b.kind == "closed"),
        key=lambda b: (b.low, b.high),  # type: ignore[return-value]
    )

    if len(lowers) != 1:
        issues.append(f"expected exactly 1 lower bracket, found {len(lowers)}")
    if len(uppers) != 1:
        issues.append(f"expected exactly 1 upper bracket, found {len(uppers)}")

    for b in closeds:
        assert b.low is not None and b.high is not None
        if b.low > b.high:
            issues.append(f"invalid closed bracket [{b.low}, {b.high}]")

    lower_high = lowers[0].high if len(lowers) == 1 else None
    upper_low = uppers[0].low if len(uppers) == 1 else None

    expected_next: int | None = lower_high + 1 if lower_high is not None else None
    for b in closeds:
        assert b.low is not None and b.high is not None
        if expected_next is not None:
            if b.low > expected_next:
                issues.append(f"gap: missing integers {expected_next}..{b.low - 1} before [{b.low}, {b.high}]")
            elif b.low < expected_next:
                issues.append(f"overlap: integer {b.low} already covered before [{b.low}, {b.high}]")
        expected_next = max(expected_next, b.high + 1) if expected_next is not None else b.high + 1

    if upper_low is not None and expected_next is not None:
        if upper_low > expected_next:
            issues.append(f"gap: missing integers {expected_next}..{upper_low - 1} before upper >= {upper_low}")
        elif upper_low < expected_next:
            issues.append(f"overlap: upper >= {upper_low} overlaps integers up to {expected_next - 1}")

    return TilingResult(ok=not issues, issues=tuple(issues))


def high_matches_bounds(
    kind: str,
    low: int | None,
    high: int | None,
    observed_high: int | float | Decimal | None,
) -> bool:
    """Check whether a station-unit observed high falls inside bracket bounds."""
    if observed_high is None:
        return False
    value = Decimal(str(observed_high))
    if kind == "lower":
        return high is not None and value <= Decimal(high)
    if kind == "upper":
        return low is not None and value >= Decimal(low)
    if kind == "closed":
        return (
            low is not None
            and high is not None
            and Decimal(low) <= value <= Decimal(high)
        )
    return False


def rules_hash(rules_text: str) -> str:
    """SHA-256 hex digest of the exact rules/description text."""
    return hashlib.sha256(rules_text.encode("utf-8")).hexdigest()
