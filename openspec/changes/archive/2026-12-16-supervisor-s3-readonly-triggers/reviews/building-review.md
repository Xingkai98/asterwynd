# Building Review: supervisor-s3-readonly-triggers

> **审阅状态：PASS（Final 独立零记忆审阅通过）**
> **独立审阅者**：独立零记忆 Orca worker（terminal `structworker_8c6af466-7793-44b0-b7e2-6e4ac7bda994`，dispatch `ctx_9f1acb9f050d`，task `task_299c3c1e77c9`），与实现 worker（Orca session `orca_session_id:f5419f1d-4776-49af-9527-f4f3e33ec9e6`，manifest author id `worker-self-review-f5419f1d-4776-49af-9527-f4f3e33ec9e6`）不同。
> **审阅对象**：分支 `supervisor-s0-seams/2026-12-15` 上 head `7a4d089d78bf3faca32450fe3e22691f3168289b`（内容 `051700c533b90f70c1336a7aab1211d0c97a5fba`，基线 `4e5aa8da`）的 S3 实现、规格、测试与文档，以及 S3 独立审阅 CHANGES_REQUESTED（2 medium + lows/nits）后的修复；Final 独立复审结论 **PASS**，可作 v1 收尾基线。
> 下文各轮自审/修复记录为设计与实现过程历史（非独立审阅结论）；现已由上述真实独立审阅复核通过，并按真实审阅者信息绑定三份 manifest（`reviewer_run_id=structworker_8c6af466-7793-44b0-b7e2-6e4ac7bda994`，`author_run_id=worker-self-review-f5419f1d-4776-49af-9527-f4f3e33ec9e6`，`review_status=PASS`）。

## 逐任务验证（self-review）

