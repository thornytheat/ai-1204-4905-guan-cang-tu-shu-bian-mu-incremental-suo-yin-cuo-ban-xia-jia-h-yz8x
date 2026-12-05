# 架构与核心设计 · `book_isbn_index` · 馆藏图书编目增量索引与错版下架回滚

- **运行栈**：Python 3.11 标准库（CLI + HTTP JSON API + SQLite WAL）
- **核心机制**：面向数字图书馆 MARC 编目增量流，构建字符偏移保真分词、Welford 单趟方差稳定化倒排段、INT8 分组主题向量量化段、SQLite WAL 错版下架水位栅栏、世代原子回滚与 RRF+IPS 混合检索体系，并输出跨模块核验台账与原子 JSON 清单。
- **业务场景**：数字图书馆编目工程师与检索平台研发人员处理增量 MARC 批次发布、错版/版权下架实时屏蔽、异常批次一键回滚及多语退化样本边界验证。

## 子系统与模块边界

| 子系统 | 核心职责 | 核心源码 | 单元测试 |
| --- | --- | --- | --- |
| `MARC 编目增量解析` | 解析 MARC 增量报文、校验 ISBN-10/13 并执行多语偏移保真切分 | `src/book_isbn_index/marc_delta_parser/marc_tokenizer.py` `src/book_isbn_index/marc_delta_parser/contracts.py` `src/book_isbn_index/marc_delta_parser/service.py` | `tests/test_marc_delta_parser.py` |
| `书目倒排段打包` | 合并增量倒排 Posting、计算 BM25 IDF 与 Welford 文档权重归一化 | `src/book_isbn_index/isbn_inverted_packer/posting_packer.py` `src/book_isbn_index/isbn_inverted_packer/contracts.py` `src/book_isbn_index/isbn_inverted_packer/service.py` | `tests/test_isbn_inverted_packer.py` |
| `主题向量 INT8 分组量化` | 执行非对称/对称分组 INT8 量化、全零保护与 FP64 误差核验 | `src/book_isbn_index/subject_quant_shard/int8_quantizer.py` `src/book_isbn_index/subject_quant_shard/contracts.py` `src/book_isbn_index/subject_quant_shard/service.py` | `tests/test_subject_quant_shard.py` |
| `错版下架水位栅栏` | 写入 SQLite WAL 下架指令、拦截窗口重叠与陈旧版本提交 | `src/book_isbn_index/withdrawal_fence/fence_engine.py` `src/book_isbn_index/withdrawal_fence/contracts.py` `src/book_isbn_index/withdrawal_fence/service.py` | `tests/test_withdrawal_fence.py` |
| `书目世代原子回滚` | 校验阶段 DAG 无环性、执行配置/水位缓存失效与世代指针回滚 | `src/book_isbn_index/catalog_epoch_revert/epoch_controller.py` `src/book_isbn_index/catalog_epoch_revert/contracts.py` `src/book_isbn_index/catalog_epoch_revert/service.py` | `tests/test_catalog_epoch_revert.py` |
| `混合书目检索排序` | 执行 BM25 + INT8 向量 RRF/IPS 检索、屏蔽下架书目并计算安全指标 | `src/book_isbn_index/bibliographic_searcher/rrf_ranker.py` `src/book_isbn_index/bibliographic_searcher/contracts.py` `src/book_isbn_index/bibliographic_searcher/service.py` | `tests/test_bibliographic_searcher.py` |
| `馆藏发布核验台账` | 对账倒排/量化/下架总数守恒，持久化 WAL 台账并原子导出 JSON 清单 | `src/book_isbn_index/library_release_log/audit_reconciler.py` `src/book_isbn_index/library_release_log/contracts.py` `src/book_isbn_index/library_release_log/service.py` | `tests/test_library_release_log.py` |
| `馆藏时点复核回放` | 按事件时间回放历史可检索书目与生效下架、裁定迟到补录边界并产出幂等复核回执 | `src/book_isbn_index/point_in_time_replay/replay_engine.py` `src/book_isbn_index/point_in_time_replay/contracts.py` `src/book_isbn_index/point_in_time_replay/service.py` | `tests/test_point_in_time_replay.py` |

## 关键工程约束与不变量

