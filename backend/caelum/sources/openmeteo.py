"""Open-Meteo: free, keyless access to many national weather models.

Three endpoints are used:
- forecast: current hourly forecasts from nine models, for every station in one request;
- ensemble: 82 ECMWF + GFS ensemble members, used to show forecast uncertainty;
- previous-runs: archived forecasts made 0 and 1 days ahead, used to measure
  how wrong each model has really been at each station (calibration).
All requests ask for UTC so climate-day windows can be applied exactly.
"""

from datetime import date, datetime, timezone

from caelum.climate import climate_day_window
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

Series = list[tuple[datetime, float]]  # (UTC hour, °F)


class OpenMeteo:
    def __init__(self, http: Http) -> None:
        self.http = http

    def hourly_forecasts(self, stations: list[Station], past_days: int = 1, forecast_days: int = 3) -> dict[str, dict[str, Series]]:
        """{station code: {model: hourly series}} for all stations in one call."""
        if not stations:
            return {}
        data = self.http.get_json(
            "https://api.open-meteo.com/v1/forecast",
            {
                **_locations(stations),
                "hourly": "temperature_2m",
                "models": ",".join(MODELS),
                "temperature_unit": "fahrenheit",
                "timezone": "GMT",
                "past_days": past_days,
                "forecast_days": forecast_days,
            },
            ttl=600,
        )
        return {s.code: _split_models(block["hourly"], "temperature_2m") for s, block in zip(stations, _as_list(data))}

    def ensemble(self, stations: list[Station], forecast_days: int = 3) -> dict[str, dict[str, Series]]:
        """{station code: {member name: hourly series}} from the ECMWF and GFS ensembles."""
        if not stations:
            return {}
        data = self.http.get_json(
            "https://ensemble-api.open-meteo.com/v1/ensemble",
            {
                **_locations(stations),
                "hourly": "temperature_2m",
                "models": ",".join(ENSEMBLE_MODELS),
                "temperature_unit": "fahrenheit",
                "timezone": "GMT",
                "past_days": 1,
                "forecast_days": forecast_days,
            },
            ttl=1800,
        )
        out = {}
        for station, block in zip(stations, _as_list(data)):
            hourly = block["hourly"]
            times = _times(hourly["time"])
            out[station.code] = {
                key: _series(times, values)
                for key, values in hourly.items()
                if key.startswith("temperature_2m")
            }
        return out

    def previous_runs(self, station: Station, start: date, end: date) -> dict[int, dict[str, Series]]:
        """Archived forecasts: {lead days: {model: hourly series}}. Lead 0 = same day, 1 = made a day earlier."""
        data = self.http.get_json(
            "https://previous-runs-api.open-meteo.com/v1/forecast",
            {
                **_locations([station]),
                "hourly": "temperature_2m,temperature_2m_previous_day1",
                "models": ",".join(MODELS),
                "temperature_unit": "fahrenheit",
                "timezone": "GMT",
                "start_date": start.isoformat(),
                "end_date": end.isoformat(),
            },
            ttl=6 * 3600,
        )
        hourly = _as_list(data)[0]["hourly"]
        return {
            0: _split_models(hourly, "temperature_2m"),
            1: _split_models(hourly, "temperature_2m_previous_day1"),
        }


def daily_extreme(series: Series, tz: str, day: date, kind: str, min_hours: int = 20) -> float | None:
    """Max (kind="high") or min ("low") of an hourly series over one climate day."""
    start, end = climate_day_window(tz, day)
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
