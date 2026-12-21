from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import pytest

from wedge.config import SIGMA_FLOOR_C, SIGMA_FLOOR_F
from wedge.stations import STATIONS, get_station, station_codes


EXPECTED = {
    "KLGA": (40.776927, -73.873966, "America/New_York", "F"),
    "KORD": (41.978611, -87.904722, "America/Chicago", "F"),
    "KDAL": (32.847111, -96.851778, "America/Chicago", "F"),
    "KMIA": (25.793250, -80.290556, "America/New_York", "F"),
    "KSEA": (47.450250, -122.308778, "America/Los_Angeles", "F"),
    "KATL": (33.636719, -84.428056, "America/New_York", "F"),
    "EGLC": (51.505278, 0.055278, "Europe/London", "C"),
    "RKSI": (37.469100, 126.450500, "Asia/Seoul", "C"),
}


def test_exactly_eight_stations():
    assert len(STATIONS) == 8
    assert set(STATIONS) == set(EXPECTED)
    assert set(station_codes()) == set(EXPECTED)


@pytest.mark.parametrize("icao", sorted(EXPECTED))
def test_station_fields(icao):
    lat, lon, tz, unit = EXPECTED[icao]
    s = get_station(icao)
    assert s.icao == icao
    assert s.lat == lat
    assert s.lon == lon
    assert s.tz == tz
    assert s.unit == unit
    assert s.name


@pytest.mark.parametrize("icao", sorted(EXPECTED))
def test_station_timezone_resolves(icao):
    s = get_station(icao)
    assert s.zone == ZoneInfo(EXPECTED[icao][2])
    # A winter and a summer instant must both be representable.
    for month in (1, 7):
        assert s.zone.utcoffset(datetime(2026, month, 15, 12, tzinfo=timezone.utc)) is not None


@pytest.mark.parametrize("icao", sorted(EXPECTED))
def test_sigma_floor_matches_unit(icao):
    s = get_station(icao)
    expected = SIGMA_FLOOR_F if s.unit == "F" else SIGMA_FLOOR_C
    assert s.sigma_floor == expected


def test_sigma_floor_values():
    assert SIGMA_FLOOR_F == 1.25
    assert SIGMA_FLOOR_C == 0.75
    assert get_station("KLGA").sigma_floor == 1.25
    assert get_station("EGLC").sigma_floor == 0.75


def test_get_station_case_insensitive():
    assert get_station("klga") is STATIONS["KLGA"]


def test_get_station_unknown_raises():
    with pytest.raises(KeyError):
        get_station("KJFK")


def test_station_codes_match_keys():
    assert all(k == v.icao for k, v in STATIONS.items())
    assert len(set(station_codes())) == 8


def test_invalid_station_rejected():
    from wedge.stations import Station

    with pytest.raises(ValueError):
        Station("XXXX", "Bad", 0.0, 0.0, "UTC", "K")
    with pytest.raises(ValueError):
        Station("YYYY", "Bad", 91.0, 0.0, "UTC", "F")
    with pytest.raises(ZoneInfoNotFoundError):
        Station("ZZZZ", "Bad", 0.0, 0.0, "Mars/Olympus", "F")
