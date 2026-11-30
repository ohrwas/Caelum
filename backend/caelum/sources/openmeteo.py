"""Open-Meteo: free, keyless access to many national weather models.

Three endpoints are used:
- forecast: current hourly forecasts from nine models, for every station in one request;
- ensemble: 82 ECMWF + GFS ensemble members, used to show forecast uncertainty;
- previous-runs: archived forecasts made 0 and 1 days ahead, used to measure
  how wrong each model has really been at each station (calibration).
All requests ask for UTC so climate-day windows can be applied exactly.
"""

import json
import os
import threading
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from caelum.climate import day_window
from caelum.http import Http, ProviderError
from caelum.stations import Station

MODELS = (
    "ecmwf_ifs025",
    "gfs_seamless",
    "icon_seamless",
    "gem_seamless",
    "ncep_nbm_conus",
    "ncep_hrrr_conus",
    "ukmo_seamless",
    "jma_seamless",
    "meteofrance_seamless",
)
MODEL_LABELS = {
    "ecmwf_ifs025": "ECMWF IFS",
    "gfs_seamless": "NOAA GFS",
    "icon_seamless": "DWD ICON",
    "gem_seamless": "Canada GEM",
    "ncep_nbm_conus": "NOAA NBM",
    "ncep_hrrr_conus": "NOAA HRRR",
    "ukmo_seamless": "UK Met Office",
    "jma_seamless": "Japan JMA",
    "meteofrance_seamless": "Meteo-France",
}
ENSEMBLE_MODELS = ("ecmwf_ifs025", "gfs025")
ARCHIVE_LEADS = (1, 2)
FORECAST_TTL = 1800  # seconds; models update hourly at best

Series = list[tuple[datetime, float]]  # (UTC hour, °F)


class OpenMeteo:
    """Open-Meteo client.

    The free tier allows 10,000 weighted calls per day per IP (a call with more than 10
    variables or more than two weeks of data counts as several). To stay well inside it:
    - forecasts are cached for 30 minutes, on disk, so the CLI, MCP server and watcher share them;
    - archived forecasts are stored per station and only the missing days are downloaded,
      so after the first build a refresh costs a few days of data, not 400;
    - only the archive leads the replay uses (1 and 2 days old) are requested.
    Set OPEN_METEO_API_KEY to use a paid plan's customer endpoints instead.
    """

    def __init__(self, http: Http, cache_dir: Path | None = None) -> None:
        self.http = http
        self.cache_dir = cache_dir
        self.api_key = os.environ.get("OPEN_METEO_API_KEY") or None
        self._locks: dict[str, threading.Lock] = {}

    def _url(self, host: str, path: str) -> str:
        return f"https://{'customer-' if self.api_key else ''}{host}{path}"

    def _params(self, params: dict) -> dict:
        return {**params, "apikey": self.api_key} if self.api_key else params

    def hourly_forecasts(self, stations: list[Station], past_days: int = 1, forecast_days: int = 3) -> dict[str, dict[str, Series]]:
        """{station code: {model: hourly series}}, 40 stations per request."""
        out: dict[str, dict[str, Series]] = {}
        unique = sorted({s.code: s for s in stations}.values(), key=lambda s: s.code)
        for i in range(0, len(unique), 40):
            out.update(self._hourly_chunk(unique[i:i + 40], past_days, forecast_days))
        return out

    def _hourly_chunk(self, stations: list[Station], past_days: int, forecast_days: int) -> dict[str, dict[str, Series]]:
        data = self.http.get_json(
            self._url("api.open-meteo.com", "/v1/forecast"),
            self._params({
                **_locations(stations),
                "hourly": "temperature_2m",
                "models": ",".join(MODELS),
                "temperature_unit": "fahrenheit",
                "timezone": "GMT",
                "past_days": past_days,
                "forecast_days": forecast_days,
            }),
            ttl=FORECAST_TTL,
            disk_ttl=FORECAST_TTL,
        )
        return {s.code: _split_models(block["hourly"], "temperature_2m") for s, block in zip(stations, _as_list(data))}

    def ensemble(self, stations: list[Station], forecast_days: int = 3) -> dict[str, dict[str, Series]]:
        """{station code: {member name: hourly series}} from the ECMWF and GFS ensembles."""
        if not stations:
            return {}
        data = self.http.get_json(
            self._url("ensemble-api.open-meteo.com", "/v1/ensemble"),
            self._params({
                **_locations(stations),
                "hourly": "temperature_2m",
                "models": ",".join(ENSEMBLE_MODELS),
                "temperature_unit": "fahrenheit",
                "timezone": "GMT",
                "past_days": 1,
                "forecast_days": forecast_days,
            }),
            ttl=FORECAST_TTL,
            disk_ttl=FORECAST_TTL,
        )
        out = {}
        for station, block in zip(stations, _as_list(data)):
            hourly = block["hourly"]
            times = _times(hourly["time"])
            out[station.code] = {key: _series(times, values) for key, values in hourly.items() if key.startswith("temperature_2m")}
        return out

    def previous_runs(self, station: Station, start: date, end: date) -> dict[int, dict[str, Series]]:
        """Archived forecasts: {lead days: {model: hourly series}} for 1- and 2-day-old runs.

        Lead N is the run issued N*24 h before each hour, so a replay can never see a
        forecast issued after its checkpoint. Stored per station; only missing days are fetched.
        """
        with self._locks.setdefault(station.code, threading.Lock()):
            archive = self._load_archive(station)
            for lo, hi in _missing_ranges(archive.get("covered"), start, end):
                hourly = _as_list(self.http.get_json(
                    self._url("previous-runs-api.open-meteo.com", "/v1/forecast"),
                    self._params({
                        **_locations([station]),
                        "hourly": ",".join(f"temperature_2m_previous_day{lead}" for lead in ARCHIVE_LEADS),
                        "models": ",".join(MODELS),
                        "temperature_unit": "fahrenheit",
                        "timezone": "GMT",
                        "start_date": lo.isoformat(),
                        "end_date": hi.isoformat(),
                    }),
                    ttl=6 * 3600,
                ))[0]["hourly"]
                _merge(archive, hourly)
                covered = archive.get("covered") or [lo.isoformat(), hi.isoformat()]
                archive["covered"] = [min(covered[0], lo.isoformat()), max(covered[1], hi.isoformat())]
            self._save_archive(station, archive)
        lo_ts = datetime.combine(start, datetime.min.time(), timezone.utc).timestamp()
        hi_ts = datetime.combine(end + timedelta(days=1), datetime.min.time(), timezone.utc).timestamp()
        out: dict[int, dict[str, Series]] = {}
        for key, values in archive.get("series", {}).items():
            model, lead = key.rsplit("|", 1)
            points = sorted((int(t), v) for t, v in values.items() if lo_ts <= int(t) < hi_ts)
            if points:
                out.setdefault(int(lead), {})[model] = [(datetime.fromtimestamp(t, timezone.utc), v) for t, v in points]
        return out

    def _archive_path(self, station: Station) -> Path | None:
        return self.cache_dir / "openmeteo" / f"{station.code}.json" if self.cache_dir else None

    def _load_archive(self, station: Station) -> dict:
        path = self._archive_path(station)
        try:
            return json.loads(path.read_text()) if path and path.exists() else {}
        except ValueError:
            return {}

    def _save_archive(self, station: Station, archive: dict) -> None:
        path = self._archive_path(station)
        if path:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(archive, separators=(",", ":")))
            tmp.replace(path)


