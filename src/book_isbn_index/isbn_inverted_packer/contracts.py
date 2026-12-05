"""Data contracts for epoch-stamped inverted bibliographic segments and Welford weight normalization."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class InvertedPackConfig:
    """BM25, field boost, and Welford numerical stabilization parameters."""

    bm25_k1: float = 1.5
    bm25_b: float = 0.75
    welford_eps: float = 1e-8
    field_boosts: dict[str, float] = field(
        default_factory=lambda: {
            "title": 2.4,
            "subtitle": 1.6,
            "author": 1.8,
            "subject": 1.5,
            "imprint": 0.8,
        }
    )

    def to_dict(self) -> dict[str, Any]:
        return {
            "bm25_k1": self.bm25_k1,
            "bm25_b": self.bm25_b,
            "welford_eps": self.welford_eps,
            "field_boosts": dict(sorted(self.field_boosts.items())),
        }


@dataclass(frozen=True)
class WelfordStatsSummary:
    """Single-pass Welford mean/variance statistics for document circulation weights."""

    count: int
    mean: float
    variance: float
    stddev: float
    eps: float
    constant_input: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "count": self.count,
            "mean": self.mean,
            "variance": self.variance,
            "stddev": self.stddev,
            "eps": self.eps,
            "constant_input": self.constant_input,
        }


@dataclass(frozen=True)
class PostingEntry:
    """One term-to-ISBN posting entry with boosted term frequency and normalized document prior."""

    isbn13: str
    raw_tf: int
    weighted_tf: float
    fields_hit: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "isbn13": self.isbn13,
            "raw_tf": self.raw_tf,
            "weighted_tf": round(self.weighted_tf, 6),
            "fields_hit": list(self.fields_hit),
        }


@dataclass(frozen=True)
class DocumentPostingMeta:
    """Per-book metadata stored in an inverted segment for BM25 scoring and provenance."""

    isbn13: str
    control_number: str
    title: str
    author: str
    call_number: str
    doc_length: float
    circulation_weight: float
    normalized_weight_z: float
    prior_exposure_rank: int
    term_weights: dict[str, tuple[int, float, tuple[str, ...]]] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "isbn13": self.isbn13,
            "control_number": self.control_number,
            "title": self.title,
            "author": self.author,
            "call_number": self.call_number,
            "doc_length": round(self.doc_length, 6),
            "circulation_weight": self.circulation_weight,
            "normalized_weight_z": round(self.normalized_weight_z, 8),
            "prior_exposure_rank": self.prior_exposure_rank,
            "unique_terms": len(self.term_weights),
        }


@dataclass(frozen=True)
class InvertedSegment:
    """Immutable epoch-stamped inverted index segment across active catalog ISBNs."""

    catalog_epoch: str
    parent_epoch: str | None
    withdrawal_watermark: int
    config_digest: str
    doc_count: int
    avg_doc_length: float
    weight_stats: WelfordStatsSummary
    documents: dict[str, DocumentPostingMeta]
    postings: dict[str, tuple[PostingEntry, ...]]
    idf_table: dict[str, float]
    deleted_isbns: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "catalog_epoch": self.catalog_epoch,
            "parent_epoch": self.parent_epoch,
            "withdrawal_watermark": self.withdrawal_watermark,
            "config_digest": self.config_digest,
            "doc_count": self.doc_count,
            "avg_doc_length": round(self.avg_doc_length, 6),
            "weight_stats": self.weight_stats.to_dict(),
            "documents": {k: v.to_dict() for k, v in sorted(self.documents.items())},
            "term_count": len(self.postings),
            "deleted_isbns": list(self.deleted_isbns),
        }
