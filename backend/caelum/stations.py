"""Settlement stations and the Kalshi series that settle on them.

Every Kalshi daily temperature market names a climate report such as
"CLINYC". The three letters after "CLI" pick the station below. Coordinates
come from the NWS station API, so forecasts are pulled for the exact sensor
location, not the city centre.
"""

import json
import threading
from dataclasses import asdict, dataclass


@dataclass(frozen=True)
class Station:
    code: str  # three-letter CLI code, e.g. "NYC"
    icao: str  # METAR identifier, e.g. "KNYC"
    city: str
    name: str
    lat: float
    lon: float
    tz: str


def _s(code, city, name, lat, lon, tz):
    return Station(code, "K" + code, city, name, lat, lon, tz)


STATIONS: dict[str, Station] = {
    s.code: s
    for s in [
        _s("ATL", "Atlanta", "Hartsfield-Jackson Atlanta Intl", 33.6403, -84.4269, "America/New_York"),
        _s("AUS", "Austin", "Austin-Bergstrom Intl", 30.183, -97.6799, "America/Chicago"),
        _s("BOS", "Boston", "Logan Intl", 42.3606, -71.0106, "America/New_York"),
        _s("DCA", "Washington DC", "Reagan National", 38.8483, -77.0342, "America/New_York"),
        _s("DEN", "Denver", "Denver Intl", 39.8466, -104.6562, "America/Denver"),
        _s("DFW", "Dallas", "Dallas/Fort Worth Intl", 32.8974, -97.022, "America/Chicago"),
        _s("EWR", "Newark", "Newark Liberty Intl", 40.6825, -74.1694, "America/New_York"),
        _s("HOU", "Houston", "Houston Hobby", 29.6375, -95.2825, "America/Chicago"),
        _s("LAS", "Las Vegas", "Harry Reid Intl", 36.0719, -115.1634, "America/Los_Angeles"),
        _s("LAX", "Los Angeles", "Los Angeles Intl", 33.9381, -118.3889, "America/Los_Angeles"),
        _s("MDW", "Chicago", "Chicago Midway", 41.7842, -87.7553, "America/Chicago"),
        _s("MIA", "Miami", "Miami Intl", 25.7906, -80.3164, "America/New_York"),
        _s("MSP", "Minneapolis", "Minneapolis-St. Paul Intl", 44.8831, -93.2289, "America/Chicago"),
        _s("MSY", "New Orleans", "Louis Armstrong New Orleans Intl", 29.9928, -90.2508, "America/Chicago"),
        _s("NYC", "New York City", "Central Park", 40.7833, -73.9667, "America/New_York"),
        _s("OKC", "Oklahoma City", "Will Rogers World", 35.3886, -97.6003, "America/Chicago"),
        _s("PHL", "Philadelphia", "Philadelphia Intl", 39.8733, -75.2268, "America/New_York"),
        _s("PHX", "Phoenix", "Phoenix Sky Harbor Intl", 33.4278, -112.0035, "America/Phoenix"),
        _s("SAN", "San Diego", "San Diego Intl", 32.7336, -117.1831, "America/Los_Angeles"),
        _s("SAT", "San Antonio", "San Antonio Intl", 29.5328, -98.4636, "America/Chicago"),
        _s("SDF", "Louisville", "Louisville Muhammad Ali Intl", 38.1741, -85.7365, "America/Kentucky/Louisville"),
        _s("SEA", "Seattle", "Seattle-Tacoma Intl", 47.4447, -122.3136, "America/Los_Angeles"),
        _s("SFO", "San Francisco", "San Francisco Intl", 37.6196, -122.3656, "America/Los_Angeles"),
        _s("TTN", "Trenton", "Trenton-Mercer", 40.2764, -74.8164, "America/New_York"),
    ]
}

