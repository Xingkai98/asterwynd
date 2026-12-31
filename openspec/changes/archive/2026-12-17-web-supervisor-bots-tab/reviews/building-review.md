# Building Review: web-supervisor-bots-tab

- Reviewer（Round 1）: 独立零记忆 building 审阅者（Explore，`explore-building-reviewer-web-supervisor-bots-tab-20261217`）
- Verifier（Round 1 修复核验）: 独立零记忆验证审阅者（Explore，`explore-building-verifier-web-supervisor-bots-tab-20261217`）
- Verifier（Round 2 复审）: 独立零记忆验证审阅者（Explore，`explore-building-verifier-r2-web-supervisor-bots-tab-20261217`）
- 审阅时间: 2026-12-17
- base sha: `2ac915d0`（本分支真实 fork 点 `origin/master`，Supervisor S0–S3 已合入）
- 审阅范围: `git diff origin/master`（后端只读证据 API/活动派生字段、Thread route 展示字段、Bots Tab 前端 `index.html`/`chat.js`/`bots.js`/`bots_model.js`/`bots.css`、三份测试文件、OpenSpec change 文档与 README/架构文档）

## Verdict

**PASS**（Round 2 复审，2026-12-17）

Round 1 的 6 个 medium 问题已全部修复并补回归测试；独立验证者逐项核验通过（37 passed）。验证期间发现 1 条新 medium（N-1：Bot 切换时在途 `runOnce` 会锁死 `runOnceBusy`）作为 Round 2 批次修复并用独立测试覆盖，Round 2 复审确认修复且无新 medium+ 问题。Round 1 的历史 verdict 为 **CHANGES_REQUESTED**（保留在下方）。

---

## 任务逐项验证

