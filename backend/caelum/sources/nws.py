"""National Weather Service forecast for a station's location (context for agents).

NWS forecasters often beat raw models on tricky days. Their forecast is not
blended into the probability (no archive exists to measure it against
settlements), but a big gap between it and the model blocks a "lock".
"""

from datetime import date, datetime

from caelum.http import Http
from caelum.stations import Station


class Nws:
    def __init__(self, http: Http) -> None:
        self.http = http

    def forecast_periods(self, station: Station, count: int = 4) -> list[dict]:
        point = self.http.get_json(f"https://api.weather.gov/points/{station.lat:.4f},{station.lon:.4f}", ttl=86400)
        forecast = self.http.get_json(point["properties"]["forecast"], ttl=900)
        periods = forecast.get("properties", {}).get("periods", [])[:count]
        return [
            {
                "name": p.get("name"),
                "start": p.get("startTime"),
                "temperature_f": p.get("temperature"),
                "is_daytime": p.get("isDaytime"),
                "summary": p.get("shortForecast"),
                "detail": p.get("detailedForecast"),
            }
            for p in periods
        ]

    def daytime_highs(self, station: Station) -> dict[date, int]:
        """NWS forecasters' high for each upcoming local date (daytime periods only)."""
        out: dict[date, int] = {}
        for period in self.forecast_periods(station, count=8):
            if period.get("is_daytime") and period.get("temperature_f") is not None and period.get("start"):
                out[datetime.fromisoformat(period["start"]).date()] = int(period["temperature_f"])
        return out

    def five_minute_readings(self, station: Station, start: datetime) -> list[tuple[datetime, float, bool]]:
        """Recent station observations from the NWS API as (UTC time, °C, whole_degrees?).

        Besides the hourly METARs, most airport ASOS stations publish 5-minute readings here
        (published 1-3 hours late, free, no key). Those come in whole °C, so each reading only
        bounds the true temperature to +/-0.5 °C.
        """
        data = self.http.get_json(
            f"https://api.weather.gov/stations/{station.icao}/observations",
            {"start": start.isoformat().replace("+00:00", "Z"), "limit": 500},
            ttl=120,
        )
        out = []
        for feature in data.get("features", []):
            props = feature.get("properties", {})
            value = (props.get("temperature") or {}).get("value")
            stamp = props.get("timestamp")
            if value is None or not stamp:
                continue
            moment = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
            out.append((moment, float(value), float(value).is_integer() and not props.get("rawMessage")))
        return sorted(out)
