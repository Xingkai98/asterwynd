# Building Review: rsi-playbook-evolution

## Reviewer

- run id: `building-review-rsi-playbook-evolution-2026-12-15`
- time: 2026-12-15
- scope: 独立零记忆审阅 `openspec/changes/rsi-playbook-evolution/`（proposal / design / tasks / spec deltas）与当前工作区实现及测试，覆盖任务与规格对齐、正确性与边界、测试质量、安全与防奖励黑客、文档影响与可维护性。只读审阅，不修改源码；仅写本报告。
- commands run:
  - `uv run pytest tests/agent/rsi tests/agent/test_config.py tests/benchmark/test_benchmark_runner_task_ids.py tests/benchmark/test_asterwynd_runner.py tests/agent/test_context_cache.py -q` → 222 passed
  - `uv run python scripts/check_openspec_artifacts.py --base-ref origin/master --require-base` → passed
  - `npx --yes @fission-ai/openspec@1.4.1 validate --all --strict` → 30 passed, 0 failed
  - `git diff --check` → clean
  - 只读 `uv run python` 探针：mining 脱敏/分类、suite path escape、heuristic 模板相似度

## 任务逐项验证

说明：`tasks.md` 目前仅 0.x 勾选，1.1–12.5 全部仍为 `[ ]`（见 BR-14）。以下按 deliverable 实际实现与测试逐节核验，而非按勾选状态。

- **0. 立项、调研与设计 — 是**
  - 0.1：proposal 关联 issue #349（`proposal.md:3`）。
  - 0.2：`## Reference Implementation Research` 含 full 档 status/reason/RQ/findings/design impact（`proposal.md:84-102`）。
  - 0.3/0.4：proposal 与 design（D1–D10 / Risks / Testing Strategy / Impact Analysis）完整（`design.md:1-397`）。
  - 0.5：四份 spec delta 存在（`openspec/changes/rsi-playbook-evolution/specs/**/spec.md`）。
  - 0.6：backlog 登记且 `workflow-events.jsonl` seq 2 解释事件存在（`docs/openspec-change-backlog.md:120-122`）。
  - 0.7/0.8/0.9：`reviews/grill-design.md`（12 条 Confirmed Decisions，Open Questions 无）、`reviews/grill-adversarial.md` 出口 PASS、design 含 `## Pre-Implementation Review`（`design.md:377-390`）。
- **1. 数据模型与护栏 — 是（有测试质量缺口 BR-13）**
  - `model.py` 实现 Playbook/Entry/Mutation/Proposal/Experience/Candidate/TaskOutcome/EvalMetrics/EvaluatorMeta/EvaluationResult/PlaybookConfig、content_hash、normalize/tokenizer/Jaccard、有界 render、root pinned safety 与 validate_structure；`guard.py` 实现顺序应用、证据绑定、pinned/safety、大小/条数/remove 上限、近重复、unsafe scan。对应 `test_models.py`、`test_guard.py`。
- **2. 持久化 Store — 是**
  - `store.py` 实现项目作用域/显式 store_dir、schema 版本校验、原子写、root 初始化、state/candidate/experiences/events 读写、promote/rollback 状态机、事件 seq 连续与末尾半行截断/修复。`test_store.py` 覆盖 root 幂等、版本拒绝、promote/rollback、toggle、dangling、损坏候选、半行修复、中间损坏/seq gap、experience 合并。
- **3. 经验挖掘 — 部分（BR-01 / BR-02 / BR-06 相关）**
  - `mining.py` 实现目录/文件遍历、失败分类、脱敏、去重统计、符号链接/大小/深度防护、split 标记；`test_mining.py` 覆盖分类、脱敏、合并、损坏/超大/symlink、时间注入。但 evidence/subject 脱敏与有界性有 high 缺口（BR-01），tool_result error_type 优先级有偏差（BR-02）。
- **4. Reflector（Heuristic + LLM） — 是（BR-07 防御纵深缺口）**
  - `reflector.py` 实现 HeuristicReflector 模板映射/去重/空 proposal；LLMReflector 严格 JSON（含围栏）、响应上限、传输异常包装、20 条截断与 input_experience_ids。`test_reflector.py` 覆盖主要路径；缺少 gate/sealed 不得发送的反射器级测试（BR-07）。
- **5. 三段 Suite、Arena 与门禁 — 部分（BR-03 / BR-05 / BR-06）**
  - `suite.py`、`evaluation.py`、`gate.py` 实现 manifest 校验、task-tree/suite hash、pre/post 篡改检测、结果完整性、invalid outcome fail-closed、缓存指纹隔离、Metrics、BenchmarkArena/SyntheticArena、配对比较/McNemar/bootstrap/gate/sealed 规则。`test_gate.py` 覆盖 suite 校验、篡改、完整性、缓存隔离、gate/sealed 规则。存在 suite task id 路径逃逸未拒绝（BR-06）、gate 未校验 evaluator meta 一致性（BR-03）、benchmark CLI 有效模型未进入缓存指纹（BR-04）。
