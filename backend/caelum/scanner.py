"""Score every contract side and rank the ones worth a look.

For a side (YES or NO) bought at the ask:

    edge = probability - ask - taker fee

The probability is the market-aware one when the price backtest has fitted it for this
venue and situation (it combines Caelum's model with the current price, so it only
disagrees with the market where history says the model knows something extra);
otherwise it is the model alone.

Tiers, best first:
- "proven": the price backtest bought ideas like this (same venue, situation, checkpoint
            hour, price and edge range) at real historical prices and made money with a
            90% confidence interval above zero, over at least 30 trades;
- "lock":   95%+ likely AND a 95%+ backtested hit rate for this station and hour AND no
            warnings at all;
- "strong": 80%+ likely;
- "lean":   anything else with positive edge.

Each idea also carries a maker quote: the resting bid at fair value minus the backtest's
best margin, if that would improve the current book. Makers pay no fee on these venues.

Nothing here is advice. Prices are a snapshot; the order book moves.
"""

import math
from dataclasses import asdict, dataclass, field

from caelum.calibration import CONFIDENT, StationCalibration
from caelum.markets import Bracket, Event
from caelum.model import Distribution
from caelum.pricebacktest import find_evidence, mode_group, stacked_probability

MIN_LOCK_SAMPLES = 30
MIN_PROVEN_TRADES = 30
MAX_SPREAD = 0.15
MARKET_DISAGREE = 0.30
TIER_ORDER = {"proven": 0, "lock": 1, "strong": 2, "lean": 3}


@dataclass
class Opportunity:
    rank: int
    venue: str
    event: str
    ticker: str
    city: str
    kind: str
    day: str
    bracket: str
    side: str
    probability: float
    model_probability: float
    market_probability: float | None
    ask: float
    fee: float
    edge: float
    return_on_cost: float
    kelly_fraction: float
    ask_size: float | None
    volume: float
    tier: str
    mode: str
    backtest_hit_rate: float | None
    backtest_calls: int
    evidence: dict | None
    maker_quote: dict | None
    warnings: list[str] = field(default_factory=list)
    url: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class Context:
    """Backtest outputs the scanner uses: market-aware model, evidence buckets, maker margin."""

    stacking: dict = field(default_factory=dict)
    evidence: list = field(default_factory=list)
    maker_margin: float | None = None  # set only when the maker backtest was profitable


def score_event(
    event: Event,
    city: str,
    dist: Distribution,
    mode: str,
    hour: float | None,
    calibration: StationCalibration | None,
    data_warnings: list[str],
    ctx: Context | None = None,
    track: tuple[float | None, int] | None = None,
) -> list[Opportunity]:
    """Every buyable side of every bracket in one event, with edge, tier and evidence.

    data_warnings (stale or thin data) block every tier above 'strong'. A wide spread or
    a big model-vs-market gap blocks only 'lock'.
    """
    ctx = ctx or Context()
    rate, calls = track if track is not None else (calibration.confident_rate(mode, hour) if calibration else (None, 0))
    group = str(mode_group(mode, hour if hour is not None else 24)) if mode != "reported" else None
    out = []
    for bracket in event.brackets:
        p_model_yes = dist.prob_range(bracket.low, bracket.high)
        mid_yes = _mid(bracket)
        p_yes = p_model_yes
        if group is not None:
            p_yes = stacked_probability(ctx.stacking, event.venue, group, p_model_yes, mid_yes) or p_model_yes
        for side, p, p_model, ask, size, mid, bid in _sides(bracket, p_yes, p_model_yes, mid_yes):
            if not 0 < ask < 1:
                continue
            fee = event.fees.taker(ask)
            edge = p - ask - fee
            market_warnings = []
            if ask - bid > MAX_SPREAD:
                market_warnings.append(f"wide spread ({bid:.2f} bid / {ask:.2f} ask)")
            if mid is not None and abs(p_model - mid) >= MARKET_DISAGREE and bracket.volume >= 200:
                market_warnings.append(f"model {p_model:.0%} vs market {mid:.0%}: large disagreement")
            evidence = find_evidence(ctx.evidence, event.venue, mode, hour, ask, edge) if edge > 0 else None
            tier = _tier(mode, p, rate, calls, evidence, data_warnings, market_warnings)
            out.append(Opportunity(
                rank=0, venue=event.venue, event=event.event_ticker, ticker=bracket.ticker, city=city,
                kind=event.kind, day=event.day.isoformat(), bracket=bracket.label, side=side,
                probability=round(p, 4), model_probability=round(p_model, 4),
                market_probability=None if mid is None else round(mid, 4),
                ask=ask, fee=fee, edge=round(edge, 4),
                return_on_cost=round(edge / (ask + fee), 4),
                kelly_fraction=round(max(0.0, edge / (1 - ask)), 4),
                ask_size=size, volume=bracket.volume, tier=tier, mode=mode,
                backtest_hit_rate=rate, backtest_calls=calls,
                evidence=_evidence_view(evidence),
                maker_quote=maker_quote(p, bid, ask, ctx.maker_margin) if ctx.maker_margin else None,
                warnings=data_warnings + market_warnings, url=event.url,
            ))
    return out


