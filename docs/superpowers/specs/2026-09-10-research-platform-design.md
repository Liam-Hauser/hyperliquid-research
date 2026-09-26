# Research/backtesting platform for Hyperliquid perp ideas — design

Status: approved (10 rounds of independent review, plus live-API/live-schema verification). Ready for implementation planning.

## 1. Purpose

`perp_pairs` (now `hyperliquid_general`) previously contained a live
cross-dex funding-arbitrage bot (`funding_bot.py`, `risk.py`, `strategy.py`,
`models.py`) hard-wired to the "same underlying dual-listed on `para` and
`xyz`" trade. That code has been removed — this repo is now research-only,
and this spec defines the one thing it does: a research/backtesting
platform for testing trading ideas against Hyperliquid perp data — market
making first, others later — without editing shared engine code every time
the idea changes. Cross-venue, multi-leg ideas (the shape the removed bot
needed) are out of scope for `SimulationEngine`; they live in the separate
`research/basis/` package (see `2026-09-25-basis-screener-design.md`) — see §3.

Concrete first deliverable (Phase 1): quantify how much a perp's funding
rate should influence a simple market-making quoter's behavior on
low-volatility, high-funding tickers (e.g. `BIRD-USDC`-style listings), by
running the same quoter with a "funding knob" set to different strengths and
comparing results.

## 2. Goals

- **No recoding to switch ideas — scoped to single-asset ideas.** A new
  idea that decides on one `(dex, ticker)` at a time (whether it emits
  `TargetInventory` or `Quote`) is a new class implementing a small
  interface; nothing in the engine, data layer, or reporting changes. A
  cross-venue idea that needs *joint* state across two legs at once (the
  shape the existing dual-listed arb bot needs) is explicitly a different,
  larger extension — see §3 and §9 for why this platform doesn't promise
  "no recoding" for that case yet.
- **Modular, OOP, single-responsibility units.** Each class answers "what do
  you do / how do I use you / what do you depend on" without reading its
  internals.
- **Reuses the existing reference database** (`REFERENCE_DATABASE_URL`, a
  TimescaleDB instance with an already-designed but currently empty schema)
  rather than inventing a parallel storage convention. New tables follow its
  existing column/typing conventions.
- **Research-only.** This repo no longer runs anything live: the previous
  cross-dex funding-arbitrage bot (`funding_bot.py`, `risk.py`,
  `strategy.py`, `models.py`, `hl_exchange.py`, `state_store.py`, `db/`,
  the old `backtest.py`) has been removed rather than kept alongside
  `research/` — there is exactly one thing this repo does now, not two
  parallel approaches. Where a design decision below carries over a
  pattern from that removed code (e.g. the Gate/Guard shape in the old
  `risk.py`), it's cited for precedent, not because the file still exists
  to import from.
- **Honest about approximation.** Every simplification (touch-based fills,
  notional-based funding, etc.) is stated as a stated limitation in both the
  code and the run output, the same way `backtest.py`'s `BACKTEST_DISCLAIMER`
  already does — not asserted as more accurate than it is.

## 3. Non-goals (Phase 1)

- Full L2 order-book replay / queue-position-aware fill simulation. The data
  layer is shaped so this can be added later (§10.4) without an engine
  rewrite, but Phase 1 does not build it.
- External reference-price / oracle-deviation tracking for real-world-asset
  perps (stocks etc.). Explicitly deferred; noted as a future data-source
  seam in §10.5.
- Live trading, paper trading, or any code path that calls Hyperliquid's
  `/exchange` endpoint. This platform only ever reads market data and writes
  to `REFERENCE_DATABASE_URL`.
- Any idea that needs *joint* state across two or more `(dex, ticker)`
  legs at once — including the removed dual-listed arb strategy's shape.
  §9's engine loop calls `idea.on_bar` once per asset with that asset's
  own `AssetState`; giving an idea visibility across multiple assets'
  state simultaneously would need a different `on_bar` signature or a
  second engine variant. This is a real scope boundary, not an oversight
  — `SimulationEngine` covers single-asset ideas only, full stop. Cross-venue
  pair research lives in the separate `research/basis/` package (see the
  basis-screener spec) rather than being "single-asset now, multi-asset in a
  later phase of this document."

## 4. Package layout

The only package in the repo now that the removed bot's files are gone:

```
research/
  data/
    hl_market_client.py   # general REST client: any dex, any ticker
    reference_db.py        # engine/session factory for REFERENCE_DATABASE_URL
    schema.py               # SQLAlchemy models: new tables only (assets is reused as-is)
    backfill.py              # idempotent history puller (CLI-invoked)
    repository.py            # read-side query functions used by engine/ideas, plus ensure_asset (§10.4), its one write path
  domain/
    market_state.py        # pure dataclasses: Bar, AssetState (no I/O, no venue coupling)
  ideas/
    base.py                # Idea ABC, Intent family (TargetInventory, Quote)
    simple_quoter.py        # Phase 1 idea
  engine/
    simulation.py           # SimulationEngine
    execution_models.py     # ExecutionModel ABC + TouchFillExecutionModel (+ later: ImmediateFillExecutionModel)
    ledger.py                # PortfolioLedger
    metrics.py               # performance metric computation from a finished run
  reporting/
    report.py               # writes run_output/<timestamp>/{fills.csv,summary.json,equity_curve.png}
  cli.py                     # `python -m research.cli backfill ...` / `run ...` / `sweep ...`
  config.py                  # ResearchConfig dataclass(es) — the only Config in the repo now
  basis/                     # cross-venue pair research (screener now, backtester later); see 2026-09-25-basis-screener-design.md

alembic_research/            # separate Alembic chain, targets REFERENCE_DATABASE_URL only
tests/research/              # mirrors research/ package structure
```

`funding_bot.py`, `risk.py`, `strategy.py`, `models.py`, `hl_client.py`,
`hl_exchange.py`, `state_store.py`, `db/`, and the old `backtest.py`/
`historical_data.py` have been deleted from this repo (git history has
them if ever needed for reference) — there is nothing left for
`research/` to avoid importing from, because there's nothing left, not
because of a discipline `research/` maintains going forward.

## 5. Domain model (`research/domain/market_state.py`)

Pure, no I/O — mirrors the existing `models.py` philosophy but is
venue-general (a single `(dex, ticker)`, not a dual-listed pair):

```python
class Side(str, Enum):
    LONG = "long"
    SHORT = "short"

@dataclass(frozen=True)
class Bar:
    dex: str
    ticker: str
    t_ms: int          # bar close time, epoch ms
    open: float
    high: float
    low: float
    close: float
    volume: float
    funding_rate: float | None   # this period's printed rate, if any

@dataclass(frozen=True)
class AssetState:
    """Everything an Idea needs to decide, immediately after a bar has
    closed."""
    bar_history: tuple[Bar, ...]  # chronological, most recent last -- INCLUDES the bar that just closed
    position_qty: float          # signed: + long, - short
    position_avg_px: float | None
    cum_funding_usd: float
```