| Task | 状态 | 证据 |
|------|------|------|
| 1.1–1.5 立项与设计（issue #355、proposal/design/spec delta、grill、grill-adversarial、RIR、Impact、ADR-0010） | ✅ | `openspec/changes/web-supervisor-bots-tab/{proposal,design}.md`、`specs/{web-ui,supervisor}/spec.md`、`reviews/grill-design.md`（10 条 Confirmed Decisions + Open Questions 无 + User Confirmation）、`reviews/grill-adversarial.md`（ADV-1..19，闭环出口 PASS）、`docs/adr/ADR-0010-web-supervisor-bots-tab.md` |
| 2.1 后端回归测试 | ✅ | `tests/web_tests/test_supervisor_bots_tab.py`（16 passed）：禁用 403 与懒导入、Bot 详情 memory/supervisor/queued、活动派生字段与 inbox 提升窗口、动态 UTC cost 边界、triggers status/run-once（fs 基线、cron pending、self_writes ISO/bool、>20 evidence、并发锁）、Slow/Fast 响应全形态（含 router_completed 副作用、router_error 已派发、Slow Path queue_full、inbox position）、traces 列表/详情/路径与符号链接/UTF-8 损坏 |
| 2.2 前端纯函数测试 | ✅ | `tests/web_tests/test_bots_model_js.py`（13 passed）：worker 条目/refs 对齐/非法 trace 路径、feed 排序/route 优先级/notices 去重、响应分类全表（错误优先/对象 error/queue_full/budget/router_completed/router_error/unknown_action/missing_thread_id 等）、Bot 状态、时长进位与 UTC 时间、trace step 摘要 |
| 2.3 浏览器回归测试 | ✅ | `tests/web_tests/test_supervisor_bots_tab_browser.py`（9 passed）：建 Bot 弹窗（role/Esc/焦点恢复）、紧凑 transcript、idle→working→idle、Trace/Thread 联动与合成 running 行无 Trace、右栏 Tabs、Run once（副作用提示、工作区切换丢弃在途响应、失败结果明细、Bot 切换不锁死）、message_queued/inbox 提升收敛/queue_full、Bot 切换 epoch 丢弃在途发送、工作区保持、离开 Bots 暂停轮询、route 优先级与缓存限制、移动端默认/面板切换/390px 无溢出、XSS（名称/memory/summary/trace） |
| 3.1 Thread route + 活动派生字段 | ✅ | `agent/supervisor/models.py:86`；`agent/supervisor/service.py:186`（`thread_activity`）、`:706`（fast）、`:749`（router）；列表/详情 payload 暴露 `route`/`activity`，旧记录缺省空串 |
| 3.2 只读证据 API 与 Bot 派生字段 | ✅ | `web/server.py:517`（`_bot_payload`）、`:573`（memory）、`:622`（supervisor overview）、`:675`（trace dir guard）、`:725-1215`（bots/threads/cost/triggers/traces 端点与禁用 403、路径安全、per-workspace lock） |
| 3.3 导航/视图/workspace 同步 | ✅ | `web/static/index.html:22,114`（Bots tab 与 `#bots-view`）；`web/static/chat.js:304-319`（showView/onHide）、`:2167-2230`（shared workspace/localStorage/保留选择） |
| 3.4 Bots Tab 前端实现 | ✅ | `web/static/bots_model.js:64,135,154,191,475,661,700`；`web/static/bots.js:319,544,583,679,735,844,904,1033,1143,1208,1302,1395,1618,1650`；`web/static/bots.css:219,359,661`（959.98px 断点） |
| 3.5 文档 | ✅ | `README.md`/`README_EN.md` 同步；`docs/architecture.md`、`docs/supervisor-v1.md`、`openspec/project.md` 更新；正式规格 `openspec/specs/{web-ui,supervisor}/spec.md` 已同步且 `workflow-events.jsonl` 记录 `current_spec_synced` |
| 4.1–4.3 定向/前端/浏览器测试 | ✅ | 新增测试 16 + 13 + 9 = 38 passed；定向 Supervisor/Web 回归通过 |
| 4.4 全量 pytest | ✅ | 见下方「验证结果」节（记录最终工作树结果，含既有环境失败诚实记录） |
| 4.5 OpenSpec 1.4.1 strict validate | ✅ | `openspec validate --all --strict`：31 passed |
| 4.6 瘦项目规则 checker | ✅ | `scripts/check_openspec_artifacts.py --base-ref origin/master --require-base`：通过（归档点前另复跑） |
| 5.1 building 审阅闭环 | ✅ | 本报告：Round 1（6 medium → 全修 + 回归）→ 独立验证（发现 N-1 → Round 2 批次修复）→ Round 2 复审 PASS；`## 闭环出口` PASS |
| 6.1–6.7 审阅修复 | ✅ | 见下方「Round 1 Issues」「Low/Nit 登记」「Round 2 Issues」逐项证据 |

---

## Round 1 Issues（Batch 1，CHANGES_REQUESTED）

### R1-1（medium，测试日期脆弱）— cost endpoint 测试硬编码日期
- **证据（修复前）**: `tests/web_tests/test_supervisor_bots_tab.py` 的 `test_cost_endpoint_shared_ledger_and_budget_boundaries` 使用 `CostLedger.record(..., ts="2026-12-17T00:00:00+00:00")`；`daily_budget_snapshot()` 按 UTC 当日过滤，跨日后 `used_usd` 归零导致测试必红。
- **失败场景**: 2026-12-18 及之后运行全量 pytest 时 `cost2["snapshot"]["used_usd"] > 0` 失败。
- **修复**: 改为 `datetime.now(timezone.utc).isoformat()`（`tests/web_tests/test_supervisor_bots_tab.py:403` 附近）；无其它硬编码日期断言（噪音 evidence 的固定 `ts` 只用于排序，不参与当日预算断言）。
- **回归测试**: `test_cost_endpoint_shared_ledger_and_budget_boundaries`。

