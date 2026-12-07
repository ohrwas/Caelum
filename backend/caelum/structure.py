"""Edges that come from how markets relate to each other, not from the weather forecast.

1. Bracket sums. An event's brackets cover every outcome exactly once, so buying every
   YES pays exactly $1 and buying every NO pays exactly $(n-1). If the asks add up to
   less than that after fees, the profit is locked in whatever the weather does.
2. Nearby stations. Two stations a short drive apart (Newark and Central Park, Austin
   and San Antonio) have a stable, measurable temperature gap. When the gap the two
   markets imply sits far outside the gap seen on the same time of year, one of them
   is probably mispriced.
3. Across venues. Kalshi and Polymarket often list the same city on different stations
   and rules. At the SAME station, Kalshi's official high can only be at or above the
   highest routine report Polymarket uses, so Kalshi's "at least X" price should never
   be well below Polymarket's. At different stations, the historical gap is used as in (2).

All checks use the live book. Nothing here is advice; check the rules before acting.
"""

import math
from datetime import date

import numpy as np

from caelum.climate import c_to_f
from caelum.markets import Event

NEARBY_KM = 130
Z_FLAG = 2.0
SEASON_DAYS = 45
MONOTONE_FLAG = 0.10


def signals(engine, pairs: list[tuple[Event, str]]) -> dict:
    return {
        "bracket_sum_arbitrage": bracket_sums([e for e, _ in pairs]),
        "relative_value": relative_value(engine, pairs),
    }


def bracket_sums(events: list[Event]) -> list[dict]:
    out = []
    for event in events:
        quoted = [b for b in event.brackets if 0 < b.yes_ask < 1]
        if len(quoted) != len(event.brackets) or len(quoted) < 3:
            continue
        yes_cost = sum(b.yes_ask + event.fees.taker(b.yes_ask) for b in quoted)
        no_quoted = [b for b in event.brackets if 0 < b.no_ask < 1]
        no_cost = sum(b.no_ask + event.fees.taker(b.no_ask) for b in no_quoted) if len(no_quoted) == len(event.brackets) else None
        mids = sum((b.yes_bid + b.yes_ask) / 2 for b in quoted)
        row = {"venue": event.venue, "event": event.event_ticker, "brackets": len(quoted), "sum_of_mids": round(mids, 3)}
        if yes_cost < 1:
            out.append({**row, "trade": "buy every YES", "cost": round(yes_cost, 4), "payout": 1.0, "locked_profit": round(1 - yes_cost, 4)})
        if no_cost is not None and no_cost < len(quoted) - 1:
            out.append({**row, "trade": "buy every NO", "cost": round(no_cost, 4), "payout": float(len(quoted) - 1),
                        "locked_profit": round(len(quoted) - 1 - no_cost, 4)})
    return sorted(out, key=lambda r: -r["locked_profit"])


def implied_mean_f(event: Event) -> float | None:
    """Mean of the market-implied distribution in °F (tails placed one step beyond their bound)."""
    points, weights = [], []
    for b in event.brackets:
        if b.yes_ask <= 0:
            continue
        mid = (b.yes_bid + b.yes_ask) / 2
        if b.low is not None and b.high is not None:
            value = (b.low + b.high) / 2
        elif b.low is not None:
            value = b.low + 1
        else:
            value = b.high - 1
        points.append(c_to_f(value) if event.unit == "C" else value)
        weights.append(mid)
    if not points or sum(weights) <= 0:
        return None
    return float(np.average(points, weights=weights))


def edges_f(bracket, unit: str) -> tuple[float, float]:
    """Smallest and largest °F value a bracket can settle on (°C brackets cover +/-0.5°C)."""
    if unit == "F":
        return (-math.inf if bracket.low is None else bracket.low), (math.inf if bracket.high is None else bracket.high)
    return (-math.inf if bracket.low is None else c_to_f(bracket.low - 0.5)), (math.inf if bracket.high is None else c_to_f(bracket.high + 0.5))


def implied_at_least(event: Event, threshold_f: float, bound: str = "lower") -> float | None:
    """What the book says about P(value >= threshold), in tradeable terms (°F).

    "lower": the sum of BIDS on brackets entirely at or above the threshold (what the market
             would pay you for that outcome). "upper": the sum of ASKS on every bracket that
             reaches the threshold (what buying that outcome would cost), capped at 1.
    A gap between one venue's "lower" and the other's "upper" is a trade, not a midpoint artefact.
    """
    total = 0.0
    for b in event.brackets:
        low, high = edges_f(b, event.unit)
        if bound == "lower" and low >= threshold_f - 1e-9:
            total += b.yes_bid
        elif bound == "upper" and high >= threshold_f - 1e-9:
            total += b.yes_ask if b.yes_ask > 0 else 1.0
    return min(1.0, total)


