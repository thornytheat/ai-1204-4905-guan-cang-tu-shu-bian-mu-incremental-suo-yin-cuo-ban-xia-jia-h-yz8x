"""Cross-module catalog release reconciliation engine backed by SQLite WAL and atomic JSON manifests."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any, Sequence

from book_isbn_index.catalog_epoch_revert.contracts import CatalogEpochRecord
from book_isbn_index.core.marc_store_db import (
    MarcStoreDatabase,
    canonical_json_digest,
    utc_now_iso,
    write_json_atomic,
)
from book_isbn_index.isbn_inverted_packer.contracts import InvertedSegment
from book_isbn_index.library_release_log.contracts import (
    CatalogReconciliationReport,
    InvariantCheckItem,
    ReleaseLedgerRecord,
    ReleaseManifestSummary,
)
from book_isbn_index.subject_quant_shard.contracts import SubjectQuantShard
from book_isbn_index.withdrawal_fence.contracts import WithdrawalFenceRecord


def reconcile_catalog_snapshot(
    active_epoch: CatalogEpochRecord,
    inverted_segment: InvertedSegment,
    quant_shard: SubjectQuantShard,
    active_fences: Sequence[WithdrawalFenceRecord],
    as_of: str,
    event_type: str,
    current_watermark: int,
) -> CatalogReconciliationReport:
    """Verify cross-module conservation invariants between inverted segments, INT8 shards, and fences."""
    inv_isbns = set(inverted_segment.documents.keys())
    quant_isbns = set(quant_shard.entries.keys())
    fenced_isbns = {f.isbn13 for f in active_fences}

    withdrawn_in_catalog = sorted(inv_isbns & fenced_isbns)
    withdrawn_outside = sorted(fenced_isbns - inv_isbns)
    searchable_active = sorted(inv_isbns - fenced_isbns)

    checks: list[InvariantCheckItem] = []

    epoch_aligned = (
        active_epoch.epoch_id == inverted_segment.catalog_epoch
        and active_epoch.epoch_id == quant_shard.catalog_epoch
    )
    checks.append(
        InvariantCheckItem(
            name="epoch_alignment",
            passed=epoch_aligned,
            detail=(
                f"active={active_epoch.epoch_id}, "
                f"inverted={inverted_segment.catalog_epoch}, "
                f"quant={quant_shard.catalog_epoch}"
            ),
        )
    )

    isbn_parity = inv_isbns == quant_isbns
    checks.append(
        InvariantCheckItem(
            name="inverted_quant_isbn_parity",
            passed=isbn_parity,
            detail=(
                f"inverted_only={len(inv_isbns - quant_isbns)}, "
                f"quant_only={len(quant_isbns - inv_isbns)}"
            ),
        )
    )

    catalog_total = len(inv_isbns)
    conservation_ok = (len(searchable_active) + len(withdrawn_in_catalog)) == catalog_total
    checks.append(
        InvariantCheckItem(
            name="published_plus_withdrawn_conservation",
            passed=conservation_ok,
            detail=(
                f"searchable={len(searchable_active)} + withdrawn_in_catalog={len(withdrawn_in_catalog)} "
                f"== catalog_total={catalog_total}"
            ),
        )
    )

    watermark_monotonic = current_watermark >= inverted_segment.withdrawal_watermark
    checks.append(
        InvariantCheckItem(
            name="watermark_monotonicity",
            passed=watermark_monotonic,
            detail=(
                f"live_watermark={current_watermark}, "
                f"segment_watermark={inverted_segment.withdrawal_watermark}"
            ),
        )
    )

    all_passed = all(c.passed for c in checks)
    status = "RECONCILED_OK" if all_passed else "INVARIANT_MISMATCH"

    return CatalogReconciliationReport(
        epoch_id=active_epoch.epoch_id,
        event_type=event_type,
        as_of=as_of,
        withdrawal_watermark=current_watermark,
        catalog_total=catalog_total,
        published_active=len(searchable_active),
        withdrawn_in_catalog=len(withdrawn_in_catalog),
        withdrawn_outside_catalog=len(withdrawn_outside),
        inverted_doc_count=inverted_segment.doc_count,
        quant_vector_count=quant_shard.vector_count,
        zero_vector_count=quant_shard.zero_vector_count,
        withdrawn_isbns=tuple(withdrawn_in_catalog),
        active_searchable_isbns=tuple(searchable_active),
        invariant_ok=all_passed,
        reconciliation_status=status,
        checks=tuple(checks),
    )


def _row_to_ledger(row: sqlite3.Row) -> ReleaseLedgerRecord:
    return ReleaseLedgerRecord(
        ledger_id=int(row["ledger_id"]),
        epoch_id=str(row["epoch_id"]),
        event_type=str(row["event_type"]),
        withdrawal_watermark=int(row["withdrawal_watermark"]),
        catalog_total=int(row["catalog_total"]),
        published_active=int(row["published_active"]),
        withdrawn_in_catalog=int(row["withdrawn_in_catalog"]),
        reconciliation_status=str(row["reconciliation_status"]),
        invariant_ok=bool(row["invariant_ok"]),
        manifest_path=str(row["manifest_path"]) if row["manifest_path"] is not None else None,
        recorded_at=str(row["recorded_at"]),
        details=json.loads(str(row["details_json"])),
    )


class ReleaseAuditRepository:
    """Persists reconciliation records to SQLite WAL and exports atomic JSON manifests."""

    def __init__(self, db: MarcStoreDatabase, manifest_dir: Path) -> None:
        self.db = db
        self.manifest_dir = Path(manifest_dir)
        self.manifest_dir.mkdir(parents=True, exist_ok=True)

    def record_reconciliation(
        self,
        report: CatalogReconciliationReport,
        extra_metadata: dict[str, Any] | None = None,
        export_manifest: bool = True,
    ) -> ReleaseManifestSummary:
        now_iso = utc_now_iso()
        details: dict[str, Any] = {
            "report": report.to_dict(),
            "extra": extra_metadata or {},
        }
        manifest_digest = canonical_json_digest(details)
        details["manifest_digest"] = manifest_digest

        manifest_path_str: str | None = None
        if export_manifest:
            safe_epoch = report.epoch_id.replace("/", "_")
            safe_event = report.event_type.lower().replace("/", "_")
            target = self.manifest_dir / f"release_{safe_epoch}_{safe_event}_wm{report.withdrawal_watermark}.json"
            written = write_json_atomic(
                target,
                {
                    "schema": "book_isbn_index.release_manifest.v1",
                    "recorded_at": now_iso,
                    "manifest_digest": manifest_digest,
                    "reconciliation": report.to_dict(),
                    "extra": extra_metadata or {},
                },
            )
            manifest_path_str = str(written)

        with self.db.transaction() as conn:
            cursor = conn.execute(
                "INSERT INTO release_ledger_entries "
                "(epoch_id, event_type, withdrawal_watermark, catalog_total, published_active, "
                " withdrawn_in_catalog, reconciliation_status, invariant_ok, manifest_path, "
                " details_json, recorded_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    report.epoch_id,
                    report.event_type,
                    report.withdrawal_watermark,
                    report.catalog_total,
                    report.published_active,
                    report.withdrawn_in_catalog,
                    report.reconciliation_status,
                    1 if report.invariant_ok else 0,
                    manifest_path_str,
                    json.dumps(details, ensure_ascii=False, sort_keys=True),
                    now_iso,
                ),
            )
            row = conn.execute(
                "SELECT * FROM release_ledger_entries WHERE ledger_id = ?",
                (cursor.lastrowid,),
            ).fetchone()

        ledger_rec = _row_to_ledger(row)
        return ReleaseManifestSummary(
            ledger_record=ledger_rec,
            manifest_path=manifest_path_str or "",
            manifest_digest=manifest_digest,
        )

    def list_entries(self, limit: int = 50) -> list[ReleaseLedgerRecord]:
        conn = self.db.connect()
        try:
            rows = conn.execute(
                "SELECT * FROM release_ledger_entries ORDER BY ledger_id DESC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
            return [_row_to_ledger(r) for r in rows]
        finally:
            conn.close()

    def verify_manifest_file(self, manifest_path: str | Path) -> dict[str, Any]:
        target = Path(manifest_path)
        if not target.is_file():
            return {"valid": False, "reason": "MANIFEST_NOT_FOUND", "path": str(target)}
        payload = json.loads(target.read_text(encoding="utf-8"))
        stored_digest = str(payload.get("manifest_digest") or "")
        recomputed = canonical_json_digest(
            {
                "report": payload.get("reconciliation"),
                "extra": payload.get("extra", {}),
            }
        )
        return {
            "valid": stored_digest == recomputed,
            "path": str(target),
            "stored_digest": stored_digest,
            "recomputed_digest": recomputed,
        }
