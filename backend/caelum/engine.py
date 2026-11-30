"""The one object the CLI, the MCP server and the watcher all talk to."""

import json
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta

import numpy as np

from caelum import pricebacktest, structure
from caelum.calibration import CalibrationStore, LeadFit, StationCalibration, Target, caelum_home, calibrate_target
from caelum.climate import convert_f, day_of, day_window, hour_of_day, hours_left, utc_now
from caelum.http import Http, ProviderError
from caelum.markets import KALSHI_SPEC, Event, Spec
from caelum.model import DEFAULT_ERROR, DEFAULT_PEAK_EXCESS, Blend, Distribution, conditioned_distribution, forecast_distribution, remaining_scale, rest_of_day_extreme
from caelum.scanner import Context, Opportunity, market_distribution, rank, score_event
from caelum.sources.kalshi import Kalshi
from caelum.sources.nws import Nws
from caelum.sources.observations import Observations
from caelum.sources.openmeteo import MODEL_LABELS, MODELS, OpenMeteo, daily_extreme
from caelum.sources.polymarket import Polymarket
from caelum.stations import SEED_SERIES, STATIONS, Station, all_known, find_station, get_station, resolve_icao

DISCLAIMER = (
    "Research output, not financial advice. Caelum is read-only: it never logs in to a venue or places orders. "
    "Probabilities come from public forecasts, past errors and past prices; quotes are a snapshot. Check the live "
    "order book and the contract rules before acting."
)
SETTLEMENT_NOTES = {
    "kalshi": [
        "Kalshi settles on The Weather Company's value for the NWS climate station in the rules (e.g. CLINYC = Central Park). It normally matches the NWS climate report.",
        "The day is local STANDARD time all year: during daylight saving time it runs 1:00 AM to 12:59 AM local clock time.",
        "The official high/low comes from continuous readings, so it can beat the highest hourly report by 1-2°F; Caelum measures that gap per station.",
    ],
    "polymarket": [
        "Polymarket settles on the highest/lowest temperature in ROUTINE METAR reports (SPECI excluded) at the airport in the rules, on the local calendar date including DST.",
        "Each report's T-group (tenths °C) is converted and rounded half up to whole °F or °C. This is a different station and rule from Kalshi even in the same city.",
    ],
}
STALE_MINUTES = 75
NWS_DISAGREE_F = 2.5
UNCALIBRATED = LeadFit(Blend({m: 1 / len(MODELS) for m in MODELS}, {}), DEFAULT_ERROR, 0, None, {})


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

    # ------------------------------------------------------------------ scanning

    def scan(self, day: str = "all", kind: str = "all", cities: list[str] | None = None, min_edge: float = 0.02,
             tier: str | None = None, sort: str = "tier", limit: int = 15, build: bool = True,
             venues: tuple[str, ...] = ("kalshi", "polymarket")) -> dict:
        """Rank contract sides across all open temperature events on both venues."""
        now = utc_now()
        wanted = {c.lower() for c in cities} if cities else None
        pairs, errors = self.open_events(venues)
        pairs = [
            (e, city) for e, city in pairs
            if (kind == "all" or e.kind == kind) and _day_matches(e, day, now, self) and (wanted is None or _city_match(e, city, wanted))
        ]
        targets, cal_errors = self._targets(pairs, build)
        ctx = self.context()
        live = self._live_context([t.station for t in targets.values()], now)
        errors += live["errors"] + cal_errors

        scored: list[Opportunity] = []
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
            scored += score_event(event, city, dist, mode, hour, cal, warnings, ctx, track=info.get("track"))

        picked = rank(scored, min_edge, tier, sort, limit)
        return {
            "generated_at": now.isoformat(),
            "disclaimer": DISCLAIMER,
            "summary": {
                "events_scanned": len(pairs),
                "by_venue": {v: sum(1 for e, _ in pairs if e.venue == v) for v in venues},
                "sides_scored": len(scored),
                "shown": len(picked),
                "proven": sum(1 for o in scored if o.tier == "proven" and o.edge >= min_edge),
                "locks": sum(1 for o in scored if o.tier == "lock" and o.edge >= min_edge),
                "positive_edge": sum(1 for o in scored if o.edge > 0),
                "market_aware": bool(ctx.stacking),
            },
            "opportunities": [o.to_dict() for o in picked],
            "how_to_read": "probability is market-aware when a price backtest exists. edge = probability - ask - fee per $1 contract. "
                           "'proven' = this kind of idea made money at real past prices (90% CI above zero). Run analyze_event before acting.",
            "errors": errors[:20],
        }

    def analyze(self, ref: str) -> dict:
        """Everything Caelum knows about one event (Kalshi ticker or Polymarket slug)."""
        now = utc_now()
        ref = ref.strip()
        if "-temperature-" in ref.lower():
            event, city = self.poly.event(ref.lower())
            target = list(self.ensure_polymarket_targets([(event, city)]).values())[0]
        else:
            event = self.kalshi.event(ref.upper())
            city = STATIONS[event.station].city
            target = self.target_for(event)
        cal = self.calibration(target, event.kind)
        live = self._live_context([target.station], now)
        dist, mode, hour, info, warnings = self._model_event(event, target, cal, live, now)
        ctx = self.context()
        ideas = score_event(event, city, dist, mode, hour, cal, warnings, ctx, track=info.get("track"))
        track = info.get("track", (None, 0))

        ensemble = {}
        try:
            members = self.om.ensemble([target.station]).get(target.station.code, {})
            values = [convert_f(v, event.unit) for v in (daily_extreme(s, target.station.tz, event.day, event.kind, basis=event.spec.basis) for s in members.values()) if v is not None]
            if values:
                ensemble = {"members": len(values), **{f"p{q}": round(float(np.percentile(values, q)), 1) for q in (10, 50, 90)},
                            "note": "ECMWF + GFS ensembles at the station, raw (not bias-corrected). Context only."}
        except ProviderError as error:
            ensemble = {"error": str(error)}

        nws = []
        if target.station.icao.startswith("K"):
            try:
                nws = self.nws.forecast_periods(target.station)
            except (ProviderError, KeyError) as error:
                nws = [{"error": str(error)}]

        return {
            "generated_at": now.isoformat(), "disclaimer": DISCLAIMER,
            "venue": event.venue, "event": event.event_ticker, "url": event.url, "city": city,
            "station": {"id": target.station.icao, "name": target.station.name, "timezone": target.station.tz},
            "settles_on": event.spec.id, "unit": event.unit, "kind": event.kind, "day": event.day.isoformat(),
            "mode": mode, "warnings": warnings,
            "distribution": dist.summary(),
            "inputs": {k: v for k, v in info.items() if k != "track"},
            "sides": [o.to_dict() for o in sorted(ideas, key=lambda o: -o.edge)],
            "market_implied": market_distribution(event),
            "ensemble": ensemble, "nws_forecast": nws,
            "station_track_record": {"mode": mode, "confident_hit_rate": track[0], "confident_calls": track[1],
                                     "details": cal.evaluation.get(mode) if cal else None},
            "rules": event.rules[:1200], "settlement_notes": SETTLEMENT_NOTES[event.venue],
        }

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
        return pricebacktest.load_report() or {"error": "no price backtest yet: run `caelum backtest` (or the run_backtest tool)"}

    def context(self) -> Context:
        """Backtest outputs for the scanner, cached for a minute."""
        import time

        if self._ctx_cache and time.monotonic() - self._ctx_cache[0] < 60:
            return self._ctx_cache[1]
        stacking = pricebacktest.load_stacking()
        ctx = Context(stacking.get("models", {}), pricebacktest.load_evidence(), stacking.get("maker_margin"))
        self._ctx_cache = (time.monotonic(), ctx)
        return ctx

    def structure(self, venues: tuple[str, ...] = ("kalshi", "polymarket")) -> dict:
        pairs, errors = self.open_events(venues)
        return {"generated_at": utc_now().isoformat(), "disclaimer": DISCLAIMER, **structure.signals(self, pairs), "errors": errors[:10]}

    # ------------------------------------------------------------------ internals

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
            "latest_report": None if not day_obs.latest else {"time": day_obs.latest.time.isoformat(), "temp": day_obs.latest.temp},
        })
        if observed is None and official is None:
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
        dist = conditioned_distribution(event.kind, observed, pmf, remaining, fit.error, spread, remaining_scale(left), reported=official)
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


def _parse_day(text: str | None, today: date) -> date:
    if not text or text == "today":
        return today
    if text == "tomorrow":
        return today + timedelta(days=1)
    return date.fromisoformat(text)


def _r1(value) -> float | None:
    return None if value is None else round(float(value), 1)
