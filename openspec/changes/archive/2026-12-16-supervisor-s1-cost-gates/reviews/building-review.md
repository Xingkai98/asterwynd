# Building Review: supervisor-s1-cost-gates

> **审阅状态：待独立审阅（self-review only）**
> 本记录由当前 worker（run id: `worker-self-review-6cfb5447-ee84-4bda-bbe9-d5671cec08fd`）自审产出，**不是**仓库要求的独立零记忆实现后审阅者；独立审阅由主控 zero-memory reviewer 另行执行，通过后由主控绑定真实审阅证据并重建 manifest。下列「审阅发现与修复」是第一轮独立审阅 findings 的 worker 修复记录与自检结果，不冒充独立审阅结论。

## Reviewer

- **身份**：当前 worker 自审（非独立零记忆审阅者；仓库独立审阅规则尚未满足，待主控执行）。
- **审阅基线**：`b6de3855`（PR #351 原 S1 起点）；本轮修复覆盖 `07cee4e7` 之后工作区/提交的全部代码、测试、文档与 OpenSpec 证据改动。
- **审阅范围**：独立审阅 findings（3 high / 2 medium / 2 nit）逐项修复验证，以及相关回归测试、OpenSpec strict validate、瘦项目规则 checker、witnessloop check 的真实结果。
- **执行方式说明**：本轮没有伪造独立审阅；`reviews/*.manifest.json` 中 `reviewer_run_id == author_run_id == worker-self-review-6cfb5447-ee84-4bda-bbe9-d5671cec08fd` 并标记 `review_status=pending-independent-review`，因此 `witnessloop check` 会按规则报 `reviewer_run_id == author_run_id`（预期红灯，等待主控独立审阅后替换真实证据）。

## 审阅 findings 修复逐项验证

| Finding | 结论 | 修复证据 |
|---------|------|----------|
| H1 CostLedger 启动加载 / 跨进程日 rollup / 文件锁 + seq allocator | 已修复 | `CostLedger(ledger_path=...)` 启动加载与 record 自动 flush、`_refresh_from_disk` 增量读取其他进程条目、`agent/file_lock.py` 独占锁 + 尾读 seq；`WorkflowStore.append_event` 分配 seq；CLI/Web 注入 `default_ledger_path()`；`cost_tracker.py` / `file_lock.py` / `workflow_store.py`；测试：`tests/agent/test_supervisor_s1_cost_gate.py::test_ledger_loads_persisted_history...` / `test_persistent_ledger_seq_allocator_is_unique_across_processes` / `test_workflow_event_log_allocates_monotonic_seq` / `test_cli_build_agent_loads_persisted_ledger...`，`tests/web_tests/test_supervisor_s1_cost_gate.py::test_web_startup_loads_persisted_ledger...`。 |
| H2 foreach / run 中途 DailyBudgetExceeded 收敛 | 已修复 | `WorkflowScheduler` 统一 `_note_daily_budget` / `_is_daily_budget_reason`，foreach 异常/envelope 与单节点运行中 `DailyBudgetExceeded` 均收敛为 `status=budget_exceeded`、`budget.exceeded=true`、`exceeded_dimension=daily_usd`、`budget.reason`；不再出现 `failed`/`all foreach items failed`。证据：`agent/subagent/scheduler.py`；测试：`tests/agent/subagent/test_supervisor_s1_workflow_budget.py`（6 passed）。 |
| H3 grill/review 证据真实性 | 已按真实情况修正；独立审阅待主控 | review 文档顶部均标注「审阅状态：待独立审阅（self-review only）」与真实 worker run id；S1 三份 manifest 的 reviewer/author 采用同一真实 self-review id 并附 `review_status=pending-independent-review`，**不伪造独立审阅**；等主控 zero-memory reviewer 审阅通过后再绑定真实审阅证据并重建 manifest。 |
| M4 分派前估算+reserve 与无半初始化副作用 | 已修复 | `AgentLoop.reserve_run_budget`（run 入口、run_started 前）+ `budget_reservation` 复用/补扣/释放；Web `run_agent` 在 append 用户消息前 await reserve；`SubAgentManager.reserve_dispatch_budget` / `check_dispatch_affordable` 准入前估算并持有预扣（队列取消/终态释放）；`WorkflowScheduler._dispatch` 估算检查后再启动节点。测试：Web `test_web_pre_dispatch_estimate_rejects_without_side_effects`；subagent `test_subagent_admission_estimates_and_rejects_with_remaining_positive`、`test_queued_subagent_reservation_released_on_cancel`；workflow `test_workflow_dispatch_estimate_rejects_before_starting_node`；AgentLoop `test_loop_run_pre_dispatch_estimate_rejects_before_run_started`。 |
| M5 loop 外 LLM 调用统一预算/预扣/记账 | 已修复 | 新增 `agent/llm_budget.py::call_chat_with_budget`；`LLMSummarizer`（context compaction / workflow aggregator / PublishBusMessage）、`MemoryDedupJudge`、`LLMMemoryReviewer`、`MemoryReviewService.build_llm_parts`、`MemoryManager`、tool factory SaveMemory judge 全部接入共享 ledger 的 reserve/record/release；超预算 provider 不被调用、limit=0 仍记账。测试：`tests/agent/test_supervisor_s1_loop_external_budget.py`（6 passed）。 |
| N6 非有限配置数值 | 已修复 | `_parse_non_negative_float` / `_parse_positive_float` 与 `CostLedger` 拒绝 `.nan`/`.inf`/`-.inf`；测试：`tests/agent/test_config.py::test_parse_budget_rejects_non_finite_values`、`test_cost_ledger_rejects_non_finite_limits`。 |
| N7 测试补齐 | 已修复 | 新增/扩展 4 个测试文件覆盖上述路径；全量执行结果见下。 |

