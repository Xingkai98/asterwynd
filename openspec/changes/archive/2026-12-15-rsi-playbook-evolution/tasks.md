# Tasks: RSI 自演进 Playbook

## 0. 立项、调研与设计

- [x] 0.1 关联 GitHub issue #349，记录背景、需求、OpenSpec 路径与跟踪约定
- [x] 0.2 完成业界 RSI 调研并写入 `proposal.md` 的 `## Reference Implementation Research`（research_tier: full）
- [x] 0.3 编写 `proposal.md`（Change Type / Why / What Changes / Capabilities / 验收 / Impact Analysis）
- [x] 0.4 编写 `design.md`（D1–D10 / Risks / Testing Strategy / Impact Analysis）
- [x] 0.5 编写 spec deltas（`self-improvement` 新增；`context-engineering` / `configuration` / `benchmark` 修改）
- [x] 0.6 登记 `docs/openspec-change-backlog.md`（受保护路径，写结构化事件）
- [x] 0.7 独立零记忆 subagent grill `design.md`，产出 `reviews/grill-design.md`
- [x] 0.8 独立零记忆 subagent 对抗验证设计，产出 `reviews/grill-adversarial.md` 并完成修订
- [x] 0.9 回填 `design.md` 的 `## Pre-Implementation Review` 与 Open Questions 裁决

## 1. 数据模型与护栏

- [x] 1.1 `agent/rsi/model.py`：PlaybookEntry / Playbook / Mutation / Proposal / ExperienceRecord / CandidateRecord / PlaybookConfig；content_hash、规范化与渲染
- [x] 1.2 `agent/rsi/guard.py`：MutationGuard / Curator；pinned/safety 保护、证据绑定、大小/条数/remove 上限、近重复拒绝、反奖励黑客短语扫描（否定例外）
- [x] 1.3 先写失败测试：`tests/agent/rsi/test_models.py`、`tests/agent/rsi/test_guard.py`
- [x] 1.4 实现并通过模型与护栏测试

## 2. 持久化 Store

- [x] 2.1 `agent/rsi/store.py`：项目作用域、显式 store_dir、schema 版本校验、原子写、root 初始化、candidate/experience/events/state 读写
- [x] 2.2 状态机：propose/eligible/rejected/promoted/superseded/rolled_back；promote 仅允许 eligible；rollback 默认 previous 与 `--to`
- [x] 2.3 先写失败测试：`tests/agent/rsi/test_store.py`（原子性、版本拒绝、损坏诊断、seq、promote/rollback）
- [x] 2.4 实现并通过 store 测试

## 3. 经验挖掘

- [x] 3.1 `agent/rsi/mining.py`：trace/result/run 目录遍历、failure_mode 分类、摘要与证据生成
- [x] 3.2 脱敏、bounded 截断、文件大小/递归深度上限、同 signature 去重合并、split 标记
- [x] 3.3 先写失败测试：`tests/agent/rsi/test_mining.py`（分类、脱敏、去重、split、损坏/超大文件）
- [x] 3.4 实现并通过 mining 测试

## 4. Reflector（Heuristic + LLM）

- [x] 4.1 `agent/rsi/reflector.py`：Reflector 协议、HeuristicReflector 模板映射与去重
- [x] 4.2 LLMReflector：严格 JSON 解析、证据绑定、非法输出显式 `ReflectionError`
- [x] 4.3 先写失败测试：`tests/agent/rsi/test_reflector.py`
- [x] 4.4 实现并通过 reflector 测试

## 5. 三段 Suite、Arena 与门禁

- [x] 5.1 `agent/rsi/suite.py`：suite manifest 加载与校验、task_tree_hash / suite_hash
- [x] 5.2 `agent/rsi/evaluation.py`：EvaluationResult / TaskOutcome / EvalMetrics、Arena 篡改检测、BenchmarkArena、SyntheticArena
- [x] 5.3 `agent/rsi/gate.py`：配对比较、McNemar/bootstrap、gate/sealed 判定与原因码
- [x] 5.4 先写失败测试：`tests/agent/rsi/test_gate.py`（suite 校验、哈希篡改、门禁分支、sealed 隔离、统计字段）
- [x] 5.5 实现并通过 gate 测试

## 6. 档案选择与演进引擎

- [x] 6.1 `agent/rsi/selection.py`：Pareto 前沿、child_count、确定性加权父代采样、合格父代池
- [x] 6.2 `agent/rsi/engine.py`：EvolutionEngine 循环、评估缓存、train 自动挖掘、eligible/auto-promote、事件与报告（JSON+MD）
- [x] 6.3 先写失败测试：`tests/agent/rsi/test_selection.py`、`tests/agent/rsi/test_engine.py`
- [x] 6.4 实现并通过 selection/engine 测试

