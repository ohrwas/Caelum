"""`caelum mcp`: Caelum as an MCP server, so Claude Code, Codex, Cursor or any MCP agent
can scout Kalshi temperature markets with the user's own subscription.

Built on the official MCP Python SDK. All tools are read-only. While the server runs,
a background thread keeps each station's calibration (backtest) fresh so tool calls
stay fast.
"""

import threading

import anyio
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from caelum import __version__
from caelum.engine import Caelum
from caelum.http import ProviderError

INSTRUCTIONS = """\
Caelum scouts Kalshi daily high/low temperature markets in 24 US cities using free weather data:
nine forecast models (Open-Meteo), ECMWF/GFS ensembles, live METAR station reports, NWS forecasts and
official NWS climate reports. Each station's model is calibrated on ~400 days of real settlements and
backtested walk-forward.

How to use it well:
1. scan_opportunities first. Ideas come ranked with edge (model probability - ask - fee) and a tier.
   'lock' = 95%+ model probability AND a 95%+ backtested hit rate for that station and time of day AND
   no warnings. Treat 'strong'/'lean' as ideas to investigate, not conclusions.
2. analyze_event on any idea before recommending it: compare model, market, NWS and ensemble; read warnings.
3. A large gap between the model and a liquid market is more often a model blind spot than free money.
   Say so when it happens.
4. Never present output as financial advice. Caelum is read-only and cannot trade.
"""

annotations = ToolAnnotations(readOnlyHint=True, openWorldHint=True, idempotentHint=True)
server = MCPServer(name="caelum", version=__version__, instructions=INSTRUCTIONS, log_level="WARNING")
engine = Caelum()
_background = {"running": False, "last": None}


def _refresh_calibrations() -> None:
    if _background["running"]:
        return
    _background["running"] = True
    try:
        _background["last"] = engine.calibrate()
    except Exception as error:  # never let the background job kill the server
        _background["last"] = {"error": str(error)}
    finally:
        _background["running"] = False


async def _run(fn, *args, **kwargs):
    """Run blocking engine work off the event loop; turn expected failures into clear tool errors."""
    try:
        return await anyio.to_thread.run_sync(lambda: fn(*args, **kwargs))
    except (ProviderError, ValueError, KeyError) as error:
        raise ToolError(f"{type(error).__name__}: {error}") from error


@server.tool(annotations=annotations)
async def scan_opportunities(
    day: str = "all",
    kind: str = "all",
    cities: list[str] | None = None,
    min_edge: float = 0.02,
    tier: str | None = None,
    sort: str = "tier",
    limit: int = 15,
) -> dict:
    """Rank buyable contract sides across every open Kalshi daily temperature market.

    day: today | tomorrow | all. kind: high | low | all. cities: names like "Chicago" or codes like "MDW".
    min_edge: minimum dollars of edge per $1 contract after fees. tier: lock | strong | lean (minimum tier).
    sort: tier | edge | probability | roi. Returns ranked ideas with model vs market probability, fee, edge,
    tier, the station's backtested hit rate for the situation, and warnings.
    """
    return await _run(engine.scan, day, kind, cities, min_edge, tier, sort, max(1, min(limit, 50)), not _background["running"])


@server.tool(annotations=annotations)
async def analyze_event(event: str) -> dict:
    """Deep dive on one event (e.g. "KXHIGHNY-26NOV30"): model distribution, every bracket with model vs
    market and edge on both sides, the inputs (nine model forecasts, blend, observations so far, preliminary
    climate report, rest-of-day forecast), ECMWF/GFS ensemble range, NWS forecast, the station's backtest
    record for this situation, the contract rules and settlement notes."""
    return await _run(engine.analyze, event)


@server.tool(annotations=annotations)
async def get_observations(city: str) -> dict:
    """What a settlement station has measured today: high/low so far, latest METAR, recent reports, 6-hour
    max/min groups, and the last three official climate reports (marked final or preliminary)."""
    return await _run(engine.observations, city)


@server.tool(annotations=annotations)
async def get_forecasts(city: str, day: str = "today") -> dict:
    """Each of nine weather models' high and low for a station on a day (today | tomorrow | YYYY-MM-DD),
    plus Caelum's bias-corrected, skill-weighted blend and how much the models disagree."""
    return await _run(engine.forecasts, city, day)


@server.tool(annotations=annotations)
async def track_record(city: str | None = None, kind: str | None = None) -> dict:
    """How accurate Caelum has really been: walk-forward backtest per station (MAE, Brier score, and the hit
    rate of its 95%+ calls next-day, same-day and intraday), plus the blend vs the best single model.
    Omit city for every station and the pooled totals."""
    return await _run(engine.track_record, city, kind)


@server.tool(annotations=annotations)
async def list_markets(refresh: bool = False) -> dict:
    """Open Kalshi daily temperature events Caelum covers (city, station, high/low, date, volume).
    refresh=true rediscovers series from Kalshi, picking up newly listed cities."""
    return await _run(engine.markets, refresh)


@server.tool(annotations=ToolAnnotations(readOnlyHint=False, openWorldHint=True, idempotentHint=True))
async def calibration_status(start_refresh: bool = False) -> dict:
    """Which stations have a fresh calibration (refit every 72 hours from ~400 days of history) and whether a
    background refresh is running. start_refresh=true starts one (about 90 seconds for all 24 stations)."""
    if start_refresh:
        threading.Thread(target=_refresh_calibrations, daemon=True).start()
    return {"running": _background["running"], "stale_stations": engine.stale_stations(), "last_refresh": _background["last"]}


@server.prompt()
def scout(budget_note: str = "") -> str:
    """Find today's best Kalshi weather opportunities, checked like a careful analyst."""
    return (
        "Act as a disciplined weather-market analyst using the Caelum tools.\n"
        "1. Call scan_opportunities (sort='tier'). 2. For the top 5 ideas call analyze_event.\n"
        "3. For each idea state: side and price, model vs market probability, edge after fees, tier, the station's "
        "backtested hit rate for this situation, and every warning. 4. Discard any idea where NWS, the ensemble or a "
        "liquid market contradicts the model unless you can explain why the model should win.\n"
        "5. Finish with a short ranked shortlist and what would change your mind (e.g. the next METAR). "
        "This is research, not financial advice." + (f"\nUser note: {budget_note}" if budget_note else "")
    )


@server.prompt()
def skeptic(event: str) -> str:
    """Argue against an idea before anyone acts on it."""
    return (
        f"Use analyze_event('{event}') and get_observations for its city. Argue as hard as you can that the model is "
        "wrong: missing fronts, sea breezes, cloud cover, timing of the high/low, the gap between hourly reports and "
        "the official reading, settlement-source differences, stale data. Then give a verdict: robust, fragile, or wrong."
    )


@server.prompt()
def settlement_check(event: str) -> str:
    """Check exactly how and when an event settles."""
    return (
        f"Use analyze_event('{event}'). Explain in plain words which station and climate report settle it, the "
        "climate-day window in local clock time, when trading stops, and what the latest official report already says."
    )


def run() -> None:
    if engine.stale_stations():
        threading.Thread(target=_refresh_calibrations, daemon=True).start()
    server.run("stdio")
