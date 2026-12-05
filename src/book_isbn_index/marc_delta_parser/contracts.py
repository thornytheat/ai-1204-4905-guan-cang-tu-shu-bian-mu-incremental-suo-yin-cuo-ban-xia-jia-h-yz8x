"""Data contracts for MARC bibliographic delta parsing and offset-preserving tokenization."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class MarcParseOptions:
    """Configuration controlling ISBN conversion and multilingual token span extraction."""

    normalize_nfkc: bool = True
    enable_cjk_bigrams: bool = True
    min_latin_token_len: int = 2
    convert_isbn10_to_13: bool = True
    fold_combining_marks: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "normalize_nfkc": self.normalize_nfkc,
            "enable_cjk_bigrams": self.enable_cjk_bigrams,
            "min_latin_token_len": self.min_latin_token_len,
            "convert_isbn10_to_13": self.convert_isbn10_to_13,
            "fold_combining_marks": self.fold_combining_marks,
        }


@dataclass(frozen=True)
class IsbnNormalizationResult:
    """Validated ISBN normalization result with original format and check-digit diagnostics."""

    raw_isbn: str
    normalized_isbn13: str | None
    source_format: str
    valid: bool
    reason_code: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "raw_isbn": self.raw_isbn,
            "normalized_isbn13": self.normalized_isbn13,
            "source_format": self.source_format,
            "valid": self.valid,
            "reason_code": self.reason_code,
        }


@dataclass(frozen=True)
class FieldTokenSpan:
    """Normalized token linked to its exact [start, end) character span in the raw MARC field."""

    field_name: str
    normalized: str
    surface: str
    start: int
    end: int
    script: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "field_name": self.field_name,
            "normalized": self.normalized,
            "surface": self.surface,
            "start": self.start,
            "end": self.end,
            "script": self.script,
        }


@dataclass(frozen=True)
class ParsedBibliographicRecord:
    """Normalized library bibliographic record ready for inverted and subject-vector indexing."""

    control_number: str
    isbn13: str
    operation: str
    title: str
    subtitle: str
    author: str
    subjects: tuple[str, ...]
    imprint: str
    call_number: str
    tokens: tuple[FieldTokenSpan, ...]
    subject_vector: tuple[float, ...]
    circulation_weight: float
    prior_exposure_rank: int
    raw_fields: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "control_number": self.control_number,
            "isbn13": self.isbn13,
            "operation": self.operation,
            "title": self.title,
            "subtitle": self.subtitle,
            "author": self.author,
            "subjects": list(self.subjects),
            "imprint": self.imprint,
            "call_number": self.call_number,
            "token_count": len(self.tokens),
            "tokens": [tok.to_dict() for tok in self.tokens],
            "subject_vector": list(self.subject_vector),
            "circulation_weight": self.circulation_weight,
            "prior_exposure_rank": self.prior_exposure_rank,
        }


@dataclass(frozen=True)
class RejectedMarcRecord:
    """Quarantined MARC delta record that failed schema or ISBN validation."""

    control_number: str
    raw_isbn: str
    reason_code: str
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "control_number": self.control_number,
            "raw_isbn": self.raw_isbn,
            "reason_code": self.reason_code,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class MarcDeltaBatchReport:
    """Batch-level output emitted by the MARC delta parser service."""

    batch_id: str
    source_system: str
    parsed_records: tuple[ParsedBibliographicRecord, ...]
    rejected_records: tuple[RejectedMarcRecord, ...]
    options_fingerprint: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "source_system": self.source_system,
            "parsed_count": len(self.parsed_records),
            "rejected_count": len(self.rejected_records),
            "options_fingerprint": self.options_fingerprint,
            "parsed_records": [rec.to_dict() for rec in self.parsed_records],
            "rejected_records": [rej.to_dict() for rej in self.rejected_records],
        }
