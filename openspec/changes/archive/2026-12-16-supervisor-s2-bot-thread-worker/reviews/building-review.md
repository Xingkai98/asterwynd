# Building Review: supervisor-s2-bot-thread-worker

> **审阅状态：PASS（Final 独立零记忆审阅通过）**
> **独立审阅者**：独立零记忆 Orca worker（terminal `structworker_d394a660-e580-46bc-9bff-89d411ab7308`，dispatch `ctx_72fd904d4060`，task `task_cf65d4869517`），与实现 worker（Orca session `orca_session_id:e36a5f9d-45cd-4868-8f74-4b3981bffa2c`，manifest author id `worker-self-review-e36a5f9d-45cd-4868-8f74-4b3981bffa2c`）不同。
> **审阅对象**：head `078c9e4d49b4fa6c1e4c5141292d912e899ef672`（含内容修复提交 `6b518f119eb8e2d2ff748db61dbf90d5c9e9e765`）；Final 独立复审结论 **PASS**，可作 S3 基线。
> 下文各轮自审/修复记录为设计与实现过程历史（非独立审阅结论）；现已由上述真实独立审阅复核通过，并按真实审阅者信息绑定三份 manifest（`reviewer_run_id=structworker_d394a660-e580-46bc-9bff-89d411ab7308`，`author_run_id=worker-self-review-e36a5f9d-45cd-4868-8f74-4b3981bffa2c`，`review_status=PASS`）。

## 逐任务验证（self-review）

| 任务 | 验证证据 |
|------|----------|
| 1.1–1.5 规格与设计 | `proposal.md`（Change Type/Why/What Changes/Capabilities/RIR full/Impact Analysis/Non-Goals）、`design.md`（D1–D9/四真相源边界/Risks/Testing）、`specs/{supervisor,agent-runtime,configuration,subagents,cli,web-ui}/spec.md`；`reviews/grill-design.md` 7 条 Confirmed Decisions + 无未决 Open Question；`reviews/grill-adversarial.md` 8 条自审对抗项。 |
| 2.1 Message.source 与 inbox | `tests/supervisor/test_s2_message_and_inbox.py`（7 passed）：默认 user、非默认 source roundtrip、SessionStore 与 AgentLoop resume 往返保留 user/inbox/trigger/watchdog、旧缺省回退 user；iteration 顶部注入与 assistant tool_call/tool 相邻配对；Worker busy `end_turn` 终态 inbox 确定性提升后续 run（`Message(source="inbox")`）；inbox 满 `queue_full`；默认关闭仍 raise。 |
| 2.2 Thread + RoomLog | `tests/supervisor/test_s2_thread_roomlog.py`（6 passed）：metadata 跨重开持久（goal/gate/budget.used/dedupe_key/subscriber_mode/worker refs/seen/status）、RoomEntry JSONL 形状+seq 连续、per-member 游标与非干扰、RoomLog 三层有界注入/earlier/current、≤100 摘要+trace 链接+refs-only metadata、dedupe 持久、非法值拒绝。 |
| 2.3 Router 白名单 | `tests/supervisor/test_s2_router.py`（8 passed）：9 工具名精确集合、无 Bash/Edit/Write、每次构建不同 loop、无 `router_state.json`、`router_model` clone 不改 base、List/Read/Update/AskUser/ReadArtifact/GetWorkflow 行为；跨 Bot 越权（List/Read/Update/Dispatch/Steer/Cancel/Artifact/Workflow）明确拒绝且目标不被读/改/取消；thread_id 与 subagent_id 混合越权/绑定不一致拒绝；workflow 未注册/重启 fail-closed；自有 Worker spill/Bot session ref 允许。 |
| 2.4 Bot 身份/会话/记忆 | `tests/supervisor/test_s2_bot.py`（7 passed）：disabled 回退；Bot 身份跨重启；Bot 级 SessionStore `bot-<id>`/`kind=bot_chat` 独立于项目会话并 resume；SaveMemory 经工具写入 Bot home 记忆、重启后 ContextBuilder 注入 `## Bot Identity` + `## Bot Memory`；Bot 间隔离；Bot context 注入有界 Thread 摘要；并发 `bot_chat` 由 per-Bot 锁串行化且快照完整。 |
| 2.5 配置与 CLI | `tests/supervisor/test_s2_config.py`（8 passed）默认值/解析/非法拒绝；`tests/supervisor/test_s2_cli.py`（2 passed）create-bot/bots/threads JSON 与 disabled 报错。 |
| 2.6 E2E | `tests/supervisor/test_s2_e2e.py`（9 passed）：Slow Path Demo（修 test_x→Thread→1 Worker Read 工具→≤100 摘要+trace 链（run_started/user_message/tool_call/tool_result/completion）+result_ref 全文+ledger 记账）；Fast Path 第二/三条不增 Router 调用；并发 busy `end_turn` inbox 提升后续 run + Thread 双结果/trace + inbox 清空；dedupe/actor 抑制/重启持久化；取消/超时/失败；S1 日预算拒绝（Router 与 Worker 路径均不调 provider）；SteerWorker（`end_turn` 终态提升）；5/20/3 许可证。
| 2.8 NIT 回归 | `tests/supervisor/test_s2_routing_nit.py`（6 passed）：Thread 日志 240 字固定有界摘要且 Worker 接收全文；`summary_chars` 仅约束 Worker 结果摘要、不改变 Thread 固定 240 限制；未知/缺目标 explicit_action 拒绝不派发；cancel 写有界日志+dedupe 且重复 cancel 命中 duplicate；`/thread <id>`/`@thread:<id>` 无正文 `empty_message` 不泄漏命令前缀。 |
| 2.7 Web API | `tests/web_tests/test_supervisor_s2_web.py`（3 passed）：默认 403；Bot CRUD/chat/messages wait/Thread 查询/Fast Path；子进程懒导入 `web.server` 不加载 `agent.supervisor.service`。 |
| 3.1–3.9 实现与文档 | `agent/message.py`、`agent/session.py`、`agent/loop.py`、`agent/subagent/manager.py`、`agent/config.py`、`agent/supervisor/*`、`agent/main.py`、`web/server.py`、`asterwynd.example.yaml`、`docs/architecture.md`、`README.md`/`README_EN.md`、`openspec/project.md`、`openspec/specs/`（同步）。 |
| 4.1–4.7 验证 | 见下「验证结果（实际执行）」；OpenSpec strict validate 31/31 通过；benchmark smoke PASS；全量 pytest 结果见下表/记录。 |

