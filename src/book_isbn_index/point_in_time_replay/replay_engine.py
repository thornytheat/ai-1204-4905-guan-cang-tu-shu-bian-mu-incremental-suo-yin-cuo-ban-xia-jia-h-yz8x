"""Point-in-time replay engine: content-addressed snapshots, late-fence advisory policy, and an idempotent WAL ledger."""

from __future__ import annotations

import json
import sqlite3
from typing import Any, Mapping, Sequence

from book_isbn_index.core.marc_store_db import (
    MarcStoreDatabase,
    canonical_json_digest,
    normalize_utc_timestamp,
)
from book_isbn_index.isbn_inverted_packer.contracts import InvertedSegment
from book_isbn_index.point_in_time_replay.contracts import (
    LateWithdrawalAdvisory,
    PointInTimeReplayReceipt,
    ReplayBibliographicItem,
    ReplayInvariantCheck,
    ReplayScope,
)
from book_isbn_index.withdrawal_fence.contracts import WithdrawalFenceRecord
from book_isbn_index.withdrawal_fence.fence_engine import is_timestamp_in_half_open_window

# Applicability ruling for late supplementary withdrawal orders (see module docstring / SPEC 2.7).
LATE_APPLICABILITY = (
    "NOT_APPLIED_TO_HISTORICAL_SNAPSHOT: order ingested after the replay point-in-time; "
    "the historical searchable set is preserved as readers saw it, and the later-confirmed "
    "misprint is disclosed only as an advisory"
)


def compute_replay_id(as_of: str, scope: ReplayScope) -> str:
    """Deterministic content identifier for a replay point-in-time and its semantic scope."""
    material = {
        "as_of": normalize_utc_timestamp(as_of),
        "include_searchable": scope.include_searchable,
        "include_withdrawn": scope.include_withdrawn,
        "include_late_advisories": scope.include_late_advisories,
    }
    return "replay-" + canonical_json_digest(material)[:24]


def build_snapshot_material(
    as_of: str,
    epoch_id: str,
    watermark_cap: int,
    searchable_isbns: Sequence[str],
    withdrawn_isbns: Sequence[str],
    late_advisories: Sequence[LateWithdrawalAdvisory],
) -> dict[str, Any]:
    """Assemble the canonical, order-independent material whose digest fingerprints the replay snapshot."""
    return {
        "as_of": normalize_utc_timestamp(as_of),
        "active_epoch_id": epoch_id,
        "snapshot_watermark_cap": int(watermark_cap),
        "searchable_isbns": sorted(searchable_isbns),
        "withdrawn_in_catalog_isbns": sorted(withdrawn_isbns),
        "late_advisory_order_ids": sorted(adv.order_id for adv in late_advisories),
    }


def compute_snapshot_digest(material: Mapping[str, Any]) -> str:
    return canonical_json_digest(material)


def build_bibliographic_items(
    segment: InvertedSegment,
    active_fences: Sequence[WithdrawalFenceRecord],
) -> tuple[tuple[ReplayBibliographicItem, ...], tuple[ReplayBibliographicItem, ...]]:
    """Split catalog ISBNs into searchable items and fence-suppressed items with full provenance."""
    fence_by_isbn: dict[str, WithdrawalFenceRecord] = {}
    for fence in active_fences:
        # Half-open overlap is rejected on commit, so at most one active fence covers an ISBN at as_of.
        fence_by_isbn.setdefault(fence.isbn13, fence)

    searchable: list[ReplayBibliographicItem] = []
    withdrawn: list[ReplayBibliographicItem] = []
    for isbn in sorted(segment.documents.keys()):
        doc = segment.documents[isbn]
        fence = fence_by_isbn.get(isbn)
        item = ReplayBibliographicItem(
            isbn13=isbn,
            title=doc.title,
            author=doc.author,
            call_number=doc.call_number,
            searchable=fence is None,
            suppressing_order_id=fence.order_id if fence is not None else None,
            fence_reason_code=fence.reason_code if fence is not None else None,
            fence_watermark_seq=fence.watermark_seq if fence is not None else None,
        )
        if fence is None:
            searchable.append(item)
        else:
            withdrawn.append(item)
    return tuple(searchable), tuple(withdrawn)


