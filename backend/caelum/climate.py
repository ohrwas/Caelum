"""Climate-day math.

Kalshi temperature markets settle on the daily climate report (CLI) for one
weather station. The National Weather Service builds that report on Local
Standard Time all year. During daylight saving time the "day" therefore runs
from 1:00 AM to 12:59 AM local clock time, not midnight to midnight.
"""

from datetime import date, datetime, time, timedelta, timezone
from functools import lru_cache
from zoneinfo import ZoneInfo


@lru_cache(maxsize=256)
def standard_offset(tz_name: str, year: int) -> timedelta:
    """UTC offset of the zone's standard (winter) time."""
    # Mid-January is standard time in every US zone, and Phoenix never changes.
    return datetime(year, 1, 15, 12, tzinfo=ZoneInfo(tz_name)).utcoffset() or timedelta(0)


def climate_day_window(tz_name: str, day: date) -> tuple[datetime, datetime]:
    """Return the UTC start and end of one climate day."""
    offset = standard_offset(tz_name, day.year)
    start = datetime.combine(day, time.min, timezone.utc) - offset
    return start, start + timedelta(days=1)


def climate_day_of(tz_name: str, moment: datetime) -> date:
    """Which climate day a UTC moment belongs to."""
    offset = standard_offset(tz_name, moment.year)
    return (moment.astimezone(timezone.utc) + offset).date()


def hours_left(tz_name: str, day: date, now: datetime) -> float:
    """Hours until the climate day ends (0 when it is over, 24+ when it has not started)."""
    _, end = climate_day_window(tz_name, day)
    return max(0.0, (end - now).total_seconds() / 3600)


def standard_hour(tz_name: str, moment: datetime) -> float:
    """Local standard-time hour of day (0-24) for a UTC moment."""
    local = moment.astimezone(timezone.utc) + standard_offset(tz_name, moment.year)
    return local.hour + local.minute / 60


def c_to_f(celsius: float) -> float:
    return celsius * 9 / 5 + 32


def whole_f_from_c(celsius: float) -> int:
    """ASOS measures whole Fahrenheit and METAR stores it as tenths of Celsius.

    Converting the tenths back and rounding recovers the original whole degree.
    """
    return round(c_to_f(celsius))


def utc_now() -> datetime:
    return datetime.now(timezone.utc)