## 自审 findings 与修复（非独立审阅）

1. **Worker 继承 Router read-only ceiling**：初版派发 Worker 会继承 Router 的 `READ_ONLY` ceiling 变成只读，无法编辑项目。已修：`SupervisorService._dispatch_to_thread` 在 `create_subagent/run_subagent` 周围临时 `set_mode_ceiling(None)` 并 reset；e2e 断言 Worker mode=BUILD 且工具含 Edit/Write/Read。
2. **Router 自动注册 TodoWrite 破坏 9 工具白名单**：增加 `AgentLoop(runtime_tool_defaults=False)` 并由 Router 传 False；测试断言 schema 集合恰好 9。
3. **忙时 inbox source 被置为 user**：`run_subagent` 忙时分支固定写 `source="inbox"`；e2e 断言 drained message source=inbox。
4. **timeout_s 未下发 Worker run**：`send_message → _fast_action → _dispatch_to_thread → run_subagent(max_time_s=...)` 透传；e2e 覆盖超时 `budget_exceeded`。
5. **supervisor 整数配置接受 YAML true**：改用 `_parse_positive_int_field` 拒绝 bool；测试覆盖。
6. **测试子进程编码卫生**：`test_supervisor_s2_web.py` `subprocess.run(..., text=True)` 补 `encoding="utf-8", errors="replace"`，`tests/web_tests/test_encoding_hygiene.py` 通过。
7. **派发被拒遗留空 Worker session**：`_dispatch_to_thread` 在预算/异常/queue_full 且新建 session 无 run 时调用 `_discard_empty_subagent` 回滚并清空 Thread worker refs；e2e 断言无孤儿 session。
8. **初始 Worker 任务 source 传播**：`run_subagent(source=...) → _enqueue_run` 将请求 source 写入首条 `Message`（trigger/watchdog 可区分），忙时 inbox 仍恒为 `inbox`；e2e trigger 路径断言 `source=="trigger"`。

