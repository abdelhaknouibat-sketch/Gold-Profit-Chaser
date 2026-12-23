"""Faithful implementation of the Gold Profit Chaser XAUUSD strategy.

BUY conditions (ALL required on COMPLETED candles only):
  1. Completed H1 candle closes above H1 EMA 200.
  2. H1 EMA 50 is above H1 EMA 200.
  3. M15 price pulls back toward M15 EMA 20 without invalidating bullish swing structure.
  4. Completed bullish M15 candle closes above the previous completed M15 candle's high.
  5. M15 RSI 14 supports bullish momentum (configured range, default 50.0..72.0).
  6. M15 ATR 14 confirms suitable market volatility (within configured min/max).
  7. Spread, data-quality, volatility, and indicator-validity filters all pass.

SELL conditions apply the EXACT inverse.
If conditions are incomplete, conflicting, or invalid -> NO SIGNAL.
No SL/TP calculation or trade execution is performed here.
"""

from __future__ import annotations

import hashlib
import math
from typing import Optional, Sequence, Tuple

from ..config import GPCConfig
from ..domain.models import (
    Candle,
    ConditionCheck,
    DataQualityReport,
    DerivedSeries,
    IndicatorSnapshot,
    MarketSnapshot,
    ReassessmentResult,
    ReassessmentStatus,
    SignalDirection,
    SignalRecord,
    StrategyDecision,
    iso_utc,
    utc_now,
)
from .indicators import IndicatorError, atr_wilder_series, ema_series, rsi_wilder_series


def _find_swing_lows(candles: Sequence[Candle], pivot: int) -> list[Tuple[int, float]]:
    swings: list[Tuple[int, float]] = []
    if len(candles) < 2 * pivot + 1:
        return swings
    for i in range(pivot, len(candles) - pivot):
        val = candles[i].low
        left_ok = all(val < candles[j].low for j in range(i - pivot, i))
        right_ok = all(val <= candles[j].low for j in range(i + 1, i + pivot + 1))
        if left_ok and right_ok:
            swings.append((i, val))
    return swings


def _find_swing_highs(candles: Sequence[Candle], pivot: int) -> list[Tuple[int, float]]:
    swings: list[Tuple[int, float]] = []
    if len(candles) < 2 * pivot + 1:
        return swings
    for i in range(pivot, len(candles) - pivot):
        val = candles[i].high
        left_ok = all(val > candles[j].high for j in range(i - pivot, i))
        right_ok = all(val >= candles[j].high for j in range(i + 1, i + pivot + 1))
        if left_ok and right_ok:
            swings.append((i, val))
    return swings


def build_setup_identity(
    symbol: str,
    direction: SignalDirection,
    h1_candle: Candle,
    m15_confirm_candle: Candle,
) -> Tuple[str, str]:
    """Generate a deterministic dedupe_key and unique human-readable setup_id.

    Keying strictly on (symbol, direction, confirmation M15 bar UTC open time)
    guarantees an old M15 confirmation candle can NEVER be emitted twice across
    repeated 2-minute evaluation cycles or process restarts.
    """
    m15_stamp = iso_utc(m15_confirm_candle.open_time) or ""
    h1_stamp = iso_utc(h1_candle.open_time) or ""
    dedupe_key = f"{symbol}:{direction.value}:M15:{m15_stamp}"
    digest = hashlib.sha256(f"{dedupe_key}|H1:{h1_stamp}".encode("utf-8")).hexdigest()[:8]
    compact_time = m15_confirm_candle.open_time.strftime("%Y%m%dT%H%MZ")
    setup_id = f"GPC-{symbol}-{direction.value}-{compact_time}-{digest}"
    return setup_id, dedupe_key


