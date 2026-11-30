"""Trade the replayed forecasts against real historical prices.

For every settled Kalshi and Polymarket temperature event in the replay window, and
every checkpoint at which Caelum would have produced a forecast, this module looks up
the market as it actually stood at that moment and records what each contract side
would have earned. From those samples it measures:

1. Taker P&L: buy at the historical ask when edge >= threshold, pay the real fee.
2. A market-aware probability: logistic regression of the outcome on the model's and
   the market's probabilities (scikit-learn), fitted on older days and tested on newer
   days only. Its coefficients say how much the model adds beyond the price.
3. Maker P&L: rest a bid below fair value and count it filled only if the market
   traded through that price within the next hour.
4. Evidence buckets: realized ROI by venue, situation, price and edge, which the live
   scanner attaches to each idea.

Price data:
- Kalshi: hourly candles with real bid/ask closes and the hour's trade range.
- Polymarket: hourly last-trade prices only, so bid/ask are approximated as
  price -/+ POLY_HALF_SPREAD. Polymarket results are flagged as approximate.
"""

import json
import math
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone

import numpy as np
import pandas as pd
from sklearn.linear_model import LogisticRegression

from caelum.calibration import Target, caelum_home, record_distribution
from caelum.markets import KALSHI_SPEC
from caelum.sources.kalshi import bracket_bounds, candle_quote, event_day, next_hour_trades
from caelum.sources.polymarket import history_price, parse_event, winning_bracket
from caelum.stations import STATIONS

POLY_HALF_SPREAD = 0.02
THRESHOLDS = (0.02, 0.05, 0.10, 0.20)
MAKER_MARGINS = (0.02, 0.04, 0.06, 0.08)
PRICE_BUCKETS = (0.0, 0.10, 0.25, 0.50, 0.75, 0.90, 1.0)
EDGE_BUCKETS = (0.02, 0.05, 0.10, 0.20, 1.0)
TRAIN_SHARE = 0.6
CLIP = 0.005


def backtest_dir():
    return caelum_home() / "backtest"


# ---------------------------------------------------------------------------------- samples


def kalshi_samples(engine, workers: int = 5) -> list[dict]:
    """One row per (checkpoint, bracket) for settled Kalshi events covered by the replay."""
    jobs = []
    for series, kind, code in engine.series():
        key = Target(STATIONS[code], KALSHI_SPEC).key
        records = engine.store.replay(key, kind)
        if records:
            jobs.append((series, kind, key, records))

    def run(job):
        series, kind, key, records = job
        by_day: dict[str, list[dict]] = {}
        for record in records:
            by_day.setdefault(record["day"], []).append(record)
        first = date.fromisoformat(min(by_day))
        rows = []
        try:
            events = engine.kalshi.settled_events(series, first)
        except Exception:  # one series failing must not stop the backtest
            return rows
        for event in events:
            day = event_day(event.get("event_ticker", ""))
            if day is None or day.isoformat() not in by_day:
                continue
            start = datetime.combine(day - timedelta(days=2), datetime.min.time(), timezone.utc)
            try:
                candles = engine.kalshi.event_candles(series, event["event_ticker"], start, start + timedelta(days=4))
            except Exception:
                continue
            for market in event.get("markets", []):
                low, high = bracket_bounds(market)
                ticker = market.get("ticker", "")
                if (low is None and high is None) or ticker not in candles or market.get("result") not in ("yes", "no"):
                    continue
                close = _time(market.get("close_time"))
                for record in by_day[day.isoformat()]:
                    moment = datetime.fromtimestamp(record["t"], timezone.utc)
                    quote = candle_quote(candles[ticker], moment)
                    if quote is None or (close and moment >= close):
                        continue
                    trade_low, trade_high = next_hour_trades(candles[ticker], moment)
                    rows.append(_row("kalshi", key, kind, event["event_ticker"], ticker, record, low, high,
                                     quote["yes_bid"], quote["yes_ask"], market["result"] == "yes", close, moment,
                                     trade_low, trade_high, 0.07, 1.0, True))
        return rows

    with ThreadPoolExecutor(max_workers=workers) as pool:
        return [row for rows in pool.map(run, jobs) for row in rows]


