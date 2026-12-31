# Design: Web UI Bots Tab（Supervisor v1 前端，紧凑版 v2）

## Context

基线 `origin/master` `2ac915d0`（PR #351：Supervisor S0–S3 已合入）。开工前核对的代码事实：

- `web/static/index.html`：顶级导航 `.tab[data-tab]`（Sessions / Chat / Group / Workflow / Debug）与 `#app`（`max-width: 1200px`）；header 含 `#identity-bar`（Session/Run/Mode 下拉与 Apply）与 `#status`；workspace 选择器位于 hub 侧栏 `#hub-workspace-select`（`loadHub()` 用 `/api/workspaces` 重建选项，默认主 workspace 置顶；`group.js` 以它作为共享 workspace 概念）。
- `web/static/chat.js`：`showView(viewName)` 是视图切换唯一入口（切 `.tab.active` 与各 `#*-view.active`）；`window.AsterwyndGroup.render()` 由 `showView('group')` 调用；`sendModeChange()` 只向**当前活动 Chat tab 的 WebSocket** 发 `set_mode`，无活跃/未连接 WS 时静默返回；`#status` 反映 Chat WS 连接态；`window.AsterwyndChatTest.initDone` 被浏览器测试用于等待异步初始化完成。
- `web/server.py`：`create_app` 内定义 `/api/supervisor/*` 路由；`supervisor_services: dict[str, object]` 按 workspace 缓存 `SupervisorService`（共享 `session_manager.cost_ledger`）；`_bot_payload` 仅返回 `{id,name,persona,system_prompt,created_at,updated_at,session_id}`；`GET /api/supervisor/threads` 返回 `service.list_threads_payload(...)`（默认 limit 20，最大 100，`truncated` 标记）；`GET /api/supervisor/threads/{id}` 返回 `service.read_thread_payload(limit=24)`（默认只返回最后 24 条并带 `truncated`）；模块顶层不 import `agent.supervisor`（有子进程懒导入测试锁定）。
- `agent/supervisor/models.py`：`Thread` 轻量元数据含 `goal/gate/budget/dedupe_key/dedupe_keys/subscriber_mode/worker/seen/status/id/created_at/updated_at`；`worker` 为 `{subagent_id, run_id, run_ids, result_refs, trace_refs}`。
- `agent/supervisor/threads.py`：`read_thread` 返回 `{thread, seq, entries, truncated}`，`entries` 是 `RoomEntry {seq, speaker, kind, text, ts}`；Worker 结果条目形如 `[<status>] <摘要> | trace: .asterwynd/traces/<run_id>.json`；用户条目 `kind=user, speaker=user`，文本经 `bounded_thread_text` 截断到 240 字符（**不是完整原文**）；非 `user` 来源（如 trigger）为 `kind=post, speaker=<source>`；系统条目 `kind=system, speaker=None`（`[queue_full]`、`[budget_exceeded]`、`[steer]`、`[dispatch_error]`）；`append_worker_result` 仅在 `trace_ref/result_ref` 非空时追加到 `worker.trace_refs/result_refs`（数组可能短于 worker 条目数）。
- `agent/supervisor/service.py`：Fast Path `send_message` 返回 `{status, thread_id, route:"fast", queued, inbox_position, reason, ...}`；Slow Path 经 `SupervisorRouter.route()` 返回 `{status:"routed"|"router_completed"|"router_error"|"budget_exceeded"|"queue_full", route:"router", thread_id, dispatched:{status,thread_id,run_id,subagent_id,active_run_id,queued,reason,inbox_item_id?,inbox_position?}, actions, router_response, queued}`——**`queued=true` 时 `dispatched` 内的 `inbox_position`/`reason` 只在嵌套对象中**；`unknown_thread`/`thread_not_owned`/`error` 为 HTTP 200 的 status 错误。`bot_memory(bot_id)` 返回 `PersistentMemory`（`load_entries()` 可读条目，无排序保证）；`cost_ledger.daily_budget_snapshot()`（`enforced=false` 时 `remaining_usd=None`）与 `entries_for_day()` 提供预算与 ledger；Worker trace 由 `_on_worker_run_terminal` 落 `.asterwynd/traces/<run_id>.json`（schema v1.1）。
- `agent/subagent/manager.py`：`_complete_run` 先 `session.active_run_id=None` → `_notify_run_terminal`（Supervisor listener 写 Thread 结果并把 `thread.status` 置 `idle`）→ `_promote_inbox_after_run` 再创建/启动后续 run（`session.active_run_id` 指向后续 run；该 run_id 在终态前不写回 `worker.run_ids`）；`active_run(subagent_id)` 与 `inbox_size(subagent_id)` 是只读访问器。**仅靠 `thread.status` 不足以判断“还有活”**。
- `agent/triggers/runtime.py`：`TriggerRuntime(service, config)`（`triggers.enabled=false` 抛 `TriggersDisabledError`）、`describe()`、`run_once(now=None, source=None, wait=False, timeout_s=None)`；`TriggerStateStore(ws).read_evidence(limit=...)`（按文件顺序 oldest→newest）、`SelfWriteRegistry(ws).entries()` 可只读读取；fs 状态键为 `{initialized, files, seq}`，cron 状态键为 `{version, mode, last_evaluated|last_bucket, pending}`；fs 源首轮只建基线返回 `[]`；只读源事件派发的 Worker 仍按 manager 默认模式执行（build 下可写文件）。
- `web/session_trace.py` 的 `run_trace_path(workspace_root, run_id)` 提供锚定 workspace 的安全 trace 路径解析（拒绝非法 run_id/Windows 保留名/逃逸/符号链接逃逸）。
- 主人 2026-12-17 确认紧凑版 v2 模拟图（`mock-v2.html`）与设计说明；本工作区无 `.dev/reference-repos.txt` 与 `.codegraph/`。

## Goals / Non-Goals

**Goals**

- 在现有 Web UI 增加顶级 Bots Tab，桌面三栏、窄屏折叠，沿用现有全局 workspace / header 布局 / 连接状态。
- 提供紧凑逐行 Chat transcript（用户行 / 系统事件行 / Bot/Thread 回复行 + 徽标 + 内联链接 + 可展开细节）、Threads 紧凑列表与 Thread 详情（元数据 + RoomLog）、右栏只读证据抽屉（Overview / Memory / Cost / Triggers / Trace）。
- 复用既有 `/api/supervisor/*`；仅补前端必需的只读证据接口与最小展示/活动字段；不改变 Supervisor S0–S3 路由/预算/Trigger 核心语义。
- 正确分类并反馈 Slow/Fast 全部响应形态（含 `routed`/`router_completed`/`queue_full`/`budget_exceeded`/`inbox_queued`），入队反馈「已排队 · 位置 N」，`queue_full` 保留输入，轮询基于真实活动信号（含 inbox 提升的后续 run）。
- 以真实测试（后端 pytest、node 纯函数、Playwright 浏览器）与 OpenSpec 审阅证据收口。

