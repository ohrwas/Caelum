"""Offline tests for Caelum's pure logic: no network access."""

from datetime import date, datetime, timedelta, timezone

import anyio
import numpy as np
import pandas as pd
import pytest

from caelum import pricebacktest as pb
from caelum.calibration import Score, StationCalibration, fit_lead, kalshi_like_brackets, synthetic_brackets
from caelum.climate import climate_day_of, day_window, hours_left, in_unit, round_half_up, whole_f_from_c
from caelum.connect import connect
from caelum.markets import KALSHI_FEES, Bracket, Event, Fees, Spec
from caelum.model import DEFAULT_ERROR, DEFAULT_PEAK_EXCESS, ErrorModel, conditioned_distribution, forecast_distribution, peak_excess_pmf, rest_of_day_extreme
from caelum.scanner import Context, maker_quote, rank, score_event
from caelum.sources.kalshi import event_day, parse_bracket, taker_fee
from caelum.sources.observations import Observations, is_routine, metar_temp_c
from caelum.sources.polymarket import parse_event, parse_range, winning_bracket
from caelum.stations import STATIONS, find_station
from caelum.structure import _monotone, bracket_sums, implied_mean_f
from caelum.watch import Watcher

UTC = timezone.utc
SHARP = ErrorModel(tuple([0.0] * 101), 1.0, kernel_sd=0.25, tail_weight=0.0)


# ---------------------------------------------------------------- days, units, rounding


def test_lst_day_ignores_daylight_saving():
    start, end = day_window("America/New_York", date(2026, 7, 4), "lst")
    assert start == datetime(2026, 7, 4, 5, 0, tzinfo=UTC) and end - start == timedelta(days=1)


def test_local_day_follows_daylight_saving():
    start, end = day_window("America/New_York", date(2026, 7, 4), "local")
    assert start == datetime(2026, 7, 4, 4, 0, tzinfo=UTC)
    short_start, short_end = day_window("America/New_York", date(2026, 3, 8), "local")  # spring forward
    assert short_end - short_start == timedelta(hours=23)


def test_day_of_and_hours_left():
    moment = datetime(2026, 11, 30, 4, 59, tzinfo=UTC)
    assert climate_day_of("America/New_York", moment) == date(2026, 11, 29)
    assert hours_left("America/New_York", date(2026, 11, 29), moment) == pytest.approx(1 / 60)


def test_rounding_matches_venue_rules():
    assert round_half_up(64.5) == 65 and round_half_up(-8.5) == -8
    assert in_unit(18.3, "F") == 65 and in_unit(17.8, "F") == 64  # Polymarket's own examples
    assert in_unit(16.5, "C") == 17 and in_unit(-1.7, "C") == -2
    assert whole_f_from_c(14.4) == 58


def test_metar_parsing_prefers_t_group_and_detects_specials():
    assert metar_temp_c("METAR KLGA 011251Z 10SM 12/09 A3001 RMK AO2 T01220089") == 12.2
    assert metar_temp_c("METAR KORD 011251Z 10SM M02/M07 A3001 RMK AO2 T10171072") == -1.7
    assert metar_temp_c("EGLC 280050Z AUTO 10009KT 9999 OVC014 05/02 Q1022") == 5
    assert metar_temp_c("EGLC 280050Z AUTO M01/M03 Q1022") == -1
    assert not is_routine("SPECI KLGA 011305Z ...") and is_routine("KLGA 011251Z ...")


def test_observation_time_beats_rounded_report_time():
    from caelum.sources.observations import observed_at

    item = {"obsTime": 1796018580, "reportTime": "2026-11-30T06:00:00.000Z"}  # observed 05:23Z, reported as 06:00Z
    assert observed_at(item) == datetime.fromtimestamp(1796018580, UTC)
    assert observed_at({"reportTime": "2026-11-30T06:00:00.000Z"}) == datetime(2026, 11, 30, 6, tzinfo=UTC)


def test_find_station():
    assert find_station("KNYC").code == "NYC" and find_station("CLIMDW").code == "MDW"
    assert find_station("chicago").code == "MDW" and find_station("nowhere") is None


# ---------------------------------------------------------------- venues


