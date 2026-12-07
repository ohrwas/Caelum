---
name: verify
description: How to verify Caelum changes at its real surfaces (the caelum CLI and the MCP server over stdio) against live data.
---

# Verifying Caelum

Surfaces: the `caelum` CLI and `caelum mcp` (MCP over stdio). Both read live Kalshi, Polymarket and weather data.

## Setup

```bash
uv sync                      # creates .venv with the caelum entry point
C=.venv/bin/caelum           # the real console script
```

Data comes from `~/.caelum` (calibrations, backtest, history cache). If `caelum track` shows nothing, run
`$C calibrate` (~10 min) and `$C backtest` (~5-20 min) first. Open-Meteo's free quota is 10,000 weighted
calls/day per IP; a full calibration uses ~4,000.

## Flows worth driving

```bash
$C screen --limit 6 --sort closing          # phases incl. day_over, decided brackets
$C markets --venue kalshi --json            # pick a live ticker (e.g. KXHIGHNY-<date>)
$C brief KXHIGHNY-26DEC07                   # all brief sections; trust readings
$C brief highest-temperature-in-nyc-on-december-7-2026
$C compare KXHIGHNY-26DEC07 highest-temperature-in-nyc-on-december-7-2026   # expect RELATED
$C prob KXHIGHNY-26DEC07 --at-least 66
$C base-rates nyc --kind high --at-least 50
$C trust
timeout 600 $C watch --interval 60          # run across :51-:56 UTC to catch routine METARs
```

MCP: drive with the official client (`mcp.client.stdio.stdio_client` + `ClientSession`, command
`.venv/bin/caelum`, args `["mcp"]`). Results are in `res.structured_content["result"]` (mcp 2.x uses snake_case
fields: `server_info`, `structured_content`, `is_error`).

## Probes that should fail cleanly (exit 1, one `error:` line)

`brief KXHIGHNY-99ZZZ99`, a bad Polymarket slug, `prob <market>` with no range, `base-rates atlantis`,
`connect cursor`, `screen --sort bogus`.

## Gotchas

- zsh does not word-split `$cmd` in loops; use `${=cmd}`.
- `screen` over both venues takes ~10-15 s; a watcher pass takes ~45-60 s, so short intervals give few passes.
- `connect claude|codex` edits real agent configs: use `--print` when verifying.
