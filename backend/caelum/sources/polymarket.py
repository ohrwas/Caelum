"""Public Polymarket daily temperature markets and price history (read-only, no wallet).

Polymarket's markets settle on the highest (or lowest) temperature in ROUTINE METAR
reports at one airport on the local calendar date, in whole °F or °C rounded half up.
That is a different bet from Kalshi's NWS climate report even in the same city.
"""

import json
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone

from caelum.http import Http, ProviderError
from caelum.markets import Bracket, Event, Fees, Spec, sort_brackets

GAMMA = "https://gamma-api.polymarket.com"
CLOB = "https://clob.polymarket.com"
TAGS = {"high": "highest-temperature", "low": "lowest-temperature"}
MONTHS = {m: i for i, m in enumerate(["january", "february", "march", "april", "may", "june", "july", "august", "september", "october", "november", "december"], 1)}
DEFAULT_FEES = Fees(taker_rate=0.01, maker_rate=0.0, exponent=1.0, maker_rebate=0.25)


def parse_range(text: str) -> tuple[int | None, int | None, str] | None:
    """'48-49°F' -> (48, 49, 'F'); '37°F or below' -> (None, 37, 'F'); '8°C' -> (8, 8, 'C')."""
    text = text.replace("−", "-").strip()
    match = re.match(r"^(-?\d+)\s*-\s*(-?\d+)\s*°\s*([CF])$", text)
    if match:
        return int(match.group(1)), int(match.group(2)), match.group(3)
    match = re.match(r"^(-?\d+)\s*°\s*([CF])\s+or\s+(below|lower|less)$", text, re.I)
    if match:
        return None, int(match.group(1)), match.group(2)
    match = re.match(r"^(-?\d+)\s*°\s*([CF])\s+or\s+(higher|above|more)$", text, re.I)
    if match:
        return int(match.group(1)), None, match.group(2)
    match = re.match(r"^(-?\d+)\s*°\s*([CF])$", text)
    if match:
        return int(match.group(1)), int(match.group(1)), match.group(2)
    return None


def parse_event(data: dict) -> tuple[Event, str] | None:
    """A gamma event as (Event, city). The Event's `station` is the ICAO code from the rules."""
    title = str(data.get("title", ""))
    match = re.match(r"^(Highest|Lowest) temperature in (.+?) on ([A-Za-z]+) (\d{1,2})\??$", title)
    stations = re.findall(r"\(([A-Z][A-Z0-9]{3})\)", str(data.get("description", "")))
    if not match or not stations or match.group(3).lower() not in MONTHS:
        return None
    kind = "high" if match.group(1) == "Highest" else "low"
    city = match.group(2)
    month, day_num = MONTHS[match.group(3).lower()], int(match.group(4))
    end = _time(data.get("endDate")) or datetime.now(timezone.utc)
    year = end.year - 1 if (month == 12 and end.month == 1) else end.year
    try:
        day = date(year, month, day_num)
    except ValueError:
        return None

    brackets, unit, fees = [], None, DEFAULT_FEES
    for market in data.get("markets", []):
        parsed = parse_range(str(market.get("groupItemTitle", "")))
        if not parsed:
            continue
        low, high, unit = parsed
        tokens = _json_list(market.get("clobTokenIds"))
        bid, ask = _num(market.get("bestBid")), _num(market.get("bestAsk"))
        if bid is None and ask is None:
            prices = _json_list(market.get("outcomePrices"))
            last = _num(prices[0]) if prices else None
            bid = ask = last
        schedule = market.get("feeSchedule") or {}
        if market.get("feesEnabled") and schedule:
            fees = Fees(
                taker_rate=float(schedule.get("rate", 0.01)),
                maker_rate=0.0 if schedule.get("takerOnly", True) else float(schedule.get("rate", 0.01)),
                exponent=float(schedule.get("exponent", 1)),
                maker_rebate=float(schedule.get("rebateRate", 0.0)),
            )
        elif market.get("feesEnabled") is False:
            fees = Fees(taker_rate=0.0)
        bid, ask = bid or 0.0, ask or 0.0
        brackets.append(Bracket(
            ticker=str(market.get("slug", "")),
            label=str(market.get("groupItemTitle", "")),
            low=low, high=high,
            yes_bid=bid, yes_ask=ask,
            no_bid=round(1 - ask, 4) if ask else 0.0,
            no_ask=round(1 - bid, 4) if bid else 0.0,
            yes_ask_size=None, no_ask_size=None,
            volume=_num(market.get("volume")) or 0.0,
            last_price=_num(market.get("lastTradePrice")) or 0.0,
            ref=tokens[0] if tokens else "",
        ))
    if not brackets or unit is None:
        return None
    event = Event(
        venue="polymarket",
        event_ticker=str(data.get("slug", "")),
        series=str(data.get("seriesSlug") or f"{city.lower()}-daily-weather"),
        kind=kind,
        station=stations[0],
        day=day,
        close_time=str(data.get("endDate", "")),
        rules=str(data.get("description", ""))[:1500],
        spec=Spec("metar", "local", unit),
        fees=fees,
        url=f"https://polymarket.com/event/{data.get('slug', '')}",
        brackets=sort_brackets(brackets),
    )
    return event, city


