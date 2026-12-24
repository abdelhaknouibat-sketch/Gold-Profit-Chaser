"""Domain models for Gold Profit Chaser.

Preserves existing Source, Timeframe, Tick, Candle, and ExitSettings types
while adding strategy, validation, persistence, and telemetry models.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Mapping, Optional


def utc_now() -> datetime:
    """Return current timezone-aware UTC datetime."""
    return datetime.now(timezone.utc)


def ensure_utc(dt: datetime) -> datetime:
    """Normalize a datetime to timezone-aware UTC."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def iso_utc(dt: Optional[datetime]) -> Optional[str]:
    """Serialize a datetime to ISO-8601 UTC string."""
    if dt is None:
        return None
    return ensure_utc(dt).isoformat(timespec="seconds").replace("+00:00", "Z")


class Source(Enum):
    MOCK = "MOCK"
    LIVE = "LIVE"
    HISTORICAL = "HISTORICAL"


class Timeframe(Enum):
    M1 = 60
    M5 = 300
    M15 = 900
    H1 = 3600


@dataclass(frozen=True)
class Tick:
    symbol: str
    time: datetime  # timezone-aware
    bid: float
    ask: float
    source: Source


@dataclass(frozen=True)
class Candle:
    symbol: str
    timeframe: Timeframe
    open_time: datetime
    open: float
    high: float
    low: float
    close: float
    source: Source
    tick_volume: int = 0
    real_volume: int = 0
    spread: int = 0
    source_m1_count: int = 1
    expected_m1_count: int = 1

    @property
    def is_bullish(self) -> bool:
        return self.close > self.open

    @property
    def is_bearish(self) -> bool:
        return self.close < self.open

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "timeframe": self.timeframe.name,
            "open_time": iso_utc(self.open_time),
            "open": round(self.open, 5),
            "high": round(self.high, 5),
            "low": round(self.low, 5),
            "close": round(self.close, 5),
            "tick_volume": self.tick_volume,
            "real_volume": self.real_volume,
            "spread": self.spread,
            "source_m1_count": self.source_m1_count,
            "expected_m1_count": self.expected_m1_count,
        }


@dataclass(frozen=True)
class ExitSettings:
    """Values as supplied. Units and behaviour are NOT yet verified."""

    stop_loss: Optional[float]
    take_profit: Optional[float]
    trailing: Mapping[str, object] = field(default_factory=dict)
    source: Source = Source.MOCK
    semantics_verified: bool = False


class EngineState(str, Enum):
    """Explicit lifecycle states required on the GPC dashboard."""

    INITIALIZING = "Initializing"
    CONNECTING = "Connecting"
    RUNNING = "Running"
    PAUSED = "Paused"
    STOPPING = "Stopping"
    STOPPED = "Stopped"
    ERROR = "Error"


class SignalDirection(str, Enum):
    BUY = "BUY"
    SELL = "SELL"


class DeliveryStatus(str, Enum):
    PENDING = "PENDING"
    SENT = "SENT"
    FAILED = "FAILED"
    DELIVERY_UNKNOWN = "DELIVERY_UNKNOWN"
    SKIPPED_NOT_CONFIGURED = "SKIPPED_NOT_CONFIGURED"
    DUPLICATE_BLOCKED = "DUPLICATE_BLOCKED"
    RATE_LIMITED = "RATE_LIMITED"


class ReassessmentStatus(str, Enum):
    STILL_VALID = "STILL_VALID"
    WEAKENING = "WEAKENING"
    INVALIDATED = "INVALIDATED"
    ERROR = "ERROR"


class EvaluationStatus(str, Enum):
    SIGNAL_EMITTED = "SIGNAL_EMITTED"
    SIGNAL_DELIVERY_FAILED = "SIGNAL_DELIVERY_FAILED"
    RATE_LIMITED = "RATE_LIMITED"
    DUPLICATE_SIGNAL = "DUPLICATE_SIGNAL"
    NO_SIGNAL = "NO_SIGNAL"
    INVALID_DATA = "INVALID_DATA"
    ENGINE_ERROR = "ENGINE_ERROR"


