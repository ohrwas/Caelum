"""`caelum mcp`: Caelum as an MCP server. Claude Code, Codex or any MCP agent gets
decision-support tools for Kalshi and Polymarket weather markets, on the user's own subscription.

Caelum supplies facts, forecasts and how reliable each has been. It never recommends a trade.
Built on the official MCP Python SDK. Background threads keep calibrations fresh and, once
started, watch for events.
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
Caelum is decision support for daily high/low temperature markets on Kalshi (24 US cities, settled on NWS
climate reports) and Polymarket (~50 cities worldwide, settled on routine METAR reports). It reports facts,
forecasts and how reliable each has been. It never recommends a trade; decisions belong to the user.

A good process:
1. screen_markets to see what is open (phase, value so far, decided brackets, forecast vs market).
2. decision_brief on a market: settlement rules, current state, forecast outlook, market view, trust
   (how forecast and market have each performed in this situation), risks, and what would change the picture.
3. compare_markets before treating two markets as the same bet (same city often means a different station or rule).
4. base_rates and probability for specific questions; get_observations / get_forecasts for raw data.
5. Present the trade-offs to the user. Quote the trust numbers. If the market has historically been the better
   guide in this situation, say so plainly. Never present output as financial advice.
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
async def screen_markets(venue: str = "all", day: str = "all", kind: str = "all", cities: list[str] | None = None,
                         sort: str = "difference", limit: int = 25) -> dict:
    """Overview of open temperature markets to decide which to look at. Per market: phase, hours left, value so
    far, decided brackets, forecast vs market most likely bracket, the largest forecast-vs-market difference, volume.
    venue: kalshi | polymarket | all. day: today | tomorrow | all. kind: high | low | all.
    sort: difference | closing | volume | decided. No recommendations."""
    return await _run(engine.screen, day, kind, cities, sort, max(1, min(limit, 100)), not _jobs["calibrating"], _venues(venue))


@server.tool(annotations=READ)
async def decision_brief(market: str) -> dict:
    """Everything needed to reason about one market: a Kalshi ticker ("KXHIGHNY-26DEC07") or Polymarket slug
    ("highest-temperature-in-london-on-december-7-2026"). Sections: settlement (rule, station, day window, rounding),
    state (value so far, decided brackets, climate reports), outlook (forecast distribution, nine models, ensemble,
    NWS), brackets (forecast, market and combined probability per bracket), trust (how forecast and market have
    performed in this situation), risks, what_would_change (next report, next model run), related_markets."""
    return await _run(engine.brief, market)


@server.tool(annotations=READ)
async def probability(market: str, at_least: float | None = None, at_most: float | None = None) -> dict:
    """Forecast probability, and the market's implied range, that a market settles within [at_least, at_most]
    (in the market's unit). Works for any threshold, not just the listed brackets."""
    return await _run(engine.probability, market, at_least, at_most)


@server.tool(annotations=READ)
async def compare_markets(market_a: str, market_b: str) -> dict:
    """Are two markets the same bet? Lists every settlement difference (station, rule, day window, unit), the
    historical gap between their settled values at this time of year, the gap the markets imply now, and for the
    same station a rule check (an official high can't be below the highest routine report)."""
    return await _run(engine.compare, market_a, market_b)


@server.tool(annotations=READ)
async def base_rates(city: str, day: str = "today", kind: str = "high", at_least: float | None = None,
                     at_most: float | None = None, venue: str = "kalshi") -> dict:
    """Climatology: how the settled value has been distributed within a week of this date (15 years of NWS
    climate reports for Kalshi stations; ~400 days of METAR extremes otherwise), and how often it fell in a range."""
    return await _run(engine.base_rates, city, day, kind, at_least, at_most, venue)


@server.tool(annotations=READ)
async def structure_signals(venue: str = "all") -> dict:
    """Cross-market consistency: events whose bracket prices sum to a locked-in gap after fees, nearby stations
    priced far from their usual gap, and same-station Kalshi vs Polymarket contradictions at tradeable prices."""
    return await _run(engine.structure, _venues(venue))


@server.tool(annotations=READ)
async def trust_report() -> dict:
    """How the forecast, the market and the two combined have performed against real outcomes and prices, per venue
    and situation, including who was closer when they disagreed by 10-20, 20-30 and 30+ points."""
    return await _run(engine.backtest_report)


@server.tool(annotations=ACTS)
async def run_backtest(polymarket: bool = True) -> dict:
    """Start (in the background) the price backtest behind trust_report: the last 90 days of settled events. The
    first run downloads price history (several minutes). Check progress with status."""
    return {"started": _background("backtest", lambda: engine.backtest(polymarket)), "running": _jobs["backtesting"]}


@server.tool(annotations=READ)
async def get_observations(city: str) -> dict:
    """A station's readings today: high/low so far (climate day and local day, routine reports only), latest METAR,
    recent reports, 6-hour groups, and recent official climate reports for Kalshi stations."""
    return await _run(engine.observations, city)


@server.tool(annotations=READ)
async def get_forecasts(city: str, day: str = "today", unit: str = "F") -> dict:
    """Nine weather models' high and low for a station on a day (today | tomorrow | YYYY-MM-DD), in F or C, plus the
    calibrated blend and how much the models disagree."""
    return await _run(engine.forecasts, city, day, unit)


@server.tool(annotations=READ)
async def track_record(city: str | None = None, kind: str | None = None) -> dict:
    """Forecast accuracy from the walk-forward replay (no look-ahead), per station and pooled by venue."""
    return await _run(engine.track_record, city, kind)


@server.tool(annotations=READ)
async def list_markets(venue: str = "all", refresh: bool = False) -> dict:
    """Open temperature events (venue, city, station, high/low, date, unit, volume). refresh=true rediscovers Kalshi series."""
    return await _run(engine.markets, refresh, _venues(venue))


@server.tool(annotations=ACTS)
async def start_watch(interval_seconds: int = 300) -> dict:
    """Start a background watcher that re-assesses open markets and records factual events: new reports, brackets
    decided, climate reports published, forecast or market moves of 15+ points, rule changes, bracket-sum gaps."""
    if not _jobs["watching"]:
        _jobs["watching"] = True
        threading.Thread(target=watcher.run, kwargs={"interval": max(120, interval_seconds), "stop": _stop}, daemon=True).start()
    return {"watching": True, "interval_seconds": max(120, interval_seconds)}


@server.tool(annotations=READ)
async def get_events(since: str | None = None, types: list[str] | None = None, limit: int = 100) -> dict:
    """Events recorded by the watcher (newest last). since: ISO time. types: filter, e.g. ["new_report", "bracket_decided"]."""
    return {"watching": _jobs["watching"], "ticks": watcher.ticks, "events": watcher.recent(since, limit, types)}


@server.tool(annotations=ACTS)
async def status(start_calibration: bool = False) -> dict:
    """Background job status: calibration freshness (refit every 72 h), price backtest and watcher.
    start_calibration=true refreshes stale stations now."""
    if start_calibration:
        _background("calibration", engine.calibrate)
    ctx = engine.context()
    return {**_jobs, "stale_targets": len(engine.stale_targets()), "trust_available": bool(ctx.trust)}


@server.prompt()
def decide(market: str, question: str = "") -> str:
    """Walk through a decision about one market, step by step, without recommending a trade."""
    return (
        f"Help me think through market {market} using Caelum. Work in this order and keep each step short:\n"
        "1. Settlement: call decision_brief. Say exactly what decides it, the day window in local time, and when the answer is final.\n"
        "2. State: what is already known (value so far, decided brackets, climate reports).\n"
        "3. Outlook vs market: where the forecast and the market agree and differ, bracket by bracket.\n"
        "4. Trust: quote the trust numbers for this situation. Which view has been the better guide, and by how much?\n"
        "5. Risks: list the specific risks from the brief and any you see (check compare_markets for related markets).\n"
        "6. What would change the picture, and when.\n"
        "End with the trade-offs in plain words and the open questions. Do not tell me what to trade."
        + (f"\nMy question: {question}" if question else "")
    )


@server.prompt()
def skeptic(market: str) -> str:
    """Stress-test a view of a market before anyone relies on it."""
    return (
        f"Use decision_brief('{market}') and get_observations for its station. Argue as hard as you can against the forecast's view: "
        "fronts, sea breezes, clouds, timing of the high/low, the gap between reports and the official value, settlement-rule "
        "details, stale data, a market that may know more. Use trust_report for this venue and situation. Verdict: robust, fragile, or wrong."
    )


@server.prompt()
def settlement_check(market: str) -> str:
    """Explain exactly how and when a market settles."""
    return (
        f"Use decision_brief('{market}'). Explain which station and rule settle it (NWS climate report vs routine METARs), the day window "
        "in local clock time, the unit and rounding, when trading stops, what the latest reports already decide, and how it differs "
        "from related markets in the same city."
    )


def run() -> None:
    if engine.stale_targets():
        _background("calibration", engine.calibrate)
    server.run("stdio")
