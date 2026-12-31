## ADDED Requirements

### Requirement: Web UI 提供 Bots Tab（Supervisor v1 紧凑版前端）

Web UI SHALL 在顶部导航提供与 Sessions / Chat / Group 并列的「Bots」Tab，并展示 Supervisor v1 的三栏只读/对话界面：

- 顶部导航 SHALL 新增 `data-tab="bots"` 的 Bots Tab；进入 Bots 视图时 SHALL 复用现有全局 workspace 选择概念（`#bots-workspace-select` 与 `#hub-workspace-select` 共享状态双向同步，`applyWorkspaceOptions` 重建 options 时保留当前有效选择/回退 `localStorage['asterwynd.bots_workspace']`/主 workspace，不以主 workspace 覆盖 Bots 选择）、header 布局与连接状态语义；Bots 视图内 SHALL 展示当前 workspace、supervisor enabled/disabled、只读 worker mode 与自有 HTTP connected/offline 状态。header 的 mode 下拉/Apply 仅作用于 Chat WebSocket 会话（不再向 Worker 传递），Bots 视图激活时 SHALL 禁用并给出提示，离开 Bots 时恢复。
- 桌面（>=960px）SHALL 采用三栏布局：左栏 Bot 列表（头像、name、idle/working/queued 状态点、persona、thread 计数/摘要）+「＋新建 Bot」弹窗（`role="dialog"`/Esc/焦点管理；name/persona/system_prompt，提交到 `POST /api/supervisor/bots`，创建后刷新并选中新 Bot）+ Triggers 只读面板（cron/fs 源状态、最近触发时间、Run once）；中栏当前 Bot 的标题区（name、状态 badge、persona、bot_id、home memory 数）+ Chat / Threads 切换 + New Thread；右栏只读证据抽屉 Tabs（Overview / Memory / Cost / Triggers / Trace）。
- Bot 列表状态 SHALL 来自后端 Bot payload 派生字段（`status`、`active_threads`、`thread_count`、`latest_thread`、`memory_count` 等），不依赖截断的 threads 列表自行推导；无 active Bot 时 SHALL 自动选中第一个 Bot，无 Bot 时显示新建引导；发送被接受、任意发送响应刷新、轮询停止与 Run once 后 SHALL 刷新 `GET /api/supervisor/bots` 以更新左栏状态点/计数/摘要。
- 中栏 Chat SHALL 为紧凑逐行 transcript（非气泡/大卡片）：用户消息一行（显示 Thread 日志保存的有界文本）；系统事件行（如 `message_queued` / `queue_full` / `budget_exceeded`）；Bot/Thread 回复一行，含 thread_id、Fast Path / Slow Path Router 徽标、状态、≤100 字摘要（前端对摘要 clamp 到 ≤100 字）与内联 `Trace` / `Thread` / `result_ref` 链接；回复行点击或链接 SHALL 可展开 goal / trace 路径 / result_ref / run_id 细节。回复的 trace_ref SHALL 以条目文本尾部 ` | trace: <ref>` 为候选，仅当匹配 `^\.asterwynd/traces/[A-Za-z0-9_-]+\.json$` 且属于该 Thread 的 `worker.trace_refs`（`trace_refs` 为空时同样拒绝）时才采信（否则剥离后缀且 trace_ref 为 null）；run_id/result_ref SHALL 按位对应，缺失时为 null 且不得回退到最后一个 ref。
- Chat feed SHALL 由 active Bot 的 `GET /api/supervisor/threads?bot_id=&limit=100` 与各 Thread `GET /api/supervisor/threads/{id}?limit=100`（并发有界）聚合并按时间排序；列表或 Thread 返回 `truncated=true` 时 SHALL 显示「仅显示最近 100 个 Thread / 100 条日志」提示。Thread `running`（派生）为真且 `active_run_id` 尚无对应已完成 worker 结果（或 `running=false && inbox_size>0`）时 SHALL 显示合成 running/queued 行（含排队的 `inbox_size` 信息），不得仅以 `worker.run_ids` 长度判断。
- Threads 视图 SHALL 为紧凑列表行（thread_id | goal + 摘要 + meta（gate/budget.used/dedupe_key）| 状态徽标 | updated），点击行 SHALL 展开该 Thread 详情（元数据 + RoomLog 时间线）并可从详情设为目标 Thread 继续发送；New Thread SHALL 清除目标 Thread 让下一条消息走自动路由/创建新 Thread。
- 右栏 Tabs 为只读证据展示：Overview（Bot 身份 persisted、session、home memory 路径/数量、Bot 级会话注入源标注；Supervisor read_only、9 工具白名单、Fast Path、Worker 许可（默认 active 5 / queue 20 / depth 3，取实际配置值）、worker_mode、当前 Worker；最近活动）、Memory（home memory 条目 + 注入检查，并明确标注 home memory 注入属于 Bot 级会话 `/chat`、Thread/Worker 派发不注入）、Cost（UTC 当日 used/limit/bar/reserved/unattributed/budget_exceeded + 最近 ledger 调用）、Triggers（cron/fs 状态、self-write 抑制、dedupe key、最近 evidence）、Trace（最近 run 列表 + 选中 run 的 step 时间线，按真实 step data 字段映射（`inbox_injection` 读取 `data.items`）并对未知类型做有界通用预览）。右栏 SHALL NOT 提供 router_model / triggers 启停 / budget 等配置修改入口。
- 发送响应归一化 `dispatched` 嵌套字段（合并 `error`/`message`/`reason`（对象安全提取）/`status`/`inbox_position`/`queued`）后 SHALL 完整分类且错误优先：HTTP >=400/网络失败/JSON 无效 → 错误并保留输入；`queue_full`（顶层/`dispatched`/error）→ 错误提示并**保留 composer 输入文本**；`budget_exceeded`/`daily_usd_budget_exceeded` → 错误提示并保留输入；`effective_status` 属于 `error/unknown_thread/thread_not_owned/unknown_action/missing_thread_id` 或 error 非空或 `router_error` → 错误提示并保留输入（`unknown_thread`/`thread_not_owned` 清除目标 thread）；`status="routed"` 仅当 `effective_status ∈ {running, queued, inbox_queued}` 且无 error 且有 `thread_id` 时视为已接受派发（清输入、刷新并轮询）；Fast Path `running/queued/inbox_queued` 同样视为已接受；`router_completed` 的 `actions` 含副作用动作（`SteerWorker/CancelRun/UpdateThread/DispatchWorker/AskUser`）时 SHALL 展示动作名与 `router_response` 并清输入（随后刷新/按活动轮询）；仅含只读工具（`ListThreads/ReadThread/ReadArtifact/GetWorkflow`）或无 actions 时展示 `router_response` 并保留输入；`duplicate`/`suppressed` 仅作防御性提示。任何 POST 响应后（含错误/side-effect/router_completed）SHALL 刷新 threads/feed/bots，再按刷新后的派生活动字段决定是否轮询。
- 响应 `queued=true` 或 `status=inbox_queued` 时 SHALL 显示包含「已排队 · 位置 N」的 `message_queued` 提示（`N` 取顶层或 `dispatched` 内的 `inbox_position`，缺失时显示「已排队」）；瞬态提示 SHALL 可关闭/可收敛（`message_queued` 在该 thread 刷新为 `running=false && inbox_size=0` 后自动移除），Bot/workspace 切换时清空。
- 发送/刷新后 SHALL 在 active Bot 任一 Thread 的派生活动字段 `running=true` 或 `inbox_size>0` 时每 1200ms 轮询 threads/详情直至全部空闲（单次 `pollInFlight` 防重叠；活动轮询仅请求活动/`updated_at` 变化或未缓存的 Thread 详情并复用空闲缓存；Bot/workspace 切换递增 `epoch` 丢弃旧响应且重置目标 Thread/缓存/定时器/发送状态；离开 Bots 视图暂停定时器、返回时刷新恢复），完成后刷新 bot 列表/详情、traces、cost、triggers；Run once 后同样刷新并进入该轮询直至派发任务终态。
- 窄屏（<960px）SHALL 折叠为单栏并提供等效面板导航（`Bots / 对话 / 证据`）：无 active Bot 默认显示 `Bots` 面板，有 active Bot 默认显示「对话」面板；点击 Bot 切到对话，点击 Trace 链接切到证据，点击 Thread 链接切到对话并展开详情；桌面隐藏面板导航。顶部导航在 390px 视口 SHALL 可横向滚动/换行而不遮挡。
- 所有服务端字符串（Bot 名/persona、记忆、RoomLog、摘要、trace/evidence）SHALL 以纯文本 DOM 渲染，不得作为 HTML 注入执行。
- `GET /api/supervisor/bots` 等接口返回 403 `supervisor_disabled` 时，Bots 视图 SHALL 显示 supervisor 未启用提示与配置说明，不得抛出未捕获异常或阻塞其他 Tab。

