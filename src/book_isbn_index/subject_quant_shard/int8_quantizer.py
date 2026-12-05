"""Grouped INT8 subject vector quantization with  zero-tensor and zero-point grid guards."""

from __future__ import annotations

import hashlib
import json
import math
from typing import Any, Sequence

from book_isbn_index.marc_delta_parser.contracts import ParsedBibliographicRecord
from book_isbn_index.subject_quant_shard.contracts import (
    QuantGroupMeta,
    QuantParityReport,
    QuantShardConfig,
    QuantizedSubjectEntry,
    SubjectQuantShard,
)


def quant_config_fingerprint(config: QuantShardConfig) -> str:
    payload = json.dumps(config.to_dict(), sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:16]


def _clamp_int(value: int, low: int, high: int) -> int:
    if value < low:
        return low
    if value > high:
        return high
    return value


def quantize_vector_grouped(
    isbn13: str,
    vector: Sequence[float],
    config: QuantShardConfig,
) -> QuantizedSubjectEntry:
    """Quantize a subject vector into grouped INT8 codes while guarding all-zero blocks and exact 0.0."""
    if config.group_size <= 0:
        raise ValueError(f"group_size must be positive, got {config.group_size}")
    if config.min_scale_floor <= 0.0:
        raise ValueError(f"min_scale_floor must be positive, got {config.min_scale_floor}")

    dim = len(vector)
    if dim == 0:
        return QuantizedSubjectEntry(
            isbn13=isbn13,
            dim=0,
            codes=(),
            groups=(),
            l2_norm=0.0,
            all_zero=True,
        )

    values = [float(v) for v in vector]
    for idx, val in enumerate(values):
        if not math.isfinite(val):
            raise ValueError(f"Non-finite subject vector value at index {idx} for {isbn13}")

    codes: list[int] = []
    groups: list[QuantGroupMeta] = []
    all_zero = True

    for group_idx, start in enumerate(range(0, dim, config.group_size)):
        end = min(start + config.group_size, dim)
        block = values[start:end]
        max_abs = max(abs(x) for x in block)
        if max_abs == 0.0:
            groups.append(
                QuantGroupMeta(
                    group_index=group_idx,
                    dim_start=start,
                    dim_end=end,
                    scale=1.0,
                    zero_point=0,
                    is_zero_group=True,
                )
            )
            codes.extend(0 for _ in block)
            continue

        all_zero = False
        if config.asymmetric:
            qmin, qmax = config.qmin, config.qmax
            r_min = min(min(block), 0.0)
            r_max = max(max(block), 0.0)
            span = r_max - r_min
            scale = max(span / float(qmax - qmin), config.min_scale_floor)
            raw_zp = qmin - (r_min / scale)
            zero_point = _clamp_int(int(round(raw_zp)), qmin, qmax)
            for x in block:
                if x == 0.0:
                    q_val = zero_point
                else:
                    q_val = _clamp_int(int(round(x / scale)) + zero_point, qmin, qmax)
                codes.append(q_val)
            groups.append(
                QuantGroupMeta(
                    group_index=group_idx,
                    dim_start=start,
                    dim_end=end,
                    scale=scale,
                    zero_point=zero_point,
                    is_zero_group=False,
                )
            )
        else:
            sym_bound = min(abs(config.qmin), abs(config.qmax))
            scale = max(max_abs / float(sym_bound), config.min_scale_floor)
            zero_point = 0
            for x in block:
                q_val = 0 if x == 0.0 else _clamp_int(int(round(x / scale)), -sym_bound, sym_bound)
                codes.append(q_val)
            groups.append(
                QuantGroupMeta(
                    group_index=group_idx,
                    dim_start=start,
                    dim_end=end,
                    scale=scale,
                    zero_point=zero_point,
                    is_zero_group=False,
                )
            )

    deq = dequantize_entry_values(codes, groups)
    l2_norm = math.sqrt(sum(v * v for v in deq))
    return QuantizedSubjectEntry(
        isbn13=isbn13,
        dim=dim,
        codes=tuple(codes),
        groups=tuple(groups),
        l2_norm=l2_norm,
        all_zero=all_zero,
    )


def dequantize_entry_values(codes: Sequence[int], groups: Sequence[QuantGroupMeta]) -> list[float]:
    """Dequantize grouped INT8 codes back to FP64 values with exact zero reconstruction."""
    reconstructed: list[float] = []
    for grp in groups:
        for idx in range(grp.dim_start, grp.dim_end):
            if grp.is_zero_group:
                reconstructed.append(0.0)
            else:
                delta = codes[idx] - grp.zero_point
                reconstructed.append(0.0 if delta == 0 else float(delta) * grp.scale)
    return reconstructed


def dequantize_entry(entry: QuantizedSubjectEntry) -> list[float]:
    """Dequantize a QuantizedSubjectEntry into an FP64 list."""
    return dequantize_entry_values(entry.codes, entry.groups)


