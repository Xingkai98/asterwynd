# Building Review: supervisor-s1-cost-gates

> **审阅状态：PASS（Final 独立零记忆审阅通过）**
> **独立审阅者**：独立零记忆 Orca worker（terminal `structworker_9b20c0ee-4131-483c-b246-f340fa7057dd`，dispatch `ctx_326d6215e8cd`，task `task_9f62b864b6e7`），与实现 worker（session `orca_session_id:6cfb5447-ee84-4bda-bbe9-d5671cec08fd`，manifest author id `worker-self-review-6cfb5447-ee84-4bda-bbe9-d5671cec08fd`）不同。
> **审阅对象**：head `7ceaa11b0d88f9959c412c1b521e8f34748b0b3a`（含 `2c9bb4b5eab58b6cec2e5887f5ec5b8b7b7c9ef7` pending manifest）；Final 独立复审结论 **PASS**，可作 S2 基线。
> 下文 `## Reviewer` 与各轮 worker 自审记录为设计与实现阶段准备历史（非独立审阅结论）；现已由上述真实独立审阅复核通过，并按真实审阅者信息绑定到三份 manifest（`reviewer_run_id=structworker_9b20c0ee-4131-483c-b246-f340fa7057dd`，`author_run_id=worker-self-review-6cfb5447-ee84-4bda-bbe9-d5671cec08fd`，`review_status=PASS`）。

## Reviewer

- **身份**：Final 独立零记忆审阅者——独立 Orca worker（terminal `structworker_9b20c0ee-4131-483c-b246-f340fa7057dd`，dispatch `ctx_326d6215e8cd`，task `task_9f62b864b6e7`）；与实现 worker（session `orca_session_id:6cfb5447-ee84-4bda-bbe9-d5671cec08fd`，author id `worker-self-review-6cfb5447-ee84-4bda-bbe9-d5671cec08fd`）不同。下文各轮「worker 自检记录」是修复过程历史，Final 独立审阅结论见「Final 独立审阅（PASS）」节与 `## 闭环出口`。
- **审阅基线**：base `ac3d4648b3dff6475937e8d7718330cfe36746c3`；审阅对象 head `7ceaa11b0d88f9959c412c1b521e8f34748b0b3a`（含 `2c9bb4b5eab58b6cec2e5887f5ec5b8b7b7c9ef7` pending manifest）。
- **审阅范围**：S1 验收与历轮 findings（含跨 UTC 日预扣覆盖修复）复核；确认 `CostLedger.reservation_active` 校验凭证/活跃项与目标 UTC 日（默认注入时钟，`current_day()` 同源），`AgentLoop._active_reservation_amount` 同步校验，preflight 释放失效/跨日旧凭证后按当前日重新预扣或抛 `DailyBudgetExceeded` 且不调 provider；日期边界入口自查无遗漏。
- **复核测试/检查记录**：定向 157 passed、核心预算/subagent/loop/benchmark 950 passed、Web 75 passed、`openspec validate --all --strict` 29 passed，无回归。
- **执行方式说明**：早期 worker 自审阶段曾如实标注 `review_status=pending-independent-review`（未伪造独立审阅）；本 Final 复审由上述独立零记忆 Orca worker 在 head `7ceaa11b0d88f9959c412c1b521e8f34748b0b3a` 上完成并判定 **PASS**，现已将三份 manifest 的 `reviewer_run_id` 绑定为该真实审阅者、`author_run_id` 保持实现 worker，`review_status=PASS`。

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

## 第二轮独立复审 findings 修复（worker 自检记录，仍待独立审阅）

> 以下为第二轮独立复审 findings 的 worker 修复与自检记录，**不是**独立审阅结论；`## 闭环出口` 保持「待独立审阅」直到主控 zero-memory reviewer 复审通过并绑定真实证据。

