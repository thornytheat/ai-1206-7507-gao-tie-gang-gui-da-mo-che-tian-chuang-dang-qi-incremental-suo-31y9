# 高铁钢轨打磨车天窗档期增量索引与封锁撤排回滚系统设计文档

## 1. 项目定位与核心目标

- **应用领域**：AI/ML - 搜索与推荐（高速铁路工务打磨天窗档期增量索引、多路检索与批不变性排序）
- **工程定位**：基于 Python 3.11 纯标准库与 SQLite WAL 事务锁构建天窗增量索引引擎，支持接触网停电变更半开时间窗撤排回滚、多信号 RRF 召回与世代原子切换。
- **目标场景**：工务段调度员在夜间天窗排班前，动态摄取打磨车区段天窗增量流、应对牵引供电临时停电变更，并检索零冲突可上道天窗世代视图。

## 2. 系统模块划分与调用入口

| 子系统模块 | 核心职责 | 对外入口 | 核心实现 | 测试套件 |
|---|---|---|---|---|
| `grinder_delta_ingestor` | 增量摄取、并查集别名折叠与异常拦截 | `POST /api/deltas/ingest` / `CLI demo` | `src/rail_grinder_index/grinder_delta_ingestor/service.py` | `tests/test_grinder_delta_ingestor.py` |
| `km_corridor_inv_idx` | 轨型/磨石/隧道倒排段索引与原子合并 | `KmCorridorIndexService.search_segments` | `src/rail_grinder_index/km_corridor_inv_idx/service.py` | `tests/test_km_corridor_inv_idx.py` |
| `catenary_revoker` | 接触网半开时间窗撤排墓碑与回滚恢复 | `POST /api/catenary/revoke` / `/restore` | `src/rail_grinder_index/catenary_revoker/service.py` | `tests/test_catenary_revoker.py` |
| `backfill_dispatch_planner` | 撤排后当班打磨车补位派车裁定（换版改期、幂等重试、加权区间调度、工班备工） | `POST /api/backfill/plan` / `CLI backfill` | `src/rail_grinder_index/backfill_dispatch_planner/service.py` | `tests/test_backfill_dispatch_planner.py` |
| `skylight_slot_retriever` | 倒排与稀疏曲线道岔特征 RRF+IPS 多路召回 | `POST /api/corridor/search` / `CLI search` | `src/rail_grinder_index/skylight_slot_retriever/service.py` | `tests/test_skylight_slot_retriever.py` |
| `pass_yield_ranker` | 批不变性候选评分、平移 Softmax 与 OOD 拒识 | `PassYieldRankerService.score_batch` | `src/rail_grinder_index/pass_yield_ranker/service.py` | `tests/test_pass_yield_ranker.py` |
| `grinder_gen_controller` | WAL 乐观锁世代切换、回滚与缓存失效广播 | `POST /api/generation/switch` / `CLI epoch` | `src/rail_grinder_index/grinder_gen_controller/service.py` | `tests/test_grinder_gen_controller.py` |
| `track_audit_store` | SHA-256 哈希链审计与原子 `fsync+replace` 导出 | `GET /api/audit/trail` / `POST /api/audit/export` | `src/rail_grinder_index/track_audit_store/service.py` | `tests/test_track_audit_store.py` |
| `grinder_eval_harness` | 离线 MRR/NDCG@k/Recall@k 及空集安全分桶 | `POST /api/eval/run` / `CLI eval` | `src/rail_grinder_index/grinder_eval_harness/service.py` | `tests/test_grinder_eval_harness.py` |

## 3. 关键边界条件与防错设计