# Series with open daily markets on 2026-11-29: (series ticker, "high" | "low", station code).
# `caelum markets --refresh` rediscovers this list from Kalshi when new cities are added.
SEED_SERIES: list[tuple[str, str, str]] = [
    ("KXHIGHNY", "high", "NYC"), ("KXHIGHLAX", "high", "LAX"), ("KXHIGHTDAL", "high", "DFW"),
    ("KXHIGHCHI", "high", "MDW"), ("KXHIGHMIA", "high", "MIA"), ("KXHIGHTPHX", "high", "PHX"),
    ("KXHIGHTNOLA", "high", "MSY"), ("KXHIGHTDC", "high", "DCA"), ("KXHIGHAUS", "high", "AUS"),
    ("KXHIGHTSFO", "high", "SFO"), ("KXHIGHDEN", "high", "DEN"), ("KXHIGHTOKC", "high", "OKC"),
    ("KXHIGHTSEA", "high", "SEA"), ("KXHIGHTSATX", "high", "SAT"), ("KXHIGHTLV", "high", "LAS"),
    ("KXHIGHTHOU", "high", "HOU"), ("KXHIGHPHIL", "high", "PHL"), ("KXHIGHTMIN", "high", "MSP"),
    ("KXHIGHTATL", "high", "ATL"), ("KXHIGHTBOS", "high", "BOS"), ("KXHIGHTTTN", "high", "TTN"),
    ("KXHIGHTSDF", "high", "SDF"), ("KXHIGHTSAN", "high", "SAN"), ("KXHIGHTEWR", "high", "EWR"),
    ("KXLOWTPHX", "low", "PHX"), ("KXLOWTLAX", "low", "LAX"), ("KXLOWTATL", "low", "ATL"),
    ("KXLOWTAUS", "low", "AUS"), ("KXLOWTCHI", "low", "MDW"), ("KXLOWTSFO", "low", "SFO"),
    ("KXLOWTNYC", "low", "NYC"), ("KXLOWTDEN", "low", "DEN"), ("KXLOWTSDF", "low", "SDF"),
    ("KXLOWTBOS", "low", "BOS"), ("KXLOWTEWR", "low", "EWR"), ("KXLOWTMIN", "low", "MSP"),
    ("KXLOWTOKC", "low", "OKC"), ("KXLOWTSAN", "low", "SAN"), ("KXLOWTMIA", "low", "MIA"),
    ("KXLOWTLV", "low", "LAS"), ("KXLOWTNOLA", "low", "MSY"), ("KXLOWTDC", "low", "DCA"),
    ("KXLOWTPHIL", "low", "PHL"), ("KXLOWTDAL", "low", "DFW"), ("KXLOWTSEA", "low", "SEA"),
    ("KXLOWTHOU", "low", "HOU"), ("KXLOWTTTN", "low", "TTN"), ("KXLOWTSATX", "low", "SAT"),
]


# ------------------------------------------------------------------ stations beyond Kalshi's

_extra: dict[str, Station] = {}
_lock = threading.Lock()


def _extra_path():
    from caelum.calibration import caelum_home

    return caelum_home() / "stations.json"


def _load_extra() -> None:
    if _extra:
        return
    try:
        for row in json.loads(_extra_path().read_text()):
            _extra[row["icao"]] = Station(**row)
    except (OSError, ValueError, TypeError, KeyError):
        pass


def register_station(station: Station) -> None:
    with _lock:
        _load_extra()
        _extra[station.icao] = station
        path = _extra_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps([asdict(s) for s in _extra.values()], indent=1))


def get_station(key: str) -> Station | None:
    """A station by Kalshi CLI code ("NYC") or by ICAO ("KLGA", "EGLC")."""
    key = (key or "").upper()
    if key in STATIONS:
        return STATIONS[key]
    with _lock:
        _load_extra()
        if key in _extra:
            return _extra[key]
    for s in STATIONS.values():
        if s.icao == key:
            return Station(key, s.icao, s.city, s.name, s.lat, s.lon, s.tz)
    return None


def resolve_icao(icao: str, city: str, http) -> Station:
    """Look up an ICAO station's coordinates (aviationweather.gov) and time zone (Open-Meteo), then cache it."""
    found = get_station(icao)
    if found is not None:
        return found
    info = http.get_json("https://aviationweather.gov/api/data/stationinfo", {"ids": icao, "format": "json"}, ttl=86400)
    if not info:
        raise ValueError(f"unknown station {icao}")
    lat, lon = float(info[0]["lat"]), float(info[0]["lon"])
    meta = http.get_json(
        "https://api.open-meteo.com/v1/forecast",
        {"latitude": lat, "longitude": lon, "timezone": "auto", "forecast_days": 1, "daily": "temperature_2m_max"},
        ttl=86400,
    )
    station = Station(icao, icao, city, str(info[0].get("site", icao)), round(lat, 4), round(lon, 4), meta["timezone"])
    register_station(station)
    return station


def all_known() -> list[Station]:
    with _lock:
        _load_extra()
        return list(STATIONS.values()) + list(_extra.values())


def find_station(text: str) -> Station | None:
    """Look a station up by CLI code, ICAO id or (part of) the city name."""
    key = (text or "").strip()
    if not key:
        return None
    upper = key.upper()
    if upper in STATIONS:
        return STATIONS[upper]
    if upper.startswith("K") and upper[1:] in STATIONS:
        return STATIONS[upper[1:]]
    if upper.startswith("CLI") and upper[3:] in STATIONS:
        return STATIONS[upper[3:]]
    lower = key.lower()
    aliases = {"nyc": "NYC", "new york": "NYC", "la": "LAX", "chi": "MDW", "dc": "DCA", "sf": "SFO", "vegas": "LAS", "nola": "MSY"}
    if lower in aliases:
        return STATIONS[aliases[lower]]
    matches = [s for s in STATIONS.values() if lower in s.city.lower()]
    if len(matches) == 1:
        return matches[0]
    found = get_station(upper)
    if found:
        return found
    extra = [s for s in all_known() if s.code not in STATIONS and lower in s.city.lower()]
    return extra[0] if len(extra) == 1 else None
