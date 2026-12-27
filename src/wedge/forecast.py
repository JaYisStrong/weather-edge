"""Open-Meteo ensemble forecast ingestion for station daily-high markets.

Observed response shape (live fixture ``tests/fixtures/open_meteo_klga.json``,
requested with ``models=ecmwf_ifs025,gfs025``):

* Top level keys: ``latitude``, ``longitude``, ``elevation``,
  ``generationtime_ms``, ``utc_offset_seconds``, ``timezone``,
  ``timezone_abbreviation``, ``hourly_units``, ``hourly``. There is **no**
  model run timestamp field in the response, so ``model_run_time`` is ``None``
  unless the payload later supplies one.
* ``hourly.time`` holds naive local ISO timestamps in the requested station
  timezone (e.g. ``"2026-12-21T00:00"``), 72 entries for ``forecast_days=3``.
* Requesting ``gfs025`` returns GEFS keys suffixed ``ncep_gefs025`` (not
  ``gfs025``). Each model contributes an un-suffixed deterministic control
  column plus numbered member columns:

  - ECMWF control:  ``temperature_2m_ecmwf_ifs025_ensemble``
  - ECMWF members:  ``temperature_2m_member01_ecmwf_ifs025_ensemble`` .. ``member50``
  - GEFS control:   ``temperature_2m_ncep_gefs025``
  - GEFS members:   ``temperature_2m_member01_ncep_gefs025`` .. ``member30``

  Only ``memberNN`` columns are perturbed ensemble members; the two control
  columns are excluded from the returned member max lists.
"""

from __future__ import annotations

import logging
import math
import re
import time as time_module
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Iterable
from zoneinfo import ZoneInfo

import httpx

from wedge.config import (
    HTTP_BACKOFF_BASE_SECONDS,
    HTTP_MAX_RETRIES,
    HTTP_TIMEOUT_SECONDS,
    USER_AGENT,
)
from wedge.runtime import log_struct as _log_struct
from wedge.stations import Station

FORECAST_BASE_URL = "https://ensemble-api.open-meteo.com/v1/ensemble"

DEFAULT_FORECAST_DAYS = 3
DEFAULT_MIN_VALID_COVERAGE = 0.75

_MEMBER_KEY_RE = re.compile(r"^temperature_2m_member(\d+)_(.+)$")
_RETRYABLE_STATUS = {429, 500, 502, 503, 504}

logger = logging.getLogger("wedge.forecast")


class ForecastFetchError(RuntimeError):
    """Raised when the Open-Meteo ensemble endpoint cannot be fetched."""


class ForecastParseError(ValueError):
    """Raised when an Open-Meteo ensemble payload has unexpected shape."""


@dataclass(frozen=True, slots=True)
class EnsembleForecast:
    icao: str
    target_date_local: str
    unit: str
    ecmwf_maxes: list[float]
    gfs_maxes: list[float]
    fetched_at: str
    model_run_time: str | None
    n_hours: int


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _utc_iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# --------------------------------------------------------------------------
# Member-key classification
# --------------------------------------------------------------------------


def _family(suffix: str) -> str | None:
    s = suffix.lower()
    if "ecmwf" in s:
        return "ecmwf"
    if "gefs" in s or "gfs" in s:
        return "gfs"
    return None


def _member_entries(hourly_keys: Iterable[str]) -> tuple[list[tuple[int, str]], list[tuple[int, str]]]:
    ecmwf: list[tuple[int, str]] = []
    gfs: list[tuple[int, str]] = []
    for key in hourly_keys:
        m = _MEMBER_KEY_RE.match(key)
        if not m:
            continue
        idx, suffix = int(m.group(1)), m.group(2)
        fam = _family(suffix)
        if fam == "ecmwf":
            ecmwf.append((idx, key))
        elif fam == "gfs":
            gfs.append((idx, key))
    ecmwf.sort(key=lambda pair: pair[0])
    gfs.sort(key=lambda pair: pair[0])
    return ecmwf, gfs


def split_member_keys(hourly_keys: Iterable[str]) -> tuple[list[str], list[str]]:
    """Split hourly temperature keys into sorted ECMWF and GFS member keys.

    Control columns (no ``memberNN`` segment) and non-member keys (``time``)
    are excluded.
    """
    ecmwf, gfs = _member_entries(hourly_keys)
    return [k for _i, k in ecmwf], [k for _i, k in gfs]


# --------------------------------------------------------------------------
# Local-day slicing
# --------------------------------------------------------------------------


