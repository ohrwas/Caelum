"""Measure how good the forecasts have really been at each station, fit the model, and
replay history.

For every target (a station plus a settlement rule: NWS climate report on standard-time
days, or routine METAR reports on local days, in °F or °C) Caelum downloads ~400 days of:
- the settled values (IEM climate reports, or the max/min of archived routine METARs);
- what nine models forecast for those days, the same day and one day ahead
  (Open-Meteo previous-runs archive);
- every archived METAR report (IEM).

It fits each model's lean and skill and keeps the blend's real errors. Then it REPLAYS
the last 90 days walk-forward: at fixed checkpoints (the evening before, and every three
hours on the day) it rebuilds exactly the distribution the live engine would have built
from data available at that moment. Those replayed distributions are scored against the
settled value here, and traded against real historical prices in `pricebacktest`.
"""

import json
import math
import os
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

import numpy as np

from caelum.climate import convert_f, day_of, day_window, in_unit, utc_now
from caelum.markets import Spec
from caelum.model import (
    Blend,
    Distribution,
    ErrorModel,
    conditioned_distribution,
    forecast_distribution,
    peak_excess_pmf,
    remaining_scale,
    rest_of_day_extreme,
)
from caelum.sources.observations import Observations
from caelum.sources.openmeteo import OpenMeteo
from caelum.stations import Station

HISTORY_DAYS = 400
TRAIN_DAYS = 365
TEST_DAYS = 90
CHECK_HOURS = (1, 4, 7, 10, 13, 16, 19, 22)  # hours into the settlement day
EVE_HOURS = (10, 16, 22)  # hours into the day BEFORE the settlement day
# No look-ahead: a forecast archived "N days before" the valid hour was issued at least
# N*24 h earlier. Settlement-day checkpoints use lead 1 (issued before the day began for
# every remaining hour); evening-before checkpoints use lead 2.
INTRADAY_LEAD = 1
EVE_LEAD = 2
MAX_AGE_HOURS = 72
CONFIDENT = 0.95
SCHEMA = 7

Row = tuple[date, int, dict[str, float]]  # (day, settled value, {model: forecast})


def caelum_home() -> Path:
    return Path(os.environ.get("CAELUM_HOME") or Path.home() / ".caelum")


@dataclass(frozen=True)
class Target:
    station: Station
    spec: Spec

    @property
    def key(self) -> str:
        return f"{self.spec.id}/{self.station.code}"


@dataclass
class LeadFit:
    blend: Blend
    error: ErrorModel
    n_days: int
    mae_blend: float | None
    mae_models: dict[str, float]

    def to_dict(self) -> dict:
        return {
            "weights": {m: round(w, 4) for m, w in self.blend.weights.items()},
            "biases": {m: round(b, 3) for m, b in self.blend.biases.items()},
            "error": self.error.to_dict(),
            "n_days": self.n_days,
            "mae_blend": _r(self.mae_blend),
            "mae_models": {m: _r(v) for m, v in self.mae_models.items()},
        }

    @classmethod
    def from_dict(cls, data: dict) -> "LeadFit":
        return cls(Blend(data["weights"], data["biases"]), ErrorModel.from_dict(data["error"]), data["n_days"], data["mae_blend"], data["mae_models"])


@dataclass
class StationCalibration:
    station: str
    kind: str
    built_at: str
    leads: dict[int, LeadFit]
    peak_excess: dict[int, float]
    evaluation: dict
    truth: dict[str, int] | None = None  # ISO day -> settled value, for cross-market checks

    def age_hours(self, now: datetime | None = None) -> float:
        return ((now or utc_now()) - datetime.fromisoformat(self.built_at)).total_seconds() / 3600

    def confident_rate(self, mode: str, hour: float | None = None) -> tuple[float | None, int]:
        """Measured hit rate of >=95% calls for 'next_day' or 'intraday', at the checkpoint
        at or just before `hour` (hours into the relevant day)."""
        block = self.evaluation.get(mode, {})
        by_hour = self.evaluation.get(f"{mode}_by_hour", {})
        if hour is not None and by_hour:
            hours = EVE_HOURS if mode == "next_day" else CHECK_HOURS
            earlier = [h for h in hours if h <= hour]
            if earlier:
                block = by_hour.get(str(max(earlier)), block)
            elif mode == "intraday":
                block = self.evaluation.get("next_day", {})
        conf = block.get("confident", {})
        return conf.get("rate"), conf.get("n", 0)

    def to_dict(self) -> dict:
        return {
            "station": self.station, "kind": self.kind, "built_at": self.built_at,
            "leads": {str(k): v.to_dict() for k, v in self.leads.items()},
            "peak_excess": {str(k): round(v, 4) for k, v in self.peak_excess.items()},
            "evaluation": self.evaluation,
            "truth": self.truth or {},
        }

    @classmethod
    def from_dict(cls, data: dict) -> "StationCalibration":
        return cls(
            data["station"], data["kind"], data["built_at"],
            {int(k): LeadFit.from_dict(v) for k, v in data["leads"].items()},
            {int(k): v for k, v in data["peak_excess"].items()},
            data.get("evaluation", {}),
            data.get("truth") or {},
        )


