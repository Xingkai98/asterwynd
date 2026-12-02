# Asterwynd Benchmark Plan

**Status**: 已按当前实现更新，保留部分历史英文设计记录
**Date**: 2026-06-27

---

## 1. Goal

构建可复现的 Coding Agent benchmark 体系，用于验证 Asterwynd 是否真的能理解仓库、修改代码、运行验证、记录轨迹，并和外部成熟 coding agent 在同类任务上对比。

benchmark 需要回答：

- Asterwynd 能否解决 repository-level coding tasks？
- 验证测试通过率是多少？
- 每次运行消耗多少 iteration、tool call、token 和时间？
- 主要失败模式是什么？
- 在同一批任务、同一类模型和同一验证口径下，Asterwynd 与 Aider、Claude Code、OpenCode、Codex 等外部 coding agent 的差距在哪里？

当前实现已有两条互补路径：

- `benchmarks/`：项目内置 runner，覆盖本仓库 27 个本地任务（A 轨回归基线 + B 轨当前演进）和 `swebench-*` Verified 精选子集（目标 50）。
- `claw-swe-bench/`：Claw-SWE-Bench 统一 harness，用 SWE-bench Verified / mini 实例对比 Asterwynd、Aider、OpenCode 等 agent。

## 2. Industry References

### SWE-bench

SWE-bench is the closest reference for repository-level issue fixing.

Useful concepts:

| Concept | Meaning |
|---------|---------|
| `base_commit` | Git commit used as the starting point |
| `problem_statement` | Issue text shown to the agent |
| `gold_patch` | Human/reference solution patch, not shown to the agent |
| `test_patch` | Hidden evaluation tests applied by the harness |
| harness | Environment setup, patch application, test execution, reporting |

SWE-bench keeps dataset fields separate from prompt templates. Different agents
can wrap the same `problem_statement` in different prompts.

### Terminal-Bench

Terminal-Bench is useful for trace and run-metadata design.

Useful concepts:

- Task-level sandbox execution.
- Per-run duration, token, cost, and reward metrics.
- Step-level trajectory logs containing agent messages, tool calls, and
  observations.
- Human audit of trajectories to find task loopholes or invalid solutions.

### Aider Benchmark

Aider's benchmark is useful for edit-format evaluation.

Useful concepts:

- Editing format matters.
- Whole-file rewrites are simple but expensive.
- Search/replace and diff-based edits are more efficient but need stronger
  validation.
- Cost and malformed-edit failures are important metrics.

## 3. Benchmark Scope

### 当前范围

项目当前同时维护两类 benchmark：

**本地 runner（`benchmarks/`）**

- 27 local Asterwynd tasks (track A regression baseline + track B current-evolution) and a curated SWE-bench Verified subset (10 fixtures, target 50).
- Each task starts from a `base_commit`.
- Each task has an issue-style problem statement.
- Each task has a validation command.
- Each run saves result, trace, final diff, and test output.
- `gold.patch` and `test.patch` are supported by schema but optional.
- Local tasks continue to use worktree validation; external SWE-bench tasks use Docker harness validation.

**Claw-SWE-Bench runner（`claw-swe-bench/`）**

- 复用 Claw-SWE-Bench orchestrator / workspace / patch collection / evaluation flow。
- 当前注册 `asterwynd`、`aider`、`opencode` 三个 adapter。
- `asterwynd` 通过 `claw-swe-bench/` adapter 在 SWE-bench 容器内运行 Asterwynd headless solver。
- `aider` 通过 headless CLI 运行，可用于同模型对照。
- `opencode` adapter 已接入，但是否能跑同模型取决于 OpenCode CLI 对自定义 API endpoint 的支持。
- 详细运行指南见仓库根目录 [CLAW-SWE-BENCH.md](../CLAW-SWE-BENCH.md)。

后续扩展仍包括更多外部仓库、更多 agent adapter、统一结果报告和成本统计。

## 4. Task Directory Structure

Use one directory per task:

```text
benchmarks/tasks/<task-id>/
  task.json
  issue.md
  gold.patch      # optional, not shown to the agent
  test.patch      # optional, applied by evaluator only
```

`issue.md` contains the task text shown to the agent.

`gold.patch` is a reference solution. It is used for analysis only and should
not be used as the grading oracle.

