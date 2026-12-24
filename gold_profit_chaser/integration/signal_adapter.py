"""GPC-owned Telegram signal formatting, independent of receiver implementations."""

from __future__ import annotations

from abc import ABC, abstractmethod
import math
from typing import Any

from ..domain.models import ReassessmentResult, SignalDirection, SignalRecord, iso_utc

GPC_SIGNAL_FORMAT_STATUS = (
    "GPC Telegram format includes one Entry, one SL, and one TP for each qualified signal."
)


class SignalTextAdapter(ABC):
    """Interface for formatting GPC signals and reassessment notifications."""

    @abstractmethod
    def format_signal(self, signal: SignalRecord) -> str: ...

    @abstractmethod
    def format_reassessment(self, signal: SignalRecord, reassessment: ReassessmentResult) -> str: ...

    def format_info(self) -> dict[str, Any]:
        return {
            "adapter": self.__class__.__name__,
            "verified": True,
            "status": GPC_SIGNAL_FORMAT_STATUS,
            "sends_sl_tp": True,
        }

    def contract_info(self) -> dict[str, Any]:
        """Compatibility alias for clients using the old dashboard metadata key."""
        return self.format_info()


class GPCSignalAdapter(SignalTextAdapter):
    """Format complete, already-calculated GPC signals for Telegram delivery."""

    def format_signal(self, signal: SignalRecord) -> str:
        prices = (signal.reference_price, signal.stop_loss, signal.take_profit)
        if any(
            isinstance(value, bool) or not isinstance(value, (int, float))
            or not math.isfinite(float(value)) or float(value) <= 0
            for value in prices
        ):
            raise ValueError("A signal requires finite positive entry, stop-loss, and take-profit prices.")

        entry = float(signal.reference_price)
        stop_loss = float(signal.stop_loss)
        take_profit = float(signal.take_profit)
        if signal.direction == SignalDirection.BUY:
            if not stop_loss < entry < take_profit:
                raise ValueError("BUY signals require stop-loss < entry < take-profit.")
        elif not take_profit < entry < stop_loss:
            raise ValueError("SELL signals require take-profit < entry < stop-loss.")

        timestamp = iso_utc(signal.confirmation_time_utc) or "unknown"
        return (
            f"{signal.symbol} {signal.direction.value}\n"
            f"Entry: {entry:.2f}\n"
            f"SL: {stop_loss:.2f}\n"
            f"TP: {take_profit:.2f}\n"
            f"Setup: {signal.setup_id}\n"
            f"Time (UTC): {timestamp}"
        )

    def format_reassessment(self, signal: SignalRecord, reassessment: ReassessmentResult) -> str:
        timestamp = iso_utc(reassessment.timestamp_utc) or "unknown"
        return (
            f"GPC REASSESSMENT [{reassessment.status.value}]\n"
            f"{signal.symbol} {signal.direction.value} | Setup: {signal.setup_id}\n"
            f"Time (UTC): {timestamp}\n"
            f"{reassessment.summary}"
        )


# Backwards-compatible names for integrations that imported the earlier adapter API.
GoldPilotSignalAdapter = SignalTextAdapter
PendingContractSignalAdapter = GPCSignalAdapter
GOLDPILOT_CONTRACT_STATUS = GPC_SIGNAL_FORMAT_STATUS
