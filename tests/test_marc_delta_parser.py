"""Unit tests for M1 marc_delta_parser including  character-offset preservation."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from book_isbn_index.marc_delta_parser.contracts import MarcParseOptions
from book_isbn_index.marc_delta_parser.service import MarcDeltaParserService


SAMPLE_DIR = Path(__file__).resolve().parents[1] / "sample_data"


class TestMarcDeltaParser(unittest.TestCase):
    def setUp(self) -> None:
        self.service = MarcDeltaParserService(MarcParseOptions())

    def test_isbn13_and_isbn10_normalization(self) -> None:
        res13 = self.service.validate_isbn("978-7-111-54493-7")
        self.assertTrue(res13.valid)
        self.assertEqual(res13.normalized_isbn13, "9787111544937")
        self.assertEqual(res13.source_format, "ISBN13")

        res10 = self.service.validate_isbn("0-201-89683-4")
        self.assertTrue(res10.valid)
        self.assertEqual(res10.normalized_isbn13, "9780201896831")
        self.assertEqual(res10.reason_code, "CONVERTED_ISBN10_TO_13")

        res10x = self.service.validate_isbn("0-8044-2957-X")
        self.assertTrue(res10x.valid)
        self.assertEqual(res10x.normalized_isbn13, "9780804429573")

    def test_invalid_isbn_checksum_rejected(self) -> None:
        bad13 = self.service.validate_isbn("978-7-111-54493-0")
        self.assertFalse(bad13.valid)
        self.assertEqual(bad13.reason_code, "INVALID_ISBN13_CHECKSUM")

        bad10 = self.service.validate_isbn("0-201-89683-9")
        self.assertFalse(bad10.valid)
        self.assertEqual(bad10.reason_code, "INVALID_ISBN10_CHECKSUM")

    def test_mixed_unicode_nfkc_offset_preservation(self) -> None:
        """Emoji, fullwidth Latin, ligature 'ﬁ', circled digit, and combining marks keep exact offsets."""
        raw = "📘ＡＩ检索与ﬁle索引①：Cafe\u0301编目"
        spans = self.service.tokenize_text(raw, field_name="title")
        self.assertGreater(len(spans), 5)

        for span in spans:
            self.assertEqual(
                raw[span.start : span.end],
                span.surface,
                f"Offset drift on token {span.normalized!r}: expected {span.surface!r}",
            )

        by_norm = {span.normalized: span for span in spans}
        self.assertIn("ai", by_norm)
        self.assertEqual(raw[by_norm["ai"].start : by_norm["ai"].end], "ＡＩ")
        self.assertIn("file", by_norm)
        self.assertEqual(raw[by_norm["file"].start : by_norm["file"].end], "ﬁle")
        self.assertIn("1", by_norm)
        self.assertEqual(raw[by_norm["1"].start : by_norm["1"].end], "①")
        self.assertIn("cafe", by_norm)
        self.assertEqual(raw[by_norm["cafe"].start : by_norm["cafe"].end], "Cafe\u0301")
        self.assertIn("编目", by_norm)
        self.assertEqual(raw[by_norm["编目"].start : by_norm["编目"].end], "编目")

    def test_cjk_bigrams_toggle_changes_fingerprint(self) -> None:
        with_bigrams = MarcDeltaParserService(MarcParseOptions(enable_cjk_bigrams=True))
        without_bigrams = MarcDeltaParserService(MarcParseOptions(enable_cjk_bigrams=False))
        self.assertNotEqual(with_bigrams.options_fingerprint(), without_bigrams.options_fingerprint())

        spans_on = with_bigrams.tokenize_text("倒排索引", field_name="title")
        spans_off = without_bigrams.tokenize_text("倒排索引", field_name="title")
        self.assertIn("倒排", [s.normalized for s in spans_on])
        self.assertNotIn("倒排", [s.normalized for s in spans_off])

    def test_parse_baseline_sample_batch(self) -> None:
        payload = json.loads((SAMPLE_DIR / "baseline_marc_catalog.json").read_text(encoding="utf-8"))
        report = self.service.parse_batch(payload)
        self.assertEqual(len(report.parsed_records), 6)
        self.assertEqual(len(report.rejected_records), 0)
        isbns = {rec.isbn13 for rec in report.parsed_records}
        self.assertIn("9780201896831", isbns)
        self.assertIn("9787111544937", isbns)

    def test_quarantine_malformed_and_non_finite_records(self) -> None:
        bad_batch = {
            "batch_id": "bad-001",
            "records": [
                {
                    "control_number": "CNB-BAD-1",
                    "fields": {"020": "978-0-000-00000-0", "245": "Bad checksum"},
                    "subject_vector": [0.1, 0.2],
                },
                {
                    "control_number": "CNB-BAD-2",
                    "fields": {"020": "978-7-111-54493-7", "245": "NaN vector"},
                    "subject_vector": [0.1, float("nan")],
                },
                {
                    "control_number": "CNB-BAD-3",
                    "operation": "UPSERT",
                    "fields": {"020": "978-7-111-54493-7", "245": ""},
                    "subject_vector": [0.1, 0.2],
                },
            ],
        }
        report = self.service.parse_batch(bad_batch)
        self.assertEqual(len(report.parsed_records), 0)
        self.assertEqual(len(report.rejected_records), 3)
        codes = {rej.reason_code for rej in report.rejected_records}
        self.assertEqual(
            codes,
            {"INVALID_ISBN13_CHECKSUM", "NON_FINITE_SUBJECT_VECTOR", "EMPTY_TITLE_FIELD"},
        )


if __name__ == "__main__":
    unittest.main()
