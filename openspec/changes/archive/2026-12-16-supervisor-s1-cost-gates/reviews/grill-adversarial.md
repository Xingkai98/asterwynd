# Grill Adversarial Review: supervisor-s1-cost-gates

> **审阅状态：PASS（Final 独立零记忆审阅通过）**
> **独立审阅者**：独立零记忆 Orca worker（terminal `structworker_9b20c0ee-4131-483c-b246-f340fa7057dd`，dispatch `ctx_326d6215e8cd`，task `task_9f62b864b6e7`），与实现 worker（session `orca_session_id:6cfb5447-ee84-4bda-bbe9-d5671cec08fd`，manifest author id `worker-self-review-6cfb5447-ee84-4bda-bbe9-d5671cec08fd`）不同。
> **审阅对象**：head `7ceaa11b0d88f9959c412c1b521e8f34748b0b3a`（含 `2c9bb4b5eab58b6cec2e5887f5ec5b8b7b7c9ef7` pending manifest）；Final 独立复审结论 **PASS**，可作 S2 基线。
> 下文 `## Reviewer` 与各轮 worker 自审记录为设计与实现阶段准备历史（非独立审阅结论）；现已由上述真实独立审阅复核通过，并按真实审阅者信息绑定到三份 manifest（`reviewer_run_id=structworker_9b20c0ee-4131-483c-b246-f340fa7057dd`，`author_run_id=worker-self-review-6cfb5447-ee84-4bda-bbe9-d5671cec08fd`，`review_status=PASS`）。

## Reviewer

- **run id**: worker-self-review-6cfb5447-ee84-4bda-bbe9-d5671cec08fd（自审，非独立审阅者）
- **时间**: 2026-12-16
- **范围**: `design.md` / `specs/cost-governance/spec.md` / `tasks.md` 与基线 `b6de3855` 源码核对；执行方式为 worker 在设计定稿后按对抗清单自审并回写（任务授权 reviewer 自审修复）。
- **对抗日志**: 1 批（medium+ 项全部修复）。

## 第 1 批（设计级）

- **A1 [medium] 预扣泄漏风险**：原设计只在成功路径释放预扣，若 `_call_llm` 抛 provider 异常或任务被取消，`reserved_usd` 会残留并永久占额。**修正**：在 `AgentLoop._run` 把 `_preflight` 之后的 `_call_llm`/`after_llm_call`/`_record_llm_cost` 包进 `try/finally` 释放凭证，并新增异常释放与 Web 中途拦截回归测试。证据：`agent/loop.py` `_run` 调用块；`tests/agent/test_supervisor_s1_cost_gate.py::test_loop_releases_reservation_when_llm_call_raises`。
- **A2 [medium] 兼容性破坏风险**：若把无归因调用写入 `by_node`，会破坏 `by_node == {}` 的兼容铁律与既有断言。**修正**：`unattributed` 作为 `bill()` 新增顶层键，四维桶保持无键不入桶；旧条目缺 `ts` 仍可 load 但不进日 rollup。证据：`agent/cost_tracker.py` `bill()`；既有 `tests/agent/test_cost_ledger.py` / `test_budget_compat.py` 全绿；新测试 `test_bill_unattributed_bucket...`。
- **A3 [medium] workflow 预算 preflight 未接回调度器状态**：只在 loop 抛 `WorkflowBudgetExceeded` 不会置调度器 stop_new，可能导致后续节点继续派发。**修正**：`SubAgentManager.check_workflow_budget_before_llm` 调用当前 workflow 调度器的 `preflight_llm_call_budget`（内部 `_raise_if_budget_exceeded` 置 stop_new 并抛异常），manager 捕获并标记 run `budget_exceeded`；调度器收敛为既有 envelope。证据：`agent/subagent/scheduler.py::preflight_llm_call_budget`；`tests/agent/test_supervisor_s1_cost_gate.py::test_loop_preflight_blocks_next_call_when_workflow_budget_exceeded`。
- **A4 [medium] 默认行为改变/benchmark 契约风险**：默认上限若为正值会拦存量运行与 72 任务 benchmark。**修正**：配置默认 `daily_usd=0`/`reserve_usd_per_call=0` 表示不限，`CostLedger` 默认也是 0；仅在显式配置时预扣/拒绝；`$/resolved-task` 路径不修改并新增兼容回归。证据：`agent/config.py` `CostBudgetConfig`；`tests/benchmark/test_supervisor_s1_cost_compat.py`。
- **A5 [low] Web 拒绝副作用**：若先 append 用户消息再检查预算，会在 `session.messages` 留下被拒消息；**修正**：Web 准入检查放在 `run_agent` append 消息之前，异常走既有 error 路径并附 `code/reason`；`agent_run_started=False` 保留 resume snapshot。证据：`web/session.py` `run_agent`；`tests/web_tests/test_supervisor_s1_cost_gate.py`。
- **A6 [low] 旧条目缺 ts**：日 rollup 遇到无 `ts` 条目不能崩溃或误算入当前日。**修正**：`_entry_day` 解析失败/缺字段返回 `None` 并跳过日汇总。证据：`agent/cost_tracker.py`；`tests/agent/test_supervisor_s1_cost_gate.py::test_old_entries_without_ts...`。

## 结论

本批 medium+ 全部修复并补回归测试；无 deferred。设计与实现一致，允许进入 building review。

## Final 独立审阅（PASS）

- **审阅者**: 独立零记忆 Orca worker（terminal `structworker_9b20c0ee-4131-483c-b246-f340fa7057dd`，dispatch `ctx_326d6215e8cd`，task `task_9f62b864b6e7`；与实现 worker `orca_session_id:6cfb5447-ee84-4bda-bbe9-d5671cec08fd` / `worker-self-review-6cfb5447-ee84-4bda-bbe9-d5671cec08fd` 不同）。
- **审阅对象**: head `7ceaa11b0d88f9959c412c1b521e8f34748b0b3a`（含 `2c9bb4b5eab58b6cec2e5887f5ec5b8b7b7c9ef7` pending manifest）。
- **审阅范围**: 复核 S1 设计对抗验证记录与历轮 findings 修复；确认设计约束（日预算预扣/释放、失败隔离、workflow 收敛、跨 UTC 日边界）在最终实现中成立且无回归。
- **复核测试/检查记录**: 定向 157 passed、核心预算/subagent/loop/benchmark 950 passed、Web 75 passed、`openspec validate --all --strict` 29 passed。
- **结论**: **PASS**，S1 可作 S2 基线。上文 `## 第 1 批（设计级）` 与 `## 结论` 为设计阶段的 worker 对抗自审历史，现由 Final 独立审阅复核接受。
