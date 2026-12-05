"""Data contracts for misprint/copyright withdrawal fences, half-open windows, and optimistic locks."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class WithdrawalFenceOrder:
    """Incoming request to fence an ISBN-13 over a half-open UTC window [effective_from, effective_until)."""

    order_id: str
    isbn13: str
    reason_code: str
    effective_from: str
    effective_until: str | None
    expected_version: int
    operator: str
    notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "order_id": self.order_id,
            "isbn13": self.isbn13,
            "reason_code": self.reason_code,
            "effective_from": self.effective_from,
            "effective_until": self.effective_until,
            "expected_version": self.expected_version,
            "operator": self.operator,
            "notes": self.notes,
        }


@dataclass(frozen=True)
class WithdrawalFenceRecord:
    """Persisted withdrawal fence entry stored in SQLite WAL."""

    fence_seq: int
    order_id: str
    isbn13: str
    reason_code: str
    effective_from: str
    effective_until: str | None
    status: str
    fence_version: int
    watermark_seq: int
    operator: str
    notes: str
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "fence_seq": self.fence_seq,
            "order_id": self.order_id,
            "isbn13": self.isbn13,
            "reason_code": self.reason_code,
            "effective_from": self.effective_from,
            "effective_until": self.effective_until,
            "status": self.status,
            "fence_version": self.fence_version,
            "watermark_seq": self.watermark_seq,
            "operator": self.operator,
            "notes": self.notes,
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class FenceOverlapConflict:
    """Diagnostic descriptor emitted when two active withdrawal windows overlap."""

    existing_order_id: str
    existing_from: str
    existing_until: str | None
    candidate_from: str
    candidate_until: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "existing_order_id": self.existing_order_id,
            "existing_from": self.existing_from,
            "existing_until": self.existing_until,
            "candidate_from": self.candidate_from,
            "candidate_until": self.candidate_until,
        }


@dataclass(frozen=True)
class FenceCommitDecision:
    """Outcome of attempting to commit or revoke a withdrawal fence order."""

    accepted: bool
    status_code: str
    order_id: str
    isbn13: str
    current_version: int
    watermark_seq: int
    message: str
    record: WithdrawalFenceRecord | None = None
    conflicts: tuple[FenceOverlapConflict, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "accepted": self.accepted,
            "status_code": self.status_code,
            "order_id": self.order_id,
            "isbn13": self.isbn13,
            "current_version": self.current_version,
            "watermark_seq": self.watermark_seq,
            "message": self.message,
            "record": self.record.to_dict() if self.record is not None else None,
            "conflicts": [c.to_dict() for c in self.conflicts],
        }


@dataclass(frozen=True)
class WithdrawalWatermarkState:
    """Global monotonic withdrawal watermark and active fence counts."""

    watermark_seq: int
    active_fence_count: int
    distinct_fenced_isbns: int
    journal_mode: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "watermark_seq": self.watermark_seq,
            "active_fence_count": self.active_fence_count,
            "distinct_fenced_isbns": self.distinct_fenced_isbns,
            "journal_mode": self.journal_mode,
        }
