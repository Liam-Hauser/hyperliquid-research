"""Download a wallet's fills, orders, funding and ledger history from Hyperliquid's public /info API.

Read-only: only the wallet ADDRESS is needed (public), never a private key.

    python scripts/fetch_hl_data.py                       # address from HYPERLIQUID_ACCOUNT_ADDRESS in .env
    python scripts/fetch_hl_data.py --address 0xYourWallet --start 2026-01-01

Writes into --out (default data/trades/hl_data):
    fills.csv      every fill (like your export, plus oid, tid, crossed=taker/maker, hash)
    orders.csv     historical orders: type, TIF, limit price, size, status, timestamps
    funding.csv    funding payments per position
    ledger.csv     deposits, withdrawals, transfers, liquidations, etc.
    *.json         the raw responses, for anything not flattened

API limits worth knowing (from Hyperliquid's docs):
    userFillsByTime   only the most recent 10,000 fills are reachable, 2,000 per response
    historicalOrders  only the most recent 2,000 orders, no time filter
    userFunding       500 rows per response, paginated by time
"""
import argparse
import csv
import json
import os
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
URL = "https://api.hyperliquid.xyz/info"
SESSION = requests.Session()
POST_ATTEMPTS = 6


def env_address():
    """Public wallet address from the environment or the repo's .env (never reads the private key)."""
    if os.environ.get("HL_ADDRESS"):
        return os.environ["HL_ADDRESS"]
    env = ROOT / ".env"
    if env.exists():
        for line in env.read_text(encoding="utf-8").splitlines():
            if line.startswith("HYPERLIQUID_ACCOUNT_ADDRESS="):
                return line.split("=", 1)[1].strip().strip('"').strip("'") or None
    return None


def post(payload):
    """POST with polite retry/backoff on rate limits (429) and transient 5xx."""
    for i in range(POST_ATTEMPTS):
        r = SESSION.post(URL, json=payload, timeout=30)
        if r.status_code == 429 or r.status_code >= 500:
            time.sleep(min(30, 2 ** i))
            continue
        r.raise_for_status()
        time.sleep(0.25)
        return r.json()
    r.raise_for_status()


def ms(dt):
    return int(dt.replace(tzinfo=UTC).timestamp() * 1000)


def iso(t):
    return datetime.fromtimestamp(t / 1000, tz=UTC).strftime("%Y-%m-%d %H:%M:%S")


def fetch_fills(addr, start, end):
    """Page forward in time; dedupe on tid since page boundaries can repeat a fill."""
    seen, out, cursor = set(), [], start
    while True:
        page = post({"type": "userFillsByTime", "user": addr, "startTime": cursor, "endTime": end,
                     "aggregateByTime": False})
        new = [f for f in page if f["tid"] not in seen]
        for f in new:
            seen.add(f["tid"])
        out += new
        if len(page) < 2000 or not new:
            break
        cursor = max(f["time"] for f in page)
    return sorted(out, key=lambda f: f["time"])


def fetch_funding(addr, start, end):
    out, cursor = [], start
    while True:
        page = post({"type": "userFunding", "user": addr, "startTime": cursor, "endTime": end})
        out += page
        if len(page) < 500:
            break
        cursor = max(p["time"] for p in page) + 1
    return out


def fetch_ledger(addr, start, end):
    out, cursor = [], start
    while True:
        page = post({"type": "userNonFundingLedgerUpdates", "user": addr, "startTime": cursor, "endTime": end})
        out += page
        if len(page) < 500:
            break
        cursor = max(p["time"] for p in page) + 1
    return out


def write_csv(path, rows, cols):
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--address", default=env_address(), help="0x wallet address (public); default: .env")
    ap.add_argument("--start", default="2026-01-01", help="YYYY-MM-DD (UTC)")
    ap.add_argument("--out", default=str(ROOT / "data" / "trades" / "hl_data"))
    a = ap.parse_args()
    if not a.address or not a.address.startswith("0x") or len(a.address) != 42:
        sys.exit("Need --address 0x... (42 characters). This is your public wallet address, not a private key.")
    addr = a.address.lower()
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    start = ms(datetime.strptime(a.start, "%Y-%m-%d"))
    end = int(time.time() * 1000)

    print("fills ...", end=" ", flush=True)
    fills = fetch_fills(addr, start, end)
    print(len(fills), f"({iso(fills[0]['time'])} -> {iso(fills[-1]['time'])})" if fills else "")
    if len(fills) >= 10000:
        print("  WARNING: hit the 10,000-fill API cap; older fills are not retrievable via this endpoint.")
    for f in fills:
        f["time_utc"] = iso(f["time"])
        f["taker"] = f.get("crossed")
    write_csv(out / "fills.csv", fills, ["time_utc", "time", "coin", "dir", "side", "px", "sz", "startPosition", "closedPnl",
                                         "fee", "feeToken", "builderFee", "oid", "tid", "cloid", "crossed", "hash"])
    (out / "fills.json").write_text(json.dumps(fills))

    print("orders ...", end=" ", flush=True)
    orders = post({"type": "historicalOrders", "user": addr})
    rows = []
    for o in orders:
        x = o["order"]
        rows.append({"placed_utc": iso(x["timestamp"]), "status_utc": iso(o["statusTimestamp"]), "status": o["status"],
                     "coin": x["coin"], "side": x["side"], "orderType": x.get("orderType"), "tif": x.get("tif"),
                     "limitPx": x["limitPx"], "origSz": x.get("origSz"), "sz_remaining": x["sz"],
                     "reduceOnly": x.get("reduceOnly"), "isTrigger": x.get("isTrigger"), "triggerPx": x.get("triggerPx"),
                     "oid": x["oid"], "cloid": x.get("cloid"), "placed_ms": x["timestamp"], "status_ms": o["statusTimestamp"]})
    rows.sort(key=lambda r: r["placed_ms"])
    print(len(rows), f"({rows[0]['placed_utc']} -> {rows[-1]['placed_utc']})" if rows else "")
    if len(rows) >= 2000:
        print("  WARNING: hit the 2,000-order cap; older orders are not retrievable via this endpoint.")
    write_csv(out / "orders.csv", rows, list(rows[0].keys()) if rows else ["oid"])
    (out / "orders.json").write_text(json.dumps(orders))

    print("funding ...", end=" ", flush=True)
    funding = fetch_funding(addr, start, end)
    frows = [{"time_utc": iso(f["time"]), "coin": f["delta"]["coin"], "usdc": f["delta"]["usdc"], "szi": f["delta"]["szi"],
              "fundingRate": f["delta"]["fundingRate"], "time": f["time"]} for f in funding]
    print(len(frows))
    write_csv(out / "funding.csv", frows, ["time_utc", "coin", "usdc", "szi", "fundingRate", "time"])
    (out / "funding.json").write_text(json.dumps(funding))

    print("ledger ...", end=" ", flush=True)
    ledger = fetch_ledger(addr, start, end)
    lrows = [{"time_utc": iso(l["time"]), "type": l["delta"].get("type"), "usdc": l["delta"].get("usdc"),
              "detail": json.dumps(l["delta"]), "hash": l.get("hash"), "time": l["time"]} for l in ledger]
    print(len(lrows))
    write_csv(out / "ledger.csv", lrows, ["time_utc", "type", "usdc", "detail", "hash", "time"])
    (out / "ledger.json").write_text(json.dumps(ledger))
    print(f"done -> {out.resolve()}")


if __name__ == "__main__":
    main()
