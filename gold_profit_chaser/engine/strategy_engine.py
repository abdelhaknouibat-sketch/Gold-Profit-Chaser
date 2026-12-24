"""Real Gold Profit Chaser strategy engine orchestrator.

Executes the full GOLD M1 -> (M15, H1) market-analysis loop every 2 minutes,
generates deduplicated BUY/SELL signals, delivers them through GPC's own
Telegram integration, and reassesses active setups every 10 minutes.

No mock market data is used in production. If MT5, GOLD, historical data,
or strategy initialization fails, the engine transitions to Error with the
diagnostic reason instead of reporting Running.
"""

from __future__ import annotations

from datetime import datetime, timedelta
import logging
import math
import threading
import time
from typing import Any, Callable, Optional

from ..config import GPCConfig
from ..domain.models import (
    DeliveryResult,
    DeliveryStatus,
    EngineState,
    EvaluationStatus,
    MarketSnapshot,
    ReassessmentStatus,
    SignalDirection,
    SignalRecord,
    iso_utc,
    utc_now,
)
from ..integration.signal_adapter import GPCSignalAdapter, SignalTextAdapter
from ..integration.telegram_client import TelegramClient
from ..providers.aggregation import derive_series_from_m1
from ..providers.mt5_provider import (
    MT5DisconnectedError,
    MT5Error,
    MT5MarketDataProvider,
    MarketDataBackend,
)
from ..providers.validator import validate_m1_series
from ..storage.persistence import PersistenceStore
from ..strategy.trend_pullback import TrendPullbackStrategy
from ..strategy.sl_tp import SLTPCalculationError, calculate_sl_tp

log = logging.getLogger(__name__)


class EngineInitializationError(RuntimeError):
    """Raised when a required startup dependency prevents Running state."""


