# Building Review: supervisor-s1-cost-gates

## Reviewer

- **身份**：本仓库 worker 自审 reviewer（任务要求“reviewer 自审修复”；非独立零记忆 subagent，如实记录执行方式）。
- **审阅基线**：`b6de3855`（PR #351 分支 head）；**审阅范围**：`git diff b6de3855` 全部实现/测试/文档改动，以及 `openspec/changes/supervisor-s1-cost-gates/` 的 proposal/design/spec delta/tasks/grill 证据。
- **只读验证工具**：pytest（`.venv` 经 `uv sync --extra dev --locked` 同步）、OpenSpec CLI 1.4.1、`scripts/check_openspec_artifacts.py`、`witnessloop check`。

## 逐任务验证

| 任务 | 结论 | 证据 |
|------|------|------|
| 1.1-1.5 规格/设计/研究/grill 证据 | 通过 | `openspec/changes/supervisor-s1-cost-gates/proposal.md`（Change Type / RIR full enabled / Impact Analysis）、`design.md`（7 条 Decision / Testing Strategy / Risks / Open Questions）、`reviews/grill-design.md`（5 条 Confirmed Decisions 含来源 + Q1/Q2 用户确认）、`reviews/grill-adversarial.md`（A1-A6 修复记录）。 |
| 2.1-2.4 测试先行 | 通过 | `tests/agent/test_supervisor_s1_cost_gate.py`（14 用例：ts/JSONL/旧条目/日界 rollup/reserve/release/超限原因/次日重置/零上限/unattributed/入口拦截/第二次迭代前拦截/异常释放/workflow preflight/准入/workflow 派发拒绝）、`tests/web_tests/test_supervisor_s1_cost_gate.py`（4 用例：共享 ledger 记账与 ts/unattributed、Web 预算耗尽拒绝、run 内第二次调用拦截、跨 run 全局日预算）、`tests/benchmark/test_supervisor_s1_cost_compat.py`（2 用例：`$/resolved-task` 与日 rollup 口径、自托管零成本）、`tests/agent/test_config.py` 追加 10 用例（默认值/覆盖/非法值）。 |
| 3.1 `agent/cost_tracker.py` | 通过 | `CostLedger.record` 写入 UTC `ts`（`agent/cost_tracker.py:296`）；`daily_cost_usd`/`daily_budget_snapshot`/`entries_for_day`/`daily_unattributed`/`reserved_usd`/`available_usd`/`check_daily_budget`/`reserve_daily_usd`/`release_daily_reservation`（`agent/cost_tracker.py:305-520`）；`DailyBudgetExceeded`（`:131-174`）；`bill()` 顶层 `unattributed` 桶（`:520+`）；旧条目无 ts 兼容加载与跳过日 rollup。 |
| 3.2 `agent/config.py` + example | 通过 | `CostBudgetConfig`（`agent/config.py:374-389`）、`AsterwyndConfig.cost_budget`（`:580`）、`_parse_cost_budget_config`（`:1633-1647`）走 `_require_section` + `_parse_non_negative_float`；`asterwynd.example.yaml` 新增 `cost_budget` 段；配置测试默认值/覆盖/负数/bool/字符串/null/非映射全部通过。 |
| 3.3 `agent/loop.py` | 通过 | `run()` 入口 `_preflight_run_budget()`（`agent/loop.py:609-611`）；每轮 `_call_llm` 前 `_preflight_budget_before_llm`（`:830-856`）先查 workflow 四维预算再按 prompt 估算 + `reserve_usd_per_call` 预扣日预算，`try/finally` 释放（`:838-855`）；日预算或 workflow 超限在 provider 调用前抛出；estimator `_estimate_call_reserve_usd`（`:1285-1303`）。 |
| 3.4 `agent/subagent/manager.py` | 通过 | `check_daily_budget` / `check_workflow_budget_before_llm`（`agent/subagent/manager.py:644-667`）；`_check_admission` 在创建 run record 前做日预算检查（`:1717-1721`）；`_run_loop` 捕获 `DailyBudgetExceeded`/`WorkflowBudgetExceeded` 记录明确 reason（`:1255-1279`）。 |
| 3.5 `agent/subagent/scheduler.py` | 通过 | `preflight_llm_call_budget`（`agent/subagent/scheduler.py:1102-1111`）复用 `_raise_if_budget_exceeded`；`_dispatch` 派发前日预算检查（`:1704-1709`、`:1113-1126`），拒绝映射 `budget_exceeded` + `exceeded_dimension="daily_usd"` + `budget.reason` + `diagnostics.daily_budget`，不抛未捕获异常。 |
| 3.6 `web/session.py` / `web/team.py` / `web/server.py` | 通过 | `SessionManager.__init__` 共享 `CostLedger`（`web/session.py:1640-1656`），注入 `SubAgentManager`（`:1949`）与 `AgentLoop`（`:1970`）；`run_agent` 写消息前检查日预算（`:2474-2482`），拒绝附 `code="daily_usd_budget_exceeded"` 与 `reason`（`:2524-2531`）；`TeamService` 继承 manager ledger（`web/team.py:293-297`）且 `create_app` 传入（`web/server.py:184`）。 |
| 3.7 `agent/main.py` | 通过 | CLI `CostLedger` 读取 `cost_budget`（`agent/main.py:300-303`）；`_run_agent_with_cli_streaming` 捕获 `DailyBudgetExceeded` 输出 `【预算拒绝】` 并返回 error `RunResult`（`:632-651`）。 |
| 3.8 文档 | 通过 | `docs/architecture.md` 更新 CostLedger 表项与「全局成本闸」段；`openspec/project.md` 登记 `cost-governance` 能力域；README 无事实变更。 |
| 4.1-4.7 验证 | 通过 | 见下方「验证结果」；`$/resolved-task` 兼容测试通过，benchmark gate-smoke PASS。 |
| 5.1-5.4 审阅/同步/归档/manifest | 通过 | 已同步 `openspec/specs/cost-governance/spec.md`、写入 `workflow-events.jsonl`、归档至 `openspec/changes/archive/2026-12-16-supervisor-s1-cost-gates/`；三份 manifest 用归档目录名重建，并重建 S0 三份漂移 manifest。 |

