"""SQLite WAL withdrawal fence engine enforcing half-open window overlap and optimistic locking."""

from __future__ import annotations

import sqlite3

from book_isbn_index.core.marc_store_db import (
    MarcStoreDatabase,
    normalize_utc_timestamp,
)
from book_isbn_index.withdrawal_fence.contracts import (
    FenceCommitDecision,
    FenceOverlapConflict,
    WithdrawalFenceOrder,
    WithdrawalFenceRecord,
    WithdrawalWatermarkState,
)


def intervals_overlap_half_open(
    start_a: str,
    end_a: str | None,
    start_b: str,
    end_b: str | None,
) -> bool:
    """Return True iff half-open UTC intervals [start_a, end_a) and [start_b, end_b) intersect."""
    a_before_b = end_a is not None and end_a <= start_b
    b_before_a = end_b is not None and end_b <= start_a
    return not (a_before_b or b_before_a)


def is_timestamp_in_half_open_window(
    as_of: str,
    effective_from: str,
    effective_until: str | None,
) -> bool:
    """Return True iff effective_from <= as_of < effective_until (with None treated as +inf)."""
    if as_of < effective_from:
        return False
    if effective_until is not None and as_of >= effective_until:
        return False
    return True


def _row_to_fence_record(row: sqlite3.Row) -> WithdrawalFenceRecord:
    return WithdrawalFenceRecord(
        fence_seq=int(row["fence_seq"]),
        order_id=str(row["order_id"]),
        isbn13=str(row["isbn13"]),
        reason_code=str(row["reason_code"]),
        effective_from=str(row["effective_from"]),
        effective_until=str(row["effective_until"]) if row["effective_until"] is not None else None,
        status=str(row["status"]),
        fence_version=int(row["fence_version"]),
        watermark_seq=int(row["watermark_seq"]),
        operator=str(row["operator"]),
        notes=str(row["notes"]),
        created_at=str(row["created_at"]),
    )