## 首轮 self-review 验证结果（历史，最新结果见下方本轮验证）

- 新增定向：`uv run pytest -q tests/supervisor tests/web_tests/test_supervisor_s2_web.py` → **45 passed**（首轮；修复后 **52 passed** 见下）。
- 核心回归：`uv run pytest -q tests/agent/test_message.py tests/agent/test_session.py tests/agent/test_loop.py tests/agent/subagent tests/agent/test_config.py tests/agent/team` → **1237 passed**。
- Web 回归：`uv run pytest -q tests/web_tests/test_session.py tests/web_tests/test_server.py tests/web_tests/test_followup_queue.py tests/web_tests/test_supervisor_s1_cost_gate.py tests/web_tests/test_supervisor_s0_seams.py` → **141 passed**（18 warnings）。
- S1 回归：`uv run pytest -q tests/benchmark/test_supervisor_s1_cost_compat.py tests/agent/test_supervisor_s1_cost_gate.py tests/agent/test_supervisor_s1_loop_external_budget.py` → **39 passed**。
- OpenSpec strict validate：`npx --yes @fission-ai/openspec@1.4.1 validate --all --strict` → 首轮归档前 31 passed；归档后/修复后 **30 passed, 0 failed**（归档 change 不计入 active）。
- Benchmark smoke：`uv run asterwynd benchmark-gate benchmarks/tasks/gate-smoke --source-repo . --runs-dir /tmp/benchmark-gate-s2 --baseline benchmarks/baseline.json --require-baseline --skip-p95` → **PASS**（success_rate 1.0000）。
- 全量 pytest：`uv run pytest -q` → **4692 passed, 10 skipped, 3 failed**（422.86s）。3 个失败均为既有环境问题、与本次改动无关：`tests/agent/memory/test_persistent.py::TestFindScopeRoot::{test_returns_none_for_non_git_dir,test_malformed_git_file_falls_back_to_scan}` 因本机 `/tmp/.git` 存在、`tests/agent/test_background.py::test_task_output_truncated` 因 `python3` 子进程输出时序（S1 基线同样记录这 3 条既有环境失败）。全量运行后补的最终小补丁（inbox trace 步骤、source 传播、空 worker 回滚、resume source 测试）已定向复跑：新增 45 passed、message/loop/session/encoding 106 passed、subagent manager/concurrency 81 passed。
- 瘦项目规则 checker（预期红因）与 witnessloop check（预期红因）：deviation 如下——`building-review.md` 的 `## 闭环出口` 保持「待独立审阅（非 PASS）」且 manifest 为 `review_status=pending-independent-review` / self-review id，按仓库规则未伪造 PASS；因此 `check_openspec_artifacts` 在归档点会报 building review 出口非 PASS（manifest 中 `review_status=pending-independent-review` 已如实标注；修复后 manifest 仍保持 pending）。这是等待主控独立零记忆审阅的诚实状态，不代表代码/测试失败。

## S2 独立审阅 CHANGES_REQUESTED findings 修复（worker 自审记录，仍待主控 final 独立复审）

> 以下为首轮独立审阅（CHANGES_REQUESTED）4 项 findings 的 worker 修复与自检记录，**不是**独立审阅结论；`## 闭环出口` 继续保持「待独立审阅（非 PASS）」，三份 manifest 保持 `pending-independent-review`。