class GoldProfitChaserEngine:
    """Complete, production strategy engine connected to the GPC dashboard."""

    def __init__(
        self,
        config: GPCConfig,
        bridge: Any,
        store: PersistenceStore,
        telegram_client: TelegramClient,
        *,
        provider: Optional[MarketDataBackend] = None,
        strategy: Optional[TrendPullbackStrategy] = None,
        signal_adapter: Optional[SignalTextAdapter] = None,
        clock_fn: Callable[[], datetime] = utc_now,
    ) -> None:
        self.config = config
        self.bridge = bridge
        self.store = store
        self.telegram = telegram_client
        self.provider: MarketDataBackend = (
            provider if provider is not None else MT5MarketDataProvider(config)
        )
        self.strategy: Optional[TrendPullbackStrategy] = strategy
        self.adapter: SignalTextAdapter = (
            signal_adapter if signal_adapter is not None else GPCSignalAdapter()
        )
        self._clock = clock_fn
        self._consecutive_reconnect_failures = 0
        self._last_successful_analysis_utc: Optional[datetime] = None

    def _set_state(
        self,
        state: EngineState,
        message: str,
        *,
        error: Optional[str] = None,
        strategy_available: Optional[bool] = None,
    ) -> None:
        self.bridge.set_system_status(
            state.value,
            mode="GPC GOLD Strategy Engine (M1 -> M15/H1)",
            message=message,
            strategy_available=strategy_available,
            last_error=error,
        )

    def _validate_and_initialize(self) -> None:
        self._set_state(
            EngineState.INITIALIZING,
            "Validating configuration, strategy engine, persistence, and integrations...",
            strategy_available=False,
        )
        self.bridge.log(
            "INFO",
            "Engine initializing (GOLD only, M1 source -> derived M15/H1).",
        )
        self.config.validate()

        if self.strategy is None:
            self.strategy = TrendPullbackStrategy(self.config)

        signal_info = self.adapter.format_info()
        self.bridge.state.update(
            symbol=self.config.symbol,
            timeframe="M1 → M15 / H1",
            cycle_interval_seconds=self.config.evaluation_interval_seconds,
            reassessment_interval_seconds=self.config.reassessment_interval_seconds,
            signal_contract=signal_info,
            strategy_available=True,
        )

        # Validate Telegram configuration without blocking unless required.
        tg_status = self.telegram.check_connection()

        if not tg_status.get("configured"):
            msg = (
                "Telegram not configured. Signals will be stored locally "
                "in SQLite until credentials are saved."
            )
            self.bridge.state.update(
                telegram_configured=False,
                telegram_status="Not configured",
                telegram_last_result=msg,
            )
            if self.config.require_telegram_on_start:
                raise EngineInitializationError(
                    "Telegram credentials are required on start "
                    "(GPC_REQUIRE_TELEGRAM_ON_START=true), "
                    "but no bot token/chat ID is configured."
                )
            self.bridge.log("WARNING", msg)

        elif tg_status.get("ok"):
            self.bridge.state.update(
                telegram_configured=True,
                telegram_status="Connected",
                telegram_last_result=tg_status.get("detail"),
                telegram_last_attempt_at=iso_utc(self._clock()),
            )
            self.bridge.log(
                "INFO",
                f"Telegram verified: {tg_status.get('detail')}",
            )

        else:
            detail = tg_status.get("detail") or "Telegram verification failed."
            self.bridge.state.update(
                telegram_configured=True,
                telegram_status="Verification failed",
                telegram_last_result=detail,
                telegram_last_attempt_at=iso_utc(self._clock()),
            )
            if self.config.require_telegram_on_start:
                raise EngineInitializationError(
                    f"Telegram startup verification failed: {detail}"
                )
            self.bridge.log(
                "WARNING",
                f"Telegram verification failed (engine will still analyze): {detail}",
            )

    def _connect_and_prepare_data(self) -> tuple[MarketSnapshot, Any, Any]:
        """Connect MT5, verify GOLD, and fetch/validate initial M1 history."""
        self._set_state(
            EngineState.CONNECTING,
            f"Connecting to MetaTrader 5 and preparing {self.config.symbol} M1 data...",
            strategy_available=True,
        )
        self.bridge.publish_connection(
            connected=False,
            broker=None,
            server=None,
            symbol=self.config.symbol,
        )

        self.provider.connect()

        self.bridge.publish_connection(
            connected=True,
            broker=self.provider.broker,
            server=self.provider.server,
            symbol=self.config.symbol,
        )
        self.bridge.log(
            "INFO",
            f"MT5 connected: {self.provider.broker or 'Broker'} / "
            f"{self.provider.server or 'Server'} ({self.config.symbol}).",
        )

        market = self.provider.fetch_market_snapshot()
        raw_candles, offset_seconds, offset_warning = (
            self.provider.fetch_m1_candles(self.config.mt5_m1_fetch_count)
        )

        now = self._clock()
        valid_m1, quality = validate_m1_series(
            raw_candles,
            now,
            expected_symbol=self.config.symbol,
            max_age_seconds=self.config.max_m1_age_seconds,
            max_future_skew_seconds=self.config.max_future_skew_seconds,
            broker_offset_seconds=offset_seconds,
            reject_on_any_malformed=False,
        )

        derived = derive_series_from_m1(
            valid_m1,
            now,
            min_m1_per_m15_warmup=self.config.min_m1_per_m15_warmup,
            min_m1_per_m15_confirmation=self.config.min_m1_per_m15_confirmation,
            min_m1_per_h1_warmup=self.config.min_m1_per_h1_warmup,
            min_m1_per_h1_confirmation=self.config.min_m1_per_h1_confirmation,
        )

        self.bridge.update_market(
            price=market.mid,
            bid=market.bid,
            ask=market.ask,
            spread_points=market.spread_points,
            spread_price=market.spread_price,
            timestamp=iso_utc(market.tick_time_utc),
            source="MT5 LIVE",
            broker=market.broker,
            server=market.server,
            timeframe="M1 → M15 / H1",
            available=quality.is_valid,
            broker_offset_seconds=market.broker_offset_seconds,
            broker_offset_source=market.offset_source,
            broker_offset_warning=offset_warning or market.offset_warning,
            data_quality=quality.to_dict(),
            series_summary=derived.summary(),
        )

        if len(derived.h1_completed) < self.config.min_h1_candles:
            raise EngineInitializationError(
                f"Insufficient derived completed H1 candles "
                f"({len(derived.h1_completed)}/{self.config.min_h1_candles}) "
                f"from {len(raw_candles)} M1 bars. Ensure MT5 history for "
                f"{self.config.symbol} is loaded "
                "(Tools -> Options -> Charts -> Max bars in chart >= 50000)."
            )

        if len(derived.m15_completed) < self.config.min_m15_candles:
            raise EngineInitializationError(
                f"Insufficient derived completed M15 candles "
                f"({len(derived.m15_completed)}/{self.config.min_m15_candles}) "
                f"from {len(raw_candles)} M1 bars."
            )

        if not quality.is_valid and not quality.market_likely_closed:
            raise EngineInitializationError(
                "Initial GOLD M1 market data failed validation: "
                + "; ".join(quality.errors)
            )

        if quality.market_likely_closed:
            self.bridge.log(
                "WARNING",
                "Market appears closed (weekend/stale feed); engine started "
                "safely and will emit NO SIGNAL until fresh data arrives.",
            )

        self._consecutive_reconnect_failures = 0
        return market, quality, derived

    def _attempt_reconnect(self, stop_event: threading.Event) -> bool:
        """Safely reconnect to MT5 with bounded exponential backoff."""
        self.bridge.publish_connection(
            connected=False,
            broker=None,
            server=None,
            symbol=self.config.symbol,
        )
        self._set_state(
            EngineState.CONNECTING,
            "MT5 connection lost. Attempting automatic recovery...",
            strategy_available=True,
        )

        max_attempts = max(1, self.config.mt5_connect_retries)

        for attempt in range(1, max_attempts + 1):
            if stop_event.is_set():
                return False

            self.bridge.log(
                "WARNING",
                f"MT5 reconnect attempt {attempt}/{max_attempts}...",
            )

            try:
                self.provider.connect()
                self.bridge.publish_connection(
                    connected=True,
                    broker=self.provider.broker,
                    server=self.provider.server,
                    symbol=self.config.symbol,
                )
                self._consecutive_reconnect_failures = 0
                self.bridge.log(
                    "INFO",
                    "MT5 connection recovered successfully.",
                )
                return True

            except Exception as exc:
                self.bridge.log(
                    "WARNING",
                    f"MT5 reconnect attempt {attempt} failed: {exc}",
                )
                delay = min(
                    self.config.mt5_reconnect_max_seconds,
                    self.config.mt5_reconnect_base_seconds
                    * (2 ** (attempt - 1)),
                )
                if stop_event.wait(delay):
                    return False

        self._consecutive_reconnect_failures += 1
        return False

    def _deliver_signal(self, signal: SignalRecord) -> DeliveryResult:
        """Validate, throttle, persist, and deliver a qualified GPC signal."""

        # 1. Validate Entry, SL and TP.
        if not self._has_valid_risk_levels(signal):
            return DeliveryResult(
                status=DeliveryStatus.FAILED,
                attempts=0,
                error=(
                    "Signal has missing or invalid stop-loss/take-profit "
                    "values; delivery blocked."
                ),
            )

        # 2. Format the complete message using GPC's own formatter.
        try:
            payload = self.adapter.format_signal(signal)
        except (ValueError, TypeError) as exc:
            return DeliveryResult(
                status=DeliveryStatus.FAILED,
                attempts=0,
                error=f"GPC signal formatting failed: {exc}",
            )

        signal.payload_preview = payload

        # 3. Check for an existing setup before reserving a delivery slot.
        if self.store.has_dedupe_key(signal.dedupe_key):
            return DeliveryResult(
                status=DeliveryStatus.DUPLICATE_BLOCKED,
                attempts=0,
                error="Duplicate setup blocked by persistent SQLite constraint.",
            )

        # 4. Reserve the persistent 120-second delivery window.
        if not self.store.try_reserve_signal_delivery_slot(
            self._clock(),
            min_interval_seconds=120.0,
        ):
            return DeliveryResult(
                status=DeliveryStatus.RATE_LIMITED,
                attempts=0,
                error=(
                    "Another trade signal was reserved within "
                    "the previous 120 seconds."
                ),
            )

        # 5. Persist the signal before attempting Telegram delivery.
        if not self.store.try_insert_signal(signal):
            return DeliveryResult(
                status=DeliveryStatus.DUPLICATE_BLOCKED,
                attempts=0,
                error="Duplicate setup blocked by persistent SQLite constraint.",
            )

        self.bridge.log(
            "INFO",
            f"New {signal.direction.value} setup persisted: "
            f"{signal.setup_id} @ {signal.reference_price:.2f}",
        )

        # 6. Send through GPC's own Telegram integration.
        result = self.telegram.send_message(payload)

        # 7. Persist the delivery result.
        self.store.record_delivery_result(signal.setup_id, result)

        signal.delivery_status = result.status
        signal.telegram_message_id = result.message_id
        signal.delivery_attempts = result.attempts
        signal.last_delivery_error = result.error

        # 8. Update dashboard telemetry.
        stats = self.store.delivery_stats()
        self.bridge.state.add_signal(signal.to_dict())

        self.bridge.state.update(
            latest_signal=signal.to_dict(),
            telegram_stats=stats,
            telegram_last_attempt_at=iso_utc(self._clock()),
            telegram_status=(
                "Connected / last delivery accepted"
                if result.status == DeliveryStatus.SENT
                else "Not configured"
                if result.status == DeliveryStatus.SKIPPED_NOT_CONFIGURED
                else "Delivery unknown (timeout)"
                if result.status == DeliveryStatus.DELIVERY_UNKNOWN
                else "Signal rate limited"
                if result.status == DeliveryStatus.RATE_LIMITED
                else "Delivery failed"
            ),
            telegram_last_result=(
                result.error
                or f"Delivered (message_id={result.message_id})"
            ),
        )

        level = (
            "INFO"
            if result.status == DeliveryStatus.SENT
            else "WARNING"
        )

        self.bridge.log(
            level,
            f"Telegram delivery for {signal.setup_id}: "
            f"{result.status.value}"
            + (
                f" ({result.error})"
                if result.error
                else f" (msg_id={result.message_id})"
            ),
        )

        return result

    @staticmethod
    def _has_valid_risk_levels(signal: SignalRecord) -> bool:
        """Reject missing, non-finite, or incorrectly ordered price levels."""
        if signal.stop_loss is None or signal.take_profit is None:
            return False

        values = (
            signal.reference_price,
            signal.stop_loss,
            signal.take_profit,
        )

        if any(
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(float(value))
            or float(value) <= 0
            for value in values
        ):
            return False

        entry = float(signal.reference_price)
        stop_loss = float(signal.stop_loss)
        take_profit = float(signal.take_profit)

        if signal.direction == SignalDirection.BUY:
            return stop_loss < entry < take_profit

        if signal.direction == SignalDirection.SELL:
            return take_profit < entry < stop_loss

        return False

    def _run_due_reassessments(
        self,
        derived: Any,
        market: Optional[MarketSnapshot],
        quality: Any,
    ) -> None:
        """Reassess active sent signals every 10 minutes."""
        assert self.strategy is not None

        now = self._clock()
        interval = self.config.reassessment_interval_seconds
        max_age = self.config.reassessment_max_age_seconds

        for sig in self.store.list_active_signals():
            anchor = sig.last_reassessed_at_utc or sig.created_at_utc
            age_since_created = (now - sig.created_at_utc).total_seconds()

            if age_since_created >= max_age:
                self.store.deactivate_signal(
                    sig.setup_id,
                    f"Monitoring window expired ({max_age // 60}m).",
                )
                self.bridge.log(
                    "INFO",
                    f"Setup {sig.setup_id} monitoring window completed.",
                )
                continue

            elapsed = (now - anchor).total_seconds()
            if elapsed < interval:
                continue

            result = self.strategy.reassess(
                sig,
                derived,
                market,
                quality,
            )
            deactivate = result.status == ReassessmentStatus.INVALIDATED

            self.store.record_reassessment(
                result,
                deactivate=deactivate,
            )
            self.bridge.state.add_reassessment(result.to_dict())

            self.bridge.log(
                "INFO"
                if result.status != ReassessmentStatus.INVALIDATED
                else "WARNING",
                f"Reassessment {sig.setup_id}: "
                f"{result.status.value} — {result.summary}",
            )

            if (
                self.config.notify_reassessments
                and sig.delivery_status == DeliveryStatus.SENT
                and result.status
                in {
                    ReassessmentStatus.INVALIDATED,
                    ReassessmentStatus.WEAKENING,
                }
            ):
                alert_text = self.adapter.format_reassessment(sig, result)
                self.telegram.send_message(alert_text)

    def run_single_cycle(self) -> dict[str, Any]:
        """Execute one complete fresh M1 fetch -> derivation -> strategy cycle."""
        assert self.strategy is not None

        started_monotonic = time.monotonic()
        cycle_ts = self._clock()

        if not self.provider.is_connected():
            raise MT5DisconnectedError("MT5 connection is down.")

        market = self.provider.fetch_market_snapshot()
        raw_candles, offset_seconds, offset_warning = (
            self.provider.fetch_m1_candles(self.config.mt5_m1_fetch_count)
        )
        now = self._clock()

        valid_m1, quality = validate_m1_series(
            raw_candles,
            now,
            expected_symbol=self.config.symbol,
            max_age_seconds=self.config.max_m1_age_seconds,
            max_future_skew_seconds=self.config.max_future_skew_seconds,
            broker_offset_seconds=offset_seconds,
            reject_on_any_malformed=False,
        )

        derived = derive_series_from_m1(
            valid_m1,
            now,
            min_m1_per_m15_warmup=self.config.min_m1_per_m15_warmup,
            min_m1_per_m15_confirmation=self.config.min_m1_per_m15_confirmation,
            min_m1_per_h1_warmup=self.config.min_m1_per_h1_warmup,
            min_m1_per_h1_confirmation=self.config.min_m1_per_h1_confirmation,
        )

        self.bridge.update_market(
            price=market.mid,
            bid=market.bid,
            ask=market.ask,
            spread_points=market.spread_points,
            spread_price=market.spread_price,
            timestamp=iso_utc(market.tick_time_utc),
            source="MT5 LIVE",
            broker=market.broker,
            server=market.server,
            timeframe="M1 → M15 / H1",
            available=quality.is_valid,
            broker_offset_seconds=market.broker_offset_seconds,
            broker_offset_source=market.offset_source,
            broker_offset_warning=offset_warning or market.offset_warning,
            data_quality=quality.to_dict(),
            series_summary=derived.summary(),
        )

        decision = self.strategy.evaluate(derived, market, quality)

        duration_ms = (time.monotonic() - started_monotonic) * 1000.0
        indicators_dict = (
            decision.indicators.to_dict()
            if decision.indicators
            else {}
        )
        trend = (
            decision.indicators.h1_trend
            if decision.indicators
            else "Unavailable"
        )

        buy_checks = [c.to_dict() for c in decision.buy_conditions]
        sell_checks = [c.to_dict() for c in decision.sell_conditions]

        eval_status = EvaluationStatus.NO_SIGNAL
        signal_emitted = False
        reason = decision.reason

        if not quality.is_valid:
            eval_status = EvaluationStatus.INVALID_DATA

        elif (
            decision.direction is not None
            and decision.setup_id
            and decision.dedupe_key
        ):
            if self.store.has_dedupe_key(decision.dedupe_key):
                eval_status = EvaluationStatus.DUPLICATE_SIGNAL
                reason = (
                    "Duplicate setup suppressed (already recorded): "
                    f"{decision.setup_id}"
                )

            elif self.bridge.signal_generation_paused:
                eval_status = EvaluationStatus.NO_SIGNAL
                reason = (
                    "Setup qualified but engine is paused; "
                    "signal suppressed."
                )

            else:
                h1_last = derived.h1_completed[-1]
                m15_confirm = derived.m15_completed[-1]

                try:
                    levels = calculate_sl_tp(
                        decision.direction,
                        decision.indicators,
                        market,
                        self.config,
                    )
                except SLTPCalculationError as exc:
                    eval_status = EvaluationStatus.INVALID_DATA
                    reason = (
                        "Qualified setup suppressed because "
                        f"SL/TP calculation failed: {exc}"
                    )
                    self.bridge.log("WARNING", reason)

                else:
                    sig = SignalRecord(
                        setup_id=decision.setup_id,
                        dedupe_key=decision.dedupe_key,
                        symbol=self.config.symbol,
                        direction=decision.direction,
                        reference_price=m15_confirm.close,
                        stop_loss=levels.stop_loss,
                        take_profit=levels.take_profit,
                        confirmation_time_utc=(
                            m15_confirm.open_time + timedelta(minutes=15)
                        ),
                        h1_candle_time_utc=h1_last.open_time,
                        m15_candle_time_utc=m15_confirm.open_time,
                        reason=decision.reason,
                        indicators=indicators_dict,
                        created_at_utc=now,
                        updated_at_utc=now,
                    )

                    delivery = self._deliver_signal(sig)

                    if delivery.status == DeliveryStatus.DUPLICATE_BLOCKED:
                        eval_status = EvaluationStatus.DUPLICATE_SIGNAL
                        reason = (
                            f"Duplicate setup suppressed: {sig.setup_id}"
                        )

                    elif delivery.status == DeliveryStatus.RATE_LIMITED:
                        eval_status = EvaluationStatus.RATE_LIMITED
                        reason = (
                            delivery.error
                            or "Trade signal delivery rate limit reached."
                        )

                    elif delivery.status in {
                        DeliveryStatus.FAILED,
                        DeliveryStatus.DELIVERY_UNKNOWN,
                    }:
                        eval_status = EvaluationStatus.SIGNAL_DELIVERY_FAILED
                        signal_emitted = True
                        reason = (
                            f"{sig.direction.value} signal saved "
                            f"({sig.setup_id}), Telegram: "
                            f"{delivery.status.value} ({delivery.error})"
                        )

                    else:
                        eval_status = EvaluationStatus.SIGNAL_EMITTED
                        signal_emitted = True
                        reason = (
                            f"{sig.direction.value} signal emitted: "
                            f"{sig.setup_id}"
                        )

        self.store.record_evaluation(
            timestamp_utc=cycle_ts,
            status=eval_status.value,
            direction=(
                decision.direction.value
                if decision.direction
                else None
            ),
            setup_id=decision.setup_id,
            timeframe="M1 → M15 / H1",
            trend=trend,
            reason=reason,
            duration_ms=duration_ms,
            indicators=indicators_dict,
            buy_conditions=buy_checks,
            sell_conditions=sell_checks,
            data_quality=quality.to_dict(),
        )

        buy_passed = sum(1 for c in decision.buy_conditions if c.passed)
        sell_passed = sum(1 for c in decision.sell_conditions if c.passed)

        buy_summary = (
            f"{buy_passed}/{len(decision.buy_conditions)} passed"
            if decision.buy_conditions
            else "Not evaluated"
        )
        sell_summary = (
            f"{sell_passed}/{len(decision.sell_conditions)} passed"
            if decision.sell_conditions
            else "Not evaluated"
        )

        next_at = now + timedelta(
            seconds=self.config.evaluation_interval_seconds
        )

        if quality.is_valid:
            self._last_successful_analysis_utc = now

        self.bridge.publish_analysis(
            timeframe="M1 → M15 / H1",
            timestamp=iso_utc(now),
            trend=trend,
            indicators=indicators_dict,
            evaluation=(
                f"{decision.direction.value} Signal"
                if signal_emitted and decision.direction
                else "Duplicate Blocked"
                if eval_status == EvaluationStatus.DUPLICATE_SIGNAL
                else "Rate Limited"
                if eval_status == EvaluationStatus.RATE_LIMITED
                else "Invalid Data"
                if eval_status == EvaluationStatus.INVALID_DATA
                else "No Setup"
            ),
            buy_conditions=buy_summary,
            sell_conditions=sell_summary,
            buy_checks=buy_checks,
            sell_checks=sell_checks,
            reason=reason,
            next_cycle_at=iso_utc(next_at),
            last_successful_analysis_at=iso_utc(
                self._last_successful_analysis_utc
            ),
            duration_ms=round(duration_ms, 1),
            evaluation_status=eval_status.value,
        )

        self._run_due_reassessments(derived, market, quality)

        return {
            "status": eval_status.value,
            "direction": (
                decision.direction.value
                if decision.direction
                else None
            ),
            "setup_id": decision.setup_id,
            "signal_emitted": signal_emitted,
            "reason": reason,
            "duration_ms": round(duration_ms, 1),
        }

    def run(self, stop_event: threading.Event) -> None:
        """Main blocking worker loop controlled by EngineController."""
        try:
            self._validate_and_initialize()

            if stop_event.is_set():
                return

            self._connect_and_prepare_data()

            if stop_event.is_set():
                return

            started_at = iso_utc(self._clock())

            self.bridge.state.update(
                started_at=started_at,
                active_setups_count=len(self.store.list_active_signals()),
                telegram_stats=self.store.delivery_stats(),
                last_error=None,
            )

            self._set_state(
                EngineState.RUNNING,
                f"Engine running: evaluating {self.config.symbol} every "
                f"{self.config.evaluation_interval_seconds}s "
                f"(reassessing active setups every "
                f"{self.config.reassessment_interval_seconds}s).",
                strategy_available=True,
                error=None,
            )

            self.bridge.log(
                "INFO",
                "Strategy engine transitioned to Running.",
            )

            while not stop_event.is_set():
                cycle_started = time.monotonic()

                if self.bridge.signal_generation_paused:
                    self.bridge.state.update(
                        next_cycle_at=iso_utc(
                            self._clock() + timedelta(seconds=1)
                        ),
                        strategy_evaluation="Paused",
                        signal_reason=(
                            "Engine is paused. Strategy evaluations and "
                            "signal generation are halted."
                        ),
                    )
                    stop_event.wait(0.5)
                    continue

                try:
                    outcome = self.run_single_cycle()

                    self.bridge.state.update(
                        last_error=None,
                        active_setups_count=len(
                            self.store.list_active_signals()
                        ),
                    )

                    if (
                        self.bridge.state.snapshot().get("system_status")
                        != EngineState.RUNNING.value
                        and not self.bridge.signal_generation_paused
                    ):
                        self._set_state(
                            EngineState.RUNNING,
                            f"Engine running ({outcome['status']}).",
                            strategy_available=True,
                        )

                except MT5DisconnectedError as exc:
                    self.bridge.state.update(
                        market_data_available=False,
                        last_error=str(exc),
                        next_cycle_at=None,
                    )
                    self.bridge.log(
                        "ERROR",
                        f"MT5 disconnected: {exc}",
                    )

                    if not self._attempt_reconnect(stop_event):
                        if stop_event.is_set():
                            break

                        raise MT5Error(
                            "Could not recover MT5 connection after "
                            f"{self.config.mt5_connect_retries} attempts: {exc}"
                        ) from exc

                    continue

                except Exception as exc:
                    self.bridge.state.update(
                        last_error=str(exc),
                        market_data_available=False,
                    )
                    self.bridge.log(
                        "ERROR",
                        f"Evaluation cycle error: {exc}",
                    )

                    self.store.record_evaluation(
                        timestamp_utc=self._clock(),
                        status=EvaluationStatus.ENGINE_ERROR.value,
                        direction=None,
                        setup_id=None,
                        timeframe="M1 → M15 / H1",
                        trend="Unavailable",
                        reason=f"Engine evaluation error: {exc}",
                        duration_ms=(
                            time.monotonic() - cycle_started
                        ) * 1000.0,
                    )

                    self._set_state(
                        EngineState.ERROR,
                        f"Evaluation error: {exc}",
                        strategy_available=True,
                        error=str(exc),
                    )

                    if stop_event.wait(
                        min(
                            15.0,
                            float(self.config.evaluation_interval_seconds),
                        )
                    ):
                        break

                    continue

                elapsed = time.monotonic() - cycle_started
                remaining = max(
                    0.2,
                    self.config.evaluation_interval_seconds - elapsed,
                )
                next_at = self._clock() + timedelta(seconds=remaining)

                self.bridge.state.update(
                    next_cycle_at=iso_utc(next_at)
                )
                stop_event.wait(remaining)

        except Exception as exc:
            self.bridge.state.update(
                mt5_connected=False,
                market_data_available=False,
                next_cycle_at=None,
                last_error=str(exc),
            )

            self._set_state(
                EngineState.ERROR,
                f"Engine failed to run: {exc}",
                strategy_available=self.strategy is not None,
                error=str(exc),
            )

            self.bridge.log(
                "ERROR",
                f"Fatal engine error: {exc}",
            )
            raise

        finally:
            try:
                self.provider.close()
            except Exception:
                pass

            self.bridge.publish_connection(
                connected=False,
                broker=None,
                server=None,
                symbol=self.config.symbol,
            )
            self.bridge.state.update(next_cycle_at=None)