# Design: Supervisor S1 补闸——ledger ts、Web 记账与全局 USD 日预算

## Context

基线 `b6de3855` 上：

- `CostLedger.record`（`agent/cost_tracker.py`）记录 model/token/cost/cache/归因键，但 entry 无 `ts`，不能按日聚合；
- `AgentLoop` 只在 `_record_llm_cost` 中记录调用后成本，没有在 `_call_llm` 前判定 budget；
- 全局只有 `WorkflowBudget`（单 workflow）与 `BudgetTracker`（单 subagent run），没有跨 run / workflow 的 USD 日上限与调用前 reserve；
- Web `SessionManager` 构造 `AgentLoop`/`SubAgentManager` 时不传 `cost_ledger`，导致 Web 侧零记账；无 node/run 归因键的调用在 `bill()` 中被四维归因维度忽略；
- benchmark 的 `$/resolved-task` 由 `TaskResult` 的 token 字段独立计算（`benchmarks/statistics.py`、`benchmarks/report.py`），不能因 ledger/预算改动而破坏。

## Goals / Non-Goals

**Goals**

- ledger 每条 entry 带 UTC `ts`，支持按 UTC 日 cache-aware rollup；
- 无 node/run 归因的调用进入 `bill()["unattributed"]`，且既有三维/四维账单不变；
- 新增全局 USD 日预算（跨 run/workflow）与分派前 reserve，超限调用/新任务被拒并携带明确原因；
- preflight 位于 `_call_llm` 之前；Web 侧接入共享 `CostLedger`，所有预算阈值默认 0 = 不限/可回退；
- `$/resolved-task` 与 72 任务 benchmark 契约保持可计算、兼容。

**Non-Goals**

- 不做 `Message.source`、Thread、Router、Trigger、Watchdog（S2/S3）；
- **不做跨进程持久化 reservation（预扣）账本**：`_reservations` 为单进程内存态，只保证共享同一 `CostLedger` 实例的调用/任务之间同步原子一致；`flush`/日 rollup 已用文件锁与 seq allocator 保证已落盘成本跨进程汇总，但 CLI 与 Web 同时并发发起的新调用仍可能各自看到同一剩余额度并分别预扣，超卖窗口最多为各进程在途未释放预扣额之和（当前不实现跨进程原子占额/租约超时回收，列为后续评估项）；
- 不做 ledger 文件轮转/压缩；
- 不改 `WorkflowBudget` 默认值、四维语义、stop_new/drain 语义；
- 不引入外部计费/配额服务，不修改 benchmark 报告 schema。

## Decisions

### Decision 1: `ts` 为 UTC ISO-8601，日 rollup 固定按 UTC 日

`CostLedger.record` 写 `ts = datetime.now(timezone.utc).isoformat()`（默认），并接受可选 `ts=` 与构造参数 `now_fn` 用于确定性测试。`daily_cost_usd(day)` 将 `ts` 解析后转 UTC 取日期，默认 `day=None` 用当前 UTC 日；成本口径使用 `cost_cached`/`compute_cost_cached`（cache 四档、未知模型按价表均值估算，不静默记 0）。旧 JSONL 条目缺 `ts` 可 load、可参与 legacy `total()/bill()`，但不计入按日 rollup。

理由：UTC 日界避免本机时区/夏令时漂移；cache-aware 口径与 benchmark 成本计算一致。备选「按本地时区日界」会在跨时区运行/测试中不确定，否决。

### Decision 2: 日预算与预扣状态放在共享 `CostLedger`

在 `CostLedger` 上增加 `daily_usd_limit`（默认 0 = 不限）、`reserve_usd_per_call`（默认 0）、`_reservations: dict[str, BudgetReservation]` 与同步方法 `reserve_daily_usd(amount, label=...)` / `release_daily_reservation(token)` / `check_daily_budget()` / `available_usd()` / `reserved_usd()` / `daily_budget_snapshot()`。预扣判定：`remaining = limit - used - reserved`；`remaining <= 1e-12` 或 `requested > remaining + 1e-12` 时抛 `DailyBudgetExceeded`；恰好等于上限允许。`limit == 0` 返回 non-enforced 凭证，不记录预扣、不改变行为。所有对 `_entries`/`_reservations` 的状态变更同步完成（asyncio 协作调度下原子）。

理由：`CostLedger` 已经是 root loop / SubAgentManager / workflow / benchmark 的共享对象，挂在这里无需引入第二套全局单例或改造所有调用链；Web `SessionManager` 创建一个实例即可跨 session/run/workflow 共享。备选「新建全局 BudgetManager」需要每个构造点额外传参且容易漏接，否决。

