"""Read-only MetaTrader 5 provider strictly enforcing XAUUSD and M1 data only.

- Lazy-imports `MetaTrader5` so unit tests and dashboard checks run on Linux
  without the Windows MT5 library.
- Reads M1 candles ONLY (`TIMEFRAME_M1`). Never requests M15 or H1 from MT5.
- Never substitutes another symbol if XAUUSD is unavailable.
- Never calls any trade-execution or order-management function.
- Verifies broker UTC offset and normalizes all candle/tick timestamps to UTC.
"""

from __future__ import annotations

from datetime import datetime, timezone
import importlib
import logging
import math
from typing import Any, Optional, Protocol, Tuple

from ..config import GPCConfig, LOCKED_SYMBOL
from ..domain.models import Candle, MarketSnapshot, Source, Timeframe, utc_now
from .validator import estimate_broker_utc_offset

log = logging.getLogger(__name__)


class MT5Error(RuntimeError):
    """Base error for MetaTrader 5 connection or data issues."""


class MT5UnavailableError(MT5Error):
    """Raised when the MetaTrader5 package or terminal cannot be initialized."""


class MT5DisconnectedError(MT5Error):
    """Raised when an established MT5 session drops or loses broker connectivity."""


class SymbolUnavailableError(MT5Error):
    """Raised when exact instrument XAUUSD is unavailable on the MT5 broker."""


class MarketDataBackend(Protocol):
    """Minimal read-only market-data contract used by GoldProfitChaserEngine."""

    connected: bool
    broker: Optional[str]
    server: Optional[str]

    def connect(self) -> None: ...
    def is_connected(self) -> bool: ...
    def fetch_m1_candles(self, count: int) -> Tuple[tuple[Candle, ...], int, Optional[str]]: ...
    def fetch_market_snapshot(self) -> MarketSnapshot: ...
    def close(self) -> None: ...


def _extract_field(row: Any, key: str, default: Any = 0) -> Any:
    """Read a field safely from either numpy void/structured array rows or dicts."""
    if isinstance(row, dict):
        return row.get(key, default)
    try:
        return row[key]
    except Exception:
        return getattr(row, key, default)


