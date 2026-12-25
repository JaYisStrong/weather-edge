"""aviationweather.gov observed truth and station-local running highs.

Observed raw METAR shape (from the live ``aviationweather.gov/api/data/metar``
``format=raw`` endpoint, saved under ``tests/fixtures/metar_*.txt``):

* One report per line, e.g.
  ``METAR KLGA 221051Z 30012KT 10SM SCT250 04/M06 A3022 RMK AO2 SLP233 T00441056``.
* Routine reports start with ``METAR`` (a corrected routine report may contain
  ``COR`` after the observation time, as in the KLGA fixture). Unplanned
  specials start with ``SPECI`` and are excluded from both final settlement
  highs and the intraday running high used to truncate same-day forecast
  probabilities, matching Polymarket's routine-METAR-only resolution rules.
  They are persisted with ``is_speci=True`` for audit.
* North American stations include an 8-digit tenths-of-°C ``T`` group in the
  remarks (``T00441056`` -> +4.4°C, dew point -5.6°C; ``T10340089`` -> -3.4°C).
  International stations commonly only report whole-degree body temperatures
  (``12/08``, ``M03/M05``).
* The station's native unit determines the reported whole-degree value:
  ``F`` stations convert with ``(°C * 9 / 5) + 32`` and round **half-up** using
  :class:`decimal.Decimal`; ``C`` stations round the °C value half-up directly.

Paper trading only: no wallet keys or authenticated APIs are used here.
"""

from __future__ import annotations

import calendar
import json
import logging
import re
import sqlite3
import time as time_module
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Any

import httpx

from wedge.config import (
    HTTP_BACKOFF_BASE_SECONDS,
    HTTP_MAX_RETRIES,
    HTTP_TIMEOUT_SECONDS,
    USER_AGENT,
)
from wedge.db import Observation, insert_observation, to_utc_iso
from wedge.stations import Station, get_station

METAR_BASE_URL = "https://aviationweather.gov"
METAR_PATH = "/api/data/metar"
METAR_URL = f"{METAR_BASE_URL}{METAR_PATH}"

logger = logging.getLogger("wedge.metar")

_RETRYABLE_STATUS = {429, 500, 502, 503, 504}
_STATION_RE = re.compile(r"^[A-Z0-9]{4}$")
_TIME_RE = re.compile(r"^(\d{2})(\d{2})(\d{2})Z$")
_T_GROUP_RE = re.compile(r"(?:^|\s)T([01])(\d{3})([01])(\d{3})(?=\s|$|=)")
_BODY_TEMP_RE = re.compile(r"^(M?\d{1,2})/(M?\d{1,2})$")
_ONE = Decimal("1")
_TEN = Decimal("10")
_NINE_FIFTHS = Decimal("9") / Decimal("5")
_THIRTY_TWO = Decimal("32")


class MetarParseError(ValueError):
    """Raised when a raw METAR report cannot be parsed."""


class MetarFetchError(RuntimeError):
    """Raised when the aviationweather.gov METAR endpoint cannot be fetched."""


@dataclass(frozen=True, slots=True)
class ParsedMetar:
    """A single parsed METAR report (temperature kept in exact tenths °C)."""

    icao: str
    obs_time: str
    observed_at: datetime
    temp_c: Decimal
    raw: str
    is_speci: bool


def _log_struct(log: logging.Logger, level: int, event: str, **fields: Any) -> None:
    log.log(level, "%s %s", event, json.dumps(fields, sort_keys=True, default=str))


def _as_decimal(value: Decimal | int | float | str) -> Decimal:
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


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


# --------------------------------------------------------------------------
# Pure parsing / unit conversion helpers
# --------------------------------------------------------------------------


def parse_t_group(line: str) -> Decimal | None:
    """Return the T-group temperature in °C, or ``None`` if absent/malformed.

    Format: ``T`` + temperature sign (``0`` positive / ``1`` negative) + three
    tenths digits + dew-point sign + three tenths digits. Only the temperature
    half is returned.
    """
    if not isinstance(line, str):
        return None
    match = _T_GROUP_RE.search(line)
    if match is None:
        return None
    sign = -1 if match.group(1) == "1" else 1
    tenths = int(match.group(2))
    if tenths == 0:
        return Decimal("0.0")
    return Decimal(sign * tenths) / _TEN