| 边界场景 | 潜在风险 | 本项目设计策略 | 代码实现 | 验证测试 |
|---|---|---|---|---|
| 线路与站名别名对乱序到达 | 先到先得合并导致同一线路或车站映射成不同规范名 | 并查集连通分量折叠配合全局字典序最小代表元选择规则，彻底消除输入顺序依赖 | `src/rail_grinder_index/grinder_delta_ingestor/service.py` | `tests/test_grinder_delta_ingestor.py` |
| 接触网停电窗与前后相邻天窗首尾相接 | 闭区间判定误伤零点相邻档期 | 统一归一 UTC 并采用半开区间 `[start, end)` 重叠条件 `a_start < b_end and b_start < a_end` | `src/rail_grinder_index/catenary_revoker/service.py` | `tests/test_catenary_revoker.py` |
| 并发世代切换与撤排回滚携带过期版本号 | 后到陈旧提交无条件覆盖已生效世代 | SQLite WAL `BEGIN IMMEDIATE` 事务内校验 `gen_version = ?` 乐观锁，失配即拒绝 | `src/rail_grinder_index/corridor_wal_db.py` | `tests/test_grinder_gen_controller.py` |
| 极端打磨适配度 Logits 达 `±500` | 直接计算 `exp` 产生上溢 `inf` 或全零下溢 `NaN` | 减去样本内最大 Logit 实现平移 LogSumExp/Softmax，并与 50 位 `Decimal` 基线对账 | `src/rail_grinder_index/pass_yield_ranker/service.py` | `tests/test_pass_yield_ranker.py` |
| 多路召回原始分数量纲悬殊 | 原始分直接线性加和使高量纲信号完全支配排序 | 采用 RRF 纯秩融合结合 IPS 位置偏置修正，保证千倍缩放下排序恒定 | `src/rail_grinder_index/skylight_slot_retriever/service.py` | `tests/test_skylight_slot_retriever.py` |
| 混长短候选批动态补齐推理 | 跨请求统计或填充位污染真实候选得分 | `score_batch` 按请求逐条剔除 `is_pad` 占位后独立归约，确保 `batch=1` 与 `batch=8` 一致 | `src/rail_grinder_index/pass_yield_ranker/service.py` | `tests/test_pass_yield_ranker.py` |
| 世代切换或策略更改后缓存陈旧命中 | 旧缓存继续返回已失效天窗或旧策略评分 | `config_hash` 绑定全链路缓存键，切换后向三路下游同步广播失效并校验阶段 DAG 无环 | `src/rail_grinder_index/grinder_gen_controller/service.py` | `tests/test_grinder_gen_controller.py` |
| 离线评测含空相关集/空预测/全负例查询 | 直接除法引发零除异常或负例准确度虚高 | 显式划分 `EMPTY_RELEVANT_SET`、`EMPTY_PREDICTIONS`、`ALL_NEGATIVE_BUCKET` 状态桶统计 | `src/rail_grinder_index/grinder_eval_harness/service.py` | `tests/test_grinder_eval_harness.py` |
| 数据库或导出目标父路径被普通文件阻塞 | 抛出未捕获文件异常导致调度服务中断 | 探测不可写路径后切换内存 SQLite/内存 JSON 导出并返回显式降级状态码 | `src/rail_grinder_index/track_audit_store/service.py` | `tests/test_track_audit_store.py` |
| 档期换版与补位并发，天窗已改期 | 补位单仍按旧时间派车，车组扑空停电区间 | 补位裁定只以最新档期快照为事实源，先叠加换版窗口再做任何派车判定；改期天窗用新窗与停电令重新做半开区间重叠校验，新窗不存在则记 `RESCHEDULE_NOT_FOUND` 阻断 | `src/rail_grinder_index/backfill_dispatch_planner/service.py` | `tests/test_backfill_dispatch_planner.py` |
| 同一停电令补位请求超时重试 | 重试产生第二张生效补位单，重复派车 | 以 `request_id` 为幂等键、以停电令号为兜底索引，重复请求回放已提交计划并返回 `IDEMPOTENT_REPLAY`，不新增审计流水与生效单据 | `src/rail_grinder_index/backfill_dispatch_planner/service.py` | `tests/test_backfill_dispatch_planner.py` |
| 高分天窗被撤排后仍占据调度位 | 挡住原本能补进班次的中低分天窗 | 加权区间调度前先按活墓碑剔除全部撤排窗，再在剩余无冲突候选上最大化总打磨遍数，撤排高分窗不参与选择故无法阻塞补位 | `src/rail_grinder_index/backfill_dispatch_planner/service.py` | `tests/test_backfill_dispatch_planner.py` |
| 工班已确认安排在撤排/改期后失效 | 全部重新备工浪费产能，或全部保留导致车组错过补足作业量的天窗 | 仅对真正失效（撤排、越班、冲突、消失）的确认安排标记重新备工；未变安排零扰动保留，释放出的运力按最大作业量组合回填 | `src/rail_grinder_index/backfill_dispatch_planner/service.py` | `tests/test_backfill_dispatch_planner.py` |

## 4. 核心一致性与工程不变式

- **依赖方向与单向拓扑**：8 个子包间仅通过 `contracts.py`、`service.py` 与 `__init__.py` 衔接，严格保持有向无环图（DAG），不存在逆向引用或穿透导入私有实现。
- **天窗不重不漏守恒**：接触网半开区间 `[start, end)` 撤排仅命中严格相交天窗，相邻档期集合与被撤排集合构成互斥划分；回滚后生效集合与撤排前快照完全一致。
- **批不变性与数值容限**：在任意 `is_pad` 补齐长度下，`batch=1` 与 `batch=8` 输出概率和自由能逐项最大偏差 `< 1e-9`；`±500` 极端对数分与 50 位 `Decimal` 参考值最大误差 `< 1e-6`。
- **哈希链防篡改与原子导出**：审计流水每条记录的 `entry_sha256` 绑定前驱 `prev_sha256`、`gen_id` 与 `config_digest`；导出文件通过临时文件写入、`os.fsync` 落盘后 `os.replace` 原子替换。
- **补位派车可执行性**：补位单内所有班次窗口完全包含于当晚班次半开区间 `[shift_start, shift_end]`，且任意两窗满足半开不相交（首尾相接允许）；同一停电令在任意重试次数下至多对应一张生效补位单；改期天窗只按新版窗口派车。
- **备工最小扰动与作业量最大化**：裁定结果中 `re_prepare_slot_ids` 仅包含状态实际发生变化的工班确认安排，未变安排全部保留；补位候选在该约束下由加权区间调度求得总打磨遍数最大的无冲突组合。

## 5. 当前范围与运行边界

- 纯 Python 3.11 标准库离线自足运行，不依赖第三方包、外网权重或硬件设备驱动。
- 已知非目标范围：不包含现场打磨车车载 PLC 液压磨头实时控制协议、铁路行车信号联锁硬件接口及接触网 GIS 三维空间建模。