def test_kalshi_brackets_and_fees():
    above = parse_bracket({"ticker": "A", "strike_type": "greater", "floor_strike": 64, "yes_ask_dollars": "0.10"})
    below = parse_bracket({"ticker": "B", "strike_type": "less", "cap_strike": 57})
    middle = parse_bracket({"ticker": "C", "strike_type": "between", "floor_strike": 63, "cap_strike": 64})
    assert (above.low, above.high) == (65, None) and (below.low, below.high) == (None, 56) and (middle.low, middle.high) == (63, 64)
    assert taker_fee(0.50) == 0.02 and taker_fee(0.95) == 0.01 and KALSHI_FEES.maker(0.5) == 0.0
    assert event_day("KXHIGHNY-26NOV30") == date(2026, 11, 30)


def test_polymarket_fee_is_tiny_and_unrounded():
    fees = Fees(taker_rate=0.01, exponent=1.0)
    assert fees.taker(0.5) == pytest.approx(0.0025) and fees.maker(0.5) == 0.0


def test_polymarket_range_parsing():
    assert parse_range("48-49°F") == (48, 49, "F")
    assert parse_range("37°F or below") == (None, 37, "F")
    assert parse_range("56°F or higher") == (56, None, "F")
    assert parse_range("-1°C or below") == (None, -1, "C")
    assert parse_range("8°C") == (8, 8, "C")
    assert parse_range("nonsense") is None


def _poly_raw():
    markets = []
    for title, price in (("7°C or below", "0"), ("8°C", "1"), ("9°C or higher", "0")):
        markets.append({"groupItemTitle": title, "slug": title, "clobTokenIds": '["111", "222"]', "bestBid": 0.30, "bestAsk": 0.34,
                        "outcomePrices": f'["{price}", "{1 - int(price)}"]', "volume": "100", "feesEnabled": True,
                        "feeSchedule": {"exponent": 1, "rate": 0.01, "takerOnly": True, "rebateRate": 0.25}})
    return {"title": "Highest temperature in London on December 1?", "slug": "highest-temperature-in-london-on-december-1-2026",
            "description": "highest temperature reported at London City Airport (EGLC) on 1 Dec", "endDate": "2026-12-01T12:00:00Z", "markets": markets}


def test_polymarket_event_parsing():
    event, city = parse_event(_poly_raw())
    assert (event.venue, event.station, event.kind, event.day, event.unit, city) == ("polymarket", "EGLC", "high", date(2026, 12, 1), "C", "London")
    assert event.spec == Spec("metar", "local", "C") and event.brackets[1].no_ask == pytest.approx(0.70)
    assert winning_bracket(_poly_raw()) == "8°C"


# ---------------------------------------------------------------- model


def test_forecast_distribution_is_centered_and_normalized():
    dist = forecast_distribution(60.0, DEFAULT_ERROR, None)
    assert dist.probs.sum() == pytest.approx(1.0) and abs(dist.mean - 60.0) < 0.3


def test_disagreeing_models_widen_the_distribution():
    assert forecast_distribution(60.0, DEFAULT_ERROR, 4.0).prob_range(59, 61) < forecast_distribution(60.0, DEFAULT_ERROR, 0.5).prob_range(59, 61)


def test_settlement_day_bounds():
    high = conditioned_distribution("high", 58, DEFAULT_PEAK_EXCESS, 52.0, DEFAULT_ERROR, None, 0.4)
    low = conditioned_distribution("low", 40, DEFAULT_PEAK_EXCESS, 46.0, DEFAULT_ERROR, None, 0.5)
    exact = conditioned_distribution("high", 12, {0: 1.0}, None, DEFAULT_ERROR, None, 0.4)  # METAR-settled, day over
    assert high.prob_range(None, 57) == pytest.approx(0.0, abs=1e-9)
    assert low.prob_range(41, None) == pytest.approx(0.0, abs=1e-9)
    assert exact.prob_range(12, 12) == pytest.approx(1.0)


def test_preliminary_report_is_a_hard_bound():
    dist = conditioned_distribution("low", None, DEFAULT_PEAK_EXCESS, None, DEFAULT_ERROR, None, 0.4, reported=62)
    assert dist.prob_range(62, 62) == pytest.approx(1.0)