- **6. 档案选择与演进引擎 — 是（BR-05 异常处理缺口）**
  - `selection.py` 实现 Pareto 支配/前沿、确定性加权父代采样、child_counts；`engine.py` 实现 root 评估、train 自动挖掘（仅 train）、经验重叠过滤、反射→Curator→candidate 落盘→train/gate/sealed→eligible/auto-promote、报告 JSON+MD。`test_selection.py` / `test_engine.py` 覆盖主路径、拒绝、tamper、auto-mine 仅 train、报告字段。后端非预期异常未转为 `evaluator_error`（BR-05）。
- **7. 运行时上下文注入与配置 — 是（BR-08 / BR-09 轻微）**
  - `context.py` PlaybookSource（P2/cacheable/static/bounded）、load_active_playbook；`agent/loop.py` 默认 builder 在 MemoryIndex 后、WorkflowAssetIndex/Todo 前注册；`agent/config.py` RsiConfig/解析校验/示例 yaml；`agent/main.py` 与 `web/session.py` 仅 enabled 时加载；`test_context.py`、`tests/agent/test_config.py`、`test_wiring.py` 覆盖。空 playbook 构造校验与 spec 有轻微偏差（BR-08）。
- **8. Benchmark 集成 — 是（文件路径记录偏差 BR-14）**
  - `BenchmarkRunner.run_all(task_ids=...)` 过滤/未知 id 抛 ValueError/空集合法/None 兼容；`AsterwyndRunner(playbook=...)` 透传内部 AgentLoop 且不传给 SubAgentManager；`test_benchmark_runner_task_ids.py`、`test_evaluation.py` 覆盖。注意 task 8.3/proposal A7 指向的 `test_benchmark_runner.py` / `test_asterwynd_runner.py` 实际未新增对应用例（改动落在新文件与 `test_evaluation.py`）。
- **9. CLI 与端到端验证 — 是（BR-05 / BR-11）**
  - `agent/rsi/cli.py` 实现 status/mine/evolve/list/show/promote/rollback、JSON 契约与退出码；`test_cli.py` 覆盖主流程、只读、错误分支与 config/store-dir 优先级。后端异常未 JSON 化（BR-05），`list` 缺设计字段（BR-11）。
- **10. 文档影响 — 部分（BR-09 / BR-10）**
  - README/README_EN 均新增 RSI 章节与命令；architecture/development-guide/interview 文档与 Q16 存在；受保护路径 `workflow-events.jsonl` seq 3–6 覆盖新建 self-improvement spec 与三份 spec 更新。README 中英文表格行未完全同步（BR-09）；部分文档事实与缺失 template/dynamic-replay 说明（BR-10）。
- **11. 独立审阅闭环与验证 — 部分**
  - 本次为 building review 首轮，发现 medium+ 需修复；targeted pytest、瘦 checker、OpenSpec strict validate 通过；全量 pytest 与 benchmark smoke 本审阅未运行（任务 11.2/11.5 未验证）。
- **12. 归档与 PR — 未执行（符合 pre-archive 阶段）**
  - 尚未归档、backlog 未移除、未建 PR、issue 未关闭；归档前需先把已实现任务勾选并修复本报告 medium+ 项。

## 审阅发现

### BR-01 [high] 经验挖掘 evidence/subject 绕过密钥脱敏与长度上限

- **文件/行**: `agent/rsi/mining.py:137`（unknown reason 的 `subject` 直接存 `reason_lower[:80]`）、`:141-177`（tool evidence 直接存 `tool`/`status`/`error_type`，无脱敏无截断；仅 excerpt 走 `_bounded`）、`:214-231`（test evidence `command` 直接存原文，无脱敏无截断）、`:429-439`（result evidence `status`/`reason` 直接存原文，无脱敏无截断）、`:443-455`（`_make_record` 原样接收 evidence）。
- **违反**: `openspec/changes/rsi-playbook-evolution/specs/self-improvement/spec.md:5` 与 `:37-42`（对 summary 与 evidence 先脱敏后截断；输出 SHALL NOT 包含原始密钥片段）；`design.md:154-155` 定义 summary/evidence 均先脱敏再截断。
- **失败场景/复现**（已用只读探针验证）:
  - `trace.json` 的 test step `command = "API_KEY=sk-abcdefgh12345678 pytest -q"` → `ExperienceRecord.evidence` 含 `{"kind":"test","command":"API_KEY=sk-abcdefgh12345678 pytest -q",...}`，原始 `sk-...` 密钥完整落盘。
  - `result.json` 的 `reason = "sk-abcdefgh12345678" + "x"*500` → evidence 中 `reason` 无界保存（>500 字符，且含原始密钥），同时 `ExperienceRecord.subject` 也为 `"sk-abcdefgh12345678xxxx..."`（含原始密钥）。
  - 这些 evidence 还会被 `LLMReflector` 放入 user payload 发往外部 LLM（`reflector.py:221-229`），违背「payload 只允许脱敏字段」的既定缓解。
