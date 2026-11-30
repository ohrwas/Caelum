"""Day windows, units and rounding.

Two ways of defining "the day" are used by the venues:
- "lst":   NWS climate reports (Kalshi) use Local Standard Time all year. During
           daylight saving time that day runs 1:00 AM to 12:59 AM local clock time.
- "local": Polymarket counts reports whose local clock time (with DST) falls on the date.
"""

import math
from datetime import date, datetime, time, timedelta, timezone
from functools import lru_cache
from zoneinfo import ZoneInfo


@lru_cache(maxsize=512)
def standard_offset(tz_name: str, year: int) -> timedelta:
    """UTC offset of the zone's standard (winter) time; uses whichever of Jan/Jul is smaller."""
    tz = ZoneInfo(tz_name)
    jan = datetime(year, 1, 15, 12, tzinfo=tz).utcoffset() or timedelta(0)
    jul = datetime(year, 7, 15, 12, tzinfo=tz).utcoffset() or timedelta(0)
    return min(jan, jul)


def day_window(tz_name: str, day: date, basis: str = "lst") -> tuple[datetime, datetime]:
    """UTC start and end of one day under the given basis."""
    if basis == "local":
        tz = ZoneInfo(tz_name)
        start = datetime.combine(day, time.min, tz).astimezone(timezone.utc)
        end = datetime.combine(day + timedelta(days=1), time.min, tz).astimezone(timezone.utc)
        return start, end
    start = datetime.combine(day, time.min, timezone.utc) - standard_offset(tz_name, day.year)
    return start, start + timedelta(days=1)


def day_of(tz_name: str, moment: datetime, basis: str = "lst") -> date:
    moment = moment.astimezone(timezone.utc)
    if basis == "local":
        return moment.astimezone(ZoneInfo(tz_name)).date()
    return (moment + standard_offset(tz_name, moment.year)).date()


def hours_left(tz_name: str, day: date, now: datetime, basis: str = "lst") -> float:
    """Hours until the day ends (0 when over)."""
    _, end = day_window(tz_name, day, basis)
    return max(0.0, (end - now).total_seconds() / 3600)


def hour_of_day(tz_name: str, moment: datetime, basis: str = "lst") -> float:
    """Hour since the start of the day containing `moment` (0-24, 23-25 on DST change days)."""
    start, _ = day_window(tz_name, day_of(tz_name, moment, basis), basis)
    return (moment.astimezone(timezone.utc) - start).total_seconds() / 3600


# Kept for callers that only know climate-report days.
def climate_day_window(tz_name: str, day: date) -> tuple[datetime, datetime]:
    return day_window(tz_name, day, "lst")


def climate_day_of(tz_name: str, moment: datetime) -> date:
    return day_of(tz_name, moment, "lst")


def standard_hour(tz_name: str, moment: datetime) -> float:
    return hour_of_day(tz_name, moment, "lst")


def round_half_up(value: float) -> int:
    """Round to the nearest whole number, with exact halves going up (the venues' rule)."""
    return math.floor(value + 0.5 + 1e-9)


def c_to_f(celsius: float) -> float:
    return celsius * 9 / 5 + 32


def f_to_c(fahrenheit: float) -> float:
    return (fahrenheit - 32) * 5 / 9


def whole_f_from_c(celsius: float) -> int:
    """ASOS measures whole °F and METAR stores tenths of °C; converting back recovers the whole degree."""
    return round_half_up(c_to_f(celsius))


def in_unit(celsius: float, unit: str) -> int:
    """A METAR temperature (°C) as the whole-degree value a venue settles on."""
    return round_half_up(c_to_f(celsius)) if unit == "F" else round_half_up(celsius)


def convert_f(value_f: float, unit: str) -> float:
    return value_f if unit == "F" else f_to_c(value_f)


def utc_now() -> datetime:
    return datetime.now(timezone.utc)
