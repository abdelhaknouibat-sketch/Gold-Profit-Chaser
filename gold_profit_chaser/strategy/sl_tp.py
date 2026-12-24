"""Validated stop-loss and take-profit calculations for qualified GPC setups."""

from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Optional

from ..config import GPCConfig
from ..domain.models import IndicatorSnapshot, MarketSnapshot, SignalDirection


class SLTPCalculationError(ValueError):
    """Raised when a qualified setup lacks valid inputs for SL/TP calculation."""


@dataclass(frozen=True)
class StopLossTakeProfit:
    stop_loss: float
    take_profit: float


def _positive_finite(value: object, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise SLTPCalculationError(f"{name} is missing or not numeric.")
    try:
        number = float(value)
    except OverflowError as exc:
        raise SLTPCalculationError(f"{name} must be finite and positive.") from exc
    if not math.isfinite(number) or number <= 0:
        raise SLTPCalculationError(f"{name} must be finite and positive.")
    return number


def calculate_sl_tp(
    direction: SignalDirection,
    indicators: Optional[IndicatorSnapshot],
    market: Optional[MarketSnapshot],
    config: GPCConfig,
) -> StopLossTakeProfit:
    """Calculate protective levels only for an already-qualified strategy setup."""
    if indicators is None or market is None:
        raise SLTPCalculationError("Indicator and market snapshots are required.")
    if market.symbol != config.symbol:
        raise SLTPCalculationError(
            f"Market snapshot symbol {market.symbol!r} does not match configured symbol {config.symbol!r}."
        )

    entry = _positive_finite(indicators.m15_close, "completed M15 close")
    atr = _positive_finite(indicators.m15_atr14, "M15 ATR14")
    bid = _positive_finite(market.bid, "market bid")
    ask = _positive_finite(market.ask, "market ask")
    if ask < bid:
        raise SLTPCalculationError("Market ask must be greater than or equal to bid.")

    buffer = _positive_finite(config.sl_atr_buffer_multiplier, "SL ATR buffer multiplier")
    risk_reward = _positive_finite(config.risk_reward_ratio, "risk/reward ratio")

    if direction == SignalDirection.BUY:
        pullback_low = _positive_finite(indicators.m15_pullback_low, "M15 pullback low")
        stop_loss = pullback_low - atr * buffer
        if not math.isfinite(stop_loss) or stop_loss <= 0 or stop_loss >= entry:
            raise SLTPCalculationError("BUY stop loss must be finite, positive, and below entry.")
        take_profit = entry + (entry - stop_loss) * risk_reward
    elif direction == SignalDirection.SELL:
        pullback_high = _positive_finite(indicators.m15_pullback_high, "M15 pullback high")
        stop_loss = pullback_high + atr * buffer
        if not math.isfinite(stop_loss) or stop_loss <= entry:
            raise SLTPCalculationError("SELL stop loss must be finite and above entry.")
        take_profit = entry - (stop_loss - entry) * risk_reward
    else:
        raise SLTPCalculationError(f"Unsupported signal direction: {direction!r}.")

    if not math.isfinite(take_profit) or take_profit <= 0:
        raise SLTPCalculationError("Take profit must be finite and positive.")
    if direction == SignalDirection.BUY and take_profit <= entry:
        raise SLTPCalculationError("BUY take profit must be above entry.")
    if direction == SignalDirection.SELL and take_profit >= entry:
        raise SLTPCalculationError("SELL take profit must be below entry.")
    return StopLossTakeProfit(stop_loss=stop_loss, take_profit=take_profit)
