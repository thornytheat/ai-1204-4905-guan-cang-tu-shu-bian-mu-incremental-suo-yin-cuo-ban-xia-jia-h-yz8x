"""Pure-stdlib ThreadingHTTPServer API and in-process request dispatcher for book_isbn_index."""

from __future__ import annotations

import argparse
import json
import os
import sys
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Mapping
from urllib.parse import parse_qs, urlparse

from book_isbn_index import __version__
from book_isbn_index.cli import BookCatalogRuntime, build_runtime_from_env


ROUTE_TABLE: list[dict[str, str]] = [
    {"method": "GET", "path": "/healthz", "summary": "Liveness probe and SQLite WAL status"},
    {"method": "GET", "path": "/routes", "summary": "List available HTTP endpoints"},
    {"method": "GET", "path": "/api/v1/epochs", "summary": "List catalog publication epochs and active pointer"},
    {"method": "POST", "path": "/api/v1/catalog/publish", "summary": "Parse MARC delta and publish a new epoch"},
    {"method": "GET", "path": "/api/v1/withdrawals", "summary": "List withdrawal fence orders and current watermark"},
    {"method": "POST", "path": "/api/v1/withdrawals", "summary": "Commit a half-open withdrawal fence with optimistic lock"},
    {"method": "POST", "path": "/api/v1/withdrawals/revoke", "summary": "Revoke an existing withdrawal fence order"},
    {"method": "POST", "path": "/api/v1/epochs/revert", "summary": "Atomically revert active generation pointer"},
    {"method": "POST", "path": "/api/v1/search", "summary": "Hybrid BM25 + INT8 subject-vector RRF search"},
    {"method": "POST", "path": "/api/v1/replay", "summary": "Point-in-time review replay of searchable catalog and effective withdrawals"},
    {"method": "GET", "path": "/api/v1/replay/ledger", "summary": "Inspect idempotent point-in-time replay ledger"},
    {"method": "GET", "path": "/api/v1/ledger", "summary": "Inspect release reconciliation audit ledger"},
    {"method": "POST", "path": "/api/v1/demo", "summary": "Execute end-to-end demo scenario"},
    {"method": "POST", "path": "/api/v1/degraded", "summary": "Execute degraded/misprint boundary scenario"},
]


