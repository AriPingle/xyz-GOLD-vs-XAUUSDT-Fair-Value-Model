# Weekend Implied Gold Comparison

Compares what two crypto perpetual futures venues — **xyz:GOLD** (Hyperliquid) and **Binance XAUUSDT** — think gold is actually worth, after stripping out each venue's trading mechanics.

## Why this exists

Crypto gold perps trade 24/7, but spot gold markets close on weekends (Friday 5pm ET to Sunday 6pm ET). During this ~49-hour window, each venue handles the lack of a live spot reference differently, which distorts the raw trading price away from "true" gold value. This script removes those distortions to extract each venue's implied fair price for gold, then compares them.

## The problem with raw weekend prices

### Binance XAUUSDT

Binance freezes its index price at Friday's close. If weekend sentiment is bullish, the perp trades above this stale index, inflating the funding rate (longs pay shorts). To compensate for this funding drag, the perp trades **below** fair value. The effect is large — 30-60 bps early in the weekend.

### xyz:GOLD (Hyperliquid HIP-3)

xyz:GOLD uses Pyth as its oracle, which keeps updating on weekends. The distortions are smaller:
- A persistent basis spread vs Pyth (~3-5 bps)
- Hourly funding carry costs (~1-2 bps total)

## How implied gold is extracted

### xyz:GOLD formula

```
implied_gold = mark_price * (1 + remaining_funding) / (1 + basis)
```

- **Basis strip**: removes the weekday spread between xyz:GOLD and Pyth (trimmed mean of last 72 hours of weekday data)
- **Funding strip**: adds back projected hourly funding costs until market reopen (flat projection — rate is small enough that decay modeling isn't needed)

### Binance XAUUSDT formula

```
implied_gold = perp_price * (1 + projected_remaining_funding)
```

- **Funding strip**: adds back the projected cumulative funding cost from now until Sunday reopen
- Uses a **historical decay curve** built from past weekends to project how the funding rate decays as the weekend progresses (early weekend funding is much higher than late weekend)

## Modes

### Live

Shows what each venue thinks gold is worth right now, with a breakdown of each adjustment.

```bash
python implied_gold_comparison.py --mode live
```

Example output:
```
  xyz:GOLD thinks gold is:    $4,717.24
  Binance thinks gold is:     $4,718.37
  Difference:                 -2.39 bps
```

### Backtest

Computes hourly implied gold from both venues for the past N weekends, then reports the average difference.

```bash
python implied_gold_comparison.py --mode backtest --weekends 10
```

Reports per-weekend average differences and an overall summary across all hours.

## Data sources

| Source | What | Endpoint |
|--------|------|----------|
| **Hyperliquid** | xyz:GOLD mark price, funding rates, klines | `api.hyperliquid.xyz/info` (HIP-3 `dex: "xyz"`) |
| **Binance Futures** | XAUUSDT mark/index price, funding rates, klines | `fapi.binance.com` |
| **Pyth Network** | XAU/USD oracle price (hourly) | `benchmarks.pyth.network` |

## Requirements

```
numpy
pandas
requests
```

Python 3.9+ (uses `zoneinfo`).

## Notes

- **Weekend definition**: Friday 5:00 PM ET to Sunday 6:00 PM ET
- **Binance geo-restriction**: `fapi.binance.com` returns HTTP 451 from US IPs. Use a VPN if needed.
- **xyz:GOLD is a HIP-3 asset**: It's a builder-deployed perp on Hyperliquid (via trade.xyz), not a native Hyperliquid asset. The script uses the `dex: "xyz"` parameter for live data and the `req` wrapper for candle snapshots, which are required for HIP-3 markets.

## CLI options

| Flag | Default | Description |
|------|---------|-------------|
| `--mode` | `live` | `live` or `backtest` |
| `--weekends` | `10` | Number of past weekends to backtest |
| `--binance-symbol` | `XAUUSDT` | Binance futures symbol |
