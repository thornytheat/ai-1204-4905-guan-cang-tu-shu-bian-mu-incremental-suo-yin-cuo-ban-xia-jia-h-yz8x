"""Data contracts for hybrid bibliographic RRF search, IPS debiasing, and empty-safe IR metrics."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class SearchConfig:
    """Parameters governing BM25, RRF fusion, and IPS exposure-position debiasing."""

    bm25_k1: float = 1.5
    bm25_b: float = 0.75
    rrf_k: int = 60
    lexical_weight: float = 1.0
    vector_weight: float = 1.0
    ips_gamma: float = 0.65
    ips_min_propensity: float = 0.08
    ips_blend: float = 0.015
    enable_ips_debias: bool = True
    default_top_k: int = 10

    def to_dict(self) -> dict[str, Any]:
        return {
            "bm25_k1": self.bm25_k1,
            "bm25_b": self.bm25_b,
            "rrf_k": self.rrf_k,
            "lexical_weight": self.lexical_weight,
            "vector_weight": self.vector_weight,
            "ips_gamma": self.ips_gamma,
            "ips_min_propensity": self.ips_min_propensity,
            "ips_blend": self.ips_blend,
            "enable_ips_debias": self.enable_ips_debias,
            "default_top_k": self.default_top_k,
        }


@dataclass(frozen=True)
class BibliographicQuery:
    """Hybrid library search query containing lexical text and optional subject embedding vector."""

    query_id: str
    text: str
    subject_vector: tuple[float, ...] = ()
    top_k: int = 10
    as_of: str = "2026-03-15T10:00:00Z"
    relevant_isbns: tuple[str, ...] = ()


@dataclass(frozen=True)
class SearchHit:
    """One ranked library title emitted by RRF + IPS hybrid retrieval."""

    rank: int
    isbn13: str
    title: str
    author: str
    call_number: str
    rrf_score: float
    ips_adjusted_score: float
    bm25_score: float
    bm25_rank: int | None
    vector_score: float
    vector_rank: int | None
    prior_exposure_rank: int
    ips_weight: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "rank": self.rank,
            "isbn13": self.isbn13,
            "title": self.title,
            "author": self.author,
            "call_number": self.call_number,
            "rrf_score": round(self.rrf_score, 8),
            "ips_adjusted_score": round(self.ips_adjusted_score, 8),
            "bm25_score": round(self.bm25_score, 6),
            "bm25_rank": self.bm25_rank,
            "vector_score": round(self.vector_score, 6),
            "vector_rank": self.vector_rank,
            "prior_exposure_rank": self.prior_exposure_rank,
            "ips_weight": round(self.ips_weight, 6),
        }


@dataclass(frozen=True)
class SearchResponse:
    """Complete hybrid search response including withdrawal exclusion count and empty-hit status."""

    query_id: str
    catalog_epoch: str
    as_of: str
    status_code: str
    total_candidates: int
    excluded_by_fence_count: int
    excluded_isbns: tuple[str, ...]
    hits: tuple[SearchHit, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "query_id": self.query_id,
            "catalog_epoch": self.catalog_epoch,
            "as_of": self.as_of,
            "status_code": self.status_code,
            "total_candidates": self.total_candidates,
            "excluded_by_fence_count": self.excluded_by_fence_count,
            "excluded_isbns": list(self.excluded_isbns),
            "hit_count": len(self.hits),
            "hits": [h.to_dict() for h in self.hits],
        }


@dataclass(frozen=True)
class QueryEvalRecord:
    """Per-query IR evaluation metrics with explicit empty-set diagnostics."""

    query_id: str
    status_code: str
    precision_at_k: float
    recall_at_k: float
    ndcg_at_k: float
    mrr: float
    pr_auc: float
    hit_count: int
    relevant_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "query_id": self.query_id,
            "status_code": self.status_code,
            "precision_at_k": round(self.precision_at_k, 6),
            "recall_at_k": round(self.recall_at_k, 6),
            "ndcg_at_k": round(self.ndcg_at_k, 6),
            "mrr": round(self.mrr, 6),
            "pr_auc": round(self.pr_auc, 6),
            "hit_count": self.hit_count,
            "relevant_count": self.relevant_count,
        }


@dataclass(frozen=True)
class EvaluationMetricsSummary:
    """Batch IR evaluation summary separating valid queries from empty-hit / empty-truth cases."""

    total_queries: int
    evaluated_queries: int
    empty_hit_queries: int
    empty_ground_truth_queries: int
    macro_precision: float
    macro_recall: float
    macro_ndcg: float
    macro_mrr: float
    macro_pr_auc: float
    per_query: tuple[QueryEvalRecord, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_queries": self.total_queries,
            "evaluated_queries": self.evaluated_queries,
            "empty_hit_queries": self.empty_hit_queries,
            "empty_ground_truth_queries": self.empty_ground_truth_queries,
            "macro_precision": round(self.macro_precision, 6),
            "macro_recall": round(self.macro_recall, 6),
            "macro_ndcg": round(self.macro_ndcg, 6),
            "macro_mrr": round(self.macro_mrr, 6),
            "macro_pr_auc": round(self.macro_pr_auc, 6),
            "per_query": [q.to_dict() for q in self.per_query],
        }
