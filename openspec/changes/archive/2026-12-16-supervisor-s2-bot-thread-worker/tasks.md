## 1. 规格与设计

- [x] 1.1 关联 issue #353（父路线 #339），完成 proposal/design，定义 S2 范围、边界、启动前基线（cbb65de7）与 Non-Goals（不做 S3–S5/daemon/Trigger/Watchdog）。
- [x] 1.2 编写 `specs/supervisor/spec.md`（Bot 身份/会话/home 记忆、Thread+RoomLog 与真相源边界、Router 9 工具/每请求 read_only、Fast Path 去重/自激抑制/排队、Worker inbox/摘要/trace/取消超时失败/预算、端到端 Demo）与 modified specs（`agent-runtime`/`configuration`/`subagents`/`cli`/`web-ui`）。
- [x] 1.3 完成 grilling 等价设计追问记录 `reviews/grill-design.md`（≥3 条 Confirmed Decisions 含证据，Open Questions 记录确认/待独立审阅状态）。
- [x] 1.4 完成设计阶段对抗验证记录 `reviews/grill-adversarial.md`（自审批次，如实标注待独立零记忆审阅）。
- [x] 1.5 维护 `## Reference Implementation Research`（full/enabled，findings 与 design impact 完整）和 `## Impact Analysis`。

## 2. 测试先行

- [x] 2.1 新增 `tests/supervisor/test_s2_message_and_inbox.py`：`Message.source` 默认/roundtrip/SessionStore 往返；iteration 顶部注入与 tool_call 配对；Worker inbox 忙时不 raise、queue_full、loop drain `source=inbox`；默认关闭仍 raise。
- [x] 2.2 新增 `tests/supervisor/test_s2_thread_roomlog.py`：Thread 元数据持久化、RoomLog schema/seq/游标/三层有界注入、≤100 摘要与 refs-only metadata、dedupe 持久、非法元数据拒绝。
- [x] 2.3 新增 `tests/supervisor/test_s2_router.py`：9 工具精确白名单/无 Bash/Edit/Write、每请求新 loop 与无 router_state.json、router_model clone、工具行为。
- [x] 2.4 新增 `tests/supervisor/test_s2_bot.py`：disabled 回退、Bot 身份重启保留、Bot 级 SessionStore 独立与 resume、home 记忆跨重启注入、Bot 隔离、Thread 摘要注入。
- [x] 2.5 新增 `tests/supervisor/test_s2_config.py` 与 `test_s2_cli.py`：配置默认/解析/非法拒绝；CLI 创建/列表/threads/禁用报错。
- [x] 2.6 新增 `tests/supervisor/test_s2_e2e.py`：Slow Path Demo（Router→Thread→Worker→摘要+trace+result_ref+ledger）、Fast Path 第二/三条不调 Router、并发 inbox、dedupe/actor 抑制/重启持久化、取消/超时/失败、S1 日预算、SteerWorker、5/20/3 许可证。
- [x] 2.7 新增 `tests/web_tests/test_supervisor_s2_web.py`：默认 403 disabled、Bot CRUD/chat/messages/wait/Thread 查询、Fast Path 不增 Router、web.server 懒导入子进程断言。

## 3. 实现

- [x] 3.1 `agent/message.py`：新增 `source` 字段与 `MESSAGE_SOURCE_*` 常量；非默认来源写入 `to_dict`，`from_dict` 缺省回退 user 保留旧快照兼容。
- [x] 3.2 `agent/session.py`：新增 `KIND_BOT_CHAT`、`BOT_SESSION_PREFIX="bot-"` 并纳入内部会话前缀。
- [x] 3.3 `agent/loop.py`：新增 `runtime_tool_defaults` 开关（Router 用于精确白名单）与 `inbox_drainer`；仅在 `_run` iteration 顶部 drain 并追加 `Message(role="user", source=...)`，不在 on_event 注入。
- [x] 3.4 `agent/subagent/manager.py`：新增 `WorkerInboxItem`/`worker_inbox_enabled`/有界 inbox API/`drain_worker_inbox_for_run`、`run_subagent` 忙时 opt-in 写 inbox 返回 `inbox_queued`/`queue_full`、`add_run_listener` 幂等终态通知、`_build_subagent_loop` 接 inbox_drainer。
- [x] 3.5 `agent/config.py` + `asterwynd.example.yaml`：新增 `SupervisorConfig`/顶层 `supervisor` 严格解析与示例（默认 disabled、routes/summary/max_inbox、bool/非正数/null 拒绝）。
- [x] 3.6 新增 `agent/supervisor/`：`models.py`（Bot/Thread 元数据/Request）、`paths.py`、`store.py`（持久化+ThreadRoomStoreAdapter）、`threads.py`（RoomLog 复用/有界摘要/游标/read_thread/dedupe）、`bot.py`（BotIdentitySource/ThreadDigestSource/BotSession/home memory）、`tools.py`（9 工具白名单+RouterContext）、`router.py`（每请求 read_only loop + router_model clone）、`service.py`（Bot/路由 Fast-Slow/Worker 派发/inbox/listener/trace+result_ref/预算/API）。
- [x] 3.7 `agent/main.py`：新增 `supervisor` CLI 子命令（懒导入、禁用报错）。
- [x] 3.8 `web/server.py`：新增 `/api/supervisor/*` 路由与按 workspace 服务缓存（懒导入、默认 403、共享 CostLedger）。
- [x] 3.9 文档：更新 `docs/architecture.md`、`README.md`/`README_EN.md`（同步）、`openspec/project.md` 能力域与正式规格 `openspec/specs/`；确认 backlog 不残留已归档 change。