def test_rest_of_day_nowcast_carries_the_current_error_forward():
    now, end = datetime(2026, 11, 30, 5, 5, tzinfo=UTC), datetime(2026, 11, 30, 6, 0, tzinfo=UTC)
    blended = [(datetime(2026, 11, 30, h, tzinfo=UTC), v) for h, v in ((4, 59.0), (5, 57.0), (6, 55.0))]
    plain = rest_of_day_extreme(blended, None, now, end, "low")
    colder = rest_of_day_extreme(blended, (datetime(2026, 11, 30, 4, 53, tzinfo=UTC), 55), now, end, "low")
    assert plain == pytest.approx(55.0) and colder < plain


def test_peak_excess_keeps_a_floor_on_rare_gaps():
    pmf = peak_excess_pmf([0] * 50)
    assert pmf[1] > 0 and pmf[2] > 0 and sum(pmf.values()) == pytest.approx(1.0)


# ---------------------------------------------------------------- calibration


def test_fit_lead_learns_a_model_lean():
    start = date(2025, 1, 1)
    rows = [(start + timedelta(days=i), 50 + i % 7, {"warm": 53.0 + i % 7, "cold": 49.0 + i % 7, "ok": 50.2 + i % 7}) for i in range(200)]
    fit = fit_lead(rows)
    assert fit.blend.biases["warm"] == pytest.approx(-3.0, abs=0.01)
    value, _, used = fit.blend.combine({"warm": 63.0, "cold": 59.0, "ok": 60.2})
    assert used == 3 and value == pytest.approx(60.0, abs=0.05)


@pytest.mark.parametrize("spec", [Spec("cli", "lst", "F"), Spec("metar", "local", "F"), Spec("metar", "local", "C")])
def test_synthetic_brackets_cover_every_value_once(spec):
    brackets = synthetic_brackets(20, spec)
    for v in range(-10, 50):
        assert sum(1 for lo, hi in brackets if (lo is None or v >= lo) and (hi is None or v <= hi)) == 1
    assert len(kalshi_like_brackets(60)) == 6


def test_score_counts_confident_calls_both_ways():
    score = Score()
    for p, outcome in ((0.98, True), (0.01, False), (0.97, False), (0.5, True)):
        score.add(p, outcome)
    d = score.to_dict()
    assert (d["confident"]["n"], d["confident"]["hits"]) == (3, 2)


def test_confident_rate_uses_the_matching_hour():
    evaluation = {"intraday": {"confident": {"rate": 0.9, "n": 900}},
                  "intraday_by_hour": {"13": {"confident": {"rate": 0.99, "n": 300}}, "16": {"confident": {"rate": 0.97, "n": 300}}},
                  "next_day": {"confident": {"rate": 0.96, "n": 80}}}
    cal = StationCalibration("NYC", "high", datetime.now(UTC).isoformat(), {}, {}, evaluation)
    assert cal.confident_rate("intraday", 14.5) == (0.99, 300)
    assert cal.confident_rate("intraday", 0.5) == (0.96, 80)  # before the first checkpoint: judged like a day-ahead call


# ---------------------------------------------------------------- scanner


def _event(yes_ask=0.90, no_ask=0.12, yes_bid=0.88, volume=500, venue="kalshi"):
    bracket = Bracket("T-B59.5", "59-60°F", 59, 60, yes_bid, yes_ask, 1 - yes_ask, no_ask, 100, 100, volume)
    return Event(venue, "KXHIGHNY-26NOV30", "KXHIGHNY", "high", "NYC", date(2026, 11, 30), "", "", brackets=[bracket])


def _calibration(rate=0.99, n=200):
    return StationCalibration("NYC", "high", datetime.now(UTC).isoformat(), {}, {}, {"next_day": {"confident": {"rate": rate, "n": n}}})


