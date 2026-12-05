"""End-to-end tests covering publish -> withdraw -> search -> revert pipeline, CLI, and HTTP API."""

from __future__ import annotations

import io
import json
import tempfile
import threading
import unittest
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path

from book_isbn_index.api import dispatch, make_http_server
from book_isbn_index.cli import BookCatalogRuntime, main as cli_main


SAMPLE_DIR = Path(__file__).resolve().parents[1] / "sample_data"


class TestBookIndexE2E(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)

        class _FixedClock:
            def __init__(self) -> None:
                self.value = "2026-01-20T00:00:00Z"

            def __call__(self) -> str:
                return self.value

        self.clock = _FixedClock()
        self.runtime = BookCatalogRuntime(
            db_path=root / "e2e.sqlite3",
            manifest_dir=root / "manifests",
            clock=self.clock,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_full_publish_withdraw_search_revert_pipeline(self) -> None:
        base = json.loads((SAMPLE_DIR / "baseline_marc_catalog.json").read_text(encoding="utf-8"))
        inc = json.loads((SAMPLE_DIR / "incremental_catalog_batch.json").read_text(encoding="utf-8"))
        fences = json.loads((SAMPLE_DIR / "withdrawal_fence_orders.json").read_text(encoding="utf-8"))
        as_of = "2026-03-15T10:00:00Z"

        ep1 = self.runtime.publish_batch(base, epoch_id="epoch-0001", as_of=as_of)
        self.assertEqual(ep1["epoch_receipt"]["epoch"]["inverted_doc_count"], 6)

        ep2 = self.runtime.publish_batch(inc, epoch_id="epoch-0002", as_of=as_of)
        self.assertEqual(ep2["epoch_receipt"]["epoch"]["inverted_doc_count"], 10)

        w1 = self.runtime.apply_withdrawal(fences["orders"][0], as_of=as_of)
        self.assertTrue(w1["decision"]["accepted"])
        self.assertEqual(w1["reconciliation"]["ledger_record"]["withdrawn_in_catalog"], 1)
        self.assertEqual(w1["reconciliation"]["ledger_record"]["published_active"], 9)

        srch_before_revert = self.runtime.search_catalog(
            query_text="古籍版本 目录学",
            subject_vector=[0.05, 0.21, 0.68, 0.11, 0.73, 0.34, 0.88, 0.04],
            top_k=5,
            as_of=as_of,
        )
        self.assertNotIn("9787101003048", [h["isbn13"] for h in srch_before_revert["hits"]])

        rev = self.runtime.revert_epoch("epoch-0001", reason="E2E_ROLLBACK", as_of=as_of)
        self.assertTrue(rev["revert_receipt"]["reverted"])
        self.assertEqual(rev["revert_receipt"]["active_epoch"]["epoch_id"], "epoch-0001")
        self.assertEqual(rev["reconciliation"]["ledger_record"]["catalog_total"], 6)

        srch_after_revert = self.runtime.search_catalog(
            query_text="推荐系统 多路召回",
            subject_vector=[0.21, 0.86, 0.93, 0.14, 0.08, 0.91, 0.82, 0.19],
            top_k=5,
            as_of=as_of,
        )
        self.assertNotIn("9787121316623", [h["isbn13"] for h in srch_after_revert["hits"]])

    def test_cli_demo_and_degraded_emit_valid_json(self) -> None:
        buf_demo = io.StringIO()
        with redirect_stdout(buf_demo):
            rc_demo = cli_main(["demo"])
        self.assertEqual(rc_demo, 0)
        demo_obj = json.loads(buf_demo.getvalue())
        self.assertEqual(demo_obj["scenario"], "demo")
        self.assertEqual(demo_obj["active_epoch_after_demo"]["epoch_id"], "epoch-0001")

        buf_deg = io.StringIO()
        with redirect_stdout(buf_deg):
            rc_deg = cli_main(["degraded"])
        self.assertEqual(rc_deg, 0)
        deg_obj = json.loads(buf_deg.getvalue())
        self.assertEqual(deg_obj["scenario"], "degraded")
        self.assertFalse(deg_obj["stale_version_rejected"]["accepted"])
        self.assertEqual(deg_obj["stale_version_rejected"]["status_code"], "STALE_VERSION_CONFLICT")
        self.assertFalse(deg_obj["overlap_window_rejected"]["accepted"])
        self.assertEqual(deg_obj["overlap_window_rejected"]["status_code"], "WINDOW_OVERLAP_CONFLICT")
        self.assertEqual(deg_obj["empty_search_response"]["status_code"], "EMPTY_HIT_SET")
        self.assertTrue(deg_obj["unicode_offset_exact_match"])

    def test_http_dispatch_healthz_routes_and_domain_flow(self) -> None:
        st_h, body_h = dispatch("GET", "/healthz", runtime=self.runtime)
        self.assertEqual(st_h, 200)
        self.assertEqual(body_h["status"], "ok")
        self.assertEqual(body_h["journal_mode"], "wal")

        st_r, body_r = dispatch("GET", "/routes", runtime=self.runtime)
        self.assertEqual(st_r, 200)
        paths = {item["path"] for item in body_r["routes"]}
        self.assertIn("/api/v1/catalog/publish", paths)
        self.assertIn("/api/v1/withdrawals", paths)
        self.assertIn("/api/v1/epochs/revert", paths)
        self.assertIn("/api/v1/search", paths)

        base = json.loads((SAMPLE_DIR / "baseline_marc_catalog.json").read_text(encoding="utf-8"))
        st_p, body_p = dispatch("POST", "/api/v1/catalog/publish", base, runtime=self.runtime)
        self.assertEqual(st_p, 200)
        self.assertEqual(body_p["status"], "OK")

        st_s, body_s = dispatch(
            "POST",
            "/api/v1/search",
            {"query": "机器学习", "subject_vector": [0.18, 0.91, 0.64, 0.12, 0.0, 0.77, 0.55, 0.31]},
            runtime=self.runtime,
        )
        self.assertEqual(st_s, 200)
        self.assertEqual(body_s["hits"][0]["isbn13"], "9787302423287")

        st_l, body_l = dispatch("GET", "/api/v1/ledger", runtime=self.runtime)
        self.assertEqual(st_l, 200)
        self.assertGreaterEqual(body_l["entry_count"], 1)

    def test_http_dispatch_conflict_and_not_found_status_codes(self) -> None:
        order = {
            "order_id": "WDF-HTTP-1",
            "isbn13": "9787101003048",
            "reason_code": "MISPRINT_RECALL",
            "effective_from": "2026-03-01T00:00:00Z",
            "effective_until": "2026-04-01T00:00:00Z",
            "expected_version": 0,
            "operator": "http-qa",
        }
        st1, _ = dispatch("POST", "/api/v1/withdrawals", order, runtime=self.runtime)
        self.assertEqual(st1, 200)

        stale = dict(order, order_id="WDF-HTTP-2", expected_version=0)
        st2, body2 = dispatch("POST", "/api/v1/withdrawals", stale, runtime=self.runtime)
        self.assertEqual(st2, 409)
        self.assertEqual(body2["decision"]["status_code"], "STALE_VERSION_CONFLICT")

        st_nf, _ = dispatch("POST", "/api/v1/epochs/revert", {"target_epoch": "epoch-missing"}, runtime=self.runtime)
        self.assertEqual(st_nf, 404)

    def test_replay_endpoint_replays_history_and_ledger_is_idempotent(self) -> None:
        base = json.loads((SAMPLE_DIR / "baseline_marc_catalog.json").read_text(encoding="utf-8"))
        inc = json.loads((SAMPLE_DIR / "incremental_catalog_batch.json").read_text(encoding="utf-8"))
        self.clock.value = "2026-02-01T00:00:00Z"
        self.runtime.publish_batch(base, epoch_id="epoch-0001", as_of="2026-02-15T00:00:00Z")
        self.clock.value = "2026-03-02T00:00:00Z"
        self.runtime.publish_batch(inc, epoch_id="epoch-0002", as_of="2026-03-05T00:00:00Z")

        # Route table advertises the replay endpoints.
        st_r, body_r = dispatch("GET", "/routes", runtime=self.runtime)
        paths = {item["path"] for item in body_r["routes"]}
        self.assertIn("/api/v1/replay", paths)
        self.assertIn("/api/v1/replay/ledger", paths)

        # Replay at an instant before epoch-0002 existed -> only the 6-book baseline is visible.
        st1, replay1 = dispatch(
            "POST", "/api/v1/replay", {"as_of": "2026-02-20T00:00:00Z"}, runtime=self.runtime
        )
        self.assertEqual(st1, 200)
        self.assertEqual(replay1["epoch_resolution"]["epoch_id"], "epoch-0001")
        self.assertEqual(replay1["catalog_total"], 6)
        self.assertNotIn("9787121316623", replay1["searchable_isbns"])
        self.assertTrue(replay1["watermark_unchanged_by_replay"])
        replay_id = replay1["replay_id"]

        # Same instant re-run is idempotent.
        st2, replay2 = dispatch(
            "POST", "/api/v1/replay", {"as_of": "2026-02-20T00:00:00Z"}, runtime=self.runtime
        )
        self.assertEqual(st2, 200)
        self.assertEqual(replay2["replay_id"], replay_id)
        self.assertTrue(replay2["rerun_of_existing"])
        self.assertEqual(replay2["snapshot_digest"], replay1["snapshot_digest"])
        self.assertFalse(replay2["drift_detected"])

        st_l, ledger = dispatch("GET", "/api/v1/replay/ledger", runtime=self.runtime)
        self.assertEqual(st_l, 200)
        self.assertEqual(ledger["entry_count"], 1)
        self.assertEqual(ledger["entries"][0]["replay_id"], replay_id)

        # Missing as_of -> 400; pre-epoch instant -> 404.
        st_bad, bad = dispatch("POST", "/api/v1/replay", {}, runtime=self.runtime)
        self.assertEqual(st_bad, 400)
        self.assertIn("as_of", bad["error"])
        st_nf, nf = dispatch(
            "POST", "/api/v1/replay", {"as_of": "2020-01-01T00:00:00Z"}, runtime=self.runtime
        )
        self.assertEqual(st_nf, 404)
        self.assertEqual(nf["status_code"], "NO_EPOCH_VISIBLE_AT_AS_OF")

    def test_live_threading_http_server_healthz_and_search(self) -> None:
        server = make_http_server("127.0.0.1", 0, self.runtime)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=3) as resp:
                self.assertEqual(resp.status, 200)
                data = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(data["service"], "book_isbn_index")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