### Decision 3: `unattributed` 桶作为 `bill()` 的新顶层键

`bill()` 保留既有 `by_session`/`by_phase`/`by_tool` 与 `by_workflow`/`by_node`/`by_depth`/`by_edge` 语义（无归因键记录仍不进四维桶）；新增 `unattributed = {tokens, cost, estimated}`，累计 `workflow_id is None and node_id is None` 的 entry（根 loop/Web/CLI 等）。`daily_unattributed(day)` 与 `daily_budget_snapshot(day)["unattributed"]` 提供按日视图。

理由：兼容铁律测试锁定 `by_node == {}`（无键记录）且 JSONL 历史依赖三维账单字节稳定；新增独立桶既满足「无 node/run 归属也要能记账」又不破坏既有聚合。

### Decision 4: 预算 preflight 前移到 `_call_llm` 之前，入口任务准入同步检查

- `AgentLoop.run` 入口调用 `_preflight_run_budget()`：日预算已无余额时在写任何消息/调 provider 前抛 `DailyBudgetExceeded`。
- `AgentLoop._run` 每轮在 `await self._call_llm(...)` 之前调用 `_preflight_budget_before_llm(contextualized, tools)`：
  1. 通过 `SubAgentManager.check_workflow_budget_before_llm()` 委派当前 workflow 调度器的 `preflight_llm_call_budget()`（`_raise_if_budget_exceeded`），超限在调用前抛 `WorkflowBudgetExceeded`；
  2. 若日预算启用，估算 prompt tokens（`MemoryManager.count_tokens(messages)` + tools schema 字符数/4）用 `compute_cost_cached(model, prompt_tokens, 0, 0, 0).cost + reserve_usd_per_call` 作为预扣额，调用 `reserve_daily_usd(...)`；不足在调用前抛 `DailyBudgetExceeded`；
  3. 预扣凭证在包含 `_call_llm`/`after_llm_call`/`_record_llm_cost` 的 `try/finally` 中释放，保证成功/异常/取消均不泄漏。
- 入口准入：`SubAgentManager._check_admission` 在创建 run record 前 `check_daily_budget`；`WorkflowScheduler._dispatch` 在 `state.status=started` 前检查日预算，失败时 `_mark_budget_stop("daily_usd")`、记录 `_budget_detail` 与 `diagnostics.daily_budget`、返回 False（envelope `status=budget_exceeded`，`budget.reason` 可读）；foreach 子项经 manager 准入；Web `run_session` 的 `run_agent` 在 append 用户消息前检查，失败走既有 error/done(error) 事件路径并带 `code=daily_usd_budget_exceeded` 与结构化 `reason`。

理由：只在记账后检查无法阻止已经发出的下一次 provider 调用，也无法阻止并发任务同时通过检查；在调用/派发前预扣把超卖窗口收窄到单进程同步段。入口检查让「新任务」在产生副作用（写用户消息/创建 run record）前就被拒绝。

### Decision 5: 配置与回退

新增顶层配置段 `cost_budget`，字段 `daily_usd` 与 `reserve_usd_per_call` 默认均为 `0`；解析走 `_require_section` + `_parse_non_negative_float`，显式 null/负数/bool/字符串拒绝（与 workflow budget 的 `0 = 不限、null 拒绝` 一致）。`daily_usd = 0` 即完全回退到既有行为；示例见 `asterwynd.example.yaml`，说明见 `docs/architecture.md`。

理由：沿用 issue #196 / workflow-budget 的「默认无上限、显式才设限」口径与严格解析；提供零成本回退开关。

### Decision 6: Web 全局共享 ledger 与显式拒绝原因

`SessionManager.__init__` 创建 `self.cost_ledger = CostLedger(daily_usd_limit=config.cost_budget.daily_usd, reserve_usd_per_call=...)`（支持显式注入 `cost_ledger=` 便于测试），并在 `_create_session` 中传给 `SubAgentManager` 与 `AgentLoop`；`TeamService` 从 `manager.cost_ledger` 继承并注入记忆 review。Web 新 run 被拒时 `error_data` 格式保持既有 `message`（`DailyBudgetExceeded: ...`），附加 `code="daily_usd_budget_exceeded"` 与 `reason=exc.to_dict()`；`done` 仍为 `stop_reason="error"`，`resume_snapshot` 未消费、用户消息未写入。CLI `agent/main.py` 构造 ledger 时读取 `cost_budget`，并在 `_run_agent_with_cli_streaming` 捕获 `DailyBudgetExceeded` 输出 `【预算拒绝】...` 返回 `RunResult(StopReason.ERROR, error=...)`。