| 任务 | 验证证据 |
|------|----------|
| 1.1–1.5 规格与设计 | `proposal.md`（关联 issue #354 / 父路线 #339，Change Type feature，RIR `full/enabled`，Impact Analysis，Non-Goals）；`design.md`（D1–D6、风险、测试策略）；`specs/{supervisor,configuration,cli}/spec.md` delta 并同步 `openspec/specs/`；`reviews/grill-design.md` 6 条 Confirmed Decisions + Open Questions/User Confirmation 如实记录；`reviews/grill-adversarial.md` A1–A10 自审与实现核对。 |
| 2.1 配置测试 | `tests/supervisor/test_s3_config.py`：默认 disabled、合法 cron/fs/rules 解析、every_seconds、保留源声明，非法形态（null/类型/重复/保留源启用/非法 cron/非法路径/缺 thread_id 等）拒绝，以及 example 配置解析，共 39 passed。 |
| 2.2 源/self-write/bus 测试 | `tests/supervisor/test_s3_sources.py`：cron 解析/周日 0-7/非法表达式/时间桶幂等/重启/every_seconds；fs 基线/diff/created-modify-delete/ignore/越界 symlink；WorkspacePolicy 观察者与 Write/Edit（含 remove observer）；SelfWriteRegistry 持久化/消费/跨实例；cron 错过分钟补发与 pending ack 重试；fs 单调序号 dedupe/删除重建内容回退/扫描 OSError 不误报；bus 非只读/保留源/queue_full 证据/source poll 错误隔离；共 28 passed。 |
| 2.3 端到端测试 | `tests/supervisor/test_s3_e2e.py`：cron Slow Path 驱动 Bot + trace + Thread 摘要 + 证据；fs 规则映射 Fast Path 同 Thread 第二事件零 Router 调用 + trace/摘要；Write/Edit self-write 抑制（含 actor_run_id 证据、后续外部变更重触发、跨重启）；运行中触发事件入 Worker inbox、下一轮 iteration 顶部可见（第二响应依赖注入存在）、tool_call/tool_result 相邻配对、inbox 满 queue_full 保留既有项；dedupe（canonical `trigger:fs:docs-watch:...`）与 actor 自激抑制；首条 Slow Path → 同 Thread Fast Path Router 不增；只读边界（禁用动作/只读标记/保留源/缺 bot/空文本/被抑制事件上的禁用动作/gate 不变）与 disabled 回退；规则冲突 Slow Path；fs 删除/重建/再删除与内容回退不被 S2 去重吞掉、SupervisorService 独立挂载 self-write 观察者、cron 错过分钟+派发失败重试；共 11 passed。 |
| 2.4 CLI 测试 | `tests/supervisor/test_s3_cli.py`：`triggers list` 输出只读源/保留源且不构造 LLM；`run-once` triggers disabled / supervisor disabled / 非法 `--now` 均非零报错；`--source` 未知非零退出；`import web.server` 不加载 `agent.triggers.runtime`；共 6 passed。 |
| 3.1 配置与示例 | `agent/config.py` 新增 `TriggerRuleConfig`/`TriggerSourceConfig`/`TriggersConfig` 与顶层 `triggers` 严格解析；`asterwynd.example.yaml` 增加 disabled 默认、cron/fs/rules 示例与保留源说明。 |
| 3.2 写观察接缝 | `agent/workspace_policy.py` 增加可选 `add_write_observer`/`remove_write_observer`/`record_write`（默认空、observer 异常隔离）；`WriteTool`/`EditTool` 成功后调用 `record_write`。 |
| 3.3–3.4 Trigger 模块 | 新增 `agent/triggers/`：`models.py`/`errors.py`/`paths.py`/`store.py`/`fingerprint.py`/`self_write.py`/`cron_expr.py`/`filters.py`/`bus.py`/`runtime.py` 与 `sources/{base,cron,fs,benchmark,ci,im,__init__}.py`；只读源注册/过滤/有界 pending/证据/self-write 指纹/非 daemon `run_once`/`dispatch_event`。 |
| 3.5 CLI | `agent/main.py` 增加 `supervisor triggers list|run-once`（懒导入、`--now/--source/--wait/--timeout/--workspace/--config/--provider/--model`；triggers disabled 在构造 LLM 前报错退出）。 |
| 2.5 Web 回归 | `tests/web_tests/test_supervisor_s3_web.py`：Web `/api/supervisor/bots/{id}/messages` 触发 Worker Write 后，后续 fs poll 命中持久化 self-write 指纹产出 `self_write_suppressed`，不增 Router/Worker/Thread 事件，顶层 `actor_run_id` 正确；共 1 passed。 |
| 3.6 文档 | `docs/architecture.md` 新增 S3 只读 Trigger 小节；`docs/development-guide.md` 新增运行/配置/占位符说明；`README.md`/`README_EN.md` 同步特性 bullet；`openspec/project.md` 能力域更新。 |

## 自审 findings 与修复（非独立审阅）

1. **[medium] 被抑制事件的校验顺序可能绕过只读动作拒绝**：初版 `TriggerBus.prepare_event` 先处理 `event.suppressed`，带 `explicit_action="approve"` 的伪造 self-write 事件会走 suppressed 分支而非拒绝。已修：先校验 `read_only`/source/`source_id`/允许动作，再处理 suppressed；新增 `test_trigger_readonly_boundaries_and_disabled_rollback` 覆盖 suppressed+approve → `readonly_source_action_forbidden` 并计数 rejected。
2. **[medium] dedupe 命名空间/证据口径不一致**：初版 fs dedupe key 自带 `fs:` 前缀且 runtime 证据 `canonical_dedupe_key` 缺 `trigger:` 前缀，与 S2 Thread metadata 中真实 canonical（`trigger:<source>:<source_id>:<key>`）不一致。已修：fs dedupe key 改为 `<op>:<rel>:<digest>`，runtime 传 service `source:source_id:key` 并在证据/结果记录完整 `trigger:...` canonical；测试断言。
3. **[low] `run_once(source=...)` 会 drain 其他源的 pending**：给 `TriggerBus.drain_pending` 增加 `only_source_id` 过滤，避免单源过滤轮询时误派发其他源残留 pending。
4. **[low] fs 首轮基线可能留下陈旧 self-write 标记**：基线初始化时消耗与基线指纹匹配的 self-write 标记，避免后续外部同内容写入被陈旧标记误抑制。
5. **[low] CLI 非法 `--now` 在构造 LLM 之后才报错**：将时间戳解析前移到 `_build_supervisor_service` 之前，非法输入不构造 provider；测试覆盖。
6. **[low] 源 poll 异常/证据写失败/observer 异常隔离**：bus 隔离单源异常并写 error 证据；observer/证据/self-write 持久化失败仅 warning，不阻断 Write/Edit 或事件派发。
7. **[low] 测试有效性增强**：gated Worker 第二响应显式依赖存在 `source="inbox"` 注入，否则返回 `missing injected trigger`，证明注入生效；fs trace 内容与 cron trace 均断言 `user_message` 内容与 `completion`；canonical dedupe key 精确断言。

