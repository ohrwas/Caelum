"""Offline tests for Caelum's pure logic: no network access."""

from datetime import date, datetime, timedelta, timezone

import anyio
import pytest

from caelum.calibration import Score, StationCalibration, fit_lead, kalshi_like_brackets
from caelum.climate import climate_day_of, climate_day_window, hours_left, whole_f_from_c
from caelum.connect import connect
from caelum.model import (
    DEFAULT_ERROR,
    DEFAULT_PEAK_EXCESS,
    ErrorModel,
    conditioned_distribution,
    forecast_distribution,
    peak_excess_pmf,
    rest_of_day_extreme,
)
from caelum.scanner import rank, score_event
from caelum.sources.kalshi import Bracket, Event, event_day, parse_bracket, taker_fee
from caelum.sources.observations import Observations
from caelum.stations import STATIONS, find_station

UTC = timezone.utc


# ---------------------------------------------------------------- climate day


def test_climate_day_uses_standard_time_in_summer():
    start, end = climate_day_window("America/New_York", date(2026, 7, 4))
    assert start == datetime(2026, 7, 4, 5, 0, tzinfo=UTC)  # midnight EST = 1 AM EDT
    assert end - start == timedelta(days=1)


def test_climate_day_of_and_hours_left():
    moment = datetime(2026, 11, 30, 4, 59, tzinfo=UTC)  # 11:59 PM EST on Nov 29
    assert climate_day_of("America/New_York", moment) == date(2026, 11, 29)
    assert hours_left("America/New_York", date(2026, 11, 29), moment) == pytest.approx(1 / 60)


def test_metar_tenths_round_trip_to_whole_fahrenheit():
    assert whole_f_from_c(14.4) == 58
    assert whole_f_from_c(13.9) == 57
    assert whole_f_from_c(-1.1) == 30


def test_find_station_accepts_codes_icao_cli_and_names():
    assert find_station("KNYC").code == "NYC"
    assert find_station("CLIMDW").code == "MDW"
    assert find_station("chicago").code == "MDW"
    assert find_station("new york").code == "NYC"
    assert find_station("nowhere") is None


# ---------------------------------------------------------------- Kalshi parsing


def test_parse_bracket_strike_types():
    above = parse_bracket({"ticker": "A", "strike_type": "greater", "floor_strike": 64, "yes_ask_dollars": "0.10"})
    below = parse_bracket({"ticker": "B", "strike_type": "less", "cap_strike": 57})
    middle = parse_bracket({"ticker": "C", "strike_type": "between", "floor_strike": 63, "cap_strike": 64})
    assert (above.low, above.high, above.label) == (65, None, "65°F or above")
    assert (below.low, below.high) == (None, 56)
    assert (middle.low, middle.high) == (63, 64)
    assert above.yes_ask == 0.10
    assert parse_bracket({"ticker": "D", "strike_type": "weird"}) is None


def test_taker_fee_rounds_up_to_cent():
    assert taker_fee(0.50) == 0.02  # 0.07 * 0.25 = 0.0175 -> 2 cents
    assert taker_fee(0.95) == 0.01
    assert taker_fee(0.0) == 0.0


def test_event_day():
    assert event_day("KXHIGHNY-26NOV30") == date(2026, 11, 30)
    assert event_day("KXHIGHNY-BAD") is None


# ---------------------------------------------------------------- model


def test_forecast_distribution_is_centered_and_normalized():
    dist = forecast_distribution(60.0, DEFAULT_ERROR, None)
    assert dist.probs.sum() == pytest.approx(1.0)
    assert abs(dist.mean - 60.0) < 0.3
    assert dist.prob_range(None, None) == pytest.approx(1.0)


def test_disagreeing_models_widen_the_distribution():
    calm = forecast_distribution(60.0, DEFAULT_ERROR, 0.5)
    stormy = forecast_distribution(60.0, DEFAULT_ERROR, 4.0)
    assert stormy.prob_range(59, 61) < calm.prob_range(59, 61)


