## 1. 立项与设计

- [x] 1.1 关联 issue #355（父路线 #339），完成 proposal/design，定义 Bots Tab 紧凑版 v2 范围、边界、基线与 Non-Goals。
- [x] 1.2 编写 `specs/web-ui/spec.md`、`specs/supervisor/spec.md` delta（Bots Tab 布局/交互/队列反馈/响应式、只读证据 API 与活动派生字段、Thread route 展示字段）。
- [x] 1.3 完成设计 grill 证据 `reviews/grill-design.md`（独立零记忆审阅者，≥3 条 Confirmed Decisions + Open Questions/User Confirmation），并回写设计发现（响应形态分类、活动字段、Bot 列表数据源、mode 语义、truncated、refs 对齐、竞态、测试/文档/门禁清单）。
- [x] 1.4 完成设计对抗审阅证据 `reviews/grill-adversarial.md`（独立审阅者，设计闭环；含 ADV-1..19 处置）并回填 `design.md` 的 `## Pre-Implementation Review`。
- [x] 1.5 维护 `## Reference Implementation Research`（full/enabled）与 `## Impact Analysis`（含设计审查补全的影响面）；新增 `docs/adr/ADR-0010-web-supervisor-bots-tab.md` 记录备选方案取舍（紧凑版布局、`/messages` 证据流 vs `/chat`、证据接口拆分 vs 聚合、Thread 展示字段等）。

## 2. 测试先行

- [x] 2.1 新增 `tests/web_tests/test_supervisor_bots_tab.py`：禁用 403/懒导入（`agent.supervisor` + `agent.triggers`）、supervisor enabled + triggers disabled 优先级、Bot 详情 memory+supervisor、Bot/Thread 活动派生字段（working/idle/queued、inbox 提升窗口 `running=true`、Bot `queued` 状态）、cost 边界（动态 UTC 时间戳）、triggers status（全量 `last_triggered_at`、>20 evidence、fs 基线/二次 run-once、cron pending、self_writes ISO/`recorded_at` bool 边界、字段边界、单事件失败 `counts.errors`、并发 run-once 串行化）、traces 列表/详情/路径安全/损坏与非法 UTF-8/无 bot_id 过滤/目录内外符号链接跳过、Thread route 更新与旧记录兼容、真实 Slow/Fast 响应形态（routed 成功/错误、router_completed 有副作用/无 action、router_error 已派发后、Slow Path queue_full、inbox_queued position）。
- [x] 2.2 新增 `tests/web_tests/test_bots_model_js.py`（node + vm 纯函数）：worker 条目解析（status/摘要 ≤100/trace_ref 正则+membership/伪造后缀与非法路径拒绝/refs 缺失不错配）、feed 构建/排序/合成 running 行按 active_run_id、route 优先级（服务端 `thread.route` 覆盖缓存）、truncated 提示/notices 合并排序与队列满去重、发送结果分类全表（HTTP 错误、对象 error/message、routed+dispatched 成功/错误、嵌套 inbox_position、queue_full 保留输入、budget_exceeded、router_completed 有副作用/仅只读/无 action、router_error、unknown_thread、unknown_action、missing_thread_id、duplicate/suppressed、reason 对象文案）、Bot 状态聚合、cost/trace step 摘要（含 inbox_injection items 与未知 step 后备）、时长进位与 UTC 时间格式化。
- [x] 2.3 新增 `tests/web_tests/test_supervisor_bots_tab_browser.py`（Playwright）：建 Bot（弹窗 role/Esc/焦点恢复/选中）、发送与紧凑 transcript、左栏状态 idle→working→idle、Trace/Thread 联动（合成 running 行无 Trace、运行中 Thread 详情隐藏过期 Trace）、右栏 Tabs、fs baseline+Run once（副作用提示、工作区切换丢弃在途响应、失败结果明细）、message_queued+inbox 提升窗口+queue_full、Bot 切换 epoch 丢弃在途发送响应、工作区保持（Bots 选非主 workspace→Sessions→Bots）、离开 Bots 暂停轮询并返回恢复、route 优先级与缓存仅 fast/router、窄屏无 Bot 默认左栏/Trace→右栏/Thread→主栏/390px 无横向溢出、XSS（Bot 名/memory/summary/trace）文本不执行、无 JS 错误。

