"""The one object the CLI, the MCP server and the watcher all talk to."""

import json
import sys
from dataclasses import dataclass, field
from zoneinfo import ZoneInfo
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta

import numpy as np

import math

from caelum import brief, pricebacktest, structure
from caelum.calibration import CalibrationStore, LeadFit, StationCalibration, Target, caelum_home, calibrate_target
from caelum.climate import c_to_f, convert_f, day_of, day_window, hour_of_day, hours_left, round_half_up, utc_now
from caelum.http import Http, ProviderError
from caelum.markets import KALSHI_SPEC, Event, Spec
from caelum.model import DEFAULT_ERROR, DEFAULT_PEAK_EXCESS, Blend, Distribution, conditioned_distribution, forecast_distribution, remaining_scale, rest_of_day_extreme
from caelum.sources.kalshi import Kalshi
from caelum.sources.nws import Nws
from caelum.sources.observations import Observations
from caelum.sources.openmeteo import MODEL_LABELS, MODELS, OpenMeteo, daily_extreme
from caelum.sources.polymarket import Polymarket
from caelum.stations import SEED_SERIES, STATIONS, Station, all_known, find_station, get_station, resolve_icao

STALE_MINUTES = 75
SCREEN_SORTS = ("difference", "closing", "volume", "decided")
NWS_DISAGREE_F = 2.5
UNCALIBRATED = LeadFit(Blend({m: 1 / len(MODELS) for m in MODELS}, {}), DEFAULT_ERROR, 0, None, {})


@dataclass
class Context:
    stacking: dict = field(default_factory=dict)
    trust: dict = field(default_factory=dict)


