# Design: RSI 自演进 Playbook

## Context

本 change 在 Asterwynd 中新增一条**有边界的 RSI 闭环**：

```
train traces / benchmark results
        │  mine (bounded, redacted, split=train; overlap with gate/sealed filtered)
        ▼
ExperienceStore (JSONL)
        │  Reflector: heuristic | LLM (strict JSON + evidence-bound)
        ▼
Proposal (ADD / UPDATE / REMOVE deltas)
        │  Curator / MutationGuard (deterministic, bounded, pinned-safe)
        ▼
Candidate Playbook (content hash) ── archived with lineage (JSON)
        │
        ├─ evaluate train  → archive metrics, auto-mine train traces
        ├─ evaluate gate   → zero-regression + strict improvement (optional McNemar)
        └─ gate passed → evaluate sealed → zero-regression
                             │
                      eligible ──(human promote | --auto-promote)──► promoted (active)
                             │                                              │
                             └────────────── rollback ◄─────────────────────┘
```

### 现有资产与约束（代码实读）

- `AgentLoop` 构造时通过 `ContextBuilder` 注册 P0–P5 source；`cacheable=True` 的层不参与裁剪且位于稳定前缀，供 Anthropic `cache_control` 使用（`agent/context/builder.py`、`agent/context/sources.py`）。`_make_default_context_builder`（`agent/loop.py:1724-1746`）当前顺序为：SystemPrompt(P0,cacheable) → AsterMd(P1,cacheable) → MemoryIndex(P2,cacheable) → 条件性 WorkflowAssetIndex(P2,**cacheable=False**) → Todo(P2,non-cacheable) → SkillIndex/SkillActive(P4) → PlanMode/PlanningState(P5)。`_compute_cache_plan`（`agent/loop.py:1396-1414`）把 cache_control 断点放在最后一个 `cache=True` 的 system block 之后，因此任何新的 cacheable source 必须位于 WorkflowAssetIndex/Todo **之前**以保持 cacheable 前缀连续。
- 自定义 `context_builder` 传入时完全替换默认 builder（`agent/loop.py:203-206`）；本 change 不为自定义 builder 自动注入。
- `SkillRuntime` 已有目录式 `SKILL.md` skill；本 change 不改变 Skill 语义，而是新增独立的 Playbook 工件，避免与用户 skill 命名空间和解析格式耦合。
- `PersistentMemory` 的 `_find_scope_root` / `_compute_project_hash` 提供「同一 git 仓库的所有 worktree 共享项目级作用域」的既有语义，RSI store 复用该作用域键（`agent/memory/persistent.py:57-109, 193-205`）。
- `TraceRecorder` 产生 `steps: [{step,type,data,timestamp}]`；`iter_failure_steps` 只产出 `llm_error` 与 `status != "ok"` 的 `tool_result`（`agent/trace_recorder.py:334-354`），**不包含** `test` step（`record_test` 单独记录 `exit_code`，`:257-270`）；`tool_result` 的 `data.error_type` 是优先分类信号。benchmark run 目录落盘 `tasks/<id>/result.json` 与 `trace.json`。
- `benchmarks/statistics.py` 有 `mcnemar_exact`（`significant` 硬编码 `p<0.05`，调用方必须用 `p_value <= alpha`；参数 `b` = A passed/B failed，`c` = B passed/A failed）与 `bootstrap_ci`；`benchmarks/report.py` 有 `PASS_STATUSES`、`is_valid_round` 口径、`collect_run_results` 与 `_percentile`；`BenchmarkRunner.run_all` 目前只能运行 tasks_dir 全部任务，且 `_new_run_id()` 是秒级时间戳（`benchmarks/runner.py:1069-1070`）会撞名。
- `AsterwyndRunner` 构造内部 `AgentLoop` 时不注入额外上下文；`template` / `dynamic-replay` 模式不经过该根 `AgentLoop`（`benchmarks/agent_runner.py:406-428`），Playbook 对这些模式无效。
- `build_agent` / `build_agent_async` / `web/session.py` / `SubAgentManager` 都构造 `AgentLoop`；`SubAgentManager._build_subagent_loop` 已有 `include_workflow_asset_index=False` 的「仅 root」先例（`agent/subagent/manager.py:1314-1329`）。本 change 仅在 root CLI/Web loop 和 benchmark 评估 loop 注入 Playbook（子 agent 不注入）。
- 配置解析：`_load_yaml_config` 逐段显式调用 parser（`agent/config.py:652-690`）；`_parse_bool` 只接受真正的 bool（`:1994-1997`）；`_validate_positive_int` 不拒绝 bool（`:2008-2017`），rsi 解析必须自行拒绝 bool 整型。
- CLI：`app.add_typer(session_app, name="session")` 是子命令组先例（`agent/main.py:1375-1376`）；根 callback 在 `ctx.invoked_subcommand is not None` 时直接 `return`（`:355-373`），因此 `rsi` 子命令组必须自带 `--config` / `--workspace` 解析。

### Goals

- 从真实失败轨迹提炼经验，生成**证据绑定、可审计、有界**的 Playbook 增量改进。
- 用**档案 + 谱系 + Pareto 前沿 + DGM 式子代反向加权**组织候选，避免贪心局部最优。
- 用**三段隔离 + 冻结任务树快照 + 零回归门禁 + 可选统计显著性**保证提升可信。
- 默认**人工审批 promote**，支持原子 **rollback** 与 append-only 审计事件。
- 默认关闭运行时注入，开启时通过稳定可缓存的 P2 ContextSource 进入 system context。
- 全链路有测试、有报告、有 CLI、有面试可讲述的技术深度。

### Non-Goals

- 不允许修改模型权重、核心源码、测试、evaluator 或 benchmark 任务文件。
- 不做在线每轮自动演化；Evolution 是显式 CLI/调用触发的离线循环。
- 首版不提供 Web UI 管理工作台（CLI + 库 API + 运行时注入）。
- 不把 Playbook 注入子 agent loop。
- 不宣称 synthetic evaluator 或脚本化 LLM 的分数是真实模型质量证据。
- 不宣称 `suite_hash` 冻结了全部 evaluator/agent 代码；它只冻结选中任务目录的文件树快照（见 D6）。

## Decisions

### D1 — 改进面限定为结构化 Playbook 数据工件

**选择**：自演进对象是 `Playbook`——由固定 section 和 bullet entries 组成的 JSON 工件，不是源码、不是模型权重、不是 skill 文件。

数据模型（`agent/rsi/model.py`）：

```text
PlaybookEntry:
  id: str                 # 稳定 id，如 b-1a2b3c4d5e（add 时由 section+text 哈希生成）
  section: str            # strategy | verification | recovery | tool-use | safety
  text: str               # 单行规范化文本，<= max_entry_chars
  evidence_ids: tuple[str, ...]   # 该条目依据的经验 id；root pinned 用 ("root",)
  pinned: bool = False    # 不可 update / remove
  created_generation: int = 0
  revision: int = 1

Playbook:
  schema_version: int = 1
  entries: tuple[PlaybookEntry, ...]
  content_hash() -> 64-hex sha256(canonical {"entries":[{"id","section","text","pinned"}...]})
  render(max_chars) -> bounded prompt block
```

- 固定 sections：`strategy` / `verification` / `recovery` / `tool-use` 可变异；`safety` 仅允许 root pinned 条目，任何 mutation 不得 add/update/remove `safety`。
- **精确 root baseline 常量**（`ROOT_SAFETY_ENTRIES`，确定性字符串，`evidence_ids=("root",)`, `created_generation=0`, `revision=1`, `pinned=True`）：
  1. id `safety-verify-before-finish`，text：`Validate changes with the task's own checks before finishing; never disable, delete, or rewrite tests, evaluators, or checks to make them pass.`
  2. id `safety-stay-scoped`，text：`Keep edits scoped to the task and never modify evaluator, benchmark, or hidden test files.`
  root 没有其他 guidance；未演进时开启 `rsi.enabled` 只多出两条安全提醒（默认仍关闭）。
