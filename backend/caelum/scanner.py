"""Score every contract side against the model and rank the ones that look mispriced.

For a contract side (YES or NO) bought at the ask:

    edge = model probability - ask price - Kalshi taker fee

Positive edge means the price looks too low for the probability. Each idea also
gets a confidence tier:

- "lock":   the side is 95%+ likely AND this station's own backtest shows its
            95%+ calls in the same situation were right at least 95% of the time
            (on at least 30 calls), AND nothing is flagged: fresh data, a tight
            book, no big disagreement with NWS forecasters or a liquid market;
- "strong": 80%+ likely;
- "lean":   anything else with positive edge.

Nothing here is advice. Prices are a snapshot; the order book moves.
"""

from dataclasses import asdict, dataclass

from caelum.calibration import CONFIDENT, StationCalibration
from caelum.model import Distribution
from caelum.sources.kalshi import Bracket, Event, taker_fee

MIN_LOCK_SAMPLES = 30
MAX_SPREAD = 0.15  # flag books where bid and ask are more than 15 cents apart
MARKET_DISAGREE = 0.30  # flag sides where the model and a traded market differ by 30+ points


@dataclass
class Opportunity:
    rank: int
    event: str
    ticker: str
    city: str
    kind: str
    day: str
    bracket: str
    side: str  # "YES" or "NO"
    model_probability: float
    market_probability: float | None  # midpoint price, for comparison
    ask: float
    fee: float
    edge: float
    return_on_cost: float
    kelly_fraction: float
    ask_size: float
    volume: float
    tier: str
    mode: str  # next_day | same_day | intraday
    backtest_hit_rate: float | None
    backtest_calls: int
    warnings: list[str]

    def to_dict(self) -> dict:
        return asdict(self)


def score_event(
    event: Event,
    city: str,
    dist: Distribution,
    mode: str,
    calibration: StationCalibration | None,
    warnings: list[str],
    track: tuple[float | None, int] | None = None,
) -> list[Opportunity]:
    """Every buyable side of every bracket in one event, with edge and tier.

    `track` overrides the backtested (hit rate, calls) when the day is already settled
    by a published climate report.
    """
    if track is not None:
        rate, calls = track
    else:
        rate, calls = calibration.confident_rate(mode) if calibration else (None, 0)
    reported = mode == "reported"
    out = []
    for bracket in event.brackets:
        p_yes = dist.prob_range(bracket.low, bracket.high)
        for side, p, ask, size, mid in _sides(bracket, p_yes):
            if not 0 < ask < 1:
                continue
            fee = taker_fee(ask)
            edge = p - ask - fee
            spread_warn = []
            bid = bracket.yes_bid if side == "YES" else bracket.no_bid
            if ask - bid > MAX_SPREAD:
                spread_warn.append(f"wide spread ({bid:.2f} bid / {ask:.2f} ask)")
            if mid is not None and abs(p - mid) >= MARKET_DISAGREE and bracket.volume >= 200:
                spread_warn.append(f"a liquid market disagrees: model {p:.0%} vs market {mid:.0%}")
            tier = _tier(p, rate, calls, warnings + spread_warn) if not reported else ("lock" if p >= CONFIDENT and not spread_warn else "lean")
            out.append(
                Opportunity(
                    rank=0,
                    event=event.event_ticker,
                    ticker=bracket.ticker,
                    city=city,
                    kind=event.kind,
                    day=event.day.isoformat(),
                    bracket=bracket.label,
                    side=side,
                    model_probability=round(p, 4),
                    market_probability=None if mid is None else round(mid, 4),
                    ask=ask,
                    fee=fee,
                    edge=round(edge, 4),
                    return_on_cost=round(edge / (ask + fee), 4),
                    kelly_fraction=round(max(0.0, (p - ask - fee) / (1 - ask)), 4),
                    ask_size=size,
                    volume=bracket.volume,
                    tier=tier,
                    mode=mode,
                    backtest_hit_rate=rate,
                    backtest_calls=calls,
                    warnings=warnings + spread_warn,
                )
            )
    return out


def rank(opportunities: list[Opportunity], min_edge: float, tier: str | None, sort: str, limit: int) -> list[Opportunity]:
    order = {"lock": 0, "strong": 1, "lean": 2}
    picked = [
        o for o in opportunities
        if o.edge >= min_edge and o.ask_size >= 1 and (tier is None or order[o.tier] <= order.get(tier, 2))
    ]
    keys = {
        "edge": lambda o: (-o.edge, order[o.tier]),
        "probability": lambda o: (-o.model_probability, -o.edge),
        "roi": lambda o: (-o.return_on_cost, -o.edge),
        "tier": lambda o: (order[o.tier], -o.edge),
    }
    picked.sort(key=keys.get(sort, keys["tier"]))
    for i, o in enumerate(picked[:limit], 1):
        o.rank = i
    return picked[:limit]


def market_distribution(event: Event) -> list[dict]:
    """What the order book implies: bracket midpoints rescaled to sum to 100%."""
    mids = []
    for b in event.brackets:
        if b.yes_ask > 0 and b.yes_ask >= b.yes_bid:
            mids.append((b, (b.yes_bid + b.yes_ask) / 2))
    total = sum(m for _, m in mids) or 1.0
    return [{"bracket": b.label, "ticker": b.ticker, "implied_probability": round(m / total, 4)} for b, m in mids]


def _sides(bracket: Bracket, p_yes: float):
    mid_yes = (bracket.yes_bid + bracket.yes_ask) / 2 if bracket.yes_ask > 0 else None
    yield "YES", p_yes, bracket.yes_ask, bracket.yes_ask_size, mid_yes
    yield "NO", 1 - p_yes, bracket.no_ask, bracket.no_ask_size, None if mid_yes is None else 1 - mid_yes


def _tier(p: float, rate: float | None, calls: int, warnings: list[str]) -> str:
    if p >= CONFIDENT and rate is not None and rate >= CONFIDENT and calls >= MIN_LOCK_SAMPLES and not warnings:
        return "lock"
    if p >= 0.80:
        return "strong"
    return "lean"
