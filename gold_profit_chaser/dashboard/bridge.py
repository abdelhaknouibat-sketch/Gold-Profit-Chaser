"""Thread-safe telemetry bridge between the strategy engine and dashboard."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import threading
from typing import Any, Mapping, Optional

from ..domain.models import EngineState, SignalDirection, SignalRecord, utc_now
from ..integration.signal_adapter import GoldPilotSignalAdapter, PendingContractSignalAdapter

SUPPORTED_SYSTEM_STATUSES = {state.value for state in EngineState}


class DashboardBridge:
    """Publishes engine telemetry and dispatches signals safely without blocking."""

    def __init__(
        self,
        state: Any,
        notifier: Any,
        is_paused: Any,
        signal_guard: Optional[threading.RLock] = None,
        signal_adapter: Optional[GoldPilotSignalAdapter] = None,
    ) -> None:
        self.state = state
        self.notifier = notifier
        self._is_paused = is_paused
        self._signal_guard = signal_guard or threading.RLock()
        self._signal_adapter = signal_adapter or PendingContractSignalAdapter()
        self._delivery_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="gpc-telegram")

    @property
    def signal_generation_paused(self) -> bool:
        return bool(self._is_paused())

    def log(self, level: str, message: str) -> None:
        self.state.log(level, message)

    def publish_connection(
        self,
        *,
        connected: bool,
        broker: Optional[str] = None,
        server: Optional[str] = None,
        symbol: str = "XAUUSD",
    ) -> None:
        self.state.update(mt5_connected=bool(connected), broker=broker, server=server, symbol=symbol)

    def set_system_status(
        self,
        status: str,
        *,
        mode: Optional[str] = None,
        message: Optional[str] = None,
        strategy_available: Optional[bool] = None,
        last_error: Optional[str] = "__KEEP__",
    ) -> None:
        if status not in SUPPORTED_SYSTEM_STATUSES:
            raise ValueError(f"Unsupported system status: {status!r}. Expected one of {sorted(SUPPORTED_SYSTEM_STATUSES)}.")
        values: dict[str, Any] = {"system_status": status}
        if mode is not None:
            values["mode"] = mode
        if message is not None:
            values["control_message"] = message
        if strategy_available is not None:
            values["strategy_available"] = bool(strategy_available)
        if last_error != "__KEEP__":
            values["last_error"] = last_error
        self.state.update(**values)

    def update_market(
        self,
        *,
        price: float,
        bid: float,
        ask: float,
        timestamp: Optional[str] = None,
        source: str = "MT5 LIVE",
        broker: Optional[str] = None,
        server: Optional[str] = None,
        timeframe: Optional[str] = None,
        available: bool = True,
        spread_points: Optional[float] = None,
        spread_price: Optional[float] = None,
        broker_offset_seconds: Optional[int] = None,
        broker_offset_source: Optional[str] = None,
        broker_offset_warning: Optional[str] = None,
        data_quality: Optional[dict[str, Any]] = None,
        series_summary: Optional[dict[str, Any]] = None,
    ) -> None:
        updates: dict[str, Any] = {
            "price": price,
            "bid": bid,
            "ask": ask,
            "market_timestamp": timestamp or datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
            "market_data_available": bool(available),
            "market_data_source": source,
        }
        if broker is not None:
            updates["broker"] = broker
        if server is not None:
            updates["server"] = server
        if timeframe is not None:
            updates["timeframe"] = timeframe
        if spread_points is not None:
            updates["spread_points"] = round(float(spread_points), 2)
        if spread_price is not None:
            updates["spread_price"] = round(float(spread_price), 3)
        if broker_offset_seconds is not None:
            updates["broker_offset_seconds"] = int(broker_offset_seconds)
        if broker_offset_source is not None:
            updates["broker_offset_source"] = broker_offset_source
        if broker_offset_warning is not None:
            updates["broker_offset_warning"] = broker_offset_warning
        else:
            updates["broker_offset_warning"] = None
        if data_quality is not None:
            updates["data_quality"] = data_quality
        if series_summary is not None:
            updates["series_summary"] = series_summary
        self.state.update(**updates)

    def publish_analysis(
        self,
        *,
        timeframe: str,
        timestamp: Optional[str] = None,
        trend: str = "Unavailable",
        indicators: Optional[Mapping[str, Any]] = None,
        evaluation: str = "No Setup",
        buy_conditions: str = "Not evaluated",
        sell_conditions: str = "Not evaluated",
        buy_checks: Optional[list[dict[str, Any]]] = None,
        sell_checks: Optional[list[dict[str, Any]]] = None,
        reason: str = "",
        next_cycle_at: Optional[str] = None,
        last_successful_analysis_at: Optional[str] = None,
        duration_ms: Optional[float] = None,
        evaluation_status: Optional[str] = None,
    ) -> None:
        stamp = timestamp or datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        if self.signal_generation_paused:
            evaluation = "Paused"
            reason = "Signal generation is paused from the dashboard."
        current = self.state.snapshot()
        interval = int(current.get("cycle_interval_seconds", 120))
        computed_next = next_cycle_at or (
            datetime.now(timezone.utc) + timedelta(seconds=interval)
        ).isoformat(timespec="seconds").replace("+00:00", "Z")
        record = {
            "timestamp": stamp,
            "timeframe": timeframe,
            "trend": trend,
            "indicators": dict(indicators or {}),
            "evaluation": evaluation,
            "status": evaluation_status or evaluation,
            "buy_conditions": buy_conditions,
            "sell_conditions": sell_conditions,
            "reason": reason,
            "duration_ms": duration_ms,
        }
        updates: dict[str, Any] = {
            "timeframe": timeframe,
            "analysis_timestamp": stamp,
            "trend": trend,
            "indicators": dict(indicators or {}),
            "strategy_evaluation": evaluation,
            "buy_conditions": buy_conditions,
            "sell_conditions": sell_conditions,
            "signal_reason": reason,
            "cycle_count": int(current.get("cycle_count", 0)) + 1,
            "last_cycle_at": stamp,
            "next_cycle_at": computed_next,
        }
        if buy_checks is not None:
            updates["buy_checks"] = list(buy_checks)
        if sell_checks is not None:
            updates["sell_checks"] = list(sell_checks)
        if last_successful_analysis_at is not None:
            updates["last_successful_analysis_at"] = last_successful_analysis_at
        if duration_ms is not None:
            updates["duration_ms"] = duration_ms
        if evaluation_status is not None:
            updates["evaluation_status"] = evaluation_status
        self.state.update(**updates)
        self.state.add_analysis(record)

    def publish_signal(
        self,
        *,
        direction: str,
        entry_price: float,
        timestamp: Optional[str] = None,
        reason: str = "",
        setup_id: Optional[str] = None,
    ) -> bool:
        """Legacy/plugin signal publication helper routed through the isolated signal adapter."""
        direction = direction.strip().upper()
        if direction not in {"BUY", "SELL"}:
            raise ValueError("Signal direction must be BUY or SELL.")
        now = utc_now()
        stamp = timestamp or now.isoformat(timespec="seconds").replace("+00:00", "Z")
        with self._signal_guard:
            if self.signal_generation_paused:
                self.state.log("WARNING", "Signal suppressed: generation is paused or stopping.")
                self.state.update(signal_reason="Signal suppressed because generation is paused or stopping.")
                return False
            sid = setup_id or f"GPC-PLUGIN-{direction}-{now.strftime('%Y%m%dT%H%M%SZ')}"
            signal_obj = SignalRecord(
                setup_id=sid,
                dedupe_key=sid,
                symbol="XAUUSD",
                direction=SignalDirection(direction),
                reference_price=float(entry_price),
                confirmation_time_utc=now,
                h1_candle_time_utc=now,
                m15_candle_time_utc=now,
                reason=reason,
                indicators={},
            )
            message = self._signal_adapter.format_signal(signal_obj)
            signal = {
                "setup_id": sid,
                "symbol": "XAUUSD",
                "direction": direction,
                "entry_price": float(entry_price),
                "reference_price": float(entry_price),
                "timestamp": stamp,
                "reason": reason,
                "delivery_status": "PENDING",
                "payload_preview": message,
            }
            self.state.add_signal(signal)
            self.state.log("INFO", f"{direction} signal published at {entry_price}")
            self._delivery_pool.submit(self.notifier.send, message)
            return True

    def publish_telegram_result(self, ok: bool, detail: str) -> None:
        self.state.update(
            telegram_status="Connected / last delivery accepted" if ok else "Delivery failed",
            telegram_last_result=detail,
            telegram_last_attempt_at=datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        )

    def shutdown(self) -> None:
        try:
            self._delivery_pool.shutdown(wait=False, cancel_futures=False)
        except Exception:
            pass