def parse_body_temperature(line: str) -> Decimal | None:
    """Return the whole-degree body temperature in °C, or ``None``.

    Only the report body before ``RMK`` is searched. ``M`` denotes a negative
    value (e.g. ``M03/M05`` -> -3°C).
    """
    if not isinstance(line, str):
        return None
    tokens = line.strip().split()
    if "RMK" in tokens:
        tokens = tokens[: tokens.index("RMK")]
    for token in tokens:
        match = _BODY_TEMP_RE.fullmatch(token)
        if match is None:
            continue
        raw_temp = match.group(1)
        sign = -1 if raw_temp.startswith("M") else 1
        digits = raw_temp[1:] if raw_temp.startswith("M") else raw_temp
        value = sign * int(digits)
        return Decimal("0") if value == 0 else Decimal(value)
    return None


def celsius_to_fahrenheit(temp_c: Decimal | int | float | str) -> Decimal:
    """Convert °C to °F exactly using Decimal arithmetic."""
    c = _as_decimal(temp_c)
    return (c * _NINE_FIFTHS) + _THIRTY_TWO


def round_half_up(value: Decimal | int | float | str) -> int:
    """Round to the nearest whole degree using ``ROUND_HALF_UP``."""
    d = _as_decimal(value)
    return int(d.quantize(_ONE, rounding=ROUND_HALF_UP))


def reported_temperature(
    temp_c: Decimal | int | float | str,
    unit: str,
) -> int:
    """Convert a Celsius observation to the station's whole-degree unit."""
    unit_upper = unit.upper()
    if unit_upper == "F":
        return round_half_up(celsius_to_fahrenheit(temp_c))
    if unit_upper == "C":
        return round_half_up(_as_decimal(temp_c))
    raise ValueError(f"unsupported station unit: {unit!r}")


def _shift_month(year: int, month: int, delta_months: int) -> tuple[int, int]:
    index = year * 12 + (month - 1) + delta_months
    return index // 12, index % 12 + 1


