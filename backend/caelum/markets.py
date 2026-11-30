"""Venue-neutral market shapes: an Event is one day's set of temperature brackets."""

import math
from dataclasses import dataclass, field
from datetime import date


@dataclass(frozen=True)
class Spec:
    """What settles an event: the truth source, the day definition and the unit."""

    truth: str  # "cli" (NWS climate report) | "metar" (max/min of routine METAR reports)
    basis: str  # "lst" | "local"
    unit: str  # "F" | "C"

    @property
    def id(self) -> str:
        return f"{self.truth}-{self.basis}-{self.unit}"


KALSHI_SPEC = Spec("cli", "lst", "F")


@dataclass(frozen=True)
class Bracket:
    """One yes/no contract: "the final value lands in [low, high]" (inclusive, whole degrees)."""

    ticker: str
    label: str
    low: int | None
    high: int | None
    yes_bid: float
    yes_ask: float
    no_bid: float
    no_ask: float
    yes_ask_size: float | None
    no_ask_size: float | None
    volume: float
    open_interest: float = 0.0
    last_price: float = 0.0
    ref: str = ""  # venue-specific id (Polymarket YES token id)


@dataclass
class Fees:
    """Taker fee per contract = rate * (p * (1 - p)) ** exponent, rounded up to `tick` if set."""

    taker_rate: float
    maker_rate: float = 0.0
    exponent: float = 1.0
    round_to_cent: bool = False
    maker_rebate: float = 0.0  # share of taker fees paid back to makers (Polymarket)

    def taker(self, price: float, contracts: int = 1) -> float:
        return self._fee(self.taker_rate, price, contracts)

    def maker(self, price: float, contracts: int = 1) -> float:
        return self._fee(self.maker_rate, price, contracts)

    def _fee(self, rate: float, price: float, contracts: int) -> float:
        if rate <= 0 or not 0 < price < 1:
            return 0.0
        fee = contracts * rate * (price * (1 - price)) ** self.exponent
        if self.round_to_cent:
            return math.ceil(fee * 100 - 1e-9) / 100
        return round(fee, 5)


# Kalshi "quadratic" series charge takers only: ceil(0.07 * C * P * (1 - P)) dollars.
KALSHI_FEES = Fees(taker_rate=0.07, maker_rate=0.0, round_to_cent=True)


@dataclass
class Event:
    venue: str  # "kalshi" | "polymarket"
    event_ticker: str  # Kalshi event ticker or Polymarket event slug
    series: str
    kind: str  # "high" | "low"
    station: str  # Kalshi CLI code (e.g. "NYC") or ICAO (e.g. "KLGA")
    day: date
    close_time: str
    rules: str
    spec: Spec = KALSHI_SPEC
    fees: Fees = field(default_factory=lambda: KALSHI_FEES)
    url: str = ""
    brackets: list[Bracket] = field(default_factory=list)

    @property
    def unit(self) -> str:
        return self.spec.unit


def bracket_label(low: int | None, high: int | None, unit: str = "F") -> str:
    u = f"°{unit}"
    if low is not None and high is not None:
        return f"{low}-{high}{u}" if low != high else f"{low}{u}"
    if low is not None:
        return f"{low}{u} or above"
    return f"{high}{u} or below"


def sort_brackets(brackets: list[Bracket]) -> list[Bracket]:
    return sorted(brackets, key=lambda b: (b.low if b.low is not None else -999, b.high if b.high is not None else 999))