| Finding | 结论 | 修复证据 |
|---------|------|----------|
| **[HIGH] 忙时 inbox 在 active run 无下一轮 iteration（end_turn）时永久丢失** | 已修复 | `SubAgentManager._execute_run` finally 在唤醒 waiter 前调用 `_promote_inbox_after_run`：终态（含 end_turn/failed/cancelled/budget_exceeded）若有 inbox 积压则确定性 drain，并以合并内容（保序）创建同 session 后续 run（`Message(source="inbox")`、沿用原 depth/parent/max_tokens/max_time_s、经 `reserve_dispatch_budget` 准入；准入/预算失败/队列满形成明确终态 run 并通知 listener）；`SupervisorService.wait_for_thread` 循环等待被提升的后续 run。回归：`tests/supervisor/test_s2_message_and_inbox.py::test_worker_busy_end_turn_inbox_is_promoted_to_followup_run`、`tests/supervisor/test_s2_e2e.py::test_same_bot_fast_path_busy_worker_end_turn_promotes_inbox`、`test_steer_worker_tool_queues_to_active_inbox`（原依赖 `max_tokens` 第二轮掩盖的测试已改为 `end_turn`）。 |
| **[MEDIUM] Router 工具缺 Bot 归属校验** | 已修复 | `SupervisorService.get_owned_thread` + `steer_worker`/`cancel_run`/`dispatch_worker_tool` bot 校验 + `read_artifact(bot_id=...)`（agent worker/bot artifact 与 workflow artifact 归属）+ `workflow_access_error`；9 工具全部绑定 `RouterContext.bot_id`，越权返回 `forbidden_bot`/`thread_not_owned`/`artifact_not_owned`/`workflow_not_owned` 且不读/改/取消目标。回归：`tests/supervisor/test_s2_router.py::test_router_tools_enforce_bot_ownership`。 |
| **[MEDIUM] BotSession 无进程内并发锁** | 已修复 | `BotSession` 新增 per-Bot `asyncio.Lock`，`run()` 全程持锁串行执行，避免并发 `bot_chat` 交错共享 `messages`/`resume_snapshot` 与覆盖快照；跨进程并发仍为非目标并写入 design/architecture。回归：`tests/supervisor/test_s2_bot.py::test_bot_concurrent_chat_is_serialized_and_snapshot_is_complete`。 |
| **[NIT] Thread 日志原样存完整用户输入；explicit_action/规则边界** | 已修复 | `ThreadManager` 统一 `bounded_thread_text`（`THREAD_LOG_TEXT_LIMIT=240`，超出加 `…`），用户日志只存有界摘要，完整任务保留在 Worker transcript；`send_message` 显式动作仅允许 `dispatch/steer/cancel`（未知 `unknown_action`、缺 `thread_id` `missing_thread_id`），cancel/steer 同样写有界日志并附加 dedupe，`/thread <id>`/`@thread:<id>` 无正文返回 `empty_message` 不派发命令前缀。回归：`tests/supervisor/test_s2_routing_nit.py`（5 passed）。 |

### 本轮验证（修复后重跑）

- 新增定向：`uv run pytest -q tests/supervisor tests/web_tests/test_supervisor_s2_web.py` → **52 passed**。
- 核心回归：`uv run pytest -q tests/agent/subagent tests/agent/test_loop.py tests/agent/test_message.py tests/agent/test_session.py tests/agent/test_config.py tests/agent/team tests/web_tests/test_encoding_hygiene.py` → **1239 passed**。
- Web 回归：`uv run pytest -q tests/web_tests/test_session.py tests/web_tests/test_server.py tests/web_tests/test_followup_queue.py tests/web_tests/test_supervisor_s0_seams.py tests/web_tests/test_supervisor_s1_cost_gate.py` → **141 passed**。
- S1 回归：`uv run pytest -q tests/agent/test_supervisor_s1_cost_gate.py tests/agent/test_supervisor_s1_loop_external_budget.py tests/benchmark/test_supervisor_s1_cost_compat.py` → **39 passed**。
- 全量 pytest：`uv run pytest -q` → **4699 passed, 10 skipped, 4 failed**（509.05s）。4 个失败：3 条为既有环境问题（`tests/agent/memory/test_persistent.py::TestFindScopeRoot::{test_returns_none_for_non_git_dir,test_malformed_git_file_falls_back_to_scan}` 因本机 `/tmp/.git`；`tests/agent/test_background.py::test_task_output_truncated` 因 `python3` 输出时序），另 1 条 `tests/web_tests/test_reconnect_pending_interaction_browser.py::test_approval_submit_when_ws_down_shows_feedback` 为浏览器 `wait_for_selector` 30s 超时；该用例单独重跑 **1 passed**（11.43s），属偶发环境抖动，与本次改动无关（未触及 reconnect/session 代码路径）。

## S2 final 独立复审 CHANGES_REQUESTED findings 修复（worker 自审记录，仍待主控 final 独立复审）

> 以下为第二轮独立复审 3 项 findings 的 worker 修复与自检记录，**不是**独立审阅结论；`## 闭环出口` 继续保持「待独立审阅（非 PASS）」，三份 manifest 保持 `pending-independent-review`。

