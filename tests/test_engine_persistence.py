"""Integration tests for GoldProfitChaserEngine, SQLite persistence, deduplication, and MT5 recovery."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import threading
import time
import types
import unittest
from unittest.mock import patch

from gold_profit_chaser.config import GPCConfig
from gold_profit_chaser.dashboard.controller import EngineController
from gold_profit_chaser.domain.models import DeliveryResult, DeliveryStatus, EngineState, Timeframe
from gold_profit_chaser.engine.strategy_engine import GoldProfitChaserEngine
from gold_profit_chaser.providers.mt5_provider import (
    MT5DisconnectedError,
    MT5MarketDataProvider,
    SymbolUnavailableError,
)
from gold_profit_chaser.storage.persistence import PersistenceStore
from tests.test_helpers import (
    build_h1_series,
    build_m15_pullback_series,
    expand_candles_to_m1,
    make_market_snapshot,
)


class _FakeTelegram:
    def __init__(self):
        self.sent = []

    def check_connection(self):
        return {"ok": True, "configured": True, "detail": "Connected as @sim_bot -> SimChat."}

    def send_message(self, text):
        self.sent.append(text)
        return DeliveryResult(status=DeliveryStatus.SENT, message_id=str(len(self.sent)), attempts=1, response_code=200)


class _FakeBackend:
    def __init__(self, m1_candles, market_snapshot, *, fail_connect=None, drop_on_call=None):
        self.m1_candles = tuple(m1_candles)
        self.market = market_snapshot
        self.fail_connect = fail_connect
        self.drop_on_call = drop_on_call
        self.snapshot_calls = 0
        self.connected = False
        self.broker = "SimBroker"
        self.server = "Sim-Demo"
        self.connect_calls = 0

    def connect(self):
        self.connect_calls += 1
        if self.fail_connect is not None:
            raise self.fail_connect
        self.connected = True

    def is_connected(self):
        return self.connected

    def fetch_market_snapshot(self):
        self.snapshot_calls += 1
        if self.drop_on_call is not None and self.snapshot_calls == self.drop_on_call:
            self.connected = False
            raise MT5DisconnectedError("Simulated MT5 drop")
        return self.market

    def fetch_m1_candles(self, count):
        return self.m1_candles[-count:], 0, None

    def close(self):
        self.connected = False


class EngineAndPersistenceTests(unittest.TestCase):
    def _build_m1_buy_dataset(self, now: datetime):
        h1 = build_h1_series(now, 230, direction="UP")
        m15 = build_m15_pullback_series(now, direction="UP", count=64)
        # Merge H1 history and higher-resolution last-16h M15 pullback bars
        cutoff = m15[0].open_time
        h1_prefix = tuple(b for b in h1 if b.open_time < cutoff)
        m1 = expand_candles_to_m1(h1_prefix) + expand_candles_to_m1(m15)
        market = make_market_snapshot(now, bid=m15[-1].close, ask=m15[-1].close + 0.25)
        return m1, market

    def _make_config(self, temp: str) -> GPCConfig:
        root = Path(temp)
        return GPCConfig(
            root_dir=root,
            runtime_dir=root / "runtime",
            db_path=root / "runtime" / "gpc_state.db",
            evaluation_interval_seconds=1,
            reassessment_interval_seconds=600,
            mt5_reconnect_base_seconds=0.05,
            mt5_connect_retries=2,
            rsi_buy_max=75.0,
            rsi_sell_min=25.0,
        )

    def test_mt5_provider_refuses_symbol_substitution(self):
        with tempfile.TemporaryDirectory() as temp:
            cfg = self._make_config(temp)
            fake_mt5 = types.SimpleNamespace(
                initialize=lambda **_kwargs: True,
                terminal_info=lambda: types.SimpleNamespace(connected=True),
                account_info=lambda: types.SimpleNamespace(company="NoGoldBroker", server="Live"),
                symbol_info=lambda _sym: None,  # GOLD unavailable even if broker has GOLDm
                last_error=lambda: (-1, "Symbol not found"),
                shutdown=lambda: None,
            )
            provider = MT5MarketDataProvider(cfg)
            with patch.dict("sys.modules", {"MetaTrader5": fake_mt5}):
                with self.assertRaises(SymbolUnavailableError):
                    provider.connect()

    def test_start_failure_never_reports_running(self):
        with tempfile.TemporaryDirectory() as temp:
            cfg = self._make_config(temp)
            fake_tg = _FakeTelegram()
            failing_backend = _FakeBackend([], make_market_snapshot(datetime.now(timezone.utc)),
                                           fail_connect=RuntimeError("MT5 terminal closed"))
            controller = EngineController(
                Path(temp),
                config=cfg,
                engine_builder=lambda bridge, store, _tg: GoldProfitChaserEngine(
                    cfg, bridge, store, fake_tg, provider=failing_backend
                ),
            )
            try:
                controller.start()
                deadline = time.time() + 2.0
                while time.time() < deadline and controller.state.snapshot()["system_status"] != EngineState.ERROR.value:
                    time.sleep(0.02)
                snap = controller.state.snapshot()
                self.assertEqual(snap["system_status"], EngineState.ERROR.value)
                self.assertIn("MT5 terminal closed", snap["last_error"])
                self.assertFalse(snap["mt5_connected"])
            finally:
                controller.stop()
                controller.store.close()

    def test_duplicate_prevention_across_restarts_and_10min_reassessment(self):
        with tempfile.TemporaryDirectory() as temp:
            now = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)
            m1, market = self._build_m1_buy_dataset(now)
            cfg = self._make_config(temp)
            fake_tg = _FakeTelegram()
            backend = _FakeBackend(m1, market)

            clock = {"now": now}
            controller = EngineController(Path(temp), config=cfg)
            try:
                engine1 = GoldProfitChaserEngine(
                    cfg, controller.bridge, controller.store, fake_tg,
                    provider=backend, clock_fn=lambda: clock["now"],
                )
                engine1._validate_and_initialize()
                engine1._connect_and_prepare_data()

                first = engine1.run_single_cycle()
                self.assertEqual(first["status"], "SIGNAL_EMITTED")
                self.assertEqual(len(fake_tg.sent), 1)
                self.assertIn("Entry:", fake_tg.sent[0])
                self.assertIn("SL:", fake_tg.sent[0])
                self.assertIn("TP:", fake_tg.sent[0])
                self.assertEqual(len(controller.store.list_signals()), 1)
                stored_signal = controller.store.list_signals()[0]
                self.assertIsNotNone(stored_signal.stop_loss)
                self.assertIsNotNone(stored_signal.take_profit)
                self.assertLess(stored_signal.stop_loss, stored_signal.reference_price)
                self.assertGreater(stored_signal.take_profit, stored_signal.reference_price)

                # Same completed M15 bar on second cycle MUST be blocked as duplicate
                second = engine1.run_single_cycle()
                self.assertEqual(second["status"], "DUPLICATE_SIGNAL")
                self.assertEqual(len(fake_tg.sent), 1)

                # Simulate process restart with brand new PersistenceStore + Engine on SAME SQLite DB
                controller.store.close()
                restarted_store = PersistenceStore(cfg.db_path)
                engine2 = GoldProfitChaserEngine(
                    cfg, controller.bridge, restarted_store, fake_tg,
                    provider=backend, clock_fn=lambda: clock["now"],
                )
                engine2._validate_and_initialize()
                _, init_quality, init_derived = engine2._connect_and_prepare_data()
                third = engine2.run_single_cycle()
                self.assertEqual(third["status"], "DUPLICATE_SIGNAL")
                self.assertEqual(len(fake_tg.sent), 1)

                # Advance clock by 10 minutes -> reassessment fires automatically
                clock["now"] = now + timedelta(minutes=10, seconds=5)
                engine2._run_due_reassessments(init_derived, market, init_quality)
                reassessments = restarted_store.list_reassessments()
                self.assertEqual(len(reassessments), 1)
                self.assertEqual(reassessments[0]["status"], "STILL_VALID")
                restarted_store.close()
            finally:
                try:
                    controller.store.close()
                except Exception:
                    pass

    def test_real_engine_disconnect_recovery_and_lifecycle(self):
        with tempfile.TemporaryDirectory() as temp:
            now = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)
            m1, market = self._build_m1_buy_dataset(now)
            cfg = self._make_config(temp)
            fake_tg = _FakeTelegram()
            backend = _FakeBackend(m1, market, drop_on_call=2)

            controller = EngineController(
                Path(temp),
                config=cfg,
                engine_builder=lambda bridge, store, _tg: GoldProfitChaserEngine(
                    cfg, bridge, store, fake_tg, provider=backend, clock_fn=lambda: now
                ),
            )
            try:
                self.assertTrue(controller.start()["ok"])
                deadline = time.time() + 3.0
                while time.time() < deadline and (
                    controller.state.snapshot()["cycle_count"] < 1 or backend.connect_calls < 2
                ):
                    time.sleep(0.02)
                self.assertGreaterEqual(backend.connect_calls, 2, "engine should have reconnected after simulated MT5 drop")
                self.assertEqual(controller.state.snapshot()["system_status"], EngineState.RUNNING.value)

                # Pause -> Resume -> Stop
                self.assertTrue(controller.pause()["ok"])
                self.assertEqual(controller.state.snapshot()["system_status"], EngineState.PAUSED.value)
                self.assertTrue(controller.resume()["ok"])
                self.assertEqual(controller.state.snapshot()["system_status"], EngineState.RUNNING.value)
                self.assertTrue(controller.stop()["ok"])
                self.assertEqual(controller.state.snapshot()["system_status"], EngineState.STOPPED.value)
            finally:
                controller.stop()
                controller.store.close()


if __name__ == "__main__":
    unittest.main()
