## 1. 规格与设计

- [x] 1.1 关联 issue #354（父路线 #339），完成 proposal/design，定义 S3 只读 Trigger 范围、边界、基线与 Non-Goals。
- [x] 1.2 编写 `specs/supervisor/spec.md`、`specs/configuration/spec.md`、`specs/cli/spec.md` delta（只读源/bus/filter/self-write/cron/fs/Fast-Slow/注入纪律/配置/CLI）并同步正式规格。
- [x] 1.3 完成设计自审记录 `reviews/grill-design.md`（≥3 条 Confirmed Decisions，Open Questions/User Confirmation 如实记录；独立审阅由主控 zero-memory reviewer 执行，标 pending/self-review）。
- [x] 1.4 完成设计对抗自审记录 `reviews/grill-adversarial.md`（如实标注待独立审阅）。
- [x] 1.5 维护 `## Reference Implementation Research`（full/enabled）与 `## Impact Analysis`。

## 2. 测试先行

- [x] 2.1 新增 `tests/supervisor/test_s3_config.py`：triggers 默认关闭、合法 cron/fs/rules 解析、非法值/保留源启用/非法路径拒绝。
- [x] 2.2 新增 `tests/supervisor/test_s3_sources.py`：cron 解析/匹配/时间桶幂等/every_seconds；fs 基线/diff/ignore/self-write 指纹跨进程持久化与抑制证据；Write/Edit observer。
- [x] 2.3 新增 `tests/supervisor/test_s3_e2e.py`：cron Slow Path 驱动 Bot + trace + Thread 摘要；fs 规则 Fast Path 同 Thread 第二事件 Router 不增；self-write 抑制；运行中注入下一轮可见；dedupe/actor 自激抑制/超限 queue_full；只读边界/保留源/disabled 回退。
- [x] 2.4 新增 `tests/supervisor/test_s3_cli.py`：triggers list 与 run-once disabled 报错/懒导入。

## 3. 实现

- [x] 3.1 `agent/config.py` + `asterwynd.example.yaml`：`TriggerRuleConfig`/`TriggerSourceConfig`/`TriggersConfig` 与顶层 `triggers` 严格解析、示例配置。
- [x] 3.2 `agent/workspace_policy.py` + `agent/tools/builtin/{write,edit}.py`：可选 write observer 与成功写盘后 `record_write`。
- [x] 3.3 新增 `agent/triggers/`：models/errors/paths/store/fingerprint/self_write/cron_expr/filters/bus/runtime。
- [x] 3.4 新增 `agent/triggers/sources/`：base、cron、fs、benchmark/ci/im 保留接口与构建工厂。
- [x] 3.5 `agent/main.py`：`supervisor triggers list|run-once` 子命令（懒导入、disabled 报错、--now/--source/--wait/--timeout）。
- [x] 3.6 文档：`docs/architecture.md`、`README.md`/`README_EN.md` 同步、`openspec/project.md`、正式规格同步。

## 4. 验证

- [x] 4.1 运行新增测试：`uv run pytest -q tests/supervisor/test_s3_*.py`。
- [x] 4.2 运行相关回归：`tests/supervisor`、`tests/agent/test_loop.py`、`tests/agent/test_message.py`、`tests/agent/tools`、`tests/agent/subagent`、`tests/agent/test_config.py`、相关 web tests。
- [x] 4.3 运行全量 `uv run pytest -q` 并记录真实结果。
- [x] 4.4 运行 `npx --yes @fission-ai/openspec@1.4.1 validate --all --strict`。
- [x] 4.5 运行 `uv run python scripts/check_openspec_artifacts.py --base-ref origin/master --require-base`（pending 独立审阅预期红因如实记录）。
- [x] 4.6 运行 `witnessloop check --base origin/master --head HEAD`（self-review/pending manifest 预期红因如实记录，不伪造独立审阅）。
- [x] 4.7 运行 benchmark smoke（gate-smoke，`--skip-p95`）并记录 72 任务基准可跑性说明。

## 5. 审阅与收尾

