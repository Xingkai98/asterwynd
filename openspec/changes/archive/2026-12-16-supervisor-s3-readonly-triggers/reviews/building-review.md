# Building Review: supervisor-s3-readonly-triggers

> **审阅状态：待独立零记忆审阅（self-review only，非 PASS）**
> **自审者**：实现 worker（Orca session `orca_session_id:f5419f1d-4776-49af-9527-f4f3e33ec9e6`，task `task_6ec142a6d43b`，dispatch `ctx_b18c3df993f7`，manifest author id `worker-self-review-f5419f1d-4776-49af-9527-f4f3e33ec9e6`）。独立审阅由主控 zero-memory reviewer 执行；在独立审阅完成前，本报告与三份 manifest 如实标注 `pending-independent-review`，**不伪造独立审阅 PASS**。
> **审阅对象**：分支 `supervisor-s0-seams/2026-12-15` 上基于 head `4e5aa8da` 的 S3 实现、规格、测试与文档。

## 逐任务验证（self-review）

| 任务 | 验证证据 |
|------|----------|
| 1.1–1.5 规格与设计 | `proposal.md`（关联 issue #354 / 父路线 #339，Change Type feature，RIR `full/enabled`，Impact Analysis，Non-Goals）；`design.md`（D1–D6、风险、测试策略）；`specs/{supervisor,configuration,cli}/spec.md` delta 并同步 `openspec/specs/`；`reviews/grill-design.md` 6 条 Confirmed Decisions + Open Questions/User Confirmation 如实记录；`reviews/grill-adversarial.md` A1–A10 自审与实现核对。 |
| 2.1 配置测试 | `tests/supervisor/test_s3_config.py`：默认 disabled、合法 cron/fs/rules 解析、every_seconds、保留源声明，非法形态（null/类型/重复/保留源启用/非法 cron/非法路径/缺 thread_id 等）拒绝，共 38 passed。 |
| 2.2 源/self-write/bus 测试 | `tests/supervisor/test_s3_sources.py`：cron 解析/周日 0-7/非法表达式/时间桶幂等/重启/every_seconds；fs 基线/diff/created-modify-delete/ignore/越界 symlink；WorkspacePolicy 观察者与 Write/Edit；SelfWriteRegistry 持久化/消费/跨实例；bus 非只读/保留源/queue_full 证据/source poll 错误隔离；共 24 passed。 |
| 2.3 端到端测试 | `tests/supervisor/test_s3_e2e.py`：cron Slow Path 驱动 Bot + trace + Thread 摘要 + 证据；fs 规则映射 Fast Path 同 Thread 第二事件零 Router 调用 + trace/摘要；Write/Edit self-write 抑制（含 actor_run_id 证据、后续外部变更重触发、跨重启）；运行中触发事件入 Worker inbox、下一轮 iteration 顶部可见（第二响应依赖注入存在）、tool_call/tool_result 相邻配对、inbox 满 queue_full 保留既有项；dedupe（canonical `trigger:fs:docs-watch:...`）与 actor 自激抑制；首条 Slow Path → 同 Thread Fast Path Router 不增；只读边界（禁用动作/只读标记/保留源/缺 bot/空文本/被抑制事件上的禁用动作/gate 不变）与 disabled 回退；规则冲突 Slow Path；共 8 passed。 |
| 2.4 CLI 测试 | `tests/supervisor/test_s3_cli.py`：`triggers list` 输出只读源/保留源且不构造 LLM；`run-once` triggers disabled / supervisor disabled / 非法 `--now` 均非零报错；`import web.server` 不加载 `agent.triggers.runtime`；共 5 passed。 |
| 3.1 配置与示例 | `agent/config.py` 新增 `TriggerRuleConfig`/`TriggerSourceConfig`/`TriggersConfig` 与顶层 `triggers` 严格解析；`asterwynd.example.yaml` 增加 disabled 默认、cron/fs/rules 示例与保留源说明。 |
| 3.2 写观察接缝 | `agent/workspace_policy.py` 增加可选 `add_write_observer`/`remove_write_observer`/`record_write`（默认空、observer 异常隔离）；`WriteTool`/`EditTool` 成功后调用 `record_write`。 |
| 3.3–3.4 Trigger 模块 | 新增 `agent/triggers/`：`models.py`/`errors.py`/`paths.py`/`store.py`/`fingerprint.py`/`self_write.py`/`cron_expr.py`/`filters.py`/`bus.py`/`runtime.py` 与 `sources/{base,cron,fs,benchmark,ci,im,__init__}.py`；只读源注册/过滤/有界 pending/证据/self-write 指纹/非 daemon `run_once`/`dispatch_event`。 |
| 3.5 CLI | `agent/main.py` 增加 `supervisor triggers list|run-once`（懒导入、`--now/--source/--wait/--timeout/--workspace/--config/--provider/--model`；triggers disabled 在构造 LLM 前报错退出）。 |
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