理由：Web 是 Supervisor 运行面；共享 ledger 使所有会话/子任务/群聊 review 在同一日预算内记账；`code/reason` 让前端/调试与测试能识别具体拒绝原因，不改变既有错误事件基本形状。

### Decision 7: 保持 benchmark `$/resolved-task` 与旧条目兼容

不修改 `TaskResult`/报告/统计口径；`CostLedger` 新增字段全部 additive，默认 `daily_usd=0` 时 benchmark `CostLedger()` 行为不变（仅 entry 多 `ts`）。新增兼容回归验证 `cost_per_resolved` / `cost_per_resolved_summary` 数值不变，并验证 ledger 按日成本与同组 token 的 cache-aware 总额一致。

## Interfaces & Data

- `CostLedger(..., daily_usd_limit=0.0, reserve_usd_per_call=0.0, now_fn=None)`
  - `record(..., ts: str | None = None)` → entry 新增 `"ts"`
  - `daily_cost_usd(day=None) -> float` / `daily_spend_usd(day=None) -> float`
  - `daily_unattributed(day=None) -> dict`
  - `daily_budget_snapshot(day=None) -> dict`
  - `reserve_daily_usd(amount_usd=0.0, *, label=None, day=None) -> BudgetReservation`
  - `release_daily_reservation(reservation) -> None`
  - `check_daily_budget(*, day=None, label=None) -> None`
  - `reserved_usd(day=None)` / `available_usd(day=None)`
- `DailyBudgetExceeded(RuntimeError)`: `.code == "daily_usd_budget_exceeded"`, `.day`, `.used_usd`, `.reserved_usd`, `.requested_usd`, `.limit_usd`, `.label`, `.to_dict()`；`str(exc)` 含 `daily USD budget exceeded for <UTC date> UTC` 与四项金额。
- `AsterwyndConfig.cost_budget: CostBudgetConfig{daily_usd, reserve_usd_per_call}`。
- Web error event: `{"type":"error","data":{"message":"DailyBudgetExceeded: ...","code":"daily_usd_budget_exceeded","reason":{...}}}`。
- Workflow envelope: `status="budget_exceeded"`, `budget.exceeded_dimension="daily_usd"`, `budget.reason`；root node reason 同样携带可读原因；`diagnostics.daily_budget` 为 `exc.to_dict()`。

## Error Handling & Failure Isolation

- `reserve_daily_usd` 被拒不修改 `_reservations`；`release_daily_reservation` 幂等（不存在 id 不报错）。
- `AgentLoop` 预扣释放位于 `try/finally`；`_call_llm` 抛异常、`after_llm_call` 抛异常、任务取消均释放；预算 preflight 抛异常发生在 `_call_llm` 前，不产生半截请求。
- Web 预算拒绝走既有 `except Exception` 错误路径，写 error trace、发 error+done(error)，不写用户消息，`agent_run_started=False` 保留 resume snapshot。
- Workflow 分派被拒不抛未捕获异常，映射为既有 `budget_exceeded` envelope；后续节点在 stop_new 下收敛，不新建 run。
- `CostLedger.load` 遇到旧条目缺 `ts` 不改写历史（`_flushed_count` 语义不变）；`daily_cost_usd` 忽略无 `ts`/非法 `ts` 条目。
- 预算拒绝不会把成本记成假 0：成功调用仍由 `_record_llm_cost` 按实际 usage 四档记账；未知模型按 `compute_cost_cached` 均值估算并保留 `estimated`。

## Testing Strategy

