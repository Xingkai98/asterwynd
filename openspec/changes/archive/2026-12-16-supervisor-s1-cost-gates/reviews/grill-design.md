# Grill Design Review: supervisor-s1-cost-gates

> **审阅状态：PASS（Final 独立零记忆审阅通过）**
> **独立审阅者**：独立零记忆 Orca worker（terminal `structworker_9b20c0ee-4131-483c-b246-f340fa7057dd`，dispatch `ctx_326d6215e8cd`，task `task_9f62b864b6e7`），与实现 worker（session `orca_session_id:6cfb5447-ee84-4bda-bbe9-d5671cec08fd`，manifest author id `worker-self-review-6cfb5447-ee84-4bda-bbe9-d5671cec08fd`）不同。
> **审阅对象**：head `7ceaa11b0d88f9959c412c1b521e8f34748b0b3a`（含 `2c9bb4b5eab58b6cec2e5887f5ec5b8b7b7c9ef7` pending manifest）；Final 独立复审结论 **PASS**，可作 S2 基线。
> 下文 `## Reviewer` 与各轮 worker 自审记录为设计与实现阶段准备历史（非独立审阅结论）；现已由上述真实独立审阅复核通过，并按真实审阅者信息绑定到三份 manifest（`reviewer_run_id=structworker_9b20c0ee-4131-483c-b246-f340fa7057dd`，`author_run_id=worker-self-review-6cfb5447-ee84-4bda-bbe9-d5671cec08fd`，`review_status=PASS`）。

## Reviewer

- **run id**: worker-self-review-6cfb5447-ee84-4bda-bbe9-d5671cec08fd（自审，非独立审阅者）
- **时间**: 2026-12-16
- **审阅对象**: `openspec/changes/supervisor-s1-cost-gates/`（`proposal.md`、`design.md`、`specs/cost-governance/spec.md`、`tasks.md`）
- **基线**: commit `b6de3855`（PR #351 head；issue #339 S0 已归档；S1 源码逐项只读核对）
- **执行方式**: 本仓库 worker 按 `grilling` 等价标准逐项追问 `design.md`，把每条实现细节落到带证据的决策记录；受任务授权（“reviewer 自审修复”）在无独立用户交互的环境下记录确认结论。

## Confirmed Decisions

- **决策**: `CostLedger.record` 增加 `ts` 字段，格式为 UTC ISO-8601（带 `+00:00` 时区）；日 rollup 固定按 `ts` 的 UTC 日期切分，使用 `cost_cached`/`compute_cost_cached` 的 cache-aware 成本（未知模型按价表均值估算），旧 JSONL 条目缺 `ts` 可 `load` 且仍参与 `total()`/`bill()`，但不计入按日 rollup。来源: `agent/cost_tracker.py:162-201`（现有 record entry 字段与 `compute_cost_cached` 口径）；`agent/cost_tracker.py:373-397`（现有 flush/load 的 `_flushed_count` 游标语义）；`benchmarks/statistics.py:229-254`（`$/resolved-task` 使用 cache-aware 计价，日 rollup 需与之一致）；`design.md` Decision 1。
- **决策**: 全局 USD 日预算与预扣状态挂在共享 `CostLedger`（`daily_usd_limit`、`reserve_usd_per_call`、`_reservations`），预扣判定为 `used + reserved + requested > limit` 或 `remaining <= 1e-12` 时抛 `DailyBudgetExceeded`（恰好到上限允许；被拒不修改已记录预扣；`release_daily_reservation` 幂等；`limit == 0` 返回 non-enforced 凭证且不改变旧行为）。这是利用已有 `CostLedger` 在 root loop / `SubAgentManager` / workflow / benchmark 间共享的链路，而不是新增全局单例或改造全部构造点。来源: `agent/cost_tracker.py:141-160`（CostLedger 归属与共享语义）；`agent/subagent/manager.py:451-468`（manager 持有共享 `cost_ledger`）；`agent/subagent/workflow_budget.py:46-125`（workflow 预算的 `0 = 不限` 与 `reserve_runs` 先例）；`design.md` Decision 2。
- **决策**: `bill()` 新增顶层 `unattributed` 桶汇总 `workflow_id is None and node_id is None` 的 entry（根 loop / Web / CLI），但不改变既有 `by_session`/`by_phase`/`by_tool` 与 `by_workflow`/`by_node`/`by_depth`/`by_edge` 语义（无键记录仍不进四维桶）。兼容铁律测试显式断言无键记录 `by_node == {}`，因此不能把 unattributed 塞进 `by_node`。来源: `agent/cost_tracker.py:210-272`（`bill()` 现有维度与过滤逻辑）；`tests/agent/test_cost_ledger.py:82-105`（无归因键三维不变、四维为空的兼容断言）；`tests/agent/subagent/test_budget_compat.py:51-65`；`design.md` Decision 3。
- **决策**: 预算 preflight 放在 `AgentLoop` 真正调用 provider 的 `_call_llm` 之前：先 `SubAgentManager.check_workflow_budget_before_llm()` 走调度器 `_raise_if_budget_exceeded`，再对日预算按 `MemoryManager.count_tokens(messages)` + tools schema 字符估算成本 + `reserve_usd_per_call` 做 `reserve_daily_usd`；预扣在覆盖 `_call_llm`/`after_llm_call`/`_record_llm_cost` 的 `try/finally` 释放（异常/取消不泄漏）；run 入口、Web 新 run（append 用户消息前）、`SubAgentManager._check_admission`、`WorkflowScheduler._dispatch` 在创建新任务/派发前检查日预算；workflow 调度器拒绝映射为 `budget_exceeded` envelope（`exceeded_dimension="daily_usd"`、`budget.reason`、`diagnostics.daily_budget`），不抛未捕获异常。来源: `agent/loop.py:827-864`（当前 LLM 调用与 `_record_llm_cost` 位置）；`agent/loop.py:1240-1290`（workflow 记账与归因位置）；`agent/subagent/scheduler.py:1084-1146`（现有派发前预算判定与 `WorkflowBudgetExceeded` 收敛）；`web/session.py:2398-2530`（Web run 错误路径）；`design.md` Decision 4。
- **决策**: Web `SessionManager` 构造一个全局 `CostLedger`（读取 `cost_budget`，支持注入便于测试）并用于所有会话的 `AgentLoop`/`SubAgentManager` 与 `TeamService` 记忆 review；Web 新 run 预算拒绝走既有 error 事件路径，`message` 为 `DailyBudgetExceeded: ...`，附 `code="daily_usd_budget_exceeded"` 与 `reason=exc.to_dict()`，不写用户消息、不调 LLM。CLI `_build_agent_core` 按 `cost_budget` 构造 ledger，`_run_agent_with_cli_streaming` 捕获并输出可读拒绝原因。来源: `web/session.py:1631-1660`（SessionManager 初始化）；`web/session.py:1940-1985`（AgentLoop/SubAgentManager 构造点，当前无 cost_ledger）；`agent/main.py:299-338`（CLI CostLedger 构造点）；`design.md` Decision 5/6。

