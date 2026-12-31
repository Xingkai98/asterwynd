## 1. 规格与设计

- [x] 1.1 完成 proposal/design，定义 S1 范围与非目标（不含 S2/S3、Message.source/Thread/Router/Trigger）。
- [x] 1.2 编写 `specs/cost-governance/spec.md` delta（ledger ts/日 rollup、unattributed、日预算/reserve、preflight/Web/Workflow 拒绝、benchmark 兼容）。
- [x] 1.3 完成 grilling 设计追问记录 `reviews/grill-design.md`（≥3 条 Confirmed Decisions 含来源，Open Questions 均记录确认）。
- [x] 1.4 完成设计阶段对抗验证记录 `reviews/grill-adversarial.md`。
- [x] 1.5 维护 `## Reference Implementation Research`（full/enabled，findings 与 design impact 完整）和 `## Impact Analysis`。

## 2. 测试先行

- [x] 2.1 新增 `tests/agent/test_supervisor_s1_cost_gate.py`：`ts`/JSONL 往返/旧条目兼容、UTC 日界 rollup、reserve/release/超限拒绝原因/次日重置/零上限不限、`unattributed` 桶、loop 入口与第二次迭代前拦截、异常释放预扣、workflow 预算 preflight、subagent/workflow 派发前拒绝。
- [x] 2.2 新增 `tests/web_tests/test_supervisor_s1_cost_gate.py`：SessionManager 共享 ledger 注入、Web run 记账带 `ts` 与 `unattributed`、flush 路径、配置 `daily_usd` 接线、预算耗尽时新 run 返回 `daily_usd_budget_exceeded` 且不落用户消息、run 内第二次调用被拒。
- [x] 2.3 新增 `tests/benchmark/test_supervisor_s1_cost_compat.py`：`$/resolved-task` 与日 rollup 口径兼容、自托管零成本仍可计算。
- [x] 2.4 追加 `tests/agent/test_config.py`：`cost_budget` 默认值、覆盖、非法值（负数/bool/字符串/null/非映射）拒绝。

## 3. 实现

- [x] 3.1 `agent/cost_tracker.py`：entry `ts`（UTC ISO-8601）、`daily_cost_usd`/`daily_budget_snapshot`/`entries_for_day`、`unattributed` 桶、`reserve_daily_usd`/`release_daily_reservation`/`check_daily_budget`/`available_usd`/`reserved_usd`、`DailyBudgetExceeded`/`BudgetReservation`。
- [x] 3.2 `agent/config.py` + `asterwynd.example.yaml`：`CostBudgetConfig` 与顶层 `cost_budget` 严格解析与示例。
- [x] 3.3 `agent/loop.py`：`run()` 入口准入、`_call_llm` 前 workflow 四维预算 preflight 与日预算估算预扣、`finally` 释放。
- [x] 3.4 `agent/subagent/manager.py`：`_check_admission` 日预算准入、`check_workflow_budget_before_llm`、`_run_loop` 捕获预算拒绝并记录明确 reason。
- [x] 3.5 `agent/subagent/scheduler.py`：`preflight_llm_call_budget`、`_dispatch` 分派前日预算检查与 `budget_exceeded` envelope 明示原因。
- [x] 3.6 `web/session.py` / `web/team.py` / `web/server.py`：SessionManager 共享 `CostLedger` 注入 AgentLoop/SubAgentManager/TeamService；Web run 入口预算拒绝错误事件与 `code/reason`。
- [x] 3.7 `agent/main.py`：CLI ledger 读取 `cost_budget`；`DailyBudgetExceeded` 输出明确拒绝原因并返回 error 结果。
- [x] 3.8 文档：`docs/architecture.md` 记录 S1 成本闸、ledger `ts`/日 rollup/`unattributed`/Web 共享 ledger/拒绝语义；确认 README 无事实变更。

## 4. 验证

- [x] 4.1 运行相关测试：`tests/agent/test_supervisor_s1_cost_gate.py`、`tests/web_tests/test_supervisor_s1_cost_gate.py`、`tests/benchmark/test_supervisor_s1_cost_compat.py`、`tests/agent/test_config.py`。
- [x] 4.2 运行回归测试：`tests/agent/subagent`、`tests/agent/test_loop.py`、`tests/agent/test_cost_ledger.py`、`tests/web_tests`、`tests/benchmark`。
- [x] 4.3 运行 `uv run pytest -q` 全量测试并记录真实结果。
- [x] 4.4 运行 `npx --yes @fission-ai/openspec@1.4.1 validate --all --strict`。
- [x] 4.5 运行 `uv run python scripts/check_openspec_artifacts.py --base-ref origin/master --require-base`。
- [x] 4.6 运行 benchmark smoke（gate-smoke，`--skip-p95`）确认 coding-agent 主路径回归门禁不受影响。
- [x] 4.7 运行 `witnessloop check --base origin/master --head HEAD` 并修复证据漂移。

## 5. 审阅与收尾