| Finding | 结论 | 修复证据 |
|---------|------|----------|
| HIGH Web resume 预扣漏 `resume_snapshot` | 已修复 | `web/session.py::run_agent` 把 `resume_snapshot=session.resume_snapshot` 传入 `reserve_run_budget`；`AgentLoop.reserve_run_budget` 合并快照消息估算；被拒发生在 append 用户消息/清空快照/`run_started` 之前。测试：`tests/web_tests/test_supervisor_s1_cost_gate.py::test_web_resume_budget_reserve_uses_resume_snapshot_and_has_no_side_effects`。 |
| MEDIUM 跨进程并发 reserve | 已明确为非目标并写入文档 | 单进程内存态预扣 + 文件锁下跨进程已落盘成本日 rollup；design Non-Goals/Review Fix Round 2、`docs/architecture.md`、README.md/README_EN.md、`openspec/specs/cost-governance/spec.md` 写清单进程内一致保证与跨进程并发预扣超卖风险窗口；不做跨进程原子占额/租约回收。 |
| MEDIUM Ephemeral CostLedger flush 污染 home ledger | 已修复 | `agent/loop.py::run` 仅在 `cost_ledger.ledger_path` 显式存在时 flush；benchmark/测试 `CostLedger()` 不再写 `~/.asterwynd/ledger.jsonl`；CLI/Web 仍注入默认路径。测试：`test_ephemeral_ledger_never_flushes_to_home_ledger`（HOME 隔离，含显式路径对照）。 |
| MEDIUM/LOW Workflow 只 check 不 reserve / 孤儿 session / foreach 状态 | 已修复 | `WorkflowScheduler._launch_run` 先 `reserve_dispatch_budget` 再 `create_subagent`，凭证交 `run_subagent(budget_reservation=...)`；失败 `_discard_empty_subagent` 回滚空 session/spawn 计数并幂等释放预扣；foreach `state.runs`/`subagent_ids`/`run_ids` 只取真实 run，不写空串；单节点/聚合 llm 预派发拒绝不计 run。测试：`tests/agent/subagent/test_supervisor_s1_workflow_budget.py`（reserve 顺序、回滚、foreach 部分拒绝）。 |
| NIT 自定义 memory review usage 不落账 / 默认 SubAgentManager 无 ledger / legacy 尾行与 flush 重试 seq / limit=0 不加载与 bill/total 不刷新 / 测试补齐 | 已修复 | `MemoryReviewService.record_usage` 默认落账 + 内置 `_record_budgeted_usage` 防重复；`AgentLoop` 默认 manager 继承 ledger；`file_lock.py` 跳过 legacy 尾行，`flush` 副本分配 seq 重试安全；`CostLedger` 无条件启动加载且 `total()`/`bill()` refresh；新增 `WorkflowStore` 多进程 seq、多 item foreach、Web resume、ledger refresh/retry/legacy、ephemeral、custom review 等回归测试。 |


## 第三轮独立复审 findings 修复（worker 自检记录，仍待独立审阅）

> 以下 loopback 为第三轮独立复审 findings 的 worker 修复记录，仍不是独立审阅结论；`## 闭环出口` 保持「待独立审阅」。

- **MEDIUM wait 超时预扣所有权**：`run_subagent(wait=True, timeout_s)` 超时（`TimeoutError`）不再被通用异常分支释放仍在排队/运行 run 的 reservation；`_handle_enqueue_failure` 依据 run 是否仍被 `_pending`/`_active_tasks` 跟踪决定保留还是回滚。`CostLedger.reservation_active` + `AgentLoop._active_reservation_amount` 让 loop preflight 只把活跃凭证计入 covered，已释放凭证触发重新预扣/拒绝。测试：`test_run_subagent_wait_timeout_keeps_live_reservation_until_run_ends`、`test_loop_does_not_treat_released_reservation_as_covered`。
- **NIT resume 入队异常回滚**：`resume_subagent` 的 `_enqueue_run` 异常经同一 `_handle_enqueue_failure` 释放 reservation、移除未被跟踪的悬空 run 并复位 session 状态。测试：`test_resume_subagent_enqueue_failure_releases_reservation`。
- **NIT tasks 5.1 表述**：改为 worker 自审记录且 `## 闭环出口` 如实保持待独立审阅（非 PASS）。


## Final 独立复审 finding 修复（worker 自检记录，仍待独立审阅）

> 以下为 Final 独立复审新 MEDIUM 的 worker 修复记录；`## 闭环出口` 继续保持「待独立审阅」，不伪造 PASS。

