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

- [x] 5.1 记录 `reviews/building-review.md`（逐任务验证、真实测试结果、self-review findings 与修复、遗留/未做项、`## 闭环出口` 如实标待独立审阅非 PASS）。
- [x] 5.2 同步正式规格并写 `workflow-events.jsonl` 受保护路径事件。
- [x] 5.3 归档 change 到 `openspec/changes/archive/2026-12-16-supervisor-s3-readonly-triggers/`，确认 backlog 不引用。
- [x] 5.4 用归档目录名生成 grill / grill-adversarial / building 三份 witnessloop 形态 manifest（如实 pending-independent-review）。
- [x] 5.5 推送分支并汇报 commit/改动/设计取舍/测试结果/遗留风险。
- [ ] 5.6 (post-merge) PR 合入后为 issue #354 补完成说明 comment 并关闭，确认 master 与归档状态。
