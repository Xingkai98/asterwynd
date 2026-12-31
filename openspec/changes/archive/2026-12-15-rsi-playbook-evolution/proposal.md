# Proposal: RSI 自演进 Playbook — 经验挖掘、Pareto 档案、三段评估门禁与可回滚 Promote

关联跟踪 issue：[#349](https://github.com/Xingkai98/asterwynd/issues/349)

## Change Type

- primary: feature
- secondary:
  - agent-runtime
  - benchmark
  - context
  - cli

## Why

Asterwynd 已经具备 AgentLoop、工具调用、上下文分层注入、Skill、长期记忆、TraceRecorder 和 benchmark/统计比较闭环，但这些能力目前都是「人改代码 → 跑评测」的外循环。系统还不能从自己的失败轨迹中提炼经验、形成候选改进、在隔离评测中验证改进，并在失败时安全回滚。也就是说，它缺少 RSI（Recursive Self-Improvement，递归自改进）中最可落地的一环：**经验驱动的自演进（experience-driven self-evolution）**。

2025–2026 年业界 RSI 实践已经收敛出几个关键共识：

1. **改进对象应是可审计、有边界的脚手架（scaffold/context），而不是无约束地改源码或权重**：ACE（arXiv:2510.04618）把上下文当作可增量演进的 bullet playbook，用 Generator / Reflector / Curator 三角色 + ADD/UPDATE/REMOVE delta 防止 brevity bias 与 context collapse；GEPA（arXiv:2507.19457）从执行轨迹自然语言反思，用 Pareto frontier 保留多样候选。
2. **开放探索优于贪心爬山**：DGM（Darwin Gödel Machine，arXiv:2505.22954）维护 agent 变体档案和谱系，按表现与子代数量反向加权采样父代；消融显示去掉档案或贪心选择会显著掉分。
3. **门禁与 evaluator 的独立性是 RSI 可信度的瓶颈**：RSIHub（arXiv:2610.32253）将数据划分为 train/gate/sealed 三段以隔离反馈、筛选和最终泛化；A-Evolve 使用 holdout 回归门禁和 git 回滚；2026 年的批评（如 arXiv:2609.34924）指出没有独立、写保护的 holdout 评估和评估标准快照的 self-improvement 容易沦为 self-regulation theater；自进化安全综述（arXiv:2507.21046）要求沙箱、不可变审计轨迹、版本化安全状态、可测试回滚和人工监督。

Asterwynd 的现状缺口：

- 没有从 trace/benchmark 结果挖掘结构化失败经验的模块；
- 没有候选改进的版本档案、谱系、Pareto 选择与去重；
- benchmark 只有固定回归门禁，没有候选 vs 基线的配对统计比较和三段 holdout 流程；
- 没有可回滚的「已激活行为上下文」存储与运行时注入；
- 没有危险自改动的防篡改 / 审批 / 审计护栏。

本 change 把这些能力落成一个**有边界的 RSI Playbook 自演进子系统**：不修改模型权重、不自主修改核心源码，只演进一个结构化、有大小上限、带证据引用和 pinned 安全条目的 Playbook 数据工件；所有提升必须经过 train（反馈）/ gate（筛选）/ sealed（最终泛化）三段评测和零回归门禁；默认人工审批 promotion，支持原子回滚与 append-only 审计。

## What Changes

1. **新增 `agent/rsi/` 子系统**（公开 API 英文，文档中文）：
   - `model.py`：`Playbook` / `PlaybookEntry` / `Mutation` / `Proposal` / `ExperienceRecord` / `CandidateRecord` / `EvaluationResult` 等纯数据模型；规范化文本、内容哈希、渲染有界 Playbook；pinned 安全条目。
   - `guard.py`：`MutationGuard` / Curator 确定性应用 ADD/UPDATE/REMOVE；证据引用必填且必须指向当前提供的 train 经验；禁止修改 pinned 条目与 `safety` section；大小/条数上限；规范化去重与 Jaccard 近重复拒绝；防奖励黑客短语扫描（带否定词例外，作为纵深防御而非唯一边界）。
   - `store.py`：项目级持久化（复用 `_find_scope_root` + `_compute_project_hash` 的仓库作用域，默认 `~/.asterwynd/projects/<hash>/rsi/`，支持显式 `store_dir`）；schema 版本校验；原子写；`state.json` 活动指针 + previous；`candidates/<id>.json` 完整快照；`experiences.jsonl`；append-only `events.jsonl`；`runs/<run_id>/report.{json,md}`。
   - `mining.py`：从 benchmark `tasks/*/result.json` 与 `trace.json`（兼容单文件/目录/run 目录）挖掘 `ExperienceRecord`；失败分类；证据有界截断与常见密钥脱敏；按 `(split, failure_mode, subject)` 去重并累计 occurrences；只给反射阶段 train 经验。
   - `reflector.py`：`Reflector` 协议；`HeuristicReflector`（离线确定性，失败模式映射到 guidance 模板）；`LLMReflector`（复用现有 `LLM` Protocol，要求严格 JSON delta 输出，非法输出显式拒绝，不静默降级）；证据绑定校验。
   - `suite.py`：三段 suite manifest（`schema_version` / `tasks_dir` / `train` / `gate` / `sealed`）；非空、严格不相交、task id 存在性与 `task.json id == 目录名` 校验；基于选中任务目录全部普通文件字节按 POSIX 相对路径计算 task-tree snapshot hash 与 canonical `suite_hash`（不跟随符号链接）。
   - `evaluation.py`：`EvaluationResult` / `TaskOutcome` / `EvalMetrics`；`Arena` 在执行前后重算任务树哈希，发现篡改抛 `EvaluatorTamperError` 并中止演进；`BenchmarkArena` 每次评估新建 `BenchmarkRunner` 与 runner/LLM 并传唯一 run_id；`SyntheticArena` 是明确标注的离线 wiring smoke（不是质量证据）。
   - `gate.py`：配对逐任务比较（improvements / regressions / tie）、McNemar 精确检验（复用 `benchmarks.statistics.mcnemar_exact`）、bootstrap CI（复用 `bootstrap_ci`）；gate 阶段要求零回归 + 严格成功率提升（可选显著性要求）；sealed 阶段要求零回归且不劣化；输出结构化 `GateVerdict` 与原因码。
   - `selection.py`：档案 Pareto 前沿（最大化 train 成功率，最小化成本、p95 延迟、Playbook 体积）；DGM 式子代数量反向加权 + 成功率加权的确定性父代采样。
   - `engine.py`：`EvolutionEngine` 端到端循环：确保 root baseline、训练评估与自动 trace 挖掘（仅 train）、反射提案、Curator 应用、train 评估、gate 评估、sealed 评估（仅 gate 通过者）、eligible/auto-promote、候选/事件落盘、JSON+Markdown 报告；支持 `max_generations` 与确定性 seed；异常路径不改 active。
   - `context.py`：`PlaybookSource`（P2、cacheable、static，按大小上限渲染）注入 AgentLoop；`load_active_playbook(workspace_root)` 供入口按配置加载。
   - `cli.py`：`asterwynd rsi status|mine|evolve|list|show|promote|rollback`。
2. **运行时与评估注入**：
   - `AgentLoop` 新增可选 `playbook: Playbook | None` 构造参数；存在时注册 `PlaybookSource`；未传入时行为逐字节不变。
   - `AsterwyndRunner` 新增可选 `playbook` / `playbook_max_chars` 构造参数并传给内部 `AgentLoop`，使 benchmark 评估可比较不同 Playbook（`template`/`dynamic-replay` 不经过根 AgentLoop，Playbook 对其无效）。
   - `build_agent` / `build_agent_async` / Web session 创建 AgentLoop 时，若 `config.rsi.enabled` 为真则加载项目活动 Playbook；默认 `enabled: false`，零默认行为变化。
3. **benchmark runner 选择性子集执行**：`BenchmarkRunner.run_all` 新增可选 `task_ids` 参数，只运行指定 task id 子集（供三段评估按 split 运行）；缺省行为不变。
4. **配置**：新增 `rsi` 配置段与 `RsiConfig`（`enabled`、`store_dir`、`max_entries`、`max_entry_chars`、`max_total_chars`、`default_generations`、`gate_require_significance`），解析与校验接入 `load_config`；`asterwynd.example.yaml` 增加示例。
5. **文档**：更新 `README.md` + `README_EN.md`、`docs/architecture.md`、`docs/development-guide.md`、`docs/interview-bullets/*`、`docs/interview-script/` 讲稿入口，补充 RSI 设计、命令、证据与面试叙事。

## Capabilities

### New Capabilities

- `self-improvement`：RSI Playbook 自演进能力域——经验挖掘、证据约束的增量变异、档案与谱系、Pareto 父代选择、三段隔离评估与任务树快照哈希、统计门禁、promotion/rollback 审计状态、CLI 命令面与安全护栏。

### Modified Capabilities

- `context-engineering`：ADDED「Active evolved playbook injection」要求——仅当配置开启或显式传入时，将活动 Playbook 以 P2 稳定、可缓存、大小有界（safety 置顶永不截断）的 system context 注入，注册位置保持在 MemoryIndex 之后、WorkflowAssetIndex/Todo 之前；不污染对话历史，不进入子 agent，不改变默认关闭行为。
- `configuration`：ADDED `rsi` 配置段解析（含 `enabled` 严格 bool、可选 `store_dir`、大小上下限）、默认值与非法值 fail-fast 校验要求。
- `benchmark`：ADDED「选择性 task id 子集执行」要求——`BenchmarkRunner.run_all(task_ids=...)` 仅执行指定任务、未知 task id 显式报错、空集合法，并保持缺省全量语义不变；`AsterwyndRunner(playbook=...)` 显式注入并注明 template/dynamic-replay 模式无效。

## 验收标准

| # | 验收项 | 证据 |
|---|---|---|
| A1 | Playbook 变异只允许有界数据面变更；pinned/safety 不可改；证据引用必须存在；重复/近重复/超限/篡改指引被拒绝 | `tests/agent/rsi/test_models.py`、`test_guard.py` |
| A2 | store 原子写、schema 版本拒绝、损坏候选诊断、事件 seq 单调、promote/rollback 状态机正确 | `tests/agent/rsi/test_store.py` |
| A3 | trace/result 挖掘失败模式、脱敏、去重合并、split 标记正确 | `tests/agent/rsi/test_mining.py` |
| A4 | Heuristic/LLM reflector：严格 JSON、证据绑定、非法输出显式拒绝 | `tests/agent/rsi/test_reflector.py` |
| A5 | 三段 suite 校验、任务树快照哈希 pre/post 篡改检测、结果完整性/invalid outcomes、缓存指纹隔离、gate/sealed 判定（零回归、提升、显著性、sealed 失败不 promote、gate 失败不跑 sealed） | `tests/agent/rsi/test_gate.py` |
| A6 | 端到端引擎：root → proposal → train/gate/sealed → eligible/auto-promote → report；Pareto 父代选择、谱系、重复候选跳过、active 仅在通过后变化 | `tests/agent/rsi/test_engine.py` |
| A7 | Benchmark 集成：`BenchmarkRunner.run_all(task_ids=...)` 过滤正确；`AsterwyndRunner` 注入 Playbook 后，脚本化 LLM 依 Playbook 改变行为并影响真实任务评分 | `tests/agent/rsi/test_evaluation.py`、`tests/benchmark/test_benchmark_runner_task_ids.py`（新增用例） |
| A8 | 运行时注入：`PlaybookSource` P2/cacheable/大小有界；`AgentLoop(playbook=...)` 注入 system context；`config.rsi.enabled=false` 默认零变化；enabled 时加载 active playbook | `tests/agent/rsi/test_context.py`、`tests/agent/test_config.py`（新增用例） |
| A9 | CLI 端到端：`rsi mine → evolve → status/promote/rollback` 在确定性 synthetic wiring smoke 上跑通并产出报告 | `tests/agent/rsi/test_cli.py` |
| A10 | 项目级校验：`uv run pytest -q`、OpenSpec strict validate、瘦项目规则 checker、benchmark smoke 全绿 | PR 描述与 `reviews/building-review.md` |

## Reference Implementation Research

- status: enabled
- research_tier: full
- reason: 架构级新能力域（新增子系统 + AgentLoop/Context/CLI/Benchmark 接线 + 安全门禁），且走 grill 的非平凡 change；命中 `full` 判据「架构级改造；引入新框架/新协议；对标业界产品；走 grill 的非平凡 change」。
- research questions:
  - **RQ1**：2025–2026 年 RSI / 自进化 agent 的最新实践中，改进对象、反馈来源、候选组织和选择策略分别是什么？
  - **RQ2**：如何避免自改进系统的奖励黑客、评测污染、context collapse 与不可回滚风险？
  - **RQ3**：哪些机制可以在不依赖昂贵训练、不修改模型权重的前提下，落到 Asterwynd 现有 AgentLoop / Skill / Context / Benchmark 架构中？
  - **RQ4**：本仓是否已有可复用的 trace、benchmark 统计、持久化和上下文注入设施，哪些需要新建、哪些必须保持默认零回归？
- findings:
  1. **Darwin Gödel Machine（DGM，Zhang/Hu/Lu/Lange/Clune，ICLR 2026，arXiv:2505.22954，https://arxiv.org/abs/2505.22954）**：agent 迭代自改代码，维护不断增长的变体**档案树**；父代按表现采样且与子代数量反向加权，避免贪心爬山；SWE-bench Verified 20.0% → 50.0%、Polyglot 14.2% → 30.7%，消融显示无档案/greedy 明显退化；实验在沙箱和人工监督下进行。→ 采用其**档案 + 谱系 + 反向子代加权父代采样**，但不做无边界源码自改。
  2. **ACE（Agentic Context Engineering，Zhang 等，ICLR 2026，arXiv:2510.04618，https://ar5iv.labs.arxiv.org/html/2510.04618）**：把 context 视为 evolving playbook，Generator 执行、Reflector 从轨迹提炼经验、Curator 生成结构化增量 delta（ADD/UPDATE/REMOVE）并确定性合并；强调防止 brevity bias 与 context collapse；报告 AppWorld +10.6%、finance +8.6%，延迟/token 成本显著下降。→ 采用**结构化 bullet Playbook + 增量 delta + 确定性 Curator + 大小上限/去重**；本仓不引入不可验证的 helpful/harmful 计数，改为**evidence_ids 证据引用**。
  3. **GEPA（Reflective Prompt Evolution，Agrawal 等，ICLR 2026 Oral，arXiv:2507.19457，https://arxiv.org/abs/2507.19457）**：从执行轨迹自然语言反思并做定向变异；按训练实例维护 **Pareto frontier**，保留在至少一个实例上最优的候选并随机采样，避免 greedy/beam 局部最优；报告比 GRPO 平均高 6pp、最多 19pp，rollout 少至 1/35。→ 采用**轨迹反馈驱动反射 + Pareto 前沿候选选择**，并额外加入体积目标以抑制 prompt 膨胀。
  4. **AlphaEvolve（DeepMind 2025，https://deepmind.google/blog/alphaevolve-a-gemini-powered-coding-agent-for-designing-advanced-algorithms/）**：程序数据库 + prompt sampler + LLM ensemble 生成 diff + 自动 evaluator，按评分回填数据库；验证了「数据库+自动评估+迭代变异」的通用性，同时暴露高算力与评估预算披露问题。→ 采用其**候选数据库 + 自动评估器**形态，但显式记录预算上限、评估切分与统计量。
  5. **RSIHub（arXiv:2610.32253）与 A-Evolve（PyPI 0.1.0）**：RSIHub 提出 Train / Gate / Sealed 三段数据划分，分别用于反馈、候选筛选与最终泛化，并诚实报告 2–3pp 差异可能在任务噪声内；A-Evolve 将可演进状态放文件系统，Gate 在 holdout 上验证、回归即回滚。→ 采用**严格不相交三段划分**、**gate 筛选后才允许 sealed 评估**、**门禁失败不改 active**，并在报告中如实展示样本数与显著性。
  6. **自进化安全综述（arXiv:2507.21046，https://arxiv.org/abs/2507.21046）与 2026 批评（arXiv:2609.34924，https://browse-export.arxiv.org/abs/2609.34924；CACM "Is Recursive Self-Improvement Really Here?"）**：安全清单要求沙箱资源限制、不可变审计轨迹、版本化安全状态与经测试的回滚、目标护栏；批评指出没有独立写保护的 holdout 评测和评估标准前后快照的自改进是 "self-regulation theater"，且 evaluator 本身是瓶颈。→ 采用**任务树内容哈希前后校验**、**append-only events**、**state.previous + rollback 测试**、**默认人工审批 promote**、**pinned safety 条目不可变**、**Playbook-only 变更面**，并记录评估切分与哈希。
  7. **本仓可复用设施（代码实测）**：`agent/memory/persistent.py` 已有仓库级 scope 解析（`_find_scope_root` / `_compute_project_hash`）可复用；`agent/trace_recorder.py` 已有 `TraceRecorder.to_dict()` 与 `iter_failure_steps` 失败投影；`benchmarks/statistics.py` 已有 `mcnemar_exact`、`bootstrap_ci`、`paired_comparison`；`benchmarks/report.py` 有 `PASS_STATUSES`、`collect_run_results`；`benchmarks/runner.py` 有 worktree 隔离与 `run_all`；`agent/context/protocol.py` + `sources.py` 有 P0–P5 分层注入与 `cacheable` 契约；`agent/llm.py` 有统一 `LLM` Protocol。缺口是 `BenchmarkRunner.run_all` 不能按 task id 子集执行（本 change 补 `task_ids`），以及无经验/档案/门禁/可回滚 Playbook 子系统（本 change 新建）。本地参考仓库配置 `.dev/reference-repos.txt` 不存在，因此以公开论文/项目文档 + 本仓代码实读为依据；无外部参考仓库依赖。
- design impact: 直接决定 design 的 D1（只改 Playbook 数据面）、D2（内容哈希/持久化与原子回滚）、D3（trace 挖掘与脱敏）、D4（证据绑定 reflector + 确定性 curator）、D5（档案 + Pareto + 反向子代加权）、D6（三段 split + 任务树快照哈希 pre/post 校验 + evaluator 元数据 + gate/sealed 两级门禁 + 统计检验）、D7（默认人工 promote + 可测试 rollback + 运行时上下文注入）、D8（反奖励黑客纵深防御）与 D9（CLI/报告）。

## Impact Analysis

- **能力域**: 新增 `self-improvement`；修改 `context-engineering`、`configuration`、`benchmark`。
- **代码**:
  - 新增 `agent/rsi/`（`model.py`、`guard.py`、`store.py`、`mining.py`、`reflector.py`、`suite.py`、`evaluation.py`、`gate.py`、`selection.py`、`engine.py`、`context.py`、`cli.py`、`__init__.py`）。
  - 修改 `agent/loop.py`：`AgentLoop.__init__` 新增可选 `playbook` 参数并注册 `PlaybookSource`（默认 `None` 零行为变化）。
  - 修改 `agent/context/sources.py` 或由 `agent/rsi/context.py` 提供源并在 loop 导入（避免循环依赖：`agent/rsi/context.py` 只依赖 `agent.context.protocol`；loop 延迟/直接导入）。
  - 修改 `agent/config.py`：新增 `RsiConfig`、`AsterwyndConfig.rsi`、`_parse_rsi_config` 及默认值。
  - 修改 `agent/main.py`：挂载 `rsi` Typer 子命令；`_build_agent_core` 按 `config.rsi.enabled` 加载 active playbook 注入 AgentLoop。
  - 修改 `web/session.py`：session AgentLoop 创建按 `config.rsi.enabled` 注入 active playbook。
  - 修改 `benchmarks/runner.py`：`BenchmarkRunner.run_all(..., task_ids: set[str] | None = None)` 过滤任务。
  - 修改 `benchmarks/agent_runner.py`：`AsterwyndRunner.__init__` 新增可选 `playbook` 并传给 AgentLoop。
  - 修改 `asterwynd.example.yaml`：增加 `rsi` 配置示例（默认关闭）。
- **测试**:
  - 新增 `tests/agent/rsi/`：`test_models.py`、`test_guard.py`、`test_store.py`、`test_mining.py`、`test_reflector.py`、`test_gate.py`、`test_engine.py`、`test_evaluation.py`、`test_context.py`、`test_cli.py`。
  - 补充 `tests/agent/test_config.py`（rsi 配置默认/解析/非法值）、`tests/benchmark/test_benchmark_runner_task_ids.py`（`task_ids` 过滤/空集/未知 id）、`tests/agent/rsi/test_evaluation.py`（`playbook` 注入到 AgentLoop 上下文 + 脚本化 LLM + 真实 test_command 验证）。
  - 全量回归 `uv run pytest -q`；benchmark smoke（触及 `agent/`、`benchmarks/`）。
- **文档**:
  - `openspec/specs/self-improvement/spec.md`（新增）、`openspec/specs/context-engineering/spec.md`、`openspec/specs/configuration/spec.md`、`openspec/specs/benchmark/spec.md`（同步 delta，受保护路径需结构化事件）。
  - `docs/openspec-change-backlog.md`（登记后移除）。
  - `README.md` + `README_EN.md` 同步增加 RSI 特性章节与命令；`docs/architecture.md`、`docs/development-guide.md`、`docs/interview-bullets/resume-bullets.md` / `interview-prep.md` / `walkthrough.md`、`docs/interview-script/README.md` 与总稿补充讲述点。
- **流程（process）**: 触及 `agent/**` / `benchmarks/**` / 受保护路径；需独立 grill + 对抗验证、独立 worktree 分支 `rsi-playbook-evolution/2026-12-15`、独立审阅闭环 + witnessloop manifest、OpenSpec / checker / full pytest / benchmark smoke；归档到 `openspec/changes/archive/2026-12-15-rsi-playbook-evolution/`。
- **不影响**:
  - 默认配置下 `rsi.enabled=false`，不注入任何 Playbook context，不改变 system prompt 字节、Prompt Cache 行为、现有测试与 benchmark 结果；
  - 不修改模型权重、不提供自主修改源码或测试的工具能力；
  - 不改变现有 benchmark 默认全量运行语义（`task_ids=None` 时完全不变）；
  - 不改动既有 Skill/SkillRuntime 格式与生命周期。
- **代价与回滚性**:
  - 新子系统增加维护面，但模块化拆分（model/guard/store/mining/reflector/suite/evaluation/gate/selection/engine/context/cli）且默认关闭；
  - 真实 LLM 评估成本由 `max_generations`、split 大小、`auto_promote` 人工门与评估缓存控制；报告如实记录样本数、成本与显著性；
  - 回滚 = revert commit；运行时行为回滚 = `asterwynd rsi rollback`（active previous）或 `rsi.enabled=false`。

## Non-Goals（摘要）

- 不允许 agent 自主修改核心源码、测试、评测器或模型权重；
- 不做在线测试时（test-time）每轮自动改 Playbook；演进是显式离线/可控触发流程；
- 不实现权重训练 / RL / SFT / 模型蒸馏；
- 首版不提供 Web UI 的 RSI 面板（只提供 CLI 与运行时注入）；
- 不把子 agent loop 注入 Playbook（仅 root/session 与 benchmark 评估 loop）；
- 不承诺 synthetic 离线 smoke 的分数代表真实模型质量（仅验证 wiring）。
