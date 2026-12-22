import copy
import hashlib
import json
import logging
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

from wedge.db import (
    connect,
    get_bracket_by_token,
    get_market_by_event_id,
    init_db,
    list_brackets,
)
from wedge.gamma import (
    GammaFetchError,
    GammaParseError,
    UnsupportedEventError,
    _decode_json_array,
    _yes_token_id,
    extract_target_date_local,
    fetch_events,
    ingest_event,
    parse_event,
    station_for_event,
    utc_iso_to_local_date,
    verify_resolution_source,
)
from wedge.rules import (
    BracketLabelError,
    ParsedBracket,
    check_tiling,
    parse_bracket_label,
    rules_hash,
)
from wedge.stations import STATIONS

FIXTURES = Path(__file__).parent / "fixtures"

NYC_FIXTURE = FIXTURES / "gamma_event_nyc_2026-12-21.json"
LONDON_FIXTURE = FIXTURES / "gamma_event_london_2026-12-21.json"
CHICAGO_FIXTURE = FIXTURES / "gamma_event_chicago_2026-12-21.json"

FIXTURE_CASES = [
    (NYC_FIXTURE, "1585808", "KLGA", "F", "New York"),
    (LONDON_FIXTURE, "1585262", "EGLC", "C", "London"),
    (CHICAGO_FIXTURE, "1585770", "KORD", "F", "Chicago"),
]


def load_fixture(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.fixture()
def conn():
    c = connect(":memory:")
    init_db(c)
    yield c
    c.close()


# --------------------------------------------------------------------------
# Fixture shape (recorded real Gamma responses)
# --------------------------------------------------------------------------


@pytest.mark.parametrize("path", [NYC_FIXTURE, LONDON_FIXTURE, CHICAGO_FIXTURE])
def test_fixture_gamma_json_encoded_fields_are_strings(path):
    event = load_fixture(path)
    assert event["markets"]
    for market in event["markets"]:
        # Verified in the saved live fixtures: all three are JSON strings.
        assert isinstance(market["clobTokenIds"], str)
        assert isinstance(market["outcomes"], str)
        assert isinstance(market["outcomePrices"], str)

        outcomes = json.loads(market["outcomes"])
        tokens = json.loads(market["clobTokenIds"])
        prices = json.loads(market["outcomePrices"])
        assert outcomes == ["Yes", "No"]
        assert len(tokens) == 2 and all(isinstance(t, str) and t.isdigit() for t in tokens)
        assert len(prices) == 2 and all(Decimal(p) >= 0 for p in prices)
        # Label lives in groupItemTitle; question is prose.
        assert isinstance(market["groupItemTitle"], str)
        assert isinstance(market["question"], str)


def test_decode_json_array_accepts_string_and_list_and_rejects_bad():
    assert _decode_json_array('["Yes", "No"]', "outcomes") == ["Yes", "No"]
    assert _decode_json_array(["Yes", "No"], "outcomes") == ["Yes", "No"]
    with pytest.raises(GammaParseError):
        _decode_json_array("not json", "outcomes")
    with pytest.raises(GammaParseError):
        _decode_json_array('{"a": 1}', "outcomes")
    with pytest.raises(GammaParseError):
        _decode_json_array(None, "outcomes")


def test_yes_token_resolved_by_outcome_name_not_index():
    market = {
        "id": "m1",
        "outcomes": json.dumps(["No", "Yes"]),
        "clobTokenIds": json.dumps(["111", "222"]),
        "outcomePrices": json.dumps(["0.4", "0.6"]),
    }
    outcomes, tokens, token_yes = _yes_token_id(market)
    assert outcomes == ["No", "Yes"]
    assert token_yes == "222"

    with pytest.raises(GammaParseError):
        _yes_token_id({"id": "m2", "outcomes": '["A", "B"]', "clobTokenIds": '["1", "2"]'})
    with pytest.raises(GammaParseError):
        _yes_token_id({"id": "m3", "outcomes": '["Yes", "No"]', "clobTokenIds": '["1"]'})


# --------------------------------------------------------------------------
# Bracket label parsing
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("label", "expected"),
    [
        # Observed Fahrenheit formats
        ("37°F or below", ParsedBracket(None, 37, "lower", "F")),
        ("38°F to 39°F", ParsedBracket(38, 39, "closed", "F")),
        ("56°F or higher", ParsedBracket(56, None, "upper", "F")),
        # Observed Celsius formats
        ("3°C or below", ParsedBracket(None, 3, "lower", "C")),
        ("4°C", ParsedBracket(4, 4, "closed", "C")),
        ("13°C or higher", ParsedBracket(13, None, "upper", "C")),
        # Negative values exist in live universe (e.g. Moscow/Warsaw)
        ("-1°C", ParsedBracket(-1, -1, "closed", "C")),
        ("-2°C or below", ParsedBracket(None, -2, "lower", "C")),
        ("−3°C or higher", ParsedBracket(-3, None, "upper", "C")),
    ],
)
def test_parse_bracket_label_valid(label, expected):
    assert parse_bracket_label(label) == expected