| Finding | 结论 | 修复证据 |
|---------|------|----------|
| **[MEDIUM] SteerWorker/CancelRun 同时传自有 thread_id + 他 Bot subagent_id 可跨 Bot 注入/取消** | 已修复 | 新增 `SupervisorService.resolve_owned_worker_target`：`thread_id` 与 `subagent_id` 分别独立按当前 Bot 校验且必须解析到同一 Thread；自有 `thread_id` + 他 Bot `subagent_id` 返回 `thread_not_owned`，同 Bot 跨 Thread 返回 `thread_subagent_mismatch`，不写 inbox/不取消；`steer_worker`/`cancel_run` 统一接入。回归：`tests/supervisor/test_s2_router.py::test_steer_cancel_reject_cross_bot_subagent_even_with_own_thread`（含真实 gated 活跃 Worker B、他人 thread+subagent、subagent-only、同 Bot 跨 thread、合法自有调用）。 |
| **[MEDIUM] `workflow_access_error` 调度器未注册/重启后 fail-open** | 已修复 | 归属无法判定（scheduler 未注册/重启后 `_workflows` 丢失/节点无任何 owner 证据）改为 fail-closed：`GetWorkflow` 返回 `workflow_ownership_unavailable`；`ReadArtifact` workflow ref 返回 `forbidden=true, error=artifact_not_owned, reason=workflow_ownership_unavailable` 且 `content=""`；有 owner 证据且属当前 Bot 放行、他 Bot 返回 `workflow_not_owned`。回归：`test_s2_router.py::test_workflow_artifact_access_fails_closed_when_scheduler_unregistered`（未注册 + 注册后跨 Bot/自有 + 新 service 重启后 fail-closed）。 |
| **[NIT] 自有 Worker tool-spill ref 误拒；240 字摘要配置缺口** | 已修复 | `artifact_owned_by_bot` 允许当前 Bot 的 `bot-<id>` scope 与自有 Worker run scope（`artifact://agent/<run_id>/<key>`，即子 agent tool-spill ref），其他 Bot 拒绝；固定常量 `THREAD_LOG_TEXT_LIMIT=240` 与可配置 `supervisor.summary_chars`（仅 Worker 结果摘要，默认 100）在 config docstring/example/spec/design/architecture 明确区分，并补接线回归。回归：`test_s2_router.py::test_own_worker_spill_artifact_allowed_and_other_bot_denied`、`test_s2_routing_nit.py::test_summary_chars_only_caps_worker_result_not_fixed_thread_log_limit`。 |

### 本轮验证（final 复审修复后重跑）

- 新增定向：`uv run pytest -q tests/supervisor tests/web_tests/test_supervisor_s2_web.py tests/web_tests/test_encoding_hygiene.py` → **58 passed**（其中 supervisor+web 56 passed）。
- 核心回归：`uv run pytest -q tests/agent/subagent tests/agent/test_loop.py tests/agent/test_message.py tests/agent/test_session.py tests/agent/test_config.py tests/agent/team` → **1237 passed**。
- Web 回归：`uv run pytest -q tests/web_tests/test_session.py tests/web_tests/test_server.py tests/web_tests/test_followup_queue.py tests/web_tests/test_supervisor_s0_seams.py tests/web_tests/test_supervisor_s1_cost_gate.py` → **141 passed**。
- S1 回归：`uv run pytest -q tests/agent/test_supervisor_s1_cost_gate.py tests/agent/test_supervisor_s1_loop_external_budget.py tests/benchmark/test_supervisor_s1_cost_compat.py` → **39 passed**。
- 全量 pytest：`uv run pytest -q` → **4704 passed, 10 skipped, 3 failed**（401.97s）。3 个失败均为既有环境问题、与本次改动无关：`tests/agent/memory/test_persistent.py::TestFindScopeRoot::{test_returns_none_for_non_git_dir,test_malformed_git_file_falls_back_to_scan}`（本机 `/tmp/.git` 存在）与 `tests/agent/test_background.py::test_task_output_truncated`（`python3` 子进程输出时序）。

## Final 独立审阅（PASS）