- 新增定向：`uv run pytest -q tests/supervisor/test_s3_config.py tests/supervisor/test_s3_sources.py tests/supervisor/test_s3_e2e.py tests/supervisor/test_s3_cli.py` → **75 passed**。
- 定向回归：`uv run pytest -q tests/supervisor tests/web_tests/test_supervisor_s2_web.py tests/web_tests/test_encoding_hygiene.py tests/web_tests/test_followup_queue.py` → **144 passed**。
- 核心回归：`uv run pytest -q tests/agent/test_loop.py tests/agent/test_message.py tests/agent/test_config.py tests/agent/test_session.py tests/agent/subagent tests/agent/tools` → **1977 passed, 1 warning**。
- OpenSpec strict validate：`npx --yes @fission-ai/openspec@1.4.1 validate --all --strict` → **30 passed, 0 failed**。
- Benchmark smoke：`uv run asterwynd benchmark-gate benchmarks/tasks/gate-smoke --source-repo . --runs-dir /tmp/benchmark-gate-s3 --baseline benchmarks/baseline.json --require-baseline --skip-p95` → **PASS**（success_rate baseline=1.0000 current=1.0000 delta=+0.0000，p95 SKIPPED）。
- 72 任务基准说明：仓库读我口径 72 任务 = 34 本地 + 38 `swebench-*` Verified（`benchmarks/tasks` 实际 74 个 task.json 含 2 个 gate-smoke）；本机虽有 provider/key 环境变量，但该 72 任务真实模型基线与配对比较需要长时间/真实 API 调用与已提交的 72 任务基线（仓内仅 `benchmarks/baseline.json` 的 gate-smoke 基线），本 worker 未执行 72 任务真实模型跑分；已执行 CI 同款 gate-smoke 门禁 PASS，且本次改动不触达 benchmark runner/评分/AgentLoop 协议，WorkspacePolicy 写观察者默认空、Write/Edit 行为在无观察者时不变，全量与核心回归无新增失败。72 任务 drop ≤5pp 需主控在具备基线/预算条件下按同 tag/seed 配对补跑确认。
- 全量 pytest：`uv run pytest -q` → **4779 passed, 10 skipped, 3 failed**（457.71s）；3 个失败均为既有环境问题、与 S2 基线记录一致：`tests/agent/memory/test_persistent.py::TestFindScopeRoot::{test_returns_none_for_non_git_dir,test_malformed_git_file_falls_back_to_scan}`（本机 `/tmp/.git` 存在）与 `tests/agent/test_background.py::test_task_output_truncated`（子进程输出时序），与本次改动无关，无新增失败。
- 瘦项目规则 checker：`uv run python scripts/check_openspec_artifacts.py --base-ref origin/master --require-base` → **exit 1**，唯一红因为归档点 building review `## 闭环出口` 为「待独立审阅」非 PASS（独立审阅 pending，按仓库规则不伪造 PASS；RIR/Impact Analysis/benchmark smoke/tasks/backlog/grill 证据其余项目规则均通过）。
- witnessloop check：`witnessloop check --base origin/master --head HEAD` → **exit 0 通过**（S3 三份 manifest 如实为 `pending-independent-review` / self-review id，并已按 S2 先例刷新 S0/S1/S2 九份 manifest 的 `head_sha`/`diff_hash` 至当前内容 revision，不改其审阅结论/报告）；独立零记忆审阅仍需主控执行后替换真实 reviewer 与结论。

## 遗留 / 未做项（如实登记）

- **独立审阅未执行**：三份 manifest 为 `pending-independent-review` / self-review id，等待主控 zero-memory reviewer 复核后绑定真实 reviewer/结论；本报告与 `grill-design.md`/`grill-adversarial.md` 不伪造 PASS。
- **非目标未做**：S4 Watchdog、S5 写事件/GitHub 变更/审批队列/WorkflowSpec 编译、常驻 daemon/systemd、云端/BYOM/IM/CI/benchmark 实际源；`benchmark`/`ci`/`im` 仅保留未实现接口且启用即失败。
- **v1 边界**：fs 采用轮询快照 diff（非 inotify，两次 poll 间改后还原不可见）；self-write 归因由 Write/Edit 观察者覆盖（默认 build 模式下 Bash 高风险需审批且 Worker fail-closed，Bash 在 bypass 等配置下的写文件未精确归因；`.asterwynd/**` 默认忽略）；trigger 状态/self-write 表为原子整文件写、无跨进程锁（单写者假设，多进程并发 `run-once` 可能 last-write-wins）。
- **72 任务基准**：未跑真实模型 72 任务配对（原因见上），gate-smoke PASS，待主控按预算补充。

## 闭环出口

待独立审阅（self-review only，非 PASS；等待主控 zero-memory reviewer 复核并绑定真实证据）
