"""Tests for faithful BUY/SELL strategy conditions, filters, and 10-min reassessment."""

from dataclasses import replace
from datetime import datetime, timezone
import unittest

from gold_profit_chaser.config import GPCConfig
from gold_profit_chaser.domain.models import (
    DataQualityReport,
    ReassessmentStatus,
    SignalDirection,
    SignalRecord,
    Timeframe,
)
from gold_profit_chaser.strategy.trend_pullback import TrendPullbackStrategy
from tests.test_helpers import (
    build_h1_series,
    build_m15_pullback_series,
    build_valid_derived_series,
    make_candle,
    make_market_snapshot,
)


class StrategyTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)
        self.cfg = GPCConfig(
            max_spread_points=60.0,
            atr_min_price=0.5,
            atr_max_price=35.0,
            rsi_buy_min=50.0,
            rsi_buy_max=75.0,
            rsi_sell_min=25.0,
            rsi_sell_max=50.0,
        )
        self.strategy = TrendPullbackStrategy(self.cfg)
        self.ok_quality = DataQualityReport(is_valid=True, raw_count=15000, valid_count=15000)

    def test_valid_buy_setup_passes_all_7_conditions(self):
        series = build_valid_derived_series(self.now, direction="UP")
        market = make_market_snapshot(self.now, bid=series.m15_completed[-1].close, ask=series.m15_completed[-1].close + 0.25)
        decision = self.strategy.evaluate(series, market, self.ok_quality)
        self.assertEqual(decision.direction, SignalDirection.BUY, msg=decision.reason)
        self.assertTrue(all(c.passed for c in decision.buy_conditions))
        self.assertIsNotNone(decision.setup_id)
        self.assertIn("XAUUSD-BUY-", decision.setup_id)
        # Re-evaluating exact same completed candles yields identical dedupe_key
        decision2 = self.strategy.evaluate(series, market, self.ok_quality)
        self.assertEqual(decision.dedupe_key, decision2.dedupe_key)

    def test_valid_sell_setup_exact_inverse(self):
        series = build_valid_derived_series(self.now, direction="DOWN")
        market = make_market_snapshot(self.now, bid=series.m15_completed[-1].close - 0.25, ask=series.m15_completed[-1].close)
        decision = self.strategy.evaluate(series, market, self.ok_quality)
        self.assertEqual(decision.direction, SignalDirection.SELL, msg=decision.reason)
        self.assertTrue(all(c.passed for c in decision.sell_conditions))
        self.assertIn("XAUUSD-SELL-", decision.setup_id)

    def test_conflicting_h1_trend_produces_no_signal(self):
        # H1 bearish while M15 setup is bullish -> NO SIGNAL
        series = replace(
            build_valid_derived_series(self.now, direction="UP"),
            h1_completed=build_h1_series(self.now, 230, direction="DOWN"),
        )
        market = make_market_snapshot(self.now, bid=2650.0, ask=2650.25)
        decision = self.strategy.evaluate(series, market, self.ok_quality)
        self.assertIsNone(decision.direction)
        self.assertIn("NO SIGNAL", decision.reason)

    def test_spread_filter_blocks_signal(self):
        series = build_valid_derived_series(self.now, direction="UP")
        wide_spread = make_market_snapshot(self.now, bid=2650.0, ask=2651.50)  # 150 pts > 60 pts max
        decision = self.strategy.evaluate(series, wide_spread, self.ok_quality)
        self.assertIsNone(decision.direction)
        q_check = [c for c in decision.buy_conditions if c.key == "quality_filters"][0]
        self.assertFalse(q_check.passed)

    def test_atr_volatility_filter_blocks_dead_and_extreme_market(self):
        series = build_valid_derived_series(self.now, direction="UP")
        market = make_market_snapshot(self.now, bid=2650.0, ask=2650.20)
        strict_low = TrendPullbackStrategy(replace(self.cfg, atr_min_price=10.0, atr_max_price=35.0))
        d_low = strict_low.evaluate(series, market, self.ok_quality)
        self.assertIsNone(d_low.direction)
        self.assertFalse([c for c in d_low.buy_conditions if c.key == "m15_atr14"][0].passed)

        strict_high = TrendPullbackStrategy(replace(self.cfg, atr_min_price=0.1, atr_max_price=1.0))
        d_high = strict_high.evaluate(series, market, self.ok_quality)
        self.assertIsNone(d_high.direction)
        self.assertFalse([c for c in d_high.buy_conditions if c.key == "m15_atr14"][0].passed)

    def test_invalid_data_produces_no_signal(self):
        series = build_valid_derived_series(self.now, direction="UP")
        bad_q = DataQualityReport(is_valid=False, errors=("M1 data is stale",))
        market = make_market_snapshot(self.now)
        decision = self.strategy.evaluate(series, market, bad_q)
        self.assertIsNone(decision.direction)
        self.assertIn("stale", decision.reason.lower())

    def test_reassessment_detects_still_valid_and_invalidated(self):
        up_series = build_valid_derived_series(self.now, direction="UP")
        up_market = make_market_snapshot(self.now, bid=up_series.m15_completed[-1].close, ask=up_series.m15_completed[-1].close + 0.2)
        dec = self.strategy.evaluate(up_series, up_market, self.ok_quality)
        self.assertEqual(dec.direction, SignalDirection.BUY)
        sig = SignalRecord(
            setup_id=dec.setup_id,
            dedupe_key=dec.dedupe_key,
            symbol="XAUUSD",
            direction=SignalDirection.BUY,
            reference_price=up_series.m15_completed[-1].close,
            confirmation_time_utc=self.now,
            h1_candle_time_utc=up_series.h1_completed[-1].open_time,
            m15_candle_time_utc=up_series.m15_completed[-1].open_time,
            reason=dec.reason,
            indicators=dec.indicators.to_dict(),
        )
        ok_res = self.strategy.reassess(sig, up_series, up_market, self.ok_quality)
        self.assertEqual(ok_res.status, ReassessmentStatus.STILL_VALID)

        # Flip H1 trend down -> setup MUST be invalidated
        flipped = replace(up_series, h1_completed=build_h1_series(self.now, 230, direction="DOWN"))
        inv_res = self.strategy.reassess(sig, flipped, up_market, self.ok_quality)
        self.assertEqual(inv_res.status, ReassessmentStatus.INVALIDATED)

    def test_pullback_invalidating_swing_low_rejects_buy(self):
        m15 = list(build_m15_pullback_series(self.now, direction="UP", count=64))
        # Smash pullback candle low far below prior swing low
        bad_pb = m15[-3]
        m15[-3] = make_candle(bad_pb.open_time, Timeframe.M15, bad_pb.open, bad_pb.high, bad_pb.low - 40.0, bad_pb.close)
        series = replace(build_valid_derived_series(self.now, direction="UP"), m15_completed=tuple(m15))
        market = make_market_snapshot(self.now, bid=m15[-1].close, ask=m15[-1].close + 0.2)
        dec = self.strategy.evaluate(series, market, self.ok_quality)
        self.assertIsNone(dec.direction)
        pb_check = [c for c in dec.buy_conditions if c.key == "m15_pullback_structure"][0]
        self.assertFalse(pb_check.passed)


if __name__ == "__main__":
    unittest.main()
