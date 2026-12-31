# Grill Design Review: supervisor-s2-bot-thread-worker

> **审阅状态：PASS（Final 独立零记忆审阅通过）**
> **独立审阅者**：独立零记忆 Orca worker（terminal `structworker_d394a660-e580-46bc-9bff-89d411ab7308`，dispatch `ctx_72fd904d4060`，task `task_cf65d4869517`），与实现 worker（Orca session `orca_session_id:e36a5f9d-45cd-4868-8f74-4b3981bffa2c`，manifest author id `worker-self-review-e36a5f9d-45cd-4868-8f74-4b3981bffa2c`）不同。
> **审阅对象**：`openspec/changes/supervisor-s2-bot-thread-worker/`（`proposal.md`、`design.md`、`specs/`、`tasks.md`）与 head `078c9e4d49b4fa6c1e4c5141292d912e899ef672`（含 `6b518f119eb8e2d2ff748db61dbf90d5c9e9e765`）；Final 独立审阅结论 **PASS**，可作 S3 基线。
> **基线**：`cbb65de7`（PR #351：S0 #340 / S1 #352 基线）

## Confirmed Decisions

- **决策**: 先实现不可逆点 `Message.source`：`Message` 增加 `source: str = "user"`（含 `inbox`/`trigger`/`watchdog` 常量），`to_dict` 仅对非默认来源写入 `source`，`from_dict` 缺失回退 `user`；所有注入只允许在 `AgentLoop._run` 每轮 iteration 顶部（与 background 注入同址）追加 `Message(role="user", source=...)`，明确禁止在 `on_event` 回调注入以免破坏 tool_call 配对。来源: `agent/message.py:147-208`（现有字段与序列化约定）；`agent/session.py:196/312`（快照 messages.json 经 to_dict/from_dict 往返）；`agent/loop.py:769-785`（现有 iteration 顶部 background 注入点）；issue #339 不可逆点 #1/#3；`design.md` Decision 1/2。
- **决策**: Thread 复用 `RoomLog` 与 `RoomEntry` JSONL（`seq/speaker/kind/text/ts`），不新建第四套日志；通过 `ThreadRoomStoreAdapter` 让现有 `RoomLog` 读写 `<workspace>/.asterwynd/supervisor/threads/<id>.jsonl` 并把 `seen` 游标存回 Thread metadata；Thread 元数据只含 `goal/gate/budget.used(display_cache)/dedupe_key/dedupe_keys/subscriber_mode/worker refs/seen/status`（模型 <200 行），日志只存摘要/ref（≤100 字摘要 + trace 链接 + result_ref），不复制 messages/金额/节点事件；四真相源边界写入 design/规格/架构文档。来源: `agent/team/roomlog.py:1-158`（RoomLog seq/游标/三层有界切片）；`agent/team/store.py:133-176`（RoomEntry JSONL）；`agent/file_lock.py:101-126`（append_jsonl_with_seq 单 allocator）；issue #339「Thread（不新建第四套日志）」与四真相源表；`design.md` Decision 3。
- **决策**: Bot 持久身份落 `<workspace>/.asterwynd/supervisor/bots/<id>.json`（id/name/persona/system_prompt）；Bot 级会话 id `bot-<id>`、`SessionSnapshot.kind="bot_chat"`，经既有 `SessionStore` 落 Bot 专属 sessions 目录并加入内部前缀 `bot-`（hub 隐藏），与项目 run 会话/Worker run 分离；Bot home 记忆落 Bot 专属 memory 目录，用 `PersistentMemory(memory_dir, scope=<project>:bot:<id>, label="bot")`，通过 `ContextBuilder` 的 BotIdentitySource + MemoryIndexSource + ThreadDigestSource 注入，Bot loop 只挂记忆工具（不配 Bash/Edit/Write）。来源: `agent/team/paths.py:45-111`（人设记忆显式目录先例）；`agent/memory/persistent.py:168-223`（显式 memory_dir/scope/label）；`agent/context/sources.py:283-330`（MemoryIndexSource）；`agent/session.py:24-45`（内部会话前缀）；`design.md` Decision 4。
- **决策**: Slow Path Router 每请求新构造、read_only、不写 `router_state.json`；`AgentLoop` 新增 `runtime_tool_defaults: bool = True` 开关，Router 传 `False` 跳过 TodoWrite/Plan/子 agent/Question 自动注册，`ToolRegistry` 只注册恰好 9 个白名单工具（`ListThreads/ReadThread/DispatchWorker/SteerWorker/CancelRun/AskUser/UpdateThread/GetWorkflow/ReadArtifact`）+ 专用只读 permission profile（允许 AGENT_STATE、deny Bash/Edit/Write）；`supervisor.router_model` 非空时浅拷贝基础 LLM 换 model。派发 Worker 时临时 `set_mode_ceiling(None)` 防 Worker 继承 Router 的 READ_ONLY。来源: `agent/loop.py:143-270`（构造期自动注册 todo/subagent/question 工具）；`agent/run_config.py:70-198`（ModePolicy 与 permission profile）；`agent/subagent/context.py:60-67`（mode ceiling）；`agent/subagent/manager.py:1970-1990`（`_parent_mode` 读 ceiling）；issue #339 Router 9 工具白名单；`design.md` Decision 5。
- **决策**: Fast Path 顺序为规则解析（`thread_id`/`/thread <id>`/`@thread:<id>`/明确动作）→ `(source, dedupe_key)` 规范化 `source:key` 的 Thread metadata 持久去重 → `actor_run_id` 匹配已派发 worker run 的自激抑制 → thread 命中直投/写忙 inbox；仅缺 thread_id 的自由文本/需判断请求才调用一次每请求 Router；并发/排队/深度复用 `SubAgentManager` max_active=5 / max_queued_runs=20 / max_depth=3 与 queue_full 语义。来源: issue #339 Fast Path/Slow Path 与「三条不可逆点」；`agent/subagent/manager.py:479-504`（许可证默认值）；`design.md` Decision 6。
- **决策**: Worker 忙时 inbox 采用 opt-in `worker_inbox_enabled`（默认 False 保持既有 `RuntimeError` 测试与回退面；Supervisor 构造置 True），有界 inbox（默认 20，满返回 `queue_full`）；`AgentLoop.inbox_drainer` 只在 iteration 顶部 drain 当前 run inbox 并追加 `Message(source="inbox")`；`SubAgentManager.add_run_listener` 在终态幂等通知；Supervisor listener 将完整结果写 `AgentArtifactStore`（`artifact://agent/worker-<run_id>/result`）、trace 归一化（`run_started → user_message → … → completion`）原子写 `.asterwynd/traces/<run_id>.json`、Thread 只追加 ≤100 字摘要 + trace 链接并更新 refs/budget display cache；取消/超时/失败都写对应状态摘要与 trace；Router/Worker 共享 S1 `CostLedger` 且日预算超限不调 provider。来源: `agent/subagent/manager.py:972-1102`（run_subagent 忙时 raise）；`agent/artifact_store.py:175-232`（AgentArtifactStore）；`web/session_trace.py:46-80`（trace 原子写先例）；`agent/cost_tracker.py:540-620`（日预算预扣/拒绝）；issue #339 Worker/结果回写要求；`design.md` Decision 7/8。
- **决策**: 配置新增 `supervisor` 顶部段（`enabled` 默认 false 回退、`router_model`、`router_max_iterations`、`summary_chars`、`max_inbox_items`），严格类型解析（bool/非正数/null 拒绝）；Web/CLI 懒导入 `agent.supervisor`，默认禁用时 Web 返回 403 `supervisor_disabled`、CLI 报错；`asterwynd supervisor` 子命令与 `/api/supervisor/*` 作为最小可用入口。来源: issue #339 回退开关 `supervisor.enabled=false` 与懒导入要求；`agent/config.py` 既有配置严格解析模式；`design.md` Decision 9。

