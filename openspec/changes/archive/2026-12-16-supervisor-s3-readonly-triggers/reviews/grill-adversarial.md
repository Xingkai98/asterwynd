# Grill Adversarial Review: supervisor-s3-readonly-triggers

> **审阅状态：PASS（Final 独立零记忆审阅通过）**
> **独立审阅者**：独立零记忆 Orca worker（terminal `structworker_8c6af466-7793-44b0-b7e2-6e4ac7bda994`，dispatch `ctx_9f1acb9f050d`，task `task_299c3c1e77c9`），与实现 worker（Orca session `orca_session_id:f5419f1d-4776-49af-9527-f4f3e33ec9e6`，manifest author id `worker-self-review-f5419f1d-4776-49af-9527-f4f3e33ec9e6`）不同。
> **审阅对象**：`design.md` / `specs/` / `tasks.md` 与 head `7a4d089d78bf3faca32450fe3e22691f3168289b`（内容 `051700c533b90f70c1336a7aab1211d0c97a5fba`，基线 `4e5aa8da`）；Final 独立审阅结论 **PASS**，可作 v1 收尾基线。
> **执行方式**：worker 先按对抗清单完成设计自审与后续独立审阅修复；Final 独立零记忆审阅复核通过（详见末节）。

## 自审对抗项（设计级自审，历史）

- **A1 [medium] fs self-write 抑制若只做内存态，CLI 进程重启后会自激**：Write/Edit 写盘后同一进程 poll 可抑制，但 `run-once` 每次进程退出后再 poll 时指纹丢失会再次触发。**修正**：`SelfWriteRegistry` 持久化到 `.asterwynd/supervisor/triggers/self_writes.json`（原子写、有界、匹配消费），TriggerRuntime 观察者写入、fs 源读取，跨进程仍抑制；补测试。
- **A2 [medium] 只依赖 fs 忽略列表无法阻止 Watched 目录内 worker 写文件触发自身**：默认忽略 `.asterwynd` 只保护内部状态，用户监控 `docs`/`src` 时 Worker 的 Write/Edit 仍会触发。**修正**：`WorkspacePolicy` 写观察者 + Write/Edit `record_write` + 指纹匹配抑制 + `self_write_suppressed` 证据；测试验证 Worker 写文件后 fs poll 不派发并记录 actor_run_id。
- **A3 [medium] 触发事件若新增 on_event 注入或在 Fast Path 直接改 messages 会破坏 tool_call 配对**：**修正**：沿用 S2 `AgentLoop.inbox_drainer`，第二事件在 Worker 忙时经 `SupervisorService._dispatch_to_thread → SubAgentManager.run_subagent` 入 inbox，下一轮 iteration 顶部 drain 为 `Message(source="inbox")`；测试断言 assistant tool_call/tool_result 相邻配对且注入消息在下一轮 LLM 输入可见。
- **A4 [medium] 只读源边界若仅靠约定，保留源或事件动作可能绕过**：**修正**：`TriggerSource.read_only=True` + bus 注册强制检查 + `implemented` 检查；`benchmark`/`ci`/`im` 配置启用 `ConfigError`；事件 `explicit_action` 只允许 `dispatch`/空，其他在进入 service 前拒绝并写证据；测试覆盖非只读源/保留源/禁用动作。
- **A5 [medium] 规则冲突/缺 bot 时若静默选第一个或回落 user source 会导致误路由**：**修正**：`TriggerFilter` 多规则产生不同目标 → Slow Path `rule_conflict`；缺 bot/空文本 reject；所有 service 调用固定 `source="trigger"`，初始 Worker 任务 source 断言 trigger（S2 已有 source 传播），忙时 inbox 固定 inbox（S2 语义）。
- **A6 [low] cron 重复 poll/重启重复触发或时区不确定**：**修正**：UTC + 时间桶键（分钟/interval bucket）持久化在源状态，同一桶只发一次；`schedule` 与 `every_seconds` 互斥校验；配置解析即验证表达式。
- **A7 [low] fs 首轮/大目录/隐藏文件/删除事件边界**：**修正**：首轮只建基线不派发；默认忽略 `.git/.asterwynd/__pycache__/.venv/node_modules/*.pyc` + 用户 ignore；记录 created/modified/deleted 与旧/新指纹；路径限制 workspace 相对且解析不越界；明确轮询快照与 Bash 写不归因为 v1 边界。
- **A8 [low] 事件证据若写入失败或队列满静默丢事件**：**修正**：证据/observer 写失败只 warning 不破坏工具或派发；bus pending 超限记录显式 `queue_full` 证据并保留已有队列；Worker inbox 超限沿用 S2 `queue_full` 并保留队列项；Thread 摘要仍走 240 字有界 RoomLog，证据不含完整 transcript。
- **A9 [low] 新增顶层模块/配置加载会影响懒导入或既有测试**：**修正**：`agent/triggers/__init__.py` 最小导入；CLI 命令内懒导入 `TriggerRuntime`；`agent.config` 仅在解析时轻量校验 cron（局部导入纯解析模块），不加载 `SupervisorService`；`triggers` 缺省 disabled；WorkspacePolicy 观察者默认空；S2 懒导入子进程断言保持通过。
- **A10 [low] 触发事件去重命名空间跨源冲突**：**修正**：runtime 把事件 dedupe_key 规范为 `f"{event.source}:{event.source_id}:{event.dedupe_key}"` 再传 S2 `send_message`（S2 再加 `trigger:` 前缀持久到 Thread metadata），不同源同名 key 不互相吞掉；重复事件返回 duplicate 并记录证据。

