# 换电站引导推荐特征服务契约规范（SPEC）

## 1. 系统边界与模块依赖 DAG

系统采用严格无环有向图（DAG）分层组织，跨模块依赖仅允许经由各子包公开门面（`__init__.py`、`contracts.py`、`service.py`），禁止穿透访问兄弟子包内部算法实现文件：

```text
core.swap_wal_db (SQLite WAL + 原子 JSON 落盘)
  └── station_schema_evolver (M2: 算子世代 CAS 演进与旧版字段无损桥接)
        ├── leakage_time_fence (M3: 点时序未来事件栅栏与空桶保护)
        │     └── swap_event_window (M1: 半开窗口聚合与单条/拼批不变性)
        │           └── battery_norm_encoder (M4: Welford 零方差防除零与 OOD 拒识)
        │                 └── zone_baseline_backup (M5: 四级片区历史基线冷启兜底)
        ├── edge_cache_validator (M6: 世代+超参摘要缓存门控与脏缓存失效)
        └── swap_feature_journal (M7: 血缘审计台账、原子导出与零泄漏对账)
```

## 2. 规范特征字段与旧版桥接映射

### 2.1 规范特征向量（Canonical Metrics）

| 字段名 | 物理含义 | 单位 | 合法物理边界 |
| --- | --- | --- | --- |
| `full_charged_bays` | 当前可用满电电池仓位数 | 个 | `[0.0, 48.0]` |
| `queue_length` | 站内实时排队待换电车辆数 | 辆 | `[0.0, 120.0]` |
| `queue_wait_sec` | 预计/观测排队等待时长 | 秒 | `[0.0, 7200.0]` |
| `swap_cycle_sec` | 单次换电作业周期时长 | 秒 | `[60.0, 1800.0]` |
| `pack_soh_ratio` | 仓内电池包平均健康度 | 比例 | `[0.50, 1.00]` |
| `grid_load_kw` | 换电站当前电网负载功率 | kW | `[0.0, 2500.0]` |

### 2.2 旧版遥测无损桥接（v1/v2 → Canonical）

- `available_packs` / `ready_batteries` / `charged_slots` → `full_charged_bays` (`* 1.0`)
- `waiting_cars` → `queue_length` (`* 1.0`)
- `avg_wait_min` → `queue_wait_sec` (`* 60.0`)；`queue_wait_ms` → `queue_wait_sec` (`* 0.001`)
- `swap_duration_ms` → `swap_cycle_sec` (`* 0.001`)
- `battery_health_pct` → `pack_soh_ratio` (`* 0.01`)
- `power_draw_w` → `grid_load_kw` (`* 0.001`)
- 所有未在规则表登记的扩展属性（如 `cabinet_firmware`、`ambient_temp_c`）完整保留在 `extra_attributes`，不得静默丢弃。

## 3. 时间窗与点时序因果约束

1. **半开窗口**：对请求时刻 `request_ts` 与窗口时长 `window_sec`，聚合区间严格为 `[request_ts - window_sec, request_ts)`，即 `window_start <= event_ts < request_ts`。
2. **未来事件阻断**：任何 `event_ts >= request_ts` 或 `label_available_ts > request_ts` 的事件必须被 `leakage_time_fence` 拦截并记入 `LeakageViolation`，严禁进入窗口聚合与排序打分。
3. **单条/拼批不变性**：单站聚合只读取本站通过点时序栅栏的规范事件列表，按 `(event_ts, event_id)` 确定性排序，禁止在聚合阶段引入跨站统计量或可变全局状态。

## 4. 四级冷启与离线兜底策略

当站点命中 `new_station_cold_start`、`station_offline`、`empty_time_bucket`、`ood_telemetry_rejected` 或 `stale_heartbeat` 任一条件时，按以下顺序回退并施加置信度衰减：

| 层级 | 标识 | 来源 | 默认置信度 |
| --- | --- | --- | --- |
| L0 | `L0_REALTIME` | 站点实时有效窗口特征 | `1.00` |
| L1 | `L1_STATION_RECENT` | 非新站自身最近健康历史快照 | `0.85` |
| L2 | `L2_ZONE_TIMESLOT` | 同城市片区 + 同小时段（含 ±1h 邻近）+ 工作日/周末基线 | `0.72` |
| L3 | `L3_ZONE_ALLDAY` | 同城市片区全天历史均值基线 | `0.55` |
| L4 | `L4_CITY_CONSERVATIVE` | 全市保守默认换电特征基线 | `0.35` |

