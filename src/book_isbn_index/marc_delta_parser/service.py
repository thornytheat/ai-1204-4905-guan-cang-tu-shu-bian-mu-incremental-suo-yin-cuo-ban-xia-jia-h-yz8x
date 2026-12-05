"""Public service facade for MARC delta parsing, ISBN validation, and token span extraction."""

from __future__ import annotations

import hashlib
import json
import math
from typing import Any, Mapping, Sequence

from book_isbn_index.marc_delta_parser.contracts import (
    FieldTokenSpan,
    IsbnNormalizationResult,
    MarcDeltaBatchReport,
    MarcParseOptions,
    ParsedBibliographicRecord,
    RejectedMarcRecord,
)
from book_isbn_index.marc_delta_parser.marc_tokenizer import (
    normalize_isbn,
    split_marc_title_field,
    tokenize_field_with_offsets,
)


class MarcDeltaParserService:
    """Parses MARC-21/CNMARC incremental batches into normalized bibliographic records."""

    def __init__(self, options: MarcParseOptions | None = None) -> None:
        self.options = options or MarcParseOptions()

    def options_fingerprint(self) -> str:
        encoded = json.dumps(self.options.to_dict(), sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()[:16]

    def validate_isbn(self, raw_isbn: str) -> IsbnNormalizationResult:
        return normalize_isbn(raw_isbn, convert_isbn10_to_13=self.options.convert_isbn10_to_13)

    def tokenize_text(self, raw_text: str, field_name: str = "query") -> list[FieldTokenSpan]:
        return tokenize_field_with_offsets(raw_text, field_name=field_name, options=self.options)

    def parse_record(self, raw_record: Mapping[str, Any]) -> tuple[ParsedBibliographicRecord | None, RejectedMarcRecord | None]:
        control_number = str(raw_record.get("control_number") or "").strip() or "UNKNOWN-CNB"
        operation = str(raw_record.get("operation") or "UPSERT").strip().upper()
        if operation not in {"UPSERT", "DELETE", "REISSUE"}:
            return None, RejectedMarcRecord(
                control_number=control_number,
                raw_isbn="",
                reason_code="UNSUPPORTED_OPERATION",
                detail=f"Operation {operation!r} is not recognized",
            )

        fields = raw_record.get("fields")
        if not isinstance(fields, Mapping):
            return None, RejectedMarcRecord(
                control_number=control_number,
                raw_isbn="",
                reason_code="MISSING_MARC_FIELDS",
                detail="MARC record must contain a 'fields' mapping",
            )

        raw_isbn = str(fields.get("020") or "")
        isbn_res = self.validate_isbn(raw_isbn)
        if not isbn_res.valid or not isbn_res.normalized_isbn13:
            return None, RejectedMarcRecord(
                control_number=control_number,
                raw_isbn=raw_isbn,
                reason_code=isbn_res.reason_code,
                detail=f"Invalid ISBN in field 020: {raw_isbn!r}",
            )

        raw_245 = str(fields.get("245") or "").strip()
        if not raw_245:
            return None, RejectedMarcRecord(
                control_number=control_number,
                raw_isbn=raw_isbn,
                reason_code="EMPTY_TITLE_FIELD",
                detail="MARC field 245 (title) cannot be empty",
            )
        title, subtitle = split_marc_title_field(raw_245)
        author = str(fields.get("100") or "").strip()
        raw_subjects = fields.get("650") or []
        if isinstance(raw_subjects, str):
            subjects = tuple(part.strip() for part in raw_subjects.split(";") if part.strip())
        elif isinstance(raw_subjects, Sequence):
            subjects = tuple(str(item).strip() for item in raw_subjects if str(item).strip())
        else:
            subjects = ()
        imprint = str(fields.get("264") or "").strip()
        call_number = str(fields.get("901") or "").strip()

        raw_vector = raw_record.get("subject_vector") or []
        parsed_vector: list[float] = []
        for idx, val in enumerate(raw_vector):
            try:
                num = float(val)
            except (TypeError, ValueError):
                return None, RejectedMarcRecord(
                    control_number=control_number,
                    raw_isbn=raw_isbn,
                    reason_code="NON_NUMERIC_SUBJECT_VECTOR",
                    detail=f"subject_vector[{idx}] is not numeric: {val!r}",
                )
            if not math.isfinite(num):
                return None, RejectedMarcRecord(
                    control_number=control_number,
                    raw_isbn=raw_isbn,
                    reason_code="NON_FINITE_SUBJECT_VECTOR",
                    detail=f"subject_vector[{idx}] is NaN or Inf",
                )
            parsed_vector.append(num)

        tokens: list[FieldTokenSpan] = []
        tokens.extend(tokenize_field_with_offsets(title, "title", self.options))
        if subtitle:
            tokens.extend(tokenize_field_with_offsets(subtitle, "subtitle", self.options))
        if author:
            tokens.extend(tokenize_field_with_offsets(author, "author", self.options))
        for subj in subjects:
            tokens.extend(tokenize_field_with_offsets(subj, "subject", self.options))
        if imprint:
            tokens.extend(tokenize_field_with_offsets(imprint, "imprint", self.options))

        circulation_weight = float(raw_record.get("circulation_weight", 1.0))
        if not math.isfinite(circulation_weight):
            circulation_weight = 1.0
        prior_rank = max(1, int(raw_record.get("prior_exposure_rank", 1)))

        record = ParsedBibliographicRecord(
            control_number=control_number,
            isbn13=isbn_res.normalized_isbn13,
            operation=operation,
            title=title,
            subtitle=subtitle,
            author=author,
            subjects=subjects,
            imprint=imprint,
            call_number=call_number,
            tokens=tuple(tokens),
            subject_vector=tuple(parsed_vector),
            circulation_weight=circulation_weight,
            prior_exposure_rank=prior_rank,
            raw_fields=dict(fields),
        )
        return record, None

    def parse_batch(self, payload: Mapping[str, Any]) -> MarcDeltaBatchReport:
        batch_id = str(payload.get("batch_id") or "unnamed-batch")
        source_system = str(payload.get("source_system") or "CNMARC-FEED")
        raw_records = payload.get("records") or []
        parsed: list[ParsedBibliographicRecord] = []
        rejected: list[RejectedMarcRecord] = []
        for item in raw_records:
            if not isinstance(item, Mapping):
                rejected.append(
                    RejectedMarcRecord(
                        control_number="MALFORMED",
                        raw_isbn="",
                        reason_code="NON_MAPPING_RECORD",
                        detail="Each MARC record must be a JSON object",
                    )
                )
                continue
            ok_rec, bad_rec = self.parse_record(item)
            if ok_rec is not None:
                parsed.append(ok_rec)
            elif bad_rec is not None:
                rejected.append(bad_rec)
        return MarcDeltaBatchReport(
            batch_id=batch_id,
            source_system=source_system,
            parsed_records=tuple(parsed),
            rejected_records=tuple(rejected),
            options_fingerprint=self.options_fingerprint(),
        )
