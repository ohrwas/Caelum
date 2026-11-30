"""Turn forecasts and observations into a probability for every whole-degree outcome.

The idea, from first principles:

1. Nine weather models each predict the day's high (or low). Each model leans
   a little warm or cold at each station, so we subtract its measured lean
   (bias) and average the corrected forecasts, giving better models more weight.
2. That blend is still wrong by some amount. We keep the real errors it made at
   this station over the past year and assume today's error looks like one of
   them. No bell-curve shape is assumed; a small smoothing kernel and a thin
   wide "tail" keep rare outcomes from getting a probability of exactly zero.
3. When models disagree with each other more than usual, the day is harder to
   forecast, so the errors are stretched; when they agree, they are shrunk.
4. On the settlement day, observations so far set hard limits. The final high
   is the larger of what has been seen (plus the small amount by which the
   official reading usually beats the hourly reports) and whatever the rest of
   the day brings. The low works the same way in reverse.

Settlement values are whole degrees Fahrenheit, so the distribution is over
integers: P(final = v) = P(v - 0.5 <= continuous value < v + 0.5).
"""

from dataclasses import dataclass

import numpy as np
from scipy.special import ndtr  # standard normal CDF, vectorized
from scipy.stats import norm


@dataclass(frozen=True)
class Distribution:
    values: np.ndarray  # whole degrees, ascending
    probs: np.ndarray  # same length, sums to 1

    def prob_range(self, low: int | None, high: int | None) -> float:
        mask = np.ones_like(self.values, dtype=bool)
        if low is not None:
            mask &= self.values >= low
        if high is not None:
            mask &= self.values <= high
        return float(np.clip(self.probs[mask].sum(), 0.0, 1.0))

    def quantile(self, q: float) -> int:
        index = int(np.searchsorted(np.cumsum(self.probs), q - 1e-12))
        return int(self.values[min(index, len(self.values) - 1)])

    @property
    def mean(self) -> float:
        return float(np.dot(self.values, self.probs))

    @property
    def most_likely(self) -> int:
        return int(self.values[int(np.argmax(self.probs))])

    def summary(self) -> dict:
        top = np.argsort(self.probs)[::-1][:6]
        return {
            "mean_f": round(self.mean, 1),
            "most_likely_f": self.most_likely,
            "p10_f": self.quantile(0.10),
            "p50_f": self.quantile(0.50),
            "p90_f": self.quantile(0.90),
            "top_outcomes": [
                {"value_f": int(self.values[i]), "probability": round(float(self.probs[i]), 4)}
                for i in sorted(top, key=lambda i: self.values[i])
            ],
        }


@dataclass(frozen=True)
class ErrorModel:
    """Past errors of the blend, standardized by how much the models disagreed that day."""

    z_quantiles: tuple[float, ...]  # 101 quantiles of standardized errors
    spread_ref: float  # typical model disagreement (°F)
    kernel_sd: float = 0.6  # smoothing, in °F
    tail_weight: float = 0.03  # share of probability given to a wide safety tail
    tail_mult: float = 3.0  # tail width as a multiple of the error spread

    def stretch(self, spread: float | None) -> float:
        """How much wider than usual today's errors should be (0.75x to 1.75x)."""
        if spread is None or self.spread_ref <= 0:
            return 1.0
        return float(np.clip((self.spread_ref + spread) / (2 * self.spread_ref), 0.75, 1.75))

    def cdf(self, errors, spread: float | None, scale: float = 1.0) -> np.ndarray:
        """P(actual - forecast < e) for each e in `errors`."""
        x = np.atleast_1d(np.asarray(errors, dtype=float))
        residuals = np.asarray(self.z_quantiles) * self.stretch(spread) * scale
        bandwidth = max(0.25, self.kernel_sd * np.sqrt(scale))
        body = ndtr((x[:, None] - residuals[None, :]) / bandwidth).mean(axis=1)
        sd = max(float(residuals.std(ddof=1)) if residuals.size > 1 else 2.0, 1.0)
        tail = ndtr(x / (self.tail_mult * sd))
        return (1 - self.tail_weight) * body + self.tail_weight * tail

    def to_dict(self) -> dict:
        return {"z_quantiles": [round(float(z), 4) for z in self.z_quantiles], "spread_ref": round(self.spread_ref, 4)}

    @classmethod
    def from_dict(cls, data: dict) -> "ErrorModel":
        return cls(tuple(data["z_quantiles"]), float(data["spread_ref"]))

    @classmethod
    def fit(cls, residuals: list[float], spreads: list[float]) -> "ErrorModel":
        ref = max(float(np.median(spreads)) if len(spreads) else 1.0, 0.3)
        stretch = np.clip((ref + np.asarray(spreads, dtype=float)) / (2 * ref), 0.75, 1.75)
        z = np.asarray(residuals, dtype=float) / stretch
        return cls(tuple(float(q) for q in np.quantile(z, np.linspace(0, 1, 101))), ref)