## 3. 实现

- [x] 3.1 `agent/supervisor/models.py` + `service.py`：Thread `route` 字段、Fast/Slow 派发更新；`thread_activity` 派生字段（active_run_id/running/inbox_size/queued）进入 list/read thread payload；不改变路由/预算/Worker 核心语义。
- [x] 3.2 `web/server.py`：`_bot_payload` 派生 status/thread_count/active_threads/queued_threads/latest_thread/memory_count；Bot 详情扩展 `memory`/`supervisor`（含 `scope: bot_session_only` 标注与 `entries_truncated`）；新增 `GET /api/supervisor/cost`、`GET /api/supervisor/triggers/status`（全量 evidence 计算）、`POST /api/supervisor/triggers/run-once`（per-workspace 锁 + runtime 缓存）、`GET /api/supervisor/traces`、`GET /api/supervisor/traces/{run_id}`（懒导入/workspace/路径安全/符号链接拒绝/禁用 403 优先）。
- [x] 3.3 `web/static/index.html` + `chat.js`：Bots 导航 Tab、`#bots-view` 结构、`showView` 与 `#app.bots-active`、Bots 激活时禁用 header mode 控件并恢复、切离 Bots 调 `onHide`、`applyWorkspaceOptions` 保留当前有效选择/回退 localStorage/主 workspace 与共享 workspace 同步。
- [x] 3.4 `web/static/bots_model.js` + `bots.js` + `bots.css`：三栏布局、workspace 双向同步与 localStorage/epoch 守卫、Bot 列表刷新与新建弹窗（role/Esc/焦点）、Triggers 面板与 Run once（请求中禁用/结果判定）、紧凑 Chat transcript（响应全表分类含错误优先/optimistic/notices 可关闭与收敛/pollInFlight 轮询只刷活动或变化 Thread/truncated 提示/refs 解析）、Threads 列表/详情与设为目标、右栏只读证据 Tabs（含 memory 注入范围标注与真实 trace step 映射含 inbox_injection items/未知后备）、窄屏折叠与面板默认、XSS 纯文本渲染。
- [x] 3.5 文档：`docs/adr/ADR-0010-web-supervisor-bots-tab.md`；`docs/architecture.md`（Web UI 视图/Thread 字段/Supervisor 段）、`docs/supervisor-v1.md`（Bots Tab 与只读接口入口）、`openspec/project.md`（web-ui/supervisor 能力描述）、`README.md`/`README_EN.md` 同步；正式规格同步与 `workflow-events.jsonl` 受保护写入事件（`current_spec_synced`：web-ui/supervisor；`backlog_updated`：新增与移除；`change_archived`）。

## 4. 验证

- [x] 4.1 运行新增后端测试与定向回归：`pytest -q tests/web_tests/test_supervisor_bots_tab.py tests/supervisor tests/web_tests/test_supervisor_s2_web.py tests/web_tests/test_supervisor_s3_web.py`。
- [x] 4.2 运行前端纯函数测试：`pytest -q tests/web_tests/test_bots_model_js.py`。
- [x] 4.3 运行浏览器测试：`pytest -q tests/web_tests/test_supervisor_bots_tab_browser.py`。
- [x] 4.4 运行 Web/相关回归与全量 `pytest -q`（本地内容提交：4824 passed, 10 skipped, 6 failed in 503.43s；5 failed 为既有 MCP 环境问题，1 failed 为既有 S1 cost 日期脆弱测试——已在 PR 收尾以 `now_fn=clock` 最小修复并定向回归 27 passed，PR CI 复跑验证；本次新增/修改 38 测试全过）并记录真实结果。
- [x] 4.5 运行 OpenSpec 1.4.1 strict validate（`npx --yes @fission-ai/openspec@1.4.1 validate --all --strict` 或从本地 npm tarball 运行同版本）。
- [x] 4.6 运行 `python scripts/check_openspec_artifacts.py --base-ref origin/master --require-base`。