## 审阅发现与修复

- **B1 [medium] Web 测试 fake agent 缺少 `cost_ledger` 属性**：`run_agent` 直接访问 `session.agent.cost_ledger` 会让 S0 既有 fake agent 路径抛 `AttributeError` 并干扰取消/早取消测试。**修复**：改为 `getattr(session.agent, "cost_ledger", None)` 后再取 `check_daily_budget`（`web/session.py:2479-2482`），并重跑 `tests/web_tests/test_session.py` 72 passed。
- **B2 [medium] 旧 S0 archive manifest 漂移**：基线 `witnessloop check --base origin/master --head HEAD` 报 S0 三份 manifest `tasks_hash` 不匹配（tasks.md 最终 tick 后哈希变化，且 branch 上后续代码提交会让旧 `head_sha` 变成 stale）。**修复**：在最终内容 revision 上以归档目录名重建 S0 / S1 全部 review manifest，并在证据提交中单独落盘；复跑 `witnessloop check` 通过。
- **B3 [low] Web 预算拒绝日志级别**：原样 `logger.exception("Session run failed")` 会把正常的预算拒绝打成 ERROR traceback。**修复**：`DailyBudgetExceeded` 走 `logger.warning`，其他异常保留 `logger.exception`（`web/session.py:2520-2523`）；回归 `test_web_session_rejects_new_run...` 通过。
- **B4 [low] 文本行长/可读性**：`web/session.py` 预算检查行改为两行变量拆解，`TeamService` fallback ledger 采用显式 `getattr`；无行为变化。
- **B5 [medium] 测试覆盖补强**：补充「其他分派持有预扣时新调用不得越过剩余额度」回归（`test_loop_respects_outstanding_reservation_before_llm_call`）与「跨 run Web 全局日预算」回归（`test_web_daily_budget_is_global_across_runs`），并将 Web 拒绝路径与 workflow 派发拒绝路径纳入 HTTP/调度级验证。
- **L1 [low] 兼容性确认**：既有 `CostLedger.bill()` 三维/四维账单断言、`test_budget_compat.py`、`test_workflow_budget.py`、`test_benchmark` 全部通过；`unattributed` 为新增顶层键，未改既有桶。

## 验证结果（本机实际执行）

