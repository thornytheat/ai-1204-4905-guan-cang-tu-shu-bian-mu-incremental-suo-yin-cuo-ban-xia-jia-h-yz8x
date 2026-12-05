"""MARC ISBN check-digit validator and  offset-preserving multilingual tokenizer."""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass

from book_isbn_index.marc_delta_parser.contracts import (
    FieldTokenSpan,
    IsbnNormalizationResult,
    MarcParseOptions,
)


@dataclass(frozen=True)
class _MappedUnit:
    """One normalized code point anchored to its exact raw source character interval."""

    char: str
    raw_start: int
    raw_end: int
    kind: str


def _is_cjk_char(ch: str) -> bool:
    code = ord(ch)
    return (
        0x4E00 <= code <= 0x9FFF
        or 0x3400 <= code <= 0x4DBF
        or 0xF900 <= code <= 0xFAFF
    )


def _classify_char(ch: str) -> str:
    if _is_cjk_char(ch):
        return "cjk"
    if ch.isalnum():
        return "alnum"
    return "sep"


def compute_isbn13_check_digit(prefix12: str) -> str:
    """Compute EAN-13 / ISBN-13 check digit from the leading 12 decimal digits."""
    if len(prefix12) != 12 or not prefix12.isdigit():
        raise ValueError(f"ISBN-13 prefix must be 12 digits, got {prefix12!r}")
    weighted = 0
    for idx, ch in enumerate(prefix12):
        weight = 1 if idx % 2 == 0 else 3
        weighted += int(ch) * weight
    remainder = weighted % 10
    return str((10 - remainder) % 10)


def validate_isbn10(digits10: str) -> bool:
    """Validate an ISBN-10 string whose final character may be '0'-'9' or 'X'."""
    if len(digits10) != 10:
        return False
    total = 0
    for idx, ch in enumerate(digits10):
        weight = 10 - idx
        if idx == 9 and ch in {"X", "x"}:
            val = 10
        elif ch.isdigit():
            val = int(ch)
        else:
            return False
        total += val * weight
    return total % 11 == 0


def normalize_isbn(raw_isbn: str, convert_isbn10_to_13: bool = True) -> IsbnNormalizationResult:
    """Strip formatting separators, validate ISBN-10/ISBN-13 checksums, and emit canonical ISBN-13."""
    if not isinstance(raw_isbn, str) or not raw_isbn.strip():
        return IsbnNormalizationResult(
            raw_isbn=str(raw_isbn or ""),
            normalized_isbn13=None,
            source_format="EMPTY",
            valid=False,
            reason_code="EMPTY_ISBN",
        )
    nfkc = unicodedata.normalize("NFKC", raw_isbn).strip().upper()
    cleaned_chars = [ch for ch in nfkc if ch.isdigit() or ch == "X"]
    compact = "".join(cleaned_chars)

    if len(compact) == 13 and compact.isdigit():
        expected = compute_isbn13_check_digit(compact[:12])
        if compact[12] != expected:
            return IsbnNormalizationResult(
                raw_isbn=raw_isbn,
                normalized_isbn13=None,
                source_format="ISBN13",
                valid=False,
                reason_code="INVALID_ISBN13_CHECKSUM",
            )
        if not compact.startswith(("978", "979")):
            return IsbnNormalizationResult(
                raw_isbn=raw_isbn,
                normalized_isbn13=None,
                source_format="ISBN13",
                valid=False,
                reason_code="UNSUPPORTED_BOOKLAND_PREFIX",
            )
        return IsbnNormalizationResult(
            raw_isbn=raw_isbn,
            normalized_isbn13=compact,
            source_format="ISBN13",
            valid=True,
            reason_code="OK",
        )

    if len(compact) == 10:
        if not validate_isbn10(compact):
            return IsbnNormalizationResult(
                raw_isbn=raw_isbn,
                normalized_isbn13=None,
                source_format="ISBN10",
                valid=False,
                reason_code="INVALID_ISBN10_CHECKSUM",
            )
        if not convert_isbn10_to_13:
            return IsbnNormalizationResult(
                raw_isbn=raw_isbn,
                normalized_isbn13=compact,
                source_format="ISBN10",
                valid=True,
                reason_code="OK",
            )
        prefix12 = "978" + compact[:9]
        isbn13 = prefix12 + compute_isbn13_check_digit(prefix12)
        return IsbnNormalizationResult(
            raw_isbn=raw_isbn,
            normalized_isbn13=isbn13,
            source_format="ISBN10",
            valid=True,
            reason_code="CONVERTED_ISBN10_TO_13",
        )

    return IsbnNormalizationResult(
        raw_isbn=raw_isbn,
        normalized_isbn13=None,
        source_format="MALFORMED",
        valid=False,
        reason_code="INVALID_ISBN_LENGTH",
    )