def expected_local_day_hours(target_date_local: str, station: Station) -> int:
    """Expected hourly rows in the station-local day (23/24/25 across DST)."""
    try:
        d = date.fromisoformat(target_date_local)
    except ValueError as exc:
        raise ForecastParseError(f"invalid target_date_local: {target_date_local!r}") from exc
    tz = station.zone
    start_local = datetime(d.year, d.month, d.day, 0, 0, tzinfo=tz)
    next_d = d + timedelta(days=1)
    end_local = datetime(next_d.year, next_d.month, next_d.day, 0, 0, tzinfo=tz)
    start_utc = start_local.astimezone(timezone.utc)
    end_utc = end_local.astimezone(timezone.utc)
    return int((end_utc - start_utc).total_seconds() // 3600)


def _parse_timestamp(ts: str, station: Station) -> datetime:
    if not isinstance(ts, str):
        raise ForecastParseError(f"timestamp must be str, got {type(ts).__name__}")
    raw = ts[:-1] + "+00:00" if ts.endswith("Z") else ts
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise ForecastParseError(f"invalid forecast timestamp: {ts!r}") from exc
    if dt.tzinfo is None:
        # Observed: Open-Meteo returns naive local wall times for requested tz.
        return dt.replace(tzinfo=station.zone)
    return dt.astimezone(station.zone)


def select_local_day_indices(
    times: list[str], station: Station, target_date_local: str
) -> list[int]:
    """Indices of timestamps belonging to the station-local calendar day.

    Strictly ``[00:00, 24:00)`` local time: previous-day 23:00 and next-day
    00:00 are excluded, while a 23-hour spring-forward day and a 25-hour
    fall-back day (including a repeated local hour) are kept intact.
    """
    try:
        target = date.fromisoformat(target_date_local)
    except ValueError as exc:
        raise ForecastParseError(f"invalid target_date_local: {target_date_local!r}") from exc
    indices: list[int] = []
    for i, ts in enumerate(times):
        local_dt = _parse_timestamp(ts, station)
        if local_dt.date() == target:
            indices.append(i)
    return indices


# --------------------------------------------------------------------------
# Payload parsing
# --------------------------------------------------------------------------


def _is_valid_temp(v: Any) -> bool:
    if v is None or isinstance(v, bool):
        return False
    if not isinstance(v, (int, float)):
        return False
    return math.isfinite(v)


def parse_ensemble_payload(
    payload: dict[str, Any],
    station: Station,
    target_date_local: str,
    *,
    fetched_at: str | None = None,
    min_valid_hours: int | None = None,
    min_coverage: float = DEFAULT_MIN_VALID_COVERAGE,
    log: logging.Logger = logger,
) -> EnsembleForecast:
    """Compute per-member daily maxes for one station-local calendar day.

    Members with fewer than ``min_valid_hours`` valid (non-None, finite)
    values in the local day are skipped. When ``min_valid_hours`` is omitted
    the threshold is ``ceil(min_coverage * expected local-day hours)``.
    """
    if not isinstance(payload, dict):
        raise ForecastParseError(f"payload must be dict, got {type(payload).__name__}")
    payload_tz = payload.get("timezone")
    if payload_tz is not None and payload_tz != station.tz:
        raise ForecastParseError(
            f"payload timezone {payload_tz!r} does not match station tz {station.tz!r}"
        )
    hourly = payload.get("hourly")
    if not isinstance(hourly, dict):
        raise ForecastParseError("payload missing hourly dict")
    times = hourly.get("time")
    if not isinstance(times, list):
        raise ForecastParseError("hourly.time missing or not a list")

    indices = select_local_day_indices(times, station, target_date_local)
    expected_hours = expected_local_day_hours(target_date_local, station)
    if min_valid_hours is None:
        min_valid = max(1, math.ceil(expected_hours * min_coverage))
    else:
        if min_valid_hours < 0:
            raise ValueError("min_valid_hours must be >= 0")
        min_valid = min_valid_hours

    ecmwf_entries, gfs_entries = _member_entries(hourly.keys())
    if not ecmwf_entries:
        raise ForecastParseError("no ECMWF ensemble member keys found in hourly payload")
    if not gfs_entries:
        raise ForecastParseError("no GFS ensemble member keys found in hourly payload")

    def _collect(entries: list[tuple[int, str]]) -> list[float]:
        maxes: list[float] = []
        for _idx, key in entries:
            values = hourly.get(key)
            if not isinstance(values, list):
                raise ForecastParseError(f"hourly[{key!r}] is not a list")
            if len(values) != len(times):
                raise ForecastParseError(
                    f"hourly[{key!r}] length {len(values)} != time length {len(times)}"
                )
            valid = [float(values[i]) for i in indices if _is_valid_temp(values[i])]
            if len(valid) < min_valid:
                _log_struct(
                    log,
                    logging.WARNING,
                    "forecast_member_insufficient_hours",
                    station=station.icao,
                    target_date_local=target_date_local,
                    member=key,
                    valid_hours=len(valid),
                    min_valid_hours=min_valid,
                )
                continue
            maxes.append(max(valid))
        return maxes

    ecmwf_maxes = _collect(ecmwf_entries)
    gfs_maxes = _collect(gfs_entries)

    model_run_time_raw = payload.get("model_run_time")
    model_run_time = (
        model_run_time_raw.strip()
        if isinstance(model_run_time_raw, str) and model_run_time_raw.strip()
        else None
    )

    return EnsembleForecast(
        icao=station.icao,
        target_date_local=target_date_local,
        unit=station.unit,
        ecmwf_maxes=ecmwf_maxes,
        gfs_maxes=gfs_maxes,
        fetched_at=fetched_at if fetched_at is not None else utc_now_iso(),
        model_run_time=model_run_time,
        n_hours=len(indices),
    )


# --------------------------------------------------------------------------
# HTTP fetch with retries
# --------------------------------------------------------------------------


def build_ensemble_params(station: Station, *, forecast_days: int = DEFAULT_FORECAST_DAYS) -> dict[str, Any]:
    return {
        "latitude": station.lat,
        "longitude": station.lon,
        "hourly": "temperature_2m",
        "models": "ecmwf_ifs025,gfs025",
        "temperature_unit": "fahrenheit" if station.unit == "F" else "celsius",
        "timezone": station.tz,
        "forecast_days": forecast_days,
    }


def _get_json_with_retry(
    url: str,
    params: dict[str, Any],
    *,
    station: Station,
    timeout: float,
    max_retries: int,
    backoff_base: float,
    transport: httpx.BaseTransport | None,
    sleep: Callable[[float], None],
    log: logging.Logger,
) -> dict[str, Any]:
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
        "Accept-Encoding": "gzip",
    }
    last_error = "unknown"
    with httpx.Client(timeout=timeout, headers=headers, transport=transport) as client:
        for attempt in range(max_retries + 1):
            try:
                resp = client.get(url, params=params)
                if resp.status_code == 200:
                    try:
                        data = resp.json()
                    except ValueError as exc:
                        _log_struct(
                            log,
                            logging.ERROR,
                            "forecast_fetch_bad_json",
                            station=station.icao,
                            url=url,
                            attempt=attempt + 1,
                            error=str(exc),
                        )
                        raise ForecastFetchError(f"GET {url} returned invalid JSON") from exc
                    if not isinstance(data, dict):
                        raise ForecastFetchError(
                            f"expected JSON object from {url}, got {type(data).__name__}"
                        )
                    return data
                last_error = f"http_status={resp.status_code}"
                if resp.status_code not in _RETRYABLE_STATUS or attempt == max_retries:
                    _log_struct(
                        log,
                        logging.ERROR,
                        "forecast_fetch_failed",
                        station=station.icao,
                        url=url,
                        attempt=attempt + 1,
                        status=resp.status_code,
                    )
                    raise ForecastFetchError(
                        f"GET {url} failed with status {resp.status_code} for {station.icao}"
                    )
            except httpx.HTTPError as exc:
                last_error = f"{type(exc).__name__}: {exc}"
                if attempt == max_retries:
                    _log_struct(
                        log,
                        logging.ERROR,
                        "forecast_fetch_failed",
                        station=station.icao,
                        url=url,
                        attempt=attempt + 1,
                        error=last_error,
                    )
                    raise ForecastFetchError(
                        f"GET {url} failed after retries for {station.icao}: {last_error}"
                    ) from exc

            delay = backoff_base * (2 ** attempt)
            _log_struct(
                log,
                logging.WARNING,
                "forecast_fetch_retry",
                station=station.icao,
                url=url,
                attempt=attempt + 1,
                error=last_error,
                sleep_seconds=delay,
            )
            sleep(delay)
    raise ForecastFetchError(f"GET {url} failed: {last_error}")  # pragma: no cover


