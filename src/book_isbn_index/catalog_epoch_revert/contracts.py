"""Data contracts for atomic catalog epoch commits, generation rollback, and DAG cache invalidation."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class StageDagValidation:
    """Result of validating acyclicity and topological order over indexing pipeline stages."""

    valid: bool
    topological_order: tuple[str, ...]
    cycle_path: tuple[str, ...] = ()
    message: str = "OK"

    def to_dict(self) -> dict[str, Any]:
        return {
            "valid": self.valid,
            "topological_order": list(self.topological_order),
            "cycle_path": list(self.cycle_path),
            "message": self.message,
        }


@dataclass(frozen=True)
class StageCacheProbe:
    """Cache lookup and invalidation diagnostic for one pipeline stage."""

    stage_name: str
    cache_key: str
    cache_hit: bool
    cached_epoch_id: str | None
    payload_digest: str | None
    invalidation_reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage_name": self.stage_name,
            "cache_key": self.cache_key,
            "cache_hit": self.cache_hit,
            "cached_epoch_id": self.cached_epoch_id,
            "payload_digest": self.payload_digest,
            "invalidation_reason": self.invalidation_reason,
        }


@dataclass(frozen=True)
class CatalogEpochRecord:
    """Persisted metadata for a published or reverted catalog generation."""

    epoch_id: str
    parent_epoch: str | None
    batch_id: str
    config_digest: str
    upstream_digest: str
    withdrawal_watermark: int
    inverted_doc_count: int
    quant_vector_count: int
    status: str
    is_active: bool
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "epoch_id": self.epoch_id,
            "parent_epoch": self.parent_epoch,
            "batch_id": self.batch_id,
            "config_digest": self.config_digest,
            "upstream_digest": self.upstream_digest,
            "withdrawal_watermark": self.withdrawal_watermark,
            "inverted_doc_count": self.inverted_doc_count,
            "quant_vector_count": self.quant_vector_count,
            "status": self.status,
            "is_active": self.is_active,
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class EpochPublishReceipt:
    """Receipt returned after atomically activating a new catalog generation."""

    epoch: CatalogEpochRecord
    previous_active_epoch: str | None
    stage_cache_keys: dict[str, str]
    status_code: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "status_code": self.status_code,
            "previous_active_epoch": self.previous_active_epoch,
            "epoch": self.epoch.to_dict(),
            "stage_cache_keys": dict(self.stage_cache_keys),
        }


@dataclass(frozen=True)
class EpochRevertReceipt:
    """Receipt returned after atomically rolling back the active pointer to an earlier epoch."""

    reverted: bool
    status_code: str
    from_epoch: str | None
    to_epoch: str | None
    reason: str
    active_epoch: CatalogEpochRecord | None
    invalidated_epochs: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "reverted": self.reverted,
            "status_code": self.status_code,
            "from_epoch": self.from_epoch,
            "to_epoch": self.to_epoch,
            "reason": self.reason,
            "active_epoch": self.active_epoch.to_dict() if self.active_epoch is not None else None,
            "invalidated_epochs": list(self.invalidated_epochs),
        }
