# Personal Agent v1 / Supervisor S0–S3 架构与端到端演示

> 状态：S0 / S1 / S2 / S3 全部实现、归档并通过独立零记忆审阅与检查；PR [#351](https://github.com/Xingkai98/asterwynd/pull/351) **仍为 OPEN（未合入）**，合入后关闭跟踪 issue #340 / #352 / #353 / #354。父路线：[#339](https://github.com/Xingkai98/asterwynd/issues/339)。
> 分支：`supervisor-s0-seams/2026-12-15`；S3 Final 独立审阅 PASS 证据绑定后 head：`4d0dd5fc`（S3 内容修复 commit `051700c5`，审阅对象 `7a4d089d`，基线 `4e5aa8da`）。
> 相关规格：`openspec/specs/supervisor/spec.md`、`cost-governance`、`configuration`、`cli`、`agent-runtime`、`subagents`、`web-ui`、`observability`。

## 1. v1 架构与数据流

v1 是「薄 Supervisor + 复用现有 Agent 底座」的本地 Personal Agent：Bot 是持久身份，Thread 是轻量归属/摘要层，Worker 复用 `SubAgentManager`，Trigger 只读事件经 `Message(source="trigger")` 进入同一条 Fast/Slow 路由。**不新建 daemon、不新建第四套日志、不重写 AgentLoop**。

```mermaid
flowchart TD
    subgraph Triggers["只读 Trigger S3（默认 disabled）"]
        CRON["cron 源 (UTC bucket/pending ack)"]
        FS["fs 源 (snapshot diff + seq + self-write suppression)"]
        BUS["TriggerBus / TriggerFilter / evidence.jsonl"]
    end
    USER["Web/CLI 用户输入 (source=user)"]
    BOT["Bot 持久身份 + home memory + Bot Session"]
    THREAD["Thread 元数据 + RoomLog (seq/seen/摘要/ref)"]
    SERVICE["SupervisorService.send_message"]
    FAST["Fast Path (thread_id / rules / dedupe / actor 抑制)"]
    ROUTER["Slow Path: 每请求 read_only Router (恰好 9 工具)"]
    WORKER["SubAgentManager 单 Worker (许可 5/20/3 + inbox)"]
    LOOP["AgentLoop._run (iteration 顶部 drain inbox)"]
    TRACE["TraceRecorder → .asterwynd/traces/<run_id>.json"]
    LEDGER["CostLedger (ts/unattributed/日 rollup/日预算)"]
    ART["AgentArtifactStore (result_ref 全文)"]

    USER --> SERVICE
    BOT --> SERVICE
    CRON --> BUS
    FS --> BUS
    BUS -->|Message source=trigger| SERVICE
    SERVICE --> THREAD
    SERVICE -->|thread/rule hit| FAST
    SERVICE -->|缺 thread_id/自由文本/规则冲突| ROUTER
    ROUTER -->|DispatchWorker / Steer / Cancel| FAST
    FAST --> WORKER
    WORKER --> LOOP
    LOOP -->|inbox 下一轮顶部 drain| LOOP
    WORKER -->|≤100 字摘要 + trace 链接| THREAD
    THREAD -->|result_ref| ART
    WORKER --> TRACE
    ROUTER --> TRACE
    WORKER --> LEDGER
    ROUTER --> LEDGER
    LOOP --> LEDGER
```

数据流要点：

- **Trigger → inbox**：`TriggerSource.poll(now)` 只读产生事件 → `TriggerBus`（去重/只读动作校验/filter/有界 pending）→ `SupervisorService.send_message(source="trigger")`。显式 `thread_id` 或 `rules` 映射走 Fast Path（不调 Router）；缺 thread_id / 自由文本 / 规则冲突走 Slow Path 的每请求 `read_only` Router（9 工具白名单，无 Bash/Edit/Write）；Worker 忙时事件写有界 inbox，只在下一轮 `AgentLoop._run` iteration 顶部 drain 为 `Message(source="inbox")`，禁止在 `on_event` 回调注入。
- **Bot → Thread → Router → Worker**：Bot 持久身份（`.asterwynd/supervisor/bots/<id>.json`）与 Bot 级会话（`bot-<id>`，独立 `SessionStore`）持有 home 记忆；`send_message` 写 Thread（RoomLog `{seq,speaker,kind,text,ts}`，只存有界摘要/ref）；Slow Path Router 通过 9 工具 `DispatchWorker/SteerWorker/CancelRun/...` 操作 Worker；Worker 终态 listener 写回 ≤100 字摘要 + trace 链接，完整结果落 `result_ref`。
- **Trace / Cost / 四真相源边界**：`SessionStore`（transcript 唯一权威）、`WorkflowStore.events.jsonl`（单图节点事件）、`ledger.jsonl`/`CostLedger`（金额唯一权威，UTC 日 rollup）、Thread（RoomLog 归属/摘要/ref，`budget.used` 仅展示缓存）；trigger 的 `state/*.json` + `evidence.jsonl` 只记录源状态与事件证据，不是第五套消息/账本。
- **S3 self-write 路径**：`SupervisorService` 构造时把共享 `SelfWriteRegistry.observe` 挂到 Worker `workspace_policy`（Web/CLI supervisor send / Worker 的 `Write`/`Edit` 均覆盖，独立于 `TriggerRuntime`）；fs 源 poll 命中 self-write 指纹时消费并更新基线，写 `self_write_suppressed` 证据，不派发 Worker。

## 2. S0 → S3 演进与验证速查

| 阶段 | 跟踪 issue / OpenSpec change | 主要 commits | 核心能力 | 真实测试/审阅证据 | 回退开关 |
|---|---|---|---|---|---|
| **S0 补漏** | #340 · `2026-12-15-supervisor-s0-seams` | `ef7f2937`、`2244128d`、`b6de3855` | Web session 级 FIFO follow-up 队列（turn 边界 later；硬上界 `max_size+1`、`queue_full`/`message_queued`、reset/cancel 边界）+ Web run trace 原子落盘 `.asterwynd/traces/<run_id>.json`（错误/取消也有 completion） | 验收证据 `337 passed, 1 skipped`（含 WebSocket E2E/浏览器）；Final 独立审阅 PASS | `web.followup_queue_enabled=false` |
| **S1 补闸** | #352 · `2026-12-16-supervisor-s1-cost-gates` | `45c29c73`、`f6a24ce4`、`cbb65de7`（Final PASS 证据） | `CostLedger` entry UTC `ts`/按日 cache-aware rollup/`unattributed` 桶；Web 注入共享 ledger；全局 USD 日预算 + `reserve_usd_per_call` 分派前预扣/拒绝；`AgentLoop` 预算 preflight 前移到 `_call_llm` 前；loop 外 LLM 调用统一预算封装 | Final 审阅记录：定向 157 passed、核心预算/subagent/loop/benchmark 950 passed、Web 75 passed、OpenSpec 29 passed；三轮审阅修复跨 UTC 预扣/失效凭证/loop 外调用等 | `cost_budget.daily_usd=0`（默认不限） |
| **S2 Bot/Thread/Router/Worker** | #353 · `2026-12-16-supervisor-s2-bot-thread-worker` | `e042a56c`、`4e5aa8da`（Final PASS 证据） | `Message.source` + iteration 顶部 inbox 注入；Bot 身份/会话/home 记忆（ContextBuilder）；Thread 复用 RoomLog（<200 行元数据、≤100 摘要/trace/ref）；每请求 `read_only` Router 恰好 9 工具 + Bot 归属鉴权；Fast Path thread/规则/dedupe/actor 抑制/排队；Worker 复用 SubAgentManager（忙时 inbox、终态 end_turn 提升、取消/超时/失败、5/20/3 许可） | Final 审阅记录：S2 定向 58 passed、核心+S1 1276、Web 141、OpenSpec 30、witnessloop 通过；全量 4704 passed/10 skipped/3 既有环境失败；无新 medium+ | `supervisor.enabled=false`（默认） |
| **S3 只读 Trigger** | #354 · `2026-12-16-supervisor-s3-readonly-triggers` | `46939699`、`051700c5`（审阅修复）、`4d0dd5fc`（Final PASS 证据） | `agent/triggers/` 只读框架（bus/filter/有界队列/evidence）；`cron`（UTC 表达式或 `every_seconds`，补发错过分钟、pending ack/release 重试）；`fs`（快照 diff、单调 `seq<N>` dedupe、OSError 保留旧快照、self-write 抑制证据）；`benchmark/ci/im` 保留未实现；非 daemon `run-once/list` CLI | Final 独立审阅 PASS：S3 定向（含 Web 回归）85 passed、相关回归 2026 passed、OpenSpec strict 30 passed、witnessloop check 通过；无新 medium/high；`check_openspec_artifacts` / `witnessloop check` exit 0 | `triggers.enabled=false`（默认） |

> 说明：S0/S1 的验收数字来自各自归档 change 的 `acceptance-evidence.md` / `building-review.md`（当时审阅环境/命令如文内记录）；S2/S3 与本次 E 阶段相关复跑命令见下节，全部为实际执行结果。

## 3. 可复现的端到端 v1 演示

### 3.1 一条命令：确定性统一 demo（无网络、无需 API key）

脚本：[docs/demo/supervisor_v1_demo.py](./demo/supervisor_v1_demo.py)（使用 `tests/support/llm_harness.py` 的 `ScriptedLLM`，隔离临时 workspace）。它按顺序串联：

1. Bot 持久身份 + `SaveMemory` 写入 home memory；
2. 新 `SupervisorService` 重启后 Bot 身份保留、Bot 记忆注入 `ContextBuilder`；并发 3 条 Bot 级会话消息被 per-Bot 锁串行化且快照保序；
3. 自由文本经 Slow Path Router（9 工具 read_only，无 Bash/Edit/Write）派发 Worker；同 Thread 第二条消息走 Fast Path（Router 调用数不增）；忙 Worker 写 inbox 并在下一轮 iteration 顶部 drain（`Message(source="inbox")`）；Thread 写回 ≤100 字摘要 + trace 链接 + `result_ref`；
4. 只读 `fs` Trigger 经规则映射走 Fast Path，Worker `Write` 写出被监控文件；下一轮 poll 命中持久化 self-write 指纹产出 `self_write_suppressed` 证据（顶层 `actor_run_id` 正确、不新增 Worker 调用），外部修改仍正常触发；
5. S1 `CostLedger` 每 entry 有 UTC `ts`/`unattributed`/日成本；独立服务日预算超限在 provider 调用前被拒（`daily_usd_budget_exceeded`，provider 调用 0）。

运行命令：

```bash
uv run python docs/demo/supervisor_v1_demo.py
```

实际运行输出（2026-12-16，本仓库环境；ID 每次运行随机，其余断言/字段确定性）：

```text
[1-bot-identity-memory] {"bot_id": "bc089668344a2", "session_id": "bot-bc089668344a2", "memory_file": ".asterwynd/supervisor/bots/bc089668344a2/memory/answer-style.md", "bot_record": true}
[2-bot-session-burst] {"restart_bot_persisted": "Aster", "bot_session_id": "bot-bc089668344a2", "ordered_users": ["what is my style?", "burst-2", "burst-3"], "replies": ["reply(what is my style?)", "reply(burst-2)", "reply(burst-3)"], "llm_calls": 3, "memory_injected": true}
[3-thread-router-worker-inbox] {"thread_id": "t8b882f58a48e", "router_tool_count": 9, "router_tools": ["AskUser", "CancelRun", "DispatchWorker", "GetWorkflow", "ListThreads", "ReadArtifact", "ReadThread", "SteerWorker", "UpdateThread"], "router_llm_calls": 2, "fast_path_second": "fast", "inbox_status": "inbox_queued", "inbox_position": 1, "inbox_message_source": "inbox", "worker_tool_count": 46, "worker_core_tools": ["Bash", "Edit", "Read", "Write"], "worker_licenses": {"max_active": 5, "max_queued_runs": 20, "max_depth": 3, "worker_inbox_enabled": true}, "thread_entries": [{"seq": 1, "speaker": "user", "kind": "user"}, {"seq": 2, "speaker": "user", "kind": "user"}, {"seq": 3, "speaker": "worker:4a31f2fd", "kind": "post"}], "thread_metadata": {"goal": "修 test_x", "gate": "open", "status": "idle", "dedupe_key": null, "budget_used": {"tokens": 45, "runs": 1}, "worker_runs": 1, "roomlog_roundstart_injection_ok": true}, "worker_summary": "[completed] RESULT: fixed test_x; AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA… | trace: .asterwynd/traces/e33b0fdce37c.json", "trace_ref": ".asterwynd/traces/e33b0fdce37c.json", "trace_steps": ["run_started", "user_message", "llm_iteration", "tool_call", "tool_result", "inbox_injection", "llm_iteration", "completion"], "result_ref": "artifact://agent/worker-e33b0fdce37c/result", "artifact_chars": 194}
[4-s3-trigger-fs-self-write] {"baseline_polled": 0, "fs_event_route": "fast", "fs_event_thread": "t8b882f58a48e", "trigger_worker_run_id": "9a9fdd337f25", "self_write_suppressed": 1, "self_write_evidence": {"summary": "self_write_suppressed", "actor_run_id": "9a9fdd337f25", "path": "docs/generated.md", "op": "created", "tool": "Write"}, "external_retrigger_route": "fast", "worker_llm_calls": 5, "router_llm_calls": 2, "evidence_counts": {"total": 3, "fs_routed": 2, "self_write_suppressed": 1}, "readonly_source": true, "trigger_worker_message_source": "trigger"}
[5-s1-cost-daily-budget] {"ledger_entries": 12, "all_entries_have_utc_ts": true, "daily_cost_usd": 3.525e-05, "daily_budget_snapshot": {"date": "2026-12-16", "enforced": false, "limit_usd": 0.0, "used_usd": 3.525e-05, "reserved_usd": 0, "remaining_usd": null, "unattributed": {"tokens": 118, "cost": 3.525e-05, "estimated": false}}, "unattributed_tokens": 118, "sessions_recorded": 3, "budget_denied_status": "budget_exceeded", "budget_denied_reason": "daily_usd_budget_exceeded", "budget_denied_provider_calls": 0}
[DEMO-PASS] {"chain": ["bot-identity-memory", "bot-session-burst", "thread-roomlog", "slow-router-readonly-9-tools", "worker-inbox-iteration-top", "summary<=100+trace+result_ref", "cost-ledger-ts-unattributed+daily-budget", "readonly-fs-trigger+self-write-suppression"]}
```

### 3.2 分阶段 pytest 证据（实际复跑）

```bash
# S0 代表性回归：WebSocket 运行中连发 3 条不丢/保序 + follow-up 队列 + trace
uv run pytest -q \
  tests/web_tests/test_supervisor_s0_seams.py::test_same_websocket_three_messages_queued_in_order \
  tests/web_tests/test_followup_queue.py tests/web_tests/test_session_trace.py
# 实际：35 passed, 1 skipped

# S1 成本/日预算/预扣
uv run pytest -q \
  tests/agent/test_supervisor_s1_cost_gate.py \
  tests/agent/test_supervisor_s1_loop_external_budget.py \
  tests/web_tests/test_supervisor_s1_cost_gate.py \
  tests/benchmark/test_supervisor_s1_cost_compat.py
# 实际：46 passed

# S2 Bot/Thread/Router/Worker/inbox/摘要/trace/预算
uv run pytest -q \
  tests/supervisor/test_s2_e2e.py tests/supervisor/test_s2_bot.py \
  tests/supervisor/test_s2_message_and_inbox.py tests/supervisor/test_s2_router.py \
  tests/supervisor/test_s2_thread_roomlog.py tests/supervisor/test_s2_routing_nit.py \
  tests/supervisor/test_s2_config.py tests/supervisor/test_s2_cli.py \
  tests/web_tests/test_supervisor_s2_web.py
# 实际：56 passed

# S3 只读 Trigger + Web self-write 回归
uv run pytest -q \
  tests/supervisor/test_s3_config.py tests/supervisor/test_s3_sources.py \
  tests/supervisor/test_s3_e2e.py tests/supervisor/test_s3_cli.py \
  tests/web_tests/test_supervisor_s3_web.py
# 实际：85 passed
```

> S3 Final 独立审阅（reviewer `structworker_8c6af466-7793-44b0-b7e2-6e4ac7bda994`）复核记录另实跑相关回归 **2026 passed**、OpenSpec strict **30 passed**、witnessloop check 通过；详细记录见 `openspec/changes/archive/2026-12-16-supervisor-s3-readonly-triggers/reviews/building-review.md`。全量 pytest 最近一次（S3 修复后）为 4788 passed / 10 skipped / 4 failed（3 条既有环境失败 + 1 条浏览器单测整套负载下 30s 超时，单独复跑通过）；本 E 阶段只改文档/演示脚本，未改运行时代码逻辑，最终校验结果见交付报告/PR。

### 3.3 手工 CLI 路径（需真实 LLM 配置）

配置样例见根目录 `asterwynd.example.yaml`（`supervisor.enabled: true`，按需打开 `triggers.enabled: true`）：

```bash
# Bot 持久身份 + 记忆（需 provider/model）
uv run asterwynd supervisor create-bot --name Aster --persona assistant
uv run asterwynd supervisor bots
uv run asterwynd supervisor bot-chat <bot_id> "记住我喜欢简洁回答"

# 路由/Worker（Fast/Slow；--wait 默认等待 Worker 终态并回读 Thread）
uv run asterwynd supervisor send <bot_id> "修 test_x" --wait
uv run asterwynd supervisor send <bot_id> "补一个边界测试" --thread <thread_id> --wait
uv run asterwynd supervisor threads --bot <bot_id>
uv run asterwynd supervisor thread-show <thread_id>

# S3 只读 Trigger（非 daemon；外部定时器反复调用 run-once）
uv run asterwynd supervisor triggers list --config asterwynd.yaml --workspace <ws>
uv run asterwynd supervisor triggers run-once --config asterwynd.yaml --workspace <ws> \
  --now 2026-12-16T12:05:00Z --wait --timeout 60
```

### 3.4 Web UI Bots Tab（紧凑版 v2，issue #355）

- 前端资源：`web/static/index.html`（顶级 Bots Tab 与 `#bots-view` 三栏结构）、`web/static/bots.js`（交互/DOM）、`web/static/bots_model.js`（DOM 无关纯函数，node 单测）、`web/static/bots.css`；`chat.js` 的 `showView` 接入 Bots 视图并在 Bots 激活时禁用仅作用于 Chat 会话的 header mode 控件，`applyWorkspaceOptions` 保留当前有效 workspace 并与 Bots 共享 `localStorage['asterwynd.bots_workspace']`。
- 功能：Bot 列表/新建弹窗、Triggers 只读面板 + Run once、紧凑逐行 Chat transcript（用户行 / 事件行 / Bot/Thread 回复行：thread_id、Fast/Slow 徽标、状态、≤100 字摘要、Trace/Thread/result_ref 链接 + 可展开细节）、Threads 列表与 Thread 详情（元数据 + RoomLog）、右栏只读证据 Tabs（Overview/Memory/Cost/Triggers/Trace）、窄屏 `<960px` 单栏面板切换；发送完整分类 Slow/Fast 响应（含 `routed` 的 `dispatched` 嵌套错误优先、`router_completed` 副作用 actions、`queue_full` 保留输入、`message_queued`「已排队 · 位置 N」），并基于派生 `activity` 轮询至 inbox 提升的后续 run 终态。
- 后端只读增量：Thread `route`（`fast`/`router`/空串，派发时更新）；Thread `activity`（`active_run_id/running/inbox_size/queued`）；Bot payload 派生 `status/thread_count/active_threads/queued_threads/latest_thread/memory_count`；`GET /api/supervisor/bots/{id}` 扩展 `memory`（Bot 级会话注入，标注 `scope: bot_session_only`）与 `supervisor` 概览；新增 `GET /api/supervisor/cost`、`GET /api/supervisor/triggers/status`、`POST /api/supervisor/triggers/run-once`（per-workspace 锁）、`GET /api/supervisor/traces`、`GET /api/supervisor/traces/{run_id}`。`/bots/{id}/chat` 保持后端可用，v1 紧凑版 UI 不提供直聊面板；配置修改（router_model/triggers/budget）不提供。
- 验证：`tests/web_tests/test_supervisor_bots_tab.py`（后端 API/响应形态/活动字段/边界）、`test_bots_model_js.py`（node 纯函数）、`test_supervisor_bots_tab_browser.py`（Playwright：建 Bot、发送、紧凑 transcript、Trace/Thread、右栏 Tabs、fs baseline+Run once、queue 反馈、inbox 提升轮询收敛、窄屏与 XSS）；设计/实现审阅证据见 `openspec/changes/archive/2026-12-17-web-supervisor-bots-tab/reviews/`。

## 4. 配置与回退开关

| 配置 | 默认 | 作用 |
|---|---|---|
| `web.followup_queue_enabled` / `web.followup_queue_max_size` | `true` / `20` | S0 Web 会话 follow-up 队列与容量；关闭回旧 `run_in_progress` |
| `cost_budget.daily_usd` / `cost_budget.reserve_usd_per_call` | `0.0` / `0.0` | S1 全局 USD 日预算（0=不限）与每次调用额外预扣 |
| `supervisor.enabled` | `false` | S2/S3 总回退开关；关闭时不构造 Supervisor/Trigger 运行时 |
| `supervisor.router_model` / `router_max_iterations` / `summary_chars` / `max_inbox_items` | `""` / `8` / `100` / `20` | Router 轻量模型/最大轮次、Worker 摘要上限、忙 Worker inbox 上限 |
| `triggers.enabled` / `default_bot_id` / `max_pending_events` / `sources` / `rules` | `false` / `""` / `100` / `[]` / `[]` | S3 只读 Trigger（需同时 `supervisor.enabled=true`）；`cron`/`fs` 源与 Fast Path 规则映射 |

## 5. 当前边界与已知未做项（诚实口径）

- **PR 未合入**：PR #351 当前 OPEN；issue #340/#352/#353/#354 的关闭/收尾是 `(post-merge)` 任务，尚未完成。
- **未做阶段**：S4 Watchdog（三信号/四级行动/误报率）未做；S5 写事件（GitHub 写/审批队列）、Router→WorkflowSpec 编译、投机执行未做；daemon/systemd、云端 Loop、BYOM、IM/飞书/CI/benchmark 真实触发源未做（`benchmark/ci/im` 仅保留未实现占位，加载启用即配置拒绝）。
- **基准**：72 任务（34 本地 + 38 `swebench-*`）真实模型配对基准未跑；只跑并保持 `benchmark-gate ... gate-smoke --skip-p95` PASS（基线 `success_rate=1.0`）。不要引用未实测的 72 任务 drop 数字。
- **v1 边界**：`fs` 派发失败不自动重试（cron 已有持久 pending + ack/release 重试）；`fs` 为轮询快照 diff（非 inotify，两次 poll 间改后还原不可见）；`Bash` 写文件不经过 Write/Edit self-write 观察者（默认 build 模式下高风险 Bash 走 fail-closed 审批）；`.asterwynd/**` 默认忽略。
- **并发边界**：Trigger 状态/self-write 表为原子整文件写、无跨进程锁（多进程并发 `run-once` 单写者 last-write-wins）；S1 日预算预扣为单进程内存态（跨进程已落盘成本可汇总，但并发预扣可能超卖）；Bot 会话锁为同进程 per-Bot `asyncio.Lock`，跨进程快照 last-write-wins；Thread metadata read-modify-write 无跨进程锁。
- **演示口径**：统一 demo 与测试使用确定性 `ScriptedLLM`，用于验证协议/接缝/预算/证据，不代表真实模型路由质量；真实 provider 自由文本 Slow Path 质量未做线上调优。
- **Bots Tab v1 边界**：紧凑版 Chat 走 `/messages` + Thread/Worker 证据流（`/bots/{id}/chat` 不进入 UI）；轮询 1200ms（非实时流）；只读证据接口读取 workspace 本地文件（memory/trace/trigger evidence）；Run once 派发的 Worker 仍按默认模式执行（build 下可写文件）。