def test_edge_is_probability_minus_ask_minus_fee_and_lock_needs_evidence():
    dist = forecast_distribution(59.5, SHARP, None)
    yes = next(o for o in score_event(_event(), "NYC", dist, "next_day", None, _calibration(), []) if o.side == "YES")
    assert yes.edge == pytest.approx(yes.probability - 0.90 - taker_fee(0.90), abs=1e-4) and yes.tier == "lock"
    thin = score_event(_event(), "NYC", dist, "next_day", None, _calibration(n=5), [])
    stale = score_event(_event(), "NYC", dist, "next_day", None, _calibration(), ["latest observation is 120 minutes old"])
    assert all(o.tier != "lock" for o in thin + stale)


def test_market_aware_probability_and_proven_tier():
    dist = forecast_distribution(59.5, SHARP, None)
    stacking = {"kalshi:next_day": {"intercept": 0.0, "coef_model": 0.5, "coef_market": 0.5}}
    evidence = [{"venue": "kalshi", "mode": "next_day", "hour": 10, "price_bucket": "(0.25, 0.5]", "edge_bucket": "(0.2, 1.0]",
                 "trades": 80, "win_rate": 0.7, "roi": 0.3, "roi_90ci": [0.1, 0.5]}]
    ideas = score_event(_event(yes_ask=0.30, yes_bid=0.28, no_ask=0.72), "NYC", dist, "next_day", 16, _calibration(), [], Context(stacking, evidence))
    yes = next(o for o in ideas if o.side == "YES")
    assert 0.29 < yes.probability < yes.model_probability  # pulled toward the market
    assert yes.tier == "proven" and yes.evidence["trades"] == 80
    assert any("disagreement" in w for w in yes.warnings)


def test_maker_quote_improves_the_book_without_crossing():
    assert maker_quote(0.60, 0.40, 0.55, 0.04) is None  # would cross the ask
    assert maker_quote(0.60, 0.40, 0.70, 0.04)["bid"] == 0.56
    assert maker_quote(0.42, 0.40, 0.70, 0.04) is None


def test_rank_filters_and_orders():
    ideas = score_event(_event(yes_ask=0.10, yes_bid=0.08, no_ask=0.92), "NYC", forecast_distribution(59.5, DEFAULT_ERROR, None), "next_day", None, None, [])
    picked = rank(ideas, 0.0, None, "edge", 10)
    assert [o.rank for o in picked] == list(range(1, len(picked) + 1)) and all(o.edge >= 0 for o in picked)


# ---------------------------------------------------------------- structure


def _bracket(low, high, bid, ask, label=""):
    return Bracket(label or f"{low}-{high}", label, low, high, bid, ask, round(1 - ask, 2), round(1 - bid, 2), None, None, 100)


def test_bracket_sum_arbitrage_detects_cheap_yes_set():
    cheap = Event("polymarket", "e", "s", "high", "EGLC", date(2026, 12, 1), "", "", fees=Fees(0.01),
                  brackets=[_bracket(None, 7, 0.2, 0.25), _bracket(8, 8, 0.3, 0.33), _bracket(9, None, 0.3, 0.34)])
    fair = Event("polymarket", "f", "s", "high", "EGLC", date(2026, 12, 1), "", "", fees=Fees(0.01),
                 brackets=[_bracket(None, 7, 0.3, 0.35), _bracket(8, 8, 0.3, 0.35), _bracket(9, None, 0.3, 0.35)])
    found = bracket_sums([cheap, fair])
    assert len(found) == 1 and found[0]["event"] == "e" and found[0]["locked_profit"] > 0


def test_same_station_rule_check_flags_impossible_prices():
    kalshi = Event("kalshi", "KXHIGHMIA-26DEC01", "KXHIGHMIA", "high", "MIA", date(2026, 12, 1), "", "",
                   brackets=[_bracket(None, 79, 0.75, 0.77), _bracket(80, None, 0.20, 0.22)])
    poly = Event("polymarket", "highest-temperature-in-miami-on-december-1-2026", "s", "high", "KMIA", date(2026, 12, 1), "", "",
                 spec=Spec("metar", "local", "F"), brackets=[_bracket(None, 79, 0.40, 0.42), _bracket(80, None, 0.58, 0.60)])
    check = _monotone(kalshi, poly)
    assert check["violations"] and check["violations"][0]["at_least_f"] == 80
    assert implied_mean_f(kalshi) < implied_mean_f(poly)


# ---------------------------------------------------------------- price backtest