def build_late_advisories(
    as_of: str,
    segment: InvertedSegment,
    late_fences: Sequence[WithdrawalFenceRecord],
) -> tuple[LateWithdrawalAdvisory, ...]:
    """Convert post-point-in-time fences into non-mutating advisories scoped to the then-catalog."""
    target_ts = normalize_utc_timestamp(as_of)
    advisories: list[LateWithdrawalAdvisory] = []
    for fence in late_fences:
        in_catalog = fence.isbn13 in segment.documents
        window_covers = is_timestamp_in_half_open_window(
            target_ts, fence.effective_from, fence.effective_until
        )
        doc = segment.documents.get(fence.isbn13)
        advisories.append(
            LateWithdrawalAdvisory(
                order_id=fence.order_id,
                isbn13=fence.isbn13,
                title=doc.title if doc is not None else "",
                reason_code=fence.reason_code,
                effective_from=fence.effective_from,
                effective_until=fence.effective_until,
                ingested_watermark_seq=fence.watermark_seq,
                created_at=fence.created_at,
                window_covered_as_of=window_covers,
                was_in_catalog_at_as_of=in_catalog,
                applicability=LATE_APPLICABILITY,
            )
        )
    return tuple(advisories)


def build_invariant_checks(
    segment: InvertedSegment,
    searchable_isbns: Sequence[str],
    withdrawn_isbns: Sequence[str],
    active_fences: Sequence[WithdrawalFenceRecord],
    watermark_cap: int,
    live_watermark: int,
    quant_parity: bool = True,
) -> tuple[ReplayInvariantCheck, ...]:
    """Verify conservation, watermark capping, shard parity, and read-only (no watermark move) invariants."""
    catalog_total = len(segment.documents)
    partition = set(searchable_isbns).isdisjoint(withdrawn_isbns) and (
        len(searchable_isbns) + len(withdrawn_isbns) == catalog_total
    )
    all_capped = all(fence.watermark_seq <= watermark_cap for fence in active_fences)
    checks = [
        ReplayInvariantCheck(
            name="catalog_partition_conservation",
            passed=partition,
            detail=(
                f"searchable={len(searchable_isbns)} + withdrawn={len(withdrawn_isbns)} "
                f"== catalog_total={catalog_total}, disjoint={partition}"
            ),
        ),
        ReplayInvariantCheck(
            name="inverted_quant_isbn_parity",
            passed=quant_parity,
            detail=f"inverted segment ISBN set equals INT8 quant shard ISBN set: {quant_parity}",
        ),
        ReplayInvariantCheck(
            name="snapshot_watermark_caps_visible_fences",
            passed=all_capped,
            detail=(
                f"{len(active_fences)} visible fence(s) all ingested at watermark <= snapshot cap "
                f"{watermark_cap}: {all_capped}"
            ),
        ),
        ReplayInvariantCheck(
            name="replay_is_read_only_watermark_preserved",
            passed=live_watermark >= watermark_cap,
            detail=(
                f"replay never advances the withdrawal watermark: live={live_watermark}, "
                f"snapshot_cap={watermark_cap}"
            ),
        ),
    ]
    return tuple(checks)


