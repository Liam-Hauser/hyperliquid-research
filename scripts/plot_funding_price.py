"""Plot any perp's hourly funding rate and price over the last N days, straight from Hyperliquid's /info API.

    python -m scripts.plot_funding_price NVDA-USDC --days 14   # TICKER-QUOTE: most-traded live perp that matches
    python -m scripts.plot_funding_price io:NVDA                # wire name: HIP-3 perp ...
    python -m scripts.plot_funding_price BTC --days 30          # ... or native perp

Run from the repo root. TICKER-QUOTE matches live perps (native and every HIP-3 dex) whose collateral
is QUOTE and picks the highest 24 h notional volume; the other matches are printed so you can name one.
The data comes from research.data.funding_price; this script only draws it.

Two stacked panels on one time axis (never two y-scales on one chart):
    top     funding, annualised % (hourly rate x 24 x 365): blue above zero, red below; ink line = 24 h mean
    bottom  hourly close, in the perp's collateral stablecoin (printed in the title)

Writes data/plots/<coin>_funding_price_<days>d.png (and a .csv of the joined hourly series).
"""
import argparse
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import pandas as pd

from research.data.funding_price import hourly_funding_and_price, perp_matches, resolve_perp
from research.data.hl_market_client import default_client
from research.marketdata.stablecoins import load_stablecoins
from research.timeutil import now_ms

ROOT = Path(__file__).resolve().parent.parent
DAY_MS = 86_400_000
# dataviz reference palette (light surface): diverging blue <-> red, text inks, recessive grid
SURFACE, INK, INK_2, GRID = "#fcfcfb", "#0b0b0b", "#52514e", "#e4e3df"
POS, NEG = "#2a78d6", "#e34948"


def plot(df: pd.DataFrame, title: str, out: Path) -> None:
    plt.rcParams.update({"font.size": 9, "axes.edgecolor": GRID, "axes.labelcolor": INK_2,
                         "xtick.color": INK_2, "ytick.color": INK_2, "text.color": INK})
    fig, (ax_f, ax_p) = plt.subplots(2, 1, figsize=(12, 7), sharex=True, facecolor=SURFACE,
                                     gridspec_kw={"height_ratios": [1, 1], "hspace": 0.08})
    f = df["funding_apr_pct"].dropna()
    ax_f.fill_between(f.index, f, 0, where=f >= 0, color=POS, alpha=0.55, linewidth=0, step="post")
    ax_f.fill_between(f.index, f, 0, where=f < 0, color=NEG, alpha=0.55, linewidth=0, step="post")
    ax_f.plot(f.rolling("24h").mean(), color=INK, linewidth=1.2, label="24 h mean")
    ax_f.axhline(0, color=INK_2, linewidth=0.8)
    ax_f.set_ylabel("Funding, annualised %")
    ax_f.legend(loc="upper left", frameon=False)
    # single-hour spikes would flatten everything else: clip the axis to the 0.5-99.5 percentile band
    lo, hi = f.quantile(0.005), f.quantile(0.995)
    pad = 0.15 * (hi - lo)
    ax_f.set_ylim(min(lo, 0) - pad, max(hi, 0) + pad)
    clipped = int(((f < lo - pad) | (f > hi + pad)).sum())
    week = f[f.index > f.index[-1] - pd.Timedelta("7D")].mean()
    note = f"mean {f.mean():+.1f}%  ·  last 7 d {week:+.1f}%"
    if clipped:
        note += f"\n{clipped} hourly prints off-axis (range {f.min():+.0f}% to {f.max():+.0f}%)"
    ax_f.text(0.995, 0.96, note, transform=ax_f.transAxes, ha="right", va="top", color=INK_2,
              bbox={"facecolor": SURFACE, "edgecolor": "none", "pad": 2})

    p = df["close"].dropna()
    ax_p.plot(p, color=INK, linewidth=1.4)
    ax_p.set_ylabel("Price (hourly close)")
    ax_p.text(0.995, 0.96, f"last {p.iloc[-1]:,.2f}  ·  {p.iloc[-1] / p.iloc[0] - 1:+.1%} over window",
              transform=ax_p.transAxes, ha="right", va="top", color=INK_2)

    for ax in (ax_f, ax_p):
        ax.set_facecolor(SURFACE)
        ax.grid(True, axis="y", color=GRID, linewidth=0.6)
        ax.spines[["top", "right"]].set_visible(False)
    locator = mdates.AutoDateLocator(minticks=5, maxticks=10)
    ax_p.xaxis.set_major_locator(locator)
    ax_p.xaxis.set_major_formatter(mdates.ConciseDateFormatter(locator))
    ax_p.set_xlim(df.index[0], df.index[-1])
    fig.suptitle(title, x=0.07, y=0.93, ha="left", fontsize=12, fontweight="bold")
    fig.savefig(out, dpi=150, bbox_inches="tight", facecolor=SURFACE)
    plt.close(fig)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("market", help='"TICKER-QUOTE" (NVDA-USDC) or a perp wire name (xyz:NVDA, BTC)')
    ap.add_argument("--days", type=int, default=90)
    ap.add_argument("--out", default=str(ROOT / "data" / "plots"))
    args = ap.parse_args()
    client = default_client()
    stables = load_stablecoins(client)
    try:
        coin = resolve_perp(client, args.market, stables)
        if coin != args.market:   # TICKER-QUOTE: show what else matched
            for c in perp_matches(client, args.market, stables):
                marker = "   <- plotting" if c.name == coin else ""
                print(f"  {c.name:<14} 24 h volume {c.day_ntl_vlm:>16,.0f} {stables.stable_of(c.name)}{marker}")
        end_ms = now_ms()
        df = hourly_funding_and_price(client, coin, end_ms - args.days * DAY_MS, end_ms)
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
    stem = Path(args.out) / f"{coin.replace(':', '_')}_funding_price_{args.days}d"
    stem.parent.mkdir(parents=True, exist_ok=True)
    df.to_csv(stem.with_suffix(".csv"), index_label="time_utc")
    span = f"{df.index[0]:%d %b %Y} – {df.index[-1]:%d %b %Y} UTC"
    title = f"{coin}-{stables.stable_of(coin)}  ·  funding and price, last {args.days} days  ({span})"
    plot(df, title, stem.with_suffix(".png"))
    print(f"{len(df)} hours, {df['funding_apr_pct'].count()} funding prints -> {stem.with_suffix('.png')}")


if __name__ == "__main__":
    main()
