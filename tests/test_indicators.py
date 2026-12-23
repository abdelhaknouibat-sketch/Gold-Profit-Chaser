"""Tests for EMA, Wilder RSI 14, and Wilder ATR 14 indicator calculations."""

from datetime import datetime, timedelta, timezone
import unittest

from gold_profit_chaser.domain.models import Timeframe
from gold_profit_chaser.strategy.indicators import (
    IndicatorError,
    atr_wilder,
    ema,
    ema_series,
    rsi_wilder,
)
from tests.test_helpers import make_candle


class IndicatorTests(unittest.TestCase):
    def test_ema_sma_seeded_exact_values(self):
        values = [10.0, 11.0, 12.0, 13.0, 14.0]
        series = ema_series(values, 3)
        self.assertEqual(series[:2], [None, None])
        # Seed SMA(3) of [10, 11, 12] = 11.0; alpha = 2/4 = 0.5
        self.assertAlmostEqual(series[2], 11.0, places=6)
        self.assertAlmostEqual(series[3], 12.0, places=6)
        self.assertAlmostEqual(series[4], 13.0, places=6)
        self.assertAlmostEqual(ema(values, 3), 13.0, places=6)

    def test_ema_insufficient_data_returns_none(self):
        self.assertIsNone(ema([1.0, 2.0], 5))

    def test_rsi_extremes_and_flat_market(self):
        rising = [100.0 + i for i in range(20)]
        self.assertAlmostEqual(rsi_wilder(rising, 14), 100.0, places=4)
        falling = [100.0 - i for i in range(20)]
        self.assertAlmostEqual(rsi_wilder(falling, 14), 0.0, places=4)
        flat = [2650.0] * 20
        self.assertAlmostEqual(rsi_wilder(flat, 14), 50.0, places=4)
        self.assertIsNone(rsi_wilder([1.0, 2.0, 3.0], 14))

    def test_atr_accounts_for_gaps(self):
        start = datetime(2026, 12, 23, 0, 0, tzinfo=timezone.utc)
        bars = []
        # 15 candles with constant range 2.0, then a jump gap creating larger TR
        for i in range(15):
            bars.append(make_candle(start + timedelta(minutes=15 * i), Timeframe.M15, 2600, 2601, 2599, 2600))
        self.assertAlmostEqual(atr_wilder(bars, 14), 2.0, places=6)
        bars.append(make_candle(start + timedelta(minutes=15 * 15), Timeframe.M15, 2610, 2612, 2608, 2611))
        # TR = max(4, |2612-2600|, |2608-2600|) = 12.0 -> Wilder ATR = (2*13 + 12)/14
        expected = (2.0 * 13 + 12.0) / 14.0
        self.assertAlmostEqual(atr_wilder(bars, 14), expected, places=6)

    def test_rejects_nan_and_inf_inputs(self):
        with self.assertRaises(IndicatorError):
            ema([1.0, float("nan"), 3.0], 2)
        with self.assertRaises(IndicatorError):
            rsi_wilder([1.0, float("inf"), 3.0], 2)


if __name__ == "__main__":
    unittest.main()