# An honest, wide default for stations that have not been calibrated yet:
# normal-shaped errors with a 2.6°F standard deviation.
DEFAULT_ERROR = ErrorModel(tuple(float(q) for q in 2.6 * norm.ppf(np.clip(np.linspace(0, 1, 101), 0.0015, 0.9985))), 1.5)

# How far the official daily extreme beats the most extreme hourly report (°F),
# used until a station's own history is measured.
DEFAULT_PEAK_EXCESS = {0: 0.55, 1: 0.35, 2: 0.08, 3: 0.02}


@dataclass
class Blend:
    """Bias-corrected, skill-weighted average of the models."""

    weights: dict[str, float]
    biases: dict[str, float]

    def combine(self, forecasts: dict[str, float]) -> tuple[float | None, float | None, int]:
        """(blended value, model disagreement in °F, models used)."""
        models = [m for m, v in forecasts.items() if m in self.weights and v is not None]
        if not models:
            return None, None, 0
        values = np.array([forecasts[m] + self.biases.get(m, 0.0) for m in models])
        weights = np.array([self.weights[m] for m in models])
        spread = float(values.std(ddof=1)) if len(models) >= 3 else None
        return float(np.average(values, weights=weights)), spread, len(models)

    def combine_series(self, series_by_model: dict[str, list]) -> list:
        """Blend hourly series hour by hour (each model shifted by its bias)."""
        by_time: dict = {}
        for model, series in series_by_model.items():
            if model in self.weights:
                for moment, value in series:
                    by_time.setdefault(moment, {})[model] = value
        needed = max(1, len(self.weights) // 3)
        out = []
        for moment in sorted(by_time):
            value, _, used = self.combine(by_time[moment])
            if value is not None and used >= needed:
                out.append((moment, value))
        return out


def forecast_distribution(center: float, error: ErrorModel, spread: float | None, scale: float = 1.0) -> Distribution:
    """Distribution of the final whole-degree value when nothing has been observed yet."""
    values = np.arange(int(np.floor(center)) - 40, int(np.ceil(center)) + 41)
    edges = np.append(values - 0.5, values[-1] + 0.5)
    cdf = error.cdf(edges - center, spread, scale)
    return _normalize(values, np.diff(cdf))


def conditioned_distribution(
    kind: str,
    observed: int | None,
    peak_excess: dict[int, float],
    remaining_center: float | None,
    error: ErrorModel,
    spread: float | None,
    scale: float,
    reported: int | None = None,
) -> Distribution:
    """Settlement-day distribution given what is already known.

    high: final = max(reported, observed + U, rest-of-day max)
    low:  final = min(reported, observed - U, rest-of-day min)

    `reported` is a preliminary official value covering the early part of the day
    (exact, no U needed). `observed` is the extreme of hourly reports not covered by
    it, and U is how far the official value usually beats those reports. The parts
    are treated as independent, so their CDFs multiply.
    """
    anchor = next(v for v in (reported, observed, remaining_center) if v is not None)
    values = np.arange(int(round(anchor)) - 30, int(round(anchor)) + 31)
    steps = np.array(sorted(peak_excess))
    weights = np.array([peak_excess[k] for k in steps])

    if kind == "high":
        known = 1.0 if reported is None else (values >= reported).astype(float)
        seen = 1.0 if observed is None else ((observed + steps)[None, :] <= values[:, None]) @ weights  # P(obs + U <= v)
        rest = 1.0 if remaining_center is None else error.cdf(values + 0.5 - remaining_center, spread, scale)
        cdf = known * seen * rest * np.ones_like(values, dtype=float)
        return _normalize(values, np.diff(np.concatenate([[0.0], cdf])))

    known = 1.0 if reported is None else (values <= reported).astype(float)
    seen = 1.0 if observed is None else ((observed - steps)[None, :] >= values[:, None]) @ weights  # P(obs - U >= v)
    rest = 1.0 if remaining_center is None else 1.0 - error.cdf(values - 0.5 - remaining_center, spread, scale)
    survival = known * seen * rest * np.ones_like(values, dtype=float)  # P(final >= v)
    return _normalize(values, -np.diff(np.concatenate([survival, [0.0]])))


NOWCAST_DECAY_HOURS = 6.0


def rest_of_day_extreme(
    blended: list,
    latest: tuple | None,
    now,
    end,
    kind: str,
) -> float | None:
    """Forecast extreme for the rest of the climate day, anchored to the latest report.

    The hourly forecast is interpolated to `now`, every hour after it, and the exact
    end of the day. If the latest report runs warmer or colder than the forecast at
    that time, the gap is carried forward and fades with a 6-hour time constant
    (a simple nowcast: the next hour looks like the current error, later hours less so).
    """
    if not blended or now >= end:
        return None
    times = np.array([t.timestamp() for t, _ in blended])
    values = np.array([v for _, v in blended])
    if times[-1] < now.timestamp() or times[0] > end.timestamp():
        return None
    points = [now.timestamp()] + [t for t in times if now.timestamp() < t < end.timestamp()] + [end.timestamp()]
    points = np.array([p for p in points if times[0] <= p <= times[-1]])
    if points.size == 0:
        return None
    forecast = np.interp(points, times, values)
    if latest is not None:
        latest_time, latest_temp = latest[0].timestamp(), float(latest[1])
        if times[0] <= latest_time <= times[-1]:
            gap = latest_temp - float(np.interp(latest_time, times, values))
            forecast = forecast + gap * np.exp(-(points - latest_time) / (NOWCAST_DECAY_HOURS * 3600))
    return float(forecast.max() if kind == "high" else forecast.min())


def remaining_scale(hours_remaining: float) -> float:
    """Errors over the rest of the day shrink as the day runs out (floor 0.4 of a full day)."""
    return float(np.clip(np.sqrt(max(hours_remaining, 0.0) / 16), 0.4, 1.0))


def peak_excess_pmf(differences: list[int]) -> dict[int, float]:
    """Distribution of (official extreme - most extreme hourly report), clipped to -1..4 °F."""
    if len(differences) < 20:
        return dict(DEFAULT_PEAK_EXCESS)
    clipped = np.clip(np.asarray(differences, dtype=int), -1, 4)
    keys, counts = np.unique(clipped, return_counts=True)
    pmf = {int(k): c / clipped.size for k, c in zip(keys, counts)}
    # Never fully trust "it never happens": keep a 1% floor on +1 and +2.
    for k in (1, 2):
        pmf[k] = max(pmf.get(k, 0.0), 0.01)
    total = sum(pmf.values())
    return {k: v / total for k, v in sorted(pmf.items())}


def _normalize(values: np.ndarray, probs: np.ndarray) -> Distribution:
    probs = np.clip(probs, 0.0, None)
    total = probs.sum()
    if total <= 0:
        raise ValueError("empty distribution")
    probs = probs / total
    keep = probs > 1e-7
    return Distribution(values[keep], probs[keep])