**Non-Goals**

- 不提供配置编辑（router_model / triggers 启停 / budget）或 Thread 编辑（goal/gate）UI。
- 不提供独立 Bot 直聊面板（`/api/supervisor/bots/{id}/chat` 后端保持可用，v1 紧凑对话流以 Thread/Worker 证据为主）。
- 不引入 SSE/WebSocket 新协议、前端框架或构建链；使用现有 HTTP + 轻量轮询。
- 不改 Supervisor Router 9 工具/归属鉴权、Worker inbox/许可、成本闸、Trigger 源语义；不做 S4/S5。

## Decisions

### Decision 1: 视图接入、全局状态语义与模块拆分

- `index.html` 新增 `<button class="tab" data-tab="bots" id="bots-tab">Bots</button>`（置于 Group 之后、Workflow 之前）与 `<section id="bots-view" class="view">`；引入 `web/static/bots.css`、`web/static/bots_model.js`、`web/static/bots.js`（文件名不含 `transcript`，避免既有浏览器测试的静态资源通配拦截约定）。
- `chat.js` 的 `showView` 增加 `bots-view.active` 切换与 `#app.bots-active` class（`#app.bots-active { max-width: none; }` 仅 Bots 视图生效）；`showView('bots')` 调用 `window.AsterwyndBots.render()`（沿用 group 惰性刷新模式）。
- **header 控件语义**：header 的 mode 下拉/Apply 与 `#status` 是 Chat WebSocket 会话控件，不作用于 Supervisor Worker（`_dispatch_to_thread` 会清 mode ceiling，Worker 以 manager/config 默认模式运行；BotSession 固定 read_only）。Bots 视图激活时前端 SHALL 禁用（`disabled=true` + tooltip「mode 仅作用于 Chat 会话；Bots 使用 Supervisor 配置模式」）`#mode-select`/`#mode-apply`，离开 Bots 时恢复；Bots 视图内显示自己的 HTTP connected/offline pill 与只读的 `worker mode` 配置信息。全局 workspace 选择器继续共享概念：Bots 视图工具条含 `#bots-workspace-select`，选项来自 `/api/workspaces`（主 workspace 置顶），与 `#hub-workspace-select` 通过共享状态双向同步——**修改 `chat.js` 的 `applyWorkspaceOptions`**：重建 options 前记住当前有效选择，优先保留当前选中值，其次 `localStorage['asterwynd.bots_workspace']`（若仍有效），最后回退主 workspace（首个选项）；`submitWorkspace` 新增路径后同步选中并同步 Bots 状态；Bots 提供/使用共享设定函数同步两个 select 与 localStorage（`asterwynd.bots_workspace`），Bots `render()` 时回写 hub select 避免分叉。切换 workspace **或 active Bot** 均递增 `epoch` 并重置 target thread/opened thread/feed/notices/threadDetails 缓存/trace 选择、取消轮询定时器与单次发送状态；所有异步响应/轮询应用前同时校验 `epoch` 与 `activeBotId`，切换后旧请求不得禁用新 Bot composer 或写入旧 notices。
- `bots.js` 为自包含 IIFE（`window.AsterwyndBots = {render, _state}` 测试接缝）；`bots_model.js` 把 DOM 无关逻辑做成纯函数（`window.AsterwyndBotsModel`），供 node + vm 单测。
- Supervisor 禁用：`/api/supervisor/bots` 返回 403 `supervisor_disabled` 时，视图展示禁用说明（提示在 `asterwynd.yaml` 设置 `supervisor.enabled: true`），不抛未捕获异常；Bots Tab 仍可见。

### Decision 2: Chat 对话流数据、响应分类与轮询