- 单元：`tests/agent/test_supervisor_s1_cost_gate.py` 覆盖 `ts` 写入/JSONL 往返/旧条目兼容、UTC 日界 rollup、reserve/release/精确到上限/被拒无泄漏/次日重置/不限模式、`unattributed` 桶与四维兼容、loop 入口与调用前拦截（含第二次迭代）、异常释放、workflow 预算 preflight、subagent/workflow 投递前拒绝。
- Web：`tests/web_tests/test_supervisor_s1_cost_gate.py` 覆盖 SessionManager 共享 ledger、`ts`/unattributed/daily_cost、flush 路径、配置注入 `daily_usd`、新 run 拒绝事件字段与消息不落库、run 内第二次调用被拒。
- 配置：`tests/agent/test_config.py` 覆盖默认值、覆盖、负值/bool/字符串/null/非映射拒绝。
- Benchmark 兼容：`tests/benchmark/test_supervisor_s1_cost_compat.py` 覆盖 `$/resolved-task` 与 ledger 日 rollup 同口径、自托管 0 成本仍可计算。
- 回归：相关既有测试集 `tests/agent/subagent`、`tests/agent/test_loop.py`、`tests/agent/test_cost_ledger.py`、`tests/agent/test_config.py`、`tests/web_tests`、`tests/benchmark`；CI 最小检查 `openspec validate --all --strict`、瘦项目规则 checker、witnessloop check；benchmark smoke（`benchmark-gate ... --skip-p95`）。

## Risks / Trade-offs

- [Risk] prompt token 估算（chars/4 或 tiktoken）与实际 usage 有偏差，可能过早拒绝或低估预扣。Mitigation：预扣只在 `daily_usd_limit > 0` 时生效；实际成本仍以 usage 记账（cache-aware）；可配置 `reserve_usd_per_call` 覆盖输出余量；限制边界以 `daily_usd > 0` 显式启用。
- [Risk] 日预算按 UTC 日划分，与用户本地午夜不一致。Mitigation：固定 UTC 并写入文档/测试；需要按本地日可未来扩展配置。
- [Risk] 共享 `CostLedger` 在单进程内无锁异步安全，跨进程同时写 ledger 仍可能竞争。Mitigation：S1 仅承诺单进程共享（Web SessionManager/CLI 单进程）；跨进程锁/seq allocator 单列后续改造，`flush` 既有 cursor 逻辑不变。
- [Risk] 旧 `ledger.jsonl` 条目无 `ts`，日 rollup 不计入历史成本。Mitigation：兼容加载并保留 legacy 账单；从本 change 起所有新 entry 均带 `ts`；文档明确边界。
- [Risk] 在 workflow 节点 loop 内新增 preflight 抛 `WorkflowBudgetExceeded` 会改变多轮迭代节点超限后的收尾状态（从跑完变 `budget_exceeded`）。Mitigation：已有单节点单调用测试不触发；调度器仍通过 `budget_exceeded` envelope 收敛，新增回归验证不会发出下一次 LLM 调用。
- [Risk] `unattributed` 桶与既有四维桶口径容易被误读。Mitigation：仅新增顶层键，不改四维键；spec/架构文档明确其定义（无 workflow_id 且无 node_id）。

## Open Questions

- 无未决问题；设计阶段待定的「预算是否按本地日」「reserve 金额口径」「拒绝错误形状」已在决策 1/2/4 定稿并在 `reviews/grill-design.md` 记录确认结果。

## Review Fix Round（2026-12-16，独立审阅 findings 修复）

- **H1 持久化/跨进程 rollup**：`CostLedger` 新增 `ledger_path`（CLI/Web 启动传 `~/.asterwynd/ledger.jsonl`），预算启用时启动加载；record 自动落盘；`flush` 在 `agent/file_lock.py` 独占文件锁下尾读分配全局 `seq`；日预算操作增量读取其他进程新增条目；`WorkflowStore.append_event` 同样经单一 allocator 签发 `seq`；`_parse_non_negative_float`/`_parse_positive_float` 与 `CostLedger` 拒绝非有限数值（`.nan`/`.inf`）。
- **H2 workflow 预算收敛**：`WorkflowScheduler` 统一 `_note_daily_budget` / `_is_daily_budget_reason`；foreach 项异常/`budget_exceeded` envelope 与单节点运行中 `DailyBudgetExceeded` 均经 `_mark_budget_stop("daily_usd")` 收敛为 `status=budget_exceeded` envelope（`exceeded_dimension="daily_usd"`、`budget.reason`、`diagnostics.daily_budget`），不再落成 `failed` / `all foreach items failed`。
- **H3 审阅证据真实性**：review 文档与 manifest 明确标注为同一 worker 自审、`review_status=pending-independent-review`；独立零记忆审阅由主控另行执行并绑定真实证据（见各 review 顶部状态说明与 manifest 的 `reviewer_run_id/author_run_id`）。
- **M4 分派前估算+预扣**：`AgentLoop.run` / Web `run_session` / `SubAgentManager` 准入 / `WorkflowScheduler._dispatch` 在产生 run_started、用户消息、run record 或节点启动前估算并 `reserve_daily_usd`；不足直接 `DailyBudgetExceeded` 且无半初始化副作用；run 预扣经派发→首轮调用复用/补扣→异常或终态释放，队列取消释放。
- **M5 loop 外调用统一预算+记账**：新增 `agent/llm_budget.py::call_chat_with_budget`；`LLMSummarizer`、`MemoryDedupJudge`、`LLMMemoryReviewer`、`WorkflowAggregator`/scheduler summarizer、`PublishBusMessage` 摘要、`SaveMemory` judge、`MemoryManager` 压缩全部接入共享 ledger 的 reserve/record/release；超预算在 provider 调用前拒绝，limit=0 时仍记账。
- **N6/N7**：YAML 非有限数值测试与上述路径测试补齐（`tests/agent/test_supervisor_s1_cost_gate.py`、`tests/web_tests/test_supervisor_s1_cost_gate.py`、`tests/agent/subagent/test_supervisor_s1_workflow_budget.py`、`tests/agent/test_supervisor_s1_loop_external_budget.py`、`tests/agent/test_config.py`）。