@pytest.mark.parametrize(
    "label",
    [
        "",
        "   ",
        "about 40°F",
        "40-41°F",
        "40°F to 41°C",
        "41°F to 40°F",
        "40°F or above",
        "40°F or lower",
        "°F or below",
        "40 or below",
    ],
)
def test_parse_bracket_label_invalid(label):
    with pytest.raises(BracketLabelError):
        parse_bracket_label(label)


def test_parse_bracket_label_rejects_non_string():
    with pytest.raises(BracketLabelError):
        parse_bracket_label(None)  # type: ignore[arg-type]


def test_all_fixture_labels_parse_into_expected_bounds():
    nyc = parse_event(load_fixture(NYC_FIXTURE))
    assert [b.bracket.kind for b in nyc.brackets] == ["lower"] + ["closed"] * 9 + ["upper"]
    assert nyc.brackets[0].bracket == ParsedBracket(None, 37, "lower", "F")
    assert nyc.brackets[1].bracket == ParsedBracket(38, 39, "closed", "F")
    assert nyc.brackets[-1].bracket == ParsedBracket(56, None, "upper", "F")

    london = parse_event(load_fixture(LONDON_FIXTURE))
    assert [b.bracket.kind for b in london.brackets] == ["lower"] + ["closed"] * 9 + ["upper"]
    assert london.brackets[0].bracket == ParsedBracket(None, 3, "lower", "C")
    assert london.brackets[1].bracket == ParsedBracket(4, 4, "closed", "C")
    assert london.brackets[5].bracket == ParsedBracket(8, 8, "closed", "C")
    assert london.brackets[-1].bracket == ParsedBracket(13, None, "upper", "C")

    chicago = parse_event(load_fixture(CHICAGO_FIXTURE))
    assert [b.bracket.kind for b in chicago.brackets] == ["lower"] + ["closed"] * 9 + ["upper"]
    assert chicago.brackets[0].bracket == ParsedBracket(None, 35, "lower", "F")
    assert chicago.brackets[1].bracket == ParsedBracket(36, 37, "closed", "F")
    assert chicago.brackets[-1].bracket == ParsedBracket(54, None, "upper", "F")


# --------------------------------------------------------------------------
# Event parsing against all three fixtures
# --------------------------------------------------------------------------