`AssetState.bar_history` includes the bar that just closed — that bar is
already fully realized by the time `on_bar` is called for it, so there is
no look-ahead in reading its close. What prevents look-ahead is that the
`Intent` this produces only rests through the *next* bar (§9), which
hasn't happened yet. `bar_history` is a `tuple`, not a `list` — `AssetState`
is `frozen=True`, but a frozen dataclass only stops the *field* from being
reassigned, not a mutable list's contents from being appended to; a `tuple`
closes that gap structurally rather than relying on `build_asset_state`
remembering to always construct a fresh list. Because §9 only calls `build_asset_state`/`on_bar`
for an asset once that asset actually has a bar at `t_ms` (see the
missing-bar handling in §9 below), `bar_history` is never empty when
`on_bar` runs — an asset's first-ever call already has exactly one bar in
it. *(An earlier draft said `on_bar` "may return `None` when
`bar_history` is empty" — dead text from before the just-closed bar was
included in history; removed, since that case can no longer occur.)*

*(Correction from independent review: an earlier draft excluded the
just-closed bar, reasoning that was more conservative against look-ahead.
Tracing concrete bar indices through §9's loop showed that was wrong in
the other direction — it silently created a two-bar lag between decision
and fill, contradicting §8.2's stated one-bar relationship. Including the
just-closed bar is both correct and simpler; §9's loop is updated to
match.)*

## 6. Idea abstraction (`research/ideas/base.py`)

```python
class Intent(ABC):
    ...

@dataclass(frozen=True)
class TargetInventory(Intent):
    """Signal-style ideas: 'be long/short this much.'"""
    qty: float

@dataclass(frozen=True)
class Quote(Intent):
    """Market-making ideas: rest these two orders for one bar."""
    bid_px: float
    bid_sz: float
    ask_px: float
    ask_sz: float

class Idea(ABC):
    intent_type: ClassVar[type[Intent]]  # which Intent subclass on_bar() returns

    @abstractmethod
    def on_bar(self, state: AssetState, config: Any) -> Intent | None:
        """Called once per (asset, bar). Pure function of `state` and
        `config` -- no I/O, no hidden state beyond what the Idea itself
        owns (e.g. an EMA it maintains internally is fine; reaching back
        into the engine or database is not). The ABC declares `config:
        Any` since each concrete `Idea` narrows it to its own config type
        -- `SimpleQuoterIdea.on_bar`'s signature narrows to `config:
        SimpleQuoterConfig` (§11), not something a future idea's config
        type has to be compatible with."""
```

`Idea.intent_type` is a concrete class attribute (e.g.
`SimpleQuoterIdea.intent_type = Quote`), not a convention inferred from the
return type — §8.1 shows how it's checked against `ExecutionModel` at
wiring time. This is the seam that lets Phase 1 ship a `Quote`-based idea
and a future idea ship a `TargetInventory`-based one without the engine
caring which.

## 7. Phase 1 idea: `SimpleQuoterIdea`

### 7.1 Behavior

Each bar, computes a bid/ask around the previous bar's close:

```
mid = state.bar_history[-1].close
current_funding_ann_pct = annualize(state.bar_history[-1].funding_rate)  # None if this bar has no matching funding print (see §10.7)
inventory_skew = -inventory_skew_bps_per_unit * state.position_qty
funding_skew   = 0.0 if current_funding_ann_pct is None else -funding_skew_weight * funding_skew_bps_per_ann_pct * current_funding_ann_pct
center = mid * (1 + (inventory_skew + funding_skew) / 10_000)
bid_px = center * (1 - half_spread_bps / 10_000)
ask_px = center * (1 + half_spread_bps / 10_000)

bid_sz = max(0.0, min(quote_size, max_inventory - state.position_qty))
ask_sz = max(0.0, min(quote_size, state.position_qty + max_inventory))
return None if bid_sz == 0.0 and ask_sz == 0.0 else Quote(bid_px, bid_sz, ask_px, ask_sz)
```

- `inventory_skew_bps_per_unit`, `half_spread_bps`, `quote_size`: ordinary MM
  parameters, always active.
- `funding_skew_weight` **is the knob**: `0.0` makes this a funding-blind
  quoter (a legitimate baseline); `1.0` fully leans the quotes toward
  *collecting* funding. Running the same `SimpleQuoterIdea` at
  `funding_skew_weight ∈ {0, 0.25, 0.5, 0.75, 1}` against the same
  ticker/window is the Phase 1 experiment.
- **Sign, worked through explicitly, because an earlier draft got this
  backwards and it's the sign of the whole experiment:** on Hyperliquid,
  positive funding means longs pay shorts — the short side is the one
  *collecting*. A quoter that wants to collect funding should therefore
  bias toward accumulating a **short** position when funding is positive,
  which means *lowering* `center` (a lower ask is more likely to be hit,
  selling into short; a lower bid is less likely to be hit, buying less).
  The formula's leading `-` sign encodes exactly that: positive
  `current_funding_ann_pct` combined with a positive, "how strongly should
  I lean into this" `funding_skew_bps_per_ann_pct` produces a *negative*
  `funding_skew`, lowering `center`. `funding_skew_bps_per_ann_pct` is
  meant to be entered as a positive sensitivity magnitude — the
  collection-direction sign is built into the formula, not something a
  CLI user has to get right by guessing whether to type a negative
  number. (An earlier draft omitted the leading `-` entirely, which
  biased the quoter toward *paying* funding at `funding_skew_weight > 0`
  — the opposite of the intended experiment — and separately wrote this
  term as `weight * sign(x) * k * |x|`, algebraically identical to
  `weight * k * x` since `sign(x) * |x| = x`; simplified to the direct
  product since nothing in Phase 1 needs the two apart.)
- `max_inventory` **is a true hard cap, not just a stop-quoting
  threshold**: `bid_sz`/`ask_sz` are clamped to whatever room remains
  before `position_qty` would cross `±max_inventory`, not merely zeroed
  once already past it. A stop-quoting-only version (zero size once
  *already* at the cap) would still let one fill of `quote_size` overshoot
  the cap by up to a full `quote_size` — a real gap an earlier draft had,
  caught by independent review, since that draft's docstring claimed a
  hard cap while the logic only implemented the weaker threshold. Clamping
  the size itself is what makes "hard cap" true. Proof, since both fills
  can land in the same bar (§9's fill-ordering note): starting from any
  `initial` with `-max_inventory <= initial <= max_inventory`, `final =
  initial + bid_sz - ask_sz <= initial + (max_inventory - initial) - 0 =
  max_inventory`, and `final >= initial + 0 - (initial + max_inventory) =
  -max_inventory` — the cap holds regardless of fill order.
- `current_funding_ann_pct` comes from `state.bar_history[-1].funding_rate`,
  annualized the way `models.py`'s `FundingQuote.funding_ann_pct` does:
  `rate * (HOURS_PER_YEAR / FUNDING_INTERVAL_HOURS) * 100`. `research/`
  hardcodes the `/ FUNDING_INTERVAL_HOURS` term to `1.0` rather than
  importing `models.py`'s constant (per §12's copy-not-import stance) —
  correct today since Hyperliquid funding is hourly on every venue
  checked, but worth another look if that ever stops being true.
  `Bar.funding_rate` is `None` whenever this bar has no matching funding
  print (§10.7) — `annualize(None) = None`, and the funding-skew term
  above evaluates to `0.0` in that case rather than raising. This means a
  bar with no funding data just behaves like `funding_skew_weight = 0`
  *for that one bar* — a deliberate "assume no funding influence when we
  don't know" default, not silently wrong data.