@dataclass(frozen=True)
class MarketSnapshot:
    """Live GOLD tick quote and broker clock diagnostics from MT5."""

    symbol: str
    bid: float
    ask: float
    point: float
    digits: int
    tick_time_utc: datetime
    server_time_raw: datetime
    broker_offset_seconds: int
    broker: Optional[str] = None
    server: Optional[str] = None
    offset_source: str = "configured"
    offset_warning: Optional[str] = None
    tick_age_seconds: Optional[float] = None

    @property
    def mid(self) -> float:
        return (self.bid + self.ask) / 2.0

    @property
    def spread_price(self) -> float:
        return max(0.0, self.ask - self.bid)

    @property
    def spread_points(self) -> float:
        if self.point <= 0:
            return 0.0
        return self.spread_price / self.point

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "bid": round(self.bid, self.digits),
            "ask": round(self.ask, self.digits),
            "mid": round(self.mid, self.digits),
            "point": self.point,
            "digits": self.digits,
            "spread_price": round(self.spread_price, self.digits),
            "spread_points": round(self.spread_points, 2),
            "tick_time_utc": iso_utc(self.tick_time_utc),
            "server_time_raw": self.server_time_raw.isoformat(timespec="seconds"),
            "broker_offset_seconds": self.broker_offset_seconds,
            "broker_offset_hours": round(self.broker_offset_seconds / 3600.0, 2),
            "offset_source": self.offset_source,
            "offset_warning": self.offset_warning,
            "broker": self.broker,
            "server": self.server,
            "tick_age_seconds": round(self.tick_age_seconds, 1) if self.tick_age_seconds is not None else None,
        }


@dataclass(frozen=True)
class DataQualityReport:
    """Validation report for an M1 candle batch and live market freshness."""

    is_valid: bool
    errors: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    raw_count: int = 0
    valid_count: int = 0
    rejected_count: int = 0
    duplicate_timestamps: int = 0
    out_of_order_count: int = 0
    future_timestamps: int = 0
    malformed_candles: int = 0
    misaligned_timestamps: int = 0
    latest_m1_time_utc: Optional[datetime] = None
    latest_age_seconds: Optional[float] = None
    market_likely_closed: bool = False
    broker_offset_seconds: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "is_valid": self.is_valid,
            "errors": list(self.errors),
            "warnings": list(self.warnings),
            "raw_count": self.raw_count,
            "valid_count": self.valid_count,
            "rejected_count": self.rejected_count,
            "duplicate_timestamps": self.duplicate_timestamps,
            "out_of_order_count": self.out_of_order_count,
            "future_timestamps": self.future_timestamps,
            "malformed_candles": self.malformed_candles,
            "misaligned_timestamps": self.misaligned_timestamps,
            "latest_m1_time_utc": iso_utc(self.latest_m1_time_utc),
            "latest_age_seconds": round(self.latest_age_seconds, 1) if self.latest_age_seconds is not None else None,
            "market_likely_closed": self.market_likely_closed,
            "broker_offset_seconds": self.broker_offset_seconds,
        }