## Open Questions

无

## User Confirmation

无（本 change 设计边界由主控任务书、issue #339/#353 与上列 Confirmed Decisions 明确；无需用户额外停轮裁决的 Open Question。）

## Final 独立审阅（PASS）

- **审阅者**：独立零记忆 Orca worker（terminal `structworker_d394a660-e580-46bc-9bff-89d411ab7308`，dispatch `ctx_72fd904d4060`，task `task_cf65d4869517`），与实现 worker（Orca session `orca_session_id:e36a5f9d-45cd-4868-8f74-4b3981bffa2c`，manifest author id `worker-self-review-e36a5f9d-45cd-4868-8f74-4b3981bffa2c`）不同。
- **审阅对象**：head `078c9e4d49b4fa6c1e4c5141292d912e899ef672`（含 `6b518f119eb8e2d2ff748db61dbf90d5c9e9e765`）；结论 **PASS**，可作 S3 基线。
- **复核记录**：设计决策与实现一致；实跑 S2 定向 58、核心+S1 1276、Web 141、OpenSpec strict validate 30、witnessloop check 通过；无新 medium+。
- **证据绑定**：三份 manifest 绑定 `reviewer_run_id=structworker_d394a660-e580-46bc-9bff-89d411ab7308`、`author_run_id=worker-self-review-e36a5f9d-45cd-4868-8f74-4b3981bffa2c`、`review_status=PASS`。

## 自审说明（历史，非独立审阅）

- 上述 `Confirmed Decisions` 为 worker 按 grilling 等价标准完成的 design 自审准备记录；现已由 Final 独立零记忆审阅复核通过并绑定真实独立审阅证据。