class CalibrationStore:
    """One JSON file per target with both kinds, plus a separate replay file used by backtests."""

    def __init__(self, root: Path | None = None) -> None:
        self.root = (root or caelum_home()) / "calibration"
        self._memo: dict[str, tuple[float, dict]] = {}

    def path(self, key: str, replay: bool = False) -> Path:
        return self.root / f"{key}{'.replay' if replay else ''}.json"

    def _read(self, key: str) -> dict | None:
        path = self.path(key)
        try:
            mtime = path.stat().st_mtime
        except OSError:
            return None
        memo = self._memo.get(key)
        if memo and memo[0] == mtime:
            return memo[1]
        try:
            data = json.loads(path.read_text())
        except ValueError:
            return None
        if data.get("schema") != SCHEMA:
            return None
        self._memo[key] = (mtime, data)
        return data

    def load(self, key: str, kind: str) -> StationCalibration | None:
        data = self._read(key)
        try:
            return StationCalibration.from_dict(data[kind]) if data and kind in data else None
        except (KeyError, TypeError, ValueError):
            return None

    def fresh(self, key: str) -> bool:
        data = self._read(key)
        if not data:
            return False
        built = next((v["built_at"] for v in data.values() if isinstance(v, dict) and "built_at" in v), None)
        return built is not None and (utc_now() - datetime.fromisoformat(built)).total_seconds() / 3600 < MAX_AGE_HOURS

    def replay(self, key: str, kind: str) -> list[dict]:
        try:
            return json.loads(self.path(key, replay=True).read_text()).get(kind, [])
        except (OSError, ValueError):
            return []

    def keys(self) -> list[str]:
        if not self.root.exists():
            return []
        return sorted(str(p.relative_to(self.root))[:-5] for p in self.root.rglob("*.json") if not p.name.endswith(".replay.json"))

    def save(self, key: str, calibrations: dict[str, StationCalibration], replays: dict[str, list[dict]]) -> None:
        path = self.path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        for target_path, payload in (
            (path, {"schema": SCHEMA, **{k: c.to_dict() for k, c in calibrations.items()}}),
            (self.path(key, replay=True), {"schema": SCHEMA, **replays}),
        ):
            tmp = target_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, separators=(",", ":")))
            tmp.replace(target_path)


# ---------------------------------------------------------------------------------- building


