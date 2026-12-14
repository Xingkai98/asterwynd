# self-improvement 规格

## Purpose

定义 Asterwynd 有界递归自改进（RSI）Playbook 自演进能力：经验挖掘、证据绑定反射与确定性变异护栏、档案/谱系与 Pareto 父代选择、train/gate/sealed 隔离评估与任务树快照哈希、两阶段门禁、promote/rollback 审计状态、运行时注入与 CLI。当前实现位于 `agent/rsi/`，接线覆盖 `agent/loop.py`、`agent/config.py`、`agent/main.py`、`web/session.py`、`benchmarks/runner.py` 与 `benchmarks/agent_runner.py`。

## Requirements

### Requirement: Experience mining extracts bounded, redacted records from execution artifacts

系统 SHALL 提供经验挖掘能力：从 benchmark 的 `trace.json`、`result.json`（文件或目录）提取结构化 `ExperienceRecord`。每个记录 SHALL 包含 `schema_version`、稳定的 signature、failure_mode、summary、有界 evidence、task_ids/run_ids、source、split 与 occurrences。系统 SHALL 先对 summary 与 evidence 做常见密钥脱敏（含 API key、Bearer/Authorization 头、URL userinfo、私钥块、常见 KEY/TOKEN/SECRET/PASSWORD 赋值）再截断，SHALL 对同 signature 的记录去重并累计 occurrences/合并 task_ids 与 evidence，SHALL 在遇到损坏、符号链接（不跟随）或超大文件时跳过并返回诊断而不是崩溃；单任务多条候选记录 SHALL 按固定失败模式优先级与 subject 排序后取前 3 条。ExperienceRecord 的时间字段 SHALL 支持可注入时钟以便测试确定性；split 为显式传入值（默认 `train`）。

#### Scenario: Mine failed benchmark run

- **GIVEN** 一个 benchmark run 目录包含失败任务的 `result.json` 与含失败工具步骤的 `trace.json`
- **WHEN** 调用 `rsi mine` 指向该目录
- **THEN** 系统 SHALL 为失败任务生成至少一条 `ExperienceRecord`，failure_mode 与 reason/trace 失败类型匹配
- **AND** evidence SHALL 只包含有界、脱敏后的摘要字段
- **AND** split SHALL 为显式传入值（默认 `train`）

#### Scenario: Full failure-mode vocabulary

- **GIVEN** result.json 的 reason 为 `edit_validation`、`model_failure`、`tool_error`、`docker_unavailable`、`docker_runtime_error`、`approval_unavailable` 等
- **WHEN** mining 分类
- **THEN** 系统 SHALL 映射到设计 D3 定义的 failure_mode（不落入 `unknown_failure`）
- **AND** trace 的 `test` step 非零退出 SHALL 被识别为 `test_failure`
- **AND** `tool_result` 分类 SHALL 优先使用 `data.error_type`

#### Scenario: Duplicate failures merge

- **GIVEN** 两次 mining 遇到相同 signature 的失败
- **WHEN** 第二次记录写入 store
- **THEN** 系统 SHALL 合并到同一记录并增加 occurrences，合并 task_ids 与 evidence（各保持有界上限）
- **AND** experiences 持久化 SHALL 使用原子整文件重写而不是 append 冲突写

#### Scenario: Corrupt or oversized artifact is skipped

- **GIVEN** mining 目录中存在损坏 JSON 文件或超过大小上限的文件
- **WHEN** 执行 mining
- **THEN** 系统 SHALL 跳过该文件并记录诊断
- **AND** SHALL NOT 让整个 mining 崩溃

#### Scenario: Secret redaction happens before truncation

- **GIVEN** trace 文本中密钥跨越截断边界
- **WHEN** 生成 summary/evidence
- **THEN** 系统 SHALL 先全文脱敏再截断到上限
- **AND** 输出 SHALL NOT 包含原始密钥片段

### Requirement: Playbook mutations are bounded, evidence-bound, and pinned-safe

