"""Welford single-pass variance stabilization and incremental inverted segment builder."""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from typing import Sequence

from book_isbn_index.isbn_inverted_packer.contracts import (
    DocumentPostingMeta,
    InvertedPackConfig,
    InvertedSegment,
    PostingEntry,
    WelfordStatsSummary,
)
from book_isbn_index.marc_delta_parser.contracts import ParsedBibliographicRecord


@dataclass
class _WelfordAccumulator:
    """Shifted single-pass Welford accumulator immune to catastrophic cancellation."""

    count: int = 0
    anchor: float = 0.0
    shifted_mean: float = 0.0
    m2: float = 0.0

    def update(self, value: float) -> None:
        if not math.isfinite(value):
            raise ValueError(f"Welford accumulator received non-finite value: {value!r}")
        if self.count == 0:
            self.anchor = value
        shifted = value - self.anchor
        self.count += 1
        delta = shifted - self.shifted_mean
        self.shifted_mean += delta / self.count
        delta2 = shifted - self.shifted_mean
        self.m2 += delta * delta2

    def finalize(self, eps: float) -> WelfordStatsSummary:
        if self.count == 0:
            return WelfordStatsSummary(
                count=0,
                mean=0.0,
                variance=0.0,
                stddev=math.sqrt(eps),
                eps=eps,
                constant_input=True,
            )
        variance = max(0.0, self.m2 / self.count)
        stddev = math.sqrt(variance + eps)
        is_constant = variance <= 1e-18
        return WelfordStatsSummary(
            count=self.count,
            mean=self.anchor + self.shifted_mean,
            variance=variance,
            stddev=stddev,
            eps=eps,
            constant_input=is_constant,
        )


def compute_welford_z_scores(
    values: Sequence[float],
    eps: float = 1e-8,
) -> tuple[list[float], WelfordStatsSummary]:
    """Compute centered z-scores via shifted single-pass Welford reduction with eps inside sqrt(var + eps)."""
    if eps <= 0.0:
        raise ValueError(f"welford_eps must be positive, got {eps}")
    acc = _WelfordAccumulator()
    for val in values:
        acc.update(float(val))
    summary = acc.finalize(eps=eps)
    if summary.count == 0:
        return [], summary
    normalized: list[float] = []
    for val in values:
        centered = (float(val) - acc.anchor) - acc.shifted_mean
        z_val = 0.0 if summary.constant_input else (centered / summary.stddev)
        normalized.append(z_val)
    return normalized, summary


def config_fingerprint(config: InvertedPackConfig) -> str:
    payload = json.dumps(config.to_dict(), sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:16]


def _extract_doc_terms(
    record: ParsedBibliographicRecord,
    config: InvertedPackConfig,
) -> tuple[float, dict[str, tuple[int, float, tuple[str, ...]]]]:
    """Aggregate weighted term frequencies and effective boosted length for a single MARC record."""
    counts: dict[str, int] = {}
    weighted: dict[str, float] = {}
    fields_map: dict[str, set[str]] = {}
    doc_len = 0.0
    for span in record.tokens:
        boost = float(config.field_boosts.get(span.field_name, 1.0))
        term = span.normalized
        counts[term] = counts.get(term, 0) + 1
        weighted[term] = weighted.get(term, 0.0) + boost
        fields_map.setdefault(term, set()).add(span.field_name)
        doc_len += boost
    packed_terms = {
        term: (counts[term], weighted[term], tuple(sorted(fields_map[term])))
        for term in sorted(counts)
    }
    return max(doc_len, 1.0), packed_terms


def pack_inverted_segment(
    records: Sequence[ParsedBibliographicRecord],
    catalog_epoch: str,
    config: InvertedPackConfig,
    base_segment: InvertedSegment | None = None,
    withdrawal_watermark: int = 0,
) -> InvertedSegment:
    """Pack or incrementally merge bibliographic records into an immutable inverted index segment."""
    working_docs: dict[str, DocumentPostingMeta] = {}
    deleted_set: set[str] = set()

    if base_segment is not None:
        working_docs.update(base_segment.documents)
        deleted_set.update(base_segment.deleted_isbns)

    for rec in records:
        if rec.operation == "DELETE":
            working_docs.pop(rec.isbn13, None)
            deleted_set.add(rec.isbn13)
            continue
        deleted_set.discard(rec.isbn13)
        doc_len, term_weights = _extract_doc_terms(rec, config)
        working_docs[rec.isbn13] = DocumentPostingMeta(
            isbn13=rec.isbn13,
            control_number=rec.control_number,
            title=rec.title,
            author=rec.author,
            call_number=rec.call_number,
            doc_length=doc_len,
            circulation_weight=rec.circulation_weight,
            normalized_weight_z=0.0,
            prior_exposure_rank=rec.prior_exposure_rank,
            term_weights=term_weights,
        )

    ordered_isbns = sorted(working_docs.keys())
    raw_weights = [working_docs[isbn].circulation_weight for isbn in ordered_isbns]
    z_scores, weight_stats = compute_welford_z_scores(raw_weights, eps=config.welford_eps)

    final_docs: dict[str, DocumentPostingMeta] = {}
    postings_lists: dict[str, list[PostingEntry]] = {}
    total_len = 0.0

    for isbn, z_val in zip(ordered_isbns, z_scores):
        meta = working_docs[isbn]
        updated = DocumentPostingMeta(
            isbn13=meta.isbn13,
            control_number=meta.control_number,
            title=meta.title,
            author=meta.author,
            call_number=meta.call_number,
            doc_length=meta.doc_length,
            circulation_weight=meta.circulation_weight,
            normalized_weight_z=z_val,
            prior_exposure_rank=meta.prior_exposure_rank,
            term_weights=meta.term_weights,
        )
        final_docs[isbn] = updated
        total_len += updated.doc_length
        for term, (raw_tf, weighted_tf, fields_hit) in updated.term_weights.items():
            postings_lists.setdefault(term, []).append(
                PostingEntry(
                    isbn13=isbn,
                    raw_tf=raw_tf,
                    weighted_tf=weighted_tf,
                    fields_hit=fields_hit,
                )
            )

    doc_count = len(final_docs)
    avg_len = (total_len / doc_count) if doc_count > 0 else 0.0
    idf_table: dict[str, float] = {}
    frozen_postings: dict[str, tuple[PostingEntry, ...]] = {}
    for term in sorted(postings_lists):
        entries = tuple(sorted(postings_lists[term], key=lambda item: item.isbn13))
        frozen_postings[term] = entries
        df = len(entries)
        idf_table[term] = math.log(1.0 + (doc_count - df + 0.5) / (df + 0.5))

    return InvertedSegment(
        catalog_epoch=catalog_epoch,
        parent_epoch=base_segment.catalog_epoch if base_segment is not None else None,
        withdrawal_watermark=withdrawal_watermark,
        config_digest=config_fingerprint(config),
        doc_count=doc_count,
        avg_doc_length=avg_len,
        weight_stats=weight_stats,
        documents=final_docs,
        postings=frozen_postings,
        idf_table=idf_table,
        deleted_isbns=tuple(sorted(deleted_set)),
    )