### 7.2 Why this, not `TargetInventory`, for Phase 1

A pure inventory-holder (the originally-proposed Phase 1) never tests
whether *quoting* should be funding-aware — it just measures holding P&L,
which the existing bot's spread-signal logic already tells you plenty about.
A quoter is the actually-relevant object for "how much does funding matter
when market making," so Phase 1 has to include the minimum fill mechanic
that makes a quoter meaningful (§8). `TargetInventory` (§6) remains in the
design for a plausible next idea shaped like single-asset momentum or
mean-reversion — not for porting the existing multi-leg arb bot, which §3
excludes for a structural reason, not just sequencing.

## 8. Execution model (`research/engine/execution_models.py`)

### 8.1 Interface

```python
@dataclass(frozen=True)
class Fill:
    side: Side          # Side.LONG (bought) or Side.SHORT (sold) -- research/domain's own Side enum (§5), same two values as models.py's but not imported from it, per §4/§12
    price: float
    qty: float
    fee_usd: float
    t_ms: int

class ExecutionModel(ABC):
    SUPPORTED_INTENT: ClassVar[type[Intent]]  # which Intent subclass this model knows how to fill

    def accepts(self, intent_type: type[Intent]) -> bool:
        return intent_type is self.SUPPORTED_INTENT

    @abstractmethod
    def fill(self, intent: Intent, bar: Bar) -> list[Fill]: ...
```

`SimulationEngine` checks `execution_model.accepts(idea.intent_type)` once
at construction and raises immediately if the configured `Idea`/
`ExecutionModel` pair don't match, rather than discovering a type mismatch
mid-run. `fill()` does not take `AssetState` — nothing in Phase 1 needs
per-asset history to decide a fill, only the resting intent and the bar it
rests through; a future execution model that genuinely needs more context
gets it added to its own signature when that need is concrete, not
speculatively here (see §9 for the bug this used to cause when `state` was
in the signature but unused).

`fee_bps` is a construction-time parameter of the execution model, not a
per-call argument: `TouchFillExecutionModel(fee_bps=config.fee_bps)`, built
once when `research/cli.py` wires the run together from a
`SimpleQuoterConfig`. `fill()`'s signature stays `(intent, bar)` — the fee
rate is the execution model's own state, the same way `half_spread_bps` is
`SimpleQuoterIdea`'s own state, not something re-passed on every call. (An
earlier draft said fees were "computed in `fill()` from
`SimpleQuoterConfig.fee_bps`" without specifying how the value gets there
at all — this is the actual wiring.)

`Intent` (§6), not `Idea`, is the marker base for a closed family
(`TargetInventory`, `Quote`) — `Idea` itself is deliberately open-ended
(that's the whole point of §2's "no recoding to switch ideas": new `Idea`
subclasses are expected indefinitely). Python's `ABC` doesn't
runtime-enforce `Intent`'s "closed," and this design doesn't lean on it
to: the `intent_type`/`SUPPORTED_INTENT` check in `accepts()` above is
what actually catches a mismatch, at wiring time, not the class hierarchy
by itself. *(An earlier draft of this paragraph named `Idea` as the closed
family, which — read literally — contradicted §2/§6's framing of `Idea`
as open-ended; `Intent` was always what was meant.)*

### 8.2 `TouchFillExecutionModel` (Phase 1)

`SUPPORTED_INTENT = Quote`. Given a `Quote` intent computed from bar `T-1`'s
close, and bar `T`'s OHLC:

- bid fills (`Fill(Side.LONG, bid_px, bid_sz, fee, t_ms)`) if `bar_T.low <= bid_px` **and** `bid_sz > 0`
- ask fills (`Fill(Side.SHORT, ask_px, ask_sz, fee, t_ms)`) if `bar_T.high >= ask_px` **and** `ask_sz > 0`
- both can fill in the same bar (this is a real MM outcome — round-tripped
  inventory within one bar); neither fills if price didn't touch either side
- the `> 0` size check matters specifically because of §7.1's
  `max_inventory` clamp: a side pinned to zero size by the inventory cap
  can still have its price *touched* by that bar's high/low, and without
  this check `fill()` would emit a real-looking `Fill` of zero quantity —
  harmless to the P&L math, but a phantom row in `fills.csv` and a
  meaningless inflation of §13's fill-count metric
- `fee_usd = fee_bps * price * qty / 10_000` per fill, using the new
  `SimpleQuoterConfig.fee_bps` field (§11) — this is what makes §14's
  golden-path invariant (`funding + realized price P&L - fees +
  unrealized P&L == net P&L`, §9's full formula — an earlier draft of
  this cross-reference dropped the unrealized term, which only happens to
  vanish if the window is chosen to end exactly flat; `SimpleQuoterIdea`
  quotes continuously and has no reason to end any given window flat, so
  the full formula is what the test actually needs)
  actually computable; nothing upstream of this spec's earlier draft
  defined a fee, which the independent review correctly flagged as a gap.

This is a bar-resolution approximation, not a queue-accurate fill
simulation: it assumes full size is available at the touched price with no
queue priority, and can't distinguish "touched once" from "touched and
bounced ten times." It is documented as exactly that in the module
docstring and in every run's output — the same posture `backtest.py` takes
toward its own slippage/liquidation approximations. No look-ahead: the
quote is a function of information available *before* bar `T` (§5's
`bar_history` cutoff), and only bar `T`'s own high/low — realized after the
quote was set — decides whether it filled.

### 8.3 Deferred: better fill models, once real market data exists

Not built in Phase 1, but this is the reason the `ExecutionModel` seam
exists — either of these plugs in as a second implementation with no
change to `SimulationEngine`, `Idea`, or `SimpleQuoterIdea`:

- **`TradePrintExecutionModel`** (preferred next step): uses the `trades`
  hypertable (already in the reference schema, currently unpopulated) to
  check whether the market actually *traded through* a resting quote's
  price after it was placed, rather than just touching it on an OHLC
  high/low. More realistic than `TouchFillExecutionModel` without needing
  order-book data at all.
- **`L2ReplayExecutionModel`**: queue-aware, using `l2book_snapshot(_level)`
  /`l2book_diff(_change)` (also unpopulated). Considered and deliberately
  not prioritized, on two grounds of different weight: (a) the user's own
  operating experience is that L2 feeds are throttled and can lag by ~1s
  in practice — a real-world observation, not independently re-verified
  against a live feed in this spec the way §10.1's API claims were, so
  it's carried here as a stated, trusted input rather than a
  self-verified fact; (b) independent of that, `trades` is the smaller,
  simpler table to populate first regardless of L2's fidelity ceiling —
  a `TradePrintExecutionModel` is useful sooner even if L2 later proves
  worth adding too.

Both require a recorder that doesn't exist yet to populate their source
tables — neither is closer than "next phase" regardless of which is
preferred.

## 9. Simulation engine (`research/engine/simulation.py`)