## Review Fix Round 2（2026-12-16，第二轮独立复审 findings 修复）

- **[HIGH] Web resume 预算预扣按完整重建历史估算**：`web/session.py::run_agent` 调 `reserve_run_budget` 时传 `resume_snapshot=session.resume_snapshot`（`AgentLoop.reserve_run_budget` 合并快照消息后再估算 prompt/tools）；快照历史导致预算不足时在 append 用户消息 / 清空快照 / 发 `run_started` 之前直接拒绝，无半初始化副作用。回归见 `tests/web_tests/test_supervisor_s1_cost_gate.py`。
- **[MEDIUM] 跨进程并发 reserve 明确边界（非目标）**：保留单进程内存态预扣 + 文件锁下跨进程日 rollup（已落盘成本）。本版本 SHALL 只承诺共享同一 `CostLedger` 实例的调用/任务预扣一致；跨进程并发 reserve 不做原子占额/租约回收，风险（CLI+Web 同时启动时可能超卖，窗口最多为在途预扣之和）写入本 design、`openspec/specs/cost-governance/spec.md`、`docs/architecture.md` 与 README。需要严格跨进程上限时由部署层串行化入口或后续版本接入外部配额服务。
- **[MEDIUM] Ephemeral CostLedger 不写默认 home ledger**：`AgentLoop.run` 仅在 `cost_ledger.ledger_path` 显式配置（CLI/Web 默认注入 `~/.asterwynd/ledger.jsonl`）时 flush；benchmark / 测试 / 临时无路径 `CostLedger()` 不再回落写真实 home ledger。`CostLedger` 无论 `daily_usd_limit` 是否为 0 都在构造时加载持久化历史，`total()`/`bill()` 返回前增量刷新磁盘新增条目。
- **[MEDIUM/LOW] Workflow 预扣前移到 `create_subagent` 之前 + 失败清理 + foreach 状态**：`WorkflowScheduler._launch_run` 先经 `SubAgentManager.reserve_dispatch_budget` 估算并预扣（失败不创建 session），再把预扣凭证移交给 `run_subagent(budget_reservation=...)` 复用；`create_subagent` 后任何失败经 `_discard_empty_subagent` 回滚孤儿 session 与 spawn 计数并幂等释放预扣。foreach 仅把真实派发成功的项计入 `state.runs` / `subagent_ids` / `run_ids`，不再写空 `subagent_id`/`run_id` 或按 `len(items)` 计数；单节点/聚合 llm 同样不把预派发拒绝计成 run。
- **[NIT]**
  - `MemoryReviewService.record_usage` 恢复默认 ledger 记账（自定义/注入 reviewer/judge 的 `on_usage` 不再漏账）；内置 `LLMMemoryReviewer`/`MemoryDedupJudge` 经 `_record_budgeted_usage` 回调避免与 `call_chat_with_budget` 重复记账。
  - `AgentLoop` 默认构造的 `SubAgentManager` 继承 `cost_ledger`（显式注入的 manager 自带账本不覆盖）。
  - `agent/file_lock.py` 尾读跳过尾部无 `seq` legacy 行并返回最近正向 seq；`CostLedger.flush` 在副本上分配 seq，写失败重试在锁内按最新尾号重新分配，避免与其他进程冲突。
  - 补回归：`WorkflowStore` 多进程并发 seq、多 item foreach 部分拒绝状态、Web resume 预扣、limit=0 启动加载/bill/total refresh、flush retry、legacy tail、ephemeral 不落 home ledger、默认 manager 继承 ledger、自定义 memory review usage 落账。


