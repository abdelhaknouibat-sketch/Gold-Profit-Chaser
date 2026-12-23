from __future__ import annotations

import importlib
import math
import os
from datetime import datetime, timezone
from typing import Any

from gold_profit_chaser.domain.models import Source, Tick
from gold_profit_chaser.providers.validator import FeedValidator


class MT5Unavailable(RuntimeError):
    pass


def _ema(values: list[float], period: int) -> float | None:
    if len(values) < period:
        return None
    alpha = 2.0 / (period + 1.0)
    result = sum(values[:period]) / period
    for value in values[period:]:
        result = alpha * value + (1.0 - alpha) * result
    return result


def _rsi(values: list[float], period: int = 14) -> float | None:
    if len(values) <= period:
        return None
    changes = [values[i] - values[i - 1] for i in range(1, len(values))]
    gains = [max(change, 0.0) for change in changes[-period:]]
    losses = [max(-change, 0.0) for change in changes[-period:]]
    avg_gain, avg_loss = sum(gains) / period, sum(losses) / period
    if avg_loss == 0:
        return 100.0 if avg_gain > 0 else 50.0
    return 100.0 - (100.0 / (1.0 + avg_gain / avg_loss))


class MT5Monitor:
    """Read-only MT5 monitor. It does not place, modify, or close trades."""

    def __init__(self, bridge, state, symbol: str = "XAUUSD", timeframe: str = "M1") -> None:
        self.bridge = bridge
        self.state = state
        self.symbol = symbol
        self.timeframe = timeframe.upper()
        try:
            self.server_utc_offset_hours = float(
                os.environ.get("GPC_MT5_SERVER_UTC_OFFSET_HOURS", "0")
            )
        except ValueError as exc:
            raise ValueError("GPC_MT5_SERVER_UTC_OFFSET_HOURS must be numeric.") from exc
        if not math.isfinite(self.server_utc_offset_hours) or abs(self.server_utc_offset_hours) > 14:
            raise ValueError("GPC_MT5_SERVER_UTC_OFFSET_HOURS must be between -14 and 14.")
        self.mt5: Any = None
        self.broker: str | None = None
        self.server: str | None = None
        self._timeframe_code: Any = None
        # Use the supplied validator: three distinct, fresh ticks are required
        # before the dashboard marks the feed healthy.
        self.validator = FeedValidator(Source.LIVE, max_age=5.0, recovery_ticks=3, expected_symbol=self.symbol)

    def connect(self) -> None:
        try:
            self.mt5 = importlib.import_module("MetaTrader5")
        except ImportError as exc:
            raise MT5Unavailable(
                "MetaTrader5 Python package is not installed. Install it on Windows with: py -m pip install MetaTrader5"
            ) from exc
        terminal_path = os.environ.get("GPC_MT5_TERMINAL_PATH", "").strip()
        initialized = self.mt5.initialize(path=terminal_path) if terminal_path else self.mt5.initialize()
        if not initialized:
            raise MT5Unavailable("MT5 initialize failed: %s" % (self.mt5.last_error(),))
        terminal = self.mt5.terminal_info()
        account = self.mt5.account_info()
        if terminal is not None and not getattr(terminal, "connected", True):
            raise MT5Unavailable("MetaTrader 5 terminal is open but not connected to a broker.")
        if account is None:
            raise MT5Unavailable("MT5 terminal is running but no trading account is logged in.")
        self.broker = getattr(account, "company", None)
        self.server = getattr(account, "server", None)
        if not self.mt5.symbol_select(self.symbol, True):
            raise MT5Unavailable("Could not select symbol %s: %s" % (self.symbol, self.mt5.last_error()))
        self._timeframe_code = getattr(self.mt5, "TIMEFRAME_M5" if self.timeframe == "M5" else "TIMEFRAME_M1")
        self.state.update(
            mt5_connected=True, broker=self.broker, server=self.server,
            symbol=self.symbol, timeframe=self.timeframe, strategy_available=False,
            mode="MT5 live observer (strategy engine not connected)",
            last_error=None,
        )
        self.state.log("INFO", "Connected to MetaTrader 5 (%s / %s); read-only market monitoring enabled." % (self.broker or "Broker", self.server or "Server"))

    def read_snapshot(self) -> dict[str, Any]:
        tick = self.mt5.symbol_info_tick(self.symbol)
        if tick is None:
            raise MT5Unavailable("No tick available for %s: %s" % (self.symbol, self.mt5.last_error()))
        bid, ask = float(tick.bid), float(tick.ask)
        if not (math.isfinite(bid) and math.isfinite(ask) and bid > 0 and ask >= bid):
            raise MT5Unavailable("MT5 returned an invalid bid/ask for %s." % self.symbol)
        stamp_value = getattr(tick, "time_msc", 0)
        stamp_value = stamp_value / 1000.0 if stamp_value else float(tick.time)
        # MT5 supplies broker-server epoch timestamps; convert them to UTC.
        stamp_value -= self.server_utc_offset_hours * 3600.0
        tick_time = datetime.fromtimestamp(stamp_value, timezone.utc)
        now = datetime.now(timezone.utc)
        age = (now - tick_time).total_seconds()
        event = Tick(self.symbol, tick_time, bid, ask, Source.LIVE)
        rejection = self.validator.accept_tick(event, now)
        healthy = self.validator.check(now)
        available = healthy and -1.0 <= age <= 5.0
        if rejection:
            self.state.log("WARNING", "MT5 tick rejected by feed validator: %s" % rejection)

        rates = self.mt5.copy_rates_from_pos(self.symbol, self._timeframe_code, 0, 120)
        if rates is None or len(rates) < 2:
            raise MT5Unavailable("MT5 returned insufficient %s candle history." % self.timeframe)
        closes = [float(row["close"]) for row in rates]
        ema20, ema50, rsi14 = _ema(closes, 20), _ema(closes, 50), _rsi(closes, 14)
        if ema20 is None or ema50 is None:
            trend = "Insufficient history"
        elif ema20 > ema50 * 1.0002:
            trend = "Bullish"
        elif ema20 < ema50 * 0.9998:
            trend = "Bearish"
        else:
            trend = "Sideways"
        indicators = {
            "EMA20": round(ema20, 3) if ema20 is not None else None,
            "EMA50": round(ema50, 3) if ema50 is not None else None,
            "RSI14": round(rsi14, 2) if rsi14 is not None else None,
            "Spread": round(ask - bid, 3),
        }
        return {
            "bid": bid, "ask": ask, "price": (bid + ask) / 2.0,
            "timestamp": tick_time.isoformat(timespec="seconds"),
            "available": available, "trend": trend, "indicators": indicators,
        }

    def close(self) -> None:
        if self.mt5 is not None:
            try:
                self.mt5.shutdown()
            except Exception:
                pass
            self.mt5 = None
