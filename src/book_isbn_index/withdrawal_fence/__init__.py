"""M4 withdrawal_fence: Misprint/copyright withdrawal fencing, overlap guard, and optimistic locking."""

from book_isbn_index.withdrawal_fence.contracts import (
    FenceCommitDecision,
    FenceOverlapConflict,
    WithdrawalFenceOrder,
    WithdrawalFenceRecord,
    WithdrawalWatermarkState,
)
from book_isbn_index.withdrawal_fence.service import WithdrawalFenceService

__all__ = [
    "FenceCommitDecision",
    "FenceOverlapConflict",
    "WithdrawalFenceOrder",
    "WithdrawalFenceRecord",
    "WithdrawalFenceService",
    "WithdrawalWatermarkState",
]
