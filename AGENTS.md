# AGENTS.md

This repo has two parts:
- `caelum`, read-only decision support (CLI and MCP server) for Kalshi and Polymarket daily temperature markets (Python package in `backend/caelum`);
- the original NYC dashboard, built with FastAPI, React and TypeScript.

## Project map

- `backend/caelum/sources/`: Kalshi, Polymarket, Open-Meteo, METAR/IEM and NWS clients (fetch and parse only)
- `backend/caelum/markets.py`: venue-neutral Event, Bracket, settlement Spec and Fees
- `backend/caelum/model.py`: blend, error model and settlement-day distributions (numpy/scipy)
- `backend/caelum/calibration.py`: history download, fit, no-look-ahead walk-forward replay
- `backend/caelum/pricebacktest.py`: replay vs real historical prices; trust statistics and the combined probability (scikit-learn)
- `backend/caelum/brief.py`: decision briefs (settlement, state, outlook, market, trust, risks, what would change)
- `backend/caelum/structure.py`: bracket-sum arbitrage, nearby-station and cross-venue checks
- `backend/caelum/watch.py`: timed re-assessments emitting factual events
- `backend/caelum/engine.py`: the facade used by the CLI and the MCP server
- `backend/caelum/mcp_server.py`, `cli.py`, `connect.py`: MCP (official SDK), Typer CLI, agent registration
- `backend/tests_caelum/`: offline tests for the caelum package
## Commands

```bash
# Caelum package: install, test, try
uv sync && uv run pytest -q
uv run caelum scan --limit 10

# Dashboard backend tests
cd backend && PYTHONPATH=. python -m unittest discover -s tests -v

# Backend development server
cd backend && uvicorn app.main:app --reload

# Frontend checks
cd frontend && npm run lint && npm run build

# Frontend development server
cd frontend && npm run dev
```

## Rules for every task

- Write small, readable functions with names that explain their job.
- Prefer early returns and plain control flow over clever abstractions.
- Explain new ideas from first principles in comments and documentation.
- Keep the application read-only. It must not authenticate to Kalshi or place orders.
- Keep secrets, private keys, `.env`, build output, and dependencies out of git.
- Keep the app live-data only. Do not add invented fallback data when a provider fails.

## When changing the caelum model or scanner

- Every input that changes a probability must be backtestable from archived data; context-only inputs may only add warnings.
- Replays must never see data issued after the checkpoint. Use archived forecasts at least one day older than the valid hour on the settlement day and two days older the evening before.
- Keep the live path and `calibration.replay` doing the same thing, or the backtests stop describing reality.
- Caelum never recommends trades: no edge rankings, tiers or buy/sell language in outputs. Report facts, probabilities and their measured reliability. Bump `calibration.SCHEMA` when calibration output changes.
- Prefer a maintained library over hand-written plumbing (MCP SDK, Typer, numpy/scipy, pandas, scikit-learn, cachetools).

## When changing external data clients

- Set a timeout for every request and surface a useful error.
- Parse provider-specific fields inside the matching client.
- Prefer Kalshi `*_dollars` and `*_fp` fields over removed cent fields.
- Add a parser test for every new contract shape.

## When changing recommendation logic

- Read `docs/AI_CONTEXT.md` first.
- Keep assumptions visible as named constants.
- Preserve the fixed 01 UTC forecast issue time so historical errors remain comparable.
- Keep NBM percentiles as the fallback until enough real KNYC outcomes exist.
- Never seed the calibration ledger with invented rows.
- Return `WAIT` when the data is empty or the signal is weaker than the threshold.
- Describe the result as educational and uncalibrated until backtests prove otherwise.

## When changing the API contract

- Update `backend/app/models.py` and `frontend/src/types.ts` together.
- Keep `GET /api/dashboard` backward compatible unless the user asks for a breaking change.

## When changing the interface

- Preserve loading, empty, error, and live-data states.
- Keep keyboard focus visible and text contrast readable.
- Make every multi-column layout collapse cleanly below 768px.
- Use one accent color and the existing radius scale.

## When writing tests

- Test pure services without network access.
- Cover success, empty input, and failure boundaries.
- Run backend tests, frontend lint, and frontend build before finishing.
