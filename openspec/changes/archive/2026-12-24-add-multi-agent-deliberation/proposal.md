# add-multi-agent-deliberation

## Why

用户在 Coding Agent 中需要可追溯、可离线回放的多模型审阅与方案权衡：哪些主张有直接证据、哪些只是推测、哪些分歧必须由人决定。issue #357 要求以通用多 Agent 讨论与结论形成框架承载 `code_review` 与 `solution_design` 两个应用，并提供 CLI、Agent 工具与 Web 三个入口；一期只做只读、零执行的离线/受限运行，不自动修改代码、评论 PR 或替代人工审批。

关联跟踪 issue：[#357](https://github.com/Xingkai98/asterwynd/issues/357)。

## Change Type

- primary: feature
- secondary: []

## What Changes

- 新增纯核心 `agent/deliberation/`：严格契约解析、稳定 ID、断言准入、证据分级与一次方向映射、议题/分组/冲突/待决/报告，`replay(bundle)` 与 `render(decisions, policy)` 不读时钟/文件/网络/模型。
- 新增 profile packs：`code_review`（离线 diff、符号/调用/引文/归属与既有受信测试/CI 导入检查器）、`solution_design`（需求/约束/接口/依赖与条件推荐，无 `prototype_run`）与仅配置的 `document_review` 解耦样例。
- 复用现有 Workflow DSL 增加 `RunBinding`、`BoundCollectHandler` 与受限运行层：逐 run LLM 路由不污染 `manager.llm`、逐路/总限额与调用预留、只读工具白名单、mode ceiling、无隐藏聚合、无模型 `finalize`、受限写点/恢复闸与读取侧隔离、`StateStoreFactory` 状态根。
- 新增 `DeliberationService` / `DeliberationSupervisor` 生命周期：非阻塞 `start/get/cancel/wait`、lease 心跳与 orphaned/incomplete 判定、批次截止（`cancelled: batch deadline`）、幂等 finalize、必要件失败返回 `persistence_error`。
- 新增三个共享同一 service 与落盘报告的产品入口：CLI `asterwynd deliberate run|show|list-profiles|replay|revoke`、主会话专属 Agent 工具 `RunDeliberation/GetDeliberation/ReadDeliberationReport/CancelDeliberation`、Web API/WS + `Deliberation` 标签页；入口默认关闭，执行授权、workspace allowlist、回环/非回环鉴权、并发与限流，不提供 approve/apply/merge 操作。
- 三个入口共用只读安全投影与三个分母（预期参与者 / 实际有效原件 / 检查覆盖）；成本页从 `CostLedger.entries()` 实际统计 `aggregation_llm_calls` 与 `workflow_id=None` 条目，审计不完整阻断 manifest 发布。

## Capabilities

### Modified Capabilities

- `multi-agent-collaboration`: 新增通用多 Agent 审议核心、绑定配方与离线回放契约。
- `cost-governance`: 新增调用前最坏预留、`CostLedger.record` 归因字段与明细查询、`accounting_incomplete` 发布阻断。
- `tool-governance`: 新增受限工具白名单、mode ceiling 与主会话独占工具注册/默认关闭。
- `subagents`: 新增 `RunBinding`、绑定 run 受限写点与读取拒绝/安全投影、spawn 桶与结构闸映射。
- `workspace-safety`: 新增部署/会话固定的 state_root/workspace/input_roots 权威、路径拒绝与状态根无符号链接写入。
- `observability`: 新增 `deliberation.event.v1` 事件、受限 trace 白名单与 manifest 发布时序。
- `cli`: 新增 `asterwynd deliberate` 子命令与稳定退出码。
- `configuration`: 新增 `deliberation.*` 部署配置与模型允许清单。
- `benchmark`: 新增离线回放 fixture 与普通任务单 Agent 的 smoke 回归约定。
- `web-ui`: 新增 Deliberation 标签页、`/api/deliberations*` 与 `/ws/deliberations/{id}`。

## Dependencies

- 复用现有 `workflow.v1` 调度器、`SubAgentManager`、`AgentLoop`、`ToolRegistry`、`WorkflowStore`、`CostLedger`、`TraceRecorder`；不引入第三方 Python 插件或新依赖。
- 设计基线为 v8 方案文档（issue #357）与实现基线 commit `81658a5b`。

## Impact Analysis

- 影响代码：
  - 新增 `agent/deliberation/`（纯核心 + `runtime/`）、`agent/deliberation_profiles/`、`agent/subagent/binding.py`、`agent/state_store.py`、`agent/redaction.py`、`web/deliberation.py`。
  - 修改 `agent/subagent/{scheduler,manager,workflow_budget}.py`、`agent/loop.py`、`agent/config.py`、`agent/cost_tracker.py`、`agent/artifact_store.py`、`agent/main.py`、`web/{server,session}.py`、`web/static/*`。
- 影响配置：`asterwynd.yaml` 新增 `deliberation.*`；默认 `tools.enabled=false`、`web.enabled=false`、模型允许清单为空。
- 影响测试：新增 `tests/deliberation/` 离线核心、profile、运行时、CLI/工具/Web 与前端契约测试；修改区域回归测试全跑。
- 影响文档：新增 `docs/deliberation.md`；同步 README / README_EN、配置示例与 OpenSpec specs。
- 兼容性：普通任务保持单 Agent、未绑定 workflow 行为零回归；旧 ledger JSONL 兼容新增可选字段；关闭入口并保留只读报告解析即可回滚。

## Reference Implementation Research

- research_tier: full
- status: enabled
- reason: 本 change 是架构级新增（通用审议核心 + 运行时隔离 + 三个产品入口 + 成本/权限治理），且按 v8 设计属于需要 grill 审视的非平凡 change；需要业界多 Agent 评审、证据核验、预算归因与只读隔离的对比依据。当前工作区未配置可读的 `.dev/reference-repos.txt`，因此以 v8 设计文档中已有的参考实现对比、仓库内现有 `patterns.py` / `RoomOrchestrator` / `supervisor` / workflow 调度实现与 issue #357 讨论为调研依据，不声称访问了外部参考仓库。
- research questions:
  - 多 Agent 审阅如何保证独立盲审、原句保留、可追溯来源与可撤销展示分组，而不是把输出合并成单一“模型投票”？
  - 证据如何分层、如何把方向映射与断言准入机械地约束在固定快照上，同时保持领域无关核心？
  - 如何复用现有 workflow DSL/调度/账本，同时保证逐 run 模型路由、零隐藏聚合、受限只读工具与全量脱敏写点？
  - CLI、Agent 工具与 Web 如何共享同一服务/落盘报告，并在默认关闭、跨 workspace、lease/orphaned 与前端展示上保持安全边界？
- findings:
  - v8 设计 §1/§2 对仓库现有 `agent/subagent/patterns.py`（producer/reviewer 循环、bidding selector）、`agent/team/orchestrator.py`（群聊记忆与顺序发言）和 `agent/supervisor/` 做了对比：它们不足以满足独立盲审、逐条证据核验与不自动修改代码的边界，需要独立的绑定配方与纯核心。
  - 业界常见做法（如独立多评审 + 证据引用 + 人工最终裁决）表明，将“意见去重/分组”与“事实核验/处置”分离、保留少数派与待决冲突比自动投票更可审计；本实现以 `DisplayGroup` 可撤销、`Conflict` 双侧保留、`Pending` 待补证对应。
  - 现有 workflow 调度器的 `LLMSummarizer` 与按 mode 缓存的默认工具 registry 会产生隐藏模型调用/权限越界风险；参考仓库验证与 v8 审计结论要求在绑定路径使用 `TruncationSummarizer`、受信 collect、逐 run `RunBinding` 与 `BoundLLMWrapper`。
  - Web/CLI 现有入口采用 FastAPI + 原生 JS 与 Typer 子命令；为保持风格一致并避免新框架，Deliberation 复用相同路由/标签页结构与共享只读投影。
- design impact:
  - 决定采用纯核心 + profile packs + 运行层 + 产品层四层结构；核心保持领域无关并由测试断言无 profile 名/运行库导入。
  - 决定新增 `RunBinding` / `BoundCollectHandler` / 受限 loop builder / 受保护原件 store 与读取侧拒绝，而非改造通用 build 会话。
  - 决定以声明式 `evidence_rules` / `recommendation_rules` 驱动 profile 决策投影，核心仅按通用条件评估并保留人工决定。
  - 决定三个入口共享 `DeliberationService`、`StateStoreFactory` 与授权投影，Web 默认关闭且非回环必须鉴权限流。