## 5. 审阅与收尾

- [x] 5.1 完成 building 审阅闭环（Round 1 CHANGES_REQUESTED，6 个 medium 全修并补回归 → 独立验证 → Round 2 N-1 修复 → 复审 PASS），记录 `reviews/building-review.md` 与 `## 闭环出口` PASS。
- [x] 5.2 归档 change 到 `openspec/changes/archive/2026-12-17-web-supervisor-bots-tab/`，确认 backlog 无残留引用；正式规格已同步并写 `workflow-events.jsonl` 受保护写入事件。
- [x] 5.3 提交内容（中文提交信息）；用归档目录名生成 grill / grill-adversarial / building 三份 witnessloop manifest 并单独证据提交；运行 witnessloop v1.7.1 `check --base origin/master --head HEAD`。
- [x] 5.4 push 分支并创建 PR（base `master`，关联 issue #355，写清改动/验证结果/设计对照）。
- [x] 5.5 关注 PR checks/reviews 并修复直至可合并。
- [ ] 5.6 (post-merge) PR 合入后为 issue #355 补完成说明 comment 并关闭，确认 master 与归档状态。


## 6. 审阅修复（building review R1）

- [x] 6.1 R1-1：修复 `test_cost_endpoint_shared_ledger_and_budget_boundaries` 硬编码日期，改用动态 UTC 当前时间，避免跨日失败。
- [x] 6.2 R1-2：左栏 Run once 下方与右栏 Triggers tab 增加可见副作用提示（派发 Worker、按默认模式执行、可能修改文件），浏览器测试断言。
- [x] 6.3 R1-3：`runOnce` 捕获请求 token/workspace，切换后丢弃在途响应；工作区切换重置 triggers/result/runOnceBusy；补浏览器竞态与失败结果明细回归测试。
- [x] 6.4 R1-4：补齐后端回归测试：并发 run-once 串行化、`router_completed` 副作用动作（UpdateThread）、已派发后 `router_error`、Slow Path `queue_full` 真实形态、Bot `queued` 状态、cron pending / self_writes ISO / bool epoch、无 bot_id traces 跳过损坏/非法名/符号链接、traces 目录符号链接拒绝、非法 UTF-8 trace。
- [x] 6.5 R1-5：补齐浏览器回归测试：Bot 切换丢弃在途 send 响应、离开 Bots 暂停轮询并返回恢复、新建弹窗焦点/Esc、working 中间态、移动端无 Bot 默认左栏、Trace→右栏/Thread→主栏切换、390px 无横向溢出、summary/trace XSS 纯文本渲染、合成 running 行无 Trace、运行中 Thread 详情隐藏过期 Trace。
- [x] 6.6 R1-6：route 展示优先级改为服务端 `thread.route` 优先于本地缓存；`routeByThread` 仅缓存 `fast`/`router`，不缓存 dedupe/suppression；补 model 与浏览器回归测试。
- [x] 6.7 低优先级修复：queue_full notice 去重、对象 error/message 文案提取、cost ledger 时间按 UTC、窄屏断点 CSS/JS 统一 959.98px、移动端重入默认面板、trace 请求 token 竞态守卫、Run once 失败结果摘要、后端健壮性（cron seq/bool epoch/traces OSError/UnicodeDecodeError）、Overview 工具数由 payload 推导、`worker_inbox_enabled` 由 manager 推导、`_bot_payload` 派生字段独立降级、`formatDuration` 分钟进位、Bot 行改 `div role=button`、fetch 超时与轮询 403 禁用处理。
- [x] 6.8 R2-1（N-1）：`runOnce` 改用专用 `runOnceToken`（仅工作区切换递增使响应失效，Bot 切换不清 token/不清 busy），修复 Bot 切换/新建 Bot 时在途 Run once 锁死按钮；补 `test_bots_tab_run_once_survives_bot_switch_without_wedging` 并独立复审 PASS。
