"""Reliable Telegram Bot API client with token redaction and duplicate-safe retries.

Features:
- Never leaks the bot token in logs, exceptions, or status responses.
- Validates credentials via `getMe` and `getChat` without spamming the channel.
- Retries transient failures (HTTP 429 honoring `retry_after`, HTTP 5xx, connection errors).
- Treats ambiguous read timeouts after POST submission cautiously as
  `DELIVERY_UNKNOWN` instead of blindly re-sending and creating duplicates.
"""

from __future__ import annotations

import json
import re
import time
from typing import Any, Callable, Optional, Protocol
import urllib.error
import urllib.request

from ..domain.models import DeliveryResult, DeliveryStatus

_TOKEN_URL_RE = re.compile(r"/bot[^/\s]+/")


def redact_token(text: str, token: Optional[str] = None) -> str:
    """Scrub Telegram bot tokens from URLs or error strings."""
    cleaned = str(text or "")
    if token:
        cleaned = cleaned.replace(token, "[REDACTED]")
    cleaned = _TOKEN_URL_RE.sub("/bot[REDACTED]/", cleaned)
    return cleaned


class TelegramTransport(Protocol):
    def post_json(self, url: str, payload: dict[str, Any], timeout: float) -> tuple[int, dict[str, Any], dict[str, str]]: ...
    def get_json(self, url: str, timeout: float) -> tuple[int, dict[str, Any]]: ...


