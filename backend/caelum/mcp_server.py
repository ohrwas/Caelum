"""`caelum mcp`: Caelum as an MCP server, so Claude Code, Codex, Cursor or any MCP agent can
scout Kalshi and Polymarket temperature markets with the user's own subscription.

Built on the official MCP Python SDK. All market tools are read-only. While the server
runs, background threads keep calibrations fresh and (once started) watch for alerts.
"""

import threading

import anyio
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from caelum import __version__
from caelum.engine import Caelum
from caelum.http import ProviderError
from caelum.watch import Watcher

INSTRUCTIONS = """\
Caelum scouts daily high/low temperature markets on Kalshi (24 US cities, NWS climate reports) and
Polymarket (~50 cities worldwide, routine METAR reports) with free weather data: nine forecast models,
ensembles, live station reports, NWS forecasts and official climate reports. Each station is calibrated
on ~400 days of settlements and replayed walk-forward; a price backtest trades those replays against real
historical prices.

How to use it well:
1. scan_opportunities first. Each idea has a market-aware probability (model combined with the price,
   fitted on past prices), edge after fees, a tier and evidence. Tier 'proven' means this kind of idea made
   money at real past prices (90% CI above zero). 'lock' means 95%+ likely with a 95%+ backtested hit rate.
2. analyze_event before recommending anything. Read warnings. Quote the evidence (trades, ROI and its CI).
3. Also check structure_signals (bracket-sum arbitrage, nearby-station and cross-venue mispricing) and the
   maker_quote on each idea: resting orders pay no fee on these venues.
4. If backtest_report shows the model adds nothing beyond the market in a situation, say so.
5. Never present output as financial advice. Caelum is read-only and cannot trade.
"""

READ = ToolAnnotations(readOnlyHint=True, openWorldHint=True, idempotentHint=True)
ACTS = ToolAnnotations(readOnlyHint=False, openWorldHint=True, idempotentHint=True)
server = MCPServer(name="caelum", version=__version__, instructions=INSTRUCTIONS, log_level="WARNING")
engine = Caelum()
watcher = Watcher(engine)
_jobs = {"calibrating": False, "backtesting": False, "watching": False, "last_calibration": None, "last_backtest": None}
_stop = threading.Event()


def _background(name: str, fn) -> bool:
    flag = {"calibration": "calibrating", "backtest": "backtesting"}[name]
    if _jobs[flag]:
        return False

    def run():
        _jobs[flag] = True
        try:
            result = fn()
            _jobs[f"last_{name}"] = {k: v for k, v in result.items() if k in ("built", "already_fresh", "failed", "samples", "events", "window", "generated_at")}
        except Exception as error:  # never let a background job kill the server
            _jobs[f"last_{name}"] = {"error": str(error)[:300]}
        finally:
            _jobs[flag] = False

    threading.Thread(target=run, daemon=True).start()
    return True


async def _run(fn, *args, **kwargs):
    """Run blocking engine work off the event loop; turn expected failures into clear tool errors."""
    try:
        return await anyio.to_thread.run_sync(lambda: fn(*args, **kwargs))
    except (ProviderError, ValueError, KeyError) as error:
        raise ToolError(f"{type(error).__name__}: {error}") from error


def _venues(venue: str) -> tuple[str, ...]:
    return ("kalshi", "polymarket") if venue == "all" else (venue,)


@server.tool(annotations=READ)
async def scan_opportunities(
    venue: str = "all",
    day: str = "all",
    kind: str = "all",
    cities: list[str] | None = None,
    min_edge: float = 0.02,
    tier: str | None = None,
    sort: str = "tier",
    limit: int = 15,
) -> dict:
    """Rank buyable contract sides across open daily temperature markets.

    venue: kalshi | polymarket | all. day: today | tomorrow | all. kind: high | low | all.
    cities: names ("Chicago", "London") or station ids ("MDW", "EGLC"). min_edge: dollars per $1 contract after fees.
    tier: minimum tier proven | lock | strong | lean. sort: tier | evidence | edge | probability | roi.
    Each idea: market-aware probability, model-only probability, market price, fee, edge, tier, the price-backtest
    evidence for similar ideas, a maker quote, the station's hit rate, and warnings.
    """
    return await _run(engine.scan, day, kind, cities, min_edge, tier, sort, max(1, min(limit, 50)), not _jobs["calibrating"], _venues(venue))


@server.tool(annotations=READ)
async def analyze_event(event: str) -> dict:
    """Deep dive on one event: a Kalshi ticker ("KXHIGHNY-26NOV30") or Polymarket slug
    ("highest-temperature-in-london-on-december-1-2026"). Returns the distribution, every side with edge,
    evidence and maker quote, inputs (nine models, blend, observations, preliminary report, rest-of-day nowcast),
    ensemble range, NWS forecast, the station's record, rules and settlement notes."""
    return await _run(engine.analyze, event)


@server.tool(annotations=READ)
async def structure_signals(venue: str = "all") -> dict:
    """Edges from how markets relate, not the forecast: bracket-sum arbitrage (locked profit after fees),
    nearby stations priced against their usual gap, and Kalshi vs Polymarket mispricing (including same-station
    rule checks: the official high can't be below the highest routine report)."""
    return await _run(engine.structure, _venues(venue))