@dataclass(frozen=True)
class DerivedSeries:
    """Completed M1, M15, and H1 candles derived solely from M1 input."""

    m1_completed: tuple[Candle, ...]
    m15_completed: tuple[Candle, ...]
    h1_completed: tuple[Candle, ...]
    reference_time_utc: datetime
    m1_incomplete_dropped: int = 0
    m15_incomplete_dropped: int = 0
    h1_incomplete_dropped: int = 0
    m15_gaps_rejected: int = 0
    h1_gaps_rejected: int = 0

    def summary(self) -> dict[str, Any]:
        return {
            "m1_count": len(self.m1_completed),
            "m15_count": len(self.m15_completed),
            "h1_count": len(self.h1_completed),
            "reference_time_utc": iso_utc(self.reference_time_utc),
            "m1_incomplete_dropped": self.m1_incomplete_dropped,
            "m15_incomplete_dropped": self.m15_incomplete_dropped,
            "h1_incomplete_dropped": self.h1_incomplete_dropped,
            "m15_gaps_rejected": self.m15_gaps_rejected,
            "h1_gaps_rejected": self.h1_gaps_rejected,
            "latest_m1_time": iso_utc(self.m1_completed[-1].open_time) if self.m1_completed else None,
            "latest_m15_time": iso_utc(self.m15_completed[-1].open_time) if self.m15_completed else None,
            "latest_h1_time": iso_utc(self.h1_completed[-1].open_time) if self.h1_completed else None,
            "latest_m15_m1_count": self.m15_completed[-1].source_m1_count if self.m15_completed else 0,
            "latest_h1_m1_count": self.h1_completed[-1].source_m1_count if self.h1_completed else 0,
        }


@dataclass(frozen=True)
class IndicatorSnapshot:
    """Validated indicator readings computed strictly on completed candles."""

    h1_time_utc: datetime
    h1_close: float
    h1_ema50: float
    h1_ema200: float
    m15_time_utc: datetime
    m15_open: float
    m15_high: float
    m15_low: float
    m15_close: float
    m15_prev_high: float
    m15_prev_low: float
    m15_ema20: float
    m15_rsi14: float
    m15_atr14: float
    m15_prior_swing_low: Optional[float] = None
    m15_prior_swing_high: Optional[float] = None
    m15_pullback_low: Optional[float] = None
    m15_pullback_high: Optional[float] = None
    m15_ema20_pullback_touched_buy: bool = False
    m15_ema20_pullback_touched_sell: bool = False
    spread_points: Optional[float] = None
    spread_price: Optional[float] = None

    @property
    def h1_trend(self) -> str:
        if self.h1_close > self.h1_ema200 and self.h1_ema50 > self.h1_ema200:
            return "Bullish"
        if self.h1_close < self.h1_ema200 and self.h1_ema50 < self.h1_ema200:
            return "Bearish"
        return "Neutral"

    def to_dict(self) -> dict[str, Any]:
        return {
            "h1_time_utc": iso_utc(self.h1_time_utc),
            "h1_close": round(self.h1_close, 3),
            "h1_ema50": round(self.h1_ema50, 3),
            "h1_ema200": round(self.h1_ema200, 3),
            "h1_trend": self.h1_trend,
            "m15_time_utc": iso_utc(self.m15_time_utc),
            "m15_open": round(self.m15_open, 3),
            "m15_high": round(self.m15_high, 3),
            "m15_low": round(self.m15_low, 3),
            "m15_close": round(self.m15_close, 3),
            "m15_prev_high": round(self.m15_prev_high, 3),
            "m15_prev_low": round(self.m15_prev_low, 3),
            "m15_ema20": round(self.m15_ema20, 3),
            "m15_rsi14": round(self.m15_rsi14, 2),
            "m15_atr14": round(self.m15_atr14, 3),
            "m15_prior_swing_low": round(self.m15_prior_swing_low, 3) if self.m15_prior_swing_low is not None else None,
            "m15_prior_swing_high": round(self.m15_prior_swing_high, 3) if self.m15_prior_swing_high is not None else None,
            "m15_pullback_low": round(self.m15_pullback_low, 3) if self.m15_pullback_low is not None else None,
            "m15_pullback_high": round(self.m15_pullback_high, 3) if self.m15_pullback_high is not None else None,
            "spread_points": round(self.spread_points, 2) if self.spread_points is not None else None,
            "spread_price": round(self.spread_price, 3) if self.spread_price is not None else None,
            # Legacy keys kept for compact display compatibility
            "EMA20": round(self.m15_ema20, 3),
            "EMA50": round(self.h1_ema50, 3),
            "EMA200": round(self.h1_ema200, 3),
            "RSI14": round(self.m15_rsi14, 2),
            "ATR14": round(self.m15_atr14, 3),
            "Spread": round(self.spread_price, 3) if self.spread_price is not None else None,
        }