## 结论（自审批次，历史）

以上设计级自审项已在实现与测试中逐项落实并由 worker 自检，后续经独立审阅 CHANGES_REQUESTED 修复与 Final 独立零记忆审阅复核通过。

## 实现自审核对（非独立审阅）

- A1/A2 已落地：`SelfWriteRegistry` 持久化到 `<workspace>/.asterwynd/supervisor/triggers/self_writes.json`；Write/Edit 经 `WorkspacePolicy.record_write` 观察者写入，fs poll 命中后写 `self_write_suppressed` 证据且不派发；覆盖跨实例持久化（`tests/supervisor/test_s3_sources.py::test_fs_self_write_suppression_survives_process_restart`）与 Write/Edit e2e（`tests/supervisor/test_s3_e2e.py::test_fs_self_write_is_suppressed_with_evidence_and_external_retriggers`）。
- A3 已落地：运行中第二事件经 S2 Worker inbox 排队，下一轮 iteration 顶部 drain 为 `Message(source="inbox")`，tool_call/tool_result 相邻配对；测试 `test_running_worker_trigger_injection_visible_next_iteration_and_queue_limit`，第二响应依赖注入存在（生效验证）。
- A4 已落地：只读源注册/保留源/禁用动作/只读标记拒绝；测试 `test_bus_rejects_non_readonly_and_reserved_sources`、`test_trigger_readonly_boundaries_and_disabled_rollback`、`test_build_sources_rejects_reserved_when_enabled`、`test_triggers_config_rejects_invalid_values`。
- A5 已落地：规则冲突走 Slow Path（`test_trigger_rule_conflict_goes_slow_path`），缺失 bot/空文本拒绝并写证据；Worker 首条消息 `source="trigger"`、Router 输入 `source="trigger"` 在 cron/fs/slow-then-fast e2e 中断言。
- A6/A7/A8/A9/A10 已落地：cron 时间桶跨实例幂等（`test_cron_source_buckets_idempotent_and_persisted`）、fs 基线/diff/ignore/删除（`test_fs_source_baseline_diff_created_modified_deleted_and_ignores`）、bus/source 错误隔离与 queue_full 证据（`test_bus_queue_limit_preserves_existing_and_records_evidence`、`test_bus_source_poll_error_is_isolated`）、懒导入子进程断言（`test_s3_cli.py::test_web_server_does_not_import_triggers_at_module_load`）、dedupe canonical 含 `trigger:<source>:<source_id>:` 断言（`test_trigger_dedupe_and_actor_self_stimulus_suppression`）。
- 以上为 worker 自审核对记录（历史）；现已由 Final 独立零记忆审阅复核通过（reviewer `structworker_8c6af466-7793-44b0-b7e2-6e4ac7bda994`，head `7a4d089d78bf3faca32450fe3e22691f3168289b`，结论 PASS），见下节。

## Final 独立审阅（PASS）

- **审阅者**：独立零记忆 Orca worker（terminal `structworker_8c6af466-7793-44b0-b7e2-6e4ac7bda994`，dispatch `ctx_9f1acb9f050d`，task `task_299c3c1e77c9`），与实现 worker（Orca session `orca_session_id:f5419f1d-4776-49af-9527-f4f3e33ec9e6`，manifest author id `worker-self-review-f5419f1d-4776-49af-9527-f4f3e33ec9e6`）不同。
- **审阅对象**：head `7a4d089d78bf3faca32450fe3e22691f3168289b`（内容 `051700c533b90f70c1336a7aab1211d0c97a5fba`，基线 `4e5aa8da`）；结论 **PASS**，可作 v1 收尾基线。
- **复核记录**：确认此前 2 项 MEDIUM（fs 持久化 `seq<N>` dedupe、SupervisorService 构造时共享 WorkspacePolicy 挂载 self-write observer）与全部 LOW/NIT 已真实落地；审阅者实跑 S3 定向（含 Web 回归）85 passed、相关回归 2026 passed、OpenSpec strict validate 30 passed、witnessloop check 通过；无新 medium/high。
- **已知遗留（如实登记）**：72 任务配对基准未跑（仅 gate-smoke）；fs 派发失败无重试为 v1 边界。
- **证据绑定**：三份 manifest 绑定 `reviewer_run_id=structworker_8c6af466-7793-44b0-b7e2-6e4ac7bda994`、`author_run_id=worker-self-review-f5419f1d-4776-49af-9527-f4f3e33ec9e6`、`review_status=PASS`、`head_sha=7a4d089d78bf3faca32450fe3e22691f3168289b`。