### R1-2（medium，缺少可见副作用警示）— Run once 可能派发 Worker 修改文件但 UI 无提示
- **证据（修复前）**: `web/static/index.html` 的 `#bots-run-once-btn` 附近与 `web/static/bots.js` 右栏 Triggers tab 均无“派发 Worker/按默认模式执行/可能修改文件”提示；spec 明确要求文档与 UI 说明 Run once 并非零副作用。
- **失败场景**: 用户以为 Run once 只是“刷新触发证据”，点击后 Worker 在 build 模式下修改工作区文件。
- **修复**: 左栏按钮下方新增静态提示 `#bots-run-once-note`（`web/static/index.html:142`）；右栏 Triggers tab 头部追加同文案提示（`web/static/bots.js:1473`）；样式 `.bots-trigger-note`（`web/static/bots.css:219`）。
- **回归测试**: `test_bots_tab_trigger_run_once_memory_and_workspace_sync` 断言左栏与右栏 Triggers 均显示 `Run once 会派发 Worker`。

### R1-3（medium，竞态）— `runOnce` 无 epoch/workspace 守卫；工作区切换未清理 trigger 状态
- **证据（修复前）**: `web/static/bots.js` 的 `runOnce` 直接 await 后写回 `state.triggerResult`；`resetForWorkspace` 只清 bot 状态，旧工作区响应会污染新工作区，且 `runOnceBusy` 可能残留；工作区切换后 `triggers/triggerResult/triggerError` 仍为旧值。
- **失败场景**: 在 workspace A 点击 Run once 后立刻切到 workspace B；A 的响应到达时仍写入 B 的结果区/错误态。
- **修复**: `runOnce` 捕获请求 token 与 workspace 并在响应后丢弃 stale 响应；`resetWorkspaceScopedState` 清理 `triggers/triggerResult/triggerResultError/runOnceBusy/cost`（`web/static/bots.js:156-164`），由 `resetForWorkspace`（`:303-314`）与隐藏态共享工作区事件调用；失败结果摘要包含首个失败 result 的 `status:error`。
- **回归测试**: `test_bots_tab_run_once_workspace_reset_discards_stale_and_reports_failure`（切换工作区后旧结果/错误/busy 清空；新工作区失败明细显示 `router_error:boom`）。

### R1-4（medium，测试缺口）— tasks 2.1 覆盖声明超过实际测试
- **证据（修复前）**: 缺少以下真实路径测试：并发 run-once 锁、`router_completed` 副作用动作（如 `UpdateThread`）、`router_error` after `DispatchWorker`、Slow Path `queue_full` 真实形态、Bot `queued` 状态、cron pending/self_writes ISO/bool epoch、无 bot_id traces 跳过坏文件/符号链接与 traces 目录符号链接。
- **失败场景**: 这些后端分支只能在人工 smoke 中发现回归，CI 无法变红。
- **修复**: 补齐真实响应/状态测试（`tests/web_tests/test_supervisor_bots_tab.py`）：`test_run_once_concurrent_calls_are_serialized`、`test_router_completed_side_effect_action_and_router_error_after_dispatch`、`test_slow_path_queue_full_when_worker_inbox_is_full`、`test_triggers_status_cron_pending_self_writes_and_bool_epoch`、Bot `queued` 断言（`test_bot_detail_memory_supervisor_overview_and_derived_fields`）、traces 无 bot_id/目录符号链接/非法 UTF-8（`test_traces_list_detail_and_path_boundaries`）；同步修正 tasks 2.1 描述。
- **回归测试**: 上述 5 个测试函数（16 passed）。

### R1-5（medium，测试缺口）— tasks 2.3 浏览器测试覆盖不足
- **证据（修复前）**: 缺少 Bot 切换在途 send 响应丢弃、离开 Bots 暂停轮询、弹窗焦点/Esc 恢复、working 中间态、移动端无 Bot 默认左栏、Trace→右栏/Thread→主栏切换、390px 无横向溢出、summary/trace XSS、合成 running 行无 Trace、运行中 Thread 详情不展示过期 Trace 的断言。
- **失败场景**: 前端 epoch/移动端/XSS 回归无法被 CI 捕获。
- **修复**: 扩展/新增 `tests/web_tests/test_supervisor_bots_tab_browser.py`（9 passed）：
  - `test_bots_tab_inbox_promotion_polling_and_message_queued_convergence`：working 中间态、离开 Bots 暂停轮询并返回恢复、合成 running 行无 Trace、运行中 Thread 详情隐藏 `查看 Trace`、完成后 idle。
  - `test_bots_tab_epoch_guard_stale_send_and_dialog_accessibility`：Bot 切换丢弃在途 send 响应；弹窗自动聚焦 name，Esc 关闭并恢复焦点。
  - `test_bots_tab_mobile_defaults_panel_switches_no_overflow_and_xss`：无 Bot 默认左栏、Trace→右栏/Thread→主栏、390px 无横向溢出、summary/trace XSS 纯文本。
  - `test_bots_tab_route_priority_and_route_cache_only_fast_or_router`：route 优先级与缓存限制。
  - `test_bots_tab_run_once_survives_bot_switch_without_wedging`（Round 2 追加）：Bot 切换期间 Run once 不锁死。
  - 同步修正 tasks 2.3 描述。
