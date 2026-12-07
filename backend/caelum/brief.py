"""Decision briefs: everything an agent needs to reason about one market, and nothing that
tells it what to do.

A brief has seven parts, in the order a careful person would think:
1. settlement   - exactly what decides the market and when the answer is published;
2. state        - what is already known: the value so far, brackets already decided;
3. outlook      - the forecast distribution, model disagreement, ensemble and NWS view;
4. market       - what the order book implies, and where it differs from the forecast;
5. trust        - how reliable each view has been, measured on past days and past prices;
6. risks        - specific ways this market can surprise you;
7. what_changes - the next pieces of information that would move the picture, and when.
"""

import hashlib
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from caelum.calibration import StationCalibration, Target
from caelum.climate import day_window, standard_offset
from caelum.markets import Bracket, Event
from caelum.model import Distribution
from caelum.pricebacktest import mode_group, stacked_probability

DISCLAIMER = (
    "Decision support, not advice. Caelum reports facts, forecasts and how reliable each has been; it never "
    "recommends a trade and never places one. Quotes are a snapshot; check the live book and the rules."
)
SETTLEMENT_TEXT = {
    "cli": "the NWS daily climate report for this station (Kalshi reads it via The Weather Company)",
    "metar": "the most extreme temperature in ROUTINE METAR reports at this airport (special reports ignored)",
}
BASIS_TEXT = {
    "lst": "local STANDARD time all year (during daylight saving: 1:00 AM to 12:59 AM local clock time)",
    "local": "the local calendar date, daylight saving included",
}
DECIDED = 1e-9


# ---------------------------------------------------------------------------------- market view


def mid(bracket: Bracket) -> float | None:
    if bracket.yes_ask <= 0 or bracket.yes_ask < bracket.yes_bid:
        return None
    return (bracket.yes_bid + bracket.yes_ask) / 2


def market_implied(event: Event) -> dict[str, float]:
    """Bracket midpoints rescaled to sum to 1 (brackets with no offer are left out)."""
    mids = {b.ticker: m for b in event.brackets if (m := mid(b)) is not None}
    total = sum(mids.values())
    return {t: m / total for t, m in mids.items()} if total > 0 else {}


def bracket_rows(event: Event, dist: Distribution, mode: str, hour: float | None, info: dict, stacking: dict) -> list[dict]:
    implied = market_implied(event)
    final = info.get("final_climate_report")
    group = str(mode_group(mode, hour if hour is not None else 24)) if mode != "reported" else None
    rows = []
    for b in event.brackets:
        p = dist.prob_range(b.low, b.high)
        m = implied.get(b.ticker)
        if final is not None:
            state = "settled_yes" if (b.low is None or final >= b.low) and (b.high is None or final <= b.high) else "settled_no"
        elif mode == "intraday" and p <= DECIDED:
            state = "impossible"
        elif mode == "intraday" and p >= 1 - DECIDED:
            state = "certain"
        else:
            state = "open"
        combined = stacked_probability(stacking, event.venue, group, p, mid(b)) if group else None
        rows.append({
            "bracket": b.label, "ticker": b.ticker, "low": b.low, "high": b.high, "state": state,
            "forecast_probability": round(p, 4),
            "market_probability": None if m is None else round(m, 4),
            "combined_probability": None if combined is None else round(combined, 4),
            "difference": None if m is None else round(p - m, 4),
            "yes_bid": b.yes_bid, "yes_ask": b.yes_ask,
            "spread": round(b.yes_ask - b.yes_bid, 4) if b.yes_ask > 0 else None,
            "volume": b.volume,
        })
    return rows


# ---------------------------------------------------------------------------------- sections


def settlement_section(event: Event, target: Target, cal: StationCalibration | None, now: datetime) -> dict:
    station, spec = target.station, event.spec
    start, end = day_window(station.tz, event.day, spec.basis)
    tz = ZoneInfo(station.tz)
    out = {
        "settles_on": SETTLEMENT_TEXT[spec.truth],
        "station": {"id": station.icao, "name": station.name, "timezone": station.tz},
        "day": event.day.isoformat(),
        "day_runs": f"{start.astimezone(tz):%Y-%m-%d %H:%M} to {end.astimezone(tz):%Y-%m-%d %H:%M} local clock time",
        "day_basis": BASIS_TEXT[spec.basis],
        "unit": f"whole °{spec.unit}",
        "rounding": "ASOS whole degrees" if spec.truth == "cli" else "each report's tenths-of-°C value converted and rounded half up",
        "trading_closes": event.close_time,
        "rules": event.rules[:900],
        "url": event.url,
    }
    if spec.truth == "cli" and cal:
        above = sum(p for k, p in cal.peak_excess.items() if k >= 1)
        out["official_vs_hourly"] = (f"At this station the official {event.kind} beat the most extreme hourly report by 1°F or more "
                                     f"on {above:.0%} of past days, because the sensor is read continuously.")
    return out


