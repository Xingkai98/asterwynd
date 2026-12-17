## ADDED Requirements

### Requirement: 只读 Trigger 框架与源边界

系统 SHALL 提供只读 Trigger 框架（`agent/triggers/`）：统一的 `TriggerEvent` 事件模型、只读源注册与轮询（`TriggerSource`）、事件过滤/路由规划（`TriggerFilter`）、有界事件队列（`TriggerBus`）与事件证据记录。Trigger 源 SHALL 为只读：基类 `read_only=True`，源只允许 `poll(now)` 产生事件，SHALL NOT 接收 `SupervisorService`、执行工具写操作或调用审批；注册非只读源或未实现保留源 SHALL 被拒绝。事件携带 `read_only=True`，其 `explicit_action` SHALL 只允许为空或 `dispatch`；出现 `approve`/`write` 等禁用动作 SHALL 在进入 `SupervisorService` 前拒绝（`readonly_source_action_forbidden`）并记录证据，SHALL NOT 更新 Thread gate 或触发审批。系统 SHALL 预留 `benchmark`/`ci`/`im` 源接口（`ReservedTriggerSource`）但不实现、不启用；配置显式启用保留源 SHALL fail-closed 报配置错误，直接实例化/poll SHALL 抛未实现错误。Trigger 源状态与事件证据 SHALL 落 `<workspace>/.asterwynd/supervisor/triggers/`（`state/<source_id>.json` 与单 allocator `evidence.jsonl`），SHALL NOT 新建 transcript/账本/节点日志等第四套真相源；Thread 日志继续以既有 `RoomLog` 承载事件摘要。

#### Scenario: 非只读源与保留源被拒绝

- **GIVEN** 一个声明 `read_only=False` 的自定义源与保留的 `ci`/`benchmark`/`im` 源
- **WHEN** 尝试注册到 TriggerBus 或配置启用保留源
- **THEN** 非只读源注册 SHALL 抛只读边界错误
- **AND** 保留源配置 `enabled: true` SHALL 抛 `ConfigError`，直接 `poll` SHALL 抛未实现错误
- **AND** 已注册源集合只包含 `cron`/`fs` 只读实现

#### Scenario: 只读源禁用动作被拒绝且有证据

- **GIVEN** 一个 TriggerEvent 携带 `explicit_action="approve"` 或 `"write"`
- **WHEN** 经 TriggerRuntime 派发该事件
- **THEN** 派发 SHALL 返回 `readonly_source_action_forbidden`
- **AND** SHALL NOT 调用 Supervisor Router/Worker 或修改 Thread gate
- **AND** 事件证据 SHALL 记录 rejected 状态与原因

### Requirement: cron 与 fs 只读触发源

系统 SHALL 实现两个只读 Trigger 源：

1. `cron` 源 SHALL 支持 5 字段 cron 表达式（`minute hour day-of-month month day-of-week`，UTC；支持 `*`、`*/n`、范围、步长与列表；dow 0/7 为周日）或正整数 `every_seconds` 二选一；按注入时钟 `now` 计算 UTC 时间桶；同一时间桶 SHALL 只产生一次事件，未 ack 的已产生事件在下一轮 poll/重启后 SHALL 重试而非静默丢弃（`ack` 后提交、`release` 后同桶重试）；相对上次 poll 错过的匹配分钟/区间桶 SHALL 补发（catch-up，单次有界 512 桶），事件含 source_id、触发时间桶与证据。派发失败（error/router_error/queue_full/budget_exceeded）或总线未入队时 SHALL 保持该桶 pending 不提交，保证下一轮可重试。
2. `fs` 源 SHALL 监控配置的 workspace 相对路径（拒绝绝对路径、`..`、`~` 与越界路径），首轮建立文件指纹基线不派发事件；后续 poll 通过快照 diff 产生 `created`/`modified`/`deleted` 事件（按路径排序），默认忽略 `.git`/`.asterwynd`/`__pycache__`/`.venv`/`node_modules`/`*.pyc` 及配置的 ignore_patterns。事件 SHALL 记录来源/路径/操作/指纹证据；去重键 SHALL 包含持久化单调递增的变更序号（`seq<N>`），保证删除→重建→再删除及内容回退旧值仍产生不同事件（不被 S2 Thread 持久去重永久吞掉）。扫描文件/目录发生 OSError 时 SHALL 保留上次指纹并跳过该轮比较，SHALL NOT 误报 deleted/created；恢复后仅在内容确实变化时报告 modified。

