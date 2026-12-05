# 规格契约文档 · `book_isbn_index`

## 1. 模块边界与依赖 DAG

所有功能模块按独立子包物理隔离在 `src/book_isbn_index/` 下，跨模块依赖仅通过 `contracts.py`、`service.py` 与 `__init__.py` 公开契约完成，无循环依赖：

- `marc_delta_parser`（无模块上游依赖）
- `withdrawal_fence`（仅依赖 `core/marc_store_db.py`）
- `isbn_inverted_packer` -> `marc_delta_parser.contracts`
- `subject_quant_shard` -> `marc_delta_parser.contracts`
- `catalog_epoch_revert` -> `core/marc_store_db.py`, `isbn_inverted_packer.contracts`, `subject_quant_shard.contracts`, `withdrawal_fence.service`
- `bibliographic_searcher` -> `marc_delta_parser`, `isbn_inverted_packer.contracts`, `subject_quant_shard`, `withdrawal_fence.service`
- `library_release_log` -> `core/marc_store_db.py`, `isbn_inverted_packer.contracts`, `subject_quant_shard.contracts`, `withdrawal_fence.contracts`, `catalog_epoch_revert.contracts`
- `point_in_time_replay` -> `core/marc_store_db.py`, `catalog_epoch_revert.service`, `withdrawal_fence.service`, `isbn_inverted_packer.service`, `subject_quant_shard.service`, `withdrawal_fence.contracts`, `isbn_inverted_packer.contracts`

## 2. 核心数据结构与数学规格

### 2.1 ISBN 规范化与多语偏移切分 (`marc_delta_parser`)
- **ISBN-13**：校验前 12 位加权和 $\sum_{i=0}^{11} d_i w_i \pmod{10}$（偶数位权重 1，奇数位权重 3），校验位为 $(10 - r) \bmod 10$，前缀限定 `978`/`979`。
- **ISBN-10**：校验 $\sum_{i=0}^{9} (10 - i) v_i \equiv 0 \pmod{11}$（末位 `X=10`），开启 `convert_isbn10_to_13` 时加前缀 `978` 重算第 13 位。
- **字符偏移保真**：先合并基础字符与紧随的 Unicode 组合标记（`combining(ch) > 0` 或类别 `Mn`），再对每个簇执行 NFKC 与重音折叠，并保留原始 `[start, end)` 切片边界，保证任意输出 token 满足 `raw_text[start:end] == surface`。中文连续串在 `enable_cjk_bigrams=True` 且长度 $\ge 2$ 时输出重叠二元组。

### 2.2 BM25 与平移单趟 Welford 文档权重归一化 (`isbn_inverted_packer`)
- **BM25 IDF**：$\text{IDF}(t) = \ln\left(1 + \frac{N - \text{df}(t) + 0.5}{\text{df}(t) + 0.5}\right)$。
- **平移 Welford 方差归约**：以首元素 $a = x_0$ 作平移锚点，设 $u_i = x_i - a$，单趟更新 $\bar{u}_k = \bar{u}_{k-1} + (u_k - \bar{u}_{k-1})/k$ 与 $M_{2,k} = M_{2,k-1} + (u_k - \bar{u}_{k-1})(u_k - \bar{u}_k)$，方差 $\sigma^2 = \max(0, M_2 / N)$，标准差 $\tilde{\sigma} = \sqrt{\sigma^2 + \varepsilon}$。全常量分布（$\sigma^2 \le 10^{-18}$）直接返回 `z = 0.0`。