- **必需修复**: 对所有进入 `ExperienceRecord` 的派生字符串字段（summary、evidence 的每个 string 值、subject）统一先 `redact_secrets` 再做长度上限截断；structured evidence 仅保留有界字段（如 `reason` 截断、`command` 脱敏+截断、`tool`/`error_type`/`status` 截断）；`subject` 不得保存未脱敏的原始 reason（或对 reason 先脱敏再截断）。补回归测试：test command 含密钥、result reason 含密钥且超长、断言 evidence/subject 均不含原始密钥且超长字段被截断。

### BR-02 [medium] `tool_result` 失败分类未优先使用 `data.error_type`

- **文件/行**: `agent/rsi/mining.py:141-161`。第 149-155 行把 `"permission denied" in obs_lower` 与 `error_lower` 并列（观察文本覆盖 error_type）；第 156 行 `elif error_lower == "timeout" or "timeout" in obs_lower` 同样让 observation 子串覆盖非 timeout 的 error_type；第 142/155/158/161 行 `tool_name = str(data.get("tool_name") or "tool")` 使 `subject = tool_name or error_type or "tool"` 永远得到 `"tool"`，error_type 回退实际不可达；observation 使用任意位置子串而非「文本前缀兜底」。
- **违反**: `specs/self-improvement/spec.md:21`（tool_result 分类 SHALL 优先使用 `data.error_type`）；`design.md:152`（其他非空 error_type 或 error 状态 → tool_error，subject=tool_name 或 error_type；文本前缀判断仅作兜底）。
- **失败场景/复现**（已用只读探针验证）:
  - `trace.json` tool_result data `{"tool_name":"Bash","status":"error","error_type":"parse_error","observation":"will retry after timeout"}` → 被分类为 `failure_mode="timeout"`，期望 `tool_error`（subject 应为 `Bash` 或 `parse_error`）。这改变了 signature/经验分组与优先级（timeout 优先级高于 tool_error），并可能掩盖真实 tool error 分布。
  - 缺 `tool_name` 且 `error_type="parse_error"` 时 subject 固定为 `"tool"`，未按设计回退 error_type。
- **必需修复**: 先按非空 `error_type` 映射（`permission_denied|approval_denied|approval_unavailable`、`timeout`，其余非空 `tool_error`），仅当 `error_type` 为空时才用 observation 前缀/文本兜底；`tool_name` 缺失时 subject 回退到 `error_type`；补 `error_type` 与 observation 冲突用例和 subject 断言测试。

### BR-03 [medium] 配对比较 / 门禁未校验 parent/candidate evaluator meta 一致性

- **文件/行**: `agent/rsi/gate.py:135-151`（`compare_evaluations` 只比较 `suite_hash`/`split`/task id 集合，未比较 `evaluator_meta`）。
- **违反**: `design.md:252`（配对比较要求 parent/candidate 同 suite_hash/split、同 evaluator meta fingerprint 且 task id 集合一致）；与 `specs/self-improvement/spec.md:172-181` 的评估隔离/防污染目标直接相关。
- **失败场景/复现**: 直接调用公共 API `compare_evaluations(parent, candidate)`：构造相同 suite_hash/split/task ids 的两个 `EvaluationResult`，parent 为 `backend="synthetic"`（或 `model="model-a"`），candidate 为 `backend="benchmark"`（或 `model="model-b"`），`compare_evaluations` 正常返回 improvements/regressions，`judge_stage` 可据此给出 `passed=True`。Engine 当前因统一 `arena.meta` 间接避免，但公共门禁 API 与缓存重建路径均未强制该契约，也无对应测试。
- **必需修复**: `compare_evaluations`（及 `judge_stage`）校验 `parent.evaluator_meta.config_fingerprint == candidate.evaluator_meta.config_fingerprint`，并校验 backend/model/provider/seed/source_repo_head 一致，否则抛 `EvalIntegrityError`；补跨 backend/跨 model 拒绝测试。

### BR-04 [medium] benchmark CLI 路径未把有效模型写入 evaluator meta / 缓存指纹，导致跨模型复用缓存

- **文件/行**: `agent/rsi/cli.py:271-292`（`runner_factory` 调 `build_llm(provider, model, ...)`，但传给 `BenchmarkArenaBackend` 的 `model=model or ""`）；`agent/main.py:102-107`（`build_llm` 在 `model is None` 时读取 `ASTERWYND_MODEL`，否则沿用 provider 默认）；`agent/openai_llm.py:22` 默认 `"gpt-4"`，`agent/anthropic_llm.py:134` 默认 `"claude-sonnet-4-20250514"`；`agent/rsi/evaluation.py:101-124` fingerprint 使用 `meta.model`。
- **违反**: `specs/self-improvement/spec.md:172-181`（缓存 fingerprint 覆盖 model 且不同 model/config 之间 SHALL NOT 复用结果）；`design.md:251`。
- **失败场景/复现**:
  1. 同一 store/suite/playbook/seed/provider（不传 `--model`），第一次 `ASTERWYND_MODEL=gpt-4o asterwynd rsi evolve --evaluator benchmark --proposer heuristic` 评估并缓存；第二次 `ASTERWYND_MODEL=o3-mini` 执行同样命令。
  2. 两次 `BenchmarkArenaBackend.meta.model` 都是 `""`，`evaluator_config_fingerprint` 相同，cache key 相同 → 第二次直接命中第一次缓存，不执行新模型评估，gate/sealed 结论被跨模型复用。实际 `TaskResult.model` 是真实模型（runner_factory 用 `getattr(llm, "model", ...)`），但缓存元数据记录为 `""`，报告也失真。