def calibrate_target(target: Target, om: OpenMeteo, obs: Observations, history_days: int = HISTORY_DAYS) -> tuple[dict[str, StationCalibration], dict[str, list[dict]]]:
    """Download history for one target, then fit + replay both the high and the low model."""
    station, spec = target.station, target.spec
    end = day_of(station.tz, utc_now(), spec.basis) - timedelta(days=1)
    start = end - timedelta(days=history_days)

    archive = obs.report_history(station, start - timedelta(days=1), end + timedelta(days=1))
    reports = _group_by_day(
        [(t, in_unit(c, spec.unit), routine) for t, c, routine in archive if routine or spec.truth == "cli"],
        station.tz, spec.basis,
    )
    truth: dict[date, tuple[int | None, int | None]] = {}
    if spec.truth == "cli":
        for year in range(start.year, end.year + 1):
            for day, report in obs.climate_reports(station, year).items():
                if start <= day <= end:
                    truth[day] = (report.high, report.low)
    else:  # the venue's own rule: extreme of routine reports on the local date
        for day, items in reports.items():
            temps = [v for _, v, _ in items]
            if start <= day <= end and len(temps) >= 18:
                truth[day] = (max(temps), min(temps))

    runs = om.previous_runs(station, start - timedelta(days=1), end + timedelta(days=1))
    grouped = {
        lead: {m: _group_by_day([(t, convert_f(v, spec.unit)) for t, v in s], station.tz, spec.basis) for m, s in models.items()}
        for lead, models in runs.items()
    }

    calibrations, replays = {}, {}
    for index, kind in enumerate(("high", "low")):
        day_truth = {d: v[index] for d, v in truth.items() if v[index] is not None}
        if len(day_truth) < 60:
            continue
        rows = {lead: _rows(grouped[lead], day_truth, kind) for lead in grouped}
        leads = {lead: fit_lead(rows[lead]) for lead in rows if len(rows[lead]) >= 30}
        if spec.truth == "cli":
            pmf = peak_excess_pmf(list(_peak_differences(day_truth, reports, kind).values()))
        else:
            pmf = {0: 1.0}  # the settled value IS the extreme routine report
        records = replay(target, kind, rows, grouped, reports, day_truth)
        calibrations[kind] = StationCalibration(
            station=station.code, kind=kind, built_at=utc_now().isoformat(),
            leads=leads, peak_excess=pmf,
            evaluation=evaluate(records, day_truth, spec),
            truth={d.isoformat(): v for d, v in sorted(day_truth.items())},
        )
        replays[kind] = records
    if not calibrations:
        raise ValueError(f"not enough settled history for {target.key}")
    return calibrations, replays


def fit_lead(rows: list[Row]) -> LeadFit:
    """Fit model leans (biases), skill weights and the blend's error distribution."""
    rows = sorted(rows)[-TRAIN_DAYS:]
    if not rows:
        raise ValueError("no rows to fit")
    last_day = rows[-1][0]
    models = sorted({m for _, _, fc in rows for m in fc})
    models = [m for m in models if sum(1 for _, _, fc in rows if m in fc) >= 0.5 * len(rows)]

    biases: dict[str, float] = {}
    for m in models:
        pairs = [(0.5 ** ((last_day - day).days / 30), truth - fc[m]) for day, truth, fc in rows if m in fc]
        weights, errors = np.array([p[0] for p in pairs]), np.array([p[1] for p in pairs])
        biases[m] = float(np.average(errors, weights=weights))  # recent days count more: leans drift with the season

    recent = rows[-120:]
    weights: dict[str, float] = {}
    mae_models: dict[str, float] = {}
    for m in models:
        errs = np.array([truth - (fc[m] + biases[m]) for _, truth, fc in recent if m in fc])
        raw = np.array([abs(truth - fc[m]) for _, truth, fc in recent if m in fc])
        if errs.size:
            weights[m] = 1 / max(float(np.mean(errs ** 2)), 0.25)
            mae_models[m] = float(raw.mean())
    total = sum(weights.values()) or 1.0
    blend = Blend({m: w / total for m, w in weights.items()}, {m: biases[m] for m in weights})

    residuals, spreads, abs_recent = [], [], []
    recent_days = {d for d, _, _ in recent}
    for day, truth, fc in rows:
        value, spread, used = blend.combine(fc)
        if value is None or used < 3:
            continue
        residuals.append(truth - value)
        spreads.append(spread)
        if day in recent_days:
            abs_recent.append(abs(truth - value))
    known = [s for s in spreads if s is not None]
    fill = float(np.median(known)) if known else 1.0
    spreads = [s if s is not None else fill for s in spreads]
    error = ErrorModel.fit(residuals or [0.0], spreads or [1.0])
    return LeadFit(blend, error, len(residuals), float(np.mean(abs_recent)) if abs_recent else None, mae_models)


# ---------------------------------------------------------------------------------- replay


