"""`caelum` command line (built with Typer). Every command can print JSON with --json."""

import json
from typing import Optional

import typer

from caelum import __version__

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="Decision support for Kalshi and Polymarket weather markets: settlement facts, live state, forecasts and how far to trust them. Read-only; never recommends or places trades.",
)
VENUE = typer.Option("all", help="kalshi | polymarket | all")


def _engine():
    from caelum.engine import Caelum

    return Caelum()


def _venues(venue: str) -> tuple[str, ...]:
    return ("kalshi", "polymarket") if venue == "all" else (venue,)


def _emit(data, as_json: bool, render) -> None:
    if as_json:
        typer.echo(json.dumps(data, indent=2, default=str))
    else:
        render(data)


def _pct(value) -> str:
    return "  -  " if value is None else f"{value * 100:4.0f}%"


def _dump(d) -> None:
    typer.echo(json.dumps(d, indent=2, default=str))


@app.command()
def screen(
    venue: str = VENUE,
    day: str = typer.Option("all", help="today | tomorrow | all"),
    kind: str = typer.Option("all", help="high | low | all"),
    city: Optional[list[str]] = typer.Option(None, "--city", "-c", help="Repeat for several cities (name or station id)"),
    sort: str = typer.Option("difference", help="difference | closing | volume | decided"),
    limit: int = typer.Option(25),
    as_json: bool = typer.Option(False, "--json"),
):
    """Overview of open markets: phase, value so far, decided brackets, forecast vs market."""
    data = _engine().screen(day, kind, city, sort, limit, venues=_venues(venue))

    def render(d):
        typer.echo(f"{d['events']} open events, sorted by {d['sorted_by']}\n")
        typer.echo(f"{'venue':6} {'event':46} {'phase':9} {'left':>5} {'so far':>6}  {'forecast':18} {'market':18} decided")
        for r in d["markets"]:
            f, m = r["forecast_most_likely"] or {}, r["market_most_likely"] or {}
            typer.echo(f"{r['venue'][:6]:6} {r['event'][:46]:46} {r['phase'][:9]:9} {r['hours_left'] or 0:5.1f} {str(r['value_so_far'] or '-'):>6}  "
                       f"{f.get('bracket', '-')[:11]:11} {_pct(f.get('probability'))} {m.get('bracket', '-')[:11]:11} {_pct(m.get('probability'))} {r['decided_brackets']}/{r['brackets']}")
        for e in d["errors"]:
            typer.echo(f"  ! {e}", err=True)
        typer.echo("\n" + d["disclaimer"])

    _emit(data, as_json, render)


@app.command()
def brief(market: str, as_json: bool = typer.Option(False, "--json")):
    """Decision brief for one market: Kalshi ticker (KXHIGHNY-26DEC07) or Polymarket slug."""
    data = _engine().brief(market)

    def render(d):
        s, st, o = d["settlement"], d["state"], d["outlook"]
        typer.echo(f"{d['venue']} {d['event']}  {d['city']} daily {d['kind']} on {d['day']}")
        typer.echo(f"\nSETTLEMENT  {s['settles_on']}\n  station {s['station']['id']} ({s['station']['name']}); day runs {s['day_runs']}; {s['unit']}, {s['rounding']}")
        if s.get("official_vs_hourly"):
            typer.echo(f"  {s['official_vs_hourly']}")
        typer.echo(f"\nSTATE  {st['phase']}; hours left {st.get('hours_left_in_day')}; value so far {st.get('observed_so_far')}"
                   + (f"; preliminary report {st['preliminary_climate_report']}" if st.get("preliminary_climate_report") is not None else "")
                   + (f"; FINAL report {st['final_climate_report']}" if st.get("final_climate_report") is not None else ""))
        dist = o["distribution"]
        typer.echo(f"\nOUTLOOK  most likely {dist['most_likely_f']}, 10-90% range {dist['p10_f']}-{dist['p90_f']}; blend {o['blend']}, model spread {o['model_spread']}"
                   + (f"; NWS {o['nws_forecast_high_f']}" if o.get("nws_forecast_high_f") else ""))
        typer.echo(f"\n  {'bracket':15} {'state':11} {'forecast':>8} {'market':>7} {'combined':>8}  bid/ask")
        for b in d["brackets"]:
            typer.echo(f"  {b['bracket'][:15]:15} {b['state']:11} {_pct(b['forecast_probability']):>8} {_pct(b['market_probability']):>7} {_pct(b['combined_probability']):>8}  {b['yes_bid']:.2f}/{b['yes_ask']:.2f}")
        t = d["trust"]
        if "forecast_at_this_station" in t:
            f = t["forecast_at_this_station"]
            typer.echo(f"\nTRUST  forecast here: mean abs error {f['mean_abs_error']}, 95%+ calls right {_pct(f['right'])} of {f['calls_at_95pct_or_more']}")
        vs = t.get("forecast_vs_market", {})
        if vs.get("reading"):
            typer.echo(f"  vs market: {vs['reading']}")
            for bucket in vs.get("when_they_disagree", []):
                typer.echo(f"    disagree by {bucket['difference']}: market closer {_pct(bucket['market_closer'])}, forecast closer {_pct(bucket['forecast_closer'])} ({bucket['brackets']} brackets)")
        elif vs.get("note"):
            typer.echo(f"  vs market: {vs['note']}")
        typer.echo("\nRISKS")
        for r in d["risks"]:
            typer.echo(f"  - [{r['risk']}] {r['detail']}")
        typer.echo("\nWHAT WOULD CHANGE IT")
        for c in d["what_would_change"]:
            typer.echo(f"  - {c['what']}: {c['expected']}")
        if d["related_markets"]:
            typer.echo("\nRELATED (often a different bet; use `caelum compare`)")
            for r in d["related_markets"]:
                where = "same station" if r["same_station"] else f"{r['distance_km']} km away"
                typer.echo(f"  - {r['venue']} {r['event']} at {r['station']} ({where}, {r['rule']})")
        typer.echo("\n" + d["disclaimer"])

    _emit(data, as_json, render)