- **激活 Bot**：列表加载后若当前 active bot 仍存在则保持，否则自动选中第一个 Bot（桌面与窄屏一致）；无 Bot 时显示空态引导「新建 Bot」。
- **发送契约**：Chat composer 调用 `POST /api/supervisor/bots/{bot_id}/messages`，body `{workspace, message, source:"user", wait:false}`，仅当用户明确选定目标 Thread 时附加 `thread_id`；不发送 `explicit_action`/`dedupe_key`/`actor_run_id`（v1 不做 steer/cancel；`duplicate`/`suppressed` 仅作防御性分类）。「New Thread」清除目标 thread，下一条消息走自动路由。`/bots/{id}/chat` 不进入紧凑 feed（Bot 级会话无 Thread/Worker 证据），后端保持不变。
- **响应归一化与分类**（纯函数 `classifySendResult(response, httpStatus)`）：先取 `effective = (response && response.dispatched && typeof response.dispatched === "object") ? response.dispatched : response` 并合并字段（顶层优先，缺失回退 `effective`）：
  - `thread_id = response.thread_id || effective.thread_id || null`
  - `route = response.route || effective.route || null`（`fast`/`router`）
  - `status = response.status || ""`；`effective_status = effective.status || status`
  - `error = response.error || effective.error || ""`
  - `message = response.message || effective.message || (typeof response.reason === "object" ? response.reason.message : "") || (typeof effective.reason === "object" ? effective.reason.message : "") || (typeof response.reason === "string" ? response.reason : "") || (typeof effective.reason === "string" ? effective.reason : "") || ""`
  - `reason_code = (response.reason && typeof response.reason === "object" && response.reason.reason) || (effective.reason && typeof effective.reason === "object" && effective.reason.reason) || ""`
  - `inbox_position = has(response.inbox_position) ? response.inbox_position : effective.inbox_position`
  - `queued = bool(response.queued || effective.queued || effective_status in {"queued","inbox_queued"})`
  - `router_response = response.router_response || ""`；`actions = Array.isArray(response.actions) ? response.actions : []`
  - `humanText` 回退顺序：`message → error → reason_code → status → "HTTP <httpStatus>"`；`reason` 为对象时绝不直接字符串化为 `[object Object]`。
  - 任何 `httpStatus >= 400` 或 fetch/JSON 解析失败 → 一律按错误处理（保留输入；`supervisor_disabled`/`workspace_not_allowed`/`unknown_bot`/`empty_message`/`queue_full`/`daily_usd_budget_exceeded` 映射中文文案，其余显示 `code/message`）。
  - **错误状态优先于顶层 `routed`**：Slow Path Router 在 `dispatched.status` 为 `error`/`unknown_thread`/`thread_not_owned`/`queue_full`/`budget_exceeded` 时顶层仍返回 `status="routed"`；分类必须先检查 `effective_status` 与 `error`，仅当 `effective_status in {"running","queued","inbox_queued"}` 且无 `effective_error` 且有 `thread_id` 时才把 `routed` 视为已接受派发。
  分类表（按顺序匹配）：
  | 条件 | accepted | 清输入 | 提示/行为 |
  |------|----------|--------|-----------|
  | HTTP 错误 / 网络失败 / JSON 无效 | 否 | **否** | 可读错误提示（见上）；移除 optimistic；仍刷新 threads/bot 列表；不强制轮询（按刷新结果活动字段决定） |
  | `status=="queue_full"` 或 `effective_status=="queue_full"` 或 `response.error=="queue_full"` 或 `effective_error=="queue_full"` | 否 | **否**（保留原文） | 错误提示 `queue_full · 队列已满：<humanText>`；移除 optimistic；刷新 feed（展示可能落盘的 `[queue_full]` 系统条目，按文本去重） |
  | `status=="budget_exceeded"` 或 `effective_status=="budget_exceeded"` 或 `reason_code=="daily_usd_budget_exceeded"` | 否 | **否** | 错误提示 `budget_exceeded · <humanText>`；移除 optimistic；刷新线程/证据（Slow Path 可能已派发后 Router 迭代再超预算，刷新后按活动轮询） |
  | `effective_status` 属于 `error/unknown_thread/thread_not_owned/unknown_action/missing_thread_id` 或 `error` 非空或 `status=="router_error"` | 否 | **否** | 错误提示（含 `humanText`）；若 `unknown_thread`/`thread_not_owned` 清除目标 thread；移除 optimistic；**总是刷新 threads/feed 与 bots 列表**，并按刷新后的活动字段决定是否轮询（覆盖 Router 已派发后下一轮抛错） |
  | `status=="routed"` 且 `effective_status in {"running","queued","inbox_queued"}` 且无 `effective_error` 且有 `thread_id`；或 Fast Path `status in {"running","queued","inbox_queued"}` 且有 `thread_id` | 是 | 是 | 刷新 threads/feed/bots；启动/继续活动轮询；若 `queued` 或 `inbox_position` 存在则追加 `message_queued · 已排队 · 位置 <N>`（N=inbox_position，缺失则 `message_queued · 已排队`） |
  | `status=="router_completed"` 且 `actions` 含副作用动作名（`SteerWorker`/`CancelRun`/`UpdateThread`/`DispatchWorker`/`AskUser`；只读 `ListThreads/ReadThread/ReadArtifact/GetWorkflow` 不计） | 是（已处理） | 是（避免重复动作） | 提示 `router_completed · actions=<动作名列表> · <router_response>`；移除 optimistic；刷新 threads/feed/bots（按活动字段决定轮询；例如 CancelRun 触发终态回写、SteerWorker 写 `[steer]` 与 inbox） |
  | `status=="router_completed"` 且无副作用 actions（含仅只读查询或无 actions） | 否 | **否**（无服务端持久化，保留便于重试） | 信息提示 `router_completed · <router_response 或「Router 未返回可用结果」>`；移除 optimistic；刷新 threads/feed/bots |
  | `status=="duplicate"` / `"suppressed"`（防御） | 否 | 否 | 信息提示 `duplicate · 已去重` / `suppressed · 自激抑制`；刷新 |
  发送中：保留输入框文本并禁用发送按钮与输入框，feed 插入 optimistic 用户行（pending 样式）；HTTP 网络异常按错误提示并保留输入。**任何 POST 响应（含错误/side-effect/router_completed）后都刷新 threads/feed/bots**，再按刷新的活动字段决定是否轮询；所有应用检查 `epoch` 与 `activeBotId`（Bot/workspace 切换后旧响应丢弃，不清空新输入、不写旧 notices、不改变新 composer 的禁用态；发送状态/乐观行随 epoch 重置）。
- **对话流聚合**：`GET /api/supervisor/threads?bot_id=<id>&limit=100` → 若 `truncated` 在 feed 顶部显示「仅显示最近 100 个 Thread」提示；对返回的每个 thread 并发 `GET /api/supervisor/threads/{thread_id}?limit=100`（并发上限 6；若响应 `truncated` 在该 thread 尾部显示「该 Thread 日志超过 100 条，仅显示最近 100 条」）。条目规范化为行并按 `ts`（缺失时用 thread.updated_at + seq，再线性补齐顺序）升序、同 ts 按 thread/seq 稳定排序：
  - `kind=user, speaker=user` → 用户行（who=「你」、本地 HH:MM、`text` 为 Thread 日志保存的有界文本（≤240 字，不宣称完整原文））。
  - `kind=post, speaker` 以 `worker:` 开头 → 回复行：用 `^\[([^\]]+)\]\s*(.*)$` 解析 `status` 与正文；从正文中剥离尾部 `\s*\|\s*trace:\s*([^\s|]+)\s*$` 得候选 trace_ref，**仅当候选匹配 `^\.asterwynd/traces/[A-Za-z0-9_-]+\.json$` 且属于该 thread 的 `worker.trace_refs`**（`trace_refs` 为空时同样拒绝）时才作为 trace_ref（防止 Worker 摘要伪造后缀错链；不匹配时剥离后缀但 trace_ref=null）；摘要 = 剩余文本再由前端 `boundedSummary(100)` 截断到 ≤100 字（后端 `summary_chars` 可配置为 >100，不依赖它守 UI 上限）。关联 `run_id`：优先由 trace_ref 文件名 stem（`.asterwynd/traces/<run_id>.json`）推导；无 trace_ref 时若 `worker.run_ids` 长度与 worker 条目数匹配才按第 k 个取，否则 null（**禁止回退最后一个**）。`result_ref`：仅当 `worker.result_refs.length === worker 条目数` 时按第 k 个取，否则 null。路线徽标取 `thread.route`（`router`→`Slow Path Router`，`fast`/`rule`→`Fast Path`，空则用响应 route 或省略）。行点击展开 `goal`/`trace`/`result_ref`/`run_id`/`thread_id`。
  - `kind=post, speaker != user`（如 `trigger`）→ 事件行（dot + `<source> · <text>`）。
  - `kind=system` → 事件行（`[queue_full]`/`[budget_exceeded]`/`[dispatch_error]` 错误样式，其余 info）。
  - **活动行与轮询信号**：使用 thread payload 的派生活动字段 `running`（真值表示仍有 active/pending run）与 `inbox_size`（>0 表示有排队消息）。计算已完成 worker run 集合（从解析出的 worker 条目 trace_ref/按位 run_id 推导）。当 `running` 为真且 `active_run_id` 不在已完成集合（或 `active_run_id` 为空且最后一条非终态 worker 结果 / 无结果）时，追加一条合成 running 行（thread_id、route、running、摘要「Worker 运行中…」；若 `inbox_size>0` 追加「已排队 N 条，等待下一轮」）；当 `running=false && inbox_size>0` 时追加合成 queued 行「已排队 N 条，等待下一轮」。这覆盖 `_complete_run → _promote_inbox_after_run` 的 inbox 提升窗口（此时 `thread.status` 可能已为 idle 且 `inbox_size` 已被 drain 为 0，但 `active_run_id` 指向后续 run 且不在已完成集合，故仍显示 running 行并继续轮询直到 `running=false && inbox_size==0`）。`read_thread` 顶层 `activity` 与列表项同源字段。
  - 前端瞬态 `notices`（含 optimistic 行、`message_queued`、`queue_full`、错误、`router_completed` 等）带 `id/kind/text/ts/thread_id?/dismissible` 合并进 feed：可点击 × 关闭；bot/workspace 切换清空；`message_queued` 提示在该 thread 的刷新结果显示 `running=false && inbox_size=0` 后自动移除（若同时存在持久化 `[queue_full]` 系统条目则错误提示按文本去重）；optimistic 用户行在收到响应或切换 epoch 后移除。