#### Scenario: 顶部导航进入 Bots 并新建 Bot

- **GIVEN** `supervisor.enabled=true` 的 Web app 与浏览器打开页面
- **WHEN** 点击顶部导航 Bots Tab 并点击「＋新建 Bot」填写 name/persona/system_prompt 后提交
- **THEN** 导航 SHALL 激活 Bots Tab 且 Bots 视图显示
- **AND** 前端 SHALL POST `/api/supervisor/bots`（带当前 workspace）并在成功后刷新 Bot 列表、选中新 Bot、展示其 title/Overview 信息
- **AND** 弹窗 SHALL 可被 Esc 关闭且无未捕获 JS 错误

#### Scenario: 紧凑逐行 Chat 展示发送结果与证据链接

- **GIVEN** 已选中 Bot 且 `POST /api/supervisor/bots/{id}/messages` 经 Slow Path Router 返回 `status="routed"` 与 `dispatched.status="running"`，Worker 最终终态完成
- **WHEN** 用户在 composer 输入消息并按 Enter
- **THEN** Chat 视图 SHALL 先展示用户一行，随后展示 Bot/Thread 回复一行（thread_id、Fast/Slow 徽标、completed 状态、≤100 字摘要、Trace/Thread/result_ref 链接）
- **AND** 左栏 Bot 状态与 thread_count SHALL 随刷新（idle→working→idle）更新
- **AND** 前端 SHALL 继续轮询派生活动字段直至 `running=false && inbox_size=0`（覆盖 inbox 提升的后续 run）
- **AND** 点击 Trace 链接 SHALL 切到右栏 Trace Tab 并加载该 run 的 step 时间线
- **AND** 点击 Thread 链接 SHALL 切到 Threads 视图并展开该 Thread 详情（含 RoomLog 条目）
- **AND** 点击回复行 SHALL 展开 goal/trace/result_ref/run_id 细节