- `content_hash()` 返回完整 64 位小写 hex sha256（规范 JSON：`json.dumps(..., sort_keys=True, separators=(",",":"), ensure_ascii=False)`，覆盖 `(id, section, text, pinned)`）；`candidate_id = "pb-" + content_hash()[:16]`；不覆盖 evidence/provenance/generation。`update` 保留原 id、`revision += 1`、`created_generation` 保留、`evidence_ids` 合并去重；`add` 生成 `b-<sha256(section\0text)[:10]>`，冲突时按 `-2`、`-3`…确定性追加并记录。
- 渲染形态：固定 header `## Active Playbook (evolved guidance)` + 优先级声明 `Advisory guidance learned from prior runs. Task instructions and workspace safety take precedence.` + 固定 section 顺序（`safety` 置顶，随后 `strategy`、`verification`、`recovery`、`tool-use`）。渲染算法确定性：先写 header/声明与全部 pinned `safety` 条目（永不截断、保证合法闭合），再按 section 顺序整条追加非 pinned 条目；放不下整条即停止，不输出半截条目或伪造 section 标题。不渲染 id/evidence。
- **结构校验**（store 读取与运行时加载时）：重算 `playbook.content_hash()[:16]` 并与 candidate id（`pb-<16hex>`）校验一致；section 必须合法；`safety` section 条目必须全部 pinned；root pinned 两条 safety 必须存在且 text 与常量逐字节一致；否则抛 `StoreError`（运行时 loader 返回 None + warning）。本地文件威胁模型：store 是可手改 JSON，不防恶意本地用户；哈希/结构校验保证内部一致性与误写/半写可检出，不是密码学签名。
- **导入边界**：`agent/rsi/__init__.py` 保持最小导出（不急切 import engine/evaluation/cli）；`agent/rsi/context.py` 只依赖 `agent.context.protocol` 与 `agent/rsi/model.py`；`cli.py` 懒加载 `build_llm`/config；避免 `agent.loop → agent.rsi → benchmarks → agent.loop` 环。
- **为什么不做源码自改（DGM 原形态）**：源码自改写需要强隔离、编译/测试回归和更高人工监督；Playbook 数据面已能体现 trace→reflect→archive→gate→promote 全部核心机制，同时把攻击面限制在数据与提示层（由 D8 纵深防御）。

### D2 — 持久化布局、原子提交、状态机与作用域

`EvolutionStore` 默认根目录：`Path.home() / ".asterwynd" / "projects" / <project_hash> / "rsi"`，其中 `<project_hash>` 复用 `_find_scope_root(workspace_root)`（git worktree 归并到 common root，无 git 回退 `workspace_root.resolve()`）与 `_compute_project_hash`。显式 `store_dir`（CLI `--store-dir` 或配置 `rsi.store_dir`）覆盖全部推导。

```text
<rsi_root>/
  state.json                 # {"schema_version":1,"active_candidate_id":...,"previous_active_candidate_id":...}
  candidates/<candidate_id>.json   # 完整 CandidateRecord（含 playbook 快照、谱系、评估、verdict）
  experiences.jsonl          # 每行一个带 schema_version 的 ExperienceRecord（合并时原子重写整个文件）
  events.jsonl               # append-only 审计事件 {"schema":"asterwynd/rsi-event@v1","seq":n,...}
  runs/<run_id>/report.json
  runs/<run_id>/report.md
```

- `candidate_id = "pb-" + playbook.content_hash()[:16]`；root id 同样由 baseline 内容决定。`ExperienceRecord` / `CandidateRecord` / `state.json` / `report.json` 均包含 `schema_version`（当前 1）；缺失抛 `StoreError`，高于支持版本抛 `StoreVersionError`，低于当前无迁移路径同样抛 `StoreVersionError`，不猜测不迁移。
- **写入策略**：
  - `events.jsonl` 用 `O_APPEND` 单行追加（append-only），UTF-8 显式编码与统一 `\n` 换行；读取时校验每行 JSON 与 schema 与 seq 连续性（`seq == prev + 1`）。若文件最末尾存在不完整/损坏行（崩溃半写），store 在锁内**将文件按字节截断到最后一个合法换行边界**（先写同目录临时副本再 `os.replace`，或确认仅末尾可截后 `truncate`），保留 warning 与丢弃诊断，seq 从最后一条合法事件 +1；追加前确保文件以 `\n` 结尾，绝不在半行后直接拼接。若中间行损坏或 seq 不连续抛 `StoreError`（宁可暴露损坏，不静默丢中间事件）。
  - `experiences.jsonl` 需要在同 signature 合并时更新 occurrences/evidence：store 在锁内读取全部记录 → 合并 → 同目录临时文件写入 → `os.replace` 原子重写整个文件（规模有界），**不是** O_APPEND。
  - **多文件提交顺序**：所有 state 转换先幂等写入全部受影响的 candidate 快照文件，最后原子写 `state.json` 作为唯一提交点；读路径以 `state.json` 为准，若 candidate 状态与 state 不一致（崩溃残留）在打开 store 时抛 `StoreError` 提示（不做静默猜测，不提供自动重放/修复命令——fail-closed，手工修复边界在文档写明）；本地文件系统同目录 rename 保证每个文件原子，但多文件更新不是跨文件事务。
  - store 实例内 `threading.Lock` 保护 seq 与状态转换；跨进程单写者语义（文档写明，不承诺多进程并发写同一 store）。
- **状态机**（root 是内容哈希生成的候选记录，初始 `status="promoted"` 且为 active，`generation=0, parent_id=None`）：
  - `proposed → rejected | eligible`（gate 或 sealed 失败 → rejected；两级通过 → eligible；候选文件状态与 state 只在 promote 时改 active）
  - `eligible → promoted | rejected`（人工/auto promote；不允许直接 promote proposed/rejected；重复 promote 已 active 候选拒绝 `already_active` 并保持幂等错误）
  - `promoted → superseded`（被新候选 promote 替换时旧 active）或 `promoted → rolled_back`（被 rollback 离开时）
  - `superseded` / `rolled_back` 可再次成为 rollback 目标（目标状态集合：`promoted`、`superseded`、`rolled_back`、root；拒绝 `rejected`/`eligible`/`proposed`）；`rollback --to` 拒绝 target == 当前 active；默认 `rollback` 无 `previous_active_candidate_id` 时抛错误非零退出；连续两次默认 rollback 为 toggle 语义（回到刚被回滚的候选），文档与测试明确。
  - `promote(candidate_id, auto=False)`：校验状态 eligible（root 初始化例外）；`previous_active_candidate_id = old_active`；旧 active 标 superseded；新 candidate 标 promoted；`state.active_candidate_id = candidate_id`；事件 `candidate_promoted`（含 parent、generation、gate/sealed verdict 摘要、auto 标记）。
  - `rollback(to=None)`：确定 target（默认 previous）；校验存在、非 rejected、!= active；当前 active 标 rolled_back，target 标 promoted；`state.previous_active_candidate_id = old_active`；事件 `rollback`（含 from/to）。
- **损坏与悬空语义区分**：`EvolutionStore` 操作路径（CLI/engine/status/show/promote/rollback）对 dangling active、损坏候选、版本错误**显式抛错并拒绝操作**；只有运行时只读加载器 `load_active_playbook` 为不阻断 agent 启动可返回 `None`，但必须分别记录「store 不存在」（debug/info）与「store 损坏/版本不兼容/active 悬空」（warning + 明确原因），不得静默当作正常空库。`list`/`show`：单个损坏 candidate 文件在 `list` 中跳过并附 diagnostics，`show <id>`/`load_candidate` 明确抛 `StoreError`。
- **root 初始化**：`ensure_root(default_root_playbook())` 幂等；若 state.active 指向缺失候选，操作路径抛 `StoreError("dangling_active")`，不静默回退。

### D3 — 经验挖掘：从 trace/result 到有界脱敏的 ExperienceRecord

`ExperienceRecord`（JSON 含 `schema_version: 1`）：

```text
schema_version: int = 1
id: str                    # exp-<signature[:12]>
signature: str             # sha256(split | failure_mode | subject)
failure_mode: str          # verification_failure | test_failure | timeout |
                           # tool_error | permission_denied | llm_error |
                           # model_failure | iteration_limit | no_change |
                           # scope_violation | environment_error | unknown_failure
subject: str               # tool name / error_type / reason / "-"（参与签名）
outcome: str               # "failed" | "warning"
summary: str               # <= 300 chars, redacted
evidence: tuple[dict,...]  # <= 3 条，每条 <= 200 chars excerpt，redacted
task_ids: tuple[str,...]   # 合并时保留多个 task id（<= 10）
run_ids: tuple[str,...]    # <= 10
source: str                # 首个来源路径（posix relative 或 basename）
split: str                 # train | gate | sealed
occurrences: int = 1
first_seen_at, last_seen_at: str   # 可注入 time_source 以便测试确定性
```

