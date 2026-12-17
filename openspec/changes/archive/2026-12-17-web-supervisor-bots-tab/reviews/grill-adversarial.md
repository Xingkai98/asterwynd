# Design Adversarial Review: web-supervisor-bots-tab

> **审阅者**：独立零记忆 Explore subagent（对抗审阅 `explore-adversarial-reviewer-web-supervisor-bots-tab-20261217`；修复验证 `explore-adversarial-verifier-web-supervisor-bots-tab-20261217`），与实现作者（`orca-session-32131f7f-e156-45b8-a419-1f28a2af6c6c`）不同。
> **审阅对象**：`openspec/changes/web-supervisor-bots-tab/`（design/proposal/tasks/specs/reviews/grill-design.md），基线 `origin/master` `2ac915d0`。
> **模式**：设计阶段对抗验证轮（grill 之后、停轮之前）；一轮 = 一个非空 medium+ 批次闭环（开批 → 全修 → 只验证 → 收口）。

## 本轮判定（verdict）

收口确认：0 条未解决 medium+ ⇒ **PASS**（轮内首次开批为 CHANGES_REQUESTED，修复并验证后收口）。

### 第 1 轮 · 批次（开批）

| id | severity | 锚点 | 问题 |
|----|----------|------|------|
| ADV-1 | HIGH | `design.md:60,64`、`router.py:194-211`、`tools.py:160-162` | Slow Path `dispatched.status=error/unknown_thread/thread_not_owned` 被 Router 顶层包装为 `routed`，按原设计会被判为已接受并清空输入 |
| ADV-2 | MEDIUM | `design.md:63-64`、`router.py:169-211`、`tools.py` | `router_completed` 可带 Steer/Cancel/UpdateThread 副作用；`router_error` 可能发生在已派发后；原设计不刷新/不轮询 |
| ADV-3 | MEDIUM | `design.md:49-56`、`web/server.py:604-624` | HTTP 4xx/5xx 无 reason/message、Fast Path `unknown_thread` 无 error 字段、Slow Path `reason` 对象归一化缺失 |
| ADV-4 | MEDIUM | `design.md:72`、`manager.py:1102-1198` | 合成 running 行仅比较 `worker.run_ids` 长度，在 inbox 提升后续 run 窗口不追加且提前停轮询 |
| ADV-5 | MEDIUM | `design.md:41,47,66` | active Bot 切换不递增 epoch，旧发送响应/轮询可污染新 Bot；目标 thread/缓存/发送状态未重置 |
| ADV-6 | MEDIUM | `design.md:41`、`chat.js:2148-2173` | `loadHub()` 重建 workspace options 覆盖 hub 选择，Bots 选非主 workspace 会分叉 |
| ADV-7 | MEDIUM | `design.md:74,84` | 发送/轮询停止/Run once 后未刷新 `/api/supervisor/bots`，左栏状态/计数陈旧 |
| ADV-8 | MEDIUM | `specs/web-ui:83-84` vs `:129-133` | supervisor disabled 与 triggers disabled 两种配置的 403/400/200 断言互相矛盾 |
| ADV-9 | MEDIUM | `design.md:97`、`web/session.py:58` | 声称 `web.session_trace` 懒导入不成立（经 `web.session` 顶层已加载） |
| ADV-10 | MEDIUM | `design.md:67,74,153` | 活动轮询每 1200ms 刷新最多 100 个 Thread 详情导致请求放大；切离 Bots 未暂停轮询 |
| ADV-11 | LOW | `design.md:90,92`、`triggers/store.py:72-94` | `last_triggered_at` 仅从最近 20 条 evidence 计算，>20 条后可能变 null |
| ADV-12 | LOW | `design.md:94,102`、`triggers/runtime.py:374-423` | run_once 单事件失败仍返回顶层 `status=ok`，UI 按 status/errors 判定会隐藏错误 |
| ADV-13 | LOW | `design.md:91`、`triggers/self_write.py:99-107` | self_writes `recorded_at` 为 epoch 秒浮点，接口/前端格式未定义 |
| ADV-14 | LOW | `design.md:114`、`agent/loop.py:888-891` | `inbox_injection` 真实 data 为 `items` 列表，原设计按不存在的顶层键映射 |
| ADV-15 | LOW | `design.md:95`、`web/session_trace.py:44-73` | `run_trace_path` 不拒绝目录内符号链接；traces 目录本身为链接也未处理 |
| ADV-16 | LOW | `design.md:69`、`threads.py:150-169` | 摘要尾部伪造 `| trace:` 后缀可错链到其他 trace |
| ADV-17 | NIT | `design.md:72`、`manager.py:1123-1178` | inbox 提升窗口 `inbox_size` 可能已 drain 为 0、`thread.status` 已 idle，断言 `inbox_size>0` 不成立 |
| ADV-18 | LOW | `AGENTS.md:137-141`、`design.md:98`、`tasks.md` | 备选方案决策缺 ADR；manifest 任务顺序与归档顺序矛盾；测试清单缺竞态/契约用例 |
| ADV-19 | NIT | `specs/web-ui:13,94`、`agent/config.py:497-503` | Worker 许可被写死 5/20/3，应取实际配置值（默认 5/20/3） |

