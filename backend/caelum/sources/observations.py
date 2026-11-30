"""Live and historical observations at the settlement stations.

- aviationweather.gov: the latest METAR reports (routine and special), with
  temperatures in tenths of a degree and the 6-hour max/min groups.
- Iowa Environmental Mesonet (IEM): the archive of past reports and the parsed
  daily climate reports (CLI), which are the values markets settle on.
"""

import csv
import io
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

from caelum.climate import c_to_f, climate_day_window, whole_f_from_c
from caelum.http import Http, ProviderError
from caelum.stations import Station


@dataclass(frozen=True)
class Report:
    time: datetime  # UTC
    temp_f: int
    raw: str


@dataclass(frozen=True)
class DayObservations:
    """What the station has measured so far in one climate day."""

    station: str
    day: date
    reports: list[Report]
    six_hour_max_f: float | None
    six_hour_min_f: float | None
    latest: Report | None

    @property
    def max_f(self) -> int | None:
        values = [r.temp_f for r in self.reports]
        if self.six_hour_max_f is not None:
            values.append(round(self.six_hour_max_f))
        return max(values) if values else None

    @property
    def min_f(self) -> int | None:
        values = [r.temp_f for r in self.reports]
        if self.six_hour_min_f is not None:
            values.append(round(self.six_hour_min_f))
        return min(values) if values else None

    def age_minutes(self, now: datetime) -> float | None:
        return None if self.latest is None else (now - self.latest.time).total_seconds() / 60


@dataclass(frozen=True)
class ClimateReport:
    day: date
    high: int | None
    low: int | None
    high_time: str | None
    low_time: str | None
    product: str  # e.g. "202611292135-KOKX-CDUS41-CLINYC"; starts with the UTC issue time

    @property
    def issued(self) -> datetime | None:
        try:
            return datetime.strptime(self.product[:12], "%Y%m%d%H%M").replace(tzinfo=timezone.utc)
        except ValueError:
            return None

    def is_final(self, day_end: datetime) -> bool:
        """A report issued after its climate day ended covers the whole day."""
        return self.issued is not None and self.issued >= day_end

    def covers_until(self) -> datetime | None:
        """Reports are issued about 30 minutes after the time they are valid to."""
        return None if self.issued is None else self.issued - timedelta(minutes=30)


class Observations:
    def __init__(self, http: Http) -> None:
        self.http = http

    def metars(self, stations: list[Station], hours: int = 30) -> dict[str, list[dict]]:
        """Raw METAR records per ICAO, newest first.

        aviationweather.gov returns at most 400 records per request, so stations are
        asked for in small batches (about 70 reports per station per 30 hours).
        """
        out: dict[str, list[dict]] = {s.icao: [] for s in stations}
        batches = [stations[i:i + 4] for i in range(0, len(stations), 4)]

        def fetch(batch):
            data = self.http.get_json(
                "https://aviationweather.gov/api/data/metar",
                {"ids": ",".join(s.icao for s in batch), "format": "json", "hours": hours},
                ttl=60,
            )
            records = data if isinstance(data, list) else []
            if len(records) >= 400:
                raise ProviderError("aviationweather.gov truncated the METAR list; use smaller batches")
            return records

        with ThreadPoolExecutor(max_workers=6) as pool:
            for records in pool.map(fetch, batches):
                for item in records:
                    out.setdefault(item.get("icaoId", ""), []).append(item)
        return out

    def day(self, station: Station, day: date, metars: list[dict]) -> DayObservations:
        start, end = climate_day_window(station.tz, day)
        reports: list[Report] = []
        six_max: list[float] = []
        six_min: list[float] = []
        for item in metars:
            moment = _parse(item.get("reportTime") or item.get("obsTime"))
            if moment is None or not (start <= moment < end):
                continue
            if item.get("temp") is not None:
                reports.append(Report(moment, whole_f_from_c(float(item["temp"])), str(item.get("rawOb", ""))))
            # 6-hour max/min groups cover the six hours before the report; keep them only
            # when that whole window sits inside the climate day.
            if moment - timedelta(hours=6) >= start:
                if item.get("maxT") is not None:
                    six_max.append(c_to_f(float(item["maxT"])))
                if item.get("minT") is not None:
                    six_min.append(c_to_f(float(item["minT"])))
        reports.sort(key=lambda r: r.time)
        return DayObservations(
            station=station.code,
            day=day,
            reports=reports,
            six_hour_max_f=max(six_max) if six_max else None,
            six_hour_min_f=min(six_min) if six_min else None,
            latest=reports[-1] if reports else None,
        )

    def climate_reports(self, station: Station, year: int) -> dict[date, ClimateReport]:
        """Parsed CLI reports for one station and year (IEM). Includes today's preliminary report."""
        data = self.http.get_json(
            "https://mesonet.agron.iastate.edu/json/cli.py",
            {"station": station.icao, "year": year},
            ttl=900,
        )
        out: dict[date, ClimateReport] = {}
        for row in data.get("results", []):
            try:
                day = date.fromisoformat(row["valid"])
            except (KeyError, ValueError):
                continue
            out[day] = ClimateReport(
                day=day,
                high=_int(row.get("high")),
                low=_int(row.get("low")),
                high_time=row.get("high_time"),
                low_time=row.get("low_time"),
                product=str(row.get("product", "")),
            )
        return out

    def climate_reports_on(self, day: date) -> dict[str, ClimateReport]:
        """Every station's latest climate report for one date, in one request (IEM). Keyed by ICAO."""
        data = self.http.get_json("https://mesonet.agron.iastate.edu/geojson/cli.py", {"dt": day.isoformat()}, ttl=600)
        out: dict[str, ClimateReport] = {}
        for feature in data.get("features", []):
            row = feature.get("properties", {})
            if row.get("valid") != day.isoformat():
                continue
            out[str(row.get("station"))] = ClimateReport(
                day=day,
                high=_int(row.get("high")),
                low=_int(row.get("low")),
                high_time=row.get("high_time"),
                low_time=row.get("low_time"),
                product=str(row.get("product", "")),
            )
        return out

    def report_history(self, station: Station, start: date, end: date) -> list[tuple[datetime, int]]:
        """Archived METAR temperatures (whole °F) from IEM, oldest first."""
        text = self.http.get_text(
            "https://mesonet.agron.iastate.edu/cgi-bin/request/asos.py",
            {
                "station": station.code,
                "data": "tmpf",
                "year1": start.year, "month1": start.month, "day1": start.day,
                "year2": end.year, "month2": end.month, "day2": end.day,
                "tz": "Etc/UTC",
                "format": "onlycomma",
                "latlon": "no",
                "missing": "M",
                "report_type": [3, 4],
            },
            ttl=6 * 3600,
        )
        rows: list[tuple[datetime, int]] = []
        for row in csv.DictReader(io.StringIO(text)):
            value = row.get("tmpf")
            if not value or value == "M":
                continue
            try:
                moment = datetime.strptime(row["valid"], "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)
                rows.append((moment, round(float(value))))
            except (KeyError, ValueError):
                continue
        if not rows and "station" not in text:
            raise ProviderError(f"IEM returned no observations for {station.code}")
        return rows


def _parse(value) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        return None


def _int(value) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