#### Scenario: message_queued 与 queue_full 反馈

- **GIVEN** 一个忙 Worker 的 Thread 已有活跃 run 且其 inbox 未满/已满
- **WHEN** 用户向该 Thread 再次发送消息且后端分别返回 `status=inbox_queued, queued=true, inbox_position=N`（Fast Path）与 `status=queue_full`（或 Slow Path `dispatched.status=queue_full`）
- **THEN** 前者 SHALL 显示包含「已排队 · 位置 N」的 `message_queued` 提示行，输入框清空；该 thread 刷新为 `running=false && inbox_size=0` 后该提示 SHALL 自动移除
- **AND** 后者 SHALL 显示可读的 `queue_full` 错误提示，输入框 SHALL 保留原文、发送按钮恢复可用、不出现未捕获错误

#### Scenario: Slow Path 错误与 router_completed 分类

- **GIVEN** Slow Path Router 返回 `status="routed"` 但 `dispatched.status="error"/"thread_not_owned"`（或 HTTP 4xx、`router_error`、`queue_full`）
- **WHEN** 用户发送消息
- **THEN** 前端 SHALL 按错误分支显示可读提示（优先于 `routed`）、保留输入、不误清目标（除非 `unknown_thread`/`thread_not_owned`），并刷新 threads/bots
- **AND** 当 `router_completed` 的 `actions` 含副作用动作（`SteerWorker/CancelRun/UpdateThread/DispatchWorker/AskUser`）时 SHALL 显示动作与 `router_response` 并清输入；仅只读查询或无 actions 时保留输入并展示 `router_response`