class Caelum:
    def __init__(self, http: Http | None = None) -> None:
        history = caelum_home() / "history"
        self.http = http or Http(cache_dir=history)
        self.kalshi = Kalshi(self.http, history)
        self.poly = Polymarket(self.http, history)
        self.om = OpenMeteo(self.http, history)
        self.obs = Observations(self.http)
        self.nws = Nws(self.http)
        self.store = CalibrationStore()
        self.series_path = caelum_home() / "series.json"
        self._ctx_cache: tuple[float, Context] | None = None

    # ------------------------------------------------------------------ targets and calibration

    def series(self) -> list[tuple[str, str, str]]:
        try:
            return [tuple(row) for row in json.loads(self.series_path.read_text())]
        except (OSError, ValueError):
            return list(SEED_SERIES)

    def target_for(self, event: Event) -> Target:
        station = STATIONS.get(event.station) if event.venue == "kalshi" else get_station(event.station)
        if station is None:
            raise ValueError(f"unknown station {event.station}")
        return Target(station, event.spec)

    def kalshi_targets(self, codes: list[str] | None = None) -> list[Target]:
        return [Target(STATIONS[c], KALSHI_SPEC) for c in (codes or sorted(STATIONS))]

    def ensure_polymarket_targets(self, pairs: list[tuple[Event, str]], build: bool = True) -> dict[tuple[str, str], Target]:
        """Resolve each Polymarket station and calibrate the ones missing or stale."""
        wanted: dict[tuple[str, str], tuple[str, Spec, str]] = {}
        for event, city in pairs:
            wanted.setdefault((event.station, event.spec.id), (event.station, event.spec, city))
        targets = {}
        for key, (icao, spec, city) in wanted.items():
            try:
                targets[key] = Target(resolve_icao(icao, city, self.http), spec)
            except (ProviderError, ValueError, KeyError):
                continue
        if build:
            self.calibrate_targets(list(targets.values()))
        return targets

    def calibrate_targets(self, targets: list[Target], force: bool = False, workers: int = 4) -> dict:
        built, fresh, failed = [], [], {}

        def work(target: Target):
            if not force and self.store.fresh(target.key):
                return "fresh"
            calibrations, replays = calibrate_target(target, self.om, self.obs)
            self.store.save(target.key, calibrations, replays)
            return "built"

        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {t.key: pool.submit(work, t) for t in {t.key: t for t in targets}.values()}
            for key, future in futures.items():
                try:
                    (built if future.result() == "built" else fresh).append(key)
                except Exception as error:  # one bad station must not stop the rest
                    failed[key] = str(error)[:200]
        return {"built": built, "already_fresh": fresh, "failed": failed}

    def calibrate(self, codes: list[str] | None = None, force: bool = False, polymarket: bool = True) -> dict:
        result = self.calibrate_targets(self.kalshi_targets(codes), force)
        if polymarket and not codes:
            events, _ = self.poly.open_events()
            targets = self.ensure_polymarket_targets(events, build=False)
            poly = self.calibrate_targets(list(targets.values()), force)
            for k in result:
                result[k] = result[k] + poly[k] if isinstance(result[k], list) else {**result[k], **poly[k]}
        result["track_record"] = self.track_record()["overall"]
        return result

    def stale_targets(self) -> list[str]:
        keys = [t.key for t in self.kalshi_targets()] + self.store.keys()
        return sorted({k for k in keys if not self.store.fresh(k)})

    def calibration(self, target: Target, kind: str, build: bool = True) -> StationCalibration | None:
        if build and not self.store.fresh(target.key):
            self.calibrate_targets([target])
        return self.store.load(target.key, kind)

    # ------------------------------------------------------------------ markets

    def open_events(self, venues: tuple[str, ...] = ("kalshi", "polymarket")) -> tuple[list[tuple[Event, str]], list[str]]:
        pairs, errors = [], []
        if "kalshi" in venues:
            events, errs = self.kalshi.open_events(self.series())
            pairs += [(e, STATIONS[e.station].city) for e in events if e.station in STATIONS]
            errors += errs
        if "polymarket" in venues:
            events, errs = self.poly.open_events()
            pairs += events
            errors += errs
        return pairs, errors

    def markets(self, refresh: bool = False, venues: tuple[str, ...] = ("kalshi", "polymarket")) -> dict:
        if refresh:
            found = self.kalshi.discover_series()
            if found:
                self.series_path.parent.mkdir(parents=True, exist_ok=True)
                self.series_path.write_text(json.dumps(found))
        pairs, errors = self.open_events(venues)
        return {
            "events": [
                {"venue": e.venue, "event": e.event_ticker, "city": city, "station": e.station, "kind": e.kind,
                 "day": e.day.isoformat(), "unit": e.unit, "brackets": len(e.brackets), "volume": round(sum(b.volume for b in e.brackets))}
                for e, city in pairs
            ],
            "errors": errors,
        }

    # ------------------------------------------------------------------ decision support

    def assess(self, day: str = "all", kind: str = "all", cities: list[str] | None = None, build: bool = True,
               venues: tuple[str, ...] = ("kalshi", "polymarket")) -> tuple[list[dict], list[str]]:
        """One summary row per open event: phase, value so far, decided brackets, forecast vs market."""
        now = utc_now()
        wanted = {c.lower() for c in cities} if cities else None
        pairs, errors = self.open_events(venues)
        pairs = [
            (e, city) for e, city in pairs
            if (kind == "all" or e.kind == kind) and _day_matches(e, day, now, self) and (wanted is None or _city_match(e, city, wanted))
        ]
        targets, cal_errors = self._targets(pairs, build)
        live = self._live_context([t.station for t in targets.values()], now)
        errors += live["errors"] + cal_errors
        stacking = self.context().stacking
        rows = []
        for event, city in pairs:
            target = targets.get((event.venue, event.station, event.spec.id))
            if target is None:
                continue
            cal = self.store.load(target.key, event.kind)
            try:
                dist, mode, hour, info, warnings = self._model_event(event, target, cal, live, now)
            except (ValueError, ProviderError) as error:
                errors.append(f"{event.event_ticker}: {error}")
                continue
            brackets = brief.bracket_rows(event, dist, mode, hour, info, stacking)
            rows.append(brief.summary_row(event, city, brackets, info, mode, warnings))
        return rows, errors

    def screen(self, day: str = "all", kind: str = "all", cities: list[str] | None = None, sort: str = "difference",
               limit: int = 25, build: bool = True, venues: tuple[str, ...] = ("kalshi", "polymarket")) -> dict:
        """A neutral overview of open markets, to choose which ones to brief. No recommendations."""
        if sort not in SCREEN_SORTS:
            raise ValueError(f"unknown sort '{sort}' (use {', '.join(SCREEN_SORTS)})")
        rows, errors = self.assess(day, kind, cities, build, venues)
        keys = {
            "difference": lambda r: -abs((r["largest_difference"] or {}).get("forecast", 0) - ((r["largest_difference"] or {}).get("market") or 0)),
            "closing": lambda r: r["hours_left"] if r["hours_left"] is not None else 1e9,
            "volume": lambda r: -r["volume"],
            "decided": lambda r: -r["decided_brackets"] / max(1, r["brackets"]),
        }
        rows.sort(key=keys[sort])
        shown = [{k: v for k, v in r.items() if k != "probabilities"} for r in rows[:limit]]
        return {"generated_at": utc_now().isoformat(), "disclaimer": brief.DISCLAIMER, "events": len(rows),
                "sorted_by": sort, "markets": shown,
                "next_step": "Call decision_brief on any market to see its settlement rules, state, forecast vs market, trust and risks.",
                "errors": errors[:20]}

    def brief(self, ref: str) -> dict:
        """Everything an agent needs to reason about one market (Kalshi ticker or Polymarket slug)."""
        now = utc_now()
        event, city, target = self._resolve(ref)
        cal = self.calibration(target, event.kind)
        live = self._live_context([target.station], now)
        dist, mode, hour, info, warnings = self._model_event(event, target, cal, live, now)
        ctx = self.context()
        rows = brief.bracket_rows(event, dist, mode, hour, info, ctx.stacking)
        return {
            "generated_at": now.isoformat(), "disclaimer": brief.DISCLAIMER,
            "venue": event.venue, "event": event.event_ticker, "city": city, "kind": event.kind, "day": event.day.isoformat(),
            "settlement": brief.settlement_section(event, target, cal, now),
            "state": brief.state_section(info, mode),
            "outlook": brief.outlook_section(dist, info, self._ensemble(event, target), self._nws(target)),
            "brackets": rows,
            "market": {"total_volume": round(sum(b.volume for b in event.brackets)),
                       "note": "market_probability = bracket midpoints rescaled to 100%; combined_probability = forecast and price "
                               "combined by a model fitted on past prices (see trust)."},
            "trust": brief.trust_section(cal, mode, hour, event.venue, ctx.trust),
            "risks": brief.risk_section(event, target, cal, info, warnings, now),
            "what_would_change": brief.changes_section(event, target, info, now),
            "related_markets": self._related(event, city, target),
        }

    def probability(self, ref: str, at_least: float | None = None, at_most: float | None = None) -> dict:
        """Forecast and market probability that the settled value lands in [at_least, at_most]."""
        if at_least is None and at_most is None:
            raise ValueError("give at_least, at_most or both")
        now = utc_now()
        event, city, target = self._resolve(ref)
        cal = self.calibration(target, event.kind)
        dist, mode, _, info, _ = self._model_event(event, target, cal, self._live_context([target.station], now), now)
        low = None if at_least is None else math.ceil(at_least)
        high = None if at_most is None else math.floor(at_most)
        implied = brief.market_implied(event)
        exact, partial = 0.0, 0.0
        for b in event.brackets:
            p = implied.get(b.ticker, 0.0)
            inside = (low is None or (b.low is not None and b.low >= low)) and (high is None or (b.high is not None and b.high <= high))
            touches = (low is None or b.high is None or b.high >= low) and (high is None or b.low is None or b.low <= high)
            exact += p if inside else 0.0
            partial += p if touches else 0.0
        return {"event": event.event_ticker, "unit": event.unit, "range": [low, high], "phase": mode,
                "forecast_probability": round(dist.prob_range(low, high), 4),
                "market_probability_range": [round(exact, 4), round(partial, 4)],
                "note": "the market range is from bracket midpoints: low end counts brackets fully inside, high end any bracket touching",
                "value_so_far": info.get("observed_so_far")}

    def compare(self, ref_a: str, ref_b: str) -> dict:
        """Are two markets the same bet? Settlement differences and the historical gap between their values."""
        a, city_a, ta = self._resolve(ref_a)
        b, city_b, tb = self._resolve(ref_b)
        reasons = []
        if ta.station.icao != tb.station.icao:
            reasons.append(f"different stations: {ta.station.icao} ({ta.station.name}) vs {tb.station.icao} ({tb.station.name})")
        if a.spec.truth != b.spec.truth:
            reasons.append("different rules: NWS climate report (continuous sensor) vs most extreme routine METAR report")
        if a.spec.basis != b.spec.basis:
            reasons.append("different day windows: local standard time vs local calendar date (differs by an hour during daylight saving)")
        if a.spec.unit != b.spec.unit:
            reasons.append(f"different units: °{a.spec.unit} vs °{b.spec.unit}")
        if a.kind != b.kind:
            reasons.append(f"different quantities: daily {a.kind} vs daily {b.kind}")
        if a.day != b.day:
            reasons.append(f"different dates: {a.day} vs {b.day}")
        out = {
            "a": {"venue": a.venue, "event": a.event_ticker, "city": city_a, "station": ta.station.icao, "rule": a.spec.id},
            "b": {"venue": b.venue, "event": b.event_ticker, "city": city_b, "station": tb.station.icao, "rule": b.spec.id},
            "verdict": "SAME_BET" if not reasons else ("RELATED" if a.kind == b.kind and a.day == b.day and structure._km(ta.station, tb.station) <= 130 else "DIFFERENT"),
            "differences": reasons,
        }
        cal_a, cal_b = self.store.load(ta.key, a.kind), self.store.load(tb.key, b.kind)
        if cal_a and cal_b and cal_a.truth and cal_b.truth:
            gap = structure._historical_gap(cal_a.truth, a.unit, cal_b.truth, b.unit, a.day)
            if gap:
                out["historical_gap_f"] = {"mean": round(gap[0], 2), "sd": round(gap[1], 2), "days": gap[2],
                                           "meaning": "settled value of A minus B on the same date, within 45 days of this time of year"}
        mean_a, mean_b = structure.implied_mean_f(a), structure.implied_mean_f(b)
        if mean_a is not None and mean_b is not None:
            out["market_implied_gap_f"] = round(mean_a - mean_b, 2)
        check = structure._monotone(a, b) if ta.station.icao == tb.station.icao else {}
        if check:
            out["same_station_rule_check"] = check
        return out

    def base_rates(self, city: str, day: str | None = None, kind: str = "high", at_least: float | None = None,
                   at_most: float | None = None, venue: str = "kalshi") -> dict:
        """How often the settled value has landed where, around this time of year."""
        station = _station(city)
        target_day = _parse_day(day, day_of(station.tz, utc_now(), "local"))
        values, source = [], ""
        if venue == "kalshi" and station.code in STATIONS:
            for year in range(target_day.year - 15, target_day.year + 1):
                try:
                    for d, report in self.obs.climate_reports(station, year).items():
                        value = report.high if kind == "high" else report.low
                        if value is not None and _within_days(d, target_day, 7) and d < target_day:
                            values.append(value)
                except ProviderError:
                    continue
            source, unit = "NWS climate reports, last 15 years", "F"
        else:
            spec_unit = "C" if venue == "polymarket" and not station.icao.startswith("K") else "F"
            cal = self.store.load(Target(station, Spec("metar", "local", spec_unit)).key, kind)
            for iso, value in (cal.truth or {}).items() if cal else []:
                if _within_days(date.fromisoformat(iso), target_day, 7):
                    values.append(value)
            source, unit = "routine METAR extremes in Caelum's calibration history (about 400 days)", spec_unit
        if not values:
            raise ValueError(f"no history for {station.icao} {kind} (calibrate first: caelum calibrate)")
        arr = np.array(values, dtype=float)
        mask = np.ones_like(arr, dtype=bool)
        if at_least is not None:
            mask &= arr >= at_least
        if at_most is not None:
            mask &= arr <= at_most
        return {"station": station.icao, "kind": kind, "around": target_day.isoformat(), "window": "+/- 7 days of the date each year",
                "source": source, "unit": unit, "days": int(arr.size), "mean": round(float(arr.mean()), 1),
                "p10": float(np.percentile(arr, 10)), "p50": float(np.percentile(arr, 50)), "p90": float(np.percentile(arr, 90)),
                "lowest": float(arr.min()), "highest": float(arr.max()),
                "share_in_range": None if at_least is None and at_most is None else round(float(mask.mean()), 4),
                "range": [at_least, at_most]}

    def observations(self, city: str) -> dict:
        station = _station(city)
        now = utc_now()
        metars = self.obs.metars([station], hours=30).get(station.icao, [])
        today = day_of(station.tz, now, "lst")
        day_obs = self.obs.day(station, today, metars)
        local = self.obs.day(station, day_of(station.tz, now, "local"), metars, basis="local", routine_only=True)
        out = {
            "station": {"id": station.icao, "name": station.name, "timezone": station.tz},
            "climate_day": today.isoformat(),
            "hours_left_in_climate_day": round(hours_left(station.tz, today, now), 1),
            "high_so_far_f": day_obs.max_f, "low_so_far_f": day_obs.min_f,
            "routine_reports_local_day": {"high_f": local.extreme("high"), "low_f": local.extreme("low"), "count": len(local.reports)},
            "six_hour_max_f": _r1(day_obs.six_hour_max), "six_hour_min_f": _r1(day_obs.six_hour_min),
            "reports_today": len(day_obs.reports),
            "latest": None if not day_obs.latest else {"time": day_obs.latest.time.isoformat(), "temp_c": day_obs.latest.temp_c, "temp_f": day_obs.latest.temp,
                                                       "raw": day_obs.latest.raw, "age_minutes": round(day_obs.age_minutes(now) or 0)},
            "recent_reports": [{"time": r.time.isoformat(), "temp_c": r.temp_c, "temp_f": r.temp, "routine": r.routine} for r in day_obs.reports[-12:]],
        }
        if station.code in STATIONS:
            try:
                reports = self.obs.climate_reports(station, today.year)
                out["climate_reports"] = [
                    {"day": d.isoformat(), "high_f": r.high, "low_f": r.low, "issued": r.issued.isoformat() if r.issued else None,
                     "final": r.is_final(day_window(station.tz, d, "lst")[1])}
                    for d, r in sorted(reports.items())[-3:]
                ]
            except ProviderError as error:
                out["climate_reports"] = {"error": str(error)}
        return out

    def forecasts(self, city: str, day: str | None = None, unit: str = "F") -> dict:
        station = _station(city)
        now = utc_now()
        today = day_of(station.tz, now, "local")
        target_day = _parse_day(day, today)
        series = self.om.hourly_forecasts([station]).get(station.code, {})
        out = {"station": station.icao, "city": station.city, "day": target_day.isoformat(), "unit": unit, "models": {}, "blend": {}}
        for kind in ("high", "low"):
            raw = {m: daily_extreme(s, station.tz, target_day, kind, basis="local") for m, s in series.items()}
            raw = {m: convert_f(v, unit) for m, v in raw.items() if v is not None}
            out["models"][kind] = {MODEL_LABELS[m]: _r1(v) for m, v in raw.items()}
            key = Target(station, KALSHI_SPEC if station.code in STATIONS and unit == "F" else Spec("metar", "local", unit)).key
            cal = self.store.load(key, kind)
            fit = cal.leads.get(1) if cal else None
            value, spread, used = (fit or UNCALIBRATED).blend.combine(raw)
            out["blend"][kind] = {"value": _r1(value), "model_spread": _r1(spread), "models_used": used, "calibrated": fit is not None}
        return out

    def track_record(self, city: str | None = None, kind: str | None = None) -> dict:
        keys = self.store.keys()
        if city:
            station = _station(city)
            keys = [k for k in keys if k.endswith("/" + station.code) or k.endswith("/" + station.icao)]
        kinds = [kind] if kind else ["high", "low"]
        rows, totals = [], {}
        for key in keys:
            for k in kinds:
                cal = self.store.load(key, k)
                if not cal:
                    continue
                venue = "kalshi" if key.startswith("cli") else "polymarket"
                row = {"target": key, "venue": venue, "kind": k, "built_at": cal.built_at}
                for mode in ("next_day", "intraday"):
                    ev = cal.evaluation.get(mode, {})
                    conf = ev.get("confident", {})
                    row[mode] = {"mae": ev.get("mae"), "brier": ev.get("brier"), "confident_calls": conf.get("n"), "confident_hit_rate": conf.get("rate")}
                    t = totals.setdefault(f"{venue}:{mode}", {"calls": 0, "hits": 0, "mae": []})
                    t["calls"] += conf.get("n") or 0
                    t["hits"] += conf.get("hits") or 0
                    if ev.get("mae") is not None:
                        t["mae"].append(ev["mae"])
                lead1 = cal.leads.get(1)
                if lead1 and lead1.mae_models:
                    best = min(lead1.mae_models.items(), key=lambda kv: kv[1])
                    row["next_day_blend_vs_best_model"] = {"blend_mae": lead1.mae_blend, "best_single_model": MODEL_LABELS.get(best[0], best[0]), "best_single_model_mae": round(best[1], 3)}
                rows.append(row)
        overall = {
            key: {"confident_calls": t["calls"], "confident_hit_rate": round(t["hits"] / t["calls"], 4) if t["calls"] else None,
                  "mean_mae": round(float(np.mean(t["mae"])), 3) if t["mae"] else None}
            for key, t in totals.items()
        }
        return {"overall": overall, "targets": rows,
                "method": "Walk-forward replay over the last 90 days: each checkpoint predicted only from earlier data, scored on venue-shaped brackets. 'confident' = calls at 95%+."}

    # ------------------------------------------------------------------ price backtest, structure

    def backtest(self, polymarket: bool = True) -> dict:
        self._ctx_cache = None
        return pricebacktest.run(self, polymarket=polymarket)

    def backtest_report(self) -> dict:
        report = pricebacktest.load_report()
        if not report:
            return {"error": "no price backtest yet: run `caelum backtest` (or the run_backtest tool)"}
        return {"trust": pricebacktest.load_trust(), "research": report}

    def context(self) -> "Context":
        """Price-backtest outputs (combined-probability model, trust statistics), cached for a minute."""
        import time

        if self._ctx_cache and time.monotonic() - self._ctx_cache[0] < 60:
            return self._ctx_cache[1]
        ctx = Context(pricebacktest.load_stacking().get("models", {}), pricebacktest.load_trust())
        self._ctx_cache = (time.monotonic(), ctx)
        return ctx

    def structure(self, venues: tuple[str, ...] = ("kalshi", "polymarket")) -> dict:
        pairs, errors = self.open_events(venues)
        return {"generated_at": utc_now().isoformat(), "disclaimer": brief.DISCLAIMER, **structure.signals(self, pairs), "errors": errors[:10]}

    # ------------------------------------------------------------------ internals

    def _resolve(self, ref: str) -> tuple[Event, str, Target]:
        ref = ref.strip()
        if "-temperature-" in ref.lower():
            event, city = self.poly.event(ref.lower())
            targets = self.ensure_polymarket_targets([(event, city)])
            return event, city, targets[(event.station, event.spec.id)]
        event = self.kalshi.event(ref.upper())
        return event, STATIONS[event.station].city, self.target_for(event)

    def _ensemble(self, event: Event, target: Target) -> dict:
        try:
            members = self.om.ensemble([target.station]).get(target.station.code, {})
        except ProviderError as error:
            return {"error": str(error)}
        values = [convert_f(v, event.unit) for v in (daily_extreme(s, target.station.tz, event.day, event.kind, basis=event.spec.basis) for s in members.values()) if v is not None]
        if not values:
            return {}
        return {"members": len(values), **{f"p{q}": round(float(np.percentile(values, q)), 1) for q in (10, 50, 90)},
                "note": "ECMWF + GFS ensembles at the station, raw (not bias-corrected)."}

    def _nws(self, target: Target) -> list:
        if not target.station.icao.startswith("K"):
            return []
        try:
            return self.nws.forecast_periods(target.station)
        except (ProviderError, KeyError) as error:
            return [{"error": str(error)}]

    def _related(self, event: Event, city: str, target: Target) -> list[dict]:
        """Open markets on the same date and quantity at the same or a nearby station (often a different bet)."""
        try:
            pairs, _ = self.open_events()
        except ProviderError:
            return []
        out = []
        for other, other_city in pairs:
            if other.event_ticker == event.event_ticker or other.day != event.day or other.kind != event.kind:
                continue
            station = STATIONS.get(other.station) if other.venue == "kalshi" else get_station(other.station)
            if station is None:
                continue
            km = structure._km(target.station, station)
            if km <= 130:
                out.append({"venue": other.venue, "event": other.event_ticker, "city": other_city, "station": station.icao,
                            "same_station": station.icao == target.station.icao, "distance_km": round(km), "rule": other.spec.id})
        return out

    def _targets(self, pairs: list[tuple[Event, str]], build: bool) -> tuple[dict, list[str]]:
        targets: dict[tuple[str, str, str], Target] = {}
        errors: list[str] = []
        poly = [(e, c) for e, c in pairs if e.venue == "polymarket"]
        resolved = self.ensure_polymarket_targets(poly, build=False) if poly else {}
        for event, _ in pairs:
            try:
                target = self.target_for(event) if event.venue == "kalshi" else resolved[(event.station, event.spec.id)]
            except (ValueError, KeyError):
                continue
            targets[(event.venue, event.station, event.spec.id)] = target
        stale = [t for t in targets.values() if not self.store.fresh(t.key)]
        if stale and build:
            if len(stale) > 3:
                print(f"caelum: calibrating {len(stale)} stations from ~400 days of history (first run only)...", file=sys.stderr)
            result = self.calibrate_targets(stale)
            errors = [f"calibration {k}: {m}" for k, m in result["failed"].items()]
        return targets, errors

    def _live_context(self, stations: list[Station], now: datetime) -> dict:
        errors = []
        unique = list({s.code: s for s in stations}.values())
        with ThreadPoolExecutor(max_workers=2) as pool:
            fc_future = pool.submit(self.om.hourly_forecasts, unique)
            metar_future = pool.submit(self.obs.metars, unique, 30)
            try:
                forecasts = fc_future.result()
            except ProviderError as error:
                forecasts, errors = {}, errors + [f"forecasts: {error}"]
            try:
                metars = metar_future.result()
            except ProviderError as error:
                metars, errors = {}, errors + [f"observations: {error}"]
        us = [s for s in unique if s.icao.startswith("K")]
        nws_highs = {}
        with ThreadPoolExecutor(max_workers=8) as pool:
            for station, result in zip(us, pool.map(self._nws_highs, us)):
                if result:
                    nws_highs[station.code] = result
        return {"forecasts": forecasts, "metars": metars, "nws_highs": nws_highs, "errors": errors, "climate_reports": {}}

    def _five_minute_extreme(self, station: Station, start: datetime, end: datetime, kind: str, live: dict) -> dict | None:
        """A hard bound on the official value from NWS 5-minute readings so far today.

        A whole-°C reading c means the true temperature was at least c - 0.5 °C (highs) or at
        most c + 0.5 °C (lows), so the official whole-°F value cannot be on the other side of
        that. Readings with tenths (the METARs) are exact.
        """
        cache = live.setdefault("five_minute", {})
        if station.icao not in cache:
            try:
                cache[station.icao] = self.nws.five_minute_readings(station, start)
            except (ProviderError, KeyError, ValueError):
                cache[station.icao] = []
        readings = [(t, c, whole) for t, c, whole in cache[station.icao] if start <= t < end]
        five = [r for r in readings if r[2]]
        if not five:
            return None
        def bound(c, whole):
            if not whole:
                return round_half_up(c_to_f(c))
            return round_half_up(c_to_f(c - 0.5)) if kind == "high" else round_half_up(c_to_f(c + 0.5))
        bounds = [bound(c, whole) for _, c, whole in readings]
        value = max(bounds) if kind == "high" else min(bounds)
        latest = five[-1][0]
        age = round((utc_now() - latest).total_seconds() / 60)
        local = latest.astimezone(ZoneInfo(station.tz)).strftime("%-I:%M %p")
        return {"bound_f": value, "readings": len(five), "latest": latest.isoformat(), "latest_local": local, "age_minutes": age,
                "meaning": f"official {kind} is {'at least' if kind == 'high' else 'at most'} {value}°F from NWS 5-minute readings "
                           f"through {local} local ({_age(age)} old); the NWS publishes them 1-3 h late"}

    def _nws_highs(self, station: Station) -> dict:
        try:
            return self.nws.daytime_highs(station)
        except (ProviderError, KeyError, ValueError):
            return {}

    def _climate_report(self, station: Station, day: date, live: dict):
        if day not in live["climate_reports"]:
            try:
                live["climate_reports"][day] = self.obs.climate_reports_on(day)
            except ProviderError as error:
                live["climate_reports"][day] = {}
                live["errors"].append(f"climate reports: {error}")
        return live["climate_reports"][day].get(station.icao)

    def _model_event(self, event: Event, target: Target, cal: StationCalibration | None, live: dict, now: datetime):
        """(distribution, mode, hour, inputs, data warnings) for one event right now."""
        station, spec = target.station, event.spec
        today = day_of(station.tz, now, spec.basis)
        lead = (event.day - today).days
        left = hours_left(station.tz, event.day, now, spec.basis)
        start, end = day_window(station.tz, event.day, spec.basis)
        hour = hour_of_day(station.tz, now, spec.basis)
        warnings: list[str] = []
        if cal is None:
            warnings.append("station not calibrated yet: wide default errors")
        # Lead-1 errors everywhere: the same error model the no-look-ahead replay is scored with.
        fit_lead = 1
        fit = (cal.leads.get(fit_lead) if cal else None) or UNCALIBRATED
        series_f = live["forecasts"].get(station.code, {})
        series = {m: [(t, convert_f(v, spec.unit)) for t, v in s] for m, s in series_f.items()}
        daily = {m: daily_extreme(s, station.tz, event.day, event.kind, basis=spec.basis) for m, s in series.items()}
        daily = {m: v for m, v in daily.items() if v is not None}
        value, spread, used = fit.blend.combine(daily)
        info: dict = {
            "lead_days": lead, "hours_left_in_day": round(left, 1),
            "model_forecasts": {MODEL_LABELS[m]: round(v, 1) for m, v in daily.items()},
            "blend": _r1(value), "model_spread": _r1(spread), "models_used": used,
            "error_model": "day-ahead (matches the backtest)",
        }
        nws_high = live.get("nws_highs", {}).get(station.code, {}).get(event.day)
        if event.kind == "high" and spec.unit == "F" and nws_high is not None and value is not None:
            info["nws_forecast_high_f"] = nws_high
            if abs(nws_high - value) >= NWS_DISAGREE_F:
                warnings.append(f"NWS forecasters say {nws_high}°F vs blend {value:.1f}°F")

        def track(mode: str, at: float | None):
            return cal.confident_rate(mode, at) if cal else (None, 0)

        report = None
        if spec.truth == "cli" and lead <= 0 and now > start + timedelta(hours=10):
            report = self._climate_report(station, event.day, live)
        official = None if report is None else (report.high if event.kind == "high" else report.low)
        if report is not None and official is not None and report.is_final(end):
            info.update({"final_climate_report": official, "track": (None, 0)})
            probs = {official: 0.96, official - 1: 0.02, official + 1: 0.02}
            values = np.array(sorted(probs))
            return Distribution(values, np.array([probs[v] for v in values])), "reported", None, info, warnings

        if used < 3:
            raise ValueError(f"only {used} weather models available for {station.icao}")
        if used < 5:
            warnings.append(f"only {used} of {len(MODELS)} models available")

        if lead >= 1:
            at = hour if lead == 1 else None
            info["track"] = track("next_day", at)
            return forecast_distribution(value, fit.error, spread, scale=1.0 if lead == 1 else 1.25), "next_day", at, info, warnings

        day_obs = self.obs.day(station, event.day, live["metars"].get(station.icao, []), basis=spec.basis, unit=spec.unit, routine_only=spec.truth == "metar")
        bound, five = None, None
        if spec.truth == "cli" and station.icao.startswith("K"):
            five = self._five_minute_extreme(station, start, end, event.kind, live)
            if five is not None:
                bound = five["bound_f"]
                info["five_minute_readings"] = five
        covered = report.covers_until() if report is not None and official is not None else None
        if covered is not None:
            late = [r.temp for r in day_obs.reports if r.time > covered]
            observed = (max(late) if event.kind == "high" else min(late)) if late else None
            info.update({"preliminary_climate_report": official, "preliminary_covers_until": covered.isoformat()})
        else:
            official = None
            observed = day_obs.extreme(event.kind) if spec.truth == "cli" else (
                (max if event.kind == "high" else min)([r.temp for r in day_obs.reports]) if day_obs.reports else None)
        info.update({
            "observed_so_far": day_obs.extreme(event.kind) if spec.truth == "cli" else observed,
            "reports_today": len(day_obs.reports),
            "latest_report": None if not day_obs.latest else {"time": day_obs.latest.time.isoformat(), "temp": day_obs.latest.temp,
                                                             "routine": day_obs.latest.routine},
        })
        if observed is None and official is None and bound is None:
            warnings.append("no observations yet today")
            info["track"] = track("intraday", hour)
            return forecast_distribution(value, fit.error, spread), "intraday", hour, info, warnings

        age = day_obs.age_minutes(now)
        if left > 0 and age is not None and age > STALE_MINUTES:
            warnings.append(f"latest observation is {round(age)} minutes old")
        if left > 0 and len(day_obs.reports) < max(3, int((24 - left) * 0.8)):
            warnings.append(f"only {len(day_obs.reports)} reports so far today")
        cut = max(now, start)
        window = (cut - timedelta(hours=2), end + timedelta(hours=1))
        blended = fit.blend.combine_series({m: [(t, v) for t, v in s if window[0] <= t <= window[1]] for m, s in series.items()})
        latest = (day_obs.latest.time, day_obs.latest.temp) if day_obs.latest else None
        remaining = rest_of_day_extreme(blended, latest, cut, end, event.kind) if left > 0 else None
        info["rest_of_day_forecast"] = _r1(remaining)
        pmf = (cal.peak_excess if cal else DEFAULT_PEAK_EXCESS) if spec.truth == "cli" else {0: 1.0}
        hard = [v for v in (official, bound) if v is not None]
        floor = (max(hard) if event.kind == "high" else min(hard)) if hard else None
        dist = conditioned_distribution(event.kind, observed, pmf, remaining, fit.error, spread, remaining_scale(left), reported=floor)
        info["track"] = track("intraday", hour)
        return dist, "intraday", hour, info, warnings


