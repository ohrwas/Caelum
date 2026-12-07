"""`caelum` command line (built with Typer). Every command can print JSON with --json."""

import json
from datetime import datetime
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
def brief(market: str, as_json: bool = typer.Option(False, "--json", help="Full brief (what agents get)")):
    """Short decision brief for one market: Kalshi ticker (KXHIGHNY-26DEC07) or Polymarket slug."""
    data = _engine().brief(market)
    _emit(data, as_json, _render_brief)


def _short_risk(risk: dict) -> str | None:
    """One short line per risk for the terminal; the full text stays in --json."""
    kind, detail = risk["risk"], risk["detail"]
    if kind in ("settlement source", "report rules"):
        return None
    if kind == "unseen readings":
        if "5-minute reading is from" in detail:
            age = detail.split("(")[1].split(" ago")[0]
            return f"5-min data is {age} old; the market may know about readings since"
        return "no free 5-min data here; the market may know more"
    if kind == "forecast uncertainty":
        return "models disagree more than usual today"
    if kind == "day window":
        return "daylight saving: the day runs 1 AM to 1 AM local"
    if kind == "liquidity" and detail.startswith("Thin"):
        return "thin market; quotes may not fill"
    if kind == "liquidity":
        return detail.rstrip(".").replace("Wide spreads on", "wide spreads on")
    return detail.rstrip(".")


def _render_brief(d: dict) -> None:
    s, st, o = d["settlement"], d["state"], d["outlook"]
    venue = "Kalshi" if d["venue"] == "kalshi" else "Polymarket"
    unit = s["unit"][-2:]
    day = datetime.strptime(d["day"], "%Y-%m-%d").strftime("%b %-d")
    typer.echo(f"{d['city']} daily {d['kind']}, {day}  ({venue} {d['event']})")

    rule = "official NWS report" if d["venue"] == "kalshi" else "routine METAR reports"
    window = "midnight to midnight" if " 00:00 to " in s["day_runs"] else "1 AM to 1 AM (standard time)"
    typer.echo(f"Settles:  {rule} at {s['station']['name']} ({s['station']['id']}), {window} local, whole {unit}")

    if st.get("final_climate_report") is not None:
        now = f"settled at {st['final_climate_report']}{unit}"
    elif st.get("observed_so_far") is None:
        now = f"day not started ({st.get('hours_left_in_day', 0):.0f} h to go)"
    else:
        now = f"{st['observed_so_far']}{unit} so far, {st.get('hours_left_in_day', 0):.1f} h left"
        five = st.get("five_minute_readings")
        if five:
            sign = ">=" if d["kind"] == "high" else "<="
            now += f", 5-min data to {five['latest_local']} says {sign}{five['bound_f']}{unit}"
        if st.get("preliminary_climate_report") is not None:
            now += f", preliminary report {st['preliminary_climate_report']}{unit}"
    typer.echo(f"Now:      {now}")

    dist = o["distribution"]
    models = list((o.get("model_forecasts") or {}).values())
    spread = f"; {len(models)} models say {min(models):.0f}-{max(models):.0f}" if models else ""
    nws = f", NWS {o['nws_forecast_high_f']}" if o.get("nws_forecast_high_f") else ""
    typer.echo(f"Forecast: {dist['most_likely_f']}{unit} most likely (80% range {dist['p10_f']}-{dist['p90_f']}){spread}{nws}")

    typer.echo("")
    typer.echo(f"  {'bracket':14} {'forecast':>8} {'market':>7}")
    decided = {"impossible": [], "settled_no": []}
    for b in d["brackets"]:
        f, m = b["forecast_probability"], b["market_probability"]
        if b["state"] in decided:
            decided[b["state"]].append(b["bracket"])
            continue
        if b["state"] == "open" and f < 0.01 and (m or 0) < 0.01:
            continue  # nothing to see
        mark = {"certain": "  locked in", "settled_yes": "  won"}.get(b["state"], "")
        typer.echo(f"  {b['bracket'][:14]:14} {_pct(f):>8} {_pct(m):>7}{mark}")
    out = decided["impossible"] + decided["settled_no"]
    if out:
        typer.echo(f"  ruled out: {', '.join(out)}")

    vs = d["trust"].get("forecast_vs_market", {})
    big = (vs.get("when_they_disagree") or [None])[-1]
    if big:
        closer = "market" if big["market_closer"] >= big["forecast_closer"] else "forecast"
        rate = max(big["market_closer"], big["forecast_closer"])
        approx = " (approx. past prices)" if d["venue"] == "polymarket" else ""
        typer.echo(f"\nTrust:    when they disagree by {big['difference'].split('-')[0].rstrip('%')}+ points, the {closer} was closer {rate:.0%} of the time{approx}")
    elif vs.get("note"):
        typer.echo(f"\nTrust:    {vs['note']}")

    watch = [_short_risk(r) for r in d["risks"]]
    watch = [w for w in watch if w]
    if s.get("official_vs_hourly"):
        watch.insert(0, "official value often beats hourly reports by 1+ degree")
    for line in watch[:3]:
        typer.echo(f"Watch:    {line}")

    nxt = []
    for c in d["what_would_change"]:
        if c["what"] == "next routine METAR report":
            nxt.append(f"report {c['expected'].replace('about ', '~').replace(' local', '')}")
        elif c["what"] == "settlement day ends (value final)":
            nxt.append(f"day ends {c['expected'][-11:-6]}")
        elif c["what"] == "final NWS climate report":
            nxt.append("final report ~1 AM")
    if nxt:
        typer.echo("Next:     " + ", ".join(nxt[:3]))

    different = [r for r in d["related_markets"] if r["venue"] != d["venue"]]
    for r in different[:1]:
        how = "same station, different rule" if r["same_station"] else f"{r['station']}, {r['distance_km']} km away"
        typer.echo(f"Related:  {r['event']} ({how}: a different bet, see caelum compare)")
    typer.echo("\nNot advice. --json for the full brief.")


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
