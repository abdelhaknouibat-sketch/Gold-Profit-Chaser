"""Dashboard Telegram notifier wrapping the reliable, token-redacting TelegramClient."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Optional

from ..domain.models import DeliveryStatus
from ..integration.telegram_client import TelegramClient
from .secrets_store import SecretStore


class TelegramNotifier:
    def __init__(
        self,
        secret_store: SecretStore,
        state: Any,
        client: Optional[TelegramClient] = None,
    ) -> None:
        self.secret_store = secret_store
        self.state = state
        self.client = client or TelegramClient(secret_store.load)

    def check_connection(self) -> dict[str, Any]:
        result = self.client.check_connection()
        stamp = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        if not result.get("configured"):
            status = "Not configured"
        elif result.get("ok"):
            status = "Connected"
        else:
            status = "Verification failed"
        self.state.update(
            telegram_configured=bool(result.get("configured")),
            telegram_status=status,
            telegram_last_result=result.get("detail"),
            telegram_last_attempt_at=stamp,
        )
        self.state.log("INFO" if result.get("ok") else "WARNING", "Telegram check: " + str(result.get("detail")))
        return result

    def send(self, text: str) -> dict[str, Any]:
        res = self.client.send_message(text)
        ok = res.status == DeliveryStatus.SENT
        detail = (
            f"Telegram accepted the message (message_id={res.message_id})."
            if ok
            else (res.error or f"Delivery status: {res.status.value}")
        )
        out = {
            "ok": ok,
            "status": res.status.value,
            "message_id": res.message_id,
            "attempts": res.attempts,
            "detail": detail,
        }
        self._record(res.status, detail)
        return out

    def _record(self, status: DeliveryStatus, detail: str) -> None:
        stamp = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        label = (
            "Connected / last delivery accepted" if status == DeliveryStatus.SENT
            else "Not configured" if status == DeliveryStatus.SKIPPED_NOT_CONFIGURED
            else "Delivery unknown (timeout)" if status == DeliveryStatus.DELIVERY_UNKNOWN
            else "Delivery failed"
        )
        self.state.update(
            telegram_status=label,
            telegram_last_result=detail,
            telegram_last_attempt_at=stamp,
        )
        self.state.log("INFO" if status == DeliveryStatus.SENT else "WARNING", "Telegram: " + detail)