- **MEDIUM 跨 UTC 午夜旧预扣被当作 covered**：`CostLedger.reservation_active` 增加 `day` 校验（`BudgetReservation` 与 ledger 活跃项都须匹配目标 UTC 日，默认当前日由注入时钟计算）并新增 `current_day()`；`AgentLoop._active_reservation_amount` 同步校验日期，preflight 释放已释放/跨日旧凭证并按当前 UTC 日重新预扣或拒绝。测试覆盖 23:59Z 预扣、00:01Z 当日额度占满时拒绝（llm=0、旧凭证释放）与当日有余额时重新预扣（调用期间新日凭证活跃、结束后释放）。
- **日期边界自查**：检查 `reserved_usd`/`available_usd`/`check_daily_budget`/`reserve_daily_usd`、manager/scheduler/Web/`llm_budget` 入口与 release 归属；确认所有新预扣按当前 UTC 日创建，跨日旧凭证不会被计入新日预扣或覆盖新日调用。


## Final 独立审阅（PASS）

- **审阅者**：独立零记忆 Orca worker（terminal `structworker_9b20c0ee-4131-483c-b246-f340fa7057dd`，dispatch `ctx_326d6215e8cd`，task `task_9f62b864b6e7`）；与实现 worker（session `orca_session_id:6cfb5447-ee84-4bda-bbe9-d5671cec08fd`，author id `worker-self-review-6cfb5447-ee84-4bda-bbe9-d5671cec08fd`）不同。
- **审阅对象**：head `7ceaa11b0d88f9959c412c1b521e8f34748b0b3a`（含 `2c9bb4b5eab58b6cec2e5887f5ec5b8b7b7c9ef7` pending manifest）。
- **结论**：**PASS**，可作 S2 基线。
- **审阅范围与复核**：S1 最终验收与历轮 findings 修复复核；跨日修复实测正确（`CostLedger.reservation_active` 校验凭证/活跃项与目标 UTC 日，默认注入时钟，`current_day()` 同源；`AgentLoop._active_reservation_amount` 同步校验；preflight 释放失效/跨日旧凭证后按当前日重新预扣或抛 `DailyBudgetExceeded` 且不调 provider；23:59Z→00:01Z 两条回归测试通过；日期边界入口自查无遗漏）。复核记录：定向 157 passed、核心预算/subagent/loop/benchmark 950 passed、Web 75 passed、`openspec validate --all --strict` 29 passed，无回归。
- **证据绑定**：manifest `reviewer_run_id=structworker_9b20c0ee-4131-483c-b246-f340fa7057dd`、`author_run_id=worker-self-review-6cfb5447-ee84-4bda-bbe9-d5671cec08fd`、`review_status=PASS`；grill / grill-adversarial / building 三份 manifest 统一绑定本次真实独立审阅。


## 遗留 / 未做项（如实登记）

- 独立零记忆审阅已完成：Final 独立复审（reviewer `structworker_9b20c0ee-4131-483c-b246-f340fa7057dd`，dispatch `ctx_326d6215e8cd`，task `task_9f62b864b6e7`）对 head `7ceaa11b0d88f9959c412c1b521e8f34748b0b3a` 判定 **PASS**；设计 grill / 对抗 / 实现后 building review 三份 manifest 已按真实审阅证据绑定（`review_status=PASS`）。
- 跨进程并发 **reserve** 尚未做跨进程共享预扣账本（当前是每进程内存预扣 + 文件锁/自动 flush 共享已用金额；多进程同一瞬间可能各预扣一次）；如需严格跨进程预扣上限需额外持久化 reservation 协议，留待后续评估。
- prompt 估算不含输出 token 预测；超出部分仍由实际 usage cache-aware 记账兜底（`reserve_usd_per_call` 可配置缓解）。
- 日界固定 UTC，不提供时区配置。

## 闭环出口

PASS

Final 独立零记忆审阅（reviewer terminal `structworker_9b20c0ee-4131-483c-b246-f340fa7057dd`，dispatch `ctx_326d6215e8cd`，task `task_9f62b864b6e7`）对 head `7ceaa11b0d88f9959c412c1b521e8f34748b0b3a`（含 `2c9bb4b5eab58b6cec2e5887f5ec5b8b7b7c9ef7` pending manifest）判定 PASS，可作 S2 基线；三份 manifest 已绑定真实审阅证据（review_status=PASS）。