- **必需修复**: 在构造 `BenchmarkArenaBackend` 前解析有效模型（例如构造/探测 LLM 并取其 `.model`，或封装 resolver 传入 backend 使 `meta_fields()["model"]` 为实际模型），并让 CLI 的 `--model`/args 记录与 `AsterwyndRunner` 一致；补不同有效模型（含 env 路径）产生不同 cache key、不复用结果的测试。

### BR-05 [medium] 评估后端非预期异常逃逸 engine 与 CLI：无 `evaluator_error` 事件/报告，`--json` 无 JSON 错误结构

- **文件/行**: `agent/rsi/engine.py:552-572`（仅捕获 `EvaluatorTamperError` / `EvalIntegrityError` / `EvaluatorConfigError` / `SuiteError`）；`agent/rsi/cli.py:430-437`（仅捕获 `CliFailure` / `SuiteError` / 上述 evaluator 异常 / `StoreError`）；`agent/rsi/evaluation.py:306-352` 与 `:389-450` 不包装后端异常；`agent/rsi/suite.py:204-224` 只校验 `task.json` 为对象且 id 匹配；`benchmarks/task_schema.py:46-48` 对缺必填字段抛 `ValueError`；`benchmarks/runner.py:230` 在 `asyncio.gather` 前直接 `load_task(d)`。
- **违反**: `specs/self-improvement/spec.md:268`（引擎失败停止包括 `evaluator_error`，并应写报告/事件/保持 active 不变）；`:347-351`（可预期错误 `--json` SHALL 输出 `{ok:false, command, error:{code,message}}` 并以非零退出）。
- **失败场景/复现**:
  - 构造 suite manifest，其中某 split task 目录的 `task.json` 为 `{"id": "train-1"}`（缺 `repo`/`base_commit`/`problem_statement_file`/`test_command`）。`load_suite` 校验通过（只查 id），随后 `asterwynd rsi evolve --suite ... --evaluator benchmark --proposer heuristic --json`（API key 已设置）进入 `BenchmarkRunner.run_all` → `load_task` 抛 `ValueError: Missing required task fields...`。
  - 该异常不在 engine/CLI 任何 except 列表内：直接 traceback 退出，stdout 无 JSON，无 `report.json`/`evaluator_error`/`evolution_stopped` 事件，active 虽未变但调用方无法按契约解析错误。同类问题也覆盖 `runner_factory` 的其他异常与后端运行期 `OSError/RuntimeError`。
- **必需修复**: 在 engine 的评估调用边界捕获后端/评测器通用异常并落为 `stopped_reason="evaluator_error"` 事件 + 报告（明确区分 tamper）；CLI 兜底捕获并把 RSI/评测异常映射为统一 JSON 错误码；可同时在 `load_suite` 增加 task.json 必填 schema 校验或把 `load_task` 失败转 `SuiteError`；补 engine backend 抛 `ValueError` 与 CLI `--json` 错误契约测试。

### BR-06 [medium] Suite 校验允许 task id 路径逃逸，任务树哈希可纳入 `tasks_dir` 之外文件