## 7. 运行时上下文注入与配置

- [x] 7.1 `agent/rsi/context.py`：PlaybookSource（P2、cacheable、static、bounded）、load_active_playbook
- [x] 7.2 `AgentLoop` 可选 `playbook` 参数并注册 source；默认 None 零变化
- [x] 7.3 `agent/config.py`：RsiConfig、AsterwyndConfig.rsi、`_parse_rsi_config`；`asterwynd.example.yaml` 示例
- [x] 7.4 `agent/main.py` 与 `web/session.py`：`config.rsi.enabled` 时加载 active playbook 注入；集成 `rsi` CLI 子命令
- [x] 7.5 先写失败测试：`tests/agent/rsi/test_context.py`、`tests/agent/test_config.py` 新增用例
- [x] 7.6 实现并通过 context/config 测试

## 8. Benchmark 集成

- [x] 8.1 `BenchmarkRunner.run_all(..., task_ids=None)` 任务子集过滤（缺省全量不变）
- [x] 8.2 `AsterwyndRunner(..., playbook=None)` 透传 playbook 到内部 AgentLoop
- [x] 8.3 新增测试：`tests/benchmark/test_benchmark_runner_task_ids.py`（task_ids 过滤/空集/未知 id）、`tests/agent/rsi/test_evaluation.py`（AsterwyndRunner playbook 注入 + 脚本化 LLM + 真实 test_command 的端到端评估）
- [x] 8.4 实现并通过 benchmark 集成测试

## 9. CLI 与端到端验证

- [x] 9.1 `agent/rsi/cli.py`：`status` / `mine` / `evolve` / `list` / `show` / `promote` / `rollback`；JSON 输出与错误退出码
- [x] 9.2 `tests/agent/rsi/test_cli.py`：`mine → evolve(synthetic) → status → rollback → promote` 端到端 CLI 测试
- [x] 9.3 手工运行 CLI 端到端演示（生成 report.json / report.md）并检查报告内容
- [x] 9.4 实现并通过 CLI 测试

## 10. 文档影响

- [x] 10.1 同步 spec delta 到 `openspec/specs/`（`self-improvement` 新建、`context-engineering` / `configuration` / `benchmark` 更新；受保护路径写事件）
- [x] 10.2 更新 `README.md` 与 `README_EN.md`（同步章节、命令与事实口径）
- [x] 10.3 更新 `docs/architecture.md`、`docs/development-guide.md`
- [x] 10.4 更新 `docs/interview-bullets/resume-bullets.md`、`interview-prep.md`、`walkthrough.md`、`docs/interview-script/README.md` 与总稿（RSI 讲述点）
- [x] 10.5 关键词扫描 `docs/`、`README.md`、`AGENTS.md`、`CONTEXT.md`，只更新本次变更造成的事实变化（已扫描 `rsi`/`Playbook`/`ContextSource`/`benchmark` 相关段落并同步 README/README_EN、architecture、development-guide、interview 文档）

## 11. 独立审阅闭环与验证

- [x] 11.1 `/review-loop` 等价流程：独立零记忆 reviewer 审阅 → 修复 medium+ → 验证 → `reviews/building-review.md` 闭环出口 PASS
- [x] 11.2 `uv run pytest -q`（Windows 本地：4343 passed / 137 环境性失败——POSIX 路径/`/dev/null`/cgroup/Docker/WindowsApps `python3` stub/`:` 路径等，均为既有平台差异；RSI/配置/benchmark 定向 235 passed）
- [x] 11.3 `npx --yes @fission-ai/openspec@1.4.1 validate --all --strict`
- [x] 11.4 `uv run python scripts/check_openspec_artifacts.py --base-ref origin/master --require-base`（Project rule checks passed）
- [x] 11.5 benchmark smoke：`uv run asterwynd benchmark-gate benchmarks/tasks/gate-smoke --source-repo . --runs-dir /tmp/benchmark-gate-runs --baseline benchmarks/baseline.json --require-baseline --skip-p95`（Windows 需临时 `python3` shim 绕过 WindowsApps stub 后 PASS 1.0000；Linux CI 直接通过）
- [x] 11.6 witnessloop 证据：grill / grill-adversarial / building 报告与 manifest 生成、check 通过

## 12. 归档与 PR

- [x] 12.1 归档 change 到 `openspec/changes/archive/2026-12-15-rsi-playbook-evolution/`
- [x] 12.2 从 `docs/openspec-change-backlog.md` 移除本 change 条目
- [x] 12.3 用归档目录名重建 witnessloop manifest，`witnessloop check --base origin/master --head HEAD` 通过
- [x] 12.4 推送分支到远端并创建 PR（不合入 master）
- [ ] 12.5 (post-merge) PR 合入后为 issue #349 添加完成说明 comment 并关闭