class WithdrawalFenceEngine:
    """Transactional withdrawal fence engine backed by SQLite WAL."""

    def __init__(self, db: MarcStoreDatabase) -> None:
        self.db = db

    def current_watermark(self) -> WithdrawalWatermarkState:
        conn = self.db.connect()
        try:
            wm_row = conn.execute(
                "SELECT seq_value FROM watermark_counters WHERE counter_name = 'withdrawal'"
            ).fetchone()
            wm_seq = int(wm_row["seq_value"]) if wm_row else 0
            count_row = conn.execute(
                "SELECT COUNT(*) AS cnt, COUNT(DISTINCT isbn13) AS uniq_cnt "
                "FROM withdrawal_fences WHERE status = 'ACTIVE'"
            ).fetchone()
            active_cnt = int(count_row["cnt"]) if count_row else 0
            distinct_cnt = int(count_row["uniq_cnt"]) if count_row else 0
            jmode = self.db.read_journal_mode()
            return WithdrawalWatermarkState(
                watermark_seq=wm_seq,
                active_fence_count=active_cnt,
                distinct_fenced_isbns=distinct_cnt,
                journal_mode=jmode,
            )
        finally:
            conn.close()

    def get_isbn_version(self, isbn13: str) -> int:
        conn = self.db.connect()
        try:
            row = conn.execute(
                "SELECT current_version FROM isbn_version_locks WHERE isbn13 = ?",
                (isbn13,),
            ).fetchone()
            return int(row["current_version"]) if row else 0
        finally:
            conn.close()

    def submit_order(self, order: WithdrawalFenceOrder) -> FenceCommitDecision:
        """Validate window boundaries, optimistic lock version, and window overlaps."""
        eff_from = normalize_utc_timestamp(order.effective_from)
        eff_until = normalize_utc_timestamp(order.effective_until) if order.effective_until is not None else None
        if eff_until is not None and eff_until <= eff_from:
            return FenceCommitDecision(
                accepted=False,
                status_code="INVALID_WINDOW_RANGE",
                order_id=order.order_id,
                isbn13=order.isbn13,
                current_version=self.get_isbn_version(order.isbn13),
                watermark_seq=self.current_watermark().watermark_seq,
                message=f"Half-open window requires effective_until > effective_from ({eff_from} >= {eff_until})",
            )

        with self.db.transaction() as conn:
            wm_row = conn.execute(
                "SELECT seq_value FROM watermark_counters WHERE counter_name = 'withdrawal'"
            ).fetchone()
            current_wm = int(wm_row["seq_value"]) if wm_row else 0

            existing_order = conn.execute(
                "SELECT * FROM withdrawal_fences WHERE order_id = ?",
                (order.order_id,),
            ).fetchone()
            if existing_order is not None:
                rec = _row_to_fence_record(existing_order)
                return FenceCommitDecision(
                    accepted=False,
                    status_code="DUPLICATE_ORDER_ID",
                    order_id=order.order_id,
                    isbn13=order.isbn13,
                    current_version=rec.fence_version,
                    watermark_seq=current_wm,
                    message=f"Order {order.order_id} was already recorded",
                    record=rec,
                )

            lock_row = conn.execute(
                "SELECT current_version FROM isbn_version_locks WHERE isbn13 = ?",
                (order.isbn13,),
            ).fetchone()
            current_version = int(lock_row["current_version"]) if lock_row else 0

            if order.expected_version != current_version:
                return FenceCommitDecision(
                    accepted=False,
                    status_code="STALE_VERSION_CONFLICT",
                    order_id=order.order_id,
                    isbn13=order.isbn13,
                    current_version=current_version,
                    watermark_seq=current_wm,
                    message=(
                        f"Optimistic lock rejected stale commit for ISBN {order.isbn13}: "
                        f"expected_version={order.expected_version}, current_version={current_version}"
                    ),
                )

            active_rows = conn.execute(
                "SELECT * FROM withdrawal_fences WHERE isbn13 = ? AND status = 'ACTIVE' ORDER BY effective_from",
                (order.isbn13,),
            ).fetchall()
            conflicts: list[FenceOverlapConflict] = []
            for row in active_rows:
                ex_from = str(row["effective_from"])
                ex_until = str(row["effective_until"]) if row["effective_until"] is not None else None
                if intervals_overlap_half_open(ex_from, ex_until, eff_from, eff_until):
                    conflicts.append(
                        FenceOverlapConflict(
                            existing_order_id=str(row["order_id"]),
                            existing_from=ex_from,
                            existing_until=ex_until,
                            candidate_from=eff_from,
                            candidate_until=eff_until,
                        )
                    )
            if conflicts:
                return FenceCommitDecision(
                    accepted=False,
                    status_code="WINDOW_OVERLAP_CONFLICT",
                    order_id=order.order_id,
                    isbn13=order.isbn13,
                    current_version=current_version,
                    watermark_seq=current_wm,
                    message=(
                        f"Effective half-open window [{eff_from}, {eff_until or 'INF'}) "
                        f"overlaps {len(conflicts)} active withdrawal window(s) for ISBN {order.isbn13}"
                    ),
                    conflicts=tuple(conflicts),
                )

            next_version = current_version + 1
            next_wm = current_wm + 1
            now_iso = self.db.now()
            conn.execute(
                "UPDATE watermark_counters SET seq_value = ? WHERE counter_name = 'withdrawal'",
                (next_wm,),
            )
            conn.execute(
                "INSERT INTO isbn_version_locks (isbn13, current_version, last_order_id, updated_at) "
                "VALUES (?, ?, ?, ?) "
                "ON CONFLICT(isbn13) DO UPDATE SET "
                "current_version = excluded.current_version, "
                "last_order_id = excluded.last_order_id, "
                "updated_at = excluded.updated_at",
                (order.isbn13, next_version, order.order_id, now_iso),
            )
            cursor = conn.execute(
                "INSERT INTO withdrawal_fences "
                "(order_id, isbn13, reason_code, effective_from, effective_until, status, "
                " fence_version, watermark_seq, operator, notes, created_at) "
                "VALUES (?, ?, ?, ?, ?, 'ACTIVE', ?, ?, ?, ?, ?)",
                (
                    order.order_id,
                    order.isbn13,
                    order.reason_code,
                    eff_from,
                    eff_until,
                    next_version,
                    next_wm,
                    order.operator,
                    order.notes,
                    now_iso,
                ),
            )
            inserted_row = conn.execute(
                "SELECT * FROM withdrawal_fences WHERE fence_seq = ?",
                (cursor.lastrowid,),
            ).fetchone()
            record = _row_to_fence_record(inserted_row)
            return FenceCommitDecision(
                accepted=True,
                status_code="FENCE_COMMITTED",
                order_id=order.order_id,
                isbn13=order.isbn13,
                current_version=next_version,
                watermark_seq=next_wm,
                message=f"Committed withdrawal fence {order.order_id} at watermark {next_wm}",
                record=record,
            )

    def revoke_order(self, order_id: str, expected_version: int, operator: str) -> FenceCommitDecision:
        """Revoke an active withdrawal order under optimistic version protection."""
        with self.db.transaction() as conn:
            wm_row = conn.execute(
                "SELECT seq_value FROM watermark_counters WHERE counter_name = 'withdrawal'"
            ).fetchone()
            current_wm = int(wm_row["seq_value"]) if wm_row else 0
            row = conn.execute(
                "SELECT * FROM withdrawal_fences WHERE order_id = ?",
                (order_id,),
            ).fetchone()
            if row is None:
                return FenceCommitDecision(
                    accepted=False,
                    status_code="ORDER_NOT_FOUND",
                    order_id=order_id,
                    isbn13="",
                    current_version=0,
                    watermark_seq=current_wm,
                    message=f"Withdrawal order {order_id} does not exist",
                )
            isbn13 = str(row["isbn13"])
            lock_row = conn.execute(
                "SELECT current_version FROM isbn_version_locks WHERE isbn13 = ?",
                (isbn13,),
            ).fetchone()
            current_version = int(lock_row["current_version"]) if lock_row else 0
            if expected_version != current_version:
                return FenceCommitDecision(
                    accepted=False,
                    status_code="STALE_VERSION_CONFLICT",
                    order_id=order_id,
                    isbn13=isbn13,
                    current_version=current_version,
                    watermark_seq=current_wm,
                    message=f"Revoke rejected: expected_version={expected_version}, current_version={current_version}",
                )
            next_version = current_version + 1
            next_wm = current_wm + 1
            now_iso = self.db.now()
            conn.execute(
                "UPDATE watermark_counters SET seq_value = ? WHERE counter_name = 'withdrawal'",
                (next_wm,),
            )
            conn.execute(
                "UPDATE isbn_version_locks SET current_version = ?, last_order_id = ?, updated_at = ? "
                "WHERE isbn13 = ?",
                (next_version, order_id, now_iso, isbn13),
            )
            conn.execute(
                "UPDATE withdrawal_fences SET status = 'REVOKED', notes = notes || ? WHERE order_id = ?",
                (f" [revoked by {operator} at {now_iso}]", order_id),
            )
            updated_row = conn.execute(
                "SELECT * FROM withdrawal_fences WHERE order_id = ?",
                (order_id,),
            ).fetchone()
            return FenceCommitDecision(
                accepted=True,
                status_code="FENCE_REVOKED",
                order_id=order_id,
                isbn13=isbn13,
                current_version=next_version,
                watermark_seq=next_wm,
                message=f"Revoked withdrawal fence {order_id} at watermark {next_wm}",
                record=_row_to_fence_record(updated_row),
            )

    def active_fences_at(
        self,
        as_of_iso: str,
        max_watermark: int | None = None,
    ) -> list[WithdrawalFenceRecord]:
        """Return all ACTIVE fences whose half-open window covers as_of_iso (optionally capped by watermark)."""
        target_ts = normalize_utc_timestamp(as_of_iso)
        conn = self.db.connect()
        try:
            if max_watermark is None:
                rows = conn.execute(
                    "SELECT * FROM withdrawal_fences WHERE status = 'ACTIVE' ORDER BY fence_seq"
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM withdrawal_fences WHERE status = 'ACTIVE' AND watermark_seq <= ? ORDER BY fence_seq",
                    (max_watermark,),
                ).fetchall()
            matched: list[WithdrawalFenceRecord] = []
            for row in rows:
                rec = _row_to_fence_record(row)
                if is_timestamp_in_half_open_window(target_ts, rec.effective_from, rec.effective_until):
                    matched.append(rec)
            return matched
        finally:
            conn.close()

    def watermark_ingested_by(self, as_of_iso: str) -> int:
        """Highest fence ingestion watermark whose record was created at or before as_of_iso.

        Because watermark_seq is append-only and monotonic, this is the authoritative cap on which
        withdrawal orders could have existed in the system at the replay point-in-time.
        """
        target_ts = normalize_utc_timestamp(as_of_iso)
        conn = self.db.connect()
        try:
            row = conn.execute(
                "SELECT COALESCE(MAX(watermark_seq), 0) AS cap FROM withdrawal_fences "
                "WHERE created_at <= ?",
                (target_ts,),
            ).fetchone()
            return int(row["cap"]) if row is not None else 0
        finally:
            conn.close()

    def fences_ingested_after_watermark(
        self,
        watermark_cap: int,
        isbn13_filter: set[str] | None = None,
    ) -> list[WithdrawalFenceRecord]:
        """Return fences whose ingestion watermark is strictly above cap (late-arriving orders).

        These orders did not exist in the system at the replay point-in-time and therefore must
        never alter the historical searchable set, even when their effective window covers it.
        """
        conn = self.db.connect()
        try:
            rows = conn.execute(
                "SELECT * FROM withdrawal_fences WHERE watermark_seq > ? ORDER BY fence_seq",
                (watermark_cap,),
            ).fetchall()
            records = [_row_to_fence_record(row) for row in rows]
            if isbn13_filter is not None:
                records = [rec for rec in records if rec.isbn13 in isbn13_filter]
            return records
        finally:
            conn.close()

    def list_all_fences(self, isbn13: str | None = None) -> list[WithdrawalFenceRecord]:
        conn = self.db.connect()
        try:
            if isbn13:
                rows = conn.execute(
                    "SELECT * FROM withdrawal_fences WHERE isbn13 = ? ORDER BY fence_seq",
                    (isbn13,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM withdrawal_fences ORDER BY fence_seq"
                ).fetchall()
            return [_row_to_fence_record(row) for row in rows]
        finally:
            conn.close()
