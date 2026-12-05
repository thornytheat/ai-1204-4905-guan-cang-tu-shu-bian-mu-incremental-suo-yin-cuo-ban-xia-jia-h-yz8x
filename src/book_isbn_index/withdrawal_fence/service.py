"""Public service facade for misprint/copyright withdrawal fences persisted in SQLite WAL."""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from book_isbn_index.core.marc_store_db import MarcStoreDatabase
from book_isbn_index.withdrawal_fence.contracts import (
    FenceCommitDecision,
    WithdrawalFenceOrder,
    WithdrawalFenceRecord,
    WithdrawalWatermarkState,
)
from book_isbn_index.withdrawal_fence.fence_engine import WithdrawalFenceEngine


class WithdrawalFenceService:
    """Coordinates SQLite WAL withdrawal fences, overlap validation, and watermark propagation."""

    def __init__(self, db: MarcStoreDatabase) -> None:
        self._engine = WithdrawalFenceEngine(db)

    def watermark_state(self) -> WithdrawalWatermarkState:
        return self._engine.current_watermark()

    def current_watermark_seq(self) -> int:
        return self._engine.current_watermark().watermark_seq

    def watermark_ingested_by(self, as_of_iso: str) -> int:
        """Highest withdrawal watermark ingested at or before the given UTC instant."""
        return self._engine.watermark_ingested_by(as_of_iso)

    def current_isbn_version(self, isbn13: str) -> int:
        return self._engine.get_isbn_version(isbn13)

    def submit_order(self, order: WithdrawalFenceOrder) -> FenceCommitDecision:
        return self._engine.submit_order(order)

    def submit_order_dict(self, payload: Mapping[str, Any]) -> FenceCommitDecision:
        order = WithdrawalFenceOrder(
            order_id=str(payload["order_id"]),
            isbn13=str(payload["isbn13"]),
            reason_code=str(payload.get("reason_code") or "MISPRINT_RECALL"),
            effective_from=str(payload["effective_from"]),
            effective_until=(
                str(payload["effective_until"]) if payload.get("effective_until") is not None else None
            ),
            expected_version=int(payload.get("expected_version", 0)),
            operator=str(payload.get("operator") or "catalog-system"),
            notes=str(payload.get("notes") or ""),
        )
        return self._engine.submit_order(order)

    def submit_batch(self, orders: Sequence[Mapping[str, Any]]) -> list[FenceCommitDecision]:
        return [self.submit_order_dict(item) for item in orders]

    def revoke_order(self, order_id: str, expected_version: int, operator: str) -> FenceCommitDecision:
        return self._engine.revoke_order(order_id=order_id, expected_version=expected_version, operator=operator)

    def active_withdrawn_isbns(
        self,
        as_of_iso: str,
        max_watermark: int | None = None,
    ) -> set[str]:
        records = self._engine.active_fences_at(as_of_iso=as_of_iso, max_watermark=max_watermark)
        return {rec.isbn13 for rec in records}

    def active_fence_records(
        self,
        as_of_iso: str,
        max_watermark: int | None = None,
    ) -> list[WithdrawalFenceRecord]:
        return self._engine.active_fences_at(as_of_iso=as_of_iso, max_watermark=max_watermark)

    def list_orders(self, isbn13: str | None = None) -> list[WithdrawalFenceRecord]:
        return self._engine.list_all_fences(isbn13=isbn13)

    def late_ingested_orders(
        self,
        watermark_cap: int,
        isbn13_filter: set[str] | None = None,
    ) -> list[WithdrawalFenceRecord]:
        """Orders ingested strictly after watermark_cap (post-hoc / late supplementary withdrawals)."""
        return self._engine.fences_ingested_after_watermark(
            watermark_cap=watermark_cap,
            isbn13_filter=isbn13_filter,
        )

    def summarize_fences(self, as_of_iso: str) -> dict[str, Any]:
        wm = self.watermark_state()
        active = self.active_fence_records(as_of_iso=as_of_iso)
        return {
            "as_of": as_of_iso,
            "watermark": wm.to_dict(),
            "active_at_timestamp_count": len(active),
            "active_withdrawn_isbns": sorted({rec.isbn13 for rec in active}),
            "active_orders": [rec.to_dict() for rec in active],
        }