def _infer_obs_datetime(
    day: int,
    hour: int,
    minute: int,
    reference_time: datetime,
) -> datetime | None:
    """Infer the UTC date for a METAR ``ddhhmmZ`` timestamp.

    METAR timestamps omit the month/year. Walk backwards from the reference
    month until a valid calendar date not materially in the future is found.
    """
    if not (1 <= day <= 31 and 0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    tolerance = reference_time + timedelta(minutes=10)
    for months_back in range(0, 13):
        year, month = _shift_month(reference_time.year, reference_time.month, -months_back)
        max_day = calendar.monthrange(year, month)[1]
        if day > max_day:
            continue
        candidate = datetime(year, month, day, hour, minute, tzinfo=timezone.utc)
        if candidate <= tolerance:
            return candidate
    return None


def parse_metar_line(
    line: str,
    *,
    reference_time: datetime | None = None,
    include_speci: bool = False,
) -> ParsedMetar | None:
    """Parse one raw METAR line.

    Routine ``METAR`` and corrected routine ``METAR ... COR`` reports are
    accepted. ``SPECI`` reports are excluded by default (return ``None``);
    pass ``include_speci=True`` only when persisting them flagged for audit.
    """
    if not isinstance(line, str):
        raise TypeError("METAR line must be a string")
    stripped = line.strip()
    if not stripped:
        return None
    tokens = stripped.split()
    first = tokens[0].upper()
    is_speci = False
    if first == "SPECI":
        is_speci = True
        if not include_speci:
            return None
        idx = 1
    elif first in ("METAR", "COR"):
        idx = 1
    else:
        return None

    # Some feeds prefix corrected reports as "METAR COR <ICAO> ...".
    if idx < len(tokens) and tokens[idx].upper() == "COR":
        idx += 1
    if idx + 2 > len(tokens):
        return None

    icao = tokens[idx].upper()
    if not _STATION_RE.fullmatch(icao):
        return None
    time_match = _TIME_RE.fullmatch(tokens[idx + 1].upper())
    if time_match is None:
        return None

    ref = _coerce_utc_datetime(reference_time)
    day, hour, minute = (int(part) for part in time_match.groups())
    observed_at = _infer_obs_datetime(day, hour, minute, ref)
    if observed_at is None:
        return None

    temp_c = parse_t_group(stripped)
    if temp_c is None:
        temp_c = parse_body_temperature(stripped)
    if temp_c is None:
        return None

    return ParsedMetar(
        icao=icao,
        obs_time=to_utc_iso(observed_at),
        observed_at=observed_at,
        temp_c=temp_c,
        raw=stripped,
        is_speci=is_speci,
    )


def parse_metar_lines(
    lines: Iterable[str],
    *,
    reference_time: datetime | None = None,
    include_speci: bool = False,
) -> list[ParsedMetar]:
    """Parse raw METAR lines, skipping blanks/unparseable/SPECI by default."""
    parsed: list[ParsedMetar] = []
    ref = _coerce_utc_datetime(reference_time)
    for line in lines:
        item = parse_metar_line(
            line,
            reference_time=ref,
            include_speci=include_speci,
        )
        if item is not None:
            parsed.append(item)
    return parsed


# --------------------------------------------------------------------------
# HTTP fetch + idempotent persistence
# --------------------------------------------------------------------------


def _existing_observation(
    conn: sqlite3.Connection,
    *,
    icao: str,
    obs_time: str,
    is_speci: bool,
) -> Observation | None:
    row = conn.execute(
        """
        SELECT id, icao, obs_time, temp_c, raw, is_speci
        FROM observations
        WHERE icao = ? AND obs_time = ? AND is_speci = ?
        """,
        (icao, obs_time, int(bool(is_speci))),
    ).fetchone()
    if row is None:
        return None
    return Observation(
        id=int(row[0]),
        icao=row[1],
        obs_time=row[2],
        temp_c=row[3],
        raw=row[4],
        is_speci=bool(row[5]),
    )


def fetch_observations(
    conn: sqlite3.Connection,
    icao: str,
    *,
    hours: int = 24,
    timeout: float = HTTP_TIMEOUT_SECONDS,
    max_retries: int = HTTP_MAX_RETRIES,
    backoff_base: float = HTTP_BACKOFF_BASE_SECONDS,
    transport: httpx.BaseTransport | None = None,
    sleep: Callable[[float], None] = time_module.sleep,
    now: datetime | str | None = None,
    log: logging.Logger = logger,
) -> list[Observation]:
    """Fetch raw METAR observations and persist them idempotently.

    HTTP 204 (no observations) returns an empty list. Retryable 429/5xx and
    transport failures use exponential backoff. SPECI reports are persisted
    with ``is_speci=True`` for audit only; they are excluded from settlement
    ``observed_high`` and from intraday running-high truncation.
    """
    icao_upper = icao.upper()
    now_dt = _coerce_utc_datetime(now)
    params = {"ids": icao_upper, "format": "raw", "hours": hours}
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "text/plain, */*",
    }
    raw_lines: list[str] = []
    last_error = "unknown"
    with httpx.Client(timeout=timeout, headers=headers, transport=transport) as client:
        for attempt in range(max_retries + 1):
            try:
                resp = client.get(METAR_URL, params=params)
                if resp.status_code == 204:
                    raw_lines = []
                    last_error = ""
                    break
                if resp.status_code == 200:
                    raw_lines = resp.text.splitlines()
                    last_error = ""
                    break
                last_error = f"http_status={resp.status_code}"
                if resp.status_code not in _RETRYABLE_STATUS or attempt == max_retries:
                    _log_struct(
                        log,
                        logging.ERROR,
                        "metar_fetch_failed",
                        url=METAR_URL,
                        icao=icao_upper,
                        attempt=attempt + 1,
                        status=resp.status_code,
                    )
                    raise MetarFetchError(
                        f"GET {METAR_URL} for {icao_upper} failed with status {resp.status_code}"
                    )
            except httpx.HTTPError as exc:
                last_error = f"{type(exc).__name__}: {exc}"
                if attempt == max_retries:
                    _log_struct(
                        log,
                        logging.ERROR,
                        "metar_fetch_failed",
                        url=METAR_URL,
                        icao=icao_upper,
                        attempt=attempt + 1,
                        error=last_error,
                    )
                    raise MetarFetchError(
                        f"GET {METAR_URL} for {icao_upper} failed after retries: {last_error}"
                    ) from exc

            delay = backoff_base * (2**attempt)
            _log_struct(
                log,
                logging.WARNING,
                "metar_fetch_retry",
                url=METAR_URL,
                icao=icao_upper,
                attempt=attempt + 1,
                error=last_error,
                sleep_seconds=delay,
            )
            sleep(delay)

    persisted: list[Observation] = []
    seen_keys: set[tuple[str, str, bool]] = set()
    inserted_count = 0
    for line in raw_lines:
        parsed = parse_metar_line(
            line,
            reference_time=now_dt,
            include_speci=True,
        )
        if parsed is None:
            if line.strip():
                _log_struct(
                    log,
                    logging.WARNING,
                    "metar_parse_skipped",
                    icao=icao_upper,
                    raw=line.strip(),
                )
            continue
        if parsed.icao != icao_upper:
            _log_struct(
                log,
                logging.WARNING,
                "metar_parse_skipped",
                icao=icao_upper,
                reason="station_mismatch",
                parsed_icao=parsed.icao,
                raw=parsed.raw,
            )
            continue
        key = (parsed.icao, parsed.obs_time, parsed.is_speci)
        if key in seen_keys:
            continue
        seen_keys.add(key)

        existing = _existing_observation(
            conn,
            icao=parsed.icao,
            obs_time=parsed.obs_time,
            is_speci=parsed.is_speci,
        )
        if existing is None:
            try:
                obs_id = insert_observation(
                    conn,
                    icao=parsed.icao,
                    obs_time=parsed.obs_time,
                    temp_c=float(parsed.temp_c),
                    raw=parsed.raw,
                    is_speci=parsed.is_speci,
                )
                inserted_count += 1
            except sqlite3.IntegrityError:
                existing = _existing_observation(
                    conn,
                    icao=parsed.icao,
                    obs_time=parsed.obs_time,
                    is_speci=parsed.is_speci,
                )
                if existing is not None:
                    persisted.append(existing)
                    continue
                raise
            existing = Observation(
                id=obs_id,
                icao=parsed.icao,
                obs_time=parsed.obs_time,
                temp_c=float(parsed.temp_c),
                raw=parsed.raw,
                is_speci=parsed.is_speci,
            )
        persisted.append(existing)

    _log_struct(
        log,
        logging.INFO,
        "metar_fetch_complete",
        icao=icao_upper,
        hours=hours,
        lines=len(raw_lines),
        observations=len(persisted),
        inserted=inserted_count,
    )
    return persisted


