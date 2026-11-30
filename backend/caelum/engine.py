"""The one object the CLI, the MCP server and the web API all talk to."""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta

import numpy as np

from caelum.calibration import EARLY_HOUR, MAX_AGE_HOURS, CalibrationStore, StationCalibration, caelum_home, calibrate_station, LeadFit
from caelum.climate import climate_day_of, climate_day_window, hours_left, standard_hour, utc_now
from caelum.http import Http, ProviderError
from caelum.model import DEFAULT_ERROR, DEFAULT_PEAK_EXCESS, Blend, Distribution, conditioned_distribution, forecast_distribution, remaining_scale, rest_of_day_extreme
from caelum.scanner import Opportunity, market_distribution, rank, score_event
from caelum.sources.kalshi import Event, Kalshi, taker_fee
from caelum.sources.nws import Nws
from caelum.sources.observations import Observations
from caelum.sources.openmeteo import MODEL_LABELS, MODELS, OpenMeteo, daily_extreme
from caelum.stations import SEED_SERIES, STATIONS, Station, find_station

DISCLAIMER = (
    "Research output, not financial advice. Caelum is read-only: it never logs in to Kalshi or places orders. "
    "Probabilities come from public forecasts and past errors; prices are a snapshot. Check the live order book and the "
    "contract rules before acting."
)
SETTLEMENT_NOTES = [
    "Kalshi settles on the value The Weather Company reports for the NWS climate station named in the rules (e.g. CLINYC = Central Park). Preliminary readings can differ by a degree from the final report.",
    "The climate day is local STANDARD time all year: during daylight saving time it runs 1:00 AM to 12:59 AM local clock time.",
    "Trading stops at 11:59 PM local time on the market date; settlement follows the next morning's data release.",
    "The official high/low comes from continuous sensor readings, so it can beat the highest hourly report by 1-2°F. Caelum measures that gap per station.",
]
STALE_MINUTES = 75
NWS_DISAGREE_F = 2.5  # °F gap between NWS forecasters and the blend that blocks a 'lock'
UNCALIBRATED = LeadFit(Blend({m: 1 / len(MODELS) for m in MODELS}, {}), DEFAULT_ERROR, 0, None, {})