class UrllibTelegramTransport:
    """Standard-library HTTP transport for Telegram Bot API (zero extra deps)."""

    def post_json(self, url: str, payload: dict[str, Any], timeout: float) -> tuple[int, dict[str, Any], dict[str, str]]:
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body,
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read(65536).decode("utf-8", errors="replace")
                headers = {k.lower(): v for k, v in resp.headers.items()}
                return int(resp.status), json.loads(raw), headers
        except urllib.error.HTTPError as exc:
            raw = exc.read(8192).decode("utf-8", errors="replace")
            headers = {k.lower(): v for k, v in exc.headers.items()} if exc.headers else {}
            try:
                data = json.loads(raw)
            except Exception:
                data = {"ok": False, "description": raw[:400]}
            return int(exc.code), data, headers

    def get_json(self, url: str, timeout: float) -> tuple[int, dict[str, Any]]:
        req = urllib.request.Request(url, headers={"Accept": "application/json"}, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read(65536).decode("utf-8", errors="replace")
                return int(resp.status), json.loads(raw)
        except urllib.error.HTTPError as exc:
            raw = exc.read(8192).decode("utf-8", errors="replace")
            try:
                data = json.loads(raw)
            except Exception:
                data = {"ok": False, "description": raw[:400]}
            return int(exc.code), data


def _is_ambiguous_timeout(exc: BaseException) -> bool:
    """Return True when a timeout may have occurred after server accepted the request."""
    if isinstance(exc, TimeoutError):
        return True
    msg = str(exc).lower()
    return "timed out" in msg or "timeout" in msg


class TelegramClient:
    """Reliable Telegram delivery wrapper backed by a credential loader."""

    def __init__(
        self,
        credentials_loader: Callable[[], Optional[dict[str, str]]],
        *,
        timeout_seconds: float = 10.0,
        max_retries: int = 3,
        retry_base_seconds: float = 1.0,
        transport: Optional[TelegramTransport] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self._load_credentials = credentials_loader
        self.timeout_seconds = timeout_seconds
        self.max_retries = max(1, int(max_retries))
        self.retry_base_seconds = max(0.05, float(retry_base_seconds))
        self._transport = transport or UrllibTelegramTransport()
        self._sleep = sleep_fn

    def _get_creds(self) -> Optional[tuple[str, str]]:
        creds = self._load_credentials()
        if not creds:
            return None
        token = str(creds.get("bot_token", "")).strip()
        chat_id = str(creds.get("chat_id", "")).strip()
        if not token or not chat_id:
            return None
        return token, chat_id

    def check_connection(self) -> dict[str, Any]:
        """Verify bot token (`getMe`) and target chat access (`getChat`)."""
        creds = self._get_creds()
        if not creds:
            return {"ok": False, "configured": False, "detail": "Telegram bot token or chat ID is not configured."}
        token, chat_id = creds
        try:
            code, me = self._transport.get_json(f"https://api.telegram.org/bot{token}/getMe", self.timeout_seconds)
            if code != 200 or not me.get("ok"):
                desc = redact_token(me.get("description", f"HTTP {code}"), token)
                return {"ok": False, "configured": True, "detail": f"Telegram getMe failed: {desc}"}
            bot_username = (me.get("result") or {}).get("username") or "unknown_bot"

            chat_code, chat = self._transport.get_json(
                f"https://api.telegram.org/bot{token}/getChat?chat_id={chat_id}", self.timeout_seconds
            )
            if chat_code != 200 or not chat.get("ok"):
                desc = redact_token(chat.get("description", f"HTTP {chat_code}"), token)
                return {
                    "ok": False,
                    "configured": True,
                    "bot_username": bot_username,
                    "detail": f"Bot @{bot_username} verified, but chat lookup failed: {desc}",
                }
            chat_title = (chat.get("result") or {}).get("title") or (chat.get("result") or {}).get("username") or chat_id
            return {
                "ok": True,
                "configured": True,
                "bot_username": bot_username,
                "chat_title": chat_title,
                "detail": f"Connected as @{bot_username} -> {chat_title}.",
            }
        except Exception as exc:
            return {
                "ok": False,
                "configured": True,
                "detail": f"Telegram connection check failed: {redact_token(str(exc), token)}",
            }

    def send_message(self, text: str) -> DeliveryResult:
        """Send a message with bounded retry on transient errors and safe timeout handling."""
        creds = self._get_creds()
        if not creds:
            return DeliveryResult(
                status=DeliveryStatus.SKIPPED_NOT_CONFIGURED,
                attempts=0,
                error="Telegram is not configured (missing bot token or chat ID).",
            )
        token, chat_id = creds
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        payload = {"chat_id": chat_id, "text": text, "disable_web_page_preview": True}

        last_error = ""
        last_code: Optional[int] = None

        for attempt in range(1, self.max_retries + 1):
            try:
                status_code, body, headers = self._transport.post_json(url, payload, self.timeout_seconds)
                last_code = status_code

                if status_code == 200 and body.get("ok"):
                    msg_id = None
                    if isinstance(body.get("result"), dict) and body["result"].get("message_id") is not None:
                        msg_id = str(body["result"]["message_id"])
                    return DeliveryResult(
                        status=DeliveryStatus.SENT,
                        message_id=msg_id,
                        attempts=attempt,
                        response_code=status_code,
                    )

                desc = redact_token(str(body.get("description", f"HTTP {status_code}")), token)[:400]
                last_error = f"Telegram HTTP {status_code}: {desc}"

                # Rate limit (429): retry strictly honoring Telegram retry_after.
                if status_code == 429 and attempt < self.max_retries:
                    retry_after = (body.get("parameters") or {}).get("retry_after")
                    if retry_after is None:
                        retry_after = headers.get("retry-after")
                    try:
                        wait_s = max(0.2, min(30.0, float(retry_after)))
                    except Exception:
                        wait_s = min(30.0, self.retry_base_seconds * (2 ** (attempt - 1)))
                    self._sleep(wait_s)
                    continue

                # Transient server errors (5xx): retry with exponential backoff.
                if 500 <= status_code < 600 and attempt < self.max_retries:
                    self._sleep(min(15.0, self.retry_base_seconds * (2 ** (attempt - 1))))
                    continue

                # Permanent client error (400/401/403/404 etc.): do not retry.
                return DeliveryResult(
                    status=DeliveryStatus.FAILED,
                    attempts=attempt,
                    error=last_error,
                    response_code=status_code,
                )

            except Exception as exc:
                cleaned_err = redact_token(str(exc), token)[:400]
                # A timeout on a POST may already have been delivered by Telegram.
                # Mark DELIVERY_UNKNOWN rather than retrying blindly and sending a duplicate!
                if _is_ambiguous_timeout(exc):
                    return DeliveryResult(
                        status=DeliveryStatus.DELIVERY_UNKNOWN,
                        attempts=attempt,
                        error=f"Ambiguous timeout (skipped blind retry to prevent duplicate): {cleaned_err}",
                        response_code=last_code,
                    )
                last_error = f"Telegram delivery error: {cleaned_err}"
                if attempt < self.max_retries:
                    self._sleep(min(15.0, self.retry_base_seconds * (2 ** (attempt - 1))))
                    continue

        return DeliveryResult(
            status=DeliveryStatus.FAILED,
            attempts=self.max_retries,
            error=last_error or "Telegram delivery failed after retries.",
            response_code=last_code,
        )