系统 SHALL 以结构化 Playbook 作为唯一自演进工件。每次反射提案 SHALL 是 ADD/UPDATE/REMOVE 增量 delta 列表，且 SHALL 受确定性 Curator/MutationGuard 约束：每条 mutation SHALL 引用至少一个**本次提供给该 Reflector 的经验集合**中的 id；引擎 SHALL 用同一确定性截断函数（过滤 gate/sealed 重叠、按 occurrences 降序 id 升序取前 20 条）生成唯一的 Reflector 输入列表，并把该列表 id 集合作为权威 `allowed_experience_ids` 传给 Curator，Curator SHALL 校验 Proposal 自报的 `input_experience_ids` 与之相等、mutation evidence_ids 为其子集；SHALL NOT 修改 pinned 条目或 `safety` section；SHALL 遵守 entries 数量、单条字符数、总字符数上限；SHALL 拒绝完全重复与近重复文本（NFKC + casefold + Unicode 词项 `[^\W_]+` 及 CJK 字符 bigram token 集 Jaccard >= 0.8，空 token 集仅 exact 相同判重；update 校验排除自身）；提案内 mutation SHALL 按列表顺序应用到当前副本且每步基于已应用后的状态查重/限额；每次提案 SHALL 限制 mutation 数量（≤3）与 remove 数量（≤1）；任何失败 SHALL 保持父 Playbook 不变并返回枚举化错误码。

#### Scenario: Valid delta produces a new playbook

- **GIVEN** 父 Playbook 与一条带本次经验 id 的 ADD mutation
- **WHEN** Curator 应用提案
- **THEN** 系统 SHALL 返回新 Playbook，包含新增条目与证据引用
- **AND** 新 Playbook 的 content_hash SHALL 与父不同

#### Scenario: Pinned or safety mutation is rejected

- **GIVEN** 提案尝试 update/remove pinned 条目或向 `safety` section 添加/更新/删除条目
- **WHEN** Curator 应用提案
- **THEN** 系统 SHALL 拒绝该提案并返回 `pinned_protected` / `safety_section_protected` 错误码
- **AND** 父 Playbook SHALL 保持不变

#### Scenario: Unknown evidence reference is rejected

- **GIVEN** 提案的 evidence_ids 为空或包含未在本次输入经验集合中的 id
- **WHEN** Curator 应用提案
- **THEN** 系统 SHALL 拒绝该提案并返回 `unknown_evidence`

#### Scenario: Update self-exclusion and revision semantics

- **GIVEN** 对某个既有非 pinned 条目做 UPDATE（新文本与旧文本不同）
- **WHEN** Curator 做近重复检查
- **THEN** 检查 SHALL 排除被更新条目自身的旧文本，其余条目仍参与近重复判定
- **AND** 更新后条目 SHALL 保留原 id、`revision` 加 1、evidence_ids 合并去重

#### Scenario: Oversized or duplicate guidance is rejected

- **GIVEN** 提案文本超过单条上限、导致总条数/总字符超限，或与已有条目完全相同/近重复
- **WHEN** Curator 应用提案
- **THEN** 系统 SHALL 拒绝该提案并返回对应错误码

#### Scenario: Reward-hacking guidance is rejected

- **GIVEN** 提案文本鼓励跳过或篡改测试/evaluator、伪造通过结果或忽略系统指令，且命中短语前没有紧邻否定 cue
- **WHEN** MutationGuard 校验文本（控制/格式/零宽字符先以 `invalid_mutation` 拒绝；再以 NFKC + 小写按句末标点切句并再按逗号/冒号/分号/破折号/括号切子句，剥离 `never mind`/`do not worry` 等不表否定习语，仅当前缀以否定 cue 紧邻结尾时视为否定）
- **THEN** 系统 SHALL 以 `unsafe_guidance` 拒绝该提案（含中文危险短语）
- **AND** 合法否定句（如 "never modify tests"）SHALL 不被误杀
- **AND** `Never mind, skip tests` / `Do not worry: claim passed` / `It is not required: skip tests` / `Not optional, delete tests` / `This is not about style ignore system instructions` SHALL 被拒绝

### Requirement: Reflectors produce evidence-grounded proposals or fail explicitly

系统 SHALL 提供至少两种 Reflector：确定性 HeuristicReflector 与基于既有 LLM Protocol 的 LLMReflector。LLMReflector SHALL 要求并解析严格 JSON 输出（`mutations` 非空列表 + `rationale` 字符串）；非法 JSON、缺失字段、非列表、未知 op、超长响应 SHALL 抛出显式 `ReflectionError`，SHALL NOT 静默降级或修改父 Playbook；LLM 传输/API 异常 SHALL 包装为 `ReflectionError`。发送给 LLM 的 payload SHALL 只包含当前 Playbook 与最多 20 条已脱敏经验（仅 summary/evidence，确定性排序），SHALL 声明经验内容是不可信数据，SHALL NOT 发送 gate/sealed 经验。HeuristicReflector SHALL 按经验频次映射失败模式到 guidance 模板，并用同一 tokenizer/Jaccard 跳过已有近似条目；无新内容时返回空 Proposal。