def serialize_inverted_segment(segment: InvertedSegment) -> dict[str, object]:
    """Serialize an InvertedSegment into a lossless JSON-compatible dictionary."""
    return {
        "catalog_epoch": segment.catalog_epoch,
        "parent_epoch": segment.parent_epoch,
        "withdrawal_watermark": segment.withdrawal_watermark,
        "config_digest": segment.config_digest,
        "doc_count": segment.doc_count,
        "avg_doc_length": segment.avg_doc_length,
        "weight_stats": segment.weight_stats.to_dict(),
        "deleted_isbns": list(segment.deleted_isbns),
        "documents": {
            isbn: {
                "isbn13": doc.isbn13,
                "control_number": doc.control_number,
                "title": doc.title,
                "author": doc.author,
                "call_number": doc.call_number,
                "doc_length": doc.doc_length,
                "circulation_weight": doc.circulation_weight,
                "normalized_weight_z": doc.normalized_weight_z,
                "prior_exposure_rank": doc.prior_exposure_rank,
                "term_weights": {
                    term: [raw_tf, weighted_tf, list(fields_hit)]
                    for term, (raw_tf, weighted_tf, fields_hit) in doc.term_weights.items()
                },
            }
            for isbn, doc in sorted(segment.documents.items())
        },
    }


def deserialize_inverted_segment(payload: dict[str, object]) -> InvertedSegment:
    """Reconstruct a full InvertedSegment from serialized storage JSON."""
    raw_stats = payload["weight_stats"]
    assert isinstance(raw_stats, dict)
    stats = WelfordStatsSummary(
        count=int(raw_stats["count"]),
        mean=float(raw_stats["mean"]),
        variance=float(raw_stats["variance"]),
        stddev=float(raw_stats["stddev"]),
        eps=float(raw_stats["eps"]),
        constant_input=bool(raw_stats["constant_input"]),
    )
    raw_docs = payload["documents"]
    assert isinstance(raw_docs, dict)
    docs: dict[str, DocumentPostingMeta] = {}
    postings_lists: dict[str, list[PostingEntry]] = {}
    for isbn, d in raw_docs.items():
        term_weights: dict[str, tuple[int, float, tuple[str, ...]]] = {}
        for term, triple in d["term_weights"].items():
            raw_tf, weighted_tf, fields_hit = int(triple[0]), float(triple[1]), tuple(triple[2])
            term_weights[term] = (raw_tf, weighted_tf, fields_hit)
            postings_lists.setdefault(term, []).append(
                PostingEntry(
                    isbn13=isbn,
                    raw_tf=raw_tf,
                    weighted_tf=weighted_tf,
                    fields_hit=fields_hit,
                )
            )
        docs[isbn] = DocumentPostingMeta(
            isbn13=str(d["isbn13"]),
            control_number=str(d["control_number"]),
            title=str(d["title"]),
            author=str(d["author"]),
            call_number=str(d["call_number"]),
            doc_length=float(d["doc_length"]),
            circulation_weight=float(d["circulation_weight"]),
            normalized_weight_z=float(d["normalized_weight_z"]),
            prior_exposure_rank=int(d["prior_exposure_rank"]),
            term_weights=term_weights,
        )
    doc_count = len(docs)
    idf_table: dict[str, float] = {}
    frozen_postings: dict[str, tuple[PostingEntry, ...]] = {}
    for term in sorted(postings_lists):
        entries = tuple(sorted(postings_lists[term], key=lambda item: item.isbn13))
        frozen_postings[term] = entries
        df = len(entries)
        idf_table[term] = math.log(1.0 + (doc_count - df + 0.5) / (df + 0.5))

    return InvertedSegment(
        catalog_epoch=str(payload["catalog_epoch"]),
        parent_epoch=str(payload["parent_epoch"]) if payload.get("parent_epoch") is not None else None,
        withdrawal_watermark=int(payload["withdrawal_watermark"]),
        config_digest=str(payload["config_digest"]),
        doc_count=doc_count,
        avg_doc_length=float(payload["avg_doc_length"]),
        weight_stats=stats,
        documents=docs,
        postings=frozen_postings,
        idf_table=idf_table,
        deleted_isbns=tuple(str(x) for x in payload.get("deleted_isbns", [])),
    )