- **轮询与刷新范围**：发送被接受或任意 POST 响应刷新后，若 active bot 任一 thread `running || inbox_size>0`，每 1200ms 轮询：仅请求 `GET /api/supervisor/threads?bot_id=&limit=100`（一次），随后只对 `activity.running || activity.inbox_size>0 || updated_at` 变化或尚未缓存的 thread 请求 `GET /threads/{id}?limit=100`（空闲且未变化的 Thread 复用缓存，避免活动轮询放大）；单次 `pollInFlight` 守卫（不重叠）、每轮捕获 `epoch`（Bot/workspace 切换即停）；当全部 thread `running=false && inbox_size==0` 时做一次终态详情补偿刷新，停止轮询并刷新 `GET /api/supervisor/bots`（左栏状态/thread_count/latest_thread 更新）、bot 详情（memory/count）、traces、cost、triggers 状态。发送被接受/任意 POST 响应后同样刷新 `GET /api/supervisor/bots`（左栏状态点与计数）；Run once 后同样触发一次刷新并在有活动 thread 时进入轮询。`showView` 切离 Bots 时调用 `window.AsterwyndBots.onHide()` 暂停定时器（返回 `render()` 时立即刷新恢复），所有异步应用前比对 epoch 与 `activeBotId`。
- **composer**：单行风格 `<textarea rows=1>`，Enter 发送 / Shift+Enter 换行；hint `Enter 发送 · Shift+Enter 换行 · source: user · Fast/Slow 自动路由`；选定目标 Thread 时显示 `→ <thread_id>` 并可点击「×」清除目标；发送中禁用发送按钮与输入框，响应后恢复。

### Decision 3: 展示字段、活动派生字段与只读证据接口

- **Thread.route**：`Thread` dataclass 新增 `route: str = ""`，`to_dict`/`from_dict` 往返（旧记录缺失默认空串）；`SupervisorService._fast_action` 的 dispatch 分支在派发前置 `thread.route = "fast"`，`dispatch_worker_tool`（Slow Path Router 派发入口）置 `thread.route = "router"`；仅展示用，不参与路由/去重/预算/抑制。
- **Thread 活动派生（只读）**：`SupervisorService.thread_activity(thread)` 返回 `{active_run_id, running, inbox_size, queued}`：
  - `worker.subagent_id` 存在于 `subagent_manager` 时：`active_run_id = active_run(subagent_id).run_id or None`，`inbox_size = inbox_size(subagent_id)`；
  - `running = bool(active_run_id) or (thread.status == "running" and subagent_exists)`（重启后残留的 `thread.status=running` 且无内存 subagent 不判 running）；`queued = inbox_size > 0`。
  - `list_threads_payload` 每项追加 `route`、`active_run_id`、`running`、`inbox_size`、`queued`；`read_thread_payload` 顶层追加 `activity`（同结构）。
- **Bot 列表 / 详情活动派生**：`web/server.py` 的 `_bot_payload(bot, service=None)` 在保留既有字段基础上追加（有 service 时）：`thread_count`（该 Bot 全部 Threads 数）、`active_threads`（`thread_activity.running` 数）、`queued_threads`（`inbox_size>0` 数）、`status`（`"working"` 若 active_threads>0；否则 `"queued"` 若 queued_threads>0；否则 `"idle"`）、`latest_thread`（最近更新 Thread 的 `{id, goal, status, updated_at}` 或 null）、`memory_count`（bot home memory 条目数）。Bot 列表/新建/详情响应均带这些字段；前端左栏据此显示状态点（绿 idle / 琥珀 working / 蓝 queued）与 `persona · N active/idle · N threads` 摘要，不再自行截断 threads 列表推导。
- **Bot 详情扩展**（`GET /api/supervisor/bots/{bot_id}`）：保留 `bot`/`workspace`，追加：
  - `memory`: `{dir: ".asterwynd/supervisor/bots/<id>/memory"（workspace 相对）, count, entries, entries_truncated, context_sources: ["BotIdentity","MemoryIndex","ThreadDigest"], injection: {context_builder: true, memory_index: true, scope: "bot_session_only"}, note: "Bot home memory 注入 Bot 级会话（/chat）；Thread/Worker 派发不注入 Bot home memory"}`；`entries` 按 name 排序、最多 100 条（`entries_truncated` 标记）、每条 `{name, description, type, importance, created_at, last_accessed_at, body_preview}`（body 截断 400 字）。Overview/Memory Tab 明确标注该注入检查属于 Bot 级会话，避免误以为当前 Thread/Worker 注入了 home memory。
  - `supervisor`: `{enabled: true, read_only: true, router_model, router_max_iterations, summary_chars, max_inbox_items, tool_whitelist: [9 工具名], fast_path: ["thread_id","/thread <id>","@thread:<id>","rule","dedupe","actor_suppression"], worker_license: {max_active, max_queued_runs, max_depth}, worker_inbox_enabled: true, worker_mode: config.agent.default_mode.value}`。