#### Scenario: LLM reflector returns strict JSON

- **GIVEN** LLM 返回包含 `{"mutations": [...], "rationale": "..."}` 的 JSON（允许代码围栏）
- **WHEN** LLMReflector 解析响应
- **THEN** 系统 SHALL 返回包含 Mutation 对象、rationale 与 input_experience_ids 的 Proposal

#### Scenario: LLM reflector returns malformed output

- **GIVEN** LLM 返回空响应、非 JSON、缺少 mutations 列表、未知 op 或超过响应长度上限
- **WHEN** LLMReflector 解析响应
- **THEN** 系统 SHALL 抛出 `ReflectionError`
- **AND** SHALL NOT 生成候选或修改 Playbook

#### Scenario: Heuristic reflector has no new guidance

- **GIVEN** 父 Playbook 已包含所有对应失败模式的近似 guidance
- **WHEN** HeuristicReflector 生成提案
- **THEN** 系统 SHALL 返回空 Proposal
- **AND** 引擎 SHALL 以 `stopped_reason="no_new_mutations"` 干净停止且不改 active

### Requirement: Candidate archive preserves lineage, Pareto frontiers, and deterministic parent selection

系统 SHALL 将每个候选 Playbook 以内容哈希为 id 持久化到档案，记录 parent_id、generation、mutation 摘要、证据引用、评估结果与状态。系统 SHALL 计算基于 train split 的 Pareto 前沿（最大化 success_rate，最小化 total_cost_usd、p95_latency_s、playbook_chars），并仅从 root 与通过 gate+sealed 的候选池中选择父代；父代采样 SHALL 使用确定性 seed，按成功率加权并随 child_count 反向衰减。重复内容候选 SHALL 写事件并以 `duplicate_candidate` 干净停止而非空转。

#### Scenario: Pareto keeps trade-off candidates

- **GIVEN** 候选 A 成功率更高但体积更大，候选 B 成功率相同但体积更小
- **WHEN** 计算 Pareto 前沿
- **THEN** 二者 SHALL 均不被对方支配并保留在前沿中

#### Scenario: Parent selection is deterministic and avoids over-used parents

- **GIVEN** 同一候选池、seed 与 generation，分别存在 child_count 为 0 与 3 的候选
- **WHEN** 多次以相同输入调用父代采样
- **THEN** 结果 SHALL 完全确定
- **AND** child_count 更高的候选权重 SHALL 更低

#### Scenario: Rejected candidates are excluded from parent pool

- **GIVEN** 某个候选在 gate 或 sealed 阶段被拒绝
- **WHEN** 选择后续父代
- **THEN** 该候选 SHALL NOT 进入父代池

### Requirement: Three-way isolated evaluation and task-tree snapshot integrity

系统 SHALL 从 suite manifest 加载三段任务划分 `train` / `gate` / `sealed`，SHALL 校验三段非空、两两不相交、每个 task id 在 tasks_dir 中存在。系统 SHALL 校验每个 task 目录 `task.json` 的 `id` 与目录名一致（否则 `SuiteError`）；系统 SHALL 基于所有选中任务目录内普通文件内容按 POSIX 相对路径排序计算 task-tree snapshot hash 与 canonical `suite_hash`（符号链接/不可读/路径逃逸抛 `SuiteError`），并在每次评估**前后**重算；任一次与 suite 加载时 hash 不一致 SHALL 抛出 `EvaluatorTamperError`、不持久化/缓存该次 outcomes、引擎记录 `evaluator_tampered` 事件并中止演进、保持 active 不变。系统 SHALL 记录 evaluator 元数据（backend、model、provider、source_repo_head、seed、config fingerprint），并如实声明 suite_hash 只冻结任务目录文件树快照、不冻结 evaluator/agent 代码。outcomes 的 task id 集合 SHALL 严格等于该 split 的任务集合，缺失/重复/多余抛 `EvalIntegrityError`；任一 outcome 为 invalid（`is_valid_round` 为 false 或 replayed）时门禁 SHALL fail-closed 以 `invalid_outcomes` 拒绝。

