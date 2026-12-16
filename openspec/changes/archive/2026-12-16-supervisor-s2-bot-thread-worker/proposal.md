# Proposal: Supervisor S2 — Bot + Thread + Supervisor Router + 单 Worker

关联 issue：[#353](https://github.com/Xingkai98/asterwynd/issues/353)（S2 跟踪入口）；父路线：[#339](https://github.com/Xingkai98/asterwynd/issues/339)（Super-agent 改造 S0–S5）。基线：分支 `supervisor-s0-seams/2026-12-15` head `cbb65de7`（PR #351：S0 #340 与 S1 #352 已完成并通过独立审阅）。S2 在 v1 Personal Agent 范围（主人确认）内实现 Bot 持久身份/会话、Thread 元数据 + RoomLog 复用、每请求构造的 read_only Supervisor Router（9 工具白名单）、复用 `SubAgentManager` 的单 Worker + Worker inbox，以及可运行的端到端 Demo。

## Change Type

- primary: feature
- secondary: []

## Why

S0 补齐了会话 follow-up 排队与 Web run trace 落盘；S1 补齐了 ledger `ts`、Web 记账、全局 USD 日预算与 `_call_llm` 前 preflight。但 #339 指出的「三条不可逆点」中第一条仍未落地，Personal Agent v1 也缺少「用户面对一个持久 Bot，Bot 拥有 Thread 并在项目里委托单个 Worker」的最小闭环：

1. **`Message` 没有来源字段（不可逆点 #1）**：`agent/message.py` 的 `Message` 只有 role/content 等字段。S3 inbox 以 `role=user` 注入并落盘后与真人消息永久不可区分，resume 会把注入伪指令当用户指令执行；必须在任何注入出现之前给 `Message` 加 `source`（默认 `user`，含 `inbox`/`trigger`/`watchdog`），并保证持久化/resume 往返保留。
2. **`SubAgentManager` 忙时直接 `raise RuntimeError`**：同一 Worker 已有 active run 时 `run_subagent` 拒绝而不是排队到 inbox；`AgentLoop` 也没有 iteration 顶部注入 inbox 的通道（只有 background 注入同址）——这正是 #339 要求复用 `AgentLoop._run` iteration 顶部、禁止在 `on_event` 回调注入的接缝。
3. **没有 Thread 元数据层，也没有 Bot 级持久身份/会话**：群聊板块已有 `RoomLog`（seq、per-member 游标、有界注入）与 `TeamStore`，但 Thread 需要 goal/gate/budget.used/dedupe_key/subscriber_mode/worker refs 的轻量元数据，不应新建第四套日志；Bot 需要跨 run/重启保留 id/name/persona/system prompt/home 记忆与 Bot 级 `SessionStore` 会话，区别于项目 run 与 Worker run。
4. **没有按请求构造的 Supervisor Router**：需要 read_only、不配 Bash/Edit/Write、工具白名单恰好 9 个（`ListThreads`/`ReadThread`/`DispatchWorker`/`SteerWorker`/`CancelRun`/`AskUser`/`UpdateThread`/`GetWorkflow`/`ReadArtifact`）、轻量模型 `supervisor.router_model`，且不落 `router_state.json`（状态可由 thread log 重建）；Fast Path 覆盖 thread 命中直投/明确映射/规则路由，带 `(source, dedupe_key)` 去重、`actor_run_id` 自激抑制、超限排队；Router 只在缺 thread_id/自由文本/冲突时调用。
5. **Worker 结果回写与可回放 trace 不完整**：Worker 需以 ≤100 字摘要 + trace 链接回写 Thread/Bot，详情走 `result_ref`（父上下文不淹），支持取消/超时/失败，尊重 S1 的预算/日闸/记账，每个 Worker/run 产出可离线回放 trace；本阶段交付可测试的端到端 Demo（投「修 test_x」→ 建/复用 Thread → 派 1 Worker → 跑完 → 摘要+trace；并覆盖同 Bot 第二条消息/并发 inbox/去重/重启持久化）。

## What Changes

1. **`Message.source`（不可逆点 #1）**
   - `Message` 新增 `source: str = "user"` 字段；导出常量 `MESSAGE_SOURCE_USER/INBOX/TRIGGER/WATCHDOG`；`to_dict` 对非默认 source 写入 `"source"`，`from_dict` 缺省回退 `user`（旧会话兼容）；session snapshot / resume 往返保留来源。
   - inbox 注入只发生在 `AgentLoop._run` 每轮 iteration 顶部（与 background 注入同址，`agent/loop.py`），禁止在 `on_event` 回调注入，不破坏 tool_call 配对（不注入 assistant/tool 链中间）。
2. **Thread 元数据 + 复用 RoomLog**
   - 新增 `agent/supervisor/` 包（懒导入）：`models.py`（`Bot`、`Thread` 元数据：id/bot_id/goal/gate/budget.used 展示缓存/dedupe_key/subscriber_mode/worker refs/seen/status；<200 行元数据模型）、`store.py`（workspace 级 `.asterwynd/supervisor/` 持久化 + `ThreadRoomStoreAdapter`）、`threads.py`（`ThreadManager` 驱动现有 `RoomLog`：seq、per-member 游标、首见/增量/往轮三层有界注入、`render_lines`、queued 语义）。
   - Thread 日志复用 `RoomEntry` JSONL 形状（`seq/speaker/kind/text/ts`）与 S1 `append_jsonl_with_seq` 单 allocator 文件锁；不新建第四套日志。Thread 只存归属与摘要/ref（worker summary ≤100 + trace 链接 + result_ref/trace_ref），不复制 messages/金额/节点事件；`budget.used` 是展示缓存，金额真相源是 `CostLedger`。明确四真相源边界：SessionStore（transcript 唯一权威）、WorkflowStore（单图节点事件）、ledger.jsonl（金额唯一权威）、Thread（RoomLog 承载，只存归属与决策/摘要/ref）。
3. **Bot 级持久身份、持久会话与 home 记忆**
   - Bot 持久记录 `id/name/persona/system_prompt/created_at/updated_at` 落 `<workspace>/.asterwynd/supervisor/bots/<id>.json`，跨 run/进程重启保留；Bot 级会话 id 为 `bot-<id>`（`SessionSnapshot.kind="bot_chat"`，内部前缀 `bot-` 从普通 hub 隐藏），经既有 `SessionStore` 落 `<workspace>/.asterwynd/supervisor/bots/<id>/sessions/`，与项目 run session、Worker run 分离。
   - Bot home 记忆落 `<workspace>/.asterwynd/supervisor/bots/<id>/memory/`，复用 `PersistentMemory`（显式 `memory_dir`/`scope`/label `bot`），通过既有 `MemoryIndexSource` 注入到 `ContextBuilder`（与 `BotIdentitySource`、有界 `ThreadDigestSource` 同用 `ContextBuilder`）；Bot 级 loop 注册 `SaveMemory/RecallMemory/SearchMemory/ResolveMemoryConflict` 读写同一 bot home memory。
   - 提供最小可用入口：CLI `asterwynd supervisor {create-bot,bots,bot-chat,send,threads,thread-show}` 与 Web API `/api/supervisor/bots*`、`/api/supervisor/threads*`；重启/新进程后 Bot 身份与 thread 记录仍在。
4. **Supervisor Router（Slow Path）与 Fast Path**
   - `SupervisorRouter` 每请求构造、不落 `router_state.json`；`AgentLoop` 以 `read_only` + `runtime_tool_defaults=False` 运行，`ToolRegistry` 只注册恰好 9 个 Router 工具（无 Bash/Edit/Write/编码工具）；`supervisor.router_model` 绑定轻量模型（空则复用基础模型），支持 `router_max_iterations`。
   - 9 工具：`ListThreads`、`ReadThread`、`DispatchWorker`、`SteerWorker`、`CancelRun`、`AskUser`、`UpdateThread`、`GetWorkflow`、`ReadArtifact`；工具按 per-request `RouterContext` 绑定，动作经 `SupervisorService` 落 Thread/Worker，无持久 router 状态。
   - Fast Path（程序化）：请求带 `thread_id` / `/thread <id>` / `@thread:<id>` / 明确动作直接路由到 Thread 的 Worker（空闲则新 run、忙则写 Worker inbox 并返回 `queued=true`，不调用 Router）；`(source, dedupe_key)` 去重（持久在 Thread metadata，命中返回 `duplicate` 不调 LLM）；`actor_run_id` 自激抑制（命中已派发 worker run id 返回 `suppressed`）；超限沿用 `SubAgentManager` 许可证 max_active 5 / max_queued_runs 20 / max_depth 3 的排队/`queue_full` 语义。Slow Path 仅在缺 thread_id / 自由文本 / 冲突时调用一次 Router。
5. **Worker 复用 SubAgentManager + Worker inbox + 结果回写**
   - `SubAgentManager` 增加可选 `worker_inbox_enabled`（默认 False 保持既有非 supervisor 路径/测试行为；Supervisor 构造时置 True）：同一 Worker 忙时不再 `raise`，改为写入有界 inbox（默认 20，与 `max_queued_runs` 对齐；满返回 `queue_full`），由运行中 `AgentLoop._run` 每轮 iteration 顶部 drain 成 `Message(role="user", source="inbox")`（与 background 注入同址）。`AgentLoop` 新增 `inbox_drainer` 构造参数与 `runtime_tool_defaults` 开关（Router 用 False 保证 9 工具白名单精确）。
   - Worker 结果回写：Worker 终态 listener 把完整结果落 `AgentArtifactStore`（`artifact://agent/worker-<run_id>/result` 作为 `result_ref`）、trace 归一化后原子落 `<workspace>/.asterwynd/traces/<run_id>.json`（最小链 `run_started → user_message → … → completion`，含工具调用/结果步骤），Thread 仅追加 ≤100 字摘要 + trace 链接并更新 worker refs/budget display cache；父上下文/Thread 不复制全文，详情经 `ReadArtifact`/`result_ref` 读取。
   - 支持取消（`CancelRun`/`cancel_run`）、超时（`timeout_s` → run `max_time_s`，超时记 `budget_exceeded`）、失败（`failed`）并在 Thread 写对应状态摘要与 trace；Worker/Router 复用 S1 共享 `CostLedger`，遵守日预算 preflight/reserve/记账（超限在 Thread/返回体给出结构化 `budget_exceeded` 原因且不调 provider）。
6. **配置、回退与文档**
   - 新增顶层 `supervisor` 配置（`enabled` 默认 false = 回退开关、`router_model`、`router_max_iterations`、`summary_chars`、`max_inbox_items`），严格解析；`web/server.py` 与 `agent/main.py` 仅按需懒导入 `agent.supervisor`；`supervisor.enabled=false` 时 Web API 返回 `supervisor_disabled`（403）、CLI 报错退出，既有行为不变。
   - 更新 `asterwynd.example.yaml`、`docs/architecture.md`、`README.md`/`README_EN.md`（同步）与 OpenSpec 规格；新增 `tests/supervisor/` 与 `tests/web_tests/test_supervisor_s2_web.py`。
   - 明确不做：S3 Trigger bus/cron/fs/CI 源、S4 Watchdog、S5 写事件/审批/WorkflowSpec 编译、daemon/云端/BYOM/IM、常驻 Router/Trigger、第四套日志、跨进程 Router 状态。

## Capabilities

### New Capabilities

- `supervisor`: Bot 持久身份/会话/home 记忆、Thread 元数据 + RoomLog 复用与真相源边界、Fast/Slow 路由（9 工具 read_only Router + 去重/自激抑制/超时排队）、Worker inbox/结果回写/trace、CLI 与 Web API 入口。

### Modified Capabilities

- `agent-runtime`: `Message.source` 字段与持久化/resume 语义；`AgentLoop` iteration 顶部 inbox 注入与 `runtime_tool_defaults` 白名单开关。
- `configuration`: 顶层 `supervisor` 配置段（默认关闭回退开关、router_model 等）严格解析。
- `subagents`: `worker_inbox_enabled` 忙时 inbox 排队语义（opt-in 保持旧行为）与终态 listener。
- `cli`: `asterwynd supervisor` 子命令。
- `web-ui`: `/api/supervisor/*` Bot/Thread/消息入口（懒导入、默认禁用）。

## Reference Implementation Research

- research_tier: full
- status: enabled
- reason: S2 是跨 AgentLoop / Message 协议 / 子 agent 调度 / 持久会话 / 记忆 / CLI / Web 的架构级改造，且包含不可逆协议点 `Message.source` 与设计 grill + 对抗环；需要参考既有 RoomLog/SessionStore/SubAgentManager 实现与业界「personal agent / supervisor + worker inbox / thread 记忆」公开模式，避免造出第四套日志或破坏 tool_call 配对。
- research questions:
  1. 谁应该是 Thread 的日志权威，如何复用现有 `RoomLog` 的 seq/游标/有界注入而不引入第四套日志？Thread 元数据最小集与四真相源边界怎么划？
  2. Bot 级持久身份/会话/home 记忆如何复用现有 `SessionStore` / `PersistentMemory` / `ContextBuilder`，并与项目 run 会话和 Worker run 隔离？
  3. Supervisor Router 如何做到 read_only 精确 9 工具白名单、每请求无状态、轻量模型绑定，并防止在 read-only Router 上下文内派发的 Worker 被 mode ceiling 钳成只读？
  4. 运行中 Worker 如何接收后续指令（inbox）而不破坏 tool_call 配对？如何复用 `SubAgentManager` 许可证并把结果以 ≤100 字摘要 + trace 链接回写 Thread，详情走 result_ref？
  5. 本仓现有代码与上述模式的差距，哪些在 S2 以最小改动落地、哪些必须留给 S3–S5？
- findings:
  1. **现有接缝**：`agent/team/roomlog.py` 已提供 `RoomLog` 的 seq、per-member 持久游标、三层有界切片（首见 12/增量 24/往轮 8）与 `render_lines`；`agent/team/store.py` 的房间日志以 `RoomEntry` JSONL 落盘；`agent/session.py` 的 `SessionStore`/`SessionSnapshot` 已有稳定会话快照与内部会话前缀机制；`agent/memory/persistent.py` 支持显式 `memory_dir`/`scope`/label 与 `MemoryIndexSource` 注入；`agent/context/builder.py` 是统一上下文管线。这些足以让 Thread 复用 RoomLog、Bot 复用 SessionStore/PersistentMemory/ContextBuilder，无需新日志或新记忆存储。
  2. **现有 Worker 接缝**：`SubAgentManager` 已具备 max_active=5 / max_queued_runs=20 / max_depth=3 许可证与队列、终态记录、`BudgetTracker`、共享 `CostLedger` 与 `TraceRecorder`；但 `run_subagent` 在同 session 有 active run 时直接 `raise RuntimeError`（`agent/subagent/manager.py:990`），且无 inbox 或 terminal listener；`AgentLoop._run` 只在 iteration 顶部注入 background completed 观察（`agent/loop.py`），没有任何按来源标记的注入点。选 opt-in `worker_inbox_enabled` 保持既有测试/行为，Supervisor 启用后忙时写有界 inbox，由 `_run` iteration 顶部 drain 成 `Message(source="inbox")`——符合 #339 注入点纪律（禁止 on_event 回调注入）。
  3. **Router read_only 约束**：`AgentLoop.__init__` 会无条件注册待办写入工具并在 `expose_question_tool=True` 时注册 `AskUserQuestion`，若只靠 `read_only` mode 无法得到「恰好 9 个工具」白名单；因此新增 `runtime_tool_defaults=False` 跳过运行时附加工具注册，Router 自己构造只含 9 个白名单工具的 `ToolRegistry` + 专用只读 `PermissionProfile`（允许 `AGENT_STATE` 工具但保持 READ_ONLY capabilities 且 deny Bash/Edit/Write）。另发现 Router loop 的 `set_mode_ceiling(READ_ONLY)` 会被 Worker 派发任务捕获继承，必须在派发时临时清除 mode ceiling 让 Worker 以 manager 配置的 build 默认模式运行。
  4. **业界模式（公开文档口径）**：Claude Code / Codex 的 queue/steer 文档与 Agent SDK sessions 文档把「运行中消息」分为同 turn 注入（next）/ turn 边界排队（later）/ 立即打断（now），并强调排队必须显式可见（queued position / queue_full）与 session 身份持久化；OpenTelemetry GenAI agent spans 约定稳定 `gen_ai.agent.id` 而非 per-run id，trace 应保留 session_id/run_id 与终态 completion；公开 agent 产品普遍把 supervisor/planner 路由与 worker 执行分离、父上下文只收 bounded summary + artifact ref。对应本仓：Fast Path 程序化路由优先、Slow Path 用轻量 read_only Router + 9 工具；Worker inbox 注入落在 iteration 顶部而非回调；Thread 只回 ≤100 字摘要 + trace 链接，详情 result_ref；trace 绑定 session_id/run_id 并归一化 run_started/user_message/completion。说明：本工作区无 `.dev/reference-repos.txt` 与 `.codegraph/`，以上结合公开文档口径与本仓源码逐项核对，未做本地参考仓库对比。
  5. **差距与取舍**：Thread 不套用 `Room` 本体（members/admin/reply_mode 是群聊语义），只经 `ThreadRoomStoreAdapter` 把 `Thread` 元数据喂给 `RoomLog` 的 `get_room/save_room/append_room_log/read_room_log` 四个方法（`seen` 游标持久化在 Thread metadata）；Bot 级 loop 以只读权限 profile 只注册记忆工具，避免 Bot 直接改项目文件而 Worker 才是项目执行者；Worker 结果目录使用既有 `AgentArtifactStore`（`artifact://agent/worker-<run_id>/result`），trace 沿用 S0 约定 `.asterwynd/traces/<run_id>.json`；Worker 初始任务来源与 inbox 队列消息的来源分开处理（busy inbox 恒为 `Message.source="inbox"`）。本仓无 Trigger/Watchdog/daemon，故 S2 只按请求构造 Router，不做常驻。
- design impact:
  - **D1**：`Message.source` 先于任何注入落地（默认 `user`，非默认才写 JSON，缺省读取回退 `user`），持久化/resume 保留；注入点唯一在 `AgentLoop._run` iteration 顶部，禁止 `on_event` 注入。
  - **D2**：Thread 元数据 `models.Thread`（<200 行）+ `ThreadManager` 复用 `RoomLog`/`RoomEntry`/`append_jsonl_with_seq`；四真相源边界写入 design/docs/spec；`budget.used` 仅展示缓存。
  - **D3**：Bot 身份 JSON + `SessionStore`（`bot-<id>`、`kind=bot_chat`）+ 工作区级 Bot home `PersistentMemory` + `ContextBuilder`（BotIdentity + MemoryIndex + ThreadDigest）。
  - **D4**：Router 每请求构造 read_only + `runtime_tool_defaults=False` + 精确 9 工具 registry + `router_model` clone；不落 `router_state.json`；Worker 派发时临时清 mode ceiling 避免继承 Router 的 READ_ONLY。
  - **D5**：Fast Path 程序化（thread hit / `/thread` / `@thread:` / dedupe / actor 抑制 / 排队），Slow Path 才调 Router；`(source, dedupe_key)` 规范化 `source:key` 持久在 Thread metadata。
  - **D6**：`SubAgentManager` opt-in `worker_inbox_enabled`（默认 False 兼容旧测试/回退），忙时写有界 inbox；`AgentLoop.inbox_drainer` 在 iteration 顶部 drain；终态 listener 写 `result_ref` + trace 文件 + Thread ≤100 字摘要；支持 cancel/timeout/failure；复用 S1 共享 ledger 预算。
  - **D7**：`supervisor.enabled=false` 默认回退 + 懒导入（Web server 顶层不 import supervisor）；CLI/Web 最小入口；显式 Non-Goals 不做 S3–S5/daemon/Trigger/Watchdog。

## Impact Analysis

| 影响面 | 说明 |
|--------|------|
| `agent/message.py` | 新增 `source: str = "user"` + `MESSAGE_SOURCE_*` 常量；`to_dict` 非默认写入 source，`from_dict` 缺省回退 user（旧快照兼容）。 |
| `agent/session.py` | 新增 `KIND_BOT_CHAT="bot_chat"`、`BOT_SESSION_PREFIX="bot-"` 纳入内部会话前缀（hub 隐藏/保护）。 |
| `agent/loop.py` | 新增构造参数 `runtime_tool_defaults: bool = True`（Router 传 False 保证精确工具白名单）与 `inbox_drainer`；`_run` 每轮 iteration 顶部 drain 并追加 `Message(role="user", source=...)`；不在 `on_event` 注入。 |
| `agent/subagent/manager.py` | 新增 `WorkerInboxItem`、`worker_inbox_enabled`/`worker_inbox_max_size`、`enqueue_worker_inbox`/`drain_worker_inbox*`/`inbox_items`/`inbox_size`/`drained_inbox_history`、`add_run_listener`/终态通知（幂等）；`run_subagent` 忙时在开启开关后返回 `inbox_queued`/`queue_full` 而非 raise；`_build_subagent_loop` 接 `inbox_drainer`。 |
| `agent/config.py` / `asterwynd.example.yaml` | 新增 `SupervisorConfig` 与顶层 `supervisor` 严格解析（默认 enabled=False；router_model、router_max_iterations、summary_chars、max_inbox_items；bool/非正数/null 拒绝）+ 示例配置。 |
| `agent/supervisor/`（新增） | `models.py`（Bot/Thread/SupervisorRequest）、`paths.py`、`store.py`（+ThreadRoomStoreAdapter/atomic write）、`threads.py`（RoomLog 复用/有界摘要/游标/去重查找/read_thread）、`bot.py`（BotIdentitySource/ThreadDigestSource/BotSession/home memory）、`tools.py`（9 工具白名单+RouterContext）、`router.py`（per-request read_only loop/router_model clone）、`service.py`（Bot CRUD/路由 Fast-Slow/Worker 派发/inbox/terminate listener/trace+result_ref/预算/API）。 |
| `agent/main.py` | 新增 `supervisor` Typer 子应用：`create-bot`/`bots`/`bot-chat`/`send`/`threads`/`thread-show`（懒导入；禁用时明确报错）。 |
| `web/server.py` | 新增 `/api/supervisor/bots*` 与 `/api/supervisor/threads*` 路由；工厂 `_supervisor_service` 懒导入 `agent.supervisor.service`，按 workspace 复用；默认 disabled 返回 403。 |
| 测试 | 新增 `tests/supervisor/`（message/inbox、thread/roomlog、router、bot、config、cli、e2e）与 `tests/web_tests/test_supervisor_s2_web.py`；全部 38+ 新测试 + Web 3 + 定向回归。不改既有测试期望。 |
| 文档 | `docs/architecture.md` 增加 S2 章节；`README.md`/`README_EN.md` 同步特性说明；`openspec/specs/` 同步新 `supervisor` 与 modified specs；`openspec/changes/` change 文档与 pending 审阅证据。 |
| 兼容性 | `supervisor.enabled` 默认 false、`Message.source` 默认 user 且旧快照缺字段回退 user、`worker_inbox_enabled` 默认 false、Web 路由默认 403、CLI 子命令按需调用；S0/S1 行为、benchmark 契约、既有测试零回退。 |
| 安全与失败隔离 | Router 只读且无文件写/命令工具；Worker 派发临时清 mode ceiling 但不绕过既有权限；trace/result/trace 文件写失败只记 warning 不影响 run；Thread entry 摘要 ≤100 字且不复制全文；`actor_run_id` 自激抑制；dedupe 持久避免重复派单；Worker inbox 有界返回 `queue_full`；日预算超限不调 provider。 |
| 不影响 | S3 Trigger bus/cron/fs/CI 源、S4 Watchdog、S5 写事件/审批/WorkflowSpec 编译、daemon/云端/BYOM/IM、Room/Persona 群聊语义、benchmark runner/report、session snapshot schema（仅新增 kind/bot 前缀和可选 source 字段）。 |

## 审阅修复（S2 独立审阅 CHANGES_REQUESTED）

- **[HIGH] 忙时 inbox 在无下一轮 iteration 时丢失**：`SubAgentManager._execute_run` 终态收尾在唤醒 waiter 前确定性 drain inbox 并自动创建同 session 后续 run（`Message(source="inbox")`，保序、沿用原 depth/parent/预算准入）；准入/预留失败或队列满形成明确终态 run 并通知 listener；`wait_for_thread` 循环等待被提升的后续 run。`end_turn` 回归测试替代原 `max_tokens` 掩盖性测试。
- **[MEDIUM] Router 工具缺 Bot 归属校验**：9 工具按 `RouterContext.bot_id` 鉴权（`forbidden_bot`/`thread_not_owned`/`artifact_not_owned`/`workflow_not_owned`），越权不读/不改/不取消；补跨 Bot 拒绝测试。
- **[MEDIUM] BotSession 无并发锁**：per-Bot `asyncio.Lock` 串行化同进程 `bot_chat`；并发测试验证 LLM 不交错且 SessionStore 快照完整；跨进程风险文档化为非目标。
- **[NIT]**：Thread 日志条目 `text` 统一 `THREAD_LOG_TEXT_LIMIT=240` 有界摘要（完整任务保留在 Worker transcript）；`explicit_action` 仅 `dispatch/steer/cancel`（未知动作 `unknown_action`、缺 `thread_id` `missing_thread_id`）；`cancel`/`steer` 写日志并附加 dedupe；`/thread <id>`/`@thread:<id>` 无正文返回 `empty_message` 不泄漏命令前缀。

### Final 独立复审修复（CHANGES_REQUESTED）

- **[MEDIUM] 归属鉴权绕过（自有 thread_id + 他 Bot subagent_id）**：`steer_worker`/`cancel_run` 改为 `resolve_owned_worker_target`，`thread_id` 与 `subagent_id` 分别独立按当前 Bot 校验且必须绑定同一 Thread；混合越权返回 `thread_not_owned`，同 Bot 跨 Thread 返回 `thread_subagent_mismatch`，不注入 inbox/不取消运行；补回归测试。
- **[MEDIUM] workflow 归属未知 fail-open**：`workflow_access_error` 在调度器未注册/重启/无 owner 证据时 fail-closed（`workflow_ownership_unavailable`；artifact 返回 `artifact_not_owned, forbidden=true, reason=workflow_ownership_unavailable`），补未注册/重启跨 Bot 读取拒绝测试；自有 Worker spill ref（`artifact://agent/<run_id>/...`）与 Bot session ref 修正为按 run_id/bot_id 归属放行。
- **[NIT] 240 字摘要上限口径**：`THREAD_LOG_TEXT_LIMIT=240` 明确为固定常量（不随 `supervisor.summary_chars` 变化；后者仅约束 Worker 结果摘要默认 100），补齐 config/example/spec/design/architecture 说明与 `summary_chars` 接线回归测试。

## Non-Goals

- 不做 S3：Trigger bus / cron / fs / CI 源、inbox drain 事件源、self-write 抑制、Trigger 驱动的常驻 Router。
- 不做 S4：Watchdog shadow 三信号与四级行动。
- 不做 S5：GitHub 写事件审批队列、Router→WorkflowSpec 编译、投机执行。
- 不做 daemon/systemd/云端 Loop、BYOM、IM 接入、跨进程 Router 状态或 `router_state.json`（状态由 Thread log 重建）。
- 不新建第四套日志；不复制全量 messages/金额/节点事件进 Thread；不把 Bot home 记忆并进项目记忆；不做跨进程 Bot 会话锁（单进程 Web/CLI 语义）。
- 不改 `SubAgentManager` 既有默认行为（`worker_inbox_enabled` 默认 false 保持旧 `RuntimeError` 与既有测试），不改 S0 队列/S1 预算契约，不改 benchmark。
