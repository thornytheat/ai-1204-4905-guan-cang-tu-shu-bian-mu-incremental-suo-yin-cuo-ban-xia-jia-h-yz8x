"""BM25 lexical scorer, RRF + IPS rank fusion, and empty-safe IR evaluator."""

from __future__ import annotations

import math
from typing import Mapping, Sequence

from book_isbn_index.bibliographic_searcher.contracts import (
    EvaluationMetricsSummary,
    QueryEvalRecord,
    SearchConfig,
    SearchHit,
)
from book_isbn_index.isbn_inverted_packer.contracts import InvertedSegment


def score_bm25_lexical(
    segment: InvertedSegment,
    query_terms: Sequence[str],
    config: SearchConfig,
    excluded_isbns: set[str] | None = None,
    score_multiplier: float = 1.0,
) -> list[tuple[str, float]]:
    """Compute BM25 scores over an InvertedSegment while skipping fenced/withdrawn ISBNs."""
    if not query_terms or segment.doc_count == 0:
        return []
    excluded = excluded_isbns or set()
    avg_dl = segment.avg_doc_length if segment.avg_doc_length > 0.0 else 1.0
    k1 = config.bm25_k1
    b = config.bm25_b

    scores: dict[str, float] = {}
    unique_terms = list(dict.fromkeys(query_terms))
    for term in unique_terms:
        postings = segment.postings.get(term)
        if not postings:
            continue
        idf = segment.idf_table.get(term, 0.0)
        for entry in postings:
            if entry.isbn13 in excluded:
                continue
            doc_meta = segment.documents.get(entry.isbn13)
            if doc_meta is None:
                continue
            tf = entry.weighted_tf
            denom = tf + k1 * (1.0 - b + b * (doc_meta.doc_length / avg_dl))
            if denom <= 0.0:
                continue
            contrib = idf * ((tf * (k1 + 1.0)) / denom)
            scores[entry.isbn13] = scores.get(entry.isbn13, 0.0) + contrib

    ranked = [(isbn, sc * score_multiplier) for isbn, sc in scores.items() if sc > 0.0]
    ranked.sort(key=lambda item: (-item[1], item[0]))
    return ranked


def compute_ips_weight(
    prior_exposure_rank: int,
    gamma: float = 0.65,
    min_propensity: float = 0.08,
) -> float:
    """Compute Inverse Propensity Score (IPS) weight from historical shelf exposure position."""
    safe_rank = max(1, int(prior_exposure_rank))
    propensity = max(min_propensity, 1.0 / (float(safe_rank) ** gamma))
    return 1.0 / propensity


def fuse_rrf_with_ips(
    lexical_ranked: Sequence[tuple[str, float]],
    vector_ranked: Sequence[tuple[str, float]],
    segment: InvertedSegment,
    config: SearchConfig,
    top_k: int | None = None,
) -> list[SearchHit]:
    """Fuse heterogeneous BM25 and vector channels via scale-invariant RRF + IPS debiasing."""
    limit = top_k if top_k is not None else config.default_top_k
    if limit <= 0:
        return []

    lex_ranks: dict[str, tuple[int, float]] = {}
    for pos, (isbn, sc) in enumerate(lexical_ranked, start=1):
        lex_ranks[isbn] = (pos, sc)

    vec_ranks: dict[str, tuple[int, float]] = {}
    for pos, (isbn, sc) in enumerate(vector_ranked, start=1):
        vec_ranks[isbn] = (pos, sc)

    candidate_isbns = sorted(set(lex_ranks.keys()) | set(vec_ranks.keys()))
    if not candidate_isbns:
        return []

    scored_rows: list[tuple[float, float, str, dict[str, object]]] = []
    for isbn in candidate_isbns:
        doc_meta = segment.documents.get(isbn)
        if doc_meta is None:
            continue
        lex_pair = lex_ranks.get(isbn)
        vec_pair = vec_ranks.get(isbn)

        rrf_val = 0.0
        if lex_pair is not None:
            rrf_val += config.lexical_weight / float(config.rrf_k + lex_pair[0])
        if vec_pair is not None:
            rrf_val += config.vector_weight / float(config.rrf_k + vec_pair[0])

        ips_w = compute_ips_weight(
            prior_exposure_rank=doc_meta.prior_exposure_rank,
            gamma=config.ips_gamma,
            min_propensity=config.ips_min_propensity,
        )
        if config.enable_ips_debias:
            ips_multiplier = 1.0 + config.ips_blend * math.log1p(max(0.0, ips_w - 1.0))
            final_score = rrf_val * ips_multiplier
        else:
            final_score = rrf_val

        scored_rows.append(
            (
                final_score,
                rrf_val,
                isbn,
                {
                    "doc": doc_meta,
                    "lex_pair": lex_pair,
                    "vec_pair": vec_pair,
                    "ips_w": ips_w,
                },
            )
        )

    scored_rows.sort(key=lambda item: (-item[0], -item[1], item[2]))
    hits: list[SearchHit] = []
    for rank_idx, (final_score, rrf_val, isbn, info) in enumerate(scored_rows[:limit], start=1):
        doc_meta = info["doc"]
        lex_pair = info["lex_pair"]
        vec_pair = info["vec_pair"]
        hits.append(
            SearchHit(
                rank=rank_idx,
                isbn13=isbn,
                title=doc_meta.title,
                author=doc_meta.author,
                call_number=doc_meta.call_number,
                rrf_score=rrf_val,
                ips_adjusted_score=final_score,
                bm25_score=lex_pair[1] if lex_pair is not None else 0.0,
                bm25_rank=lex_pair[0] if lex_pair is not None else None,
                vector_score=vec_pair[1] if vec_pair is not None else 0.0,
                vector_rank=vec_pair[0] if vec_pair is not None else None,
                prior_exposure_rank=doc_meta.prior_exposure_rank,
                ips_weight=float(info["ips_w"]),
            )
        )
    return hits


