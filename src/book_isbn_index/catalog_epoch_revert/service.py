"""Public service facade for catalog epoch publishing, atomic rollback, and cache invalidation."""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from book_isbn_index.catalog_epoch_revert.contracts import (
    CatalogEpochRecord,
    EpochPublishReceipt,
    EpochRevertReceipt,
    StageCacheProbe,
    StageDagValidation,
)
from book_isbn_index.catalog_epoch_revert.epoch_controller import (
    CatalogEpochController,
    DEFAULT_INDEX_STAGE_DAG,
    compute_stage_cache_key,
    validate_stage_dag,
)
from book_isbn_index.core.marc_store_db import MarcStoreDatabase
from book_isbn_index.isbn_inverted_packer.contracts import InvertedSegment
from book_isbn_index.subject_quant_shard.contracts import SubjectQuantShard
from book_isbn_index.withdrawal_fence.service import WithdrawalFenceService


class CatalogEpochRevertService:
    """Orchestrates atomic catalog generation switches, DAG validation, and watermark-aware cache invalidation."""

    def __init__(
        self,
        db: MarcStoreDatabase,
        withdrawal_service: WithdrawalFenceService | None = None,
    ) -> None:
        self._controller = CatalogEpochController(db)
        self._withdrawal_service = withdrawal_service or WithdrawalFenceService(db)

    def validate_pipeline_dag(
        self,
        custom_dag: Mapping[str, Sequence[str]] | None = None,
    ) -> StageDagValidation:
        return validate_stage_dag(custom_dag or DEFAULT_INDEX_STAGE_DAG)

    def probe_stage(
        self,
        stage_name: str,
        code_version: str,
        stage_config: Mapping[str, Any],
        upstream_digest: str,
        withdrawal_watermark: int | None = None,
    ) -> StageCacheProbe:
        wm = (
            withdrawal_watermark
            if withdrawal_watermark is not None
            else self._withdrawal_service.current_watermark_seq()
        )
        return self._controller.probe_stage_cache(
            stage_name=stage_name,
            code_version=code_version,
            stage_config=stage_config,
            upstream_digest=upstream_digest,
            withdrawal_watermark=wm,
        )

    def build_cache_key(
        self,
        stage_name: str,
        code_version: str,
        stage_config: Mapping[str, Any],
        upstream_digest: str,
        withdrawal_watermark: int | None = None,
    ) -> str:
        wm = (
            withdrawal_watermark
            if withdrawal_watermark is not None
            else self._withdrawal_service.current_watermark_seq()
        )
        return compute_stage_cache_key(
            stage_name=stage_name,
            code_version=code_version,
            stage_config=stage_config,
            upstream_digest=upstream_digest,
            withdrawal_watermark=wm,
        )

    def publish_epoch(
        self,
        epoch_id: str,
        batch_id: str,
        inverted_segment: InvertedSegment,
        quant_shard: SubjectQuantShard,
        serialized_bundle: Mapping[str, Any],
        code_version: str,
        stage_configs: Mapping[str, Mapping[str, Any]],
        upstream_digest: str,
    ) -> EpochPublishReceipt:
        wm = self._withdrawal_service.current_watermark_seq()
        return self._controller.commit_epoch(
            epoch_id=epoch_id,
            batch_id=batch_id,
            inverted_segment=inverted_segment,
            quant_shard=quant_shard,
            serialized_bundle=serialized_bundle,
            code_version=code_version,
            stage_configs=stage_configs,
            upstream_digest=upstream_digest,
            withdrawal_watermark=wm,
        )

    def revert_to_epoch(self, target_epoch_id: str, reason: str = "MISPRINT_ROLLBACK") -> EpochRevertReceipt:
        return self._controller.revert_to_epoch(target_epoch_id=target_epoch_id, reason=reason)

    def active_epoch(self) -> CatalogEpochRecord | None:
        return self._controller.get_active_epoch()

    def active_bundle(self) -> tuple[CatalogEpochRecord | None, dict[str, Any] | None]:
        epoch = self._controller.get_active_epoch()
        if epoch is None:
            return None, None
        return epoch, self._controller.load_epoch_bundle(epoch.epoch_id)

    def load_epoch_bundle(self, epoch_id: str) -> dict[str, Any] | None:
        return self._controller.load_epoch_bundle(epoch_id)

    def list_epochs(self) -> list[CatalogEpochRecord]:
        return self._controller.list_epochs()

    def list_activation_events(self) -> list[dict[str, Any]]:
        return self._controller.list_activation_events()

    def resolve_active_epoch_as_of(
        self, as_of_iso: str
    ) -> tuple[CatalogEpochRecord | None, dict[str, Any] | None]:
        return self._controller.resolve_active_epoch_as_of(as_of_iso)