fs 源 SHALL 实施 self-write 抑制：Agent 通过 Write/Edit 工具成功写出的文件变更 SHALL NOT 再次触发自身。Write/Edit 成功写盘后 SHALL 记录持久化 self-write 指纹（路径 + sha256/size/mtime_ns + tool + actor_run_id）；观察者 SHALL 由 SupervisorService 构造时挂载到 Worker 共享 WorkspacePolicy（独立于 TriggerRuntime 生命周期，Web/CLI supervisor send 与 Worker 写路径均覆盖），TriggerRuntime SHALL 复用该共享 registry。fs poll 遇到与 self-write 指纹匹配的新增/修改 SHALL 不产生待派发事件、更新基线并写入 `self_write_suppressed` 证据（含路径/操作/指纹/actor_run_id，证据顶层 `actor_run_id` 亦 SHALL 为该 actor）；匹配应跨进程重启有效，且匹配消费后同一路径后续外部变更 SHALL 仍能产生事件。self-write 观察与证据写失败 SHALL 不影响 Write/Edit 正常返回。

#### Scenario: cron 按时间桶产生事件且重复 poll 不重复

- **GIVEN** cron 源配置 `every_seconds: 60`（或匹配当前 UTC 分钟的 5 字段表达式）
- **WHEN** 在同一时间桶内多次 poll，随后进入下一时间桶再 poll
- **THEN** 同一时间桶 SHALL 最多产生一次事件
- **AND** 下一时间桶 SHALL 产生新事件
- **AND** 新进程重开同一 workspace 后同一时间桶 SHALL 仍不重复产生事件

#### Scenario: fs 快照 diff 产生变化事件

- **GIVEN** fs 源监控相对路径 `docs` 且首轮 poll 已建立基线
- **WHEN** 外部新增、修改、删除 `docs` 下文件后再次 poll
- **THEN** SHALL 分别产生 `created`/`modified`/`deleted` 事件
- **AND** 事件证据 SHALL 包含 source_id、path、op 与文件指纹
- **AND** 被忽略路径（如 `.git`/`.asterwynd`/`__pycache__`）SHALL NOT 产生事件

#### Scenario: Agent 自身写入被 self-write 抑制且留下证据

- **GIVEN** 一个由 Supervisor Worker 通过 Write 或 Edit 工具写入的被监控文件
- **WHEN** fs 源随后 poll 到该文件变更
- **THEN** fs 源 SHALL 抑制该变更，不产生待派发事件、不触发新的 Router/Worker 调用
- **AND** 事件证据 SHALL 记录 `self_write_suppressed`（含 path、op、指纹与 actor_run_id）
- **AND** 同一路径后续外部写入不同内容 SHALL 正常产生事件

#### Scenario: cron 错过分钟补发且派发失败可重试

- **GIVEN** 一个 `*/5 * * * *` cron 源在 12:04 poll 后，下一次 poll 发生在 12:06
- **WHEN** 12:06 poll
- **THEN** 系统 SHALL 补发 12:05 时间桶事件并标记 `caught_up=true`
- **AND** 若该事件派发返回 `error`/`router_error`/`queue_full`/`budget_exceeded`，该桶 SHALL 保持 pending，下一次同分钟 poll SHALL 重新返回并重试
- **AND** 派发成功/重复/抑制后 ack 提交，同一分钟再次 poll SHALL NOT 重复产生事件

#### Scenario: fs 去重序号与扫描错误不误报