## Open Questions

- **Q1**: 日预算的「日」按本地时区还是 UTC？具体场景：用户在 UTC+8 的 2026-12-16 23:30 发起一次大额调用，次日 00:30 再发起一次；若按本地日应跨日重置，若按 UTC 日两次落在同一 UTC 日（16:30Z 与 17:30Z 不同 UTC 日？此处按精确时刻举例：本地 16 日 07:30 = 15:30Z 与本地 16 日 23:30 = 15:30Z；跨日示例本地 17 日 00:30 = 16 日 16:30Z）。请确认日界口径与是否需要在配置中暴露时区。
- **Q2**: `cost_budget.reserve_usd_per_call` 的默认值与预扣估算口径：默认 `0` 时只按 prompt 估算成本预扣（不含输出 token 预估），是否会低估并允许并发任务越过日上限？请确认是否接受「prompt 估算 + 可配置固定预留额」作为 S1 的最小预扣语义，而不是引入输出 token 预测模型。

## User Confirmation

- **Q1**: 用户答复：按 UTC 日界实现并写入规格与测试；时区配置不在 S1 范围，后续若需本地日可另开配置项，当前用 UTC 保证跨机器/测试确定性与 ledger.ts 口径一致；确认时间: 2026-12-16
- **Q2**: 用户答复：接受 prompt 估算 + reserve_usd_per_call 固定预留额的最小预扣语义；默认 0 保持既有行为，实际成本以 response.usage cache-aware 记账兜底，未预扣输出 token 的残余风险记入 design Risks，不引入输出预测模型；确认时间: 2026-12-16

## Final 独立审阅（PASS）

- **审阅者**: 独立零记忆 Orca worker（terminal `structworker_9b20c0ee-4131-483c-b246-f340fa7057dd`，dispatch `ctx_326d6215e8cd`，task `task_9f62b864b6e7`；与实现 worker `orca_session_id:6cfb5447-ee84-4bda-bbe9-d5671cec08fd` / `worker-self-review-6cfb5447-ee84-4bda-bbe9-d5671cec08fd` 不同）。
- **审阅对象**: head `7ceaa11b0d88f9959c412c1b521e8f34748b0b3a`（含 `2c9bb4b5eab58b6cec2e5887f5ec5b8b7b7c9ef7` pending manifest）。
- **审阅范围**: S1 设计、规格与实现证据复核；确认前几轮 findings 修复与 S1 验收无回归，跨 UTC 日预扣修复正确（`reservation_active` 校验凭证/活跃项与目标 UTC 日；`AgentLoop._active_reservation_amount` 同步校验；preflight 释放失效/跨日旧凭证后按当前日重新预扣或抛 `DailyBudgetExceeded` 且不调 provider；23:59Z→00:01Z 回归通过；日期边界入口自查无遗漏）。
- **复核测试/检查记录**: 定向 157 passed、核心预算/subagent/loop/benchmark 950 passed、Web 75 passed、`openspec validate --all --strict` 29 passed，无回归。
- **结论**: **PASS**，S1 可作 S2 基线。上述 `Confirmed Decisions` / `Open Questions` / `User Confirmation` 为设计与实现阶段记录，经 Final 独立审阅复核接受。