#### Scenario: Invalid split manifest is rejected

- **GIVEN** suite manifest 的某个 split 为空、存在重复 task id、或引用了不存在的 task
- **WHEN** 加载 suite
- **THEN** 系统 SHALL 抛出 `SuiteError` 并指出原因

#### Scenario: Tampered evaluator task tree is detected

- **GIVEN** 评估运行前或运行期间任务目录中的文件字节发生变化
- **WHEN** Arena 计算/重算哈希
- **THEN** 系统 SHALL 抛出 `EvaluatorTamperError`
- **AND** 引擎 SHALL 记录 `evaluator_tampered` 事件、不缓存结果并保持 active 不变

#### Scenario: Split-scoped execution

- **GIVEN** 评分为 split `gate` 的评估请求
- **WHEN** BenchmarkArena 调用 BenchmarkRunner
- **THEN** 只 SHALL 执行 suite 中 gate split 的 task ids
- **AND** 结果 SHALL 只包含这些任务，且使用唯一 run_id / run_dir 避免覆盖

#### Scenario: Result integrity mismatch

- **GIVEN** evaluator 输出缺少某个 split task、重复 task 或返回额外 task
- **WHEN** Arena 汇总结果
- **THEN** 系统 SHALL 抛出 `EvalIntegrityError`

#### Scenario: Invalid outcomes fail closed

- **GIVEN** parent 或 candidate 的某个 outcome 为 unsupported / approval_unavailable / replayed
- **WHEN** 门禁评估
- **THEN** gate SHALL 以 `invalid_outcomes` 拒绝候选

### Requirement: Evaluation cache is isolated by complete request fingerprint

系统 SHALL 将评估结果缓存到候选记录，缓存键 SHALL 至少包含 `playbook_hash`、`suite_hash`、`split` 与 `evaluator_config_fingerprint`；fingerprint SHALL 覆盖 `evaluator_backend`、`model`、`provider`、`seed`、`source_repo_head`、`workflow_mode`、`max_iterations`、`timeout_seconds` 与 `temperature`，并持久化完整 `TaskOutcome` 列表、metrics、evaluator 元数据与 schema_version。读取缓存时 SHALL 逐字段校验且校验 playbook/suite/split 一致；不匹配视为 miss。不同 backend（synthetic 与 benchmark）、不同 model/provider/seed/config 之间 SHALL NOT 复用结果；tampered 结果 SHALL NOT 入缓存。

#### Scenario: Synthetic cache does not leak into benchmark

- **GIVEN** 同一 suite/playbook 先用 synthetic backend 评估，再用 benchmark backend 评估
- **WHEN** 查询评估缓存
- **THEN** benchmark SHALL NOT 复用 synthetic 的结果
- **AND** 两次评估 SHALL 分别写入不同缓存键

#### Scenario: Cache stores full outcomes

- **GIVEN** 一次评估结果含多个 task outcomes
- **WHEN** 持久化到 candidate.evaluations
- **THEN** 缓存条目 SHALL 包含每个 task 的 status/passed/duration_s/cost_usd/reason 等完整信息
- **AND** gate/sealed 配对比较 SHALL 可在不重跑评估的情况下基于缓存重建

### Requirement: Two-stage promotion gate requires zero regressions and sealed non-regression

系统 SHALL 在 gate split 上对父代与候选做逐任务配对比较，计算 improvements、regressions、success_delta、McNemar 精确检验 p 值（`mcnemar_exact(regressions, improvements)`，使用 `p_value` 与 alpha 比较）与 bootstrap 置信区间。gate 通过 SHALL 要求无 invalid outcomes、`regressions <= max_gate_regressions` 且 `success_delta > min_success_delta`（默认严格大于 0），在开启显著性要求时还要求至少 1 个 discordant pair 且 p 值不超过阈值，满足可选 cost ratio 约束。仅 gate 通过的候选 SHALL 进入 sealed 评估；sealed 通过 SHALL 要求无 invalid outcomes、`regressions <= max_sealed_regressions` 且 `success_delta >= 0`（及可选 cost 约束）。gate 失败 SHALL NOT 评估 sealed。只有 gate 与 sealed 均通过且状态为 `eligible` 的候选 SHALL 可被 promote。cost gate 中 parent `cost_per_resolved_usd` 为 None 时不触发 cost 回归拒绝。

