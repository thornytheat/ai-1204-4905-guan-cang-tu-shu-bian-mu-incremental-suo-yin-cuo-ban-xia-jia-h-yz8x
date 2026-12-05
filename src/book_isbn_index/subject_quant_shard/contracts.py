"""Data contracts for grouped INT8 bibliographic subject-vector quantization shards."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class QuantShardConfig:
    """Parameters governing grouped INT8 quantization and scale floor safety."""

    group_size: int = 4
    asymmetric: bool = True
    min_scale_floor: float = 1e-7
    qmin: int = -128
    qmax: int = 127

    def to_dict(self) -> dict[str, Any]:
        return {
            "group_size": self.group_size,
            "asymmetric": self.asymmetric,
            "min_scale_floor": self.min_scale_floor,
            "qmin": self.qmin,
            "qmax": self.qmax,
        }


@dataclass(frozen=True)
class QuantGroupMeta:
    """Quantization parameters for one contiguous dimension group of a subject vector."""

    group_index: int
    dim_start: int
    dim_end: int
    scale: float
    zero_point: int
    is_zero_group: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "group_index": self.group_index,
            "dim_start": self.dim_start,
            "dim_end": self.dim_end,
            "scale": self.scale,
            "zero_point": self.zero_point,
            "is_zero_group": self.is_zero_group,
        }


@dataclass(frozen=True)
class QuantizedSubjectEntry:
    """INT8 quantized representation of one ISBN's subject embedding vector."""

    isbn13: str
    dim: int
    codes: tuple[int, ...]
    groups: tuple[QuantGroupMeta, ...]
    l2_norm: float
    all_zero: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "isbn13": self.isbn13,
            "dim": self.dim,
            "codes": list(self.codes),
            "groups": [g.to_dict() for g in self.groups],
            "l2_norm": round(self.l2_norm, 6),
            "all_zero": self.all_zero,
        }


@dataclass(frozen=True)
class QuantParityReport:
    """Reconstruction parity audit comparing INT8 dequantization against FP64 reference."""

    isbn13: str
    max_abs_error: float
    mean_abs_error: float
    exact_zeros_preserved: bool
    zero_positions_checked: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "isbn13": self.isbn13,
            "max_abs_error": round(self.max_abs_error, 8),
            "mean_abs_error": round(self.mean_abs_error, 8),
            "exact_zeros_preserved": self.exact_zeros_preserved,
            "zero_positions_checked": self.zero_positions_checked,
        }


@dataclass(frozen=True)
class SubjectQuantShard:
    """Immutable epoch-stamped INT8 subject vector shard."""

    catalog_epoch: str
    parent_epoch: str | None
    withdrawal_watermark: int
    config_digest: str
    vector_dim: int
    vector_count: int
    zero_vector_count: int
    entries: dict[str, QuantizedSubjectEntry]

    def to_dict(self) -> dict[str, Any]:
        return {
            "catalog_epoch": self.catalog_epoch,
            "parent_epoch": self.parent_epoch,
            "withdrawal_watermark": self.withdrawal_watermark,
            "config_digest": self.config_digest,
            "vector_dim": self.vector_dim,
            "vector_count": self.vector_count,
            "zero_vector_count": self.zero_vector_count,
            "entries": {isbn: entry.to_dict() for isbn, entry in sorted(self.entries.items())},
        }
