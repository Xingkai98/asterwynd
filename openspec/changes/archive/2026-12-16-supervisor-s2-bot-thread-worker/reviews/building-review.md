# Building Review: supervisor-s2-bot-thread-worker

> **审阅状态：待独立零记忆审阅（self-review only，非 PASS）**
> **自审者**：实现 worker（Orca session `orca_session_id:e36a5f9d-45cd-4868-8f74-4b3981bffa2c`，task `task_4a9e89bbe1d9`，dispatch `ctx_eefae1d4d2ed`）。
> **说明**：独立审阅由主控的零记忆 reviewer 执行；本报告逐项自审与回归结果如实记录，**不伪造独立审阅 PASS**。三份 witnessloop manifest 当前为 `review_status=pending-independent-review` 且 `reviewer_run_id == author_run_id`（self-review id）；待主控独立审阅完成后由审阅证据绑定环节替换真实 reviewer/结论。
> **审阅对象**：working tree（基线 `cbb65de7` 之上的 S2 实现、规格、测试与文档）。

## 逐任务验证（self-review）

| 任务 | 验证证据 |
|------|----------|
| 1.1–1.5 规格与设计 | `proposal.md`（Change Type/Why/What Changes/Capabilities/RIR full/Impact Analysis/Non-Goals）、`design.md`（D1–D9/四真相源边界/Risks/Testing）、`specs/{supervisor,agent-runtime,configuration,subagents,cli,web-ui}/spec.md`；`reviews/grill-design.md` 7 条 Confirmed Decisions + 无未决 Open Question；`reviews/grill-adversarial.md` 8 条自审对抗项。 |
| 2.1 Message.source 与 inbox | `tests/supervisor/test_s2_message_and_inbox.py`（7 passed）：默认 user、非默认 source roundtrip、SessionStore 往返保留 user/inbox/trigger/watchdog、旧缺省回退 user；iteration 顶部注入与 assistant tool_call/tool 相邻配对；Worker busy `inbox_queued` + loop drain `source=inbox`；inbox 满 `queue_full`；默认关闭仍 raise。 |
| 2.2 Thread + RoomLog | `tests/supervisor/test_s2_thread_roomlog.py`（6 passed）：metadata 跨重开持久（goal/gate/budget.used/dedupe_key/subscriber_mode/worker refs/seen/status）、RoomEntry JSONL 形状+seq 连续、per-member 游标与非干扰、RoomLog 三层有界注入/earlier/current、≤100 摘要+trace 链接+refs-only metadata、dedupe 持久、非法值拒绝。 |
| 2.3 Router 白名单 | `tests/supervisor/test_s2_router.py`（4 passed）：9 工具名精确集合、无 Bash/Edit/Write、每次构建不同 loop、无 `router_state.json`、`router_model` clone 不改 base、List/Read/Update/AskUser/ReadArtifact/GetWorkflow 行为。 |
| 2.4 Bot 身份/会话/记忆 | `tests/supervisor/test_s2_bot.py`（6 passed）：disabled 回退；Bot 身份跨重启；Bot 级 SessionStore `bot-<id>`/`kind=bot_chat` 独立于项目会话并 resume；SaveMemory 经工具写入 Bot home 记忆、重启后 ContextBuilder 注入 `## Bot Identity` + `## Bot Memory`；Bot 间隔离；Bot context 注入有界 Thread 摘要。 |
| 2.5 配置与 CLI | `tests/supervisor/test_s2_config.py`（8 passed）默认值/解析/非法拒绝；`tests/supervisor/test_s2_cli.py`（2 passed）create-bot/bots/threads JSON 与 disabled 报错。 |
| 2.6 E2E | `tests/supervisor/test_s2_e2e.py`（9 passed）：Slow Path Demo（修 test_x→Thread→1 Worker Read 工具→≤100 摘要+trace 链（run_started/user_message/tool_call/tool_result/completion）+result_ref 全文+ledger 记账）；Fast Path 第二/三条不增 Router 调用；并发 inbox_queued/drain；dedupe/actor 抑制/重启持久化；取消/超时/失败；S1 日预算拒绝（Router 与 Worker 路径均不调 provider）；SteerWorker；5/20/3 许可证。 |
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

