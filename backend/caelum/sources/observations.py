"""Live and historical observations at settlement stations.

- aviationweather.gov: the latest METAR reports (routine and special).
- Iowa Environmental Mesonet (IEM): the archive of past reports (worldwide) and the
  parsed NWS daily climate reports (CLI), which Kalshi settles on.

Temperatures are read exactly as the venues read them: the T-group remark (tenths of
°C) when present, otherwise the whole-°C body group.
"""

import csv
import io
import re
import time as clock
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

from caelum.climate import c_to_f, day_window, in_unit
from caelum.http import Http, ProviderError
from caelum.stations import Station

T_GROUP = re.compile(r"\bT([01])(\d{3})[01]\d{3}\b")
BODY_TEMP = re.compile(r"\s(M?\d{2})/(M?\d{2})?\s")


def metar_temp_c(raw: str) -> float | None:
    """Temperature in °C from a raw METAR: the T-group remark if present, else the body group."""
    match = T_GROUP.search(raw or "")
    if match:
        value = int(match.group(2)) / 10
        return -value if match.group(1) == "1" else value
    match = BODY_TEMP.search(" " + (raw or "") + " ")
    if match:
        text = match.group(1)
        return -int(text[1:]) if text.startswith("M") else int(text)
    return None


def is_routine(raw: str) -> bool:
    """Polymarket counts every report except those whose line begins with SPECI."""
    return not (raw or "").lstrip().upper().startswith("SPECI")


@dataclass(frozen=True)
class Report:
    time: datetime  # UTC
    temp_c: float
    temp: int  # whole degrees in the event's unit
    routine: bool
    raw: str

    @property
    def temp_f(self) -> int:  # backwards-compatible name
        return self.temp


@dataclass(frozen=True)
class DayObservations:
    """What the station has measured so far in one day."""

    station: str
    day: date
    reports: list[Report]
    six_hour_max: float | None
    six_hour_min: float | None
    latest: Report | None

    def extreme(self, kind: str) -> int | None:
        values = [r.temp for r in self.reports]
        six = self.six_hour_max if kind == "high" else self.six_hour_min
        if six is not None:
            values.append(round(six))
        if not values:
            return None
        return max(values) if kind == "high" else min(values)

    @property
    def max_f(self) -> int | None:
        return self.extreme("high")

    @property
    def min_f(self) -> int | None:
        return self.extreme("low")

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


def iem_id(icao: str) -> str:
    """IEM names US stations by their three-letter id (KNYC -> NYC); others by ICAO."""
    return icao[1:] if len(icao) == 4 and icao.startswith("K") else icao


