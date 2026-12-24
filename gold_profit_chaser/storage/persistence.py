"""Thread-safe SQLite persistence for signals, evaluations, reassessments, and logs.

Guarantees duplicate signal prevention across restarts via UNIQUE constraints
on both `setup_id` and `dedupe_key`. Uses WAL mode for reliability on Windows.
"""

from __future__ import annotations

from datetime import datetime
import json
import math
from pathlib import Path
import sqlite3
import threading
from typing import Any, Optional

from ..domain.models import (
    DeliveryResult,
    DeliveryStatus,
    ReassessmentResult,
    ReassessmentStatus,
    SignalDirection,
    SignalRecord,
    ensure_utc,
    iso_utc,
    utc_now,
)


def _parse_dt(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
    return datetime.fromisoformat(normalized)


class PersistenceStore:
    """SQLite storage engine backing signal deduplication and dashboard history."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False, timeout=15.0)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS signals (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    setup_id TEXT NOT NULL UNIQUE,
                    dedupe_key TEXT NOT NULL UNIQUE,
                    symbol TEXT NOT NULL,
                    direction TEXT NOT NULL,
                    reference_price REAL NOT NULL,
                    stop_loss REAL,
                    take_profit REAL,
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

                CREATE TABLE IF NOT EXISTS evaluations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp_utc TEXT NOT NULL,
                    status TEXT NOT NULL,
                    direction TEXT,
                    setup_id TEXT,
                    timeframe TEXT NOT NULL,
                    trend TEXT,
                    reason TEXT NOT NULL,
                    duration_ms REAL,
                    indicators_json TEXT,
                    buy_conditions_json TEXT,
                    sell_conditions_json TEXT,
                    data_quality_json TEXT
                );

                CREATE TABLE IF NOT EXISTS reassessments (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    setup_id TEXT NOT NULL,
                    timestamp_utc TEXT NOT NULL,
                    status TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    details_json TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS delivery_attempts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    setup_id TEXT NOT NULL,
                    timestamp_utc TEXT NOT NULL,
                    status TEXT NOT NULL,
                    attempts INTEGER NOT NULL,
                    message_id TEXT,
                    response_code INTEGER,
                    error TEXT
                );

                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp_utc TEXT NOT NULL,
                    level TEXT NOT NULL,
                    message TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS signal_delivery_gate (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    last_reserved_at_utc TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_signals_active ON signals(active);
                CREATE INDEX IF NOT EXISTS idx_evaluations_ts ON evaluations(timestamp_utc DESC);
                CREATE INDEX IF NOT EXISTS idx_reassessments_setup ON reassessments(setup_id, timestamp_utc DESC);
                CREATE INDEX IF NOT EXISTS idx_events_ts ON events(timestamp_utc DESC);
                """
            )
            signal_columns = {
                row["name"] for row in self._conn.execute("PRAGMA table_info(signals)").fetchall()
            }
            if "stop_loss" not in signal_columns:
                self._conn.execute("ALTER TABLE signals ADD COLUMN stop_loss REAL")
            if "take_profit" not in signal_columns:
                self._conn.execute("ALTER TABLE signals ADD COLUMN take_profit REAL")
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def has_dedupe_key(self, dedupe_key: str) -> bool:
        with self._lock:
            row = self._conn.execute("SELECT 1 FROM signals WHERE dedupe_key = ?", (dedupe_key,)).fetchone()
            return row is not None

    def try_insert_signal(self, signal: SignalRecord) -> bool:
        """Atomically persist a new signal; return False if duplicate setup already exists."""
        with self._lock:
            try:
                self._conn.execute(
                    """
                    INSERT INTO signals (
                        setup_id, dedupe_key, symbol, direction, reference_price, stop_loss, take_profit,
                        confirmation_time_utc, h1_candle_time_utc, m15_candle_time_utc,
                        reason, indicators_json, payload_preview, delivery_status,
                        telegram_message_id, delivery_attempts, last_delivery_error,
                        active, last_reassessed_at_utc, reassessment_count,
                        reassessment_status, reassessment_detail,
                        created_at_utc, updated_at_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        signal.setup_id,
                        signal.dedupe_key,
                        signal.symbol,
                        signal.direction.value,
                        float(signal.reference_price),
                        signal.stop_loss,
                        signal.take_profit,
                        iso_utc(signal.confirmation_time_utc),
                        iso_utc(signal.h1_candle_time_utc),
                        iso_utc(signal.m15_candle_time_utc),
                        signal.reason,
                        json.dumps(signal.indicators, ensure_ascii=False),
                        signal.payload_preview,
                        signal.delivery_status.value,
                        signal.telegram_message_id,
                        signal.delivery_attempts,
                        signal.last_delivery_error,
                        1 if signal.active else 0,
                        iso_utc(signal.last_reassessed_at_utc),
                        signal.reassessment_count,
                        signal.reassessment_status.value if signal.reassessment_status else None,
                        signal.reassessment_detail,
                        iso_utc(signal.created_at_utc),
                        iso_utc(signal.updated_at_utc),
                    ),
                )
                self._conn.commit()
                return True
            except sqlite3.IntegrityError:
                return False

    def try_reserve_signal_delivery_slot(
        self, timestamp_utc: datetime, *, min_interval_seconds: float = 120.0
    ) -> bool:
        """Atomically reserve the persistent signal-delivery window before Telegram send."""
        if (
            isinstance(min_interval_seconds, bool)
            or not isinstance(min_interval_seconds, (int, float))
            or not math.isfinite(float(min_interval_seconds))
            or min_interval_seconds <= 0
        ):
            raise ValueError("min_interval_seconds must be finite and positive.")
        now = ensure_utc(timestamp_utc)
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT last_reserved_at_utc FROM signal_delivery_gate WHERE id = 1"
                ).fetchone()
                if row is not None:
                    last_reserved = _parse_dt(row["last_reserved_at_utc"])
                    if last_reserved is not None:
                        elapsed = (now - ensure_utc(last_reserved)).total_seconds()
                        if elapsed < min_interval_seconds:
                            self._conn.rollback()
                            return False
                self._conn.execute(
                    """
                    INSERT INTO signal_delivery_gate (id, last_reserved_at_utc)
                    VALUES (1, ?)
                    ON CONFLICT(id) DO UPDATE SET last_reserved_at_utc = excluded.last_reserved_at_utc
                    """,
                    (iso_utc(now),),
                )
                self._conn.commit()
                return True
            except Exception:
                self._conn.rollback()
                raise

    def record_delivery_result(self, setup_id: str, result: DeliveryResult) -> None:
        now = iso_utc(utc_now())
        with self._lock:
            self._conn.execute(
                """
                UPDATE signals
                SET delivery_status = ?,
                    telegram_message_id = COALESCE(?, telegram_message_id),
                    delivery_attempts = delivery_attempts + ?,
                    last_delivery_error = ?,
                    updated_at_utc = ?
                WHERE setup_id = ?
                """,
                (
                    result.status.value,
                    result.message_id,
                    int(result.attempts),
                    result.error,
                    now,
                    setup_id,
                ),
            )
            self._conn.execute(
                """
                INSERT INTO delivery_attempts (
                    setup_id, timestamp_utc, status, attempts, message_id, response_code, error
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    setup_id,
                    now,
                    result.status.value,
                    int(result.attempts),
                    result.message_id,
                    result.response_code,
                    result.error,
                ),
            )
            self._conn.commit()

    def _row_to_signal(self, row: sqlite3.Row) -> SignalRecord:
        return SignalRecord(
            setup_id=row["setup_id"],
            dedupe_key=row["dedupe_key"],
            symbol=row["symbol"],
            direction=SignalDirection(row["direction"]),
            reference_price=float(row["reference_price"]),
            stop_loss=float(row["stop_loss"]) if row["stop_loss"] is not None else None,
            take_profit=float(row["take_profit"]) if row["take_profit"] is not None else None,
            confirmation_time_utc=_parse_dt(row["confirmation_time_utc"]) or utc_now(),
            h1_candle_time_utc=_parse_dt(row["h1_candle_time_utc"]) or utc_now(),
            m15_candle_time_utc=_parse_dt(row["m15_candle_time_utc"]) or utc_now(),
            reason=row["reason"],
            indicators=json.loads(row["indicators_json"] or "{}"),
            created_at_utc=_parse_dt(row["created_at_utc"]) or utc_now(),
            updated_at_utc=_parse_dt(row["updated_at_utc"]) or utc_now(),
            delivery_status=DeliveryStatus(row["delivery_status"]),
            telegram_message_id=row["telegram_message_id"],
            delivery_attempts=int(row["delivery_attempts"]),
            last_delivery_error=row["last_delivery_error"],
            payload_preview=row["payload_preview"],
            active=bool(row["active"]),
            last_reassessed_at_utc=_parse_dt(row["last_reassessed_at_utc"]),
            reassessment_count=int(row["reassessment_count"]),
            reassessment_status=ReassessmentStatus(row["reassessment_status"]) if row["reassessment_status"] else None,
            reassessment_detail=row["reassessment_detail"],
        )

    def list_active_signals(self) -> list[SignalRecord]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM signals WHERE active = 1 ORDER BY created_at_utc DESC"
            ).fetchall()
            return [self._row_to_signal(r) for r in rows]

    def list_signals(self, limit: int = 100) -> list[SignalRecord]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM signals ORDER BY id DESC LIMIT ?", (max(1, int(limit)),)
            ).fetchall()
            return [self._row_to_signal(r) for r in rows]

    def record_reassessment(self, result: ReassessmentResult, *, deactivate: bool = False) -> None:
        now = iso_utc(result.timestamp_utc)
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO reassessments (setup_id, timestamp_utc, status, summary, details_json)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    result.setup_id,
                    now,
                    result.status.value,
                    result.summary,
                    json.dumps(result.details, ensure_ascii=False),
                ),
            )
            self._conn.execute(
                """
                UPDATE signals
                SET last_reassessed_at_utc = ?,
                    reassessment_count = reassessment_count + 1,
                    reassessment_status = ?,
                    reassessment_detail = ?,
                    active = CASE WHEN ? THEN 0 ELSE active END,
                    updated_at_utc = ?
                WHERE setup_id = ?
                """,
                (
                    now,
                    result.status.value,
                    result.summary,
                    1 if deactivate else 0,
                    now,
                    result.setup_id,
                ),
            )
            self._conn.commit()

    def deactivate_signal(self, setup_id: str, reason: str) -> None:
        now = iso_utc(utc_now())
        with self._lock:
            self._conn.execute(
                "UPDATE signals SET active = 0, reassessment_detail = ?, updated_at_utc = ? WHERE setup_id = ?",
                (reason, now, setup_id),
            )
            self._conn.commit()

    def list_reassessments(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT setup_id, timestamp_utc, status, summary, details_json FROM reassessments ORDER BY id DESC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
            return [
                {
                    "setup_id": r["setup_id"],
                    "timestamp_utc": r["timestamp_utc"],
                    "status": r["status"],
                    "summary": r["summary"],
                    "details": json.loads(r["details_json"] or "{}"),
                }
                for r in rows
            ]

    def record_evaluation(
        self,
        *,
        timestamp_utc: datetime,
        status: str,
        direction: Optional[str],
        setup_id: Optional[str],
        timeframe: str,
        trend: str,
        reason: str,
        duration_ms: float,
        indicators: Optional[dict[str, Any]] = None,
        buy_conditions: Optional[list[dict[str, Any]]] = None,
        sell_conditions: Optional[list[dict[str, Any]]] = None,
        data_quality: Optional[dict[str, Any]] = None,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO evaluations (
                    timestamp_utc, status, direction, setup_id, timeframe, trend,
                    reason, duration_ms, indicators_json, buy_conditions_json,
                    sell_conditions_json, data_quality_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    iso_utc(timestamp_utc),
                    status,
                    direction,
                    setup_id,
                    timeframe,
                    trend,
                    reason,
                    round(duration_ms, 2),
                    json.dumps(indicators or {}, ensure_ascii=False),
                    json.dumps(buy_conditions or [], ensure_ascii=False),
                    json.dumps(sell_conditions or [], ensure_ascii=False),
                    json.dumps(data_quality or {}, ensure_ascii=False),
                ),
            )
            self._conn.commit()

    def list_evaluations(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT timestamp_utc, status, direction, setup_id, timeframe, trend,
                       reason, duration_ms, indicators_json, buy_conditions_json,
                       sell_conditions_json, data_quality_json
                FROM evaluations ORDER BY id DESC LIMIT ?
                """,
                (max(1, int(limit)),),
            ).fetchall()
            out = []
            for r in rows:
                out.append(
                    {
                        "timestamp": r["timestamp_utc"],
                        "status": r["status"],
                        "direction": r["direction"],
                        "setup_id": r["setup_id"],
                        "timeframe": r["timeframe"],
                        "trend": r["trend"],
                        "evaluation": r["direction"] or ("No Setup" if r["status"] == "NO_SIGNAL" else r["status"]),
                        "reason": r["reason"],
                        "duration_ms": r["duration_ms"],
                        "indicators": json.loads(r["indicators_json"] or "{}"),
                        "buy_conditions": json.loads(r["buy_conditions_json"] or "[]"),
                        "sell_conditions": json.loads(r["sell_conditions_json"] or "[]"),
                        "data_quality": json.loads(r["data_quality_json"] or "{}"),
                    }
                )
            return out

    def record_event(self, level: str, message: str, timestamp_utc: Optional[datetime] = None) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO events (timestamp_utc, level, message) VALUES (?, ?, ?)",
                (iso_utc(timestamp_utc or utc_now()), level.upper(), str(message)[:1200]),
            )
            self._conn.commit()

    def list_events(self, limit: int = 200) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT timestamp_utc, level, message FROM events ORDER BY id DESC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
            return [
                {"timestamp": r["timestamp_utc"], "level": r["level"], "message": r["message"]}
                for r in rows
            ]

    def delivery_stats(self) -> dict[str, int]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT delivery_status, COUNT(*) AS cnt FROM signals GROUP BY delivery_status"
            ).fetchall()
            counts = {r["delivery_status"]: int(r["cnt"]) for r in rows}
            return {
                "total_signals": sum(counts.values()),
                "sent": counts.get(DeliveryStatus.SENT.value, 0),
                "failed": counts.get(DeliveryStatus.FAILED.value, 0),
                "unknown": counts.get(DeliveryStatus.DELIVERY_UNKNOWN.value, 0),
                "skipped": counts.get(DeliveryStatus.SKIPPED_NOT_CONFIGURED.value, 0),
                "rate_limited": counts.get(DeliveryStatus.RATE_LIMITED.value, 0),
            }
