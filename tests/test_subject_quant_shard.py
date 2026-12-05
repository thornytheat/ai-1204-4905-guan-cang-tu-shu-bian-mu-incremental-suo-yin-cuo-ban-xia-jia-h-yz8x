"""Unit tests for M3 subject_quant_shard including  zero-tensor and zero-point guards."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from book_isbn_index.marc_delta_parser.service import MarcDeltaParserService
from book_isbn_index.subject_quant_shard.contracts import QuantShardConfig
from book_isbn_index.subject_quant_shard.service import SubjectQuantShardService


SAMPLE_DIR = Path(__file__).resolve().parents[1] / "sample_data"


class TestSubjectQuantShard(unittest.TestCase):
    def setUp(self) -> None:
        self.parser = MarcDeltaParserService()
        self.quant_asym = SubjectQuantShardService(QuantShardConfig(group_size=4, asymmetric=True))
        self.quant_sym = SubjectQuantShardService(QuantShardConfig(group_size=4, asymmetric=False))

    def test_all_zero_vector_safe_without_div_zero(self) -> None:
        """All-zero subject vector must not divide by zero and must dequantize to exact zeros."""
        zeros = [0.0] * 8
        entry = self.quant_asym.quantize_single("9787508088679", zeros)
        self.assertTrue(entry.all_zero)
        self.assertEqual(entry.l2_norm, 0.0)
        self.assertTrue(all(g.is_zero_group for g in entry.groups))

        deq = self.quant_asym.dequantize_single(entry)
        self.assertEqual(deq, [0.0] * 8)
        parity = self.quant_asym.verify_parity(zeros, entry)
        self.assertEqual(parity.max_abs_error, 0.0)
        self.assertTrue(parity.exact_zeros_preserved)

    def test_asymmetric_exact_zero_preservation_on_shifted_positive_group(self) -> None:
        """Asymmetric quantization must align zero_point to integer grid so real 0.0 stays 0.0."""
        vec = [0.0, 0.62, 0.85, 0.94, -0.73, 0.0, -0.15, 0.44]
        entry = self.quant_asym.quantize_single("9787111544937", vec)
        deq = self.quant_asym.dequantize_single(entry)
        self.assertEqual(deq[0], 0.0)
        self.assertEqual(deq[5], 0.0)

        parity = self.quant_asym.verify_parity(vec, entry)
        self.assertTrue(parity.exact_zeros_preserved)
        self.assertEqual(parity.zero_positions_checked, 2)
        self.assertLess(parity.max_abs_error, 0.01)

    def test_partial_zero_group_and_non_divisible_tail_group(self) -> None:
        svc = SubjectQuantShardService(QuantShardConfig(group_size=3, asymmetric=True))
        vec = [0.0, 0.0, 0.0, 0.35, -0.70, 0.0, 0.90]
        entry = svc.quantize_single("9780521865715", vec)
        self.assertEqual(len(entry.groups), 3)
        self.assertTrue(entry.groups[0].is_zero_group)
        self.assertFalse(entry.groups[1].is_zero_group)
        self.assertEqual(entry.groups[2].dim_end - entry.groups[2].dim_start, 1)
        parity = svc.verify_parity(vec, entry)
        self.assertTrue(parity.exact_zeros_preserved)
        self.assertLess(parity.max_abs_error, 0.01)

    def test_symmetric_mode_quantization_parity(self) -> None:
        vec = [0.82, -0.14, 0.0, 0.76, -0.61, 0.0, 0.22, -0.48]
        entry = self.quant_sym.quantize_single("9787302423287", vec)
        self.assertTrue(all(g.zero_point == 0 for g in entry.groups))
        parity = self.quant_sym.verify_parity(vec, entry)
        self.assertTrue(parity.exact_zeros_preserved)
        self.assertLess(parity.max_abs_error, 0.01)

    def test_shard_build_scoring_and_exclusion(self) -> None:
        base_json = json.loads((SAMPLE_DIR / "baseline_marc_catalog.json").read_text(encoding="utf-8"))
        records = self.parser.parse_batch(base_json).parsed_records
        shard = self.quant_asym.build_shard(records, catalog_epoch="ep-q1", withdrawal_watermark=1)
        self.assertEqual(shard.vector_count, 6)
        self.assertEqual(shard.zero_vector_count, 0)

        query_vec = [0.24, 0.72, 0.95, 0.19, 0.11, 0.88, 0.79, 0.0]
        ranked = self.quant_asym.score_query(shard, query_vec)
        self.assertEqual(ranked[0][0], "9780521865715")

        filtered = self.quant_asym.score_query(shard, query_vec, excluded_isbns={"9780521865715"})
        self.assertNotIn("9780521865715", [isbn for isbn, _ in filtered])

    def test_shard_serialization_and_degraded_audit(self) -> None:
        deg_json = json.loads((SAMPLE_DIR / "degraded_misprint_batch.json").read_text(encoding="utf-8"))
        records = self.parser.parse_batch(deg_json).parsed_records
        shard = self.quant_asym.build_shard(records, catalog_epoch="ep-deg", withdrawal_watermark=4)
        self.assertEqual(shard.zero_vector_count, 1)

        reloaded = self.quant_asym.load_shard(self.quant_asym.export_shard(shard))
        self.assertEqual(reloaded.vector_count, shard.vector_count)
        self.assertEqual(reloaded.zero_vector_count, 1)
        audit = self.quant_asym.audit_shard_records(records, reloaded)
        self.assertTrue(audit["all_exact_zeros_preserved"])
        self.assertLess(audit["worst_max_abs_error"], 0.01)


if __name__ == "__main__":
    unittest.main()