- **回归测试**: 上述浏览器测试（9 passed）。

### R1-6（medium，展示优先级/缓存错误）— route badge 优先级反转且缓存污染
- **证据（修复前）**: `web/static/bots_model.js` 的 feed reply 取 `routeByThread[threadId] || thread.route`，`web/static/bots.js` 的 Threads 列表取 `state.routeByThread[thread.id] || thread.route` ⇒ 本地缓存覆盖服务端权威 `thread.route`；`sendMessage` 对任何 `cls.route`（含 `dedupe`/`suppression`）都写 `routeByThread`。
- **失败场景**: 同一 Thread 先 Slow 后 Fast，但陈旧缓存显示 Slow；dedupe/suppression 路由被缓存为 Thread 路线。
- **修复**: `web/static/bots_model.js:223` 改为 `meta.route || thread.route || routeByThread[threadId]`；`web/static/bots.js:1183` 改为 `thread.route || state.routeByThread[thread.id]`；缓存仅在 `route` 为 `fast`/`router` 且存在 `threadId` 时写入（`web/static/bots.js:627-629`）。
- **回归测试**: `test_build_feed_route_priority_server_route_over_cache` + `test_bots_tab_route_priority_and_route_cache_only_fast_or_router`。

---

## Low / Nit 登记（Round 1）

| ID | 说明 | 处置 |
|----|------|------|
| L-1 | `queue_full` notice 与 RoomLog 已存在 `[queue_full]` 系统条目重复 | 已修：`buildFeed` 对同 thread 的 queue_full notice 去重（`web/static/bots_model.js`），model 测试更新 |
| L-2 | `error`/`message` 为对象时文案可能显示 `[object Object]` | 已修：`extractTextValue`/`errorParts`/`extractReasonText` 安全提取对象字段并有测试 |
| L-3 | cost ledger 行时间未按 UTC 渲染 | 已修：cost tab 调 `formatTimeSeconds(entry.ts, true)`，新增 TZ=Asia/Shanghai 纯函数测试 |
| L-4 | CSS 断点 `max-width: 960px` 与 JS 匹配不一致 | 已修：CSS 与 JS 统一 `959.98px`（`web/static/bots.css:661`、`web/static/bots.js:77`） |
| L-5 | 窄屏重入 Bots 默认面板未回到 main（有 active bot 时） | 已修：`render()` 窄屏且有 Bot 时回 main（`web/static/bots.js`） |
| L-6 | trace 请求竞态未用 token，快速切换可能被旧响应覆盖 | 已修：`state.traceToken` 守卫 `openTrace` 响应（`web/static/bots.js:735`） |
| L-7 | 合成 running 行显示 Trace 链接会指向不存在文件 | 已修：合成行不渲染 Trace（`web/static/bots.js:1098`）；浏览器测试断言 |
| L-8 | tasks 2.1/2.2/2.3 描述超出实际测试 | 已修：按实际覆盖重写并在第 6 节登记审阅修复 |
| L-9 | Run once 失败时只显示 errors 数量，无首个失败原因 | 已修：结果摘要附带首个失败 `status:error`，浏览器测试断言 `router_error:boom` |
| L-10 | 后端边界：cron `seq` 非 int、traces `iterdir` OSError、非 UTF-8 trace、bool epoch | 已修：`web/server.py` 增加类型/异常保护；补 cron seq、self_writes bool、非法 UTF-8 trace 测试 |
| L-11 | `workflow-events.jsonl` 预写 `change_archived`、backlog 状态未收口 | 已收口：backlog 恢复基线（最终 PR 不留引用），归档实际执行后事件与归档路径一致 |
| L-12 | `worker_inbox_enabled` 在 overview 中硬编码 | 已修：由 `service.subagent_manager.worker_inbox_enabled` 推导（`web/server.py:622`） |
| L-13 | `_bot_payload` 单 try 块导致一个派生字段失败拖垮其它字段 | 已修：thread 派生与 memory_count 分块独立降级（`web/server.py:517`） |
| L-14 | Thread 详情 `查看 Trace` 使用旧 `worker.run_id`（运行中会指向旧 trace） | 已修：取列表 Thread 的 running/activity，运行中隐藏，完成后取最新 run（`web/static/bots.js:1242`）；浏览器测试断言 |
| L-15 | `formatDuration(119.7)` 显示 `1m60s`；Bot 行 `button` 内含 `div` 非法 HTML；fetch 无超时、poll 403 未禁用 | 已修：分钟进位（`web/static/bots_model.js:154`）、Bot 行改 `div role=button tabindex=0` + 键盘激活（`web/static/bots.js:844`）、fetch 20s AbortController 超时与 poll 403 `supervisor_disabled` 处理（`web/static/bots.js`） |

