"""Read-only loader for completed historical GOLD M1 candles."""

from __future__ import annotations

from datetime import datetime, timezone

import importlib

from ..domain.models import Candle, Source, Timeframe


class HistoricalMT5Loader:
    """Fetch historical GOLD M1 candles without executing trades."""

    def __init__(self, symbol: str = "GOLD", batch_size: int = 10000) -> None:
        if symbol != "GOLD":
            raise ValueError("Historical loader is locked to GOLD.")
        if not 1 <= batch_size <= 20000:
            raise ValueError("batch_size must be between 1 and 20000.")

        self.symbol = symbol
        self.batch_size = batch_size
        self.mt5 = None
        self._connected = False

    def connect(self) -> None:
        if self._connected:
            return

        self.mt5 = importlib.import_module("MetaTrader5")

        if not self.mt5.initialize():
            error = self.mt5.last_error()
            self.mt5 = None
            raise RuntimeError(f"MT5 initialization failed: {error}")

        info = self.mt5.symbol_info(self.symbol)
        if info is None:
            self.mt5.shutdown()
            self.mt5 = None
            raise RuntimeError("Exact GOLD symbol is unavailable.")

        if not info.visible and not self.mt5.symbol_select(self.symbol, True):
            error = self.mt5.last_error()
            self.mt5.shutdown()
            self.mt5 = None
            raise RuntimeError(f"Could not select GOLD: {error}")

        self._connected = True

    def load(self, count: int = 20000) -> tuple[Candle, ...]:
        if count < 1:
            raise ValueError("count must be positive.")

        self.connect()
        candles: list[Candle] = []
        start_pos = 1  # Exclude the currently forming M1 candle.

        while len(candles) < count:
            requested = min(self.batch_size, count - len(candles))
            rates = self.mt5.copy_rates_from_pos(
                self.symbol,
                self.mt5.TIMEFRAME_M1,
                start_pos,
                requested,
            )

            if rates is None:
                raise RuntimeError(
                    f"MT5 historical request failed at position {start_pos}: "
                    f"{self.mt5.last_error()}"
                )

            if len(rates) == 0:
                break

            for rate in rates:
                stamp = datetime.fromtimestamp(
                    int(rate["time"]), tz=timezone.utc
                )
                candles.append(
                    Candle(
                        symbol=self.symbol,
                        timeframe=Timeframe.M1,
                        open_time=stamp,
                        open=float(rate["open"]),
                        high=float(rate["high"]),
                        low=float(rate["low"]),
                        close=float(rate["close"]),
                        source=Source.HISTORICAL,
                        tick_volume=int(rate["tick_volume"]),
                        real_volume=int(rate["real_volume"]),
                        spread=int(rate["spread"]),
                        source_m1_count=1,
                        expected_m1_count=1,
                    )
                )

            start_pos += len(rates)

            if len(rates) < requested:
                break

        unique = {c.open_time: c for c in candles}
        result = tuple(unique[key] for key in sorted(unique))

        if not result:
            raise RuntimeError("MT5 returned no historical GOLD M1 candles.")

        if any(c.source is not Source.HISTORICAL for c in result):
            raise RuntimeError("Historical source integrity check failed.")

        return result

    def close(self) -> None:
        if self._connected and self.mt5 is not None:
            self.mt5.shutdown()

        self._connected = False
        self.mt5 = None

    def __enter__(self) -> "HistoricalMT5Loader":
        self.connect()
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        self.close()