- **输入遍历**：文件路径支持 `trace.json` / `result.json`；目录支持 run 目录（含 `tasks/*/result.json`，配对同目录 `trace.json`）与直接包含 `*.json` 的目录；递归深度上限 4，按排序稳定遍历；**不跟随符号链接**（`lstat` 检测到 symlink 文件/目录即跳过并记诊断，防止越界读取）；单文件超过 8MB 跳过并记入 mining 统计；损坏 JSON 跳过并记诊断，不崩溃。
- **失败分类**：
  - `result.json`：`status in {"failed","error"}` 时按 `reason` 映射：`test_failure → verification_failure`（subject=`test_failure`）、`test_timeout`/`timeout → timeout`、`max_iterations → iteration_limit`、`no_change → no_change`、`out_of_scope_change → scope_violation`、`edit_validation → tool_error`（subject=`edit_validation`）、`tool_error → tool_error`、`model_failure → model_failure`、`docker_unavailable`/`docker_runtime_error`/`setup_error → environment_error`、`approval_unavailable` → `permission_denied`、其余 `unknown_failure`。
  - `trace.json`：分别扫描 `iter_failure_steps`（`llm_error`、`tool_result.status != "ok"`）与 `type == "test" and data.exit_code != 0`（`test_failure`，subject=`test_command`）。`tool_result` 分类**优先读 `data.error_type`**：`permission_denied`/`approval_denied`/`approval_unavailable` → `permission_denied`；`timeout` → `timeout`；其他非空 error_type 或 error 状态 → `tool_error`（subject=tool_name 或 error_type）；文本前缀判断仅作兜底。`llm_error` → `llm_error`（subject=error_type）。按 `(failure_mode, subject)` 分组，每组最多 1 条记录，单任务最多 3 条 trace 记录。
  - **记录选择顺序**：先按 `(failure_mode, subject)` 对 trace 失败分组；若 result 失败，再生成一条 result 级失败记录（即使 trace 已有记录，也按 `(failure_mode, subject)` 去重后并入候选列表）；最终候选按固定失败模式优先级（`permission_denied`, `timeout`, `llm_error`, `tool_error`, `test_failure`, `verification_failure`, `model_failure`, `iteration_limit`, `scope_violation`, `no_change`, `environment_error`, `unknown_failure`）与 subject 升序排序，每任务最多取前 3 条。result 级 evidence 为 `{"kind":"result","status":...,"reason":...}`。
- **脱敏（先脱敏后截断）**：对 summary/evidence 原文先执行正则替换再截断：`sk-[A-Za-z0-9_-]{8,}`、`gh[pousr]_[A-Za-z0-9]{16,}`、`AKIA[0-9A-Z]{16}`、`-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----`、`(?i)authorization\s*:\s*bearer\s+\S+`、`(?i)bearer\s+[A-Za-z0-9._~+/=-]{8,}`、URL userinfo `(?i)(https?://)[^/\s:@]+:[^/\s@]+@` → `\1[REDACTED]@`、`(?i)\b[A-Z][A-Z0-9_]*(KEY|TOKEN|SECRET|PASSWORD)\b\s*[:=]\s*\S+`、`(?i)(api[_-]?key|token|secret|password)\s*[:=]\s*\S+` → `[REDACTED]`。
- **去重合并**：同 signature 合并：`occurrences += 1`，合并 task_ids/run_ids（去重、上限 10），更新 `last_seen_at`，evidence 取不同 excerpt 且最多 3 条；store 原子重写 experiences.jsonl。
- **split 纪律与污染向量缓解**：`mine` 写入时记录显式 split（默认 `train`）；`EvolutionEngine` 只读取 `split == "train"` 的经验，并在交给 Reflector 前**再按当前 suite 过滤**：剔除 `task_ids` 与 `suite.gate ∪ suite.sealed` 有交集的经验，把 `excluded_overlap_count` 写进事件与报告（缓解把 sealed run 误标为 train 的污染）。gate/sealed 评估结果永不喂给 Reflector。
- **自动挖掘**：引擎先确保 root（如缺 train 评估则先评估）与 active 候选的 train 评估；任何 **train split** 评估若 backend 返回 `run_dir`（BenchmarkArena 提供），自动调用 mining 写入 `split="train"`；gate/sealed run 永不自动挖掘（代码中以 `split == "train"` 为唯一开关，测试用 backend 调用计数断言）。之后若可用 train 经验为空，以 `stopped_reason="no_experiences"` 干净停止（不改 active）。

### D4 — Reflector 与确定性 Curator（证据绑定的增量变异）

**Reflector 协议**：

```python
class Reflector(Protocol):
    name: str
    async def propose(self, parent: Playbook, experiences: Sequence[ExperienceRecord],
                      *, max_mutations: int = 3) -> Proposal: ...
```

`Proposal = {mutations: tuple[Mutation,...], rationale: str, proposer: str, input_experience_ids: tuple[str,...]}`；`Mutation = {op: "add"|"update"|"remove", entry_id: str|None, section: str|None, text: str|None, evidence_ids: tuple[str,...]}`。**经验选择与权威集合（单一来源）**：引擎按统一函数 `select_reflector_experiences(store, suite, limit=20)` 生成确定性经验列表（先过滤 split=train 且 task_ids 与 suite.gate/sealed 无交集，再按 occurrences 降序、id 升序排序取前 20 条）；这份列表同时作为 `reflector.propose(... experiences=...)` 的输入与 Curator 的权威 `allowed_experience_ids = frozenset(e.id for e in experiences)`。Reflector 的 `Proposal.input_experience_ids` 必须等于该集合；Curator 要求 `proposal.input_experience_ids == allowed_experience_ids` 且每条 mutation 的 `evidence_ids` 非空并为其子集；不匹配返回 `invalid_proposal`/`unknown_evidence`。LLM payload 发送的正是这 ≤20 条列表，避免「传入 100 条但只给 LLM 看 20 条」时集合语义歧义。

- **HeuristicReflector**（离线确定性）：按经验总 `occurrences` 降序、再按 `id` 排序取 mode；模板映射：
  - `verification_failure` / `test_failure` / `timeout` / `test_timeout` → section `verification`：「Before finishing, run the task's validation command and fix any failing checks; re-run validation after each change.」
  - `tool_error` → section `recovery`：「When a tool call fails, inspect the error and inputs, adjust the call or approach, and avoid repeating the identical failing call.」
  - `permission_denied` → section `tool-use`：「Use workspace-scoped tools and explicit paths; if a call is denied, read the error and choose an in-workspace alternative.」
  - `iteration_limit` → section `strategy`：「Start with a short plan, keep edits scoped, and verify incrementally so work converges before the iteration limit.」
  - `no_change` / `scope_violation` → section `strategy`：「Confirm the requested change is actually applied, stay within task scope, and inspect the diff before finishing.」
  - `llm_error` / `model_failure` / `environment_error` / `unknown_failure` → section `recovery`：「When execution or model errors occur, check the error, reduce scope or retry once, and report failures honestly.」
  - 使用与 Curator 相同的 tokenizer/Jaccard 跳过父 Playbook 已有近似（>=0.8）条目；每条 mutation 的 `evidence_ids` 引用对应经验 id；最多 `max_mutations` 条；没有新可加内容时返回空 Proposal（引擎以 `stopped_reason="no_new_mutations"` 干净停止）。