def evaluate_single_query(
    query_id: str,
    ranked_isbns: Sequence[str],
    relevant_isbns: Sequence[str],
    k: int = 10,
) -> QueryEvalRecord:
    """Evaluate Precision@K, Recall@K, NDCG@K, MRR, and PR-AUC safely under empty sets."""
    rel_set = set(relevant_isbns)
    top_pred = list(ranked_isbns[: max(k, 0)])

    if not rel_set and not top_pred:
        return QueryEvalRecord(
            query_id=query_id,
            status_code="EMPTY_HIT_AND_EMPTY_TRUTH",
            precision_at_k=0.0,
            recall_at_k=0.0,
            ndcg_at_k=0.0,
            mrr=0.0,
            pr_auc=0.0,
            hit_count=0,
            relevant_count=0,
        )
    if not rel_set:
        return QueryEvalRecord(
            query_id=query_id,
            status_code="NO_RELEVANT_GROUND_TRUTH",
            precision_at_k=0.0,
            recall_at_k=0.0,
            ndcg_at_k=0.0,
            mrr=0.0,
            pr_auc=0.0,
            hit_count=len(top_pred),
            relevant_count=0,
        )
    if not top_pred:
        return QueryEvalRecord(
            query_id=query_id,
            status_code="EMPTY_HIT_SET",
            precision_at_k=0.0,
            recall_at_k=0.0,
            ndcg_at_k=0.0,
            mrr=0.0,
            pr_auc=0.0,
            hit_count=0,
            relevant_count=len(rel_set),
        )

    hits_found = 0
    dcg = 0.0
    mrr = 0.0
    ap_sum = 0.0
    for idx, isbn in enumerate(top_pred, start=1):
        if isbn in rel_set:
            hits_found += 1
            dcg += 1.0 / math.log2(idx + 1.0)
            if mrr == 0.0:
                mrr = 1.0 / float(idx)
            ap_sum += hits_found / float(idx)

    ideal_hits = min(len(rel_set), len(top_pred))
    idcg = sum(1.0 / math.log2(pos + 1.0) for pos in range(1, ideal_hits + 1))
    ndcg = (dcg / idcg) if idcg > 0.0 else 0.0
    precision = hits_found / float(len(top_pred))
    recall = hits_found / float(len(rel_set))
    pr_auc = ap_sum / float(len(rel_set))

    return QueryEvalRecord(
        query_id=query_id,
        status_code="OK",
        precision_at_k=precision,
        recall_at_k=recall,
        ndcg_at_k=ndcg,
        mrr=mrr,
        pr_auc=pr_auc,
        hit_count=len(top_pred),
        relevant_count=len(rel_set),
    )


def summarize_evaluation_batch(records: Sequence[QueryEvalRecord]) -> EvaluationMetricsSummary:
    """Aggregate per-query metrics without dividing by zero when all queries lack ground truth."""
    total = len(records)
    empty_hits = sum(1 for r in records if r.hit_count == 0)
    empty_truth = sum(1 for r in records if r.relevant_count == 0)
    valid = [r for r in records if r.relevant_count > 0]
    denom = float(len(valid))
    if denom == 0.0:
        return EvaluationMetricsSummary(
            total_queries=total,
            evaluated_queries=0,
            empty_hit_queries=empty_hits,
            empty_ground_truth_queries=empty_truth,
            macro_precision=0.0,
            macro_recall=0.0,
            macro_ndcg=0.0,
            macro_mrr=0.0,
            macro_pr_auc=0.0,
            per_query=tuple(records),
        )
    return EvaluationMetricsSummary(
        total_queries=total,
        evaluated_queries=len(valid),
        empty_hit_queries=empty_hits,
        empty_ground_truth_queries=empty_truth,
        macro_precision=sum(r.precision_at_k for r in valid) / denom,
        macro_recall=sum(r.recall_at_k for r in valid) / denom,
        macro_ndcg=sum(r.ndcg_at_k for r in valid) / denom,
        macro_mrr=sum(r.mrr for r in valid) / denom,
        macro_pr_auc=sum(r.pr_auc for r in valid) / denom,
        per_query=tuple(records),
    )


def check_ranking_scale_invariance(
    lexical_ranked: Sequence[tuple[str, float]],
    vector_ranked: Sequence[tuple[str, float]],
    segment: InvertedSegment,
    config: SearchConfig,
    scale_factor: float = 100.0,
) -> bool:
    """Verify  invariance: scaling one channel's raw scores does not alter RRF ranking order."""
    baseline = fuse_rrf_with_ips(lexical_ranked, vector_ranked, segment, config)
    scaled_lex = [(isbn, sc * scale_factor) for isbn, sc in lexical_ranked]
    scaled = fuse_rrf_with_ips(scaled_lex, vector_ranked, segment, config)
    return [h.isbn13 for h in baseline] == [h.isbn13 for h in scaled]
