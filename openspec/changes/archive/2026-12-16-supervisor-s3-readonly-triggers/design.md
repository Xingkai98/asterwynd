# Design: Supervisor S3 — 最小只读 Trigger

## Context

基线 `4e5aa8da`（S0/S1/S2 已完成并独立审阅 PASS）。开工前核对的代码事实：

- `Message` 已有 `source`（`agent/message.py`，`MESSAGE_SOURCE_TRIGGER="trigger"` / `MESSAGE_SOURCE_INBOX="inbox"`），`to_dict` 对非默认来源持久化、`from_dict` 缺省回落 `user`；`AgentLoop` 的 `inbox_drainer` 只在 `_run` 每轮 iteration 顶部 drain 并追加 `Message(role="user", source=...)`（`agent/loop.py:860-885` 一带，上一轮 tool_call 已配对）。
- `SupervisorService.send_message`（`agent/supervisor/service.py:497-612`）已具备：`source` 传递、`(source, dedupe_key)` 持久去重、`actor_run_id` 自激抑制、thread_id / `/thread` / `@thread:` Fast Path、缺 thread_id 才每请求构造 read_only Router；`_dispatch_to_thread` 在 Worker 忙时调用 `SubAgentManager.run_subagent` → opt-in `worker_inbox_enabled` 写有界 inbox（`inbox_queued`/`queue_full`），终态 `_promote_inbox_after_run` 不丢消息。
- `WriteTool`/`EditTool` 在 `WorkspacePolicy.assert_write_allowed` 后直接 `Path.write_text`；Worker 的 `build_default_tool_registry` 复用 `SupervisorService.workspace_policy`；`agent/subagent/context.py:80` 提供 `current_run_id()`。
- `agent/file_lock.py:123` 的 `append_jsonl_with_seq` 提供文件锁 + 尾读 seq；`ThreadManager.append_user(..., source="trigger")` 会以 `speaker="trigger", kind="post"` 记录有界摘要。
- 仓内无 `.dev/reference-repos.txt` 与 `.codegraph/`；工具有 `croniter` 未引入，使用标准库实现 5 字段 cron 解析。

## Goals / Non-Goals

**Goals**

- 新增只读 Trigger 框架（bus + filter + 事件模型 + 有界 pending 队列 + 证据记录），结构性禁止读写操作/审批来源。
- 实现 2 个只读源：`cron`（5 字段表达式或 every_seconds，时间桶持久防重、错过分钟/区间补发、pending ack/release 重试）与 `fs`（轮询快照 diff 产生 created/modified/deleted 事件、单调变更序号 dedupe、扫描 OSError 保留旧快照；Write/Edit self-write 指纹抑制防自激；事件证据含 source/path/op/指纹）；预留 `benchmark`/`ci`/`im` 接口但不实现、不启用。
- 事件以 `Message(source="trigger")` 经 S2 `SupervisorService` 流转：thread/规则映射 Fast Path（不调 Router）、缺 thread_id/自由文本/规则冲突 Slow Path；`(source, dedupe_key)` 去重（命名空间含 source_id）；`actor_run_id` 自激抑制；超限排队复用 Worker inbox 与 SubAgentManager 许可证；只读源拒绝 forbidden action。
- 注入纪律沿用 S2：running Worker 期间的新事件写 inbox，下一轮 iteration 顶部 drain 为 `Message(source="inbox")`；禁止 on_event 回调注入，保持 tool_call/tool_result 配对；事件不漏不重。
- 非 daemon 入口：`TriggerRuntime.run_once`/`dispatch_event` + CLI `asterwynd supervisor triggers list|run-once`；`triggers.enabled` 默认 false 回退；文档说明运行与 cron/fs 配置。
- 独立 OpenSpec change，按仓库规范产出 proposal/design/tasks/specs/reviews（独立审阅由主控 zero-memory reviewer 执行，本阶段如实标 pending/self-review）。

**Non-Goals**

- 不做 S4 Watchdog、S5 写事件/审批队列/GitHub 写/WorkflowSpec 编译、daemon/云端/BYOM/IM/CI/benchmark 实际源、投机执行。
- 不修改 AgentLoop 注入点与 S2 Router 九工具/归属校验、S1 预算、S0 会话队列；不新建第四套消息/账本/节点日志。
- 不实现 Bash 写文件的精确 self-write 归因；不实现内核级实时文件监听；不跨进程锁定 Thread metadata 或 trigger 运行。

## Decisions