@pytest.mark.parametrize("path,event_id,icao,unit,city", FIXTURE_CASES)
def test_parse_event_fixture(path, event_id, icao, unit, city):
    raw = load_fixture(path)
    spec = parse_event(raw)

    assert spec.event_id == event_id
    assert spec.station.icao == icao
    assert spec.unit == unit
    assert spec.city == city
    assert spec.target_date_local == "2026-12-21"
    assert spec.resolution_ok is True
    assert spec.resolution_reasons == ()
    assert spec.resolution_source is not None
    assert f"ids={icao}" in spec.resolution_source

    # rules hash is sha256 of the exact description text
    assert spec.rules_text == raw["description"]
    assert spec.rules_hash == hashlib.sha256(raw["description"].encode("utf-8")).hexdigest()
    assert spec.rules_hash == rules_hash(raw["description"])
    assert len(spec.rules_hash) == 64

    # 11 markets per fixture, all parsed, none skipped
    assert len(spec.brackets) == 11
    assert len(spec.skipped) == 0
    assert all(b.bracket.unit == unit for b in spec.brackets)

    # bracket labels and Yes tokens match the raw Gamma markets
    for market_spec, raw_market in zip(spec.brackets, raw["markets"]):
        assert market_spec.gamma_market_id == raw_market["id"]
        assert market_spec.label == raw_market["groupItemTitle"]
        tokens = json.loads(raw_market["clobTokenIds"])
        yes_index = json.loads(raw_market["outcomes"]).index("Yes")
        assert market_spec.token_id_yes == tokens[yes_index]


@pytest.mark.parametrize("path", [NYC_FIXTURE, LONDON_FIXTURE, CHICAGO_FIXTURE])
def test_fixture_tiling_is_contiguous_partition(path):
    spec = parse_event(load_fixture(path))
    result = check_tiling(b.bracket for b in spec.brackets)
    assert result.ok, result.issues
    assert spec.tiling.ok, spec.tiling.issues


# --------------------------------------------------------------------------
# Station mapping / target date / resolution verification
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "token,icao",
    [
        ("nyc", "KLGA"),
        ("chicago", "KORD"),
        ("dallas", "KDAL"),
        ("miami", "KMIA"),
        ("seattle", "KSEA"),
        ("atlanta", "KATL"),
        ("london", "EGLC"),
        ("seoul", "RKSI"),
    ],
)
def test_station_for_event_maps_all_eight_tokens(token, icao):
    station = station_for_event(
        {"slug": f"highest-temperature-in-{token}-on-december-21-2026", "title": "Highest temperature"}
    )
    assert station is STATIONS[icao]


def test_station_for_event_unsupported_raises():
    with pytest.raises(UnsupportedEventError):
        station_for_event(
            {"slug": "highest-temperature-in-warsaw-on-december-21-2026", "title": "Highest temperature in Warsaw on December 21?"}
        )


def test_utc_iso_to_local_date_uses_station_zone_and_dst():
    # 03:00Z on Dec 22 is Dec 21 22:00 in New York (EST)
    assert utc_iso_to_local_date("2026-12-22T03:00:00Z", STATIONS["KLGA"]) == "2026-12-21"
    # same instant is Dec 22 03:00 in London (GMT)
    assert utc_iso_to_local_date("2026-12-22T03:00:00Z", STATIONS["EGLC"]) == "2026-12-22"
    # Seoul is UTC+9
    assert utc_iso_to_local_date("2026-12-21T15:30:00Z", STATIONS["RKSI"]) == "2026-12-22"
    # summer DST: 23:30Z is Jul 2 00:30 in London (BST) but Jul 1 19:30 in NY (EDT)
    assert utc_iso_to_local_date("2026-07-01T23:30:00Z", STATIONS["EGLC"]) == "2026-07-02"
    assert utc_iso_to_local_date("2026-07-01T23:30:00Z", STATIONS["KLGA"]) == "2026-07-01"


def test_extract_target_date_fallbacks():
    klga = STATIONS["KLGA"]
    # endDate fallback converts UTC to station-local date
    fallback = {
        "slug": "no-date-here",
        "description": "no date phrase",
        "endDate": "2026-12-22T03:00:00Z",
    }
    assert extract_target_date_local(fallback, klga) == "2026-12-21"

    # description vs eventDate mismatch is an error
    bad = {"description": "on 21 Dec '26", "eventDate": "2026-12-22"}
    with pytest.raises(GammaParseError):
        extract_target_date_local(bad, klga)

    # slug fallback
    slug_only = {
        "slug": "highest-temperature-in-nyc-on-december-22-2026",
        "description": "no date phrase",
    }
    assert extract_target_date_local(slug_only, klga) == "2026-12-22"


