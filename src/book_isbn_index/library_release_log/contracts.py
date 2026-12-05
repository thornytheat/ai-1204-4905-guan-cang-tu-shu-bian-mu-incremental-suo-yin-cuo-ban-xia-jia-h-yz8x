"""Data contracts for cross-module catalog release reconciliation and atomic JSON manifests."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class InvariantCheckItem:
    """Single reconciliation invariant verification outcome."""

    name: str
    passed: bool
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "passed": self.passed,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class CatalogReconciliationReport:
    """Cross-module balance sheet reconciling catalog documents, subject shards, and withdrawal fences."""

    epoch_id: str
    event_type: str
    as_of: str
    withdrawal_watermark: int
    catalog_total: int
    published_active: int
    withdrawn_in_catalog: int
    withdrawn_outside_catalog: int
    inverted_doc_count: int
    quant_vector_count: int
    zero_vector_count: int
    withdrawn_isbns: tuple[str, ...]
    active_searchable_isbns: tuple[str, ...]
    invariant_ok: bool
    reconciliation_status: str
    checks: tuple[InvariantCheckItem, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "epoch_id": self.epoch_id,
            "event_type": self.event_type,
            "as_of": self.as_of,
            "withdrawal_watermark": self.withdrawal_watermark,
            "catalog_total": self.catalog_total,
            "published_active": self.published_active,
            "withdrawn_in_catalog": self.withdrawn_in_catalog,
            "withdrawn_outside_catalog": self.withdrawn_outside_catalog,
            "inverted_doc_count": self.inverted_doc_count,
            "quant_vector_count": self.quant_vector_count,
            "zero_vector_count": self.zero_vector_count,
            "withdrawn_isbns": list(self.withdrawn_isbns),
            "active_searchable_isbns": list(self.active_searchable_isbns),
            "invariant_ok": self.invariant_ok,
            "reconciliation_status": self.reconciliation_status,
            "checks": [c.to_dict() for c in self.checks],
        }


@dataclass(frozen=True)
class ReleaseLedgerRecord:
    """Immutable audit entry persisted to SQLite WAL release_ledger_entries."""

    ledger_id: int
    epoch_id: str
    event_type: str
    withdrawal_watermark: int
    catalog_total: int
    published_active: int
    withdrawn_in_catalog: int
    reconciliation_status: str
    invariant_ok: bool
    manifest_path: str | None
    recorded_at: str
    details: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ledger_id": self.ledger_id,
            "epoch_id": self.epoch_id,
            "event_type": self.event_type,
            "withdrawal_watermark": self.withdrawal_watermark,
            "catalog_total": self.catalog_total,
            "published_active": self.published_active,
            "withdrawn_in_catalog": self.withdrawn_in_catalog,
            "reconciliation_status": self.reconciliation_status,
            "invariant_ok": self.invariant_ok,
            "manifest_path": self.manifest_path,
            "recorded_at": self.recorded_at,
            "details": self.details,
        }


@dataclass(frozen=True)
class ReleaseManifestSummary:
    """Atomic JSON manifest export summary linked to its SQLite WAL ledger record."""

    ledger_record: ReleaseLedgerRecord
    manifest_path: str
    manifest_digest: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "ledger_record": self.ledger_record.to_dict(),
            "manifest_path": self.manifest_path,
            "manifest_digest": self.manifest_digest,
        }