---

## Round 1 修复验证（独立零记忆验证者，`explore-building-verifier-web-supervisor-bots-tab-20261217`）

- 逐项核验：R1-1 **VERIFIED**、R1-2 **VERIFIED**、R1-3 **VERIFIED**、R1-4 **VERIFIED**、R1-5 **VERIFIED**、R1-6 **VERIFIED**（含 `file:line` 与测试名证据）。
- 验证命令：`pytest -q tests/web_tests/test_supervisor_bots_tab.py tests/web_tests/test_bots_model_js.py tests/web_tests/test_supervisor_bots_tab_browser.py` → **37 passed in 33.11s**。
- 验证者结论：所有 6 个 Round 1 medium 修复成立；但发现 **1 条新 medium（N-1）**，转入 Round 2 批次（见下）。低优先级：Bot 切换时 workspace 级 trigger 结果被丢弃（与 N-1 同根，已随修复消除）；`trigger_locks.setdefault` 构造临时 Lock（已修）；`last_triggered_at` 字典序比较（nit，当前 evidence 为 UTC，不影响）；移动端左栏长 Bot 名溢出未单独测（CSS 已有 `overflow-wrap: anywhere`）。

---

## Round 2 Issues（Batch 2，N-1）

### R2-1 / N-1（medium，竞态/UI 锁死）— Bot 切换（或新建 Bot）时在途 Run once 永久锁死按钮
- **证据（修复前）**: `runOnce` 用 `state.epoch` 做 stale 判定；`selectBot`/`refreshSupervisor({selectBotId})` 通过 `bumpEpoch` 增加 epoch，但 `resetBotScopedState`/`bumpEpoch` 不清理 `runOnceBusy`；响应返回时 `finally` 因 epoch 变化跳过清 busy，随后早退 ⇒ `runOnceBusy` 永远为 true，左右 Run once 按钮一直 disabled 显示 `▶ running…`（直到切工作区或刷新页面）。触发条件：triggers enabled + 至少两个 Bot，点击 Run once 后请求未返回时切换/新建 Bot。
- **失败场景**: 用户在等待较慢的 Run once 时点开另一个 Bot，之后任何 Bot 下 Run once 都无法再点击。
- **修复**: `runOnce` 改用专用 `state.runOnceToken`（不再用 bot/workspace epoch 作为请求 token）；`resetWorkspaceScopedState` 递增 `runOnceToken` 并清 `runOnceBusy`，因此仅工作区切换会使在途响应失效；Bot 切换保持同 workspace token，响应正常写入 workspace 级 trigger 结果并清除 busy（`web/static/bots.js:50,156-164,679-733`）。同时顺手把 `trigger_locks.setdefault` 改为条件创建（`web/server.py:1044-1048`）。
- **回归测试**: `test_bots_tab_run_once_survives_bot_switch_without_wedging`：Run once 在途时切到 Another Bot，断言 busy 保持、响应后 `polled 3` 结果应用、busy=false、左侧与右侧 Triggers 按钮均恢复可点击；R1-3 的工作区切换丢弃测试仍通过。