def test_resolution_verification_accepts_all_fixtures():
    for path, _eid, icao, _unit, _city in FIXTURE_CASES:
        raw = load_fixture(path)
        ok, reasons = verify_resolution_source(raw, STATIONS[icao])
        assert ok is True and reasons == ()


def test_resolution_verification_flags_description_icao_mismatch():
    raw = copy.deepcopy(load_fixture(NYC_FIXTURE))
    raw["description"] = raw["description"].replace("(KLGA)", "(KORD)")
    spec = parse_event(raw)
    # expected station still derives from the NYC slug
    assert spec.station.icao == "KLGA"
    assert spec.resolution_ok is False
    assert any("description_missing_icao:KLGA" in r for r in spec.resolution_reasons)


def test_resolution_verification_flags_bad_source_host_or_ids():
    raw = copy.deepcopy(load_fixture(NYC_FIXTURE))
    raw["resolutionSource"] = raw["resolutionSource"].replace(
        "aviationweather.gov", "example.com"
    )
    spec = parse_event(raw)
    assert spec.resolution_ok is False
    assert any("bad_host" in r for r in spec.resolution_reasons)

    raw2 = copy.deepcopy(load_fixture(NYC_FIXTURE))
    raw2["resolutionSource"] = raw2["resolutionSource"].replace("ids=KLGA", "ids=KORD")
    spec2 = parse_event(raw2)
    assert spec2.resolution_ok is False
    assert any("resolution_source_missing_icao:KLGA" in r for r in spec2.resolution_reasons)


def test_unparseable_and_wrong_unit_markets_are_skipped():
    raw = copy.deepcopy(load_fixture(NYC_FIXTURE))
    raw["markets"][1]["groupItemTitle"] = "about 38°F"
    raw["markets"][2]["groupItemTitle"] = "40°C to 41°C"  # wrong unit for KLGA
    spec = parse_event(raw)
    assert len(spec.brackets) == 9
    reasons = {s.gamma_market_id: s.reason for s in spec.skipped}
    assert reasons[raw["markets"][1]["id"]].startswith("BracketLabelError")
    assert "unit" in reasons[raw["markets"][2]["id"]]
    # skipping brackets breaks tiling
    assert spec.tiling.ok is False


# --------------------------------------------------------------------------
# Tiling checks (synthetic gaps/overlaps)
# --------------------------------------------------------------------------


def _nyc_brackets():
    return [b.bracket for b in parse_event(load_fixture(NYC_FIXTURE)).brackets]


def test_tiling_detects_gap():
    brackets = _nyc_brackets()
    # remove "44°F to 45°F"
    brackets = [b for b in brackets if not (b.kind == "closed" and b.low == 44)]
    result = check_tiling(brackets)
    assert result.ok is False
    assert any("gap" in issue and "44" in issue for issue in result.issues)


def test_tiling_detects_overlap():
    brackets = _nyc_brackets()
    patched = []
    for b in brackets:
        if b.kind == "closed" and b.low == 44:
            patched.append(ParsedBracket(43, 45, "closed", "F"))
        else:
            patched.append(b)
    result = check_tiling(patched)
    assert result.ok is False
    assert any("overlap" in issue for issue in result.issues)


def test_tiling_detects_missing_lower_or_upper():
    brackets = _nyc_brackets()
    result = check_tiling(brackets[1:])
    assert result.ok is False
    assert any("1 lower" in issue for issue in result.issues)

    result = check_tiling(brackets[:-1])
    assert result.ok is False
    assert any("1 upper" in issue for issue in result.issues)


