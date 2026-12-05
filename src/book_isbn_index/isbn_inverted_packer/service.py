"""Public service facade for epoch-stamped inverted segment packing and Welford weight normalization."""

from __future__ import annotations

import math
from typing import Any, Sequence

from book_isbn_index.isbn_inverted_packer.contracts import (
    InvertedPackConfig,
    InvertedSegment,
    WelfordStatsSummary,
)
from book_isbn_index.isbn_inverted_packer.posting_packer import (
    compute_welford_z_scores,
    config_fingerprint,
    deserialize_inverted_segment,
    pack_inverted_segment,
    serialize_inverted_segment,
)
from book_isbn_index.marc_delta_parser.contracts import ParsedBibliographicRecord


class IsbnInvertedPackerService:
    """Packs MARC delta records into BM25 inverted segments with stable Welford document weight normalization."""

    def __init__(self, config: InvertedPackConfig | None = None) -> None:
        self.config = config or InvertedPackConfig()

    def fingerprint(self) -> str:
        return config_fingerprint(self.config)

    def normalize_weights(self, weights: Sequence[float]) -> tuple[list[float], WelfordStatsSummary]:
        return compute_welford_z_scores(weights, eps=self.config.welford_eps)

    def build_segment(
        self,
        records: Sequence[ParsedBibliographicRecord],
        catalog_epoch: str,
        base_segment: InvertedSegment | None = None,
        withdrawal_watermark: int = 0,
    ) -> InvertedSegment:
        return pack_inverted_segment(
            records=records,
            catalog_epoch=catalog_epoch,
            config=self.config,
            base_segment=base_segment,
            withdrawal_watermark=withdrawal_watermark,
        )

    def export_segment(self, segment: InvertedSegment) -> dict[str, Any]:
        return serialize_inverted_segment(segment)

    def load_segment(self, payload: dict[str, Any]) -> InvertedSegment:
        return deserialize_inverted_segment(payload)

    def inspect_term(self, segment: InvertedSegment, term: str) -> dict[str, Any]:
        entries = segment.postings.get(term, ())
        return {
            "term": term,
            "catalog_epoch": segment.catalog_epoch,
            "df": len(entries),
            "idf": round(segment.idf_table.get(term, 0.0), 6),
            "postings": [entry.to_dict() for entry in entries],
        }

    def diff_segments(self, older: InvertedSegment | None, newer: InvertedSegment) -> dict[str, Any]:
        old_isbns = set(older.documents.keys()) if older is not None else set()
        new_isbns = set(newer.documents.keys())
        added = sorted(new_isbns - old_isbns)
        removed = sorted(old_isbns - new_isbns)
        common = sorted(old_isbns & new_isbns)
        updated: list[str] = []
        if older is not None:
            for isbn in common:
                prev_doc = older.documents[isbn]
                curr_doc = newer.documents[isbn]
                if (
                    prev_doc.title != curr_doc.title
                    or prev_doc.doc_length != curr_doc.doc_length
                    or prev_doc.circulation_weight != curr_doc.circulation_weight
                ):
                    updated.append(isbn)
        return {
            "from_epoch": older.catalog_epoch if older is not None else None,
            "to_epoch": newer.catalog_epoch,
            "added_isbns": added,
            "removed_isbns": removed,
            "updated_isbns": updated,
            "doc_count_delta": newer.doc_count - (older.doc_count if older is not None else 0),
        }

    def validate_segment_integrity(self, segment: InvertedSegment) -> dict[str, Any]:
        issues: list[str] = []
        if segment.doc_count != len(segment.documents):
            issues.append("doc_count mismatch with documents dictionary")
        if not math.isfinite(segment.weight_stats.variance) or segment.weight_stats.variance < 0.0:
            issues.append("non-finite or negative Welford variance")
        for isbn, doc in segment.documents.items():
            if not math.isfinite(doc.normalized_weight_z):
                issues.append(f"non-finite normalized_weight_z for {isbn}")
        return {
            "catalog_epoch": segment.catalog_epoch,
            "valid": not issues,
            "issue_count": len(issues),
            "issues": issues,
            "doc_count": segment.doc_count,
            "term_count": len(segment.postings),
        }