def dispatch(
    method: str,
    path: str,
    payload: Mapping[str, Any] | None = None,
    runtime: BookCatalogRuntime | None = None,
) -> tuple[int, dict[str, Any]]:
    """Pure HTTP request dispatcher testable without opening a network socket."""
    rt = runtime or build_runtime_from_env(ephemeral=False)
    verb = method.upper().strip()
    parsed_url = urlparse(path)
    route = parsed_url.path.rstrip("/") or "/"
    query_params = parse_qs(parsed_url.query)
    body = dict(payload or {})

    if verb == "GET" and route == "/healthz":
        active = rt.epochs.active_epoch()
        wm = rt.fences.watermark_state()
        return HTTPStatus.OK, {
            "status": "ok",
            "service": "book_isbn_index",
            "version": __version__,
            "journal_mode": wm.journal_mode,
            "withdrawal_watermark": wm.watermark_seq,
            "active_epoch": active.epoch_id if active is not None else None,
        }

    if verb == "GET" and route == "/routes":
        return HTTPStatus.OK, {"service": "book_isbn_index", "routes": ROUTE_TABLE}

    if verb == "GET" and route == "/api/v1/epochs":
        active = rt.epochs.active_epoch()
        all_epochs = [e.to_dict() for e in rt.epochs.list_epochs()]
        return HTTPStatus.OK, {
            "active_epoch": active.to_dict() if active is not None else None,
            "epochs": all_epochs,
        }

    if verb == "POST" and route == "/api/v1/catalog/publish":
        if "records" not in body:
            return HTTPStatus.BAD_REQUEST, {"error": "Payload must include 'records' list"}
        epoch_id = str(body["epoch_id"]) if body.get("epoch_id") else None
        as_of = str(body.get("as_of") or "2026-03-15T10:00:00Z")
        try:
            result = rt.publish_batch(body, epoch_id=epoch_id, as_of=as_of)
            return HTTPStatus.OK, result
        except ValueError as exc:
            return HTTPStatus.BAD_REQUEST, {"error": str(exc)}

    if verb == "GET" and route == "/api/v1/withdrawals":
        isbn_filter = query_params.get("isbn13", [None])[0]
        as_of = query_params.get("as_of", ["2026-03-15T10:00:00Z"])[0]
        orders = [o.to_dict() for o in rt.fences.list_orders(isbn13=isbn_filter)]
        summary = rt.fences.summarize_fences(as_of_iso=as_of)
        return HTTPStatus.OK, {"summary": summary, "orders": orders}

    if verb == "POST" and route == "/api/v1/withdrawals":
        required = ("order_id", "isbn13", "effective_from")
        missing = [k for k in required if not body.get(k)]
        if missing:
            return HTTPStatus.BAD_REQUEST, {"error": f"Missing required fields: {', '.join(missing)}"}
        as_of = str(body.get("as_of") or "2026-03-15T10:00:00Z")
        result = rt.apply_withdrawal(body, as_of=as_of)
        decision = result["decision"]
        status = HTTPStatus.OK if decision["accepted"] else HTTPStatus.CONFLICT
        return status, result

    if verb == "POST" and route == "/api/v1/withdrawals/revoke":
        order_id = str(body.get("order_id") or "")
        if not order_id:
            return HTTPStatus.BAD_REQUEST, {"error": "Missing required field 'order_id'"}
        decision = rt.fences.revoke_order(
            order_id=order_id,
            expected_version=int(body.get("expected_version", 0)),
            operator=str(body.get("operator") or "api-operator"),
        )
        status = HTTPStatus.OK if decision.accepted else HTTPStatus.CONFLICT
        return status, {"decision": decision.to_dict()}

    if verb == "POST" and route == "/api/v1/epochs/revert":
        target = str(body.get("target_epoch") or "")
        if not target:
            return HTTPStatus.BAD_REQUEST, {"error": "Missing required field 'target_epoch'"}
        reason = str(body.get("reason") or "API_EPOCH_ROLLBACK")
        as_of = str(body.get("as_of") or "2026-03-15T10:00:00Z")
        result = rt.revert_epoch(target_epoch_id=target, reason=reason, as_of=as_of)
        receipt = result["revert_receipt"]
        if receipt["status_code"] == "TARGET_EPOCH_NOT_FOUND":
            return HTTPStatus.NOT_FOUND, result
        return HTTPStatus.OK, result

    if verb == "POST" and route == "/api/v1/search":
        query_text = str(body.get("query") or body.get("text") or "")
        subject_vec = body.get("subject_vector") or []
        top_k = int(body.get("top_k", 5))
        as_of = str(body.get("as_of") or "2026-03-15T10:00:00Z")
        query_id = str(body.get("query_id") or "Q-API")
        result = rt.search_catalog(
            query_text=query_text,
            subject_vector=subject_vec,
            top_k=top_k,
            as_of=as_of,
            query_id=query_id,
        )
        return HTTPStatus.OK, result

    if verb == "GET" and route == "/api/v1/ledger":
        limit = int(query_params.get("limit", ["20"])[0])
        entries = [entry.to_dict() for entry in rt.ledger.recent_entries(limit=limit)]
        return HTTPStatus.OK, {"entry_count": len(entries), "entries": entries}

    if verb == "POST" and route == "/api/v1/replay":
        as_of = str(body.get("as_of") or "").strip()
        if not as_of:
            return HTTPStatus.BAD_REQUEST, {"error": "Missing required field 'as_of' (UTC ISO-8601 instant)"}
        try:
            result = rt.replay_point_in_time(
                as_of=as_of,
                include_searchable=bool(body.get("include_searchable", True)),
                include_withdrawn=bool(body.get("include_withdrawn", True)),
                include_late_advisories=bool(body.get("include_late_advisories", True)),
                operator=str(body.get("operator") or "api-reviewer"),
                notes=str(body.get("notes") or ""),
                record_ledger=bool(body.get("record_ledger", True)),
            )
        except ValueError as exc:
            return HTTPStatus.BAD_REQUEST, {"error": str(exc)}
        if result["status_code"] == "NO_EPOCH_VISIBLE_AT_AS_OF":
            return HTTPStatus.NOT_FOUND, result
        return HTTPStatus.OK, result

    if verb == "GET" and route == "/api/v1/replay/ledger":
        limit = int(query_params.get("limit", ["20"])[0])
        entries = rt.replay.list_replay_entries(limit=limit)
        return HTTPStatus.OK, {"entry_count": len(entries), "entries": entries}

    if verb == "POST" and route == "/api/v1/demo":
        return HTTPStatus.OK, rt.run_demo_scenario()

    if verb == "POST" and route == "/api/v1/degraded":
        return HTTPStatus.OK, rt.run_degraded_scenario()

    return HTTPStatus.NOT_FOUND, {"error": f"Route not found: {verb} {route}"}


def make_http_server(
    host: str,
    port: int,
    runtime: BookCatalogRuntime,
) -> ThreadingHTTPServer:
    """Create a ThreadingHTTPServer bound to the provided BookCatalogRuntime."""

    class CatalogRequestHandler(BaseHTTPRequestHandler):
        def _send_json(self, status_code: int, payload: Mapping[str, Any]) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(int(status_code))
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:  # noqa: N802
            status, result = dispatch("GET", self.path, None, runtime=runtime)
            self._send_json(status, result)

        def do_POST(self) -> None:  # noqa: N802
            content_len = int(self.headers.get("Content-Length", "0"))
            raw_body = self.rfile.read(content_len) if content_len > 0 else b"{}"
            try:
                decoded = json.loads(raw_body.decode("utf-8") or "{}")
            except json.JSONDecodeError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"Invalid JSON body: {exc}"})
                return
            if not isinstance(decoded, dict):
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "JSON body must be an object"})
                return
            status, result = dispatch("POST", self.path, decoded, runtime=runtime)
            self._send_json(status, result)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    return ThreadingHTTPServer((host, port), CatalogRequestHandler)


def main() -> int:
    parser = argparse.ArgumentParser(prog="book_isbn_index.api", description="Book ISBN Index HTTP API")
    parser.add_argument("--host", default=os.environ.get("BOOK_INDEX_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("BOOK_INDEX_PORT", "8000")))
    parser.add_argument("--db-path", default=os.environ.get("BOOK_INDEX_DB_PATH"))
    parser.add_argument("--manifest-dir", default=os.environ.get("BOOK_INDEX_MANIFEST_DIR"))
    args = parser.parse_args()

    if args.db_path or args.manifest_dir:
        db_p = args.db_path or "./data/book_isbn_index.sqlite3"
        mf_p = args.manifest_dir or "./data/manifests"
        runtime = BookCatalogRuntime(db_path=db_p, manifest_dir=mf_p)
    else:
        runtime = build_runtime_from_env(ephemeral=False)

    server = make_http_server(args.host, args.port, runtime)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
