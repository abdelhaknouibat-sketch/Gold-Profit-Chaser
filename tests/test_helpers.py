"""Deterministic simulated market-data helpers for GPC automated tests only."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Optional

from gold_profit_chaser.domain.models import (
    Candle,
    DerivedSeries,
    MarketSnapshot,
    Source,
    Timeframe,
)


def make_candle(
    open_time: datetime,
    timeframe: Timeframe,
    open_: float,
    high: float,
    low: float,
    close: float,
    *,
    symbol: str = "XAUUSD",
    tick_volume: int = 100,
    spread: int = 20,
    m1_count: Optional[int] = None,
) -> Candle:
    expected = timeframe.value // 60
    return Candle(
        symbol=symbol,
        timeframe=timeframe,
        open_time=open_time.astimezone(timezone.utc) if open_time.tzinfo else open_time.replace(tzinfo=timezone.utc),
        open=open_,
        high=high,
        low=low,
        close=close,
        source=Source.MOCK,
        tick_volume=tick_volume,
        spread=spread,
        source_m1_count=expected if m1_count is None else m1_count,
        expected_m1_count=expected,
    )


def make_market_snapshot(
    tick_time: datetime,
    bid: float = 2650.0,
    ask: float = 2650.25,
    *,
    point: float = 0.01,
    digits: int = 2,
    broker: str = "SimBroker",
    server: str = "Sim-Demo",
) -> MarketSnapshot:
    utc = tick_time.astimezone(timezone.utc) if tick_time.tzinfo else tick_time.replace(tzinfo=timezone.utc)
    return MarketSnapshot(
        symbol="XAUUSD",
        bid=bid,
        ask=ask,
        point=point,
        digits=digits,
        tick_time_utc=utc,
        server_time_raw=utc.replace(tzinfo=None),
        broker_offset_seconds=0,
        broker=broker,
        server=server,
        offset_source="configured",
        tick_age_seconds=0.0,
    )


def build_h1_series(end_time: datetime, count: int, direction: str = "UP") -> tuple[Candle, ...]:
    """Generate clean completed H1 candles with unambiguous EMA50 vs EMA200 alignment."""
    start = end_time - timedelta(hours=count)
    bars = []
    base = 2400.0 if direction == "UP" else 2800.0
    step = 1.0 if direction == "UP" else -1.0
    for i in range(count):
        t = start + timedelta(hours=i)
        o = base + i * step
        c = o + (0.8 if direction == "UP" else -0.8)
        h = max(o, c) + 1.2
        l = min(o, c) - 1.2
        bars.append(make_candle(t, Timeframe.H1, o, h, l, c))
    return tuple(bars)


def build_m15_pullback_series(end_time: datetime, direction: str = "UP", *, count: int = 64) -> tuple[Candle, ...]:
    """Build completed M15 candles ending in a textbook pullback + breakout confirmation.

    For direction='UP':
      - Steady uptrend establishes a clear higher swing low prior to the pullback window.
      - Price pulls back down toward M15 EMA 20 WITHOUT breaking that prior swing low.
      - Final completed M15 candle is bullish and closes strictly above the previous candle's high.
      - RSI 14 lands comfortably in [50, 72] and ATR 14 lands comfortably in [0.5, 35].
    For direction='DOWN': exact mirror image!
    """
    sign = 1.0 if direction == "UP" else -1.0
    start = end_time - timedelta(minutes=15 * count)
    bars: list[Candle] = []

    # Build base upward/downward trend with realistic alternating candles so RSI stays healthy
    # and a clear fractal swing low (UP) / swing high (DOWN) forms before the pullback window.
    base = 2600.0
    price = base
    for i in range(count - 7):
        t = start + timedelta(minutes=15 * i)
        if i == count - 18:
            # Explicit prominent fractal swing low (UP) / swing high (DOWN) safely below/above pullback
            delta = -2.0 * sign
            o = price
            c = o + delta
            h = max(o, c) + (1.2 if sign > 0 else 7.5)
            l = min(o, c) - (7.5 if sign > 0 else 1.2)
        else:
            # Realistic zig-zag drift: +2.0/-1.1 net +0.45/bar so RSI sits around ~58-63 (or 37-42)
            step_pattern = (2.1, -1.2, 1.8, -1.0, 2.0, -0.9)
            delta = step_pattern[i % len(step_pattern)] * sign
            o = price
            c = o + delta
            h = max(o, c) + 1.0
            l = min(o, c) - 1.0
        bars.append(make_candle(t, Timeframe.M15, o, h, l, c))
        price = c

    # Now add 6 pullback bars dipping cleanly back to EMA 20 while staying safely above prior swing low (UP)
    # and below prior swing high (DOWN).
    pullback_offsets = [-1.4, -1.3, -1.0, -0.8, -0.2, 0.4]
    for j, off in enumerate(pullback_offsets):
        t = start + timedelta(minutes=15 * (count - 7 + j))
        o = price
        c = o + off * sign
        extra_wick = 2.4 if j == 3 else 0.9
        if sign > 0:
            h = max(o, c) + 0.9
            l = min(o, c) - extra_wick
        else:
            h = max(o, c) + extra_wick
            l = min(o, c) - 0.9
        bars.append(make_candle(t, Timeframe.M15, o, h, l, c))
        price = c

    # Final completed confirmation M15 candle:
    # Bullish close strictly above previous candle's high (or bearish close strictly below prev low)
    prev = bars[-1]
    t_conf = start + timedelta(minutes=15 * (count - 1))
    if sign > 0:
        o = price
        c = prev.high + 2.0
        h = c + 0.8
        l = o - 0.4
    else:
        o = price
        c = prev.low - 2.0
        l = c - 0.8
        h = o + 0.4
    bars.append(make_candle(t_conf, Timeframe.M15, o, h, l, c))
    return tuple(bars)


def expand_candles_to_m1(candles: tuple[Candle, ...]) -> list[Candle]:
    """Expand synthetic M15/H1 candles into exact constituent M1 candles preserving OHLCV."""
    out: list[Candle] = []
    for bar in candles:
        n = bar.timeframe.value // 60
        for m in range(n):
            t = bar.open_time + timedelta(minutes=m)
            o = bar.open if m == 0 else bar.close
            c = bar.close if m == n - 1 else (bar.open + (bar.close - bar.open) * ((m + 1) / n))
            h = bar.high if m == n // 2 else max(o, c)
            l = bar.low if m == n // 2 else min(o, c)
            out.append(make_candle(t, Timeframe.M1, o, h, l, c, tick_volume=10, spread=bar.spread, m1_count=1))
    return out


def build_valid_derived_series(end_time: datetime, direction: str = "UP") -> DerivedSeries:
    h1 = build_h1_series(end_time, 230, direction=direction)
    m15 = build_m15_pullback_series(end_time, direction=direction, count=64)
    return DerivedSeries(
        m1_completed=(),
        m15_completed=m15,
        h1_completed=h1,
        reference_time_utc=end_time,
    )