### 第 1 轮 · 修复

- ADV-1/2/3：`design.md` Decision 2 重写响应归一化与分类表：先判 HTTP/error/`effective_status`，错误优先于顶层 `routed`；`routed` 仅当 `effective_status ∈ {running, queued, inbox_queued}` 且无 error；`reason` 对象安全提取 `message`/`reason` 与 `humanText` 回退链；任何 POST 响应后刷新 threads/feed/bots 并按活动字段决定轮询；`router_completed` 有副作用 actions 展示动作并处理。
- ADV-4/17：合成 running 行按 `active_run_id` 不在已完成 worker run 集合判断，明确 inbox 提升窗口 `active_run_id` 非空而 `inbox_size` 可为 0。
- ADV-5/6/10：workspace 与 active Bot 切换均递增 epoch、重置目标/缓存/notice/定时器/发送状态；`chat.js` `applyWorkspaceOptions` 保留当前选择/localStorage；`showView` 离开 Bots 调 `onHide()` 暂停轮询；活动轮询只刷新活动/`updated_at` 变化或未缓存 Thread 详情。
- ADV-7：发送/轮询停止/Run once 后刷新 `/api/supervisor/bots`。
- ADV-8/9：明确 supervisor disabled 优先 403；仅 supervisor enabled + triggers disabled 时 status 200 / run-once 400；懒导入仅约束 `agent.supervisor`/`agent.triggers`。
- ADV-11–16/19：全量 evidence 计算 `last_triggered_at`；run-once 前端按 `status/counts.errors/results` 判定；`recorded_at` 归一化 UTC ISO；`inbox_injection` 按 `data.items` 映射；traces 拒绝目录内外符号链接；trace_ref 正则 + `trace_refs` 成员校验（空列表同样拒绝）；`worker_license` 取实际配置值。
- ADV-18：新增 ADR 任务与 `docs/adr/ADR-0010-web-supervisor-bots-tab.md`；manifest 生成移至归档之后；测试清单补齐响应形态/竞态/边界用例。

### 第 1 轮 · 验证

