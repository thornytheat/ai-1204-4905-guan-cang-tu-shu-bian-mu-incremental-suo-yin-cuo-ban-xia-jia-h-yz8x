"""Atomic catalog epoch pointer controller, DAG cycle detector, and  stage cache invalidator."""

from __future__ import annotations

import json
import sqlite3
from typing import Any, Mapping, Sequence

from book_isbn_index.catalog_epoch_revert.contracts import (
    CatalogEpochRecord,
    EpochPublishReceipt,
    EpochRevertReceipt,
    StageCacheProbe,
    StageDagValidation,
)
from book_isbn_index.core.marc_store_db import (
    MarcStoreDatabase,
    canonical_json_digest,
    normalize_utc_timestamp,
)
from book_isbn_index.isbn_inverted_packer.contracts import InvertedSegment
from book_isbn_index.subject_quant_shard.contracts import SubjectQuantShard


DEFAULT_INDEX_STAGE_DAG: dict[str, tuple[str, ...]] = {
    "marc_parse": (),
    "inverted_pack": ("marc_parse",),
    "subject_quant": ("marc_parse",),
    "rrf_search_ready": ("inverted_pack", "subject_quant"),
}


def validate_stage_dag(dependencies: Mapping[str, Sequence[str]]) -> StageDagValidation:
    """Detect cycles in pipeline stage dependency graphs and return deterministic topological order."""
    nodes = sorted(set(dependencies.keys()) | {dep for deps in dependencies.values() for dep in deps})
    state: dict[str, int] = {node: 0 for node in nodes}
    stack: list[str] = []
    topo: list[str] = []

    def dfs(node: str) -> tuple[str, ...] | None:
        state[node] = 1
        stack.append(node)
        for upstream in sorted(dependencies.get(node, ())):
            st = state.get(upstream, 0)
            if st == 1:
                idx = stack.index(upstream)
                return tuple(stack[idx:] + [upstream])
            if st == 0:
                cycle = dfs(upstream)
                if cycle is not None:
                    return cycle
        stack.pop()
        state[node] = 2
        topo.append(node)
        return None

    for node in nodes:
        if state[node] == 0:
            found_cycle = dfs(node)
            if found_cycle is not None:
                return StageDagValidation(
                    valid=False,
                    topological_order=(),
                    cycle_path=found_cycle,
                    message=f"Cyclic pipeline stage dependency detected: {' -> '.join(found_cycle)}",
                )

    return StageDagValidation(
        valid=True,
        topological_order=tuple(topo),
        cycle_path=(),
        message="Stage DAG verified acyclic",
    )


def compute_stage_cache_key(
    stage_name: str,
    code_version: str,
    stage_config: Mapping[str, Any],
    upstream_digest: str,
    withdrawal_watermark: int,
) -> str:
    """Derive a composite cache key that invalidates automatically on config, code, or watermark changes."""
    material = {
        "stage_name": stage_name,
        "code_version": code_version,
        "stage_config": dict(stage_config),
        "upstream_digest": upstream_digest,
        "withdrawal_watermark": int(withdrawal_watermark),
    }
    return canonical_json_digest(material)[:24]


def _row_to_epoch_record(row: sqlite3.Row) -> CatalogEpochRecord:
    return CatalogEpochRecord(
        epoch_id=str(row["epoch_id"]),
        parent_epoch=str(row["parent_epoch"]) if row["parent_epoch"] is not None else None,
        batch_id=str(row["batch_id"]),
        config_digest=str(row["config_digest"]),
        upstream_digest=str(row["upstream_digest"]),
        withdrawal_watermark=int(row["withdrawal_watermark"]),
        inverted_doc_count=int(row["inverted_doc_count"]),
        quant_vector_count=int(row["quant_vector_count"]),
        status=str(row["status"]),
        is_active=bool(row["is_active"]),
        created_at=str(row["created_at"]),
    )