### Decision 1: 模块位置与只读源协议

新增顶层 `agent/triggers/`（与 issue #339 的 `triggers/{bus,filter,sources/{ci,benchmark,cron,fs,im}}` 对齐），`__init__.py` 保持最小导入，CLI 只在命令函数内懒导入 `agent.triggers.runtime`。`TriggerSource` 抽象基类定义 `kind`、`read_only = True`、`implemented = True`、`poll(now) -> list[TriggerEvent]` 与 `describe()`；源只持有配置、workspace 路径、`TriggerStateStore` 与 `SelfWriteRegistry`，不接收 `SupervisorService`，从结构上不能调用 `send_message`/工具/审批。`TriggerBus.register_source` 强制校验 `read_only is True`、`implemented is True`、`kind in ("cron","fs")`；违规抛 `ReadOnlySourceError` / `TriggerSourceNotImplementedError`。`benchmark`/`ci`/`im` 以 `ReservedTriggerSource` 占位导出，`poll` 抛 `TriggerSourceNotImplementedError`；配置解析允许声明但 `enabled: true` 即抛 `ConfigError`（fail-closed）。事件模型另有 `read_only=True` 与 `explicit_action` 校验：运行期只接受 `None`/`"dispatch"`，`approve`/`write`/`cancel` 等返回 `readonly_source_action_forbidden`，不进入 service，更不会更新 Thread gate 或调用审批。

### Decision 2: 事件模型、证据与状态边界

- `TriggerEvent`：`source`（cron/fs）、`source_id`、`event_type`、`dedupe_key`、`text`、`bot_id`/`thread_id`（可覆盖源配置）、`actor_run_id`、`evidence`、`event_id`（自动生成唯一）、`read_only=True`、`explicit_action`、`suppressed`/`suppression_reason`（fs self-write 用）。`to_dict` 供证据/CLI 序列化。
- `TriggerStateStore` 落 `<workspace>/.asterwynd/supervisor/triggers/`：
  - `state/<source_id>.json`：每源运行态（cron 已触发时间桶、fs 文件快照、self-write 指纹）。原子写，损坏时按未初始化处理并记 warning。
  - `evidence.jsonl`：事件证据（seq 由 `append_jsonl_with_seq` 单 allocator 分配），每条包含 `schema="trigger-evidence/v1"`、`ts`、`source/source_id/event_id/event_type/dedupe_key/canonical_dedupe_key`、`summary`（routed/queued/duplicate/suppressed/self_write_suppressed/queue_full/rejected/error）、`route`（fast/slow/dedupe/suppression/filter/bus）、`status`、`reason`、`bot_id/thread_id/run_id/actor_run_id`、`read_only_source=True`、`evidence`。
- 四真相源边界保持 S2 定义；trigger 证据只是事件来源/路由/抑制的运行证据，不复制完整 transcript、金额条目或 workflow 节点事件；Thread 日志仍存有界摘要（`speaker="trigger"`）。事件文本进入 Worker 前不拼装 transcript，只传事件 prompt/默认描述（有界）。
- `TriggerBus` 提供有界 `pending` deque（`triggers.max_pending_events` 默认 100）：collect 时逐源 poll/filter；self-write 抑制事件、filter 拒绝、只读违规、源异常均写证据并计入对应结果；队列满时对新事件显式记录 `queue_full`（`bus` 层）且保留已有 pending 项，并调用源 `release` 使该事件下轮可重试；`run_once` 按 FIFO dispatch，对可重试派发失败调用源 `release`，成功/去重/抑制等终态调用 `ack`。Worker/SubAgentManager 层的超限仍由 S2 `queue_full` 表达。

### Decision 3: Cron 源（5 字段表达式 / every_seconds，UTC；补发 + pending ack/release）

