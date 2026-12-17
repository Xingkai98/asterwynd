# Grill Design Review: web-supervisor-bots-tab

> **审阅者**：独立零记忆 Explore subagent（`explore-grill-reviewer-web-supervisor-bots-tab-20261217`），与实现作者（`orca-session-32131f7f-e156-45b8-a419-1f28a2af6c6c`）不同；只读审阅 change 目录与仓库源码，不共享作者会话上下文。
> **审阅对象**：`openspec/changes/web-supervisor-bots-tab/`（proposal.md、design.md、tasks.md、specs/web-ui/spec.md、specs/supervisor/spec.md）初始版本；基线 `origin/master` `2ac915d0`。
> **主人确认**：紧凑版 v2 布局与「看 + 聊 + 建 Bot」v1 范围由主人于 2026-12-17 确认（开始开发、前端单起一个 PR）。
> **处置**：grill 首轮 verdict 为 CHANGES_REQUESTED（10 项发现，含 2 HIGH / 8 MEDIUM / 5 LOW-NIT）；已全部回写 design/specs/tasks，进入设计对抗审阅。

## Confirmed Decisions

- **决策**: Bots Tab 采用现有 `showView` 唯一视图入口 + 自包含 IIFE 模块拆分（`bots_model.js` 纯函数 + `bots.js` DOM + `bots.css`），新增 `data-tab="bots"` 与 `#bots-view`；静态资源名避开 `transcript` 以兼容既有浏览器测试的通配拦截约定。来源: `web/static/index.html:16-23,229-240`、`web/static/chat.js:291-316,2346-2353`、`web/static/group.js:817-820`、`tests/web_tests/test_server.py:417-420`。
- **决策**: v1 紧凑 Chat 走 `POST /api/supervisor/bots/{bot_id}/messages` + Threads/RoomLog 聚合，不接入 `/bots/{id}/chat`（Bot 级会话 `SessionStore` 无 Thread/Worker 证据；后端 `/chat` 保持可用，直聊 UI 列为 Non-Goal）。来源: `agent/supervisor/service.py:177-180,514-629,1059-1120`、`agent/supervisor/threads.py:137-195,223-234`、`agent/supervisor/bot.py:140-204`、`web/server.py:599-654`、`design.md` Decision 2。
- **决策**: 发送响应必须归一化 Slow Path 的 `dispatched` 嵌套对象后完整分类：`status="routed"`（Slow Path 已派发）与 `running/queued/inbox_queued` 视为已接受；`queue_full` 保留输入；`router_completed`（无 Thread/日志）保留输入并展示 `router_response`；`router_error`/`unknown_thread`/`thread_not_owned`/HTTP 错误保留输入；`inbox_position`/`reason` 从顶层或 `dispatched` 合并读取。来源: `agent/supervisor/router.py:194-210`、`agent/supervisor/service.py:590-606,813-852`、`agent/subagent/manager.py:1223-1261`、`design.md` Decision 2。
- **决策**: 轮询与 Bot 状态点不能只依赖 `thread.status`（`_complete_run` 先 listener 将 thread 置 idle、随后 `_promote_inbox_after_run` 再启动后续 run，且后续 run_id 终态前不写回 `worker.run_ids`）；必须新增只读派生活动字段 `thread_activity(thread) = {active_run_id, running, inbox_size, queued}`（来自 `SubAgentManager.active_run/inbox_size` 与 subagent 存在性），进入 threads 列表项与 `read_thread` 顶层 `activity`；Bot payload 派生 `status/thread_count/active_threads/queued_threads/latest_thread/memory_count`。来源: `agent/subagent/manager.py:1102-1198,1720-1770,1920-1980`、`agent/supervisor/threads.py:186-194`、`agent/supervisor/service.py:186-207`、`design.md` Decision 3。
- **决策**: Thread 新增展示用 `route: str = ""`，`_fast_action` dispatch 置 `fast`、`dispatch_worker_tool` 置 `router`，由 `to_dict`/`from_dict` 往返并经 threads 列表与详情暴露；旧记录缺省空串；仅作展示，不改路由/去重/预算语义。来源: `agent/supervisor/models.py:73-156`、`agent/supervisor/service.py:186-210,631-724`、`agent/supervisor/threads.py:223-234`、`design.md` Decision 3。
- **决策**: 右栏只读证据接口复用既有数据源与安全接缝：`memory` 来自 `PersistentMemory.load_entries()`（有界条目/正文截断，并明确注入仅属 Bot 级会话）；`cost` 来自共享 `CostLedger.daily_budget_snapshot()/entries_for_day()`（enforced=false 时 `budget_exceeded=false` 不比较 None）；`triggers/status` 来自 `describe_triggers_config` + `TriggerStateStore` + `SelfWriteRegistry`（源状态摘要不返回 fs 全量快照）；`run-once` 复用 `TriggerRuntime.run_once` 并按 workspace 串行化；`traces` 列表/详情复用 workspace 锚定 `run_trace_path` 并跳过损坏/非法/符号链接文件。来源: `agent/cost_tracker.py:518-589`、`agent/memory/persistent.py:378-439`、`agent/triggers/runtime.py:68-147,332-424`、`agent/triggers/sources/__init__.py:35-70`、`agent/triggers/store.py:72-94`、`agent/triggers/self_write.py:1-150`、`web/session_trace.py:44-73`、`design.md` Decision 3/4。
- **决策**: Chat feed 与 Worker 结果解析以 RoomLog 条目文本尾部 ` | trace: <ref>` 为 trace_ref 权威来源，run_id 由 trace 文件名 stem 推导（无 ref 时仅在数组长度匹配时按位取），result_ref 按位取、缺失为 null、禁止回退最后一个；摘要前端 clamp 到 ≤100 字；用户行是 Thread 日志保存的 ≤240 字有界文本而非完整原文；threads/thread 详情请求 `limit=100` 并消费 `truncated` 显示提示。来源: `agent/supervisor/threads.py:19-32,137-234`、`agent/supervisor/service.py:1077-1115`、`agent/config.py:1722-1731`、`design.md` Decision 2。
- **决策**: 全局 workspace 以 Bots 自身 select + localStorage 记忆并与 hub select 双向同步（`loadHub()` 重建 options 不触发 change，Bots render 时回写 hub 避免分叉）；Bot/workspace 切换递增 epoch 丢弃旧响应，轮询单次 `pollInFlight` 防重叠；瞬态提示可关闭且 `message_queued` 在对应 thread 空闲后自动收敛。header mode 下拉/Apply 仅作用于 Chat WebSocket 会话，Bots 激活时禁用并提示，Worker 以 supervisor 配置模式运行；Bots 使用自有 HTTP connected/offline pill。来源: `web/static/chat.js:2014-2020,2148-2173,2301,2346-2356`、`agent/supervisor/service.py:744-755`、`agent/supervisor/bot.py:160-194`、`design.md` Decision 1/2。
- **决策**: 桌面 `224px / 1fr / 304px` 三栏、`<960px` 单栏 + `Bots / 对话 / 证据` 面板切换（无 active Bot 默认 Bots，有 active Bot 默认对话）与 `#app.bots-active { max-width: none; }` 只作用于 Bots 视图；弹窗 `role=dialog`/Esc/焦点管理；全部服务端文本用 `textContent` 渲染防 XSS。来源: `web/static/style.css:36-75,1164-1180,2284-2320`、`web/static/index.html:135-158`、`design.md` Decision 5。
- **决策**: 测试三层结构（后端 pytest/ASGI 真实响应形态与边界、node+vm 纯函数、fake uvicorn + Playwright 且 `importorskip`/chromium 缺失 skip）符合仓内先例；受保护写入需 `workflow-events.jsonl` 的 `current_spec_synced`/`backlog_updated`/`change_archived` 事件，归档后以归档目录名生成三份 witnessloop manifest。来源: `tests/web_tests/test_group_status_js.py:1-45`、`tests/web_tests/test_supervisor_s0_seams_browser.py:1-100`、`tests/web_tests/test_supervisor_s2_web.py:63-146`、`.witnessloop/policy.json:1-31`、`scripts/check_openspec_artifacts.py`、`design.md` Decision 6。