def test_high_can_never_settle_below_what_was_observed():
    dist = conditioned_distribution("high", 58, DEFAULT_PEAK_EXCESS, 52.0, DEFAULT_ERROR, None, 0.4)
    assert dist.prob_range(None, 57) == pytest.approx(0.0, abs=1e-9)
    assert dist.prob_range(58, 59) > 0.85


def test_low_can_never_settle_above_what_was_observed():
    dist = conditioned_distribution("low", 40, DEFAULT_PEAK_EXCESS, 46.0, DEFAULT_ERROR, None, 0.5)
    assert dist.prob_range(41, None) == pytest.approx(0.0, abs=1e-9)


def test_preliminary_report_is_a_hard_bound():
    dist = conditioned_distribution("low", None, DEFAULT_PEAK_EXCESS, None, DEFAULT_ERROR, None, 0.4, reported=62)
    assert dist.prob_range(62, 62) == pytest.approx(1.0)


def test_rest_of_day_nowcast_carries_the_current_error_forward():
    now = datetime(2026, 11, 30, 5, 5, tzinfo=UTC)
    end = datetime(2026, 11, 30, 6, 0, tzinfo=UTC)
    blended = [(datetime(2026, 11, 30, 4, tzinfo=UTC), 59.0), (datetime(2026, 11, 30, 5, tzinfo=UTC), 57.0), (datetime(2026, 11, 30, 6, tzinfo=UTC), 55.0)]
    plain = rest_of_day_extreme(blended, None, now, end, "low")
    colder = rest_of_day_extreme(blended, (datetime(2026, 11, 30, 4, 53, tzinfo=UTC), 55), now, end, "low")
    assert plain == pytest.approx(55.0)
    assert colder < plain  # obs ran 2°F colder than forecast, so the end of day is colder too
    assert rest_of_day_extreme(blended, None, end, end, "low") is None


def test_peak_excess_keeps_a_floor_on_rare_gaps():
    pmf = peak_excess_pmf([0] * 50)
    assert pmf[1] > 0 and pmf[2] > 0
    assert sum(pmf.values()) == pytest.approx(1.0)


# ---------------------------------------------------------------- calibration


def test_fit_lead_learns_a_model_lean():
    start = date(2025, 1, 1)
    rows = []
    for i in range(200):
        truth = 50 + (i % 7)
        rows.append((start + timedelta(days=i), truth, {"warm": truth + 3.0, "cold": truth - 1.0, "ok": truth + 0.2}))
    fit = fit_lead(rows)
    assert fit.blend.biases["warm"] == pytest.approx(-3.0, abs=0.01)
    value, _, used = fit.blend.combine({"warm": 63.0, "cold": 59.0, "ok": 60.2})
    assert used == 3 and value == pytest.approx(60.0, abs=0.05)


def test_kalshi_like_brackets_cover_every_value_once():
    brackets = kalshi_like_brackets(60)
    for v in range(40, 80):
        assert sum(1 for lo, hi in brackets if (lo is None or v >= lo) and (hi is None or v <= hi)) == 1


def test_score_counts_confident_calls_both_ways():
    score = Score()
    score.add(0.98, True)  # confident yes, right
    score.add(0.01, False)  # confident no, right
    score.add(0.97, False)  # confident yes, wrong
    score.add(0.50, True)  # not confident
    d = score.to_dict()
    assert (d["confident"]["n"], d["confident"]["hits"]) == (3, 2)


# ---------------------------------------------------------------- scanner


def _event(yes_ask=0.90, no_ask=0.12, yes_bid=0.88, volume=500):
    bracket = Bracket("T-B59.5", "59-60°F", 59, 60, yes_bid, yes_ask, 1 - yes_ask, no_ask, 100, 100, volume, 0, 0)
    return Event("KXHIGHNY-26NOV30", "KXHIGHNY", "high", "NYC", date(2026, 11, 30), "", "", [bracket])


def _calibration(rate=0.99, n=200):
    return StationCalibration("NYC", "high", datetime.now(UTC).isoformat(), {}, {}, {"next_day": {"confident": {"rate": rate, "n": n}}})


