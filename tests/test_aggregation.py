"""Tests for M1-to-M15 and M1-to-H1 candle aggregation."""

from datetime import datetime, timedelta, timezone
import unittest

from gold_profit_chaser.domain.models import Timeframe
from gold_profit_chaser.providers.aggregation import derive_series_from_m1
from tests.test_helpers import make_candle


class AggregationTests(unittest.TestCase):
    def test_exact_m1_to_m15_ohlcv_aggregation(self):
        start = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)
        m1 = []
        for i in range(15):
            o = 2600.0 + i
            c = o + 0.5
            h = c + (5.0 if i == 7 else 0.2)
            l = o - (4.0 if i == 3 else 0.2)
            m1.append(make_candle(start + timedelta(minutes=i), Timeframe.M1, o, h, l, c, tick_volume=10 + i, spread=15 + (i % 5)))

        # Reference time exactly at 12:15 UTC -> 12:00 M15 candle is completed.
        series = derive_series_from_m1(m1, start + timedelta(minutes=15))
        self.assertEqual(len(series.m1_completed), 15)
        self.assertEqual(len(series.m15_completed), 1)
        bar = series.m15_completed[0]
        self.assertEqual(bar.open_time, start)
        self.assertEqual(bar.open, m1[0].open)
        self.assertEqual(bar.close, m1[-1].close)
        self.assertEqual(bar.high, max(c.high for c in m1))
        self.assertEqual(bar.low, min(c.low for c in m1))
        self.assertEqual(bar.tick_volume, sum(c.tick_volume for c in m1))
        self.assertEqual(bar.spread, max(c.spread for c in m1))
        self.assertEqual(bar.source_m1_count, 15)
        self.assertEqual(bar.expected_m1_count, 15)

    def test_excludes_unfinished_m1_m15_and_h1_candles(self):
        start = datetime(2026, 12, 23, 10, 0, tzinfo=timezone.utc)
        # 77 M1 bars: 10:00..11:15 completed plus 11:16 in-progress
        m1 = [
            make_candle(start + timedelta(minutes=i), Timeframe.M1, 2600 + i, 2601 + i, 2599 + i, 2600.5 + i)
            for i in range(77)
        ]
        # Current time = 11:16:30 -> 11:16 M1 unfinished; 11:15 M1 sits in unfinished 11:15 M15; 11:00 H1 unfinished.
        ref = datetime(2026, 12, 23, 11, 16, 30, tzinfo=timezone.utc)
        series = derive_series_from_m1(m1, ref)
        self.assertEqual(series.m1_incomplete_dropped, 1)
        self.assertEqual(series.m15_incomplete_dropped, 1)
        self.assertEqual(series.h1_incomplete_dropped, 1)
        self.assertEqual(len(series.h1_completed), 1)
        self.assertEqual(series.h1_completed[0].open_time, start)
        self.assertEqual(series.h1_completed[0].source_m1_count, 60)
        self.assertEqual(len(series.m15_completed), 5)
        self.assertEqual(series.m15_completed[-1].open_time, datetime(2026, 12, 23, 11, 0, tzinfo=timezone.utc))

    def test_rejects_incomplete_confirmation_m15_candle(self):
        start = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)
        # First M15 complete (15/15); second M15 missing 2 minutes (13/15)
        m1 = [make_candle(start + timedelta(minutes=i), Timeframe.M1, 2600, 2601, 2599, 2600.5) for i in range(15)]
        m1 += [make_candle(start + timedelta(minutes=15 + i), Timeframe.M1, 2600, 2601, 2599, 2600.5) for i in range(13)]
        series = derive_series_from_m1(
            m1,
            start + timedelta(minutes=30),
            min_m1_per_m15_warmup=12,
            min_m1_per_m15_confirmation=15,
        )
        # Incomplete tail candle dropped so confirmation never uses missing-minute bar
        self.assertEqual(len(series.m15_completed), 1)
        self.assertGreaterEqual(series.m15_gaps_rejected, 1)


if __name__ == "__main__":
    unittest.main()