def relative_value(engine, pairs: list[tuple[Event, str]]) -> list[dict]:
    poly = [(e, c) for e, c in pairs if e.venue == "polymarket"]
    resolved = engine.ensure_polymarket_targets(poly, build=False) if poly else {}
    items = []
    for event, city in pairs:
        try:
            target = engine.target_for(event) if event.venue == "kalshi" else resolved[(event.station, event.spec.id)]
        except (ValueError, KeyError):
            continue
        cal = engine.store.load(target.key, event.kind)
        mean = implied_mean_f(event)
        if cal is None or not cal.truth or mean is None:
            continue
        items.append((event, city, target, cal, mean))

    out = []
    for i, (a, city_a, ta, cal_a, mean_a) in enumerate(items):
        for b, city_b, tb, cal_b, mean_b in items[i + 1:]:
            if a.day != b.day or a.kind != b.kind or a.event_ticker == b.event_ticker:
                continue
            same_station = ta.station.icao == tb.station.icao
            if not same_station and _km(ta.station, tb.station) > NEARBY_KM:
                continue
            gap = _historical_gap(cal_a.truth, a.unit, cal_b.truth, b.unit, a.day)
            if gap is None:
                continue
            mean_gap, sd_gap, n = gap
            implied_gap = mean_a - mean_b
            z = (implied_gap - mean_gap) / max(sd_gap, 0.5)
            row = {
                "a": {"venue": a.venue, "event": a.event_ticker, "city": city_a, "station": ta.station.icao, "implied_mean_f": round(mean_a, 1)},
                "b": {"venue": b.venue, "event": b.event_ticker, "city": city_b, "station": tb.station.icao, "implied_mean_f": round(mean_b, 1)},
                "kind": a.kind, "day": a.day.isoformat(),
                "implied_gap_f": round(implied_gap, 2), "usual_gap_f": round(mean_gap, 2), "usual_gap_sd_f": round(sd_gap, 2),
                "history_days": n, "z": round(z, 2),
            }
            if same_station and a.venue != b.venue:
                row["same_station_check"] = _monotone(a, b)
            flagged = abs(z) >= Z_FLAG or bool(row.get("same_station_check", {}).get("violations"))
            if flagged:
                warmer = row["a"] if z > 0 else row["b"]
                row["read"] = (f"{warmer['venue']} {warmer['city']} is priced {abs(implied_gap - mean_gap):.1f}°F "
                               f"{'warmer' if z > 0 else 'cooler'} relative to the other than usual for this time of year")
                out.append(row)
    return sorted(out, key=lambda r: -abs(r["z"]))


def _monotone(a: Event, b: Event) -> dict:
    """Same station: the official (CLI) high >= highest routine report, so P_cli(>=x) >= P_metar(>=x);
    for lows the official low <= lowest routine report, so P_cli(>=x) <= P_metar(>=x).
    Uses strict bounds (see implied_at_least) so straddling brackets never cause a false flag."""
    cli, metar = (a, b) if a.spec.truth == "cli" else (b, a)
    if cli.spec.truth != "cli" or metar.spec.truth != "metar":
        return {}
    thresholds = sorted({edges_f(x, e.unit)[0] for e in (cli, metar) for x in e.brackets if x.low is not None})
    violations = []
    for x in thresholds:
        if cli.kind == "high":
            sure, could = implied_at_least(metar, x, "lower"), implied_at_least(cli, x, "upper")
        else:
            sure, could = implied_at_least(cli, x, "lower"), implied_at_least(metar, x, "upper")
        if sure is None or could is None:
            continue
        if sure - could >= MONOTONE_FLAG:
            violations.append({"at_least_f": round(x, 1), "bids_on_one_venue": round(sure, 3), "asks_on_the_other": round(could, 3),
                               "gap": round(sure - could, 3), "overpriced_side": "polymarket" if cli.kind == "high" else "kalshi"})
    return {"rule": "official high >= highest routine report" if cli.kind == "high" else "official low <= lowest routine report",
            "violations": violations}


def _historical_gap(truth_a: dict, unit_a: str, truth_b: dict, unit_b: str, day: date) -> tuple[float, float, int] | None:
    diffs = []
    for iso, va in truth_a.items():
        vb = truth_b.get(iso)
        if vb is None:
            continue
        d = date.fromisoformat(iso)
        offset = abs((d.timetuple().tm_yday - day.timetuple().tm_yday + 182) % 365 - 182)
        if offset > SEASON_DAYS:
            continue
        fa = c_to_f(va) if unit_a == "C" else va
        fb = c_to_f(vb) if unit_b == "C" else vb
        diffs.append(fa - fb)
    if len(diffs) < 20:
        return None
    return float(np.mean(diffs)), float(np.std(diffs, ddof=1)), len(diffs)


def _km(a, b) -> float:
    lat1, lon1, lat2, lon2 = map(math.radians, (a.lat, a.lon, b.lat, b.lon))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 6371 * 2 * math.asin(math.sqrt(h))
