# cost-governance 规格

## Purpose

定义 Asterwynd 的成本治理能力域：CostLedger 条目 UTC 时间戳与按日 rollup、无 node/run 归因的 `unattributed` 桶、全局 USD 日预算配置与分派前预扣，以及 AgentLoop / Web / SubAgentManager / WorkflowScheduler 的预算 preflight 与明确拒绝语义；默认 `0 = 不限` 作为回退开关，保持既有账单与 benchmark `$/resolved-task` 契约。
## Requirements
### Requirement: CostLedger 条目时间戳与按 UTC 日 rollup

`CostLedger.record` SHALL 为每条记录的 `ts` 字段写入 UTC ISO-8601 时间戳（带时区），SHALL 支持可注入时钟与显式 `ts` 以支持确定性测试；`flush`/`load` SHALL 保留 JSONL 往返中 `ts` 字段。`CostLedger` SHALL 提供 `daily_cost_usd(day)`，按 UTC 日期汇总当日 entry 的 cache-aware 美元成本（使用 `cost_cached` 或 `compute_cost_cached`，未知模型按价表均值估算并保留 `estimated` 语义）。缺少 `ts` 的旧 entry SHALL 仍可加载并参与 `total()`/`bill()`，SHALL NOT 计入任何按日 rollup。

#### Scenario: record 写入 UTC 时间戳并可往返

- **GIVEN** 一个 `CostLedger`（固定 UTC 时钟 `2026-12-16T10:30:00Z`）
- **WHEN** 调用 `record("gpt-4o-mini", 1000, 500, ...)` 并执行 `flush` 到 JSONL 再 `load`
- **THEN** entry 的 `ts` SHALL 为 `2026-12-16T10:30:00...+00:00`
- **AND** flush 后的 JSONL 行 SHALL 包含同一 `ts`
- **AND** load 后 `daily_cost_usd("2026-12-16")` SHALL 等于 flush 前值

#### Scenario: 日 rollup 按 UTC 日界切分

- **GIVEN** 两个调用分别记录在 `2026-12-16T23:59Z` 与 `2026-12-17T00:01Z`
- **WHEN** 分别查询两日的 `daily_cost_usd`
- **THEN** 两日金额 SHALL 各自只包含当日记录
- **AND** `daily_budget_snapshot(day)` SHALL 报告 `date`、`used_usd`、`reserved_usd`、`remaining_usd`、`enforced` 与当日 `unattributed`

#### Scenario: 旧条目缺 ts 兼容加载

- **GIVEN** JSONL 中存在一条不含 `ts` 的旧版 ledger entry
- **WHEN** `CostLedger.load` 加载该文件
- **THEN** 加载 SHALL 成功且 legacy `bill()`/`total()` 仍包含该条目
- **AND** `daily_cost_usd(...)` SHALL NOT 将其计入任何日期

### Requirement: CostLedger 的 unattributed 桶

`CostLedger.bill()` SHALL 新增顶层 `unattributed` 桶（形状 `{tokens, cost, estimated}`），汇总既没有 `workflow_id` 也没有 `node_id` 的 entry（根 loop / Web session / CLI / 非 workflow 调用）；已有 `by_session`/`by_phase`/`by_tool` 与 `by_workflow`/`by_node`/`by_depth`/`by_edge` 的既有口径 SHALL 保持不变（无归因键的 entry 仍 SHALL NOT 进入四维归因桶）。`daily_unattributed(day)` 与 `daily_budget_snapshot(day)["unattributed"]` SHALL 提供按日视图。

#### Scenario: 无 node/run 归属调用进入 unattributed

- **GIVEN** 一条无 `workflow_id`/`node_id` 的调用与一条带 `workflow_id`+`node_id` 的调用
- **WHEN** 读取 `bill()`
- **THEN** `bill()["unattributed"]` SHALL 只汇总前者（tokens/cost/estimated）
- **AND** 后者 SHALL 出现在 `by_workflow`/`by_node` 中且不计入 `unattributed`
- **AND** 既有兼容断言 `by_node` 对无键记录为空 SHALL 继续成立

