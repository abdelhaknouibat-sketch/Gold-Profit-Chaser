"""Validated technical indicator calculations (pure Python, no TA-Lib needed).

Provides exact SMA-seeded Exponential Moving Average (EMA), Wilder's Relative
Strength Index (RSI), and Wilder's Average True Range (ATR). All functions
validate numeric finiteness and reject insufficient or corrupt inputs.
"""

from __future__ import annotations

import math
from typing import Optional, Sequence

from ..domain.models import Candle


class IndicatorError(ValueError):
    """Raised when indicator calculation receives invalid or insufficient data."""


def _validate_values(values: Sequence[float], period: int, name: str) -> list[float]:
    if period <= 0:
        raise IndicatorError(f"{name} period must be positive (got {period}).")
    clean: list[float] = []
    for idx, v in enumerate(values):
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v)):
            raise IndicatorError(f"{name} received non-finite value at index {idx}: {v!r}.")
        clean.append(float(v))
    return clean


def ema_series(values: Sequence[float], period: int) -> list[Optional[float]]:
    """Compute SMA-seeded EMA series aligned with `values`.

    Entries before index `period - 1` are None.
    """
    clean = _validate_values(values, period, "EMA")
    n = len(clean)
    out: list[Optional[float]] = [None] * n
    if n < period:
        return out
    alpha = 2.0 / (period + 1.0)
    current = sum(clean[:period]) / period
    out[period - 1] = current
    for idx in range(period, n):
        current = (clean[idx] - current) * alpha + current
        if not math.isfinite(current):
            raise IndicatorError(f"EMA({period}) produced non-finite value at index {idx}.")
        out[idx] = current
    return out


def ema(values: Sequence[float], period: int) -> Optional[float]:
    """Return the latest SMA-seeded EMA value, or None if insufficient data."""
    series = ema_series(values, period)
    return series[-1] if series else None


def rsi_wilder_series(closes: Sequence[float], period: int = 14) -> list[Optional[float]]:
    """Compute Wilder's RSI series aligned with `closes`.

    Requires at least `period + 1` closes to produce the first reading.
    Flat markets (avg_gain == 0 and avg_loss == 0) return 50.0.
    """
    clean = _validate_values(closes, period, "RSI")
    n = len(clean)
    out: list[Optional[float]] = [None] * n
    if n < period + 1:
        return out

    gains = 0.0
    losses = 0.0
    for idx in range(1, period + 1):
        delta = clean[idx] - clean[idx - 1]
        if delta > 0:
            gains += delta
        else:
            losses -= delta

    avg_gain = gains / period
    avg_loss = losses / period

    def _to_rsi(ag: float, al: float) -> float:
        if al == 0.0:
            return 100.0 if ag > 0.0 else 50.0
        rs = ag / al
        val = 100.0 - (100.0 / (1.0 + rs))
        if not math.isfinite(val):
            raise IndicatorError(f"RSI({period}) produced non-finite value.")
        return max(0.0, min(100.0, val))

    out[period] = _to_rsi(avg_gain, avg_loss)
    for idx in range(period + 1, n):
        delta = clean[idx] - clean[idx - 1]
        gain = delta if delta > 0 else 0.0
        loss = -delta if delta < 0 else 0.0
        avg_gain = (avg_gain * (period - 1) + gain) / period
        avg_loss = (avg_loss * (period - 1) + loss) / period
        out[idx] = _to_rsi(avg_gain, avg_loss)
    return out


def rsi_wilder(closes: Sequence[float], period: int = 14) -> Optional[float]:
    """Return latest Wilder RSI value, or None if insufficient data."""
    series = rsi_wilder_series(closes, period)
    return series[-1] if series else None


def atr_wilder_series(candles: Sequence[Candle], period: int = 14) -> list[Optional[float]]:
    """Compute Wilder's ATR series aligned with `candles`.

    True Range uses `max(H-L, |H-prevC|, |L-prevC|)`. Requires at least
    `period + 1` candles for the first smoothed ATR value (using TR starting
    at index 1 so all TR terms incorporate prior close).
    """
    if period <= 0:
        raise IndicatorError(f"ATR period must be positive (got {period}).")
    n = len(candles)
    out: list[Optional[float]] = [None] * n
    if n < period + 1:
        return out

    true_ranges: list[float] = []
    for idx in range(1, n):
        cur = candles[idx]
        prev = candles[idx - 1]
        for val in (cur.high, cur.low, prev.close):
            if isinstance(val, bool) or not math.isfinite(val) or val <= 0:
                raise IndicatorError(f"ATR received invalid price at index {idx}: {val!r}.")
        if cur.high < cur.low:
            raise IndicatorError(f"ATR received high < low at index {idx}.")
        tr = max(
            cur.high - cur.low,
            abs(cur.high - prev.close),
            abs(cur.low - prev.close),
        )
        if not math.isfinite(tr):
            raise IndicatorError(f"ATR produced non-finite TR at index {idx}.")
        true_ranges.append(tr)

    current_atr = sum(true_ranges[:period]) / period
    out[period] = current_atr
    for offset in range(period, len(true_ranges)):
        current_atr = (current_atr * (period - 1) + true_ranges[offset]) / period
        if not math.isfinite(current_atr):
            raise IndicatorError(f"ATR({period}) produced non-finite value.")
        out[offset + 1] = current_atr
    return out


def atr_wilder(candles: Sequence[Candle], period: int = 14) -> Optional[float]:
    """Return latest Wilder ATR value, or None if insufficient data."""
    series = atr_wilder_series(candles, period)
    return series[-1] if series else None