#### Scenario: 切换 Bot 与工作区保护

- **GIVEN** 用户在 Bots 选择非主 workspace 并选中 Bot A 后发起发送
- **WHEN** 发送未返回时切换到 Bot B 或切换到 Sessions 再回到 Bots
- **THEN** active Bot/workspace 切换 SHALL 递增 epoch 并重置目标 Thread/feed/notices/定时器/发送状态；旧响应 SHALL 被丢弃且不清空新 Bot 输入
- **AND** 切换 Sessions 再回 Bots 后 workspace 选择 SHALL 保持非主 workspace B

#### Scenario: Run once 刷新 triggers 证据且新建 Bot 选中

- **GIVEN** `supervisor.enabled=true`、`triggers.enabled=true` 且 fs trigger 源基线已建立
- **WHEN** 用户修改被监视文件后在 Bots 左栏/Triggers Tab 点击 Run once
- **THEN** 前端 SHALL POST `/api/supervisor/triggers/run-once`（当前 workspace），请求中按钮禁用
- **AND** 完成后 SHALL 按 `result.status`/`counts.errors`/`results` 显示结果提示并刷新 triggers 状态与最近 evidence、对话流、bots 与 traces/cost，并在有活动 thread 时轮询至终态
- **AND** 未知 source 的 HTTP 200 `status="error", error="unknown_source"` SHALL 显示错误提示

#### Scenario: 窄屏折叠与面板切换

- **GIVEN** 浏览器视口宽度小于 960px
- **WHEN** 打开 Bots Tab
- **THEN** 三栏 SHALL 折叠为单栏并显示 `Bots / 对话 / 证据` 面板切换控件
- **AND** 无 active Bot 时默认 `Bots`，有 active Bot 时默认「对话」；点击 Bots 显示左栏，点击 Bot 后切回对话，点击 Trace 链接切到证据面板

#### Scenario: Supervisor 禁用时优雅降级

- **GIVEN** 默认配置（`supervisor.enabled=false`）的 Web app
- **WHEN** 打开 Bots Tab
- **THEN** 前端收到 403 `supervisor_disabled` SHALL 显示 supervisor 未启用的说明
- **AND** 页面无未捕获 JS 错误，新建/发送/Run once 控件不可用或给出同一说明

### Requirement: Web Supervisor 只读证据 API、活动派生与 Thread 路由展示

Web 服务 SHALL 在既有 `/api/supervisor/*` 基础上提供以下只读证据接口与最小展示/活动字段（全部保持 `supervisor.enabled=false` 返回 403 `supervisor_disabled`（优先于 triggers 判断）、workspace 走 `resolve_workspace` 校验、`web/server.py` 顶层不 import `agent.supervisor`/`agent.triggers`）：

