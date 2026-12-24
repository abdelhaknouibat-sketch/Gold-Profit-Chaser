"""Tests for qualified-signal risk levels, persistence migrations, and delivery limits."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest

from gold_profit_chaser.config import GPCConfig
from gold_profit_chaser.domain.models import (
    DataQualityReport,
    DeliveryResult,
    DeliveryStatus,
    SignalDirection,
    SignalRecord,
)
from gold_profit_chaser.engine.strategy_engine import GoldProfitChaserEngine
from gold_profit_chaser.integration.signal_adapter import GoldPilotSignalAdapter
from gold_profit_chaser.storage.persistence import PersistenceStore
from gold_profit_chaser.strategy.sl_tp import SLTPCalculationError, calculate_sl_tp
from gold_profit_chaser.strategy.trend_pullback import TrendPullbackStrategy
from tests.test_helpers import build_valid_derived_series, make_market_snapshot


class _FakeTelegram:
    def __init__(self):
        self.sent = []

    def send_message(self, text):
        self.sent.append(text)
        return DeliveryResult(status=DeliveryStatus.SENT, message_id=str(len(self.sent)), attempts=1)


class _TestAdapter(GoldPilotSignalAdapter):
    @property
    def contract_verified(self):
        return True

    def contract_info(self):
        return {"verified": True, "sends_sl_tp": True}

    def format_signal(self, signal):
        return f"test-only delivery for {signal.setup_id}"

    def format_reassessment(self, signal, reassessment):
        return "test-only reassessment"


class _FakeState:
    def add_signal(self, signal):
        pass

    def update(self, **kwargs):
        pass


class _FakeBridge:
    def __init__(self):
        self.state = _FakeState()

    def log(self, level, message):
        pass


class StopLossTakeProfitTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)
        self.config = GPCConfig(sl_atr_buffer_multiplier=0.4, risk_reward_ratio=3.0)
        self.strategy = TrendPullbackStrategy(self.config)
        self.quality = DataQualityReport(is_valid=True)

    def _qualified_snapshot(self, direction):
        series = build_valid_derived_series(self.now, direction=direction)
        close = series.m15_completed[-1].close
        market = make_market_snapshot(self.now, bid=close, ask=close + 0.25)
        decision = self.strategy.evaluate(series, market, self.quality)
        expected = SignalDirection.BUY if direction == "UP" else SignalDirection.SELL
        self.assertEqual(decision.direction, expected)
        self.assertIsNotNone(decision.indicators)
        return decision.indicators, market, close, expected

    def test_buy_levels_use_completed_confirmation_close_and_configured_formulas(self):
        indicators, market, close, direction = self._qualified_snapshot("UP")
        levels = calculate_sl_tp(direction, indicators, market, self.config)
        expected_sl = indicators.m15_pullback_low - indicators.m15_atr14 * self.config.sl_atr_buffer_multiplier
        expected_tp = close + (close - expected_sl) * self.config.risk_reward_ratio
        self.assertEqual(close, indicators.m15_close)
        self.assertAlmostEqual(levels.stop_loss, expected_sl)
        self.assertAlmostEqual(levels.take_profit, expected_tp)

    def test_sell_levels_use_completed_confirmation_close_and_configured_formulas(self):
        indicators, market, close, direction = self._qualified_snapshot("DOWN")
        levels = calculate_sl_tp(direction, indicators, market, self.config)
        expected_sl = indicators.m15_pullback_high + indicators.m15_atr14 * self.config.sl_atr_buffer_multiplier
        expected_tp = close - (expected_sl - close) * self.config.risk_reward_ratio
        self.assertEqual(close, indicators.m15_close)
        self.assertAlmostEqual(levels.stop_loss, expected_sl)
        self.assertAlmostEqual(levels.take_profit, expected_tp)

    def test_invalid_missing_non_finite_and_wrong_side_inputs_are_rejected(self):
        indicators, market, _close, direction = self._qualified_snapshot("UP")
        with self.assertRaises(SLTPCalculationError):
            calculate_sl_tp(direction, replace(indicators, m15_pullback_low=None), market, self.config)
        with self.assertRaises(SLTPCalculationError):
            calculate_sl_tp(direction, replace(indicators, m15_atr14=float("nan")), market, self.config)
        with self.assertRaises(SLTPCalculationError):
            calculate_sl_tp(direction, replace(indicators, m15_close=0.0), market, self.config)
        with self.assertRaises(SLTPCalculationError):
            calculate_sl_tp(direction, replace(indicators, m15_pullback_low=-1.0), market, self.config)
        with self.assertRaises(SLTPCalculationError):
            calculate_sl_tp(
                direction,
                replace(
                    indicators,
                    m15_pullback_low=indicators.m15_close + indicators.m15_atr14 * 5.0 + 0.01,
                ),
                market,
                replace(self.config, sl_atr_buffer_multiplier=5.0),
            )
        with self.assertRaises(SLTPCalculationError):
            calculate_sl_tp(direction, indicators, replace(market, ask=float("inf")), self.config)
        with self.assertRaises(SLTPCalculationError):
            calculate_sl_tp(direction, indicators, None, self.config)

    def test_invalid_signal_levels_are_blocked_before_delivery(self):
        with tempfile.TemporaryDirectory() as temp:
            store = PersistenceStore(Path(temp) / "signals.db")
            telegram = _FakeTelegram()
            engine = GoldProfitChaserEngine(
                GPCConfig(root_dir=Path(temp), runtime_dir=Path(temp), db_path=Path(temp) / "signals.db"),
                _FakeBridge(),
                store,
                telegram,
            )
            signal = _make_signal("invalid-no-levels", stop_loss=None, take_profit=None)
            result = engine._deliver_signal(signal)
            self.assertEqual(result.status, DeliveryStatus.FAILED)
            self.assertEqual(telegram.sent, [])
            self.assertFalse(store.has_dedupe_key(signal.dedupe_key))
            store.close()

    def test_signal_levels_round_trip_and_old_schema_migrates_additively(self):
        with tempfile.TemporaryDirectory() as temp:
            db_path = Path(temp) / "legacy.db"
            connection = sqlite3.connect(str(db_path))
            connection.executescript(
                """
                CREATE TABLE signals (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    setup_id TEXT NOT NULL UNIQUE,
                    dedupe_key TEXT NOT NULL UNIQUE,
                    symbol TEXT NOT NULL,
                    direction TEXT NOT NULL,
                    reference_price REAL NOT NULL,
                    confirmation_time_utc TEXT NOT NULL,
                    h1_candle_time_utc TEXT NOT NULL,
                    m15_candle_time_utc TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    indicators_json TEXT NOT NULL,
                    payload_preview TEXT,
                    delivery_status TEXT NOT NULL,
                    telegram_message_id TEXT,
                    delivery_attempts INTEGER NOT NULL DEFAULT 0,
                    last_delivery_error TEXT,
                    active INTEGER NOT NULL DEFAULT 1,
                    last_reassessed_at_utc TEXT,
                    reassessment_count INTEGER NOT NULL DEFAULT 0,
                    reassessment_status TEXT,
                    reassessment_detail TEXT,
                    created_at_utc TEXT NOT NULL,
                    updated_at_utc TEXT NOT NULL
                );
                INSERT INTO signals (
                    setup_id, dedupe_key, symbol, direction, reference_price,
                    confirmation_time_utc, h1_candle_time_utc, m15_candle_time_utc,
                    reason, indicators_json, delivery_status, created_at_utc, updated_at_utc
                ) VALUES (
                    'legacy', 'legacy-key', 'GOLD', 'BUY', 2600.0,
                    '2026-12-23T12:00:00Z', '2026-12-23T11:00:00Z', '2026-12-23T11:45:00Z',
                    'existing signal', '{}', 'SENT', '2026-12-23T12:00:00Z', '2026-12-23T12:00:00Z'
                );
                """
            )
            connection.close()

            store = PersistenceStore(db_path)
            legacy = store.list_signals()[0]
            self.assertEqual(legacy.setup_id, "legacy")
            self.assertEqual(legacy.reference_price, 2600.0)
            self.assertIsNone(legacy.stop_loss)
            self.assertIsNone(legacy.take_profit)

            fresh = _make_signal("fresh", stop_loss=2598.5, take_profit=2603.0)
            self.assertIn("stop_loss", fresh.to_dict())
            self.assertEqual(fresh.to_dict()["stop_loss"], 2598.5)
            self.assertEqual(fresh.to_dict()["take_profit"], 2603.0)
            self.assertTrue(store.try_insert_signal(fresh))
            loaded = next(item for item in store.list_signals() if item.setup_id == "fresh")
            self.assertEqual(loaded.stop_loss, 2598.5)
            self.assertEqual(loaded.take_profit, 2603.0)
            store.close()

    def test_delivery_slot_is_persistent_atomic_and_allows_next_after_120_seconds(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "gate.db"
            first = PersistenceStore(path)
            second = PersistenceStore(path)
            barrier = threading.Barrier(2)
            results = []

            def reserve(store):
                barrier.wait()
                results.append(store.try_reserve_signal_delivery_slot(self.now))

            workers = [
                threading.Thread(target=reserve, args=(first,)),
                threading.Thread(target=reserve, args=(second,)),
            ]
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join()
            self.assertCountEqual(results, [True, False])
            self.assertFalse(first.try_reserve_signal_delivery_slot(self.now + timedelta(seconds=119)))
            first.close()
            second.close()

            reopened = PersistenceStore(path)
            self.assertTrue(reopened.try_reserve_signal_delivery_slot(self.now + timedelta(seconds=120)))
            reopened.close()

    def test_engine_delivery_limit_blocks_second_signal_within_120_seconds(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "delivery.db"
            store = PersistenceStore(path)

            try:
                telegram = _FakeTelegram()
                clock = {"now": self.now}

                engine = GoldProfitChaserEngine(
                    GPCConfig(
                        root_dir=Path(temp),
                        runtime_dir=Path(temp),
                        db_path=path,
                    ),
                    _FakeBridge(),
                    store,
                    telegram,
                    signal_adapter=_TestAdapter(),
                    clock_fn=lambda: clock["now"],
                )

                first = _make_signal(
                    "first", stop_loss=2598.0, take_profit=2604.0
                )
                second = _make_signal(
                    "second", stop_loss=2598.0, take_profit=2604.0
                )

                self.assertEqual(
                    engine._deliver_signal(first).status,
                    DeliveryStatus.SENT,
                )

                clock["now"] += timedelta(seconds=119)

                result = engine._deliver_signal(second)

                self.assertEqual(result.status, DeliveryStatus.RATE_LIMITED)
                self.assertEqual(len(telegram.sent), 1)

                stored_signals = store.list_signals()
                self.assertTrue(
                any(item.setup_id == "first" for item in stored_signals)
                )
                self.assertFalse(
                    any(item.setup_id == "second" for item in stored_signals)
                )

            finally:
                store.close()


def _make_signal(setup_id, *, stop_loss, take_profit):
    now = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)
    return SignalRecord(
        setup_id=setup_id,
        dedupe_key=f"key-{setup_id}",
        symbol="GOLD",
        direction=SignalDirection.BUY,
        reference_price=2600.0,
        stop_loss=stop_loss,
        take_profit=take_profit,
        confirmation_time_utc=now,
        h1_candle_time_utc=now,
        m15_candle_time_utc=now,
        reason="test",
        indicators={},
    )


if __name__ == "__main__":
    unittest.main()