def _fetch_ensemble_payload(
    station: Station,
    *,
    forecast_days: int,
    timeout: float,
    max_retries: int,
    backoff_base: float,
    transport: httpx.BaseTransport | None,
    sleep: Callable[[float], None],
    now: Callable[[], datetime] | None,
    log: logging.Logger,
) -> tuple[dict[str, Any], str]:
    """Fetch one 3-day ensemble payload plus its fetch timestamp."""
    params = build_ensemble_params(station, forecast_days=forecast_days)
    payload = _get_json_with_retry(
        FORECAST_BASE_URL,
        params,
        station=station,
        timeout=timeout,
        max_retries=max_retries,
        backoff_base=backoff_base,
        transport=transport,
        sleep=sleep,
        log=log,
    )
    fetched_at = _utc_iso(now()) if now is not None else utc_now_iso()
    return payload, fetched_at


def fetch_ensemble(
    station: Station,
    target_date_local: str,
    *,
    forecast_days: int = DEFAULT_FORECAST_DAYS,
    timeout: float = HTTP_TIMEOUT_SECONDS,
    max_retries: int = HTTP_MAX_RETRIES,
    backoff_base: float = HTTP_BACKOFF_BASE_SECONDS,
    transport: httpx.BaseTransport | None = None,
    sleep: Callable[[float], None] = time_module.sleep,
    now: Callable[[], datetime] | None = None,
    min_valid_hours: int | None = None,
    min_coverage: float = DEFAULT_MIN_VALID_COVERAGE,
    log: logging.Logger = logger,
) -> EnsembleForecast:
    """Fetch ensemble data for one station/day and reduce to member maxes."""
    payload, fetched_at = _fetch_ensemble_payload(
        station,
        forecast_days=forecast_days,
        timeout=timeout,
        max_retries=max_retries,
        backoff_base=backoff_base,
        transport=transport,
        sleep=sleep,
        now=now,
        log=log,
    )
    return parse_ensemble_payload(
        payload,
        station,
        target_date_local,
        fetched_at=fetched_at,
        min_valid_hours=min_valid_hours,
        min_coverage=min_coverage,
        log=log,
    )