- **`GET /api/supervisor/cost?workspace=`**：返回 `{workspace, snapshot: ledger.daily_budget_snapshot(), budget_exceeded: bool(enforced and remaining_usd is not None and remaining_usd <= 0), recent}`；`recent` 为该 UTC 日 entries 倒序最近 10 条（字段 `ts/model/session_id/phase/tool_name/input_tokens/output_tokens/cost/cost_cached/cost_known/cache_read_tokens/cache_write_tokens`）。
- **`GET /api/supervisor/triggers/status?workspace=`**：返回 `{workspace, enabled, config: describe_triggers_config(config.triggers), sources, rules, self_writes, recent_evidence, evidence_total, error_count, last_evidence}`：
  - 全量读取一次 `evidence = TriggerStateStore.read_evidence()`（无限量），由同一份列表计算 `evidence_total`、`error_count`（`summary in {"error","queue_full","rejected"}` 或 `status in {"error","router_error","queue_full","budget_exceeded"}`）、`last_evidence`（最后一条或 null）与各 source 的 `last_triggered_at`（全量 evidence 中该 source_id 最新 `ts` 或 null，**不得只在最近 20 条窗口内计算**）；`recent_evidence = evidence[-20:]`（oldest→newest；前端展示倒序）。
  - `sources`: 在配置描述上追加 `state` 摘要、`last_triggered_at`、`pending`（int 计数）。`state`：cron `{version, mode, last_evaluated, last_bucket, pending: len(pending), pending_buckets: pending[:20]}`；fs `{initialized, tracked_files: len(files), seq}`（**不返回**完整 files 快照）；保留/未启用源 `{implemented, read_only, ...}`。
  - `self_writes`: `{count, entries: <最近 10 条 newest-first 摘要 relative_path/sha256/size/tool/actor_run_id/recorded_at>}`（每次请求从磁盘读取 `SelfWriteRegistry(ws).entries()`；`recorded_at` 为 float epoch 秒，接口层归一化为 UTC ISO 字符串）。
  - 禁用优先级：所有 `/api/supervisor/*` 端点先校验 `supervisor.enabled`（false → 403 `supervisor_disabled`）；仅当 `supervisor.enabled=true && triggers.enabled=false` 时，status 返回 200 且 `enabled=false`（sources 按配置列出、state/evidence 仍返回），run-once 返回 400 `triggers_disabled`。
- **`POST /api/supervisor/triggers/run-once`**（动作）：body `{workspace?, source?, wait?, timeout_s?}`；`supervisor.enabled=false` → 403；“supervisor 启用但 `triggers.enabled=false`” 返回 400 `{error:"triggers_disabled", message}`；按 workspace 缓存 `TriggerRuntime` 与一把 `asyncio.Lock`（`app.state.trigger_runtimes` / `trigger_locks`），在锁内执行 `await runtime.run_once(source=..., wait=bool(payload.get("wait", False)), timeout_s=...)`（串行化重复点击/runtime `_offered`/bus pending，避免交错）；返回 `{workspace, ...result}`；注意 `run_once` 对单个事件派发失败（`budget_exceeded`/`router_error`/`unknown_bot` 等）时顶层仍可能 `status="ok"`，错误计数在 `counts.errors` 与 `results[*].status/error` 中；未知 source 返回 HTTP 200 + `status="error", error="unknown_source"`（前端按 `status`/`counts.errors`/`results` 判定提示）；runtime 构造/执行异常返回 400/500 结构化 error。前端按钮请求中禁用并显示 `running…`。
- **`GET /api/supervisor/traces?workspace=&bot_id=&limit=20`**：给定 `bot_id` 时先校验 Bot 存在（否则 404 `unknown_bot`），用 `service.threads.list_threads(bot_id=bot_id)` **全量**建立 `run_id → thread_id` 映射（`worker.run_id/run_ids` 与 `trace_refs` 文件名 stem），再遍历 traces 目录只看映射内 run；无 `bot_id` 时看全部。遍历 `<workspace>/.asterwynd/traces`：先验证 traces 目录本身不是符号链接且 resolve 后位于 workspace 内；仅处理目录内普通文件（`*.json` 且 `not entry.is_symlink()`），对每个候选 run_id 先拒绝 `is_symlink()` 再经 `run_trace_path` 校验（跳过非法名/符号链接逃逸/目录内链接/损坏 JSON，不 500）；提取 `{run_id, trace_ref: ".asterwynd/traces/<run_id>.json", task_id, session_id, mode, status: <completion step data.status 或 "unknown">, duration_seconds: <trace.duration_seconds 或 completion.data.duration_seconds 或 0>, step_count: len(steps), updated_at: <mtime UTC ISO>, size_bytes, thread_id}`；按 `updated_at` 倒序；`limit` clamp 1..100（默认 20）；返回 `{workspace, traces, count: len(返回列表), matched_total, truncated: matched_total > len(返回列表)}`。
- **`GET /api/supervisor/traces/{run_id}?workspace=`**：先检查 `workspace/.asterwynd/traces/<run_id>.json`（及父目录）不是符号链接，再用 `web.session_trace.run_trace_path(ws_path, run_id)` 解析安全路径（非法 run_id/保留名/符号链接 → 400 `invalid_run_id`；不存在 → 404 `trace_not_found`；JSON 损坏 → 500 `trace_corrupt`）；返回 `{workspace, run_id, trace_ref, trace}`。
- 所有新增端点保持：`supervisor.enabled=false` → 403 `supervisor_disabled`；workspace 走 `session_manager.resolve_workspace`（403 `workspace_not_allowed`）；lazy import 约束限定为 **`agent.supervisor` 与 `agent.triggers` 不因 `import web.server` 加载**（`web.session` 顶层已传递导入 `web.session_trace`，不声称 `web.session_trace` 懒加载；trace handler 内导入 `run_trace_path` 即可；子进程测试断言 `agent.supervisor` 与 `agent.triggers` 均不在 `sys.modules`）；异常记录日志并返回结构化 JSON，不崩溃进程。
- **Server 侧刷新范围**：发送接受、任意 POST 响应/轮询停止/Run once 后前端刷新 `GET /api/supervisor/bots`（左栏状态点/thread_count/latest_thread）、threads/详情与相关证据；左栏状态不依赖本地推导。
- 备选方案：新增聚合 `/api/supervisor/overview` 一次返回全部证据。未采用：分接口与右栏 Tabs 一一对应、可按需刷新，且 payload 更小更可测。复用现有 trace/session timeline API 未采用：那是 Web session 内存态 timeline，不含 Worker 落盘 trace 详情。

### Decision 4: Triggers 只读面板、Run once 与右栏 Tabs

