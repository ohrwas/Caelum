"""Public Kalshi market data and price history. This module has no login and no order route."""

import json
import math
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone

from caelum.http import Http, ProviderError
from caelum.markets import KALSHI_FEES, KALSHI_SPEC, Bracket, Event, bracket_label, sort_brackets
from caelum.stations import SEED_SERIES, STATIONS

BASE = "https://external-api.kalshi.com/trade-api/v2"
MONTHS = {m: i for i, m in enumerate(["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"], 1)}


def taker_fee(price: float, contracts: int = 1) -> float:
    """Kalshi's taker fee in dollars, rounded up to the next cent."""
    return KALSHI_FEES.taker(price, contracts)


def event_day(event_ticker: str) -> date | None:
    """KXHIGHNY-26NOV30 -> 2026-11-30."""
    match = re.search(r"-(\d{2})([A-Z]{3})(\d{2})$", event_ticker)
    if not match or match.group(2) not in MONTHS:
        return None
    return date(2000 + int(match.group(1)), MONTHS[match.group(2)], int(match.group(3)))


def parse_bracket(item: dict) -> Bracket | None:
    """Turn Kalshi's strike fields into inclusive whole-degree bounds."""
    low, high = bracket_bounds(item)
    ticker = str(item.get("ticker", ""))
    if not ticker or (low is None and high is None):
        return None
    return Bracket(
        ticker=ticker,
        label=bracket_label(low, high),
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


def bracket_bounds(item: dict) -> tuple[int | None, int | None]:
    strike = item.get("strike_type")
    floor, cap = _num(item.get("floor_strike")), _num(item.get("cap_strike"))
    if strike == "greater" and floor is not None:  # "> 64" means 65 or above
        return math.floor(floor) + 1, None
    if strike == "less" and cap is not None:  # "< 57" means 56 or below
        return None, math.ceil(cap) - 1
    if strike == "between" and floor is not None and cap is not None:
        return round(floor), round(cap)
    return None, None


def station_from_rules(rules: str) -> str | None:
    match = re.search(r"\(CLI([A-Z]{3})\)", rules or "")
    return match.group(1) if match and match.group(1) in STATIONS else None


class Kalshi:
    def __init__(self, http: Http, cache_dir=None) -> None:
        self.http = http
        self.cache_dir = cache_dir

    # ------------------------------------------------------------------ live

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

        with ThreadPoolExecutor(max_workers=8) as pool:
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
        grouped = _group(markets, series, kind, code, include_closed=True)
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
            return sorted(row for row in pool.map(probe, candidates) if row)

    # ------------------------------------------------------------------ history

    def settled_events(self, series: str, since: date) -> list[dict]:
        """Settled events of a series since a date, each with its markets' strikes and results."""
        out, cursor = [], None
        while True:
            params = {"series_ticker": series, "status": "settled", "with_nested_markets": "true", "limit": 200}
            if cursor:
                params["cursor"] = cursor
            data = self.http.get_json(f"{BASE}/events", params, ttl=3600)
            batch = data.get("events", [])
            for event in batch:
                day = event_day(event.get("event_ticker", ""))
                if day is not None and day >= since:
                    out.append(event)
            cursor = data.get("cursor")
            days = [event_day(e.get("event_ticker", "")) for e in batch]
            if not cursor or not batch or all(d is not None and d < since for d in days):
                break
        return out

    def event_candles(self, series: str, event_ticker: str, start: datetime, end: datetime) -> dict[str, list[dict]]:
        """Hourly candles (bid/ask/trade OHLC) for every market of a settled event, cached on disk forever."""
        path = self.cache_dir / "kalshi" / series / f"{event_ticker}.json" if self.cache_dir else None
        if path and path.exists():
            return json.loads(path.read_text())
        data = self.http.get_json(
            f"{BASE}/series/{series}/events/{event_ticker}/candlesticks",
            {"start_ts": int(start.timestamp()), "end_ts": int(end.timestamp()), "period_interval": 60},
        )
        out = {ticker: candles for ticker, candles in zip(data.get("market_tickers", []), data.get("market_candlesticks", []))}
        if path:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(out))
        return out


def candle_quote(candles: list[dict], moment: datetime) -> dict | None:
    """The book as of `moment`: the close of the last hourly candle ending at or before it."""
    ts = moment.timestamp()
    best = None
    for candle in candles:
        if candle.get("end_period_ts", 0) <= ts:
            best = candle
        else:
            break
    if best is None or ts - best["end_period_ts"] > 3 * 3600:
        return None
    bid = _num((best.get("yes_bid") or {}).get("close_dollars"))
    ask = _num((best.get("yes_ask") or {}).get("close_dollars"))
    if bid is None or ask is None or ask <= 0:
        return None
    return {"yes_bid": bid, "yes_ask": ask, "time": datetime.fromtimestamp(best["end_period_ts"], timezone.utc)}


def next_hour_trades(candles: list[dict], moment: datetime) -> tuple[float | None, float | None]:
    """Lowest and highest trade price in the hour after `moment` (for maker fill simulation)."""
    ts = moment.timestamp()
    for candle in candles:
        end = candle.get("end_period_ts", 0)
        if ts < end <= ts + 3600 + 60:
            price = candle.get("price") or {}
            return _num(price.get("low_dollars")), _num(price.get("high_dollars"))
    return None, None


def _group(markets: list[dict], series: str, kind: str, code: str, include_closed: bool = False) -> list[Event]:
    by_event: dict[str, Event] = {}
    for item in markets:
        if not include_closed and item.get("status") not in ("active", "open", None):
            continue
        event_ticker = str(item.get("event_ticker", ""))
        day = event_day(event_ticker)
        bracket = parse_bracket(item)
        if day is None or bracket is None:
            continue
        event = by_event.get(event_ticker)
        if event is None:
            event = by_event[event_ticker] = Event(
                venue="kalshi", event_ticker=event_ticker, series=series, kind=kind,
                station=station_from_rules(item.get("rules_primary", "")) or code,
                day=day, close_time=str(item.get("close_time", "")),
                rules=str(item.get("rules_primary", "")), spec=KALSHI_SPEC,
                url=f"https://kalshi.com/markets/{series.lower()}",
            )
        event.brackets.append(bracket)
    for event in by_event.values():
        event.brackets = sort_brackets(event.brackets)
    return sorted(by_event.values(), key=lambda e: (e.day, e.event_ticker))


def _kind_from_title(text: str) -> str:
    lower = text.lower()
    if "maximum" in lower or "high" in lower:
        return "high"
    if "minimum" in lower or "low" in lower:
        return "low"
    return ""


def _num(value) -> float | None:
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def parse_time(text: str) -> datetime | None:
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return None


__all__ = ["Kalshi", "Bracket", "Event", "taker_fee", "event_day", "parse_bracket", "candle_quote", "next_hour_trades"]