@dataclass
class ForecastClient:
    """Per-scan ensemble client caching one payload fetch per station ICAO."""

    forecast_days: int = DEFAULT_FORECAST_DAYS
    timeout: float = HTTP_TIMEOUT_SECONDS
    max_retries: int = HTTP_MAX_RETRIES
    backoff_base: float = HTTP_BACKOFF_BASE_SECONDS
    transport: httpx.BaseTransport | None = None
    sleep: Callable[[float], None] = field(default=time_module.sleep)
    now: Callable[[], datetime] | None = None
    min_valid_hours: int | None = None
    min_coverage: float = DEFAULT_MIN_VALID_COVERAGE
    log: logging.Logger = field(default=logger)
    _cache: dict[tuple[str, str], EnsembleForecast] = field(default_factory=dict, init=False, repr=False)
    _payload_cache: dict[str, tuple[dict[str, Any], str]] = field(
        default_factory=dict, init=False, repr=False
    )

    def _station_payload(self, station: Station) -> tuple[dict[str, Any], str]:
        cached = self._payload_cache.get(station.icao)
        if cached is not None:
            return cached
        payload, fetched_at = _fetch_ensemble_payload(
            station,
            forecast_days=self.forecast_days,
            timeout=self.timeout,
            max_retries=self.max_retries,
            backoff_base=self.backoff_base,
            transport=self.transport,
            sleep=self.sleep,
            now=self.now,
            log=self.log,
        )
        self._payload_cache[station.icao] = (payload, fetched_at)
        return payload, fetched_at

    def _parse_and_cache(
        self,
        station: Station,
        target_date_local: str,
        payload: dict[str, Any],
        fetched_at: str,
    ) -> EnsembleForecast:
        key = (station.icao, target_date_local)
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        result = parse_ensemble_payload(
            payload,
            station,
            target_date_local,
            fetched_at=fetched_at,
            min_valid_hours=self.min_valid_hours,
            min_coverage=self.min_coverage,
            log=self.log,
        )
        self._cache[key] = result
        return result

    def fetch(self, station: Station, target_date_local: str) -> EnsembleForecast:
        """Fetch one station/day forecast, reusing the station's 3-day payload."""
        key = (station.icao, target_date_local)
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        payload, fetched_at = self._station_payload(station)
        return self._parse_and_cache(station, target_date_local, payload, fetched_at)

    def fetch_for_date_from_cache(
        self, station: Station, target_date_local: str
    ) -> EnsembleForecast:
        """Parse another date from an already-fetched station payload."""
        key = (station.icao, target_date_local)
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        cached_payload = self._payload_cache.get(station.icao)
        if cached_payload is None:
            return self.fetch(station, target_date_local)
        payload, fetched_at = cached_payload
        return self._parse_and_cache(station, target_date_local, payload, fetched_at)
