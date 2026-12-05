"""Unit tests for M4 withdrawal_fence including  window overlap and  optimistic locking."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from book_isbn_index.core.marc_store_db import MarcStoreDatabase
from book_isbn_index.withdrawal_fence.contracts import WithdrawalFenceOrder
from book_isbn_index.withdrawal_fence.service import WithdrawalFenceService


class TestWithdrawalFence(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = MarcStoreDatabase(Path(self._tmp.name) / "fence.sqlite3")
        self.service = WithdrawalFenceService(self.db)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_sqlite_wal_mode_enabled_and_monotonic_watermark(self) -> None:
        wm0 = self.service.watermark_state()
        self.assertEqual(wm0.journal_mode, "wal")
        self.assertEqual(wm0.watermark_seq, 0)

        dec = self.service.submit_order(
            WithdrawalFenceOrder(
                order_id="WDF-001",
                isbn13="9787101003048",
                reason_code="MISPRINT_RECALL",
                effective_from="2026-03-01T00:00:00Z",
                effective_until="2026-04-01T00:00:00Z",
                expected_version=0,
                operator="qa-lead",
            )
        )
        self.assertTrue(dec.accepted)
        self.assertEqual(dec.watermark_seq, 1)
        self.assertEqual(dec.current_version, 1)

    def test_overlapping_half_open_window_rejected(self) -> None:
        """Overlapping active half-open windows [start, end) for same ISBN must be rejected."""
        first = self.service.submit_order(
            WithdrawalFenceOrder(
                order_id="WDF-OV-1",
                isbn13="9787101003048",
                reason_code="MISPRINT_RECALL",
                effective_from="2026-03-01T00:00:00Z",
                effective_until="2026-04-01T00:00:00Z",
                expected_version=0,
                operator="qa-lead",
            )
        )
        self.assertTrue(first.accepted)

        overlap = self.service.submit_order(
            WithdrawalFenceOrder(
                order_id="WDF-OV-2",
                isbn13="9787101003048",
                reason_code="COPYRIGHT_HOLD",
                effective_from="2026-03-15T00:00:00Z",
                effective_until="2026-05-01T00:00:00Z",
                expected_version=1,
                operator="rights-desk",
            )
        )
        self.assertFalse(overlap.accepted)
        self.assertEqual(overlap.status_code, "WINDOW_OVERLAP_CONFLICT")
        self.assertEqual(len(overlap.conflicts), 1)
        self.assertEqual(overlap.conflicts[0].existing_order_id, "WDF-OV-1")

    def test_exact_abutting_half_open_windows_allowed(self) -> None:
        """Half-open intervals [t1, t2) and [t2, t3) meet cleanly at t2 without overlap."""
        self.service.submit_order(
            WithdrawalFenceOrder(
                order_id="WDF-ABUT-1",
                isbn13="9787101003048",
                reason_code="MISPRINT_RECALL",
                effective_from="2026-03-01T00:00:00Z",
                effective_until="2026-04-01T00:00:00Z",
                expected_version=0,
                operator="qa-lead",
            )
        )
        second = self.service.submit_order(
            WithdrawalFenceOrder(
                order_id="WDF-ABUT-2",
                isbn13="9787101003048",
                reason_code="MISPRINT_EXTENDED",
                effective_from="2026-04-01T00:00:00Z",
                effective_until="2026-05-01T00:00:00Z",
                expected_version=1,
                operator="qa-lead",
            )
        )
        self.assertTrue(second.accepted)
        self.assertEqual(second.current_version, 2)

        active_at_boundary = self.service.active_fence_records("2026-04-01T00:00:00Z")
        self.assertEqual([r.order_id for r in active_at_boundary], ["WDF-ABUT-2"])

    def test_stale_optimistic_lock_version_rejected(self) -> None:
        """Stale worker submitting expected_version=0 after version=1 must be rejected."""
        self.service.submit_order(
            WithdrawalFenceOrder(
                order_id="WDF-LOCK-1",
                isbn13="9787532776771",
                reason_code="COPYRIGHT_HOLD",
                effective_from="2026-03-01T00:00:00Z",
                effective_until="2026-04-01T00:00:00Z",
                expected_version=0,
                operator="worker-a",
            )
        )
        stale = self.service.submit_order(
            WithdrawalFenceOrder(
                order_id="WDF-LOCK-STALE",
                isbn13="9787532776771",
                reason_code="MISPRINT_RECALL",
                effective_from="2026-05-01T00:00:00Z",
                effective_until="2026-06-01T00:00:00Z",
                expected_version=0,
                operator="worker-stale",
            )
        )
        self.assertFalse(stale.accepted)
        self.assertEqual(stale.status_code, "STALE_VERSION_CONFLICT")
        self.assertEqual(stale.current_version, 1)
        self.assertEqual(self.service.current_watermark_seq(), 1)

    def test_revoke_order_respects_optimistic_lock_and_clears_active_set(self) -> None:
        self.service.submit_order(
            WithdrawalFenceOrder(
                order_id="WDF-REV-1",
                isbn13="9787101003048",
                reason_code="MISPRINT_RECALL",
                effective_from="2026-03-01T00:00:00Z",
                effective_until=None,
                expected_version=0,
                operator="qa-lead",
            )
        )
        bad_rev = self.service.revoke_order("WDF-REV-1", expected_version=0, operator="stale")
        self.assertFalse(bad_rev.accepted)
        self.assertEqual(bad_rev.status_code, "STALE_VERSION_CONFLICT")

        ok_rev = self.service.revoke_order("WDF-REV-1", expected_version=1, operator="qa-chief")
        self.assertTrue(ok_rev.accepted)
        self.assertEqual(ok_rev.status_code, "FENCE_REVOKED")
        self.assertEqual(self.service.active_withdrawn_isbns("2026-03-15T00:00:00Z"), set())

    def test_timezone_offset_normalization_and_invalid_range(self) -> None:
        bad = self.service.submit_order(
            WithdrawalFenceOrder(
                order_id="WDF-BAD-RANGE",
                isbn13="9787111544937",
                reason_code="MISPRINT_RECALL",
                effective_from="2026-03-10T00:00:00Z",
                effective_until="2026-03-10T00:00:00Z",
                expected_version=0,
                operator="qa",
            )
        )
        self.assertFalse(bad.accepted)
        self.assertEqual(bad.status_code, "INVALID_WINDOW_RANGE")

        ok = self.service.submit_order(
            WithdrawalFenceOrder(
                order_id="WDF-TZ-1",
                isbn13="9787111544937",
                reason_code="MISPRINT_RECALL",
                effective_from="2026-03-10T08:00:00+08:00",
                effective_until="2026-03-11T08:00:00+08:00",
                expected_version=0,
                operator="qa",
            )
        )
        self.assertTrue(ok.accepted)
        self.assertIn("9787111544937", self.service.active_withdrawn_isbns("2026-03-10T00:00:00Z"))
        self.assertNotIn("9787111544937", self.service.active_withdrawn_isbns("2026-03-11T00:00:00Z"))


if __name__ == "__main__":
    unittest.main()
