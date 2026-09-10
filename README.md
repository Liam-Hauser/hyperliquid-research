# hyperliquid_general

A research/backtesting platform for trading ideas on Hyperliquid perps —
market making first, others later. Read-only against Hyperliquid; writes
only to a shared TimescaleDB reference database. This repo does **not**
place orders or run anything live.

See `docs/superpowers/specs/2026-09-10-research-platform-design.md` for
the full design: the `research/` package layout, the `Idea`/
`ExecutionModel`/`SimulationEngine` architecture, the data layer, and the
first concrete deliverable (a funding-aware market-making quoter, tested
on low-volatility/high-funding tickers like `BIRD-USDC`).

## Status

Design approved, implementation not yet started. This repo previously
contained a live cross-dex funding-arbitrage trading bot; that code has
been removed in favor of a research-only focus — see git history if you
need to reference it.

## Setup

```
py -3.13 -m venv .venv
./.venv/Scripts/pip install -r requirements-dev.txt
```

Copy `.env.example` to `.env` and fill in `REFERENCE_DATABASE_URL` (the
shared TimescaleDB instance `research/` reads from and writes new
tables into — see the design spec's §10 for exactly which tables are
reused as-is vs. newly added).

## Running the test suite

```
./.venv/Scripts/python -m pytest -q
```