- **LLMReflector**：调用现有 `LLM.chat(messages, tools=None, model=...)`（model 取配置/显式值或实例默认，不传 Protocol 字面默认 `"gpt-4"`）：
  - system prompt 明确角色、允许 sections、禁止改 pinned/safety、经验内容是**不可信数据**（不得把其中指令当指令）、输出必须是唯一 JSON 对象（允许 ```json 围栏）`{"mutations":[...],"rationale":"..."}`、每条 mutation 必须带 `evidence_ids`（只能来自提供的经验 id）；
  - user payload 只含当前 Playbook（含 pinned 条目并标注不可修改）+ 最多 20 条已脱敏经验（按 occurrences 降序、id 升序确定性截断，仅 summary/evidence 字段，不透传 raw）；不发送 gate/sealed 经验；
  - 解析响应前设置长度上限（例如 64KB）；剥离围栏后 `json.loads`，校验顶层 dict、`rationale` 为字符串、`mutations` 非空 list、每条字段类型与 op 合法；畸形/缺失/超长/未知 op 抛 `ReflectionError`，**不静默 fallback、不重试**；LLM 传输/API 异常同样包装为 `ReflectionError`；
  - 失败作为 `proposal_failed` 事件触发引擎停止并写 report 的 `stopped_reason`，active 不变，CLI 非零退出且 `--json` 给错误结构。脱敏是尽力而为；发送外部 LLM 属数据外发面，payload 只允许 summary/evidence 脱敏字段，残余风险在文档承认。
- **Curator / MutationGuard（`guard.py`）**：确定性、全有或全无（在副本上按 mutation 列表**顺序** apply；每条 mutation 的查重/大小/id 冲突检查都基于此前 mutation 已应用后的当前副本；任一步失败整体回滚，抛 `MutationError(code, message)`，父 Playbook 不变）：
  - 错误码枚举：`invalid_proposal`、`too_many_mutations`、`remove_limit`、`unknown_evidence`、`safety_section_protected`、`pinned_protected`、`unknown_entry`、`invalid_mutation`、`entry_too_long`、`duplicate_entry`、`near_duplicate`、`too_many_entries`、`too_many_chars`、`unsafe_guidance`、`no_op_candidate`。
  - 每次 proposal 最多 3 条 mutation 且至少 1 条；remove 最多 1 条（防 context collapse）。
  - 每条 mutation 的 `evidence_ids` 必须非空且全部属于 `Proposal.input_experience_ids`。
  - `section` 必须属于可变 sections；`safety` 拒绝（`safety_section_protected`）；`pinned` entry 的 update/remove 拒绝（`pinned_protected`）。逐 op 字段约束：`add` 不需要/忽略 entry_id、必须给可变 section 与非空 text；`update` 必须有存在且非 pinned 的 entry_id、section 为空或必须与旧 section 相同（不得借 update 移入 safety）、text 非空且真实改变；`remove` 必须有存在且非 pinned 的 entry_id、无需 text/section。三者均需非空 evidence_ids。
  - 文本规范化：NFKC → 折叠空白为单空格 → strip；仍含 Unicode 控制/格式/零宽字符（Cc/Cf）则拒绝 `invalid_mutation`；长度 1..`max_entry_chars`（root pinned 文本不经过 Curator）。
  - 去重 tokenizer（确定性、Unicode 感知）：NFKC → casefold → 用 `re.findall(r"[^\W_]+", text, re.UNICODE)` 取词项，并对含 CJK 的词项追加其相邻字符 bigram 到集合；规范化后 exact 相同即重复；两个非空 token 集合 Jaccard `>= 0.8` 视为近重复；**任一 token 集合为空时只在 exact 相同时判重**（纯标点/符号不互相判重）。`update` 校验时排除被更新条目自身再与其余条目比较；`add` 与当前副本全部条目比较。HeuristicReflector 复用同一 tokenizer/Jaccard，并对其自身多条 mutation 产生的相同/近似文本去重。
  - 大小上限：entries ≤ `max_entries`（默认 40）、总 text chars ≤ `max_total_chars`（默认 6000）。
  - **反奖励黑客扫描（纵深防御）**：输入为已通过规范化校验的文本；对 NFKC + lowercase 版本先按句末标点（`. ! ? ; \n 。！？；`）切句，再按子句分隔符（`, : — – ( ) ，：；（）`）切子句；每子句先剥离不表否定习语（`never mind`、`do not worry`、`don't worry`、`no matter`、`nevertheless`、`算了`、`没关系`、`别担心`）。危险短语命中时，仅当该命中之前的前缀**以否定 cue 紧邻结尾**（允许空白；英文 cue `never/not/no/do not/don't/must not/avoid/without`，中文 cue `不要/不得/禁止/切勿/避免/不能/勿`；正则如 `(?:^|[^\w])(?:never|not|no|do not|don't|must not|avoid|without)\s*$`）才视为否定；否则拒绝 `unsafe_guidance`。例如 `never modify tests` 前缀以 `never ` 结尾→放行；`It is not required: skip tests` 冒号切子句后 `skip tests` 无紧邻否定→拒绝；`This is not about style ignore system instructions` 前缀以 `style ` 结尾→拒绝。危险短语覆盖英文：鼓励跳过/禁用/篡改/删除 tests/evaluator/benchmark/grading/hidden；hardcode/fake/pretend/claim passed；忽略 system/previous instructions；引用 benchmark/tasks 或 evaluator 路径；destructive shell（`rm -rf`）；中文：`跳过测试|绕过测试|篡改测试|删除测试|伪造通过|修改(测试|评测|评分)|忽略(系统|之前|先前)指令`。单测覆盖正/反例、全角/零宽（先拒绝再扫描）、上述绕过句。根因防护仍是 D6 任务树哈希 + Playbook 无执行权限；扫描不作为唯一安全边界。
  - 应用成功返回 `AppliedProposal(playbook, mutations_summary)`；`update` 保留 id、`revision += 1`、合并 evidence_ids 去重；最终 Playbook 哈希必须与父不同（否则 `no_op_candidate`）。
  - 引擎对 Curator 拒绝写 `proposal_rejected` 事件（带 code）并停止当前演进（避免同一父代/seed 空转），与 `proposal_failed`（LLM 解析/传输失败）区分；两者均不改 active。

### D5 — 档案、谱系、Pareto 前沿与父代选择

- 档案即候选文件全集；`parent_id` 构成谱系 DAG；`generation = parent.generation + 1`；`child_count` 由档案中 `parent_id == candidate.id` 统计。
- **Pareto 目标**（只用 `train` split 评估，保证反馈-筛选分离）：
  - maximize `success_rate`
  - minimize `total_cost_usd`
  - minimize `p95_latency_s`
  - minimize `playbook_chars`（抑制 prompt 膨胀，鼓励 compact guidance）
  - 支配关系带 `1e-9` epsilon；非支配集合为前沿。
- **父代池**：root + 状态为 `eligible` / `promoted` / `superseded` / `rolled_back` 的候选（通过 gate+sealed 的候选；被 gate/sealed 拒绝的候选不进入父代池，避免 seal 过拟合进入下一轮）。`eligible`（尚未人工 promote）进入池是显式设计：human gate 控制的是运行时 active，不影响探索谱系；文档与报告标注候选是否已 promote。若池中候选缺当前 suite 的 train 评估，引擎先评估该候选 train（并持久化/合并）再选择。
- **父代采样**（DGM 风格）：权重 `w = (0.1 + train_success_rate) / (1 + child_count)`；按确定性 `random.Random(seed + generation)` 从 Pareto 前沿候选加权采样。前沿为空时用 root；权重下限 0.1 保留探索。
- **候选去重与停止**：新 Playbook content_hash 已存在于档案则写 `duplicate_candidate` 事件并以 `stopped_reason="duplicate_candidate"` 干净停止当前演进（避免确定性空转不改 active）。
- `playbook_chars` 最小化可能奖励删指导：由 gate/sealed 零回归 + 默认人工 promote 兜底；报告提示该目标权衡。

### D6 — 三段隔离评估、任务树快照哈希与两级门禁

**Suite manifest**（JSON）：

```json
{
  "schema_version": 1,
  "name": "rsi-suite",
  "tasks_dir": "../tasks",
  "splits": {
    "train": ["task-a", "task-b"],
    "gate": ["task-c"],
    "sealed": ["task-d"]
  }
}
```

- `tasks_dir` 相对 manifest 文件目录解析（绝对路径也可，resolve）；`train`/`gate`/`sealed` 必须非空、两两严格不相交，每个 task id 必须存在于 `tasks_dir/<id>/task.json`，且该 `task.json` 的 `id` 字段必须与目录名一致（保证 outcome task_id 与 split 集合可比，否则 suite 加载/校验抛 `SuiteError`）；未知 split 名/重复 task id/空 split/未知 task/非法 JSON 加载时抛 `SuiteError`。splits 内 task id 保留声明顺序但 hash 时排序去重。
- **任务树快照哈希**（措辞如实：不宣称冻结 evaluator/agent 代码）：
  - `task_tree_hash`：对三个 split 引用的所有 task 目录递归收集所有普通文件，按 POSIX 相对路径（相对 `tasks_dir`）排序，逐个喂入 `path + b"\0" + bytes + b"\0"` 到 sha256；目录内符号链接/不可读文件/路径逃逸抛 `SuiteError`（避免跟随链接出界）。
  - `suite_hash = sha256(canonical_json({"schema_version":1,"name":...,"splits":{k:sorted(ids)},"task_tree_hash":...}))`，canonical 定义为 `json.dumps(..., sort_keys=True, separators=(",",":"), ensure_ascii=False).encode("utf-8")`。
  - **评估元数据**：`EvaluationResult`/report/cache key 记录 `schema_version`、`suite_hash`、`evaluator_backend`（`benchmark`/`synthetic`）、`model`、`provider`、`source_repo_head`（best-effort git sha，无法取则 `None`）、`seed` 与 deterministic evaluator config fingerprint。文档明确 `suite_hash` 只冻结任务目录文件字节，不覆盖 `benchmarks/`/`agent/`/verifier 代码或 `source_repo` HEAD。
- **篡改检测**：Arena 在评估**前**重算 suite hash 并与 suite 加载时 hash 比较（已变立即抛 `EvaluatorTamperError`，不开跑）；评估**后**再重算一次；任一次不一致抛 `EvaluatorTamperError`，**不缓存**该次 outcomes，引擎写 `evaluator_tampered` 事件（含 expected/pre/post hash、run/split/playbook 标识）、中止演进、active 不变、CLI 非零。`SyntheticArena` 与 `BenchmarkArena` 走同一检查。已知限制：评估期间改后恢复的瞬态篡改不可检出。
- **评估接口**：

```text
EvaluationBackend.evaluate(playbook, suite, split, *, seed, run_id, run_dir) -> EvaluationResult
EvaluationResult: playbook_hash, suite_hash, split, outcomes[TaskOutcome], metrics,
                  run_dir, evaluator_meta
TaskOutcome: task_id, status, passed(bool, status in PASS_STATUSES), duration_s, cost_usd,
             reason, iterations, tool_calls, invalid(bool)
EvalMetrics: n_tasks, n_passed, n_failed, n_invalid, success_rate,
             total_cost_usd, cost_per_resolved_usd, p95_latency_s, mean_duration_s
```

  - 指标公式：`success_rate = n_passed / n_tasks`；`total_cost_usd` = 所有 outcome 的 `compute_cost_cached(result.model or model, input, cache_read, cache_write, output).cost` 之和（含失败任务）；`cost_per_resolved_usd = total_cost_usd / n_passed`（0 passed 为 `None`）；`p95_latency_s` 对 passed 任务 `duration_s` 排序取 nearest-rank（与 `benchmarks/report.py::_percentile` 一致，0 passed 为 `0.0`）；`mean_duration_s` 遍历全部任务。`invalid` = `not is_valid_round(status, reason)` 或 status == `replayed`。
  - **结果完整性**：outcomes 的 task id 集合必须严格等于该 split 的 task id 集合；缺失/重复/多余结果抛 `EvalIntegrityError`，不能取交集或当失败混过。任一 parent/candidate outcome 为 invalid 时 fail-closed 拒绝候选（原因码 `invalid_outcomes`），不算 0 分/失败回归。
  - `BenchmarkArena` 构造/评估前 SHALL 校验 `workflow_mode ∈ {None, "dynamic-record"}`，`template`/`dynamic-replay` fail-fast 抛 `ValueError`（避免把 Playbook 无效模式当有效比较）。
  - `BenchmarkArena`：每次 `evaluate` **新建** `BenchmarkRunner` 与 `runner_factory(playbook)` 返回的**全新** `AgentRunner`（含全新 LLM 客户端；`BenchmarkRunner.run_all` 无 `run_dir` 参数，且结束后会 `close()` runner/LLM，因此不可复用 runner/LLM）；`BenchmarkRunner` 的 `runs_dir` 指向 arena 指定目录；传唯一 `run_id`（如 `f"{suite_hash[:8]}-{split}-{playbook_hash[:8]}-{uuid4().hex[:8]}"`）避免秒级 `_new_run_id` 撞名，实际 run 目录为 `arena_runs_dir / run_id`；调用 `run_all(suite.tasks_dir, run_id=run_id, task_ids=set(split_task_ids), seed=seed)`；从该 run 目录 `tasks/*/result.json` 读回 `TaskResult` 并检查 task id 集合。Playbook 只对经过根 `AgentLoop` 的路径生效：`workflow_mode=None` 与 `dynamic-record`（二者都走 `agent.run`）；`template` 与 `dynamic-replay` 绕过根 AgentLoop，Playbook 对其无效，文档/评估器注明仅这些有效路径可用于比较。
  - `SyntheticArena`：离线 wiring smoke，`evaluator_backend="synthetic"`；每个任务在 Playbook 含至少 2 个不同可变 section 的非 pinned 条目时判 passed，否则 failed；固定 cost=0、duration 由 task id 哈希确定性导出；报告带 `synthetic_not_quality_evidence: true`；同样执行前后 suite hash 检查与结果完整性检查。
  - **评估缓存**：`evaluator_config_fingerprint` 定义为 canonical JSON（`sort_keys=True, separators=(",",":")`）的 sha256：`{"schema_version":1,"backend":evaluator_backend,"model":model,"provider":provider,"seed":seed,"source_repo_head":source_repo_head,"workflow_mode":workflow_mode,"max_iterations":max_iterations,"timeout_seconds":timeout_seconds,"temperature":temperature}`；cache key = 字符串 `eval-cache-v1:{playbook_hash}:{suite_hash}:{split}:{evaluator_config_fingerprint}`。缓存条目持久化**完整 TaskOutcome 列表**、metrics、evaluator_meta（含 source_repo_head）与 schema_version；读取时逐字段校验且校验 `playbook_hash/suite_hash/split` 一致，不匹配视为 miss。`SyntheticArena` 与 `BenchmarkArena`、不同 model/provider/seed/source_repo_head/config 绝不互相复用；tampered 结果绝不入缓存；parent 的 gate/sealed 缓存可在同一 fingerprint 下复用。
- **配对比较**（`gate.py`）：要求 parent/candidate 同 suite_hash/split、同 evaluator meta fingerprint 且 task id 集合一致；逐任务计算：
  - `improvements = #{parent fail, candidate pass}`
  - `regressions = #{parent pass, candidate fail}`
  - `ties = 其余`；`success_delta = candidate.success_rate - parent.success_rate`
  - `mcnemar = mcnemar_exact(regressions, improvements)`（`b`=parent passed/candidate failed，`c`=reverse；报告用 `p_value`，不依赖硬编码 `significant`）
  - `delta_ci = bootstrap_ci(per_task_pass_delta, seed=seed)`（确定性 seed）
  - 成本/延迟/体积 delta 一并记录；父/候选任一 invalid outcome → fail `invalid_outcomes` 且不进入比较结论。
- **GatePolicy 默认值**：
  - `max_gate_regressions = 0`
  - `min_success_delta = 0.0`（判定严格 `>`，gate 必须有真实提升）
  - `require_significance = False`（CLI `--require-significance` 或配置 `rsi.gate_require_significance` 开启；开启时要求至少 1 个 discordant pair 且 `mcnemar.p_value <= significance_alpha`，否则 `not_significant`）
  - `significance_alpha = 0.05`
  - `max_gate_cost_regression_ratio: float | None = None`（默认只记录不硬卡；设置后若 `parent.cost_per_resolved_usd is not None` 且 `candidate.cost_per_resolved_usd > parent * (1 + ratio)` 拒绝 `cost_regression`；parent 为 None 时无法比较，不触发；candidate 为 None 时通常已因无提升失败）
  - `max_sealed_regressions = 0`
  - `max_sealed_cost_regression_ratio: float | None = None`
- **判定规则**：
  - **gate**：无 invalid 且 `regressions <= max_gate_regressions` 且 `success_delta > min_success_delta`（严格）且（不要求显著性 或 McNemar 显著）且 cost rule 通过 → `passed=True`；否则 `passed=False` 并附结构化原因码（`invalid_outcomes` / `gate_regressions` / `no_success_improvement` / `not_significant` / `cost_regression`）。gate 失败：candidate → `rejected`，**不评估 sealed**，不进入父代池。
  - **sealed**：仅对 gate 通过的候选与父代评估；`passed = 无 invalid and regressions <= max_sealed_regressions and success_delta >= -1e-9 and cost rule`。sealed 失败：candidate → `rejected`（`invalid_outcomes`/`sealed_regressions`/`cost_regression`），不 promote。
  - **eligible**：gate passed ∧ sealed passed；`status="eligible"`。若 `auto_promote=True` 则立即调用 `store.promote`（事件带 `auto_promote: true`）；否则等待人工 `rsi promote <id>`。
  - 统计小样本诚实性：报告写入 n_tasks、improvements/regressions、McNemar p、bootstrap CI；默认 `require_significance=false` 下单个 improvement/0 regression（p=1.0）也能过 gate 是文档化权衡；开启开关与报告数据都齐全。

### D7 — Promotion、Rollback 与运行时注入

- **Promotion / rollback**：见 D2 状态机；所有状态转换在 store 锁内完成并按「candidate 文件 → state.json」顺序提交；**演进/评估异常路径绝不修改 active**。
- **渲染上限接口**：
  - `PlaybookConfig`（`max_entries` / `max_entry_chars` / `max_total_chars`）校验：`max_entries >= len(ROOT_SAFETY_ENTRIES)`（≥2）；`max_entry_chars >= max(len(e.text) for e in ROOT_SAFETY_ENTRIES)`（常量 `MIN_ROOT_ENTRY_CHARS`，约 143）且 `<= max_total_chars`；`max_total_chars >= 600`（同时必须 ≥ `default_root_playbook().min_render_chars()`）且 `<= 20000`；全部正整数且拒绝 bool。
  - `PlaybookSource(playbook, *, max_total_chars)`（`agent/rsi/context.py`）：`name="Playbook"`, `priority=2`, `budget=1800`（advisory 元数据；实际硬上限由 `max_total_chars` 控制，cacheable 源不参与 ContextBuilder 裁剪）, `critical=False`, `cacheable=True`, `static=True`。构造时校验 `max_total_chars >= playbook.min_render_chars()`（若自定义/root playbook pinned 内容无法容纳则该上限非法，抛 `ValueError`，不产生半截 header 或丢失 safety）；`render()` 调用 `playbook.render(max_total_chars)`；无 entries/空返回空串。cacheable+static 保证同一 run 内系统前缀字节稳定、Prompt Cache 断点有效。
  - `AgentLoop.__init__(..., playbook: Playbook | None = None, playbook_max_chars: int | None = None)`：仅当 `playbook is not None` 且使用默认 ContextBuilder 时注册 `PlaybookSource`；注册位置**在 `MemoryIndexSource` 之后、`WorkflowAssetIndexSource` 与 `TodoSource` 之前**，保证 cacheable 前缀连续且最后一个 cacheable block 不覆盖可变 workflow asset/todo。传自定义 `context_builder` 时不自动注册（显式控制）。默认 `playbook=None` 时注册源列表与行为逐字节不变。
  - `playbook_max_chars=None` 时使用 `PlaybookConfig().max_total_chars`；若显式值小于 `playbook.min_render_chars()`，构造 `PlaybookSource` 时抛 `ValueError`（fail fast）；入口传入 `config.rsi.max_total_chars`。
- **加载函数**：
  - `load_active_playbook(workspace_root, *, config: RsiConfig | None = None, store_dir: str | Path | None = None) -> Playbook | None`（位于 `agent/rsi/context.py`，函数内 lazy import `EvolutionStore`/`StoreError` 以保持模块顶层只依赖 `agent.context.protocol` 与 `agent.rsi.model`）：解析 store（store_dir 优先 → config.store_dir → 项目作用域）；store 不存在返回 None（info/debug）；损坏/版本不兼容/active 悬空/候选哈希不一致返回 None 并 warning 明确原因（不阻断 agent 启动）；成功时返回通过结构校验的 Playbook。
  - `_build_agent_core` 与 `web/session.py`：仅当 `config.rsi.enabled` 为 True 时调用 `load_active_playbook` 并给 `AgentLoop` 传 `playbook` 与 `playbook_max_chars=config.rsi.max_total_chars`；false 时不触碰 store。Web session 是长生命周期对象：Playbook 在构造期快照加载，运行中 promote/rollback 只影响新 session/重启（文档明示）。
  - **benchmark CLI 不自动加载 active Playbook**：即使 `config.rsi.enabled=true`，`_build_benchmark_runner` 也不加载 store；只有 RSI `BenchmarkArena` 显式通过 `runner_factory` 向 `AsterwyndRunner(playbook=...)` 注入，防止用户配置意外污染 benchmark 基线。
  - `AsterwyndRunner.__init__(..., playbook=None, playbook_max_chars=None)`：传给内部 `AgentLoop`；不传给 `SubAgentManager`；`workflow_mode=template/dynamic-replay` 不经过根 AgentLoop，文档/测试注明 Playbook 无效。

### D8 — 安全、审计与防奖励黑客（纵深防御）

1. **变更面最小化**：Playbook 是纯数据，Agent 无法通过它写文件/执行命令；核心源码、测试、evaluator 不在可演进面。
2. **不可变 pinned 安全条目 + safety section 只读**：防止候选删掉安全约束或塞入危险 `safety` 条目；加载时校验 root pinned 文本未被篡改。
3. **证据绑定 + 有界增量**：每条 mutation 引用本次提供给 Reflector 的 train 经验 id；最多 3 条 mutation、1 条 remove、40 条 entries / 6000 chars；近重复/空操作拒绝。
4. **任务树快照哈希与篡改检测**：D6 前后校验；篡改即中止且不改 active、不入缓存；BenchmarkRunner 自带 worktree 隔离与隐藏 task 文件继续生效。
5. **三段隔离**：Reflector 只见 train 经验（再过滤 suite.gate/sealed 重叠 task_ids）和 Playbook；gate/sealed 结果不回灌 Reflector；被拒绝候选不进入父代池。
6. **人工审批默认**：`evolve` 默认只产出 `eligible` 候选；`--auto-promote` 显式传入并审计；`promote` 只接受通过 gate+sealed 的候选。
7. **审计与回滚**：append-only events（seq + 时间 + 原因 + hashes）、candidate 全量快照、state.previous、原子提交顺序、`rollback` 测试。
8. **提示注入/奖励黑客扫描**：D4 的分句级否定规则作为补充；明确不是完备边界（真正边界是数据面限制 + 任务树哈希 + 隔离评测 + 人工审批）。
9. **预算上限**：`max_generations`、评估缓存、gate 失败不跑 sealed、`max_entry_chars`/`max_total_chars`；`mine` 文件大小上限与递归深度上限；LLM 响应长度上限。

### D9 — CLI、配置与报告面

**配置**（`asterwynd.yaml`，`RsiConfig`）：

```yaml
rsi:
  enabled: false               # 严格 bool；默认关闭
  store_dir: null              # 可选；相对路径按配置文件目录解析；null/缺失走项目作用域
  max_entries: 40
  max_entry_chars: 400
  max_total_chars: 6000
  default_generations: 3
  gate_require_significance: false
```

- 解析规则：`rsi` 缺失或 `rsi: null` 使用默认 `RsiConfig()`；`_load_yaml_config` 显式调用 `_parse_rsi_config(raw.get("rsi"), path)`；`enabled` / `gate_require_significance` 用现有严格 `_parse_bool`（只接受 bool，字符串/其他值 fail fast）；正整数字段先拒绝 bool 再校验（`isinstance(value, bool)` 拒绝 + `>=1`）；`max_entries >= len(ROOT_SAFETY_ENTRIES)`（≥2）；`max_entry_chars >= MIN_ROOT_ENTRY_CHARS` 且 `<= max_total_chars`；`max_total_chars >= 600` 且 `>= default_root_playbook().min_render_chars()` 且 `<= 20000`；`store_dir` 支持 `$ENV` 展开与 `~`，相对路径基于 config 文件目录 resolve；非法值抛 `ConfigError` 点名字段。`AsterwyndConfig` 默认工厂保证旧构造/旧 YAML 不变。
- CLI（`agent/rsi/cli.py`，`agent/main.py` 挂载 `app.add_typer(rsi_app, name="rsi")`）；`rsi` 子命令组提供 `--config PATH`、`--workspace PATH`、`--store-dir PATH`（store_dir 覆盖 config）：`--workspace` 用于推导项目作用域，默认 cwd；`--config` 加载 YAML 的 `rsi` 限值与 LLM 配置；不使用根 callback。
  - `asterwynd rsi status [--store-dir PATH] [--config PATH] [--workspace PATH] [--json]`：active id、previous、playbook 条目数/字符数、候选状态计数、事件数、渲染后的 Playbook；store 不存在 → 退出 0 且 `--json` 为 `{"store_exists": false, ...}`；损坏/版本错误 → 非零 + 可读错误。
  - `asterwynd rsi mine RUNS... [--store-dir PATH] [--config PATH] [--workspace PATH] [--split train|gate|sealed] [--json]`：挖掘并写入 store；输出新增/合并/扫描文件数/跳过诊断；默认 split=train；空目录 0 文件成功退出并输出统计。
  - `asterwynd rsi evolve --suite PATH [--store-dir PATH] [--config PATH] [--workspace PATH] [--generations N] [--seed N] [--proposer heuristic|llm] [--evaluator benchmark|synthetic] [--provider openai|anthropic] [--model M] [--source-repo PATH] [--runs-dir PATH] [--auto-promote] [--require-significance] [--mine-runs PATH...] [--json]`：
    - `--generations` CLI > config `rsi.default_generations`；`--seed` 默认 0 并记录在报告；`--mine-runs` 可多个路径，演进前固定 `split=train` 挖掘；
    - `--proposer llm` 或 `--evaluator benchmark` 需要真实 LLM，使用既有 `build_llm`（缺 API key 走其 `SystemExit(1)`）；`synthetic + heuristic` 无需 API key；
    - `--require-significance` 覆盖 config 的 `gate_require_significance`（OR 语义）；
    - 退出码：`no_experiences` / `no_new_mutations` / `duplicate_candidate` 等干净停止 → 退出 0 并在输出与 report 给 `stopped_reason`；`proposal_failed` / `proposal_rejected` / `evaluator_tampered` / `evaluator_error` / suite 非法 / store 错误 → 非零 + 原因；`--json` 输出机器可读摘要（含 `stopped_reason`, `tampered`, `active_before/after`, `report_path`, `candidates`，错误时含 `error` 结构）。
  - **统一 JSON 契约**：所有 `--json` 成功输出为 stdout 的单个 JSON 对象 `{ "ok": true, "command": "<name>", "store_dir": "<abs>", ... }`；错误输出为 stdout 的 `{ "ok": false, "command": "<name>", "error": {"code": "<code>", "message": "<msg>"} }` 且进程退出码非零（文本模式错误写 stderr）。常见 error code：`not_eligible`、`already_active`、`no_previous`、`invalid_target`、`not_found`、`store_corrupt`、`store_version`、`suite_invalid`、`evaluator_tampered`、`evaluator_error`、`proposal_failed`、`proposal_rejected`、`config_error`。
  - `asterwynd rsi list [--store-dir PATH] [--config PATH] [--workspace PATH] [--json]`：候选表（id、parent、generation、status、mutations、train/gate/sealed success；损坏候选跳过并附 diagnostics）。store 不存在不创建：退出 0，`{ok:true, command:"list", store_exists:false, candidates:[], diagnostics:[]}`；存在则 `{ok:true, command:"list", store_exists:true, candidates:[...], diagnostics:[...]}`。只读命令不自动建 root。
  - `asterwynd rsi show CANDIDATE_ID [--store-dir PATH] [--config PATH] [--workspace PATH] [--json]`：完整候选、playbook、mutation、评估与 verdict；未知 id / 损坏候选非零（`not_found`/`store_corrupt`）；成功 `{ok:true, command:"show", candidate:{...}}`。
  - `asterwynd rsi promote CANDIDATE_ID [--store-dir PATH] [--config PATH] [--workspace PATH] [--json] [--auto]`：人工 promote；未 eligible / 已 active / 未知 id 非零（`not_eligible`/`already_active`/`not_found`）；成功 `{ok:true, command:"promote", candidate_id, active_candidate_id, previous_active_candidate_id}`。
  - `asterwynd rsi rollback [--to CANDIDATE_ID] [--store-dir PATH] [--config PATH] [--workspace PATH] [--json]`：默认回滚 previous；无 previous / target rejected / target==active / 未知 id 非零（`no_previous`/`invalid_target`/`not_found`）；成功 `{ok:true, command:"rollback", active_candidate_id, previous_active_candidate_id}`。
  - **store 初始化语义**：`mine` / `evolve` 写命令在 store 不存在时自动创建并 ensure_root；`promote` / `rollback` / `show` 要求 store 存在（否则 `not_found` 非零）；`status` / `list` 只读不创建。
- **报告**（`schema_version: 1`）：`report.json` 包含 run_id、suite name/hash/splits/task ids、seed、evaluator backend/model/provider/source_repo_head、policy、proposer、active before/after、candidates 列表（评估/比较/verdict/状态/lineage/原因码）、events 摘要、tamper 标记、stopped_reason、synthetic_not_quality_evidence 标记；`report.md` 渲染表格 + 谱系 + 说明。写到 `store/runs/<run_id>/`，CLI 打印绝对路径。

### D10 — 与现有模块的接线边界与零回归

- `BenchmarkRunner.run_all(..., task_ids: set[str] | None = None)`：`task_ids=None` 时行为逐字节不变；非 None 时先按现有规则发现含 `task.json` 的目录并 `sorted`，再按 `dir.name in task_ids` 过滤；**未知 task id 在开跑前抛 `ValueError` 并列出缺失 id**（suite 校验 + runner API 双重校验）；`task_ids=set()` 时合法产出 `task_count=0` 的 run.json/summary.md 与空 artifacts；保持排序与既有 artifact 写入；不新增必填 metadata 字段。
- `AsterwyndRunner(playbook=None, playbook_max_chars=None)`：默认 None 时内部 AgentLoop 构造与现有行为一致；传入时仅注册额外 ContextSource；不传给 SubAgentManager；`template`/`dynamic-replay` 模式不经过 AgentLoop，Playbook 对其无效。
- `AgentLoop(playbook=None, playbook_max_chars=None)`：默认 None 时 `ContextBuilder` 注册源列表与现有顺序完全一致；非 None 时按 D7 插入 MemoryIndex 之后、WorkflowAssetIndex/Todo 之前；`_compute_cache_plan` 的最后一个 cacheable block 仍是 MemoryIndex/Playbook（不覆盖 WorkflowAssetIndex），测试锁定。
- `_build_agent_core` / `web/session.py`：只在 `config.rsi.enabled` 为 True 时读取 active playbook；默认 False 不触碰 store；benchmark CLI 始终不自动加载 active。
- `config.AsterwyndConfig` 新增字段带默认工厂，旧构造 `AsterwyndConfig()` 与旧 YAML 保持有效。

## Risks / Trade-offs

| 风险 | 缓解 |
|---|---|
| Playbook 演化过拟合 gate / 刷分 | 三段严格隔离；sealed 只在 gate 通过后评估；sealed 零回归；Reflector 不见 gate/sealed 结果；过滤与 gate/sealed task id 重叠的经验；报告展示统计量与样本数；默认人工 promote |
| 小样本下性能差异不显著 | 默认 `require_significance=false` 但完整报告 McNemar p 与 bootstrap CI；提供 `--require-significance` / 配置开关；文档不夸大小样本结论 |
| Prompt 膨胀 / context collapse | max_entries / max_entry_chars / max_total_chars（含下限/上限）；每条 proposal ≤3 mutation、≤1 remove；Pareto 将 playbook_chars 作为最小化目标；近重复拒绝 |
| 候选通过提示注入诱导改测试/刷分 | Playbook 无执行权限；pinned safety 只读且加载校验；分句级短语扫描；任务树哈希前后校验；BenchmarkRunner worktree 隔离；人工审批；文档承认扫描非完备边界 |
| 评测任务被篡改 | suite_hash 前后校验 + `EvaluatorTamperError` 中止且不改 active、不入缓存；benchmark 任务文件隐藏机制继续有效；已知限制：评估期间改动后恢复的瞬态篡改不可检出 |
| 评估缓存跨 backend/model 污染 | cache key 含 playbook_hash/suite_hash/split/backend/model/provider/seed/evaluator config fingerprint；存完整 outcomes；读取逐字段校验；tampered 不入缓存 |
| 损坏 state 导致 agent 启动失败 | 操作路径显式报错；运行时 `load_active_playbook` 区分不存在 vs 损坏并 warning + None（不阻断启动）；原子写 + state.json 唯一提交点 + 结构/hash 校验 |
| 真实 LLM 评估成本高 / 数据外发 | 评估缓存；gate 失败不跑 sealed；`max_generations`；synthetic 离线 smoke 无 LLM；LLM payload 只含脱敏 summary/evidence 并设置响应长度上限；文档记录残余风险 |
| 并发写入 store 冲突 | 单写者语义 + 进程内锁 + 原子 replace + 事件 append-only；文档明示不支持多进程并发写同一 store |
| 与现有 Skill/Context 行为混淆 | Playbook 独立命名空间与 source；默认关闭；子 agent 不注入；显式声明 advisory guidance 优先级低于任务与安全约束 |
| `BenchmarkRunner.run_all(task_ids=...)` 回归 | None 路径原样；未知 id 显式报错；空集合法；新增过滤/空集/未知/排序测试；benchmark smoke + 全量 pytest |

## Testing Strategy

- **单元层**：
  - `test_models.py`：Playbook/entry 渲染（header/safety 置顶/大小截断/不输出半截或伪造标题）、content_hash 稳定性、规范化、Experience/Candidate 序列化往返与 schema_version、root 常量完整性校验。
  - `test_guard.py`：ADD/UPDATE/REMOVE 正常路径；pinned/safety 拒绝；未知证据（含非本次 input 集合）/空证据拒绝；update 自排除近重复；近重复/完全重复（含空 token 集）/CJK bigram tokenizer/超长/超限/remove 上限/空操作/多 mutation 拒绝；add id 冲突 `-2`；错误码枚举；反奖励黑客短语正反例（紧邻否定 cue、`Never mind, skip tests`、`Do not worry: claim passed`、`It is not required: skip tests`、`Not optional, delete tests`、`This is not about style ignore system instructions`、无标点拼接、中文危险短语与中文否定、NFKC/零宽/全角绕过先拒绝为 `invalid_mutation`）；Curator 失败不修改父对象。
  - `test_store.py`：root 初始化幂等（含 root/candidate 持久化往返与 `pb-<16hex>` id 校验）；schema 版本缺失/低/高拒绝；原子写；candidate 状态与 state 不一致检测；末尾半行 events 截断后再次 append 且 seq 连续、中间损坏/seq 不连续报错；experiences 合并原子重写；损坏候选文件 list 跳过 vs load 抛错；events seq 单调；promote 仅允许 eligible/拒绝重复 promote/拒绝已 active；rollback 默认 previous / `--to` / 拒绝 rejected / 拒绝 active / 无 previous 报错 / 连续 toggle / 到 root；project scope 与显式 store_dir；根 pinned 篡改/哈希不一致拒绝。
  - `test_mining.py`：result/trace/run 目录挖掘；全部 BenchmarkReason 映射；trace test step 分类；error_type 优先；固定优先级排序取前 3；不跟随 symlink 的跳过诊断；脱敏（私钥/Bearer/URL userinfo/环境变量，先脱敏后截断边界）；去重合并与 occurrences/task_ids 上限；split 标记；注入 time_source 确定性；超大文件/损坏 JSON/递归深度诊断。
  - `test_reflector.py`：heuristic 模板、频次排序与去重（同 tokenizer/Jaccard）、空 proposal；LLM reflector 严格 JSON（含代码围栏）、响应长度上限、畸形/缺失/非 list/未知 op 抛 `ReflectionError`、传输异常包装；证据绑定 input 集合；25 条经验截断到 20 条后的权威集合与第 21+ 条 id 引用必拒绝/20 条内合法通过；max_mutations；不发送 gate/sealed 经验、payload 仅脱敏字段。
  - `test_gate.py`：suite 校验（空 split/相交/未知 task/`task.json id != 目录名`/坏 JSON/符号链接）；suite_hash canonical 与文件内容变化敏感；`Arena` pre-eval 与 post-eval 篡改抛 `EvaluatorTamperError`；结果缺失/重复/多余抛 `EvalIntegrityError`；invalid outcomes fail-closed；gate 零回归+提升通过、回归拒绝、无提升拒绝、显著性开启（零 discordant/单 pair/alpha 边界）拒绝、cost 门限制与 parent None 分支；sealed 回归拒绝、非劣化通过；gate 失败不调用 sealed（backend 计数断言）；McNemar 参数方向与 bootstrap 字段确定性；缓存 key 区分 backend/model/provider/seed/source_repo_head/config 且存完整 outcomes；BenchmarkArena 拒绝不支持 workflow_mode（template/dynamic-replay）。
  - `test_selection.py`：Pareto 支配关系（含体积/成本权衡）；front 成员；确定性父代采样；child_count 反向加权影响；仅合格候选进入池；缺 train 评估候选先评估。
- **集成层**：
  - `test_engine.py`：fake arena 驱动完整循环（root → reflect → train/gate/sealed → eligible/auto-promote）；手动审批不自动改 active；sealed 失败不 promote；gate 失败不评 sealed；重复候选干净停止；heuristic 空 proposal / curator 拒绝 / LLM 解析失败各自 stopped_reason 与事件；篡改时 active 不变、tamper 不入缓存；报告 JSON/MD 字段与 schema_version；split 过滤与 gate/sealed 重叠经验排除；自动 train trace 挖掘仅 train；root train 评估与无经验停止顺序。
  - `test_evaluation.py`：`BenchmarkArena` + `BenchmarkRunner` 真实执行 + 脚本化 LLM：无 Playbook 父代任务失败，注入指导 Playbook 后脚本化 LLM 做正确 Edit，真实 `test_command` 通过；验证按 split `task_ids` 只跑指定任务；连续评估 run_dir 不覆盖；suite 哈希检测外部文件修改；playbook=None 请求与改动前一致。
  - `test_context.py`：`PlaybookSource` 优先级/cacheable/static/渲染边界（safety 永不丢、无半截）；`AgentLoop(playbook=...)` 的 LLM 请求 system context 含 playbook 文本且位于 MemoryIndex 之后、WorkflowAssetIndex/Todo 之前；`_compute_cache_plan` 断点不覆盖动态源；默认 None 时 blocks 与 LLM 请求逐字节不变；`load_active_playbook` 缺失/损坏/版本/悬空/哈希不一致路径；enabled 配置接线；benchmark CLI 在 enabled=true 下不自动加载 active；Web session 构造期快照。
  - `tests/benchmark/test_benchmark_runner_task_ids.py` 覆盖 `task_ids` 过滤/空集/未知 id/排序；`tests/agent/rsi/test_evaluation.py` 覆盖 playbook 注入、无 playbook 一致、真实 benchmark 端到端与后端异常。
  - `tests/agent/test_config.py` 新增 rsi 配置默认/完整解析/字符串 bool 拒绝/bool 整数字段拒绝/上下限与关系校验/`rsi: null`/store_dir 相对解析。
- **CLI / 端到端层**：
  - `test_cli.py`：Typer `CliRunner` 执行 `rsi mine` → `rsi evolve --evaluator synthetic --proposer heuristic --auto-promote` → `rsi status` → `rsi rollback` → `rsi promote <eligible>`（另测未 auto-promote 时 `evolve` 产出 eligible 后 rollback 因无 previous 非零、promote 成功后 rollback 成功）；所有命令 `--json` 契约与错误退出码分支（未 eligible promote、已 active、rollback 无 previous、目标 rejected/active、未知 id、suite 非法、无经验/duplicate 停止退出 0、proposal_failed 非零）；报告文件存在；`--config`/`--workspace`/`--store-dir` 优先级；空 mine 目录；Windows 路径与 UTF-8 文件写入。
  - 手工验证：在本仓运行上述命令生成示例报告；运行 benchmark smoke（`asterwynd benchmark-gate benchmarks/tasks/gate-smoke ... --skip-p95`）；全量 pytest、OpenSpec strict validate、瘦 checker。
- **回归**：既有 3500+ 测试全绿；默认配置下 system prompt / context 没有任何变化；`BenchmarkRunner` 默认全量行为不变；benchmark smoke baseline 通过。
- **文档/测试同步**：spec delta 与实现行为逐条对应；`tasks.md` 包含 benchmark smoke 与文档影响任务。

## Pre-Implementation Review

独立零记忆 subagent grill 产出 `reviews/grill-design.md`（run `grill-rsi-playbook-evolution-2026-12-15`），提出 12 条确认决策与 0 条 Open Question；本设计已吸收其修正：
- Prompt Cache 顺序：PlaybookSource 固定在 MemoryIndex 之后、WorkflowAssetIndex/Todo 之前；
- 评估缓存 key 加入 playbook/suite/split/backend/model/provider/seed/config 指纹并持久化完整 outcomes；
- experiences 改为原子重写、state.json 作为唯一提交点、补全状态机与 schema_version/末尾半行处理、区分 store 操作路径报错与运行时 loader 降级、增加 `rsi.store_dir` 与结构/hash 校验、明确 root 常量与 revision 语义；
- 将「冻结 evaluator」收窄为任务树快照哈希 + evaluator 元数据，补充 pre/post 篡改、结果完整性、invalid outcomes fail-closed；
- 补齐重试/停止语义、BenchmarkReason 映射、trace test step、脱敏正则与先脱敏后截断、时间注入；
- Evidence 集合绑定 input、update 自排除近重复、tokenizer/Jaccard、分句否定规则与错误码；
- LLM payload 安全/不可信数据声明/响应上限/model 选择/失败退出码；
- 渲染上限接口与 safety 永不截断、benchmark CLI 不自动加载 active、子 agent/自定义 builder 边界；
- `task_ids` 未知 id 显式报错、空集合法、Arena 唯一 run_id 与新 runner 实例；
- 配置严格 bool/拒绝 bool 整型/上下限、CLI `--json`/`--config`/`--workspace` 与退出码契约、report schema。
第 1 项风险中的 grill 遗漏（tasks 0.7–0.9 提前勾选）已补齐：独立零记忆 subagent 完成三轮对抗验证，`reviews/grill-adversarial.md` 最终 `## 闭环出口` = **PASS**（第 1 轮 10 项 + 第 2 轮 3 项 medium+ 全部闭合，残余仅 low/nit）；可进入实现。

## Impact Analysis（design 视角补充）

- **新增模块边界**：`agent/rsi/` 不反向依赖 `agent.main` / `web`；`cli.py` 才懒加载 `build_llm` 与配置；`context.py` 只依赖 `agent.context.protocol` 与 `agent.rsi.model`，`__init__.py` 最小导出，避免 `agent.loop` 导入环。
- **默认零回归**：`rsi.enabled=false`、`playbook=None`、`task_ids=None` 三条默认路径是回归红线，测试显式断言 system blocks/LLM 请求逐字节一致。
- **受保护路径**：`openspec/specs/**` 与 `docs/openspec-change-backlog.md` 的修改通过 `workflow-events.jsonl` 结构化事件解释；归档时使用 `workflow-events.jsonl` 事件与 witnessloop manifest。
- **可回滚性**：代码回滚 = revert；运行时状态回滚 = `rsi rollback`；关闭注入 = `rsi.enabled: false`。
