# Weekend Gold Fair Value: Hyperliquid `xyz:GOLD` vs Binance `XAUUSDT`

## The idea in one sentence

Both venues trade gold perps 24/7, but they handle weekend spot closures with fundamentally different architectures — this model strips out each venue's mechanics to extract what each market actually implies about the fair value of gold.

## Why this comparison is interesting

At first glance, the setup looks similar on both venues:

1. the official external gold reference stops updating on the weekend
2. the perp keeps trading
3. funding keeps settling
4. so people naturally assume a stale-index discount model applies to both

That instinct is reasonable for Binance. It is wrong for `xyz:GOLD`.

## How Binance handles weekends

On Binance `XAUUSDT`, the weekend problem is straightforward:

- the index freezes at Friday's close
- the perp keeps trading
- any movement creates a premium against the frozen index
- that premium inflates the funding rate
- longs pay that inflated funding every 4 hours

Because longs know they will pay this elevated funding, the perp price trades **below** the market's actual gold view by the present value of the remaining carry cost. The discount is largest early Saturday (avg 30–60 bps) and shrinks toward zero as reopen approaches.

The raw Binance perp price on a weekend is not the market's gold view. It is the market's gold view minus a funding-driven carry discount.

## How xyz:GOLD handles weekends

`xyz:GOLD`, deployed by trade.xyz via HIP-3, is architecturally different.

trade.xyz explicitly separates three prices:

- `external price`
- `oracle price`
- `mark price`

On weekends:

- the **external price** freezes at the last Pyth XAU/USD close
- the **oracle keeps moving** via a fast EMA-style process driven by live order book activity
- the **mark keeps moving**, built from the oracle, a short EMA of the basis, and live book information

That means the market is not just waiting for Monday. It is still discovering price.

### The official market spec

The relevant parameters for `xyz:GOLD`:

- external anchor = `Pyth XAU/USD`
- external session = Sunday `18:00 ET` to Friday `17:00 ET`
- weekend and closures use internal pricing
- discovery bound = `±4%`
- resets allowed = `1`

### Why this changes the fair value question

On Binance, the right question is:

> "The index is frozen and the perp is discounted by funding drag. How much funding remains, and therefore how far below fair value is the perp trading?"

On `xyz:GOLD`, the right question is different:

> "The oracle and mark are already moving. What small structural adjustments are needed to convert the mark into a clean gold reading?"

That is a fundamentally different problem.

### Funding still matters, but differently

`xyz:GOLD` uses:

- hourly funding
- a `0.5x` scaling versus baseline Hyperliquid funding
- a premium built from live impact prices versus the oracle

Funding is still part of the market design. But it is not the dominant bridge between Friday's close and the current mark, because the oracle and mark are already tracking gold.

On Binance, funding is the entire bridge. On `xyz:GOLD`, it is a small adjustment.

## The model

### xyz:GOLD fair value

```
fair_value = mark × (1 + cumulative_remaining_funding) / (1 + basis)
```

Two adjustments:

- **Basis strip**: `xyz:GOLD` trades at a small persistent spread versus Pyth during weekday hours (~3–5 bps). This is estimated from a trimmed mean of the prior 72 weekday hours, with the top and bottom 10% of observations removed.
- **Funding strip**: the hourly funding carry cost that the mark has already discounted. Projected using the current hourly rate × hours remaining until reopen. Flat projection is sufficient — the rate is structurally small and stable because the oracle is live.

The combined adjustment is typically under 5 bps. The mark is approximately fair value before any adjustments.

### Binance XAUUSDT fair value

```
fair_value = perp_price × (1 + projected_cumulative_remaining_funding)
```

One adjustment, but it is large:

- **Funding strip**: adds back the projected cumulative funding cost from now until Sunday reopen. Uses a **historical decay curve** rather than assuming the current rate persists flat.

The decay curve is built by recording the average funding rate at each 4-hour settlement bucket across past weekends, indexed by hours-to-reopen. For a live projection, the model scales the current observed rate by the ratio of the historical average at each future settlement relative to the historical average at the current position in the weekend.

This captures the empirical pattern: funding is highest right after the index freezes on Friday night and compresses toward zero as reopen approaches. A flat-rate assumption systematically overstates cumulative funding early in the weekend.

### Why the adjustments differ in magnitude

On Binance, the frozen index mechanically inflates the premium and therefore the funding rate. The funding strip is the dominant term — potentially tens of bps early in the weekend.

On `xyz:GOLD`, the oracle keeps moving, so the premium between mark and oracle stays small. There is no frozen-index premium to inflate funding. The mark is already doing most of the work.

## A worked example

Suppose on Saturday afternoon:

```
xyz:GOLD mark         = $4,732.00
xyz:GOLD basis        = -3.3 bps
xyz:GOLD funding rate = 0.000006 per hour (5.3% APR)
Hours to reopen       = 26

Binance XAUUSDT mark  = $4,718.50
Binance funding rate  = 0.0004 per 4h period (87.6% APR)
Decay curve projects 6 remaining periods at rates: 0.0004, 0.00035, 0.0003, 0.00025, 0.0002, 0.00015
```