def audit_quant_parity(
    original: Sequence[float],
    entry: QuantizedSubjectEntry,
) -> QuantParityReport:
    """Compare dequantized INT8 vector against FP64 original and verify exact 0.0 preservation."""
    reconstructed = dequantize_entry(entry)
    if len(original) != len(reconstructed):
        raise ValueError(f"Dimension mismatch: original={len(original)} vs quantized={len(reconstructed)}")
    if not original:
        return QuantParityReport(
            isbn13=entry.isbn13,
            max_abs_error=0.0,
            mean_abs_error=0.0,
            exact_zeros_preserved=True,
            zero_positions_checked=0,
        )
    abs_errors = [abs(float(a) - b) for a, b in zip(original, reconstructed)]
    zero_positions = [idx for idx, val in enumerate(original) if float(val) == 0.0]
    zeros_ok = all(reconstructed[idx] == 0.0 for idx in zero_positions)
    return QuantParityReport(
        isbn13=entry.isbn13,
        max_abs_error=max(abs_errors),
        mean_abs_error=sum(abs_errors) / len(abs_errors),
        exact_zeros_preserved=zeros_ok,
        zero_positions_checked=len(zero_positions),
    )


def quantized_cosine_similarity(query_vec: Sequence[float], entry: QuantizedSubjectEntry) -> float:
    """Compute cosine similarity between an FP64 query vector and a quantized subject shard entry."""
    if entry.all_zero or entry.l2_norm == 0.0 or entry.dim == 0:
        return 0.0
    if len(query_vec) != entry.dim:
        return 0.0
    q_norm = math.sqrt(sum(float(x) * float(x) for x in query_vec))
    if q_norm == 0.0:
        return 0.0
    deq = dequantize_entry(entry)
    dot = sum(float(q) * d for q, d in zip(query_vec, deq))
    return dot / (q_norm * entry.l2_norm)


def build_subject_quant_shard(
    records: Sequence[ParsedBibliographicRecord],
    catalog_epoch: str,
    config: QuantShardConfig,
    base_shard: SubjectQuantShard | None = None,
    withdrawal_watermark: int = 0,
) -> SubjectQuantShard:
    """Build or incrementally update a grouped INT8 subject shard stamped with catalog epoch."""
    entries: dict[str, QuantizedSubjectEntry] = {}
    vector_dim = base_shard.vector_dim if base_shard is not None else 0
    if base_shard is not None:
        entries.update(base_shard.entries)

    for rec in records:
        if rec.operation == "DELETE":
            entries.pop(rec.isbn13, None)
            continue
        if rec.subject_vector:
            if vector_dim == 0:
                vector_dim = len(rec.subject_vector)
            elif len(rec.subject_vector) != vector_dim:
                raise ValueError(
                    f"Subject vector dim mismatch for {rec.isbn13}: expected {vector_dim}, got {len(rec.subject_vector)}"
                )
        entries[rec.isbn13] = quantize_vector_grouped(rec.isbn13, rec.subject_vector, config)

    ordered = {isbn: entries[isbn] for isbn in sorted(entries.keys())}
    zero_count = sum(1 for item in ordered.values() if item.all_zero)
    return SubjectQuantShard(
        catalog_epoch=catalog_epoch,
        parent_epoch=base_shard.catalog_epoch if base_shard is not None else None,
        withdrawal_watermark=withdrawal_watermark,
        config_digest=quant_config_fingerprint(config),
        vector_dim=vector_dim,
        vector_count=len(ordered),
        zero_vector_count=zero_count,
        entries=ordered,
    )


def serialize_quant_shard(shard: SubjectQuantShard) -> dict[str, Any]:
    """Serialize a SubjectQuantShard into lossless JSON dictionary format."""
    return shard.to_dict()


def deserialize_quant_shard(payload: dict[str, Any]) -> SubjectQuantShard:
    """Reconstruct a SubjectQuantShard from stored JSON."""
    raw_entries = payload.get("entries") or {}
    entries: dict[str, QuantizedSubjectEntry] = {}
    for isbn, item in raw_entries.items():
        groups = tuple(
            QuantGroupMeta(
                group_index=int(g["group_index"]),
                dim_start=int(g["dim_start"]),
                dim_end=int(g["dim_end"]),
                scale=float(g["scale"]),
                zero_point=int(g["zero_point"]),
                is_zero_group=bool(g["is_zero_group"]),
            )
            for g in item["groups"]
        )
        entries[isbn] = QuantizedSubjectEntry(
            isbn13=str(item["isbn13"]),
            dim=int(item["dim"]),
            codes=tuple(int(c) for c in item["codes"]),
            groups=groups,
            l2_norm=float(item["l2_norm"]),
            all_zero=bool(item["all_zero"]),
        )
    return SubjectQuantShard(
        catalog_epoch=str(payload["catalog_epoch"]),
        parent_epoch=str(payload["parent_epoch"]) if payload.get("parent_epoch") is not None else None,
        withdrawal_watermark=int(payload["withdrawal_watermark"]),
        config_digest=str(payload["config_digest"]),
        vector_dim=int(payload["vector_dim"]),
        vector_count=int(payload["vector_count"]),
        zero_vector_count=int(payload["zero_vector_count"]),
        entries=entries,
    )
