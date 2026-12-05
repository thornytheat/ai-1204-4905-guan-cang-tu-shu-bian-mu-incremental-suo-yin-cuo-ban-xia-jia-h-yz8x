"""M3 subject_quant_shard: Grouped INT8 subject vector quantization with zero preservation."""

from book_isbn_index.subject_quant_shard.contracts import (
    QuantGroupMeta,
    QuantParityReport,
    QuantShardConfig,
    QuantizedSubjectEntry,
    SubjectQuantShard,
)
from book_isbn_index.subject_quant_shard.service import SubjectQuantShardService

__all__ = [
    "QuantGroupMeta",
    "QuantParityReport",
    "QuantShardConfig",
    "QuantizedSubjectEntry",
    "SubjectQuantShard",
    "SubjectQuantShardService",
]