def polymarket_samples(engine, since: date) -> list[dict]:
    """Rows for closed Polymarket temperature events (approximate bid/ask from last prices)."""
    raw = engine.poly.closed_events(since)
    parsed = []
    for item in raw:
        result = parse_event(item)
        label = winning_bracket(item)
        if result and label:
            parsed.append((item, result[0], result[1], label))
    targets = engine.ensure_polymarket_targets([(ev, city) for _, ev, city, _ in parsed])
    histories = engine.poly.price_histories([item for item, _, _, _ in parsed])
    rows = []
    for item, ev, city, label in parsed:
        target = targets.get((ev.station, ev.spec.id))
        if target is None:
            continue
        records = [r for r in engine.store.replay(target.key, ev.kind) if r["day"] == ev.day.isoformat()]
        history = histories.get(ev.event_ticker, {})
        close = _time(ev.close_time)
        for bracket in ev.brackets:
            points = history.get(bracket.ref, [])
            if not points:
                continue
            for record in records:
                moment = datetime.fromtimestamp(record["t"], timezone.utc)
                price = history_price(points, moment)
                if price is None or (close and moment >= close):
                    continue
                later = [p["p"] for p in points if moment.timestamp() < p["t"] <= moment.timestamp() + 3600]
                rows.append(_row("polymarket", target.key, ev.kind, ev.event_ticker, bracket.ticker, record,
                                 bracket.low, bracket.high, max(0.0, price - POLY_HALF_SPREAD), min(1.0, price + POLY_HALF_SPREAD),
                                 bracket.label == label, close, moment, min(later) if later else None, max(later) if later else None,
                                 ev.fees.taker_rate, ev.fees.exponent, False))
    return rows


def _row(venue, key, kind, event, ticker, record, low, high, bid, ask, result, close, moment, trade_low, trade_high, fee_rate, fee_exp, round_fee) -> dict:
    dist = record_distribution(record)
    return {
        "venue": venue, "key": key, "kind": kind, "event": event, "ticker": ticker,
        "day": record["day"], "t": record["t"], "mode": record["mode"], "hour": record["hour"],
        "hours_to_close": round((close - moment).total_seconds() / 3600, 2) if close else None,
        "low": low, "high": high, "p_model": dist.prob_range(low, high),
        "bid": bid, "ask": ask, "result": int(result),
        "trade_low": trade_low, "trade_high": trade_high,
        "fee_rate": fee_rate, "fee_exp": fee_exp, "fee_round": round_fee,
    }


# ---------------------------------------------------------------------------------- analysis


def taker_fee(price: pd.Series, rate: pd.Series, exponent: pd.Series, round_cent: pd.Series) -> pd.Series:
    raw = rate * (price * (1 - price)) ** exponent
    rounded = np.ceil(raw * 100 - 1e-9) / 100
    fee = np.where(round_cent, rounded, raw)
    return pd.Series(np.where((price > 0) & (price < 1), fee, 0.0), index=price.index)


def mode_group(mode: pd.Series, hour: pd.Series) -> pd.Series:
    return np.where(mode == "next_day", "next_day", np.where(hour < 10, "intraday_early", "intraday_late"))


def _logit(p):
    p = np.clip(np.asarray(p, dtype=float), CLIP, 1 - CLIP)
    return np.log(p / (1 - p))