### 4.1 兜底归一化尺度一致性（强制）

- L1–L4 兜底基线指标**禁止**使用写死的城市中心/尺度独立归一化；必须先经与 L0 实时站完全相同的 Welford `(mean, std)` 尺度映射、零方差保护（有限 `0.0`）与同一 `z_clamp_range` 裁剪，再进入引导排序。
- 归一化尺度由 `battery_norm_encoder` 拟合的实时参考分布导出为 `FallbackNormReference`，在构建入口（`SwapFeaturePipeline.build_feature_batch`）注入 `zone_baseline_backup`；兜底站与活站指标值相同时，归一化特征向量必须逐位一致。
- 每个解析结果以 `norm_scale_tag` 审计实际使用的尺度：在线路径为 `realtime_welford`；仅当调用方未提供参考分布时才回退到显式标记的 `legacy_city_heuristic` 兜底，该状态会被血缘对账 `fallback_scale_alignment` 检查拦截。
- 兜底就绪分与实时站共用同一 readiness logit 公式，最终 `recommendation_score = readiness × 层级置信度`，保证跨层级排位可比。

### 4.2 L1 自身历史快照资格闸门

过旧或越界的历史健康值不得充当一级兜底，命中任一条件即跳过 L1 并级联 L2 起，同时在 `fallback_reasons` 登记原因：

- `recent_snapshot_stale`：快照时间距决策时刻超过 `recent_snapshot_max_age_sec`（默认 259200 秒/72 小时）；
- `recent_snapshot_age_unknown`：快照时间戳与心跳均缺失，时效无法证明；
- `recent_snapshot_metrics_out_of_bounds`：任一指标非有限值或违反 SPEC 2.1 物理边界；
- 新投运站（`is_new_station`）天然不具备可信自身历史，一律不进入 L1。

### 4.3 置信折价次序校验（构建入口强制）

- 置信度必须沿 `L0 > L1 > L2 > L3 > L4` **严格递减**，且每层取值在 `(0.0, 1.0]`。
- `zone_fallback.confidence_by_tier` 覆盖配置必须包含全部五个层级；次序破坏、等值相邻、缺级或越界时，`FallbackPolicyConfig.from_policy` 抛出 `FallbackPolicyError`，管线/CLI/HTTP 构建入口直接拒绝，不产出排序结果。

## 5. SQLite WAL 持久化表结构与 HTTP 契约

### 5.1 WAL 数据表

- `schema_active_state`：单例行（`singleton_id = 1`），通过 `WHERE singleton_id = 1 AND generation = ?` 执行 CAS 乐观锁更新。
- `schema_generation_history`：全量算子世代演进审计历史。
- `edge_feature_cache`：主键为绑定 `(station_id, window_start, window_end, schema_generation, param_digest, policy_hash)` 的复合摘要键，状态为 `ACTIVE` / `INVALIDATED` / `EXPIRED`。
- `feature_lineage_journal`：记录每批次对账结果（零泄漏检查、世代一致检查、缓存一致检查、有限值检查）、`payload_digest` 及原子导出文件路径。

### 5.2 HTTP 诊断与服务接口

- `GET /healthz`：返回服务状态、SQLite WAL 模式、当前算子世代与缓存计数。
- `GET /routes`：列出所有已注册路由。
- `GET /api/schema`：查看当前活跃算子世代及演进历史。
- `POST /api/schema/evolve`：携带 `expected_generation` 执行 CAS 演进（冲突返回 HTTP `409 Conflict`），成功后自动清理旧世代缓存。
- `POST /api/features/build`：执行点时序栅栏、窗口聚合、Welford 编码、多级片区兜底、缓存门控与血缘落盘。
- `POST /api/cache/sweep`：按当前活跃世代扫描并失效滞后或过期缓存条目。
- `GET /api/journal/recent`：查询近期已对账的特征批血缘台账。