def test_tiling_detects_mixed_units_and_empty():
    brackets = _nyc_brackets()
    brackets[3] = ParsedBracket(42, 43, "closed", "C")
    result = check_tiling(brackets)
    assert result.ok is False
    assert any("mixed units" in issue for issue in result.issues)

    empty = check_tiling([])
    assert empty.ok is False


def test_tiling_accepts_minimal_two_tail_partition():
    result = check_tiling(
        [
            ParsedBracket(None, 5, "lower", "F"),
            ParsedBracket(6, None, "upper", "F"),
        ]
    )
    assert result.ok is True


# --------------------------------------------------------------------------
# Ingestion + rules hash change warning
# --------------------------------------------------------------------------


def test_ingest_event_inserts_market_and_brackets(conn):
    raw = load_fixture(NYC_FIXTURE)
    result = ingest_event(conn, raw)

    assert result.event_id == "1585808"
    assert result.station_icao == "KLGA"
    assert result.target_date_local == "2026-12-21"
    assert result.resolution_ok is True
    assert result.rules_hash_changed is False
    assert result.inserted_brackets == 11
    assert result.tiling_ok is True

    market = get_market_by_event_id(conn, "1585808")
    assert market is not None and market.id == result.market_id
    assert market.icao == "KLGA"
    assert market.city == "New York"
    assert market.unit == "F"
    assert market.target_date_local == "2026-12-21"
    assert market.resolution_ok is True
    assert market.rules_hash == rules_hash(raw["description"])

    brackets = list_brackets(conn, market.id)
    assert len(brackets) == 11
    assert [b.kind for b in brackets] == ["lower"] + ["closed"] * 9 + ["upper"]
    assert brackets[0].low is None and brackets[0].high == 37
    assert brackets[-1].low == 56 and brackets[-1].high is None
    yes_token = json.loads(raw["markets"][0]["clobTokenIds"])[0]
    assert get_bracket_by_token(conn, yes_token).label == "37°F or below"


def test_ingest_event_is_idempotent_and_warns_on_rules_hash_change(conn, caplog):
    raw = load_fixture(NYC_FIXTURE)
    first = ingest_event(conn, raw)
    assert first.inserted_brackets == 11

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="wedge.gamma"):
        second = ingest_event(conn, raw)
    assert second.rules_hash_changed is False
    assert second.inserted_brackets == 0
    assert second.market_id == first.market_id
    assert "rules_hash_changed" not in caplog.text
    assert conn.execute("SELECT COUNT(*) FROM markets").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM brackets").fetchone()[0] == 11

    amended = copy.deepcopy(raw)
    amended["description"] = raw["description"] + "\nAmended rule text."
    new_hash = hashlib.sha256(amended["description"].encode("utf-8")).hexdigest()
    assert new_hash != first.rules_hash

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="wedge.gamma"):
        third = ingest_event(conn, amended)
    assert third.rules_hash_changed is True
    assert third.market_id == first.market_id
    assert third.inserted_brackets == 0
    assert third.rules_hash == new_hash

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert any("rules_hash_changed" in r.getMessage() for r in warnings)
    msg = "\n".join(r.getMessage() for r in warnings)
    assert "1585808" in msg
    assert first.rules_hash in msg
    assert new_hash in msg

    stored = get_market_by_event_id(conn, "1585808")
    assert stored.rules_hash == new_hash
    assert stored.rules_text.endswith("Amended rule text.")
    assert conn.execute("SELECT COUNT(*) FROM markets").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM brackets").fetchone()[0] == 11


def test_ingest_all_three_fixtures(conn):
    for path, event_id, icao, unit, _city in FIXTURE_CASES:
        result = ingest_event(conn, load_fixture(path))
        assert result.station_icao == icao
        assert result.inserted_brackets == 11
        market = get_market_by_event_id(conn, event_id)
        assert market.icao == icao and market.unit == unit
    assert conn.execute("SELECT COUNT(*) FROM markets").fetchone()[0] == 3
    assert conn.execute("SELECT COUNT(*) FROM brackets").fetchone()[0] == 33