## 4. 验证

- [x] 4.1 运行新增测试：`uv run pytest -q tests/supervisor tests/web_tests/test_supervisor_s2_web.py`。
- [x] 4.2 运行相关回归：`tests/agent/test_message.py`、`tests/agent/test_session.py`、`tests/agent/test_loop.py`、`tests/agent/subagent`、`tests/agent/team`、`tests/agent/test_config.py`、相关 web tests。
- [x] 4.3 运行全量 `uv run pytest -q` 并记录真实结果。
- [x] 4.4 运行 `npx --yes @fission-ai/openspec@1.4.1 validate --all --strict`。
- [x] 4.5 运行 `uv run python scripts/check_openspec_artifacts.py --base-ref origin/master --require-base`（独立审阅 pending 时的预期红因如实记录）。
- [x] 4.6 运行 `witnessloop check --base origin/master --head HEAD`（self-review/pending manifest 时的预期红因如实记录，不伪造独立审阅）。
- [x] 4.7 运行 benchmark smoke（gate-smoke，`--skip-p95`）确认 coding-agent 主路径不受影响。

## 6. S2 独立审阅 CHANGES_REQUESTED 修复（2026-12-16）

- [x] 6.1 [HIGH] `SubAgentManager` 终态收尾确定性 drain inbox 并创建同 session 后续 run（`Message(source="inbox")`、保持 depth/parent、预算准入失败落明确终态并通知 listener）；`SupervisorService.wait_for_thread` 循环等待提升出的后续 run；新增 `end_turn` 回归测试并移除依赖 `max_tokens` 的掩盖性测试（`tests/supervisor/test_s2_message_and_inbox.py`、`test_s2_e2e.py`）。
- [x] 6.2 [MEDIUM] Router 9 工具按 `RouterContext.bot_id` 做 Thread/Worker/Artifact/Workflow 归属鉴权（`get_owned_thread` + service 层 bot_id 校验 + artifact/workflow ownership），越权返回明确错误且不读/改/取消；补跨 Bot 拒绝测试（`tests/supervisor/test_s2_router.py`）。
- [x] 6.3 [MEDIUM] `BotSession` 增加 per-Bot `asyncio.Lock` 串行化同进程并发 `bot_chat`；补并发保序/快照完整测试；跨进程风险写入 design/docs 非目标。
- [x] 6.4 [NIT] Thread 日志 `text` 加 `THREAD_LOG_TEXT_LIMIT=240` 有界摘要（完整任务保留在 Worker transcript）；`explicit_action` 仅允许 dispatch/steer/cancel（未知 `unknown_action`、缺 thread_id `missing_thread_id`）；`cancel` 写日志并附加 dedupe；`/thread <id>`/`@thread:<id>` 无正文返回 `empty_message` 不派发命令前缀；补 `tests/supervisor/test_s2_routing_nit.py`。
- [x] 6.5 同步 `openspec/specs/supervisor/spec.md`、design/proposal/architecture 与 `workflow-events.jsonl` 受保护路径事件；按最终 head 重建三份 S2 manifest，保持如实 `pending-independent-review`（不伪造独立审阅）。
- [x] 6.6 重跑新增/核心/Web/S1 回归、全量 pytest、OpenSpec strict validate、瘦 checker（pending exit 预期红因）与 witnessloop check 并如实记录。

## 7. S2 final 独立复审 CHANGES_REQUESTED 修复（2026-12-16）

