"""Data contracts for M8 point-in-time catalog replay, review receipts, and late-withdrawal advisories."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class ReplayScope:
    """Bounds and policy flags governing a point-in-time replay request."""

    as_of: str
    include_searchable: bool = True
    include_withdrawn: bool = True
    include_late_advisories: bool = True
    operator: str = "point-in-time-reviewer"
    notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "as_of": self.as_of,
            "include_searchable": self.include_searchable,
            "include_withdrawn": self.include_withdrawn,
            "include_late_advisories": self.include_late_advisories,
            "operator": self.operator,
            "notes": self.notes,
        }


@dataclass(frozen=True)
class ReplayEpochResolution:
    """How the active catalog generation at the replay point-in-time was resolved from the event log."""

    epoch_id: str
    activation_action: str
    activation_event_seq: int
    activation_occurred_at: str
    previous_epoch: str | None
    reason: str
    epoch_status_today: str
    watermark_at_activation: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "epoch_id": self.epoch_id,
            "activation_action": self.activation_action,
            "activation_event_seq": self.activation_event_seq,
            "activation_occurred_at": self.activation_occurred_at,
            "previous_epoch": self.previous_epoch,
            "reason": self.reason,
            "epoch_status_today": self.epoch_status_today,
            "watermark_at_activation": self.watermark_at_activation,
        }


@dataclass(frozen=True)
class ReplayBibliographicItem:
    """One ISBN visible in the historical replay snapshot, with the fence that suppressed it (if any)."""

    isbn13: str
    title: str
    author: str
    call_number: str
    searchable: bool
    suppressing_order_id: str | None
    fence_reason_code: str | None
    fence_watermark_seq: int | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "isbn13": self.isbn13,
            "title": self.title,
            "author": self.author,
            "call_number": self.call_number,
            "searchable": self.searchable,
            "suppressing_order_id": self.suppressing_order_id,
            "fence_reason_code": self.fence_reason_code,
            "fence_watermark_seq": self.fence_watermark_seq,
        }


@dataclass(frozen=True)
class LateWithdrawalAdvisory:
    """Post-hoc supplementary withdrawal that did NOT exist at the replay point-in-time.

    It is reported for traceability of later-confirmed misprint editions but never mutates the
    historical searchable set, because applying today's list would rewrite what readers saw then.
    """

    order_id: str
    isbn13: str
    title: str
    reason_code: str
    effective_from: str
    effective_until: str | None
    ingested_watermark_seq: int
    created_at: str
    window_covered_as_of: bool
    was_in_catalog_at_as_of: bool
    applicability: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "order_id": self.order_id,
            "isbn13": self.isbn13,
            "title": self.title,
            "reason_code": self.reason_code,
            "effective_from": self.effective_from,
            "effective_until": self.effective_until,
            "ingested_watermark_seq": self.ingested_watermark_seq,
            "created_at": self.created_at,
            "window_covered_as_of": self.window_covered_as_of,
            "was_in_catalog_at_as_of": self.was_in_catalog_at_as_of,
            "applicability": self.applicability,
        }


@dataclass(frozen=True)
class ReplayInvariantCheck:
    """Single determinism / conservation invariant verified for a replay snapshot."""

    name: str
    passed: bool
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "passed": self.passed, "detail": self.detail}


@dataclass(frozen=True)
class PointInTimeReplayReceipt:
    """Verifiable, content-addressed point-in-time review receipt persisted to the replay ledger."""

    replay_id: str
    as_of: str
    scope: ReplayScope
    status_code: str
    epoch_resolution: ReplayEpochResolution | None
    snapshot_watermark_cap: int
    live_watermark_at_run: int
    catalog_total: int
    searchable_isbns: tuple[str, ...]
    withdrawn_in_catalog_isbns: tuple[str, ...]
    searchable_items: tuple[ReplayBibliographicItem, ...] = field(default_factory=tuple)
    withdrawn_items: tuple[ReplayBibliographicItem, ...] = field(default_factory=tuple)
    late_advisories: tuple[LateWithdrawalAdvisory, ...] = field(default_factory=tuple)
    invariant_checks: tuple[ReplayInvariantCheck, ...] = field(default_factory=tuple)
    snapshot_digest: str = ""
    rerun_of_existing: bool = False
    rerun_count: int = 1
    drift_detected: bool = False
    ledger_id: int | None = None
    first_recorded_at: str | None = None
    last_recorded_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "replay_id": self.replay_id,
            "as_of": self.as_of,
            "scope": self.scope.to_dict(),
            "status_code": self.status_code,
            "epoch_resolution": (
                self.epoch_resolution.to_dict() if self.epoch_resolution is not None else None
            ),
            "snapshot_watermark_cap": self.snapshot_watermark_cap,
            "live_watermark_at_run": self.live_watermark_at_run,
            "watermark_unchanged_by_replay": True,
            "catalog_total": self.catalog_total,
            "searchable_count": len(self.searchable_isbns),
            "withdrawn_in_catalog_count": len(self.withdrawn_in_catalog_isbns),
            "late_advisory_count": len(self.late_advisories),
            "searchable_isbns": list(self.searchable_isbns),
            "withdrawn_in_catalog_isbns": list(self.withdrawn_in_catalog_isbns),
            "searchable_items": [item.to_dict() for item in self.searchable_items],
            "withdrawn_items": [item.to_dict() for item in self.withdrawn_items],
            "late_withdrawal_advisories": [adv.to_dict() for adv in self.late_advisories],
            "invariant_checks": [check.to_dict() for check in self.invariant_checks],
            "snapshot_digest": self.snapshot_digest,
            "rerun_of_existing": self.rerun_of_existing,
            "rerun_count": self.rerun_count,
            "drift_detected": self.drift_detected,
            "ledger_id": self.ledger_id,
            "first_recorded_at": self.first_recorded_at,
            "last_recorded_at": self.last_recorded_at,
        }