`test.patch` contains hidden evaluation tests. It should be applied only after
the agent finishes.

## 5. Task Schema

Minimal schema:

```json
{
  "id": "asterwynd-001-edit-tool",
  "repo": "local/asterwynd",
  "base_commit": "abc123",
  "problem_statement_file": "issue.md",
  "test_command": "pytest -q tests/agent/tools/test_edit_tool.py",
  "category": "feature",
  "difficulty": "easy",
  "task_family": "local",
  "execution_environment": "local",
  "timeout_seconds": 300,
  "gold_patch_file": "gold.patch",
  "test_patch_file": "test.patch",
  "hints_text": null
}
```

Required fields for the first version:

- `id`
- `repo`
- `base_commit`
- `problem_statement_file`
- `test_command`
- `timeout_seconds`

Optional but reserved fields:

- `gold_patch_file`
- `test_patch_file`
- `hints_text`
- `category`
- `difficulty`
- `task_family` (default `local`)
- `execution_environment` (default `local`; allowed: `local`, `docker`)
- `external_repo`
- `version`
- `instance_id`
- `dataset_name`
- `dataset_split`

## 6. Runner Design

The benchmark runner should not execute tasks directly in the development
working tree.

First version execution model:

```text
1. Create a temporary git worktree for the task.
2. Check out task.base_commit.
3. Read issue.md.
4. Run the selected agent in the task worktree.
5. Save the agent trace; save final.diff after diff capture succeeds.
6. If hidden tests are enabled and test.patch exists, apply test.patch.
7. Run test_command.
8. Save result.json, trace.json, runner.log, and save test_output.txt only when
   test_command actually ran.
9. Remove or retain the worktree depending on debug mode.
```

Use `git worktree` for local tasks because it is fast and simple. Docker
isolation is reserved for external SWE-bench tasks through the official
evaluation harness.

## 7. Agent Runner Interface

The benchmark harness should depend on an adapter interface, not directly on
Asterwynd internals.

Conceptual interface:

```text
AgentRunner.run(task, workspace, output_dir) -> AgentRunResult
```

当前本地 runner adapters：

| Adapter | Purpose |
|---------|---------|
| `AsterwyndRunner` | Run the local Asterwynd coding mode |
| `ShellCommandRunner` | Run an arbitrary shell command as a baseline or wrapper |

Claw-SWE-Bench adapters：

| Adapter | Purpose |
|---------|---------|
| `AsterwyndAdapter` | Run Asterwynd inside the SWE-bench target container through `claw-swe-bench/` adapter |
| `AiderAdapter` | Run Aider headless on the same SWE-bench instance |
| `OpenCodeAdapter` | Run OpenCode headless when the target model endpoint is supported |

Planned / historical local adapters：

| Adapter | Purpose |
|---------|---------|
| `ClaudeCodeRunner` | Run Claude Code on the local task set |
| `CodexRunner` | Run Codex on the local task set |

This lets the benchmark compare agents without changing task definitions.

## 8. Prompt Construction

The dataset should store `problem_statement`, not a fixed prompt.

The runner should create the agent-specific prompt. For Asterwynd, a first version
can be:

```text
You are a coding agent working in this repository.

Task:
<problem_statement>

Requirements:
- Modify only files inside the workspace.
- Keep the change scoped to the task.
- Run this validation command before finishing:
  <test_command>
- Report the final diff summary and test result.
```

This mirrors SWE-bench's separation between neutral task data and agent-specific
prompting.

## 9. Trace Design

Use three layers of records.

### 9.1 Runner Logs

Runner logs describe benchmark infrastructure actions:

- Worktree creation.
- Checkout result.
- Agent command invocation.
- Hidden test patch application.
- Test command execution.
- Cleanup.

Output file:

```text
runner.log
```

### 9.2 Agent Trajectory

Agent trajectory describes the agent's solving process.

Default `trace.json` should store structured summaries:

```json
{
  "task_id": "asterwynd-001-edit-tool",
  "full_trace": false,
  "steps": [
    {
      "step": 1,
      "type": "llm_iteration",
      "iteration": 0,
      "assistant_preview": "I will inspect the tool system first.",
      "tool_calls": [
        {
          "name": "Grep",
          "arguments_preview": {
            "pattern": "class .*Tool",
            "path": "agent/tools"
          }
        }
      ]
    },
    {
      "step": 2,
      "type": "tool_result",
      "tool_name": "Grep",
      "status": "ok",
      "duration_ms": 42,
      "observation_preview": "agent/tools/base.py:26:class Tool"
    },
    {
      "step": 3,
      "type": "edit",
      "tool_name": "Edit",
      "status": "ok",
      "path": "agent/tools/builtin/edit.py",
      "diff_summary": "1 file changed, 42 insertions"
    },
    {
      "step": 4,
      "type": "test",
      "command": "pytest -q tests/agent/tools/test_edit_tool.py",
      "exit_code": 0,
      "duration_ms": 1380,
      "output_preview": "5 passed"
    }
  ]
}
```

`--full-trace` can additionally store:

- Full messages before each LLM call.
- Raw LLM responses.
- Complete tool arguments.
- Complete tool outputs.

### 9.3 Metrics Summary

Metrics summary should be machine-readable.

Output file:

```text
result.json
```

Example:

```json
{
  "task_id": "asterwynd-001-edit-tool",
  "agent": "asterwynd",
  "model": "gpt-4.1",
  "status": "passed",
  "test_exit_code": 0,
  "duration_seconds": 82.4,
  "iterations": 5,
  "tool_calls": 17,
  "edit_count": 2,
  "test_runs": 1,
  "input_tokens": 18420,
  "output_tokens": 1320,
  "reason": null
}
```

## 10. Run Output Structure

Each benchmark invocation should create a timestamped run directory:

```text
benchmarks/runs/<run-id>/
  run.json
  summary.md
  tasks/
    <task-id>/
      result.json
      trace.json
      final.diff      # written after diff capture succeeds
      test_output.txt # written after test_command actually runs
      runner.log
```

`run.json` stores global metadata:

```json
{
  "run_id": "2026-06-14T12-30-00",
  "agent": "asterwynd",
  "model": "gpt-4.1",
  "started_at": "2026-06-14T12:30:00Z",
  "ended_at": "2026-06-14T12:42:11Z",
  "task_count": 33,
  "passed": 13,
  "warnings": 2,
  "unsupported": 1,
  "failed": 7
}
```

`summary.md` should provide a readable table:

```markdown
# Benchmark Run

| Task | Status | Time | Iterations | Tool Calls | Failure |
|------|--------|------|------------|------------|---------|
| asterwynd-001-edit-tool | passed | 82s | 5 | 17 | - |
| asterwynd-002-benchmark-cli | passed_with_warnings | 104s | 20 | 29 | max_iterations |
| asterwynd-002-policy-deny-env | failed | 120s | 8 | 22 | edit_validation |
```

## 11. Metrics

First version metrics:

| Metric | Meaning |
|--------|---------|
| `status` | `passed`, `passed_with_warnings`, `unsupported`, `failed`, or `error` |
| `duration_seconds` | Wall-clock runtime |
| `iterations` | LLM iterations |
| `tool_calls` | Total tool calls |
| `edit_count` | Successful edit or patch operations |
| `test_runs` | Number of validation commands run |
| `test_exit_code` | Final validation command exit code |
| `input_tokens` | Input tokens, if available |
| `output_tokens` | Output tokens, if available |
| `reason` | Normalized detail reason |

Later metrics:

- Cost estimate.
- Diff size.
- Files touched.
- Number of failed edit attempts.
- Hidden-test pass/fail.
- Agent self-reported confidence.

`passed_with_warnings` means the final validation command passed, but the agent
runner reported a non-clean process outcome such as `max_iterations`. It should
count separately from a clean pass when evaluating agent quality.

评测深度扩展（benchmark-evaluation-depth，已实现）：在既有单次运行之上，
`--repeat N` 聚合为分层量化报告，新增 Pass@k（组合计数）、均值/标准差、
bootstrap 95% 置信区间、延迟 p50/p95/p99、token 成本与失败归因占比；
评测框架验证经 `VerifierAdapter` 抽象（内置 SWE-bench Verified adapter）。
权威规格见 `openspec/specs/benchmark/spec.md`。

## 12. Reason Taxonomy

Initial categories:

| Category | Meaning |
|----------|---------|
| `setup_error` | Worktree, checkout, dependency, or environment setup failed |
| `tool_error` | Tool failed unexpectedly |
| `edit_validation` | Edit could not be applied |
| `test_failure` | Tests ran and failed |
| `test_timeout` | Validation command timed out |
| `max_iterations` | Agent hit max iteration limit |
| `no_change` | Agent produced no meaningful diff |
| `out_of_scope_change` | Agent changed denied or unrelated files |
| `model_failure` | Agent stopped without a useful solution |
| `docker_unavailable` | Docker preflight failed and task is unsupported |
| `docker_runtime_error` | Docker harness invocation failed after preflight |

## 12.1 Current Implementation Snapshot

Implemented:

- Task schema loading from `benchmarks/tasks/<task-id>/task.json`.
- Detached git worktree execution at each task's `base_commit`.
- Fake, shell, and Asterwynd runner adapters.
- Coding-agent prompt builder for benchmark runs.
- Hidden `test.patch` application after the agent finishes.
- Per-task core artifacts: `result.json`, `trace.json`, and `runner.log`.
- Stage-specific artifacts: `final.diff` is written after agent diff capture;
  `test_output.txt` is written after the validation command actually runs.
- Run-level `run.json` and `summary.md`.
- `passed_with_warnings` for test-passing but non-clean agent runs.
- Claw-SWE-Bench integration under `claw-swe-bench/`, with Asterwynd, Aider and OpenCode adapters registered.
- Asterwynd headless solver via `claw-swe-bench/` adapter for containerized SWE-bench tasks.
- P0 local task pack:
  - `asterwynd-readme-title`
  - `asterwynd-002-asterwynd-runner`
  - `asterwynd-003-agentloop-trace`
  - `asterwynd-004-benchmark-cli`

Recent real Asterwynd benchmark results:

| Run | Max Iterations | Passed | Warnings | Failed | Main Signal |
|-----|----------------|--------|----------|--------|-------------|
| `2026-06-14T15-12-53` | 20 | 2 | 0 | 2 | Two medium tasks produced no useful diff before max iterations. |
| `2026-06-14T16-57-13` | 50 | 2 | 0 | 2 | The agent edited code for the failed tasks, but 002 exposed async-test dependency assumptions and 003 missed trace propagation through `AsterwyndRunner`. |

Current interpretation: the benchmark harness is healthy enough to guide
development. The remaining failures primarily reflect Asterwynd coding-agent
capability and benchmark environment sharp edges, not missing artifact capture
or task isolation.

### Recent Design Decisions (2026-06-15)

After reviewing 7 reference repos (claude-code, codex, hermes-agent, nanobot,
openclaw, opencode, pi-mono):

- **No RunTestsTool.** All 7 repos use their shell/bash tool to run tests.
  Asterwynd will enhance BashTool with structured JSON output instead.
- **No PatchTool.** Claude Code, nanobot, and pi-mono use Edit-only with exact
  replacement. Models produce malformed patches more often than exact
  replacements.
- **ListFilesTool + FindTool added.** 4/7 repos provide dedicated file listing
  tools. Asterwynd currently has no file discovery mechanism. Ignore patterns are
  separate from WorkspacePolicy denied patterns — user-extensible via
  `ASTERWYND_IGNORE_PATTERNS`.
- **BashTool gets command denylist/allowlist.** Commands are checked against
  deny patterns first, then allowed only if they match safe command prefixes.
  Extra deny patterns can be appended through environment variables.
- **BashTool returns JSON string.** `execute() -> str` interface unchanged;
  structured fields encoded as JSON for LLM and benchmark consumption.
- **Trace always full.** No truncation, no `--full-trace` flag. Overhead is
  negligible, debugging value is high.
- **Test patch isolation follows SWE-bench pattern.** Before applying `test.patch`,
  the runner saves the agent's source-only diff (`git diff -- ':!tests/'`),
  resets the worktree to the base commit, reapplies the source diff, then applies
  `test.patch` on a clean test directory. This prevents conflicts when the agent
  creates or modifies test files during its run.

## 13. First Task Set

Tasks are selected from the repository's git history. Each task corresponds to
a real commit, giving a realistic problem statement from the commit message, an
automatically-generated `gold.patch` from `git diff base_commit..commit`, and a
validation command from the associated tests.

Selection criteria:

- Change size is manageable (not a full rewrite).
- A verifiable test command exists.
- Covers diverse categories: edit correctness, security, observability, file
  discovery, bash tooling.