## Review Fix Round 3（2026-12-16，第三轮独立复审 findings 修复）

- **[MEDIUM] wait 超时不提前释放仍在运行 run 的预扣**：`run_subagent(wait=True, timeout_s)` 的超时只让等待方离开，run 仍可能在排队/运行；`_enqueue_run` 异常走 `_handle_enqueue_failure`，仅当 run 不在 `_pending`/`_active_tasks` 等活跃跟踪集合时才释放预扣并回滚悬空 run。活跃 run 继续持有预扣，首轮 loop 复用它，终止清理负责最终释放。`CostLedger.reservation_active` 校验凭证是否仍在本账本 `_reservations` 中；`AgentLoop._active_reservation_amount` 只把活跃 enforced 凭证计入 covered，已释放/失效凭证会触发完整补扣或 `DailyBudgetExceeded`，不再绕过预扣。
- **[NIT] `resume_subagent` 入队异常回滚**：与 `run_subagent` 共用 `_handle_enqueue_failure`；入队抛出异常且 run 未被活跃跟踪时释放 reservation、移除悬空 run record 并复位 session 状态，活跃 run 的超时/取消则保留预扣。
- **[NIT] 任务 5.1 如实表述**：`tasks.md` 5.1 改为 worker 自审记录并明确 `## 闭环出口` 仍为「待独立审阅」而非 PASS；独立审阅证据继续保持 pending，等待主控执行 final 独立复审并按真实审阅者标识/报告绑定。


## Review Fix Round 4（2026-12-16，Final 独立复审 finding 修复）

- **[MEDIUM] 跨 UTC 午夜的 reservation 不能作为当日 covered**：`BudgetReservation` 的 `day` 是预扣所属 UTC 日；`CostLedger.reservation_active(reservation, *, day=None)` 现在要求凭证仍在 `_reservations`、enforced，且其 `day` 等于目标日（默认由注入时钟 `_now_fn` 计算当前 UTC 日），并新增 `current_day()`。`AgentLoop._active_reservation_amount` 同步校验凭证日期；preflight 遇到已释放或跨日失效凭证时释放其旧 hold（幂等）并清零 covered，随后按当前 UTC 日重新估算预扣；当日额度已满则抛 `DailyBudgetExceeded`，不会调用 provider。回归测试注入时钟跨 `23:59Z → 00:01Z`，分别验证「当日 100% 占满时拒绝」与「当日有余额时重新预扣、调用期间持有新日凭证、结束后释放」。
- **日期边界自查**：`reserved_usd`/`available_usd`/`check_daily_budget`/`reserve_daily_usd` 均按当前 UTC 日（或显式 `day`）过滤/记账；旧日凭证不占用新日额度且 release 幂等；manager/scheduler/Web/`llm_budget` 的新预扣都按当前 UTC 日创建，跨日旧凭证在 loop preflight 被识别、释放并按新日重新预算或拒绝。独立审阅证据仍保持 pending（非 PASS）。

## Final 独立审阅记录（PASS，2026-12-16）

- **独立审阅者**：独立零记忆 Orca worker（terminal `structworker_9b20c0ee-4131-483c-b246-f340fa7057dd`，dispatch `ctx_326d6215e8cd`，task `task_9f62b864b6e7`），与实现 worker（session `orca_session_id:6cfb5447-ee84-4bda-bbe9-d5671cec08fd`，author id `worker-self-review-6cfb5447-ee84-4bda-bbe9-d5671cec08fd`）不同。
- **审阅对象**：head `7ceaa11b0d88f9959c412c1b521e8f34748b0b3a`（含 `2c9bb4b5eab58b6cec2e5887f5ec5b8b7b7c9ef7` pending manifest）。
- **结论**：**PASS**，可作 S2 基线；跨 UTC 日预扣修复实测正确，前几轮 findings 与 S1 验收复核无回归（定向 157 passed、核心预算/subagent/loop/benchmark 950 passed、Web 75 passed、`openspec validate --all --strict` 29 passed）。
- **证据绑定**：三份 manifest `reviewer_run_id=structworker_9b20c0ee-4131-483c-b246-f340fa7057dd`、`author_run_id=worker-self-review-6cfb5447-ee84-4bda-bbe9-d5671cec08fd`、`review_status=PASS`；前文出现的 `pending-independent-review` 为 Final 复审前历史状态，已由本次真实独立审阅结论替代。
