"""Unit tests for M7 library_release_log cross-module reconciliation and atomic JSON manifests."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from book_isbn_index.catalog_epoch_revert.contracts import CatalogEpochRecord
from book_isbn_index.core.marc_store_db import MarcStoreDatabase
from book_isbn_index.isbn_inverted_packer.service import IsbnInvertedPackerService
from book_isbn_index.library_release_log.service import LibraryReleaseLogService
from book_isbn_index.marc_delta_parser.service import MarcDeltaParserService
from book_isbn_index.subject_quant_shard.service import SubjectQuantShardService
from book_isbn_index.withdrawal_fence.contracts import WithdrawalFenceOrder
from book_isbn_index.withdrawal_fence.service import WithdrawalFenceService


SAMPLE_DIR = Path(__file__).resolve().parents[1] / "sample_data"


class TestLibraryReleaseLog(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.db = MarcStoreDatabase(root / "ledger.sqlite3")
        self.manifest_dir = root / "manifests"
        self.parser = MarcDeltaParserService()
        self.packer = IsbnInvertedPackerService()
        self.quantizer = SubjectQuantShardService()
        self.fences = WithdrawalFenceService(self.db)
        self.ledger = LibraryReleaseLogService(self.db, self.manifest_dir)

        base = json.loads((SAMPLE_DIR / "baseline_marc_catalog.json").read_text(encoding="utf-8"))
        self.records = self.parser.parse_batch(base).parsed_records
        self.inv = self.packer.build_segment(self.records, catalog_epoch="epoch-0001", withdrawal_watermark=0)
        self.qsh = self.quantizer.build_shard(self.records, catalog_epoch="epoch-0001", withdrawal_watermark=0)
        self.epoch = CatalogEpochRecord(
            epoch_id="epoch-0001",
            parent_epoch=None,
            batch_id="marc-baseline-2026Q1",
            config_digest="cfg-001",
            upstream_digest="up-001",
            withdrawal_watermark=0,
            inverted_doc_count=self.inv.doc_count,
            quant_vector_count=self.qsh.vector_count,
            status="PUBLISHED",
            is_active=True,
            created_at="2026-03-01T00:00:00Z",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_conservation_invariant_published_plus_withdrawn_equals_catalog_total(self) -> None:
        self.fences.submit_order(
            WithdrawalFenceOrder(
                order_id="WDF-LED-1",
                isbn13="9787111544937",
                reason_code="MISPRINT_RECALL",
                effective_from="2026-03-01T00:00:00Z",
                effective_until="2026-04-01T00:00:00Z",
                expected_version=0,
                operator="qa",
            )
        )
        active_fences = self.fences.active_fence_records("2026-03-15T00:00:00Z")
        summary = self.ledger.reconcile_and_record(
            active_epoch=self.epoch,
            inverted_segment=self.inv,
            quant_shard=self.qsh,
            active_fences=active_fences,
            as_of="2026-03-15T00:00:00Z",
            event_type="WITHDRAWAL_FENCE",
            current_watermark=1,
        )
        rec = summary.ledger_record
        self.assertTrue(rec.invariant_ok)
        self.assertEqual(rec.reconciliation_status, "RECONCILED_OK")
        self.assertEqual(rec.catalog_total, 6)
        self.assertEqual(rec.withdrawn_in_catalog, 1)
        self.assertEqual(rec.published_active, 5)
        self.assertEqual(rec.published_active + rec.withdrawn_in_catalog, rec.catalog_total)

    def test_atomic_json_manifest_written_and_digest_verified(self) -> None:
        summary = self.ledger.reconcile_and_record(
            active_epoch=self.epoch,
            inverted_segment=self.inv,
            quant_shard=self.qsh,
            active_fences=[],
            as_of="2026-03-15T00:00:00Z",
            event_type="PUBLISH",
            current_watermark=0,
        )
        self.assertTrue(Path(summary.manifest_path).is_file())
        verification = self.ledger.verify_manifest(summary.manifest_path)
        self.assertTrue(verification["valid"])
        self.assertEqual(verification["stored_digest"], summary.manifest_digest)

    def test_tampered_manifest_detected_by_digest_verifier(self) -> None:
        summary = self.ledger.reconcile_and_record(
            active_epoch=self.epoch,
            inverted_segment=self.inv,
            quant_shard=self.qsh,
            active_fences=[],
            as_of="2026-03-15T00:00:00Z",
            event_type="PUBLISH",
            current_watermark=0,
        )
        mpath = Path(summary.manifest_path)
        data = json.loads(mpath.read_text(encoding="utf-8"))
        data["reconciliation"]["published_active"] = 999
        mpath.write_text(json.dumps(data), encoding="utf-8")

        verification = self.ledger.verify_manifest(mpath)
        self.assertFalse(verification["valid"])

    def test_epoch_mismatch_flagged_as_invariant_failure(self) -> None:
        mismatched_qsh = self.quantizer.build_shard(self.records, catalog_epoch="epoch-WRONG")
        report = self.ledger.preview_reconciliation(
            active_epoch=self.epoch,
            inverted_segment=self.inv,
            quant_shard=mismatched_qsh,
            active_fences=[],
            as_of="2026-03-15T00:00:00Z",
            event_type="AUDIT_CHECK",
            current_watermark=0,
        )
        self.assertFalse(report.invariant_ok)
        self.assertEqual(report.reconciliation_status, "INVARIANT_MISMATCH")
        checks_by_name = {c.name: c.passed for c in report.checks}
        self.assertFalse(checks_by_name["epoch_alignment"])

    def test_inverted_vs_quant_isbn_parity_mismatch_detected(self) -> None:
        partial_qsh = self.quantizer.build_shard(self.records[:4], catalog_epoch="epoch-0001")
        report = self.ledger.preview_reconciliation(
            active_epoch=self.epoch,
            inverted_segment=self.inv,
            quant_shard=partial_qsh,
            active_fences=[],
            as_of="2026-03-15T00:00:00Z",
            event_type="AUDIT_CHECK",
            current_watermark=0,
        )
        self.assertFalse(report.invariant_ok)
        checks_by_name = {c.name: c.passed for c in report.checks}
        self.assertFalse(checks_by_name["inverted_quant_isbn_parity"])

    def test_sqlite_wal_ledger_persists_ordered_history_and_summary(self) -> None:
        for idx in range(3):
            self.ledger.reconcile_and_record(
                active_epoch=self.epoch,
                inverted_segment=self.inv,
                quant_shard=self.qsh,
                active_fences=[],
                as_of="2026-03-15T00:00:00Z",
                event_type=f"EVENT_{idx}",
                current_watermark=idx,
                export_manifest=False,
            )
        entries = self.ledger.recent_entries(limit=10)
        self.assertEqual(len(entries), 3)
        self.assertEqual(entries[0].event_type, "EVENT_2")
        latest = self.ledger.latest_summary()
        self.assertEqual(latest["entry_count"], 3)
        self.assertEqual(latest["latest"]["event_type"], "EVENT_2")


if __name__ == "__main__":
    unittest.main()
