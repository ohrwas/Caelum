# Caelum

Read-only scanner and MCP server for Kalshi daily high/low temperature markets. It covers 48 series in 24 US cities.

For every contract, Caelum estimates the probability of each outcome from free weather data, compares it with the price, and ranks the sides with positive edge after fees. AI agents (Claude Code, Codex, Cursor) use it through MCP on your existing subscription. No API key is needed.

Caelum never logs in to Kalshi or places orders. Its output is research, not financial advice.

## Setup

Requires [uv](https://docs.astral.sh/uv/) and Python 3.11+.

```bash
uv tool install git+https://github.com/ohrwas/Caelum    # from a local clone: uv tool install --editable .
caelum connect claude                                    # or: codex | cursor
```

- `caelum connect <agent> --print` shows the change without making it. Existing configs are backed up, and running it twice is safe.
- Other MCP agents can run `caelum mcp` as a stdio server.
- **First run:** calibration downloads about 400 days of history per station (about 90 s for all 24 stations). While an agent is connected, it refreshes every 72 h in the background. Data is stored in `~/.caelum` (override with `CAELUM_HOME`).

## MCP tools

| Tool | Returns |
| --- | --- |
| `scan_opportunities` | Ranked contract sides: model vs market probability, ask, fee, edge, tier, backtested hit rate, warnings |
| `analyze_event` | One event: every bracket with edge on both sides, the 9 model forecasts, observations so far, preliminary climate report, ensemble range, NWS forecast, rules |
| `get_observations` | A station's high/low so far today, latest METAR, last 3 climate reports |
| `get_forecasts` | The 9 models' high/low for a day, plus the calibrated blend |
| `track_record` | Backtest results per station, plus pooled totals |
| `list_markets` | Open events covered |
| `calibration_status` | Calibration freshness; can start a refresh |

**Prompts:** `scout` (find and vet the best ideas), `skeptic` (argue against one idea), `settlement_check` (how and when an event settles).

## CLI

```bash
caelum scan [--day today|tomorrow] [--kind high|low] [--city NAME] [--tier lock|strong|lean] [--sort tier|edge|probability|roi]
caelum event KXHIGHNY-26NOV30
caelum obs chicago
caelum forecast miami --day tomorrow
caelum track [CITY]
caelum calibrate [--force]
caelum markets [--refresh]
```

Every command accepts `--json`.

## Data sources (all free, no keys)

| Source | Used for |
| --- | --- |
| Kalshi public API | Markets, bids/asks, sizes, rules |
| Open-Meteo forecast | Hourly forecasts from 9 models: ECMWF, GFS, ICON, GEM, NBM, HRRR, UKMO, JMA, Meteo-France |
| Open-Meteo previous-runs | Archived same-day and day-ahead forecasts, for calibration and backtests |
| Open-Meteo ensemble | 82 ECMWF + GFS members (context only) |
| aviationweather.gov | Live METAR reports at each settlement station |
| Iowa Environmental Mesonet | NWS climate reports (the settlement values) and the METAR archive |
| NWS API | Forecasters' high (a cross-check that can block a lock) |

## Method

1. **Blend.** Remove each model's measured bias at the station, then weight models by inverse recent error.
2. **Uncertainty.** Use the blend's actual errors at the station over the past year, with no assumed shape. Errors are scaled up when models disagree.
3. **Settlement day.**
   - The observed extreme is a hard bound.
   - The model adds the per-station gap by which the official value usually beats hourly reports (usually 0–2°F).
   - The rest of the day is nowcast from the latest report.
   - A preliminary NWS climate report is treated as exact.
   - Days use local standard time, as the climate reports do.
4. **Edge** = model probability − ask − Kalshi taker fee.
5. **Tier.**
   - `lock` needs all of:
     - model probability ≥ 95%
     - that station's backtested hit rate in the same situation ≥ 95%, over ≥ 30 calls
     - no warnings: no stale data, no wide spread, no ≥2.5°F gap to the NWS forecast, no ≥30-point gap to a liquid market
   - `strong`: probability ≥ 80%.
   - `lean`: everything else.

## Backtest results

Walk-forward over the last 90 days per station: each day is predicted only from earlier data and scored on six Kalshi-shaped brackets. Run 2026-11-30 across all 48 station/kind pairs.

| Situation | Calls at ≥95% | Correct | Mean abs. error |
| --- | ---: | ---: | ---: |
| Next day | 6,120 | 98.6% | 1.54°F |
| Same day, before observations | 11,259 | 99.5% | 0.97°F |
| Intraday, with observations | 109,664 | 99.2% | 0.94°F |

| Next-day forecast (mean abs. error) | °F |
| --- | ---: |
| Caelum blend | 1.49 |
| Best single model, per station | 1.80 |
| Raw NOAA NBM | 2.10 |

`caelum track` shows current numbers per station.

## Limits

- Most ≥95% calls are on contracts already priced at 93–99¢. A high hit rate does not mean high profit.
- The backtest is scored against settlements, not against historical Kalshi prices. A large gap from a liquid market is more often a model blind spot than an edge.
- One station/kind scored 87% on next-day ≥95% calls; the lock rule excludes it.
- Archived same-day forecasts are fresher than what is live at the same hour. Calls before 10 AM are judged with day-ahead errors; later calls may be slightly optimistic.
- Kalshi settles on The Weather Company's report of the NWS climate value. It normally matches the NWS report, but not always.

## Development

```bash
uv sync
uv run pytest -q                 # offline tests
uv run caelum scan --limit 10
```

| Path | Contents |
| --- | --- |
| `backend/caelum/sources/` | Data clients (fetch and parse only) |
| `backend/caelum/model.py` | Blend, error model, settlement-day distributions |
| `backend/caelum/calibration.py` | History download, fit, walk-forward backtest |
| `backend/caelum/scanner.py` | Fees, edge, tiers, ranking |
| `backend/caelum/engine.py` | Facade used by the CLI and the MCP server |
| `backend/caelum/mcp_server.py`, `cli.py`, `connect.py` | MCP server (official SDK), CLI (Typer), agent registration |

## NYC dashboard (original app)

FastAPI + React view of NYC high-temperature markets.

```bash
cd backend && python3 -m venv .venv && source .venv/bin/activate && pip install -r requirements.txt && uvicorn app.main:app --reload
cd frontend && npm install && npm run dev        # http://localhost:5173
```

Tests: `cd backend && PYTHONPATH=. python -m unittest discover -s tests`. Frontend checks: `cd frontend && npm run lint && npm run build`. Design notes are in `docs/`.