- **审阅者**：独立零记忆 Orca worker（terminal `structworker_d394a660-e580-46bc-9bff-89d411ab7308`，dispatch `ctx_72fd904d4060`，task `task_cf65d4869517`），与实现 worker（Orca session `orca_session_id:e36a5f9d-45cd-4868-8f74-4b3981bffa2c`，manifest author id `worker-self-review-e36a5f9d-45cd-4868-8f74-4b3981bffa2c`）不同。
- **审阅对象**：head `078c9e4d49b4fa6c1e4c5141292d912e899ef672`（含 `6b518f119eb8e2d2ff748db61dbf90d5c9e9e765`）；结论 **PASS**，可作 S3 基线。
- **审阅范围与结论**：确认上一轮 2 项 MEDIUM（SteerWorker/CancelRun 归属独立校验与绑定一致、workflow 归属未知 fail-closed）与 NIT（自有 Worker tool-spill/Bot session ref 归属修正、240 字固定摘要与 `summary_chars` 边界）均已真实修复；实跑 S2 定向 58、核心+S1 1276、Web 141、OpenSpec strict validate 30、witnessloop check 通过；无新 medium+。
- **非阻塞 low/nit 登记（不在本次改动代码，转 S2 已知遗留/后续 issue）**：
  1. `supervisor.summary_chars` 配置未校验 `<=100`（当前仅校验正整数；大于 100 时 Worker 结果摘要可超过设计默认上限 100）。
  2. 真实 workflow 节点创建的 subagent 未绑定 Thread，`workflow_access_error` 归属推断取不到 owner 证据时对所有 Bot（含自有）fail-closed，自有真实 workflow artifact 会被拒绝；需后续持久化 workflow→bot 归属索引或绑定来源。
  3. 部分越权错误体（如 `thread_not_owned`）返回了他 Bot 的 `thread_id` 字段，存在轻微信息暴露；后续可统一脱敏错误载荷。
- **证据绑定**：三份 witnessloop manifest 绑定 `reviewer_run_id=structworker_d394a660-e580-46bc-9bff-89d411ab7308`、`author_run_id=worker-self-review-e36a5f9d-45cd-4868-8f74-4b3981bffa2c`、`review_status=PASS`、`head_sha=078c9e4d49b4fa6c1e4c5141292d912e899ef672`，`building-review.md` 的 `## 闭环出口` 为 `PASS`。

## 遗留 / 未做项（如实登记）

- Final 独立零记忆审阅已完成并 PASS（reviewer `structworker_d394a660-e580-46bc-9bff-89d411ab7308`，dispatch `ctx_72fd904d4060`，task `task_cf65d4869517`）对 head `078c9e4d`（含 `6b518f11`），三份 manifest 已绑定真实审阅证据；3 项非阻塞 low/nit 已在上方「Final 独立审阅」登记为后续 follow-up（`summary_chars` 未校验 <=100；真实 workflow 节点 subagent 非 Thread 绑定导致自有 workflow 恒 fail-closed；错误体携带他 Bot thread_id）。
- 非目标未做：S3 Trigger bus/cron/fs/CI、S4 Watchdog、S5 写事件/审批/WorkflowSpec 编译、常驻 daemon/云端/BYOM/IM；跨进程 Bot 会话/Thread metadata 锁与跨进程 reservation 仍不在本阶段范围（沿用 S1 边界）。
- `worker_inbox_enabled` 默认 False：非 Supervisor 路径保留旧 `RuntimeError` 行为（opt-in 兼容策略，已在 design/spec 记录）；如需全局默认开启需另立变更并更新既有 `test_same_subagent_rejects_concurrent_runs`。
- 真实 LLM 自由文本 Slow Path 质量未做线上调优；Demo 用确定性脚本 LLM 测试化。

## 闭环出口

PASS

Final 独立零记忆审阅（reviewer terminal `structworker_d394a660-e580-46bc-9bff-89d411ab7308`，dispatch `ctx_72fd904d4060`，task `task_cf65d4869517`）对 head `078c9e4d49b4fa6c1e4c5141292d912e899ef672`（含 `6b518f119eb8e2d2ff748db61dbf90d5c9e9e765`）判定 PASS，可作 S3 基线；三份 manifest 已绑定真实审阅证据（review_status=PASS）。
