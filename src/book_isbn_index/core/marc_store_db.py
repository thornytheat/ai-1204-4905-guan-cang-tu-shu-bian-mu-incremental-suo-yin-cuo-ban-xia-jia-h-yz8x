"""SQLite WAL persistence layer, UTC time parsing, and atomic manifest IO for library cataloging."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator


SCHEMA_DDL = """
CREATE TABLE IF NOT EXISTS withdrawal_fences (
    fence_seq INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id TEXT NOT NULL UNIQUE,
    isbn13 TEXT NOT NULL,
    reason_code TEXT NOT NULL,
    effective_from TEXT NOT NULL,
    effective_until TEXT,
    status TEXT NOT NULL,
    fence_version INTEGER NOT NULL,
    watermark_seq INTEGER NOT NULL,
    operator TEXT NOT NULL,
    notes TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_withdrawal_isbn_status
    ON withdrawal_fences (isbn13, status, effective_from);

CREATE TABLE IF NOT EXISTS isbn_version_locks (
    isbn13 TEXT PRIMARY KEY,
    current_version INTEGER NOT NULL,
    last_order_id TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS watermark_counters (
    counter_name TEXT PRIMARY KEY,
    seq_value INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS catalog_epochs (
    epoch_id TEXT PRIMARY KEY,
    parent_epoch TEXT,
    batch_id TEXT NOT NULL,
    config_digest TEXT NOT NULL,
    upstream_digest TEXT NOT NULL,
    withdrawal_watermark INTEGER NOT NULL,
    inverted_doc_count INTEGER NOT NULL,
    quant_vector_count INTEGER NOT NULL,
    status TEXT NOT NULL,
    is_active INTEGER NOT NULL DEFAULT 0,
    segment_payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS epoch_stage_cache (
    stage_name TEXT NOT NULL,
    cache_key TEXT NOT NULL,
    epoch_id TEXT NOT NULL,
    payload_digest TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (stage_name, cache_key)
);

CREATE TABLE IF NOT EXISTS release_ledger_entries (
    ledger_id INTEGER PRIMARY KEY AUTOINCREMENT,
    epoch_id TEXT NOT NULL,
    event_type TEXT NOT NULL,
    withdrawal_watermark INTEGER NOT NULL,
    catalog_total INTEGER NOT NULL,
    published_active INTEGER NOT NULL,
    withdrawn_in_catalog INTEGER NOT NULL,
    reconciliation_status TEXT NOT NULL,
    invariant_ok INTEGER NOT NULL,
    manifest_path TEXT,
    details_json TEXT NOT NULL,
    recorded_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS epoch_activation_events (
    event_seq INTEGER PRIMARY KEY AUTOINCREMENT,
    epoch_id TEXT NOT NULL,
    action TEXT NOT NULL,
    previous_epoch TEXT,
    reason TEXT NOT NULL,
    withdrawal_watermark INTEGER NOT NULL,
    occurred_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_activation_occurred
    ON epoch_activation_events (occurred_at, event_seq);

CREATE TABLE IF NOT EXISTS point_in_time_replay_ledger (
    replay_id TEXT PRIMARY KEY,
    as_of TEXT NOT NULL,
    scope TEXT NOT NULL,
    active_epoch_id TEXT NOT NULL,
    snapshot_watermark INTEGER NOT NULL,
    live_watermark_at_run INTEGER NOT NULL,
    catalog_total INTEGER NOT NULL,
    searchable_count INTEGER NOT NULL,
    withdrawn_in_catalog_count INTEGER NOT NULL,
    late_advisory_count INTEGER NOT NULL,
    snapshot_digest TEXT NOT NULL,
    rerun_count INTEGER NOT NULL DEFAULT 1,
    drift_detected INTEGER NOT NULL DEFAULT 0,
    status_code TEXT NOT NULL,
    details_json TEXT NOT NULL,
    first_recorded_at TEXT NOT NULL,
    last_recorded_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_replay_as_of
    ON point_in_time_replay_ledger (as_of, scope)
"""


DEFAULT_POLICY: dict[str, Any] = {
    "code_version": "book_isbn_index-0.1.0",
    "tokenizer": {
        "normalize_nfkc": True,
        "enable_cjk_bigrams": True,
        "min_latin_token_len": 2,
        "convert_isbn10_to_13": True,
    },
    "inverted_index": {
        "bm25_k1": 1.5,
        "bm25_b": 0.75,
        "welford_eps": 1e-8,
        "field_boosts": {
            "title": 2.4,
            "subtitle": 1.6,
            "author": 1.8,
            "subject": 1.5,
            "imprint": 0.8,
        },
    },
    "subject_quant": {
        "group_size": 4,
        "asymmetric": True,
        "min_scale_floor": 1e-7,
        "qmin": -128,
        "qmax": 127,
    },
    "withdrawal_fence": {
        "interval_semantics": "half_open",
        "enforce_optimistic_lock": True,
        "default_reason_code": "MISPRINT_RECALL",
    },
    "epoch_control": {
        "max_retained_epochs": 16,
        "strict_cache_invalidation": True,
    },
    "search": {
        "rrf_k": 60,
        "lexical_weight": 1.0,
        "vector_weight": 1.0,
        "ips_gamma": 0.65,
        "ips_min_propensity": 0.08,
        "default_top_k": 10,
    },
    "point_in_time_replay": {
        "late_withdrawal_policy": "advisory_only_never_rewrite_history",
        "idempotent_ledger": True,
        "read_only_watermark": True,
        "snapshot_digest_algo": "sha256",
    },
}


@dataclass(frozen=True)
class CatalogStoreConfig:
    """Configuration for SQLite WAL path and atomic manifest directory."""

    db_path: Path
    manifest_dir: Path
    busy_timeout_ms: int = 5000


def normalize_utc_timestamp(raw_value: str) -> str:
    """Normalize an ISO-8601 timestamp string to canonical UTC 'YYYY-MM-DDTHH:MM:SSZ'."""
    cleaned = raw_value.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    parsed = datetime.fromisoformat(cleaned)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    utc_dt = parsed.astimezone(timezone.utc)
    return utc_dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def utc_now_iso() -> str:
    """Return current UTC timestamp in canonical ISO-8601 format."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def canonical_json_digest(payload: Any) -> str:
    """Compute a deterministic SHA-256 hex digest over any JSON-serializable structure."""
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def load_policy_config(policy_path: str | Path | None = None) -> dict[str, Any]:
    """Load catalog indexing policy JSON, merging over defaults when fields are absent."""
    merged = json.loads(json.dumps(DEFAULT_POLICY))
    candidate = policy_path or os.environ.get("BOOK_INDEX_POLICY_PATH")
    if candidate is None:
        repo_default = Path(__file__).resolve().parents[3] / "configs" / "catalog_index_policy.json"
        if repo_default.is_file():
            candidate = repo_default
    if candidate is not None and Path(candidate).is_file():
        loaded = json.loads(Path(candidate).read_text(encoding="utf-8"))
        for section, value in loaded.items():
            if isinstance(value, dict) and isinstance(merged.get(section), dict):
                merged[section].update(value)
            else:
                merged[section] = value
    return merged


def write_json_atomic(target_path: Path, payload: dict[str, Any]) -> Path:
    """Atomically persist JSON to target_path using temp file + fsync + os.replace."""
    target_path = Path(target_path)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".manifest_", suffix=".tmp", dir=str(target_path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, target_path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise
    return target_path


class MarcStoreDatabase:
    """Thread-safe SQLite WAL repository backing withdrawal fences, epochs, and release ledgers."""

    def __init__(
        self,
        db_path: str | Path,
        clock: Callable[[], str] | None = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._clock = clock or utc_now_iso
        self._init_schema()

    def now(self) -> str:
        """Return the current (or injected) canonical UTC timestamp used for append-only events."""
        return self._clock()

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=5000;")
        return conn

    def _init_schema(self) -> None:
        conn = self.connect()
        try:
            conn.executescript(SCHEMA_DDL)
            conn.execute(
                "INSERT OR IGNORE INTO watermark_counters (counter_name, seq_value) VALUES ('withdrawal', 0)"
            )
        finally:
            conn.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Execute a serialized IMMEDIATE SQLite transaction for conflict-safe writes."""
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def read_journal_mode(self) -> str:
        conn = self.connect()
        try:
            row = conn.execute("PRAGMA journal_mode;").fetchone()
            return str(row[0]).lower() if row else ""
        finally:
            conn.close()
