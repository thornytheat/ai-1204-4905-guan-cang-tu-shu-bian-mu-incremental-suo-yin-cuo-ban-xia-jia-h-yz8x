"""Unit tests for M6 bibliographic_searcher including  RRF/IPS fusion and  empty safety."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from book_isbn_index.bibliographic_searcher.contracts import BibliographicQuery, SearchConfig
from book_isbn_index.bibliographic_searcher.service import BibliographicSearcherService
from book_isbn_index.core.marc_store_db import MarcStoreDatabase
from book_isbn_index.isbn_inverted_packer.service import IsbnInvertedPackerService
from book_isbn_index.marc_delta_parser.service import MarcDeltaParserService
from book_isbn_index.subject_quant_shard.service import SubjectQuantShardService
from book_isbn_index.withdrawal_fence.contracts import WithdrawalFenceOrder
from book_isbn_index.withdrawal_fence.service import WithdrawalFenceService


SAMPLE_DIR = Path(__file__).resolve().parents[1] / "sample_data"


class TestBibliographicSearcher(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = MarcStoreDatabase(Path(self._tmp.name) / "search.sqlite3")
        self.fences = WithdrawalFenceService(self.db)
        self.parser = MarcDeltaParserService()
        self.packer = IsbnInvertedPackerService()
        self.quantizer = SubjectQuantShardService()

        base = json.loads((SAMPLE_DIR / "baseline_marc_catalog.json").read_text(encoding="utf-8"))
        inc = json.loads((SAMPLE_DIR / "incremental_catalog_batch.json").read_text(encoding="utf-8"))
        recs = self.parser.parse_batch(base).parsed_records + self.parser.parse_batch(inc).parsed_records
        self.inv_seg = self.packer.build_segment(recs, catalog_epoch="epoch-s1")
        self.q_shard = self.quantizer.build_shard(recs, catalog_epoch="epoch-s1")
        self.searcher = BibliographicSearcherService(
            config=SearchConfig(enable_ips_debias=True),
            parser_service=self.parser,
            quant_service=self.quantizer,
            withdrawal_service=self.fences,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_rrf_scale_invariance_under_bm25_scaling(self) -> None:
        """Multiplying BM25 scores by 250x must not change RRF fused ranking order."""
        query = BibliographicQuery(
            query_id="Q-INV-1",
            text="倒排索引 多路召回 秩融合",
            subject_vector=(0.22, 0.80, 0.94, 0.16, 0.09, 0.90, 0.80, 0.12),
            top_k=6,
        )
        base_resp = self.searcher.search(query, self.inv_seg, self.q_shard, bm25_scale_multiplier=1.0)
        scaled_resp = self.searcher.search(query, self.inv_seg, self.q_shard, bm25_scale_multiplier=250.0)
        self.assertEqual([h.isbn13 for h in base_resp.hits], [h.isbn13 for h in scaled_resp.hits])
        self.assertTrue(self.searcher.verify_scale_invariance(query, self.inv_seg, self.q_shard, scale_factor=500.0))

    def test_ips_position_debiasing_lifts_tail_exposure_books(self) -> None:
        """IPS debiasing assigns higher weight to deep-position tail items than top-exposed items."""
        no_ips = BibliographicSearcherService(
            config=SearchConfig(enable_ips_debias=False),
            parser_service=self.parser,
            quant_service=self.quantizer,
            withdrawal_service=self.fences,
        )
        query = BibliographicQuery(
            query_id="Q-IPS-1",
            text="信息检索 推荐系统 倒排索引",
            subject_vector=(0.22, 0.80, 0.94, 0.16, 0.09, 0.90, 0.80, 0.12),
            top_k=5,
        )
        resp_plain = no_ips.search(query, self.inv_seg, self.q_shard)
        resp_ips = self.searcher.search(query, self.inv_seg, self.q_shard)
        self.assertGreater(len(resp_ips.hits), 1)
        by_isbn_ips = {h.isbn13: h for h in resp_ips.hits}
        by_isbn_plain = {h.isbn13: h for h in resp_plain.hits}
        tail_isbn = "9787121316623"  # prior_exposure_rank=14
        self.assertIn(tail_isbn, by_isbn_ips)
        self.assertGreater(by_isbn_ips[tail_isbn].ips_weight, 1.0)
        self.assertGreater(by_isbn_ips[tail_isbn].ips_adjusted_score, by_isbn_plain[tail_isbn].ips_adjusted_score)

    def test_empty_hit_query_returns_safe_status_without_exception(self) -> None:
        """Zero-hit query with zero vector returns EMPTY_HIT_SET safely with no division by zero."""
        query = BibliographicQuery(
            query_id="Q-EMPTY-1",
            text="不存在的外星冷门词条xyz999",
            subject_vector=(0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0),
            top_k=5,
        )
        resp = self.searcher.search(query, self.inv_seg, self.q_shard)
        self.assertEqual(resp.status_code, "EMPTY_HIT_SET")
        self.assertEqual(len(resp.hits), 0)
        self.assertEqual(resp.total_candidates, 0)

    def test_evaluation_handles_empty_truth_and_empty_hits_safely(self) -> None:
        """Batch evaluation computes PR-AUC/NDCG/MRR safely when queries have empty truth or zero hits."""
        queries = [
            BibliographicQuery(
                query_id="Q-VALID",
                text="倒排索引 多路召回",
                subject_vector=(0.22, 0.80, 0.94, 0.16, 0.09, 0.90, 0.80, 0.12),
                top_k=5,
                relevant_isbns=("9787121316623", "9780521865715"),
            ),
            BibliographicQuery(
                query_id="Q-NO-TRUTH",
                text="不存在词条xyz999",
                subject_vector=(0.0,) * 8,
                top_k=5,
                relevant_isbns=(),
            ),
            BibliographicQuery(
                query_id="Q-EMPTY-HITS-WITH-TRUTH",
                text="不存在词条abc888",
                subject_vector=(0.0,) * 8,
                top_k=5,
                relevant_isbns=("9787111544937",),
            ),
        ]
        _, summary = self.searcher.evaluate_queries(queries, self.inv_seg, self.q_shard)
        self.assertEqual(summary.total_queries, 3)
        self.assertEqual(summary.evaluated_queries, 2)
        self.assertEqual(summary.empty_hit_queries, 2)
        self.assertEqual(summary.empty_ground_truth_queries, 1)
        self.assertGreater(summary.macro_ndcg, 0.0)
        self.assertGreater(summary.macro_pr_auc, 0.0)
        statuses = {q.query_id: q.status_code for q in summary.per_query}
        self.assertEqual(statuses["Q-NO-TRUTH"], "EMPTY_HIT_AND_EMPTY_TRUTH")
        self.assertEqual(statuses["Q-EMPTY-HITS-WITH-TRUTH"], "EMPTY_HIT_SET")

    def test_active_withdrawal_fence_excludes_fenced_isbn_from_results(self) -> None:
        self.fences.submit_order(
            WithdrawalFenceOrder(
                order_id="WDF-SRCH-1",
                isbn13="9787101003048",
                reason_code="MISPRINT_RECALL",
                effective_from="2026-03-01T00:00:00Z",
                effective_until="2026-04-01T00:00:00Z",
                expected_version=0,
                operator="qa",
            )
        )
        query_during = BibliographicQuery(
            query_id="Q-FENCE-IN",
            text="古籍版本 目录学",
            subject_vector=(0.05, 0.21, 0.68, 0.11, 0.73, 0.34, 0.88, 0.04),
            top_k=5,
            as_of="2026-03-15T10:00:00Z",
        )
        resp_in = self.searcher.search(query_during, self.inv_seg, self.q_shard)
        self.assertNotIn("9787101003048", [h.isbn13 for h in resp_in.hits])
        self.assertIn("9787101003048", resp_in.excluded_isbns)

        query_after = BibliographicQuery(
            query_id="Q-FENCE-OUT",
            text="古籍版本 目录学",
            subject_vector=(0.05, 0.21, 0.68, 0.11, 0.73, 0.34, 0.88, 0.04),
            top_k=5,
            as_of="2026-04-02T00:00:00Z",
        )
        resp_out = self.searcher.search(query_after, self.inv_seg, self.q_shard)
        self.assertEqual(resp_out.hits[0].isbn13, "9787101003048")

    def test_lexical_only_search_without_subject_vector(self) -> None:
        query = BibliographicQuery(
            query_id="Q-LEX-ONLY",
            text="机器学习 统计学习",
            subject_vector=(),
            top_k=3,
        )
        resp = self.searcher.search(query, self.inv_seg, self.q_shard)
        self.assertEqual(resp.status_code, "OK")
        self.assertEqual(resp.hits[0].isbn13, "9787302423287")
        self.assertIsNone(resp.hits[0].vector_rank)


if __name__ == "__main__":
    unittest.main()