Candidate categories (19 tasks total from git history):

| Category | Count | Example task |
|----------|-------|-------------|
| Edit correctness | 4 | Exact replacement, ambiguous match, empty string, replace_all |
| Security / policy | 3 | Deny .env writes, path traversal, bash command deny |
| Tool capability | 4 | InspectGitDiff, ListFiles, Find, Bash structured output |
| Observability | 3 | Trace tool calls, trace edits, trace completeness |
| Benchmark infra | 4 | Task schema, single-task runner, result JSON, summary report |
| Agent prompt | 2 | Coding prompt injection, test command discipline |

Detailed task design and commit selection deferred to implementation phase. |

## 14. Testing Strategy

The benchmark system should be tested separately from the agent's model quality.
Most tests should use fake agents and tiny local repositories so results are
deterministic.

### 14.1 Unit Tests

Recommended coverage:

| Area | Test Coverage |
|------|---------------|
| Task schema parser | Required fields, optional `gold_patch_file` and `test_patch_file`, relative file resolution, invalid JSON, missing issue file |
| Task model validation | Invalid timeout, unsupported execution_environment, missing SWE-bench Docker metadata |
| Prompt builder | Converts `problem_statement` into an agent-specific prompt, includes validation command instruction |
| Result model | Serializes `result.json`, stable status values, token fields optional |
| Failure taxonomy | Maps setup, timeout, test failure, no diff, and max iteration outcomes |
| Trace writer | Writes full trace with all iterations, tool calls, and observations |
| Summary renderer | Produces deterministic `summary.md` tables |

Suggested files:

```text
tests/benchmark/test_task_schema.py
tests/benchmark/test_prompt_builder.py
tests/benchmark/test_result_model.py
tests/benchmark/test_trace_writer.py
tests/benchmark/test_summary_renderer.py
tests/benchmark/test_failure_taxonomy.py
```

### 14.2 Runner Integration Tests

Runner tests should create tiny temporary git repositories and avoid real LLM
calls.

Recommended coverage:

- Creates a task worktree at `base_commit`.
- Runs a fake agent that writes a known file.
- Captures `final.diff` after the fake agent produces a diff.
- Runs `test_command` and records pass/fail.
- Applies `test.patch` only after the fake agent finishes.
- Does not expose `gold.patch` or `test.patch` to the agent workspace.
- Cleans up worktrees by default and preserves them in debug mode.
- Handles dirty source repositories according to policy.

Suggested files:

```text
tests/benchmark/test_worktree_runner.py
tests/benchmark/test_hidden_test_patch.py
tests/benchmark/test_benchmark_runner.py
```

### 14.3 Adapter Contract Tests

Every agent adapter should satisfy the same contract:

```text
AgentRunner.run(task, workspace, output_dir) -> AgentRunResult
```

Coverage:

- `AsterwyndRunner` writes trace and returns status.
- `ShellCommandRunner` captures stdout/stderr and exit code.
- Adapter timeout is reported as `test_timeout` or `tool_error`, depending on
  phase.
- Adapter failures do not prevent the benchmark harness from writing
  `result.json`.

External adapters for Claude Code and Codex can start with contract tests using
mock shell commands before running real tools.

### 14.4 End-to-End Benchmark Smoke Tests

End-to-end tests should run a tiny benchmark with 1-2 tasks and a fake agent.

Coverage:

- Creates `benchmarks/runs/<run-id>/`.
- Writes `run.json`, `summary.md`, and per-task core artifacts:
  `result.json`, `trace.json`, and `runner.log`.
- Writes `final.diff` and `test_output.txt` when the corresponding execution
  stages are reached.
- Correctly reports one passing and one failing task.
- Produces deterministic output except timestamps and durations.

Real-agent benchmark runs should be manual or opt-in because they depend on API
keys, model behavior, and cost.

## 15. Phases

### P0: Self-Benchmark Skeleton

- Task schema. Implemented.
- Worktree runner. Implemented.
- Asterwynd runner. Implemented.
- Result files. Implemented.
- 3-5 local tasks. Implemented with the P0 local task pack.
- Warning status for test-passing but non-clean agent runs. Implemented.

### P1: Complete Benchmark (merged from former P1-P3)