### Requirement: 全局 USD 日预算配置与分派前预扣

系统 SHALL 提供顶层配置段 `cost_budget`：`daily_usd`（默认 `0`，表示不限）与 `reserve_usd_per_call`（默认 `0`）；两项 SHALL 只接受非负数值，显式 `null`、负数、bool、字符串 SHALL 报 `ConfigError`。`CostLedger` SHALL 支持 `daily_usd_limit`、`reserve_usd_per_call` 与同步的 `reserve_daily_usd` / `release_daily_reservation` / `check_daily_budget` / `reserved_usd` / `available_usd` API；预扣 SHALL 在 `used + reserved + requested > limit` 或已无余额时拒绝并抛出 `DailyBudgetExceeded`，异常 SHALL 携带 `code="daily_usd_budget_exceeded"`、`day`、`used_usd`、`reserved_usd`、`requested_usd`、`limit_usd`、`label` 与可读 `message`，被拒 SHALL NOT 改变已记录预扣；释放 SHALL 幂等。`daily_usd_limit == 0` SHALL 表示不限且不强制执行预扣。

#### Scenario: 预扣超限被拒且原因明确

- **GIVEN** `CostLedger(daily_usd_limit=1.0)` 与一次 0.6 的预扣
- **WHEN** 再次请求 0.6 的预扣
- **THEN** 第二次预扣 SHALL 抛出 `DailyBudgetExceeded`
- **AND** 异常 message SHALL 包含 `daily USD budget exceeded`、UTC 日期与 used/reserved/requested/limit 金额
- **AND** 已存在的 0.6 预扣 SHALL 保持不变

#### Scenario: 释放与跨日重置

- **GIVEN** 一个已释放的预扣凭证与一个 UTC 时钟跨越午夜
- **WHEN** 再次释放同一凭证并查询次日余额
- **THEN** 释放 SHALL 幂等且 `reserved_usd()` 不包含已释放预扣
- **AND** 次日 SHALL 重新获得完整日预算

#### Scenario: 零上限回退到不限

- **GIVEN** `cost_budget.daily_usd` 未配置或为 `0`
- **WHEN** 发生任意金额的调用或预扣请求
- **THEN** 预扣 SHALL 返回 non-enforced 凭证且不拒绝
- **AND** 既有行为 SHALL 不变

### Requirement: Budget preflight 先于 LLM 调用与新任务准入

`AgentLoop` SHALL 在真正调用 provider 的 `_call_llm` 之前执行预算 preflight：先检查当前 workflow 四维预算（超限 SHALL 抛 `WorkflowBudgetExceeded`），再在日预算启用时按 prompt 估算成本 + `reserve_usd_per_call` 预扣日预算；额度不足 SHALL 在 `_call_llm` 之前抛 `DailyBudgetExceeded`，SHALL NOT 调用 provider。每次调用结束时（包括异常/取消）SHALL 释放预扣。`AgentLoop.run` 入口、Web session 新 run、`SubAgentManager` 准入与 `WorkflowScheduler` 节点派发前 SHALL 检查日预算；新任务超限 SHALL 被拒且返回明确原因。`WorkflowScheduler` 超限 SHALL 收敛为既有 `status="budget_exceeded"` envelope（`budget.exceeded_dimension="daily_usd"` 且 `budget.reason` 可读），SHALL NOT 抛出未捕获异常。Web 新 run 拒绝 SHALL 返回 `error` 事件（`code="daily_usd_budget_exceeded"` 与结构化 `reason`）与 `done(stop_reason="error")`，SHALL NOT 写入用户消息或调用 LLM。Web `SessionManager` SHALL 构造共享 `CostLedger` 并注入所有会话的 `AgentLoop`/`SubAgentManager`/群聊记忆 review；无 node/run 归属的 Web 调用 SHALL 进入 `unattributed` 桶。CLI SHALL 按 `cost_budget` 构造 ledger 并输出可读拒绝原因。benchmark 的 `$/resolved-task` 计算口径与 `TaskResult` 契约 SHALL 保持不变且仍可计算。