def _day_matches(event: Event, day: str, now: datetime, engine: Caelum) -> bool:
    station = STATIONS.get(event.station) if event.venue == "kalshi" else get_station(event.station)
    tz = station.tz if station else "UTC"
    today = day_of(tz, now, event.spec.basis)
    if day == "today":
        return event.day <= today
    if day == "tomorrow":
        return event.day == today + timedelta(days=1)
    return event.day >= today - timedelta(days=1)


def _city_match(event: Event, city: str, wanted: set[str]) -> bool:
    station = find_station(next(iter(wanted))) if len(wanted) == 1 else None
    names = {city.lower(), event.station.lower()}
    if station:
        names_match = event.station in (station.code, station.icao) or station.city.lower() == city.lower()
        return names_match or any(w in names for w in wanted)
    return any(w in n or n in w for w in wanted for n in names)


def _station(city: str | None) -> Station:
    station = find_station(city or "")
    if station is None:
        raise ValueError(f"unknown city or station '{city}'. Known: " + ", ".join(sorted({s.city for s in all_known()})))
    return station


def _age(minutes: int) -> str:
    return f"{minutes} min" if minutes < 90 else f"{minutes / 60:.1f} h"


def _within_days(d: date, target: date, days: int) -> bool:
    offset = abs((d.timetuple().tm_yday - target.timetuple().tm_yday + 182) % 365 - 182)
    return offset <= days


def _parse_day(text: str | None, today: date) -> date:
    if not text or text == "today":
        return today
    if text == "tomorrow":
        return today + timedelta(days=1)
    return date.fromisoformat(text)


def _r1(value) -> float | None:
    return None if value is None else round(float(value), 1)