- [x] 7.1 [MEDIUM] `SupervisorService.resolve_owned_worker_target`：`thread_id` 与 `subagent_id` 独立按当前 Bot 校验且必须绑定同一 Thread（`thread_not_owned` / `thread_subagent_mismatch`）；`steer_worker`/`cancel_run` 启用；补自有 thread + 他 Bot subagent 与跨 thread 绑定拒绝测试（`test_s2_router.py::test_steer_cancel_reject_cross_bot_subagent_even_with_own_thread`）。
- [x] 7.2 [MEDIUM] `workflow_access_error` 归属无法判定（调度器未注册/重启/无 owner 证据）改为 fail-closed（`workflow_ownership_unavailable`，artifact 返回 `artifact_not_owned` + `forbidden=true` + reason），并允许/拒绝规则补测试（`test_s2_router.py::test_workflow_artifact_access_fails_closed_when_scheduler_unregistered`）。
- [x] 7.3 [NIT] `artifact_owned_by_bot` 允许自有 Worker run scope（`artifact://agent/<run_id>/...` 即 tool-spill ref）与自有 Bot session scope，其他 Bot 拒绝（`test_s2_router.py::test_own_worker_spill_artifact_allowed_and_other_bot_denied`）；澄清并测试固定常量 `THREAD_LOG_TEXT_LIMIT=240` 与 `supervisor.summary_chars`（仅 Worker 结果摘要）的界限（`test_s2_routing_nit.py::test_summary_chars_only_caps_worker_result_not_fixed_thread_log_limit`，config/example/spec/design/architecture 说明）。
- [x] 7.4 同步正式规格/design/proposal/architecture/workflow-events；按最终内容 head 重建三份 manifest 并保持如实 `pending-independent-review`；重跑定向/核心/全量与仓库检查并如实记录。

## 5. 审阅与收尾

- [x] 5.1 worker 自审修复并记录 `reviews/building-review.md`（逐任务验证与自审）；Final 独立零记忆审阅（reviewer terminal `structworker_d394a660-e580-46bc-9bff-89d411ab7308`，dispatch `ctx_72fd904d4060`，task `task_cf65d4869517`，与实现 worker 不同）已对 head `078c9e4d`（含 `6b518f11`）判定 PASS，`## 闭环出口` 为 PASS，三份 manifest 已绑定真实独立审阅证据（`review_status=PASS`）。
- [x] 5.2 同步 `openspec/specs/supervisor/spec.md` 与 modified specs（agent-runtime/configuration/subagents/cli/web-ui）并写入 `workflow-events.jsonl` 受保护路径事件。
- [x] 5.3 归档 change 到 `openspec/changes/archive/2026-12-16-supervisor-s2-bot-thread-worker/`，确认 backlog 不引用已归档 change。
- [x] 5.4 用归档目录名生成 grill / grill-adversarial / building 三份 witnessloop 形态 manifest；Final 独立审阅 PASS 后绑定真实 reviewer id（`structworker_d394a660-e580-46bc-9bff-89d411ab7308`）、实现 worker author id 与 `review_status=PASS`、`head_sha=078c9e4d...`。
- [ ] 5.5 (post-merge) PR 合入后为 issue #353 补完成说明 comment 并关闭，确认本地 master 快进、active change 目录不存在、backlog 干净。

## 8. Final 独立审阅证据绑定（2026-12-16）

- [x] 8.1 Final 独立零记忆 Orca worker（terminal `structworker_d394a660-e580-46bc-9bff-89d411ab7308`，dispatch `ctx_72fd904d4060`，task `task_cf65d4869517`，与实现 worker `worker-self-review-e36a5f9d-45cd-4868-8f74-4b3981bffa2c` 不同）对 head `078c9e4d49b4fa6c1e4c5141292d912e899ef672`（含 `6b518f11`）完成 Final 独立审阅并判定 **PASS**，可作 S3 基线。
- [x] 8.2 三份 review 文档（`grill-design.md` / `grill-adversarial.md` / `building-review.md`）如实记录真实审阅者、审阅对象、复核范围与 PASS 结论；`building-review.md` 的 `## 闭环出口` 改为 `PASS`；三份 manifest 绑定真实 reviewer/author/`review_status=PASS`/`head_sha=078c9e4d...`（本次不改代码逻辑）。
- [x] 8.3 如实登记 3 项非阻塞 low/nit 为 S2 已知遗留/后续 follow-up issue：`supervisor.summary_chars` 未校验 `<=100`；真实 workflow 节点 subagent 非 Thread 绑定导致自有 workflow 恒 fail-closed；越权错误体携带他 Bot `thread_id`。
- [x] 8.4 运行 `uv run python scripts/check_openspec_artifacts.py --base-ref origin/master --require-base` 与 `witnessloop check --base origin/master --head HEAD` 均 exit 0。