#### Scenario: 第二次迭代在调用前被日预算拦下

- **GIVEN** 启用 `daily_usd_limit` 的 ledger，第一次调用后实际成本超过上限
- **WHEN** `AgentLoop` 尝试进行下一轮迭代
- **THEN** `DailyBudgetExceeded` SHALL 在 `_call_llm` 之前抛出
- **AND** provider 调用次数 SHALL 保持为 1
- **AND** 预扣余额 SHALL 归零

#### Scenario: Web 新 run 被拒且不落用户消息

- **GIVEN** 一个已用尽当日预算的 Web `SessionManager`
- **WHEN** 调用 `run_session(session, "hi", ...)`
- **THEN** 事件流 SHALL 包含 `error`（`code="daily_usd_budget_exceeded"`、message 含 `daily USD budget exceeded`）与 `done(stop_reason="error")`
- **AND** LLM SHALL NOT 被调用且 `session.messages` SHALL NOT 包含该用户消息

#### Scenario: workflow 节点派发被日预算拒绝

- **GIVEN** 一个共享 ledger 已用尽当日预算的 `SubAgentManager`
- **WHEN** `WorkflowScheduler` 派发一个 subagent 节点
- **THEN** 返回 envelope 的 `status` SHALL 为 `budget_exceeded`
- **AND** `budget.exceeded_dimension` SHALL 为 `daily_usd`
- **AND** `budget.reason` SHALL 含 `daily USD budget exceeded`
- **AND** 节点 SHALL NOT 调用 LLM 且无未捕获异常逃出 `run()`

#### Scenario: benchmark $/resolved-task 保持可计算

- **GIVEN** 一组含 passed/passed_with_warnings/failed 的 `TaskResult` 与启用日预算的 ledger
- **WHEN** 调用 `cost_per_resolved` 与 `cost_per_resolved_summary`
- **THEN** 解析数、总成本与 `$/resolved-task` SHALL 与既有口径一致
- **AND** 同一组 token 记入 ledger 后的 `daily_cost_usd` SHALL 与 benchmark 总成本一致

### Requirement: CostLedger 持久化启动加载与跨进程 seq 单一 allocator

CLI 与 Web 启动构造 `CostLedger` 时 SHALL 使用持久化 `ledger.jsonl` 路径（默认 `~/.asterwynd/ledger.jsonl`）；无论 `daily_usd_limit` 是否为 `0`，构造时 SHALL 加载既有条目，`total()`/`bill()` SHALL 在返回前增量刷新其他进程新追加的已落盘条目；日预算相关操作（`daily_cost_usd` / `reserve_daily_usd` / `check_daily_budget` 等）SHALL 在文件锁下增量读取其他进程追加的新条目，使跨调用/跨进程日 rollup 不因进程重启重置。`CostLedger.record` SHALL 在配置持久化路径时自动落盘；未显式提供 `ledger_path` 的 ephemeral `CostLedger`（benchmark / 测试 / 临时实例）SHALL NOT 由 `AgentLoop.run` 自动 flush 到默认 home ledger。`flush` SHALL 在独占文件锁（flock/msvcrt）下通过尾读分配全局单调唯一的 `seq` 并追加条目，尾读 SHALL 跳过尾部无 `seq` 的 legacy 行并取最近正向 `seq`；写失败重试 SHALL 在锁内按文件最新尾号重新分配 `seq`，不得复用未成功落盘的旧序号。WORKFLOW `WorkflowStore.append_event` SHALL 同样经单一文件锁 + 尾读签发 `seq`，多 actor/多进程并发追加不得产生重复或乱序序号。日预算阈值 SHALL 校验为有限非负数值，`.nan`/`.inf` 等非有限配置 SHALL 报 `ConfigError`。

#### Scenario: 重启后日预算不重置

