# rail_grinder_index 数据契约与数值规格说明书

## 1. 核心数据契约

### 1.1 打磨车天窗档期记录 (`SkylightSlotRecord`)

| 字段 | 类型 | 约束与单位 | 说明 |
|---|---|---|---|
| `slot_id` | `str` | 非空唯一主键 | 天窗档期编号，如 `SL-JH-001` |
| `sequence_no` | `int` | `>= 1` | 增量流幂等序列号，同号重复摄取跳过 |
| `line_code` | `str` | 折叠后规范线路编码 | 经并查集折叠（如 `京沪高铁`/`G101-LINE` -> `G101-LINE` 或字典序最小代表元） |
| `start_station` / `end_station` | `str` | 折叠后规范站码 | 起讫站编码（如 `BJN`） |
| `km_start` / `km_end` | `float` | `min_km <= km_start < km_end <= max_km` | 区间公里标（km），禁止反转、NaN/Inf 或越界 |
| `rail_profile` | `str` | 仅限 `"60kg"` / `"75kg"` | 钢轨单重型谱 |
| `stone_count` | `int` | 仅限 `24` / `48` / `96` | 打磨车砂轮磨石数量 |
| `in_tunnel` | `bool` | 布尔值 | 是否位于隧道区段 |
| `grind_passes` | `int` | `1 <= grind_passes <= max_grind_passes` | 计划打磨遍数 |
| `window_start_utc` / `window_end_utc` | `str` | ISO-8601 UTC 字符串，严格满足 `start < end` | 半开维护天窗 `[window_start_utc, window_end_utc)` |
| `curve_turnout_tags` | `tuple[str, ...]` | 非空或空元组 | 曲线半径、道岔号、波磨/剥离特征词 |
| `base_priority` | `float` | `[0.0, 1.0]` 有限值 | 调度基础优先级 |
| `exposure_position` | `int` | `>= 1` | 历史曝光位置序号（用于 IPS 纠偏） |

### 1.2 接触网半开区间语义

设天窗时间窗为 $W = [t_s, t_e)$，停电撤排时间窗为 $O = [o_s, o_e)$（均归一化为 UTC 秒级时间戳）：

$$\text{overlaps}(W, O) \iff (t_s < o_e) \land (o_s < t_e)$$

相邻天窗如 `[2026-12-07T00:00:00Z, 2026-12-07T02:00:00Z)` 与 `[2026-12-07T02:00:00Z, 2026-12-07T04:00:00Z)` 在端点 `02:00:00Z` 处满足 $t_e = o_s$，严格判定为不相交。

## 2. 多路召回与批不变性评分公式

### 2.1 RRF 秩融合与 IPS 位置纠偏

对同一候选天窗 $d$，分别获取：
- 倒排里程与轨型磨石匹配秩 $r_{\text{inv}}(d) \in \{1, 2, \dots\}$
- 曲线/道岔稀疏标签余弦相似度秩 $r_{\text{sparse}}(d) \in \{1, 2, \dots\}$

融合基础分与 IPS 纠偏权重：

$$\text{RRF}(d) = \frac{w_{\text{inv}}}{k_{\text{rrf}} + r_{\text{inv}}(d)} + \frac{w_{\text{sparse}}}{k_{\text{rrf}} + r_{\text{sparse}}(d)}$$

$$\text{IPS}(d) = \left(\text{pos}(d)\right)^{\gamma}, \quad \text{FusedScore}(d) = \text{RRF}(d) \cdot \min\left(2.5, \text{IPS}(d)\right)$$

由于 RRF 仅使用两路排序名次，对任意一路原始分数乘以正尺度因子（如 `1000.0` 或 `0.001`）均不改变最终融合排序。

### 2.2 平移 LogSumExp / Softmax 与自由能 OOD 拒识

给定单个查询的有效候选（已剔除 `is_pad=True` 槽位）Logits 向量 $\mathbf{z} = (z_1, \dots, z_m)$ 及温度 $T > 0$：

