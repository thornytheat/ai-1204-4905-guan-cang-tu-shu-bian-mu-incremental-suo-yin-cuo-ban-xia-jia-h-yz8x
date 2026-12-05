"""Unit tests for M5 catalog_epoch_revert including  DAG cycle detection and cache invalidation."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from book_isbn_index.catalog_epoch_revert.service import CatalogEpochRevertService
from book_isbn_index.core.marc_store_db import MarcStoreDatabase
from book_isbn_index.isbn_inverted_packer.service import IsbnInvertedPackerService
from book_isbn_index.marc_delta_parser.service import MarcDeltaParserService
from book_isbn_index.subject_quant_shard.service import SubjectQuantShardService
from book_isbn_index.withdrawal_fence.contracts import WithdrawalFenceOrder
from book_isbn_index.withdrawal_fence.service import WithdrawalFenceService


SAMPLE_DIR = Path(__file__).resolve().parents[1] / "sample_data"


class TestCatalogEpochRevert(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = MarcStoreDatabase(Path(self._tmp.name) / "epochs.sqlite3")
        self.fences = WithdrawalFenceService(self.db)
        self.epochs = CatalogEpochRevertService(self.db, withdrawal_service=self.fences)
        self.parser = MarcDeltaParserService()
        self.packer = IsbnInvertedPackerService()
        self.quantizer = SubjectQuantShardService()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _publish_sample(self, filename: str, epoch_id: str, base_inv=None, base_quant=None, bm25_k1: float = 1.5):
        payload = json.loads((SAMPLE_DIR / filename).read_text(encoding="utf-8"))
        recs = self.parser.parse_batch(payload).parsed_records
        wm = self.fences.current_watermark_seq()
        inv = self.packer.build_segment(recs, catalog_epoch=epoch_id, base_segment=base_inv, withdrawal_watermark=wm)
        qsh = self.quantizer.build_shard(recs, catalog_epoch=epoch_id, base_shard=base_quant, withdrawal_watermark=wm)
        bundle = {
            "inverted_segment": self.packer.export_segment(inv),
            "quant_shard": self.quantizer.export_shard(qsh),
        }
        stage_cfgs = {
            "marc_parse": {"normalize_nfkc": True},
            "inverted_pack": {"bm25_k1": bm25_k1},
            "subject_quant": {"group_size": 4},
            "rrf_search_ready": {"rrf_k": 60},
        }
        receipt = self.epochs.publish_epoch(
            epoch_id=epoch_id,
            batch_id=payload["batch_id"],
            inverted_segment=inv,
            quant_shard=qsh,
            serialized_bundle=bundle,
            code_version="0.1.0",
            stage_configs=stage_cfgs,
            upstream_digest="upstream-digest-v1",
        )
        return receipt, inv, qsh

    def test_stage_dag_cycle_detection(self) -> None:
        """Cyclic pipeline stage dependency graphs must be rejected with exact cycle path."""
        valid = self.epochs.validate_pipeline_dag()
        self.assertTrue(valid.valid)
        self.assertEqual(valid.topological_order[0], "marc_parse")

        cyclic_dag = {
            "marc_parse": ("rrf_search_ready",),
            "inverted_pack": ("marc_parse",),
            "rrf_search_ready": ("inverted_pack",),
        }
        bad = self.epochs.validate_pipeline_dag(cyclic_dag)
        self.assertFalse(bad.valid)
        self.assertGreaterEqual(len(bad.cycle_path), 3)
        self.assertEqual(bad.cycle_path[0], bad.cycle_path[-1])

    def test_upstream_config_change_invalidates_stage_cache(self) -> None:
        """Changing an upstream hyperparameter must invalidate cached stage outputs."""
        receipt, _, _ = self._publish_sample("baseline_marc_catalog.json", "epoch-0001", bm25_k1=1.5)
        self.assertEqual(receipt.status_code, "EPOCH_PUBLISHED")

        parse_key = receipt.stage_cache_keys["marc_parse"]
        hit = self.epochs.probe_stage(
            stage_name="inverted_pack",
            code_version="0.1.0",
            stage_config={"bm25_k1": 1.5},
            upstream_digest=parse_key,
            withdrawal_watermark=0,
        )
        self.assertTrue(hit.cache_hit)
        self.assertEqual(hit.cached_epoch_id, "epoch-0001")

        miss = self.epochs.probe_stage(
            stage_name="inverted_pack",
            code_version="0.1.0",
            stage_config={"bm25_k1": 2.1},
            upstream_digest=parse_key,
            withdrawal_watermark=0,
        )
        self.assertFalse(miss.cache_hit)
        self.assertEqual(miss.invalidation_reason, "UPSTREAM_CONFIG_OR_WATERMARK_CHANGED")

    def test_withdrawal_watermark_advance_invalidates_cache(self) -> None:
        """Advancing withdrawal watermark must invalidate prior stage cache keys."""
        receipt, _, _ = self._publish_sample("baseline_marc_catalog.json", "epoch-0001")
        parse_key = receipt.stage_cache_keys["marc_parse"]

        self.fences.submit_order(
            WithdrawalFenceOrder(
                order_id="WDF-CACHE-1",
                isbn13="9787111544937",
                reason_code="MISPRINT_RECALL",
                effective_from="2026-03-01T00:00:00Z",
                effective_until=None,
                expected_version=0,
                operator="qa",
            )
        )
        probe_after_fence = self.epochs.probe_stage(
            stage_name="inverted_pack",
            code_version="0.1.0",
            stage_config={"bm25_k1": 1.5},
            upstream_digest=parse_key,
        )
        self.assertFalse(probe_after_fence.cache_hit)
        self.assertEqual(probe_after_fence.invalidation_reason, "UPSTREAM_CONFIG_OR_WATERMARK_CHANGED")

    def test_atomic_epoch_publish_and_pointer_switch(self) -> None:
        _, inv1, q1 = self._publish_sample("baseline_marc_catalog.json", "epoch-0001")
        r2, _, _ = self._publish_sample(
            "incremental_catalog_batch.json",
            "epoch-0002",
            base_inv=inv1,
            base_quant=q1,
        )
        self.assertEqual(r2.previous_active_epoch, "epoch-0001")
        active = self.epochs.active_epoch()
        self.assertIsNotNone(active)
        assert active is not None
        self.assertEqual(active.epoch_id, "epoch-0002")
        self.assertEqual(active.inverted_doc_count, 10)

    def test_atomic_rollback_reverts_pointer_and_invalidates_newer_cache(self) -> None:
        _, inv1, q1 = self._publish_sample("baseline_marc_catalog.json", "epoch-0001")
        r2, _, _ = self._publish_sample(
            "incremental_catalog_batch.json",
            "epoch-0002",
            base_inv=inv1,
            base_quant=q1,
        )
        revert = self.epochs.revert_to_epoch("epoch-0001", reason="MISPRINT_BATCH_ROLLBACK")
        self.assertTrue(revert.reverted)
        self.assertEqual(revert.status_code, "EPOCH_REVERTED")
        self.assertEqual(revert.from_epoch, "epoch-0002")
        self.assertEqual(revert.to_epoch, "epoch-0001")
        self.assertIn("epoch-0002", revert.invalidated_epochs)

        active, bundle = self.epochs.active_bundle()
        self.assertIsNotNone(active)
        assert active is not None and bundle is not None
        self.assertEqual(active.epoch_id, "epoch-0001")
        self.assertEqual(bundle["inverted_segment"]["doc_count"], 6)

        probe_ep2 = self.epochs.probe_stage(
            stage_name="inverted_pack",
            code_version="0.1.0",
            stage_config={"bm25_k1": 1.5},
            upstream_digest=r2.stage_cache_keys["marc_parse"],
            withdrawal_watermark=0,
        )
        self.assertFalse(probe_ep2.cache_hit)

    def test_revert_missing_or_already_active_epoch(self) -> None:
        self._publish_sample("baseline_marc_catalog.json", "epoch-0001")
        same = self.epochs.revert_to_epoch("epoch-0001", reason="NOOP")
        self.assertFalse(same.reverted)
        self.assertEqual(same.status_code, "ALREADY_ON_TARGET_EPOCH")

        missing = self.epochs.revert_to_epoch("epoch-9999", reason="BAD_ID")
        self.assertFalse(missing.reverted)
        self.assertEqual(missing.status_code, "TARGET_EPOCH_NOT_FOUND")


if __name__ == "__main__":
    unittest.main()