- **GIVEN** 进程 A 使用持久化 ledger 记录并落盘一条当日 $0.50 调用
- **WHEN** 进程 B 以同一文件与新 `CostLedger` 实例启动
- **THEN** 进程 B 的 `daily_cost_usd` SHALL 包含该 $0.50
- **AND** 剩余额度不足时新调用/任务 SHALL 在调用前被拒

#### Scenario: 多进程并发追加 seq 唯一单调

- **GIVEN** 多个进程并发向同一 ledger / workflow events JSONL 追加记录
- **WHEN** 所有追加完成
- **THEN** 记录中的 `seq` SHALL 从 1 开始连续、唯一且按文件顺序单调递增

#### Scenario: limit=0 也加载并刷新历史

- **GIVEN** 一份已有记录的持久化 `ledger.jsonl` 与 `CostLedger(daily_usd_limit=0, ledger_path=path)`
- **WHEN** 构造实例、调用 `total()`/`bill()`，以及另一实例随后追加一条记录
- **THEN** 构造实例的 `bill()`/`total()` SHALL 包含既有记录与随后追加的新记录

#### Scenario: Ephemeral ledger 不污染 home ledger

- **GIVEN** HOME 已隔离且一个没有 `ledger_path` 的 `CostLedger` 被 `AgentLoop.run` 使用
- **WHEN** run 结束（产生 usage）
- **THEN** `~/.asterwynd/ledger.jsonl` SHALL NOT 被创建或追加

#### Scenario: legacy 尾行与 flush 重试 seq

- **GIVEN** JSONL 已有序号 1、2 且尾部有一条无 `seq` 的 legacy 行，或一次 flush 写失败后其他进程已追加
- **WHEN** 分配下一条 `seq` / 重试 flush
- **THEN** 新记录 SHALL 从最近正向 `seq` 续号，不得复用失败前分配的旧序号造成重复

#### Scenario: 非有限预算配置被拒

- **GIVEN** 配置中 `cost_budget.daily_usd` 或 workflow 预算字段为 `.nan` / `.inf`
- **WHEN** 加载配置
- **THEN** 系统 SHALL 报 `ConfigError`，不得静默视为不限

### Requirement: 分派前预算估算与预扣（不产生半初始化副作用）

`AgentLoop.run`、Web `run_session`/新任务、`SubAgentManager.run_subagent`/`resume_subagent` 与 `WorkflowScheduler._dispatch`/`_launch_run` SHALL 在产生 run 事件、写入用户消息、创建 run record、创建 subagent session 或启动节点之前，基于 prompt/task + system prompt + tool schema 估算首次调用所需 USD 并执行 `reserve_daily_usd`（或等价可用额度检查）；额度为正但不足时 SHALL 直接以 `DailyBudgetExceeded` 拒绝，SHALL NOT 产生 `run_started`、写入用户消息、创建 run record、创建 subagent session 或调用 provider。Web resume 预扣估算 SHALL 合并 `resume_snapshot.messages` 与本次输入，按完整重建历史估算；被拒 SHALL 保留 `resume_snapshot` 且不写入用户消息。`WorkflowScheduler._launch_run` SHALL 在 `create_subagent` 之前完成预扣，并把预扣凭证交 `run_subagent(budget_reservation=...)` 复用；`create_subagent` 后任何失败 SHALL 回滚孤儿 session、释放预扣且不得留下空 session。`WorkflowScheduler` foreach 的 `state.runs`/`subagent_ids`/`run_ids` SHALL 只统计实际派发成功的 run，SHALL NOT 按 `len(items)` 计数或写入空字符串占位。已持有预扣在目标 run 首轮调用复用（不足补扣）并在异常/取消/终止时释放；队列中取消/丢弃的 run 预扣 SHALL 释放，不得泄漏。`WorkflowScheduler` foreach 展开项与运行中节点触发 `DailyBudgetExceeded`（含 run 返回 `budget_exceeded` daily reason）SHALL 收敛为 `status="budget_exceeded"` envelope（`budget.exceeded=true`、`exceeded_dimension="daily_usd"`、可读 `budget.reason`），SHALL NOT 折叠为 `status=failed` 或 `all foreach items failed`。

