"""M6 bibliographic_searcher: Hybrid BM25 + INT8 vector RRF/IPS search with safe empty-hit metrics."""

from book_isbn_index.bibliographic_searcher.contracts import (
    BibliographicQuery,
    EvaluationMetricsSummary,
    QueryEvalRecord,
    SearchConfig,
    SearchHit,
    SearchResponse,
)
from book_isbn_index.bibliographic_searcher.service import BibliographicSearcherService

__all__ = [
    "BibliographicQuery",
    "BibliographicSearcherService",
    "EvaluationMetricsSummary",
    "QueryEvalRecord",
    "SearchConfig",
    "SearchHit",
    "SearchResponse",
]