**xyz:GOLD fair value:**
```
cum_funding = 0.000006 × 26 = 0.000156  (~1.6 bps)
fair_value  = 4732.00 × 1.000156 / 0.99967
           ≈ $4,734.30
```

**Binance fair value:**
```
cum_funding = 0.0004 + 0.00035 + 0.0003 + 0.00025 + 0.0002 + 0.00015 = 0.00165  (~16.5 bps)
fair_value  = 4718.50 × 1.00165
           ≈ $4,726.29
```

**Difference: ~16.5 bps** — `xyz:GOLD` implies gold is higher than Binance implies.

Notice what happened: the raw Binance mark ($4,718.50) was $13.50 below the raw `xyz:GOLD` mark ($4,732.00). After stripping mechanics, the gap narrowed from ~$13.50 to ~$7.78. The funding strip on Binance recovered ~$8 that was embedded as carry discount.

## How to think about the output

The model outputs two numbers: each venue's implied fair value for gold, and the difference between them.

The right way to interpret the difference:

- A **small difference** (< 5 bps) means both venues broadly agree on where gold is. The structural mechanics are fully explaining the raw price gap.
- A **large difference** (> 20 bps) means something beyond mechanics is driving a wedge — different participant flows, different liquidity conditions, or one venue leading the other on a weekend move.
- A **persistent directional bias** across many weekends means one venue's mechanics are not fully captured by the model, or there is a structural premium on one venue.

The wrong way to interpret the difference:

- It is not a trading signal. The model tells you the two venues disagree — it does not tell you which one is right.
- It is not a claim about price discovery quality. A venue can have a larger adjustment and still be more accurate.

## Usage

### Live mode

Returns each venue's current implied gold fair value with a breakdown of each adjustment.

```bash
python implied_gold_comparison.py --mode live
```

### Backtest mode

Computes hourly fair values from both venues across the past N completed weekends and reports the average hourly difference.

```bash
python implied_gold_comparison.py --mode backtest --weekends 10
```

### Practical workflow

1. Run `--mode backtest` first to understand the typical range and direction of disagreement across recent weekends.
2. Run `--mode live` during a weekend to see the current fair value divergence.
3. Use the backtest context to interpret live readings — a 5 bps difference may be noise if the historical average is 8 bps, or a signal if the historical average is 2 bps.
4. Start with `--weekends 1` when first testing to surface any data or API issues quickly.

## When the comparison is most informative

**Strong conditions:**
- Normal weekend with moderate gold movement (20–80 bps Friday to Monday)
- Both venues have consistent trading volume
- Binance funding rates are following the typical decay pattern
- `xyz:GOLD` is not near its ±4% discovery bounds

**Weak conditions:**
- Major geopolitical or macro event driving sharp weekend gold repricing
- Either venue has very thin liquidity
- `xyz:GOLD` has triggered a discovery-bound reset
- Extreme funding on either venue — flat projection on `xyz:GOLD` becomes unreliable at extreme rates (e.g., -400% APR), and the Binance decay curve may not capture outlier weekends

## Data sources

| Source | Data | Endpoint |
|--------|------|----------|
| **Hyperliquid** | xyz:GOLD mark price, oracle, funding rates, klines | `api.hyperliquid.xyz/info` (HIP-3 via `dex: "xyz"`) |
| **Binance Futures** | XAUUSDT mark price, index price, funding rates, klines | `fapi.binance.com` |
| **Pyth Network** | XAU/USD reference price (hourly, weekday calibration only) | `benchmarks.pyth.network` |

## Requirements

```
numpy
pandas
requests
```

Python 3.9+ (uses `zoneinfo`).

## Notes

- **Weekend session**: Friday 5:00 PM ET to Sunday 6:00 PM ET, matching the CME gold futures close/reopen schedule.
- **Binance geo-restriction**: `fapi.binance.com` returns HTTP 451 from US IP addresses. A VPN may be required.
- **xyz:GOLD is a HIP-3 asset**: It is a builder-deployed perpetual on Hyperliquid (via trade.xyz), not a native Hyperliquid listing. The script uses the `dex: "xyz"` parameter for live data and the `req` wrapper for candle snapshots, which are required for HIP-3 markets.
- **Decay curve look-ahead**: In backtest mode, the Binance funding decay curve is built from all completed weekends in the sample, including those after the weekend being evaluated. This is appropriate for a descriptive model but would constitute look-ahead bias in a trading backtest.

## CLI options

| Flag | Default | Description |
|------|---------|-------------|
| `--mode` | `live` | `live` or `backtest` |
| `--weekends` | `10` | Number of completed weekends to include in backtest |
| `--binance-symbol` | `XAUUSDT` | Binance USDT-M futures symbol |