- BashTool structured output (exit_code, stdout, stderr, duration, timed_out).
- Coding prompt updated to instruct running validation command before finishing.
- Command denylist and allowlist, with `.env` extensibility for extra deny
  patterns.
- ListFilesTool and FindTool with ignore rules (separate from WorkspacePolicy).
- Apply `test.patch` only after agent completion with hidden test status.
- 19 new local tasks extracted from git history (plus 4 existing P0 tasks = 23 total).
- ShellCommandRunner for baseline comparisons.
- Package distribution via `uv tool install` / `pip install`.

### P2: Cross-Agent Comparison

- Local runner path: `ClaudeCodeRunner` wraps the `claude` CLI in the task
  worktree, while `CodexRunner` remains deferred because of authentication
  complexity.
- Claw-SWE-Bench path: `AsterwyndAdapter`, `AiderAdapter`, and `OpenCodeAdapter`
  are registered under `claw-swe-bench/claw_swebench/claws/`; this path compares
  agents on SWE-bench Verified instances through one orchestrator and evaluation
  harness.
- Unified comparison report: one summary table with Asterwynd / external agent
  results side-by-side on the same tasks. Same tasks, same grading — only the
  agent runtime differs.
- Contract tests for each adapter (satisfies `AgentRunner.run()`).

## 16. Agentic Serving Benchmark（A/B/C/D）

任务成功率 benchmark 回答「agent 能不能把任务做完」；serving benchmark 回答「每条 LLM 请求有多快、尾部多差、SLO 下 goodput 多少、引擎机制是否真的改变了命中与排队」。两者互补。本节覆盖 A（trace/replay 协议）、B（session cache）、C（调度）、D（router）四组已提交证据。

### 16.1 共同方法

- **环境**：4 vCPU、7.4 GB RAM、无 GPU；tiny/随机初始化模型；B/C/D 显式 2 threads（D 额外 taskset 0,1 / 2,3）。
- **重复**：固定 seed、温度 0、3 次重复取中位；raw runs 与 JSON/Markdown 报告一并提交。
- **样本**：A n=4（协议证据）；B/C n=12；D 为 2 副本 × 3 次重复中位。n<100 时 p99 只作参考。
- **结论口径**：A 不用于引擎收益；B/C/D 是 CPU-only 同机相对机制对比，不跨硬件/provider，不声称统计显著；不做 kernel/量化/GPU 结论。
- **代码与产物分离**：脚本在 `scripts/`，结果在 `benchmarks/results/`；每次运行记录 workload sha256、seed、线程数、loadavg 与原始 per-request/raw arm 数据。

### 16.2 A：trace/replay 协议（asterwynd #341）