class CatalogEpochController:
    """SQLite WAL controller for catalog epoch snapshots, cache probes, and atomic rollback."""

    def __init__(self, db: MarcStoreDatabase) -> None:
        self.db = db

    def probe_stage_cache(
        self,
        stage_name: str,
        code_version: str,
        stage_config: Mapping[str, Any],
        upstream_digest: str,
        withdrawal_watermark: int,
    ) -> StageCacheProbe:
        """Check whether an exact matching stage output exists; otherwise report explicit invalidation."""
        cache_key = compute_stage_cache_key(
            stage_name=stage_name,
            code_version=code_version,
            stage_config=stage_config,
            upstream_digest=upstream_digest,
            withdrawal_watermark=withdrawal_watermark,
        )
        conn = self.db.connect()
        try:
            hit = conn.execute(
                "SELECT epoch_id, payload_digest FROM epoch_stage_cache WHERE stage_name = ? AND cache_key = ?",
                (stage_name, cache_key),
            ).fetchone()
            if hit is not None:
                return StageCacheProbe(
                    stage_name=stage_name,
                    cache_key=cache_key,
                    cache_hit=True,
                    cached_epoch_id=str(hit["epoch_id"]),
                    payload_digest=str(hit["payload_digest"]),
                    invalidation_reason="CACHE_HIT",
                )
            any_prior = conn.execute(
                "SELECT COUNT(*) AS cnt FROM epoch_stage_cache WHERE stage_name = ?",
                (stage_name,),
            ).fetchone()
            prior_cnt = int(any_prior["cnt"]) if any_prior else 0
            reason = "UPSTREAM_CONFIG_OR_WATERMARK_CHANGED" if prior_cnt > 0 else "COLD_CACHE_MISS"
            return StageCacheProbe(
                stage_name=stage_name,
                cache_key=cache_key,
                cache_hit=False,
                cached_epoch_id=None,
                payload_digest=None,
                invalidation_reason=reason,
            )
        finally:
            conn.close()

    def record_stage_cache(
        self,
        stage_name: str,
        cache_key: str,
        epoch_id: str,
        payload_digest: str,
    ) -> None:
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO epoch_stage_cache "
                "(stage_name, cache_key, epoch_id, payload_digest, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (stage_name, cache_key, epoch_id, payload_digest, utc_now_iso()),
            )

    def commit_epoch(
        self,
        epoch_id: str,
        batch_id: str,
        inverted_segment: InvertedSegment,
        quant_shard: SubjectQuantShard,
        serialized_bundle: Mapping[str, Any],
        code_version: str,
        stage_configs: Mapping[str, Mapping[str, Any]],
        upstream_digest: str,
        withdrawal_watermark: int,
    ) -> EpochPublishReceipt:
        """Atomically persist an epoch snapshot, register stage cache keys, and flip active pointer."""
        dag_check = validate_stage_dag(DEFAULT_INDEX_STAGE_DAG)
        if not dag_check.valid:
            raise ValueError(dag_check.message)
        if inverted_segment.catalog_epoch != epoch_id or quant_shard.catalog_epoch != epoch_id:
            raise ValueError(
                f"Segment epoch mismatch: expected {epoch_id}, got "
                f"inverted={inverted_segment.catalog_epoch}, quant={quant_shard.catalog_epoch}"
            )

        config_digest = canonical_json_digest(
            {
                "code_version": code_version,
                "stage_configs": {k: dict(v) for k, v in sorted(stage_configs.items())},
            }
        )[:24]
        bundle_json = json.dumps(serialized_bundle, ensure_ascii=False, sort_keys=True)
        bundle_digest = canonical_json_digest(serialized_bundle)[:24]

        stage_keys: dict[str, str] = {}
        running_digest = upstream_digest
        for stage in dag_check.topological_order:
            s_cfg = stage_configs.get(stage, {})
            key = compute_stage_cache_key(
                stage_name=stage,
                code_version=code_version,
                stage_config=s_cfg,
                upstream_digest=running_digest,
                withdrawal_watermark=withdrawal_watermark,
            )
            stage_keys[stage] = key
            running_digest = key

        now_iso = self.db.now()
        with self.db.transaction() as conn:
            prev_row = conn.execute(
                "SELECT epoch_id FROM catalog_epochs WHERE is_active = 1"
            ).fetchone()
            prev_active = str(prev_row["epoch_id"]) if prev_row is not None else None
            conn.execute("UPDATE catalog_epochs SET is_active = 0 WHERE is_active = 1")
            conn.execute(
                "INSERT INTO catalog_epochs "
                "(epoch_id, parent_epoch, batch_id, config_digest, upstream_digest, "
                " withdrawal_watermark, inverted_doc_count, quant_vector_count, status, "
                " is_active, segment_payload_json, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'PUBLISHED', 1, ?, ?)",
                (
                    epoch_id,
                    prev_active,
                    batch_id,
                    config_digest,
                    upstream_digest,
                    withdrawal_watermark,
                    inverted_segment.doc_count,
                    quant_shard.vector_count,
                    bundle_json,
                    now_iso,
                ),
            )
            for stage, key in stage_keys.items():
                conn.execute(
                    "INSERT OR REPLACE INTO epoch_stage_cache "
                    "(stage_name, cache_key, epoch_id, payload_digest, created_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (stage, key, epoch_id, bundle_digest, now_iso),
                )
            conn.execute(
                "INSERT INTO epoch_activation_events "
                "(epoch_id, action, previous_epoch, reason, withdrawal_watermark, occurred_at) "
                "VALUES (?, 'PUBLISH', ?, ?, ?, ?)",
                (epoch_id, prev_active, f"publish batch {batch_id}", withdrawal_watermark, now_iso),
            )
            inserted = conn.execute(
                "SELECT * FROM catalog_epochs WHERE epoch_id = ?",
                (epoch_id,),
            ).fetchone()

        return EpochPublishReceipt(
            epoch=_row_to_epoch_record(inserted),
            previous_active_epoch=prev_active,
            stage_cache_keys=stage_keys,
            status_code="EPOCH_PUBLISHED",
        )

    def revert_to_epoch(self, target_epoch_id: str, reason: str) -> EpochRevertReceipt:
        """Atomically switch active catalog pointer back to a verified prior epoch and mark newer ones reverted."""
        with self.db.transaction() as conn:
            target = conn.execute(
                "SELECT * FROM catalog_epochs WHERE epoch_id = ?",
                (target_epoch_id,),
            ).fetchone()
            if target is None:
                return EpochRevertReceipt(
                    reverted=False,
                    status_code="TARGET_EPOCH_NOT_FOUND",
                    from_epoch=None,
                    to_epoch=target_epoch_id,
                    reason=reason,
                    active_epoch=None,
                )
            current = conn.execute(
                "SELECT * FROM catalog_epochs WHERE is_active = 1"
            ).fetchone()
            from_epoch = str(current["epoch_id"]) if current is not None else None
            if from_epoch == target_epoch_id:
                return EpochRevertReceipt(
                    reverted=False,
                    status_code="ALREADY_ON_TARGET_EPOCH",
                    from_epoch=from_epoch,
                    to_epoch=target_epoch_id,
                    reason=reason,
                    active_epoch=_row_to_epoch_record(target),
                )

            target_rowid_row = conn.execute(
                "SELECT rowid FROM catalog_epochs WHERE epoch_id = ?",
                (target_epoch_id,),
            ).fetchone()
            target_rowid = int(target_rowid_row["rowid"])
            newer_rows = conn.execute(
                "SELECT epoch_id FROM catalog_epochs WHERE rowid > ? AND status = 'PUBLISHED' ORDER BY rowid",
                (target_rowid,),
            ).fetchall()
            invalidated = tuple(str(r["epoch_id"]) for r in newer_rows)

            conn.execute("UPDATE catalog_epochs SET is_active = 0 WHERE is_active = 1")
            if invalidated:
                placeholders = ",".join("?" for _ in invalidated)
                conn.execute(
                    f"UPDATE catalog_epochs SET status = 'REVERTED' WHERE epoch_id IN ({placeholders})",
                    invalidated,
                )
                conn.execute(
                    f"DELETE FROM epoch_stage_cache WHERE epoch_id IN ({placeholders})",
                    invalidated,
                )
            conn.execute(
                "UPDATE catalog_epochs SET is_active = 1, status = 'PUBLISHED' WHERE epoch_id = ?",
                (target_epoch_id,),
            )
            now_iso = self.db.now()
            conn.execute(
                "INSERT INTO epoch_activation_events "
                "(epoch_id, action, previous_epoch, reason, withdrawal_watermark, occurred_at) "
                "VALUES (?, 'REVERT', ?, ?, (SELECT seq_value FROM watermark_counters "
                " WHERE counter_name = 'withdrawal'), ?)",
                (target_epoch_id, from_epoch, reason, now_iso),
            )
            activated = conn.execute(
                "SELECT * FROM catalog_epochs WHERE epoch_id = ?",
                (target_epoch_id,),
            ).fetchone()

        return EpochRevertReceipt(
            reverted=True,
            status_code="EPOCH_REVERTED",
            from_epoch=from_epoch,
            to_epoch=target_epoch_id,
            reason=reason,
            active_epoch=_row_to_epoch_record(activated),
            invalidated_epochs=invalidated,
        )

    def get_active_epoch(self) -> CatalogEpochRecord | None:
        conn = self.db.connect()
        try:
            row = conn.execute("SELECT * FROM catalog_epochs WHERE is_active = 1").fetchone()
            return _row_to_epoch_record(row) if row is not None else None
        finally:
            conn.close()

    def load_epoch_bundle(self, epoch_id: str) -> dict[str, Any] | None:
        conn = self.db.connect()
        try:
            row = conn.execute(
                "SELECT segment_payload_json FROM catalog_epochs WHERE epoch_id = ?",
                (epoch_id,),
            ).fetchone()
            if row is None:
                return None
            return json.loads(str(row["segment_payload_json"]))
        finally:
            conn.close()

    def list_epochs(self) -> list[CatalogEpochRecord]:
        conn = self.db.connect()
        try:
            rows = conn.execute("SELECT * FROM catalog_epochs ORDER BY rowid ASC").fetchall()
            return [_row_to_epoch_record(r) for r in rows]
        finally:
            conn.close()

    def list_activation_events(self) -> list[dict[str, Any]]:
        """Return the append-only epoch activation timeline (publishes and rollbacks)."""
        conn = self.db.connect()
        try:
            rows = conn.execute(
                "SELECT * FROM epoch_activation_events ORDER BY event_seq ASC"
            ).fetchall()
            return [
                {
                    "event_seq": int(r["event_seq"]),
                    "epoch_id": str(r["epoch_id"]),
                    "action": str(r["action"]),
                    "previous_epoch": str(r["previous_epoch"]) if r["previous_epoch"] is not None else None,
                    "reason": str(r["reason"]),
                    "withdrawal_watermark": int(r["withdrawal_watermark"]),
                    "occurred_at": str(r["occurred_at"]),
                }
                for r in rows
            ]
        finally:
            conn.close()

    def resolve_active_epoch_as_of(self, as_of_iso: str) -> tuple[CatalogEpochRecord | None, dict[str, Any] | None]:
        """Resolve the catalog generation that was active at as_of_iso via the append-only event log.

        The active epoch is the target of the last activation event whose occurred_at <= as_of.
        Rollbacks therefore restore the previously effective generation automatically.
        """
        target_ts = normalize_utc_timestamp(as_of_iso)
        conn = self.db.connect()
        try:
            event = conn.execute(
                "SELECT * FROM epoch_activation_events "
                "WHERE occurred_at <= ? ORDER BY event_seq DESC LIMIT 1",
                (target_ts,),
            ).fetchone()
            if event is None:
                return None, None
            event_dict = {
                "event_seq": int(event["event_seq"]),
                "epoch_id": str(event["epoch_id"]),
                "action": str(event["action"]),
                "previous_epoch": str(event["previous_epoch"]) if event["previous_epoch"] is not None else None,
                "reason": str(event["reason"]),
                "withdrawal_watermark": int(event["withdrawal_watermark"]),
                "occurred_at": str(event["occurred_at"]),
            }
            row = conn.execute(
                "SELECT * FROM catalog_epochs WHERE epoch_id = ?",
                (event_dict["epoch_id"],),
            ).fetchone()
            if row is None:
                return None, event_dict
            return _row_to_epoch_record(row), event_dict
        finally:
            conn.close()