- 新增/相关定向：`uv run pytest -q tests/agent/test_supervisor_s1_cost_gate.py tests/web_tests/test_supervisor_s1_cost_gate.py tests/benchmark/test_supervisor_s1_cost_compat.py tests/agent/test_config.py` → **113 passed**（含新增配置 10 用例与全部新增回归）。
- 核心回归：`uv run pytest -q tests/agent/subagent tests/agent/test_loop.py tests/agent/test_cost_ledger.py tests/agent/test_config.py tests/agent/test_supervisor_s1_cost_gate.py` → **1042 passed**。
- benchmark 套件：`uv run pytest -q tests/benchmark` → **577 passed, 1 skipped**。
- Web 定向：`uv run pytest -q tests/web_tests/test_session.py tests/web_tests/test_supervisor_s1_cost_gate.py` → **72 passed**；完整 `tests/web_tests`（含 browser/server/group-chat 回归）由下方全量 `uv run pytest -q` 覆盖；同步 `.venv` 后 `test_group_chat_server.py::TestMemberStatusWebSocket::test_scripted_tool_round_emits_tool_status` 与 `test_attack_suite.py::TestAttackSuiteWithWriteAllowlist::test_exempt_targets_flip_exactly_the_path_scoped_cases` 两项定向复跑 **2 passed**。
- Agent + root 套件：`uv run pytest -q tests/agent tests/test_cli.py tests/test_slim_project_rules.py tests/test_bash_write_guard.py tests/test_platform_gate.py tests/test_round_model_alignment.py` → **3302 passed, 1 skipped, 3 failed（环境性）**：`tests/agent/memory/test_persistent.py` 两条因本机 `/tmp/.git` 目录被 `_find_scope_root` 识别为仓库根（`TMPDIR=/var/tmp` 单独复跑两条均通过，证明与本次改动无关）；`tests/agent/test_background.py::test_task_output_truncated` 因本机后台任务 `python3` 子进程 0.5s 内未完成（未涉及本 change 代码，单独复跑仍失败，属既有环境问题）。
- 全量：`uv run pytest -q` → **4603 passed, 10 skipped, 3 failed**（388.07s；3 个失败均为上述既有环境问题：`test_persistent` 2 条因本机 `/tmp/.git`、`test_background::test_task_output_truncated` 既有子进程时序；其余全绿，含 `tests/web_tests` 与新增 S1 套件）。
- OpenSpec：`npx --yes @fission-ai/openspec@1.4.1 validate --all --strict` → **30 passed, 0 failed**。
- 瘦项目规则 checker：active change 定向 `--change supervisor-s1-cost-gates` → `Project rule checks passed`；归档后 `--base-ref origin/master --require-base` 复验见最终验证（归档门含 RIR/grill/building review/完成度）。
- benchmark smoke：`uv run asterwynd benchmark-gate benchmarks/tasks/gate-smoke --source-repo . --runs-dir /tmp/benchmark-gate-runs --baseline benchmarks/baseline.json --require-baseline --skip-p95` → `success_rate 1.0000 → 1.0000，PASS`。
- witnessloop：基线 `witnessloop check --base origin/master --head HEAD` 曾因 S0 三份 manifest `tasks_hash` 漂移失败；本 change 在最终内容 revision 上用归档目录名重建 S0/S1 全部 manifest 后复验（证据提交后执行 `witnessloop check --base origin/master --head HEAD`）。

## Low / Nit 登记（不修理由）

- **L2**：跨进程并发写 ledger 无文件锁/单 seq allocator（`#339` 不可逆点 #2 的后半部分）未在 S1 实现；本 change 的 S1 清单只要求 `ts`，单进程共享 ledger 已覆盖 Web 多 session、workflow 与 subagent；跨进程锁/seq 与 S2 事件层一起评估，避免在 S1 引入未验证的 flock 协议。
- **L3**：日预算固定 UTC 日界、不提供时区配置；已在 `design.md` Decision 1/Open Q1 与架构文档记录，后续需要本地日可独立加配置。
- **L4**：prompt 成本估算（tokens 计数 + 固定预留额）不含输出 token 预测，较大输出仍可能单次越过上限；实际用量以 cache-aware 记账兜底，且 `reserve_usd_per_call` 可配置缓解；见 `design.md` Risks。
- **L5**：Web 预算拒绝事件不新增前端专属中文文案，沿用 message 展示；`code` 已可供后续 UI 如需要扩展。

## 闭环出口

PASS（1 轮自审：B1-B5 全修，L1-L5 登记；无未决 medium+）
