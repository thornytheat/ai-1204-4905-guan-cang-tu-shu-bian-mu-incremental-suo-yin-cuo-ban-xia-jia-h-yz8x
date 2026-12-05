"""Public service facade for M8 point-in-time catalog replay with verifiable review receipts."""

from __future__ import annotations

from typing import Any, Mapping

from book_isbn_index.catalog_epoch_revert.service import CatalogEpochRevertService
from book_isbn_index.core.marc_store_db import MarcStoreDatabase, normalize_utc_timestamp
from book_isbn_index.isbn_inverted_packer.contracts import InvertedSegment
from book_isbn_index.isbn_inverted_packer.service import IsbnInvertedPackerService
from book_isbn_index.point_in_time_replay.contracts import (
    PointInTimeReplayReceipt,
    ReplayEpochResolution,
    ReplayScope,
)
from book_isbn_index.point_in_time_replay.replay_engine import (
    PointInTimeReplayRepository,
    build_bibliographic_items,
    build_invariant_checks,
    build_late_advisories,
    build_snapshot_material,
    compute_replay_id,
    compute_snapshot_digest,
)
from book_isbn_index.subject_quant_shard.service import SubjectQuantShardService
from book_isbn_index.withdrawal_fence.service import WithdrawalFenceService


class PointInTimeReplayService:
    """Replays the searchable catalog and effective withdrawal list exactly as of a historical instant.

    Replay is strictly read-only with respect to live state: it never publishes an epoch, never
    submits or revokes a fence, and never advances the withdrawal watermark. The historical snapshot
    is content-addressed and recorded in an idempotent replay ledger so repeated runs reconcile.
    """

    def __init__(
        self,
        db: MarcStoreDatabase,
        epoch_service: CatalogEpochRevertService,
        fence_service: WithdrawalFenceService,
        packer: IsbnInvertedPackerService,
        quantizer: SubjectQuantShardService,
    ) -> None:
        self.db = db
        self._epochs = epoch_service
        self._fences = fence_service
        self._packer = packer
        self._quantizer = quantizer
        self._repo = PointInTimeReplayRepository(db)

    def replay_as_of(
        self,
        as_of: str,
        scope: ReplayScope | None = None,
        record_ledger: bool = True,
    ) -> PointInTimeReplayReceipt:
        target_ts = normalize_utc_timestamp(as_of)
        replay_scope = scope or ReplayScope(as_of=target_ts)
        replay_id = compute_replay_id(target_ts, replay_scope)

        live_watermark = self._fences.current_watermark_seq()
        epoch_record, activation_event = self._epochs.resolve_active_epoch_as_of(target_ts)

        if epoch_record is None:
            receipt = PointInTimeReplayReceipt(
                replay_id=replay_id,
                as_of=target_ts,
                scope=replay_scope,
                status_code="NO_EPOCH_VISIBLE_AT_AS_OF",
                epoch_resolution=None,
                snapshot_watermark_cap=0,
                live_watermark_at_run=live_watermark,
                catalog_total=0,
                searchable_isbns=(),
                withdrawn_in_catalog_isbns=(),
            )
            return self._persist(receipt, record_ledger)

        bundle = self._epochs.load_epoch_bundle(epoch_record.epoch_id)
        if bundle is None:
            raise ValueError(f"Epoch bundle missing for resolved epoch {epoch_record.epoch_id}")
        segment: InvertedSegment = self._packer.load_segment(bundle["inverted_segment"])
        quant_shard = self._quantizer.load_shard(bundle["quant_shard"])
        quant_parity = set(segment.documents.keys()) == set(quant_shard.entries.keys())

        # The snapshot watermark cap is the highest withdrawal order actually ingested by the
        # replay instant (monotonic append-only seq). Orders above it did not exist back then.
        watermark_cap = min(live_watermark, self._fences.watermark_ingested_by(target_ts))

        # Fences visible then: ingested by the cap AND whose half-open effective window covers as_of.
        visible_fences = self._fences.active_fence_records(
            as_of_iso=target_ts,
            max_watermark=watermark_cap,
        )
        searchable_items, withdrawn_items = build_bibliographic_items(segment, visible_fences)
        searchable_isbns = tuple(item.isbn13 for item in searchable_items)
        withdrawn_isbns = tuple(item.isbn13 for item in withdrawn_items)

        # Late supplementary withdrawals: ingested after the instant. Reported, never applied.
        late_advisories = ()
        if replay_scope.include_late_advisories:
            catalog_isbns = set(segment.documents.keys())
            late_fences = self._fences.late_ingested_orders(
                watermark_cap=watermark_cap,
                isbn13_filter=catalog_isbns,
            )
            late_advisories = build_late_advisories(target_ts, segment, late_fences)

        checks = build_invariant_checks(
            segment=segment,
            searchable_isbns=searchable_isbns,
            withdrawn_isbns=withdrawn_isbns,
            active_fences=visible_fences,
            watermark_cap=watermark_cap,
            live_watermark=live_watermark,
            quant_parity=quant_parity,
        )
        material = build_snapshot_material(
            as_of=target_ts,
            epoch_id=epoch_record.epoch_id,
            watermark_cap=watermark_cap,
            searchable_isbns=searchable_isbns,
            withdrawn_isbns=withdrawn_isbns,
            late_advisories=late_advisories,
        )
        digest = compute_snapshot_digest(material)

        resolution = ReplayEpochResolution(
            epoch_id=epoch_record.epoch_id,
            activation_action=str(activation_event["action"]) if activation_event else "UNKNOWN",
            activation_event_seq=int(activation_event["event_seq"]) if activation_event else -1,
            activation_occurred_at=str(activation_event["occurred_at"]) if activation_event else "",
            previous_epoch=(
                str(activation_event["previous_epoch"]) if activation_event else None
            ),
            reason=str(activation_event["reason"]) if activation_event else "",
            epoch_status_today=epoch_record.status,
            watermark_at_activation=epoch_record.withdrawal_watermark,
        )

        all_passed = all(check.passed for check in checks)
        receipt = PointInTimeReplayReceipt(
            replay_id=replay_id,
            as_of=target_ts,
            scope=replay_scope,
            status_code="REPLAY_RECONCILED_OK" if all_passed else "REPLAY_INVARIANT_MISMATCH",
            epoch_resolution=resolution,
            snapshot_watermark_cap=watermark_cap,
            live_watermark_at_run=live_watermark,
            catalog_total=len(segment.documents),
            searchable_isbns=searchable_isbns,
            withdrawn_in_catalog_isbns=withdrawn_isbns,
            searchable_items=searchable_items if replay_scope.include_searchable else (),
            withdrawn_items=withdrawn_items if replay_scope.include_withdrawn else (),
            late_advisories=late_advisories,
            invariant_checks=checks,
            snapshot_digest=digest,
        )
        return self._persist(receipt, record_ledger, extra_material=material)

    def _persist(
        self,
        receipt: PointInTimeReplayReceipt,
        record_ledger: bool,
        extra_material: Mapping[str, Any] | None = None,
    ) -> PointInTimeReplayReceipt:
        if not record_ledger:
            return receipt
        details: dict[str, Any] = {
            "snapshot_material": dict(extra_material or {}),
            "invariant_checks": [c.to_dict() for c in receipt.invariant_checks],
            "late_advisories": [a.to_dict() for a in receipt.late_advisories],
        }
        return self._repo.record_or_rerun(receipt, details)

    def list_replay_entries(self, limit: int = 50) -> list[dict[str, Any]]:
        return self._repo.list_entries(limit=limit)
