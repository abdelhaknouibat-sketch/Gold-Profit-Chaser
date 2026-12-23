"""Tests for market data validation and broker UTC offset verification."""

from datetime import datetime, timedelta, timezone
import unittest

from gold_profit_chaser.domain.models import Timeframe
from gold_profit_chaser.providers.validator import estimate_broker_utc_offset, validate_m1_series
from tests.test_helpers import make_candle


class ValidationTests(unittest.TestCase):
    def test_accepts_valid_fresh_series(self):
        now = datetime(2026, 12, 23, 12, 5, 10, tzinfo=timezone.utc)
        m1 = [make_candle(datetime(2026, 12, 23, 12, i, tzinfo=timezone.utc), Timeframe.M1, 2650, 2651, 2649, 2650.5) for i in range(6)]
        valid, report = validate_m1_series(m1, now, expected_symbol="XAUUSD", max_age_seconds=300)
        self.assertTrue(report.is_valid)
        self.assertEqual(len(valid), 6)
        self.assertEqual(report.rejected_count, 0)

    def test_rejects_stale_future_duplicate_ooo_malformed_and_wrong_symbol(self):
        now = datetime(2026, 12, 23, 12, 10, tzinfo=timezone.utc)
        t0 = datetime(2026, 12, 23, 12, 5, tzinfo=timezone.utc)
        t1 = datetime(2026, 12, 23, 12, 6, tzinfo=timezone.utc)
        candles = [
            make_candle(t0, Timeframe.M1, 2650, 2651, 2649, 2650.5),
            make_candle(t0, Timeframe.M1, 2650, 2651, 2649, 2650.5),                 # duplicate
            make_candle(t0 - timedelta(minutes=1), Timeframe.M1, 2650, 2651, 2649, 2650.5),  # out of order
            make_candle(now + timedelta(minutes=5), Timeframe.M1, 2650, 2651, 2649, 2650.5), # future
            make_candle(t1, Timeframe.M1, 2650, 2648, 2649, 2650.5),                 # malformed high < low
            make_candle(t1, Timeframe.M1, 2650, 2651, 2649, 2650.5, symbol="XAUUSDm"), # wrong symbol
        ]
        valid, report = validate_m1_series(candles, now, expected_symbol="XAUUSD", max_age_seconds=300)
        self.assertFalse(report.is_valid)
        self.assertEqual(len(valid), 1)
        self.assertEqual(report.duplicate_timestamps, 1)
        self.assertEqual(report.out_of_order_count, 1)
        self.assertEqual(report.future_timestamps, 1)
        self.assertGreaterEqual(report.malformed_candles, 2)

        # Pure stale feed check
        stale = [make_candle(now - timedelta(hours=2), Timeframe.M1, 2650, 2651, 2649, 2650.5)]
        _, stale_report = validate_m1_series(stale, now, expected_symbol="XAUUSD", max_age_seconds=300)
        self.assertFalse(stale_report.is_valid)
        self.assertTrue(any("stale" in e.lower() for e in stale_report.errors))

    def test_broker_offset_auto_verification_and_drift_warning(self):
        now = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)
        broker_utc_plus_2 = now.timestamp() + 2 * 3600 - 4.0
        offset_s, source, warn = estimate_broker_utc_offset(broker_utc_plus_2, now)
        self.assertEqual(offset_s, 7200)
        self.assertEqual(source, "auto_verified")
        self.assertIsNone(warn)

        # Wrong configured offset flags future warning
        offset_bad, source_bad, warn_bad = estimate_broker_utc_offset(
            broker_utc_plus_2, now, configured_offset_hours=0.0
        )
        self.assertEqual(offset_bad, 0)
        self.assertEqual(source_bad, "configured")
        self.assertIsNotNone(warn_bad)
        self.assertIn("future", warn_bad.lower())


if __name__ == "__main__":
    unittest.main()
