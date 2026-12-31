# Proposal: Web UI Bots Tab（Supervisor v1 前端，紧凑版 v2）

关联 issue：[#355](https://github.com/Xingkai98/asterwynd/issues/355)（跟踪入口）；父路线：[#339](https://github.com/Xingkai98/asterwynd/issues/339)。基线：`origin/master` merge commit `2ac915d0`（PR #351：Supervisor S0–S3 已合入）。主人 2026-12-17 指示：在现有 Web UI 增加 Bots Tab 用于 Supervisor v1，前端单起一个 PR；设计方向确认 **紧凑版 v2**（「我发一行，他回一行」的逐行紧凑对话，不用气泡 + 大卡片）。

## Change Type

- primary: feature
- secondary: []

## Why

Supervisor v1 的后端接口（`/api/supervisor/*`）、Bot/Thread/RoomLog、只读 Router、Worker inbox、只读 Triggers 已随 PR #351 合入，但 Web UI 仍只有 Sessions / Chat / Group / Workflow / Debug 五个视图，用户无法在浏览器里看到 Bot 列表、与 Bot 对话/查看 Thread、观察 Fast/Slow 路由与 Worker 结果证据、查看成本/触发器/Trace，也无法在 UI 中创建 Bot 或执行一次只读 Trigger。缺少前端入口会迫使使用者回到 CLI 或直接读 `.asterwynd/` 文件，Supervisor v1 的「持久 Bot + Thread + 路由 + 证据」闭环无法直观验证。

已确认的紧凑版 v2 设计把对话收敛为逐行事件流（用户一行、Bot/Thread 回复一行 + 内联链接/可展开细节），右栏只读证据抽屉按 Overview / Memory / Cost / Triggers / Trace 分 tab，比气泡 + 大卡片更省空间，也更贴合本仓现有的 harness 式 transcript 与只读证据展示风格。本 change 在不改动 Supervisor S0–S3 核心语义的前提下，交付可用的 Bots Tab 前端及补齐前端所需的最小只读证据接口。

## What Changes

1. **顶部导航与全局状态复用**
   - `web/static/index.html` 新增顶级 Tab「Bots」（与 Sessions / Chat / Group / Workflow 并列）与 `#bots-view`；复用现有 `showView` 视图切换、全局 workspace 选择（`#bots-workspace-select` 与 `#hub-workspace-select` 双向同步，含 localStorage 记忆与 `loadHub()` 重建选项时避免分叉）与 header 布局；header 的 mode 下拉/Apply 仅作用于 Chat WebSocket 会话，Bots 视图激活时禁用并提示（Worker 使用 supervisor 配置模式），Bots 视图内展示 workspace、supervisor enabled/disabled、worker mode 与 HTTP connected/offline pill。
   - `supervisor.enabled=false` 时 Bots Tab 优雅降级为禁用提示（403 `supervisor_disabled`），不弹错、不阻塞其它视图。
2. **三栏布局（桌面）与窄屏折叠**
   - 左栏：Bot 列表（头像、名称、状态点 idle/working/queued、persona、thread 计数/摘要，由后端 Bot payload 派生字段驱动）+「＋新建 Bot」弹窗（name / persona / system_prompt → `POST /api/supervisor/bots`，创建后刷新并选中）+ Triggers 只读面板（cron/fs 源状态、最近触发时间、Run once）。
   - 中栏：当前 Bot 标题区（name、状态 badge、persona、bot_id、home memory 数）+ Chat / Threads 切换 + New Thread。
     - Chat = 紧凑逐行 transcript：用户消息一行（Thread 日志保存的有界文本）；系统事件行（`message_queued` / `queue_full` / `budget_exceeded` 等）；Bot/Thread 回复一行（thread_id、Fast Path / Slow Path Router 徽标、状态、≤100 字摘要、内联 `Trace ↗` / `Thread` / `result_ref ↗` 链接）；可展开细节（goal / trace 路径 / result_ref / run_id）。
     - Threads = 紧凑列表行（thread_id | goal + 摘要 + meta（gate/budget.used/dedupe_key）| 状态徽标 | updated），点击行展开 Thread 详情（元数据 + RoomLog 时间线，日志 >100 条显示截断提示），可从详情设为目标 Thread 继续发送。
     - 底部 composer：Enter 发送 / Shift+Enter 换行 / source: user / Fast/Slow 自动路由提示；New Thread 清除当前目标 thread 让下一条消息走自动路由/创建新 Thread。
   - 右栏只读证据抽屉 Tabs：Overview / Memory / Cost / Triggers / Trace（由后端只读接口与现有 bot/threads payload 驱动；不提供 router_model / triggers 启停 / budget 修改；Memory/Overview 明确标注 home memory 注入属于 Bot 级会话，Thread/Worker 派发不注入）。
   - 窄屏（<960px）折叠为单栏 + 顶部 `Bots / 对话 / 证据` 面板切换（等效底部导航）：无 active Bot 默认 `Bots` 面板，有 active Bot 默认 `对话`；点击 Bot/Trace/Thread 自动切到对应面板。
3. **发送与交互契约**
   - Chat composer 使用 `POST /api/supervisor/bots/{bot_id}/messages`（`{workspace, message, source:"user", wait:false}` + 可选 `thread_id`），归一化 `dispatched` 嵌套字段后完整分类 Slow/Fast 响应：`routed`、`running/queued/inbox_queued`（含 `message_queued`「已排队 · 位置 N」）、`queue_full`（错误提示且保留输入文本）、`budget_exceeded`、`router_completed`（展示 `router_response`；含 `SteerWorker/CancelRun/UpdateThread/DispatchWorker/AskUser` 等副作用 actions 时清输入，否则保留输入）、`router_error`/`unknown_thread`/`thread_not_owned`/HTTP 错误与防御性 `duplicate/suppressed`；误分类不得发生。
   - 发送后刷新 threads/feed；轮询由 threads 派生活动字段 `running` 与 `inbox_size` 驱动（覆盖 `_complete_run → _promote_inbox_after_run` 的 inbox 提升后续 run 窗口），带 `pollInFlight` 与 bot/workspace `epoch` 守卫；完成后刷新 trace/cost/triggers/bot 详情。
   - Chat 的对话流由 active Bot 的 Threads + Thread RoomLog entries（`limit=100`，截断提示）聚合而成（用户条目、trigger 条目、worker 结果条目、system 条目 + 本次会话可关闭瞬态提示），按时间排序；worker 结果解析 `[status] summary | trace: ...`，trace_ref 以条目尾部文本为权威来源，run_id/result_ref 不错配（禁止回退最后一个）；摘要前端 clamp ≤100 字。
   - `Trace ↗` 切右栏 Trace Tab 并加载该 run；`Thread` 切 Threads 视图并展开该 Thread；`result_ref ↗`/行点击展开细节；Threads 中打开 Thread 可查看完整元数据与 RoomLog，并设为发送目标。
   - 新建 Bot、Run once 后刷新并选中/刷新 triggers 证据；Run once 使用 `POST /api/supervisor/triggers/run-once`（默认 `wait:false`，服务端按 workspace 串行化，不阻塞 UI），并接入同一个活动轮询直至派发任务终态。
4. **后端最小增量（不改变 S0–S3 核心语义）**
   - Thread 元数据新增展示用 `route` 字段（`fast` / `router` / 空串），在派发时更新并经 `GET /api/supervisor/threads`、`GET /api/supervisor/threads/{id}` 暴露，供 UI 展示 Fast Path / Slow Path Router 徽标；旧 Thread 记录缺省空串兼容。
   - 新增只读派生活动字段：`thread_activity(thread)`（`active_run_id/running/inbox_size/queued`）进入 `GET /api/supervisor/threads` 列表项与 `GET /api/supervisor/threads/{id}` 的 `activity`；`_bot_payload` 追加 `status`（idle/working/queued）、`thread_count`、`active_threads`、`queued_threads`、`latest_thread`、`memory_count`，由 SubAgentManager 只读访问器与 Threads 全量聚合派生。
   - `GET /api/supervisor/bots/{bot_id}` 响应保留 `bot`/`workspace` 并追加只读 `memory`（home memory 条目、路径、ContextBuilder 注入源与 `scope: bot_session_only` 标注）与 `supervisor`（read_only、9 工具白名单、Fast Path、Worker 许可与 inbox/worker_mode 配置）概览。
   - 新增只读接口：`GET /api/supervisor/cost`（UTC 日预算快照 + 最近 ledger 调用）、`GET /api/supervisor/triggers/status`（triggers 配置/源状态/self-write 与最近 evidence）、`GET /api/supervisor/traces`（按 Bot 过滤的最近 trace 摘要，跳过损坏/非法/链接文件）与 `GET /api/supervisor/traces/{run_id}`（trace 详情）；新增动作接口 `POST /api/supervisor/triggers/run-once`（仅触发既有只读 Trigger 源一次 poll/dispatch，按 workspace 串行化）。
   - 所有新增接口保持 lazy import（`web.server` 模块顶层不 import `agent.supervisor`/`agent.triggers`）、`supervisor.enabled=false` 返回 403 `supervisor_disabled`、workspace 校验、路径安全（trace 文件锚定 workspace `.asterwynd/traces/`）。
5. **测试与文档**
   - 新增后端 API 测试（含全部响应形态契约、活动字段、triggers 基线+二次 run-once、trace 边界、XSS 原样文本）、前端纯函数 node 单测（解析/feed 排序/refs 缺失/响应分类/trace 摘要/成本格式化）、Playwright 浏览器回归（Bots Tab 建 Bot / 发送 / 紧凑 transcript / Thread / 右栏 Tabs / Run once / message_queued+queue_full / 窄屏面板 / 无 JS 错误）。
   - 同步 `openspec/specs/web-ui/spec.md`、`openspec/specs/supervisor/spec.md`、`docs/architecture.md`、`docs/supervisor-v1.md`、`openspec/project.md`、`README.md` 与 `README_EN.md`（同步翻译）。

## Capabilities

### New Capabilities

无。

### Modified Capabilities

- `web-ui`: 新增 Bots Tab（紧凑版 v2）前端、响应式折叠、队列/错误反馈；扩展 Bot 详情与只读证据 API（cost/triggers/traces）及 triggers run-once 动作。
- `supervisor`: Thread 元数据新增展示用 `route` 字段（派发时更新、列表/详情 payload 暴露、旧记录兼容）。

## Reference Implementation Research

- research_tier: full
- status: enabled
- reason: 本 change 是跨 Web 前端（新视图 + 紧凑 transcript + 响应式三栏 + 只读证据抽屉）、后端只读证据接口、Thread 展示字段与浏览器回归的完整功能交付，且需走 grill 与设计对抗审阅；需要对照本仓现有 harness transcript / 群聊三栏 / workflow drawer 模式以及公开 agent 产品（Claude Code、Codex、ChatGPT）的队列可见性、轻量轮询与紧凑事件流交互模式，避免重复造轮子或引入不一致的 UI 协议。
- research questions:
  1. 本仓现有 Web UI 的视图切换、workspace 选择、header mode/status、消息渲染与只读抽屉有哪些可复用接缝？新 Bots Tab 如何不破坏既有测试与布局？
  2. 紧凑逐行 transcript 应如何从现有 Supervisor API（threads + thread RoomLog entries）还原用户行 / worker 结果行 / 系统事件行，并承载 Fast/Slow、状态、摘要、trace/result_ref 与可展开细节？
  3. Supervisor v1 现有 `/api/supervisor/*` 缺少哪些右栏只读证据数据（memory/overview/cost/triggers/traces）？哪些应补最小只读接口而不改核心语义？
  4. 排队/队列满反馈（`message_queued` / `queue_full`）与长任务刷新应采用什么前端模式（轮询 vs 新协议）才能简单、可测、不破坏输入？
  5. 窄屏下三栏如何折叠，既满足桌面紧凑布局又不牺牲可操作性？
- findings:
  1. **本仓既有 Web 接缝**：`web/static/chat.js` 的 `showView(viewName)` 统一控制 `.tab[data-tab]` 与各 `#*-view.active`，已是视图切换唯一入口；`web/static/group.js` 以 `#hub-workspace-select` 作为共享 workspace 概念并实现自包含 IIFE 面板/对话框；`web/static/index.html` 的 workflow 抽屉（`#workflow-drawer`、`.drawer-tabs`）和 `web/static/style.css` 的 720/600 断点提供了既有响应式与 tab 风格先例。`web/server.py` 现有 `/api/supervisor/*` 路由用 `supervisor_services` 按 workspace 缓存 `SupervisorService`、`_bot_payload` 返回身份字段，且有一条子进程测试锁定 `web.server` 顶层不 import `agent.supervisor`。Bots Tab 应复用 `showView`、workspace、header mode/Apply 与连接状态，把自身模块拆为 `bots_model.js`（纯函数，node 可测）+ `bots.js`（DOM 装配）+ `bots.css`，并沿用服务层按 workspace 缓存模式。
  2. **现有 payload 与缺口**：`GET /api/supervisor/threads` 返回 `{id,bot_id,goal,gate,status,dedupe_key,subscriber_mode,worker,budget,updated_at}`；`GET /threads/{id}` 返回 `{thread, seq, entries, truncated}`，`entries` 是 `RoomEntry {seq,speaker,kind,text,ts}`；worker 结果条目文本形如 `[completed] <≤100 字摘要> | trace: .asterwynd/traces/<run_id>.json`，且 `worker` 含 `subagent_id/run_id/run_ids/result_refs/trace_refs`。缺口：Thread 未持久化 Fast/Slow 路由标记；`GET /bots/{id}` 不含 home memory 条目、注入源与 Supervisor 配置概览；无 cost / triggers 状态 / trace 列表与详情接口。最小方案：Thread 元数据新增展示用 `route`（`fast`/`router`）；扩展 Bot 详情响应加 `memory`/`supervisor`；新增 `GET /api/supervisor/cost`、`GET /api/supervisor/triggers/status`、`GET /api/supervisor/traces`、`GET /api/supervisor/traces/{run_id}` 与 `POST /api/supervisor/triggers/run-once`。`SupervisorService` 已有 `cost_ledger.daily_budget_snapshot()/entries_for_day()`、`bot_memory().load_entries()`、`threads.list_threads()`、`AgentArtifactStore` trace 路径与 `TriggerRuntime.describe()/run_once()` 可直接复用，无需改核心路由/预算/Trigger 语义。
  3. **紧凑逐行 transcript 模式（公开产品口径）**：Claude Code / Codex / ChatGPT 的 agent 对话界面均把运行中消息的排队状态显式化（queued position / queue full），将子任务结果收敛为单行摘要 + 详情入口，并把长证据（trace、artifact、成本）放到独立面板/抽屉而非主对话流；本仓 S0 已有 `message_queued`/`queue_full` 非终态契约与 harness 式单列 transcript 先例。对应本 change：Chat 用逐行行（用户/事件/回复）替代气泡，回复行内联 thread_id + Fast/Slow + 状态 + ≤100 字摘要 + Trace/Thread/result_ref 链接，点击行展开 goal/trace/result_ref/run_id；右栏以只读 Tabs 展示 Overview/Memory/Cost/Triggers/Trace。发送采用既有 HTTP `POST /messages`（`wait:false`）+ 轻量轮询 threads 状态，不引入新 WebSocket/SSE 协议；`message_queued` 显示「已排队 · 位置 N」，`queue_full` 显示错误且保留输入文本。
  4. **响应式先例**：现有 `workflow` 抽屉在 <720px 切底部抽屉、`group` 在 <720px 用 sidebar drawer + scrim；Bots 三栏在 <960px 折叠为单栏 + 顶部 `Bots / 对话 / 证据` 面板切换（等效底部导航），桌面恢复 `224px / 1fr / 304px` 三栏。该方案只需 CSS 断点 + 少量 class 切换，可被浏览器测试在窄视口断言。
  5. **可用性与未知项**：本工作区无 `.dev/reference-repos.txt` 与 `.codegraph/`（均为本地未提交资产），以上结合公开产品交互口径与本仓源码逐项核对；未引入任何第三方前端框架/依赖（保持原生 JS/CSS，避免新依赖与构建链）。
- design impact:
  - **D1**：新增 `web/static/bots.js` + `bots_model.js` + `bots.css`，扩展 `index.html` 导航/视图与 `chat.js` 的 `showView`；桌面三栏、窄屏面板切换；Bots 视觉在局部作用域采用主人确认的紧凑版配色。
  - **D2**：Chat 走 `POST /api/supervisor/bots/{id}/messages`（`wait:false`）与 threads/thread RoomLog 聚合，`/bots/{id}/chat` 不进入 v1 紧凑 feed（无 Thread/Worker 证据）；New Thread 清除目标 thread，Thread 详情可设为目标继续 Fast Path 发送。
  - **D3**：Thread 元数据新增 `route` 展示字段；Bot 详情追加 `memory`/`supervisor`；新增 cost/triggers status/traces 列表与详情只读接口及 triggers run-once 动作；保持 lazy import 与 403 禁用语义。
  - **D4**：`message_queued` 显示「已排队 · 位置 N」提示；`queue_full` 与 HTTP 错误显示可读提示且不清空 composer；发送后轻量轮询 running threads 至空闲并刷新证据。
  - **D5**：右栏只读证据 Tabs 只展示不改配置；Memory 条目 body 有界预览；Trace 读取锚定 workspace 且校验 run_id。
  - **D6**：测试三件套（后端 API pytest、node+vm 纯函数单测、Playwright 浏览器回归）+ 既有 web/supervisor 回归；文档同步 web-ui/supervisor 规格与架构/README 双语。

## Impact Analysis

| 影响面 | 说明 |
|--------|------|
| `web/static/index.html` | 新增 Bots 导航 Tab、`#bots-view` 三栏结构、移动端面板切换条、`bots.css` 与 `bots.js`/`bots_model.js` 引用；同步更新存量资产缓存查询参数。 |
| `web/static/chat.js` | `showView` 增加 bots 视图切换与 `#app.bots-active` 全宽 class；不改变既有 chat/group/workflow 行为。 |
| `web/static/bots.js`（新增） | Bots Tab 全部交互：Bot 列表/新建弹窗、Triggers 面板与 Run once、Chat composer/轮询/本地瞬态提示、Threads 列表与详情展开、右栏 Tabs、响应式面板、错误/禁用态。 |
| `web/static/bots_model.js`（新增） | 与 DOM 解耦的纯函数：解析 worker 结果条目、构建时间序 feed、Bot 状态聚合、发送结果分类（message_queued/queue_full/错误）、摘要截断、cost/trace step 格式化；供 node + vm 单测。 |
| `web/static/bots.css`（新增） | 紧凑版 v2 三栏布局、行式 transcript、徽标/链接/展开行、Threads 行、右栏卡片、移动端断点与面板切换样式（局部 CSS 变量，不改全局主题）。 |
| `web/server.py` | 扩展 `_bot_payload` 追加 `status/thread_count/active_threads/queued_threads/latest_thread/memory_count` 派生字段；扩展 `GET /api/supervisor/bots/{bot_id}` 返回 `memory`（PersistentMemory 条目有界预览 + 注入源 + `scope: bot_session_only`）与 `supervisor` 概览；新增 `GET /api/supervisor/cost`、`GET /api/supervisor/triggers/status`、`POST /api/supervisor/triggers/run-once`、`GET /api/supervisor/traces`、`GET /api/supervisor/traces/{run_id}`；全部懒导入 supervisor/triggers（`web.session_trace` 经 `web.session` 顶层已加载，不声称懒加载），禁用返回 403 `supervisor_disabled`，workspace 校验、per-workspace run-once 锁与错误包装保持一致。 |
| `agent/supervisor/models.py` | `Thread` 新增展示字段 `route: str = ""`，`to_dict`/`from_dict` 往返；旧记录缺失默认空串。 |
| `agent/supervisor/service.py` | Fast Path 派发时置 `thread.route="fast"`、Slow Path Router `dispatch_worker_tool` 置 `thread.route="router"`；`list_threads_payload` 暴露 `route` 与派生 `thread_activity` 字段（`active_run_id/running/inbox_size/queued`）；`read_thread_payload` 顶层追加 `activity`；不改变路由/预算/Worker/inbox 核心语义。 |
| 测试 | 新增 `tests/web_tests/test_supervisor_bots_tab.py`（新 API + 响应形态契约 + 活动字段 + route + 禁用/懒导入/路径安全/边界）、`tests/web_tests/test_bots_model_js.py`（node 纯函数）、`tests/web_tests/test_supervisor_bots_tab_browser.py`（Playwright 建 Bot/发送/transcript/Thread/右栏/Run once/队列反馈/窄屏/XSS）；既有 `tests/web_tests`、`tests/supervisor` 回归。 |
| 文档 | 同步 `openspec/specs/web-ui/spec.md`、`openspec/specs/supervisor/spec.md`、`docs/architecture.md`、`docs/supervisor-v1.md`、`openspec/project.md`、`README.md` 与 `README_EN.md`（双语同步）；change 文档与 `workflow-events.jsonl` 受保护写入事件（`current_spec_synced` / `backlog_updated` / `change_archived`）。 |
| 兼容性 | `supervisor.enabled=false` 仍 403 且 Bots Tab 显示禁用提示；旧 Thread 文件缺 `route` 默认空串；无新配置项/依赖；`/api/supervisor/bots/{id}` 为增量字段，既有测试字段不变；S0–S3 CLI/API/benchmark 行为不变。 |
| 安全与失败隔离 | 新接口全部只读（除既有只读 trigger 的 run-once 动作）；trace 读取经 workspace 锚定与 run_id 校验（拒绝路径穿越/保留设备名）；memory body 与 evidence 列表有界；HTML 渲染用 `textContent` 防注入；失败只显示局部错误、不清空输入、不阻塞其它 Tab；TriggerRuntime 构造失败返回结构化错误。 |
| 不影响 | AgentLoop/工具/上下文/SubAgentManager 核心、Supervisor Router 9 工具与归属鉴权、成本预算与 ledger 语义、Trigger 源/过滤/self-write 语义、群聊与 workflow 视图、benchmark runner/report。 |

## Non-Goals

- 不做配置修改 UI：router_model、triggers 启停/规则编辑、budget 调整均只读展示或不提供。
- 不提供 Bot 级独立 `bot_chat` 对话面板（`/api/supervisor/bots/{id}/chat` 后端保持可用，但紧凑版 v2 的对话流以 Thread/Worker 证据为主；未来可另加直聊模式）。
- 不做实时流式输出（不新增 SSE/WebSocket 协议；使用现有 HTTP + 轻量轮询）。
- 不做 Supervisor S4 Watchdog、S5 写事件/审批 UI、artifact 全文查看器、Thread 编辑（goal/gate 修改）或 cancel/steer 控件。
- 不修改 master 分支或无关 PR #350；不提交 `/tmp/asterwynd-mockup/` 参考文件。
