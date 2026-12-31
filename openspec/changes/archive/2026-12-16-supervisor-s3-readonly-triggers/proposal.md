# Proposal: Supervisor S3 — 最小只读 Trigger（cron / fs + Fast/Slow + self-write 抑制）

关联 issue：[#354](https://github.com/Xingkai98/asterwynd/issues/354)（S3 跟踪入口）；父路线：[#339](https://github.com/Xingkai98/asterwynd/issues/339)（Super-agent 改造 S0–S5）。基线：分支 `supervisor-s0-seams/2026-12-15` head `4e5aa8da`（S0/S1/S2 已完成并通过独立审阅）。S3 在 v1 Personal Agent 最小范围内实现**只读 Trigger**：trigger bus + filter + 去重/抑制、cron 与 fs 两个只读源（fs 带 self-write 抑制与事件证据）、事件以 `Message(source="trigger")` 经 S2 Fast/Slow 路径送达 Bot/Thread/Worker，以及可手动运行的非 daemon 入口。

## Change Type

- primary: feature
- secondary: []

## Why

S2 已补齐 `Message.source`、Bot/Thread、 Supervisor Router（Slow Path）与单 Worker + inbox（iteration 顶部 drain），但系统仍然只能在用户发起请求时工作。issue #339 的 S3 指出：Trigger 是「常驻」的前提，不是配套项——没有外部事件源时，常驻 Router 只增加首跳 LLM 成本与延迟；而事件驱动若没有只读边界与注入纪律，会把「无人值守写操作 / on_event 注入破坏 tool_call 配对 / 自激循环」这些风险放大。

本 change 解决四个具体缺口：

1. **没有事件入口与总线**：仓内没有 cron / fs 事件源，也没有统一的 trigger 事件模型、只读源边界、过滤/路由规则与证据记录。
2. **文件事件会自激**：Agent（Supervisor Worker）通过 Write/Edit 写出的文件变更若被 fs 源再次看见，会触发新的 Worker，形成无限循环；必须在写工具成功落盘时记录 self-write 指纹，并在 fs 源 poll 时抑制与取证，且跨进程重启仍能抑制。
3. **事件到现有 Fast/Slow 路径的接缝不清**：需要明确事件以 `source="trigger"` 进入 `SupervisorService.send_message`，命中 thread/规则映射走 Fast Path（不调 Router），缺 thread_id/自由文本/规则冲突走 Slow Path；`(source, dedupe_key)` 去重、`actor_run_id` 自激抑制、超限排队复用 S2 语义，并沉淀事件证据。
4. **运行中注入与新事件的关系不清**：触发事件驱动 Worker 运行期间再来事件时，应复用 S2 的 Worker inbox（iteration 顶部 drain、`Message(source="inbox")`、不破坏 tool_call 配对、不漏不重），而不是另造注入通道或从 `on_event` 回调注入。

## What Changes

1. **新增 `agent/triggers/` 只读 Trigger 框架**
   - `models.py`：`TriggerEvent`（source/source_id/event_type/dedupe_key/text/bot_id/thread_id/actor_run_id/evidence/read_only 等）、`PlannedEvent`、只读约束常量。
   - `bus.py`：`TriggerBus` 管理只读源注册（拒绝非只读源与未实现保留源）、poll 收集、过滤/路由规划、有界 pending 队列（超限显式 `queue_full` 且保留既有队列并 release 重试）、证据写入；运行期按 ack/release 提交或重试源事件。
   - `filters.py`：`TriggerFilter` 解析 bot/thread：显式事件 thread_id 或命中配置规则（source/source_id/event_type/path_prefix）走 Fast Path；缺 thread_id、自由文本或规则冲突走 Slow Path；拒绝缺失 bot、空文本、只读源禁用动作（`approve`/`write` 等）。
   - `sources/`：`TriggerSource` 只读基类（含 ack/release 钩子）+ `cron`（5 字段 cron 表达式或 `every_seconds`，按注入时钟产生事件并持久化时间桶防重复、补发错过分钟、pending 未 ack 可重试）与 `fs`（配置路径快照 diff，新增/修改/删除事件，单调变更序号 dedupe、扫描 OSError 保留旧快照，self-write 抑制 + 事件证据）；`benchmark`/`ci`/`im` 仅保留未实现接口（配置启用时拒绝）。
   - `self_write.py` + `fingerprint.py`：持久化 self-write 指纹（含 sha256/size/mtime/tool/actor_run_id），供 fs 源跨进程抑制 agent 自己写出的变更。
   - `store.py` / `paths.py`：workspace 级 `<workspace>/.asterwynd/supervisor/triggers/` 源状态 JSON 与 `evidence.jsonl`（复用单 allocator `append_jsonl_with_seq`；不是 transcript/账本/Thread 之外的第四真相源，只记录 trigger 源状态与事件证据）。
   - `runtime.py`：`TriggerRuntime`（非 daemon）构造时校验 `triggers.enabled`，复用 `SupervisorService.self_write_registry()` 共享 self-write registry/observer（服务未提供时回退自建挂载）；`run_once(now=..., source=..., wait=...)` 轮询事件并按源 ack/release 语义调用 `SupervisorService.send_message(..., source="trigger")`；`dispatch_event(event)` 提供单事件入口；返回结构化事件结果与计数。
2. **写工具 self-write 观察接缝**
   - `WorkspacePolicy` 增加可选写观察者注册（`add_write_observer` / `record_write`，默认无观察者时行为不变）；`Write`/`Edit` 工具成功写盘后调用 `policy.record_write(path, tool=...)`；`SupervisorService` 构造时即挂载共享 `SelfWriteRegistry.observe` 观察者记录指纹与当前 `actor_run_id`（来自 subagent contextvar），独立于 TriggerRuntime 生命周期（覆盖 Web/CLI supervisor send Worker 写路径），TriggerRuntime 复用该共享 registry。
3. **事件流转与注入纪律**
   - 触发事件统一经 `SupervisorService.send_message(source="trigger", ...)`：命中 thread/规则映射 → Fast Path 直投 Worker（不调 Router）；缺 thread_id/自由文本/冲突 → Slow Path 每请求 read_only Router；`(source, dedupe_key)` 去重（触发层将 `source_id` 纳入 dedupe 命名空间）持久在 Thread metadata；`actor_run_id` 自激抑制复用 S2；超限排队复用 Worker inbox / SubAgentManager 许可证，满返回结构化 `queue_full`。
   - Worker 首条任务 `Message.source="trigger"`；运行中第二个触发事件走 Fast Path 写 Worker inbox，由 `AgentLoop._run` 下一轮 iteration 顶部 drain 为 `Message(source="inbox")`（沿用 S2 注入点，不在 `on_event` 回调注入、不破坏 tool_call 配对）。
   - 只读源不可执行写操作/审批：源基类只允许 `poll()` 产生事件；bus/runtime 拒绝非只读源、保留未实现源与事件上的 forbidden action，事件不能更新 Thread gate/触发 approval。
4. **配置、入口与文档**
   - 顶层 `triggers` 配置段（`enabled` 默认 `false` 回退开关；`default_bot_id`、`max_pending_events`、`sources[]`、`rules[]`），严格类型解析与非法值拒绝；`asterwynd.example.yaml` 给出 cron/fs 示例。
   - CLI `asterwynd supervisor triggers list|run-once`（懒导入；`run-once` 支持 `--now`/`--source`/`--wait/--no-wait`/`--timeout`、`--workspace`、`--config`；默认关闭时明确报错）；不做 daemon，文档说明如何手动/外部调度 `run-once`。
   - 文档：`docs/architecture.md`、`README.md`/`README_EN.md`（同步）、`openspec/project.md`、`openspec/specs/{supervisor,configuration,cli}` 同步；新增 `tests/supervisor/test_s3_*`。
5. **明确不做**
   - 不做 S4 Watchdog、S5 写事件/GitHub 变更/审批队列/WorkflowSpec 编译、常驻 daemon/systemd、云端、BYOM、IM/CI/benchmark 实际源、跨进程 Thread metadata 锁、触发事件写 Thread gate/审批。

## Capabilities

### New Capabilities

- `supervisor`（扩展）：只读 Trigger 事件源/bus/filter/self-write 抑制、cron/fs 源、事件 Fast/Slow 路由与证据、非 daemon `run-once` 入口、默认关闭回退。

### Modified Capabilities

- `supervisor`: 新增只读 Trigger 框架、事件流转（`Message(source="trigger")`、Fast/Slow、dedupe、自激抑制、排队与 inbox 注入关系）与 self-write 抑制规格。
- `configuration`: 新增顶层 `triggers` 配置段（默认 disabled、cron/fs 源与 rules 严格解析、保留源拒绝）。
- `cli`: 新增 `asterwynd supervisor triggers list|run-once` 命令入口。

## Reference Implementation Research

- research_tier: full
- status: enabled
- reason: S3 跨 Trigger 源协议、事件总线/过滤/去重、WorkspacePolicy 写观察接缝、S2 Fast/Slow 与 Worker inbox 注入纪律、配置与 CLI，属于新协议与新模块的架构级改造（含 self-write 抑制与只读边界）；需要核对仓内现有写工具/策略、文件锁/JSONL 单 allocator、SupervisorService 路由与 inbox 机制，并参考业界「event-driven agent / file watcher self-write suppression / cron trigger」公开实践，避免自激循环与绕过权限边界。
- research questions:
  1. 仓内已有消息来源/注入纪律与路由语义能复用到什么程度？触发事件如何以零新增 AgentLoop 注入点接入？
  2. 文件变化源如何可靠区分 agent 自身写入与外部写入？在 Write/Edit 工具与 WorkspacePolicy 的哪个接缝记录 self-write 指纹，如何跨进程持久化与取证？
  3. cron / fs 源的最小配置与状态持久化边界是什么？如何做到不新建第四套真相源、不丢不重、重复 poll 幂等？
  4. 只读源如何被结构性约束为不能执行写操作/审批？配置与保留接口（benchmark/ci/im）如何 fail-closed？
  5. 业界事件驱动 agent（cron/webhook/文件监听）常见自激与注入风险如何规避？本仓本阶段哪些做、哪些留给 S4/S5？
- findings:
  1. **现有接缝**：`agent/message.py` 已有 `source: str = "user"` 与 `MESSAGE_SOURCE_TRIGGER="trigger"`/`MESSAGE_SOURCE_INBOX="inbox"`，`to_dict`/`from_dict` 持久化来源；`agent/loop.py` 的 `inbox_drainer` 只在 `_run` 每轮 iteration 顶部（`agent/loop.py:866` 一带，与 background 注入同址）追加 `Message(role="user", source=...)`，上一轮 tool_call 已配对；S2 `SupervisorService.send_message` 已实现 `source` 传递、`(source, dedupe_key)` 持久去重、`actor_run_id` 自激抑制、`thread_id`/`/thread`/`@thread:` Fast Path、缺 thread_id 才构造每请求 Router（`agent/supervisor/service.py:497-612`）。因此 Trigger 无需改 AgentLoop，只需把事件统一接到 `send_message(source="trigger")` 并保留注入纪律。
  2. **S2 Worker/队列语义**：`SubAgentManager`（S2 opt-in `worker_inbox_enabled=True`）忙时写有界 inbox 返回 `queued=True`/`inbox_queued`，满返回 `queue_full`；`AgentLoop` iteration 顶部 drain 成 `Message(source="inbox")`；终态确定性提升 inbox（`_promote_inbox_after_run`）。事件超限排队直接复用该机制与 max_active/max_queued_runs/max_depth 许可证，不另造队列。
  3. **写工具接缝**：`WriteTool`（`agent/tools/builtin/write.py:57`）与 `EditTool`（`agent/tools/builtin/edit.py:80`）均通过 `WorkspacePolicy` 校验后直接 `Path.write_text`，且 `SubAgentManager` 的 Worker registry 复用 `SupervisorService.workspace_policy`（`agent/supervisor/service.py:93-106`、`agent/subagent/manager.py:1881`）。在 `WorkspacePolicy` 上增加可选 write observer，由 Write/Edit 成功后调用 `record_write`，即可精确记录 self-write 指纹（并可从 `agent/subagent/context.py:80` 的 `current_run_id()` 取 actor run 证据），无需改 AgentLoop/工具权限语义；Bash 命令写文件无法可靠静态归因，设计上明确为 v1 边界并记录。
  4. **持久化/证据边界**：`agent/file_lock.py:123` 的 `append_jsonl_with_seq` 已提供单 allocator 文件锁 + 尾读 seq（#339 不可逆点 #2 已由 S1 落地），可复用为 trigger `evidence.jsonl`；源状态（cron 时间桶、fs 文件快照、self-write 指纹）是源运行态，不是 transcript/账本/Thread 摘要，放在 `<workspace>/.asterwynd/supervisor/triggers/`，不引入新的消息/金额/节点真相源。Thread 日志仍由 RoomLog 承载并以 `speaker=trigger` 记录事件摘要。
  5. **业界实践（公开文档口径，本工作区无 `.dev/reference-repos.txt` 与 `.codegraph/`，未做本地参考仓库对比）**：主流 coding agent/CI 自动化实践把定时与文件监听事件视为「外部触发源」，由程序化路由优先（显式 target/规则映射），只有自由文本/歧义才交给 LLM 决策；文件监听器普遍需要忽略自身写出的变更（工具层写入登记、临时/隐藏目录忽略、事件签名/指纹）以避免自触发循环；事件队列在接收端有界并明确报告 overflow/queue_full 而非静默丢弃；无人值守场景默认按只读/最小权限运行，写操作审批必须单独通道。对应本仓：程序化 Fast Path + 每请求 read_only Router、Write/Edit 指纹 self-write 抑制（持久化）、有界队列显式 `queue_full`、源协议只读且拒绝 forbidden action/保留源。
  6. **差距与取舍**：业界常见 inotify/watchdog 常驻守护与本仓「不做 daemon」范围冲突，v1 采用显式 `run-once` + 轮询快照 diff（确定性、可注入时钟、可测试），文档说明可由外部调度反复调用；fs 快照对单次 poll 间「改后还原」不敏感属轮询语义边界；Bash 写文件不经 Write/Edit 观察者，v1 通过忽略 `.asterwynd/**` 与文档说明边界，后续可扩展命令级/文件系统通知。保留 benchmark/ci/im 接口但不注册实现，配置显式启用即失败，确保只读源边界可验证。
- design impact:
  - **D1**：新增 `agent/triggers/` 纯运行时模块（models/errors/bus/filter/sources/store/self_write/cron_expr/runtime），不修改 AgentLoop 注入点，事件复用 `SupervisorService.send_message(source="trigger")`。
  - **D2**：`WorkspacePolicy` 增加可选 write observer；Write/Edit 成功写盘后 `record_write`，TriggerRuntime 观察者持久化 self-write 指纹（workspace 相对路径 + 指纹 + tool + actor_run_id），fs 源匹配时抑制并写证据。
  - **D3**：cron 支持 5 字段表达式（UTC）与 `every_seconds`，按时间桶持久化防重复；fs 首轮建基线、后续快照 diff 产生 created/modified/deleted 事件，默认忽略 `.git/.asterwynd/__pycache__` 等，事件记录 source/path/op/指纹证据。
  - **D4**：TriggerFilter 规则映射（source/source_id/event_type/path_prefix → thread_id/bot_id）与显式 thread_id 走 Fast Path；缺 thread_id、自由文本、规则冲突走 Slow Path；触发 dedupe 命名空间含 source_id，`actor_run_id`/超限排队复用 S2。
  - **D5**：只读源结构性约束：`TriggerSource.read_only=True` 强制注册校验，保留 `benchmark/ci/im` 为未实现接口且启用即配置拒绝；事件 forbidden action / 审批/写操作在 filter/runtime 拒绝并记录证据。
  - **D6**：配置 `triggers` 顶层段默认 `enabled=false` 回退 + 严格解析；CLI `supervisor triggers list|run-once` 懒导入，非 daemon；源状态/证据落 `.asterwynd/supervisor/triggers/`，不新建第四套真相源。

## Impact Analysis

| 影响面 | 说明 |
|--------|------|
| `agent/config.py` / `asterwynd.example.yaml` | 新增 `TriggerRuleConfig`/`TriggerSourceConfig`/`TriggersConfig` 与顶层 `triggers` 严格解析（默认 disabled；cron 表达式/every_seconds 二选一、fs paths 校验、保留源启用拒绝、rules 映射校验）；示例配置。 |
| `agent/workspace_policy.py` | 新增可选 write observer 注册与 `record_write`（默认无观察者零行为变化；观察者异常不影响工具执行）。 |
| `agent/tools/builtin/write.py` / `edit.py` | 成功写盘后调用 `policy.record_write(path, tool=...)`；无观察者时无副作用。 |
| `agent/triggers/`（新增） | `models.py`/`errors.py`/`paths.py`/`store.py`/`fingerprint.py`/`self_write.py`/`cron_expr.py`/`filters.py`/`bus.py`/`runtime.py`/`sources/{base,cron,fs,benchmark,ci,im}.py`；只读 bus/filter/queue/evidence、self-write 抑制、运行时路由。 |
| `agent/main.py` | `supervisor` 下新增 `triggers list|run-once` 子命令（懒导入 `agent.triggers.runtime`；triggers disabled 明确报错；支持 `--now`/`--source`/`--wait`/`--timeout`）。 |
| 测试 | 新增 `tests/supervisor/test_s3_config.py`、`test_s3_sources.py`、`test_s3_e2e.py`、`test_s3_cli.py` 及必要 Web/encoding 回归；覆盖同 Thread 第二事件不调 Router、运行中注入下一轮可见、cron/fs 驱动 trace+Thread 摘要、self-write/dedupe/actor 抑制/超限排队、只读边界/保留源、配置/CLI/回退。 |
| 文档 | `docs/architecture.md` S3 小节；`README.md`/`README_EN.md` 同步；`openspec/project.md`；`openspec/specs/{supervisor,configuration,cli}` 同步；change 文档与 pending 审阅证据。 |
| 兼容性 | `triggers.enabled` 默认 false；WorkspacePolicy 观察者默认空；Write/Edit 默认行为不变；S2 路由/Worker 语义、S1 预算/S0 队列/benchmark 契约与既有测试零回退。 |
| 安全与失败隔离 | 只读源注册失败即拒绝；事件不能执行写/审批动作；self-write 抑制防自激循环；trigger 源状态/证据写入异常不破坏工具写盘；bus pending / Worker inbox 超限显式 `queue_full` 不静默丢已排队项；事件证据有界/不含完整 transcript；默认 disabled 回退。 |
| 不影响 | S4 Watchdog、S5 写事件/审批/WorkflowSpec 编译、daemon/云端/BYOM/IM/CI/benchmark 实际源、S2 Router 九工具白名单与归属校验、benchmark runner/report、SessionStore/WorkflowStore/ledger 真相源 schema。 |

## Non-Goals

- 不做 S4 Watchdog shadow 三信号/四级行动；不做 S5 写事件（GitHub 写、审批队列）、Router→WorkflowSpec 编译、投机执行。
- 不做常驻 daemon/systemd/后台 loop（仅显式 `run-once` / service 方法）；不做云端 Loop、BYOM、IM/飞书接入、CI/benchmark 实际事件源。
- 不新建第四套消息/账本/节点日志；trigger 证据只记录事件来源/路由/抑制/状态，不复制完整 transcript/金额条目。
- 不改变 S2 Fast/Slow 语义、Worker 权限/审批语义、S1 预算/预留边界、S0 会话排队契约；不提供跨进程 Thread metadata 锁或跨进程触发锁。
- 不实现 Bash 写文件的精确 self-write 归因（v1 仅 Write/Edit 工具观察者；明确记录边界）；不实现内核级 inotify 实时监听（轮询快照 diff）。