#### Scenario: Web 剩余额度为正但不足估算

- **GIVEN** 日预算剩余 $0.0001，低于一次调用的估算预扣
- **WHEN** Web 发起新 run
- **THEN** SHALL 返回 `daily_usd_budget_exceeded` 错误事件
- **AND** SHALL NOT 写入用户消息、发出 `run_started` 或调用 LLM

#### Scenario: Web resume 按完整重建历史预扣且拒绝无副作用

- **GIVEN** 恢复会话持有包含大量历史的 `resume_snapshot`，剩余额度足够覆盖短输入估算但不足以覆盖快照历史 + 输入
- **WHEN** Web 发起新 run
- **THEN** 预扣估算 SHALL 包含 `resume_snapshot.messages`
- **AND** 拒绝时 SHALL 不写入用户消息、不清空 `resume_snapshot`、不发出 `run_started`、不调用 LLM

#### Scenario: foreach 项被日预算拒绝

- **GIVEN** 一个 foreach workflow 的项在准入或运行中触发 `DailyBudgetExceeded`
- **WHEN** workflow 收敛
- **THEN** envelope `status` SHALL 为 `budget_exceeded`、`budget.exceeded` SHALL 为 `true`、`exceeded_dimension` SHALL 为 `daily_usd`
- **AND** 不得报 `failed` / `all foreach items failed`

#### Scenario: foreach 部分项预扣被拒时的状态记账

- **GIVEN** 一个多 item foreach workflow，日预算只允许其中部分项完成派发预扣
- **WHEN** workflow 收敛
- **THEN** `state.runs` SHALL 等于实际派发成功的项数
- **AND** `subagent_ids`/`run_ids` SHALL 只包含真实 run 的非空 id，不得写入空字符串占位
- **AND** 被拒项 SHALL NOT 创建孤儿 subagent session

#### Scenario: workflow 预扣失败不留孤儿 session

- **GIVEN** 一个 workflow 节点在 `create_subagent` 前预扣被拒，或 `create_subagent` 后准入失败
- **WHEN** 节点收尾
- **THEN** 被拒时 SHALL NOT 创建 subagent session
- **AND** `create_subagent` 后失败 SHALL 回滚该空 session 并释放全部预扣

### Requirement: Loop 外 LLM 调用统一预算检查/预扣/记账

所有在 `AgentLoop` 之外发起的 LLM 调用（上下文压缩 `LLMSummarizer`、记忆 review `LLMMemoryReviewer`、写入去重 `MemoryDedupJudge`、workflow 汇聚 `WorkflowAggregator` 使用的 `LLMSummarizer`、消息总线 `PublishBusMessage` 摘要、SaveMemory 判官等）SHALL 经统一 budget-aware 调用路径执行：调用前按估算成本 `reserve_daily_usd`（预算启用时），调用后按 `response.usage` 记入共享 `CostLedger`（含 phase/tool_name 归因），并在 `finally` 释放预扣。日预算不足 SHALL 在 provider 调用前抛 `DailyBudgetExceeded` / 被各调用方按既有失败隔离处理，SHALL NOT 调用 provider 或泄漏预扣；即使日预算上限为 0（不限），配置了 ledger 的调用 SHALL 仍记账（不出现漏账）。

#### Scenario: SummarizeBus / 记忆 review 超预算不调 provider

- **GIVEN** 共享 ledger 当日预算已耗尽
- **WHEN** 触发 `PublishBusMessage` 摘要、记忆 review 或 dedup judge
- **THEN** provider SHALL NOT 被调用，预扣余额保持 0，ledger 无新增假记录，调用方按既有降级策略返回

#### Scenario: 上下文压缩与 workflow 汇聚记账