def maker_quote(p: float, bid: float, ask: float, margin: float) -> dict | None:
    """A resting bid at fair value minus `margin`, only if it improves the book without crossing."""
    price = math.floor((p - margin) * 100 + 1e-9) / 100
    if price <= 0 or price <= bid or price >= ask:
        return None
    return {"bid": price, "edge_if_filled": round(p - price, 4), "note": "resting order; makers pay no fee here"}


def rank(opportunities: list[Opportunity], min_edge: float, tier: str | None, sort: str, limit: int) -> list[Opportunity]:
    floor = TIER_ORDER.get(tier or "lean", 3)
    picked = [
        o for o in opportunities
        if o.edge >= min_edge and (o.ask_size is None or o.ask_size >= 1) and TIER_ORDER[o.tier] <= floor
    ]
    keys = {
        "edge": lambda o: (-o.edge, TIER_ORDER[o.tier]),
        "probability": lambda o: (-o.probability, -o.edge),
        "roi": lambda o: (-o.return_on_cost, -o.edge),
        "evidence": lambda o: (-((o.evidence or {}).get("roi_low") or -9), -o.edge),
        "tier": lambda o: (TIER_ORDER[o.tier], -((o.evidence or {}).get("roi_low") or -9), -o.edge),
    }
    picked.sort(key=keys.get(sort, keys["tier"]))
    for i, o in enumerate(picked[:limit], 1):
        o.rank = i
    return picked[:limit]


def market_distribution(event: Event) -> list[dict]:
    """What the book implies: bracket midpoints rescaled to sum to 100%."""
    mids = [(b, _mid(b)) for b in event.brackets]
    mids = [(b, m) for b, m in mids if m is not None]
    total = sum(m for _, m in mids) or 1.0
    return [{"bracket": b.label, "ticker": b.ticker, "implied_probability": round(m / total, 4)} for b, m in mids]


def _mid(bracket: Bracket) -> float | None:
    if bracket.yes_ask <= 0 or bracket.yes_ask < bracket.yes_bid:
        return None
    return (bracket.yes_bid + bracket.yes_ask) / 2


def _sides(bracket: Bracket, p_yes: float, p_model_yes: float, mid_yes: float | None):
    yield "YES", p_yes, p_model_yes, bracket.yes_ask, bracket.yes_ask_size, mid_yes, bracket.yes_bid
    no_mid = None if mid_yes is None else 1 - mid_yes
    yield "NO", 1 - p_yes, 1 - p_model_yes, bracket.no_ask, bracket.no_ask_size, no_mid, bracket.no_bid


def _evidence_view(evidence: dict | None) -> dict | None:
    if not evidence:
        return None
    ci = evidence.get("roi_90ci") or [None, None]
    return {"trades": evidence["trades"], "win_rate": evidence["win_rate"], "roi": evidence["roi"],
            "roi_low": ci[0], "roi_high": ci[1], "bucket": f"{evidence['mode']} h{evidence['hour']} price {evidence['price_bucket']} edge {evidence['edge_bucket']}"}


def _tier(mode, p, rate, calls, evidence, data_warnings, market_warnings) -> str:
    ci = (evidence or {}).get("roi_90ci") or [None]
    if evidence and evidence.get("trades", 0) >= MIN_PROVEN_TRADES and ci[0] is not None and ci[0] > 0 and not data_warnings:
        return "proven"
    if mode == "reported" and p >= CONFIDENT and not market_warnings:
        return "lock"
    if p >= CONFIDENT and rate is not None and rate >= CONFIDENT and calls >= MIN_LOCK_SAMPLES and not data_warnings and not market_warnings:
        return "lock"
    if p >= 0.80:
        return "strong"
    return "lean"