def replay(target: Target, kind: str, rows: dict[int, list[Row]], hourly: dict[int, dict[str, dict]], reports: dict, truth: dict[date, int]) -> list[dict]:
    """Rebuild, for each of the last TEST_DAYS days, the distribution the live engine would
    have produced at each checkpoint, using only data available before that day."""
    station, spec = target.station, target.spec
    test_days = sorted(truth)[-TEST_DAYS:]
    if not test_days:
        return []
    fits: dict[int, dict[date, LeadFit]] = {INTRADAY_LEAD: {}, EVE_LEAD: {}}
    for lead in fits:
        current = None
        for i, day in enumerate(test_days):
            if current is None or i % 7 == 0:  # refit weekly, on data before the day only
                train = [r for r in rows.get(lead, []) if day - timedelta(days=TRAIN_DAYS) <= r[0] < day]
                current = fit_lead(train) if len(train) >= 60 else None
            if current is not None:
                fits[lead][day] = current

    before = [d for d in sorted(truth) if d < test_days[0]]
    pmf = peak_excess_pmf(list(_peak_differences({d: truth[d] for d in before}, reports, kind).values())) if spec.truth == "cli" else {0: 1.0}
    records: list[dict] = []
    for day in test_days:
        start, end = day_window(station.tz, day, spec.basis)
        prev_start, _ = day_window(station.tz, day - timedelta(days=1), spec.basis)

        # The evening before: forecasts issued at least two days ahead (never after the checkpoint).
        fit_eve = fits[EVE_LEAD].get(day)
        series_eve = _day_series(hourly.get(EVE_LEAD, {}), day)
        if fit_eve is not None:
            value, spread, used = fit_eve.blend.combine(_daily(series_eve, start, end, kind))
            if value is not None and used >= 3:
                dist = forecast_distribution(value, fit_eve.error, spread)
                for hour in EVE_HOURS:
                    records.append(_record(day, prev_start + timedelta(hours=hour), "next_day", hour, value, dist))

        # The settlement day: observations so far + rest-of-day nowcast.
        day_reports = [(t, v) for t, v, routine in reports.get(day, []) if routine or spec.truth == "cli"]
        if len(day_reports) < 18:
            continue
        fit = fits[INTRADAY_LEAD].get(day)
        series = _day_series(hourly.get(INTRADAY_LEAD, {}), day)
        if fit is None:
            continue
        for hour in CHECK_HOURS:
            value, spread, used = fit.blend.combine(_daily(series, start, end, kind))
            if value is None or used < 3:
                continue
            cut = start + timedelta(hours=hour)
            seen = [(t, v) for t, v in day_reports if t < cut]
            if not seen:
                continue
            observed = max(v for _, v in seen) if kind == "high" else min(v for _, v in seen)
            latest = max(seen, key=lambda item: item[0])
            remaining = rest_of_day_extreme(fit.blend.combine_series(series), latest, cut, end, kind)
            dist = conditioned_distribution(kind, observed, pmf, remaining, fit.error, spread, remaining_scale((end - cut).total_seconds() / 3600))
            records.append(_record(day, cut, "intraday", hour, value, dist))
    return records


def record_distribution(record: dict) -> Distribution:
    probs = np.asarray(record["p"], dtype=float)
    return Distribution(np.arange(record["lo"], record["lo"] + len(probs)), probs / probs.sum())


def _record(day: date, moment: datetime, mode: str, hour: int, center: float, dist: Distribution) -> dict:
    keep = dist.probs > 1e-5
    values, probs = dist.values[keep], dist.probs[keep]
    lo, hi = int(values.min()), int(values.max())
    dense = np.zeros(hi - lo + 1)
    dense[values - lo] = probs
    return {"day": day.isoformat(), "t": int(moment.timestamp()), "mode": mode, "hour": hour,
            "center": round(center, 2), "lo": lo, "p": [round(float(p), 5) for p in dense]}


# ---------------------------------------------------------------------------------- scoring


def bracket_template(spec: Spec) -> tuple[int, int]:
    """(bin width, number of inner bins) matching each venue's usual layout."""
    if spec.truth == "cli":
        return 2, 4
    return (2, 9) if spec.unit == "F" else (1, 9)


def synthetic_brackets(center: int, spec: Spec) -> list[tuple[int | None, int | None]]:
    """Venue-shaped brackets around the forecast: open tails plus inner bins."""
    width, inner = bracket_template(spec)
    first = center - (inner * width) // 2 + (1 if width == 2 else 0)
    bins = [(first + i * width, first + i * width + width - 1) for i in range(inner)]
    return [(None, first - 1)] + bins + [(bins[-1][1] + 1, None)]


def kalshi_like_brackets(center: int) -> list[tuple[int | None, int | None]]:
    return synthetic_brackets(center, Spec("cli", "lst", "F"))


