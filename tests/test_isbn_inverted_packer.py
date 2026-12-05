"""Unit tests for M2 isbn_inverted_packer including  Welford variance stability."""

from __future__ import annotations

import json
import math
import unittest
from pathlib import Path

from book_isbn_index.isbn_inverted_packer.contracts import InvertedPackConfig
from book_isbn_index.isbn_inverted_packer.service import IsbnInvertedPackerService
from book_isbn_index.marc_delta_parser.service import MarcDeltaParserService


SAMPLE_DIR = Path(__file__).resolve().parents[1] / "sample_data"


class TestIsbnInvertedPacker(unittest.TestCase):
    def setUp(self) -> None:
        self.parser = MarcDeltaParserService()
        self.packer = IsbnInvertedPackerService(InvertedPackConfig())

    def test_welford_extreme_constant_offset_stability(self) -> None:
        """Extreme offset 1e9 + tiny deltas must not suffer catastrophic cancellation or NaN."""
        values = [1e9 + 1e-3, 1e9 + 2e-3, 1e9 + 3e-3, 1e9 + 4e-3]
        z_scores, stats = self.packer.normalize_weights(values)
        self.assertFalse(stats.constant_input)
        self.assertTrue(math.isfinite(stats.variance))
        self.assertGreater(stats.variance, 0.0)
        expected_var = 1.25e-6
        self.assertAlmostEqual(stats.variance, expected_var, places=9)
        for z in z_scores:
            self.assertTrue(math.isfinite(z))
        self.assertAlmostEqual(sum(z_scores), 0.0, places=10)

    def test_constant_zero_variance_no_div_zero(self) -> None:
        """Identical document weights must produce finite zero z-scores without division by zero."""
        values = [50000.0, 50000.0, 50000.0, 50000.0]
        z_scores, stats = self.packer.normalize_weights(values)
        self.assertTrue(stats.constant_input)
        self.assertEqual(stats.variance, 0.0)
        self.assertGreater(stats.stddev, 0.0)
        self.assertEqual(z_scores, [0.0, 0.0, 0.0, 0.0])

    def test_pack_baseline_and_incremental_merge(self) -> None:
        base_json = json.loads((SAMPLE_DIR / "baseline_marc_catalog.json").read_text(encoding="utf-8"))
        inc_json = json.loads((SAMPLE_DIR / "incremental_catalog_batch.json").read_text(encoding="utf-8"))
        base_records = self.parser.parse_batch(base_json).parsed_records
        inc_records = self.parser.parse_batch(inc_json).parsed_records

        seg1 = self.packer.build_segment(base_records, catalog_epoch="ep-1", withdrawal_watermark=0)
        self.assertEqual(seg1.doc_count, 6)
        self.assertIsNone(seg1.parent_epoch)

        seg2 = self.packer.build_segment(
            inc_records,
            catalog_epoch="ep-2",
            base_segment=seg1,
            withdrawal_watermark=2,
        )
        self.assertEqual(seg2.doc_count, 10)
        self.assertEqual(seg2.parent_epoch, "ep-1")
        self.assertEqual(seg2.withdrawal_watermark, 2)

        diff = self.packer.diff_segments(seg1, seg2)
        self.assertEqual(len(diff["added_isbns"]), 4)
        self.assertEqual(diff["doc_count_delta"], 4)

    def test_delete_operation_removes_document_and_records_tombstone(self) -> None:
        base_json = json.loads((SAMPLE_DIR / "baseline_marc_catalog.json").read_text(encoding="utf-8"))
        base_records = self.parser.parse_batch(base_json).parsed_records
        seg1 = self.packer.build_segment(base_records, catalog_epoch="ep-1")

        del_batch = {
            "batch_id": "del-01",
            "records": [
                {
                    "control_number": "CNB-DEL-1",
                    "operation": "DELETE",
                    "fields": {"020": "978-7-111-54493-7", "245": "Deleted Title"},
                    "subject_vector": [0.0] * 8,
                }
            ],
        }
        del_records = self.parser.parse_batch(del_batch).parsed_records
        seg2 = self.packer.build_segment(del_records, catalog_epoch="ep-2", base_segment=seg1)
        self.assertEqual(seg2.doc_count, 5)
        self.assertNotIn("9787111544937", seg2.documents)
        self.assertIn("9787111544937", seg2.deleted_isbns)

    def test_serialization_roundtrip_preserves_postings_and_idf(self) -> None:
        base_json = json.loads((SAMPLE_DIR / "baseline_marc_catalog.json").read_text(encoding="utf-8"))
        records = self.parser.parse_batch(base_json).parsed_records
        seg = self.packer.build_segment(records, catalog_epoch="ep-rt", withdrawal_watermark=3)

        exported = self.packer.export_segment(seg)
        reloaded = self.packer.load_segment(exported)
        self.assertEqual(reloaded.catalog_epoch, seg.catalog_epoch)
        self.assertEqual(reloaded.doc_count, seg.doc_count)
        self.assertEqual(reloaded.withdrawal_watermark, 3)
        self.assertEqual(set(reloaded.postings.keys()), set(seg.postings.keys()))
        for term, idf_val in seg.idf_table.items():
            self.assertAlmostEqual(reloaded.idf_table[term], idf_val, places=10)

    def test_inspect_term_and_integrity_validation(self) -> None:
        degraded_json = json.loads((SAMPLE_DIR / "degraded_misprint_batch.json").read_text(encoding="utf-8"))
        records = self.parser.parse_batch(degraded_json).parsed_records
        seg = self.packer.build_segment(records, catalog_epoch="ep-deg")
        integrity = self.packer.validate_segment_integrity(seg)
        self.assertTrue(integrity["valid"])
        self.assertEqual(integrity["doc_count"], 3)

        term_info = self.packer.inspect_term(seg, "古籍")
        self.assertEqual(term_info["df"], 1)
        self.assertGreater(term_info["idf"], 0.0)


if __name__ == "__main__":
    unittest.main()