- 左栏 Triggers 面板读取 `GET /api/supervisor/triggers/status`：每个 source 行显示类型/ID、schedule 或 paths、状态点与最近触发时间（`last_triggered_at`）；底部显示 `last: <last_evidence.summary>` 与 `<error_count> errors`。`Run once` 按钮（supervisor/triggers 未启用、无源或请求中时禁用）POST `/api/supervisor/triggers/run-once` `{workspace, wait:false}`；结果提示按 `result.status`、`result.counts.errors` 与 `result.results[*]` 判定（`status=="error"` 如 `unknown_source` 显示错误；否则显示 `polled N · dispatched M · errors K`），随后刷新 triggers status + threads/feed + bots + traces/cost，并在刷新后有活动 thread 时进入轮询；错误显示局部提示。注意：只读 Trigger 源派发的 Worker 仍按默认模式执行（build 下可写文件），Run once 并非零副作用操作，需在 UI 提示/文档说明。
- 右栏 Tabs（只读）：
  - Overview：Bot 身份（persisted badge、name/id、session=`bot-<id>`、home memory 路径/count、Bot 级会话注入源标注）、Supervisor（read_only badge、`9/9 白名单`、Fast Path、Worker 许可 `active 5 · queue 20 · depth 3`、`worker_mode`、当前 Worker 取自活跃/最新 thread 的 `active_run_id/run_id` 与 subagent_id）、最近活动（feed 最近 3 条事件/回复摘要）。
  - Memory：`memory.entries` 列表（name、description、type/importance，点击展开 body_preview）与 `entries_truncated` 提示；注入检查卡（ContextBuilder、MemoryIndexSource ✓、memory dir、count）并明确标注「Bot 级会话（/chat）注入；当前 Thread/Worker 派发不注入 home memory」。
  - Cost：`GET /api/supervisor/cost` 的 snapshot（`enforced`/`unbounded` badge、UTC 日期、used/limit、进度条（enforced 时 = used/limit，否则空/次要态）、reserved、unattributed tokens/cost、`budget_exceeded` 提示）与 `recent` ledger 行（UTC 时间、phase/model、in/out tokens、cost）。
  - Triggers：与左栏同源状态的卡片：只读源（cron schedule/every + last_evaluated/pending、fs paths + tracked_files/initialized、self-write 抑制 `Write/Edit ✓` 与最近条目、dedupe 格式 `trigger:<source>:<source_id>:<dedupe_key>`、Run once）、最近 evidence（倒序 summary + route/status + source/path/op 或 thread/run 摘要，最多 10 条）。
  - Trace：`GET /api/supervisor/traces?bot_id=` 的最近 trace 行（run_id 8 位、status、duration、thread_id），点击加载 `GET /api/supervisor/traces/{run_id}` 并渲染 step 时间线。step 摘要按真实 `TraceStep.data` 字段映射（纯函数 `summarizeTraceStep`）：
    - `run_started`: `mode` + `session_id/run_id`；
    - `user_message`: `content` 预览 + `image_count`；
    - `llm_iteration`: `iteration`、`input_tokens/output_tokens`、`model`、`finish_reason`；
    - `tool_call`: `tool_name` + `arguments` 压缩预览；
    - `tool_result`: `tool_name`、`status`、`duration_ms`、`observation` 预览；
    - `inbox_injection`: 真实 `data.items` 列表（`[{content, source}, ...]`）→ 展示 `items.length` 与各 item 的 `source` + `content` 有界预览（兼容无 items 时的通用后备）；
    - `completion`: `status`、`duration_seconds`、`content` 预览；
    - 其他已知/未知类型（`mode_changed`、`memory_compaction`、`tool_result_spill`、`llm_error`、`edit`、`sandbox`、`approval_request`、`approval_response`、`diff`、`test`、`planning_state_updated`、`plan_document_*`、`parallel_execution_start` 等或未知）：按已知关键字段（status/error_type/summary/event/path/tool_name 等）或对 `data` JSON 做 160 字有界预览，永不抛错。
- 所有数据渲染使用 DOM API + `textContent`（不用 innerHTML 注入服务端字符串），避免 XSS（Bot 名、记忆、摘要、trace 内容、evidence 均按纯文本显示）。

### Decision 5: 响应式与可访问性

- 桌面 `>=960px`：`.bots-layout` 为 `grid-template-columns: 224px minmax(0,1fr) 304px`，三栏各自滚动（中栏 Chat 区滚动 + composer 固定底部）；`#app.bots-active { max-width: none; }` 让三栏充分利用视口（保留既有 header 布局）。
- 窄屏 `<960px`：`.bots-mobile-nav` 显示 `Bots / 对话 / 证据` 三按钮；`.bots-layout[data-mobile-panel="left|main|right"]` 仅显示对应栏；**默认面板**：有 active Bot 时 `main`，无 active Bot 时 `left`；点击 Bot 行切到 `main`；点击 Trace 链接切到 `right`；点击 Thread 链接切到 `main` 并展开线程详情。桌面隐藏 mobile nav。
- 可访问性：新建 Bot 弹窗使用 `role="dialog" aria-modal="true"`，支持 Esc 关闭、打开时聚焦首个输入、关闭归还焦点；顶部导航在窄屏下允许横向滚动或换行，不遮挡身份栏（验证 390px 视口）；交互按钮有 aria-label/title。
- 视觉作用域在 `#bots-view`：局部 CSS 变量采用主人确认的紧凑版配色（`#08111f/#0c1729/#0f1d33` 面板层次、`#f43f5e` 主按钮、绿/琥珀/蓝状态点、mono 字体），不改全局主题；行/徽标/链接/展开区按模拟图紧凑密度实现。

### Decision 6: 测试策略与文档影响

