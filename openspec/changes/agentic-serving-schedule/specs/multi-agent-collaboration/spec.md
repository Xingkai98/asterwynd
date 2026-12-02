# multi-agent-collaboration 规格 delta：workflow 结构优先级与 serving deadline

## ADDED Requirements

### Requirement: Workflow 结构优先级与 slack proxy 推导

workflow 调度器 SHALL 从 `ExecutionPlan` 的数据边计算 hop-count 结构优先级，用于给节点请求派生 serving priority：`upstream_depth` 为从**无数据入边的节点**（route 目标节点也按新数据子图的根处理）到该节点的最长数据边跳数，`downstream_hops` 为节点到任一 terminal 的最长数据边跳数，`slack_proxy = critical_len - (upstream_depth + downstream_hops)`，其中 `critical_len` 为全图 `upstream_depth + downstream_hops` 的最大值。route 控制边 SHALL NOT 计入数据路径；含 route 的环图 SHALL 用迭代次数不超过节点数加一的有界固定点求解，SHALL NOT 发散。节点 priority SHALL 为 `base_priority + (critical_bonus if slack_proxy == 0 else 0) + min(upstream_depth, depth_cap)`，并钳到 `[0, 9]`。系统 SHALL NOT 使用历史时长预测 critical path/slack，SHALL NOT 把 `critical_path_s` 墙钟观测当作图关键路径，SHALL NOT 复用 `WorkflowNode.deadline_s` 作为调度 deadline。

#### Scenario: 钻石图的结构优先级

- **GIVEN** workflow `planner -> {A, B} -> collect`，serving 已启用且使用默认 `critical_bonus=3` / `depth_cap=6`
- **WHEN** 计算各节点优先级
- **THEN** `A` 与 `B` SHALL 得到相同 priority
- **AND** `collect` 的 priority SHALL 高于 `A`/`B`
- **AND** 计算 SHALL NOT 依赖任何历史耗时数据

#### Scenario: 非关键路径分支优先级更低

- **GIVEN** workflow `planner -> A -> A1 -> collect` 与 `planner -> B -> collect`，其中 `A` 分支更长
- **WHEN** 计算各节点优先级
- **THEN** `B`（`slack_proxy > 0`）的 priority SHALL 低于关键路径上的 `A`/`A1`/`collect`
- **AND** 关键路径节点的相对顺序 SHALL 由 `upstream_depth` 决定

#### Scenario: route 目标节点是新数据子图的根

- **GIVEN** workflow `entry -> A -> route -> B -> collect`，`B` 只有 route 控制入边、没有数据入边
- **WHEN** 计算 `upstream_depth`
- **THEN** `B` 的基准 SHALL 为无数据入边节点（`upstream_depth` 从该数据子图重新起算）
- **AND** `B` SHALL NOT 因缺少数据入边而被错误地按全局 entry 低估

#### Scenario: route 环图有界

- **GIVEN** 一个包含 route 控制边回环的合法 workflow
- **WHEN** 计算 `upstream_depth` / `downstream_hops`
- **THEN** 求解 SHALL 在不超过节点数加一的迭代内结束
- **AND** 结果 SHALL 为有限值，SHALL NOT 因环发散
- **AND** route 控制边 SHALL NOT 被计入数据路径

### Requirement: Workflow 级 serving deadline

系统 SHALL 支持可选的 workflow 级 `subagents.workflow.serving.workflow_deadline_s`。启用且配置了正值时，调度器 SHALL 在 workflow `run()` 启动时用 monotonic 时钟记录起点，并为每个节点请求在**发送时刻**计算相对 TTL：`ttl_ms = max(1, ceil((workflow_start + workflow_deadline_s - now_monotonic) * 1000))`；剩余时间 <= 0 时 SHALL 发送 1 ms **近似表达已过期**（canonical wire 没有 expired 标志；引擎在 1 ms 内调度时可能仍按普通 deadline 处理），SHALL NOT 发送 0（0 的 wire 语义是「无 deadline」）。系统 SHALL NOT 因 deadline 过期而取消节点、拒绝请求或改变 workflow 的完成/失败语义；deadline 仅作为 serving metadata 发送，且 header 是否发射仍由 A 的 `serving.emit_metadata_headers` 门控。

#### Scenario: 同一 workflow 的请求 TTL 递减

- **GIVEN** A 的 `serving.emit_metadata_headers=true`，C 的 serving 已启用，`workflow_deadline_s=10`，workflow 已运行 8.5 秒
- **WHEN** 节点发起一次 LLM 请求
- **THEN** `x-asterwynd-deadline-ms` SHALL 约为 1500（按发送时刻的 monotonic 剩余时间计算）
- **AND** 同一节点稍后再次请求时 TTL SHALL 更小
- **AND** 计算 SHALL 使用 monotonic 时钟，SHALL NOT 混用 wall clock

#### Scenario: deadline 耗尽仍继续执行

- **GIVEN** A 的 `serving.emit_metadata_headers=true`，C 的 serving 已启用，workflow deadline 已耗尽
- **WHEN** 节点发起 LLM 请求
- **THEN** `x-asterwynd-deadline-ms` SHALL 为 1（若 header 被 A 门控发射）
- **AND** 系统 SHALL 继续执行该节点，SHALL NOT 取消 run 或返回错误
- **AND** 系统 SHALL NOT 把 1 ms 描述为 wire 上的绝对「已过期」标志

#### Scenario: 未配置 deadline 不发送字段

- **GIVEN** `workflow_deadline_s=null`
- **WHEN** 节点发起 LLM 请求
- **THEN** 请求 SHALL NOT 携带 `x-asterwynd-deadline-ms`
- **AND** 请求 SHALL 仍可携带 priority/workflow/node 字段（若 A 门控与 C 派生均启用）

#### Scenario: 既有 deadline_s 语义不变

- **GIVEN** 一个声明了 `aggregate.deadline_s` 的 `best_effort` 节点
- **WHEN** serving 元数据启用
- **THEN** 该 `deadline_s` SHALL 仍只表示「到点取消仍在跑的臂」
- **AND** SHALL NOT 被复用为 `x-asterwynd-deadline-ms` 的来源