class PointInTimeReplayRepository:
    """Persists idempotent, content-addressed replay receipts in SQLite WAL."""

    def __init__(self, db: MarcStoreDatabase) -> None:
        self.db = db

    def find_by_replay_id(self, replay_id: str) -> dict[str, Any] | None:
        conn = self.db.connect()
        try:
            row = conn.execute(
                "SELECT rowid AS ledger_id, * FROM point_in_time_replay_ledger WHERE replay_id = ?",
                (replay_id,),
            ).fetchone()
            if row is None:
                return None
            return self._row_to_dict(row)
        finally:
            conn.close()

    def record_or_rerun(
        self,
        receipt: PointInTimeReplayReceipt,
        details: Mapping[str, Any],
    ) -> PointInTimeReplayReceipt:
        """Insert a new replay ledger row, or bump rerun_count and flag drift when the digest changes."""
        now_iso = self.db.now()
        with self.db.transaction() as conn:
            existing = conn.execute(
                "SELECT rowid AS ledger_id, * FROM point_in_time_replay_ledger WHERE replay_id = ?",
                (receipt.replay_id,),
            ).fetchone()
            if existing is None:
                details_json = json.dumps(details, ensure_ascii=False, sort_keys=True)
                conn.execute(
                    "INSERT INTO point_in_time_replay_ledger "
                    "(replay_id, as_of, scope, active_epoch_id, snapshot_watermark, "
                    " live_watermark_at_run, catalog_total, searchable_count, withdrawn_in_catalog_count, "
                    " late_advisory_count, snapshot_digest, rerun_count, drift_detected, status_code, "
                    " details_json, first_recorded_at, last_recorded_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 0, ?, ?, ?, ?)",
                    (
                        receipt.replay_id,
                        receipt.as_of,
                        json.dumps(receipt.scope.to_dict(), ensure_ascii=False, sort_keys=True),
                        receipt.epoch_resolution.epoch_id if receipt.epoch_resolution else "",
                        receipt.snapshot_watermark_cap,
                        receipt.live_watermark_at_run,
                        receipt.catalog_total,
                        len(receipt.searchable_isbns),
                        len(receipt.withdrawn_in_catalog_isbns),
                        len(receipt.late_advisories),
                        receipt.snapshot_digest,
                        receipt.status_code,
                        details_json,
                        now_iso,
                        now_iso,
                    ),
                )
                row = conn.execute(
                    "SELECT rowid AS ledger_id, * FROM point_in_time_replay_ledger WHERE replay_id = ?",
                    (receipt.replay_id,),
                ).fetchone()
                return self._receipt_with_ledger(receipt, self._row_to_dict(row), drift=False, rerun=False)

            stored_digest = str(existing["snapshot_digest"])
            drift = stored_digest != receipt.snapshot_digest
            merged_details = {
                "stored": json.loads(str(existing["details_json"])),
                "latest_run": dict(details),
            }
            conn.execute(
                "UPDATE point_in_time_replay_ledger SET "
                "rerun_count = rerun_count + 1, drift_detected = ?, last_recorded_at = ?, "
                "live_watermark_at_run = ?, details_json = ? WHERE replay_id = ?",
                (
                    1 if drift else int(existing["drift_detected"]),
                    now_iso,
                    receipt.live_watermark_at_run,
                    json.dumps(merged_details, ensure_ascii=False, sort_keys=True),
                    receipt.replay_id,
                ),
            )
            row = conn.execute(
                "SELECT rowid AS ledger_id, * FROM point_in_time_replay_ledger WHERE replay_id = ?",
                (receipt.replay_id,),
            ).fetchone()
            return self._receipt_with_ledger(receipt, self._row_to_dict(row), drift=drift, rerun=True)

    def list_entries(self, limit: int = 50) -> list[dict[str, Any]]:
        conn = self.db.connect()
        try:
            rows = conn.execute(
                "SELECT rowid AS ledger_id, * FROM point_in_time_replay_ledger ORDER BY rowid DESC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
            return [self._row_to_dict(r) for r in rows]
        finally:
            conn.close()

    @staticmethod
    def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "ledger_id": int(row["ledger_id"]),
            "replay_id": str(row["replay_id"]),
            "as_of": str(row["as_of"]),
            "scope": json.loads(str(row["scope"])),
            "active_epoch_id": str(row["active_epoch_id"]),
            "snapshot_watermark": int(row["snapshot_watermark"]),
            "live_watermark_at_run": int(row["live_watermark_at_run"]),
            "catalog_total": int(row["catalog_total"]),
            "searchable_count": int(row["searchable_count"]),
            "withdrawn_in_catalog_count": int(row["withdrawn_in_catalog_count"]),
            "late_advisory_count": int(row["late_advisory_count"]),
            "snapshot_digest": str(row["snapshot_digest"]),
            "rerun_count": int(row["rerun_count"]),
            "drift_detected": bool(row["drift_detected"]),
            "status_code": str(row["status_code"]),
            "details": json.loads(str(row["details_json"])),
            "first_recorded_at": str(row["first_recorded_at"]),
            "last_recorded_at": str(row["last_recorded_at"]),
        }

    @staticmethod
    def _receipt_with_ledger(
        receipt: PointInTimeReplayReceipt,
        ledger: Mapping[str, Any],
        drift: bool,
        rerun: bool,
    ) -> PointInTimeReplayReceipt:
        return PointInTimeReplayReceipt(
            replay_id=receipt.replay_id,
            as_of=receipt.as_of,
            scope=receipt.scope,
            status_code=receipt.status_code,
            epoch_resolution=receipt.epoch_resolution,
            snapshot_watermark_cap=receipt.snapshot_watermark_cap,
            live_watermark_at_run=receipt.live_watermark_at_run,
            catalog_total=receipt.catalog_total,
            searchable_isbns=receipt.searchable_isbns,
            withdrawn_in_catalog_isbns=receipt.withdrawn_in_catalog_isbns,
            searchable_items=receipt.searchable_items,
            withdrawn_items=receipt.withdrawn_items,
            late_advisories=receipt.late_advisories,
            invariant_checks=receipt.invariant_checks,
            snapshot_digest=receipt.snapshot_digest,
            rerun_of_existing=rerun,
            rerun_count=int(ledger["rerun_count"]),
            drift_detected=drift,
            ledger_id=ledger["ledger_id"],
            first_recorded_at=ledger["first_recorded_at"],
            last_recorded_at=ledger["last_recorded_at"],
        )