- 后端：`tests/web_tests/test_supervisor_bots_tab.py`
  - 禁用配置：新端点（cost/triggers status/run-once/traces/bot detail memory）403 `supervisor_disabled`；模块懒导入测试仍通过（`agent.supervisor` 与 `agent.triggers` 均未加载）；
  - 禁用优先级：默认配置（supervisor disabled）所有新端点 403 `supervisor_disabled`；`supervisor.enabled=true && triggers.enabled=false` 时 triggers status 200 `enabled=false`、run-once 400 `triggers_disabled`；
  - 真实响应形态契约（沿 ScriptedLLM / `_BranchLLM`）：Slow Path `status="routed"` + `dispatched`（成功与 dispatched.status=error/unknown_thread/thread_not_owned/queue_full/budget_exceeded 两类）、`router_completed`（无 action 与有 action）、`router_error`（含已派发后路由迭代失败）、`queue_full`（`dispatched.reason` 对象/字符串）、`inbox_queued` with `inbox_position`（Fast Path 顶层与 Slow Path 嵌套）；HTTP 4xx/5xx 无 reason/message 错误；Thread route 更新与旧记录缺省；
  - Bot 列表/详情活动字段：多 Bot、working/idle/queued 状态、thread_count/latest_thread、memory_count；inbox 提升窗口活动字段保持 `running=true`（`active_run_id` 非空且 `inbox_size` 可能为 0）直至终态；
  - Bot 详情 `memory`（写入 home memory 后 count/entries/body_preview 截断/排序/`scope: bot_session_only` 标注）与 `supervisor` 概览（9 工具/许可取实际配置值/worker_mode）；
  - `/cost` 与共享 `CostLedger` 一致（enforced=false 时 `budget_exceeded=false` 且不比较 None；限额下 enforced/budget_exceeded）；
  - `/triggers/status` 字段边界（fs `tracked_files`/`initialized`、cron `last_evaluated`/`pending`、`evidence_total`/`error_count`/`last_evidence`、>20 条 evidence 下 `last_triggered_at` 仍由全量计算、self_writes `recorded_at` ISO）；`/triggers/run-once` triggers disabled 400、fs 首轮基线 + 修改文件后二次 run-once 产生 evidence、未知 source 200 `status=error/error=unknown_source`、单事件失败 `counts.errors`、并发/串行化；
  - `/traces` 列表按 Bot 过滤（含 inbox 提升后续 run 与多 run）、limit/truncated/matched_total、损坏 JSON/非法名/目录内与目录外符号链接跳过；`/traces/{run_id}` 详情、非法 run_id 400、符号链接 400、不存在 404、路径穿越拒绝；
  - Bot 状态/线程数/摘要、旧 thread 兼容；XSS 相关后端文本原样返回（前端测试断言渲染为文本）。
- 前端纯函数：`tests/web_tests/test_bots_model_js.py`（node + vm，沿用 `test_group_status_js.py` 模式）：
  - `parseWorkerEntry`（状态/摘要 clamp ≤100/尾部 trace_ref 合法性（正则+在 trace_refs 内）/伪造摘要后缀丢弃/缺失 refs 不错配）、`buildFeed`（多 Thread 时间排序/route/status/links/用户有界文本/system 事件/合成 running 行按 active_run_id 未完成判断/inbox 队列行/truncated 提示/notices 合并排序与收敛）；
  - `classifySendResult` 全表（HTTP/网络/JSON 错误、Slow Path routed + dispatched 成功/错误、dispatched 嵌套 inbox_position、queue_full 保留输入、budget_exceeded、router_completed 无 action/有 action、router_error、unknown_thread/thread_not_owned、duplicate/suppressed、reason 对象文案）；
  - `botStatusSummary`、`formatCost`/cost 格式化、`formatDuration`、`summarizeTraceStep`（真实字段含 inbox_injection items + 未知 step 后备 + 长文本有界）、`isRunningAny`、epoch/切换裁决辅助等。
- 浏览器：`tests/web_tests/test_supervisor_bots_tab_browser.py`（Playwright，fake uvicorn + ScriptedLLM，沿 `test_supervisor_s0_seams_browser.py` 模式）：
  - 打开 Bots Tab → 新建 Bot（弹窗 role/焦点/Esc）→ 列表选中新 Bot；多 Bot 切换重置输入/目标 thread 且旧响应不污染新 Bot；
  - 发送消息（Router + Worker 脚本）→ feed 用户行 + 回复行（thread_id、Fast/Slow、completed、≤100 摘要、Trace/Thread/result_ref 链接）；左栏 Bot 状态 idle→working→idle 与 thread_count 即时刷新；点击 Trace 切右栏 Trace Tab 显示 steps；点击 Thread 切 Threads 展开详情；点击行展开细节；
  - inbox 提升场景：忙 Worker 选定目标 Thread 发第二条 → 显示「已排队 · 位置 N」，首 run 完成后仍显示 running/继续轮询直至后续 run 终态才收敛；
  - 右栏 Overview/Memory/Cost/Triggers Tabs 切换；fs trigger 首轮基线 + 修改文件 + Run once → evidence 刷新；
  - `queue_full`（Playwright route 或后端 inbox 满，错误提示可见且 composer 原文保留）；
  - 工作区保护：Bots 选非主 workspace 后切 Sessions 再回 Bots 仍保持选择；工作区切换暂停/重置；离开 Bots 暂停轮询；
  - 窄视口（390x844）mobile nav 可见、默认面板正确、面板切换正常、无横向溢出阻断；全程无 pageerror/js error；XSS 文本（Bot 名/记忆/摘要含 `<img onerror>`）按文本显示不执行。
- 回归：`tests/web_tests/test_server.py`、`tests/web_tests` 全套、`tests/supervisor` 全套、全量 pytest；OpenSpec strict validate、`check_openspec_artifacts.py --base-ref origin/master --require-base`、witnessloop v1.7.1 check。
- 文档：新建 `docs/adr/ADR-0010-web-supervisor-bots-tab.md`（记录紧凑版 v2 布局、`/messages` 证据流 vs `/chat`、只读证据接口拆分 vs 聚合等备选方案取舍）；同步 `openspec/specs/web-ui/spec.md` 与 `openspec/specs/supervisor/spec.md`（含 Thread 元数据字段列表/路由字段）；更新 `docs/architecture.md`（Web UI 视图列表与 Supervisor 段落、Thread 字段列表）、`docs/supervisor-v1.md`（Bots Tab 与只读证据接口入口）、`openspec/project.md`（web-ui/supervisor 能力描述）、`README.md` 与 `README_EN.md`（英文同步）；受保护写入 `workflow-events.jsonl` 记录 `current_spec_synced`（web-ui/supervisor 两规格）、`backlog_updated`（新增与移除 backlog 条目）与 `change_archived` 事件；无新增配置项/数据库/benchmark 影响。

## Risks / Trade-offs