- **GIVEN** fs 源监控文件并建立基线
- **WHEN** 文件经历删除→重建→再删除，或内容 v1→v2→v1 回退；并发生一次文件/目录扫描 OSError
- **THEN** 每次独立变更 SHALL 产生不同 dedupe key（含持久化单调 `seq`），不得被 Thread 持久去重吞掉
- **AND** 扫描 OSError 轮次 SHALL NOT 产生 deleted/created 事件，恢复后仍按真实变化报告一次 modified

#### Scenario: Web/supervisor send Worker 写入被后续 fs poll 抑制

- **GIVEN** 未构造 TriggerRuntime 的 SupervisorService（含 Web/CLI supervisor send）触发 Worker 通过 Write/Edit 写入被监控文件
- **WHEN** 另一进程/后续 fs 源 poll 该 workspace
- **THEN** Worker 写入指纹 SHALL 已由 SupervisorService 挂载的观察者持久化并携带 actor_run_id
- **AND** fs poll SHALL 产生 `self_write_suppressed` 证据且不派发新 Worker/Thread 事件

### Requirement: Trigger 事件流转、Fast/Slow 路由与去重抑制

Trigger 事件 SHALL 统一经 `SupervisorService.send_message(..., source="trigger")` 送达 Bot/Thread/Worker：Worker 初始任务消息 `Message.source` SHALL 为 `trigger`（不得回落 `user`），Thread 日志以 `speaker=trigger` 记录有界摘要。路由规则 SHALL 为：

- 事件显式 `thread_id` 或命中配置规则映射（按 `source`/`source_id`/`event_type`/`path_prefix` 映射到 `thread_id`/`bot_id`）SHALL 走 Fast Path 程序化直通，不调用 Supervisor Router LLM；同 Thread 后续事件 SHALL 继续走 Fast Path，Router/决策调用数不增加。
- 缺失 `thread_id` 的自由文本、无规则映射或规则映射冲突 SHALL 走 Slow Path，每题请求构造 read_only 每请求 Router；缺失 bot 或空事件文本 SHALL 拒绝并记录证据。
- `(source, dedupe_key)` 去重 SHALL 复用 S2 Thread metadata 持久去重，触发层将源类型与 source_id 纳入 dedupe 命名空间；重复事件 SHALL 返回 `status=duplicate` 且不调用 Router/Worker。
- 事件携带 `actor_run_id` 且匹配该 Bot 已派发 Worker run 时 SHALL 被抑制（`status=suppressed`, `reason=actor_self_stimulus`），不调用 LLM。
- 超限排队 SHALL 复用 S2 Worker inbox / `SubAgentManager` 许可证（max_active=5 / max_queued_runs=20 / max_depth=3 / inbox 上限）：Worker 忙时事件写 inbox 返回 `queued=true`/`inbox_queued`，满时返回 `queue_full` 并保留已有队列项；TriggerBus pending 队列超过 `max_pending_events` SHALL 显式记录 `queue_full` 证据并保留已有 pending 项。

运行中 Worker 收到后续触发事件时，注入 SHALL 只发生在 `AgentLoop._run` 下一轮 iteration 顶部（沿用 S2 `inbox_drainer`），内容为 `Message(source="inbox")`；SHALL NOT 在 `on_event` 回调注入，且不破坏 assistant tool_call 与 tool result 配对。

#### Scenario: 同 Thread 第二条触发事件不走 Router

- **GIVEN** 一个 Bot 与同一 Thread 的规则映射（或首事件建立 Thread 后第二事件指定同一 thread_id）
- **WHEN** 同一 Thread 连续派发两条触发事件
- **THEN** 两条事件 SHALL 均走 Fast Path 直投 Worker 处理
- **AND** Router LLM 调用/决策次数 SHALL 不因第二条事件增加
- **AND** Thread 记录两条 `speaker=trigger` 摘要与对应的 Worker 结果摘要

#### Scenario: 运行中注入指令在下一轮可见

- **GIVEN** 一个 Worker 正在运行（第一个 LLM 响应含 tool_call），另一个触发事件以同一 thread_id 到达
- **WHEN** Worker 结束当前迭代并开始下一轮 iteration
- **THEN** 事件 SHALL 进入 Worker inbox 并在下一轮顶部 drain 为 `Message(role="user", source="inbox")`
- **AND** 下一轮 LLM 输入 SHALL 包含该注入指令内容
- **AND** 上一轮 assistant tool_call 与 tool result 保持相邻合法配对
- **AND** 事件与 inbox 条目 SHALL 不漏不重（Thread/摘要各一次）