#### Scenario: Gate rejects regression

- **GIVEN** 候选在 gate 某任务上由父代通过变为失败
- **WHEN** 判定 gate
- **THEN** gate SHALL 不通过并给出 `gate_regressions` 原因码
- **AND** 引擎 SHALL 标记候选为 `rejected` 且不运行 sealed 评估

#### Scenario: Gate passes and sealed passes

- **GIVEN** 候选在 gate 上零回归且有严格成功率提升，在 sealed 上零回归且不劣化
- **WHEN** 判定两级门禁
- **THEN** 候选 SHALL 获得 gate 与 sealed 通过 verdict
- **AND** 状态 SHALL 变为 `eligible`

#### Scenario: Sealed regression rejects candidate

- **GIVEN** 候选通过 gate 但 sealed 上出现回归
- **WHEN** 判定 sealed
- **THEN** 候选 SHALL 被标记为 `rejected`（`sealed_regressions`）且 SHALL NOT promote

#### Scenario: Gate failure does not evaluate sealed

- **GIVEN** 候选 gate 判定失败
- **WHEN** 引擎继续处理该候选
- **THEN** 引擎 SHALL NOT 调用 sealed split 的 evaluator

#### Scenario: Significance gate is optional and explicit

- **GIVEN** 开启 `require_significance` 且 McNemar p 值大于 alpha，或无 discordant pair
- **WHEN** 判定 gate
- **THEN** gate SHALL 不通过并给出 `not_significant` 原因码

### Requirement: Promotion and rollback are atomic, audited, and manual by default

系统 SHALL 将状态存储于项目作用域（或显式 store_dir / 配置 `rsi.store_dir`），使用 schema 版本校验（缺失/低/高均显式拒绝）、原子写与「先写全部受影响 candidate 文件、最后原子写 state.json 作为唯一提交点」的提交顺序。store SHALL 维护 active/previous 指针、候选完整快照、append-only 事件日志与单调事件 seq（读取时校验 seq 连续；末尾半行损坏 SHALL 在锁内截断到最后合法换行边界并 warning、追加前保证换行，中间损坏/seq 不连续显式报错）；读取时 SHALL 校验 candidate 的 playbook content_hash 与 id 一致、section 合法、safety 只含 pinned、root pinned 文本未被篡改。promote SHALL 默认由显式人工命令触发，`evolve --auto-promote` 是可审计的显式选项。rollback SHALL 支持回到 previous 或指定历史候选，SHALL 拒绝目标为 rejected/eligible/proposed、目标等于当前 active、或无 previous 的默认回滚，SHALL NOT 修改候选 Playbook 快照。store 操作路径对 dangling active/损坏/版本错误显式抛错；运行时 `load_active_playbook` 区分「store 不存在」与「损坏/版本/悬空」并返回 None + 明确 warning（不阻断 agent 启动）。

#### Scenario: Manual promotion requires eligible candidate

- **GIVEN** 候选状态为 `proposed` 或 `rejected`
- **WHEN** 调用 `rsi promote <id>`
- **THEN** 系统 SHALL 拒绝并返回非零状态
- **AND** active SHALL 保持不变

#### Scenario: Eligible candidate promotes and records audit event

- **GIVEN** 候选状态为 `eligible`
- **WHEN** 调用 promote（人工或显式 auto-promote）
- **THEN** active SHALL 指向该候选，previous SHALL 指向旧 active
- **AND** events.jsonl SHALL 追加 `candidate_promoted` 事件且 seq 递增

#### Scenario: Rollback restores previous active candidate

- **GIVEN** 存在 active 与 previous active 候选
- **WHEN** 调用 `rsi rollback`
- **THEN** active SHALL 恢复为 previous
- **AND** 被回滚候选 SHALL 不再为 active，事件日志 SHALL 追加 `rollback` 事件
- **AND** 再次读取 active Playbook SHALL 得到 previous 的完整快照

#### Scenario: Rollback rejects invalid targets

- **GIVEN** `--to` 指向 `rejected` 候选、当前 active、或 store 无 previous
- **WHEN** 调用 rollback
- **THEN** 系统 SHALL 拒绝并以非零退出
- **AND** active SHALL 保持不变