- **文件/行**: `agent/rsi/suite.py:142-153`（`_parse_split` 只校验非空字符串与重复，不拒绝 `/`、`\`、`.`、`..` 或绝对路径）；`:204-225`（用 `tasks_dir / task_id` 直接检查目录与 `task.json`）；`:54-66`（`_collect_task_files` 用 `path.relative_to(tasks_dir)` 相对路径参与 hash，未检查逃逸）。
- **违反**: `specs/self-improvement/spec.md:138`（「符号链接/不可读/路径逃逸抛 `SuiteError`」）；`design.md:230`。
- **失败场景/复现**（已用只读探针验证）:
  - 布局：`tmp/tasks/{tr,g,s}` 正常任务，`tmp/outside/{task.json,secret.txt}`（`task.json` 内容 `{"id":"../outside"}`）；suite manifest `train: ["tr", "../outside"]`。`load_suite` 成功返回 `RsiSuite(train=('tr', '../outside'), ...)`，且 `task_tree_hash` 把 `outside/secret.txt` 内容计入哈希。若 task id 为绝对路径，`relative_to` 还可能抛未包装的 `ValueError` 而非 `SuiteError`。
  - 这也破坏「任务树快照仅覆盖选中任务目录」的边界，并让 `BenchmarkRunner` 无法发现该 task id（后续触发 missing task 错误）。
- **必需修复**: `_parse_split` / `load_suite` 拒绝含路径分隔符、绝对路径、`.`/`..` 的 task id，或校验 `(tasks_dir / task_id).resolve()` 严格位于 `tasks_dir.resolve()` 之下；`relative_to` 的 `ValueError` 包装为 `SuiteError`；补 `../outside`、绝对路径逃逸测试。

### BR-07 [low] LLMReflector 自身不校验/过滤 gate/sealed 经验（仅引擎层过滤）

- **文件/行**: `agent/rsi/reflector.py:204-231`（`_select_experiences` 只按 occurrences/id 排序截断，不检查 `split`）；`agent/rsi/engine.py:78-94` 已按 train + suite gate/sealed 重叠过滤；`tests/agent/rsi/test_reflector.py` 无 gate/sealed 不发送断言。
- **违反**: `specs/self-improvement/spec.md:91`（发送给 LLM 的 payload SHALL NOT 发送 gate/sealed 经验）。engine 生产路径符合，但直接调用 `LLMReflector.propose(parent, [exp(split="gate")])` 会把 gate 经验发往外部 LLM，测试也未覆盖该负路径。
- **必需修复**: 在 LLMReflector 内过滤 `split != "train"`（或显式拒绝并抛 `ReflectionError`），并补「输入含 gate/sealed 经验时 payload 不包含它们」测试。

### BR-08 [low] `PlaybookSource` 对空 Playbook 跳过构造期 `max_total_chars >= min_render_chars()` 校验

- **文件/行**: `agent/rsi/context.py:47-52`（`if playbook.entries and max_total_chars < minimum:`）；`tests/agent/rsi/test_context.py:56-58` 甚至锁定 `Playbook(entries=()), max_total_chars=100` 被接受。
- **违反**: `openspec/specs/context-engineering/spec.md:5` / `specs/context-engineering/spec.md:5`（构造 `PlaybookSource` 时 SHALL 校验 `max_total_chars >= playbook.min_render_chars()`，不足 fail fast 抛 `ValueError`）。空 Playbook 的 `min_render_chars()` 仍为 header+precedence 长度（>100）。
- **必需修复**: 无条件执行校验（空 Playbook 若允许特殊语义则在 spec/design 明确并调整测试，否则按契约抛 `ValueError`）。

### BR-09 [low] README.md 与 README_EN.md 事实口径不同步

- **文件/行**: `README.md:314` 仍为「9 个 ContextSource 分层注入；静态源缓存 + 稳定前缀（Prompt Cache 断点）」；`README_EN.md:314` 已改为「ContextSource layered injection; ...; P2 PlaybookSource when RSI is enabled」；另 `README.md:56` / `README_EN.md:56` 均仍写 9 个源，未反映 RSI 开启时新增 PlaybookSource。
- **违反**: `AGENTS.md` 维护规则（修改 README.md 必须在同一变更同步 README_EN.md，章节/命令/事实口径一致）。
- **必需修复**: 同步中英文 ContextBuilder 行与源数量口径（如「8 个基础源，RSI 开启时新增 P2 PlaybookSource」），并检查其他行一致。

### BR-10 [low] 文档事实偏差与缺失 template/dynamic-replay 说明

- **文件/行**: `docs/interview-bullets/walkthrough.md:3910` 称 `content_hash()` 「只覆盖 `(id, section, text, pinned)`」，实际 `agent/rsi/model.py:277-290` 还包含 `schema_version`；`openspec/specs/benchmark/spec.md`（delta `specs/benchmark/spec.md:37`）要求「`template` / `dynamic-replay` 工作流模式不经过根 AgentLoop，Playbook 无效（文档与测试注明）」，但 grep `README.md`/`README_EN.md`/`docs/` 无对应 Playbook 说明（仅 `test_evaluation.py:205-214` 测了 Arena 拒绝该模式）；`walkthrough.md` 称测试锁定「默认零回归」但 `test_context.py` 未做改动前 system blocks 逐字节快照比较。
- **必需修复**: 修正 `content_hash` 覆盖字段描述；在 RSI 文档/架构文档补充 template/dynamic-replay 下 Playbook 无效的显式说明；补充或修正默认零回归测试声明。

### BR-11 [low] `rsi list` 输出缺少设计要求的 train/gate/sealed success 字段

- **文件/行**: `agent/rsi/cli.py:467-475` 仅输出 `id`/`parent_id`/`generation`/`status`/`mutation_count`/`playbook_chars`。
- **违反**: `design.md:324`（`list` 候选表包含 `id、parent、generation、status、mutations、train/gate/sealed success；损坏候选跳过并附 diagnostics`）。
- **必需修复**: 在列表中从 `candidate.evaluations` 解码各 split 的 success（或复用 engine 摘要函数），并补 JSON 字段测试。

### BR-12 [low] 缓存读取未按逐字段重算/校验全部 evaluator meta 字段

- **文件/行**: `agent/rsi/evaluation.py:137-165` 只比较缓存 payload 的 `config_fingerprint` 字符串与 backend/seed/model/provider/source_repo_head；未用缓存 `evaluator_meta` 字段重算 fingerprint，也未逐字段校验 `workflow_mode`/`max_iterations`/`timeout_seconds`/`temperature`。
- **违反**: `specs/self-improvement/spec.md:174`（读取时逐字段校验且校验一致）；`design.md:251`。若缓存条目被改成 `workflow_mode`/`max_iterations` 等字段不同但保留旧 `config_fingerprint` 字符串，读取仍视为命中（本地手改 store 威胁模型外的健壮性缺口）。
- **必需修复**: 读取时从缓存 `EvaluatorMeta.fingerprint_payload()` 重算 fingerprint 并要求等于期望 fingerprint（或逐字段全量比较），并校验 meta `schema_version`；补篡改缓存字段测试。

### BR-13 [low] 测试质量：自排除用例是假保护，且多项负路径缺失

- **文件/行**: `tests/agent/rsi/test_guard.py:154-186`（`test_update_self_exclusion_does_not_reject_legitimate_update`）。
  - 旧文本 `"Run tests after changes."` 与新文本 `"Run tests after every change."` token 集交集 3/并集 6 = Jaccard 0.5（<0.8）：即使删掉 `guard.py:298` 的 `exclude_id=current.id`，该测试依然通过。断言没有真正证明 update 自排除有效。
  - 缺失的负路径测试（对照 design Testing Strategy / 验收 A1–A9）：mining evidence command/reason 脱敏与长度上限、error_type 优先于 observation、suite task id 路径逃逸、gate 跨 evaluator meta 拒绝、CLI `promote` 已 active、`rollback --to` rejected/active、未知 id、`proposal_failed` 非零与 `duplicate_candidate` 退出 0 JSON、config `$ENV`/`~` store_dir、loader dangling/hash mismatch 与 warning 区分、Web session 构造期快照、默认关闭 system blocks 逐字节快照。
- **必需修复**: 将 self-exclusion 用例改为旧文本的近重复改写（例如仅追加一个 token 使 Jaccard ≥0.8），并补齐上述负路径回归测试；同时验证这些测试在对应实现被破坏时确实失败。

### BR-14 [nit] tasks.md 与测试文件记录未同步

- **文件/行**: `openspec/changes/rsi-playbook-evolution/tasks.md:17-104` 中 1.1–12.5 全部仍为 `[ ]`（实现/测试均已完成部分未勾选）；`proposal.md:79,119` / `tasks.md:71` 指向 `tests/benchmark/test_benchmark_runner.py`、`tests/benchmark/test_asterwynd_runner.py` 新增用例，实际新增文件为 `tests/benchmark/test_benchmark_runner_task_ids.py`，playbook 注入测试在 `tests/agent/rsi/test_evaluation.py`。
- **必需修复**: 归档前把已完成任务勾选（`(post-merge)` 项保留标注），修正任务/验收证据中的测试文件路径，避免完成度门禁与文档失配。

### BR-15 [nit] CLI 细节：provider 未校验、非法候选 id 映射不精确

- **文件/行**: `agent/rsi/cli.py:306`（`--provider` 任意值不报错，`agent/main.py:120` `else` 静默回落 openai）；`agent/rsi/store.py:114-117` 对非法 id 抛 `invalid_id`，`agent/rsi/cli.py:74-85` `_store_error_code` 将其映射为 `store_corrupt` 而非 `not_found`/`invalid_target`。
- **必需修复**: 校验 `--provider ∈ {openai, anthropic}`；将 `invalid_id` 映射为可预期的 `not_found`（或 `invalid_argument`）错误码并补 CLI 用例。

## 测试与验证结果

- 定向测试：`uv run pytest tests/agent/rsi tests/agent/test_config.py tests/benchmark/test_benchmark_runner_task_ids.py tests/benchmark/test_asterwynd_runner.py tests/agent/test_context_cache.py -q` → **222 passed in 18.48s**（无环境性失败）。
- 项目规则 checker：`uv run python scripts/check_openspec_artifacts.py --base-ref origin/master --require-base` → **Project rule checks passed**。
- OpenSpec strict validate：`npx --yes @fission-ai/openspec@1.4.1 validate --all --strict` → **30 passed, 0 failed**（含 `change/rsi-playbook-evolution`、`spec/self-improvement`）。
- `git diff --check` → clean（仅 CRLF 提示，无空白错误）。
- 只读探针确认：mining evidence/subject 密钥泄漏与 reason 无界（BR-01）、`error_type=parse_error` + observation 含 timeout 被误分类为 timeout（BR-02）、suite `../outside` 路径逃逸被 `load_suite` 接受并纳入哈希（BR-06）。
- 未运行：全量 `uv run pytest -q`（按任务说明 Windows 有已知环境性失败，未在本轮验证新增回归）；benchmark smoke（任务 11.5）；归档/PR（任务 12.x）。

## 第 1 轮闭环出口（修复前，已被第 2 轮修复闭合）

BLOCKED

原因：存在 1 条 high（BR-01：经验挖掘 evidence/subject 绕过脱敏与有界截断，原始密钥可落盘并随 LLM payload 外发）与 5 条 medium（BR-02：tool_result 分类未优先 error_type；BR-03：配对门禁未校验 evaluator meta 一致性；BR-04：benchmark CLI 有效模型未进入缓存指纹导致跨模型复用缓存；BR-05：评估后端异常逃逸 engine/CLI，无 `evaluator_error` 事件/报告与 JSON 错误契约；BR-06：suite task id 路径逃逸未拒绝），以及若干 low/nit 残余（BR-07–BR-15）。按有界批次模型，medium+ 必须修复并补回归测试后才能重跑审阅；本轮不满足 PASS 条件。低 severity 残余项可登记后在下一轮或后续批次闭环。

## 第 2 轮修复验证

- run id: `building-review-rsi-playbook-evolution-2026-12-15`（round 2 fix verification）
- time: 2026-12-15
- scope: 复读第 1 轮 high/medium 与多数 low 修复代码与新增测试；只读验证，不修改源码。
- commands run:
  - `uv run pytest tests/agent/rsi tests/agent/test_config.py tests/benchmark/test_benchmark_runner_task_ids.py tests/benchmark/test_asterwynd_runner.py tests/agent/test_context_cache.py -q` → **236 passed in 17.98s**
  - `npx --yes @fission-ai/openspec@1.4.1 validate --all --strict` → **30 passed, 0 failed**
  - `git diff --check` → clean（仅 CRLF 提示）
  - 只读探针：mining 脱敏/有界与 error_type 优先级、suite `../outside` 路径逃逸拒绝（均按预期）
  - `uv run python scripts/check_openspec_artifacts.py --base-ref origin/master --require-base` → 更新本报告前仅因 building review 为 BLOCKED 被拦；更新后复跑确认通过（见下）

### 修复逐项核对

| ID | 级别 | 验证结论 | 关键证据 |
|---|---|---|---|
| BR-01 | high | 已闭合 | `mining.py` 新增 `_sanitize_evidence` 递归脱敏+截断（字符串<=200），`_make_record` 统一 sanitize subject(<=80)/summary(<=300)/evidence；`_classify_tool_failure`/trace test command/llm_error/result evidence/`classify_result_reason` unknown subject 均先脱敏后截断。只读探针复现原场景：`sk-...`/`supersecret` 不再出现，evidence 字符串有界，subject 为 `[REDACTED]`；`test_mining.py` 新增 `test_mining_redacts_and_bounds_all_evidence_and_subject_fields` 断言。 |
| BR-02 | medium | 已闭合 | `_classify_tool_failure` 先按非空 `error_type`（permission/approval_*、timeout、其余 tool_error），仅 error_type 为空才用 observation 前缀/status 兜底；subject=`bounded(tool_name or error_type or "tool")`。探针 `error_type=parse_error` + observation 含 timeout 现分类为 `tool_error`，subject=`Bash`；新增冲突与缺 tool_name 用例。 |
| BR-03 | medium | 已闭合 | `gate.compare_evaluations` 校验 evaluator_meta 的 fingerprint/schema/backend/model/provider/seed/source_repo_head/workflow_mode/max_iterations/timeout_seconds/temperature 全一致，否则抛 `EvalIntegrityError("...different evaluator metadata")`；`test_compare_rejects_mismatched_evaluator_metadata` 覆盖跨 backend/跨 model 与 `judge_stage`。 |
| BR-04 | medium | 已闭合（测试覆盖已确认） | `cli._resolve_effective_model` 按 `model > ASTERWYND_MODEL > provider 默认` 解析，`_build_evolve_arena` 将 `effective_model` 传入 `BenchmarkArenaBackend(model=...)` 并用于 runner model；`_resolve_effective_model` 覆盖 explicit/env/provider 默认三支，`_build_evolve_arena` 在 `ASTERWYND_MODEL=env-model-a/b` 下断言 `arena.meta.model` 不同且 `cache_key` 不同。 |
| BR-05 | medium | 已闭合 | 新增 `EvaluatorExecutionError`；`Arena.evaluate` 将后端非 RsiError 异常包装，engine 外层捕获写 `evaluator_error` 事件/report 并 `stopped_reason="evaluator_error"`，CLI 捕获 RsiError/具体 evaluator 异常并兜底 `internal_error` JSON；新增 engine backend ValueError 测试与 CLI malformed task.json → JSON `error.code == "evaluator_error"` 测试（均通过）。 |
| BR-06 | medium | 已闭合 | `suite._parse_split` 拒绝 `.`/`..`/含 `/`、`\`、NUL/绝对路径；`load_suite` 校验 resolved task dir 位于 tasks_dir 下；`_collect_task_files` 包装 `relative_to` ValueError 为 `SuiteError`；探针 `../outside` 现抛 `SuiteError`，新增 `test_suite_rejects_path_traversal_task_ids`（含绝对路径/嵌套/点）通过。 |
| BR-07 | low | 已闭合 | `LLMReflector._select_experiences` 仅保留 `split=="train"`；新增 `test_llm_reflector_never_sends_gate_or_sealed_experiences` 断言 payload 与 input ids 不含 gate/sealed。 |
| BR-08 | low | 已闭合 | `Playbook.min_render_chars()` 空 Playbook 返回 0；`PlaybookSource` 无条件校验 `max_total_chars >= min_render_chars()`（空 Playbook 允许 100 且 render 为空）；文档同步说明。 |
| BR-09 | low | 已闭合 | README.md/README_EN.md 第 56、149、314 行口径同步：9 个默认源 + RSI 开启时追加 P2 PlaybookSource；运行时注入条目同步说明。 |
| BR-10 | low | 已闭合（残余见下） | walkthrough `content_hash` 描述含 `schema_version`；README/README_EN/architecture 补 template/dynamic-replay 无效说明；`test_context.py:181` 精确锁定默认 source 顺序与 cacheable flags。 |
| BR-11 | low | 已闭合 | `rsi list` 摘要新增 `evaluations: {train,gate,sealed}` success_rate，测试断言键集合与 gate 值。 |
| BR-12 | low | 已闭合 | `read_cached_evaluation` 重算缓存 `fingerprint_payload()` 并要求等于缓存自身 `config_fingerprint` 与期望 fingerprint，并逐字段比较全部 meta 字段；`test_cached_evaluation_rejects_tampered_meta_fields` 覆盖篡改 workflow_mode/max_iterations miss。 |
| BR-13 | low | 已闭合（残余见下） | self-exclusion 测试改为 Jaccard>=0.8 的 `old_text`/`new_text` 并断言 `jaccard_similarity >= 0.8`；补 update 与另一条近重复拒绝、mining/error_type/suite/跨 meta/CLI duplicate exit0、already_active、rollback rejected、unknown id、invalid id、invalid provider、config `$ENV`、loader dangling warning 等测试。 |
| BR-14 | nit | 基本闭合（残余见下） | `tasks.md` 0–10 已勾选，8.3 与 proposal A7 改指 `tests/benchmark/test_benchmark_runner_task_ids.py`；11.x/12.x 待收口属预期；proposal Impact Analysis 第 119 行仍留旧测试文件路径（nit）。 |
| BR-15 | nit | 已闭合 | CLI 需要 LLM/benchmark 时校验 provider∈{openai,anthropic}；`_store_error_code` 将 `invalid_id` 映射 `not_found`；新增 invalid provider / invalid id 测试。 |

### 残余 low / nit（登记不阻塞）

1. `_resolve_effective_model` 与 `OpenAILLM`/`AnthropicLLM` 默认模型字面量（`gpt-4` / `claude-sonnet-4-20250514`）重复；若 LLM 类默认未来变化可能漂移，建议后续抽共享常量或从构造出的 LLM 实例解析。
2. `Arena.evaluate` 仅包装 `backend.evaluate` 调用内异常；若自定义 backend 返回畸形对象导致后处理阶段 AttributeError，engine 公共 API 仍会直接抛出（CLI 会落 `internal_error` JSON）。非现有 backend 路径，登记为 low/nit。
3. 默认零回归测试锁定 source 顺序与 cacheable flags（`test_context.py:181`），未做改动前 system blocks 逐字节快照；实现默认路径无代码改动，风险低。
4. Web session 注入 enabled/disabled 已有测试，但「session 构造后 promote/rollback 不改变既有 session 快照」未单测；实现为构造期加载一次，风险低。
5. `rsi list`/报告摘要中同一 split 若存在多个缓存条目（不同 suite/model/seed）按遍历最后一条覆盖，建议后续按当前 suite/meta 过滤。
6. `proposal.md:119` Impact Analysis 仍引用旧测试文件路径 `tests/benchmark/test_benchmark_runner.py` / `tests/benchmark/test_asterwynd_runner.py`；归档前顺手同步。
7. `tasks.md` 11.1/11.2/11.4/11.5/11.6/12.x 尚未勾选，属收口/归档阶段待办；本审阅未独立复跑全量 pytest 与 benchmark smoke（采用协调者提供的环境性失败说明与 smoke PASS 结果，定向 236 tests 已复跑通过）。

## 闭环出口

PASS

第 1 轮全部 high/medium（BR-01–BR-06）与多数 low/nit 已按上述证据修复并通过新增回归测试；剩余仅登记于「残余 low / nit」的非阻塞项。按有界批次模型，本轮无 medium+ 未闭合项，允许进入后续收尾流程。