class Score:
    """Brier score, reliability table and confident-call hit rate for yes/no probabilities."""

    def __init__(self) -> None:
        self.n = 0
        self.brier = 0.0
        self.conf_n = 0
        self.conf_hits = 0
        self.bins = [[0, 0.0, 0] for _ in range(10)]
        self.abs_errors: list[float] = []

    def add(self, p: float, outcome: bool) -> None:
        self.n += 1
        self.brier += (p - outcome) ** 2
        b = self.bins[min(9, int(p * 10))]
        b[0] += 1
        b[1] += p
        b[2] += int(outcome)
        if max(p, 1 - p) >= CONFIDENT:
            self.conf_n += 1
            self.conf_hits += int(outcome == (p >= 0.5))

    def to_dict(self) -> dict:
        return {
            "n_brackets": self.n,
            "samples": len(self.abs_errors),
            "brier": _r(self.brier / self.n, 4) if self.n else None,
            "mae": _r(float(np.mean(self.abs_errors))) if self.abs_errors else None,
            "confident": {"threshold": CONFIDENT, "n": self.conf_n, "hits": self.conf_hits,
                          "rate": _r(self.conf_hits / self.conf_n, 4) if self.conf_n else None},
            "reliability": [{"predicted": _r(b[1] / b[0], 3), "observed": _r(b[2] / b[0], 3), "n": b[0]} for b in self.bins if b[0]],
        }


def evaluate(records: list[dict], truth: dict[date, int], spec: Spec) -> dict:
    """Score replayed distributions against settled values on venue-shaped brackets."""
    if not records:
        return {}
    scores: dict[str, Score] = {}
    for record in records:
        day = date.fromisoformat(record["day"])
        dist = record_distribution(record)
        actual = truth[day]
        for key in (record["mode"], f"{record['mode']}_by_hour:{record['hour']}"):
            score = scores.setdefault(key, Score())
            for low, high in synthetic_brackets(round(record["center"]), spec):
                score.add(dist.prob_range(low, high), (low is None or actual >= low) and (high is None or actual <= high))
            score.abs_errors.append(abs(actual - dist.mean))
    out: dict = {"test_from": records[0]["day"], "test_to": records[-1]["day"]}
    for key, score in scores.items():
        if ":" in key:
            mode, hour = key.split(":")
            out.setdefault(mode, {})[hour] = score.to_dict()
        else:
            out[key] = score.to_dict()
    return out


# ---------------------------------------------------------------------------------- helpers


def _day_series(grouped: dict[str, dict], day: date) -> dict[str, list]:
    """Each model's hourly series for a day, padded into the next day so it reaches the end."""
    return {m: g.get(day, []) + g.get(day + timedelta(days=1), [])[:2] for m, g in grouped.items()}


def _daily(series: dict[str, list], start: datetime, end: datetime, kind: str) -> dict[str, float]:
    out = {}
    for model, points in series.items():
        values = [v for t, v in points if start <= t < end]
        if len(values) >= 20:
            out[model] = max(values) if kind == "high" else min(values)
    return out


def _rows(grouped: dict[str, dict[date, list]], truth: dict[date, int], kind: str) -> list[Row]:
    rows = []
    for day, value in sorted(truth.items()):
        fc = {}
        for model, by_day in grouped.items():
            hours = by_day.get(day, [])
            if len(hours) >= 20:
                values = [v for _, v in hours]
                fc[model] = max(values) if kind == "high" else min(values)
        if len(fc) >= 3:
            rows.append((day, value, fc))
    return rows


def _peak_differences(truth: dict[date, int], reports: dict[date, list], kind: str) -> dict[date, int]:
    """How far the official extreme beat the most extreme report, per day."""
    out = {}
    for day, value in truth.items():
        temps = [item[1] for item in reports.get(day, [])]
        if len(temps) >= 18:
            out[day] = value - max(temps) if kind == "high" else min(temps) - value
    return out


def _group_by_day(items: list, tz: str, basis: str) -> dict[date, list]:
    out: dict[date, list] = {}
    for item in items:
        out.setdefault(day_of(tz, item[0], basis), []).append(item)
    return out


def _r(value, digits: int = 3):
    return None if value is None or (isinstance(value, float) and math.isnan(value)) else round(value, digits)
