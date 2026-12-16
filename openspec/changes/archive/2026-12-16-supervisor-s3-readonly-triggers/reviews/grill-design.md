# Grill Design Review: supervisor-s3-readonly-triggers

> **审阅状态：待独立零记忆审阅（self-review only，非 PASS）**
> **自审者**：实现 worker（Orca session `orca_session_id:f5419f1d-4776-49af-9527-f4f3e33ec9e6`，task `task_6ec142a6d43b`，dispatch `ctx_b18c3df993f7`）。独立零记忆审阅由主控执行；在独立审阅完成前，本文件与三份 manifest 如实标注 `pending-independent-review`，不伪造独立审阅结论。
> **审阅对象**：`openspec/changes/supervisor-s3-readonly-triggers/`（`proposal.md`、`design.md`、`specs/`、`tasks.md`）
> **基线**：分支 `supervisor-s0-seams/2026-12-15` head `4e5aa8da`（S0/S1/S2 已完成并独立审阅 PASS）

## Confirmed Decisions

- **决策**: 新增顶层 `agent/triggers/` 只读 Trigger 框架（models/errors/paths/store/fingerprint/self_write/cron_expr/filters/bus/runtime + sources/{base,cron,fs,benchmark,ci,im}）；事件不新增 AgentLoop 注入点，统一经 `SupervisorService.send_message(source="trigger")` 进入 S2 Fast/Slow 路由与 Worker。来源：`agent/supervisor/service.py:497-612`（S2 send_message/dedupe/actor 抑制/Fast-Slow）；`agent/message.py:147-208`（source 字段与常量）；`agent/loop.py:860-885`（iteration 顶部 drainer）；issue #339 S3 与不可逆点 #3；`design.md` Decision 1/5。
- **决策**: 只读源结构性约束：`TriggerSource.read_only=True`、只提供 `poll(now)`、不接收 `SupervisorService`；`TriggerBus.register_source` 拒绝非只读与未实现源；`benchmark`/`ci`/`im` 仅保留未实现接口，配置启用即 `ConfigError`；事件 `explicit_action` 仅允许空/`dispatch`，审批/写动作在进入 service 前拒绝并写证据；不做 gate 修改/审批。来源：issue #339「只读源不可执行写操作/审批」；`design.md` Decision 1；`specs/supervisor/spec.md`。
- **决策**: cron 与 fs 源实现：cron 支持 5 字段 cron 表达式（UTC，标准库解析）或 `every_seconds` 二选一，时间桶持久化防重复、注入时钟可测；fs 首轮建基线、后续快照 diff 产生 created/modified/deleted、默认忽略 `.git/.asterwynd/__pycache__` 等、事件记录 source/path/op/指纹证据。来源：issue #339 S3 源列表；`design.md` Decision 3/4；本仓无 croniter 依赖与无 `.dev/reference-repos.txt` 事实。
- **决策**: fs self-write 抑制接在 Write/Edit 成功写盘后的 `WorkspacePolicy.record_write` 可选 observer：observer 从 `current_run_id()` 取 actor_run_id 并持久化 self-write 指纹（path+sha256+size+mtime_ns+tool+actor_run_id）；fs poll 命中时产生带 `suppressed=True, suppression_reason="self_write"` 的证据事件、不派发 Worker、更新基线并消费匹配，跨进程持久化；Write/Edit 无 observer 时零行为变化。来源：`agent/tools/builtin/write.py:57`、`edit.py:80`；`agent/workspace_policy.py`；`agent/subagent/context.py:80`；`agent/supervisor/service.py:93-106`（共享 workspace_policy）；`design.md` Decision 2/4。
- **决策**: 事件路由 filter：显式 thread_id 或规则映射（source/source_id/event_type/path_prefix → thread_id/bot_id）走 Fast Path 直投（不调 Router）；缺 thread_id/自由文本/规则冲突走 Slow Path 每请求 read_only Router；缺 bot/空文本/只读违规拒绝并记录证据；触发层 dedupe 命名空间含 `source`/`source_id`；`actor_run_id` 自激抑制与 Worker 忙 inbox / `queue_full` 复用 S2；bus pending 超限显式 `queue_full` 并保留已有队列项。来源：issue #339 S3 Fast/Slow 与 90% 验收；`design.md` Decision 5；S2 `send_message`/inbox 语义。
- **决策**: 配置新增顶层 `triggers` 段（`enabled` 默认 false 回退；`default_bot_id`/`max_pending_events`/`sources`/`rules` 严格解析）；CLI 新增 `supervisor triggers list|run-once`（懒导入、disabled 报错、`--now/--source/--wait/--timeout`），不做常驻 daemon，文档说明外部调度；状态/证据落 `<workspace>/.asterwynd/supervisor/triggers/`，复用 `append_jsonl_with_seq`，不新建第四套真相源。来源：issue #339 S3 回退开关与无 daemon 定位；`agent/file_lock.py:123`；`design.md` Decision 2/6。

## Open Questions

无

## User Confirmation

无（本 change 设计边界由主控任务书、issue #339/#354 与上列 Confirmed Decisions 明确；无额外停轮裁决项。）

## 自审说明（非独立审阅）

- 本记录是 worker 按 grilling 等价标准完成的 design 自审，**不是**独立零记忆审阅结论。
- 独立审阅由主控 zero-memory reviewer 执行；完成后需在 `reviews/grill-design.md` / `grill-adversarial.md` / `building-review.md` 与三份 manifest 中绑定真实独立审阅证据并替换 `pending-independent-review`。
