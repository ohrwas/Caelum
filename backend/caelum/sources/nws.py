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