class TrendPullbackStrategy:
    """XAUUSD H1 EMA50/200 trend + M15 EMA20 pullback confirmation strategy."""

    def __init__(self, config: GPCConfig) -> None:
        self.config = config
        self.config.validate()

    def _compute_snapshot(
        self,
        series: DerivedSeries,
        market: Optional[MarketSnapshot],
    ) -> IndicatorSnapshot:
        cfg = self.config
        h1 = series.h1_completed
        m15 = series.m15_completed

        if len(h1) < cfg.min_h1_candles:
            raise IndicatorError(
                f"Insufficient completed H1 candles: {len(h1)} available, {cfg.min_h1_candles} required."
            )
        if len(m15) < cfg.min_m15_candles:
            raise IndicatorError(
                f"Insufficient completed M15 candles: {len(m15)} available, {cfg.min_m15_candles} required."
            )

        h1_closes = [c.close for c in h1]
        h1_ema50_list = ema_series(h1_closes, cfg.h1_ema_fast)
        h1_ema200_list = ema_series(h1_closes, cfg.h1_ema_slow)
        h1_ema50 = h1_ema50_list[-1]
        h1_ema200 = h1_ema200_list[-1]
        if h1_ema50 is None or h1_ema200 is None:
            raise IndicatorError("H1 EMA 50/200 could not be computed.")

        m15_closes = [c.close for c in m15]
        m15_ema20_list = ema_series(m15_closes, cfg.m15_ema_period)
        m15_rsi14_list = rsi_wilder_series(m15_closes, cfg.m15_rsi_period)
        m15_atr14_list = atr_wilder_series(m15, cfg.m15_atr_period)

        m15_ema20 = m15_ema20_list[-1]
        m15_rsi14 = m15_rsi14_list[-1]
        m15_atr14 = m15_atr14_list[-1]
        if m15_ema20 is None or m15_rsi14 is None or m15_atr14 is None:
            raise IndicatorError("M15 EMA20 / RSI14 / ATR14 could not be computed.")

        for name, val in (
            ("h1_ema50", h1_ema50),
            ("h1_ema200", h1_ema200),
            ("m15_ema20", m15_ema20),
            ("m15_rsi14", m15_rsi14),
            ("m15_atr14", m15_atr14),
        ):
            if not math.isfinite(val):
                raise IndicatorError(f"Non-finite indicator value for {name}: {val!r}.")

        # Pullback window: completed M15 candles ending with the candle immediately before confirmation
        # (and checking the confirmation candle's own low/high as well in case the sweep-and-close occurred together).
        confirm = m15[-1]
        prev = m15[-2]
        pb_start = max(0, len(m15) - 1 - cfg.pullback_lookback_candles)
        pullback_slice = m15[pb_start:-1]  # candles right before confirmation
        pullback_slice_incl_confirm = m15[pb_start:]

        # Prior swing structure is taken strictly BEFORE the pullback window so we check
        # whether the pullback invalidated the established swing low/high.
        swing_end = pb_start
        swing_start = max(0, swing_end - cfg.swing_lookback_candles)
        prior_window = m15[swing_start:swing_end]

        swing_lows = _find_swing_lows(prior_window, cfg.swing_pivot_bars)
        swing_highs = _find_swing_highs(prior_window, cfg.swing_pivot_bars)

        prior_swing_low = swing_lows[-1][1] if swing_lows else (min(c.low for c in prior_window) if prior_window else None)
        prior_swing_high = swing_highs[-1][1] if swing_highs else (max(c.high for c in prior_window) if prior_window else None)

        pullback_low = min(c.low for c in pullback_slice_incl_confirm) if pullback_slice_incl_confirm else confirm.low
        pullback_high = max(c.high for c in pullback_slice_incl_confirm) if pullback_slice_incl_confirm else confirm.high

        tol = cfg.ema20_pullback_tolerance_atr * m15_atr14

        # Check BUY pullback: at least one candle in pullback window (or confirmation candle)
        # came down toward M15 EMA 20 (low <= ema20_at_bar + tolerance) and closed/recovered cleanly.
        buy_touched = False
        for offset, bar in enumerate(pullback_slice_incl_confirm):
            idx = pb_start + offset
            bar_ema = m15_ema20_list[idx]
            if bar_ema is not None and bar.low <= bar_ema + tol:
                buy_touched = True
                break
        # Also ensure price actually pulled back from a higher level (not purely stuck far below EMA20).
        if buy_touched and pullback_slice:
            recent_max_high = max(c.high for c in pullback_slice)
            if recent_max_high < (m15_ema20 - tol):
                buy_touched = False

        # Check SELL pullback (exact inverse): at least one candle rose toward M15 EMA 20
        # (high >= ema20_at_bar - tolerance).
        sell_touched = False
        for offset, bar in enumerate(pullback_slice_incl_confirm):
            idx = pb_start + offset
            bar_ema = m15_ema20_list[idx]
            if bar_ema is not None and bar.high >= bar_ema - tol:
                sell_touched = True
                break
        if sell_touched and pullback_slice:
            recent_min_low = min(c.low for c in pullback_slice)
            if recent_min_low > (m15_ema20 + tol):
                sell_touched = False

        return IndicatorSnapshot(
            h1_time_utc=h1[-1].open_time,
            h1_close=h1[-1].close,
            h1_ema50=h1_ema50,
            h1_ema200=h1_ema200,
            m15_time_utc=confirm.open_time,
            m15_open=confirm.open,
            m15_high=confirm.high,
            m15_low=confirm.low,
            m15_close=confirm.close,
            m15_prev_high=prev.high,
            m15_prev_low=prev.low,
            m15_ema20=m15_ema20,
            m15_rsi14=m15_rsi14,
            m15_atr14=m15_atr14,
            m15_prior_swing_low=prior_swing_low,
            m15_prior_swing_high=prior_swing_high,
            m15_pullback_low=pullback_low,
            m15_pullback_high=pullback_high,
            m15_ema20_pullback_touched_buy=buy_touched,
            m15_ema20_pullback_touched_sell=sell_touched,
            spread_points=market.spread_points if market else None,
            spread_price=market.spread_price if market else None,
        )

    def evaluate(
        self,
        series: DerivedSeries,
        market: Optional[MarketSnapshot],
        data_quality: DataQualityReport,
    ) -> StrategyDecision:
        """Evaluate BUY and SELL conditions on completed candles."""
        cfg = self.config

        if not data_quality.is_valid:
            return StrategyDecision(
                direction=None,
                setup_id=None,
                dedupe_key=None,
                reason="NO SIGNAL: Market data quality validation failed — " + "; ".join(data_quality.errors),
            )

        try:
            snap = self._compute_snapshot(series, market)
        except IndicatorError as exc:
            return StrategyDecision(
                direction=None,
                setup_id=None,
                dedupe_key=None,
                reason=f"NO SIGNAL: {exc}",
            )

        h1_last = series.h1_completed[-1]
        m15_confirm = series.m15_completed[-1]
        m15_prev = series.m15_completed[-2]

        # Shared ATR volatility & signal-quality checks
        atr_ok = cfg.atr_min_price <= snap.m15_atr14 <= cfg.atr_max_price
        spread_ok = True
        spread_detail = "Unavailable"
        if market is None:
            spread_ok = False
            spread_detail = "No live bid/ask quote"
        else:
            max_ratio_ok = (market.spread_price <= snap.m15_atr14 * cfg.max_spread_to_atr_ratio) if snap.m15_atr14 > 0 else False
            pts_ok = market.spread_points <= cfg.max_spread_points
            spread_ok = pts_ok and max_ratio_ok
            spread_detail = (
                f"{market.spread_points:.1f} pts (${market.spread_price:.3f}); "
                f"limit {cfg.max_spread_points:.1f} pts & {cfg.max_spread_to_atr_ratio:.0%} ATR"
            )
        completeness_ok = (
            m15_confirm.source_m1_count >= cfg.min_m1_per_m15_confirmation
            and m15_prev.source_m1_count >= cfg.min_m1_per_m15_confirmation
            and h1_last.source_m1_count >= cfg.min_m1_per_h1_confirmation
        )
        filters_ok = bool(data_quality.is_valid and spread_ok and completeness_ok)

        # ---- BUY (7 required conditions) ----
        buy_swing_intact = (
            snap.m15_prior_swing_low is not None
            and snap.m15_pullback_low is not None
            and snap.m15_pullback_low > snap.m15_prior_swing_low
        )
        buy_pullback_ok = snap.m15_ema20_pullback_touched_buy and buy_swing_intact
        buy_conditions = (
            ConditionCheck(
                key="h1_close_ema200",
                label="H1 close above EMA 200",
                passed=snap.h1_close > snap.h1_ema200,
                value=f"{snap.h1_close:.2f} vs {snap.h1_ema200:.2f}",
                requirement="H1 close > H1 EMA 200",
            ),
            ConditionCheck(
                key="h1_ema50_ema200",
                label="H1 EMA 50 above EMA 200",
                passed=snap.h1_ema50 > snap.h1_ema200,
                value=f"{snap.h1_ema50:.2f} vs {snap.h1_ema200:.2f}",
                requirement="H1 EMA 50 > H1 EMA 200",
            ),
            ConditionCheck(
                key="m15_pullback_structure",
                label="M15 pullback to EMA 20 (structure intact)",
                passed=buy_pullback_ok,
                value=(
                    f"EMA20={snap.m15_ema20:.2f}, PB low={snap.m15_pullback_low:.2f}, "
                    f"Swing low={snap.m15_prior_swing_low:.2f}"
                    if snap.m15_prior_swing_low is not None and snap.m15_pullback_low is not None
                    else "Swing structure unavailable"
                ),
                requirement="Touched EMA 20 band & low > prior swing low",
                detail=f"touched={snap.m15_ema20_pullback_touched_buy}, swing_intact={buy_swing_intact}",
            ),
            ConditionCheck(
                key="m15_confirm_candle",
                label="Bullish M15 close above prev high",
                passed=m15_confirm.is_bullish and (m15_confirm.close > m15_prev.high),
                value=f"O={m15_confirm.open:.2f} C={m15_confirm.close:.2f} vs prevH={m15_prev.high:.2f}",
                requirement="close > open and close > prev high",
            ),
            ConditionCheck(
                key="m15_rsi14",
                label="RSI 14 bullish momentum",
                passed=cfg.rsi_buy_min <= snap.m15_rsi14 <= cfg.rsi_buy_max,
                value=f"{snap.m15_rsi14:.2f}",
                requirement=f"{cfg.rsi_buy_min:.1f} <= RSI14 <= {cfg.rsi_buy_max:.1f}",
            ),
            ConditionCheck(
                key="m15_atr14",
                label="ATR 14 volatility suitable",
                passed=atr_ok,
                value=f"{snap.m15_atr14:.3f}",
                requirement=f"{cfg.atr_min_price:.2f} <= ATR14 <= {cfg.atr_max_price:.2f}",
            ),
            ConditionCheck(
                key="quality_filters",
                label="Spread, data & completeness filters",
                passed=filters_ok,
                value=spread_detail,
                requirement=f"valid data, spread OK, M15 bars={cfg.min_m1_per_m15_confirmation}/15, H1>={cfg.min_m1_per_h1_confirmation}/60",
                detail=(
                    f"m15_bars={m15_confirm.source_m1_count}/{m15_prev.source_m1_count}, "
                    f"h1_bars={h1_last.source_m1_count}"
                ),
            ),
        )

        # ---- SELL (exact inverse, 7 required conditions) ----
        sell_swing_intact = (
            snap.m15_prior_swing_high is not None
            and snap.m15_pullback_high is not None
            and snap.m15_pullback_high < snap.m15_prior_swing_high
        )
        sell_pullback_ok = snap.m15_ema20_pullback_touched_sell and sell_swing_intact
        sell_conditions = (
            ConditionCheck(
                key="h1_close_ema200",
                label="H1 close below EMA 200",
                passed=snap.h1_close < snap.h1_ema200,
                value=f"{snap.h1_close:.2f} vs {snap.h1_ema200:.2f}",
                requirement="H1 close < H1 EMA 200",
            ),
            ConditionCheck(
                key="h1_ema50_ema200",
                label="H1 EMA 50 below EMA 200",
                passed=snap.h1_ema50 < snap.h1_ema200,
                value=f"{snap.h1_ema50:.2f} vs {snap.h1_ema200:.2f}",
                requirement="H1 EMA 50 < H1 EMA 200",
            ),
            ConditionCheck(
                key="m15_pullback_structure",
                label="M15 pullback to EMA 20 (structure intact)",
                passed=sell_pullback_ok,
                value=(
                    f"EMA20={snap.m15_ema20:.2f}, PB high={snap.m15_pullback_high:.2f}, "
                    f"Swing high={snap.m15_prior_swing_high:.2f}"
                    if snap.m15_prior_swing_high is not None and snap.m15_pullback_high is not None
                    else "Swing structure unavailable"
                ),
                requirement="Touched EMA 20 band & high < prior swing high",
                detail=f"touched={snap.m15_ema20_pullback_touched_sell}, swing_intact={sell_swing_intact}",
            ),
            ConditionCheck(
                key="m15_confirm_candle",
                label="Bearish M15 close below prev low",
                passed=m15_confirm.is_bearish and (m15_confirm.close < m15_prev.low),
                value=f"O={m15_confirm.open:.2f} C={m15_confirm.close:.2f} vs prevL={m15_prev.low:.2f}",
                requirement="close < open and close < prev low",
            ),
            ConditionCheck(
                key="m15_rsi14",
                label="RSI 14 bearish momentum",
                passed=cfg.rsi_sell_min <= snap.m15_rsi14 <= cfg.rsi_sell_max,
                value=f"{snap.m15_rsi14:.2f}",
                requirement=f"{cfg.rsi_sell_min:.1f} <= RSI14 <= {cfg.rsi_sell_max:.1f}",
            ),
            ConditionCheck(
                key="m15_atr14",
                label="ATR 14 volatility suitable",
                passed=atr_ok,
                value=f"{snap.m15_atr14:.3f}",
                requirement=f"{cfg.atr_min_price:.2f} <= ATR14 <= {cfg.atr_max_price:.2f}",
            ),
            ConditionCheck(
                key="quality_filters",
                label="Spread, data & completeness filters",
                passed=filters_ok,
                value=spread_detail,
                requirement=f"valid data, spread OK, M15 bars={cfg.min_m1_per_m15_confirmation}/15, H1>={cfg.min_m1_per_h1_confirmation}/60",
                detail=(
                    f"m15_bars={m15_confirm.source_m1_count}/{m15_prev.source_m1_count}, "
                    f"h1_bars={h1_last.source_m1_count}"
                ),
            ),
        )

        buy_all = all(c.passed for c in buy_conditions)
        sell_all = all(c.passed for c in sell_conditions)

        if buy_all and sell_all:
            return StrategyDecision(
                direction=None,
                setup_id=None,
                dedupe_key=None,
                reason="NO SIGNAL: Conflicting BUY and SELL conditions satisfied.",
                buy_conditions=buy_conditions,
                sell_conditions=sell_conditions,
                indicators=snap,
            )

        if buy_all:
            setup_id, dedupe_key = build_setup_identity(cfg.symbol, SignalDirection.BUY, h1_last, m15_confirm)
            return StrategyDecision(
                direction=SignalDirection.BUY,
                setup_id=setup_id,
                dedupe_key=dedupe_key,
                reason=(
                    f"All 7 BUY conditions satisfied on completed M15 bar {iso_utc(m15_confirm.open_time)} "
                    f"(H1 bullish above EMA200, EMA50>EMA200, M15 pullback held swing low, bullish break above {m15_prev.high:.2f}, "
                    f"RSI14={snap.m15_rsi14:.1f}, ATR14={snap.m15_atr14:.2f})."
                ),
                buy_conditions=buy_conditions,
                sell_conditions=sell_conditions,
                indicators=snap,
            )

        if sell_all:
            setup_id, dedupe_key = build_setup_identity(cfg.symbol, SignalDirection.SELL, h1_last, m15_confirm)
            return StrategyDecision(
                direction=SignalDirection.SELL,
                setup_id=setup_id,
                dedupe_key=dedupe_key,
                reason=(
                    f"All 7 SELL conditions satisfied on completed M15 bar {iso_utc(m15_confirm.open_time)} "
                    f"(H1 bearish below EMA200, EMA50<EMA200, M15 pullback held swing high, bearish break below {m15_prev.low:.2f}, "
                    f"RSI14={snap.m15_rsi14:.1f}, ATR14={snap.m15_atr14:.2f})."
                ),
                buy_conditions=buy_conditions,
                sell_conditions=sell_conditions,
                indicators=snap,
            )

        buy_passed = sum(1 for c in buy_conditions if c.passed)
        sell_passed = sum(1 for c in sell_conditions if c.passed)
        failed_side = buy_conditions if buy_passed >= sell_passed else sell_conditions
        side_name = "BUY" if buy_passed >= sell_passed else "SELL"
        missing = [c.label for c in failed_side if not c.passed]
        return StrategyDecision(
            direction=None,
            setup_id=None,
            dedupe_key=None,
            reason=(
                f"NO SIGNAL: BUY {buy_passed}/7, SELL {sell_passed}/7. "
                f"Closest ({side_name}) missing: {', '.join(missing[:3])}"
                + ("..." if len(missing) > 3 else "")
            ),
            buy_conditions=buy_conditions,
            sell_conditions=sell_conditions,
            indicators=snap,
        )

    def reassess(
        self,
        signal: SignalRecord,
        series: DerivedSeries,
        market: Optional[MarketSnapshot],
        data_quality: DataQualityReport,
    ) -> ReassessmentResult:
        """Reassess a previously emitted setup (called every 10 minutes)."""
        now = utc_now()
        if not data_quality.is_valid:
            return ReassessmentResult(
                setup_id=signal.setup_id,
                timestamp_utc=now,
                status=ReassessmentStatus.ERROR,
                summary="Could not reassess setup due to invalid/stale market data.",
                details={"errors": list(data_quality.errors)},
            )
        try:
            snap = self._compute_snapshot(series, market)
        except IndicatorError as exc:
            return ReassessmentResult(
                setup_id=signal.setup_id,
                timestamp_utc=now,
                status=ReassessmentStatus.ERROR,
                summary=f"Indicator error during reassessment: {exc}",
            )

        current_price = market.mid if market else snap.m15_close
        prior_swing = signal.indicators.get("m15_prior_swing_low") if signal.direction == SignalDirection.BUY else signal.indicators.get("m15_prior_swing_high")

        invalidations: list[str] = []
        warnings: list[str] = []

        if signal.direction == SignalDirection.BUY:
            if snap.h1_close < snap.h1_ema200 or snap.h1_ema50 < snap.h1_ema200:
                invalidations.append("H1 trend flipped below EMA 200 or EMA 50 < EMA 200")
            if prior_swing is not None and snap.m15_close < float(prior_swing):
                invalidations.append(f"M15 close ({snap.m15_close:.2f}) broke prior swing low ({float(prior_swing):.2f})")
            if snap.m15_rsi14 < 45.0:
                warnings.append(f"RSI 14 softened to {snap.m15_rsi14:.1f}")
            if current_price < snap.m15_ema20:
                warnings.append(f"Price ({current_price:.2f}) slipped below M15 EMA 20 ({snap.m15_ema20:.2f})")
        else:
            if snap.h1_close > snap.h1_ema200 or snap.h1_ema50 > snap.h1_ema200:
                invalidations.append("H1 trend flipped above EMA 200 or EMA 50 > EMA 200")
            if prior_swing is not None and snap.m15_close > float(prior_swing):
                invalidations.append(f"M15 close ({snap.m15_close:.2f}) broke prior swing high ({float(prior_swing):.2f})")
            if snap.m15_rsi14 > 55.0:
                warnings.append(f"RSI 14 lifted to {snap.m15_rsi14:.1f}")
            if current_price > snap.m15_ema20:
                warnings.append(f"Price ({current_price:.2f}) moved above M15 EMA 20 ({snap.m15_ema20:.2f})")

        if not (self.config.atr_min_price <= snap.m15_atr14 <= self.config.atr_max_price):
            warnings.append(f"ATR 14 ({snap.m15_atr14:.2f}) moved outside normal volatility band")

        if invalidations:
            status = ReassessmentStatus.INVALIDATED
            summary = "Setup INVALIDATED: " + "; ".join(invalidations)
        elif warnings:
            status = ReassessmentStatus.WEAKENING
            summary = "Setup WEAKENING: " + "; ".join(warnings)
        else:
            status = ReassessmentStatus.STILL_VALID
            summary = (
                f"Setup STILL VALID: H1 {snap.h1_trend}, price {current_price:.2f}, "
                f"M15 EMA20 {snap.m15_ema20:.2f}, RSI14 {snap.m15_rsi14:.1f}, ATR14 {snap.m15_atr14:.2f}."
            )

        return ReassessmentResult(
            setup_id=signal.setup_id,
            timestamp_utc=now,
            status=status,
            summary=summary,
            details={
                "current_price": round(current_price, 3),
                "h1_trend": snap.h1_trend,
                "m15_ema20": round(snap.m15_ema20, 3),
                "m15_rsi14": round(snap.m15_rsi14, 2),
                "m15_atr14": round(snap.m15_atr14, 3),
                "invalidations": invalidations,
                "warnings": warnings,
            },
        )