def _samples(n_days=40, informative=True, seed=1):
    rng = np.random.default_rng(seed)
    rows = []
    for d in range(n_days):
        day = (date(2026, 8, 1) + timedelta(days=d)).isoformat()
        for i in range(20):
            truth_p = rng.uniform(0.05, 0.95)
            result = int(rng.uniform() < truth_p)
            market = float(np.clip(truth_p + rng.normal(0, 0.15), 0.02, 0.98))
            model = float(np.clip((truth_p if informative else rng.uniform(0.05, 0.95)) + rng.normal(0, 0.05), 0.01, 0.99))
            rows.append({"venue": "kalshi", "key": "k", "kind": "high", "event": f"E{d}", "ticker": f"E{d}-{i}", "day": day,
                         "t": d * 86400 + i, "mode": "next_day", "hour": 16, "hours_to_close": 20, "low": 1, "high": 2,
                         "p_model": model, "bid": max(0.0, market - 0.01), "ask": min(1.0, market + 0.01), "result": result,
                         "trade_low": market - 0.05, "trade_high": market + 0.05, "fee_rate": 0.07, "fee_exp": 1.0, "fee_round": True})
    return pd.DataFrame(rows)


def test_stacking_finds_information_only_when_it_exists():
    _, useful = pb.fit_stacking(_samples(informative=True))
    _, useless = pb.fit_stacking(_samples(informative=False, seed=2))
    good, bad = useful["kalshi:next_day"], useless["kalshi:next_day"]
    assert good["coef_model"] > 0.5 and good["oos_log_loss"]["combined"] < good["oos_log_loss"]["market"]
    assert abs(bad["coef_model"]) < good["coef_model"]


def test_taker_and_maker_accounting():
    df = _samples()
    sides = pb.sides(df, "p_model")
    row = sides.iloc[0]
    assert row["pnl"] == pytest.approx(row["win"] - row["price"] - row["fee"])
    picked = pb.first_signals(sides[sides["edge"] >= 0.05])
    assert not picked.duplicated(["ticker", "side"]).any()
    summary = pb.summarize(picked)
    assert summary["trades"] == len(picked) and summary["roi"] > 0  # informative model beats a noisy market
    makers = pb.maker_trades(df, "p_model", 0.04)
    assert (makers["fee"] == 0).all() and ((makers["price"] > 0) & (makers["price"] < 1)).all()


def test_evidence_lookup_matches_bucket_and_hour():
    evidence = [{"venue": "kalshi", "mode": "intraday", "hour": 13, "price_bucket": "(0.25, 0.5]", "edge_bucket": "(0.05, 0.1]", "trades": 40},
                {"venue": "kalshi", "mode": "intraday", "hour": 19, "price_bucket": "(0.25, 0.5]", "edge_bucket": "(0.05, 0.1]", "trades": 50}]
    assert pb.find_evidence(evidence, "kalshi", "intraday", 15.0, 0.40, 0.07)["hour"] == 13
    assert pb.find_evidence(evidence, "kalshi", "intraday", 20.0, 0.40, 0.07)["hour"] == 19
    assert pb.find_evidence(evidence, "polymarket", "intraday", 15.0, 0.40, 0.07) is None


# ---------------------------------------------------------------- observations


def test_day_observations_respect_the_window_and_routine_rule():
    station = STATIONS["NYC"]
    metars = [
        {"reportTime": "2026-11-29T04:51:00Z", "temp": 20.0, "rawOb": "METAR KNYC 290451Z 20/10 RMK T02000100"},  # previous day
        {"reportTime": "2026-11-29T05:51:00Z", "temp": 10.0, "maxT": 25.0, "rawOb": "METAR KNYC 290551Z 10/05"},  # 6h window starts before the day
        {"reportTime": "2026-11-29T17:51:00Z", "temp": 14.4, "maxT": 14.6, "rawOb": "METAR KNYC 291751Z 14/09 RMK T01440089"},
        {"reportTime": "2026-11-29T18:10:00Z", "temp": 15.6, "rawOb": "SPECI KNYC 291810Z 16/09 RMK T01560089"},
    ]
    day = Observations(http=None).day(station, date(2026, 11, 29), metars)
    routine = Observations(http=None).day(station, date(2026, 11, 29), metars, basis="lst", routine_only=True)
    assert [r.temp for r in day.reports] == [50, 58, 60] and day.max_f == 60
    assert routine.extreme("high") == 58  # the SPECI does not count for Polymarket


