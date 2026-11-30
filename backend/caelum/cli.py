"""`caelum` command line (built with Typer). Every command can print JSON with --json."""

import json
from typing import Optional

import typer

from caelum import __version__

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="Read-only scanner for Kalshi daily temperature markets, backed by free weather data. Never trades.",
)


def _engine():
    from caelum.engine import Caelum

    return Caelum()


def _emit(data: dict, as_json: bool, render) -> None:
    if as_json:
        typer.echo(json.dumps(data, indent=2, default=str))
    else:
        render(data)


def _pct(value) -> str:
    return "  -  " if value is None else f"{value * 100:4.0f}%"


@app.command()
def scan(
    day: str = typer.Option("all", help="today | tomorrow | all"),
    kind: str = typer.Option("all", help="high | low | all"),
    city: Optional[list[str]] = typer.Option(None, "--city", "-c", help="Repeat for several cities (name or code)"),
    min_edge: float = typer.Option(0.02, help="Minimum edge in dollars per $1 contract, after fees"),
    tier: Optional[str] = typer.Option(None, help="Minimum tier: lock | strong | lean"),
    sort: str = typer.Option("tier", help="tier | edge | probability | roi"),
    limit: int = typer.Option(15, help="How many ideas to show"),
    as_json: bool = typer.Option(False, "--json"),
):
    """Rank the best-looking contract sides across every open temperature market."""
    data = _engine().scan(day, kind, city, min_edge, tier, sort, limit)

    def render(d):
        s = d["summary"]
        typer.echo(f"{s['events_scanned']} events in {s['cities']} cities, {s['sides_scored']} sides scored, {s['locks']} locks.\n")
        typer.echo(f"{'#':>2} {'tier':6} {'event':22} {'bracket':14} {'side':4} {'model':>5} {'mkt':>5} {'ask':>5} {'edge':>6}  hit-rate  warnings")
        for o in d["opportunities"]:
            hit = "" if o["backtest_hit_rate"] is None else f"{o['backtest_hit_rate'] * 100:.1f}% ({o['backtest_calls']})"
            typer.echo(
                f"{o['rank']:>2} {o['tier']:6} {o['event']:22} {o['bracket']:14} {o['side']:4} {_pct(o['model_probability'])} "
                f"{_pct(o['market_probability'])} {o['ask']:5.2f} {o['edge']:+6.2f}  {hit:9} {'; '.join(o['warnings'])}"
            )
        for e in d["errors"]:
            typer.echo(f"  ! {e}", err=True)
        typer.echo("\n" + d["disclaimer"])

    _emit(data, as_json, render)


@app.command()
def event(ticker: str, as_json: bool = typer.Option(False, "--json")):
    """Deep dive on one event, e.g. KXHIGHNY-26NOV30."""
    data = _engine().analyze(ticker)

    def render(d):
        typer.echo(f"{d['event']}  {d['city']} {d['kind']}  {d['day']}  ({d['station']['cli']}, {d['mode']})")
        i = d["inputs"]
        typer.echo(f"blend {i.get('blend_f')}°F, model spread {i.get('model_spread_f')}°F, observed so far {i.get('observed_so_far_f')}, "
                   f"rest of day {i.get('rest_of_day_forecast_f')}, NWS {i.get('nws_forecast_high_f')}")
        for b in d["brackets"]:
            typer.echo(f"  {b['bracket']:14} model {_pct(b['model_probability'])}  yes {b['yes_bid']:.2f}/{b['yes_ask']:.2f}  "
                       f"yes-edge {b['yes_edge'] if b['yes_edge'] is not None else '-':>6}  no-edge {b['no_edge'] if b['no_edge'] is not None else '-':>6}")
        for w in d["warnings"]:
            typer.echo(f"  ! {w}")
        t = d["station_track_record"]
        typer.echo(f"backtest for this situation: {_pct(t['confident_hit_rate'])} of {t['confident_calls']} calls at 95%+ were right")

    _emit(data, as_json, render)


@app.command()
def obs(city: str, as_json: bool = typer.Option(False, "--json")):
    """Today's observations at a settlement station."""
    data = _engine().observations(city)
    _emit(data, as_json, lambda d: typer.echo(json.dumps(d, indent=2, default=str)))


@app.command()
def forecast(city: str, day: str = typer.Option("today"), as_json: bool = typer.Option(False, "--json")):
    """All nine models' high and low for a station, plus the calibrated blend."""
    data = _engine().forecasts(city, day)
    _emit(data, as_json, lambda d: typer.echo(json.dumps(d, indent=2, default=str)))


@app.command()
def calibrate(
    city: Optional[list[str]] = typer.Option(None, "--city", "-c"),
    force: bool = typer.Option(False, help="Rebuild even if fresh"),
    as_json: bool = typer.Option(False, "--json"),
):
    """Download ~400 days of history per station, fit the model and run the walk-forward backtest."""
    from caelum.stations import find_station

    codes = [s.code for s in (find_station(c) for c in city or []) if s] or None
    data = _engine().calibrate(codes, force=force)
    _emit(data, as_json, lambda d: typer.echo(json.dumps(d, indent=2, default=str)))


@app.command()
def track(city: Optional[str] = typer.Argument(None), kind: Optional[str] = None, as_json: bool = typer.Option(False, "--json")):
    """Backtested accuracy per station, and pooled."""
    data = _engine().track_record(city, kind)

    def render(d):
        for mode, o in d["overall"].items():
            typer.echo(f"{mode:9}  95%+ calls right: {_pct(o['confident_hit_rate'])} of {o['confident_calls']}   mean abs error {o['mean_mae_f']}°F")
        typer.echo("")
        for r in d["stations"]:
            nd = r["next_day"]
            typer.echo(f"{r['station']:7} {r['kind']:4}  next-day MAE {nd['mae_f']}°F  95%+ right {_pct(nd['confident_hit_rate'])} ({nd['confident_calls']})  "
                       f"intraday {_pct(r['intraday']['confident_hit_rate'])} ({r['intraday']['confident_calls']})")

    _emit(data, as_json, render)


@app.command()
def markets(refresh: bool = typer.Option(False, help="Rediscover series from Kalshi"), as_json: bool = typer.Option(False, "--json")):
    """Open temperature events Caelum covers."""
    data = _engine().markets(refresh)

    def render(d):
        for e in d["events"]:
            typer.echo(f"{e['event']:24} {e['city']:15} {e['kind']:4} {e['day']}  {e['brackets']} brackets  vol {e['volume']}")

    _emit(data, as_json, render)


@app.command()
def mcp():
    """Run the MCP server on stdio (what `caelum connect` registers)."""
    from caelum.mcp_server import run

    run()


@app.command()
def connect(agent: str = typer.Argument(..., help="claude | codex | cursor"), print_only: bool = typer.Option(False, "--print", help="Show the change without making it")):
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
