"""Airport stations traded on Polymarket daily-high temperature markets.

Coordinates are each airport's published reference point in decimal degrees
(latitude, longitude), longitude negative west of Greenwich.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal
from zoneinfo import ZoneInfo

from wedge.config import SIGMA_FLOOR_C, SIGMA_FLOOR_F

Unit = Literal["F", "C"]


@dataclass(frozen=True)
class Station:
    icao: str
    name: str
    lat: float
    lon: float
    tz: str
    unit: Unit

    def __post_init__(self) -> None:
        if self.unit not in ("F", "C"):
            raise ValueError(f"invalid unit {self.unit!r} for {self.icao}")
        if not -90.0 <= self.lat <= 90.0:
            raise ValueError(f"latitude out of range for {self.icao}: {self.lat}")
        if not -180.0 <= self.lon <= 180.0:
            raise ValueError(f"longitude out of range for {self.icao}: {self.lon}")
        ZoneInfo(self.tz)  # raises ZoneInfoNotFoundError on a bad IANA name

    @property
    def zone(self) -> ZoneInfo:
        return ZoneInfo(self.tz)

    @property
    def sigma_floor(self) -> float:
        """Minimum forecast dispersion, in this station's native unit."""
        return SIGMA_FLOOR_F if self.unit == "F" else SIGMA_FLOOR_C


_STATION_LIST: tuple[Station, ...] = (
    Station("KLGA", "LaGuardia Airport", 40.776927, -73.873966, "America/New_York", "F"),
    Station("KORD", "Chicago O'Hare International Airport", 41.978611, -87.904722, "America/Chicago", "F"),
    Station("KDAL", "Dallas Love Field", 32.847111, -96.851778, "America/Chicago", "F"),
    Station("KMIA", "Miami International Airport", 25.793250, -80.290556, "America/New_York", "F"),
    Station("KSEA", "Seattle-Tacoma International Airport", 47.450250, -122.308778, "America/Los_Angeles", "F"),
    Station("KATL", "Hartsfield-Jackson Atlanta International Airport", 33.636719, -84.428056, "America/New_York", "F"),
    Station("EGLC", "London City Airport", 51.505278, 0.055278, "Europe/London", "C"),
    Station("RKSI", "Incheon International Airport", 37.469100, 126.450500, "Asia/Seoul", "C"),
)

STATIONS: dict[str, Station] = {s.icao: s for s in _STATION_LIST}


def get_station(icao: str) -> Station:
    """Return the station for an ICAO code (case-insensitive)."""
    try:
        return STATIONS[icao.upper()]
    except KeyError:
        raise KeyError(f"unknown station ICAO: {icao!r}") from None


def station_codes() -> tuple[str, ...]:
    return tuple(STATIONS)