@app.command()
def prob(market: str, at_least: Optional[float] = typer.Option(None), at_most: Optional[float] = typer.Option(None), as_json: bool = typer.Option(False, "--json")):
    """Forecast and market probability for any range, e.g. --at-least 60."""
    data = _engine().probability(market, at_least, at_most)
    _emit(data, as_json, lambda d: typer.echo(f"{d['event']} in {d['range']} °{d['unit']}: forecast {_pct(d['forecast_probability'])}, "
                                              f"market {_pct(d['market_probability_range'][0])}-{_pct(d['market_probability_range'][1])}"))


@app.command()
def compare(market_a: str, market_b: str, as_json: bool = typer.Option(False, "--json")):
    """Are two markets the same bet?"""
    data = _engine().compare(market_a, market_b)

    def render(d):
        typer.echo(f"{d['verdict']}: {d['a']['event']} ({d['a']['station']}) vs {d['b']['event']} ({d['b']['station']})")
        for reason in d["differences"]:
            typer.echo(f"  - {reason}")
        if "historical_gap_f" in d:
            g = d["historical_gap_f"]
            typer.echo(f"  usual gap A-B: {g['mean']:+.1f}°F (sd {g['sd']}, {g['days']} days); markets imply {d.get('market_implied_gap_f')}")

    _emit(data, as_json, render)


@app.command("base-rates")
def base_rates(city: str, day: str = typer.Option("today"), kind: str = typer.Option("high"), at_least: Optional[float] = typer.Option(None),
               at_most: Optional[float] = typer.Option(None), venue: str = typer.Option("kalshi"), as_json: bool = typer.Option(False, "--json")):
    """Climatology around a date: how the settled value has been distributed."""
    data = _engine().base_rates(city, day, kind, at_least, at_most, venue)
    _emit(data, as_json, _dump)


@app.command()
def structure(venue: str = VENUE, as_json: bool = typer.Option(False, "--json")):
    """Bracket-sum gaps, nearby-station gaps and same-station cross-venue contradictions."""
    data = _engine().structure(_venues(venue))

    def render(d):
        typer.echo(f"Bracket-sum gaps: {len(d['bracket_sum_arbitrage'])}")
        for a in d["bracket_sum_arbitrage"][:10]:
            typer.echo(f"  {a['venue']} {a['event']}: {a['trade']} costs {a['cost']:.3f}, pays {a['payout']:.0f}")
        typer.echo(f"\nStation gaps: {len(d['relative_value'])}")
        for r in d["relative_value"][:15]:
            typer.echo(f"  z {r['z']:+.1f}  {r['read']}  ({r['a']['event']} vs {r['b']['event']})")

    _emit(data, as_json, render)


@app.command()
def trust(as_json: bool = typer.Option(False, "--json")):
    """How forecast, market and both combined have performed, per venue and situation."""
    data = _engine().backtest_report()

    def render(d):
        if "error" in d:
            typer.echo(d["error"])
            return
        for key, g in d["trust"]["groups"].items():
            ll = g["log_loss"]
            typer.echo(f"{key:28} log loss market {ll['market']:.4f} forecast {ll['forecast']:.4f}"
                       + (f" combined {ll['combined_out_of_sample']:.4f}" if "combined_out_of_sample" in ll else "") + f"  - {g['reading']}")
            for b in g["when_they_disagree"]:
                typer.echo(f"    disagree {b['difference']:8} market closer {_pct(b['market_closer'])}  forecast closer {_pct(b['forecast_closer'])}  ({b['brackets']} brackets, {b['days']} days)")

    _emit(data, as_json, render)