# --------------------------------------------------------------------------
# Station-local daily observed high
# --------------------------------------------------------------------------


def local_day_bounds_utc(station: Station, target_date_local: str | date) -> tuple[datetime, datetime]:
    """Return the UTC half-open bounds ``[start, end)`` for a station-local day."""
    target = (
        date.fromisoformat(target_date_local)
        if isinstance(target_date_local, str)
        else target_date_local
    )
    tz = station.zone
    start_local = datetime.combine(target, time.min, tzinfo=tz)
    end_local = datetime.combine(target + timedelta(days=1), time.min, tzinfo=tz)
    return start_local.astimezone(timezone.utc), end_local.astimezone(timezone.utc)


def observed_high(
    conn: sqlite3.Connection,
    station: Station | str,
    target_date_local: str | date,
    *,
    include_speci: bool = False,
) -> int | None:
    """Compute the daily high in station-native whole degrees.

    Observations are filtered to the station's local midnight-to-midnight day
    (using its IANA timezone). By default ``SPECI`` observations are excluded,
    matching settlement and running-high rules; pass ``include_speci=True``
    only to explicitly inspect special reports. Returns ``None`` when the
    local day contains no qualifying observations.
    """
    station_obj = get_station(station) if isinstance(station, str) else station
    start_utc, end_utc = local_day_bounds_utc(station_obj, target_date_local)
    start_iso = to_utc_iso(start_utc)
    end_iso = to_utc_iso(end_utc)
    rows = conn.execute(
        """
        SELECT temp_c
        FROM observations
        WHERE icao = ? AND (? = 1 OR is_speci = 0)
          AND obs_time >= ? AND obs_time < ?
        ORDER BY obs_time, id
        """,
        (station_obj.icao, int(bool(include_speci)), start_iso, end_iso),
    ).fetchall()
    if not rows:
        return None
    reported_values = [
        reported_temperature(row[0], station_obj.unit)
        for row in rows
    ]
    return max(reported_values)


def running_observed_high(
    conn: sqlite3.Connection,
    station: Station | str,
    target_date_local: str | date,
) -> int | None:
    """Compute the intraday running high from routine METAR reports only."""
    return observed_high(conn, station, target_date_local)


def running_high_from_observations(
    observations: Iterable[Observation],
    station: Station | str,
    target_date_local: str | date,
) -> int | None:
    """Compute the running high from fetched routine METAR observations.

    ``SPECI`` special reports are excluded, matching Polymarket's official
    routine-METAR-only resolution rules. Returns ``None`` when no fetched
    routine observation falls on the station-local target calendar date.
    """
    station_obj = get_station(station) if isinstance(station, str) else station
    start_utc, end_utc = local_day_bounds_utc(station_obj, target_date_local)
    reported_values: list[int] = []
    for obs in observations:
        if obs.is_speci:
            continue
        if obs.icao.upper() != station_obj.icao:
            continue
        raw_time = obs.obs_time
        parsed_time = datetime.fromisoformat(raw_time.replace("Z", "+00:00"))
        if parsed_time.tzinfo is None:
            parsed_time = parsed_time.replace(tzinfo=timezone.utc)
        obs_dt = parsed_time.astimezone(timezone.utc)
        if start_utc <= obs_dt < end_utc:
            reported_values.append(
                reported_temperature(obs.temp_c, station_obj.unit)
            )
    return max(reported_values) if reported_values else None


# Friendly aliases for callers that prefer the longer names.
fetch_metar = fetch_observations
compute_observed_high = observed_high
compute_running_high = running_observed_high
