"""Isolated GoldPilot signal formatting adapter.

IMPORTANT CONTRACT STATUS:
No GoldPilot parser, receiver code, or verified incoming message contract is
present in this repository (only the illustrative coordinate style example
showing SL/TP owned by GoldPilot).

Per system boundaries:
- GPC MUST NOT calculate, invent, or emit Stop Loss (SL) or Take Profit (TP).
- GoldPilot remains solely responsible for execution, SL/TP calculation, and exits.
- This adapter isolates message formatting so that once GoldPilot's exact
  incoming message contract is verified, only this module needs updating
  without rewriting the strategy engine.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any

from ..domain.models import ReassessmentResult, SignalRecord, iso_utc

GOLDPILOT_CONTRACT_VERIFIED = False
GOLDPILOT_CONTRACT_STATUS = (
    "PENDING_VERIFICATION: No GoldPilot parser or incoming message contract was found "
    "in the repository. Using minimal non-SL/TP default payload until verified."
)


class GoldPilotSignalAdapter(ABC):
    """Contract interface converting GPC signals into outgoing Telegram text."""

    @property
    @abstractmethod
    def contract_verified(self) -> bool: ...

    @abstractmethod
    def contract_info(self) -> dict[str, Any]: ...

    @abstractmethod
    def format_signal(self, signal: SignalRecord) -> str: ...

    @abstractmethod
    def format_reassessment(self, signal: SignalRecord, reassessment: ReassessmentResult) -> str: ...


class PendingContractSignalAdapter(GoldPilotSignalAdapter):
    """Safe, isolated default adapter used while GoldPilot's exact parser is unavailable.

    Sends ONLY symbol, direction, reference price (completed M15 close),
    setup ID, and UTC confirmation timestamp. Deliberately omits SL and TP.
    """

    @property
    def contract_verified(self) -> bool:
        return GOLDPILOT_CONTRACT_VERIFIED

    def contract_info(self) -> dict[str, Any]:
        return {
            "adapter": self.__class__.__name__,
            "verified": False,
            "status": GOLDPILOT_CONTRACT_STATUS,
            "sends_sl_tp": False,
        }

    def format_signal(self, signal: SignalRecord) -> str:
        ts = iso_utc(signal.confirmation_time_utc) or "unknown"
        return (
            f"{signal.symbol} {signal.direction.value} {signal.reference_price:.2f}\n"
            f"Setup: {signal.setup_id}\n"
            f"Time (UTC): {ts}\n"
            f"Note: GoldPilot contract pending verification (no SL/TP sent by GPC)."
        )

    def format_reassessment(self, signal: SignalRecord, reassessment: ReassessmentResult) -> str:
        ts = iso_utc(reassessment.timestamp_utc) or "unknown"
        return (
            f"GPC REASSESSMENT [{reassessment.status.value}]\n"
            f"{signal.symbol} {signal.direction.value} | Setup: {signal.setup_id}\n"
            f"Time (UTC): {ts}\n"
            f"{reassessment.summary}"
        )
