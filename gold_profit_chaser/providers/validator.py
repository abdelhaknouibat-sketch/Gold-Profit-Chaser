"""Market data validation for live ticks and M1 candle series.

Preserves FeedValidator for tick-level validation and adds strict batch
validation for M1 candle histories (completeness, OHLC integrity, duplicates,
out-of-order, future timestamps, staleness, and broker UTC offset checks).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
import math
from typing import Iterable, Optional, Sequence, Tuple

from ..domain.models import Candle, DataQualityReport, Source, Tick, Timeframe, ensure_utc

log = logging.getLogger(__name__)


class FeedValidator:
    """Accepts or rejects events and decides whether analysis may run.

    accept_* returns None if accepted, otherwise the rejection reason.
    """

    def __init__(self, source: Source, max_age: float = 5.0, recovery_ticks: int = 3,
                 expected_symbol: str = "XAUUSD") -> None:
        self.source = source
        self.expected_symbol = expected_symbol
        self.max_age = timedelta(seconds=max_age)
        self.recovery_ticks = recovery_ticks
        self.healthy = False  # starts paused
        self._streak = 0
        self._last_tick: Optional[Tick] = None
        self._last_candle: dict[Timeframe, datetime] = {}

    def _common(self, event, time: Optional[datetime], prices: Sequence[float]) -> Optional[str]:
        if event.symbol != self.expected_symbol:
            return "wrong symbol"
        if event.source is not self.source:
            return "wrong source"
        if time is None or time.utcoffset() is None:
            return "missing timezone"
        if not all(isinstance(p, (int, float)) and not isinstance(p, bool) and math.isfinite(p) and p > 0
                   for p in prices):
            return "invalid price"
        return None

    def _reject(self, reason: str) -> str:
        log.warning("Rejected market data: %s", reason)
        return reason

    def check(self, now: datetime) -> bool:
        """Call regularly, so silence also pauses analysis."""
        last = self._last_tick
        if last and now - last.time > self.max_age:
            if self.healthy:
                log.warning("Feed stale: analysis paused")
            self.healthy, self._streak = False, 0
        return self.healthy

    def accept_tick(self, tick: Tick, now: datetime) -> Optional[str]:
        self.check(now)
        reason = self._common(tick, tick.time, (tick.bid, tick.ask))
        if reason:
            return self._reject(reason)
        if tick.ask < tick.bid:
            return self._reject("ask below bid")
        if now - tick.time > self.max_age:
            return self._reject("stale")
        if tick.time - now > timedelta(seconds=1):
            return self._reject("timestamp in future")
        if tick == self._last_tick:
            return self._reject("duplicate")
        if self._last_tick and tick.time < self._last_tick.time:
            return self._reject("out of order")
        self._last_tick = tick
        self._streak += 1
        if self._streak >= self.recovery_ticks:
            self.healthy = True
        return None

    def accept_candle(self, c: Candle, now: datetime) -> Optional[str]:
        reason = self._common(c, c.open_time, (c.open, c.high, c.low, c.close))
        if reason:
            return self._reject(reason)
        if c.low > min(c.open, c.close) or c.high < max(c.open, c.close):
            return self._reject("inconsistent OHLC")
        if int(c.open_time.timestamp()) % c.timeframe.value != 0:
            return self._reject("misaligned time")
        if c.open_time + timedelta(seconds=c.timeframe.value) > now:
            return self._reject("incomplete candle")
        last = self._last_candle.get(c.timeframe)
        if last and c.open_time <= last:
            return self._reject("duplicate or out of order")
        self._last_candle[c.timeframe] = c.open_time
        return None


def _is_valid_positive_price(value: object) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
        and float(value) > 0.0
    )


def estimate_broker_utc_offset(
    raw_server_epoch: float,
    now_utc: datetime,
    *,
    configured_offset_hours: Optional[float] = None,
    max_drift_seconds: float = 180.0,
) -> Tuple[int, str, Optional[str]]:
    """Determine and verify the MT5 broker-server offset relative to UTC.

    MT5 encodes broker server wall-clock time as if it were a Unix epoch.
    When `configured_offset_hours` is provided, we validate it against the
    observed tick delta and surface a warning if drift looks inconsistent
    (e.g., broker DST shift). When omitted (auto), we infer the nearest
    15-minute offset if within a fresh-market delta (<= 14.5h) and otherwise
    warn clearly that the offset could not be freshly confirmed.
    """
    now_ts = ensure_utc(now_utc).timestamp()
    raw_delta = raw_server_epoch - now_ts

    if configured_offset_hours is not None:
        offset_seconds = int(round(configured_offset_hours * 3600.0))
        adjusted_age = now_ts - (raw_server_epoch - offset_seconds)
        warning: Optional[str] = None
        if adjusted_age < -max_drift_seconds:
            warning = (
                f"Configured broker UTC offset ({configured_offset_hours:+.2f}h) places tick "
                f"{abs(adjusted_age):.0f}s in the future. Verify GPC_MT5_SERVER_UTC_OFFSET_HOURS."
            )
        elif adjusted_age > 3600 and abs(raw_delta) <= 14.5 * 3600:
            nearest_15m = int(round(raw_delta / 900.0) * 900)
            if abs(nearest_15m - offset_seconds) >= 1800:
                warning = (
                    f"Broker tick looks {adjusted_age / 60:.0f}m old with configured offset "
                    f"{configured_offset_hours:+.2f}h; observed offset suggests {nearest_15m / 3600.0:+.2f}h "
                    "(possible broker DST change or closed market)."
                )
        return offset_seconds, "configured", warning

    # Auto-detect nearest 15-minute timezone offset when tick looks recent enough.
    if abs(raw_delta) <= 14.5 * 3600.0:
        nearest_hour_quarter = int(round(raw_delta / 900.0) * 900)
        residual = now_ts - (raw_server_epoch - nearest_hour_quarter)
        if abs(residual) <= max_drift_seconds:
            return nearest_hour_quarter, "auto_verified", None
        return (
            nearest_hour_quarter,
            "auto_estimated",
            f"Latest tick differs from rounded offset {nearest_hour_quarter / 3600.0:+.2f}h by "
            f"{residual:.0f}s (market may be quiet/closed or broker offset shifted). "
            "Set GPC_MT5_SERVER_UTC_OFFSET_HOURS explicitly to lock it.",
        )

    return (
        0,
        "unverified_default_utc",
        f"Could not auto-verify broker UTC offset (raw delta {raw_delta / 3600.0:+.2f}h exceeds ±14.5h); "
        "market may be closed or clock skewed. Defaulting to UTC (0h) for inspection.",
    )


def validate_m1_series(
    candles: Iterable[Candle],
    now_utc: datetime,
    *,
    expected_symbol: str = "XAUUSD",
    max_age_seconds: float = 300.0,
    max_future_skew_seconds: float = 10.0,
    broker_offset_seconds: int = 0,
    reject_on_any_malformed: bool = True,
) -> Tuple[Tuple[Candle, ...], DataQualityReport]:
    """Validate an M1 candle batch strictly before strategy derivation.

    Rejects wrong symbols, missing timezones, non-finite/non-positive prices,
    inconsistent OHLC, negative volumes/spread, misaligned M1 timestamps,
    future timestamps, duplicate timestamps, out-of-order sequences, and stale
    feeds.
    """
    ref_now = ensure_utc(now_utc)
    errors: list[str] = []
    warnings: list[str] = []
    valid: list[Candle] = []

    raw_count = 0
    duplicate_count = 0
    out_of_order_count = 0
    future_count = 0
    malformed_count = 0
    misaligned_count = 0
    prev_time: Optional[datetime] = None

    for c in candles:
        raw_count += 1
        if c.symbol != expected_symbol:
            malformed_count += 1
            errors.append(f"Unexpected symbol {c.symbol!r}; only {expected_symbol} is permitted.")
            continue
        if c.timeframe != Timeframe.M1:
            malformed_count += 1
            errors.append(f"Expected M1 candle, got {c.timeframe.name}.")
            continue
        if c.open_time is None or c.open_time.utcoffset() is None:
            malformed_count += 1
            errors.append("Candle missing timezone-aware UTC open_time.")
            continue
        ts = ensure_utc(c.open_time)
        if not all(_is_valid_positive_price(v) for v in (c.open, c.high, c.low, c.close)):
            malformed_count += 1
            continue
        if c.high < c.low or c.low > min(c.open, c.close) or c.high < max(c.open, c.close):
            malformed_count += 1
            continue
        if c.tick_volume < 0 or c.real_volume < 0 or c.spread < 0:
            malformed_count += 1
            continue
        if int(ts.timestamp()) % 60 != 0 or ts.microsecond != 0:
            misaligned_count += 1
            continue
        if (ts - ref_now).total_seconds() > max_future_skew_seconds:
            future_count += 1
            continue
        if prev_time is not None:
            if ts == prev_time:
                duplicate_count += 1
                continue
            if ts < prev_time:
                out_of_order_count += 1
                continue

        normalized = Candle(
            symbol=c.symbol,
            timeframe=Timeframe.M1,
            open_time=ts,
            open=float(c.open),
            high=float(c.high),
            low=float(c.low),
            close=float(c.close),
            source=c.source,
            tick_volume=int(c.tick_volume),
            real_volume=int(c.real_volume),
            spread=int(c.spread),
            source_m1_count=1,
            expected_m1_count=1,
        )
        valid.append(normalized)
        prev_time = ts

    if raw_count == 0:
        errors.append("No M1 candles returned.")
    if malformed_count:
        errors.append(f"Rejected {malformed_count} malformed M1 candle(s) (invalid OHLC, price, volume, or timezone).")
    if misaligned_count:
        errors.append(f"Rejected {misaligned_count} misaligned M1 candle timestamp(s).")
    if future_count:
        errors.append(f"Rejected {future_count} future M1 candle timestamp(s) beyond {max_future_skew_seconds:.0f}s skew.")
    if duplicate_count:
        errors.append(f"Rejected {duplicate_count} duplicate M1 candle timestamp(s).")
    if out_of_order_count:
        errors.append(f"Rejected {out_of_order_count} out-of-order M1 candle timestamp(s).")

    latest_time: Optional[datetime] = valid[-1].open_time if valid else None
    latest_age: Optional[float] = None
    market_likely_closed = False
    if latest_time is not None:
        # Age relative to candle close (open_time + 60s) if already closed, else 0 for currently forming bar.
        candle_end = latest_time + timedelta(seconds=60)
        latest_age = max(0.0, (ref_now - candle_end).total_seconds())
        if latest_age > max_age_seconds:
            # Distinguish normal weekend gold market closure (Fri ~22:00 UTC to Sun ~22:00 UTC).
            weekday = ref_now.weekday()
            hour = ref_now.hour
            is_weekend = (weekday == 5) or (weekday == 4 and hour >= 22) or (weekday == 6 and hour < 22)
            market_likely_closed = is_weekend
            suffix = " (XAUUSD weekend market closure likely)" if is_weekend else ""
            errors.append(
                f"M1 market data is stale: latest candle ended {latest_age:.0f}s ago "
                f"(limit {max_age_seconds:.0f}s){suffix}."
            )
    elif raw_count > 0:
        errors.append("No valid M1 candles remained after validation.")

    rejected_count = raw_count - len(valid)
    is_valid = len(valid) > 0 and (len(errors) == 0 if reject_on_any_malformed else (future_count == 0 and latest_age is not None and latest_age <= max_age_seconds))
    # Deduplicate error messages preserving order.
    deduped_errors = tuple(dict.fromkeys(errors))
    if not is_valid and warnings:
        pass

    report = DataQualityReport(
        is_valid=is_valid,
        errors=deduped_errors,
        warnings=tuple(warnings),
        raw_count=raw_count,
        valid_count=len(valid),
        rejected_count=rejected_count,
        duplicate_timestamps=duplicate_count,
        out_of_order_count=out_of_order_count,
        future_timestamps=future_count,
        malformed_candles=malformed_count,
        misaligned_timestamps=misaligned_count,
        latest_m1_time_utc=latest_time,
        latest_age_seconds=latest_age,
        market_likely_closed=market_likely_closed,
        broker_offset_seconds=broker_offset_seconds,
    )
    return tuple(valid), report