## 验证结果（实际执行）

- 新增定向：`uv run pytest -q tests/supervisor tests/web_tests/test_supervisor_s2_web.py` → **45 passed**。
- 核心回归：`uv run pytest -q tests/agent/test_message.py tests/agent/test_session.py tests/agent/test_loop.py tests/agent/subagent tests/agent/test_config.py tests/agent/team` → **1237 passed**。
- Web 回归：`uv run pytest -q tests/web_tests/test_session.py tests/web_tests/test_server.py tests/web_tests/test_followup_queue.py tests/web_tests/test_supervisor_s1_cost_gate.py tests/web_tests/test_supervisor_s0_seams.py` → **141 passed**（18 warnings）。
- S1 回归：`uv run pytest -q tests/benchmark/test_supervisor_s1_cost_compat.py tests/agent/test_supervisor_s1_cost_gate.py tests/agent/test_supervisor_s1_loop_external_budget.py` → **39 passed**。
- OpenSpec strict validate：`npx --yes @fission-ai/openspec@1.4.1 validate --all --strict` → **31 passed, 0 failed**。
- Benchmark smoke：`uv run asterwynd benchmark-gate benchmarks/tasks/gate-smoke --source-repo . --runs-dir /tmp/benchmark-gate-s2 --baseline benchmarks/baseline.json --require-baseline --skip-p95` → **PASS**（success_rate 1.0000）。
- 全量 pytest：`uv run pytest -q` → **4692 passed, 10 skipped, 3 failed**（422.86s）。3 个失败均为既有环境问题、与本次改动无关：`tests/agent/memory/test_persistent.py::TestFindScopeRoot::{test_returns_none_for_non_git_dir,test_malformed_git_file_falls_back_to_scan}` 因本机 `/tmp/.git` 存在、`tests/agent/test_background.py::test_task_output_truncated` 因 `python3` 子进程输出时序（S1 基线同样记录这 3 条既有环境失败）。全量运行后补的最终小补丁（inbox trace 步骤、source 传播、空 worker 回滚、resume source 测试）已定向复跑：新增 45 passed、message/loop/session/encoding 106 passed、subagent manager/concurrency 81 passed。
- 瘦项目规则 checker（预期红因）与 witnessloop check（预期红因）：deviation 如下——`building-review.md` 的 `## 闭环出口` 保持「待独立审阅（非 PASS）」且 manifest 为 `review_status=pending-independent-review` / self-review id，按仓库规则未伪造 PASS；因此 `check_openspec_artifacts` 在归档点会报 building review 出口非 PASS，`witnessloop check` 会报审阅者与作者相同（self-review）。这是等待主控独立零记忆审阅的诚实状态，不代表代码/测试失败。

## 遗留 / 未做项（如实登记）

- 独立零记忆审阅尚未执行：三份 manifest 为 pending-independent-review，等待主控 zero-memory reviewer 复核后绑定真实 reviewer/结论。
- 非目标未做：S3 Trigger bus/cron/fs/CI、S4 Watchdog、S5 写事件/审批/WorkflowSpec 编译、常驻 daemon/云端/BYOM/IM；跨进程 Bot 会话/Thread metadata 锁与跨进程 reservation 仍不在本阶段范围（沿用 S1 边界）。
- `worker_inbox_enabled` 默认 False：非 Supervisor 路径保留旧 `RuntimeError` 行为（opt-in 兼容策略，已在 design/spec 记录）；如需全局默认开启需另立变更并更新既有 `test_same_subagent_rejects_concurrent_runs`。
- 真实 LLM 自由文本 Slow Path 质量未做线上调优；Demo 用确定性脚本 LLM 测试化。

## 闭环出口

待独立审阅（self-review only，非 PASS；等待主控 zero-memory reviewer 复核并绑定真实证据）
