"""Deterministic M1 -> M15 and M1 -> H1 candle aggregation.

GPC reads M1 candles ONLY from MetaTrader 5 and derives M15 and H1 candles
internally from validated, UTC-normalized M1 bars. Unfinished candles (whose
bucket close is after `reference_time_utc`) are strictly excluded so strategy
confirmation never uses an in-progress candle.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Sequence, Tuple

from ..domain.models import Candle, DerivedSeries, Timeframe, ensure_utc


def _floor_utc(dt: datetime, period_seconds: int) -> datetime:
    ts = int(ensure_utc(dt).timestamp())
    floored = ts - (ts % period_seconds)
    return datetime.fromtimestamp(floored, tz=timezone.utc)


def _aggregate_timeframe(
    m1_completed: Sequence[Candle],
    target_tf: Timeframe,
    reference_time_utc: datetime,
    *,
    min_warmup_m1: int,
    min_confirmation_m1: int,
    confirmation_tail: int = 2,
) -> Tuple[Tuple[Candle, ...], int, int]:
    """Aggregate completed M1 bars into completed target-timeframe candles.

    Returns:
        (completed_candles, incomplete_in_progress_dropped, gap_buckets_rejected)
    """
    period_seconds = target_tf.value
    expected_m1 = period_seconds // 60
    ref_utc = ensure_utc(reference_time_utc)

    buckets: dict[datetime, list[Candle]] = defaultdict(list)
    for bar in m1_completed:
        bucket_open = _floor_utc(bar.open_time, period_seconds)
        buckets[bucket_open].append(bar)

    incomplete_dropped = 0
    gaps_rejected = 0
    closed_bars: list[Candle] = []

    for bucket_open in sorted(buckets.keys()):
        bucket_close = bucket_open + timedelta(seconds=period_seconds)
        if bucket_close > ref_utc:
            incomplete_dropped += 1
            continue
        items = sorted(buckets[bucket_open], key=lambda c: c.open_time)
        m1_count = len(items)
        if m1_count < min_warmup_m1:
            gaps_rejected += 1
            continue
        closed_bars.append(
            Candle(
                symbol=items[0].symbol,
                timeframe=target_tf,
                open_time=bucket_open,
                open=items[0].open,
                high=max(c.high for c in items),
                low=min(c.low for c in items),
                close=items[-1].close,
                source=items[0].source,
                tick_volume=sum(c.tick_volume for c in items),
                real_volume=sum(c.real_volume for c in items),
                spread=max(c.spread for c in items),
                source_m1_count=m1_count,
                expected_m1_count=expected_m1,
            )
        )

    # Enforce strict completeness on the latest confirmation candle(s)
    # so we never confirm a trade signal off a candle with missing M1 minutes.
    if confirmation_tail > 0 and min_confirmation_m1 > min_warmup_m1 and closed_bars:
        tail = closed_bars[-confirmation_tail:]
        if any(bar.source_m1_count < min_confirmation_m1 for bar in tail):
            # Drop incomplete tail candles and record them as gap-rejected.
            while closed_bars and closed_bars[-1].source_m1_count < min_confirmation_m1:
                closed_bars.pop()
                gaps_rejected += 1

    return tuple(closed_bars), incomplete_dropped, gaps_rejected


def derive_series_from_m1(
    m1_candles: Sequence[Candle],
    reference_time_utc: datetime,
    *,
    min_m1_per_m15_warmup: int = 12,
    min_m1_per_m15_confirmation: int = 15,
    min_m1_per_h1_warmup: int = 45,
    min_m1_per_h1_confirmation: int = 50,
) -> DerivedSeries:
    """Filter M1 to completed candles and derive completed M15 and H1 series."""
    ref_utc = ensure_utc(reference_time_utc)

    m1_completed: list[Candle] = []
    m1_incomplete_dropped = 0
    for c in sorted(m1_candles, key=lambda bar: ensure_utc(bar.open_time)):
        bar_open = ensure_utc(c.open_time)
        bar_close = bar_open + timedelta(seconds=60)
        if bar_close > ref_utc:
            m1_incomplete_dropped += 1
            continue
        m1_completed.append(c)

    m15_completed, m15_incomplete, m15_gaps = _aggregate_timeframe(
        m1_completed,
        Timeframe.M15,
        ref_utc,
        min_warmup_m1=min_m1_per_m15_warmup,
        min_confirmation_m1=min_m1_per_m15_confirmation,
        confirmation_tail=2,
    )
    h1_completed, h1_incomplete, h1_gaps = _aggregate_timeframe(
        m1_completed,
        Timeframe.H1,
        ref_utc,
        min_warmup_m1=min_m1_per_h1_warmup,
        min_confirmation_m1=min_m1_per_h1_confirmation,
        confirmation_tail=1,
    )

    return DerivedSeries(
        m1_completed=tuple(m1_completed),
        m15_completed=m15_completed,
        h1_completed=h1_completed,
        reference_time_utc=ref_utc,
        m1_incomplete_dropped=m1_incomplete_dropped,
        m15_incomplete_dropped=m15_incomplete,
        h1_incomplete_dropped=h1_incomplete,
        m15_gaps_rejected=m15_gaps,
        h1_gaps_rejected=h1_gaps,
    )
