"""Gamma market discovery for Polymarket weather events.

Observed response shape (from live ``gamma-api.polymarket.com/events`` fixtures,
saved under ``tests/fixtures/gamma_event_*.json``):

* Top level event: ``id``, ``slug``, ``title``, ``description``,
  ``resolutionSource``, ``eventDate``, ``endDate``, ``markets`` (list).
* Each market: ``groupItemTitle`` holds the bracket label (e.g. ``"37°F or
  below"``), ``question`` is prose, and ``outcomes``, ``outcomePrices`` and
  ``clobTokenIds`` are **JSON-encoded strings** (e.g. ``'["Yes", "No"]'``),
  not native JSON arrays. :func:`_decode_json_array` accepts either form.
* ``clobTokenIds[0]`` corresponds to ``outcomes[0]`` (``"Yes"`` in all
  fixtures); the Yes token is resolved by outcome name, not index.
* ``resolutionSource`` is an aviationweather.gov METAR URL containing
  ``ids=<ICAO>``; ``description`` names the airport and ICAO in parentheses.

Live fetch note: ``/events`` with ``limit > 50`` requires
``Accept-Encoding: gzip`` (otherwise HTTP 406 ``gzip_required``).
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import time
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

import httpx

from wedge.config import (
    HTTP_BACKOFF_BASE_SECONDS,
    HTTP_MAX_RETRIES,
    HTTP_TIMEOUT_SECONDS,
    USER_AGENT,
)
from wedge.db import (
    Unit,
    get_bracket_by_token,
    get_market_by_event_id,
    insert_bracket,
    insert_market,
)
from wedge.rules import (
    BracketLabelError,
    ParsedBracket,
    TilingResult,
    check_tiling,
    parse_bracket_label,
    rules_hash as compute_rules_hash,
)
from wedge.stations import STATIONS, Station

GAMMA_BASE_URL = "https://gamma-api.polymarket.com"
GAMMA_EVENTS_PATH = "/events"
GAMMA_MAX_PAGES = 50

logger = logging.getLogger("wedge.gamma")


class GammaParseError(ValueError):
    """Raised when a Gamma event/market payload does not have expected shape."""


class UnsupportedEventError(ValueError):
    """Raised when an event is not a supported highest-temperature city market."""


class GammaFetchError(RuntimeError):
    """Raised when the Gamma events endpoint cannot be fetched."""


# City token in slug/title -> expected ICAO station.
CITY_TO_ICAO: dict[str, str] = {
    "nyc": "KLGA",
    "new-york": "KLGA",
    "new-york-city": "KLGA",
    "chicago": "KORD",
    "dallas": "KDAL",
    "miami": "KMIA",
    "seattle": "KSEA",
    "atlanta": "KATL",
    "london": "EGLC",
    "seoul": "RKSI",
    "incheon": "RKSI",
}

STATION_CITY: dict[str, str] = {
    "KLGA": "New York",
    "KORD": "Chicago",
    "KDAL": "Dallas",
    "KMIA": "Miami",
    "KSEA": "Seattle",
    "KATL": "Atlanta",
    "EGLC": "London",
    "RKSI": "Seoul",
}

_MONTH_ABBR = {
    "Jan": 1, "Feb": 2, "Mar": 3, "Apr": 4, "May": 5, "Jun": 6,
    "Jul": 7, "Aug": 8, "Sep": 9, "Oct": 10, "Nov": 11, "Dec": 12,
}
_MONTH_FULL = {
    "january": 1, "february": 2, "march": 3, "april": 4, "may": 5, "june": 6,
    "july": 7, "august": 8, "september": 9, "october": 10, "november": 11, "december": 12,
}

_DESC_DATE_RE = re.compile(r"on (\d{1,2}) ([A-Z][a-z]{2}) '(\d{2})")
_EVENT_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_SLUG_DATE_RE = re.compile(r"-on-([a-z]+)-(\d{1,2})-(\d{4})$")
_SLUG_CITY_RE = re.compile(r"^highest-temperature-in-(.+?)-on-[a-z]+-\d{1,2}-\d{4}$")
_TITLE_CITY_RE = re.compile(r"highest temperature in (.+?) on ", re.IGNORECASE)
_PAREN_ICAO_RE = re.compile(r"\(([A-Z]{4})\)")


def _log_struct(log: logging.Logger, level: int, event: str, **fields: Any) -> None:
    """Emit a structured JSON-suffixed log line."""
    log.log(level, "%s %s", event, json.dumps(fields, sort_keys=True, default=str))


# --------------------------------------------------------------------------
# Parsed shapes
# --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class MarketSpec:
    gamma_market_id: str
    label: str
    question: str
    token_id_yes: str
    bracket: ParsedBracket


@dataclass(frozen=True, slots=True)
class SkippedMarket:
    gamma_market_id: str
    label: str | None
    reason: str


@dataclass(frozen=True, slots=True)
class EventSpec:
    event_id: str
    slug: str
    title: str
    city: str
    station: Station
    target_date_local: str
    unit: Unit
    rules_text: str
    rules_hash: str
    resolution_source: str | None
    resolution_ok: bool
    resolution_reasons: tuple[str, ...]
    brackets: tuple[MarketSpec, ...]
    skipped: tuple[SkippedMarket, ...]
    tiling: TilingResult


@dataclass(frozen=True, slots=True)
class IngestResult:
    event_id: str
    market_id: int
    station_icao: str
    target_date_local: str
    resolution_ok: bool
    rules_hash: str
    rules_hash_changed: bool
    inserted_brackets: int
    skipped_brackets: tuple[SkippedMarket, ...]
    tiling_ok: bool


# --------------------------------------------------------------------------
# Field decoding helpers
# --------------------------------------------------------------------------


def _decode_json_array(raw: Any, field: str) -> list[Any]:
    """Decode a Gamma field that is either a JSON-encoded string or a list."""
    if isinstance(raw, str):
        try:
            value = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise GammaParseError(f"{field} is not valid JSON: {raw!r}") from exc
    elif isinstance(raw, list):
        value = raw
    else:
        raise GammaParseError(f"{field} must be JSON string or list, got {type(raw).__name__}")
    if not isinstance(value, list):
        raise GammaParseError(f"{field} must decode to a list, got {type(value).__name__}")
    return value


def _yes_token_id(market: dict[str, Any]) -> tuple[list[str], list[str], str]:
    """Return (outcomes, clobTokenIds, yes_token_id) for a binary market."""
    market_id = str(market.get("id", ""))
    if "outcomes" not in market or "clobTokenIds" not in market:
        raise GammaParseError(f"market {market_id} missing outcomes/clobTokenIds")
    outcomes_raw = _decode_json_array(market["outcomes"], "outcomes")
    tokens_raw = _decode_json_array(market["clobTokenIds"], "clobTokenIds")
    outcomes = [str(o) for o in outcomes_raw]
    tokens = [str(t) for t in tokens_raw]
    if len(outcomes) != len(tokens):
        raise GammaParseError(
            f"market {market_id} outcomes/tokens length mismatch: {len(outcomes)} vs {len(tokens)}"
        )
    yes_positions = [i for i, o in enumerate(outcomes) if o.strip().lower() == "yes"]
    if len(yes_positions) != 1:
        raise GammaParseError(f"market {market_id} has no unique Yes outcome: {outcomes!r}")
    token_id = tokens[yes_positions[0]]
    if not token_id.strip():
        raise GammaParseError(f"market {market_id} has empty Yes token id")
    # Validate outcomePrices shape too when present (JSON string / list of strings).
    if "outcomePrices" in market and market["outcomePrices"] is not None:
        prices = _decode_json_array(market["outcomePrices"], "outcomePrices")
        if len(prices) != len(outcomes):
            raise GammaParseError(
                f"market {market_id} outcomePrices length mismatch: {len(prices)} vs {len(outcomes)}"
            )
    return outcomes, tokens, token_id


# --------------------------------------------------------------------------
# Station / date / resolution verification
# --------------------------------------------------------------------------


def station_for_event(raw_event: dict[str, Any]) -> Station:
    """Map an event to its expected Station via the city token in slug/title."""
    slug = str(raw_event.get("slug") or "")
    title = str(raw_event.get("title") or "")

    token: str | None = None
    m = _SLUG_CITY_RE.match(slug)
    if m:
        token = m.group(1).strip().lower()

    icao: str | None = CITY_TO_ICAO.get(token) if token else None
    if icao is None:
        tm = _TITLE_CITY_RE.search(title)
        if tm:
            name = tm.group(1).strip().lower()
            name = re.sub(r"\s*\(.*?\)", "", name).strip()
            for key in (name.replace(" ", "-"), name.replace(" ", "")):
                if key in CITY_TO_ICAO:
                    icao = CITY_TO_ICAO[key]
                    break
    if icao is None:
        raise UnsupportedEventError(f"unsupported temperature event city: slug={slug!r} title={title!r}")
    return STATIONS[icao]


def utc_iso_to_local_date(utc_iso: str, station: Station) -> str:
    """Convert a UTC ISO timestamp to the station-local calendar date."""
    dt = datetime.fromisoformat(utc_iso.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(station.zone).date().isoformat()


def extract_target_date_local(raw_event: dict[str, Any], station: Station) -> str:
    """Extract the observation calendar date in the station's local timezone.

    Primary source is the description phrase ``on 21 Dec '26``; cross-checked
    against Gamma's ``eventDate`` when present. Falls back to slug date, then to
    converting ``endDate`` UTC into the station's IANA timezone.
    """
    description = str(raw_event.get("description") or "")
    desc_date: str | None = None
    m = _DESC_DATE_RE.search(description)
    if m:
        day, mon, yy = int(m.group(1)), _MONTH_ABBR.get(m.group(2)), int(m.group(3))
        if mon is None:
            raise GammaParseError(f"unknown month abbreviation in description date: {m.group(0)!r}")
        try:
            desc_date = date(2000 + yy, mon, day).isoformat()
        except ValueError as exc:
            raise GammaParseError(f"invalid date in description: {m.group(0)!r}") from exc

    event_date_raw = raw_event.get("eventDate")
    event_date: str | None = None
    if isinstance(event_date_raw, str) and _EVENT_DATE_RE.match(event_date_raw):
        try:
            event_date = date.fromisoformat(event_date_raw).isoformat()
        except ValueError as exc:
            raise GammaParseError(f"invalid eventDate: {event_date_raw!r}") from exc

    if desc_date and event_date and desc_date != event_date:
        raise GammaParseError(
            f"description date {desc_date} disagrees with eventDate {event_date}"
        )
    if desc_date:
        return desc_date
    if event_date:
        return event_date

    slug = str(raw_event.get("slug") or "")
    sm = _SLUG_DATE_RE.search(slug)
    if sm:
        mon = _MONTH_FULL.get(sm.group(1))
        if mon is not None:
            try:
                return date(int(sm.group(3)), mon, int(sm.group(2))).isoformat()
            except ValueError:
                pass

    end_date = raw_event.get("endDate")
    if isinstance(end_date, str) and end_date:
        return utc_iso_to_local_date(end_date, station)

    raise GammaParseError(f"cannot determine target date for event {raw_event.get('id')!r}")


def verify_resolution_source(
    raw_event: dict[str, Any], station: Station
) -> tuple[bool, tuple[str, ...]]:
    """Check the description and resolutionSource reference the expected ICAO."""
    reasons: list[str] = []
    icao = station.icao
    description = raw_event.get("description")
    source = raw_event.get("resolutionSource")

    if not isinstance(description, str) or not description:
        reasons.append("description_missing")
        description = ""
    found_in_desc = set(_PAREN_ICAO_RE.findall(description))
    if icao not in found_in_desc:
        extra = f" found={sorted(found_in_desc)}" if found_in_desc else ""
        reasons.append(f"description_missing_icao:{icao}{extra}")

    if not isinstance(source, str) or not source:
        reasons.append("resolution_source_missing")
    else:
        parsed = urlparse(source)
        host = (parsed.hostname or "").lower()
        if host not in ("aviationweather.gov", "www.aviationweather.gov"):
            reasons.append(f"resolution_source_bad_host:{host or 'none'}")
        if parsed.path.rstrip("/") != "/api/data/metar":
            reasons.append(f"resolution_source_bad_path:{parsed.path or 'none'}")
        ids_values: list[str] = []
        for raw_ids in parse_qs(parsed.query).get("ids", []):
            ids_values.extend(part.strip().upper() for part in raw_ids.split(",") if part.strip())
        if icao not in ids_values:
            extra = f" found={sorted(set(ids_values))}" if ids_values else ""
            reasons.append(f"resolution_source_missing_icao:{icao}{extra}")

    return (not reasons, tuple(reasons))


# --------------------------------------------------------------------------
# Event parsing
# --------------------------------------------------------------------------


def parse_event(raw_event: dict[str, Any]) -> EventSpec:
    """Parse a raw Gamma event dict into a validated :class:`EventSpec`."""
    if not isinstance(raw_event, dict):
        raise GammaParseError(f"event must be dict, got {type(raw_event).__name__}")
    event_id = raw_event.get("id")
    if event_id is None or str(event_id).strip() == "":
        raise GammaParseError("event missing id")
    event_id = str(event_id)
    slug = str(raw_event.get("slug") or "")
    title = str(raw_event.get("title") or "")
    description = raw_event.get("description")
    if not isinstance(description, str) or not description.strip():
        raise GammaParseError(f"event {event_id} missing description")

    station = station_for_event(raw_event)
    target_date_local = extract_target_date_local(raw_event, station)
    resolution_ok, resolution_reasons = verify_resolution_source(raw_event, station)
    raw_source = raw_event.get("resolutionSource")
    resolution_source = raw_source if isinstance(raw_source, str) else None

    markets_raw = raw_event.get("markets")
    if not isinstance(markets_raw, list) or not markets_raw:
        raise GammaParseError(f"event {event_id} has no markets list")

    brackets: list[MarketSpec] = []
    skipped: list[SkippedMarket] = []
    for market in markets_raw:
        if not isinstance(market, dict):
            skipped.append(SkippedMarket("", None, "market_not_a_dict"))
            continue
        gamma_market_id = str(market.get("id", ""))
        raw_label = market.get("groupItemTitle")
        label = raw_label if isinstance(raw_label, str) else None
        question = str(market.get("question") or "")
        try:
            if not label or not label.strip():
                raise GammaParseError("missing groupItemTitle label")
            bracket = parse_bracket_label(label)
            if bracket.unit != station.unit:
                raise BracketLabelError(
                    f"label unit {bracket.unit} does not match station {station.icao} unit {station.unit}"
                )
            _outcomes, _tokens, token_id_yes = _yes_token_id(market)
        except (GammaParseError, BracketLabelError) as exc:
            skipped.append(
                SkippedMarket(gamma_market_id, label, f"{type(exc).__name__}: {exc}")
            )
            continue
        brackets.append(
            MarketSpec(
                gamma_market_id=gamma_market_id,
                label=label.strip(),
                question=question,
                token_id_yes=token_id_yes,
                bracket=bracket,
            )
        )

    tiling = check_tiling(b.bracket for b in brackets)
    return EventSpec(
        event_id=event_id,
        slug=slug,
        title=title,
        city=STATION_CITY.get(station.icao, station.name),
        station=station,
        target_date_local=target_date_local,
        unit=station.unit,
        rules_text=description,
        rules_hash=compute_rules_hash(description),
        resolution_source=resolution_source,
        resolution_ok=resolution_ok,
        resolution_reasons=resolution_reasons,
        brackets=tuple(brackets),
        skipped=tuple(skipped),
        tiling=tiling,
    )


# --------------------------------------------------------------------------
# Persistence
# --------------------------------------------------------------------------


def ingest_event(
    conn: sqlite3.Connection,
    raw_event: dict[str, Any],
    *,
    log: logging.Logger = logger,
) -> IngestResult:
    """Parse and persist an event/markets/brackets idempotently.

    * New event -> insert market row + bracket rows.
    * Existing event with same rules hash -> no-op on market, insert only
      unseen brackets.
    * Existing event with changed rules hash -> WARN (structured) and update
      stored rules_text/rules_hash.
    """
    spec = parse_event(raw_event)

    for skipped in spec.skipped:
        _log_struct(
            log,
            logging.WARNING,
            "bracket_skipped",
            event_id=spec.event_id,
            market_id=skipped.gamma_market_id,
            label=skipped.label,
            reason=skipped.reason,
        )
    if not spec.tiling.ok:
        _log_struct(
            log,
            logging.WARNING,
            "bracket_tiling_failed",
            event_id=spec.event_id,
            issues=list(spec.tiling.issues),
        )
    if not spec.resolution_ok:
        _log_struct(
            log,
            logging.WARNING,
            "resolution_check_failed",
            event_id=spec.event_id,
            icao=spec.station.icao,
            reasons=list(spec.resolution_reasons),
        )

    existing = get_market_by_event_id(conn, spec.event_id)
    rules_hash_changed = False
    if existing is None:
        market_id = insert_market(
            conn,
            event_id=spec.event_id,
            city=spec.city,
            icao=spec.station.icao,
            target_date_local=spec.target_date_local,
            unit=spec.unit,
            rules_text=spec.rules_text,
            rules_hash=spec.rules_hash,
            resolution_ok=spec.resolution_ok,
        )
    else:
        market_id = existing.id
        if existing.rules_hash != spec.rules_hash:
            rules_hash_changed = True
            _log_struct(
                log,
                logging.WARNING,
                "rules_hash_changed",
                event_id=spec.event_id,
                old_hash=existing.rules_hash,
                new_hash=spec.rules_hash,
            )
            conn.execute(
                "UPDATE markets SET rules_text = ?, rules_hash = ?, resolution_ok = ? WHERE id = ?",
                (spec.rules_text, spec.rules_hash, int(spec.resolution_ok), market_id),
            )
            conn.commit()

    inserted = 0
    for m in spec.brackets:
        if get_bracket_by_token(conn, m.token_id_yes) is None:
            insert_bracket(
                conn,
                market_id=market_id,
                token_id_yes=m.token_id_yes,
                label=m.label,
                low=m.bracket.low,
                high=m.bracket.high,
                kind=m.bracket.kind,
            )
            inserted += 1

    return IngestResult(
        event_id=spec.event_id,
        market_id=market_id,
        station_icao=spec.station.icao,
        target_date_local=spec.target_date_local,
        resolution_ok=spec.resolution_ok,
        rules_hash=spec.rules_hash,
        rules_hash_changed=rules_hash_changed,
        inserted_brackets=inserted,
        skipped_brackets=spec.skipped,
        tiling_ok=spec.tiling.ok,
    )


# --------------------------------------------------------------------------
# HTTP fetch (timeouts, exponential backoff, structured logging)
# --------------------------------------------------------------------------

_RETRYABLE_STATUS = {429, 500, 502, 503, 504}


def _fetch_events_page(
    client: httpx.Client,
    url: str,
    params: dict[str, Any],
    *,
    offset: int,
    max_retries: int,
    backoff_base: float,
    sleep: Callable[[float], None],
    log: logging.Logger,
) -> list[dict[str, Any]]:
    """Fetch one events page with bounded retries and backoff."""
    last_error: str = "unknown"
    for attempt in range(max_retries + 1):
        try:
            resp = client.get(url, params=params)
            if resp.status_code == 200:
                data = resp.json()
                if not isinstance(data, list):
                    raise GammaFetchError(
                        f"expected JSON list from {url}, got {type(data).__name__}"
                    )
                return data
            last_error = f"http_status={resp.status_code}"
            if resp.status_code not in _RETRYABLE_STATUS or attempt == max_retries:
                _log_struct(
                    log,
                    logging.ERROR,
                    "gamma_fetch_failed",
                    url=url,
                    offset=offset,
                    attempt=attempt + 1,
                    status=resp.status_code,
                )
                raise GammaFetchError(f"GET {url} failed with status {resp.status_code}")
        except httpx.HTTPError as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            if attempt == max_retries:
                _log_struct(
                    log,
                    logging.ERROR,
                    "gamma_fetch_failed",
                    url=url,
                    offset=offset,
                    attempt=attempt + 1,
                    error=last_error,
                )
                raise GammaFetchError(f"GET {url} failed after retries: {last_error}") from exc
        except ValueError as exc:  # JSON decode error
            _log_struct(
                log,
                logging.ERROR,
                "gamma_fetch_bad_json",
                url=url,
                offset=offset,
                attempt=attempt + 1,
                error=str(exc),
            )
            raise GammaFetchError(f"GET {url} returned invalid JSON") from exc

        delay = backoff_base * (2 ** attempt)
        _log_struct(
            log,
            logging.WARNING,
            "gamma_fetch_retry",
            url=url,
            offset=offset,
            attempt=attempt + 1,
            error=last_error,
            sleep_seconds=delay,
        )
        sleep(delay)
    raise GammaFetchError(f"GET {url} failed: {last_error}")  # pragma: no cover


def fetch_events(
    *,
    tag_slug: str = "weather",
    active: bool = True,
    closed: bool = False,
    limit: int = 100,
    max_pages: int = GAMMA_MAX_PAGES,
    timeout: float = HTTP_TIMEOUT_SECONDS,
    max_retries: int = HTTP_MAX_RETRIES,
    backoff_base: float = HTTP_BACKOFF_BASE_SECONDS,
    transport: httpx.BaseTransport | None = None,
    sleep: Callable[[float], None] = time.sleep,
    log: logging.Logger = logger,
) -> list[dict[str, Any]]:
    """Fetch active weather events from Gamma with offset pagination.

    Pages are requested with ``offset`` stepping by ``limit`` until a page
    returns fewer than ``limit`` items or ``max_pages`` is reached.
    """
    if limit <= 0:
        raise ValueError("limit must be positive")
    if max_pages <= 0:
        raise ValueError("max_pages must be positive")

    url = f"{GAMMA_BASE_URL}{GAMMA_EVENTS_PATH}"
    base_params: dict[str, Any] = {
        "tag_slug": tag_slug,
        "active": str(active).lower(),
        "closed": str(closed).lower(),
        "limit": limit,
    }
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
        "Accept-Encoding": "gzip",
    }
    events: list[dict[str, Any]] = []
    with httpx.Client(timeout=timeout, headers=headers, transport=transport) as client:
        for page in range(max_pages):
            offset = page * limit
            params = {**base_params, "offset": offset}
            page_events = _fetch_events_page(
                client,
                url,
                params,
                offset=offset,
                max_retries=max_retries,
                backoff_base=backoff_base,
                sleep=sleep,
                log=log,
            )
            events.extend(page_events)
            if len(page_events) < limit:
                return events
        _log_struct(
            log,
            logging.WARNING,
            "gamma_fetch_max_pages",
            url=url,
            limit=limit,
            max_pages=max_pages,
            events=len(events),
        )
    return events