| 约束编号 | 边界场景与工程实现 | 实现位置 | 回归测试 |
| --- | --- | --- | --- |
| INV-01 | 同一 ISBN 提交多条生效时间交叉的下架指令：采用半开区间 `[effective_from, effective_until)`，事务内拒绝重叠窗口并允许端点相接 | `src/book_isbn_index/withdrawal_fence/fence_engine.py:27` | `tests/test_withdrawal_fence.py::TestWithdrawalFence::test_overlapping_half_open_window_rejected` |
| INV-02 | 延迟到达的旧工作节点提交过期版本号下架指令：在 SQLite WAL `isbn_version_locks` 表执行 `expected_version == current_version` 乐观锁校验 | `src/book_isbn_index/withdrawal_fence/fence_engine.py:104` | `tests/test_withdrawal_fence.py::TestWithdrawalFence::test_stale_optimistic_lock_version_rejected` |
| INV-03 | 馆藏流通权重存在 `1e9 + 1e-3` 高偏移或全常量分布：首元素平移单趟 Welford 归约，并将 `eps` 置于 `sqrt(variance + eps)` 内部 | `src/book_isbn_index/isbn_inverted_packer/posting_packer.py:69` | `tests/test_isbn_inverted_packer.py::TestIsbnInvertedPacker::test_welford_extreme_constant_offset_stability` |
| INV-04 | 新入库书目主题向量全零，或非对称量化零点未对齐网格：全零分组显式置 `is_zero_group=True` 且 `scale=1.0, zero_point=0`；非对称模式将 `0.0` 锚定到整数 `zero_point` | `src/book_isbn_index/subject_quant_shard/int8_quantizer.py:38` | `tests/test_subject_quant_shard.py::TestSubjectQuantShard::test_asymmetric_exact_zero_preservation_on_shifted_positive_group` |
| INV-05 | 冷门查询无命中或评估集缺少正例标注：显式区分 `EMPTY_HIT_SET`、`NO_RELEVANT_GROUND_TRUTH` 与 `EMPTY_HIT_AND_EMPTY_TRUTH` 状态码并单独计数 | `src/book_isbn_index/bibliographic_searcher/rrf_ranker.py:163` | `tests/test_bibliographic_searcher.py::TestBibliographicSearcher::test_evaluation_handles_empty_truth_and_empty_hits_safely` |
| INV-06 | 书名/作者含 Emoji、全角拉丁、`ﬁ` 连字、带圈序号与组合重音：按基础字符与组合音标聚类后逐簇映射至原始 `[start, end)` 区间，确保 `raw[start:end] == surface` | `src/book_isbn_index/marc_delta_parser/marc_tokenizer.py:195` | `tests/test_marc_delta_parser.py::TestMarcDeltaParser::test_mixed_unicode_nfkc_offset_preservation` |
| INV-07 | BM25 与向量余弦分数尺度差异大，且头部热书存在历史曝光偏置：使用尺度不变 RRF 秩融合并叠加基于历史曝光位的 IPS 逆倾向纠偏权重 | `src/book_isbn_index/bibliographic_searcher/rrf_ranker.py:75` | `tests/test_bibliographic_searcher.py::TestBibliographicSearcher::test_rrf_scale_invariance_under_bm25_scaling` |
| INV-08 | 阶段依赖图出现环或修改上游分词/BM25/下架水位后复用旧缓存：DFS 检测阶段依赖环并返回环路径；缓存键绑定代码版本、配置哈希、上游摘要与下架水位 | `src/book_isbn_index/catalog_epoch_revert/epoch_controller.py:83` | `tests/test_catalog_epoch_revert.py::TestCatalogEpochRevert::test_upstream_config_change_invalidates_stage_cache` |
| INV-09 | 复核时点之后才发布的批次不得出现在历史回放：以只追加 `epoch_activation_events` 中 `occurred_at <= as_of` 的最后激活事件解析当时世代；回滚写入 `REVERT` 事件使该时点自动还原为旧版 | `src/book_isbn_index/point_in_time_replay/service.py` | `tests/test_point_in_time_replay.py::TestPointInTimeReplay::test_replay_after_rollback_restores_previously_effective_generation` |
| INV-10 | 迟到补录下架单指向当时在馆版本：录入水位高于快照帽的指令不进入历史下架集合，仅生成 `NOT_APPLIED_TO_HISTORICAL_SNAPSHOT` 附注，避免用今天名单改写读者当时所见 | `src/book_isbn_index/point_in_time_replay/replay_engine.py` | `tests/test_point_in_time_replay.py::TestPointInTimeReplay::test_late_supplementary_withdrawal_is_advisory_only_and_does_not_rewrite_history` |
| INV-11 | 同一时点重跑回放须一致且不改下架水位：`replay_id` 内容寻址主键 + 快照 SHA-256 摘要，重跑仅累加 `rerun_count` 并在摘要变化时标记漂移；复核全程只读 | `src/book_isbn_index/point_in_time_replay/replay_engine.py` | `tests/test_point_in_time_replay.py::TestPointInTimeReplay::test_same_point_in_time_rerun_is_idempotent_and_keeps_watermark` |