One generic chronological loop, adapted from `backtest.py`'s
`BacktestEngine` (funding-then-fills-then-decide ordering is a proven
pattern worth keeping) but with pairs removed and made asset-set-agnostic.
`asset` below is the string key used consistently by `tracked_assets`,
`resting`, `data`, and every `PortfolioLedger` method — it's
`f"{dex}:{ticker}"`, the same convention §10.1 already established for
`assets.name`, not a bare ticker. (An earlier draft used `asset`
throughout this section without ever pinning down what it was, while
`repository.py`'s functions take `dex`/`ticker` as two separate
arguments — a real seam where an implementer keying on bare ticker would
silently defeat §10.1's whole cross-dex-collision fix.) `build_asset_state`
uses `asset` two different ways, not uniformly: passed whole to
`ledger.position_snapshot(asset)`, but split via `asset.split(":", 1)`
into `(dex, ticker)` only for the one call that needs those separately —
`repository.bar_series(dex, ticker, ...)`.

```
resting: dict[str, list[Intent]] = {asset: [] for asset in tracked_assets}
for t_ms in all_bar_close_times:
    for asset in tracked_assets:
        bar = data[asset].get(t_ms)                 # bar_k, just closed
        if bar is None:
            continue   # asset has no bar at this t_ms (gap, not yet listed, thin illiquid data) -- skip this asset this tick entirely
        ledger.accrue_funding(asset, bar)           # before this bar's own decision
        for intent in resting[asset]:               # decided at bar_{k-1}, using history through bar_{k-1}
            fills = execution_model.fill(intent, bar)   # filled against bar_k -- one bar of rest, per §5/§8.2
            ledger.apply(asset, fills)               # fills applied in the order fill() returned them
        state = build_asset_state(asset, t_ms)      # history through and including bar_k (now fully realized)
        intent = idea.on_bar(state, config)         # will rest through bar_{k+1}, not yet realized -- no look-ahead
        resting[asset] = [intent] if intent else []
        ledger.record_equity(asset, t_ms, bar.close)
```

**Fill ordering, when both sides fill in the same bar:** `ledger.apply`
processes a `fill()` call's returned list strictly in order, one fill at a
time through the WAC rule below — never netted together first.
`TouchFillExecutionModel.fill()` (§8.2) fixes that order explicitly: bid
before ask, always, regardless of which one is checked first in the
bullet list describing when each fires. This is a stated *convention*, not
a claim about which genuinely happened first intra-bar — OHLC data can't
tell you that, and a different fixed order would produce a different P&L
number for that one bar (verified: same two fills, opposite processing
order, different realized P&L *and* different resulting cost basis). What
makes this acceptable rather than arbitrary-and-hidden is that it's the
*same* fixed convention on every bar of every run, so a `sweep` comparing
`funding_skew_weight` values is comparing runs that all made the same
ordering choice — the comparison Phase 1 actually needs stays valid even
though any single run's absolute P&L carries this documented convention's
influence. How often this actually matters is an empirical question, not
a theoretical one — every run's `summary.json` reports
`both_sides_fill_fraction` (§13), the share of fill-bars where both sides
filled, so this stops being an unmeasured assumption once the first real
run exists rather than a number that only ever appears in a test log.
It's more likely to bite near `max_inventory`, where §7.1's clamp can
make `bid_sz` and `ask_sz` very different sizes on the same bar.

`accrue_funding` and `record_equity` are `PortfolioLedger` methods, not
free functions — written as bare calls above only because this is
pseudocode, corrected here to `ledger.*` to match §9's own prose two
paragraphs below.

`data[asset].get(t_ms)` returning `None` is the expected, common case for
the low-volume tickers this platform targets — `all_bar_close_times` is a
union across every tracked asset's own timestamps (§9's driving loop, one
level up), so any asset with a data gap, a later listing date, or simply
thinner candle coverage than its peers will be missing a bar on plenty of
ticks. Skipping the asset entirely for that tick means: no funding accrual
for a bar that didn't happen, no fill check against data that doesn't
exist, and no new decision — whatever `resting[asset]` already held simply
carries over to the next tick where this asset does have a bar, and gets
evaluated against that bar's OHLC then. This is a deliberate simplification
(a real gap could mean the position sat through an unknown price move with
no chance to react) rather than an oversight — flagged in the run output
the same way other approximations are (§2).

`build_asset_state` (also in `research/engine/simulation.py`) assembles
`AssetState` from two sources: the bar-history slice (from the
`repository`-backed in-memory cache, §10.6) and
`ledger.position_snapshot(asset) -> (position_qty, position_avg_px,
cum_funding_usd)`, one of two additional methods `PortfolioLedger` needs
beyond `accrue_funding`/`apply`/`record_equity` — see the full interface
below, including `snapshot()`, the other one, which `report.py` (§13)
reads from rather than reaching into ledger internals directly.

