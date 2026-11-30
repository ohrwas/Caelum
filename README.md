# Caelum

Read-only scanner and MCP server for daily high/low temperature markets on **Kalshi** (48 series, 24 US cities) and **Polymarket** (about 50 cities worldwide, °F and °C).

For every contract, Caelum:
- estimates the probability of each outcome from free weather data;
- adjusts that probability using the market price, fitted on past prices;
- ranks the sides with positive edge after fees;
- attaches evidence from trading the same kind of idea at past prices.

AI agents (Claude Code, Codex, Cursor) use it through MCP on your existing subscription. No API key is needed.

Caelum never logs in to a venue or places orders. Its output is research, not financial advice.

## Setup

Requires [uv](https://docs.astral.sh/uv/) and Python 3.11+.

```bash
uv tool install git+https://github.com/ohrwas/Caelum    # from a local clone: uv tool install --editable .
caelum connect claude                                    # or: codex | cursor
caelum calibrate                                         # first run: ~400 days of history per station
caelum backtest                                          # trade the replayed forecasts against past prices
```

- `caelum connect <agent> --print` shows the change without making it. Existing configs are backed up, and running it twice is safe. Other MCP agents can run `caelum mcp` over stdio.
- Data lives in `~/.caelum` (override with `CAELUM_HOME`). History is stored incrementally, so refreshes (every 72 h) only download new days.
- **Open-Meteo free tier:** 10,000 weighted calls/day per IP.
  - A first full calibration of all ~72 stations uses about 4,000.
  - A refresh uses a few hundred.
  - Scans share a 30-minute forecast cache.
  - On hitting the limit, Caelum stops with the reset time. Set `OPEN_METEO_API_KEY` to use a paid plan.

## MCP tools

| Tool | Returns |
| --- | --- |
| `scan_opportunities` | Ranked contract sides: market-aware and model-only probability, market price, fee, edge, tier, backtest evidence, maker quote, warnings |
| `analyze_event` | One event (Kalshi ticker or Polymarket slug): every side, the 9 model forecasts, observations so far, preliminary climate report, rest-of-day nowcast, ensemble range, NWS forecast, rules |
| `structure_signals` | Bracket-sum arbitrage, nearby-station gaps, Kalshi vs Polymarket contradictions |
| `backtest_report` / `run_backtest` | Price-backtest results / start a new run in the background |
| `start_watch` / `get_alerts` | Background re-scans; alerts when a probability jumps before the price, a backed idea appears, or an arbitrage opens |
| `get_observations`, `get_forecasts`, `track_record`, `list_markets`, `status` | Station readings, model forecasts, forecast accuracy, coverage, job status |

**Prompts:** `scout` (find and vet ideas), `skeptic` (argue against one), `settlement_check` (how and when an event settles).

## CLI

```bash
caelum scan [--venue kalshi|polymarket|all] [--day today|tomorrow] [--kind high|low] [--city NAME] [--tier proven|lock|strong|lean]
caelum event KXHIGHNY-26NOV30            # or a Polymarket slug
caelum structure
caelum backtest [--show]
caelum watch [--interval 120] [--notify]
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
| Kalshi public API | Markets, bids/asks, rules, settled results, hourly bid/ask/trade history |
| Polymarket Gamma + CLOB APIs | Markets, prices, fee schedules, results, hourly price history |
| Open-Meteo | Hourly forecasts from 9 models (ECMWF, GFS, ICON, GEM, NBM, HRRR, UKMO, JMA, Meteo-France); archived 1- and 2-day-old runs; 82-member ensembles |
| aviationweather.gov | Live METAR reports at each settlement station |
| Iowa Environmental Mesonet | Worldwide METAR archive; NWS climate reports (Kalshi's settlement values) |
| NWS API | Forecasters' high (a cross-check that can block a lock) |

## How settlement works

| Venue | Settles on | Day | Unit |
| --- | --- | --- | --- |
| Kalshi | NWS climate report for the named station (via The Weather Company) | Local standard time all year | °F |
| Polymarket | Highest/lowest temperature in routine METAR reports (no SPECI) at the named airport | Local calendar date, DST included | °F or °C, rounded half up |

Even in the same city these are different bets: NYC is Central Park on Kalshi and LaGuardia on Polymarket.

## Method

1. **Blend.**
   - Remove each model's measured bias at the station.
   - Weight models by inverse recent error.
2. **Uncertainty.**
   - Use the blend's real errors at that station over the past year, with no assumed shape.
   - Widen it when the models disagree.
3. **Settlement day.**
   - Readings so far are hard bounds.
   - For Kalshi, the model adds the measured gap by which the official reading beats hourly reports.
   - The rest of the day is nowcast from the latest report.
   - Preliminary climate reports are exact bounds.
4. **Replay.** For the last 90 days, rebuild the forecast at fixed checkpoints using only data available then:
   - checkpoints: 10:00, 16:00 and 22:00 the day before, then every 3 h on the day;
   - archived forecasts at least 1 day older than the valid hour (on the day) or 2 days older (the day before), so the replay never sees a forecast issued after its checkpoint;
   - this makes the replay slightly conservative, because live scans use fresher forecasts.
5. **Market-aware probability.**
   - A logistic regression of the outcome on the model's and the market's probabilities, per venue and situation.
   - It is fitted on the oldest 60% of replay days and tested on the newest 40%.
   - Its model coefficient shows whether the model adds anything beyond the price.
6. **Edge** = probability − ask − taker fee.
   - Kalshi: ⌈0.07·p·(1−p)⌉ to the cent.
   - Polymarket: 0.01·p·(1−p).
   - Makers pay no fee on either venue.
7. **Tiers.**
   - `proven`: ideas of the same venue, situation, checkpoint hour, price and edge range made money at past prices, with a 90% CI above zero, over at least 30 trades.
   - `lock`: ≥95% probability, a ≥95% backtested hit rate for that station and hour, and no warnings.
   - `strong`: ≥80%.
   - `lean`: everything else.
8. **Structure.**
   - **Bracket sums:** buying every YES pays $1 and every NO pays $(n−1). Cheaper means locked profit.
   - **Nearby stations:** priced gap vs the gap usual for that time of year.
   - **Same station across venues:** the official high can't be below the highest routine report. Flags only gaps you could trade at real bids and asks.

## Backtest results

**Corrected results are pending.** The first full run (2026-11-30: 3,453 events, 224,686 samples) had look-ahead. Its same-day checkpoints used archived forecasts partly issued after the checkpoint. That is now fixed.

Re-running needs the Open-Meteo daily quota, which the first run exhausted. Until then, `caelum backtest --show` reports nothing, and no idea is tagged `proven`.

Two findings from the flawed run still hold. Look-ahead can only flatter the model, so its losses are an upper bound on real performance:

| Strategy (Kalshi, 2026-09-16 to 11-28) | Trades | ROI | 90% CI |
| --- | ---: | ---: | ---: |
| Model alone, buy when edge ≥ 2¢ | 20,794 | −3.3% | −5.1% to −1.2% |
| Resting maker bids at fair − 2¢ | 4,860 | −5.4% | −6.4% to −4.5% |

- **The model alone does not beat Kalshi prices** after fees. Any edge has to come from combining the model with the market, from timing, or from structure.
- **Resting bids got adversely selected**: they filled mostly when the price was moving against them. Caelum shows maker quotes only if a backtest shows resting orders were profitable.

## Limits

- Kalshi history is hourly candle closes; real fills for size can be worse.
- Polymarket history has last prices only, so its bid/ask is approximated as price ± 2¢ and its results are approximate.
- Maker fills ignore queue position.
- Kalshi settles on The Weather Company's report of the NWS value. It normally matches the NWS report, but not always.
- Prices are snapshots; check the live book and the rules before acting.

## Development

```bash
uv sync
uv run pytest -q
uv run caelum scan --limit 10
```

| Path | Contents |
| --- | --- |
| `backend/caelum/sources/` | Kalshi, Polymarket, Open-Meteo, METAR/IEM, NWS clients |
| `backend/caelum/model.py`, `calibration.py` | Probability model; history, fit, no-look-ahead replay |
| `backend/caelum/pricebacktest.py` | Replay vs past prices, market-aware probability, evidence |
| `backend/caelum/scanner.py`, `structure.py`, `watch.py` | Edge and tiers; cross-market checks; alerts |
| `backend/caelum/engine.py`, `mcp_server.py`, `cli.py` | Facade, MCP server (official SDK), CLI (Typer) |

## NYC dashboard (original app)

A FastAPI + React view of NYC high-temperature markets.

```bash
cd backend && python3 -m venv .venv && source .venv/bin/activate && pip install -r requirements.txt && uvicorn app.main:app --reload
cd frontend && npm install && npm run dev        # http://localhost:5173
```

Tests: `cd backend && PYTHONPATH=. python -m unittest discover -s tests`. Frontend checks: `cd frontend && npm run lint && npm run build`.