## 验证结果（实际执行）

- 新增定向：`uv run pytest -q tests/supervisor/test_s3_config.py tests/supervisor/test_s3_sources.py tests/supervisor/test_s3_e2e.py tests/supervisor/test_s3_cli.py` → 首轮 **75 passed**；修复后含 Web 回归 **85 passed**（见下修复后验证）。
- 定向回归：`uv run pytest -q tests/supervisor tests/web_tests/test_supervisor_s2_web.py tests/web_tests/test_encoding_hygiene.py tests/web_tests/test_followup_queue.py` → 首轮 **144 passed**；修复后 **153 passed**（见下修复后验证）。
- 核心回归：`uv run pytest -q tests/agent/test_loop.py tests/agent/test_message.py tests/agent/test_config.py tests/agent/test_session.py tests/agent/subagent tests/agent/tools` → 首轮 **1977 passed, 1 warning**；修复后由全量 pytest 覆盖。
- OpenSpec strict validate：`npx --yes @fission-ai/openspec@1.4.1 validate --all --strict` → **30 passed, 0 failed**。
- Benchmark smoke：`uv run asterwynd benchmark-gate benchmarks/tasks/gate-smoke --source-repo . --runs-dir /tmp/benchmark-gate-s3-fix --baseline benchmarks/baseline.json --require-baseline --skip-p95` → **PASS**（success_rate baseline=1.0000 current=1.0000 delta=+0.0000，p95 SKIPPED）。
- 72 任务基准说明：仓库读我口径 72 任务 = 34 本地 + 38 `swebench-*` Verified（`benchmarks/tasks` 实际 74 个 task.json 含 2 个 gate-smoke）；本机虽有 provider/key 环境变量，但该 72 任务真实模型基线与配对比较需要长时间/真实 API 调用与已提交的 72 任务基线（仓内仅 `benchmarks/baseline.json` 的 gate-smoke 基线），本 worker 未执行 72 任务真实模型跑分；已执行 CI 同款 gate-smoke 门禁 PASS，且本次改动不触达 benchmark runner/评分/AgentLoop 协议，WorkspacePolicy 写观察者默认空、Write/Edit 行为在无观察者时不变，全量与核心回归无新增失败。72 任务 drop ≤5pp 需主控在具备基线/预算条件下按同 tag/seed 配对补跑确认。
- 全量 pytest：`uv run pytest -q` → 首轮 **4779 passed, 10 skipped, 3 failed**（457.71s）；S3 审阅修复后 **4788 passed, 10 skipped, 4 failed**（487.05s）。4 个失败中 3 个为既有环境问题、与 S2 基线记录一致：`tests/agent/memory/test_persistent.py::TestFindScopeRoot::{test_returns_none_for_non_git_dir,test_malformed_git_file_falls_back_to_scan}`（本机 `/tmp/.git` 存在）与 `tests/agent/test_background.py::test_task_output_truncated`（子进程输出时序）；另 1 个 `tests/web_tests/test_transcript_view_browser.py::test_tool_rows_collapse_to_one_line_by_default` 在整套并发浏览器负载下 Playwright 等待 `.tab-pane.active .user-input` 30s 超时，单独复跑 `uv run pytest -q tests/web_tests/test_transcript_view_browser.py::test_tool_rows_collapse_to_one_line_by_default` 为 **1 passed in 5.14s**，属环境资源抖动而非本次改动引入（该测试与 supervisor/trigger 无关）。
- 瘦项目规则 checker：`uv run python scripts/check_openspec_artifacts.py --base-ref origin/master --require-base` → **exit 0 通过**（Final 独立审阅 PASS 绑定后，归档点 building review `## 闭环出口` 为 PASS，RIR/Impact Analysis/benchmark smoke/tasks/backlog/grill 证据均通过）。
- witnessloop check：`witnessloop check --base origin/master --head HEAD` → **exit 0 通过**（S3 三份 manifest 绑定真实独立审阅 `reviewer_run_id=structworker_8c6af466-7793-44b0-b7e2-6e4ac7bda994`、`author_run_id=worker-self-review-f5419f1d-4776-49af-9527-f4f3e33ec9e6`、`review_status=PASS`、`head_sha=7a4d089d78bf3faca32450fe3e22691f3168289b`；S0/S1/S2 九份 manifest 绑定保持通过）。