- 配置 `schedule`（标准 5 字段 `minute hour day-of-month month day-of-week`，支持 `*`、`*/n`、`a-b`、`a-b/n`、逗号列表；dow 0/7=周日；按 UTC 匹配）与 `every_seconds`（正整数）二选一，二者同时出现或都缺省、表达式非法、every_seconds 非正/int/bool 均 `ConfigError`。
- 状态 schema v2：`{version: 2, mode, last_evaluated, pending: [bucket...]}`。schedule 的 bucket 为匹配的 UTC 分钟 `YYYY-MM-DDTHH:MMZ`；every_seconds 的 bucket 为 `int(now // every_seconds)`。首次 poll 仅评估当前分钟/区间（匹配时产生事件）；之后每次 poll 会枚举 `last_evaluated` 之后到当前桶之间所有匹配分钟/区间桶并补发（catch-up；schedule 扫描最近 30 天、每轮最多 512 桶，every_seconds 最多 512 桶），避免 poll 晚于匹配分钟时丢事件。
- 同一 bucket 只产生一个事件；已产生但尚未 `ack` 的 bucket 持久化在 `pending` 中，源实例进程重启后（`_offered` 内存集合为空）会重新返回 pending 事件而非静默丢弃；同一 source 实例内已返回未 ack 的桶通过内存 `_offered` 防重复返回。`ack(event)` 从 pending 移除并落盘；`release(event)` 释放 `_offered` 使下一轮 poll 重试同桶。运行时在派发返回 `queue_full`/`router_error`/`budget_exceeded` 或非配置类 error 时调用 `release`，在成功/去重/自激抑制等终态调用 `ack`；bus 对 filter reject/suppressed 调用 `ack`，对 bus `queue_full` 调用 `release`。事件 `evidence` 含 `scheduled_for`、`caught_up` 与 schedule/every_seconds。
### Decision 4: FS 源（快照 diff + 单调变更序号 + 扫描错误保留 + self-write 抑制）

- 配置 `paths`（非空 workspace 相对路径，拒绝绝对路径、`..`、`~`、解析后越界）与可选 `ignore_patterns`（与默认忽略合并：`.git`、`.asterwynd`、`__pycache__`、`.venv`、`node_modules`、`*.pyc` 等）。源构造时校验路径在 workspace 内。
- 每次 poll 递归扫描配置路径下的普通文件（不跟随符号链接），为每个文件计算指纹 `{size, mtime_ns, sha256}`（流式 hash）；首轮无状态时仅建立基线并落盘、不产生事件（避免启动风暴）。后续 poll 与基线 diff 得到 `created`/`modified`/`deleted`，按相对路径排序保证确定性。
- 去重键与变更序号：fs 状态保存持久化单调递增 `seq`；每个检测到的独立变更（含 self-write 抑制变更）`seq += 1`，正常事件 `dedupe_key = <op>:<rel>:<digest 或 deleted>:seq<N>`，evidence 记录 `change_seq`。删除→重建→再删除、内容回退旧值都得到不同 key，不会被 S2 Thread metadata 持久去重永久吞掉。
- 扫描 OSError 语义：`_scan` 收集指纹失败的文件集合与遍历 `os.walk(onerror=...)` 失败/根 stat 失败的 watch root；poll 时对无法扫描的文件/根保留上次指纹（无上次记录则跳过），不产生 deleted/created。恢复后仅在内容真实变化时报告一次 modified；目录暂时不可读也保留旧快照而不误删。
- Self-write 抑制：`WriteTool`/`EditTool` 成功写盘后调用 `WorkspacePolicy.record_write(path, tool=...)`；`WorkspacePolicy` 提供 `add_write_observer`/`remove_write_observer`/`record_write`（observer 异常隔离，默认无 observer 零行为变化）。`SupervisorService` 构造时即调用 `self_write_registry()` 把 `SelfWriteRegistry.observe` 挂到共享 Worker `workspace_policy`（Web/CLI supervisor send 与 Worker 写路径都覆盖，不依赖 TriggerRuntime 是否构造）；`TriggerRuntime` 复用该共享 registry（无该方法的 mock/旧服务回退自建并挂载）；`SelfWriteRegistry.record`/`consume_if_match` 读写前从磁盘刷新以看到其他进程写入，仍保持原子整文件写/单写者假设。
- fs poll 遇到 created/modified 时先向 `SelfWriteRegistry.consume_if_match(rel, current_fp)` 查询：命中则**不产生待派发事件**，而是构造 `suppressed=True, suppression_reason="self_write"` 的 `TriggerEvent`（顶层 `actor_run_id` 与 evidence 均记录 actor_run_id/tool/path/op/fingerprint/change_seq），由 bus 记为 `suppressed/self_write_suppressed` 证据并更新基线；不派发 Worker、不写 Thread。未命中则产生正常事件，`event_type="fs_change"`，evidence 记录 source_id/op/path/change_seq/sha256/size/mtime_ns/watched_paths。删除按旧指纹产生事件。
- 已知边界：轮询快照对单次 poll 间「改后还原」不敏感（但多次 poll 间的内容回退会产生新变更事件）；Bash 写文件不经过 Write/Edit 观察者（v1 记录为边界）；`.asterwynd/**` 默认忽略（不触发自身证据/状态写入）。
### Decision 5: Filter 规则、Fast/Slow 与 Dedupe/抑制