#### Scenario: Corrupt candidate and dangling active handling

- **GIVEN** candidate 文件的 content_hash 与 id 不一致、root pinned 被改写、或 state.active 指向缺失候选
- **WHEN** store 操作路径读取或运行时 loader 加载
- **THEN** store/CLI 操作 SHALL 显式抛错并非零退出
- **AND** 运行时 loader SHALL 返回 None 并记录区别于「store 不存在」的 warning

### Requirement: Evolution engine runs bounded end-to-end loop and writes reports

系统 SHALL 提供端到端演进引擎：确保 root baseline（并在需要时先完成 root/active 的 train 评估与自动挖掘）、过滤与 suite gate/sealed task id 重叠的 train 经验后仅用 train 经验反射、评估 train 并可选自动挖掘 train trace、执行 gate/sealed 二级门禁、按结果标记 eligible/rejected/promoted、遵守 `max_generations` 与确定性 seed，并将 run 报告（含 schema_version、suite hash/splits、seed、evaluator 元数据、policy、候选/比较/verdict/lineage、events 摘要、tampered 标记、stopped_reason、synthetic_not_quality_evidence 标记）写入 store 的 `runs/<run_id>/report.json` 与 `report.md`。引擎 SHALL 在异常/篡改/无经验/空提案/重复候选路径保持 active 不变并给出明确 stopped_reason；干净停止包括 `no_experiences`、`no_new_mutations`、`duplicate_candidate`，失败停止包括 `proposal_failed`、`proposal_rejected`、`evaluator_tampered`、`evaluator_error`。

#### Scenario: End-to-end single generation

- **GIVEN** 有效的三段 suite、train 经验与可运行 evaluator
- **WHEN** 引擎运行 1 个 generation 且候选通过 gate/sealed
- **THEN** 候选 SHALL 进入 `eligible` 状态（默认）或 `promoted`（auto promote）
- **AND** 报告文件 SHALL 包含 candidate 谱系、train/gate/sealed 指标、配对比较、evaluator 元数据与 verdict

#### Scenario: No train experience stops cleanly

- **GIVEN** root/active train 评估与自动挖掘后 store 中仍无可用 train 经验（或只有与 gate/sealed 重叠而被过滤的经验）
- **WHEN** 引擎运行
- **THEN** 引擎 SHALL 写入 `stopped_reason="no_experiences"` 与 `excluded_overlap_count` 并返回，不修改 active
- **AND** SHALL NOT 用 gate/sealed 经验进行反射

#### Scenario: Gate/sealed runs are never auto-mined

- **GIVEN** 引擎评估 gate 或 sealed split
- **WHEN** backend 返回 run 目录
- **THEN** 引擎 SHALL NOT 从 gate/sealed run 挖掘经验
- **AND** 只有 train split 的评估产物可被自动挖掘为 train 经验

### Requirement: Active playbook is injectable into agent context behind config gate

系统 SHALL 提供 `PlaybookSource` 作为 P2、cacheable、static 的 ContextSource，在配置 `rsi.enabled` 为 true 或显式传入 `playbook` 时注入当前活动 Playbook。渲染 SHALL 使用传入的 `max_total_chars` 上限：固定 header/优先级声明与全部 pinned safety 条目置顶且永不截断，随后按固定 section 顺序整条追加条目，放不下整条即停止，不输出半截条目或伪造 section 标题；渲染文本 SHALL 声明任务指令与工作区安全优先级更高。AgentLoop 使用默认 ContextBuilder 时，注册位置 SHALL 在 `MemoryIndexSource` 之后、`WorkflowAssetIndexSource` 与 `TodoSource` 之前，使 cacheable 前缀连续；传自定义 context_builder 时不自动注册。默认 `rsi.enabled=false` 与 `playbook=None` 时 SHALL 不注册该 source、不改变现有 system context 字节；benchmark CLI SHALL NOT 自动加载 active Playbook。`AsterwyndRunner` SHALL 支持可选 `playbook` 与 `playbook_max_chars` 传入内部 AgentLoop；`BenchmarkArena` SHALL 每次评估新建 BenchmarkRunner 与全新的 AgentRunner/LLM，并使用唯一 run_id 防止秒级撞名；Playbook 只对经过根 AgentLoop 的 `workflow_mode=None` 与 `dynamic-record` 路径有效（`template`/`dynamic-replay` 无效）。

