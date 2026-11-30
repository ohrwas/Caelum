"""`caelum` command line (built with Typer). Every command can print JSON with --json."""

import json
from typing import Optional

import typer

from caelum import __version__

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="Read-only scanner for Kalshi and Polymarket daily temperature markets, backed by free weather data. Never trades.",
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


def _evidence(e: dict | None) -> str:
    if not e:
        return ""
    return f"{e['trades']} trades ROI {e['roi'] * 100:+.0f}% [{e['roi_low'] * 100:+.0f}%,{e['roi_high'] * 100:+.0f}%]"


@app.command()
def scan(
    venue: str = VENUE,
    day: str = typer.Option("all", help="today | tomorrow | all"),
    kind: str = typer.Option("all", help="high | low | all"),
    city: Optional[list[str]] = typer.Option(None, "--city", "-c", help="Repeat for several cities (name or station id)"),
    min_edge: float = typer.Option(0.02, help="Minimum edge in dollars per $1 contract, after fees"),
    tier: Optional[str] = typer.Option(None, help="Minimum tier: proven | lock | strong | lean"),
    sort: str = typer.Option("tier", help="tier | evidence | edge | probability | roi"),
    limit: int = typer.Option(15, help="How many ideas to show"),
    as_json: bool = typer.Option(False, "--json"),
):
    """Rank the best-looking contract sides across every open temperature market."""
    data = _engine().scan(day, kind, city, min_edge, tier, sort, limit, venues=_venues(venue))

    def render(d):
        s = d["summary"]
        typer.echo(f"{s['events_scanned']} events {s['by_venue']}, {s['sides_scored']} sides, {s['proven']} proven, {s['locks']} locks"
                   f"{'' if s['market_aware'] else '  (no price backtest yet: run `caelum backtest`)'}\n")
        typer.echo(f"{'#':>2} {'tier':6} {'venue':5} {'event':44} {'bracket':15} {'side':4} {'prob':>5} {'mkt':>5} {'ask':>5} {'edge':>6}  evidence / warnings")
        for o in d["opportunities"]:
            extra = "; ".join(filter(None, [_evidence(o["evidence"]), *o["warnings"]]))
            typer.echo(f"{o['rank']:>2} {o['tier']:6} {o['venue'][:5]:5} {o['event'][:44]:44} {o['bracket'][:15]:15} {o['side']:4} "
                       f"{_pct(o['probability'])} {_pct(o['market_probability'])} {o['ask']:5.2f} {o['edge']:+6.2f}  {extra}")
        for e in d["errors"]:
            typer.echo(f"  ! {e}", err=True)
        typer.echo("\n" + d["disclaimer"])

    _emit(data, as_json, render)


@app.command()
def event(ref: str, as_json: bool = typer.Option(False, "--json")):
    """Deep dive on one event: Kalshi ticker (KXHIGHNY-26NOV30) or Polymarket slug."""
    data = _engine().analyze(ref)

    def render(d):
        typer.echo(f"{d['venue']} {d['event']}  {d['city']} {d['kind']} {d['day']}  ({d['station']['id']}, {d['settles_on']}, {d['mode']})")
        i = d["inputs"]
        typer.echo(f"blend {i.get('blend')}, spread {i.get('model_spread')}, observed {i.get('observed_so_far')}, rest of day {i.get('rest_of_day_forecast')}, NWS {i.get('nws_forecast_high_f')}")
        for o in d["sides"][:12]:
            quote = f"  maker bid {o['maker_quote']['bid']:.2f}" if o["maker_quote"] else ""
            typer.echo(f"  {o['bracket']:15} {o['side']:3} prob {_pct(o['probability'])} model {_pct(o['model_probability'])} ask {o['ask']:.2f} edge {o['edge']:+.2f} {o['tier']:6} {_evidence(o['evidence'])}{quote}")
        for w in d["warnings"]:
            typer.echo(f"  ! {w}")

    _emit(data, as_json, render)


@app.command()
def structure(venue: str = VENUE, as_json: bool = typer.Option(False, "--json")):
    """Bracket-sum arbitrage and nearby-station / cross-venue mispricing."""
    data = _engine().structure(_venues(venue))

    def render(d):
        typer.echo(f"Bracket-sum arbitrage: {len(d['bracket_sum_arbitrage'])}")
        for a in d["bracket_sum_arbitrage"][:10]:
            typer.echo(f"  {a['venue']} {a['event']}: {a['trade']} costs {a['cost']:.3f}, pays {a['payout']:.0f} -> +{a['locked_profit']:.3f}")
        typer.echo(f"\nRelative value: {len(d['relative_value'])}")
        for r in d["relative_value"][:15]:
            typer.echo(f"  z {r['z']:+.1f}  {r['read']}  ({r['a']['event']} vs {r['b']['event']})")
            for v in (r.get("same_station_check") or {}).get("violations", []):
                typer.echo(f"      at least {v['at_least_f']}°F: bids {v['bids_on_one_venue']:.2f} on one venue vs asks {v['asks_on_the_other']:.2f} on the other ({v['overpriced_side']} looks rich)")

    _emit(data, as_json, render)