def fit_stacking(df: pd.DataFrame) -> tuple[pd.Series, dict]:
    """Market-aware probability per (venue, situation group).

    Fitted on the oldest TRAIN_SHARE of days, evaluated on the rest; then refitted on all
    days for live use. Returns out-of-sample probabilities (NaN for training rows) and the
    live coefficients with out-of-sample scores for market-only, model-only and combined.
    """
    df = df.copy()
    df["mid"] = (df["bid"] + df["ask"]) / 2
    df["group"] = mode_group(df["mode"], df["hour"])
    oos = pd.Series(np.nan, index=df.index)
    models: dict = {}
    for (venue, group), part in df.groupby(["venue", "group"]):
        usable = part[(part["mid"] > CLIP) & (part["mid"] < 1 - CLIP)]
        days = sorted(usable["day"].unique())
        if len(days) < 20 or usable["result"].nunique() < 2:
            continue
        split = days[int(len(days) * TRAIN_SHARE)]
        train, test = usable[usable["day"] < split], usable[usable["day"] >= split]
        if train["result"].nunique() < 2 or test.empty:
            continue
        features = lambda frame: np.column_stack([_logit(frame["p_model"]), _logit(frame["mid"])])
        model = LogisticRegression(C=1.0).fit(features(train), train["result"])
        p_test = model.predict_proba(features(test))[:, 1]
        oos.loc[test.index] = p_test
        live = LogisticRegression(C=1.0).fit(features(usable), usable["result"])
        y = test["result"].to_numpy()
        models[f"{venue}:{group}"] = {
            "coef_model": round(float(live.coef_[0][0]), 4),
            "coef_market": round(float(live.coef_[0][1]), 4),
            "intercept": round(float(live.intercept_[0]), 4),
            "train_days": len(days) - len(test["day"].unique()),
            "test_days": int(test["day"].nunique()),
            "test_rows": int(len(test)),
            "oos_log_loss": {
                "market": _log_loss(y, test["mid"]),
                "model": _log_loss(y, test["p_model"]),
                "combined": _log_loss(y, p_test),
            },
            "oos_brier": {
                "market": _brier(y, test["mid"]),
                "model": _brier(y, test["p_model"]),
                "combined": _brier(y, p_test),
            },
        }
    return oos, models


def stacked_probability(models: dict, venue: str, group: str, p_model: float, mid: float | None) -> float | None:
    fit = models.get(f"{venue}:{group}")
    if fit is None or mid is None or not CLIP < mid < 1 - CLIP:
        return None
    z = fit["intercept"] + fit["coef_model"] * float(_logit(p_model)) + fit["coef_market"] * float(_logit(mid))
    return 1 / (1 + math.exp(-z))


def sides(df: pd.DataFrame, prob_col: str) -> pd.DataFrame:
    """Long table: one row per buyable side with probability, price, fee, edge and P&L."""
    yes = df.assign(side="YES", p=df[prob_col], price=df["ask"], win=df["result"])
    no = df.assign(side="NO", p=1 - df[prob_col], price=1 - df["bid"], win=1 - df["result"])
    out = pd.concat([yes, no], ignore_index=True)
    out = out[(out["price"] > 0) & (out["price"] < 1) & out["p"].notna()].copy()
    out["fee"] = taker_fee(out["price"], out["fee_rate"], out["fee_exp"], out["fee_round"])
    out["edge"] = out["p"] - out["price"] - out["fee"]
    out["pnl"] = out["win"] - out["price"] - out["fee"]
    return out


def first_signals(trades: pd.DataFrame) -> pd.DataFrame:
    """Count each (contract, side) once: the first checkpoint that signalled it."""
    return trades.sort_values("t").drop_duplicates(["ticker", "side"], keep="first")


def summarize(trades: pd.DataFrame, seed: int = 7) -> dict:
    if trades.empty:
        return {"trades": 0}
    cost = (trades["price"] + trades["fee"]).sum()
    daily = trades.groupby("day")["pnl"].sum()
    rng = np.random.default_rng(seed)
    boot = [rng.choice(daily.to_numpy(), size=len(daily), replace=True).sum() / cost for _ in range(1000)] if len(daily) > 1 else [0.0]
    return {
        "trades": int(len(trades)),
        "days": int(trades["day"].nunique()),
        "win_rate": round(float(trades["win"].mean()), 4),
        "avg_price": round(float(trades["price"].mean()), 4),
        "avg_edge_predicted": round(float(trades["edge"].mean()), 4),
        "pnl_per_contract": round(float(trades["pnl"].mean()), 4),
        "total_pnl": round(float(trades["pnl"].sum()), 2),
        "roi": round(float(trades["pnl"].sum() / cost), 4) if cost else None,
        "roi_90ci": [round(float(np.percentile(boot, 5)), 4), round(float(np.percentile(boot, 95)), 4)],
    }


