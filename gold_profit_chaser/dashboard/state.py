"""Thread-safe dashboard telemetry state backed optionally by SQLite history."""

from __future__ import annotations

from collections import deque
from datetime import datetime, timezone
import threading
from typing import Any, Optional

from ..integration.signal_adapter import GOLDPILOT_CONTRACT_STATUS


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


class DashboardState:
    def __init__(self, store: Optional[Any] = None) -> None:
        self._lock = threading.RLock()
        self._store = store
        self._data: dict[str, Any] = {
            "system_status": "Stopped",
            "mode": "GPC GOLD Strategy Engine (M1 -> M15/H1)",
            "strategy_available": True,
            "paused": False,
            "control_message": "Engine stopped. Press Start to initialize, connect MT5, and begin 2-minute evaluations.",
            "started_at": None,
            "updated_at": utc_now(),
            "mt5_connected": False,
            "broker": None,
            "server": None,
            "symbol": "GOLD",
            "timeframe": "M1 → M15 / H1",
            "market_data_available": False,
            "market_data_source": "NO FEED",
            "price": None,
            "bid": None,
            "ask": None,
            "spread_points": None,
            "spread_price": None,
            "market_timestamp": None,
            "broker_offset_seconds": None,
            "broker_offset_source": None,
            "broker_offset_warning": None,
            "data_quality": None,
            "series_summary": None,
            "analysis_timestamp": None,
            "last_successful_analysis_at": None,
            "trend": "Unavailable",
            "indicators": {},
            "strategy_evaluation": "Idle",
            "evaluation_status": None,
            "buy_conditions": "Not evaluated",
            "sell_conditions": "Not evaluated",
            "buy_checks": [],
            "sell_checks": [],
            "signal_reason": "Press Start to begin real GOLD M1 -> M15/H1 strategy evaluation.",
            "latest_signal": None,
            "active_setups_count": 0,
            "cycle_count": 0,
            "duration_ms": None,
            "last_cycle_at": None,
            "next_cycle_at": None,
            "cycle_interval_seconds": 120,
            "reassessment_interval_seconds": 600,
            "telegram_configured": False,
            "telegram_chat_id": None,
            "telegram_status": "Not configured",
            "telegram_last_result": None,
            "telegram_last_attempt_at": None,
            "telegram_stats": {"total_signals": 0, "sent": 0, "failed": 0, "unknown": 0, "skipped": 0, "rate_limited": 0},
            "signal_contract": {
                "adapter": "PendingContractSignalAdapter",
                "verified": False,
                "status": GOLDPILOT_CONTRACT_STATUS,
                "sends_sl_tp": False,
            },
            "last_error": None,
        }
        self._signals: deque[dict[str, Any]] = deque(maxlen=250)
        self._analyses: deque[dict[str, Any]] = deque(maxlen=250)
        self._reassessments: deque[dict[str, Any]] = deque(maxlen=250)
        self._logs: deque[dict[str, Any]] = deque(maxlen=500)

        if self._store is not None:
            self._hydrate_from_store()

    def _hydrate_from_store(self) -> None:
        try:
            sigs = [s.to_dict() for s in self._store.list_signals(limit=100)]
            evals = self._store.list_evaluations(limit=100)
            reassess = self._store.list_reassessments(limit=100)
            events = self._store.list_events(limit=200)
            stats = self._store.delivery_stats()
            active_count = len(self._store.list_active_signals())
            with self._lock:
                self._signals.extend(sigs)
                self._analyses.extend(evals)
                self._reassessments.extend(reassess)
                self._logs.extend(events)
                self._data["telegram_stats"] = stats
                self._data["active_setups_count"] = active_count
                if sigs:
                    self._data["latest_signal"] = sigs[0]
        except Exception:
            pass

    def update(self, **values: Any) -> None:
        with self._lock:
            self._data.update(values)
            self._data["updated_at"] = utc_now()

    def log(self, level: str, message: str) -> None:
        item = {"timestamp": utc_now(), "level": level.upper(), "message": str(message)[:1200]}
        with self._lock:
            self._logs.appendleft(item)
            self._data["updated_at"] = item["timestamp"]
        if self._store is not None:
            try:
                self._store.record_event(item["level"], item["message"])
            except Exception:
                pass

    def add_signal(self, signal: dict[str, Any]) -> None:
        with self._lock:
            self._signals.appendleft(dict(signal))
            self._data["latest_signal"] = dict(signal)

    def add_analysis(self, analysis: dict[str, Any]) -> None:
        with self._lock:
            self._analyses.appendleft(dict(analysis))

    def add_reassessment(self, reassessment: dict[str, Any]) -> None:
        with self._lock:
            self._reassessments.appendleft(dict(reassessment))

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                **self._data,
                "signals": list(self._signals)[:50],
                "analysis_history": list(self._analyses)[:50],
                "reassessments": list(self._reassessments)[:50],
                "logs": list(self._logs)[:120],
            }

    def history(self) -> dict[str, Any]:
        if self._store is not None:
            try:
                return {
                    "signals": [s.to_dict() for s in self._store.list_signals(limit=250)],
                    "analysis": self._store.list_evaluations(limit=250),
                    "reassessments": self._store.list_reassessments(limit=250),
                    "logs": self._store.list_events(limit=300),
                }
            except Exception:
                pass
        with self._lock:
            return {
                "signals": list(self._signals),
                "analysis": list(self._analyses),
                "reassessments": list(self._reassessments),
                "logs": list(self._logs),
            }