class MT5MarketDataProvider:
    """Production read-only MetaTrader 5 provider for XAUUSD M1 candles."""

    def __init__(self, config: GPCConfig) -> None:
        if config.symbol != LOCKED_SYMBOL:
            raise ValueError(f"MT5MarketDataProvider only allows {LOCKED_SYMBOL}, got {config.symbol!r}.")
        self.config = config
        self.symbol = LOCKED_SYMBOL
        self.mt5: Any = None
        self.connected: bool = False
        self.broker: Optional[str] = None
        self.server: Optional[str] = None
        self.digits: int = 2
        self.point: float = 0.01
        self._last_offset_seconds: int = (
            int(round(config.mt5_server_utc_offset_hours * 3600))
            if config.mt5_server_utc_offset_hours is not None
            else 0
        )
        self._last_offset_source: str = (
            "configured" if config.mt5_server_utc_offset_hours is not None else "unverified"
        )
        self._last_offset_warning: Optional[str] = None

    def connect(self) -> None:
        """Initialize MT5 terminal, verify account & broker connection, lock XAUUSD."""
        self.close()
        try:
            self.mt5 = importlib.import_module("MetaTrader5")
        except ImportError as exc:
            raise MT5UnavailableError(
                "MetaTrader5 Python package is not installed in this environment. "
                "On Windows, run setup_windows.bat (uses .venv\\Scripts\\python.exe -m pip install MetaTrader5)."
            ) from exc

        terminal_path = self.config.mt5_terminal_path
        initialized = self.mt5.initialize(path=terminal_path) if terminal_path else self.mt5.initialize()
        if not initialized:
            err = self.mt5.last_error()
            self.mt5 = None
            raise MT5UnavailableError(
                f"MT5 initialize() failed: {err}. Open MetaTrader 5 and verify it is logged in."
            )

        terminal = self.mt5.terminal_info()
        if terminal is None:
            err = self.mt5.last_error()
            self.close()
            raise MT5DisconnectedError(f"MT5 terminal_info() returned None: {err}.")
        if not getattr(terminal, "connected", False):
            self.close()
            raise MT5DisconnectedError(
                "MetaTrader 5 terminal is open but disconnected from the broker server."
            )

        account = self.mt5.account_info()
        if account is None:
            self.close()
            raise MT5DisconnectedError(
                "MetaTrader 5 terminal is running but no broker account is logged in."
            )

        # Strictly require exact XAUUSD — NEVER substitute XAUUSDm, GOLD, etc.
        symbol_info = self.mt5.symbol_info(self.symbol)
        if symbol_info is None:
            err = self.mt5.last_error()
            self.close()
            raise SymbolUnavailableError(
                f"Exact symbol '{self.symbol}' is unavailable on broker "
                f"'{getattr(account, 'company', 'Unknown')}' (last_error={err}). "
                "GPC refuses to silently substitute another instrument."
            )
        if getattr(symbol_info, "name", self.symbol) != self.symbol:
            actual = getattr(symbol_info, "name", "")
            self.close()
            raise SymbolUnavailableError(
                f"Broker returned mismatched symbol '{actual}' instead of '{self.symbol}'."
            )
        if not self.mt5.symbol_select(self.symbol, True):
            err = self.mt5.last_error()
            self.close()
            raise SymbolUnavailableError(
                f"Could not select '{self.symbol}' in MT5 Market Watch: {err}."
            )

        digits = int(getattr(symbol_info, "digits", 2) or 2)
        point = float(getattr(symbol_info, "point", 0.01) or (10 ** -digits))
        if not math.isfinite(point) or point <= 0:
            point = 10 ** -digits

        self.digits = digits
        self.point = point
        self.broker = getattr(account, "company", None)
        self.server = getattr(account, "server", None)
        self.connected = True
        log.info(
            "Connected to MT5 (broker=%s, server=%s, symbol=%s, digits=%d, point=%s)",
            self.broker, self.server, self.symbol, self.digits, self.point,
        )

    def is_connected(self) -> bool:
        """Check whether MT5 terminal and broker link are actively connected."""
        if not self.connected or self.mt5 is None:
            return False
        try:
            terminal = self.mt5.terminal_info()
            account = self.mt5.account_info()
            if terminal is None or account is None:
                self.connected = False
                return False
            if not getattr(terminal, "connected", False):
                self.connected = False
                return False
            return True
        except Exception:
            self.connected = False
            return False

    def _refresh_broker_offset(self, raw_server_epoch: float, now_utc: datetime) -> Tuple[int, str, Optional[str]]:
        offset_seconds, source, warning = estimate_broker_utc_offset(
            raw_server_epoch,
            now_utc,
            configured_offset_hours=self.config.mt5_server_utc_offset_hours,
            max_drift_seconds=self.config.mt5_max_clock_drift_seconds,
        )
        self._last_offset_seconds = offset_seconds
        self._last_offset_source = source
        self._last_offset_warning = warning
        if warning:
            log.warning("Broker clock diagnostic: %s", warning)
        return offset_seconds, source, warning

    def fetch_market_snapshot(self) -> MarketSnapshot:
        """Fetch live XAUUSD bid/ask/spread quote normalized to UTC."""
        if not self.is_connected():
            raise MT5DisconnectedError("MT5 is not connected.")

        tick = self.mt5.symbol_info_tick(self.symbol)
        if tick is None:
            err = self.mt5.last_error()
            if not self.is_connected():
                raise MT5DisconnectedError(f"MT5 disconnected while reading tick: {err}")
            raise MT5Error(f"No live tick returned for {self.symbol}: {err}")

        bid = float(getattr(tick, "bid", 0.0))
        ask = float(getattr(tick, "ask", 0.0))
        if not (math.isfinite(bid) and math.isfinite(ask) and bid > 0 and ask >= bid):
            raise MT5Error(f"Invalid bid/ask from MT5 for {self.symbol}: bid={bid!r}, ask={ask!r}")

        now_utc = utc_now()
        time_msc = getattr(tick, "time_msc", 0)
        raw_epoch = (float(time_msc) / 1000.0) if time_msc else float(getattr(tick, "time", 0.0))
        if not math.isfinite(raw_epoch) or raw_epoch <= 0:
            raise MT5Error(f"Invalid tick timestamp from MT5 for {self.symbol}: {raw_epoch!r}")

        offset_seconds, offset_source, offset_warning = self._refresh_broker_offset(raw_epoch, now_utc)
        server_raw = datetime.fromtimestamp(raw_epoch, tz=timezone.utc).replace(tzinfo=None)
        tick_utc = datetime.fromtimestamp(raw_epoch - offset_seconds, tz=timezone.utc)
        tick_age = max(0.0, (now_utc - tick_utc).total_seconds())

        return MarketSnapshot(
            symbol=self.symbol,
            bid=bid,
            ask=ask,
            point=self.point,
            digits=self.digits,
            tick_time_utc=tick_utc,
            server_time_raw=server_raw,
            broker_offset_seconds=offset_seconds,
            broker=self.broker,
            server=self.server,
            offset_source=offset_source,
            offset_warning=offset_warning,
            tick_age_seconds=tick_age,
        )

    def fetch_m1_candles(self, count: int) -> Tuple[tuple[Candle, ...], int, Optional[str]]:
        """Fetch M1 candles ONLY from MT5 and normalize timestamps to UTC.

        Returns:
            (candles, broker_offset_seconds, offset_warning)
        """
        if not self.is_connected():
            raise MT5DisconnectedError("MT5 is not connected.")

        timeframe_m1 = getattr(self.mt5, "TIMEFRAME_M1", None)
        if timeframe_m1 is None:
            raise MT5Error("MetaTrader5 module does not expose TIMEFRAME_M1.")

        rates = self.mt5.copy_rates_from_pos(self.symbol, timeframe_m1, 0, int(count))
        if rates is None or len(rates) == 0:
            err = self.mt5.last_error()
            if not self.is_connected():
                raise MT5DisconnectedError(f"MT5 disconnected while reading M1 rates: {err}")
            raise MT5Error(f"MT5 returned no M1 candles for {self.symbol}: {err}")

        # Refresh offset from live tick if available; fallback to last known offset.
        offset_seconds = self._last_offset_seconds
        offset_warning = self._last_offset_warning
        tick = self.mt5.symbol_info_tick(self.symbol)
        if tick is not None:
            time_msc = getattr(tick, "time_msc", 0)
            raw_tick = (float(time_msc) / 1000.0) if time_msc else float(getattr(tick, "time", 0.0))
            if math.isfinite(raw_tick) and raw_tick > 0:
                offset_seconds, _, offset_warning = self._refresh_broker_offset(raw_tick, utc_now())

        candles: list[Candle] = []
        for row in rates:
            raw_time = float(_extract_field(row, "time", 0))
            utc_time = datetime.fromtimestamp(raw_time - offset_seconds, tz=timezone.utc)
            candles.append(
                Candle(
                    symbol=self.symbol,
                    timeframe=Timeframe.M1,
                    open_time=utc_time,
                    open=float(_extract_field(row, "open", 0.0)),
                    high=float(_extract_field(row, "high", 0.0)),
                    low=float(_extract_field(row, "low", 0.0)),
                    close=float(_extract_field(row, "close", 0.0)),
                    source=Source.LIVE,
                    tick_volume=int(_extract_field(row, "tick_volume", 0) or 0),
                    real_volume=int(_extract_field(row, "real_volume", 0) or 0),
                    spread=int(_extract_field(row, "spread", 0) or 0),
                    source_m1_count=1,
                    expected_m1_count=1,
                )
            )
        return tuple(candles), offset_seconds, offset_warning

    def close(self) -> None:
        """Cleanly shut down MT5 terminal binding."""
        mt5 = self.mt5
        self.mt5 = None
        self.connected = False
        if mt5 is not None:
            try:
                mt5.shutdown()
            except Exception:
                pass