- `GET /api/supervisor/bots`、`POST /api/supervisor/bots`、`GET /api/supervisor/bots/{bot_id}` 的 `bot` payload SHALL 在既有字段上追加只读派生字段：`status`（`working` 若任一 Thread running/active；否则 `queued` 若任一 Thread `inbox_size>0`；否则 `idle`）、`thread_count`、`active_threads`、`queued_threads`、`latest_thread`（最近更新 Thread 的 `{id,goal,status,updated_at}` 或 null）、`memory_count`。
- `GET /api/supervisor/threads` 列表项 SHALL 追加 `route`（`fast`/`router`/空串）与派生活动字段 `active_run_id`/`running`/`inbox_size`/`queued`；`GET /api/supervisor/threads/{thread_id}` SHALL 在顶层追加同结构 `activity` 字段，且 `limit` 默认 24/上限 100 与 `truncated` 语义保持既有。派生 `running` SHALL 为 `active_run(subagent_id)` 存在或（`thread.status=="running"` 且该 subagent 仍存在于 manager）；`inbox_size` SHALL 来自 `SubAgentManager.inbox_size`。这些字段只读，SHALL NOT 改变路由/预算/Worker 语义。
- `GET /api/supervisor/bots/{bot_id}` SHALL 在既有 `{bot, workspace}` 基础上追加 `memory`（home memory 目录（workspace 相对）、`count`、按 name 排序最多 100 条 `entries` 与 `entries_truncated`、条目 `name/description/type/importance/created_at/last_accessed_at/body_preview`（body 截断 400 字）、`context_sources: ["BotIdentity","MemoryIndex","ThreadDigest"]`、`injection: {context_builder: true, memory_index: true, scope: "bot_session_only"}`、`note` 说明 Thread/Worker 不注入）与 `supervisor`（`enabled/read_only/router_model/router_max_iterations/summary_chars/max_inbox_items/tool_whitelist`（9 工具）/`fast_path`/`worker_license`（取实际配置值，默认 `max_active=5/max_queued_runs=20/max_depth=3`）/`worker_inbox_enabled`/`worker_mode`）。
- `GET /api/supervisor/cost?workspace=` SHALL 返回 `{workspace, snapshot, budget_exceeded, recent}`：`snapshot` 来自共享 `CostLedger.daily_budget_snapshot()`（UTC 日、enforced、limit/used/reserved/remaining/unattributed）；`budget_exceeded` 仅在 `enforced && remaining_usd is not None && remaining_usd <= 0` 时为 true（`enforced=false` 时不得比较 None）；`recent` 为该 UTC 日 ledger 倒序最近至多 10 条调用摘要。
- `GET /api/supervisor/triggers/status?workspace=` SHALL 返回 `{workspace, enabled, config, sources, rules, self_writes, recent_evidence, evidence_total, error_count, last_evidence}`：`config` 为 `describe_triggers_config` 描述；全量读取一次 evidence 后由同一列表计算 `evidence_total`、`error_count`（`summary in {error,queue_full,rejected}` 或 `status in {error,router_error,queue_full,budget_exceeded}`）、`last_evidence`（最后一条或 null）与每个 source 的 `last_triggered_at`（全量 evidence 中该 source_id 最新 `ts` 或 null）；`recent_evidence` 为 oldest→newest 最近至多 20 条；`sources` 在配置描述上追加 `state` 摘要（cron：`version/mode/last_evaluated/last_bucket/pending` 计数与至多 20 个 pending buckets；fs：`initialized/tracked_files/seq`——不得返回完整 fs files 快照）、`last_triggered_at` 与 `pending` 计数；`self_writes` 含 `count` 与最近至多 10 条 newest-first 摘要（相对路径/sha256/size/tool/actor_run_id/`recorded_at` 归一化为 UTC ISO 字符串）。`supervisor.enabled=true && triggers.enabled=false` 时 status SHALL 返回 200 且 `enabled=false`（sources 按配置列出、state/evidence 仍返回）。
- `POST /api/supervisor/triggers/run-once` SHALL 调用既有 `TriggerRuntime.run_once` 执行一次只读 Trigger poll/dispatch（`source` 可为空；`wait` 默认 false）；同一 workspace 的 run-once SHALL 用 asyncio.Lock 串行化（避免 runtime 内 `_offered`/bus pending 交错）；返回 `{workspace, ...run_once_result}`；`supervisor.enabled=false` 时 403 `supervisor_disabled`；`supervisor.enabled=true && triggers.enabled=false` 时 SHALL 返回 400 `{error:"triggers_disabled"}`；未知 source SHALL 返回 HTTP 200 `status="error", error="unknown_source"`；单事件派发失败体现在 `counts.errors` 与 `results[*].status/error`；runtime 构造/执行失败返回结构化错误。只读源派发的 Worker 仍按 supervisor/manager 默认模式执行，文档与 UI 须说明 Run once 并非零副作用。
- `GET /api/supervisor/traces?workspace=&bot_id=&limit=` SHALL 扫描 `<workspace>/.asterwynd/traces/*.json` 返回最近 trace 摘要 `{run_id, trace_ref, task_id, session_id, mode, status, duration_seconds, step_count, updated_at, size_bytes, thread_id?}`（按 mtime/updated_at 倒序，limit 1..100 默认 20，返回 `count`（返回条数）/`matched_total`/`truncated`）；给定 `bot_id` 时校验 Bot 存在（否则 404 `unknown_bot`）并用该 Bot 全量 Threads 的 worker run_id/trace_ref 建立 run→thread 映射后仅返回映射内 run；traces 目录本身为符号链接或逃逸 workspace 时返回空/不访问外部；非法 run_id/目录内或目录外符号链接文件/损坏 JSON SHALL 被跳过而非整表 500。
- `GET /api/supervisor/traces/{run_id}?workspace=` SHALL 拒绝符号链接路径并用 `web.session_trace.run_trace_path` 做 workspace 锚定解析返回 `{workspace, run_id, trace_ref, trace}`；非法 run_id/保留名/符号链接返回 400 `invalid_run_id`，不存在返回 404 `trace_not_found`，JSON 损坏返回 500 `trace_corrupt`，不得读取 workspace `.asterwynd/traces/` 之外的文件。
- Thread 元数据 SHALL 新增展示用 `route` 字段（`fast` / `router` / 空串，缺省空串）：Slow Path Router 派发（`dispatch_worker_tool`）SHALL 将 Thread `route` 置为 `router`；Fast Path thread 命中/规则路由派发（`_fast_action` dispatch）SHALL 置为 `fast`；`route` SHALL 在 Thread metadata 持久化并经 threads 列表/详情暴露；旧 Thread 记录缺 `route` 时 SHALL 读回空串；`route` 仅作展示，SHALL NOT 改变路由/去重/预算/抑制语义。
- 懒导入约束：`web/server.py` 模块顶层 SHALL NOT 导入 `agent.supervisor` 或 `agent.triggers`（`import web.server` 后两者不在 `sys.modules`；`web.session_trace` 经 `web.session` 顶层已加载，不声称懒加载；trace handler 内导入 `run_trace_path` 即可）。

