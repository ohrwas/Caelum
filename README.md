# Caelum

Decision support for daily high/low temperature markets on **Kalshi** (48 series, 24 US cities) and **Polymarket** (about 50 cities worldwide, °F and °C).

For any market, Caelum tells you or your AI agent:
- exactly how it settles;
- what is already decided;
- what the forecasts say;
- how reliable the forecast and the market have each been, measured on past days and past prices.

It never recommends or places a trade.

Agents (Claude Code, Codex) use it through MCP on your existing Claude or ChatGPT subscription. Caelum itself calls no AI model and needs no API key.

## Setup

Requires [uv](https://docs.astral.sh/uv/) and Python 3.11+.

```bash
uv tool install git+https://github.com/ohrwas/Caelum    # from a local clone: uv tool install --editable .
caelum connect claude                                    # or: caelum connect codex
caelum calibrate                                         # first run: ~400 days of history per station (~10 min)
caelum backtest                                          # trust statistics from past prices (~20 min the first time)
```

- `caelum connect <agent> --print` shows the change without making it. Existing configs are backed up, and running it twice is safe. Other MCP clients can run `caelum mcp` over stdio.
- Data lives in `~/.caelum` (override with `CAELUM_HOME`). History is stored incrementally; calibrations refresh every 72 h.
- **Open-Meteo free tier:** 10,000 weighted calls/day per IP.
  - A first full calibration uses about 4,000; refreshes and scans use far less.
  - Short rate limits are retried automatically; daily limits stop with the reset time.
  - Set `OPEN_METEO_API_KEY` to use a paid plan.

## MCP tools

| Tool | Returns |
| --- | --- |
| `screen_markets` | Open markets: phase, hours left, value so far, decided brackets, forecast vs market most likely bracket, largest difference |
| `decision_brief` | One market: settlement, state, outlook, per-bracket forecast/market/combined probability, trust, risks, what would change, related markets |
| `compare_markets` | Whether two markets are the same bet: every settlement difference, the usual gap between their values, the gap priced now |
| `probability` | Forecast and market probability for any range, not just listed brackets |
| `base_rates` | Climatology within a week of a date (15 years of NWS reports for Kalshi stations) |
| `structure_signals` | Bracket prices that sum to a locked gap, nearby stations priced off their usual gap, same-station cross-venue contradictions |
| `trust_report` / `run_backtest` | How forecast, market and both combined performed / rebuild it |
| `start_watch` / `get_events` | Factual events: new report, bracket decided, climate report published, 15-point moves, rules changed |
| `get_observations`, `get_forecasts`, `track_record`, `list_markets`, `status` | Raw readings, nine-model forecasts, forecast accuracy, coverage, job status |

**Prompts:**
- `decide`: a step-by-step decision checklist that ends with trade-offs, not a recommendation.
- `skeptic`: stress-tests a view.
- `settlement_check`: explains exactly how and when a market settles.

## CLI

```bash
caelum screen [--venue kalshi|polymarket|all] [--day today|tomorrow] [--kind high|low] [--city NAME] [--sort difference|closing|volume|decided]
caelum brief KXHIGHNY-26DEC07                   # or a Polymarket slug
caelum compare KXHIGHNY-26DEC07 highest-temperature-in-nyc-on-december-7-2026
caelum prob KXHIGHNY-26DEC07 --at-least 50
caelum base-rates nyc --kind high --at-least 50
caelum structure
caelum trust
caelum watch [--interval 300] [--notify]
caelum obs chicago
caelum forecast london --unit C
caelum track
caelum markets
caelum calibrate [--force]
```

Every command accepts `--json`.

## Data sources (free)

| Source | Used for |
| --- | --- |
| Kalshi public API | Markets, bids/asks, rules, settled results, hourly bid/ask history |
| Polymarket Gamma + CLOB APIs | Markets, prices, fee schedules, results, hourly price history |
| Open-Meteo | Hourly forecasts from 9 models (ECMWF, GFS, ICON, GEM, NBM, HRRR, UKMO, JMA, Meteo-France); archived 1- and 2-day-old runs; 82-member ensembles |
| aviationweather.gov | Live METAR reports at each settlement station |
| Iowa Environmental Mesonet | Worldwide METAR archive; NWS climate reports (Kalshi's settlement values) |
| NWS API | 5-minute station readings (published 1-3 h late) used as hard bounds on the official value; forecasters' outlook (shown, and a risk flag when it disagrees) |

## How settlement works

| Venue | Settles on | Day | Unit |
| --- | --- | --- | --- |
| Kalshi | NWS climate report for the named station (via The Weather Company) | Local standard time all year | °F |
| Polymarket | Highest/lowest temperature in routine METAR reports (no SPECI) at the named airport | Local calendar date, DST included | °F or °C, rounded half up |

The same city is often a different bet: NYC is Central Park on Kalshi and LaGuardia on Polymarket.

## How the numbers are made

1. **Forecast.**
   - Nine models are blended after removing each model's measured bias at the station, weighted by recent skill.
   - Uncertainty is the blend's real errors at that station over the past year, widened when models disagree.
   - On the settlement day, readings so far are hard limits (hourly reports, NWS 5-minute readings, preliminary climate reports) and the rest of the day is nowcast from the latest report.
2. **Replay without look-ahead.** For the last 90 days, the forecast is rebuilt at fixed checkpoints using only data available then: archived forecasts at least 1 day older than the valid hour on the day, or 2 days older the day before.
3. **Market view.** Bracket midpoints rescaled to 100%.
4. **Combined probability.** A logistic regression of the outcome on the forecast and market probabilities, per venue and situation. It is fitted on the oldest 60% of days and scored on the newest 40%.
5. **Trust.** Across every past bracket and checkpoint at real prices: log loss and Brier score of forecast, market and combined, and which was closer when they disagreed by 10-20, 20-30 and 30+ points.

## Results

Run 2026-12-06. `caelum track` and `caelum trust` show current numbers.

**Forecast accuracy** (replay without look-ahead, last 90 days, all stations):

| Venue, situation | Calls at ≥95% | Right | Mean abs. error |
| --- | ---: | ---: | ---: |
| Kalshi, day before | 12,519 | 98.4% | 1.71°F |
| Kalshi, on the day | 106,337 | 99.2% | 1.02°F |
| Polymarket, day before | 155,463 | 99.4% | 1.12° |
| Polymarket, on the day | 590,762 | 99.8% | 0.54° |

**Forecast vs market** (7,052 settled events, 521,224 bracket-checkpoints at real prices):

| Venue, situation | Better guide (log loss) | When they disagreed by 30+ points |
| --- | --- | --- |
| Kalshi, day before | Market (0.341 vs 0.412); combined 0.338 | market closer 69% |
| Kalshi, early on the day | Market (0.340 vs 0.415) | market closer 73% |
| Kalshi, later on the day | Market (0.258 vs 0.395) | market closer 87% |
| Polymarket, day before | Forecast (0.224 vs 0.255); combined 0.203 | forecast closer 89% |
| Polymarket, on the day | Forecast (0.098-0.191 vs 0.131-0.221) | forecast closer 87-88% |

What this means for a decision:
- **On Kalshi, the price has been the better guide.** A forecast that disagrees with it is usually missing something, often 5-minute readings (see Limits). Acting on those disagreements lost about 13% after fees in the backtest.
- **On Polymarket, the forecast has scored better** than recorded prices. Those prices are last trades, which can be stale on thin brackets, so this may not hold against live order books. Treat it as unverified.
- **Every brief carries these numbers** for its own venue and situation, so an agent can weigh a disagreement by its track record.

## Limits

- **Unseen readings.** Kalshi's official value uses continuous sensor readings.
  - Caelum bounds it with the NWS's free 5-minute readings, but those are published 1-3 h late and come in whole °C. Each brief shows how old the latest one is.
  - Some stations, such as Central Park, publish none.
  - So late on the day the market may still know more.
- **Polymarket history** has last prices only, so its market view in the backtest is approximate.
- **Kalshi history** is hourly candle closes.
- **Kalshi's settlement source.** It settles on The Weather Company's report of the NWS value, which normally matches the NWS report but not always.
- **Snapshots.** Quotes are snapshots; check the live book and the rules.

## Development

```bash
uv sync
uv run pytest -q
uv run caelum screen --limit 10
```

| Path | Contents |
| --- | --- |
| `backend/caelum/sources/` | Kalshi, Polymarket, Open-Meteo, METAR/IEM, NWS clients |
| `backend/caelum/model.py`, `calibration.py` | Forecast model; history, fit, no-look-ahead replay |
| `backend/caelum/pricebacktest.py` | Replay vs past prices, trust statistics, combined probability |
| `backend/caelum/brief.py`, `structure.py`, `watch.py` | Decision briefs; cross-market checks; events |
| `backend/caelum/engine.py`, `mcp_server.py`, `cli.py` | Facade, MCP server (official SDK), CLI (Typer) |

## NYC dashboard (original app)

A FastAPI + React view of NYC high-temperature markets.

```bash
cd backend && python3 -m venv .venv && source .venv/bin/activate && pip install -r requirements.txt && uvicorn app.main:app --reload
cd frontend && npm install && npm run dev        # http://localhost:5173
```

Tests: `cd backend && PYTHONPATH=. python -m unittest discover -s tests`. Frontend checks: `cd frontend && npm run lint && npm run build`.