- **轮询而非实时流**：发送/触发后以 1200ms 轮询 threads 活动字段（`running`/`inbox_size`）检测终态与 inbox 提升，最坏约 1.2s 完成延迟；换取不引入 SSE/WS 新协议与后端核心改动。单次 pollInFlight + epoch 守卫避免重叠乱序与切 Bot 竞态；活动轮询只刷新活动/变化的 Thread 详情并复用空闲缓存，离开 Bots 暂停定时器，避免 100 线程场景的请求放大。
- **N+1 Thread 详情请求**：首屏 feed 聚合对最多 100 个 thread 各调 `GET /threads/{id}?limit=100`（并发 6），单 thread 日志最多展示最近 100 条并提示截断；后续可加聚合接口优化。
- **`route` 展示为 thread 级最近派发值**：一个 Thread 若先 Slow Path 后 Fast Path，历史回复行都可能显示最近 route；对紧凑版徽标足够，不新增逐 entry route 存储（避免改 RoomLog schema）。
- **activity 字段来自进程内 SubAgentManager**：`active_run_id`/`inbox_size`/`running` 为只读派生；进程重启后内存 subagent 丢失，若 thread.status 残留 `running` 不会误报 running（需要 subagent 存在）。inbox 提升窗口通常表现为 `active_run_id` 非空而 `inbox_size` 已被 drain 为 0（`thread.status` 可能为 idle），前端以 `running || inbox_size>0` 判定并持续轮询，避免提前停。
- **Bot 列表 status 为派生**：`working` 基于 active run/thread running，`queued` 基于 inbox_size；不改变 Thread 模型状态字面量，多 Bot 下由 `list_threads` 全量聚合（每 Bot 仅一次读目录）计算；发送/轮询停止/Run once 后刷新 `/api/supervisor/bots` 保持左栏最新。
- **`/bots/{id}/chat` 未接入 v1 UI**：Bot 级会话对话不在紧凑版模拟图中；后端语义不变，未来可加直聊模式，避免本 change 范围膨胀。
- **只读证据接口读取本地文件**：trace/trigger evidence/bot memory 均为 workspace 本地文件；通过 workspace 解析、run_id 校验、条目上限/截断（memory 100 条/400 字、evidence 20 条、traces limit）、跳过损坏/符号链接文件（含目录内链接与 traces 目录本身为链接）控制安全与 payload 大小；不返回绝对 home 路径。
- **Run once 并非零副作用**：Trigger 源只读，但派发的 Worker 按默认模式执行（build 下可写文件）；UI 提示并文档说明；同 workspace run-once 用 asyncio.Lock 串行化，重复点击按钮禁用。
- **`queue_full` 保留输入**：消息可能已被后端写入 Thread 日志（Fast Path 先 append 再 dispatch 失败），UI 保留输入以便重试同时刷新展示 `[queue_full]` 系统条目；重复发送可能产生重复用户日志（与后端既有语义一致，文档说明）。
- **伪造 `| trace:` 后缀边界**：Worker 摘要若本身以 `| trace: ...` 结尾而该 run trace 落盘失败，前端通过正则 + `worker.trace_refs` 成员校验拒绝伪造链接（不匹配时剥离后缀且 trace_ref=null）；极端同线程旧 ref 伪造仍属低风险边界（本地 Worker 输出），记录在案。
- **CSS 作用域与全宽 Bots**：`#app.bots-active` 放宽 max-width 只影响 Bots 视图，切出时移除 class；现有其他视图布局不受影响。
- **测试环境**：Playwright Python 依赖可能不在所有环境；既有 browser tests 用 `importorskip` 并在 chromium 缺失时 skip；纯函数 node 测试不依赖浏览器；后端 API 测试始终运行。

## Pre-Implementation Review

设计阶段完成两轮独立零记忆审阅：grill（`explore-grill-reviewer-web-supervisor-bots-tab-20261217`）首轮 CHANGES_REQUESTED（10 项 HIGH/MEDIUM 发现）已全部回写；设计对抗审阅（`explore-adversarial-reviewer-web-supervisor-bots-tab-20261217`）复审后提出 ADV-1 HIGH 及 ADV-2–ADV-10 MEDIUM 与 9 项 LOW/NIT，均已在本设计回写：

- **ADV-1/2/3**：响应分类先判 HTTP/error/effective_status，`routed` 仅在 `dispatched.status ∈ {running, queued, inbox_queued}` 且无 error 时接受；`dispatched.status=error`/router 下一轮抛错/`router_completed` 有副作用 actions 时仍刷新 threads/feed/bots 并按活动字段轮询（仅只读工具 actions 不清输入）；`reason` 对象安全提取 message/reason，所有文本字段回退；HTTP 错误统一保留输入。
- **细化**：`router_completed` 仅在 actions 含 `SteerWorker/CancelRun/UpdateThread/DispatchWorker/AskUser` 时才清输入，只读 `ListThreads/ReadThread/ReadArtifact/GetWorkflow` 或无 actions 保留输入；trace_ref 成员校验在 `trace_refs` 为空时同样拒绝候选（防伪造后缀）。
- **ADV-4**：合成 running 行按 `active_run_id` 不在已完成 worker run 集合判断，覆盖 inbox 提升后续 run 窗口。
- **ADV-5/6**：active Bot 与 workspace 切换都递增 epoch、重置目标/缓存/定时器与发送状态；共享 workspace 同步改 `applyWorkspaceOptions` 保留当前有效值并回退 localStorage/主 workspace；`showView` 切离 Bots 调 `onHide()` 暂停轮询。
- **ADV-7/10**：所有发送/轮询停止/Run once 后刷新 `/api/supervisor/bots`；轮询仅取活动/变化 Thread 详情并复用空闲缓存。
- **ADV-8/9**：明确 supervisor disabled 优先 403；仅 supervisor enabled + triggers disabled 时 status 200 / run-once 400；懒导入约束限定为 `agent.supervisor` 与 `agent.triggers`（`web.session_trace` 经 `web.session` 顶层已加载，不宣称懒加载）。
- **ADV-11–17**：triggers `last_triggered_at` 基于全量 evidence；run-once 前端按 `status/counts.errors/results` 判定；self_write `recorded_at` 归一化 ISO；`inbox_injection` 按真实 `data.items` 映射；traces 拒绝目录内/外符号链接；trace_ref 正则 + `trace_refs` 成员校验；inbox 提升描述按 `active_run_id` 非空而 `inbox_size` 可能为 0 修正。
- **ADV-18/19**：新增 ADR 任务（`docs/adr/ADR-0010-web-supervisor-bots-tab.md`）；manifest 生成任务移入归档之后；测试清单补齐竞态/契约用例；`worker_license` 口径改为取实际配置值（默认 5/20/3）。

无剩余未处理 medium+ 设计项；对抗批次的修改已逐项写入 design/specs/tasks，待实现后进入 building 审阅闭环。

## Impact Analysis

完整影响面见 `proposal.md` 的 `## Impact Analysis` 表（同一份影响面清单）；实现中如发现新增影响面，先回写 proposal/design 与 tasks 再继续。
