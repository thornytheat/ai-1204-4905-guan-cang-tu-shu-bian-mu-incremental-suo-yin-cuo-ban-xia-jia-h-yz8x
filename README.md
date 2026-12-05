> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# `book_isbn_index` · 馆藏图书编目增量索引与错版下架回滚

面向数字图书馆 MARC 编目增量批次的纯 Python 3.11 标准库后端检索与发布治理引擎。系统基于 SQLite WAL 持久化与原子 JSON 清单，串联 MARC 增量解析、倒排段打包、INT8 主题向量量化、错版下架水位栅栏、世代原子回滚、RRF+IPS 混合检索及跨模块核验台账七个独立子模块。

## 项目架构

```text
configs/catalog_index_policy.json     # 索引、量化、下架与检索策略配置
docs/SPEC.md                          # 数学公式、契约与原因码规格
sample_data/                          # 基线/增量/退化编目样例、下架指令与检索集
src/book_isbn_index/
├── core/marc_store_db.py             # SQLite WAL 连接、表结构与原子 JSON 落盘
├── marc_delta_parser/                # M1: MARC 解析、ISBN 规范化与多语偏移保真切分
├── isbn_inverted_packer/             # M2: 倒排段打包与平移单趟 Welford 权重归一化
├── subject_quant_shard/              # M3: 主题向量分组 INT8 量化与全零/零点保零保护
├── withdrawal_fence/                 # M4: 半开区间下架栅栏与乐观锁防陈旧提交
├── catalog_epoch_revert/             # M5: 世代原子回滚、DAG 环检测与缓存失效
├── bibliographic_searcher/           # M6: BM25+INT8 向量 RRF/IPS 融合与空集安全评估
├── library_release_log/              # M7: 跨模块发布/下架/回滚核验台账与清单校验
├── cli.py                            # CLI 命令行入口 (demo / degraded / publish / withdraw / revert / search)
└── api.py                            # ThreadingHTTPServer HTTP API 与纯函数 dispatch()
```

## 跨模块状态与版本传播

1. `withdrawal_fence` 在 SQLite WAL 中推进单调 `withdrawal_watermark` 并记录半开区间下架指令；
2. `isbn_inverted_packer` 与 `subject_quant_shard` 在增量打包时为倒排段与量化段打上 `catalog_epoch`、`parent_epoch` 与 `withdrawal_watermark` 印记；
3. `catalog_epoch_revert` 校验阶段 DAG 并按配置/水位变化触发缓存失效，同时维护可原子回滚的唯一激活世代指针；
4. `bibliographic_searcher` 在激活世代下按查询时间实时排除处于下架窗口内的 ISBN，执行 BM25 + INT8 向量 RRF/IPS 融合检索；
5. `library_release_log` 核验 `published_active + withdrawn_in_catalog == catalog_total` 与倒排/量化 ISBN 对齐性，并写入 WAL 台账与原子 JSON 清单。

## 快速运行（零第三方依赖，仅需 Python 3.11+）

### 1. 运行全量单元测试

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

### 2. 运行 CLI 演示与退化边界场景

```bash
# 完整发布 -> 增量 -> 下架屏蔽 -> 混合检索评估 -> 原子回滚演示
PYTHONPATH=src python3 -m book_isbn_index.cli demo

# 退化场景：全零主题向量、1e6 高偏移权重、混合 Unicode 偏移、陈旧版本与重叠窗口拦截
PYTHONPATH=src python3 -m book_isbn_index.cli degraded
```

### 3. 启动本地 HTTP API 服务

```bash
PYTHONPATH=src python3 -m book_isbn_index.api --host 127.0.0.1 --port 8000
```

核心端点：
- `GET /healthz`：服务健康状态、SQLite WAL 模式、当前激活世代与下架水位
- `GET /routes`：列出全部可用路由
- `POST /api/v1/catalog/publish`：解析 MARC 增量批次并发布新世代
- `GET /api/v1/withdrawals` / `POST /api/v1/withdrawals` / `POST /api/v1/withdrawals/revoke`：下架栅栏查询、提交与撤回
- `GET /api/v1/epochs` / `POST /api/v1/epochs/revert`：世代清单查询与原子回滚
- `POST /api/v1/search`：BM25 + INT8 主题向量 RRF/IPS 混合检索
- `GET /api/v1/ledger`：跨模块核验台账查询

### 4. Docker Compose 部署（宿主机端口 `18205` -> 容器端口 `8000`）

```bash
docker compose up --build -d
curl -s http://127.0.0.1:18205/healthz
```