- [x] 5.1 worker 自审修复：记录 `reviews/building-review.md`（逐任务验证与修复项）；Final 独立零记忆审阅（reviewer terminal `structworker_9b20c0ee-4131-483c-b246-f340fa7057dd`，dispatch `ctx_326d6215e8cd`，task `task_9f62b864b6e7`，与实现 worker 不同）已 PASS，`## 闭环出口` 为 PASS，真实独立审阅证据已绑定三份 manifest。
- [x] 5.2 同步 `openspec/specs/cost-governance/spec.md` 正式规格并写入 `workflow-events.jsonl` 受保护路径事件。
- [x] 5.3 归档 change 到 `openspec/changes/archive/2026-12-16-supervisor-s1-cost-gates/`，确认 backlog 不引用已归档 change。
- [x] 5.4 用归档目录名重建 grill / grill-adversarial / building 三份 witnessloop manifest；同步修复 S0 三份 manifest 在当前 revision 的哈希/绑定漂移。
- [ ] 5.5 (post-merge) PR 合入后为 issue #352 补完成说明 comment 并关闭，确认本地 master 快进、active change 目录不存在、backlog 干净。

## 6. 独立审阅 findings 修复（2026-12-16）

- [x] 6.1 [H1] CostLedger 持久化 `ledger_path` 启动加载、record 自动落盘、`_refresh_from_disk` 跨进程增量日 rollup、`agent/file_lock.py` 独占锁 + 尾读 `seq` 单一 allocator；`WorkflowStore.append_event` 同步分配 `seq`；CLI/Web 注入默认 ledger 路径；测试覆盖重启加载、跨进程并发 seq、workflow event seq。
- [x] 6.2 [H2] `WorkflowScheduler` 将 foreach 项与运行中节点的 `DailyBudgetExceeded` / `budget_exceeded` daily reason 统一收敛为 `status="budget_exceeded"` envelope（`budget.exceeded=true`、`exceeded_dimension="daily_usd"`、`budget.reason`），不再落成 `failed` / `all foreach items failed`；含 foreach 与单节点中途触发回归。
- [x] 6.3 [H3] 修正 S1 grill/review 证据描述为真实 self-review（`review_status=pending-independent-review`，manifest reviewer/author 使用同一真实 worker id）；独立零记忆审阅留待主控执行并绑定真实证据，不伪造。
- [x] 6.4 [M4] `AgentLoop.run` / Web / `SubAgentManager` 准入 / `WorkflowScheduler._dispatch` 在 run_started、用户消息、run record、节点启动前估算并 `reserve_daily_usd`；不足直接拒绝且无半初始化副作用；run 预扣复用/补扣/释放（含队列取消清理）。
- [x] 6.5 [M5] 新增 `agent/llm_budget.py::call_chat_with_budget`，将上下文压缩 summarizer、记忆 review `LLMMemoryReviewer`、`MemoryDedupJudge`、workflow aggregator、`PublishBusMessage` 摘要、SaveMemory judge 与 `MemoryManager` 全部接入预算预扣/记账/释放。
- [x] 6.6 [N6] `_parse_non_negative_float` / `_parse_positive_float` 与 `CostLedger` 拒绝 `.nan`/`.inf` 非有限预算配置并加测试。
- [x] 6.7 [N7] 补齐上述路径测试（`tests/agent/test_supervisor_s1_cost_gate.py`、`tests/web_tests/test_supervisor_s1_cost_gate.py`、`tests/agent/subagent/test_supervisor_s1_workflow_budget.py`、`tests/agent/test_supervisor_s1_loop_external_budget.py`、`tests/agent/test_config.py`）。
- [x] 6.8 重跑相关测试、全量 pytest、OpenSpec strict validate、瘦 checker 与 witnessloop check 并如实记录结果（含 pending independent review 导致的预期证据门禁状态）。


## 7. 第二轮独立复审 findings 修复（2026-12-16）