class Caelum:
    def __init__(self, http: Http | None = None) -> None:
        self.http = http or Http()
        self.kalshi = Kalshi(self.http)
        self.om = OpenMeteo(self.http)
        self.obs = Observations(self.http)
        self.nws = Nws(self.http)
        self.store = CalibrationStore()
        self.series_path = caelum_home() / "series.json"

    # ------------------------------------------------------------------ markets and calibration

    def series(self) -> list[tuple[str, str, str]]:
        try:
            return [tuple(row) for row in json.loads(self.series_path.read_text())]
        except (OSError, ValueError):
            return list(SEED_SERIES)

    def markets(self, refresh: bool = False) -> dict:
        if refresh:
            found = self.kalshi.discover_series()
            if found:
                self.series_path.parent.mkdir(parents=True, exist_ok=True)
                self.series_path.write_text(json.dumps(found))
        events, errors = self.kalshi.open_events(self.series())
        return {
            "series": len(self.series()),
            "events": [
                {
                    "event": e.event_ticker, "city": STATIONS[e.station].city, "station": f"CLI{e.station}", "kind": e.kind,
                    "day": e.day.isoformat(), "brackets": len(e.brackets), "volume": round(sum(b.volume for b in e.brackets)),
                }
                for e in events if e.station in STATIONS
            ],
            "errors": errors,
        }

    def stale_stations(self) -> list[str]:
        return [c for c in sorted(STATIONS) if not ((cal := self.store.load(c, "high")) and cal.age_hours() < MAX_AGE_HOURS)]

    def calibration(self, code: str, kind: str, build: bool = True) -> StationCalibration | None:
        cal = self.store.load(code, kind)
        if (cal is None or cal.age_hours() > MAX_AGE_HOURS) and build:
            built = calibrate_station(STATIONS[code], self.om, self.obs)
            self.store.save(code, built)
            cal = built[kind]
        return cal

    def calibrate(self, codes: list[str] | None = None, force: bool = False, workers: int = 4) -> dict:
        codes = codes or sorted(STATIONS)
        done, failed, skipped = [], {}, []

        def work(code):
            if not force:
                cal = self.store.load(code, "high")
                if cal and cal.age_hours() < MAX_AGE_HOURS:
                    return code, "fresh"
            self.store.save(code, calibrate_station(STATIONS[code], self.om, self.obs))
            return code, "built"

        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {code: pool.submit(work, code) for code in codes}
            for code, future in futures.items():
                try:
                    (done if future.result()[1] == "built" else skipped).append(code)
                except Exception as error:  # one bad station must not stop the rest
                    failed[code] = str(error)
        return {"built": done, "already_fresh": skipped, "failed": failed, "track_record": self.track_record()["overall"]}

    # ------------------------------------------------------------------ scanning

    def scan(
        self,
        day: str = "all",
        kind: str = "all",
        cities: list[str] | None = None,
        min_edge: float = 0.02,
        tier: str | None = None,
        sort: str = "tier",
        limit: int = 15,
        build: bool = True,
    ) -> dict:
        """Rank contract sides across all open temperature events.

        build=False never blocks on downloading calibration history; stations without a
        fresh calibration use wide default errors (and can never be a 'lock').
        """
        now = utc_now()
        wanted = {_station(c).code for c in cities} if cities else None
        events, errors = self.kalshi.open_events(self.series())
        events = [
            e for e in events
            if e.station in STATIONS
            and (kind == "all" or e.kind == kind)
            and (wanted is None or e.station in wanted)
            and _day_matches(e, day, now)
        ]
        stations = sorted({e.station for e in events})
        calibrations, cal_errors = self._calibrations(stations, {e.kind for e in events}, build)
        context = self._live_context([STATIONS[c] for c in stations], now)
        errors += context["errors"] + cal_errors

        scored: list[Opportunity] = []
        for event in events:
            cal = calibrations.get((event.station, event.kind))
            try:
                dist, mode, info, warnings = self._model_event(event, cal, context, now)
            except (ValueError, ProviderError) as error:
                errors.append(f"{event.event_ticker}: {error}")
                continue
            scored += score_event(event, STATIONS[event.station].city, dist, mode, cal, warnings, track=info.get("track"))

        picked = rank(scored, min_edge, tier, sort, limit)
        return {
            "generated_at": now.isoformat(),
            "disclaimer": DISCLAIMER,
            "summary": {
                "events_scanned": len(events),
                "cities": len(stations),
                "sides_scored": len(scored),
                "shown": len(picked),
                "locks": sum(1 for o in scored if o.tier == "lock" and o.edge >= min_edge),
                "positive_edge": sum(1 for o in scored if o.edge > 0),
            },
            "opportunities": [o.to_dict() for o in picked],
            "how_to_read": "edge = model probability - ask - fee (dollars per $1 contract). tier 'lock' needs 95%+ model probability AND a 95%+ backtested hit rate for that station and situation. Use analyze_event before acting on any idea.",
            "errors": errors,
        }

    def analyze(self, event_ticker: str) -> dict:
        """Everything Caelum knows about one event, for a careful decision."""
        now = utc_now()
        event = self.kalshi.event(event_ticker.strip().upper())
        station = STATIONS[event.station]
        cal = self.calibration(event.station, event.kind)
        context = self._live_context([station], now)
        dist, mode, info, warnings = self._model_event(event, cal, context, now)
        track = info.get("track", (None, 0))

        brackets = []
        for b in event.brackets:
            p = dist.prob_range(b.low, b.high)
            brackets.append({
                "ticker": b.ticker, "bracket": b.label, "model_probability": round(p, 4),
                "yes_bid": b.yes_bid, "yes_ask": b.yes_ask, "no_bid": b.no_bid, "no_ask": b.no_ask,
                "yes_edge": round(p - b.yes_ask - _fee(b.yes_ask), 4) if 0 < b.yes_ask < 1 else None,
                "no_edge": round((1 - p) - b.no_ask - _fee(b.no_ask), 4) if 0 < b.no_ask < 1 else None,
                "volume": b.volume, "open_interest": b.open_interest,
            })

        ensemble = {}
        try:
            members = self.om.ensemble([station]).get(station.code, {})
            values = [v for v in (daily_extreme(s, station.tz, event.day, event.kind) for s in members.values()) if v is not None]
            if values:
                ensemble = {
                    "members": len(values),
                    "p10_f": round(float(np.percentile(values, 10)), 1),
                    "p50_f": round(float(np.percentile(values, 50)), 1),
                    "p90_f": round(float(np.percentile(values, 90)), 1),
                    "note": "ECMWF + GFS ensembles at the station, raw (not bias-corrected). Context only.",
                }
        except ProviderError as error:
            ensemble = {"error": str(error)}

        try:
            nws = self.nws.forecast_periods(station)
        except (ProviderError, KeyError) as error:
            nws = [{"error": str(error)}]

        return {
            "generated_at": now.isoformat(),
            "disclaimer": DISCLAIMER,
            "event": event.event_ticker,
            "city": station.city,
            "station": {"cli": f"CLI{station.code}", "icao": station.icao, "name": station.name, "timezone": station.tz},
            "kind": event.kind,
            "day": event.day.isoformat(),
            "mode": mode,
            "warnings": warnings,
            "distribution": dist.summary(),
            "inputs": {k: v for k, v in info.items() if k != "track"},
            "brackets": brackets,
            "market_implied": market_distribution(event),
            "ensemble": ensemble,
            "nws_forecast": nws,
            "station_track_record": {
                "mode": mode, "confident_hit_rate": track[0], "confident_calls": track[1],
                "details": cal.evaluation.get(mode) if cal and mode in cal.evaluation else None,
            },
            "rules": event.rules,
            "settlement_notes": SETTLEMENT_NOTES,
        }

    def observations(self, city: str) -> dict:
        station = _station(city)
        now = utc_now()
        metars = self.obs.metars([station], hours=30).get(station.icao, [])
        today = climate_day_of(station.tz, now)
        day_obs = self.obs.day(station, today, metars)
        out = {
            "station": {"cli": f"CLI{station.code}", "icao": station.icao, "name": station.name},
            "climate_day": today.isoformat(),
            "hours_left_in_day": round(hours_left(station.tz, today, now), 1),
            "high_so_far_f": day_obs.max_f,
            "low_so_far_f": day_obs.min_f,
            "six_hour_max_f": _r1(day_obs.six_hour_max_f),
            "six_hour_min_f": _r1(day_obs.six_hour_min_f),
            "reports_today": len(day_obs.reports),
            "latest": None if not day_obs.latest else {
                "time": day_obs.latest.time.isoformat(), "temp_f": day_obs.latest.temp_f, "raw": day_obs.latest.raw,
                "age_minutes": round(day_obs.age_minutes(now) or 0),
            },
            "recent_reports": [{"time": r.time.isoformat(), "temp_f": r.temp_f} for r in day_obs.reports[-12:]],
        }
        try:
            reports = self.obs.climate_reports(station, today.year)
            out["climate_reports"] = [
                {"day": d.isoformat(), "high_f": r.high, "low_f": r.low, "high_time": r.high_time, "low_time": r.low_time,
                 "issued": r.issued.isoformat() if r.issued else None, "final": r.is_final(climate_day_window(station.tz, d)[1])}
                for d, r in sorted(reports.items())[-3:]
            ]
        except ProviderError as error:
            out["climate_reports"] = {"error": str(error)}
        return out

    def forecasts(self, city: str, day: str | None = None) -> dict:
        station = _station(city)
        now = utc_now()
        today = climate_day_of(station.tz, now)
        target = _parse_day(day, today)
        series = self.om.hourly_forecasts([station]).get(station.code, {})
        out = {"station": f"CLI{station.code}", "city": station.city, "day": target.isoformat(), "models": {}, "blend": {}}
        for kind in ("high", "low"):
            raw = {m: daily_extreme(s, station.tz, target, kind) for m, s in series.items()}
            out["models"][kind] = {MODEL_LABELS[m]: _r1(v) for m, v in raw.items() if v is not None}
            cal = self.store.load(station.code, kind)
            fit = cal.leads.get(min(max((target - today).days, 0), 1)) if cal else None
            value, spread, used = (fit or UNCALIBRATED).blend.combine({m: v for m, v in raw.items() if v is not None})
            out["blend"][kind] = {"value_f": _r1(value), "model_spread_f": _r1(spread), "models_used": used, "calibrated": fit is not None}
        return out

    def track_record(self, city: str | None = None, kind: str | None = None) -> dict:
        codes = [_station(city).code] if city else sorted(STATIONS)
        kinds = [kind] if kind else ["high", "low"]
        rows, totals = [], {}
        for code in codes:
            for k in kinds:
                cal = self.store.load(code, k)
                if not cal:
                    continue
                row = {"station": f"CLI{code}", "city": STATIONS[code].city, "kind": k, "built_at": cal.built_at}
                for mode in ("next_day", "same_day", "intraday"):
                    ev = cal.evaluation.get(mode, {})
                    conf = ev.get("confident", {})
                    row[mode] = {"mae_f": ev.get("mae_f"), "brier": ev.get("brier"), "confident_calls": conf.get("n"), "confident_hit_rate": conf.get("rate")}
                    t = totals.setdefault(mode, {"calls": 0, "hits": 0, "mae": []})
                    t["calls"] += conf.get("n") or 0
                    t["hits"] += conf.get("hits") or 0
                    if ev.get("mae_f") is not None:
                        t["mae"].append(ev["mae_f"])
                lead1 = cal.leads.get(1)
                if lead1:
                    best = min(lead1.mae_models.items(), key=lambda kv: kv[1]) if lead1.mae_models else None
                    row["next_day_blend_vs_best_model"] = {
                        "blend_mae_f": lead1.mae_blend,
                        "best_single_model": MODEL_LABELS.get(best[0], best[0]) if best else None,
                        "best_single_model_mae_f": round(best[1], 3) if best else None,
                    }
                rows.append(row)
        overall = {
            mode: {
                "confident_calls": t["calls"],
                "confident_hit_rate": round(t["hits"] / t["calls"], 4) if t["calls"] else None,
                "mean_mae_f": round(sum(t["mae"]) / len(t["mae"]), 3) if t["mae"] else None,
            }
            for mode, t in totals.items()
        }
        return {
            "overall": overall,
            "stations": rows,
            "method": "Walk-forward backtest over the last 90 days: each day predicted only from earlier data, scored on six Kalshi-shaped brackets. 'confident' = calls at 95%+ probability.",
            "missing": [f"CLI{c}" for c in codes if not self.store.load(c, kinds[0])],
        }

    # ------------------------------------------------------------------ internals

    def _calibrations(self, codes: list[str], kinds: set[str], build: bool = True) -> tuple[dict, list[str]]:
        stale = [c for c in codes if not (self.store.load(c, "high") and self.store.load(c, "high").age_hours() < MAX_AGE_HOURS)]
        errors = []
        if stale and build:
            result = self.calibrate(stale, force=True)
            errors = [f"calibration {code}: {msg}" for code, msg in result["failed"].items()]
        return {(c, k): self.store.load(c, k) for c in codes for k in kinds}, errors

    def _live_context(self, stations: list[Station], now: datetime) -> dict:
        errors = []
        with ThreadPoolExecutor(max_workers=2) as pool:
            fc_future = pool.submit(self.om.hourly_forecasts, stations)
            metar_future = pool.submit(self.obs.metars, stations, 30)
            try:
                forecasts = fc_future.result()
            except ProviderError as error:
                forecasts, errors = {}, errors + [f"forecasts: {error}"]
            try:
                metars = metar_future.result()
            except ProviderError as error:
                metars, errors = {}, errors + [f"observations: {error}"]
        nws_highs = {}
        with ThreadPoolExecutor(max_workers=8) as pool:
            for station, result in zip(stations, pool.map(self._nws_highs, stations)):
                if result:
                    nws_highs[station.code] = result
        return {"forecasts": forecasts, "metars": metars, "nws_highs": nws_highs, "errors": errors, "climate_reports": {}}

    def _nws_highs(self, station: Station) -> dict:
        try:
            return self.nws.daytime_highs(station)
        except (ProviderError, KeyError, ValueError):
            return {}

    def _climate_report(self, station: Station, day: date, context: dict):
        """The latest official climate report for a station and date (one request per date, all stations)."""
        if day not in context["climate_reports"]:
            try:
                context["climate_reports"][day] = self.obs.climate_reports_on(day)
            except ProviderError as error:
                context["climate_reports"][day] = {}
                context["errors"].append(f"climate reports: {error}")
        return context["climate_reports"][day].get(station.icao)

    def _model_event(self, event: Event, cal: StationCalibration | None, context: dict, now: datetime) -> tuple[Distribution, str, dict, list[str]]:
        station = STATIONS[event.station]
        today = climate_day_of(station.tz, now)
        lead = (event.day - today).days
        left = hours_left(station.tz, event.day, now)
        start, end = climate_day_window(station.tz, event.day)
        warnings: list[str] = []
        if cal is None:
            warnings.append("station not calibrated yet: using wide default errors")
        early = lead == 0 and standard_hour(station.tz, now) < EARLY_HOUR
        fit_lead = 1 if lead >= 1 or early else 0
        fit = (cal.leads.get(fit_lead) if cal else None) or UNCALIBRATED
        series = context["forecasts"].get(station.code, {})
        daily = {m: daily_extreme(s, station.tz, event.day, event.kind) for m, s in series.items()}
        daily = {m: v for m, v in daily.items() if v is not None}
        value, spread, used = fit.blend.combine(daily)
        info: dict = {
            "lead_days": lead,
            "hours_left_in_day": round(left, 1),
            "model_forecasts_f": {MODEL_LABELS[m]: round(v, 1) for m, v in daily.items()},
            "blend_f": _r1(value),
            "model_spread_f": _r1(spread),
            "models_used": used,
            "error_model": "day-ahead" if fit_lead == 1 else "same-day",
        }
        nws_high = context.get("nws_highs", {}).get(station.code, {}).get(event.day)
        if event.kind == "high" and nws_high is not None and value is not None:
            info["nws_forecast_high_f"] = nws_high
            if abs(nws_high - value) >= NWS_DISAGREE_F:
                warnings.append(f"NWS forecasters say {nws_high}°F vs model blend {value:.1f}°F")

        def track(mode: str):
            hour = standard_hour(station.tz, now) if lead == 0 else None
            return cal.confident_rate(mode, hour) if cal else (None, 0)

        report = self._climate_report(station, event.day, context) if lead <= 0 and now > start + timedelta(hours=10) else None
        official = None if report is None else (report.high if event.kind == "high" else report.low)
        if report is not None and official is not None and report.is_final(end):
            info.update({"final_climate_report_f": official, "track": (None, 0)})
            probs = {official: 0.96, official - 1: 0.02, official + 1: 0.02}  # room for source/rounding differences
            values = np.array(sorted(probs))
            return Distribution(values, np.array([probs[v] for v in values])), "reported", info, warnings + [
                "the final NWS climate report is out; Kalshi settles on The Weather Company's value, which normally matches"
            ]

        if used < 3:
            raise ValueError(f"only {used} weather models available for {station.city}")
        if used < 6:
            warnings.append(f"only {used} of {len(MODELS)} models available")

        if lead >= 1:
            info["track"] = track("next_day")
            return forecast_distribution(value, fit.error, spread, scale=1.0 if lead == 1 else 1.25), "next_day", info, warnings

        day_obs = self.obs.day(station, event.day, context["metars"].get(station.icao, []))
        covered = report.covers_until() if report is not None and official is not None else None
        if covered is not None:
            late = [r.temp_f for r in day_obs.reports if r.time > covered]
            observed = (max(late) if event.kind == "high" else min(late)) if late else None
            info["preliminary_climate_report_f"] = official
            info["preliminary_report_covers_until"] = covered.isoformat()
        else:
            official = None
            observed = day_obs.max_f if event.kind == "high" else day_obs.min_f
        info.update({
            "observed_so_far_f": day_obs.max_f if event.kind == "high" else day_obs.min_f,
            "reports_today": len(day_obs.reports),
            "latest_report": None if not day_obs.latest else {"time": day_obs.latest.time.isoformat(), "temp_f": day_obs.latest.temp_f},
        })
        if observed is None and official is None:
            warnings.append("no observations yet today")
            info["track"] = track("same_day")
            return forecast_distribution(value, fit.error, spread), "same_day", info, warnings

        age = day_obs.age_minutes(now)
        if left > 0 and age is not None and age > STALE_MINUTES:
            warnings.append(f"latest observation is {round(age)} minutes old")
        if left > 0 and len(day_obs.reports) < max(3, int((24 - left) * 0.8)):
            warnings.append(f"only {len(day_obs.reports)} reports so far today")
        cut = max(now, start)
        window = (cut - timedelta(hours=2), end + timedelta(hours=1))
        blended = fit.blend.combine_series({m: [(t, v) for t, v in s if window[0] <= t <= window[1]] for m, s in series.items()})
        latest = (day_obs.latest.time, day_obs.latest.temp_f) if day_obs.latest else None
        remaining = rest_of_day_extreme(blended, latest, cut, end, event.kind) if left > 0 else None
        info["rest_of_day_forecast_f"] = _r1(remaining)
        pmf = cal.peak_excess if cal else DEFAULT_PEAK_EXCESS
        dist = conditioned_distribution(event.kind, observed, pmf, remaining, fit.error, spread, remaining_scale(left), reported=official)
        info["track"] = track("intraday")
        return dist, "intraday", info, warnings


def _day_matches(event: Event, day: str, now: datetime) -> bool:
    today = climate_day_of(STATIONS[event.station].tz, now)
    if day == "today":
        return event.day <= today
    if day == "tomorrow":
        return event.day == today + timedelta(days=1)
    return True


def _station(city: str | None) -> Station:
    station = find_station(city or "")
    if station is None:
        raise ValueError(f"unknown city or station '{city}'. Known: " + ", ".join(sorted(s.city for s in STATIONS.values())))
    return station


def _parse_day(text: str | None, today: date) -> date:
    if not text or text == "today":
        return today
    if text == "tomorrow":
        return today + timedelta(days=1)
    return date.fromisoformat(text)


def _fee(price: float) -> float:
    return taker_fee(price)


def _r1(value) -> float | None:
    return None if value is None else round(float(value), 1)
