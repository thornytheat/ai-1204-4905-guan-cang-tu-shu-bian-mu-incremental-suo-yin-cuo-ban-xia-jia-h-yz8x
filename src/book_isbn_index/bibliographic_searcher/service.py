"""Public service facade for hybrid bibliographic RRF search with live withdrawal exclusion."""

from __future__ import annotations

from typing import Sequence

from book_isbn_index.bibliographic_searcher.contracts import (
    BibliographicQuery,
    EvaluationMetricsSummary,
    SearchConfig,
    SearchResponse,
)
from book_isbn_index.bibliographic_searcher.rrf_ranker import (
    check_ranking_scale_invariance,
    evaluate_single_query,
    fuse_rrf_with_ips,
    score_bm25_lexical,
    summarize_evaluation_batch,
)
from book_isbn_index.isbn_inverted_packer.contracts import InvertedSegment
from book_isbn_index.marc_delta_parser.service import MarcDeltaParserService
from book_isbn_index.subject_quant_shard.contracts import SubjectQuantShard
from book_isbn_index.subject_quant_shard.service import SubjectQuantShardService
from book_isbn_index.withdrawal_fence.service import WithdrawalFenceService


class BibliographicSearcherService:
    """Executes BM25 + INT8 subject-vector RRF retrieval while enforcing active withdrawal fences."""

    def __init__(
        self,
        config: SearchConfig | None = None,
        parser_service: MarcDeltaParserService | None = None,
        quant_service: SubjectQuantShardService | None = None,
        withdrawal_service: WithdrawalFenceService | None = None,
    ) -> None:
        self.config = config or SearchConfig()
        self._parser = parser_service or MarcDeltaParserService()
        self._quant = quant_service or SubjectQuantShardService()
        self._withdrawal = withdrawal_service

    def _resolve_excluded_isbns(
        self,
        as_of_iso: str,
        explicit_excluded: set[str] | None = None,
        max_watermark: int | None = None,
    ) -> set[str]:
        excluded: set[str] = set(explicit_excluded or ())
        if self._withdrawal is not None:
            excluded.update(
                self._withdrawal.active_withdrawn_isbns(
                    as_of_iso=as_of_iso,
                    max_watermark=max_watermark,
                )
            )
        return excluded

    def search(
        self,
        query: BibliographicQuery,
        inverted_segment: InvertedSegment,
        quant_shard: SubjectQuantShard,
        explicit_excluded: set[str] | None = None,
        bm25_scale_multiplier: float = 1.0,
        respect_segment_watermark: bool = False,
    ) -> SearchResponse:
        wm_cap = inverted_segment.withdrawal_watermark if respect_segment_watermark else None
        excluded = self._resolve_excluded_isbns(
            as_of_iso=query.as_of,
            explicit_excluded=explicit_excluded,
            max_watermark=wm_cap,
        )
        excluded_in_catalog = sorted(excluded & set(inverted_segment.documents.keys()))

        spans = self._parser.tokenize_text(query.text, field_name="query")
        query_terms = [span.normalized for span in spans]

        lex_ranked = score_bm25_lexical(
            segment=inverted_segment,
            query_terms=query_terms,
            config=self.config,
            excluded_isbns=excluded,
            score_multiplier=bm25_scale_multiplier,
        )
        vec_ranked: list[tuple[str, float]] = []
        if query.subject_vector:
            vec_ranked = self._quant.score_query(
                shard=quant_shard,
                query_vector=query.subject_vector,
                excluded_isbns=excluded,
            )

        hits = fuse_rrf_with_ips(
            lexical_ranked=lex_ranked,
            vector_ranked=vec_ranked,
            segment=inverted_segment,
            config=self.config,
            top_k=query.top_k,
        )
        total_candidates = len({isbn for isbn, _ in lex_ranked} | {isbn for isbn, _ in vec_ranked})
        status_code = "OK" if hits else "EMPTY_HIT_SET"

        return SearchResponse(
            query_id=query.query_id,
            catalog_epoch=inverted_segment.catalog_epoch,
            as_of=query.as_of,
            status_code=status_code,
            total_candidates=total_candidates,
            excluded_by_fence_count=len(excluded_in_catalog),
            excluded_isbns=tuple(excluded_in_catalog),
            hits=tuple(hits),
        )

    def evaluate_queries(
        self,
        queries: Sequence[BibliographicQuery],
        inverted_segment: InvertedSegment,
        quant_shard: SubjectQuantShard,
        explicit_excluded: set[str] | None = None,
    ) -> tuple[list[SearchResponse], EvaluationMetricsSummary]:
        responses: list[SearchResponse] = []
        eval_rows = []
        for query in queries:
            resp = self.search(
                query=query,
                inverted_segment=inverted_segment,
                quant_shard=quant_shard,
                explicit_excluded=explicit_excluded,
            )
            responses.append(resp)
            eval_rows.append(
                evaluate_single_query(
                    query_id=query.query_id,
                    ranked_isbns=[h.isbn13 for h in resp.hits],
                    relevant_isbns=query.relevant_isbns,
                    k=query.top_k,
                )
            )
        return responses, summarize_evaluation_batch(eval_rows)

    def verify_scale_invariance(
        self,
        query: BibliographicQuery,
        inverted_segment: InvertedSegment,
        quant_shard: SubjectQuantShard,
        scale_factor: float = 100.0,
    ) -> bool:
        excluded = self._resolve_excluded_isbns(as_of_iso=query.as_of)
        terms = [s.normalized for s in self._parser.tokenize_text(query.text, field_name="query")]
        lex_ranked = score_bm25_lexical(inverted_segment, terms, self.config, excluded_isbns=excluded)
        vec_ranked = (
            self._quant.score_query(quant_shard, query.subject_vector, excluded_isbns=excluded)
            if query.subject_vector
            else []
        )
        return check_ranking_scale_invariance(
            lexical_ranked=lex_ranked,
            vector_ranked=vec_ranked,
            segment=inverted_segment,
            config=self.config,
            scale_factor=scale_factor,
        )