$$m^* = \max_{1 \le i \le m} z_i, \quad \text{LogSumExp}(\mathbf{z}) = m^* + \ln \sum_{i=1}^{m} \exp(z_i - m^*)$$

$$p_i = \frac{\exp\left((z_i - m^*)/T\right)}{\sum_{j=1}^{m} \exp\left((z_j - m^*)/T\right)}, \quad E(\mathbf{z}) = -T \cdot \left(\frac{m^*}{T} + \ln \sum_{i=1}^{m} \exp\left(\frac{z_i - m^*}{T}\right)\right)$$

- **数值容限**：在 $z_i \in [-500.0, +500.0]$ 条件下，相对 50 位精度 `decimal.Decimal` 参考实现的最大绝对误差 `< 1e-6`。
- **批不变性容限**：混合长度动态补齐至 `batch=8` 与逐条 `batch=1` 推理的非填充位置输出最大绝对误差 `< 1e-9`。
- **OOD 拒识**：当 $E(\mathbf{z}) > \tau_{\text{energy}}$ 或查询区间/轨型超出策略边界时，输出状态码 `OOD_CORRIDOR_REJECTED`。

## 3. 世代锁、缓存失效键与离线评测原因码

### 3.1 SQLite WAL 乐观锁与缓存指纹

- 世代切换/回滚必须在 `BEGIN IMMEDIATE` 事务中执行：`UPDATE corridor_gen_lock SET active_gen_id = ?, gen_version = gen_version + 1, config_digest = ?, ... WHERE lock_slot = 1 AND gen_version = ?`。
- `config_hash` 由 `SHA-256(policy_json + active_gen_id + gen_version + tombstone_digest)` 生成；任一变动均触发 `km_corridor_inv_idx`、`skylight_slot_retriever`、`track_audit_store` 三路缓存失效。

### 3.2 标准状态与拒绝原因码

| 状态 / 原因码 | 归属模块 | 触发条件 |
|---|---|---|
| `INVALID_KM_SPAN` | `grinder_delta_ingestor` | `km_start >= km_end` 或包含 `NaN`/`Inf` |
| `OUT_OF_CORRIDOR` | `grinder_delta_ingestor` | 公里标超出策略允许区段 `[min_km, max_km]` |
| `INVALID_GRIND_PASS` | `grinder_delta_ingestor` | 打磨遍数 `<= 0` 或超过 `max_grind_passes` |
| `INVALID_RAIL_PROFILE` | `grinder_delta_ingestor` | 轨型非 `60kg`/`75kg` 或磨石数非法 |
| `INVALID_UTC_WINDOW` | `grinder_delta_ingestor` | 时间窗格式非法或 `start >= end` |
| `DUPLICATE_SEQUENCE_NO` | `grinder_delta_ingestor` | 同序列号增量重复到达（幂等跳过） |
| `STALE_GEN_VERSION_CONFLICT` | `grinder_gen_controller` | 乐观锁期望版本号低于当前已提交版本 |
| `OOD_CORRIDOR_REJECTED` | `pass_yield_ranker` | 自由能超过阈值或未知分布外特征组合 |
| `EMPTY_RELEVANT_SET` | `grinder_eval_harness` | 评测查询相关天窗集合为空 |
| `EMPTY_PREDICTIONS` | `grinder_eval_harness` | 评测查询预测天窗列表为空 |
| `ALL_NEGATIVE_BUCKET` | `grinder_eval_harness` | 预测列表与相关集交集为空（全负命中） |
| `DEGRADED_UNWRITABLE_PATH` | `corridor_wal_db` / `track_audit_store` | SQLite 或审计导出父路径不可写，已降级至内存模式 |
| `IDEMPOTENT_REPLAY` | `backfill_dispatch_planner` | 同一 `request_id` 或同一停电令的补位请求重试，回放已提交补位单且不新增生效单据 |
| `NO_FILLABLE_SLOT` | `backfill_dispatch_planner` | 剔除撤排/越班/不匹配窗后，当晚班次不存在任何可排入的天窗 |
| `RESCHEDULE_NOT_FOUND` | `backfill_dispatch_planner` | 换版改期指向的天窗在最新档期快照中已不存在，禁止按旧窗派车 |
| `VERSION_WINDOW_RESCHEDULED` | `backfill_dispatch_planner` | 天窗随档期换版迁移到新半开窗，仅新窗具备派车资格 |
| `WEIGHTED_INTERVAL_WORKLOAD_OPTIMAL` | `backfill_dispatch_planner` | 加权区间调度选中的最大总打磨遍数无冲突补位组合 |
| `LOWER_WORKLOAD_ALTERNATIVE` | `backfill_dispatch_planner` | 候选天窗未进入最大作业量组合而被舍弃 |