def _missing_ranges(covered: list[str] | None, start: date, end: date) -> list[tuple[date, date]]:
    """Date ranges to download. The last two stored days are always refreshed (still filling in)."""
    if not covered:
        return [(start, end)]
    have_lo, have_hi = date.fromisoformat(covered[0]), date.fromisoformat(covered[1])
    ranges = []
    if start < have_lo:
        ranges.append((start, have_lo - timedelta(days=1)))
    tail = max(start, have_hi - timedelta(days=2))
    if tail <= end:
        ranges.append((tail, end))
    return ranges


def _merge(archive: dict, hourly: dict) -> None:
    times = [int(t.timestamp()) for t in _times(hourly["time"])]
    series = archive.setdefault("series", {})
    for lead in ARCHIVE_LEADS:
        for model in MODELS:
            values = hourly.get(f"temperature_2m_previous_day{lead}_{model}")
            if not values:
                continue
            target = series.setdefault(f"{model}|{lead}", {})
            for t, v in zip(times, values):
                if v is not None:
                    target[str(t)] = round(float(v), 2)


def daily_extreme(series: Series, tz: str, day: date, kind: str, min_hours: int = 20, basis: str = "lst") -> float | None:
    """Max (kind="high") or min ("low") of an hourly series over one day."""
    start, end = day_window(tz, day, basis)
    values = [value for moment, value in series if start <= moment < end]
    if len(values) < min_hours:
        return None
    return max(values) if kind == "high" else min(values)


def window_extreme(series: Series, start: datetime, end: datetime, kind: str) -> float | None:
    values = [value for moment, value in series if start <= moment < end]
    if not values:
        return None
    return max(values) if kind == "high" else min(values)


def _locations(stations: list[Station]) -> dict:
    return {
        "latitude": ",".join(f"{s.lat:.4f}" for s in stations),
        "longitude": ",".join(f"{s.lon:.4f}" for s in stations),
    }


def _as_list(data) -> list[dict]:
    if isinstance(data, dict) and data.get("error"):
        raise ProviderError(f"Open-Meteo: {data.get('reason', 'error')}")
    return data if isinstance(data, list) else [data]


def _times(raw: list[str]) -> list[datetime]:
    return [datetime.fromisoformat(t).replace(tzinfo=timezone.utc) for t in raw]


def _series(times: list[datetime], values: list) -> Series:
    return [(t, float(v)) for t, v in zip(times, values) if v is not None]


def _split_models(hourly: dict, variable: str) -> dict[str, Series]:
    times = _times(hourly["time"])
    out: dict[str, Series] = {}
    for model in MODELS:
        values = hourly.get(f"{variable}_{model}")
        if values is None and len(MODELS) == 1:
            values = hourly.get(variable)
        if values:
            series = _series(times, values)
            if series:
                out[model] = series
    return out
