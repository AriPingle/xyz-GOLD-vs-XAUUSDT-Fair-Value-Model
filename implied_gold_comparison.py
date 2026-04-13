#!/usr/bin/env python3
"""
Weekend Implied Gold Comparison

What does each venue think gold is actually worth?

Live mode:
    Extracts the implied gold price right now from both xyz:GOLD and
    Binance XAUUSDT, after stripping out each venue's mechanics.

Backtest mode:
    For the past N weekends, computes the implied gold price from each
    venue at every hour, then reports the average hourly difference.

How implied gold is extracted:

    xyz:GOLD (trade.xyz on Hyperliquid):
        implied_gold = mark × (1 + remaining_funding) / (1 + basis)

        Two adjustments:
        - Basis strip: removes the small persistent spread between
          xyz:GOLD and Pyth during weekday hours (~3-5 bps)
        - Funding strip: adds back the hourly funding carry cost
          that the mark has already discounted (~1-2 bps total)

        Both adjustments are small because the oracle keeps moving.

    Binance XAUUSDT:
        implied_gold = perp_price × (1 + projected_remaining_funding)

        Single adjustment:
        - Funding strip: adds back the carry cost from funding
          against the frozen index (~30-60 bps early weekend)
        - Uses a historical decay curve for projection

        The adjustment is large because the frozen index mechanically
        inflates the premium and therefore the funding rate.

Usage:
    python implied_gold_comparison.py --mode live
    python implied_gold_comparison.py --mode backtest --weekends 10
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from datetime import datetime, time as clock_time, timedelta
from typing import Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import requests

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

UTC = ZoneInfo("UTC")
NY_TZ = ZoneInfo("America/New_York")

PYTH_XAU_SYMBOL = "Metal.XAU/USD"
PYTH_XAU_FEED_ID = "765d2ba906dbc32ca17cc11f5310a89e9ee1f6420508c63861f2f8ba4ee34bb2"

HYPERLIQUID_API = "https://api.hyperliquid.xyz/info"
BINANCE_FAPI = "https://fapi.binance.com"
PYTH_API = "https://benchmarks.pyth.network"


@dataclass(frozen=True)
class Config:
    hl_symbol: str = "xyz:GOLD"
    binance_symbol: str = "XAUUSDT"
    binance_funding_interval_hours: int = 4
    hl_funding_interval_hours: int = 1  # xyz:GOLD settles hourly
    baseline_lookback_hours: int = 72


@dataclass
class FundingDecayCurve:
    curve: Dict[int, float] = field(default_factory=dict)
    weekends_used: int = 0


# ---------------------------------------------------------------------------
# Time utilities
# ---------------------------------------------------------------------------

def now_utc() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None, microsecond=0)


def to_et(ts: datetime) -> datetime:
    if isinstance(ts, pd.Timestamp):
        ts = ts.to_pydatetime()
    aware = ts.replace(tzinfo=UTC) if ts.tzinfo is None else ts
    return aware.astimezone(NY_TZ)


def is_weekend_internal(ts: datetime) -> bool:
    et = to_et(ts)
    wd = et.weekday()
    hour = et.hour
    if wd == 4 and hour >= 17:
        return True
    if wd == 5:
        return True
    if wd == 6 and hour < 18:
        return True
    return False


def weekend_start_utc(ts: datetime) -> datetime:
    et = to_et(ts)
    days_back = (et.weekday() - 4) % 7
    friday = et.date() - timedelta(days=days_back)
    start_et = datetime.combine(friday, clock_time(17, 0), tzinfo=NY_TZ)
    if et < start_et:
        start_et -= timedelta(days=7)
    return start_et.astimezone(UTC).replace(tzinfo=None)


def weekend_end_utc(ws: datetime) -> datetime:
    start_et = to_et(ws)
    reopen_date = start_et.date() + timedelta(days=2)
    reopen_et = datetime.combine(reopen_date, clock_time(18, 0), tzinfo=NY_TZ)
    return reopen_et.astimezone(UTC).replace(tzinfo=None)


def find_last_n_weekend_starts(n: int, before: Optional[datetime] = None) -> List[datetime]:
    ref = before or now_utc()
    et = to_et(ref)
    days_back = (et.weekday() - 4) % 7
    friday = et.date() - timedelta(days=days_back)
    start_et = datetime.combine(friday, clock_time(17, 0), tzinfo=NY_TZ)
    if et < start_et:
        start_et -= timedelta(days=7)
    starts = []
    for _ in range(n):
        starts.append(start_et.astimezone(UTC).replace(tzinfo=None))
        start_et -= timedelta(days=7)
    return starts


def funding_settlement_times(start: datetime, end: datetime, interval_hours: int = 8) -> List[datetime]:
    current = datetime.combine(start.date(), clock_time(0, 0))
    times = []
    while current <= end:
        if current >= start:
            times.append(current)
        current += timedelta(hours=interval_hours)
    return times


# ---------------------------------------------------------------------------
# Data fetching: Pyth XAU/USD
# ---------------------------------------------------------------------------

def fetch_pyth_hourly(start: datetime, end: datetime) -> pd.DataFrame:
    url = f"{PYTH_API}/v1/shims/tradingview/history"
    all_rows = []
    current = start
    while current < end:
        chunk_end = min(end, current + timedelta(days=28))
        params = {"symbol": PYTH_XAU_SYMBOL, "resolution": "60",
                  "from": int(current.timestamp()), "to": int(chunk_end.timestamp())}
        try:
            resp = requests.get(url, params=params, timeout=30)
            resp.raise_for_status()
            body = resp.json()
            if body.get("s") == "ok" and body.get("t"):
                df = pd.DataFrame({"timestamp": pd.to_datetime(body["t"], unit="s"), "pyth_close": body["c"]})
                df["timestamp"] = df["timestamp"].dt.floor("h")
                all_rows.append(df)
        except Exception as e:
            print(f"  [warn] Pyth: {e}")
        current = chunk_end
    if not all_rows:
        return pd.DataFrame(columns=["timestamp", "pyth_close"])
    return pd.concat(all_rows).sort_values("timestamp").drop_duplicates("timestamp")


# ---------------------------------------------------------------------------
# Data fetching: Hyperliquid xyz:GOLD
# ---------------------------------------------------------------------------

def fetch_hl_klines(symbol: str, start: datetime, end: datetime) -> pd.DataFrame:
    all_rows = []
    current_start = int(start.timestamp() * 1000)
    end_ms = int(end.timestamp() * 1000)
    while current_start < end_ms:
        # HIP-3 assets require the "req" wrapper for candleSnapshot
        req = {"coin": symbol, "interval": "1h",
               "startTime": current_start, "endTime": end_ms}
        body = {"type": "candleSnapshot", "req": req}
        try:
            resp = requests.post(HYPERLIQUID_API, json=body, timeout=30)
            resp.raise_for_status()
            data = resp.json()
            if not data:
                break
            df = pd.DataFrame(data)
            df["timestamp"] = pd.to_datetime(df["t"], unit="ms").dt.floor("h")
            df["hl_close"] = df["c"].astype(float)
            all_rows.append(df[["timestamp", "hl_close"]])
            last_ts = int(df["t"].iloc[-1])
            if last_ts <= current_start:
                break
            current_start = last_ts + 1
        except Exception as e:
            print(f"  [warn] HL klines: {e}")
            break
    if not all_rows:
        return pd.DataFrame(columns=["timestamp", "hl_close"])
    return pd.concat(all_rows).sort_values("timestamp").drop_duplicates("timestamp")


def fetch_hl_funding(symbol: str, start: datetime, end: datetime) -> pd.DataFrame:
    """Fetch historical hourly funding rates from Hyperliquid."""
    all_rows = []
    current_start = int(start.timestamp() * 1000)
    end_ms = int(end.timestamp() * 1000)
    while current_start < end_ms:
        body = {"type": "fundingHistory", "coin": symbol,
                "startTime": current_start, "endTime": end_ms}
        try:
            resp = requests.post(HYPERLIQUID_API, json=body, timeout=30)
            resp.raise_for_status()
            data = resp.json()
            if not data:
                break
            df = pd.DataFrame(data)
            df["timestamp"] = pd.to_datetime(df["time"], unit="ms").dt.floor("h")
            df["hl_funding_rate"] = df["fundingRate"].astype(float)
            all_rows.append(df[["timestamp", "hl_funding_rate"]])
            last_ts = int(df["time"].iloc[-1])
            if last_ts <= current_start:
                break
            current_start = last_ts + 1
        except Exception as e:
            print(f"  [warn] HL funding: {e}")
            break
    if not all_rows:
        return pd.DataFrame(columns=["timestamp", "hl_funding_rate"])
    return pd.concat(all_rows).sort_values("timestamp").drop_duplicates("timestamp")


def fetch_hl_live(symbol: str) -> dict:
    # HIP-3 builder-deployed perps (xyz:GOLD) require dex="xyz"
    dex = symbol.split(":")[0] if ":" in symbol else None
    payload = {"type": "metaAndAssetCtxs"}
    if dex:
        payload["dex"] = dex
    resp = requests.post(HYPERLIQUID_API, json=payload, timeout=15)
    resp.raise_for_status()
    meta, ctxs = resp.json()
    for i, asset in enumerate(meta.get("universe", [])):
        if asset.get("name") == symbol:
            c = ctxs[i]
            return {"mark_price": float(c["markPx"]), "oracle_price": float(c["oraclePx"]),
                    "funding_rate": float(c["funding"])}
    raise ValueError(f"{symbol} not found")


# ---------------------------------------------------------------------------
# Data fetching: Binance XAUUSDT
# ---------------------------------------------------------------------------

def fetch_binance_klines(symbol: str, start: datetime, end: datetime) -> pd.DataFrame:
    all_rows = []
    current_start = int(start.timestamp() * 1000)
    end_ms = int(end.timestamp() * 1000)
    while current_start < end_ms:
        params = {"symbol": symbol, "interval": "1h", "startTime": current_start,
                  "endTime": end_ms, "limit": 1000}
        try:
            resp = requests.get(f"{BINANCE_FAPI}/fapi/v1/klines", params=params, timeout=30)
            resp.raise_for_status()
            data = resp.json()
            if not data:
                break
            df = pd.DataFrame(data, columns=[
                "ot", "o", "h", "l", "c", "v", "ct", "qv", "t", "tbv", "tbqv", "x"])
            df["timestamp"] = pd.to_datetime(df["ot"].astype(int), unit="ms").dt.floor("h")
            df["binance_close"] = df["c"].astype(float)
            all_rows.append(df[["timestamp", "binance_close"]])
            last_ts = int(df["ot"].iloc[-1])
            if last_ts <= current_start:
                break
            current_start = last_ts + 3600000
        except Exception as e:
            print(f"  [warn] Binance klines: {e}")
            break
    if not all_rows:
        return pd.DataFrame(columns=["timestamp", "binance_close"])
    return pd.concat(all_rows).sort_values("timestamp").drop_duplicates("timestamp")


def fetch_binance_funding(symbol: str, start: datetime, end: datetime) -> pd.DataFrame:
    all_rows = []
    current_start = int(start.timestamp() * 1000)
    end_ms = int(end.timestamp() * 1000)
    while current_start < end_ms:
        params = {"symbol": symbol, "startTime": current_start, "endTime": end_ms, "limit": 1000}
        try:
            resp = requests.get(f"{BINANCE_FAPI}/fapi/v1/fundingRate", params=params, timeout=30)
            resp.raise_for_status()
            data = resp.json()
            if not data:
                break
            df = pd.DataFrame(data)
            df["timestamp"] = pd.to_datetime(df["fundingTime"].astype(int), unit="ms").dt.floor("h")
            df["funding_rate"] = df["fundingRate"].astype(float)
            all_rows.append(df[["timestamp", "funding_rate"]])
            last_ts = int(df["fundingTime"].iloc[-1])
            if last_ts <= current_start:
                break
            current_start = last_ts + 1
        except Exception as e:
            print(f"  [warn] Binance funding: {e}")
            break
    if not all_rows:
        return pd.DataFrame(columns=["timestamp", "funding_rate"])
    return pd.concat(all_rows).sort_values("timestamp").drop_duplicates("timestamp")


def fetch_binance_live(symbol: str) -> dict:
    resp = requests.get(f"{BINANCE_FAPI}/fapi/v1/premiumIndex",
                        params={"symbol": symbol}, timeout=15)
    resp.raise_for_status()
    d = resp.json()
    return {"mark_price": float(d["markPrice"]), "index_price": float(d["indexPrice"]),
            "last_funding_rate": float(d["lastFundingRate"]),
            "next_funding_time": int(d["nextFundingTime"])}


# ---------------------------------------------------------------------------
# Funding decay curve (Binance only — xyz:GOLD uses flat projection)
# ---------------------------------------------------------------------------

def build_funding_decay_curve(
    funding_df: pd.DataFrame,
    weekend_starts: List[datetime],
    interval_hours: int = 8,
) -> FundingDecayCurve:
    """
    Historical average Binance funding rate at each hours-to-reopen bucket.
    Used to project how funding decays from Friday night to Sunday afternoon.

    Buckets by actual rounded hours-to-reopen (to nearest hour) rather than
    rounding to interval boundaries, which avoids DST-induced bucket splitting
    and thin-data buckets. The lookup in project_binance_remaining_funding
    uses nearest-bucket matching to handle this.
    """
    bucket_rates: Dict[int, List[float]] = {}
    weekends_with_data = 0
    for ws in weekend_starts:
        wk_end = weekend_end_utc(ws)
        wk_funding = funding_df[
            (funding_df["timestamp"] >= ws) & (funding_df["timestamp"] < wk_end)
        ]
        if wk_funding.empty:
            continue
        weekends_with_data += 1
        for _, row in wk_funding.iterrows():
            h = max(0, (wk_end - row["timestamp"]).total_seconds() / 3600)
            bucket = round(h)
            bucket_rates.setdefault(bucket, []).append(float(row["funding_rate"]))
    curve = {b: float(np.mean(r)) for b, r in bucket_rates.items()}
    return FundingDecayCurve(curve=curve, weekends_used=weekends_with_data)


def _nearest_bucket(curve: Dict[int, float], target_h: int) -> Optional[float]:
    """Find the curve value at the nearest available bucket to target_h."""
    if not curve:
        return None
    if target_h in curve:
        return curve[target_h]
    closest = min(curve.keys(), key=lambda k: abs(k - target_h))
    return curve[closest]


def project_binance_remaining_funding(
    current_rate: float,
    current_hours_to_reopen: float,
    reopen: datetime,
    as_of: datetime,
    decay_curve: FundingDecayCurve,
    interval_hours: int = 8,
) -> Tuple[float, int]:
    """Project cumulative Binance funding using historical decay curve.

    Uses ratio scaling: for each future settlement, scale the current rate
    by (historical_avg_at_future_bucket / historical_avg_at_current_bucket).
    Falls back to flat projection if the current bucket's historical average
    is near zero (within 1e-6), which prevents division blowups.
    """
    future = [s for s in funding_settlement_times(as_of, reopen, interval_hours) if s > as_of]
    n = len(future)
    if n == 0:
        return 0.0, 0

    cur_bucket = round(current_hours_to_reopen)
    cur_decay = _nearest_bucket(decay_curve.curve, cur_bucket)

    # Fall back to flat projection if curve is empty or current bucket is near zero
    if not decay_curve.curve or cur_decay is None or abs(cur_decay) < 1e-6:
        return current_rate * n, n

    cumulative = 0.0
    for s in future:
        fh = max(0, (reopen - s).total_seconds() / 3600)
        fb = round(fh)
        fd = _nearest_bucket(decay_curve.curve, fb)
        if fd is None:
            fd = cur_decay
        # Clamp the ratio to prevent outlier buckets from blowing up
        ratio = fd / cur_decay
        ratio = max(-5.0, min(5.0, ratio))
        cumulative += current_rate * ratio
    return cumulative, n


def project_hl_remaining_funding(
    current_rate: float,
    hours_to_reopen: float,
) -> float:
    """
    Project cumulative xyz:GOLD funding. Flat projection — the rate is
    small enough that a decay curve isn't needed. xyz:GOLD settles hourly.
    """
    periods = int(hours_to_reopen)
    return current_rate * periods


# ---------------------------------------------------------------------------
# Implied gold
# ---------------------------------------------------------------------------

def implied_gold_from_xyz(mark: float, basis_bps: float, cum_funding: float) -> float:
    """
    Strip basis and add back funding to get implied XAU/USD from xyz:GOLD.
    implied = mark × (1 + cum_funding) / (1 + basis)
    """
    return mark * (1.0 + cum_funding) / (1.0 + basis_bps / 10000.0)


def implied_gold_from_binance(perp_price: float, cum_funding: float) -> float:
    """Strip funding drag to get implied XAU/USD from Binance XAUUSDT."""
    return perp_price * (1.0 + cum_funding)


def compute_hl_basis_bps(hl_df: pd.DataFrame, pyth_df: pd.DataFrame,
                         as_of: datetime, lookback: int = 72) -> float:
    """Trimmed mean of xyz:GOLD vs Pyth spread over recent weekday hours."""
    merged = hl_df.merge(pyth_df, on="timestamp", how="inner")
    merged = merged[
        (merged["timestamp"] < as_of) &
        (merged["timestamp"] >= as_of - timedelta(hours=lookback)) &
        (~merged["timestamp"].apply(is_weekend_internal))
    ].dropna(subset=["hl_close", "pyth_close"])
    if merged.empty:
        return 0.0
    spread = (merged["hl_close"] / merged["pyth_close"] - 1.0) * 10000.0
    lo, hi = spread.quantile([0.10, 0.90])
    trimmed = spread[(spread >= lo) & (spread <= hi)]
    return float(trimmed.mean()) if not trimmed.empty else float(spread.mean())


# ---------------------------------------------------------------------------
# Weekend panel builder
# ---------------------------------------------------------------------------

def build_weekend_panel(
    ws: datetime,
    cfg: Config,
    pyth_df: pd.DataFrame,
    hl_df: pd.DataFrame,
    hl_funding_df: pd.DataFrame,
    binance_df: pd.DataFrame,
    binance_funding_df: pd.DataFrame,
    decay_curve: FundingDecayCurve,
) -> Optional[pd.DataFrame]:
    """Build hourly implied gold from both venues for one weekend."""
    wk_end = weekend_end_utc(ws)
    basis_bps = compute_hl_basis_bps(hl_df, pyth_df, ws, cfg.baseline_lookback_hours)

    def wk_filter(df):
        return df[df["timestamp"].apply(lambda t: ws <= t < wk_end and is_weekend_internal(t))].copy()

    hl_wk = wk_filter(hl_df)
    bin_wk = wk_filter(binance_df)
    if hl_wk.empty or bin_wk.empty:
        return None

    panel = hl_wk[["timestamp", "hl_close"]].merge(
        bin_wk[["timestamp", "binance_close"]], on="timestamp", how="outer",
    ).sort_values("timestamp")
    panel["hl_close"] = panel["hl_close"].ffill(limit=2)
    panel["binance_close"] = panel["binance_close"].ffill(limit=2)
    panel = panel.dropna(subset=["hl_close", "binance_close"])
    if panel.empty:
        return None

    ig_xyz_list, ig_bin_list = [], []

    for _, row in panel.iterrows():
        ts = row["timestamp"]
        hours_to_reopen = max(0, (wk_end - ts).total_seconds() / 3600)

        # xyz:GOLD: basis strip + funding strip
        hl_fund = hl_funding_df[hl_funding_df["timestamp"] <= ts]
        hl_rate = float(hl_fund.iloc[-1]["hl_funding_rate"]) if not hl_fund.empty else 0.0
        hl_cum = project_hl_remaining_funding(hl_rate, hours_to_reopen)
        ig_xyz_list.append(implied_gold_from_xyz(row["hl_close"], basis_bps, hl_cum))

        # Binance: decay-projected funding strip
        bin_fund = binance_funding_df[binance_funding_df["timestamp"] <= ts]
        bin_rate = float(bin_fund.iloc[-1]["funding_rate"]) if not bin_fund.empty else 0.0
        bin_cum, _ = project_binance_remaining_funding(
            bin_rate, hours_to_reopen, wk_end, ts, decay_curve,
            cfg.binance_funding_interval_hours)
        ig_bin_list.append(implied_gold_from_binance(row["binance_close"], bin_cum))

    panel["implied_gold_xyz"] = ig_xyz_list
    panel["implied_gold_binance"] = ig_bin_list
    panel["diff_bps"] = (panel["implied_gold_xyz"] / panel["implied_gold_binance"] - 1) * 10000
    panel["weekend_start"] = ws

    return panel


# ---------------------------------------------------------------------------
# Backtest
# ---------------------------------------------------------------------------

def run_backtest(n_weekends: int = 10, cfg: Config = Config()):
    weekend_starts = find_last_n_weekend_starts(n_weekends + 5)
    completed = [ws for ws in reversed(weekend_starts) if weekend_end_utc(ws) < now_utc()]

    if not completed:
        print("No completed weekends.")
        return

    earliest = completed[0] - timedelta(days=14)
    latest = weekend_end_utc(completed[-1]) + timedelta(hours=6)
    print(f"Fetching data: {earliest.strftime('%Y-%m-%d')} to {latest.strftime('%Y-%m-%d')}...")

    pyth_df = fetch_pyth_hourly(earliest, latest)
    hl_df = fetch_hl_klines(cfg.hl_symbol, earliest, latest)
    hl_funding_df = fetch_hl_funding(cfg.hl_symbol, earliest, latest)
    binance_df = fetch_binance_klines(cfg.binance_symbol, earliest, latest)
    binance_funding_df = fetch_binance_funding(cfg.binance_symbol, earliest, latest)

    print(f"Rows: Pyth={len(pyth_df)} | HL={len(hl_df)} | HL funding={len(hl_funding_df)} | "
          f"Binance={len(binance_df)} | Bin funding={len(binance_funding_df)}")

    decay_curve = build_funding_decay_curve(binance_funding_df, completed, cfg.binance_funding_interval_hours)
    print(f"\nBinance funding decay curve ({decay_curve.weekends_used} weekends):")
    for h in sorted(decay_curve.curve.keys(), reverse=True):
        print(f"  {h:3d}h to reopen: avg rate = {decay_curve.curve[h]*100:.4f}%")

    target = completed[-n_weekends:] if len(completed) > n_weekends else completed
    all_panels = []

    for ws in target:
        panel = build_weekend_panel(
            ws, cfg, pyth_df, hl_df, hl_funding_df,
            binance_df, binance_funding_df, decay_curve)
        if panel is None:
            print(f"  [skip] {ws}")
            continue
        all_panels.append(panel)
        print(f"  {ws.strftime('%Y-%m-%d')}: {len(panel)} hours | "
              f"avg diff = {panel['diff_bps'].mean():+.1f} bps")

    if not all_panels:
        print("No data.")
        return

    full = pd.concat(all_panels, ignore_index=True)

    print("\n" + "=" * 70)
    print(f"  RESULT: {len(target)} weekends | {len(full)} total hours")
    print("=" * 70)
    print(f"\n  Average hourly difference (xyz − Binance): {full['diff_bps'].mean():+.2f} bps")
    print(f"  Average hourly |difference|:               {full['diff_bps'].abs().mean():.2f} bps")

    if full["diff_bps"].mean() > 0:
        print(f"\n  xyz:GOLD implies gold is ~{full['diff_bps'].abs().mean():.1f} bps "
              f"higher than Binance on average")
    else:
        print(f"\n  Binance implies gold is ~{full['diff_bps'].abs().mean():.1f} bps "
              f"higher than xyz:GOLD on average")


# ---------------------------------------------------------------------------
# Live
# ---------------------------------------------------------------------------

def run_live(cfg: Config = Config()):
    current = now_utc()
    is_wk = is_weekend_internal(current)

    print("\n" + "=" * 60)
    print("  WHAT DOES EACH VENUE THINK GOLD IS WORTH?")
    print("=" * 60)
    print(f"\n  {current} UTC {'(WEEKEND)' if is_wk else '(WEEKDAY)'}")

    hl = fetch_hl_live(cfg.hl_symbol)
    bn = fetch_binance_live(cfg.binance_symbol)

    lookback_start = current - timedelta(days=14)
    pyth_df = fetch_pyth_hourly(lookback_start, current + timedelta(hours=1))
    hl_df = fetch_hl_klines(cfg.hl_symbol, lookback_start, current + timedelta(hours=1))
    binance_funding_df = fetch_binance_funding(cfg.binance_symbol, lookback_start, current)

    basis_bps = compute_hl_basis_bps(hl_df, pyth_df, current, cfg.baseline_lookback_hours)

    recent_weekends = find_last_n_weekend_starts(8, before=current)
    decay_curve = build_funding_decay_curve(binance_funding_df, recent_weekends, cfg.binance_funding_interval_hours)

    # xyz:GOLD
    hl_rate = hl["funding_rate"]
    if is_wk:
        wk_end = weekend_end_utc(weekend_start_utc(current))
        hours_remaining = max(0, (wk_end - current).total_seconds() / 3600)
        hl_cum = project_hl_remaining_funding(hl_rate, hours_remaining)
    else:
        hours_remaining = 0
        hl_cum = 0.0

    ig_xyz = implied_gold_from_xyz(hl["mark_price"], basis_bps, hl_cum)

    # Binance
    bin_rate = bn["last_funding_rate"]
    if is_wk:
        bin_cum, n_periods = project_binance_remaining_funding(
            bin_rate, hours_remaining, wk_end, current,
            decay_curve, cfg.binance_funding_interval_hours)
    else:
        bin_cum, n_periods = 0.0, 0

    ig_binance = implied_gold_from_binance(bn["mark_price"], bin_cum)
    diff_bps = (ig_xyz / ig_binance - 1) * 10000 if ig_binance > 0 else 0.0

    print(f"\n  xyz:GOLD thinks gold is:    ${ig_xyz:,.2f}")
    print(f"  Binance thinks gold is:     ${ig_binance:,.2f}")
    print(f"  Difference:                 {diff_bps:+.2f} bps")

    print(f"\n  --- How we got there ---")
    print(f"  xyz:GOLD mark ${hl['mark_price']:,.2f}")
    print(f"    basis strip:   {basis_bps:+.1f} bps")
    print(f"    funding strip: {hl_cum*10000:+.1f} bps  ({hl_rate*8760*100:.1f}% APR, hourly)")
    print(f"  Binance mark ${bn['mark_price']:,.2f}")
    print(f"    funding strip: {bin_cum*10000:+.1f} bps  ({bin_rate*100:.4f}% per {cfg.binance_funding_interval_hours}h)")
    if is_wk:
        print(f"    index frozen at ${bn['index_price']:,.2f}")
        print(f"    {hours_remaining:.0f}h to reopen | {n_periods} Binance funding periods remaining")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="Weekend Implied Gold: xyz:GOLD vs Binance XAUUSDT")
    parser.add_argument("--mode", choices=["live", "backtest"], default="live")
    parser.add_argument("--weekends", type=int, default=10)
    parser.add_argument("--binance-symbol", default="XAUUSDT")
    args = parser.parse_args()

    cfg = Config(binance_symbol=args.binance_symbol)

    if args.mode == "live":
        run_live(cfg)
    elif args.mode == "backtest":
        run_backtest(args.weekends, cfg)


if __name__ == "__main__":
    main()