def _group_grapheme_clusters(raw_text: str) -> list[tuple[int, int, str]]:
    """Group base characters with trailing combining marks so raw offsets stay intact."""
    clusters: list[tuple[int, int, str]] = []
    idx = 0
    length = len(raw_text)
    while idx < length:
        start = idx
        idx += 1
        while idx < length and (
            unicodedata.combining(raw_text[idx]) > 0
            or unicodedata.category(raw_text[idx]) == "Mn"
        ):
            idx += 1
        clusters.append((start, idx, raw_text[start:idx]))
    return clusters


def _build_mapped_units(raw_text: str, options: MarcParseOptions) -> list[_MappedUnit]:
    """Apply NFKC and diacritic folding per grapheme cluster while retaining exact original [start, end)."""
    units: list[_MappedUnit] = []
    for raw_start, raw_end, cluster in _group_grapheme_clusters(raw_text):
        transformed = unicodedata.normalize("NFKC", cluster) if options.normalize_nfkc else cluster
        if options.fold_combining_marks:
            decomposed = unicodedata.normalize("NFD", transformed)
            transformed = "".join(
                ch for ch in decomposed if unicodedata.category(ch) != "Mn"
            )
        transformed = transformed.lower()
        if not transformed:
            units.append(_MappedUnit(char=" ", raw_start=raw_start, raw_end=raw_end, kind="sep"))
            continue
        for ch in transformed:
            units.append(
                _MappedUnit(
                    char=ch,
                    raw_start=raw_start,
                    raw_end=raw_end,
                    kind=_classify_char(ch),
                )
            )
    return units


def tokenize_field_with_offsets(
    raw_text: str,
    field_name: str,
    options: MarcParseOptions | None = None,
) -> list[FieldTokenSpan]:
    """Tokenize mixed-script MARC text while preserving exact original string character spans."""
    if not raw_text:
        return []
    opts = options or MarcParseOptions()
    units = _build_mapped_units(raw_text, opts)
    spans: list[FieldTokenSpan] = []

    idx = 0
    total = len(units)
    while idx < total:
        unit = units[idx]
        if unit.kind == "sep":
            idx += 1
            continue

        if unit.kind == "alnum":
            run_end = idx + 1
            while run_end < total and units[run_end].kind == "alnum":
                run_end += 1
            run = units[idx:run_end]
            token_text = "".join(item.char for item in run)
            if len(token_text) >= opts.min_latin_token_len or token_text.isdigit():
                raw_start = run[0].raw_start
                raw_end = run[-1].raw_end
                spans.append(
                    FieldTokenSpan(
                        field_name=field_name,
                        normalized=token_text,
                        surface=raw_text[raw_start:raw_end],
                        start=raw_start,
                        end=raw_end,
                        script="latin_num",
                    )
                )
            idx = run_end
            continue

        if unit.kind == "cjk":
            run_end = idx + 1
            while run_end < total and units[run_end].kind == "cjk":
                run_end += 1
            run = units[idx:run_end]
            if opts.enable_cjk_bigrams and len(run) >= 2:
                for pos in range(len(run) - 1):
                    curr = run[pos]
                    nxt = run[pos + 1]
                    spans.append(
                        FieldTokenSpan(
                            field_name=field_name,
                            normalized=curr.char + nxt.char,
                            surface=raw_text[curr.raw_start : nxt.raw_end],
                            start=curr.raw_start,
                            end=nxt.raw_end,
                            script="cjk_bigram",
                        )
                    )
            else:
                for item in run:
                    spans.append(
                        FieldTokenSpan(
                            field_name=field_name,
                            normalized=item.char,
                            surface=raw_text[item.raw_start : item.raw_end],
                            start=item.raw_start,
                            end=item.raw_end,
                            script="cjk_unigram",
                        )
                    )
            idx = run_end
            continue

        idx += 1

    return spans


def split_marc_title_field(raw_245: str) -> tuple[str, str]:
    """Split MARC 245 title statement into primary title and subtitle on canonical delimiters."""
    if not raw_245:
        return "", ""
    for delimiter in (" : ", "：", ":"):
        if delimiter in raw_245:
            left, right = raw_245.split(delimiter, 1)
            return left.strip(), right.strip()
    return raw_245.strip(), ""