#### Scenario: Bot 详情返回 memory 与 supervisor 概览

- **GIVEN** `supervisor.enabled=true`，Bot 的 home memory 中保存了若干条目
- **WHEN** 请求 `GET /api/supervisor/bots/{bot_id}`
- **THEN** 响应 SHALL 保留既有 `bot` 字段并包含 `memory.count == 条目数`、条目字段（body_preview 有界、按 name 排序）与 `injection.scope == "bot_session_only"`
- **AND** `supervisor.tool_whitelist` SHALL 恰好为 9 个白名单工具且 `worker_license` 等于实际配置值（默认 5/20/3）、含 `worker_mode`
- **AND** Bot payload 的派生 `status`/`thread_count`/`latest_thread`/`memory_count` SHALL 与 Threads/memory 事实一致

#### Scenario: Thread 活动字段覆盖 inbox 提升窗口

- **GIVEN** 某 Thread 的 Worker 正在运行，用户又向同一 Thread 发送一条消息使 inbox 非空
- **WHEN** 第一个 run 完成并提升 inbox 后续 run 期间查询 `GET /api/supervisor/threads` 与 `GET /api/supervisor/threads/{id}`
- **THEN** 派生活动字段 SHALL 在后续 run 运行/排队期间保持 `running=true`（`active_run_id` 指向后续 run，`inbox_size` 可能已被 drain 为 0，即使 `thread.status` 已为 idle）
- **AND** 直到后续 run 终态且 inbox 为空后 `running=false && inbox_size=0`

