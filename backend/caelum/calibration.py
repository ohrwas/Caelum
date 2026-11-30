"""Measure how good the forecasts have really been at each station, then fit the model.

For every station Caelum downloads about 400 days of:
- the official daily highs and lows (NWS climate reports, via IEM): the truth;
- what nine models forecast for those days, both on the day and one day ahead
  (Open-Meteo previous-runs archive);
- every hourly and special weather report (IEM ASOS archive).

From that it fits each model's lean and skill, keeps the blend's real errors,
and measures how far the official extreme beats the hourly reports.

It then runs an honest walk-forward backtest over the last 90 days: each test
day is predicted using only data from before that day, against Kalshi-style
brackets, and scored. The "confident calls" number answers the question that
matters for a 95% claim: of all the times the model said 95% or more, how
often was it right?
"""

import json
import math
import os
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

from caelum.climate import climate_day_of, climate_day_window, utc_now
from caelum.model import (
    Blend,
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
CHECK_HOURS = (1, 4, 7, 10, 13, 16, 19, 22)  # local standard time, for same-day backtests
MAX_AGE_HOURS = 72
EARLY_HOUR = 10  # before 10 AM local standard time, same-day calls use the day-ahead error model
CONFIDENT = 0.95
SCHEMA = 5

Row = tuple[date, int, dict[str, float]]  # (day, official value, {model: forecast})


def caelum_home() -> Path:
    return Path(os.environ.get("CAELUM_HOME") or Path.home() / ".caelum")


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

    def age_hours(self, now: datetime | None = None) -> float:
        built = datetime.fromisoformat(self.built_at)
        return ((now or utc_now()) - built).total_seconds() / 3600

    def confident_rate(self, mode: str, local_hour: float | None = None) -> tuple[float | None, int]:
        """Measured hit rate of >=95% calls for 'next_day', 'same_day' or 'intraday'.

        For intraday calls it uses the backtest checkpoint at or just before the current
        local standard-time hour, so a 1 AM call is judged by how 1 AM calls did.
        """
        block = self.evaluation.get(mode, {})
        if mode == "intraday" and local_hour is not None:
            earlier = [h for h in CHECK_HOURS if h <= local_hour]
            if not earlier:
                block = self.evaluation.get("same_day", {})
            else:
                block = self.evaluation.get("intraday_by_hour", {}).get(str(max(earlier)), {})
        conf = block.get("confident", {})
        return conf.get("rate"), conf.get("n", 0)

    def to_dict(self) -> dict:
        return {
            "schema": SCHEMA,
            "station": self.station,
            "kind": self.kind,
            "built_at": self.built_at,
            "leads": {str(k): v.to_dict() for k, v in self.leads.items()},
            "peak_excess": {str(k): round(v, 4) for k, v in self.peak_excess.items()},
            "evaluation": self.evaluation,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "StationCalibration":
        return cls(
            data["station"], data["kind"], data["built_at"],
            {int(k): LeadFit.from_dict(v) for k, v in data["leads"].items()},
            {int(k): v for k, v in data["peak_excess"].items()},
            data.get("evaluation", {}),
        )


class CalibrationStore:
    def __init__(self, root: Path | None = None) -> None:
        self.root = (root or caelum_home()) / "calibration"

    def path(self, code: str) -> Path:
        return self.root / f"{code}.json"

    def load(self, code: str, kind: str) -> StationCalibration | None:
        path = self.path(code)
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text())
            if data.get("schema") != SCHEMA:
                return None
            return StationCalibration.from_dict(data[kind])
        except (KeyError, ValueError, TypeError):
            return None

    def save(self, code: str, calibrations: dict[str, StationCalibration]) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        payload = {"schema": SCHEMA, **{kind: cal.to_dict() for kind, cal in calibrations.items()}}
        tmp = self.path(code).with_suffix(".tmp")
        tmp.write_text(json.dumps(payload))
        tmp.replace(self.path(code))


def calibrate_station(station: Station, om: OpenMeteo, obs: Observations, history_days: int = HISTORY_DAYS) -> dict[str, StationCalibration]:
    """Download history for one station and fit + backtest both the high and the low model."""
    end = climate_day_of(station.tz, utc_now()) - timedelta(days=1)
    start = end - timedelta(days=history_days)

    truth: dict[date, tuple[int | None, int | None]] = {}
    for year in range(start.year, end.year + 1):
        for day, report in obs.climate_reports(station, year).items():
            if start <= day <= end:
                truth[day] = (report.high, report.low)

    runs = om.previous_runs(station, start, end)
    grouped = {lead: {m: _group_by_day(s, station.tz) for m, s in models.items()} for lead, models in runs.items()}
    reports = _group_by_day(obs.report_history(station, start, end + timedelta(days=1)), station.tz)

    out = {}
    for kind_index, kind in enumerate(("high", "low")):
        day_truth = {d: v[kind_index] for d, v in truth.items() if v[kind_index] is not None}
        rows = {lead: _rows(grouped[lead], day_truth, kind) for lead in grouped}
        leads = {lead: fit_lead(rows[lead]) for lead in rows if len(rows[lead]) >= 30}
        excess = _peak_differences(day_truth, reports, kind)
        evaluation = evaluate(station, kind, rows, grouped, reports, day_truth)
        out[kind] = StationCalibration(
            station=station.code,
            kind=kind,
            built_at=utc_now().isoformat(),
            leads=leads,
            peak_excess=peak_excess_pmf(list(excess.values())),
            evaluation=evaluation,
        )
    return out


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
        num = den = 0.0
        for day, truth, fc in rows:
            if m in fc:
                w = 0.5 ** ((last_day - day).days / 30)  # recent days count more: leans drift with the season
                num += w * (truth - fc[m])
                den += w
        biases[m] = num / den if den else 0.0

    recent = rows[-120:]
    weights: dict[str, float] = {}
    mae_models: dict[str, float] = {}
    for m in models:
        errs = [truth - (fc[m] + biases[m]) for _, truth, fc in recent if m in fc]
        raw = [abs(truth - fc[m]) for _, truth, fc in recent if m in fc]
        if errs:
            mse = sum(e * e for e in errs) / len(errs)
            weights[m] = 1 / max(mse, 0.25)
            mae_models[m] = sum(raw) / len(raw)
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
    fill = sorted(known)[len(known) // 2] if known else 1.0
    spreads = [s if s is not None else fill for s in spreads]
    error = ErrorModel.fit(residuals, spreads) if len(residuals) >= 20 else ErrorModel.fit(residuals or [0.0], spreads or [1.0])
    return LeadFit(blend, error, len(residuals), sum(abs_recent) / len(abs_recent) if abs_recent else None, mae_models)


def kalshi_like_brackets(center: int) -> list[tuple[int | None, int | None]]:
    """Six brackets shaped like Kalshi's: two open tails and four 2°F bins around the forecast."""
    return [(None, center - 4), (center - 3, center - 2), (center - 1, center), (center + 1, center + 2), (center + 3, center + 4), (center + 5, None)]


class Score:
    """Brier score, reliability table and confident-call hit rate for yes/no probabilities."""

    def __init__(self) -> None:
        self.n = 0
        self.brier = 0.0
        self.conf_n = 0
        self.conf_hits = 0
        self.bins = [[0, 0.0, 0] for _ in range(10)]  # count, sum of p, yes outcomes
        self.abs_errors: list[float] = []

    def add(self, p: float, outcome: bool) -> None:
        self.n += 1
        self.brier += (p - outcome) ** 2
        b = self.bins[min(9, int(p * 10))]
        b[0] += 1
        b[1] += p
        b[2] += int(outcome)
        side_p = max(p, 1 - p)
        if side_p >= CONFIDENT:
            self.conf_n += 1
            self.conf_hits += int(outcome == (p >= 0.5))

    def to_dict(self) -> dict:
        return {
            "n_brackets": self.n,
            "samples": len(self.abs_errors),
            "brier": _r(self.brier / self.n, 4) if self.n else None,
            "mae_f": _r(sum(self.abs_errors) / len(self.abs_errors)) if self.abs_errors else None,
            "confident": {
                "threshold": CONFIDENT,
                "n": self.conf_n,
                "hits": self.conf_hits,
                "rate": _r(self.conf_hits / self.conf_n, 4) if self.conf_n else None,
            },
            "reliability": [
                {"predicted": _r(b[1] / b[0], 3), "observed": _r(b[2] / b[0], 3), "n": b[0]}
                for b in self.bins if b[0]
            ],
        }


def evaluate(station: Station, kind: str, rows: dict[int, list[Row]], hourly: dict[int, dict[str, dict]], reports: dict, truth: dict[date, int]) -> dict:
    """Walk-forward backtest: every test day is predicted from data before it only."""
    test_days = sorted(truth)[-TEST_DAYS:]
    if not test_days:
        return {}
    out: dict = {"test_from": test_days[0].isoformat(), "test_to": test_days[-1].isoformat()}
    fits: dict[int, dict[date, LeadFit]] = {}

    for lead, mode in ((1, "next_day"), (0, "same_day")):
        by_day = {d: fc for d, _, fc in rows.get(lead, [])}
        score = Score()
        fits[lead] = {}
        current: LeadFit | None = None
        for i, day in enumerate(test_days):
            if current is None or i % 7 == 0:  # refit weekly
                train = [r for r in rows.get(lead, []) if day - timedelta(days=TRAIN_DAYS) <= r[0] < day]
                current = fit_lead(train) if len(train) >= 60 else None
            if current is None or day not in by_day:
                continue
            fits[lead][day] = current
            value, spread, used = current.blend.combine(by_day[day])
            if value is None or used < 3:
                continue
            dist = forecast_distribution(value, current.error, spread)
            score.abs_errors.append(abs(truth[day] - value))
            _score_brackets(score, dist, round(value), truth[day])
        out[mode] = score.to_dict()

    # Same-day backtest with observations: what did the model know at 1am, 4am, ... 10pm?
    before = [d for d in sorted(truth) if d < test_days[0]]
    pmf = peak_excess_pmf(list(_peak_differences({d: truth[d] for d in before}, reports, kind).values()))
    intraday = Score()
    by_hour = {h: Score() for h in CHECK_HOURS}
    for day in test_days:
        day_reports = reports.get(day, [])
        if len(day_reports) < 18:
            continue
        start, end = climate_day_window(station.tz, day)
        for hour in CHECK_HOURS:
            # Overnight, the forecast for the afternoon is still 10+ hours old, so judge it
            # with the day-ahead fit and day-ahead archived forecasts (conservative).
            lead = 1 if hour < EARLY_HOUR else 0
            fit = fits.get(lead, {}).get(day)
            if fit is None:
                continue
            series = {m: g.get(day, []) + g.get(day + timedelta(days=1), [])[:2] for m, g in hourly.get(lead, {}).items()}
            daily_fc = {m: _extreme([v for t, v in s if start <= t < end], kind) for m, s in series.items() if len(s) >= 20}
            value, spread, used = fit.blend.combine(daily_fc)
            if value is None or used < 3:
                continue
            cut = start + timedelta(hours=hour)
            seen = [f for t, f in day_reports if t < cut]
            if not seen:
                continue
            observed = _extreme(seen, kind)
            latest = max(((t, f) for t, f in day_reports if t < cut), key=lambda item: item[0])
            remaining = rest_of_day_extreme(fit.blend.combine_series(series), latest, cut, end, kind)
            dist = conditioned_distribution(kind, observed, pmf, remaining, fit.error, spread, remaining_scale((end - cut).total_seconds() / 3600))
            for s in (intraday, by_hour[hour]):
                _score_brackets(s, dist, round(value), truth[day])
                s.abs_errors.append(abs(truth[day] - dist.mean))
    out["intraday"] = intraday.to_dict()
    out["intraday_by_hour"] = {str(h): s.to_dict() for h, s in by_hour.items()}
    return out


def _score_brackets(score: Score, dist, center: int, truth: int) -> None:
    for low, high in kalshi_like_brackets(center):
        p = dist.prob_range(low, high)
        hit = (low is None or truth >= low) and (high is None or truth <= high)
        score.add(p, hit)


def _rows(grouped: dict[str, dict[date, list]], truth: dict[date, int], kind: str) -> list[Row]:
    rows = []
    for day, value in sorted(truth.items()):
        fc = {}
        for model, by_day in grouped.items():
            hours = by_day.get(day, [])
            if len(hours) >= 20:
                fc[model] = _extreme([v for _, v in hours], kind)
        if len(fc) >= 3:
            rows.append((day, value, fc))
    return rows


def _peak_differences(truth: dict[date, int], reports: dict[date, list], kind: str) -> dict[date, int]:
    """How far the official extreme beat the most extreme hourly/special report, per day."""
    out = {}
    for day, value in truth.items():
        temps = [f for _, f in reports.get(day, [])]
        if len(temps) < 18:
            continue
        out[day] = value - max(temps) if kind == "high" else min(temps) - value
    return out


def _group_by_day(series: list, tz: str) -> dict[date, list]:
    out: dict[date, list] = {}
    for moment, value in series:
        out.setdefault(climate_day_of(tz, moment), []).append((moment, value))
    return out


def _extreme(values: list[float], kind: str) -> float:
    return max(values) if kind == "high" else min(values)


def _r(value, digits: int = 3):
    return None if value is None or (isinstance(value, float) and math.isnan(value)) else round(value, digits)


__all__ = ["CalibrationStore", "StationCalibration", "LeadFit", "calibrate_station", "fit_lead", "kalshi_like_brackets", "Score", "caelum_home"]