(An earlier draft of this pseudocode passed `state` into `execution_model
.fill()` before `state` was built for that iteration — undefined on the
first bar, stale thereafter. Fixed here by dropping `state` from
`ExecutionModel.fill()`'s signature entirely, per §8.1, rather than
reordering around a parameter nothing actually uses. A separate,
previously-uncaught bug in this same loop — building `state` from history
that excluded bar_k, which silently added a second bar of lag — is fixed
per §5's note above.)

Deliberately **not** included in Phase 1: the drawdown/liquidation/basis
guards from `risk.py`. Those guards exist because the live bot holds
leveraged, liquidatable positions; `SimpleQuoterIdea`'s position sizing in
Phase 1 is small and unleveraged by construction (§11 config). If a later
idea needs guards, they get added to that idea's own risk-check hook — not
pre-built here on spec, since nothing in Phase 1 exercises them and an
untested guard is worse than no guard.

`PortfolioLedger` (`research/engine/ledger.py`) owns funding accrual
(notional-based, same approximation as `backtest.py`'s `_accrue_funding`)
and fill P&L bookkeeping; it's a plain accumulator with no knowledge of
`Idea` or `ExecutionModel`. Its full interface, per-asset:

```python
def accrue_funding(self, asset: str, bar: Bar) -> None: ...
def apply(self, asset: str, fills: list[Fill]) -> None: ...   # processes fills in list order, one at a time (see §9's fill-ordering note above)
def position_snapshot(self, asset: str) -> tuple[float, float | None, float]: ...  # (position_qty, position_avg_px, cum_funding_usd)
def record_equity(self, asset: str, t_ms: int, mark_price: float) -> None: ...     # unrealized_pnl = (mark_price - position_avg_px) * position_qty (signed, 0 if flat), mirroring backtest.py's _current_equity -- mark_price needed for this; an earlier draft omitted it, leaving mark-to-market unspecified
def snapshot(self, asset: str) -> LedgerSnapshot: ...          # everything report.py (§13) needs, read-only

@dataclass(frozen=True)
class LedgerSnapshot:
    cum_realized_pnl_usd: float
    cum_fee_usd: float
    cum_funding_usd: float
    fills: list[Fill]
    equity_curve: list[tuple[int, float]]   # (t_ms, equity) from every record_equity call
```

`snapshot()` returns the **full accumulated** `fills`/`equity_curve` for
the run so far, not a delta since the last call — simplest contract, and
sized fine for Phase 1's run lengths (weeks to months of hourly bars is
thousands of points, not millions). If run lengths grow enough for this
to matter, streaming `fills.csv` writes during the run rather than
accumulating in memory is the fix, not something to build speculatively
now.

(An earlier draft named only `accrue_funding`/`apply`/`record_equity`/
`position_snapshot` — enough for the engine loop, but nothing `report.py`
could actually read a P&L breakdown, fee total, or equity curve from.
`snapshot()` closes that gap; `record_equity` gaining a `mark_price`
parameter is what makes unrealized P&L computable at all, the way
`backtest.py`'s `_current_equity` already has cache access to do the
same.)

Unlike `backtest.py`'s single-shot open/close positions, `SimpleQuoterIdea`
can flip sides or partially fill repeatedly — `apply` needs an explicit
rule for that, not just "track P&L":

Every fill's `fee_usd` (§8.2) accumulates into `cum_fee_usd` regardless of
which case below applies — fees are tracked separately from realized
price P&L throughout, never netted into it, so `cum_realized_pnl_usd`
below is always a **gross, fee-exclusive** price P&L figure. (An earlier
draft said "minus the fee" inside two of the three cases below while
§14's invariant separately subtracted a fee term — double-counting fees
in one formula while the other assumed they were tracked once. Keeping
fees in one place, `cum_fee_usd`, resolves it; see the reconciled formula
at the end of this list.)

- `position_avg_px` is a qty-weighted average cost basis, `None` when flat.
- A fill that **opens from flat** (`position_qty == 0`) sets
  `position_avg_px = price` directly — the weighted-average formula below
  isn't computable against `None`, so this is its own base case, not a
  special case of "extends."
- A fill that **extends** an existing position (same sign as
  `position_qty`, `position_qty != 0`) updates `position_avg_px` to the
  weighted average of the old and new cost: `(avg_px * |qty| + price *
  |fill_qty|) / (|qty| + |fill_qty|)`. Realizes no price P&L.
- A fill that **reduces** it without flipping (`|fill_qty| <=
  |position_qty|`) realizes P&L on the closed portion —
  `(price - avg_px) * closed_qty` if the existing position was long,
  `(avg_px - price) * closed_qty` if short — and leaves `position_avg_px`
  **unchanged** on whatever quantity remains open; only `position_qty`
  shrinks. **Except** when `|fill_qty| == |position_qty|` exactly: the
  position is now flat, and `position_avg_px` resets to `None` per the
  first bullet's invariant, rather than being left at its now-meaningless
  old value. (An earlier draft spelled out the flip case below but left
  this reduce case, the more common one, merely implied — and its first
  fix still missed this exact-zero boundary, the same class of edge case
  as the "opens from flat" gap two revisions earlier.)
- A fill that **reverses** it (`|fill_qty| > |position_qty|`) realizes P&L
  on the full existing position the same way, then the excess opens a new
  position in the new direction at the fill price (the flat-open rule
  above), with `position_avg_px` reset to that price for the remaining
  (flipped) quantity.
- `cum_realized_pnl_usd` accumulates every fill's realized *gross* price
  P&L (zero for a pure open/extend). Net P&L is `cum_realized_pnl_usd +
  cum_funding_usd - cum_fee_usd + unrealized P&L` on whatever remains open
  at the end — this, term for term, is what §14's golden-path invariant
  checks, and is now the only place fees are subtracted.

## 10. Data layer

*(This section was revised after independent review found three blocking
problems in the original draft — verified directly against the live
`REFERENCE_DATABASE_URL` schema via `sqlalchemy.inspect()` and
`timescaledb_information.hypertables`, not re-guessed. What follows
reflects what's actually there.)*

### 10.1 What's reused as-is

`assets` (id, name, asset_index, sz_decimals, max_leverage, is_delisted,
asset_type, synced_at, only_isolated, is_active, first_seen_at,
delisted_at, full_name) is reused unchanged for per-ticker metadata —
**no schema change to `assets`.**

**Verified live against the actual Hyperliquid API** (not inferred from a
docstring summary — an earlier draft did that and got it wrong twice; see
below): `name` stores `universe[i].name` **verbatim**, whatever Hyperliquid
returns. For a HIP-3 builder dex, that's **already dex-prefixed by
Hyperliquid itself** — confirmed via a live `{"type": "meta", "dex":
"para"}` / `{"type": "meta", "dex": "xyz"}` call, which returns entries
like `"para:TOTAL2"` and `"xyz:BIRD"`, not bare `"TOTAL2"`/`"BIRD"`. The
native perp dex's names are bare (`"BTC"`), also stored verbatim. So
`para:BIRD` and `xyz:BIRD` are simply different `name` strings from the
API itself — no collision on `uq_assets_asset_type_name`
(`asset_type`, `name`) occurs in practice, and `ensure_asset` (§10.4)
does no prefixing/transformation of its own.

`asset_index` stores the fully offset-resolved global index
(`asset_index = 100000 + perp_dex_index*10000 + index_in_meta` for a
hip3/hip4 builder dex), guaranteed unique via `uq_assets_asset_index` — a
separate, single-column index. `perp_dex_index` is that dex's own
position in a live `{"type": "perpDexs"}` call — verified that index 0 of
that list is always `null` (a placeholder for the native perp dex), so
builder-dex indices start at 1 (`xyz` was 1, `para` was 8 as of this
check — these shift as new dexes list, so `ensure_asset` re-derives them
every time, never hardcodes them). `index_in_meta` is the ticker's
position in that one dex's own `{"type": "meta", "dex": dex}` `universe[]`.
"Never hardcodes" doesn't mean "one API round-trip per asset," though:
both calls' results are cached in memory for the lifetime of one CLI
invocation (§11.1) — backfilling ten tickers on the same dex needs one
`perpDexs` call and one `meta` call total, not twenty, and correctness
(re-deriving per process start, since dex listings do shift) isn't
traded away to get that.

*(Two earlier drafts of this section reasoned from a docstring summary in
`assets.py` rather than the live API and concluded the opposite — that
`name` was bare and a same-name cross-dex collision was a real,
unresolved limitation this platform would have to work around or flag to
the schema's owner for an enum migration. Querying the live API directly
settled it: that collision doesn't occur for HIP-3 dexes as Hyperliquid
actually implements them today. No schema change to `assets` is needed,
and the schema's own inline comment about this has been corrected to
match, in `assets.py` directly.)*

### 10.2 A near-duplicate table already exists — why a new one is still needed

`fundings` (id, connection_id, coin_id → assets, server_time BIGINT,
funding_rate DOUBLE PRECISION, signed_position BIGINT NOT NULL, usdc
BIGINT NOT NULL) looks, at first glance, like the market-wide funding-rate
history this platform needs. It isn't: `signed_position` and `usdc` are
`NOT NULL`, meaning every row is a realized funding *payment* against a
specific held position (tied to `connection_id`, i.e. one wallet's live
session) — it records what funding you were actually paid or charged, not
the periodic rate Hyperliquid prints regardless of whether anyone holds a
position. A backtest needs the latter for every hour in history, including
hours nobody at all was in the trade. `fundings` cannot supply that even in
principle, so a new table (`funding_rate_history`, §10.3) is justified —
but it's a genuinely different table from `fundings`, not a
reinvented-because-nobody-looked one, and any implementer should look at
`fundings` first and reach the same conclusion before adding to the schema.

### 10.3 New tables (`research/data/schema.py`)

```python
class FundingRateHistory(Base):
    __tablename__ = "funding_rate_history"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    coin_id: Mapped[int] = mapped_column(ForeignKey("assets.id"), nullable=False)
    server_time: Mapped[int] = mapped_column(BigInteger, nullable=False)  # epoch ms -- see note below
    funding_rate: Mapped[float] = mapped_column(Float, nullable=False)    # matches fundings.funding_rate's type
    __table_args__ = (UniqueConstraint("coin_id", "server_time"),)

class Candle(Base):
    __tablename__ = "candles"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    coin_id: Mapped[int] = mapped_column(ForeignKey("assets.id"), nullable=False)
    server_time: Mapped[int] = mapped_column(BigInteger, nullable=False)  # bar OPEN time, epoch ms (close = open + interval)
    interval: Mapped[str] = mapped_column(String(8), nullable=False)     # "1h", matching HL's candleSnapshot vocabulary
    open: Mapped[float] = mapped_column(Float, nullable=False)
    high: Mapped[float] = mapped_column(Float, nullable=False)
    low: Mapped[float] = mapped_column(Float, nullable=False)
    close: Mapped[float] = mapped_column(Float, nullable=False)
    volume: Mapped[float] = mapped_column(Float, nullable=False)
    __table_args__ = (UniqueConstraint("coin_id", "interval", "server_time"),)
```

Two corrections from the original draft, both confirmed against the live
schema:

- **`Candle`'s unique constraint includes `interval`.** `(coin_id,
  server_time)` alone would let a 1h and a 4h candle closing at the same
  epoch-ms collide, and `repository.py`'s planned `candle_series(...,
  interval)` and `backfill.py`'s `backfill_candles(..., interval="1h")`
  both assume multiple intervals coexist per coin.
- **Neither table is a TimescaleDB hypertable, and this is not a
  simplification — it's matching the real convention.** Querying
  `timescaledb_information.hypertables` directly shows only `trades`,
  `bbo`, `l2book_snapshot`, `l2book_snapshot_level`, `l2book_diff`,
  `l2book_diff_change`, and `fills` are hypertables — the genuinely
  tick-frequency tables. `fundings` and `orders` are plain tables with a
  single-column `BIGINT` primary key; `model_fits` and `runs` are plain
  tables too, with a single-column `INTEGER` primary key instead — the
  integer width differs but none of the four is a hypertable, which is the
  point being made. `fundings` is the closest cadence match to
  `funding_rate_history`. The
  original draft asserted hypertable status as "matching existing
  conventions" without checking; the actual convention is the opposite for
  tables at this cadence. `funding_rate_history` and `candles` are plain
  tables, matching `fundings`. If hourly-cadence data volume ever justifies
  a hypertable, Timescale supports converting an existing table via
  `create_hypertable()` later — not a decision Phase 1 needs to make now.

`Float` for OHLC/rate columns, not the `BIGINT` fixed-point encoding used
by `trades.px`/`bbo.bid_px`: those columns store raw wire values from a
live feed at Hyperliquid's native tick precision, which this platform
doesn't need to preserve bit-for-bit — funding rates and OHLC closes here
come from a REST API returning decimal strings already, carrying no more
precision than a float holds. This is a deliberate, disclosed departure
from that convention, not an oversight.

`server_time` is epoch **milliseconds** — every timestamp column across the
inspected schema is a bare `BIGINT` with no separate unit column, and
`risk.py` already treats Hyperliquid's own time fields as epoch-ms
throughout; there is no live recorder to independently cross-check yet
(§10 note above), but nothing in the existing schema suggests a different
unit, so this is treated as settled rather than an open question.

### 10.4 Backfill (`research/data/backfill.py`)

`ensure_asset` lives in `research/data/repository.py`, not `backfill.py` —
it's the one write path in an otherwise read-only module (§10.6), and
`backfill.py`'s functions call `repository.ensure_asset(...)` as their
first step rather than defining it themselves. (An earlier draft showed
this function under a `backfill.py` code block while §10.6 simultaneously
described it as living in `repository.py` — two sections disagreeing on
where the same function lives; `repository.py` is correct, since
`resolve_asset_id` — the read-side lookup this is the write-side twin of —
already lives there.)

```python
def ensure_asset(dex: str, ticker: str, asset_type: str = "hip3") -> int:
    """Find-or-create, matching assets.py's own convention exactly, verified
    live against the actual Hyperliquid API (§10.1) rather than assumed:

    - name = whatever {"type": "meta", "dex": dex}'s universe[i].name
      returns, stored VERBATIM -- for a HIP-3 dex this is already
      dex-prefixed by Hyperliquid itself (e.g. "para:BIRD", "xyz:BIRD"),
      confirmed live. ensure_asset does no prefixing of its own; `ticker`
      is used only to find the right universe[] entry to read `name` from,
      not written into the row directly.
    - asset_type = 'hip3' for a builder-deployed dex (para/xyz today;
      'perpetual' would be used instead for a main-dex asset, 'hip4' for
      a HIP-4 deployment if that's what a given dex turns out to be --
      ensure_asset takes the caller's asset_type as an explicit argument
      for this reason, not a hardcoded constant).
    - asset_index = 100000 + perp_dex_index*10000 + index_in_meta, both
      resolved fresh at call time (never hardcoded -- confirmed live that
      these shift as new dexes list): perp_dex_index from a
      {"type": "perpDexs"} call (index 0 of that list is always `null`,
      the native dex's placeholder, so builder dexes start at 1),
      index_in_meta from the ticker's position in that one dex's own
      {"type": "meta", "dex": dex} universe[].
    - sz_decimals from the same meta call's universe[i].szDecimals.
    - first_seen_at = `now`'s epoch-ms at insert time (assets.first_seen_at
      is BIGINT NOT NULL, confirmed live) -- a research-created row
      doesn't know the ticker's true first-listed date the way a live
      recorder would, and doesn't need to: backfill/query key on
      server_time in funding_rate_history/candles, not this column.

    Lookup is WHERE asset_type=? AND name=?, per uq_assets_asset_type_name.
    Because `name` is already dex-prefixed for HIP-3 dexes (above), this
    does not collide across dexes in practice -- para:BIRD and xyz:BIRD
    are simply different `name` values. (Two earlier drafts of this spec
    assumed `name` was a bare ticker, concluded this WOULD collide, and
    proposed workarounds ranging from a schema change to an inherited,
    unresolved limitation -- all based on a docstring summary rather than
    the live API. Checking the API directly settled it; see §10.1.)"""
```

```python
def backfill_funding(dex: str, ticker: str, start_ms: int, end_ms: int) -> int:
    """ensure_asset() first, then pulls fundingHistory via
    HyperliquidMarketClient, upserts into funding_rate_history ON
    CONFLICT (coin_id, server_time) DO UPDATE SET funding_rate =
    EXCLUDED.funding_rate WHERE funding_rate_history.funding_rate IS
    DISTINCT FROM EXCLUDED.funding_rate -- not a bare DO UPDATE, so
    re-running backfill over an already-populated range is a no-op for
    bit-identical values, unlike an unconditional overwrite on every
    re-run. `IS DISTINCT FROM` on a `DOUBLE PRECISION` column compares
    bit patterns, not fuzzy equality -- if Hyperliquid's REST API ever
    returns the same logical rate with a marginally different float
    representation across two fetches, this still writes. Harmless (the
    written value is the fresh one either way, and no data is lost) but
    worth naming precisely: this guarantees "no-op for identical
    re-fetches," not "no-op unless the true rate changed." Returns rows
    written (inserted or actually changed, not touched)."""

def backfill_candles(dex: str, ticker: str, start_ms: int, end_ms: int, interval: str = "1h") -> int:
    """Same shape, candleSnapshot -> candles, but upserts ON CONFLICT
    (coin_id, interval, server_time) DO UPDATE -- matching Candle's
    actual three-column unique constraint (§10.3), not the two-column
    one funding uses. An earlier draft said both tables upsert on
    (coin_id, server_time) DO UPDATE, which Postgres rejects for
    Candle: an ON CONFLICT target must name a real unique constraint
    exactly, and §10.3 added `interval` to Candle's specifically to
    stop same-epoch-ms candles at different intervals from colliding.
    The no-op WHERE clause checks all four OHLC columns (not just
    `close`): DO UPDATE fires if ANY of open/high/low/close differs from
    its EXCLUDED value (`open IS DISTINCT FROM EXCLUDED.open OR high IS
    DISTINCT FROM EXCLUDED.high OR low IS DISTINCT FROM EXCLUDED.low OR
    close IS DISTINCT FROM EXCLUDED.close`), and when it does fire, all
    five value columns (open/high/low/close/volume) are set together --
    never just the one column that happened to differ, which would leave
    the row internally inconsistent between old and new values."""
```

No incremental/streaming ingestion in Phase 1 — re-running backfill for a
wider window is the refresh mechanism. *(An earlier draft had
`repository.resolve_asset_id` as read-only and never specified anything
that could create an `assets` row for a ticker this platform hadn't seen
before — meaning Milestone 5's own worked example, backfilling
BIRD-USDC-style tickers, would have had no `coin_id` to write against.
`ensure_asset` above closes that gap.)*

`alembic_research`'s `target_metadata` is scoped to only
`FundingRateHistory`/`Candle` (§10.3) — it must never autogenerate against
the reference database's full live schema, which is owned by whatever
(not-yet-written) recorder writes the rest of these tables.

### 10.5 Deferred: external reference-price source

Not built in Phase 1. `AssetState`/`Bar` carry no assumption that price data
originates from Hyperliquid specifically — a later "oracle deviation" idea
would add its own data source module under `research/data/` (e.g.
`stock_price_client.py`) and its own table, without touching `Bar`,
`Idea`, or the engine.

### 10.6 `research/data/repository.py`

The only place queries get written — `funding_series(dex, ticker, start,
end)`, `candle_series(dex, ticker, start, end, interval)`,
`bar_series(dex, ticker, start, end, interval)` (§10.7 — the one the
engine actually consumes), `resolve_asset_id(dex, ticker)`, and
`ensure_asset(dex, ticker)` (§10.4 — the one write path in this
otherwise read-only module, used only by `backfill.py`). `HistoricalDataCache`-style in-memory
indexing (dict-by-timestamp, as `historical_data.py` already does well) is
built on top of these query results for the engine's per-bar lookups, so a
backtest run issues a handful of range queries up front rather than one
query per bar.

### 10.7 Assembling `Bar`s: joining candles and funding prints

`Bar` (§5) carries both OHLCV and `funding_rate` in one record, but they
come from two separate tables. `repository.bar_series(dex, ticker, start,
end, interval)` builds them by floor-ing each `funding_rate_history` row's
`server_time` to the candle `interval` boundary and left-joining onto
`candle_series`'s rows on that floored timestamp — the same floor-and-join
technique `historical_data.py`'s `_floor_to_hour` already uses to reconcile
`fundingHistory`'s few-tens-of-ms jitter against `candleSnapshot`'s clean
boundaries, reused here as a plain function, not imported (§12). A candle
with no funding row landing in its interval gets `funding_rate=None` —
this is expected whenever backfill windows for the two series don't
exactly line up, or a print was missed, not treated as an error. §7.1
specifies how `SimpleQuoterIdea` handles that `None`.

**This floor-and-equality join is only correct when `interval` matches
funding's actual cadence (hourly, i.e. `interval="1h"`).** For any wider
interval (e.g. `"4h"`), a funding print doesn't necessarily floor to the
same boundary the candle closes on — flooring a print at `03:59:58` to a
4h grid lands it on `00:00`, not the `04:00` candle it economically
belongs to, silently misattributing it rather than dropping it. Phase 1's
CLI (§11.1) **rejects any `--interval` other than `"1h"` with a hard
error** in Phase 1 — not merely a default left unvalidated. Silently
producing misattributed `funding_rate` values for a wider interval would
violate §2's own "every simplification is a stated limitation, never a
silent one" goal; refusing to run is what actually keeps that promise
here, since the alternative (accept it and get it quietly wrong) is
exactly what that goal rules out. Widening this needs a real
interval-containment join (bucket the print by which candle's time range
it falls inside, not by flooring both to the same grid independently)
before `--interval` other than `"1h"` can be accepted at all.

## 11. Config (`research/config.py`)

A `ResearchConfig` dataclass — the removed bot had its own `config.py`
(git history), tuning unrelated live-trading parameters that have no
bearing here:

```python
@dataclass(frozen=True)
class SimpleQuoterConfig:
    half_spread_bps: float
    quote_size: float
    inventory_skew_bps_per_unit: float
    funding_skew_weight: float       # 0.0 - 1.0, the knob; CLI default 0.0 (funding-blind baseline) -- a single `run` with no --funding-skew-weight flag gets the baseline, not an arbitrary influence level
    funding_skew_bps_per_ann_pct: float
    max_inventory: float             # hard cap, unleveraged by construction
    fee_bps: float                    # fee per fill, caller's choice (maker or taker) -- TouchFillExecutionModel fills resting quotes, a maker-shaped fill (§8.2), not a taker crossing the spread like backtest.py's bot
```

`research/cli.py sweep` runs one `(dex, ticker, window)` across a list of
`funding_skew_weight` values and writes one comparison report — this is the
concrete answer to "how much does funding rate matter."

### 11.1 CLI surface

Every prior section referenced `research/cli.py`'s subcommands loosely
("named explicitly on the CLI," "driven by `research/cli.py backfill
--dex para --ticker BIRD --days 90`") without ever pinning down the full
flag set — a gap independent review found, given how precisely everything
else in this spec is specified. Three subcommands:

```
research/cli.py backfill --dex para --ticker BIRD --start 2026-01-01 --end 2026-03-01 [--interval 1h]
  # calls repository.ensure_asset then backfill_funding + backfill_candles (§10.4)

research/cli.py run --idea simple_quoter --dex para --ticker BIRD \
  --start 2026-01-01 --end 2026-03-01 --interval 1h \
  --half-spread-bps 5 --quote-size 10 --inventory-skew-bps-per-unit 0.5 \
  --funding-skew-weight 0.5 --funding-skew-bps-per-ann-pct 2 \
  --max-inventory 50 --fee-bps 2.5 [--out-dir run_output]
  # one SimpleQuoterConfig field <-> one --flag-with-dashes, 1:1, no config file in Phase 1;
  # builds one SimulationEngine run, writes run_output/<timestamp>/ (§13)

research/cli.py sweep --idea simple_quoter --dex para --ticker BIRD \
  --start 2026-01-01 --end 2026-03-01 --interval 1h \
  --half-spread-bps 5 --quote-size 10 --inventory-skew-bps-per-unit 0.5 \
  --funding-skew-weights 0,0.25,0.5,0.75,1 --funding-skew-bps-per-ann-pct 2 \
  --max-inventory 50 --fee-bps 2.5 [--out-dir run_output]
  # identical to `run`'s flags, except --funding-skew-weight (singular) is
  # replaced by --funding-skew-weights (plural, comma-separated) -- every
  # other SimpleQuoterConfig field is held fixed across the sweep, exactly
  # matching §7.1's stated experiment (vary only the knob). Not hardcoded
  # to {0, 0.25, 0.5, 0.75, 1} -- that's this spec's suggested default
  # sweep, not a fixed list; writes one run_output/<timestamp>/<weight>/
  # per value plus run_output/<timestamp>/sweep_comparison.csv (§13)
```

`--idea simple_quoter` is a string key resolved against a small registry
(`{"simple_quoter": SimpleQuoterIdea}`) rather than a Python import path —
this is what "no recoding to switch ideas" (§2) looks like at the CLI
layer: a future idea registers itself in that same dict and both `run`
and `sweep` work with it unchanged.

`--interval` defaults to `"1h"` and **any other value is a hard CLI
error** in all three subcommands (§10.7) — not silently accepted and
silently wrong. `funding_skew_weight` is the only `SimpleQuoterConfig`
field with a CLI default (`0.0`); the other six (`half-spread-bps`,
`quote-size`, `inventory-skew-bps-per-unit`, `funding-skew-bps-per-ann-pct`,
`max-inventory`, `fee-bps`) are required flags — no config file in Phase
1 to source them from otherwise. The `--start`/`--end` dates in the
examples above are illustrative, not a recommended window — pick real
values per experiment.

## 12. Lineage from the removed bot's code

Nothing here is an import — the bot's code is deleted (§1, §4) — but two
small, pure calculations are worth recreating in `research/` exactly as
they existed there, rather than reinvented from scratch and risking a
subtly different formula: the annualization formula (§7.1: `rate *
(HOURS_PER_YEAR / FUNDING_INTERVAL_HOURS) * 100`, as it was in the
removed `models.py`) and the floor-to-interval join technique (§10.7, as
it was in the removed `historical_data.py`). Both are two- or three-line
functions; git history has the originals if `research/`'s versions ever
need to be checked against them.

## 13. Reporting (`research/reporting/report.py`)

Mirrors the removed bot's old `backtest_output/<timestamp>/` convention:
`run_output/<timestamp>/fills.csv`, `summary.json` (net P&L — realized +
unrealized, per §9's ledger algorithm — funding collected vs. price P&L
split, fill count, `both_sides_fill_fraction` (§9's fill-ordering note —
lives here, in every run's actual output, not only in a test log), max
drawdown), `equity_curve.png`. A `sweep` run additionally writes
`sweep_comparison.csv` (one row per
`funding_skew_weight` value tested). *(An earlier draft listed "realized
spread capture" as a metric without ever defining it — dropped rather
than left as another undefined term; the P&L/funding split above already
answers Phase 1's actual question.)*

**Every `summary.json` and `sweep_comparison.csv` carries this disclaimer
verbatim, the same way `backtest.py`'s old `BACKTEST_DISCLAIMER` did:**
absolute P&L is not predictive of live performance — `TouchFillExecutionModel`
assumes zero slippage, no queue priority, and full size at the touch
(§8.2). These numbers are for *relative* comparison across
`funding_skew_weight` values within one run's fixed assumptions, not a
forecast of what live quoting would actually earn.

A `sweep_comparison.csv` from a single `(dex, ticker, window)` is also
only as trustworthy as that one sample: report whether performance moves
smoothly across `funding_skew_weight` values or peaks sharply at one —
a sharp peak on a single ticker/window is a red flag for overfitting to
that specific sample, not a discovery. Treat the first sweep as a
methodology check, not a conclusion, until it's been repeated on a
second ticker and a non-overlapping window.

## 14. Testing

- `research/domain`, `research/ideas`, `research/engine`: pure unit tests
  with hand-built `Bar`/`AssetState` fixtures, no network, no database —
  same philosophy as `tests/test_risk.py`.
- `research/data`: integration tests against a disposable schema (a
  `research_test` database, or a transaction-rollback fixture against
  `REFERENCE_DATABASE_URL` — decided during implementation planning based
  on which is less disruptive to the reference DB's owner).
- One golden-path test: backfill a small fixed window for one ticker into
  a test schema, run `SimpleQuoterIdea` end-to-end through
  `SimulationEngine`, assert the report's numbers are internally consistent
  against §9's full net-P&L formula (`funding + realized price P&L - fees
  + unrealized P&L == net P&L`) — not the shorter form that only holds
  when a window happens to end flat. Also asserts `summary.json`'s
  `both_sides_fill_fraction` field (§13, §9's fill-ordering note) is
  actually present and in `[0, 1]` — not asserted against a threshold
  (there's no "correct" value), just confirmed to be computed and
  reported, since the field belongs in every run's actual output, not
  only in this test's assertions.

## 15. Milestones

1. `research/domain`, `research/ideas/base.py`, `research/engine` skeleton
   + full unit test coverage, no database yet (fakes for `AssetState`).
2. `research/data`: schema migration (`funding_rate_history`, `candles` —
   no change to `assets`, per §10.1), `HyperliquidMarketClient`, backfill,
   repository.
3. `SimpleQuoterIdea` + `TouchFillExecutionModel`, wired end-to-end.
4. Reporting + CLI (`run`, `sweep`, `backfill`).
5. Backfill BIRD-USDC-style tickers, run the funding-skew sweep, produce
   the first real comparison report.

## 16. Open questions carried into implementation planning

- Whether `research/data` integration tests get their own database or a
  rollback fixture against `REFERENCE_DATABASE_URL` (§14).
- Where the low-vol/high-funding ticker universe (`BIRD-USDC` and similar)
  gets its candidate list from — reuse the live bot's
  `find_dual_listed_tickers`-style discovery, or a simpler "highest
  trailing funding, below some volume threshold" screen specific to this
  platform. Not blocking for Phase 1 (tickers can be named explicitly on
  the CLI), but worth deciding before `sweep` is run over a wide universe.
- Whether `SimpleQuoterIdea` should eventually use `mmquotes`' GLFT
  (Guéant–Lehalle–Fernandez-Tapia, a closed-form optimal market-making
  formula) solver (`closed_form_approximation.py`/`exact_solver.py`)
  instead of the linear formula in §7.1. Considered during this design
  and set aside for Phase 1: proper `k`/`A` calibration needs order-flow data
  this platform doesn't have (no L2/trade data, §3), and vendoring the
  solver without that calibration pipeline adds real complexity for no
  Phase-1 benefit. Revisit once a later phase adds trade-level data.