### 2.3 分组 INT8 主题向量量化 (`subject_quant_shard`)
- 向量按 `group_size` 切分为连续分组（支持非整除尾组）。
- **全零分组保护**：当分组内 $\max |x| = 0$ 时标记 `is_zero_group=True`，设 `scale=1.0, zero_point=0`，量化码全零，不执行除法。
- **非对称保零对齐**：将数值范围扩展包含 `0.0`（$r_{\min} = \min(\min x, 0), r_{\max} = \max(\max x, 0)$），计算 $\text{scale} = \max((r_{\max}-r_{\min})/(q_{\max}-q_{\min}), s_{\text{floor}})$，零点取整裁剪 $z = \text{clip}(\text{round}(q_{\min} - r_{\min}/\text{scale}), q_{\min}, q_{\max})$。真实 `0.0` 映射至 `q = z`，反量化 $(z - z)\cdot\text{scale} = 0.0$ 精确成立。
- **容限**：单位范围主题向量分组 INT8 反量化相对 FP64 参考最大绝对误差 $< 0.01$，所有零位置误差严格等于 `0.0`。

### 2.4 下架水位栅栏与乐观锁 (`withdrawal_fence`)
- 生效窗口采用 UTC 半开区间 `[effective_from, effective_until)`，`effective_until=None` 表示无限期生效。
- **窗口重叠判定**：两半开区间 `[a_0, a_1)` 与 `[b_0, b_1)` 不重叠当且仅当 $(a_1 \neq \text{None} \land a_1 \le b_0) \lor (b_1 \neq \text{None} \land b_1 \le a_0)$。端点相接 `[t1, t2)` 与 `[t2, t3)` 允许并存。
- **乐观并发控制**：每条 ISBN 在 `isbn_version_locks` 维护单调递增 `current_version`，写入事务校验 `expected_version == current_version`，不匹配返回 `STALE_VERSION_CONFLICT` 且不推进全局 `withdrawal` 水位。

### 2.5 世代回滚与阶段缓存失效 (`catalog_epoch_revert`)
- 阶段依赖图先经 DFS 环检测，发现环即拒绝并返回精确环路径。
- 阶段缓存键 `SHA256(stage_name, code_version, stage_config, upstream_digest, withdrawal_watermark)[:24]`，上游参数或下架水位任一变化均自动触发缓存失效并重算。
- 世代回滚在 SQLite WAL `BEGIN IMMEDIATE` 事务中原子切换 `is_active=1` 指针，同时将较新世代标记为 `REVERTED` 并清理其阶段缓存。

### 2.6 RRF + IPS 融合排序与空态安全评估 (`bibliographic_searcher`)
- **RRF 秩融合**：$\text{RRF}(d) = \frac{w_{\text{lex}}}{k + r_{\text{lex}}(d)} + \frac{w_{\text{vec}}}{k + r_{\text{vec}}(d)}$（仅累加命中通道）。
- **IPS 曝光纠偏**：按历史曝光位 $p \ge 1$ 计算倾向度 $\pi(p) = \max(\pi_{\min}, p^{-\gamma})$，逆倾向权重 $w_{\text{ips}} = 1 / \pi(p)$，最终得分 $\text{RRF}(d) \cdot (1 + \alpha \ln(1 + \max(0, w_{\text{ips}} - 1)))$。
- **空集语义**：检索零命中返回 `EMPTY_HIT_SET`；评估模块将 `EMPTY_HIT_SET`、`NO_RELEVANT_GROUND_TRUTH`、`EMPTY_HIT_AND_EMPTY_TRUTH` 与 `OK` 显式区分，宏平均仅对 `relevant_count > 0` 的查询求均值，零有效查询时安全归零。