- [x] 5.1 记录 `reviews/building-review.md`（逐任务验证、真实测试结果、self-review findings 与修复、遗留/未做项）；Final 独立零记忆审阅（reviewer terminal `structworker_8c6af466-7793-44b0-b7e2-6e4ac7bda994`，dispatch `ctx_9f1acb9f050d`，task `task_299c3c1e77c9`，与实现 worker 不同）已对 head `7a4d089d78bf3faca32450fe3e22691f3168289b`（内容 `051700c533b90f70c1336a7aab1211d0c97a5fba`）判定 PASS，`## 闭环出口` 为 PASS，三份 manifest 已绑定真实独立审阅证据（`review_status=PASS`）。
- [x] 5.2 同步正式规格并写 `workflow-events.jsonl` 受保护路径事件。
- [x] 5.3 归档 change 到 `openspec/changes/archive/2026-12-16-supervisor-s3-readonly-triggers/`，确认 backlog 不引用。
- [x] 5.4 用归档目录名生成 grill / grill-adversarial / building 三份 witnessloop 形态 manifest；Final 独立审阅 PASS 后绑定真实 reviewer id（`structworker_8c6af466-7793-44b0-b7e2-6e4ac7bda994`）、实现 worker author id（`worker-self-review-f5419f1d-4776-49af-9527-f4f3e33ec9e6`）与 `review_status=PASS`、`head_sha=7a4d089d78bf3faca32450fe3e22691f3168289b`。
- [x] 5.5 推送分支并汇报 commit/改动/设计取舍/测试结果/遗留风险。
- [ ] 5.6 (post-merge) PR 合入后为 issue #354 补完成说明 comment 并关闭，确认 master 与归档状态。

## 6. S3 独立审阅 CHANGES_REQUESTED 修复（2026-12-16）

- [x] 6.1 [MEDIUM] fs dedupe 键加入持久化单调变更序号 `seq<N>`（evidence 记录 `change_seq`），保证删除→重建→再删除、内容回退旧值仍是新事件不被 S2 Thread 去重永久吞掉；补 `test_fs_dedupe_keys_unique_across_delete_recreate_and_content_revert`、`test_fs_dedupe_keys_unique_cycles_not_swallowed_by_service`。
- [x] 6.2 [MEDIUM] self-write 观察者由 `SupervisorService` 构造时挂载到共享 Worker `WorkspacePolicy`（`SelfWriteRegistry.observe` + `self_write_registry()`，独立于 TriggerRuntime 生命周期，TriggerRuntime 复用共享 registry；record/consume 前刷新磁盘），覆盖 Web/CLI supervisor send 与 Worker Write/Edit；补 `test_supervisor_worker_self_write_recorded_without_trigger_runtime`、`tests/web_tests/test_supervisor_s3_web.py::test_web_supervisor_worker_write_suppressed_by_later_fs_poll`。
- [x] 6.3 [LOW/NIT] self-write suppressed 事件顶层 `actor_run_id` 填 matched actor；fs 扫描 OSError（文件指纹失败/目录 walk 失败/root stat 失败）保留上一轮指纹不误报 deleted/created；cron 补发错过分钟/区间且 pending 桶未 ack 可跨 poll/重启重试，运行时/bus 按 ack/release 提交或重试；example 去除重复 `sources` 键并修正保留源注释；修复 remove observer 单测；CLI 未知 `--source` 非零退出；补对应测试。
- [x] 6.4 同步正式规格/design/proposal/docs/README/example 与 `workflow-events.jsonl`；重跑 S3 定向、相关回归、全量 pytest、OpenSpec strict validate、benchmark-gate、checker 与 witnessloop（保持 manifest 如实 pending，不伪造独立审阅）。

## 8. Final 独立审阅证据绑定（2026-12-16）

- [x] 8.1 Final 独立零记忆 Orca worker（terminal `structworker_8c6af466-7793-44b0-b7e2-6e4ac7bda994`，dispatch `ctx_9f1acb9f050d`，task `task_299c3c1e77c9`，与实现 worker `worker-self-review-f5419f1d-4776-49af-9527-f4f3e33ec9e6` 不同）对 head `7a4d089d78bf3faca32450fe3e22691f3168289b`（内容 `051700c533b90f70c1336a7aab1211d0c97a5fba`，基线 `4e5aa8da`）完成 Final 独立审阅并判定 **PASS**，可作 v1 收尾基线。
- [x] 8.2 三份 review 文档（`grill-design.md` / `grill-adversarial.md` / `building-review.md`）如实记录真实审阅者、审阅对象、复核范围与 PASS 结论；`building-review.md` 的 `## 闭环出口` 改为 `PASS`；三份 manifest 绑定真实 reviewer/author/`review_status=PASS`/`head_sha=7a4d089d78bf3faca32450fe3e22691f3168289b`（本次不改代码逻辑）。
- [x] 8.3 如实登记已知遗留：72 任务配对基准未跑（仅 gate-smoke）；fs 派发失败无重试为 v1 边界；确认 2 项 MEDIUM 与全部 LOW/NIT 已真实落地、无新 medium/high；审阅者实跑 S3 定向（含 Web 回归）85 passed、相关回归 2026 passed、OpenSpec strict validate 30 passed、witnessloop check 通过。
- [x] 8.4 运行 `uv run python scripts/check_openspec_artifacts.py --base-ref origin/master --require-base` 与 `witnessloop check --base origin/master --head HEAD` 均 exit 0。