## S3 独立审阅 CHANGES_REQUESTED findings 修复（worker 自审记录，历史）

> 以下为首轮独立审阅（CHANGES_REQUESTED：2 medium + lows/nits）的 worker 修复与自检记录，**不是**独立审阅结论；现已由 Final 独立零记忆审阅复核通过，详见下节「Final 独立审阅（PASS）」。

| Finding | 结论 | 修复与回归证据 |
|---------|------|----------------|
| **[MEDIUM] fs dedupe 键只由 op:path:sha16/deleted 派生，删除→重建→再删除或内容回退旧值会被 S2 Thread 持久去重永久吞掉** | 已修复 | `FsTriggerSource` 在 `state/<id>.json` 持久化单调 `seq`，每次独立变更 `seq += 1`，正常事件 `dedupe_key=<op>:<rel>:<digest>:seq<N>`、evidence 记 `change_seq`（self-write 事件同样带 seq）；删除→重建→再删除、v1→v2→v1 均得到不同 key，S2 Thread metadata 不再误判 duplicate。回归：`tests/supervisor/test_s3_sources.py::test_fs_dedupe_keys_unique_across_delete_recreate_and_content_revert`、`tests/supervisor/test_s3_e2e.py::test_fs_dedupe_keys_unique_cycles_not_swallowed_by_service`（6 次独立变更 6 次 Worker 完成、无 duplicate）。 |
| **[MEDIUM] self-write observer 仅随 TriggerRuntime 生命周期挂载，Web/supervisor send 触发的 Worker Write/Edit 不记录、后续 fs poll 自激** | 已修复 | `SupervisorService.__init__` 无条件调用 `self_write_registry()`，把共享 `SelfWriteRegistry.observe` 挂到 Worker 共享 `workspace_policy`（Web/CLI supervisor send/Worker 写路径均覆盖，独立于 TriggerRuntime 是否构造）；`TriggerRuntime` 复用该共享 registry（旧/mock 服务回退自建挂载）；`SelfWriteRegistry.record`/`consume_if_match` 读写前刷新磁盘以看到跨进程写入。回归：`tests/supervisor/test_s3_e2e.py::test_supervisor_worker_self_write_recorded_without_trigger_runtime`（triggers 默认关闭也记录）、`tests/web_tests/test_supervisor_s3_web.py::test_web_supervisor_worker_write_suppressed_by_later_fs_poll`（Web 端点 Worker Write 后 fs poll 产出 `self_write_suppressed`、不增 Router/Worker/Thread 事件）。 |
| **[LOW/NIT] self-write 证据顶层 `actor_run_id` 为 null** | 已修复 | fs self-write `TriggerEvent` 顶层与 evidence 均设置 matched `actor_run_id`；e2e 断言 `suppressed_record["actor_run_id"]`、`edit_record["actor_run_id"]` 与证据文件顶层 `actor_run_id` 等于对应 Worker run_id。 |
| **[LOW/NIT] fs 扫描 OSError 误报 deleted/created** | 已修复 | `_scan` 返回指纹失败文件集与 walk/root stat 失败 watch root；poll 对错误路径/根保留上一轮指纹（无旧值跳过），不产生 deleted/created，恢复后仅按真实变化报 modified；根 stat 用 `os.stat` 区分不存在与权限错误。回归：`test_fs_scan_oserror_does_not_emit_false_deleted_or_created`（文件指纹错误 + 目录 walk 错误）。 |
| **[LOW/NIT] cron 错过分钟与先落盘后派发丢事件** | 已修复 | `CronTriggerSource` 状态 v2 `{last_evaluated, pending}`：poll 补发上次 poll 后错过的匹配分钟/区间（schedule 最近 30 天扫描窗口，单轮最多 512 桶），due 桶持久化 pending 直到 `ack`；`release` 使未派发/可重试事件下轮同桶重试；`TriggerRuntime` 按派发状态 ack/release（`queue_full`/`router_error`/`budget_exceeded`/非配置类 error retry），`TriggerBus` 对 filter reject/suppressed ack、bus `queue_full` release。回归：`test_cron_source_catches_up_missed_minutes`、`test_cron_source_pending_bucket_retried_until_ack`、`test_cron_missed_minute_and_dispatch_failure_retry`。 |
| **[LOW/NIT] example 重复 sources 键/保留源注释不符** | 已修复 | `asterwynd.example.yaml` triggers 段改为单一 `sources: []`/`rules: []`（示例在注释中），保留源注释明确“未实现，不可启用；若声明必须显式 `enabled: false`”；新增 `test_example_yaml_triggers_section_parses_once`。 |
| **[LOW/NIT] remove observer 单测空转** | 已修复 | `test_workspace_policy_write_observers_and_tools` 使用具名 `observer`，断言 `remove_write_observer(observer)` 后不再收到后续 Write 通知，并清理 broken observer。 |
| **[LOW/NIT] 未知 `--source` 退出码 0** | 已修复 | CLI `run-once` 在构造 LLM 前校验 `--source` 为配置中已启用 cron/fs 源，未知/未启用/保留源输出 `unknown trigger source` 并以非零退出；补 `test_cli_triggers_run_once_unknown_source_exits_nonzero`。 |