def maker_trades(df: pd.DataFrame, prob_col: str, margin: float) -> pd.DataFrame:
    """Resting bids at fair value minus `margin`, filled only if the next hour traded through them."""
    rows = []
    for side in ("YES", "NO"):
        p = df[prob_col] if side == "YES" else 1 - df[prob_col]
        price = np.floor((p - margin) * 100 + 1e-9) / 100
        if side == "YES":
            inside = (price > df["bid"]) & (price < df["ask"])
            filled = df["trade_low"].notna() & (df["trade_low"] < price)
            win = df["result"]
        else:
            inside = (1 - price < df["ask"]) & (1 - price > df["bid"])
            filled = df["trade_high"].notna() & (df["trade_high"] > 1 - price)
            win = 1 - df["result"]
        pick = inside & filled & (price > 0) & p.notna()
        part = df[pick].assign(side=side, p=p[pick], price=price[pick], win=win[pick], fee=0.0)
        part["edge"] = part["p"] - part["price"]
        part["pnl"] = part["win"] - part["price"]
        rows.append(part)
    return pd.concat(rows, ignore_index=True) if rows else pd.DataFrame()


def buckets(trades: pd.DataFrame) -> list[dict]:
    """Realized ROI by venue, situation, checkpoint hour, price and edge (for live evidence)."""
    if trades.empty:
        return []
    t = trades.copy()
    t["price_bucket"] = pd.cut(t["price"], PRICE_BUCKETS, include_lowest=True).astype(str)
    t["edge_bucket"] = pd.cut(t["edge"], EDGE_BUCKETS, include_lowest=True).astype(str)
    out = []
    for keys, part in t.groupby(["venue", "mode", "hour", "price_bucket", "edge_bucket"], observed=True):
        stats = summarize(part)
        out.append({"venue": keys[0], "mode": keys[1], "hour": int(keys[2]), "price_bucket": keys[3], "edge_bucket": keys[4], **stats})
    return out