### Round 2 复审（独立零记忆验证者，`explore-building-verifier-r2-web-supervisor-bots-tab-20261217`）

- Bot 切换不锁死：**VERIFIED**（`web/static/bots.js:50,679-733`；新测试断言）。
- R1-3 工作区切换仍丢弃 stale 响应并重置：**VERIFIED**（`test_bots_tab_run_once_workspace_reset_discards_stale_and_reports_failure` 通过）。
- 无新 medium+；最终判定 **PASS**。
- 低优先级 nit 处理：将新测试右侧禁用按钮断言改为先切到 Triggers tab 再检查所有右栏按钮（作者已补强，非 medium）。

---

## 测试与门禁验证结果

- 新增/修改测试：
  - `tests/web_tests/test_supervisor_bots_tab.py`: **16 passed**
  - `tests/web_tests/test_bots_model_js.py`: **13 passed**
  - `tests/web_tests/test_supervisor_bots_tab_browser.py`: **9 passed**
  - 合计 **38 passed**（`PYTHONPATH=$PWD:/root/code/.venvs/pw/lib/python3.12/site-packages /root/code/.venvs/asterwynd/bin/python -m pytest -q tests/web_tests/test_supervisor_bots_tab.py tests/web_tests/test_bots_model_js.py tests/web_tests/test_supervisor_bots_tab_browser.py`）
- 定向回归：`tests/supervisor`、`tests/web_tests/test_supervisor_s2_web.py`、`tests/web_tests/test_supervisor_s3_web.py`、`tests/web_tests/test_chat_js.py` 等相关测试通过（详见任务 4.1）。
- 本地全量 pytest（本 change 内容提交）：**4824 passed, 10 skipped, 6 failed in 503.43s**。6 个失败均为与本次改动无关的既有环境/日期问题：5 个 `tests/agent/mcp/test_mcp_manager.py` 用例（子进程下载 pyarrow/numpy 失败 / ConnectionRefused）、1 个 `tests/agent/test_supervisor_s1_cost_gate.py::test_ledger_loads_persisted_history_on_startup_and_sees_other_process_writes`（硬编码 `datetime(2026, 12, 16)` 时钟与当前日期不符）；本次新增/修改的 38 个测试全部通过。
- required gate 收尾修复：PR #356 首次 required `gate / check` 的 adopter tests 暴露上述既有日期脆弱测试在 2026-12-17 失败（`third = CostLedger(ledger_path=path)` 未注入 `now_fn`，跨日 `daily_cost_usd()` 归零）。已做最小测试确定性修复：`third = CostLedger(ledger_path=path, now_fn=clock)`（不改产品代码），`tests/agent/test_supervisor_s1_cost_gate.py` 定向回归 **27 passed**；PR CI 复跑验证。
- OpenSpec 1.4.1：归档前 `validate --all --strict` → **31 passed**（含 active change）；归档后复跑 → **30 passed**（规格 30 项通过）。
- 瘦项目规则 checker：`uv run python scripts/check_openspec_artifacts.py --base-ref origin/master --require-base` → 通过（归档前后均执行，归档点完成度门通过）。
- 视觉核对：基于 `/tmp/asterwynd-mockup/` 参考稿生成桌面/移动端截图核对（三栏布局、紧凑 transcript、移动端单面板），不提交 mockup 或截图资产。
- witnessloop v1.7.1 `check --base origin/master --head HEAD`：**见提交后证据验证记录**（manifest 用归档目录名生成并单独提交）。

## 闭环出口

PASS