### 修复后验证（真实执行，持续刷新）

- S3 定向（含新增 Web 回归）：`uv run pytest -q tests/supervisor/test_s3_config.py tests/supervisor/test_s3_sources.py tests/supervisor/test_s3_e2e.py tests/supervisor/test_s3_cli.py tests/web_tests/test_supervisor_s3_web.py` → **85 passed**。
- 定向回归：`uv run pytest -q tests/supervisor tests/web_tests/test_supervisor_s2_web.py tests/web_tests/test_encoding_hygiene.py tests/web_tests/test_followup_queue.py` → **153 passed**。
- OpenSpec strict validate：`npx --yes @fission-ai/openspec@1.4.1 validate --all --strict` → **30 passed, 0 failed**。
- Benchmark smoke：`uv run asterwynd benchmark-gate benchmarks/tasks/gate-smoke --source-repo . --runs-dir /tmp/benchmark-gate-s3-fix --baseline benchmarks/baseline.json --require-baseline --skip-p95` → **PASS**（success_rate 1.0000, p95 SKIPPED）。
- 全量 pytest：`uv run pytest -q` → **4788 passed, 10 skipped, 4 failed**（487.05s；3 既有环境失败 + 1 浏览器单测整套负载下 30s 超时，单独复跑通过，见上）。
- 瘦项目规则 checker：`uv run python scripts/check_openspec_artifacts.py --base-ref origin/master --require-base` → **exit 0 通过**（Final 独立审阅 PASS 绑定后；其余规则均通过）。
- witnessloop check：`witnessloop check --base origin/master --head HEAD` → **exit 0 通过**（S3 三份 manifest 绑定真实独立审阅 `reviewer_run_id=structworker_8c6af466-7793-44b0-b7e2-6e4ac7bda994`、`author_run_id=worker-self-review-f5419f1d-4776-49af-9527-f4f3e33ec9e6`、`review_status=PASS`、`head_sha=7a4d089d78bf3faca32450fe3e22691f3168289b`；S0/S1/S2 既有绑定保持通过）。

## Final 独立审阅（PASS）