| id | 结果 | 修复提交 / 对应物 | 回归测试 / 设计环对应物 |
|----|------|------------------|--------------------------|
| ADV-1 | 已修好 | `design.md` Decision 2 分类表；`specs/web-ui` 响应分类条款 | `tasks.md` 2.1 真实 Slow/Fast 响应形态测试 + 2.2 `classifySendResult` 全表 |
| ADV-2 | 已修好 | 同上（任意 POST 刷新 + 活动轮询；router_completed 分支） | 2.1/2.2 契约测试 |
| ADV-3 | 已修好 | `design.md` 归一化字段与 `humanText` 回退 | 2.2 HTTP/网络/reason 对象用例 |
| ADV-4 | 已修好 | `design.md` 合成 running 行条件；`specs/web-ui` | 2.1 活动字段/2.2 `buildFeed` |
| ADV-5 | 已修好 | `design.md` Decision 1/2 epoch 与重置 | 2.3 切换 Bot 竞态用例 |
| ADV-6 | 已修好 | `design.md` Decision 1 `applyWorkspaceOptions` 修复 | 2.3 workspace 保持用例 |
| ADV-7 | 已修好 | `design.md` Decision 2/3 刷新 `/bots` | 2.3 左栏状态刷新用例 |
| ADV-8 | 已修好 | `design.md` Decision 3/4 禁用优先级；`specs/web-ui` | 2.1 两种配置断言 |
| ADV-9 | 已修好 | `design.md` Decision 3；`proposal.md` Impact 表 | 2.1 懒导入断言（`agent.supervisor`+`agent.triggers`） |
| ADV-10 | 已修好 | `design.md` 轮询范围 + `onHide()` | 2.3 轮询范围/离开暂停用例 |
| ADV-11 | 已修好 | `design.md` Decision 3 全量 evidence 计算 | 2.1 >20 条 evidence 用例 |
| ADV-12 | 已修好 | `design.md` Decision 3/4 + `specs/web-ui` run-once 结果判定 | 2.1 单事件失败/未知 source 用例 |
| ADV-13 | 已修好 | `design.md` Decision 3 / `specs/web-ui` `recorded_at` ISO | 2.1 self_writes 断言 |
| ADV-14 | 已修好 | `design.md` Decision 4 `inbox_injection` `data.items` | 2.2 `summarizeTraceStep` 用例 |
| ADV-15 | 已修好 | `design.md` Decision 3；`specs/web-ui` | 2.1 符号链接用例 |
| ADV-16 | 已修好 | `design.md` Decision 2 / `specs/web-ui`（空 trace_refs 同样拒绝） | 2.2 伪造后缀/trace_refs 空用例 |
| ADV-17 | 已修好 | `design.md` Decision 2/风险节修正 | 2.1 inbox 提升窗口用例 |
| ADV-18 | 已修好 | `tasks.md` ADR/顺序/测试清单；`design.md` 文档影响 | 实现阶段落盘 ADR 与证据 |
| ADV-19 | 已修好 | `design.md` Decision 3/4；`specs/web-ui` | 2.1 配置值断言 |

验证复审额外发现 3 项残余/新问题，已同轮修正并二次验证 PASS：
1. `proposal.md:90` 仍写 `session_trace` 懒导入 → 已改为仅 `agent.supervisor`/`agent.triggers`，注明 `web.session_trace` 经 `web.session` 顶层已加载。
2. ADV-16 `trace_refs` 为空时的例外条件 → 已移除，空列表同样拒绝候选 trace_ref。
3. `router_completed` 的 `actions` 判定过宽（只读工具如 `ListThreads/ReadThread/ReadArtifact/GetWorkflow` 也会写 actions）→ 已收窄为仅 `SteerWorker/CancelRun/UpdateThread/DispatchWorker/AskUser` 等副作用动作清输入，同步 `design.md`/`specs/web-ui`/`proposal.md`。

### 第 1 轮 · 下一批（deferred）

无（本轮验证未发现需 deferred 的 medium+；3 项残余已同轮修复并二次验证）。

### low / nit 登记（累积）

| id | severity | 处置 | 理由 |
|----|----------|------|------|
| ADV-11–17,19 | LOW/NIT | 已修 | 已随本轮全部回写 design/spec/tasks（见上表） |
| ADV-18 | LOW | 已修 | 纳入 tasks 与 design 文档影响；ADR 文件待实现任务落盘（`tasks.md` 1.5/3.5） |

### 第 1 轮后 · 收口确认

- 审阅时间：2026-12-17；范围：`openspec/changes/web-supervisor-bots-tab/` 全部设计制品；结论：修复并二次验证后 **0 条 medium+** ⇒ PASS。
- 已知遗留（低优先，记录在案）：伪造 trace 摘要若命中同线程旧 `trace_refs` 的残余边界；`/bots/{id}/chat` 不进入 v1 UI；Run once 派发 Worker 的默认模式副作用（已文档化）。

## 闭环出口

PASS
