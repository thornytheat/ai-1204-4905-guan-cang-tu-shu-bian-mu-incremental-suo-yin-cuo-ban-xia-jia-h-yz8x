# 系统设计文档 · 馆藏图书编目增量索引与错版下架回滚（`book_isbn_index`）

## 1. 系统定位与架构概览

- 领域：AI/ML - 搜索与推荐
- 核心机制：面向数字图书馆 MARC 编目增量流，构建字符偏移保真分词、Welford 单趟方差稳定化倒排段、INT8 分组主题向量量化段、SQLite WAL 错版下架水位栅栏、世代原子回滚与 RRF+IPS 混合检索体系，并输出跨模块核验台账与原子 JSON 清单。
- 使用者与场景：数字图书馆编目工程师与检索平台研发人员处理增量 MARC 批次发布、错版/版权下架实时屏蔽、异常批次一键回滚及多语退化样本边界验证。
- **业务对象与输出**：对象：数字图书馆 MARC 编目增量批次与倒排/主题向量段；结果：一致性书目发布世代快照与错版下架回滚清单
- **运行与存储基线**：零第三方运行时依赖；持久化采用本地 SQLite WAL 事务与原子 JSON 快照写入，支持只读目录挂载下自动回退临时运行目录。

## 2. 子系统职责与模块边界

各功能子系统采用物理子包隔离，仅通过公开契约（`contracts.py` / `service.py` / `__init__.py`）交互，模块依赖保持严格有向无环图（DAG）。

| 子系统 | 核心职责 | 调用入口 | 关键源码 | 对应测试 |
| --- | --- | --- | --- | --- |
| MARC 编目增量解析 | 解析 MARC 增量报文、校验 ISBN-10/13 并执行多语偏移保真切分 | `POST /api/v1/catalog/publish` | `src/book_isbn_index/marc_delta_parser/marc_tokenizer.py` `src/book_isbn_index/marc_delta_parser/contracts.py` `src/book_isbn_index/marc_delta_parser/service.py` | `tests/test_marc_delta_parser.py` |
| 书目倒排段打包 | 合并增量倒排 Posting、计算 BM25 IDF 与 Welford 文档权重归一化 | `POST /api/v1/catalog/publish` | `src/book_isbn_index/isbn_inverted_packer/posting_packer.py` `src/book_isbn_index/isbn_inverted_packer/contracts.py` `src/book_isbn_index/isbn_inverted_packer/service.py` | `tests/test_isbn_inverted_packer.py` |
| 主题向量 INT8 分组量化 | 执行非对称/对称分组 INT8 量化、全零保护与 FP64 误差核验 | `POST /api/v1/catalog/publish` | `src/book_isbn_index/subject_quant_shard/int8_quantizer.py` `src/book_isbn_index/subject_quant_shard/contracts.py` `src/book_isbn_index/subject_quant_shard/service.py` | `tests/test_subject_quant_shard.py` |
| 错版下架水位栅栏 | 写入 SQLite WAL 下架指令、拦截窗口重叠与陈旧版本提交 | `POST /api/v1/withdrawals` | `src/book_isbn_index/withdrawal_fence/fence_engine.py` `src/book_isbn_index/withdrawal_fence/contracts.py` `src/book_isbn_index/withdrawal_fence/service.py` | `tests/test_withdrawal_fence.py` |
| 书目世代原子回滚 | 校验阶段 DAG 无环性、执行配置/水位缓存失效与世代指针回滚 | `POST /api/v1/epochs/revert` | `src/book_isbn_index/catalog_epoch_revert/epoch_controller.py` `src/book_isbn_index/catalog_epoch_revert/contracts.py` `src/book_isbn_index/catalog_epoch_revert/service.py` | `tests/test_catalog_epoch_revert.py` |
| 混合书目检索排序 | 执行 BM25 + INT8 向量 RRF/IPS 检索、屏蔽下架书目并计算安全指标 | `POST /api/v1/search` | `src/book_isbn_index/bibliographic_searcher/rrf_ranker.py` `src/book_isbn_index/bibliographic_searcher/contracts.py` `src/book_isbn_index/bibliographic_searcher/service.py` | `tests/test_bibliographic_searcher.py` |
| 馆藏发布核验台账 | 对账倒排/量化/下架总数守恒，持久化 WAL 台账并原子导出 JSON 清单 | `GET /api/v1/ledger` | `src/book_isbn_index/library_release_log/audit_reconciler.py` `src/book_isbn_index/library_release_log/contracts.py` `src/book_isbn_index/library_release_log/service.py` | `tests/test_library_release_log.py` |
| 馆藏时点复核回放 | 按 UTC 时点回放当时可检索书目与生效下架、裁定迟到补录边界并产出内容寻址幂等回执 | `POST /api/v1/replay` `GET /api/v1/replay/ledger` | `src/book_isbn_index/point_in_time_replay/replay_engine.py` `src/book_isbn_index/point_in_time_replay/contracts.py` `src/book_isbn_index/point_in_time_replay/service.py` | `tests/test_point_in_time_replay.py` |