@server.tool(annotations=READ)
async def backtest_report() -> dict:
    """Results of trading Caelum's replayed forecasts against real historical prices: taker P&L by edge threshold
    and venue (model-only and market-aware), maker P&L by margin, and whether the model adds information beyond
    the market price (out-of-sample log loss for market, model and combined)."""
    return await _run(engine.backtest_report)


@server.tool(annotations=ACTS)
async def run_backtest(polymarket: bool = True) -> dict:
    """Start (in the background) a price backtest over the last 90 days of settled events. The first run downloads
    price history (several minutes); later runs reuse the cache. Check progress with status."""
    started = _background("backtest", lambda: engine.backtest(polymarket))
    return {"started": started, "running": _jobs["backtesting"]}


@server.tool(annotations=READ)
async def get_observations(city: str) -> dict:
    """What a station has measured today: high/low so far (climate day and local day, routine reports only),
    latest METAR, recent reports, 6-hour groups, and recent official climate reports for Kalshi stations."""
    return await _run(engine.observations, city)


@server.tool(annotations=READ)
async def get_forecasts(city: str, day: str = "today", unit: str = "F") -> dict:
    """Nine weather models' high and low for a station on a day (today | tomorrow | YYYY-MM-DD), in F or C,
    plus the calibrated blend and how much the models disagree."""
    return await _run(engine.forecasts, city, day, unit)


@server.tool(annotations=READ)
async def track_record(city: str | None = None, kind: str | None = None) -> dict:
    """Forecast accuracy from the walk-forward replay, per target and pooled by venue: MAE, Brier, and the hit rate
    of 95%+ calls next-day and intraday, plus the blend vs the best single model."""
    return await _run(engine.track_record, city, kind)


@server.tool(annotations=READ)
async def list_markets(venue: str = "all", refresh: bool = False) -> dict:
    """Open temperature events (venue, city, station, high/low, date, unit, volume). refresh=true rediscovers Kalshi series."""
    return await _run(engine.markets, refresh, _venues(venue))


@server.tool(annotations=ACTS)
async def start_watch(interval_seconds: int = 120, min_edge: float = 0.03) -> dict:
    """Start a background watcher that re-scans every interval and records alerts: a probability that jumped on new
    data before the price followed, a newly backed idea, or a new bracket-sum arbitrage. Read them with get_alerts."""
    if not _jobs["watching"]:
        watcher.min_edge = min_edge
        _jobs["watching"] = True
        threading.Thread(target=watcher.run, kwargs={"interval": max(60, interval_seconds), "stop": _stop}, daemon=True).start()
    return {"watching": True, "interval_seconds": max(60, interval_seconds)}


@server.tool(annotations=READ)
async def get_alerts(since: str | None = None, limit: int = 50) -> dict:
    """Alerts recorded by the watcher (newest last). since: ISO time to only return newer alerts."""
    return {"watching": _jobs["watching"], "ticks": watcher.ticks, "alerts": watcher.recent(since, limit)}


@server.tool(annotations=ACTS)
async def status(start_calibration: bool = False) -> dict:
    """Background job status: calibration freshness (refit every 72 h), price backtest and watcher.
    start_calibration=true refreshes stale stations now."""
    if start_calibration:
        _background("calibration", engine.calibrate)
    return {**_jobs, "stale_targets": len(engine.stale_targets()), "backtest_available": bool(engine.context().stacking)}


@server.prompt()
def scout(note: str = "") -> str:
    """Find and vet the best weather-market ideas like a careful analyst."""
    return (
        "Act as a disciplined weather-market analyst using the Caelum tools.\n"
        "1. Call scan_opportunities (sort='tier') and structure_signals. 2. For the top 5 ideas call analyze_event.\n"
        "3. For each idea state: venue, side and price, market-aware vs model vs market probability, edge after fees, tier, "
        "the backtest evidence (trades, ROI and its 90% interval), the maker quote, and every warning.\n"
        "4. Prefer ideas whose evidence interval is above zero. Treat a big model-vs-market gap without evidence as a likely blind spot.\n"
        "5. Finish with a ranked shortlist and what would change your mind (the next METAR, the next model run). "
        "This is research, not financial advice." + (f"\nUser note: {note}" if note else "")
    )


@server.prompt()
def skeptic(event: str) -> str:
    """Argue against an idea before anyone acts on it."""
    return (
        f"Use analyze_event('{event}') and get_observations for its station. Argue as hard as you can that the idea is wrong: "
        "fronts, sea breezes, clouds, timing of the high/low, report-vs-official gaps, settlement-rule details, stale data, thin "
        "evidence, a market that knows more. Check backtest_report for this venue and situation. Verdict: robust, fragile, or wrong."
    )


@server.prompt()
def settlement_check(event: str) -> str:
    """Check exactly how and when an event settles."""
    return (
        f"Use analyze_event('{event}'). Explain which station and rule settle it (NWS climate report vs routine METARs), the day window "
        "in local clock time, the unit and rounding, when trading stops, and what the latest reports already lock in."
    )


def run() -> None:
    if engine.stale_targets():
        _background("calibration", engine.calibrate)
    server.run("stdio")
