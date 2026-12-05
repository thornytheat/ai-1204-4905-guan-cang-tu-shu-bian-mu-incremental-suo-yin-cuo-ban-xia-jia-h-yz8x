"""Public service facade for cross-module catalog release auditing and atomic manifest export."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Sequence

from book_isbn_index.catalog_epoch_revert.contracts import CatalogEpochRecord
from book_isbn_index.core.marc_store_db import MarcStoreDatabase
from book_isbn_index.isbn_inverted_packer.contracts import InvertedSegment
from book_isbn_index.library_release_log.audit_reconciler import (
    ReleaseAuditRepository,
    reconcile_catalog_snapshot,
)
from book_isbn_index.library_release_log.contracts import (
    CatalogReconciliationReport,
    ReleaseLedgerRecord,
    ReleaseManifestSummary,
)
from book_isbn_index.subject_quant_shard.contracts import SubjectQuantShard
from book_isbn_index.withdrawal_fence.contracts import WithdrawalFenceRecord


class LibraryReleaseLogService:
    """Reconciles published catalog totals against active withdrawal fences and writes WAL + JSON logs."""

    def __init__(self, db: MarcStoreDatabase, manifest_dir: str | Path) -> None:
        self._repo = ReleaseAuditRepository(db=db, manifest_dir=Path(manifest_dir))

    def reconcile_and_record(
        self,
        active_epoch: CatalogEpochRecord,
        inverted_segment: InvertedSegment,
        quant_shard: SubjectQuantShard,
        active_fences: Sequence[WithdrawalFenceRecord],
        as_of: str,
        event_type: str,
        current_watermark: int,
        extra_metadata: dict[str, Any] | None = None,
        export_manifest: bool = True,
    ) -> ReleaseManifestSummary:
        report = reconcile_catalog_snapshot(
            active_epoch=active_epoch,
            inverted_segment=inverted_segment,
            quant_shard=quant_shard,
            active_fences=active_fences,
            as_of=as_of,
            event_type=event_type,
            current_watermark=current_watermark,
        )
        return self._repo.record_reconciliation(
            report=report,
            extra_metadata=extra_metadata,
            export_manifest=export_manifest,
        )

    def preview_reconciliation(
        self,
        active_epoch: CatalogEpochRecord,
        inverted_segment: InvertedSegment,
        quant_shard: SubjectQuantShard,
        active_fences: Sequence[WithdrawalFenceRecord],
        as_of: str,
        event_type: str,
        current_watermark: int,
    ) -> CatalogReconciliationReport:
        return reconcile_catalog_snapshot(
            active_epoch=active_epoch,
            inverted_segment=inverted_segment,
            quant_shard=quant_shard,
            active_fences=active_fences,
            as_of=as_of,
            event_type=event_type,
            current_watermark=current_watermark,
        )

    def recent_entries(self, limit: int = 20) -> list[ReleaseLedgerRecord]:
        return self._repo.list_entries(limit=limit)

    def verify_manifest(self, manifest_path: str | Path) -> dict[str, Any]:
        return self._repo.verify_manifest_file(manifest_path)

    def latest_summary(self) -> dict[str, Any]:
        entries = self.recent_entries(limit=5)
        return {
            "entry_count": len(entries),
            "latest": entries[0].to_dict() if entries else None,
            "recent_events": [
                {
                    "ledger_id": item.ledger_id,
                    "epoch_id": item.epoch_id,
                    "event_type": item.event_type,
                    "published_active": item.published_active,
                    "withdrawn_in_catalog": item.withdrawn_in_catalog,
                    "invariant_ok": item.invariant_ok,
                }
                for item in entries
            ],
        }