class Observations:
    def __init__(self, http: Http) -> None:
        self.http = http

    def metars(self, stations: list[Station], hours: int = 30) -> dict[str, list[dict]]:
        """Raw METAR records per ICAO, newest first.

        aviationweather.gov returns at most 400 records per request, so stations are
        asked for in batches of four (about 70 reports per station per 30 hours).
        """
        out: dict[str, list[dict]] = {s.icao: [] for s in stations}
        icaos = sorted({s.icao for s in stations})
        batches = [icaos[i:i + 4] for i in range(0, len(icaos), 4)]

        def fetch(batch):
            data = self.http.get_json(
                "https://aviationweather.gov/api/data/metar",
                {"ids": ",".join(batch), "format": "json", "hours": hours},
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

    def day(self, station: Station, day: date, metars: list[dict], basis: str = "lst", unit: str = "F", routine_only: bool = False) -> DayObservations:
        start, end = day_window(station.tz, day, basis)
        reports: list[Report] = []
        six_max: list[float] = []
        six_min: list[float] = []
        for item in metars:
            moment = observed_at(item)
            if moment is None or not (start <= moment < end):
                continue
            raw = str(item.get("rawOb", ""))
            routine = is_routine(raw)
            if routine_only and not routine:
                continue
            temp_c = metar_temp_c(raw)
            if temp_c is None and item.get("temp") is not None:
                temp_c = float(item["temp"])
            if temp_c is not None:
                reports.append(Report(moment, temp_c, in_unit(temp_c, unit), routine, raw))
            # 6-hour max/min groups cover the six hours before the report; keep them only
            # when that whole window sits inside the day (climate-report targets only).
            if not routine_only and moment - timedelta(hours=6) >= start:
                if item.get("maxT") is not None:
                    six_max.append(_to_unit(float(item["maxT"]), unit))
                if item.get("minT") is not None:
                    six_min.append(_to_unit(float(item["minT"]), unit))
        reports.sort(key=lambda r: r.time)
        return DayObservations(
            station=station.icao,
            day=day,
            reports=reports,
            six_hour_max=max(six_max) if six_max else None,
            six_hour_min=min(six_min) if six_min else None,
            latest=reports[-1] if reports else None,
        )

    def climate_reports(self, station: Station, year: int) -> dict[date, ClimateReport]:
        """Parsed CLI reports for one station and year (IEM). Includes today's preliminary report."""
        past = year < datetime.now(timezone.utc).year  # a finished year never changes
        data = self.http.get_json("https://mesonet.agron.iastate.edu/json/cli.py", {"station": station.icao, "year": year},
                                  ttl=900, disk_ttl=(30 * 86400) if past else 6 * 3600)
        return {r.day: r for r in (_report(row) for row in data.get("results", [])) if r}

    def climate_reports_on(self, day: date) -> dict[str, ClimateReport]:
        """Every station's latest climate report for one date, in one request (IEM). Keyed by ICAO."""
        data = self.http.get_json("https://mesonet.agron.iastate.edu/geojson/cli.py", {"dt": day.isoformat()}, ttl=600)
        out = {}
        for feature in data.get("features", []):
            row = feature.get("properties", {})
            report = _report(row)
            if report and report.day == day:
                out[str(row.get("station"))] = report
        return out

    def report_history(self, station: Station, start: date, end: date) -> list[tuple[datetime, float, bool]]:
        """Archived METAR reports from IEM as (UTC time, °C, routine?), oldest first."""
        params = {
            "station": iem_id(station.icao),
            "data": "metar",
            "year1": start.year, "month1": start.month, "day1": start.day,
            "year2": end.year, "month2": end.month, "day2": end.day,
            "tz": "Etc/UTC",
            "format": "onlycomma",
            "latlon": "no",
            "missing": "M",
            "report_type": [3, 4],
        }
        for attempt in range(6):
            text = self.http.get_text("https://mesonet.agron.iastate.edu/cgi-bin/request/asos.py", params, ttl=6 * 3600, disk_ttl=24 * 3600)
            if not text.startswith("Too many requests"):
                break
            self.http.forget("https://mesonet.agron.iastate.edu/cgi-bin/request/asos.py", params)
            clock.sleep(5 * (attempt + 1))
        else:
            raise ProviderError("IEM is rate limiting; try again in a few minutes")
        rows: list[tuple[datetime, float, bool]] = []
        for row in csv.DictReader(io.StringIO(text)):
            raw = row.get("metar") or ""
            temp_c = metar_temp_c(raw)
            if temp_c is None:
                continue
            try:
                moment = datetime.strptime(row["valid"], "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)
            except (KeyError, ValueError):
                continue
            rows.append((moment, temp_c, is_routine(raw)))
        return rows


def _report(row: dict) -> ClimateReport | None:
    try:
        day = date.fromisoformat(row["valid"])
    except (KeyError, ValueError, TypeError):
        return None
    return ClimateReport(day, _int(row.get("high")), _int(row.get("low")), row.get("high_time"), row.get("low_time"), str(row.get("product", "")))


def _to_unit(celsius: float, unit: str) -> float:
    return c_to_f(celsius) if unit == "F" else celsius


def observed_at(item: dict) -> datetime | None:
    """When the report was observed. aviationweather's `reportTime` is rounded to the hour
    (a 05:53Z report says 06:00Z), which moves end-of-day reports into the next day; the
    venues use the observation time, so prefer `obsTime` (epoch seconds)."""
    obs = item.get("obsTime")
    if isinstance(obs, (int, float)):
        return datetime.fromtimestamp(obs, timezone.utc)
    return _parse(obs) or _parse(item.get("reportTime"))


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