## 4. 补位派车裁定规格（`backfill_dispatch_planner`）

### 4.1 输入契约 `BackfillRequest`

| 字段 | 类型 | 约束 | 说明 |
|---|---|---|---|
| `request_id` | `str` | 非空，幂等键 | 同一键的重复调用只回放已提交补位单 |
| `outage_order_id` | `str` | 非空 | 触发补位的接触网停电令号；同令号跨 `request_id` 重试同样幂等 |
| `shift_start_utc` / `shift_end_utc` | `str` | 合法半开 UTC 窗，`start < end` | 当晚打磨车可作业班次边界 |
| `required_rail_profile` | `str` | 可空，限 `60kg`/`75kg` | 补位候选轨型过滤 |
| `required_stone_count` | `int` | 可空，限 `24`/`48`/`96` | 补位候选磨石数过滤 |
| `crew_arrangements` | `list` | 元素含 `slot_id`、`confirmed`、`crew_team` | 已与工班确认的安排；仅 `confirmed=true` 强制保留 |
| `reschedules` | `list` | 元素含 `slot_id` 与新半开窗 | 档期换版产生的天窗改期记录 |

### 4.2 裁定流程（按序执行）

1. **幂等闸门**：命中 `request_id` 或同 `outage_order_id` 的已提交计划时，原样回放并置 `idempotent_replay=true`，不写审计、不新增生效单据。
2. **换版叠加**：以最新档期快照为唯一事实源应用 `reschedules`；改期天窗以新窗参与后续全部判定，快照中不存在的改期目标记入 `blocked_reschedule_slot_ids`（原因码 `RESCHEDULE_NOT_FOUND`）。
3. **确认安排裁定**：逐项检查工班确认安排，命中活墓碑（改期项用新窗重新做半开重叠判定）、超出班次边界或与已保留安排冲突者，进入 `displaced_slot_ids` 与 `re_prepare_slot_ids`；未变者进入 `retained_slot_ids` 并锁定其占用区间。
4. **补位候选池**：排除已保留/已 displaced/已阻断项，再剔除全部当前撤排窗、越班窗与轨型磨石不匹配窗，以及与保留安排半开重叠的窗。
5. **加权区间调度**：候选窗按结束时刻排序，以 `grind_passes` 为权重做带前驱的动态规划，求得总打磨遍数最大的两两不相交组合；同权按平均 `base_priority`、入选数量、`slot_id` 字典序确定性破并。
6. **班次拼装**：保留安排与补位窗按开始时刻排序编号输出 `planned_entries`，并计算 `plan_digest = SHA-256(规范化计划体)[:20]`。

### 4.3 不变式

- 任一 `planned_entries[i]` 均满足 `shift_start <= window_start < window_end <= shift_end`，且对 `i < j` 有 `window_end_i <= window_start_j`。
- 同一 `outage_order_id` 下 `effective_order_count` 不随重试次数增长。
- `re_prepare_slot_ids ⊆ displaced_slot_ids`，且未变化的确认安排不会出现在两者中。