## Open Questions

无

## User Confirmation

主人已于 2026-12-17 确认紧凑版 v2 布局与设计方向（「开始开发」，前端单起一个 PR）；本 change 无需停轮裁决的 Open Question。设计方向、范围（看 + 聊 + 建 Bot）、布局与单 PR 交付均由主人确认，故 `## Open Questions` 为空。

## 设计与实现审查发现（首轮 → 已回写处置）

1. **[HIGH] Slow Path 响应分类与轮询条件不完整**：`routed`/`dispatched` 嵌套/`router_completed`/`router_error`/`unknown_thread` 等分类缺失，`inbox_position` 只在嵌套对象中。→ 已回写 `design.md` Decision 2 分类表与 `specs/web-ui` 响应分类条款，并将加入后端/纯函数契约测试。
2. **[HIGH] Thread/Bot 活动信号缺失（inbox 提升后续 run 窗口、Bot queued 状态）**：仅靠 `thread.status` 会提前停轮询且无法表达 queued。→ 已新增 `thread_activity` 派生字段（`active_run_id/running/inbox_size/queued`）与 Bot payload 派生字段，并写入 design/spec/tasks。
3. **[MEDIUM] Bot 列表状态/计数/摘要无数据来源**：`/bots` 仅身份字段、threads 默认截断。→ 已扩展 `_bot_payload` 派生字段（status/thread_count/active_threads/queued_threads/latest_thread/memory_count）并规定全量聚合。
4. **[MEDIUM] header mode/Apply 与 `#status` 语义冲突**：mode 仅作用 Chat WS、Worker 用 manager 配置模式。→ 已明确 Bots 激活时禁用 header mode 控件并提示，Bots 使用自有 HTTP 连接 pill，并同步 spec 措辞。
5. **[MEDIUM] `read_thread` 默认 limit=24 与“全部 RoomLog”不符**：→ 已明确 threads/thread 请求 `limit=100`、消费 `truncated` 显示截断提示，并补测试。
6. **[MEDIUM] Worker refs 按位/回退 last 会错配**：trace/result 落盘失败时数组变短。→ 已改为 trace_ref 以条目尾部文本为权威、run_id 由 trace 文件 stem 推导、result_ref 按位缺失为 null、禁止回退 last。
7. **[MEDIUM] workspace 同步/切换竞态/提示生命周期未闭合**：`loadHub()` 覆盖 hub select、旧响应写新 Bot、重叠轮询、`message_queued` 永久滞留。→ 已规定 Bots select + localStorage 与 hub 双向同步、epoch + `pollInFlight`、notices 可关闭且空闲收敛。
8. **[MEDIUM] 测试策略缺口**：真实响应形态、inbox 提升、fs 基线+修改后 Run once、XSS、未知 trace step、traces 边界、懒导入 triggers、竞态。→ 已补入 Decision 6 与 tasks 2.1–2.3。
9. **[MEDIUM] Trace step 摘要映射与实际 schema 不符且缺未知兜底**：`run_started` 实际字段是 `mode/session_id/run_id`，还有多种 step 类型。→ 已按真实 `TraceStep.data` 字段重写映射并对未知类型做有界通用预览。
10. **[MEDIUM] 用户可见语义偏差**：用户行是 ≤240 字有界文本、摘要需前端 clamp ≤100、memory 注入仅 Bot 级会话且 Worker 不注入。→ 已修正 design/spec 文案，Overview/Memory 标注 `scope: bot_session_only`。

低优先发现（Run once 串行化/并发、成本 enforced=false 边界、triggers/traces 字段边界、文档与门禁事件清单、窄屏默认面板与弹窗可访问性、duplicate/suppressed 仅防御性）已分别并入 design/spec/tasks。

## 结论

首轮 grill 的 HIGH/MEDIUM 发现及低优先项均已回写设计文档；Open Questions 无；待设计对抗审阅（`grill-adversarial.md`）复核后再进入实现。