def state_section(info: dict, mode: str) -> dict:
    keys = ("observed_so_far", "five_minute_readings", "reports_today", "latest_report", "hours_left_in_day", "preliminary_climate_report",
            "preliminary_covers_until", "final_climate_report", "rest_of_day_forecast")
    out = {k: info[k] for k in keys if k in info}
    out["phase"] = phase_label(mode, info)
    return out


PHASES = {
    "next_day": "before the settlement day",
    "intraday": "settlement day in progress",
    "day_over": "day over, waiting for the official value",
    "reported": "settled by the final climate report",
}


def phase_key(mode: str, info: dict) -> str:
    """mode, except a finished day that has no final report yet reads 'day_over'."""
    if mode == "intraday" and info.get("hours_left_in_day") == 0:
        return "day_over"
    return mode


def phase_label(mode: str, info: dict) -> str:
    key = phase_key(mode, info)
    return PHASES.get(key, key)


def outlook_section(dist: Distribution, info: dict, ensemble: dict, nws: list) -> dict:
    return {
        "distribution": dist.summary(),
        "model_forecasts": info.get("model_forecasts"),
        "blend": info.get("blend"),
        "model_spread": info.get("model_spread"),
        "models_used": info.get("models_used"),
        "ensemble": ensemble,
        "nws_forecast": nws,
        "nws_forecast_high_f": info.get("nws_forecast_high_f"),
        "how_built": "bias-corrected, skill-weighted blend of nine models; uncertainty from this station's real past errors; "
                     "on the settlement day, readings so far are hard limits and the rest of the day is nowcast from the latest report",
    }


def trust_section(cal: StationCalibration | None, mode: str, hour: float | None, venue: str, trust: dict) -> dict:
    out: dict = {}
    if cal:
        mode_key = "intraday" if mode == "reported" else mode
        rate, calls = cal.confident_rate(mode_key, hour)
        block = cal.evaluation.get(mode_key, {})
        out["forecast_at_this_station"] = {
            "situation": mode_key, "mean_abs_error": block.get("mae"), "brier": block.get("brier"),
            "calls_at_95pct_or_more": calls, "right": rate,
            "note": "walk-forward replay over the last 90 days without look-ahead",
        }
    group = str(mode_group(mode, hour if hour is not None else 24)) if mode != "reported" else None
    stats = trust.get("groups", {}).get(f"{venue}:{group}") if group else None
    if stats:
        out["forecast_vs_market"] = stats
    elif group:
        out["forecast_vs_market"] = {"note": "no price backtest for this venue and situation yet (run `caelum backtest`)"}
    return out


def risk_section(event: Event, target: Target, cal: StationCalibration | None, info: dict, warnings: list[str], now: datetime) -> list[dict]:
    station, spec = target.station, event.spec
    risks = [{"risk": "data", "detail": w} for w in warnings]
    if spec.truth == "cli" and info.get("observed_so_far") is not None and "final_climate_report" not in info:
        five = info.get("five_minute_readings")
        if five:
            hours = five["age_minutes"] / 60
            detail = (f"The official value uses continuous sensor readings. Caelum's latest NWS 5-minute reading is from "
                      f"{five['latest_local']} local ({hours:.1f} h ago; the NWS publishes them 1-3 h late), so the time since "
                      f"may hold a higher/lower reading the market already knows about.")
        else:
            detail = ("The official value uses continuous sensor readings. This station publishes no free 5-minute readings, so a "
                      "market pricing values beyond the hourly reports may already know about a higher/lower reading.")
        risks.append({"risk": "unseen readings", "detail": detail})
    if spec.truth == "cli":
        risks.append({"risk": "settlement source", "detail": "Kalshi uses The Weather Company's report of the NWS value; it normally matches the NWS climate report but can differ."})
        offset = datetime.now(ZoneInfo(station.tz)).utcoffset()
        if offset is not None and offset != standard_offset(station.tz, now.year):
            risks.append({"risk": "day window", "detail": "Daylight saving is in effect: the settlement day runs 1:00 AM to 12:59 AM local clock time."})
    else:
        risks.append({"risk": "report rules", "detail": "Only routine METAR reports count; a SPECI showing a higher/lower reading does not."})
    spread, ref = info.get("model_spread"), None
    if cal and cal.leads.get(1):
        ref = cal.leads[1].error.spread_ref
    if spread is not None and ref and spread > 1.5 * ref:
        risks.append({"risk": "forecast uncertainty", "detail": f"Models disagree more than usual ({spread:.1f}° vs a typical {ref:.1f}°): weather is in flux (fronts, sea breeze, clouds)."})
    volume = sum(b.volume for b in event.brackets)
    if volume < 500:
        risks.append({"risk": "liquidity", "detail": f"Thin market (total volume {volume:.0f}); quoted prices may not be fillable."})
    wide = [b.label for b in event.brackets if b.yes_ask > 0 and b.yes_ask - b.yes_bid > 0.15]
    if wide:
        risks.append({"risk": "liquidity", "detail": f"Wide spreads on {', '.join(wide[:4])}."})
    return risks


