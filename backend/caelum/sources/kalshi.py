"""Public Kalshi market data. This module has no login and no order route."""

import math
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from concurrent.futures import ThreadPoolExecutor

from caelum.http import Http, ProviderError
from caelum.stations import SEED_SERIES, STATIONS

BASE = "https://external-api.kalshi.com/trade-api/v2"
TAKER_FEE_RATE = 0.07  # Kalshi "quadratic" fee: ceil(0.07 * contracts * P * (1 - P)) dollars
MONTHS = {m: i for i, m in enumerate(["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"], 1)}


@dataclass(frozen=True)
class Bracket:
    """One yes/no contract: "the final temperature lands in [low, high]" (inclusive, whole °F)."""

    ticker: str
    label: str
    low: int | None
    high: int | None
    yes_bid: float
    yes_ask: float
    no_bid: float
    no_ask: float
    yes_ask_size: float
    no_ask_size: float
    volume: float
    open_interest: float
    last_price: float


@dataclass
class Event:
    event_ticker: str
    series: str
    kind: str  # "high" or "low"
    station: str
    day: date
    close_time: str
    rules: str
    brackets: list[Bracket] = field(default_factory=list)


def taker_fee(price: float, contracts: int = 1) -> float:
    """Kalshi's taker fee in dollars, rounded up to the next cent."""
    if price <= 0 or price >= 1:
        return 0.0
    return math.ceil(TAKER_FEE_RATE * contracts * price * (1 - price) * 100 - 1e-9) / 100


def event_day(event_ticker: str) -> date | None:
    """KXHIGHNY-26NOV30 -> 2026-11-30."""
    match = re.search(r"-(\d{2})([A-Z]{3})(\d{2})$", event_ticker)
    if not match or match.group(2) not in MONTHS:
        return None
    return date(2000 + int(match.group(1)), MONTHS[match.group(2)], int(match.group(3)))


def parse_bracket(item: dict) -> Bracket | None:
    """Turn Kalshi's strike fields into inclusive whole-degree bounds."""
    strike = item.get("strike_type")
    floor, cap = _num(item.get("floor_strike")), _num(item.get("cap_strike"))
    if strike == "greater" and floor is not None:  # "> 64" means 65 or above
        low, high = math.floor(floor) + 1, None
    elif strike == "less" and cap is not None:  # "< 57" means 56 or below
        low, high = None, math.ceil(cap) - 1
    elif strike == "between" and floor is not None and cap is not None:
        low, high = round(floor), round(cap)
    else:
        return None
    ticker = str(item.get("ticker", ""))
    if not ticker:
        return None
    return Bracket(
        ticker=ticker,
        label=_label(low, high),
        low=low,
        high=high,
        yes_bid=_num(item.get("yes_bid_dollars")) or 0.0,
        yes_ask=_num(item.get("yes_ask_dollars")) or 0.0,
        no_bid=_num(item.get("no_bid_dollars")) or 0.0,
        no_ask=_num(item.get("no_ask_dollars")) or 0.0,
        yes_ask_size=_num(item.get("yes_ask_size_fp")) or 0.0,
        no_ask_size=_num(item.get("yes_bid_size_fp")) or 0.0,  # buying NO = hitting the YES bid
        volume=_num(item.get("volume_fp")) or 0.0,
        open_interest=_num(item.get("open_interest_fp")) or 0.0,
        last_price=_num(item.get("last_price_dollars")) or 0.0,
    )


def station_from_rules(rules: str) -> str | None:
    match = re.search(r"\(CLI([A-Z]{3})\)", rules or "")
    return match.group(1) if match and match.group(1) in STATIONS else None