def winning_bracket(data: dict) -> str | None:
    """Label of the bracket that resolved YES, for a closed event."""
    for market in data.get("markets", []):
        prices = _json_list(market.get("outcomePrices"))
        if prices and _num(prices[0]) == 1.0:
            return str(market.get("groupItemTitle", ""))
    return None


class Polymarket:
    def __init__(self, http: Http, cache_dir=None) -> None:
        self.http = http
        self.cache_dir = cache_dir

    def open_events(self) -> tuple[list[tuple[Event, str]], list[str]]:
        events, errors = [], []
        for kind, tag in TAGS.items():
            try:
                data = self.http.get_json(f"{GAMMA}/events", {"tag_slug": tag, "closed": "false", "limit": 500}, ttl=20)
            except ProviderError as error:
                errors.append(f"polymarket {kind}: {error}")
                continue
            for item in data if isinstance(data, list) else []:
                parsed = parse_event(item)
                if parsed and parsed[0].kind == kind:
                    events.append(parsed)
        return events, errors

    def event(self, slug: str) -> tuple[Event, str]:
        data = self.http.get_json(f"{GAMMA}/events", {"slug": slug}, ttl=10)
        if not data:
            raise ProviderError(f"Polymarket has no event {slug}")
        parsed = parse_event(data[0])
        if parsed is None:
            raise ProviderError(f"{slug} is not a temperature event Caelum can read")
        return parsed

    def closed_events(self, since: date) -> list[dict]:
        """Raw closed temperature events since a date (newest first), both kinds.

        Uses the keyset endpoint: the offset endpoint refuses offsets past ~2,000.
        """
        out = []
        for tag in TAGS.values():
            cursor, seen = None, set()
            while True:
                params = {"tag_slug": tag, "closed": "true", "limit": 500, "order": "endDate", "ascending": "false"}
                if cursor:
                    params["after_cursor"] = cursor
                data = self.http.get_json(f"{GAMMA}/events/keyset", params, ttl=3600)
                batch = data.get("events", []) if isinstance(data, dict) else []
                keep = [e for e in batch if (_time(e.get("endDate")) or datetime.now(timezone.utc)).date() >= since]
                out += keep
                cursor = data.get("next_cursor") if isinstance(data, dict) else None
                if not batch or not cursor or cursor in seen or len(keep) < len(batch):  # newest first: stop once past `since`
                    break
                seen.add(cursor)
        return out

    def price_history(self, event_slug: str, tokens: list[str], start: datetime, end: datetime) -> dict[str, list[dict]]:
        """Hourly price points per YES token for one event, cached on disk forever once closed."""
        path = self.cache_dir / "polymarket" / f"{event_slug}.json" if self.cache_dir else None
        if path and path.exists():
            return json.loads(path.read_text())
        response = self.http.session.post(
            f"{CLOB}/batch-prices-history",
            json={"markets": tokens, "start_ts": int(start.timestamp()), "end_ts": int(end.timestamp()), "fidelity": 60},
            timeout=self.http.timeout,
        )
        if response.status_code != 200:
            raise ProviderError(f"clob.polymarket.com: HTTP {response.status_code}")
        history = response.json().get("history", {})
        if path:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(history))
        return history

    def price_histories(self, events: list[dict], workers: int = 6) -> dict[str, dict]:
        def fetch(event):
            parsed = parse_event(event)
            if parsed is None:
                return event.get("slug"), {}
            ev = parsed[0]
            tokens = [b.ref for b in ev.brackets if b.ref]
            start = datetime.combine(ev.day - timedelta(days=3), datetime.min.time(), timezone.utc)
            end = datetime.combine(ev.day + timedelta(days=2), datetime.min.time(), timezone.utc)
            try:
                return ev.event_ticker, self.price_history(ev.event_ticker, tokens, start, end)
            except ProviderError:
                return ev.event_ticker, {}

        with ThreadPoolExecutor(max_workers=workers) as pool:
            return dict(pool.map(fetch, events))


def history_price(points: list[dict], moment: datetime) -> float | None:
    """Last price at or before `moment` (within 3 hours)."""
    ts, best = moment.timestamp(), None
    for point in points:
        if point.get("t", 0) <= ts:
            best = point
        else:
            break
    if best is None or ts - best["t"] > 3 * 3600:
        return None
    return float(best["p"])


def _json_list(value) -> list:
    if isinstance(value, list):
        return value
    try:
        return json.loads(value) if value else []
    except (TypeError, ValueError):
        return []


def _num(value) -> float | None:
    try:
        return None if value in (None, "") else float(value)
    except (TypeError, ValueError):
        return None


def _time(value) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