## 3. 边界条件与可靠性设计

下表汇总系统在数值计算、时间窗口、并发版本、数据隔离及状态同步等关键边界上的工程保护策略：

| 边界场景 | 异常风险与背景 | 工程实现方案 | 代码位置 | 验证测试 |
| --- | --- | --- | --- | --- |
| 版本生效时间窗重叠控制 | 同一 ISBN 提交多条生效时间交叉的下架指令；直觉处理易导致：两条生效窗口同时激活，查询命中哪条取决于读取顺序 | 采用半开区间 `[effective_from, effective_until)`，事务内拒绝重叠窗口并允许端点相接 | `src/book_isbn_index/withdrawal_fence/fence_engine.py:27` | `tests/test_withdrawal_fence.py::TestWithdrawalFence::test_overlapping_half_open_window_rejected` |
| 并发更新乐观锁冲突拦截 | 延迟到达的旧工作节点提交过期版本号下架指令；直觉处理易导致：后写无条件覆盖已更新的撤单或延期状态 | 在 SQLite WAL `isbn_version_locks` 表执行 `expected_version == current_version` 乐观锁校验 | `src/book_isbn_index/withdrawal_fence/fence_engine.py:104` | `tests/test_withdrawal_fence.py::TestWithdrawalFence::test_stale_optimistic_lock_version_rejected` |
| 单趟方差归约与零方差保护 | 馆藏流通权重存在 `1e9 + 1e-3` 高偏移或全常量分布；直觉处理易导致：`E[x^2]-E[x]^2` 灾难性抵消出现负方差 `NaN`，或零方差除零崩溃 | 首元素平移单趟 Welford 归约，并将 `eps` 置于 `sqrt(variance + eps)` 内部 | `src/book_isbn_index/isbn_inverted_packer/posting_packer.py:69` | `tests/test_isbn_inverted_packer.py::TestIsbnInvertedPacker::test_welford_extreme_constant_offset_stability` |
| 关键边界控制 | 新入库书目主题向量全零，或非对称量化零点未对齐网格；直觉处理易导致：`scale=0` 触发除零错误，或稀疏分量 `0.0` 反量化后漂移为非零 | 全零分组显式置 `is_zero_group=True` 且 `scale=1.0, zero_point=0`；非对称模式将 `0.0` 锚定到整数 `zero_point` | `src/book_isbn_index/subject_quant_shard/int8_quantizer.py:38` | `tests/test_subject_quant_shard.py::TestSubjectQuantShard::test_asymmetric_exact_zero_preservation_on_shifted_positive_group` |
| 空集与零正样本安全评测 | 冷门查询无命中或评估集缺少正例标注；直觉处理易导致：计算 Precision/Recall/NDCG/PR-AUC 时触发 `0/0` 除零异常 | 显式区分 `EMPTY_HIT_SET`、`NO_RELEVANT_GROUND_TRUTH` 与 `EMPTY_HIT_AND_EMPTY_TRUTH` 状态码并单独计数 | `src/book_isbn_index/bibliographic_searcher/rrf_ranker.py:163` | `tests/test_bibliographic_searcher.py::TestBibliographicSearcher::test_evaluation_handles_empty_truth_and_empty_hits_safely` |
| 多字节混排与偏移映射保真 | 书名/作者含 Emoji、全角拉丁、`ﬁ` 连字、带圈序号与组合重音；直觉处理易导致：直接 NFKC 展开后切词导致字符索引相对原始字段发生错位 | 按基础字符与组合音标聚类后逐簇映射至原始 `[start, end)` 区间，确保 `raw[start:end] == surface` | `src/book_isbn_index/marc_delta_parser/marc_tokenizer.py:195` | `tests/test_marc_delta_parser.py::TestMarcDeltaParser::test_mixed_unicode_nfkc_offset_preservation` |
| 多路异构分数融合与位置纠偏 | BM25 与向量余弦分数尺度差异大，且头部热书存在历史曝光偏置；直觉处理易导致：直接线性相加导致高量纲通道垄断排序，长尾新书难以召回 | 使用尺度不变 RRF 秩融合并叠加基于历史曝光位的 IPS 逆倾向纠偏权重 | `src/book_isbn_index/bibliographic_searcher/rrf_ranker.py:75` | `tests/test_bibliographic_searcher.py::TestBibliographicSearcher::test_rrf_scale_invariance_under_bm25_scaling` |
| 时点回放的事件时间与生效时间分离 | 复核时点之后发布的批次、或迟到补录的下架单若直接按当前状态回放，会让未来批次穿越出现，或用今天的下架名单改写读者当时所见 | 双时间轴：世代由只追加激活事件按 `occurred_at<=as_of` 解析；下架须同时满足录入水位不超过快照帽与半开生效窗覆盖时点；迟到补录降级为附注 `NOT_APPLIED_TO_HISTORICAL_SNAPSHOT` | `src/book_isbn_index/point_in_time_replay/service.py` | `tests/test_point_in_time_replay.py::TestPointInTimeReplay::test_late_supplementary_withdrawal_is_advisory_only_and_does_not_rewrite_history` |
| 同一时点重跑的确定性与只读性 | 复核若产生副作用或结果随遍历顺序/重跑而漂移，回执不可核对、台账失去审计意义 | 快照对 ISBN 排序后做 SHA-256 内容寻址，`replay_id` 主键保证重跑命中同一台账行并仅累加 `rerun_count`；复核全程不写业务表、不推进下架水位 | `src/book_isbn_index/point_in_time_replay/replay_engine.py` | `tests/test_point_in_time_replay.py::TestPointInTimeReplay::test_same_point_in_time_rerun_is_idempotent_and_keeps_watermark` |
| 版本与参数变更缓存自动失效 | 阶段依赖图出现环或修改上游分词/BM25/下架水位后复用旧缓存；直觉处理易导致：拓扑调度死循环或静默读取过期索引段造成线上结果错位 | DFS 检测阶段依赖环并返回环路径；缓存键绑定代码版本、配置哈希、上游摘要与下架水位 | `src/book_isbn_index/catalog_epoch_revert/epoch_controller.py:83` | `tests/test_catalog_epoch_revert.py::TestCatalogEpochRevert::test_upstream_config_change_invalidates_stage_cache` |

## 4. 核心不变式与一致性约束

- 跨模块守恒：`published_active + withdrawn_in_catalog == catalog_total`，且倒排段 ISBN 集合与 INT8 主题向量段 ISBN 集合完全一致。
- 世代与水位一致性：激活世代指针在 SQLite WAL 事务内原子切换，任何时刻仅存在唯一 `is_active=1` 世代，且实时下架水位单调不减。
- 数值与排序不变量：INT8 量化反量化严格保持真实 `0.0` 精确等于 `0.0`；BM25 原始分放大任意正倍数不改变 RRF 融合排序；Welford 归一化在 `1e9` 偏移下无 `NaN` 且均值归零。
- 时点复核不变量：历史快照严格按事件时间回放，`searchable` 与 `withdrawn` 划分守恒且互不相交；可见下架单的录入水位均不超过快照帽；迟到补录只附注不改写；同点重跑摘要一致且下架水位保持不变。

## 5. 运行边界与非目标范围

- 当前纯标准库实现面向单机编目增量与 SQLite WAL 持久化，不包含分布式多节点分片共识或外部全文检索引擎连接器。