class Kalshi:
    def __init__(self, http: Http) -> None:
        self.http = http

    def open_events(self, series: list[tuple[str, str, str]] | None = None) -> tuple[list[Event], list[str]]:
        """All open daily temperature events, grouped from their markets. Returns (events, errors)."""
        series = series or SEED_SERIES
        events: list[Event] = []
        errors: list[str] = []

        def fetch(entry):
            ticker, kind, code = entry
            try:
                data = self.http.get_json(f"{BASE}/markets", {"series_ticker": ticker, "status": "open", "limit": 200}, ttl=10)
            except ProviderError as error:
                return [], f"{ticker}: {error}"
            return _group(data.get("markets", []), ticker, kind, code), None

        with ThreadPoolExecutor(max_workers=10) as pool:
            for found, error in pool.map(fetch, series):
                events.extend(found)
                if error:
                    errors.append(error)
        return events, errors

    def event(self, event_ticker: str) -> Event:
        data = self.http.get_json(f"{BASE}/markets", {"event_ticker": event_ticker, "limit": 200}, ttl=10)
        markets = data.get("markets", [])
        if not markets:
            raise ProviderError(f"Kalshi has no markets for event {event_ticker}")
        series = event_ticker.split("-")[0]
        known = {s: (k, c) for s, k, c in SEED_SERIES}
        kind, code = known.get(series, (_kind_from_title(markets[0].get("title", "")), station_from_rules(markets[0].get("rules_primary", ""))))
        if not code:
            raise ProviderError(f"{event_ticker} does not settle on a station Caelum knows")
        grouped = _group(markets, series, kind, code)
        if not grouped:
            raise ProviderError(f"{event_ticker} has no temperature brackets Caelum can read")
        return grouped[0]

    def discover_series(self) -> list[tuple[str, str, str]]:
        """Find every daily high/low temperature series that currently has open markets."""
        data = self.http.get_json(f"{BASE}/series", {"category": "Climate and Weather", "limit": 1000})
        candidates = [
            s["ticker"] for s in data.get("series", [])
            if s.get("frequency") == "daily" and ("HIGH" in s["ticker"] or "LOW" in s["ticker"])
        ]
        found: list[tuple[str, str, str]] = []

        def probe(ticker):
            try:
                markets = self.http.get_json(f"{BASE}/markets", {"series_ticker": ticker, "status": "open", "limit": 5}).get("markets", [])
            except ProviderError:
                return None
            if not markets:
                return None
            code = station_from_rules(markets[0].get("rules_primary", ""))
            kind = _kind_from_title(markets[0].get("title", "") + " " + markets[0].get("rules_primary", ""))
            return (ticker, kind, code) if code and kind else None

        with ThreadPoolExecutor(max_workers=6) as pool:
            found = [row for row in pool.map(probe, candidates) if row]
        return sorted(found)


def _group(markets: list[dict], series: str, kind: str, code: str) -> list[Event]:
    by_event: dict[str, Event] = {}
    for item in markets:
        if item.get("status") not in ("active", "open", None):
            continue
        event_ticker = str(item.get("event_ticker", ""))
        day = event_day(event_ticker)
        bracket = parse_bracket(item)
        if day is None or bracket is None:
            continue
        event = by_event.get(event_ticker)
        if event is None:
            event = by_event[event_ticker] = Event(
                event_ticker=event_ticker, series=series, kind=kind,
                station=station_from_rules(item.get("rules_primary", "")) or code,
                day=day, close_time=str(item.get("close_time", "")),
                rules=str(item.get("rules_primary", "")),
            )
        event.brackets.append(bracket)
    for event in by_event.values():
        event.brackets.sort(key=lambda b: (b.low if b.low is not None else -999, b.high if b.high is not None else 999))
    return sorted(by_event.values(), key=lambda e: (e.day, e.event_ticker))


def _kind_from_title(text: str) -> str:
    lower = text.lower()
    if "maximum" in lower or "high" in lower:
        return "high"
    if "minimum" in lower or "low" in lower:
        return "low"
    return ""


def _label(low: int | None, high: int | None) -> str:
    if low is not None and high is not None:
        return f"{low}-{high}°F" if low != high else f"{low}°F"
    if low is not None:
        return f"{low}°F or above"
    return f"{high}°F or below"


def _num(value) -> float | None:
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def iso_date(day: date) -> str:
    return day.isoformat()


def parse_time(text: str) -> datetime | None:
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return None