- **GIVEN** 启用共享 `CostLedger` 的 AgentLoop / WorkflowScheduler
- **WHEN** 发生上下文压缩或 collect 汇聚摘要调用
- **THEN** 调用 SHALL 经预算 helper 预扣/释放
- **AND** 实际 usage SHALL 写入 ledger 且带 `context_compaction` / `workflow_aggregation` phase 与对应 tool_name

### Requirement: 跨进程并发预扣为非目标（单进程内一致）

`CostLedger` 的预扣凭证/预扣额状态 SHALL 为单进程内存态（非持久化、无跨进程协调）。系统 SHALL 只保证共享同一 `CostLedger` 实例的调用/任务之间预扣判断同步一致，以及已成功落盘到 `ledger.jsonl` 的成本条目在文件锁下跨进程增量汇总；跨进程持久化 reservation（原子占额、超时回收、跨进程 release 落盘）SHALL 明确列为非目标。文档（design / README / architecture）SHALL 说明当前保证与风险：CLI 与 Web 等不同进程同时并发发起新调用时可能各自看到同一剩余额度并分别预扣，超卖窗口最多为各进程在途未释放预扣额之和；需要严格跨进程全局上限时 SHALL 由部署层串行化入口或在后续版本接入外部配额服务。

#### Scenario: 单进程共享 ledger 内预扣一致

- **GIVEN** 同一进程内多个 run / subagent / workflow 共享一个 `CostLedger` 实例
- **WHEN** 它们并发调用 `reserve_daily_usd`
- **THEN** 预扣判定 SHALL 同步原子生效，合计 `used + reserved` SHALL NOT 超过上限
- **AND** 任一预扣被拒 SHALL NOT 改变既有预扣集合

#### Scenario: 跨进程并发预扣的已知边界

- **GIVEN** 两个独立进程各自构造指向同一 `ledger.jsonl` 的 `CostLedger`，拥有同一剩余日额度
- **WHEN** 两进程在各自未落盘成本之前并发预扣
- **THEN** 本版本 SHALL NOT 承诺跨进程原子占额（明确非目标），风险 SHALL 在文档中如实声明；已落盘成本仍 SHALL 经文件锁增量汇总

### Requirement: 审议调用前预算预留与归因明细

系统 SHALL 在绑定审议的每次真实 LLM 调用前按非缓存输入估算与最大输出 token 做原子最坏预留，并在完成/取消/异常时释放差额；`CostLedger.record` SHALL 支持可选 `run_id`、`participant_id` 与 `usage_missing`，`CostLedger.entries()` SHALL 返回 cache/usage/estimated 明细供报告与 UI 实际统计。

#### Scenario: 调用取消释放预留

- **GIVEN** 一个受限 run 已为 LLM 调用预扣 tokens/cost
- **WHEN** 调用被取消或抛错
- **THEN** 未使用的预留 SHALL 被释放，预算账本不保留幽灵占用

#### Scenario: 缺 usage 显式标记

- **GIVEN** provider 返回响应但不返回 usage
- **WHEN** 受限 loop 记录成本
- **THEN** ledger SHALL 产生 `usage_missing=true` 条目，报告/manifest 标 `usage_unknown`
- **AND** 不得把缺失用量当作真实零用量静默完成

### Requirement: 零隐藏聚合与 accounting_incomplete 发布阻断

绑定图 SHALL 永不构造 `LLMSummarizer`，受信 collect 节点只调用无模型 handler 一次；报告与 manifest SHALL 从 ledger 实际条目统计 `aggregation_llm_calls`、`phase == workflow_aggregation` 条数与运行窗口 `workflow_id=None` 条数。任一非零或存在未归因条目 SHALL 判 `accounting_incomplete` 并阻断 manifest 发布。

#### Scenario: 隐藏汇聚调用阻断发布

- **GIVEN** 运行窗口内出现 `phase=workflow_aggregation` 或 `workflow_id=None` 的账本条目
- **WHEN** service 执行无模型 finalize
- **THEN** 必要报告仍按不完整标注写出，但 manifest SHALL NOT 发布
- **AND** `wait()` SHALL 返回结构化 `accounting_incomplete` 错误