@dataclass(frozen=True)
class ConditionCheck:
    key: str
    label: str
    passed: bool
    value: str
    requirement: str
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class StrategyDecision:
    direction: Optional[SignalDirection]
    setup_id: Optional[str]
    dedupe_key: Optional[str]
    reason: str
    buy_conditions: tuple[ConditionCheck, ...] = ()
    sell_conditions: tuple[ConditionCheck, ...] = ()
    indicators: Optional[IndicatorSnapshot] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "direction": self.direction.value if self.direction else None,
            "setup_id": self.setup_id,
            "dedupe_key": self.dedupe_key,
            "reason": self.reason,
            "buy_conditions": [c.to_dict() for c in self.buy_conditions],
            "sell_conditions": [c.to_dict() for c in self.sell_conditions],
            "indicators": self.indicators.to_dict() if self.indicators else None,
        }


@dataclass
class SignalRecord:
    setup_id: str
    dedupe_key: str
    symbol: str
    direction: SignalDirection
    reference_price: float
    confirmation_time_utc: datetime
    h1_candle_time_utc: datetime
    m15_candle_time_utc: datetime
    reason: str
    indicators: dict[str, Any]
    created_at_utc: datetime = field(default_factory=utc_now)
    updated_at_utc: datetime = field(default_factory=utc_now)
    delivery_status: DeliveryStatus = DeliveryStatus.PENDING
    telegram_message_id: Optional[str] = None
    delivery_attempts: int = 0
    last_delivery_error: Optional[str] = None
    payload_preview: Optional[str] = None
    active: bool = True
    last_reassessed_at_utc: Optional[datetime] = None
    reassessment_count: int = 0
    reassessment_status: Optional[ReassessmentStatus] = None
    reassessment_detail: Optional[str] = None
    stop_loss: Optional[float] = None
    take_profit: Optional[float] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "setup_id": self.setup_id,
            "dedupe_key": self.dedupe_key,
            "symbol": self.symbol,
            "direction": self.direction.value,
            "entry_price": round(self.reference_price, 3),
            "reference_price": round(self.reference_price, 3),
            "stop_loss": round(self.stop_loss, 3) if self.stop_loss is not None else None,
            "take_profit": round(self.take_profit, 3) if self.take_profit is not None else None,
            "timestamp": iso_utc(self.confirmation_time_utc),
            "confirmation_time_utc": iso_utc(self.confirmation_time_utc),
            "h1_candle_time_utc": iso_utc(self.h1_candle_time_utc),
            "m15_candle_time_utc": iso_utc(self.m15_candle_time_utc),
            "reason": self.reason,
            "indicators": self.indicators,
            "created_at_utc": iso_utc(self.created_at_utc),
            "updated_at_utc": iso_utc(self.updated_at_utc),
            "delivery_status": self.delivery_status.value,
            "telegram_message_id": self.telegram_message_id,
            "delivery_attempts": self.delivery_attempts,
            "last_delivery_error": self.last_delivery_error,
            "payload_preview": self.payload_preview,
            "active": self.active,
            "last_reassessed_at_utc": iso_utc(self.last_reassessed_at_utc),
            "reassessment_count": self.reassessment_count,
            "reassessment_status": self.reassessment_status.value if self.reassessment_status else None,
            "reassessment_detail": self.reassessment_detail,
        }


@dataclass(frozen=True)
class ReassessmentResult:
    setup_id: str
    timestamp_utc: datetime
    status: ReassessmentStatus
    summary: str
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "setup_id": self.setup_id,
            "timestamp_utc": iso_utc(self.timestamp_utc),
            "status": self.status.value,
            "summary": self.summary,
            "details": self.details,
        }


@dataclass(frozen=True)
class DeliveryResult:
    status: DeliveryStatus
    message_id: Optional[str] = None
    attempts: int = 0
    error: Optional[str] = None
    response_code: Optional[int] = None
