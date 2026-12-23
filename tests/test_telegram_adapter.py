"""Tests for isolated GoldPilot signal adapter and reliable Telegram delivery."""

from datetime import datetime, timezone
import unittest

from gold_profit_chaser.domain.models import DeliveryStatus, SignalDirection, SignalRecord
from gold_profit_chaser.integration.signal_adapter import PendingContractSignalAdapter
from gold_profit_chaser.integration.telegram_client import TelegramClient, redact_token


class _FakeTransport:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = 0

    def post_json(self, url, payload, timeout):
        self.calls += 1
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def get_json(self, url, timeout):
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class TelegramAndAdapterTests(unittest.TestCase):
    def test_adapter_marks_contract_pending_and_omits_sl_tp(self):
        adapter = PendingContractSignalAdapter()
        self.assertFalse(adapter.contract_verified)
        self.assertFalse(adapter.contract_info()["sends_sl_tp"])
        now = datetime(2026, 12, 23, 12, 15, tzinfo=timezone.utc)
        sig = SignalRecord(
            setup_id="GPC-XAUUSD-BUY-20261223T1200Z-abcd1234",
            dedupe_key="k1",
            symbol="XAUUSD",
            direction=SignalDirection.BUY,
            reference_price=2654.32,
            confirmation_time_utc=now,
            h1_candle_time_utc=now,
            m15_candle_time_utc=now,
            reason="test",
            indicators={},
        )
        msg = adapter.format_signal(sig)
        self.assertIn("XAUUSD BUY 2654.32", msg)
        self.assertNotIn("\nSL ", msg)
        self.assertNotIn("\nTP ", msg)

    def test_token_redaction(self):
        tok = "123456:SECRET_TOKEN_XYZ"
        scrubbed = redact_token(f"Failed calling https://api.telegram.org/bot{tok}/sendMessage", tok)
        self.assertNotIn(tok, scrubbed)
        self.assertIn("[REDACTED]", scrubbed)

    def test_retry_on_429_and_500_then_succeeds(self):
        sleeps = []
        transport = _FakeTransport([
            (429, {"ok": False, "description": "Too Many Requests", "parameters": {"retry_after": 1}}, {}),
            (502, {"ok": False, "description": "Bad Gateway"}, {}),
            (200, {"ok": True, "result": {"message_id": 99}}, {}),
        ])
        client = TelegramClient(
            lambda: {"bot_token": "tok123:abc", "chat_id": "-1001"},
            max_retries=3,
            transport=transport,
            sleep_fn=sleeps.append,
        )
        res = client.send_message("hello")
        self.assertEqual(res.status, DeliveryStatus.SENT)
        self.assertEqual(res.message_id, "99")
        self.assertEqual(res.attempts, 3)
        self.assertEqual(len(sleeps), 2)

    def test_permanent_401_does_not_retry_and_redacts_token(self):
        secret = "999999:SUPER_SECRET"
        transport = _FakeTransport([
            (401, {"ok": False, "description": f"Unauthorized for /bot{secret}/sendMessage"}, {}),
        ])
        client = TelegramClient(
            lambda: {"bot_token": secret, "chat_id": "-1001"},
            max_retries=3,
            transport=transport,
            sleep_fn=lambda _: None,
        )
        res = client.send_message("hello")
        self.assertEqual(res.status, DeliveryStatus.FAILED)
        self.assertEqual(res.attempts, 1)
        self.assertNotIn(secret, res.error or "")

    def test_ambiguous_timeout_does_not_blindly_retry_duplicates(self):
        transport = _FakeTransport([TimeoutError("The read operation timed out")])
        client = TelegramClient(
            lambda: {"bot_token": "tok:1", "chat_id": "-1001"},
            max_retries=3,
            transport=transport,
            sleep_fn=lambda _: None,
        )
        res = client.send_message("signal")
        self.assertEqual(res.status, DeliveryStatus.DELIVERY_UNKNOWN)
        self.assertEqual(transport.calls, 1)

    def test_check_connection_verifies_bot_and_chat(self):
        transport = _FakeTransport([
            (200, {"ok": True, "result": {"username": "gpc_test_bot"}}),
            (200, {"ok": True, "result": {"title": "GoldPilot Signals"}}),
        ])
        client = TelegramClient(
            lambda: {"bot_token": "tok:1", "chat_id": "-1001"},
            transport=transport,
        )
        res = client.check_connection()
        self.assertTrue(res["ok"])
        self.assertEqual(res["bot_username"], "gpc_test_bot")
        self.assertEqual(res["chat_title"], "GoldPilot Signals")

    def test_missing_credentials_skips_safely(self):
        client = TelegramClient(lambda: None)
        res = client.send_message("signal")
        self.assertEqual(res.status, DeliveryStatus.SKIPPED_NOT_CONFIGURED)
        self.assertEqual(res.attempts, 0)


if __name__ == "__main__":
    unittest.main()
