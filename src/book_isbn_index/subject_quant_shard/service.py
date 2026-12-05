"""Public service facade for grouped INT8 subject vector sharding and similarity scoring."""

from __future__ import annotations

from typing import Any, Sequence

from book_isbn_index.marc_delta_parser.contracts import ParsedBibliographicRecord
from book_isbn_index.subject_quant_shard.contracts import (
    QuantParityReport,
    QuantShardConfig,
    QuantizedSubjectEntry,
    SubjectQuantShard,
)
from book_isbn_index.subject_quant_shard.int8_quantizer import (
    audit_quant_parity,
    build_subject_quant_shard,
    dequantize_entry,
    deserialize_quant_shard,
    quant_config_fingerprint,
    quantize_vector_grouped,
    quantized_cosine_similarity,
    serialize_quant_shard,
)


class SubjectQuantShardService:
    """Manages epoch-stamped grouped INT8 subject embeddings and parity diagnostics."""

    def __init__(self, config: QuantShardConfig | None = None) -> None:
        self.config = config or QuantShardConfig()

    def fingerprint(self) -> str:
        return quant_config_fingerprint(self.config)

    def quantize_single(self, isbn13: str, vector: Sequence[float]) -> QuantizedSubjectEntry:
        return quantize_vector_grouped(isbn13=isbn13, vector=vector, config=self.config)

    def dequantize_single(self, entry: QuantizedSubjectEntry) -> list[float]:
        return dequantize_entry(entry)

    def verify_parity(self, original: Sequence[float], entry: QuantizedSubjectEntry) -> QuantParityReport:
        return audit_quant_parity(original=original, entry=entry)

    def build_shard(
        self,
        records: Sequence[ParsedBibliographicRecord],
        catalog_epoch: str,
        base_shard: SubjectQuantShard | None = None,
        withdrawal_watermark: int = 0,
    ) -> SubjectQuantShard:
        return build_subject_quant_shard(
            records=records,
            catalog_epoch=catalog_epoch,
            config=self.config,
            base_shard=base_shard,
            withdrawal_watermark=withdrawal_watermark,
        )

    def score_query(
        self,
        shard: SubjectQuantShard,
        query_vector: Sequence[float],
        excluded_isbns: set[str] | None = None,
    ) -> list[tuple[str, float]]:
        excluded = excluded_isbns or set()
        scored: list[tuple[str, float]] = []
        for isbn, entry in shard.entries.items():
            if isbn in excluded:
                continue
            sim = quantized_cosine_similarity(query_vector, entry)
            if sim > 0.0:
                scored.append((isbn, sim))
        scored.sort(key=lambda item: (-item[1], item[0]))
        return scored

    def export_shard(self, shard: SubjectQuantShard) -> dict[str, Any]:
        return serialize_quant_shard(shard)

    def load_shard(self, payload: dict[str, Any]) -> SubjectQuantShard:
        return deserialize_quant_shard(payload)

    def audit_shard_records(
        self,
        records: Sequence[ParsedBibliographicRecord],
        shard: SubjectQuantShard,
    ) -> dict[str, Any]:
        reports: list[dict[str, Any]] = []
        worst_error = 0.0
        all_zeros_preserved = True
        for rec in records:
            if rec.operation == "DELETE" or rec.isbn13 not in shard.entries:
                continue
            rep = self.verify_parity(rec.subject_vector, shard.entries[rec.isbn13])
            reports.append(rep.to_dict())
            worst_error = max(worst_error, rep.max_abs_error)
            all_zeros_preserved = all_zeros_preserved and rep.exact_zeros_preserved
        return {
            "catalog_epoch": shard.catalog_epoch,
            "audited_count": len(reports),
            "worst_max_abs_error": round(worst_error, 8),
            "all_exact_zeros_preserved": all_zeros_preserved,
            "reports": reports,
        }