# --------------------------------------------------------------------------
# HTTP fetch (MockTransport; no live network in tests)
# --------------------------------------------------------------------------


def test_fetch_events_success_sends_expected_params_and_headers():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["ua"] = request.headers.get("user-agent")
        seen["ae"] = request.headers.get("accept-encoding")
        return httpx.Response(200, json=[{"id": "1", "slug": "x"}])

    events = fetch_events(transport=httpx.MockTransport(handler))
    assert events == [{"id": "1", "slug": "x"}]
    assert "gamma-api.polymarket.com/events" in seen["url"]
    assert "tag_slug=weather" in seen["url"]
    assert "active=true" in seen["url"]
    assert "closed=false" in seen["url"]
    assert "limit=100" in seen["url"]
    assert "offset=0" in seen["url"]
    assert seen["ua"] and "weather-edge" in seen["ua"]
    assert "gzip" in (seen["ae"] or "")


def test_fetch_events_paginates_past_first_100_events():
    page_requests: list[tuple[int, int]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        offset = int(request.url.params["offset"])
        limit = int(request.url.params["limit"])
        page_requests.append((offset, limit))
        if offset == 0:
            return httpx.Response(
                200, json=[{"id": f"event-{i}"} for i in range(limit)]
            )
        if offset == limit:
            return httpx.Response(
                200, json=[{"id": "event-100"}, {"id": "event-101"}]
            )
        raise AssertionError(f"unexpected offset: {offset}")

    events = fetch_events(transport=httpx.MockTransport(handler))

    assert page_requests == [(0, 100), (100, 100)]
    assert len(events) == 102
    assert events[0]["id"] == "event-0"
    assert events[99]["id"] == "event-99"
    assert events[-2:] == [{"id": "event-100"}, {"id": "event-101"}]


def test_fetch_events_stops_at_max_pages_guard(caplog):
    page_requests: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        offset = int(request.url.params["offset"])
        page_requests.append(offset)
        return httpx.Response(
            200, json=[{"id": f"event-{offset}-{i}"} for i in range(2)]
        )

    with caplog.at_level(logging.WARNING, logger="wedge.gamma"):
        events = fetch_events(
            limit=2,
            max_pages=3,
            transport=httpx.MockTransport(handler),
        )

    assert page_requests == [0, 2, 4]
    assert len(events) == 6
    assert "gamma_fetch_max_pages" in caplog.text
    assert "max_pages" in caplog.text


def test_fetch_events_retries_with_exponential_backoff(caplog):
    statuses = iter([500, 429, 200])
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        code = next(statuses)
        if code == 200:
            return httpx.Response(200, json=[{"id": "ok"}])
        return httpx.Response(code, json={"error": "busy"})

    with caplog.at_level(logging.WARNING, logger="wedge.gamma"):
        events = fetch_events(
            transport=httpx.MockTransport(handler),
            max_retries=3,
            backoff_base=0.5,
            sleep=sleeps.append,
        )
    assert events == [{"id": "ok"}]
    assert sleeps == [0.5, 1.0]
    assert "gamma_fetch_retry" in caplog.text


def test_fetch_events_gives_up_and_raises(caplog):
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"error": "down"})

    with caplog.at_level(logging.ERROR, logger="wedge.gamma"):
        with pytest.raises(GammaFetchError):
            fetch_events(
                transport=httpx.MockTransport(handler),
                max_retries=2,
                backoff_base=0.25,
                sleep=sleeps.append,
            )
    assert sleeps == [0.25, 0.5]
    assert "gamma_fetch_failed" in caplog.text


def test_fetch_events_retries_transport_errors():
    attempts = {"n": 0}
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise httpx.ConnectError("boom", request=request)
        return httpx.Response(200, json=[])

    events = fetch_events(
        transport=httpx.MockTransport(handler),
        max_retries=1,
        backoff_base=0.1,
        sleep=sleeps.append,
    )
    assert events == []
    assert attempts["n"] == 2
    assert sleeps == [0.1]
