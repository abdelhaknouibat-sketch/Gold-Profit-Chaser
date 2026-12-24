"""Validated runtime configuration for Gold Profit Chaser.

Reads values from environment variables and an optional local `.env` file
without requiring third-party dotenv packages. Keeps the instrument strictly
locked to GOLD and never silently substitutes another symbol.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
import os
from pathlib import Path
from typing import Optional

LOCKED_SYMBOL = "GOLD"


def load_dotenv_file(env_path: Path) -> dict[str, str]:
    """Parse a simple KEY=VALUE .env file without overwriting existing env vars."""
    loaded: dict[str, str] = {}
    if not env_path.is_file():
        return loaded
    for raw_line in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        if not key:
            continue
        loaded[key] = value
        os.environ.setdefault(key, value)
    return loaded


def _env_int(name: str, default: int, *, min_value: Optional[int] = None, max_value: Optional[int] = None) -> int:
    raw = os.environ.get(name)
    val = default if raw is None or raw.strip() == "" else int(raw.strip())
    if min_value is not None and val < min_value:
        raise ValueError(f"{name} must be >= {min_value} (got {val}).")
    if max_value is not None and val > max_value:
        raise ValueError(f"{name} must be <= {max_value} (got {val}).")
    return val


def _env_float(name: str, default: float, *, min_value: Optional[float] = None, max_value: Optional[float] = None) -> float:
    raw = os.environ.get(name)
    val = default if raw is None or raw.strip() == "" else float(raw.strip())
    if not math.isfinite(val):
        raise ValueError(f"{name} must be a finite number (got {raw!r}).")
    if min_value is not None and val < min_value:
        raise ValueError(f"{name} must be >= {min_value} (got {val}).")
    if max_value is not None and val > max_value:
        raise ValueError(f"{name} must be <= {max_value} (got {val}).")
    return val


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    lowered = raw.strip().lower()
    if lowered in {"1", "true", "yes", "on"}:
        return True
    if lowered in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"{name} must be a boolean value (got {raw!r}).")


@dataclass(frozen=True)
class GPCConfig:
    """Immutable validated configuration for the real GPC strategy engine."""

    # Instrument (strictly GOLD only)
    symbol: str = LOCKED_SYMBOL

    # Paths
    root_dir: Path = Path(".")
    runtime_dir: Path = Path("runtime")
    db_path: Path = Path("runtime/gpc_state.db")

    # Dashboard
    dashboard_host: str = "127.0.0.1"
    dashboard_port: int = 8765

    # MT5 connection & broker clock
    mt5_terminal_path: Optional[str] = None
    mt5_server_utc_offset_hours: Optional[float] = None  # None = auto-verify from broker clock vs UTC
    mt5_m1_fetch_count: int = 20000
    mt5_connect_retries: int = 5
    mt5_reconnect_base_seconds: float = 2.0
    mt5_reconnect_max_seconds: float = 30.0
    mt5_max_clock_drift_seconds: float = 180.0

    # Evaluation & reassessment cadence
    evaluation_interval_seconds: int = 120   # 2 minutes
    reassessment_interval_seconds: int = 600 # 10 minutes
    reassessment_max_age_seconds: int = 7200 # stop reassessing after 2h unless invalidated earlier

    # Data validation & completeness
    max_m1_age_seconds: float = 300.0        # latest completed M1 candle must be <= 5 min old
    max_tick_age_seconds: float = 60.0       # live tick freshness window
    max_future_skew_seconds: float = 10.0    # allow tiny local clock skew only
    min_m1_per_m15_warmup: int = 12          # tolerate occasional empty broker minutes in history
    min_m1_per_m15_confirmation: int = 15    # strict completeness for recent confirmation M15 candles
    min_m1_per_h1_warmup: int = 45
    min_m1_per_h1_confirmation: int = 50
    min_h1_candles: int = 220                # >= 200 required for H1 EMA 200 warmup
    min_m15_candles: int = 60                # >= 40 required for EMA20, RSI14, ATR14, swing lookback

    # Strategy parameters (faithful to specified rules)
    h1_ema_fast: int = 50
    h1_ema_slow: int = 200
    m15_ema_period: int = 20
    m15_rsi_period: int = 14
    m15_atr_period: int = 14
    pullback_lookback_candles: int = 6       # completed M15 candles prior to confirmation bar
    swing_lookback_candles: int = 24         # prior completed M15 candles for swing high/low structure
    swing_pivot_bars: int = 2                # fractal confirmation bars on each side
    ema20_pullback_tolerance_atr: float = 0.35
    rsi_buy_min: float = 50.0
    rsi_buy_max: float = 72.0
    rsi_sell_min: float = 28.0
    rsi_sell_max: float = 50.0
    atr_min_price: float = 0.50              # minimum GOLD M15 ATR ($0.50) to avoid dead market
    atr_max_price: float = 35.0              # maximum GOLD M15 ATR ($35.00) to avoid abnormal spikes
    max_spread_points: float = 60.0          # e.g. $0.60 on 2-digit GOLD (point=0.01)
    max_spread_to_atr_ratio: float = 0.35    # spread must not consume >35% of M15 ATR

    # Telegram
    require_telegram_on_start: bool = False
    notify_reassessments: bool = True
    telegram_timeout_seconds: float = 10.0
    telegram_max_retries: int = 3
    telegram_retry_base_seconds: float = 1.0

    # Risk/reward parameters
    sl_atr_buffer_multiplier: float = 0.2
    risk_reward_ratio: float = 2.0

    def validate(self) -> None:
        """Fail fast on invalid or unsafe configuration."""
        if self.symbol != LOCKED_SYMBOL:
            raise ValueError(
                f"Instrument is locked to {LOCKED_SYMBOL} only. Refusing symbol={self.symbol!r}."
            )
        if self.dashboard_host not in {"127.0.0.1", "localhost"}:
            raise ValueError("For safety, dashboard must bind to 127.0.0.1 or localhost only.")
        if self.h1_ema_fast >= self.h1_ema_slow:
            raise ValueError("h1_ema_fast must be strictly smaller than h1_ema_slow.")
        if self.min_h1_candles < self.h1_ema_slow:
            raise ValueError(f"min_h1_candles ({self.min_h1_candles}) must be >= h1_ema_slow ({self.h1_ema_slow}).")
        if self.min_m15_candles < max(self.m15_ema_period, self.m15_rsi_period, self.m15_atr_period) + self.swing_lookback_candles:
            raise ValueError("min_m15_candles is too small for indicator warmup and swing lookback.")
        if self.min_m1_per_m15_confirmation < 1 or self.min_m1_per_m15_confirmation > 15:
            raise ValueError("min_m1_per_m15_confirmation must be between 1 and 15.")
        if self.min_m1_per_h1_confirmation < 1 or self.min_m1_per_h1_confirmation > 60:
            raise ValueError("min_m1_per_h1_confirmation must be between 1 and 60.")
        if self.atr_min_price <= 0 or self.atr_max_price <= self.atr_min_price:
            raise ValueError("ATR bounds must satisfy 0 < atr_min_price < atr_max_price.")
        if not math.isfinite(self.sl_atr_buffer_multiplier) or not 0 < self.sl_atr_buffer_multiplier <= 5.0:
            raise ValueError("sl_atr_buffer_multiplier must be finite and between 0 and 5.")
        if not math.isfinite(self.risk_reward_ratio) or not 0 < self.risk_reward_ratio <= 10.0:
            raise ValueError("risk_reward_ratio must be finite and between 0 and 10.")
        if self.evaluation_interval_seconds < 1:
            raise ValueError("evaluation_interval_seconds must be >= 1.")
        if self.reassessment_interval_seconds < 1:
            raise ValueError("reassessment_interval_seconds must be >= 1.")
        if self.mt5_server_utc_offset_hours is not None and abs(self.mt5_server_utc_offset_hours) > 14:
            raise ValueError("mt5_server_utc_offset_hours must be between -14 and 14.")
        if not (0.0 <= self.rsi_sell_min < self.rsi_sell_max <= 100.0):
            raise ValueError("Invalid SELL RSI bounds.")
        if not (0.0 <= self.rsi_buy_min < self.rsi_buy_max <= 100.0):
            raise ValueError("Invalid BUY RSI bounds.")

    @classmethod
    def from_env(cls, root_dir: Path, *, load_dotenv: bool = True) -> "GPCConfig":
        root = Path(root_dir).resolve()
        if load_dotenv:
            load_dotenv_file(root / ".env")
        runtime_dir = root / "runtime"
        symbol = os.environ.get("GPC_SYMBOL", LOCKED_SYMBOL).strip().upper()
        if not symbol:
            symbol = LOCKED_SYMBOL

        offset_raw = os.environ.get("GPC_MT5_SERVER_UTC_OFFSET_HOURS", "").strip()
        if offset_raw == "" or offset_raw.lower() == "auto":
            offset_hours: Optional[float] = None
        else:
            offset_hours = float(offset_raw)
            if not math.isfinite(offset_hours) or abs(offset_hours) > 14:
                raise ValueError("GPC_MT5_SERVER_UTC_OFFSET_HOURS must be finite and between -14 and 14 (or 'auto').")

        terminal_path = os.environ.get("GPC_MT5_TERMINAL_PATH", "").strip() or None
        db_override = os.environ.get("GPC_DB_PATH", "").strip()
        db_path = Path(db_override).expanduser() if db_override else runtime_dir / "gpc_state.db"

        cfg = cls(
            symbol=symbol,
            root_dir=root,
            runtime_dir=runtime_dir,
            db_path=db_path,
            dashboard_host=os.environ.get("GPC_DASHBOARD_HOST", "127.0.0.1").strip() or "127.0.0.1",
            dashboard_port=_env_int("GPC_DASHBOARD_PORT", 8765, min_value=1, max_value=65535),
            mt5_terminal_path=terminal_path,
            mt5_server_utc_offset_hours=offset_hours,
            mt5_m1_fetch_count=_env_int("GPC_MT5_M1_FETCH_COUNT", 20000, min_value=500, max_value=100000),
            mt5_connect_retries=_env_int("GPC_MT5_CONNECT_RETRIES", 5, min_value=1, max_value=20),
            mt5_reconnect_base_seconds=_env_float("GPC_MT5_RECONNECT_BASE_SECONDS", 2.0, min_value=0.1, max_value=60.0),
            mt5_reconnect_max_seconds=_env_float("GPC_MT5_RECONNECT_MAX_SECONDS", 30.0, min_value=1.0, max_value=300.0),
            evaluation_interval_seconds=_env_int("GPC_EVALUATION_INTERVAL_SECONDS", 120, min_value=10, max_value=3600),
            reassessment_interval_seconds=_env_int("GPC_REASSESSMENT_INTERVAL_SECONDS", 600, min_value=30, max_value=7200),
            reassessment_max_age_seconds=_env_int("GPC_REASSESSMENT_MAX_AGE_SECONDS", 7200, min_value=600, max_value=86400),
            max_m1_age_seconds=_env_float("GPC_MAX_M1_AGE_SECONDS", 300.0, min_value=60.0, max_value=3600.0),
            max_tick_age_seconds=_env_float("GPC_MAX_TICK_AGE_SECONDS", 60.0, min_value=5.0, max_value=600.0),
            max_future_skew_seconds=_env_float("GPC_MAX_FUTURE_SKEW_SECONDS", 10.0, min_value=0.0, max_value=60.0),
            min_m1_per_m15_warmup=_env_int("GPC_MIN_M1_PER_M15_WARMUP", 12, min_value=1, max_value=15),
            min_m1_per_m15_confirmation=_env_int("GPC_MIN_M1_PER_M15_CONFIRMATION", 15, min_value=1, max_value=15),
            min_m1_per_h1_warmup=_env_int("GPC_MIN_M1_PER_H1_WARMUP", 45, min_value=1, max_value=60),
            min_m1_per_h1_confirmation=_env_int("GPC_MIN_M1_PER_H1_CONFIRMATION", 50, min_value=1, max_value=60),
            min_h1_candles=_env_int("GPC_MIN_H1_CANDLES", 220, min_value=200, max_value=2000),
            min_m15_candles=_env_int("GPC_MIN_M15_CANDLES", 60, min_value=45, max_value=2000),
            pullback_lookback_candles=_env_int("GPC_PULLBACK_LOOKBACK_CANDLES", 6, min_value=2, max_value=20),
            swing_lookback_candles=_env_int("GPC_SWING_LOOKBACK_CANDLES", 24, min_value=8, max_value=100),
            swing_pivot_bars=_env_int("GPC_SWING_PIVOT_BARS", 2, min_value=1, max_value=5),
            ema20_pullback_tolerance_atr=_env_float("GPC_EMA20_PULLBACK_TOLERANCE_ATR", 0.35, min_value=0.0, max_value=2.0),
            rsi_buy_min=_env_float("GPC_RSI_BUY_MIN", 50.0, min_value=1.0, max_value=95.0),
            rsi_buy_max=_env_float("GPC_RSI_BUY_MAX", 72.0, min_value=5.0, max_value=99.0),
            rsi_sell_min=_env_float("GPC_RSI_SELL_MIN", 28.0, min_value=1.0, max_value=95.0),
            rsi_sell_max=_env_float("GPC_RSI_SELL_MAX", 50.0, min_value=5.0, max_value=99.0),
            atr_min_price=_env_float("GPC_ATR_MIN_PRICE", 0.50, min_value=0.01, max_value=100.0),
            atr_max_price=_env_float("GPC_ATR_MAX_PRICE", 35.0, min_value=1.0, max_value=500.0),
            max_spread_points=_env_float("GPC_MAX_SPREAD_POINTS", 60.0, min_value=1.0, max_value=500.0),
            max_spread_to_atr_ratio=_env_float("GPC_MAX_SPREAD_TO_ATR_RATIO", 0.35, min_value=0.01, max_value=2.0),
            sl_atr_buffer_multiplier=_env_float("GPC_SL_ATR_BUFFER_MULTIPLIER", 0.2, min_value=0.0, max_value=5.0),
            risk_reward_ratio=_env_float("GPC_RISK_REWARD_RATIO", 2.0, min_value=0.0, max_value=10.0),
            require_telegram_on_start=_env_bool("GPC_REQUIRE_TELEGRAM_ON_START", False),
            notify_reassessments=_env_bool("GPC_NOTIFY_REASSESSMENTS", True),
            telegram_timeout_seconds=_env_float("GPC_TELEGRAM_TIMEOUT_SECONDS", 10.0, min_value=1.0, max_value=60.0),
            telegram_max_retries=_env_int("GPC_TELEGRAM_MAX_RETRIES", 3, min_value=1, max_value=10),
            telegram_retry_base_seconds=_env_float("GPC_TELEGRAM_RETRY_BASE_SECONDS", 1.0, min_value=0.1, max_value=30.0),
        )
        cfg.validate()
        return cfg
