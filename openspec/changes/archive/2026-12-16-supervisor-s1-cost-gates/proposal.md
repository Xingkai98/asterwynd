# Proposal: Supervisor S1 补闸——ledger ts、Web 记账与全局 USD 日预算

关联 issue：[#352](https://github.com/Xingkai98/asterwynd/issues/352)（S1 跟踪入口）；父路线：[#339](https://github.com/Xingkai98/asterwynd/issues/339)（Super-agent 改造 S0–S5 的 S1「补闸」部分；S0 已由 `supervisor-s0-seams` / issue #340 落地）。

## Change Type

- primary: feature
- secondary: []

## Why

Super-agent / Personal Agent 路线（#339）的 S0 补上了会话连续性与可回放 trace，但成本接缝仍有四个会直接漏钱/漏账的缺口（基线 `b6de3855`）：

1. **ledger entry 没有时间戳。** `CostLedger.record`（`agent/cost_tracker.py:162` 起）写入的 entry 没有 `ts` 字段，按日 rollup 与「今天已花多少」无从计算。
2. **Web 侧零记账。** `web/session.py` 构造 `AgentLoop` 时没有传 `cost_ledger`；`Agent.main` 只有 CLI 构造 `CostLedger`，Supervisor 恰好运行在 Web 侧，所有 Web 会话调用成本都不落账。
3. **没有全局美元日闸。** `SubAgentManager` 的单 run 预算与 workflow 四维预算都只作用于单个作用域；缺少跨 run / workflow 的全局 USD 日上限，也没有分派前预扣（reserve）语义。
4. **预算判定不在真正调用之前。** 现有 workflow 预算只在调度器派发节点前判定；`AgentLoop` 的预算检查位于调用后的记账路径（`agent/loop.py:1239` 的 `_record_llm_cost` 一带），没有在 `_call_llm` 之前拦截下一次真实 provider 调用。无 node/run 归因键的调用也未被统一汇总到可审计的 `unattributed` 桶。

本 change 只做 S1 的成本闸与记账接线，不碰 S2/S3 的 `Message.source`、Thread、Router、Trigger，也不改 72 任务 benchmark 契约。

## What Changes

1. **ledger `ts` 与按 UTC 日 rollup**
   - `CostLedger.record` 为每条 entry 写入 UTC ISO-8601 `ts`（可注入 `now_fn`/显式 `ts` 便于确定性测试），`flush`/`load` 保留既有 JSONL 语义；旧条目缺 `ts` 仍可 load/汇总 legacy 账单，但不计入按日 rollup。
   - 新增 `daily_cost_usd(day)`（按 UTC 日、cache-aware、未知模型按均值估算）、`daily_budget_snapshot(day)` 与 `entries_for_day`。
2. **`unattributed` 桶**
   - `bill()` 新增顶层 `unattributed` 桶（tokens/cost/estimated），汇总没有 `workflow_id` 且没有 `node_id` 的调用（根 loop / Web / CLI / 非 workflow 调用）；既有 `by_session`/`by_phase`/`by_tool` 与 workflow 四维归因维度保持兼容语义不变。
3. **全局 USD 日预算 + 分派前 reserve**
   - 新配置 `cost_budget.daily_usd`（默认 `0 = 不限`，作为回退开关）与 `cost_budget.reserve_usd_per_call`（默认 `0`），严格非负解析（拒绝负数/bool/字符串/null 段）。
   - `CostLedger` 提供 `reserve_daily_usd` / `release_daily_reservation` / `check_daily_budget` / `available_usd` / `reserved_usd`；预扣判定 `used + reserved + requested > limit` 或已无余额时抛 `DailyBudgetExceeded`，异常携带结构化 `day/used_usd/reserved_usd/requested_usd/limit_usd/label/reason/message`。
   - 所有预扣在 `finally` 中释放；成功/异常/取消都不泄漏。
4. **预算 preflight 前移到 `_call_llm` 之前**
   - `AgentLoop` 每轮迭代在真正调用 provider 前执行 `_preflight_budget_before_llm`：先做 workflow 四维预算 preflight（超限抛 `WorkflowBudgetExceeded`），再按 prompt token 估算 + `reserve_usd_per_call` 预扣日预算；超限在 `_call_llm` 之前抛 `DailyBudgetExceeded`，不会到达 provider。
   - run 入口、Web session run 入口、`SubAgentManager` 准入、`WorkflowScheduler._dispatch` 在创建新任务/派发前做日预算检查；workflow 分派被拒时映射为 `status=budget_exceeded` + `budget.exceeded_dimension="daily_usd"` + 明确 `budget.reason`，不向父 agent 抛未捕获异常。
5. **Web 侧接入共享 `CostLedger`**
   - `SessionManager` 构造一个全局 `CostLedger`（读取 `cost_budget`），注入所有 `AgentLoop`、`SubAgentManager` 与群聊 `TeamService`/记忆 review；`AgentLoop.run` 结束按既有路径 flush。
   - Web 新 run 在日预算耗尽时返回 `error` 事件（`code="daily_usd_budget_exceeded"`、`reason` 结构化字典、可读 message）且不写入用户消息、不调用 LLM；run 内调用超限同样返回明确错误并产出 error trace。
   - CLI `_build_agent_core` 按配置构造 ledger；`DailyBudgetExceeded` 在 CLI 输出可读拒绝原因并返回 error 结果。
6. **兼容性**
   - 默认 `daily_usd=0`（不限）时不预扣、不改变任何既有路径；`$/resolved-task` 仍由 `benchmarks/report.py`/`benchmarks/statistics.py` 从 `TaskResult` token 字段计算，口径不变；benchmark smoke 与 JSONL 旧条目兼容。
   - 明确不做：`Message.source`、Thread/RoomLog 扩展、Router/Trigger/Watchdog、跨进程分布式锁/seq allocator（不在 S1 四项清单内）。

## Capabilities

### New Capabilities

- `cost-governance`: 成本可观测（entry `ts` / 按 UTC 日 rollup / `unattributed` 桶）与全局 USD 日预算治理（配置、分派前预扣、`_call_llm` 前 preflight、Web/CLI/Workflow 拒绝语义）。

### Modified Capabilities

无。

## Reference Implementation Research

- research_tier: full
- status: enabled
- reason: S1 涉及跨 run/workflow 的成本硬闸、并发下的分派前预扣与错误语义，属于非平凡架构级改造并执行 grill + 设计对抗闭环；需要参考既有 workflow/run 预算实现与业界成本治理常见模式（中心化账本 + 日/周期上限 + 调用前预检与预扣）。
- research questions:
  1. 成本上限应在哪一层记录与判定，才能同时覆盖 root loop、Web session、subagent 与 workflow，又不破坏已有 per-run / per-workflow 预算语义？
  2. 并发/多任务场景如何在调用前避免超卖：只用「调用后累计值」判定会漏掉在途调用，如何在分派前做 reserve 并在失败/取消时释放？
  3. 日预算的日期边界、未知模型计价、无归因调用的可审计性如何定义，才能与 `$/resolved-task` 等既有 benchmark 指标兼容？
  4. 既有代码与上述模式的差距是什么，哪些最小改动能在 S1 落地、哪些必须留给后续阶段？
- findings:
  1. **本仓现有账本与预算实现**：`CostLedger`（`agent/cost_tracker.py`）已有 legacy 三维账单与 workflow 四维归因，`record` 接收 `response.usage` 四档 cache 与归因键，但 entry 无时间戳、无日聚合、无预扣概念；`WorkflowBudget`（`agent/subagent/workflow_budget.py:46`）按 tokens/cost/runs/wall_time 累加，`reserve_runs` 只在 runs 维度做派发前预扣，token/cost 在 loop 调用后累加并由下一次调度派发前判定；`SubAgentManager`（`agent/subagent/manager.py:444`）共享同一 `cost_ledger`；`web/session.py` 构造 `AgentLoop`/`SubAgentManager` 未传 ledger；`main.py:299` 仅 CLI 构造 ledger。因此把日预算与预扣能力挂在共享 `CostLedger` 上、由 `AgentLoop` 在 `_call_llm` 前调用，是复用现有共享链路改动面最小的路径。
  2. **业界成本治理常见模式（公开产品文档口径）**：LLM 网关/可观测产品普遍采用中心化 usage ledger（按请求带时间戳与项目/会话/节点等归因维度）+ 周期（日/月）预算上限 + 调用前配额检查/预扣（reservation），并在超限时返回结构化错误码而非静默继续；对未知模型不能静默按 0 计价，常用价表均值估算并标记 `estimated`。Anthropic 管理 API 的 usage/cost report 与 Claude Code 的 OTel token metrics 都把 token/cost 与 session/agent 身份绑定，为按会话与按时间 rollup 提供依据。说明：本工作区无 `.dev/reference-repos.txt` 与 `.codegraph/`，以上结论来自本仓源码逐项核对与公开文档口径，未做本地参考仓库对比。
  3. **计价口径与指标兼容**：`benchmarks/statistics.py:229` 的 `cost_per_resolved` 与 `benchmarks/report.py:130` 的 `cost_per_resolved_summary` 都基于 `TaskResult` token 字段用 `compute_cost_cached` 计算 `$/resolved-task`，不读取 ledger 内部结构；因此日 rollup 采用同一 `compute_cost_cached` cache-aware 口径即可与 benchmark 成本口径一致，并把基准测试留在原有 `TaskResult` 契约上。
  4. **日期与旧数据边界**：既有 `CostLedger.load` 兼容旧 JSONL；旧记录没有 `ts`，无法归到具体 UTC 日。采用 UTC 日期（`ts` ISO-8601 带时区）作为唯一日界，旧条目保留在 legacy 账单但不计入按日 rollup；这样不会因本机时区或历史文件让预算判定漂移。
  5. **错误与拒绝语义**：Web 错误事件已有 `code` 字段（`queue_full`/`run_in_progress`），workflow envelope 已有 `budget` 块与 `budget_exceeded` 状态；新增 `DailyBudgetExceeded` 复用 `code="daily_usd_budget_exceeded"` 并映射到 Web error 与 workflow `budget.exceeded_dimension="daily_usd"`，保证调用方拿到明确原因。
- design impact:
  - **D1**：时间戳与日 rollup 放在 `CostLedger`，按 UTC 日、cache-aware 计价；旧条目缺 `ts` 兼容但不计入日汇总。
  - **D2**：日预算与 reserve/release 状态放在共享 `CostLedger`（`daily_usd_limit`/`reserve_usd_per_call`/`_reservations`），所有已有 ledger 共享链（root/subagent/workflow/web）自然共享同一全局上限。
  - **D3**：`unattributed` 作为 `bill()` 新增顶层桶，不改既有三维与四维归因语义。
  - **D4**：preflight 在 `AgentLoop` 的 `_call_llm` 调用点之前；run/Web/subagent/workflow 入口做准入检查；workflow 超限映射到既有 `budget_exceeded` envelope 并附 `reason`。
  - **D5**：默认 `0` = 不限，保持 72 任务 benchmark 与既有测试行为；benchmark `$/resolved-task` 计算路径不修改，只加兼容性回归。

## Impact Analysis

| 影响面 | 说明 |
|--------|------|
| `agent/cost_tracker.py` | `CostLedger` 增加 `ts`（UTC ISO-8601，支持 `ts=` 与 `now_fn`）、日 rollup（`daily_cost_usd`/`daily_budget_snapshot`/`entries_for_day`）、`unattributed` 桶、日预算预扣/释放/检查 API、`DailyBudgetExceeded`/`BudgetReservation`。 |
| `agent/config.py` | 新增 `CostBudgetConfig` 与顶层 `cost_budget` 解析（`daily_usd`/`reserve_usd_per_call`，非负严格校验，null 段/字段拒绝），默认全 0。 |
| `agent/loop.py` | `run()` 入口准入检查；每轮 `_call_llm` 前执行 workflow 预算 preflight + 日预算按 prompt 估算预扣，`finally` 释放；预算拒绝发生在 provider 调用前。 |
| `agent/subagent/manager.py` | `_check_admission` 前做日预算准入检查；新增 `check_workflow_budget_before_llm` 转发到当前 workflow 调度器；`_run_loop` 捕获 `DailyBudgetExceeded`/`WorkflowBudgetExceeded` 并记录明确 reason；共享 ledger 记账沿用既有路径。 |
| `agent/subagent/scheduler.py` | 新增 `preflight_llm_call_budget`；`_dispatch` 分派前检查日预算并在超限时置 stop_new、`budget.exceeded_dimension="daily_usd"`、记录 `budget.reason`/`diagnostics.daily_budget`；不改变既有四维预算语义。 |
| `web/session.py` / `web/team.py` / `web/server.py` | `SessionManager` 构造共享 `CostLedger`（读取 `cost_budget`）并注入所有会话的 `AgentLoop`/`SubAgentManager` 与群聊 `TeamService`；Web 新 run 准入检查失败返回 `error(code="daily_usd_budget_exceeded", reason=...)` 且不写入用户消息；`TeamService` 默认从 manager 继承 ledger。 |
| `agent/main.py` | CLI `_build_agent_core` 按 `cost_budget` 构造 ledger；CLI 遇到 `DailyBudgetExceeded` 输出明确拒绝原因并返回 error 结果。 |
| `asterwynd.example.yaml` / `docs/architecture.md` | 记录 `cost_budget` 示例配置与 S1 成本闸架构说明；不改 README（无 README 事实变更）。 |
| 测试 | 新增 `tests/agent/test_supervisor_s1_cost_gate.py`（ts/日 rollup/旧条目兼容/reserve/日界/unattributed/loop preflight 前移/释放/准入/workflow 拒绝）、`tests/web_tests/test_supervisor_s1_cost_gate.py`（共享 ledger、ts、unattributed、Web 预算拒绝/中途拦截）、`tests/benchmark/test_supervisor_s1_cost_compat.py`（`$/resolved-task` 兼容），`tests/agent/test_config.py` 追加配置解析回归。 |
| 兼容性 | 默认 `daily_usd=0` 时所有新路径不生效（不预扣、不拒绝），legacy `CostLedger.bill()` 三维与四维归因结果不变（新增独立 `unattributed` 键）；旧 `ledger.jsonl` 缺 `ts` 可 load 但不计入日 rollup；`TaskResult`/benchmark 报告 schema 与 `$/resolved-task` 口径不变；`WorkflowBudget` 四维默认 0 = 不限不变。 |
| 安全与失败隔离 | 预扣/释放均在 `try/finally`；`_call_llm` 抛异常或 run 取消不泄漏 reserved；预算拒绝不调用 provider、不写入 Web 用户消息；`DailyBudgetExceeded` 不包含凭据/请求体，仅含金额与日期/标签；JSONL load 遇损坏行沿用既有行为（测试/旧文件兼容）。 |
| 不影响 | S2/S3 的 `Message.source`、Thread/RoomLog 扩展、Router、Trigger、Watchdog；工具权限/审批；session snapshot schema；`TraceRecorder` schema；workflow DSL 结构语义；72 任务 benchmark runner 契约。 |

## Non-Goals

- 不做 S2/S3：不新增 `Message.source`，不引入 Thread/Router/Trigger/Watchdog，不修改 `RoomLog`/群聊编排核心协议。
- 不实现跨进程分布式 ledger 锁/单一 seq allocator 或 ledger 文件轮转/清理（本 change 只在单进程共享 ledger 上提供 `ts` 日 rollup 与预扣；`#339` 的不可逆点 #2 的 seq allocator 归属后续事件层改造）。
- 不修改 benchmark runner/TaskResult schema、报告字段或 `$/resolved-task` 公式。
- 不改写 `WorkflowBudget` 既有四维默认值（仍为 0 = 不限）与 stop_new/drain 语义。
- 不为 `reserve_usd_per_call` 之外的输出 token 做预测模型；不引入外部计费服务。
- 不做 Web 前端新错误码文案/UI 改造（沿用既有 error message 展示；`daily_usd_budget_exceeded` 为新增 terminal 错误码）。