- [x] 7.1 [HIGH] Web resume 调 `reserve_run_budget` 传 `resume_snapshot=session.resume_snapshot`，按快照历史 + 本轮输入完整估算；被拒时不写用户消息、不清空 `resume_snapshot`、不发 `run_started`、不调 LLM；回归测试 `test_web_resume_budget_reserve_uses_resume_snapshot_and_has_no_side_effects`。
- [x] 7.2 [MEDIUM] 跨进程并发 reserve 明确列为非目标：design/`docs/architecture.md`/README + EN/`openspec/specs/cost-governance/spec.md` 写清当前单进程内一致保证、跨进程日 rollup 范围与超卖风险窗口；不做持久化 reservation/租约回收。
- [x] 7.3 [MEDIUM] Ephemeral/benchmark/test `CostLedger()`（无 `ledger_path`）不再经 `AgentLoop.run` flush 到 `~/.asterwynd/ledger.jsonl`；仅显式 `ledger_path` 或 CLI/Web 默认注入落盘；回归测试隔离 HOME 验证。
- [x] 7.4 [MEDIUM/LOW] `WorkflowScheduler._launch_run` 将估算+预扣前移到 `create_subagent` 之前并把预扣凭证交 `run_subagent(budget_reservation=...)` 复用；`create_subagent` 后失败经 `_discard_empty_subagent` 回滚孤儿 session/spawn 计数并释放预扣；foreach `state.runs`/`subagent_ids`/`run_ids` 只记真实派发成功的 run，单节点/聚合 llm 不把预派发拒绝计成 run；回归测试覆盖预扣顺序、回滚、部分 foreach 拒绝。
- [x] 7.5 [NIT] `MemoryReviewService.record_usage` 默认恢复 ledger 记账（自定义/注入 reviewer/judge 的 `on_usage` 落账），内置预算 helper 路径经 `_record_budgeted_usage` 避免重复记账；`AgentLoop` 默认 `SubAgentManager` 继承 `cost_ledger`；`file_lock.py` 尾读跳过无 seq legacy 行，`CostLedger.flush` 写失败重试在锁内重分配 seq；`CostLedger` limit=0 也启动加载且 `total()`/`bill()` 前刷新磁盘；补 `WorkflowStore` 多进程 seq、多 item foreach、Web resume 等测试。
- [x] 7.6 重跑相关测试、全量 pytest 与仓库检查并如实记录结果；当时 S1 独立审阅证据保持 pending 状态、不伪造 PASS；Final 独立复审 PASS 后已按真实审阅证据绑定（见第 10 节）。


## 8. 第三轮独立复审 findings 修复（2026-12-16）

- [x] 8.1 [MEDIUM] `SubAgentManager.run_subagent(wait=True, timeout_s)` 超时不再释放仍在排队/运行 run 的预算预扣：`_handle_enqueue_failure` 仅在 run 未被队列/活动任务跟踪时回滚释放；仍在运行的 run 保留预扣所有权，由其 loop 首轮复用或终态清理释放；`CostLedger.reservation_active` + `AgentLoop._active_reservation_amount` 确保 loop 不再把已释放/失效凭证当 covered；补超时与 stale 凭证回归测试。
- [x] 8.2 [NIT] `resume_subagent` 入队异常走同一 `_handle_enqueue_failure` 回滚：非活跃 run 释放预扣、移除悬空 run record 并复位 session 状态；仍在运行/排队的 run 保留预扣；补回归测试。
- [x] 8.3 [NIT] 修正 `tasks.md` 5.1 的 PASS 表述为与 manifest/报告一致的「待独立审阅（非 PASS）」，不伪造独立审阅。
- [x] 8.4 重跑相关测试与检查并如实记录结果；当时 manifests 保持 pending、不伪造 PASS；Final 独立复审 PASS 后已按真实审阅者标识与报告绑定（见第 10 节）。


## 9. Final 独立复审 finding 修复（2026-12-16）

- [x] 9.1 [MEDIUM] `CostLedger.reservation_active` 增加当前 UTC 日校验（支持显式 `day=`）与 `current_day()`；`AgentLoop._active_reservation_amount` 同步校验凭证日期，跨 UTC 午夜的旧凭证不再被当作 covered；loop preflight 释放失效/跨日旧凭证并按当前日重新预扣或拒绝；补注入时钟跨 UTC 午夜回归测试（当日额度满拒绝 + 当日有额度重新预扣）。
- [x] 9.2 自查跨日/日期边界：确认 `reserved_usd`/`available_usd`/`check_daily_budget`/`reserve_daily_usd` 按当前 UTC 日过滤，旧日凭证释放幂等；manager/scheduler/web/llm_budget 预扣入口均按当前 UTC 日创建凭证，跨日旧凭证由 loop preflight 重新预算/拒绝并释放；该轮 tasks 5.1 与 manifest 保持如实待独立审阅/pending（Final 独立复审 PASS 后已在第 10 节绑定真实证据）。

## 10. Final 独立审阅证据绑定（2026-12-16）

- [x] 10.1 Final 独立零记忆 Orca worker（terminal `structworker_9b20c0ee-4131-483c-b246-f340fa7057dd`，dispatch `ctx_326d6215e8cd`，task `task_9f62b864b6e7`）对 head `7ceaa11b0d88f9959c412c1b521e8f34748b0b3a`（含 `2c9bb4b5eab58b6cec2e5887f5ec5b8b7b7c9ef7` pending manifest）完成 S1 Final 独立复审，结论 **PASS**，可作 S2 基线。
- [x] 10.2 三份 manifest 绑定真实审阅者：`reviewer_run_id=structworker_9b20c0ee-4131-483c-b246-f340fa7057dd`（与实现 worker/author `worker-self-review-6cfb5447-ee84-4bda-bbe9-d5671cec08fd` 不同），`review_status=PASS`；三份 review 文档如实记录审阅者、审阅对象、范围与结论；`reviews/building-review.md` 的 `## 闭环出口` 改为 PASS；未改动代码逻辑。