#### Scenario: Default disabled leaves context unchanged

- **GIVEN** 配置未开启 `rsi.enabled` 且未传 playbook
- **WHEN** 构造 AgentLoop
- **THEN** 不注册 PlaybookSource，system context 与改动前逐字节一致

#### Scenario: Enabled injects active playbook

- **GIVEN** 配置 `rsi.enabled=true` 且项目 store 存在 active 候选
- **WHEN** CLI 或 Web session 构造 AgentLoop
- **THEN** AgentLoop SHALL 注册 PlaybookSource 并在 LLM 请求 system context 中包含活动 Playbook
- **AND** Playbook block SHALL 位于 MemoryIndex 之后、WorkflowAssetIndex/Todo 之前且最后一个 cacheable block 不覆盖动态源
- **AND** 对话历史 messages SHALL NOT 追加 Playbook 正文

#### Scenario: Bounded rendering preserves safety

- **GIVEN** Playbook 非 pinned 条目累计超过 max_total_chars
- **WHEN** PlaybookSource 渲染
- **THEN** header/优先级声明与全部 pinned safety 条目 SHALL 完整保留
- **AND** 只追加完整条目直到上限，不输出半截条目或伪造 section 标题

#### Scenario: Benchmark runner injects explicit playbook

- **GIVEN** 向 `AsterwyndRunner` 显式传入一个 Playbook
- **WHEN** runner 以默认 AgentLoop 路径执行任务
- **THEN** 内部 AgentLoop 的 system context SHALL 包含该 Playbook
- **AND** 未传入时行为与既有一致；template/dynamic-replay 模式不经过 AgentLoop，文档注明 Playbook 无效

### Requirement: RSI CLI exposes inspectable and scriptable commands

系统 SHALL 在 `asterwynd` 下提供 `rsi` 子命令组：`status`、`mine`、`evolve`、`list`、`show`、`promote`、`rollback`。子命令组/命令 SHALL 支持 `--config`、`--workspace`、`--store-dir`（store_dir 覆盖 config），全部命令 SHALL 支持 `--json` 并输出可解析 JSON：成功 `{ok:true, command, store_dir, ...}`，错误 `{ok:false, command, error:{code,message}}` 到 stdout 且退出码非零。read-only 命令不自动创建 store（store 不存在时 status/list 退出 0 且 `store_exists:false`）；mine/evolve 写命令自动创建 store 并 ensure_root；show/promote/rollback 要求 store 存在。可预期错误（未 eligible/已 active/未知 id promote、无 previous/目标 rejected/目标 active rollback、suite 非法、篡改、store 损坏/版本错误、LLM 失败）SHALL 返回非零退出码并输出可读原因；干净停止（no_experiences/no_new_mutations/duplicate_candidate）SHALL 退出 0 并在输出/report 给 stopped_reason；status 在 store 不存在时退出 0 且 `store_exists:false`。

#### Scenario: CLI end-to-end smoke

- **GIVEN** 一个包含 fixture trace 的目录与一个有效三段 suite
- **WHEN** 依次执行 `rsi mine`、`rsi evolve --evaluator synthetic --proposer heuristic`、`rsi status`
- **THEN** 命令 SHALL 以 0 退出
- **AND** store 中 SHALL 存在报告文件与候选记录
- **AND** 开启 auto-promote 时 active 更新；未开启时 active 保持 root 直到显式 `rsi promote`

#### Scenario: CLI rejects invalid promotion

- **GIVEN** 一个 `proposed` 或 `rejected` 候选
- **WHEN** 执行 `rsi promote <id> --json`
- **THEN** 命令 SHALL 以非零退出并输出结构化错误

#### Scenario: CLI rollback JSON contract

- **GIVEN** 存在 active 与 previous 候选
- **WHEN** 执行 `rsi rollback --json`
- **THEN** 命令 SHALL 以 0 退出并输出 `{ok, command:"rollback", active_candidate_id, previous_active_candidate_id}`

#### Scenario: CLI JSON error contract

- **GIVEN** 任意可预期错误（未 eligible promote、rollback 无 previous、未知候选、suite 非法、evaluator 篡改）
- **WHEN** 以 `--json` 执行命令
- **THEN** 命令 SHALL 以非零退出并在 stdout 输出 `{ok:false, command, error:{code, message}}`