@app.command()
def backtest(
    polymarket: bool = typer.Option(True, help="Include Polymarket (approximate prices)"),
    show: bool = typer.Option(False, "--show", help="Print the last report without re-running"),
    as_json: bool = typer.Option(False, "--json"),
):
    """Trade the replayed forecasts against real historical prices (taker, market-aware, maker)."""
    engine = _engine()
    data = engine.backtest_report() if show else engine.backtest(polymarket)

    def render(d):
        if "error" in d:
            typer.echo(d["error"])
            return
        typer.echo(f"{d['samples']} samples, {d['events']} events {d['by_venue']}, {d['window'][0]} to {d['window'][1]}\n")
        for name, by_threshold in d["taker"].items():
            typer.echo(f"Taker ({name}):")
            for threshold, block in by_threshold.items():
                a = block["all"]
                if a.get("trades"):
                    typer.echo(f"  {threshold:10} {a['trades']:5} trades  win {a['win_rate'] * 100:4.0f}%  avg price {a['avg_price']:.2f}  "
                               f"P&L/contract {a['pnl_per_contract']:+.3f}  ROI {a['roi'] * 100:+5.1f}% [{a['roi_90ci'][0] * 100:+.1f}%, {a['roi_90ci'][1] * 100:+.1f}%]")
        typer.echo("Maker (market-aware, out-of-sample days):")
        for margin, block in d["maker"].items():
            a = block["all"]
            if a.get("trades"):
                typer.echo(f"  {margin:12} {a['trades']:5} fills  win {a['win_rate'] * 100:4.0f}%  ROI {a['roi'] * 100:+5.1f}% [{a['roi_90ci'][0] * 100:+.1f}%, {a['roi_90ci'][1] * 100:+.1f}%]")
        typer.echo("\nDoes the model add information beyond the price? (out-of-sample log loss, lower is better)")
        for key, s in d["stacking"].items():
            ll = s["oos_log_loss"]
            typer.echo(f"  {key:28} market {ll['market']:.4f}  model {ll['model']:.4f}  combined {ll['combined']:.4f}  (model weight {s['coef_model']:+.2f})")
        for note in d["notes"]:
            typer.echo(f"  - {note}")

    _emit(data, as_json, render)


@app.command()
def watch(
    venue: str = VENUE,
    interval: int = typer.Option(120, help="Seconds between scans"),
    min_edge: float = typer.Option(0.03),
    notify: bool = typer.Option(False, "--notify", help="Also show macOS notifications"),
):
    """Re-scan on a timer and print an alert (JSON line) when new data moves a probability before the price, a new backed idea appears, or an arbitrage opens."""
    from caelum.watch import Watcher, desktop_notify

    def on_alert(alert):
        typer.echo(json.dumps(alert, default=str))
        if notify and alert["type"] != "error":
            desktop_notify(alert)

    typer.echo(f"watching every {interval}s (first scan sets the baseline)...", err=True)
    Watcher(_engine(), min_edge=min_edge, venues=_venues(venue)).run(interval, on_alert)


@app.command()
def obs(city: str, as_json: bool = typer.Option(False, "--json")):
    """Today's observations at a station."""
    data = _engine().observations(city)
    _emit(data, as_json, lambda d: typer.echo(json.dumps(d, indent=2, default=str)))


@app.command()
def forecast(city: str, day: str = typer.Option("today"), unit: str = typer.Option("F", help="F or C"), as_json: bool = typer.Option(False, "--json")):
    """All nine models' high and low for a station, plus the calibrated blend."""
    data = _engine().forecasts(city, day, unit)
    _emit(data, as_json, lambda d: typer.echo(json.dumps(d, indent=2, default=str)))


@app.command()
def calibrate(
    city: Optional[list[str]] = typer.Option(None, "--city", "-c", help="Kalshi cities only; omit for every station on both venues"),
    force: bool = typer.Option(False, help="Rebuild even if fresh"),
    as_json: bool = typer.Option(False, "--json"),
):
    """Download ~400 days of history per station, fit the model and replay the last 90 days."""
    from caelum.stations import find_station

    codes = [s.code for s in (find_station(c) for c in city or []) if s] or None
    data = _engine().calibrate(codes, force=force)
    _emit(data, as_json, lambda d: typer.echo(json.dumps(d, indent=2, default=str)))


@app.command()
def track(city: Optional[str] = typer.Argument(None), kind: Optional[str] = None, as_json: bool = typer.Option(False, "--json")):
    """Forecast accuracy from the walk-forward replay, per target and pooled by venue."""
    data = _engine().track_record(city, kind)

    def render(d):
        for key, o in d["overall"].items():
            typer.echo(f"{key:22} 95%+ calls right: {_pct(o['confident_hit_rate'])} of {o['confident_calls']}   mean abs error {o['mean_mae']}")
        typer.echo("")
        for r in d["targets"]:
            nd, intra = r["next_day"], r["intraday"]
            typer.echo(f"{r['target']:24} {r['kind']:4}  next-day MAE {nd['mae']}  95%+ right {_pct(nd['confident_hit_rate'])} ({nd['confident_calls']})  "
                       f"intraday {_pct(intra['confident_hit_rate'])} ({intra['confident_calls']})")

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
