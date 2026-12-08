> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# rail_grinder_index — 高铁钢轨打磨车天窗档期增量索引与封锁撤排回滚引擎

面向工务段调度员的高铁钢轨打磨车夜间天窗档期增量索引、接触网停电变更撤排回滚与多路检索精排后端服务。全程采用 **Python 3.11 纯标准库**构建（零第三方运行时依赖），提供离线可独立运行的 9 个领域子包、SQLite WAL 世代锁持久化、结构化 CLI 子命令与标准库 `ThreadingHTTPServer` HTTP JSON API。

## 核心业务对象与输出

- **输入对象**：工务段调度员钢轨打磨车夜间天窗增量流、区段里程（km-post）与钢轨型谱（`60kg` / `75kg`）倒排段、接触网停电变更撤排令。
- **输出成果**：零冲突可上道天窗世代视图、接触网停电变更撤排回滚单、SHA-256 哈希链审计日志与离线检索评测报表。

## 子包目录与职责

| 子包 | 核心职责 | 关键数据结构与算法 |
|---|---|---|
| `grinder_delta_ingestor` | 增量天窗流摄取与校验 | 并查集别名等价折叠（与输入顺序无关）、km-post/遍数/轨型/UTC校验、序列幂等去重 |
| `km_corridor_inv_idx` | 区段里程倒排段索引 | `60kg`/`75kg` 轨型、磨石数、隧道标志与里程分桶倒排、`config_hash` 缓存、段原子合并 |
| `catenary_revoker` | 接触网停电撤排墓碑 | UTC 半开区间 `[start, end)` 重叠判定、撤排墓碑登记与快照栈状态回滚 |
| `backfill_dispatch_planner` | 撤排后当班打磨车补位派车裁定 | 换版改期快照叠加、`request_id`/停电令双层幂等、加权区间调度最大化打磨遍数、工班备工最小扰动 |
| `skylight_slot_retriever` | 多路天窗档期召回 | 里程倒排匹配 + 曲线道岔稀疏向量相似度 RRF 秩融合、IPS 纠偏、`config_hash` 缓存 |
| `pass_yield_ranker` | 批不变性候选评分排序 | `batch=1` 与混合补齐 `batch=8` 一致评分、平移 LogSumExp/Softmax（`±500` 精度对账）、OOD 自由能拒识 |
| `grinder_gen_controller` | 世代原子切换与回滚 | SQLite WAL `BEGIN IMMEDIATE` 乐观版本锁、DAG 校验、`config_hash` 更新与三路下游缓存广播失效 |
| `track_audit_store` | 哈希链审计与原子导出 | SHA-256 哈希链记录、`config_hash` 缓存、临时文件 `fsync` + `os.replace` 导出及不可写路径降级 |
| `grinder_eval_harness` | 离线检索命中率评测 | `MRR`、`NDCG@k`、`Recall@k` 分桶统计与空集/全负样本安全返回码 |

## 快速启动与验证

### 1. 运行全套单元测试

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

### 2. CLI 结构化子命令

```bash
# 运行完整端到端业务演示
PYTHONPATH=src python3 -m rail_grinder_index.cli demo

# 运行脏输入与不可写路径降级演示
PYTHONPATH=src python3 -m rail_grinder_index.cli degraded

# 检索可上道天窗档期
PYTHONPATH=src python3 -m rail_grinder_index.cli search --line "京沪高铁" --km-start 10 --km-end 60 --rail-profile 60kg --stone-count 48 --tags curve_r5500 turnout_18

# 切换或回滚天窗世代
PYTHONPATH=src python3 -m rail_grinder_index.cli epoch --action switch --target-gen gen-20261207-01 --expected-version 1

# 运行离线检索评测
PYTHONPATH=src python3 -m rail_grinder_index.cli eval --eval-file sample_data/corridor_eval_queries.json

# 撤排后为当班打磨车裁定补位单（请求体示例见 sample_data/backfill_dispatch_request.json）
PYTHONPATH=src python3 -m rail_grinder_index.cli backfill --request-file sample_data/backfill_dispatch_request.json
```

### 3. 启动 HTTP API 服务（端口 8000 / Compose 映射 20007）

```bash
PYTHONPATH=src python3 -m rail_grinder_index.server --host 0.0.0.0 --port 8000
```

核心路由清单（可通过 `GET /routes` 查询）：

- `GET /healthz`：服务健康检查与当前生效世代状态
- `GET /routes`：全部 JSON API 路由清单
- `POST /api/deltas/ingest`：增量天窗流摄取与别名折叠
- `POST /api/corridor/search`：多路召回与批不变性评分检索
- `POST /api/catenary/revoke`：接触网停电变更半开窗撤排
- `POST /api/catenary/restore`：接触网撤排状态回滚恢复
- `POST /api/backfill/plan`：撤排后补位派车裁定（换版改期安全、重试幂等、作业量最优）
- `POST /api/generation/switch`：SQLite WAL 乐观锁世代切换
- `POST /api/generation/rollback`：世代回滚与下游缓存失效广播
- `GET /api/audit/trail`：读取 SHA-256 哈希链审计流水
- `POST /api/audit/export`：原子导出审计 JSON（含阻塞路径降级保护）
- `POST /api/eval/run`：运行离线 IR 评测并输出分桶指标

### 4. 容器运行

```bash
docker compose up --build
```