- **审阅者**：独立零记忆 Orca worker（terminal `structworker_8c6af466-7793-44b0-b7e2-6e4ac7bda994`，dispatch `ctx_9f1acb9f050d`，task `task_299c3c1e77c9`），与实现 worker（Orca session `orca_session_id:f5419f1d-4776-49af-9527-f4f3e33ec9e6`，manifest author id `worker-self-review-f5419f1d-4776-49af-9527-f4f3e33ec9e6`）不同。
- **审阅对象**：head `7a4d089d78bf3faca32450fe3e22691f3168289b`（内容 `051700c533b90f70c1336a7aab1211d0c97a5fba`，基线 `4e5aa8da`）；Final 独立复审结论 **PASS**，可作 v1 收尾基线。
- **复核记录**：2 项 MEDIUM（fs 持久化 `seq<N>` dedupe、SupervisorService 构造时共享 WorkspacePolicy 挂载 self-write observer）与全部 LOW/NIT 均已确认真实落地；审阅者实跑 S3 定向（含 Web 回归）85 passed、相关回归 2026 passed、OpenSpec strict validate 30 passed、witnessloop check 通过；无新 medium/high。
- **已知遗留（如实登记，转后续 follow-up/边界说明）**：
  1. 72 任务配对基准未跑（仅 gate-smoke 回归门禁通过）。
  2. fs 派发失败无重试为 v1 边界（cron 已支持 pending ack/release 重试；fs 轮询源失败事件不自动重试）。
- **证据绑定**：三份 witnessloop manifest 绑定 `reviewer_run_id=structworker_8c6af466-7793-44b0-b7e2-6e4ac7bda994`、`author_run_id=worker-self-review-f5419f1d-4776-49af-9527-f4f3e33ec9e6`、`review_status=PASS`、`head_sha=7a4d089d78bf3faca32450fe3e22691f3168289b`，`building-review.md` 的 `## 闭环出口` 为 `PASS`。

## 遗留 / 未做项（如实登记）

- **Final 独立零记忆审阅已完成并 PASS**：reviewer `structworker_8c6af466-7793-44b0-b7e2-6e4ac7bda994`（dispatch `ctx_9f1acb9f050d`，task `task_299c3c1e77c9`，与实现 worker 不同）对 head `7a4d089d78bf3faca32450fe3e22691f3168289b`（内容 `051700c533b90f70c1336a7aab1211d0c97a5fba`，基线 `4e5aa8da`）判定 PASS，可作 v1 收尾基线；三份 manifest 已绑定真实审阅证据（`review_status=PASS`）。已知遗留：72 任务配对基准未跑（仅 gate-smoke）；fs 派发失败无重试为 v1 边界。
- **非目标未做**：S4 Watchdog、S5 写事件/GitHub 变更/审批队列/WorkflowSpec 编译、常驻 daemon/systemd、云端/BYOM/IM/CI/benchmark 实际源；`benchmark`/`ci`/`im` 仅保留未实现接口且启用即失败。
- **v1 边界**：fs 采用轮询快照 diff（非 inotify，两次 poll 间改后还原不可见）；self-write 归因由 Write/Edit 观察者覆盖（默认 build 模式下 Bash 高风险需审批且 Worker fail-closed，Bash 在 bypass 等配置下的写文件未精确归因；`.asterwynd/**` 默认忽略）；trigger 状态/self-write 表为原子整文件写、无跨进程锁（单写者假设，多进程并发 `run-once` 可能 last-write-wins）。
- **72 任务基准**：未跑真实模型 72 任务配对（原因见上），gate-smoke PASS，待主控按预算补充。

## 闭环出口

PASS

Final 独立零记忆审阅（reviewer terminal `structworker_8c6af466-7793-44b0-b7e2-6e4ac7bda994`，dispatch `ctx_9f1acb9f050d`，task `task_299c3c1e77c9`）对 head `7a4d089d78bf3faca32450fe3e22691f3168289b`（内容 `051700c533b90f70c1336a7aab1211d0c97a5fba`，基线 `4e5aa8da`）判定 PASS，可作 v1 收尾基线；三份 manifest 已绑定真实审阅证据（review_status=PASS）。已知遗留：72 任务配对基准未跑（仅 gate-smoke）；fs 派发失败无重试为 v1 边界。