- `TriggerFilter.resolve(event)`：
  1. 校验只读动作/空文本（由 runtime/bus 统一拒绝，filter 返回 reject）。
  2. bot 解析：`event.bot_id or config.default_bot_id`，为空拒绝 `missing_bot_id`。
  3. 规则匹配 `config.rules`：可匹配 `source`、`source_id`、`event_type`、`path_prefix`（任一空表示不限制，全空规则匹配所有；`id` 仅用于标识）。收集命中规则目标 `(bot_id or event.bot_id or default_bot_id, thread_id)`；若命中多规则得到多于一个不同目标（thread_id 或 bot_id 不同）→ **冲突**，返回 `route="slow", reason="rule_conflict", thread_id=None`（仍用事件/default bot；无法确定单一 bot 时拒绝 `bot_conflict`）；若目标唯一 → `route="fast"`（thread_id 非空）或 `slow`。
  4. 无规则命中：`event.thread_id` 非空 → `route="fast"`；否则 `route="slow"`（自由文本/缺 thread_id 交给 Router）。
- 事件经 `SupervisorService.send_message(bot_id, event.text, source=MESSAGE_SOURCE_TRIGGER, thread_id=decision.thread_id, dedupe_key=f"{event.source}:{event.source_id}:{event.dedupe_key}", actor_run_id=event.actor_run_id, explicit_action=None if dispatch else ...)`：
  - dedupe 由 S2 以 `trigger:<source>:<source_id>:<dedupe_key>` 持久化在 Thread metadata，`status=duplicate` 不调 Router/Worker；
  - `actor_run_id` 由 S2 匹配已派发 Worker run 返回 `status=suppressed, reason=actor_self_stimulus`；
  - thread_id Fast Path 走 `_fast_action`（Worker 空闲启动新 run，忙写有界 inbox 返回 `inbox_queued`/`queue_full`）；无 thread 走每请求 Router Slow Path；
  - Worker 首条 `Message.source="trigger"`（S2 已透传）；忙时 inbox drain 恒为 `Message(source="inbox")`，仅在下一轮 iteration 顶部出现。
- `TriggerRuntime.dispatch_event(event)` 复用同一准备/校验/过滤/证据路径（不经过源 poll），用于测试/手工注入；`run_once(now, source, wait, timeout)` = `bus.collect` → FIFO drain → dispatch → 汇总 counts/results。Runtime 对 service 返回做有界摘录写入 evidence；事件结果含 event/source/route/rule/bot/thread/run/status/reason/error/queued 等字段。

### Decision 6: 配置、回退与 CLI

- `TriggersConfig` 顶层 `triggers`：
  ```yaml
  triggers:
    enabled: false            # 默认关闭回退开关
    default_bot_id: ""
    max_pending_events: 100
    sources:
      - id: daily-check
        type: cron
        bot_id: b...
        schedule: "*/5 * * * *"   # 或 every_seconds: 60
        prompt: "检查工作区状态并汇报"
        thread_id: ""             # 可选默认 Fast Path
      - id: docs-watch
        type: fs
        bot_id: b...
        paths: ["docs"]
        ignore_patterns: []
        prompt: "文件变化 {op}: {path}（source {source}）"
    rules:
      - id: docs-thread
        source: fs
        source_id: docs-watch
        path_prefix: docs/
        thread_id: t...
  ```
- 配置解析严格：`triggers` 非映射/null/字段类型非法、source id 重复/非法/未知 type、保留源 enabled、cron 参数非法、fs paths 非法、rule thread_id 缺失等抛 `ConfigError`；缺省 `triggers` 段 → 默认 disabled 空配置。`TriggerRuntime` 在 `triggers.enabled=false` 时抛 `TriggersDisabledError`（CLI 输出含 `triggers is disabled` 并非零退出）；`SupervisorService` 仍需 `supervisor.enabled=true`。
- CLI `asterwynd supervisor triggers list`（不构造 LLM，输出 `enabled`、每个源（含未启用/保留源）的 kind/id/implemented/read_only 与规则概览）与 `triggers run-once`（构造服务与 runtime、支持 `--now`（epoch/ISO-8601 UTC）、`--source <id>`、`--wait/--no-wait`、`--timeout`、`--workspace`、`--config`；默认 wait）。`--source` 为未知/未启用/保留源时在构造 LLM 前报错并以非零退出。无 daemon；文档建议外部调度器（如 shell/systemd timer）周期性调用 `run-once`，或测试/服务内嵌调用 `TriggerRuntime.run_once`。