@app.command()
def backtest(polymarket: bool = typer.Option(True, help="Include Polymarket (approximate prices)"), as_json: bool = typer.Option(False, "--json")):
    """Rebuild trust statistics from the last 90 days of settled events and real prices."""
    data = _engine().backtest(polymarket)
    _emit(data, as_json, lambda d: (typer.echo(f"{d['samples']} samples, {d['events']} events {d['by_venue']}, {d['window'][0]} to {d['window'][1]}. "
                                               "Run `caelum trust` to read the results.")))


@app.command()
def watch(venue: str = VENUE, interval: int = typer.Option(300, help="Seconds between assessments"), notify: bool = typer.Option(False, "--notify")):
    """Print factual events (JSON lines): new reports, brackets decided, climate reports, big moves, rule changes."""
    from caelum.watch import Watcher, desktop_notify

    def on_event(event):
        typer.echo(json.dumps(event, default=str))
        if notify and event["type"] != "error":
            desktop_notify(event)

    typer.echo(f"watching every {interval}s (the first pass sets the baseline)...", err=True)
    Watcher(_engine(), venues=_venues(venue)).run(interval, on_event)


@app.command()
def obs(city: str, as_json: bool = typer.Option(False, "--json")):
    """Today's readings at a station."""
    _emit(_engine().observations(city), as_json, _dump)


@app.command()
def forecast(city: str, day: str = typer.Option("today"), unit: str = typer.Option("F", help="F or C"), as_json: bool = typer.Option(False, "--json")):
    """All nine models' high and low for a station, plus the calibrated blend."""
    _emit(_engine().forecasts(city, day, unit), as_json, _dump)


@app.command()
def calibrate(city: Optional[list[str]] = typer.Option(None, "--city", "-c", help="Kalshi cities only; omit for every station"),
              force: bool = typer.Option(False, help="Rebuild even if fresh"), as_json: bool = typer.Option(False, "--json")):
    """Download history per station, fit the forecast and replay the last 90 days without look-ahead."""
    from caelum.stations import find_station

    codes = [s.code for s in (find_station(c) for c in city or []) if s] or None
    _emit(_engine().calibrate(codes, force=force), as_json, _dump)


@app.command()
def track(city: Optional[str] = typer.Argument(None), kind: Optional[str] = None, as_json: bool = typer.Option(False, "--json")):
    """Forecast accuracy from the walk-forward replay, per station and pooled by venue."""
    data = _engine().track_record(city, kind)

    def render(d):
        for key, o in d["overall"].items():
            typer.echo(f"{key:22} 95%+ calls right: {_pct(o['confident_hit_rate'])} of {o['confident_calls']}   mean abs error {o['mean_mae']}")
        typer.echo("")
        for r in d["targets"]:
            nd, intra = r["next_day"], r["intraday"]
            typer.echo(f"{r['target']:24} {r['kind']:4}  day-before MAE {nd['mae']}  95%+ right {_pct(nd['confident_hit_rate'])} ({nd['confident_calls']})  "
                       f"on-the-day {_pct(intra['confident_hit_rate'])} ({intra['confident_calls']})")

    _emit(data, as_json, render)


@app.command()
def markets(venue: str = VENUE, refresh: bool = typer.Option(False, help="Rediscover Kalshi series"), as_json: bool = typer.Option(False, "--json")):
    """Open temperature events Caelum covers."""
    data = _engine().markets(refresh, _venues(venue))

    def render(d):
        for e in d["events"]:
            typer.echo(f"{e['venue']:10} {e['event'][:50]:50} {e['city']:16} {e['station']:5} {e['kind']:4} {e['day']} °{e['unit']}  {e['brackets']} brackets  vol {e['volume']}")

    _emit(data, as_json, render)


@app.command()
def mcp():
    """Run the MCP server on stdio (what `caelum connect` registers)."""
    from caelum.mcp_server import run

    run()


@app.command()
def connect(agent: str = typer.Argument(..., help="claude | codex"), print_only: bool = typer.Option(False, "--print", help="Show the change without making it")):
    """Register `caelum mcp` with your AI agent so it can use Caelum on your own subscription."""
    from caelum.connect import ConnectError, connect as do_connect

    try:
        result = do_connect(agent, print_only)
    except ConnectError as error:
        typer.echo(f"error: {error}", err=True)
        raise typer.Exit(1)
    typer.echo(json.dumps(result, indent=2))


@app.command()
def version():
    """Print the version."""
    typer.echo(__version__)


def main() -> None:
    """Console entry point: expected failures print one clear line instead of a traceback."""
    from caelum.http import ProviderError

    try:
        app()
    except (ValueError, KeyError, ProviderError) as error:
        typer.echo(f"error: {error}", err=True)
        raise SystemExit(1)
