"""Unit tests for M8 point_in_time_replay: event-time replay, late-fence rulings, rollback, idempotency."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from book_isbn_index.catalog_epoch_revert.service import CatalogEpochRevertService
from book_isbn_index.cli import BookCatalogRuntime
from book_isbn_index.core.marc_store_db import MarcStoreDatabase
from book_isbn_index.isbn_inverted_packer.service import IsbnInvertedPackerService
from book_isbn_index.marc_delta_parser.service import MarcDeltaParserService
from book_isbn_index.point_in_time_replay.contracts import ReplayScope
from book_isbn_index.point_in_time_replay.service import PointInTimeReplayService
from book_isbn_index.subject_quant_shard.service import SubjectQuantShardService
from book_isbn_index.withdrawal_fence.contracts import WithdrawalFenceOrder
from book_isbn_index.withdrawal_fence.service import WithdrawalFenceService


SAMPLE_DIR = Path(__file__).resolve().parents[1] / "sample_data"


class FakeClock:
    """Deterministic, manually-advanced UTC clock for controlling event (ingestion/publish) time."""

    def __init__(self, start: str = "2026-01-01T00:00:00Z") -> None:
        self.current = start

    def __call__(self) -> str:
        return self.current

    def advance_to(self, value: str) -> None:
        self.current = value


class PointInTimeReplayTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.clock = FakeClock()
        self.db = MarcStoreDatabase(root / "replay.sqlite3", clock=self.clock)
        self.fences = WithdrawalFenceService(self.db)
        self.epochs = CatalogEpochRevertService(self.db, withdrawal_service=self.fences)
        self.parser = MarcDeltaParserService()
        self.packer = IsbnInvertedPackerService()
        self.quantizer = SubjectQuantShardService()
        self.replay = PointInTimeReplayService(
            db=self.db,
            epoch_service=self.epochs,
            fence_service=self.fences,
            packer=self.packer,
            quantizer=self.quantizer,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _publish(self, filename: str, epoch_id: str, at: str, base_inv=None, base_quant=None):
        self.clock.advance_to(at)
        payload = json.loads((SAMPLE_DIR / filename).read_text(encoding="utf-8"))
        recs = self.parser.parse_batch(payload).parsed_records
        wm = self.fences.current_watermark_seq()
        inv = self.packer.build_segment(recs, catalog_epoch=epoch_id, base_segment=base_inv, withdrawal_watermark=wm)
        qsh = self.quantizer.build_shard(recs, catalog_epoch=epoch_id, base_shard=base_quant, withdrawal_watermark=wm)
        bundle = {
            "inverted_segment": self.packer.export_segment(inv),
            "quant_shard": self.quantizer.export_shard(qsh),
        }
        receipt = self.epochs.publish_epoch(
            epoch_id=epoch_id,
            batch_id=payload["batch_id"],
            inverted_segment=inv,
            quant_shard=qsh,
            serialized_bundle=bundle,
            code_version="0.1.0",
            stage_configs={"marc_parse": {"normalize_nfkc": True}},
            upstream_digest="upstream-digest-v1",
        )
        return receipt, inv, qsh

    def _withdraw(self, **kwargs) -> str:
        self.clock.advance_to(kwargs.pop("at"))
        order = WithdrawalFenceOrder(
            order_id=kwargs["order_id"],
            isbn13=kwargs["isbn13"],
            reason_code=kwargs.get("reason_code", "MISPRINT_RECALL"),
            effective_from=kwargs["effective_from"],
            effective_until=kwargs.get("effective_until"),
            expected_version=kwargs.get("expected_version", 0),
            operator=kwargs.get("operator", "qa"),
        )
        decision = self.fences.submit_order(order)
        self.assertTrue(decision.accepted, msg=decision.message)
        return decision.watermark_seq


class TestPointInTimeReplay(PointInTimeReplayTestBase):
    def test_replay_excludes_batches_published_after_point_in_time(self) -> None:
        """Batches published after the replay instant must not appear in the historical catalog."""
        _, inv1, q1 = self._publish("baseline_marc_catalog.json", "epoch-0001", at="2026-02-01T00:00:00Z")
        self._publish("incremental_catalog_batch.json", "epoch-0002", at="2026-03-10T00:00:00Z",
                       base_inv=inv1, base_quant=q1)

        receipt = self.replay.replay_as_of("2026-02-15T00:00:00Z")
        self.assertEqual(receipt.status_code, "REPLAY_RECONCILED_OK")
        self.assertEqual(receipt.epoch_resolution.epoch_id, "epoch-0001")
        self.assertEqual(receipt.catalog_total, 6)
        self.assertEqual(len(receipt.searchable_isbns), 6)
        # Incremental-only ISBNs must be absent at the earlier point-in-time.
        self.assertNotIn("9787121316623", receipt.searchable_isbns)
        self.assertNotIn("9787101003048", receipt.searchable_isbns)

    def test_replay_applies_only_fences_effective_and_ingested_at_point_in_time(self) -> None:
        _, inv1, q1 = self._publish("baseline_marc_catalog.json", "epoch-0001", at="2026-02-01T00:00:00Z")
        self._publish("incremental_catalog_batch.json", "epoch-0002", at="2026-03-01T08:00:00Z",
                       base_inv=inv1, base_quant=q1)
        # Fence ingested 2026-03-05, effective window covers 2026-03-15.
        self._withdraw(
            order_id="WDF-T-1", isbn13="9787101003048",
            effective_from="2026-03-01T00:00:00Z", effective_until="2026-04-01T00:00:00Z",
            expected_version=0, at="2026-03-05T00:00:00Z",
        )

        # At 2026-03-15 the fence is both ingested and effective -> ISBN suppressed.
        mid = self.replay.replay_as_of("2026-03-15T00:00:00Z")
        self.assertIn("9787101003048", mid.withdrawn_in_catalog_isbns)
        self.assertNotIn("9787101003048", mid.searchable_isbns)
        self.assertEqual(mid.snapshot_watermark_cap, 1)

        # At 2026-03-03 the order existed but was not yet effective -> still searchable.
        before_window = self.replay.replay_as_of("2026-03-03T00:00:00Z")
        self.assertIn("9787101003048", before_window.searchable_isbns)
        self.assertEqual(before_window.withdrawn_in_catalog_isbns, ())

        # At 2026-02-20 the order had not been ingested yet; baseline catalog fully searchable, cap 0.
        before_ingest = self.replay.replay_as_of("2026-02-20T00:00:00Z")
        self.assertEqual(before_ingest.epoch_resolution.epoch_id, "epoch-0001")
        self.assertEqual(before_ingest.catalog_total, 6)
        self.assertEqual(len(before_ingest.searchable_isbns), 6)
        self.assertEqual(before_ingest.snapshot_watermark_cap, 0)
        self.assertEqual(before_ingest.withdrawn_in_catalog_isbns, ())

    def test_late_supplementary_withdrawal_is_advisory_only_and_does_not_rewrite_history(self) -> None:
        """A late withdrawal pointing at an in-catalog edition must be advisory, never applied."""
        _, inv1, q1 = self._publish("baseline_marc_catalog.json", "epoch-0001", at="2026-02-01T00:00:00Z")
        self._publish("incremental_catalog_batch.json", "epoch-0002", at="2026-03-01T08:00:00Z",
                       base_inv=inv1, base_quant=q1)
        replay_instant = "2026-03-15T10:00:00Z"
        # Late order ingested AFTER the replay instant but its window reaches back over it.
        self._withdraw(
            order_id="WDF-LATE-1", isbn13="9787101003048",
            reason_code="MISPRINT_LATE_CONFIRMATION",
            effective_from="2026-03-01T00:00:00Z", effective_until="2026-05-01T00:00:00Z",
            expected_version=0, at="2026-03-20T00:00:00Z",
        )

        receipt = self.replay.replay_as_of(replay_instant)
        # The edition was searchable at the instant because the order did not exist then.
        self.assertIn("9787101003048", receipt.searchable_isbns)
        self.assertNotIn("9787101003048", receipt.withdrawn_in_catalog_isbns)
        self.assertEqual(receipt.snapshot_watermark_cap, 0)
        # But it is surfaced as an advisory, explicitly non-applicable to the historical snapshot.
        self.assertEqual(len(receipt.late_advisories), 1)
        advisory = receipt.late_advisories[0]
        self.assertEqual(advisory.order_id, "WDF-LATE-1")
        self.assertTrue(advisory.window_covered_as_of)
        self.assertTrue(advisory.was_in_catalog_at_as_of)
        self.assertTrue(advisory.applicability.startswith("NOT_APPLIED_TO_HISTORICAL_SNAPSHOT"))

    def test_replay_after_rollback_restores_previously_effective_generation(self) -> None:
        """Once an epoch is rolled back, a replay at that instant resolves to the restored old epoch."""
        _, inv1, q1 = self._publish("baseline_marc_catalog.json", "epoch-0001", at="2026-02-01T00:00:00Z")
        self._publish("incremental_catalog_batch.json", "epoch-0002", at="2026-03-01T08:00:00Z",
                       base_inv=inv1, base_quant=q1)

        before = self.replay.replay_as_of("2026-03-05T00:00:00Z")
        self.assertEqual(before.epoch_resolution.epoch_id, "epoch-0002")
        self.assertEqual(before.catalog_total, 10)

        # Roll back to baseline on 2026-03-08.
        self.clock.advance_to("2026-03-08T00:00:00Z")
        revert = self.epochs.revert_to_epoch("epoch-0001", reason="MISPRINT_BATCH_ROLLBACK")
        self.assertTrue(revert.reverted)

        after = self.replay.replay_as_of("2026-03-09T00:00:00Z")
        self.assertEqual(after.epoch_resolution.epoch_id, "epoch-0001")
        self.assertEqual(after.epoch_resolution.activation_action, "REVERT")
        self.assertEqual(after.catalog_total, 6)
        self.assertNotIn("9787121316623", after.searchable_isbns)
        # The pre-rollback instant still resolves to epoch-0002 (history is append-only/immutable).
        unchanged = self.replay.replay_as_of("2026-03-05T00:00:00Z")
        self.assertEqual(unchanged.epoch_resolution.epoch_id, "epoch-0002")

    def test_same_point_in_time_rerun_is_idempotent_and_keeps_watermark(self) -> None:
        self._publish("baseline_marc_catalog.json", "epoch-0001", at="2026-02-01T00:00:00Z")
        self._withdraw(
            order_id="WDF-IDEM-1", isbn13="9787302423287",
            effective_from="2026-03-01T00:00:00Z", effective_until="2026-04-01T00:00:00Z",
            expected_version=0, at="2026-03-02T00:00:00Z",
        )
        wm_before = self.fences.current_watermark_seq()
        instant = "2026-03-15T00:00:00Z"

        first = self.replay.replay_as_of(instant)
        second = self.replay.replay_as_of(instant)
        third = self.replay.replay_as_of(instant, scope=ReplayScope(as_of=instant, operator="other"))

        self.assertEqual(first.replay_id, second.replay_id)
        self.assertFalse(first.rerun_of_existing)
        self.assertTrue(second.rerun_of_existing)
        self.assertEqual(third.rerun_count, 3)
        # Identical snapshot content -> same digest, no drift.
        self.assertEqual(first.snapshot_digest, second.snapshot_digest)
        self.assertFalse(third.drift_detected)
        self.assertEqual(first.searchable_isbns, second.searchable_isbns)
        self.assertEqual(first.withdrawn_in_catalog_isbns, second.withdrawn_in_catalog_isbns)
        # Replay is read-only: watermark never moves.
        self.assertEqual(self.fences.current_watermark_seq(), wm_before)
        self.assertEqual(second.live_watermark_at_run, wm_before)
        # One logical ledger row for the point-in-time, despite three runs.
        entries = self.replay.list_replay_entries()
        self.assertEqual(len(entries), 1)
        self.assertIsNotNone(entries[0]["ledger_id"])
        self.assertEqual(second.ledger_id, first.ledger_id)

    def test_replay_before_any_epoch_returns_not_found_status(self) -> None:
        receipt = self.replay.replay_as_of("2026-01-15T00:00:00Z")
        self.assertEqual(receipt.status_code, "NO_EPOCH_VISIBLE_AT_AS_OF")
        self.assertIsNone(receipt.epoch_resolution)

    def test_replay_receipt_carries_verifiable_digest_and_invariants(self) -> None:
        self._publish("baseline_marc_catalog.json", "epoch-0001", at="2026-02-01T00:00:00Z")
        self._withdraw(
            order_id="WDF-RCP-1", isbn13="9787111544937",
            effective_from="2026-03-01T00:00:00Z", effective_until=None,
            expected_version=0, at="2026-03-02T00:00:00Z",
        )
        receipt = self.replay.replay_as_of("2026-03-15T00:00:00Z")
        self.assertEqual(len(receipt.snapshot_digest), 64)
        check_names = {c.name for c in receipt.invariant_checks}
        self.assertEqual(
            check_names,
            {
                "catalog_partition_conservation",
                "inverted_quant_isbn_parity",
                "snapshot_watermark_caps_visible_fences",
                "replay_is_read_only_watermark_preserved",
            },
        )
        self.assertTrue(all(c.passed for c in receipt.invariant_checks))
        self.assertEqual(
            len(receipt.searchable_isbns) + len(receipt.withdrawn_in_catalog_isbns),
            receipt.catalog_total,
        )
        withdrawn = next(i for i in receipt.withdrawn_items if i.isbn13 == "9787111544937")
        self.assertEqual(withdrawn.suppressing_order_id, "WDF-RCP-1")
        self.assertFalse(withdrawn.searchable)


class TestPointInTimeReplayRuntimeIntegration(PointInTimeReplayTestBase):
    def _runtime(self, clock: FakeClock | None = None) -> BookCatalogRuntime:
        return BookCatalogRuntime(
            db_path=Path(self._tmp.name) / "runtime.sqlite3",
            manifest_dir=Path(self._tmp.name) / "manifests",
            clock=clock,
        )

    def test_runtime_replay_end_to_end_with_late_order_and_rollback(self) -> None:
        rt_clock = FakeClock("2026-01-20T00:00:00Z")
        rt = self._runtime(clock=rt_clock)
        base = json.loads((SAMPLE_DIR / "baseline_marc_catalog.json").read_text(encoding="utf-8"))
        inc = json.loads((SAMPLE_DIR / "incremental_catalog_batch.json").read_text(encoding="utf-8"))
        rt_clock.advance_to("2026-02-01T00:00:00Z")
        rt.publish_batch(base, epoch_id="epoch-0001", as_of="2026-02-15T00:00:00Z")
        rt_clock.advance_to("2026-03-02T00:00:00Z")
        rt.publish_batch(inc, epoch_id="epoch-0002", as_of="2026-03-05T00:00:00Z")
        rt_clock.advance_to("2026-03-10T00:00:00Z")
        rt.apply_withdrawal(
            {
                "order_id": "WDF-RT-1",
                "isbn13": "9787532776771",
                "reason_code": "COPYRIGHT_HOLD",
                "effective_from": "2026-03-01T00:00:00Z",
                "effective_until": None,
                "expected_version": 0,
                "operator": "legal",
            },
            as_of="2026-03-15T10:00:00Z",
        )
        wm = rt.fences.current_watermark_seq()

        receipt = rt.replay_point_in_time("2026-03-15T10:00:00Z")
        self.assertEqual(receipt["status_code"], "REPLAY_RECONCILED_OK")
        self.assertEqual(receipt["epoch_resolution"]["epoch_id"], "epoch-0002")
        self.assertIn("9787532776771", receipt["withdrawn_in_catalog_isbns"])
        self.assertTrue(receipt["watermark_unchanged_by_replay"])
        # Replay did not advance the live withdrawal watermark.
        self.assertEqual(rt.fences.current_watermark_seq(), wm)

        # A late order ingested after the instant stays out of the historical snapshot but is advised.
        late_isbn = "9787101003048"
        rt_clock.advance_to("2026-03-25T00:00:00Z")
        rt.apply_withdrawal(
            {
                "order_id": "WDF-RT-LATE",
                "isbn13": late_isbn,
                "reason_code": "MISPRINT_LATE_CONFIRMATION",
                "effective_from": "2026-03-01T00:00:00Z",
                "effective_until": "2026-05-01T00:00:00Z",
                "expected_version": 0,
                "operator": "qa-late",
            },
            as_of="2026-03-25T00:00:00Z",
        )
        historical = rt.replay_point_in_time("2026-03-15T10:00:00Z")
        self.assertIn(late_isbn, historical["searchable_isbns"])
        self.assertEqual(
            [a["order_id"] for a in historical["late_withdrawal_advisories"]],
            ["WDF-RT-LATE"],
        )

        # Roll back to baseline; a replay after the rollback resolves to the restored old epoch.
        rt_clock.advance_to("2026-04-01T00:00:00Z")
        rt.revert_epoch("epoch-0001", reason="RUNTIME_ROLLBACK", as_of="2026-04-01T00:00:00Z")
        restored = rt.replay_point_in_time("2026-04-05T00:00:00Z")
        self.assertEqual(restored["epoch_resolution"]["epoch_id"], "epoch-0001")
        self.assertEqual(restored["epoch_resolution"]["activation_action"], "REVERT")
        self.assertEqual(restored["catalog_total"], 6)


if __name__ == "__main__":
    unittest.main()