# ---------------------------------------------------------------- watcher


class _FakeEngine:
    def __init__(self):
        self.rounds = [
            [{"ticker": "T1", "side": "YES", "probability": 0.40, "ask": 0.40, "edge": -0.02, "venue": "kalshi", "event": "E", "bracket": "b", "tier": "lean", "evidence": None, "url": ""}],
            [{"ticker": "T1", "side": "YES", "probability": 0.60, "ask": 0.42, "edge": 0.16, "venue": "kalshi", "event": "E", "bracket": "b", "tier": "strong", "evidence": None, "url": ""}],
        ]

    def scan(self, **kwargs):
        return {"opportunities": self.rounds.pop(0)}

    def open_events(self, venues):
        return [], []


def test_watcher_flags_information_ahead_of_price():
    watcher = Watcher(_FakeEngine(), min_edge=0.03, min_jump=0.08)
    assert watcher.tick() == []
    alerts = watcher.tick()
    assert alerts and alerts[0]["type"] == "info_ahead_of_price"


# ---------------------------------------------------------------- connect and MCP


def test_connect_codex_is_idempotent_and_backs_up(tmp_path):
    config = tmp_path / ".codex" / "config.toml"
    config.parent.mkdir()
    config.write_text('model = "x"\n')
    first, second = connect("codex", home=tmp_path), connect("codex", home=tmp_path)
    assert first["action"] == "added" and first["backup"] and second["action"] == "unchanged"
    assert 'model = "x"' in config.read_text() and "[mcp_servers.caelum]" in config.read_text()


def test_connect_cursor_print_only_changes_nothing(tmp_path):
    assert connect("cursor", print_only=True, home=tmp_path)["action"] == "would_add"
    assert not (tmp_path / ".cursor" / "mcp.json").exists()


def test_mcp_server_surface():
    from caelum.mcp_server import server

    async def listing():
        return await server.list_tools(), await server.list_prompts()

    tools, prompts = anyio.run(listing)
    names = {t.name for t in tools}
    assert {"scan_opportunities", "analyze_event", "structure_signals", "backtest_report", "run_backtest", "start_watch", "get_alerts",
            "get_observations", "get_forecasts", "track_record", "list_markets", "status"} <= names
    assert all(t.annotations.read_only_hint for t in tools if t.name not in ("run_backtest", "start_watch", "status"))
    assert {p.name for p in prompts} == {"scout", "skeptic", "settlement_check"}


# ---------------------------------------------------------------- efficiency


def test_archive_only_downloads_missing_days():
    from caelum.sources.openmeteo import _missing_ranges

    assert _missing_ranges(None, date(2026, 1, 1), date(2026, 3, 1)) == [(date(2026, 1, 1), date(2026, 3, 1))]
    ranges = _missing_ranges(["2026-01-10", "2026-02-20"], date(2026, 1, 1), date(2026, 2, 25))
    assert ranges == [(date(2026, 1, 1), date(2026, 1, 9)), (date(2026, 2, 18), date(2026, 2, 25))]


def test_archive_merge_keeps_leads_and_models_apart():
    from caelum.sources.openmeteo import _merge

    archive = {}
    hourly = {"time": ["2026-01-01T00:00", "2026-01-01T01:00"],
              "temperature_2m_previous_day1_gfs_seamless": [40.0, None],
              "temperature_2m_previous_day2_gfs_seamless": [41.0, 42.0]}
    _merge(archive, hourly)
    assert len(archive["series"]["gfs_seamless|1"]) == 1 and len(archive["series"]["gfs_seamless|2"]) == 2


def test_rate_limit_message_names_the_reset_time():
    from caelum.http import _rate_limit_message

    class Response:
        headers = {"X-RateLimit-Reset": "1796083235"}
        text = ""

        def json(self):
            return {"reason": "Daily API request limit exceeded."}

    message = _rate_limit_message(Response())
    assert "Daily API request limit" in message and "resets 2026-12-01" in message