## 验证结果（本轮实际执行）

- 新增/相关定向：`uv run pytest -q tests/agent/test_supervisor_s1_cost_gate.py tests/web_tests/test_supervisor_s1_cost_gate.py tests/agent/test_supervisor_s1_loop_external_budget.py tests/agent/subagent/test_supervisor_s1_workflow_budget.py tests/agent/test_config.py` → **139 passed**。
- 核心回归：`uv run pytest -q tests/agent/subagent tests/agent/test_loop.py tests/agent/test_cost_ledger.py tests/agent/test_config.py tests/agent/test_supervisor_s1_cost_gate.py tests/agent/test_supervisor_s1_loop_external_budget.py` → **1069 passed**。
- Web 关键回归：`uv run pytest -q tests/web_tests/test_session.py tests/web_tests/test_server.py tests/web_tests/test_multi_session.py tests/web_tests/test_group_chat_server.py tests/web_tests/test_group_chat_team.py tests/web_tests/test_supervisor_s1_cost_gate.py tests/web_tests/test_supervisor_s0_seams.py` → **266 passed**（18 warnings，0 failed）。
- 全量：`uv run pytest -q` → **4631 passed, 10 skipped, 3 failed**（538.08s；3 个失败均为既有环境问题：`test_persistent` 2 条因本机 `/tmp/.git`、`test_background::test_task_output_truncated` 子进程时序；本轮新增的 `test_encoding_hygiene` 曾因新测试 `Popen(text=True)` 缺 encoding 报 1 条，已在提交前修复并定向复跑 21 passed，最终全量只剩上述 3 条既有环境失败）。
- OpenSpec：`npx --yes @fission-ai/openspec@1.4.1 validate --all --strict` → **29 passed, 0 failed**。
- 瘦项目规则 checker：因 S1 review 文档按真实情况标注「待独立审阅」且 `## 闭环出口` 不再伪造 PASS，归档点检查会按预期报 building review 出口非 PASS；这是等待主控独立零记忆审阅的诚实状态，不是代码/测试失败。
- witnessloop：`witnessloop check --base origin/master --head HEAD` 预期因 S1 manifest `reviewer_run_id == author_run_id`（self-review）报错；这是等待主控绑定真实独立审阅证据的诚实状态；代码测试与 S0 证据不受影响。

## 遗留 / 未做项（如实登记）

- 独立零记忆审阅（设计 grill / 对抗 / 实现后 building review）尚未由主控执行；本轮只修正真实性与 code findings，不冒充独立审阅。
- 跨进程并发 **reserve** 尚未做跨进程共享预扣账本（当前是每进程内存预扣 + 文件锁/自动 flush 共享已用金额；多进程同一瞬间可能各预扣一次）；如需严格跨进程预扣上限需额外持久化 reservation 协议，留待后续评估。
- prompt 估算不含输出 token 预测；超出部分仍由实际 usage cache-aware 记账兜底（`reserve_usd_per_call` 可配置缓解）。
- 日界固定 UTC，不提供时区配置。

## 闭环出口

待独立审阅（worker 自审已完成本轮 findings 修复；主控 zero-memory reviewer 独立审阅通过后填写 PASS/BLOCKED 并绑定真实审阅证据）