def test_edge_is_probability_minus_ask_minus_fee():
    dist = forecast_distribution(59.5, ErrorModel(tuple([0.0] * 101), 1.0, kernel_sd=0.25, tail_weight=0.0), None)
    ideas = score_event(_event(), "New York City", dist, "next_day", _calibration(), [])
    yes = next(o for o in ideas if o.side == "YES")
    assert yes.edge == pytest.approx(yes.model_probability - 0.90 - taker_fee(0.90), abs=1e-4)
    assert yes.tier == "lock"


def test_lock_needs_backtest_evidence_and_no_warnings():
    dist = forecast_distribution(59.5, ErrorModel(tuple([0.0] * 101), 1.0, kernel_sd=0.25, tail_weight=0.0), None)
    thin = score_event(_event(), "NYC", dist, "next_day", _calibration(n=5), [])
    warned = score_event(_event(), "NYC", dist, "next_day", _calibration(), ["latest observation is 120 minutes old"])
    assert all(o.tier != "lock" for o in thin + warned)


def test_market_disagreement_is_flagged():
    dist = forecast_distribution(59.5, ErrorModel(tuple([0.0] * 101), 1.0, kernel_sd=0.25, tail_weight=0.0), None)
    ideas = score_event(_event(yes_ask=0.30, yes_bid=0.28, no_ask=0.72), "NYC", dist, "next_day", _calibration(), [])
    yes = next(o for o in ideas if o.side == "YES")
    assert any("market disagrees" in w for w in yes.warnings) and yes.tier != "lock"


def test_rank_filters_and_orders():
    dist = forecast_distribution(59.5, DEFAULT_ERROR, None)
    ideas = score_event(_event(yes_ask=0.10, yes_bid=0.08, no_ask=0.92), "NYC", dist, "next_day", None, [])
    picked = rank(ideas, 0.0, None, "edge", 10)
    assert [o.rank for o in picked] == list(range(1, len(picked) + 1))
    assert all(o.edge >= 0 for o in picked)


# ---------------------------------------------------------------- observations


def test_day_observations_respect_the_climate_day_and_six_hour_window():
    station = STATIONS["NYC"]
    metars = [
        {"reportTime": "2026-11-29T04:51:00Z", "temp": 20.0},  # previous climate day (11:51 PM EST Nov 28)
        {"reportTime": "2026-11-29T05:51:00Z", "temp": 10.0, "maxT": 25.0},  # 6h window starts before the day: ignore maxT
        {"reportTime": "2026-11-29T17:51:00Z", "temp": 14.4, "maxT": 14.6},
    ]
    day = Observations(http=None).day(station, date(2026, 11, 29), metars)
    assert [r.temp_f for r in day.reports] == [50, 58]
    assert day.max_f == 58 and day.min_f == 50


# ---------------------------------------------------------------- connect


def test_connect_codex_is_idempotent_and_backs_up(tmp_path):
    config = tmp_path / ".codex" / "config.toml"
    config.parent.mkdir()
    config.write_text('model = "x"\n')
    first = connect("codex", home=tmp_path)
    second = connect("codex", home=tmp_path)
    assert first["action"] == "added" and first["backup"]
    assert second["action"] == "unchanged"
    assert 'model = "x"' in config.read_text() and "[mcp_servers.caelum]" in config.read_text()


def test_connect_cursor_print_only_changes_nothing(tmp_path):
    result = connect("cursor", print_only=True, home=tmp_path)
    assert result["action"] == "would_add"
    assert not (tmp_path / ".cursor" / "mcp.json").exists()


# ---------------------------------------------------------------- MCP surface


def test_mcp_server_exposes_read_only_tools_and_prompts():
    from caelum.mcp_server import server

    async def listing():
        return await server.list_tools(), await server.list_prompts()

    tools, prompts = anyio.run(listing)
    names = {t.name for t in tools}
    assert {"scan_opportunities", "analyze_event", "get_observations", "get_forecasts", "track_record", "list_markets"} <= names
    assert all(t.annotations.read_only_hint for t in tools if t.name != "calibration_status")
    assert {p.name for p in prompts} == {"scout", "skeptic", "settlement_check"}