def run(engine, polymarket: bool = True) -> dict:
    """Build samples, fit the market-aware probability, simulate strategies, save results."""
    rows = kalshi_samples(engine)
    replay_days = sorted({r["day"] for r in rows})
    if polymarket:
        since = date.fromisoformat(replay_days[0]) if replay_days else date.today() - timedelta(days=90)
        rows += polymarket_samples(engine, since)
    if not rows:
        raise ValueError("no samples: calibrate first (caelum calibrate)")
    df = pd.DataFrame(rows)
    df["p_stacked"], stacking = fit_stacking(df)

    report: dict = {"generated_at": datetime.now(timezone.utc).isoformat(), "samples": int(len(df)),
                    "events": int(df["event"].nunique()), "by_venue": df.groupby("venue")["event"].nunique().to_dict(),
                    "window": [df["day"].min(), df["day"].max()], "stacking": stacking, "taker": {}, "maker": {}}

    model_sides = sides(df, "p_model")
    stacked_sides = sides(df[df["p_stacked"].notna()], "p_stacked")
    oos_days = set(df.loc[df["p_stacked"].notna(), "day"])
    for name, table in (("model", model_sides), ("model_oos_days", model_sides[model_sides["day"].isin(oos_days)]), ("combined", stacked_sides)):
        report["taker"][name] = {}
        for threshold in THRESHOLDS:
            picked = first_signals(table[table["edge"] >= threshold])
            report["taker"][name][f"edge>={threshold}"] = {
                "all": summarize(picked),
                **{venue: summarize(part) for venue, part in picked.groupby("venue")},
            }
    for margin in MAKER_MARGINS:
        filled = first_signals(maker_trades(df[df["p_stacked"].notna()], "p_stacked", margin)) if df["p_stacked"].notna().any() else pd.DataFrame()
        report["maker"][f"margin={margin}"] = {
            "all": summarize(filled) if not filled.empty else {"trades": 0},
            **({venue: summarize(part) for venue, part in filled.groupby("venue")} if not filled.empty else {}),
        }

    evidence = buckets(first_signals(stacked_sides[stacked_sides["edge"] >= THRESHOLDS[0]]))
    best_margin = max(MAKER_MARGINS, key=lambda m: (report["maker"][f"margin={m}"]["all"].get("roi") or -1))
    best_ci = (report["maker"][f"margin={best_margin}"]["all"].get("roi_90ci") or [-1])[0]
    best_margin = best_margin if best_ci > 0 else None  # no maker quotes unless resting orders made money
    report["maker_best_margin"] = best_margin
    report["notes"] = [
        "Taker trades buy at the historical ask and pay the venue's taker fee; each contract side is counted once (first signal).",
        "'combined' uses the market-aware probability on out-of-sample days only (fitted on the oldest 60% of days).",
        "Maker fills require the next hour's trades to go through the resting price; queue position is ignored.",
        f"Polymarket bid/ask are approximated as last price -/+ {POLY_HALF_SPREAD}; its results are approximate.",
        "Kalshi quotes are hourly candle closes; real fills can be worse for size.",
    ]

    out = backtest_dir()
    out.mkdir(parents=True, exist_ok=True)
    df.to_csv(out / "samples.csv.gz", index=False, compression="gzip")
    (out / "report.json").write_text(json.dumps(report, indent=1, default=_json))
    (out / "stacking.json").write_text(json.dumps({"models": stacking, "maker_margin": best_margin}, indent=1))
    (out / "evidence.json").write_text(json.dumps(evidence, default=_json))
    return report


def load_stacking() -> dict:
    try:
        return json.loads((backtest_dir() / "stacking.json").read_text())
    except (OSError, ValueError):
        return {}


def load_evidence() -> list[dict]:
    try:
        return json.loads((backtest_dir() / "evidence.json").read_text())
    except (OSError, ValueError):
        return []


def load_report() -> dict:
    try:
        return json.loads((backtest_dir() / "report.json").read_text())
    except (OSError, ValueError):
        return {}


def find_evidence(evidence: list[dict], venue: str, mode: str, hour: float | None, price: float, edge: float) -> dict | None:
    """The backtest bucket matching a live idea (checkpoint hour at or before `hour`)."""
    def bucket(value, edges):
        for lo, hi in zip(edges, edges[1:]):
            if lo <= value <= hi:
                return lo, hi
        return None

    pb, eb = bucket(price, PRICE_BUCKETS), bucket(edge, EDGE_BUCKETS)
    if pb is None or eb is None:
        return None
    candidates = [e for e in evidence if e["venue"] == venue and e["mode"] == mode and _in(e["price_bucket"], pb) and _in(e["edge_bucket"], eb)]
    if hour is not None:
        earlier = [e for e in candidates if e["hour"] <= hour]
        candidates = earlier or candidates
    return max(candidates, key=lambda e: (e["hour"], e["trades"])) if candidates else None


def _in(label: str, bounds: tuple[float, float]) -> bool:
    try:
        lo, hi = (float(x) for x in label.strip("([]").split(","))
    except ValueError:
        return False
    return abs(hi - bounds[1]) < 1e-6 and (abs(lo - bounds[0]) < 1e-6 or lo < bounds[0] + 1e-6)


def _log_loss(y, p) -> float:
    p = np.clip(np.asarray(p, dtype=float), CLIP, 1 - CLIP)
    return round(float(-np.mean(y * np.log(p) + (1 - y) * np.log(1 - p))), 5)


def _brier(y, p) -> float:
    return round(float(np.mean((np.asarray(p, dtype=float) - y) ** 2)), 5)


def _time(value) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def _json(value):
    if isinstance(value, (np.integer,)):
        return int(value)
    if isinstance(value, (np.floating,)):
        return float(value)
    return str(value)