### 2.7 馆藏时点复核与迟到补录边界 (`point_in_time_replay`)
- **双时间轴语义**：复核区分事件时间与生效时间。世代的可见性由只追加事件表 `epoch_activation_events` 中 `occurred_at <= as_of` 的最后一条激活事件决定；下架栅栏的可见性同时要求 ① 录入水位 `watermark_seq <= 快照水位帽`（事件时间），② 半开生效窗 `[effective_from, effective_until)` 覆盖 `as_of`（生效时间）。
- **快照水位帽**：$\text{cap}(t)=\max\{w_k \mid \text{created\_at}_k \le t\}$，由 `withdrawal_fences` 的单调追加 `watermark_seq` 直接导出；任何高于帽的指令在时点 $t$ 尚不存在，禁止进入历史下架集合。
- **世代激活事件**：每次发布写入 `action='PUBLISH'`、每次回滚写入 `action='REVERT'` 的不可变事件。回滚后再复核回滚之后的时点，解析到的激活世代自动还原为重新生效的旧版；回滚之前的时点仍解析到当时的世代，历史不被改写。
- **迟到补录下架的适用边界（系统裁定）**：若补录下架单的**录入时刻晚于复核时点**（`watermark_seq > cap(t)`），即使其生效窗覆盖 $t$ 且指向当时在馆版本，也**不得应用**于历史可检索集合——按当时实际检索回放会漏掉后来确认的错版，而按今天名单重算会改写读者当时所见。系统将其降级为 `late_withdrawal_advisories` 附注：保留单号、ISBN、生效窗、录入水位与 `window_covered_as_of`/`was_in_catalog_at_as_of` 标记，`applicability` 统一为 `NOT_APPLIED_TO_HISTORICAL_SNAPSHOT`。历史快照不可变，纠错只披露、不回溯改写。
- **内容寻址复核回执**：快照摘要 $\text{digest}=\text{SHA256}(\text{canonical}(as\_of, active\_epoch, cap, \text{sorted(searchable)}, \text{sorted(withdrawn)}, \text{sorted(late order ids)}))$，对 ISBN 排序保证与遍历顺序无关。
- **幂等台账**：`replay_id = "replay-" + SHA256(canonical(as_of, scope_flags))[:24]` 作为主键；同一时点重跑命中唯一台账行，仅累加 `rerun_count`，当摘要变化时置 `drift_detected=1`。复核为只读操作，不发布世代、不提交/撤回栅栏、不推进下架水位（不变式 `replay_is_read_only_watermark_preserved`）。
- **守恒不变式**：`searchable ∩ withdrawn = ∅` 且 `|searchable| + |withdrawn| == catalog_total`；倒排段与 INT8 量化段 ISBN 集合完全一致（`inverted_quant_isbn_parity`）；所有可见栅栏满足 `watermark_seq <= cap`。

## 3. SQLite WAL 持久化与退化原因码表

| 状态/原因码 | 所属模块 | 含义 |
|---|---|---|
| `INVALID_ISBN13_CHECKSUM` / `INVALID_ISBN10_CHECKSUM` | M1 | MARC `020` 字段 ISBN 校验位错误，记录进入隔离列表 |
| `NON_FINITE_SUBJECT_VECTOR` | M1 | 主题向量含 `NaN` 或 `Inf`，记录被拒绝 |
| `WINDOW_OVERLAP_CONFLICT` | M4 | 新提交下架窗口与已有生效窗口存在半开交集 |
| `STALE_VERSION_CONFLICT` | M4 | 提交的 `expected_version` 落后于当前 ISBN 锁版本 |
| `INVALID_WINDOW_RANGE` | M4 | `effective_until <= effective_from` 非法空区间 |
| `UPSTREAM_CONFIG_OR_WATERMARK_CHANGED` | M5 | 上游超参或下架水位变更，旧缓存失效 |
| `EPOCH_REVERTED` | M5 | 激活世代指针已原子回退至目标历史世代 |
| `EMPTY_HIT_SET` / `NO_RELEVANT_GROUND_TRUTH` | M6 | 无命中或缺少正例真值，安全返回零分且不抛出除零异常 |
| `RECONCILED_OK` / `INVARIANT_MISMATCH` | M7 | 跨模块数量守恒与世代对齐核验结论 |
| `REPLAY_RECONCILED_OK` / `REPLAY_INVARIANT_MISMATCH` | M8 | 时点复核快照通过/未通过守恒与水位只读不变式 |
| `NO_EPOCH_VISIBLE_AT_AS_OF` | M8 | 复核时点早于任何世代激活事件，无可回放书目 |
| `NOT_APPLIED_TO_HISTORICAL_SNAPSHOT` | M8 | 迟到补录下架单仅作附注披露，不回溯改写历史可检索集合 |