#### Scenario: Cost 与 Triggers 只读证据

- **GIVEN** `supervisor.enabled=true`、共享 ledger 有当日调用记录，且存在 triggers enabled 与 triggers disabled 两种配置
- **WHEN** 请求 `GET /api/supervisor/cost` 与 `GET /api/supervisor/triggers/status`
- **THEN** cost 响应 SHALL 含与 ledger 一致的 UTC 日期/used/reserved/unattributed 与最近 ledger 调用列表；`enforced=false` 时 `budget_exceeded=false`
- **AND** triggers 启用时 status SHALL 含源状态摘要（fs `tracked_files`/`initialized`）、self_writes（`recorded_at` ISO）、recent_evidence 与 last_evidence（`evidence_total`/`error_count` 非负，且 >20 条 evidence 时 `last_triggered_at` 仍由全量计算）
- **AND** `supervisor.enabled=true && triggers.enabled=false` 时 status 返回 200 且 `enabled=false`，`POST /api/supervisor/triggers/run-once` 返回 400 `triggers_disabled`

#### Scenario: Trace 列表与安全详情读取

- **GIVEN** 某 Bot 的 Worker run 产生了 `.asterwynd/traces/<run_id>.json`，目录中另有其他 Bot 的 trace、损坏 JSON、非法文件名与符号链接
- **WHEN** 请求 `GET /api/supervisor/traces?bot_id=<bot_id>` 与 `GET /api/supervisor/traces/{run_id}`
- **THEN** 列表 SHALL 只含该 Bot 的 run 摘要（status/duration_seconds/trace_ref/thread_id），跳过损坏/非法/符号链接文件且不 500
- **AND** 详情 SHALL 返回含 `steps` 的 trace 对象
- **AND** 非法 run_id（含路径穿越/绝对路径/保留名）或符号链接 SHALL 返回 400 且不访问 workspace 之外文件；不存在 run 返回 404

#### Scenario: Thread route 随 Fast/Slow 派发更新

- **GIVEN** `supervisor.enabled=true` 与确定性脚本 LLM
- **WHEN** 先以自由文本经 Slow Path Router 派发创建 Thread，再以同一 `thread_id` 提交第二条消息走 Fast Path
- **THEN** 第一次派发后 Thread `route` SHALL 为 `router`
- **AND** 第二次派发后 Thread `route` SHALL 为 `fast`
- **AND** `GET /api/supervisor/threads` 与 `GET /api/supervisor/threads/{thread_id}` 的 `thread.route` SHALL 反映最新值
- **AND** 旧 Thread JSON 缺少 `route` 字段时读取结果 `route` 为空串

#### Scenario: 禁用配置下新接口 403 且模块保持懒导入

- **GIVEN** 默认配置（`supervisor.enabled=false`）启动的 Web app
- **WHEN** 请求 `GET /api/supervisor/cost`、`GET /api/supervisor/triggers/status`、`POST /api/supervisor/triggers/run-once`、`GET /api/supervisor/traces`、`GET /api/supervisor/traces/x`
- **THEN** 每个响应 SHALL 为 403 且 `error="supervisor_disabled"`
- **AND** 仅 `import web.server` 后 `agent.supervisor` 与 `agent.triggers` 模块 SHALL NOT 出现在 `sys.modules`