## Risks / Trade-offs

- **轮询而非 inotify**：显式 `run-once` 与快照 diff 无法捕捉两次 poll 之间「改后还原」，且大目录 hash 有 I/O 成本；换取无 daemon、确定性、可注入时钟与可测试。文档写明调度间隔与建议 watch 较小目录。
- **Bash 写文件不归因**：Write/Edit 之外的工具/Shell 写文件不会被 SelfWriteRegistry 记录，可能触发 fs 事件；v1 明确边界，`.asterwynd/**` 默认忽略避免自身证据自激；后续可扩展命令级观察或 fs notify。
- **Self-write 指纹匹配精度**：以 path + sha256/size/mtime_ns 匹配并消费；若外部进程在 poll 前写出与 agent 相同内容且 mtime 一致（极低概率）会被抑制；若文件被外部改回旧内容在两次 poll 间可能漏报（轮询边界）。消费匹配后同一路径后续外部变更仍会产生事件。
- **证据/状态文件写失败**：observer/证据写失败只记 warning，不阻断 Write/Edit 或事件派发；源状态损坏按未初始化处理（cron 可能重发当前桶、fs 重建基线不派发），避免崩溃循环。
- **只读源边界**：v1 允许只读源事件触发正常 Worker（Worker 仍受既有 mode/permission/审批 fail-closed 约束）；禁止源自身审批/写事件动作与 gate 修改，S5 写事件/审批队列不在本阶段。CLI `run-once` 默认 `wait=true` 沿用 S2；高并发仍受 SubAgentManager 5/20/3 与 inbox 上限约束。
- **配置向后兼容**：`triggers` 段缺省即 disabled；新增 WorkspacePolicy 观察者默认为空；既有 S0/S1/S2/benchmark 行为不变。
- **单写者假设**：trigger 源状态/self-write 注册表采用原子整文件写，未提供跨进程锁；同一 workspace 多进程并发 `run-once` 时最后写入者覆盖源状态与 self-write 表（可能重复/漏判），需在入口层串行化（S3 非目标，与 S1 单进程预扣边界一致）。

## Testing Strategy

- `tests/supervisor/test_s3_config.py`：`triggers` 默认 disabled/解析合法 cron/fs/rules/非法值拒绝/保留源启用拒绝/非法 cron/fs 路径/rule 缺 thread。
- `tests/supervisor/test_s3_sources.py`：cron 表达式解析与匹配、时间桶幂等、every_seconds；fs 首轮基线/created/modified/deleted/ignore、self-write 指纹 Record/Consume 与跨进程持久化、fs 源自写抑制事件证据、Write/Edit 工具经 WorkspacePolicy observer 记录。
- `tests/supervisor/test_s3_e2e.py`：cron 事件 Slow Path 驱动 Bot → Thread/Worker/trace/Thread 摘要/证据（`Message.source=trigger`）；fs 外部变化经规则 Fast Path 同 Thread 第二事件 Router 调用数不增 → Worker 两次/trace/摘要；self-write 抑制无新 Worker + 证据（actor_run_id）；运行中第二触发事件入 inbox 下一轮 iteration 顶部可见（含 tool_call 配对、`source=inbox`）；dedupe/actor 自激抑制/Worker inbox 与 bus 超限 `queue_full`/不漏不重；只读动作禁用/非只读源注册拒绝/保留源接口；默认 disabled 回退。
- `tests/supervisor/test_s3_cli.py`：`triggers list`（含保留源/未启用源、无需 LLM）、`triggers run-once` 在 triggers disabled 时明确报错；懒导入断言（可选子进程）。
- 回归：`tests/supervisor`、`tests/agent/test_loop.py`、`tests/agent/test_message.py`、`tests/agent/tools`、`tests/agent/subagent`、`tests/agent/test_config.py`、`tests/web_tests` 相关、`uv run pytest -q`、OpenSpec strict validate、瘦 checker 与 witnessloop check（pending 独立审阅预期红因如实记录）；benchmark smoke（gate-smoke，`--skip-p95`）与 72 任务基准可跑性说明。

## Impact Analysis

见 `proposal.md` 的 `## Impact Analysis`（同一份影响面表）。