#### Scenario: dedupe、actor 自激抑制与超限 queue_full

- **GIVEN** 已由触发事件建立并完成的 Thread 与 Worker run，以及正在运行的 Worker
- **WHEN** 重复提交相同 `(source, source_id, dedupe_key)` 的事件、提交 `actor_run_id` 为该 Worker run 的事件、并继续向忙 Worker 提交超过 inbox 上限的事件
- **THEN** 重复事件 SHALL 返回 `duplicate`，自激事件 SHALL 返回 `suppressed/actor_self_stimulus`，两者均不调用 Router/Worker
- **AND** 忙 Worker 前若干事件 SHALL 排队为 `inbox_queued`，超过上限的事件 SHALL 返回 `queue_full` 且不丢弃既有队列项
- **AND** 所有结果与拒绝 SHALL 写入事件证据

#### Scenario: cron 与 fs 事件驱动 Bot 并走通 trace 与 Thread 摘要

- **GIVEN** 已启用 triggers、配置好的 cron 源与 fs 源、以及脚本化 Router/Worker LLM
- **WHEN** cron 到点产生事件并执行 `run-once`；随后外部修改被监控文件产生 fs 事件并执行 `run-once`
- **THEN** 两者 SHALL 驱动对应 Bot/Thread 的 Worker 运行并完成
- **AND** Thread 摘要 SHALL 包含触发事件与 Worker 结果（≤100 字摘要 + trace 链接）
- **AND** Worker trace 文件 SHALL 落盘且可回读
- **AND** 事件证据 SHALL 记录来源（cron/fs）、路由与终态

### Requirement: 非 daemon Trigger 入口与默认关闭回退

系统 SHALL 提供非 daemon 的可测试/可手动运行入口：`TriggerRuntime.run_once(now=..., source=..., wait=..., timeout=...)`（服务内嵌/测试）与 CLI `asterwynd supervisor triggers list|run-once`。系统 SHALL NOT 启动常驻 daemon 或后台轮询循环；文档 SHALL 说明如何通过手动或外部调度反复调用 `run-once`。`triggers.enabled` SHALL 默认 `false` 作为回退开关：关闭时 `TriggerRuntime` 构造 SHALL 抛禁用错误（`TriggersDisabledError`）、CLI `run-once` SHALL 输出 `triggers is disabled` 并非零退出；开启时仍要求 `supervisor.enabled=true`。`triggers.enabled=false` 时 Trigger 源、`TriggerRuntime` 与事件轮询 SHALL NOT 被构造或运行（不构造源、不轮询、不派发事件）；SupervisorService 仍可在 Worker 写路径挂载轻量 self-write 指纹观察者（只记录 Worker Write/Edit 落盘指纹、不轮询不派发，用于其他启用的 fs 源/进程抑制自身写入）。

#### Scenario: 默认关闭回退

- **GIVEN** 未配置 `triggers` 段或 `triggers.enabled: false`
- **WHEN** 构造 `TriggerRuntime` 或运行 `asterwynd supervisor triggers run-once`
- **THEN** 系统 SHALL 报告 triggers 禁用错误，不轮询源、不派发事件
- **AND** S0/S1/S2 既有功能与测试 SHALL 不受影响

#### Scenario: run-once 驱动单次轮询与事件统计

- **GIVEN** `triggers.enabled: true` 且配置了一个到点的 cron 源
- **WHEN** 调用 `TriggerRuntime.run_once(now=<due time>, wait=True)`
- **THEN** 系统 SHALL 只执行一次源 poll → filter → dispatch，不进入睡眠/循环
- **AND** 返回 SHALL 包含事件结果（source/route/status/thread_id 等）与计数（含 fast/slow/duplicate/suppressed/queue_full 等）
- **AND** 相同时间桶再次 `run-once` SHALL 不再产生新事件