- **产物**：asterwynd 分支 `agentic-serving-bench/2026-12-03` 的 `benchmarks/results/serving_2026-12-03/`（`report.json`、`report.md`、6 个 repeat 的 `requests.jsonl` + `summary.json`）。
- **命令**：`python -m agent.main benchmark-serving --workload benchmarks/serving-workloads/smoke.json --endpoint-command "env PYTHONPATH=<nanoserve-repo> python -m nanoserve.server --tiny --port {port} --max-model-len 2048" --repeats 3 --baseline serial --runs-dir /tmp/serving-formal-final`
- **workload**：`tiny-agentic-smoke`，4 请求 × 8 output token，`max_in_flight=4`，SLO ttft=500ms / tpot=50ms / e2el=5000ms；sha256 `b0e01f5ba2bdd426edb1581038c54295058736a72942f434adcff049482f04cb`。
- **结果（median run）**：scheduled arrival TTFT p50 205.33ms / service 204.53ms / SLO 0% / goodput 0.00；serial arrival 522.09ms / service 105.58ms / SLO 50% / goodput 1.61 req/s。serial 的 service 更低但排队更高，证明 arrival-based SLO 必须计入 queue delay。
- **解读**：n=4、高方差，仅证明 fresh-endpoint、open-loop、双口径与 raw 保留可运行，**不是引擎收益**。完整表见 [agentic-serving.md §7.2](./agentic-serving.md#72-atracereplay-协议证据)。

### 16.3 B：session-aware prefix cache（NanoServe #342）

- **产物**：NanoServe 分支 `agentic-serving-engine/2026-12-03` 的 `benchmarks/results/session_cache.json` / `.md`。
- **命令**：`python3 scripts/bench_session_cache.py --repeats 3 --sessions 4 --seed 300 --threads 2`
- **workload**：4 session × 3 repeats，prompt 160 tokens，turn-2 输出 4 tokens；pressure 组 turn 1 后插入 224-token filler；block_size=16、num_blocks=20、块 cap=6；n=12；loadavg 9.9。
- **结果（中位）**：pressure turn-2 命中 off 0 / pins-off 0 / pins-on 96 tokens/session（4/4）；TTFT p50/p99 off 228.99/318.47ms、pins-off 180.43/393.25ms、pins-on 146.94/262.80ms。warm 组两缓存臂均 144 tokens/session。pinned blocks=6，priority/ttl evictions=0。
- **解读**：pressure 证明 pin 头部块跨 filler 存活；warm 证明 pin 不降低命中。该 workload 未触发 capacity reclaim，priority 回收由 engine 级测试覆盖。完整表见 [agentic-serving.md §7.3](./agentic-serving.md#73-bsession-pin--prefix-cache)。

### 16.4 C：FIFO vs priority/deadline（NanoServe #343）

- **产物**：NanoServe 分支 `agentic-serving-engine/2026-12-03` 的 `benchmarks/results/scheduling.json` / `.md`。
- **命令**：`python3 scripts/bench_scheduling.py --repeats 3 --threads 2 --requests 12 --deadline-ms 3000 --max-tokens 3 --max-num-seqs 4 --max-num-batched-tokens 128 --starvation-bound-s 2.0 --seed 400`
- **workload**：12 请求（每 3 个 1 个 `priority=9` + `deadline_ms=3000`），prompt 64/96、output 3，closed-loop；max_num_seqs=4、batched tokens=128、prefix_cache=off；n=12；loadavg 11.85。
- **结果（中位）**：高优先级 TTFT p50/p99 FCFS 1737.39/2598.92ms → priority_deadline 369.66/445.93ms；整体 1737.39/3082.08 → 1311.17/2443.27ms；低优先级 2081.73 → 1539.91ms（p50）；client deadline met 两臂均 4/4；starvation guard 一次重复触发 1 次；preemptions/queue_full 均 0。
- **解读**：收益来自排序准入，p99 接近最大值、n=12，只支持机制方向；容量饱和（slot/KV 被低优先级占满）未构造，v1 不主动抢占的边界不变。完整表见 [agentic-serving.md §7.4](./agentic-serving.md#74-cfifo-vs-prioritydeadline-调度)。

### 16.5 D：round-robin vs prefix-affinity vs random（NanoServe #344）

- **产物**：NanoServe 分支 `agentic-serving-engine-router/2026-12-03` 的 `benchmarks/results/router_2026-12-03.json` / `.md`。
- **命令**：`python3 scripts/router_benchmark.py --repeats 3 --threads 2`
- **workload**：2 个 tiny 副本 + router；W1 独立冷启动共享前缀（4 请求串行）、W2 多轮尾部（2 prefix-group × 2 session × 6 轮，4 并发）、W3 contention（8 session、`max_inflight_per_replica=2`）；seed=0、3 次重复；workload sha256 `e9bbe106ccd1d6d971659972b7c337367b1c6ebf24990774c0b6a1263143482b`；loadavg ≈ 12–13。
- **结果（中位）**：W1 命中 token 比例 RR 7.4% → affinity 40.9%（random 22.3%）；W2 53.3% → 62.8%（random 50.9%）。W1 TTFT p50 252.49 → 171.64ms；W2 p99 1070.73 → 750.66ms，但 p50 458.72 → 513.02ms，affinity 份额 100%/0%。W3 fallback 中位 4 次、hit 35.7%、份额 50%/50%。
- **解读**：主证据是整臂聚合命中 token；TTFT/p99 为次指标，未按副本数/核数归一化。affinity 集中到单副本是明确取舍，不能只报命中率或只报 p99。完整表见 [agentic-serving.md §7.5](./agentic-serving.md#75-dround-robin-vs-prefix-affinity-vs-random)。

### 16.6 与主 benchmark 的关系

- Serving benchmark 是独立 CLI/脚本，不改变 `asterwynd benchmark` 的任务集、runner 与 CI gate。
- 任务成功率（pass@k / cost@pass）与 serving 指标（TTFT/ITL/goodput/cache hit）分开报告，不混算总分。
- A 的 `serving-trace/1` 默认关闭；关闭时现有 agent/benchmark 行为与请求字节不变。

完整契约、CLI 示例、指标定义与失败模式见 [agentic-serving.md](./agentic-serving.md)。

## 17. Relationship to Coding Agent Roadmap

The benchmark plan measures the coding-agent roadmap.

Recommended development rhythm:

```text
1. Build one coding-agent capability.
2. Add one or more benchmark tasks that require it.
3. Run the benchmark.
4. Classify failures.
5. Improve the agent.
```

This avoids building unmeasured features and avoids a benchmark harness that has
no capable agent to evaluate.

## 17. Agentic Serving 调度基准（C，跨仓）

C（workflow-aware priority/deadline 调度）的引擎实现与 benchmark 位于 nanoserve 仓的 `agentic-serving-engine/2026-12-03` 分支：`6f869da`（F1 接收/调度缺陷修复 + 3.7/3.8/3.10/2.1 等缺失回归）、`914c9ec`（调度/缓存 benchmark 与文档；引擎全量 127 passed、ruff clean）。asterwynd 侧只负责 workflow 派生 metadata 与 A 门控，不复制调度器或 benchmark。

### 17.1 产物与复现

- 脚本：nanoserve `scripts/bench_scheduling.py`
- 产物：nanoserve `benchmarks/results/scheduling.json` / `scheduling.md`
- 复现命令：

  ```bash
  python3 scripts/bench_scheduling.py --repeats 3 --threads 2 --requests 12 \
    --deadline-ms 3000 --max-tokens 3 --max-num-seqs 4 \
    --max-num-batched-tokens 128 --starvation-bound-s 2.0 --seed 400
  ```

workload 为 closed-loop 12 请求（每 3 个 1 个 `priority=9` + `deadline_ms=3000`，其余 priority=0 无 deadline），prompt 64/96 tokens、output 3 tokens；引擎配置 `max_num_seqs=4`、`max_num_batched_tokens=128`、`block_size=16`、`num_blocks=256`、prefix cache off、`starvation_bound_s=2.0`。

### 17.2 结果（3 次重复取中位）

| policy | TTFT p50/p99 (ms) | 高优先级 TTFT p50/p99 | 低优先级 TTFT p50/p99 | client deadline met/miss | starvation guard | preemptions | queue_full |
|---|---|---|---|---|---|---|---|
| fcfs | 1737.39 / 3082.08 | 1737.39 / 2598.92 | 2081.73 / 3082.08 | 4/4 每次 | 0 | 0 | 0 |
| priority_deadline | 1311.17 / 2443.27 | 369.66 / 445.93 | 1539.91 / 2443.27 | 4/4 每次 | 1（一次重复） | 0 | 0 |

解读：高优先级 TTFT 的明显下降来自排序准入；本样本中低优先级 p50/p99 也下降（3 次中的 1 次触发 starvation guard，且 loadavg 11.85 下方差大），因此**不能**据此样本声称低优先级公平性代价或收益。该表只支持机制方向（高优先级请求在 priority_deadline 下更早获得首 token），不支持吞吐/公平性结论。

### 17.3 口径与边界

- **CPU-only、tiny 随机初始化模型**（torch 2.15.0+cpu、threads=2），不代表 GPU/生产调度器；生成时 loadavg(1m)=11.85，绝对毫秒受后台负载影响，仅以高/低优先级差与 3 次中位判断机制方向。
- 样本 **n=12**，p99 接近最大值、方差高，只作参考；client TTFT 是 SLO 口径，引擎 deadline 计数仅作诊断（fcfs 不观测）。
- v1 **不主动抢占** running decode/prefill 为高优先级 waiting 释放容量：`max_num_seqs`/KV 被低优先级占满时高优先级仍会等待；本 workload 未构造该饱和边界。
- 流式 in-band `queue_full` 由引擎单测覆盖；本 workload 未触发 queue_full。
- asterwynd 侧配置（`subagents.workflow.serving.*`，默认关闭）只派生 per-request priority/deadline 并填入 A 的 `MetadataOverrides`；header 发射仍由 A 的 `serving.emit_metadata_headers` 唯一门控。