def changes_section(event: Event, target: Target, info: dict, now: datetime) -> list[dict]:
    station, spec = target.station, event.spec
    tz = ZoneInfo(station.tz)
    _, end = day_window(station.tz, event.day, spec.basis)
    out = []
    latest = info.get("latest_report")
    if now < end:
        if latest:
            nxt = datetime.fromisoformat(latest["time"]) + timedelta(hours=1)
            out.append({"what": "next routine METAR report", "expected": f"about {nxt.astimezone(tz):%H:%M} local"})
        run_hours = [0, 6, 12, 18]
        candidates = [datetime(now.year, now.month, now.day, h, tzinfo=timezone.utc) + timedelta(hours=5, days=d) for d in (0, 1) for h in run_hours]
        nxt_run = min(c for c in candidates if c > now)
        out.append({"what": "next global model run available (ECMWF/GFS/ICON)", "expected": f"about {nxt_run.astimezone(tz):%H:%M} local"})
        out.append({"what": "HRRR/NBM updates", "expected": "hourly"})
        out.append({"what": "settlement day ends (value final)", "expected": f"{end.astimezone(tz):%Y-%m-%d %H:%M} local"})
    if spec.truth == "cli" and "final_climate_report" not in info:
        out.append({"what": "preliminary NWS climate report", "expected": "late afternoon on the day (about 4:30-5:30 PM local standard time)"})
        out.append({"what": "final NWS climate report", "expected": "shortly after the day ends (usually 12:30-2:00 AM local standard time)"})
    return out


def rules_hash(event: Event) -> str:
    text = event.rules + "|" + "|".join(f"{b.ticker}:{b.low}:{b.high}" for b in event.brackets)
    return hashlib.sha1(text.encode()).hexdigest()[:12]


def summary_row(event: Event, city: str, rows: list[dict], info: dict, mode: str, warnings: list[str]) -> dict:
    """One line per event for screens and the watcher."""
    open_rows = [r for r in rows if r["state"] == "open"]
    def top(key):
        best = max((r for r in rows if r[key] is not None), key=lambda r: r[key], default=None)
        return None if best is None else {"bracket": best["bracket"], "probability": best[key]}
    gaps = [r for r in open_rows if r["difference"] is not None]
    widest = max(gaps, key=lambda r: abs(r["difference"]), default=None)
    return {
        "venue": event.venue, "event": event.event_ticker, "city": city, "station": event.station, "kind": event.kind,
        "day": event.day.isoformat(), "unit": event.unit, "phase": phase_key(mode, info),
        "hours_left": info.get("hours_left_in_day"), "value_so_far": info.get("observed_so_far"),
        "latest_report": (info.get("latest_report") or {}).get("time"),
        "latest_routine": (info.get("latest_report") or {}).get("routine", True),
        "preliminary_report": info.get("preliminary_climate_report"), "final_report": info.get("final_climate_report"),
        "forecast_most_likely": top("forecast_probability"), "market_most_likely": top("market_probability"),
        "largest_difference": None if widest is None else {"bracket": widest["bracket"], "forecast": widest["forecast_probability"],
                                                           "market": widest["market_probability"]},
        "decided_brackets": sum(1 for r in rows if r["state"] != "open"),
        "brackets": len(rows), "volume": round(sum(r["volume"] for r in rows)), "warnings": len(warnings),
        "rules_hash": rules_hash(event),
        "probabilities": {r["ticker"]: (r["forecast_probability"], r["market_probability"], r["state"]) for r in rows},
    }
