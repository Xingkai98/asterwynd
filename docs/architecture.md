# 架构说明

本文档记录 Asterwynd 的系统架构。它描述当前仓库已经具备的主要模块，后续需要随代码演进持续校准。

## 核心循环

`AgentLoop` 是核心调度器，位于 `agent/loop.py`。

```text
messages -> LLM -> tool_calls -> execute tools -> append results -> repeat
```

核心原则：

- `messages` 是 AgentLoop 的主要状态。
- LLM 调用、工具执行、记忆压缩、生命周期扩展和轨迹记录通过独立模块协作。
- tool-call 消息链必须保持合法，assistant 的 tool call 必须对应 tool result。run 在 tool_calls 与 tool_result 之间被打断时，run 起点会对「整条历史中无同 id 结果」的悬空调用补一条确定性、明确标记的合成 `tool_result`（Anthropic 序列化带 `is_error: true`）；`run()` finally 落盘前做 best-effort 补配对。SIGKILL/断电不在保证范围（issue #304）。

## 插件系统

当前系统包含以下关键子系统：

| 模块 | 文件 | 职责 |
| --- | --- | --- |
| ToolRegistry | `agent/tools/registry.py` | 工具注册、schema 暴露、工具执行 |
| ToolGovernance | `agent/tools/governance/` | 动态 Top-K 工具选择（BM25 + embedding）+ 稳定核心层 + 质量软降级 |
| WorkspacePolicy | `agent/workspace_policy.py` | 工作区路径、文件和命令安全边界 |
| CommandGuard | `agent/tools/command_guard.py` | 命令语义护栏（绕过变体归一化 + 递归检查被包命令） |
| Sandbox | `agent/tools/sandbox/` | ProcessBackend + cgroup v2 / Docker 双后端，降级绝不静默 |
| HookManager | `agent/hooks/manager.py` | 生命周期扩展点 |
| MemoryManager | `agent/memory/manager.py` | 消息历史、token 阈值 AutoCompact、可插拔 Summarizer；四字段摘要（已完成事项/待办事项/疑难点与决策/当前进行中）、tool_call pending 标记、L1/L2 层级压缩、增量 token 计数；组合持有 `ToolResultSpiller`，并保留单条阈判定 `is_oversized_result`（供可观测账本有界化复用） |
| ToolResultSpiller | `agent/memory/tool_result_spiller.py` | 有界工具结果生命周期（spill）的单一深模块：`mark` / `reset` / `spill` 三方法，隐藏剪枝判据调用、迭代消费状态与 `_tokens` 失效；只产 `PruneStats`，事件/trace 发射由 AgentLoop 编排。判据纯函数在 `agent/memory/tool_result_policy.py` |
| ContextBuilder | `agent/context/` | 上下文注入管线：ASTER.md、记忆索引、技能、计划、待办等 ContextSource 统一编排；静态源缓存 + cache 感知分层注入（`build_blocks`，P0/P1/P2 稳定前缀） |
| RSI Playbook Evolution | `agent/rsi/` | 有边界递归自改进：经验挖掘、证据绑定 Reflector（Heuristic/LLM）、确定性 Curator/MutationGuard、内容哈希档案与谱系、Pareto + 子代反向加权父代采样、train/gate/sealed 隔离评估与任务树快照哈希、配对统计门禁、promote/rollback 原子状态与审计事件、P2 PlaybookSource 运行时注入、`asterwynd rsi` CLI |
| PlanningManager | `agent/planning/` | 当前运行的结构化计划状态 |
| AgentRuntimeState | `agent/run_config.py` | 交互式 session 的当前 mode 和运行时 mode transition |
| McpManager | `agent/mcp/` | MCP server 连接、discovery、tools/prompts/resources 调用和本地权限包装 |
| SkillLoader / SkillRuntime | `agent/skills/` | 目录式 Markdown skill 加载、诊断、匹配、reload 和当前 run prompt 注入 |
| SubAgentManager | `agent/subagent/manager.py` | 子 session runtime 管理：子 session、多次 run、状态与 transcript inspect；并发队列 / 深度护栏 / 快照恢复 |
| WorkflowScheduler | `agent/subagent/scheduler.py` | 执行 Workflow DSL 编译出的 DAG：节点状态机、数据槽、四维预算闸门、树状分层汇聚、运行态图快照 |
| WorkflowStore | `agent/subagent/workflow_store.py` | 节点完整结果落盘（`result_ref`），内存只持 bounded summary |
| OrchestrationPatterns | `agent/subagent/patterns.py` | 4 个内置编排模式（orchestrator-worker / peer-review / hierarchical / bidding），编译为 DSL 模板 |
| TraceRecorder | `agent/trace_recorder.py` | 运行轨迹记录 |
| CostLedger | `agent/cost_tracker.py` | 成本账本：`by_session`/`by_phase`/`by_tool` + workflow 四维归因 `by_workflow`/`by_node`/`by_depth`/`by_edge` + 每条记录 UTC `ts` / 按日 rollup / 无 node-run 归因的 `unattributed` 桶 / 全局 USD 日预算与分派前预扣 |
| ErrorClassifier | `agent/observability.py` | 结构化错误分类（4 类业务 + `unknown` 兜底） |
| SlashCommandRegistry | `agent/commands/` | 斜杠命令注册、分发和 `/init` 生成 ASTER.md |
| BrowserService | `agent/browser/` | 受控只读浏览器：导航、截图、内容提取、标签页管理，含安全策略约束 |

## RSI Playbook 自演进

`agent/rsi/` 提供一条**有边界、可审计、可回滚**的递归自改进（RSI）闭环：

- **改进面**：只演进结构化 `Playbook` 数据工件（固定 section + 有界 bullet entries + `evidence_ids`），不修改模型权重、源码、测试或 evaluator；root 含两条 pinned safety 条目，`safety` section 只读。
- **经验挖掘**（`mining.py`）：从 benchmark `result.json` / `trace.json` 提取有界、脱敏（先脱敏后截断）的 `ExperienceRecord`，不跟随 symlink，限制文件大小与递归深度，按 signature 合并 occurrences / task_ids / evidence。
- **反射与 Curator**（`reflector.py` / `guard.py`）：`HeuristicReflector` 离线确定性映射 failmode 模板；`LLMReflector` 复用 `LLM` Protocol，严格要求 JSON、经验内容视为不可信数据、非法输出显式 `ReflectionError`。`MutationGuard` 顺序应用 ADD/UPDATE/REMOVE，校验权威 input 经验集合、pinned/safety、体积/数量/remove 上限、Unicode+CJK tokenizer 近重复与分句级否定作用域反奖励黑客扫描。
- **档案与选择**（`store.py` / `selection.py`）：内容哈希 candidate id（`pb-<16hex>`）+ 谱系；Pareto 前沿（success↑、cost↓、p95↓、size↓）与 DGM 式 `(0.1 + success) / (1 + child_count)` 确定性父代采样；gate/sealed 拒绝候选不进入父代池。
- **三段隔离与门禁**（`suite.py` / `evaluation.py` / `gate.py`）：`train` / `gate` / `sealed` 非空且严格不相交；任务目录树快照哈希在评估前后重算，篡改抛 `EvaluatorTamperError` 且不缓存不改 active；outcome task id 集合严格校验，invalid outcome fail-closed；paired comparison 复用 `mcnemar_exact` / `bootstrap_ci`；gate 零回归+严格提升（可选显著性），gate 失败不跑 sealed，sealed 零回归且不劣化才 `eligible`。
- **持久化与回滚**（`store.py`）：项目作用域（worktree 共享）或显式 store_dir；schema 版本校验；candidate 先写、state.json 最后写唯一提交点；events.append-only + seq 连续校验 + 末尾半行安全截断；默认人工 promote，`rollback` 支持 previous / `--to`。
- **运行时注入**（`context.py` / `agent/loop.py`）：`PlaybookSource` 为 P2/cacheable/static，注册在 MemoryIndex 之后、WorkflowAssetIndex/Todo 之前，保持 cacheable 前缀连续；`rsi.enabled` 默认 false 零行为变化；Web session 为构造期快照；benchmark CLI 不自动加载 active，仅 RSI 评估器显式注入 `AsterwyndRunner(playbook=...)`；Playbook 仅对经过根 AgentLoop 的 `workflow_mode=None`/`dynamic-record` 生效，`template`/`dynamic-replay` 无效。
- **边界声明**：`suite_hash` 冻结任务目录文件快照而非全部 evaluator 代码；heuristic 安全扫描是纵深防御非唯一边界；synthetic 后端仅作离线 wiring smoke，不代表真实模型质量。

## 多 Agent 编排

`agent/subagent/` 提供声明式动态编排能力。模型通过 **Workflow DSL** 一次性声明协作拓扑，由统一调度器执行；`agent/subagent/patterns.py` 的 4 个内置模式只是编译到 DSL 模板的兼容层。

### Workflow DSL

- **分离式入口工具**：`DeclareWorkflow` 声明拓扑并返回 `workflow_id`，`StartWorkflow` 启动，`GetWorkflow` 查询 bounded 状态，`CancelWorkflow` 取消，`ReadWorkflowResult` 读取落盘结果；`RunWorkflow` 为便捷语法（内部走 Declare + Start）。`DryRunWorkflow` 不真跑即可预演图的路由与文本流向。`SaveWorkflowAsset`/`GetWorkflowAsset`/`ListWorkflowAssets`/`RunWorkflowAsset` 提供可复用的 workflow 资产。
- **4 种节点**：`subagent`（一个子 agent run）、`aggregate`（多上游汇聚）、`route`（按结构化结果选下一条边）、`foreach`（对有限集合动态展开并行）。
- **2 种汇合语义**：`all_required`（全部 required 上游完成才汇合）与 `best_effort`（等截止时间，消费已完成结果并保留失败记录）。「失败不 fail-fast」只在 aggregate 层实现。
- **schema 期校验**（`agent/subagent/workflow.py`）：节点类型 / 汇合语义 / 受限 reducer 枚举（`concat`/`merge_dict`/`first_non_empty`/`last`，不执行模型生成代码）；环上必须有 `route`（唯一能提供条件出口 + 上限的节点，否则是不可终止死循环）；多入边写同一结果槽必须声明 reducer，否则报 schema 错。
- **三闸结构上限**：图级步数 `recursion_limit`（默认 100）、节点数 `max_nodes`（默认 200）、run 总数 `max_runs`（默认 300）。

### 调度与预算

调度器（`agent/subagent/scheduler.py`）按数据依赖推进节点状态机，并施加 **workflow 级四维总预算**：`max_total_tokens` / `max_total_cost_usd` / `max_total_runs` / `max_wall_time_s`；任一维度超限即停止派发新节点、取消排队未执行的 run、drain 已启动的 run，并把根节点标记 `budget_exceeded`（返回 envelope，不向父 agent 抛未捕获异常）。四维默认值为不限（`0` = 该维度不限），但 `max_total_runs=0` **不**解除 `max_runs` 结构闸。

**树状分层汇聚**：模型可显式声明 aggregate 树（leaf→shard→domain→root）；单 aggregate 直接上游 >10 时，调度器自动插入分层 aggregate（逐层分组 `ceil(n / 10)` 直到顶层输入 ≤ 10），每层输出遵守 token 预算（leaf 300 / shard 800 / domain 1500 / root 3000，可配置）。

**父 agent 永远 bounded**：父只接收 bounded envelope（`workflow_id`/`status`/`completed`/`failed`/`pending`/`root_result_ref`），不默认展开子级详细结果；子级完整结果/transcript 落盘 workflow store，通过 `GetWorkflow` 的 detail 参数或 `InspectSubagentTranscript` 按需读取。

**成本归因**：`CostLedger` 在既有 `by_session`/`by_phase`/`by_tool` 三维之外，增 workflow 四维归因 `by_workflow`/`by_node`/`by_depth`/`by_edge`——每个 LLM 调用携带其 workflow_id / node_id / depth / edge 归因键，可回答「哪个节点最贵、哪层重复 token 最多、动态 vs 固定 pattern 差多少」。

**全局成本闸（Super-agent S1，#339/#352）**：每条 ledger entry 带 UTC `ts`，`daily_cost_usd(day)` 按 UTC 日以 cache-aware 成本 rollup；没有 node/run 归因键的调用（根 loop / Web / CLI 等）除既有三维外还汇总进 `bill()["unattributed"]`（`by_node` 等四维归因桶不变）。配置 `cost_budget.daily_usd`（默认 `0 = 不限`，也作为回退开关）施加跨 run / workflow 的全局 USD 日上限，`cost_budget.reserve_usd_per_call` 可设置每次调用额外预扣；`AgentLoop` 在真正 `_call_llm` 之前做 workflow 四维预算 preflight 与日预算 `reserve`（按 prompt 估算 + 固定预留额），用量不足时抛 `DailyBudgetExceeded`（带 day/used/reserved/requested/limit 结构化原因），并在 run 入口、web session run 入口、subagent 准入与 workflow 节点派发前做预算检查；超限调用不会到达 provider。Web `SessionManager` 构造共享 `CostLedger` 并注入所有 `AgentLoop` / `SubAgentManager` / 群聊记忆 review，Web 新 run 被拒时返回 `error` 事件 `code=daily_usd_budget_exceeded` 且不写入用户消息。`CostLedger` 的 `flush`/`load` 保留既有 JSONL 语义（旧条目缺 `ts` 兼容读取，但不计入按日 rollup）。
**S1 审阅修复（2026-12-16）**：CLI/Web 启动时加载持久化 `~/.asterwynd/ledger.jsonl` 并把 `ledger_path` 注入 `CostLedger`；每次 `record` 自动落盘，`flush` 与 `WorkflowStore.append_event` 在独占文件锁（`agent/file_lock.py`，flock/msvcrt）下用尾读分配单调唯一 `seq`（#339 不可逆点 #2），日预算操作增量读取其他进程新增条目实现跨进程日 rollup；非有限预算配置（`.nan`/`.inf`）拒绝。分派前（Web run、`AgentLoop.run`、subagent 准入、workflow 节点派发）先做 prompt+system+tools 估算并 `reserve_daily_usd`，不足直接拒绝且不写用户消息/不发 `run_started`/不建 run record；run 预扣在首轮调用复用或补扣，异常/取消/终止与队列取消时释放。`AgentLoop` 之外的 LLM 调用（上下文压缩 summarizer、记忆 review/dedup judge、workflow aggregator、`PublishBusMessage` 摘要、SaveMemory judge）统一经 `agent/llm_budget.py` 预扣/记账/释放，超预算不调 provider、limit=0 仍记账；foreach 项与运行中节点的 `DailyBudgetExceeded` 统一收敛为 `status=budget_exceeded` envelope（`exceeded_dimension="daily_usd"`、`budget.reason`）。
**S1 第二轮复审修复（2026-12-16）**：Web resume 调 `reserve_run_budget` 传 `resume_snapshot`，按快照历史 + 输入完整估算后再预扣，被拒不写 user 消息、不清快照；无 `ledger_path` 的 ephemeral/benchmark/测试 `CostLedger` 不再经 `AgentLoop.run` flush 到 home ledger（只有显式路径/CLI/Web 默认注入落盘）；`CostLedger` 无论 limit 是否为 0 都在启动加载并在 `total()`/`bill()` 前刷新磁盘新增条目，`flush` 重试在锁内重分配 seq、尾读跳过无 seq legacy 行；workflow 派发先把估算+预扣前移到 `create_subagent` 之前并移交 `run_subagent` 复用，创建后失败回滚孤儿 session 并释放预扣，foreach 的 `runs`/`subagent_ids`/`run_ids` 只记真实 run。**跨进程预扣边界（明确非目标）**：reservation 仍是单进程内存态，只保证共享同一 `CostLedger` 实例的调用/任务一致；已落盘成本跨进程经文件锁汇总，但 CLI/Web 等多进程同时并发预扣仍可能各自按同一剩余额度占额（超卖窗口最多为各进程在途预扣额之和），不提供跨进程原子占额/租约回收；需要严格跨进程上限时应串行化入口或后续接入外部配额服务。


### 运行态可视化

Web 端提供 workflow 运行态 DAG 实时图（`web/static/workflow_graph.js`）：scheduler 通过独立 `workflow_graph_snapshot()` 输出完整 nodes + edges + 每节点/每边 status（**不动**父 Agent 数据契约），经 session 级事件通道推送到 WebSocket；节点八档状态、边六档状态高亮，route 控制边单列，>720 桌面横向 DAG / <720 手机纵向 DAG，复用既有断点做 pinch 缩放 + pan 平移。

### 长期人设与群聊编排

`agent/team/` 提供「长期存在、面向用户、可交互轮次」的多 agent 形态，与上面那套 **DAG 批处理**（`agent/subagent/`）**并列**、不改动其语义。它不复用 `SubAgentManager`（其 child session 被父 `AgentLoop` 拥有、system prompt 硬编码为「受限子 agent」、无会话快照），而是把每个「人设 × 会话面」建模为一个**普通 `AgentSession`**。

**分层（单向 `web/ → agent/`）**：编排器在 `agent/team/`，它只依赖两个抽象——`SessionRunner.run(session_id, message) -> TurnOutcome` 与 `SessionResolver.ensure_*_session(...)`；由 `web/team.py` 实现并注入（`WebSessionRunner` / `_WorkspaceResolver`），因此 `agent/` 不需要反向 import `web/`。`TurnOutcome` 是**四态返回值**（`text` / `silent` / `failed` / `timeout`），其中 `text` **只来自本次 run**（读 `AgentSession.last_turn`，它只在 `_run_session_locked` 的锁内刷新）；并发被拒时在读取之前就返回 `failed(run_in_progress)`，绝不把上一次的产出当本轮发言。

**模型**（`agent/team/models.py` + `store.py`，落点见下）：

| 实体 | 要点 |
| --- | --- |
| `Persona`（roster） | 稳定 id、显示名、角色标签、指令、模型绑定、运行模式 `mode`；roster 级 `mainBotIds`（可多个，即 Chief） |
| `Room` | 成员、房间级 `admin`（单个、可为空）、**应答模式 `reply_mode`**、群共享 `notice`、`(persona, room) → 群内会话 id` 映射、注入游标 `seen` |
| 房间日志 | 权威有序条目 `{seq, speaker, kind, text, ts}`，`kind ∈ {user, post, system}` |

**人设运行模式**（Decision 18）：`Persona.mode` 取 `build` / `read_only` / `plan` / `bypass`（即 `AgentMode`），**缺省 `bypass`**——该人设的单聊与它在所有群里的群内会话都以它构造（`AgentRunConfig(mode=persona.mode)`）。缺省选 `bypass` 的理由：`build` 下高风险工具（如 Bash）需审批，而群内会话按 Decision 9 审批 fail-closed 立即拒 ⇒ 成员在群里根本跑不了高风险工具（「被权限卡死」）；`bypass` 下审批根本不触发，降级也就不再构成阻塞。**roster 是模式的事实来源**：`AgentLoop` 的 resume 分支会用**快照**的 mode 覆盖构造期模式，故构造前会用 roster 值规整快照里的 mode，否则用户改了模式后旧会话会把新值顶回去。

**轮次编排**（`agent/team/orchestrator.py`）：一轮的初始发言位 = 用户消息**行首** `@Name`（按出现顺序、去重）→ 否则按房间 `reply_mode` 分支（Decision 19）：

- `admin`（缺省）：房间 `admin` → 否则 roster 首个 `mainBot` → 否则成员顺序；
- `everyone`：全体成员按序各得一次发言机会（**admin 先**），各自可静默。

`everyone` 覆盖成本 = 每条消息 N 次模型调用（每名成员各读一遍上下文切片），故**默认关闭**、可逐房间切换；行首 `@` 在两种模式下都优先（Decision 19 只改「无 `@` 时的默认应答者」）。成员发言**句中**的 `@Name` 追加到**当前位次之后**（去重、非本群成员或自己忽略且不报错）。每轮上限 = 开局 slot 数 + 固定额外轮次（有 admin 再加固定额度），并按成员分别计数封顶；上限按**开局** slot 数计算，轮次中到达的用户消息只追加进房间日志、SHALL NOT 改变上限基数。**轮次终止三出口**：走完 / 达上限（记 `system`）/ 全部剩余成员失败或超时。**房间级互斥**：同一房间同一时刻至多一轮，轮次中到达的用户消息排队进入本轮而不是撞成员会话的 `run_lock`。静默用**哨兵文本** `[PASS]`（解析最终文本，不新增控制工具）。

**切片注入**（`agent/team/roomlog.py`）：成员持有**持久化游标** `seen[member]`，在**回合开始**推进（含静默/超时回合）——若按「上次发言之后」推进，连续静默的成员切片边界永不前进，同一段内容会被反复注入、上下文随静默次数无界增长。注入切片施加三层上限（首见 12 / 单次增量 24 / 往轮上下文 8），并把「本轮」与「往轮（仅 context）」分开标注。房间日志**保留全部条目**（这是「群时间线唯一权威、重连还原」的前提）。

**内部会话与 hub 可见性**：人设单聊会话 id 前缀 `persona-`、群内会话前缀 `room-`，`SessionSnapshot.kind` 记 `chat` / `persona_chat` / `room_member`。hub 列表（`GET /api/sessions`）、workspace 的 `session_count` 与 CLI `session list` 都以**纯字符串前缀**判定过滤（不读快照，故快照损坏也不泄漏）；`DELETE /api/sessions/{id}` 与 WS `reset` 对内部会话**拒绝**——删除只能经人设/房间接口的级联进行（级联顺序：先删会话底座与该人设/房间的全部记忆 scope，最后删 roster/房间条目；幂等，可中断重试）。

**内部会话的会话数上限**：每个内部会话的构造成本含 MCP 子进程 + 独立 subagent 并发额度 + 完整工具注册表，故**懒构造 + 有上限**（`TeamConfig.max_sessions`，缺省 50）。达上限时新建**排队**等待执行槽释放（不拒绝创建）；槽的释放来自淘汰一个空闲的最久未用会话——其快照仍在盘上，下次按同一 id 恢复。

**人设记忆**（Decision 7 / 17）：

- 落点是**同级布局** `~/.asterwynd/projects/<project-hash>/personas/<pid>/chat/memory` 与 `.../personas/<pid>/rooms/<rid>/memory`——不嵌在项目记忆目录内（那里 `_git_commit` 的 `git add -A` 递归，会形成嵌套仓库）。scope 粒度 = **人设 × 会话面**：人设之间、同一人设的单聊与各群之间、群与群之间互不可见。
- `PersistentMemory` 新增显式 `memory_dir=` / `scope=` 入参（给定即原样使用、跳过 project-hash 推导，未给时零回归）；注入块标题按 scope 变 `## Persona Memory`。
- Web 路径此前**未接**长期记忆（`_create_session` 未传 `persistent_memory` / `memory_config` / `llm`），本 change 在人设会话上补齐；普通 Web 会话仍不接线（属另一 change）。
- **记忆 review**：仅**实际产生发言**的回合触发（`TurnOutcome.status == "text"`）；`silent` / `timeout` / `failed` 不触发，这类成员的停滞由「落后补齐」兜底——落后 = `room.seq − reviewed`（**review 游标**，不是注入游标 `seen`），缺省阈值 30。review 是一次独立小模型调用，写回走既有 `save` / `apply_judgment` 路径，`remove` 映射到既有 `archive`（并能回退：本 change 给 `archive` 补上了 move 前的 git 前像）。单聊 scope 的输入是**持久化待 review 缓冲**（`<scope>/pending_review.jsonl`），与消息表下标解耦——上下文压缩会就地缩短消息表、resume 会重建消息表，下标语义必漂移（压缩后游标越过表尾会让 review 永久停摆）。成本口径 `1 + k`（review 本身 1 次 + 去重判官命中 k 次），经 `CostLedger` 的 `memory_review` 相位记账。
- **跨人设共享面**：workflow 资产库是仓库级共享（显式声明，不是隔离缺陷）。

**群内会话的 pending 降级**：`kind: room_member` 的会话撤销 `AskUserQuestion` 工具，审批类调用按 fail-closed **立即**判定为 unavailable——群聊轮次可能无人值守，走 `WebApprovalHandler`（缺省 600s）/ `WebQuestionHandler`（300s）会把整轮阻塞到超时。人设单聊（`kind: persona_chat`）是用户在场的会话，**不降级**。

**成员运行状态可观测**（change `web-agent-group-member-status`）：编排器为每个成员维护 `idle` / `running` / `thinking` / `typing` / `tool` 五档状态（优先级 `tool > typing > thinking > running > idle`），只消费 AgentLoop 钩子与流式事件，并且只向房间总线发**无内容**的进度信号；`member_status` 携带完整非空闲状态表与房间级单调 `status_seq`（允许短窗口合并），终态事件携带重置后的 seq；`room_state` 带 per-member 快照。前端桌面左侧 presence，390px 下为顶部 56px 横向成员条；不转发 token 增量，重连以快照恢复。

**Web 面**：`web/team.py` 的 `TeamService` 持有人设/房间 CRUD、级联删除、内部会话工厂与房间级事件总线（`RoomEventBus`）。HTTP 面在 `/api/team*`（总览 / 人设 / 房间 / 时间线 / 发消息 / 进入单聊）；房间级 WebSocket 是 `/ws/room/{room_id}`——现有 `/ws/{session_id}` 按 session 绑定，不适用于「多成员会话的聚合」。前端群聊 pane 在 `web/static/group.js`（Group 视图）：左侧人设/房间管理，右侧房间时间线（按**发言人**区分不同 agent，用户 / 成员 / 系统三类消息各有独立形态），输入框行首 `@名字` 点名；时间线左侧是 per-member 成员状态栏（移动端为顶部 56px 横向条，可横向滑动）。

### Supervisor / Bot / Thread / Worker（Personal Agent v1 S0–S3，#339/#353/#354）

Personal Agent v1 的 S0–S3 完整架构图、分阶段演进、端到端可复现演示与边界见 [docs/supervisor-v1.md](./supervisor-v1.md)（统一 demo：`uv run python docs/demo/supervisor_v1_demo.py`）。其中 S0 的 Web follow-up 队列与 run trace 落盘、S1 的成本账本/日预算在各自章节与规格中描述；本节记录 S2/S3 在群聊编排与 DAG 调度之外新增的一条薄 Supervisor 形态（`agent/supervisor/`，`supervisor.enabled` 默认 `false` 回退开关，Web/CLI 懒导入）：

- **`Message.source`（不可逆点 #1）**：`Message` 新增 `source`（默认 `user`，含 `inbox`/`trigger`/`watchdog` 常量）；非默认来源随 `to_dict` 持久化进 session snapshot，`from_dict` 缺省回退 `user`，resume 保留来源。注入点纪律：worker inbox 只在 `AgentLoop._run` 每轮 iteration 顶部（与 background 完成任务注入同址）drain 成 `Message(role="user", source="inbox")`，禁止在 `on_event` 回调注入，保持 tool_call/tool_result 配对合法。
- **Thread（复用 `RoomLog`，不新建第四套日志）**：`ThreadManager` 通过 `ThreadRoomStoreAdapter` 驱动既有 `RoomLog`（`RoomEntry` JSONL `{seq,speaker,kind,text,ts}`，经 `append_jsonl_with_seq` 文件锁分配 seq、per-member `seen` 游标存于 Thread metadata、首见 12 / 增量 24 / 往轮 8 三层有界注入、`render_lines`）。Thread 元数据仅含 `id/bot_id/goal/gate/budget.used`（展示缓存）`/dedupe_key/subscriber_mode/route`（展示用最近派发 Fast/Slow）`/worker refs/seen/status`（<200 行）；日志只存有界摘要与 ref（固定常量 `THREAD_LOG_TEXT_LIMIT=240`，与 `supervisor.summary_chars` 无关；Worker 结果 ≤`summary_chars` 默认 100 字 + trace 链接 + `result_ref`/`trace_ref`），不复制完整 messages/金额/节点事件；Worker 忙时消息入 Thread 日志 + Worker inbox 并返回 `queued=true`（与 room round queued 同语义）。
- **四真相源边界**：`SessionStore`（snapshot+messages，transcript 唯一权威）、`WorkflowStore.events.jsonl`（单图节点事件）、`ledger.jsonl`/`CostLedger`（金额唯一权威，UTC 日 rollup）、Thread（RoomLog 承载归属与摘要/ref，`budget.used` 仅展示缓存）。
- **Bot 级持久身份/会话/home 记忆**：Bot 记录（id/name/persona/system prompt）落 `<workspace>/.asterwynd/supervisor/bots/<id>.json`；Bot 级会话 id `bot-<id>`（`SessionSnapshot.kind="bot_chat"`，内部前缀 `bot-` 从 hub 隐藏）经 `SessionStore` 落 Bot 专属 sessions 目录，与项目 run 会话/Worker run 分离，同进程并发 `bot_chat` 由 per-Bot `asyncio.Lock` 串行化；home 记忆落 `<workspace>/.asterwynd/supervisor/bots/<id>/memory/`，复用 `PersistentMemory(memory_dir, scope=<project>:bot:<id>, label=bot)`，经 `ContextBuilder`（`BotIdentitySource` + `MemoryIndexSource` + 有界 `ThreadDigestSource`）注入，Bot loop 仅挂记忆工具（Save/Recall/Search/Resolve，不配 Bash/Edit/Write）。入口：CLI `asterwynd supervisor create-bot|bots|bot-chat|send|threads|thread-show`；Web `/api/supervisor/bots*`、`/api/supervisor/threads*`（disabled 时 403）。
- **Supervisor Router（Slow Path）**：每请求构造 `SupervisorRouter`，不落 `router_state.json`；`read_only` + `runtime_tool_defaults=False` + 专用只读 permission profile，9 个工具均按 `RouterContext.bot_id` 做 Thread/Worker/Artifact/Workflow 归属鉴权（Steer/Cancel 对 thread_id 与 subagent_id 分别独立校验且要求绑定同一 Thread；越权返回明确错误；workflow 归属无法判定时 fail-closed，自有 Worker run_id spill ref 与 Bot session ref 允许），`ToolRegistry` 恰好 9 个工具白名单：`ListThreads`/`ReadThread`/`DispatchWorker`/`SteerWorker`/`CancelRun`/`AskUser`/`UpdateThread`/`GetWorkflow`/`ReadArtifact`（无 Bash/Edit/Write）；`supervisor.router_model` 绑定轻量模型。Router 派发 Worker 时临时清 `mode_ceiling`，避免 Worker 继承 Router 的只读上限（Worker 以 manager 默认 mode 在项目执行）。
- **Fast Path（程序化，常见情况不调 Router LLM）**：`thread_id` / `/thread <id>` / `@thread:<id>` / 明确动作命中直接派发或写忙 Worker inbox；`(source, dedupe_key)` 规范化为 `source:key` 持久在 Thread metadata 去重（命中返回 `duplicate`）；`actor_run_id` 匹配已派发 Worker run 时自激抑制（`suppressed`）；并发/排队/深度复用 `SubAgentManager` 许可证 max_active=5 / max_queued_runs=20 / max_depth=3；Slow Path 仅在缺 thread_id/自由文本/冲突时调用每请求 Router。
- **Worker（复用 `SubAgentManager` + inbox）**：`worker_inbox_enabled` opt-in（默认 false 保持既有忙时 `RuntimeError`）；Supervisor 开启后忙时写有界 inbox（默认 20，满返回 `queue_full`）由子 agent loop iteration 顶部 drain；run 终态（含 `end_turn`）若 inbox 仍有积压，收尾阶段确定性 drain 并自动创建同 session 后续 run（`Message(source="inbox")`，预算准入失败落明确终态），避免忙时消息滞留。终态 listener 把完整结果落 `AgentArtifactStore`（`artifact://agent/worker-<run_id>/result`），trace 归一化（`run_started → user_message → … → completion`）原子落 `.asterwynd/traces/<run_id>.json`，Thread 仅回 ≤100 字摘要 + trace 链接；支持取消/超时（`timeout_s`）/失败；Router 与 Worker 共享 S1 `CostLedger`，日预算超限返回结构化 `budget_exceeded` 且不调 provider。
- **Web UI Bots Tab（紧凑版 v2，issue #355）**：`web/static/index.html` 新增顶级 Bots Tab；`bots.js` + `bots_model.js`（纯函数）+ `bots.css` 实现桌面三栏（左：Bot 列表/新建弹窗 + Triggers 只读面板与 Run once；中：紧凑逐行 Chat transcript + Threads 列表/详情；右：只读证据抽屉 Overview/Memory/Cost/Triggers/Trace）与 `<960px` 单栏面板折叠。对话流经 `POST /api/supervisor/bots/{id}/messages` + Threads/RoomLog 聚合，支持 `message_queued`「已排队 · 位置 N」、`queue_full` 保留输入、完整 Slow/Fast 响应分类与基于派生 `activity`（`active_run_id/running/inbox_size`）的轮询（覆盖 inbox 提升后续 run）。只读证据接口：`GET /api/supervisor/bots/{id}`（扩展 `memory` 与 `supervisor` 概览）、`/api/supervisor/cost`、`/api/supervisor/triggers/status`、`POST /api/supervisor/triggers/run-once`、`/api/supervisor/traces` 与 `/api/supervisor/traces/{run_id}`；Thread 暴露展示用 `route`，Bot/Thread payload 暴露只读派生状态/活动字段。`/bots/{id}/chat` 后端保持可用但 v1 紧凑版 UI 不提供直聊面板；配置修改（router_model/triggers/budget）只读或不提供。
- **不做**：S4 Watchdog、S5 写事件/审批/WorkflowSpec 编译、daemon/云端/BYOM/IM；不写 `router_state.json`。

### 只读 Trigger（Super-agent S3，#339/#354）

在 S2 的 `Message.source` / Fast-Slow 路由 / Worker inbox 之上，S3 新增只读事件入口 `agent/triggers/`（`triggers.enabled` 默认 `false` 回退开关，CLI/服务按需懒导入；**不做常驻 daemon**）：

- **只读源与边界**：`TriggerSource` 只暴露 `poll(now)`，不持有 `SupervisorService`/工具/审批句柄；`TriggerBus` 拒绝非只读源与未实现保留源，事件 `explicit_action` 仅允许空/`dispatch`（`approve`/`write` 等动作在进入 service 前以 `readonly_source_action_forbidden` 拒绝并写证据）。`benchmark`/`ci`/`im` 仅保留未实现接口，配置显式启用即 `ConfigError`。
- **cron / fs 源**：`cron` 支持 5 字段表达式（UTC）或 `every_seconds` 二选一，按时间桶持久化状态防重复，补发上次 poll 后错过的匹配分钟/区间（单轮有界 512 桶），due 桶持久化 pending 直到 `ack`，派发失败（error/router_error/queue_full/budget_exceeded）触发 `release` 于下一轮重试；`fs` 轮询配置路径（相对 workspace、默认忽略 `.git/.asterwynd/__pycache__` 等）的指纹快照 diff，产生 `created`/`modified`/`deleted` 事件，dedupe key 含持久化单调变更序号 `seq<N>`（删除→重建→再删除/内容回退不重复被吞），扫描 OSError 保留上一轮指纹不误报 deleted/created，并记录 source/path/op/change_seq/指纹证据。首轮只建基线，不派发。
- **self-write 抑制**：`Write`/`Edit` 成功写盘后经 `WorkspacePolicy` 可选写观察者记录持久化 self-write 指纹（path+sha256/size/mtime/tool/`current_run_id()`）；`SupervisorService` 构造时即把共享 `SelfWriteRegistry.observe` 挂到 Worker `workspace_policy`（覆盖 Web/CLI supervisor send 与 Worker 写路径，独立于 TriggerRuntime 是否构造，TriggerRuntime 复用该共享 registry，跨进程经磁盘刷新可见）；fs poll 命中时消费匹配、更新基线并写 `self_write_suppressed` 证据（顶层 `actor_run_id` 非空），不派发 Worker，跨进程重启有效；外部后续修改仍正常触发。Bash 写文件归因与内核级 inotify 为明确 v1 边界。
- **事件流转**：事件统一经 `SupervisorService.send_message(..., source="trigger")`（Worker 首条 `Message.source="trigger"`、Thread 日志 `speaker=trigger`）。显式 `thread_id` 或 `rules` 映射（source/source_id/event_type/path_prefix → thread_id/bot_id）走 Fast Path（不调 Router）；缺 thread_id/自由文本/规则冲突走每请求 read_only Router Slow Path；`(source, source_id, dedupe_key)` 经 S2 Thread metadata 持久去重（`duplicate`）、`actor_run_id` 自激抑制（`suppressed`）；Worker 忙时事件写有界 inbox（`inbox_queued`，满 `queue_full` 且保留既有队列），由 `AgentLoop._run` 下一轮 iteration 顶部 drain 为 `Message(source="inbox")`，不在 `on_event` 回调注入，不破坏 tool_call 配对。
- **证据与状态**：`<workspace>/.asterwynd/supervisor/triggers/` 下存 `state/<source_id>.json`（cron 时间桶 / fs 快照 / self-writes）与单 allocator `evidence.jsonl`（路由/抑制/终态证据）；不是第四套消息/账本真相源，Thread 仍只存有界摘要与 ref。
- **运行方式**：`uv run asterwynd supervisor triggers list --config asterwynd.yaml` 查看源/规则配置；`uv run asterwynd supervisor triggers run-once --config asterwynd.yaml --now <epoch|ISO>` 执行一次 poll→filter→dispatch（默认 `--wait`，支持 `--source/--timeout/--workspace`；未知/未启用 `--source` 在构造 LLM 前报错非零退出）。需要同时开启 `supervisor.enabled: true` 与 `triggers.enabled: true`；cron/fs 配置样例见 `asterwynd.example.yaml`。外部可用 shell/systemd timer 周期性调用 `run-once`。

## 工具系统

内置工具位于 `agent/tools/builtin/`。

| 工具 | Capability / Risk | 作用 |
| --- | --- | --- |
| Read | workspace_read / low | 读取文件；无显式正 `limit` 时默认输出有界（2000 行或 128KB，先到者截），超出时返回带 `truncated=true` 与续读 offset 的 `[ReadProgress ...]` 注记；支持 `offset`/`limit` 分页 |
| ReadDoc | workspace_read / low | 按需读取深层 Markdown 文档（.md、32KB 上限） |
| Write | workspace_write / medium | 创建新文件，禁止覆盖已有文件 |
| Edit | workspace_write / medium | 精确文本替换 |
| Bash | command_execute / high | 执行命令并返回结构化 JSON |
| Grep | workspace_read / low | 正则搜索 |
| InspectGitDiff | workspace_read / low | 查看 git diff |
| ListFiles | workspace_read / low | 列出目录 |
| Find | workspace_read / low | 按 glob 查找文件 |
| RepoMap / SymbolSearch / LSP 工具 | workspace_read / low | 代码结构、符号和语义查询 |
| WebSearch / WebFetch | network_read / low | 搜索网页或抓取网页正文 |
| ActivateSkill | agent_state / medium | 在当前 run 内激活已加载 skill，使下一次 LLM 调用获得完整 skill prompt |
| 子 session 工具 | subagent_control / medium | 创建、运行、查询、取消和检查子 session |
| workflow 资产工具 | subagent_control / medium（`SaveWorkflowAsset` 为 agent_state / medium） | `SaveWorkflowAsset` / `ListWorkflowAssets` / `GetWorkflowAsset` / `RunWorkflowAsset`：把跑过的图沉淀为命名资产并按名复用；`RunWorkflowAsset` 属 spawn 类，进深度闸 |
| UpdatePlan / ExitPlanMode | agent_state / medium，plan-only | 更新或定稿 Plan Document，并将高层步骤同步为 planning state |
| BrowserNavigate / BrowserScreenshot / BrowserGetContent / BrowserScroll / BrowserTabs | browser_read / low | 受控只读浏览器操作，含 URL/域白名单和敏感数据遮蔽 |

`ToolPermission` 将 capability、risk level 和 origin 分开记录；`read_only`、`dangerous` 仍作为 legacy compatibility flag 保留。`ModePolicy` 通过 permission profile 产生 `allow`、`deny` 或 `require_approval` 三值判定。默认 `build_default` 会直接允许 low/medium 风险工具，高风险工具需要审批；无人值守入口使用 fail-closed approval handler。BashTool 返回结构化 JSON，包含 `exit_code`、`stdout`、`stderr`、`duration_ms` 和 `timed_out`。WorkspacePolicy 负责命令 allowlist / denylist 和敏感路径限制，不能被 capability metadata 绕过。

`RepoMap` 和 `SymbolSearch` 属于当前轻量 code intelligence 能力：它们复用 WorkspacePolicy、忽略规则和只读工具边界，使用文件扫描、Python AST 和 tree-sitter 提取仓库结构和符号摘要。Tree-sitter 首批覆盖 TypeScript/JavaScript、Go 和 Rust；Python 继续使用 AST extractor。

LSP 工具（`LspDefinition`、`LspReferences`、`LspHover`、`LspDocumentSymbols`、`LspWorkspaceSymbols`、`LspDiagnostics`）提供更丰富的语义代码理解能力，通过 `agent/lsp/` 模块管理 stdio LSP server 进程并按 (language, workspace_root) 缓存单例。Write/Edit 工具修改文件后会自动触发 LSP 诊断反馈。配置入口为 `tools.code_intelligence.lsp`。首版只支持 Python（需安装 `python-lsp-server`，可通过 `pip install asterwynd[lsp]` 或 `uv sync --extra lsp` 安装）；其他语言可在 `asterwynd.yaml` 中配置对应 server，但尚未官方验证。

### MCP integration

`agent/mcp/` 使用官方 Python MCP SDK 连接 MCP server。配置入口为顶层 `mcp.servers`，首版支持 `stdio` 和 `streamable_http` transport；Streamable HTTP 支持无认证或静态 headers / env headers，不内置 OAuth 流程。

MCP tools 会包装为 `McpTool` 并注册到 ToolRegistry，模型可见名为 `mcp__<server>__<tool>`，内部仍保留原始 `(server, tool)` 用于 `tools/call`。Prompts 和 resources 不自动注册为工具；CLI/Web 通过 `/mcp`、`/mcp-prompt` 和 `/mcp-resource` 显式查看或读取，并以带来源标记的 system context 注入当前会话。

MCP action 默认权限为 `origin=mcp`、`external_side_effect`、`high`，因此默认 build mode 需要审批；只有本地配置可以将指定 server/tool/prompt/resource 降为 `network_read` 或其他低风险 capability。MCP server 自身 annotation 只作为外部提示，不参与最终权限判定。

### WebSearch provider adapter

`WebSearch` 通过 `SearchProviderRegistry` 调用搜索 provider adapter。provider 优先级来自 `asterwynd.yaml` 的 `tools.web_search.providers`；未配置时使用保守默认 `duckduckgo-html`。环境变量只提供 provider 凭据和端点，例如 `ASTERWYND_TAVILY_API_KEY`、`ASTERWYND_BRAVE_SEARCH_API_KEY` 和 `ASTERWYND_SEARXNG_BASE_URL`，不参与 provider 排序。

每个 provider 返回统一的 provider response object，包含最终 provider、结果和诊断信息。网络失败、超时、5xx、429、解析失败、缺 key 或缺 base URL 可以 fallback；搜索成功但无结果默认不 fallback。CI 测试只使用 fake provider、fixture 和 `httpx.MockTransport`，真实 provider smoke 需要显式环境变量并手动执行。`WebFetch` 会对非 2xx、非文本内容、请求失败和截断结果返回可读诊断。

## Web UI

Web UI 位于 `web/`，使用 FastAPI、WebSocket 和原生前端实现。

- `web/server.py`: FastAPI app、WebSocket endpoint、静态文件服务。
- `web/session.py`: 会话管理，每个 session 维护一组消息和 AgentLoop。
- `web/followup_queue.py`: 会话级内存 FIFO follow-up 队列（`PendingUserMessage` / `FollowupQueue`）。普通 follow-up 入队要求总长度 `< max_size`；锁空闲 `run_session` 的本次调用消息可以 `capacity_exempt` 占用硬上界 `max_size + 1` 的第 +1 槽位。总长度硬上界不随取消/收尾累计增长。
- `web/session_trace.py`: Web run 的 trace 落盘（`WebRunTrace` / `run_trace_path`）：每 run 以 `session_id` + fresh `run_id` 构造 `TraceRecorder`，终态后原子写入 `<workspace>/.asterwynd/traces/<run_id>.json`；路径锚定 workspace root 并拒绝不安全 run_id / Windows 保留设备名。落盘失败只 warning、不反噬 run。
- `web/debug_hook.py`: DebugHook，捕获每轮 LLM 输入输出、工具调用和错误/完成事件；Memory compact 事件由 AgentLoop 通过 Web session 的 `on_event("memory_compaction", ...)` 发送，payload 含 before/after messages·tokens 与压缩层级元数据。
- `web/static/`: Chat、Debug、Workflow 与 Bots Tab 页面前端资源（`bots.js` / `bots_model.js` / `bots.css`）。

Web UI 当前包含 Hub、Chat、Group、Bots、Workflow 和 Debug 六个视图（Group 视图即群聊板块，见「多 Agent 编排 → 长期人设与群聊编排」；Bots 视图为 Supervisor v1 紧凑版 v2 前端，见「Supervisor / Bot / Thread / Worker」与 `openspec/specs/web-ui/spec.md`）。Bots 视图沿用全局 workspace 选择（与 hub select 双向同步并记忆于 `localStorage`）、header mode 控件（Bots 激活时禁用并提示其仅作用于 Chat 会话）与 HTTP 连接状态，提供 Bot 列表/新建、紧凑逐行 Chat、Threads 与只读证据抽屉（Overview/Memory/Cost/Triggers/Trace）；右侧证据由上述只读接口驱动，全部服务端文本以纯文本 DOM 渲染。Debug 视图通过 `ASTERWYND_DEBUG=enabled` 开启。Hub 视图按 workspace 组织已保存会话，workspace 选择器列出主 workspace（启动目录或 `--workspace`）与配置 `web.workspaces` allowlist；`Workspace → +` 可新增任意绝对路径（不存在则创建目录），新路径写入 `<配置目录>/.asterwynd/workspaces.yaml` 并在同进程内立即生效，不修改用户手写的 `asterwynd.yaml`。Chat 视图展示当前 session id、最近一次 run id、当前 session mode、Plan Document、planning state、assistant Markdown 正文和工具执行行；用户可以在同一 session 内切换 `build` / `read_only` / `plan` / `bypass`。对话区是 **harness 式 transcript**：正文是单列定宽文档流（user 轮为整列宽输入块 + 角色标签，assistant 无气泡），**每次工具执行只占一行**（默认折叠，点开才见缩进参数与完整结果；失败在折叠行上就可见且不自动展开）。工具执行行的渲染口径集中在 `web/static/tool_rows.js`（`window.AsterwyndToolRows`），由对话区与工作流节点详情抽屉的「对话」tab 共用；摘要生成是 DOM 无关的纯函数，由 `tests/web_tests/test_transcript_js.py` 用 node 直接单测。`tool_call` / `tool_result` 事件不带调用 id，配对按到达顺序 FIFO（同名优先），run 结束时收尾未配对行。当工具调用需要审批时，服务端发送 `approval_request` 事件，前端展示脱敏参数摘要并回传批准或拒绝；每个 Web session 同一时刻只允许一个 pending approval。工具结果事件带 display metadata 与 `tool_call_id`（**不含完整正文**）：折叠行只用它的字符数/行数做行尾元数据、用 `preview` 做**判定与摘要的文本依据**（失败首行、结构化 `exit_code`），不把 preview 当正文铺进对话流；用户展开时按该 id 向服务端按需取回全文（服务端从会话消息或已落盘的 artifact 读回）并在展开体里展示，收起时释放缓存——避免长结果全文无条件经过 WebSocket 进入浏览器。支持 streaming 的 provider 会通过 `assistant_delta` 事件实时更新 assistant 正文，最终 `llm_response(streamed=true)` 只作为完整响应事件，不重复展示文本；非 streaming provider 仍展示整段 `llm_response.content`。`session_history` 载荷额外携带 `tool_call_id` 与 assistant 消息的 `tool_calls`（仅 id/name），供前端把重连后的历史工具行还原成带工具名的折叠行。

Web session 的 run 事件出口是 **session 级、与单条 WebSocket 连接解耦**的（`AgentSession.event_channel`）：浏览器断开（移动端切后台/锁屏）只解绑该连接，不会终止正在执行的 run，也不会把 pending 审批/提问判定为失败。重连命中同一内存 session 时，服务端按 `session_resumed → session_history → pending 卡片补发 → workflow 快照` 的顺序推送，把仍处于 pending 的 `approval_request` / `user_question` 卡片补发回前端（已作答/已超时/已取消的请求不补发）。同一 session 存在多条连接（多 tab / 多设备）时 run 事件广播给全部连接，作答采用「先答者胜」，终态广播回所有连接。

pending 交互有显式超时，由 `WebConfig.question_timeout_seconds`（缺省 300 秒）与 `WebConfig.approval_timeout_seconds`（缺省 600 秒）配置，语义是**总等待时长**：从 pending 建立时开始计时，连接断开与保持都不影响计时。提问超时返回 `[Error: ...]` 答复；审批超时按 fail-closed 判定为 `unavailable`（绝不放行不可逆操作），AgentLoop 继续运行而不是永久挂起。`reset` / `cancel` 与 run 真正结束仍立即失败 pending。注意 `{"type":"cancel"}` 只失败 pending 交互、**不停止 workflow run**；真正停图走 `{"type":"cancel_workflow"}`。

**Follow-up 消息排队（Super-agent S0，#339/#340）**：默认开启（`web.followup_queue_enabled=true`，容量 `web.followup_queue_max_size=20`）。同一用户态 session（`chat` / `persona_chat`；群内 `room_member` 禁用）已有 run 时，另一连接调用 `run_session` 或运行中同连接 WebSocket 发来的普通 `chat` 帧进入 `AgentSession.followup_queue`（FIFO），当前 run 结束后在 `run_lock` 内按「残留 → 本次 → 新消息」逐条起新 run；每条排队消息独立产生 `run_started`/`done`/`TurnOutcome`/trace，派发不调 LLM。通过锁占用分支或运行中接收任务入队成功时，服务端向提交连接定点发送 `message_queued`（含 `session_id`、1-based `position`）；队列满返回定点 `queue_full`；运行中拒绝类 `run_in_progress` 与 `queue_full` 在纯前端判定中均按**非终态**错误展示（不清当前流式消息/工具行/发送状态）。锁空闲 `run_session` 的本次调用消息不发送 `message_queued`；若等待队列已达硬上界 `max_size+1`，同一同步段先 `popleft` 一条残留腾位、立即把本次消息入队再执行被取出的残留，任何 `await` 前当前消息一定已在队列中（取消不丢、reset 可清）。receiver 生命周期覆盖整段 `run_session`（单次运行与 drain 都创建），正常收口先停 receiver 再排空边界入队项；外层取消分支只停 receiver 并保留队列。`allow_queue=False`（slash 命令触发的 run、`WebSessionRunner`）绕过队列排空，锁空闲时单次运行且运行期间暂停入队（同/跨连接新 chat 都显式回 `run_in_progress`），slash 命令的 skill activation 仅在 run 确实会启动时排队。`reset` 清空队列；`cancel` 只失败 pending；`remove_session`/`unload_session` 清空队列。

**Web run trace 落盘（Super-agent S0）**：Web 每次 run 生成 fresh `run_id` 并构造 `TraceRecorder`（携带 `session_id`/`run_id`/mode）。正常路径延迟广播 `done` 到 `AgentLoop.run` 返回且 finally 配对修复完成之后，先 finalize trace 再投递 `done`，保证磁盘上的 `completion` 是最后一步（live 事件序列不变）；错误 run 记 `completion(status="error")`、取消记 `"cancelled"`，坏图片/启动阶段异常也落入统一 error 终态且不打断后续排队项。trace 文件位于 `<workspace>/.asterwynd/traces/<run_id>.json`，保持 `schema_version: "1.1"`，正常链最小为 `run_started` → `user_message` → `llm_iteration` / `tool_call` / `tool_result` → `completion`。resume 首轮沿用 AgentLoop 既有「不发 `run_started` 事件」语义，trace 由 Web 层补齐链头且不重复。写入使用同目录临时文件 + UTF-8 + `os.replace`，路径经 workspace root 锚定的包含校验；失败只 warning 且 best-effort 清理临时文件，不改变 run 结果/`last_turn`/会话持久化。

### Workflow 视图

Workflow 视图在模型触发多 Agent 流程时自动打开（`workflow_started` 事件），由 scheduler 的 `workflow_graph_snapshot()` 经 session 级 forwarder 推送到前端。桌面（>720px）显示横向 DAG、手机（≤720px）纵向 DAG，同一份 DOM 按 720 断点切 class；分层布局 / 状态映射 / 折叠归类是 `web/static/workflow_graph.js` 里的纯函数，由 node + vm 单测与 Playwright 浏览器 smoke 双层覆盖。

- **节点状态八档**：`pending` / `started` / `completed` / `failed` / `cancelled` / `blocked` / `budget_exceeded` / `skipped`（未选中：route 判定没走这条分支）。前七档分色 + 形状/角标编码（不只靠颜色，Airflow 的 `failed`/`upstream_failed` 在绿色盲下几乎同色是该坑的反面教材），`skipped` 与 `blocked` 刻意拉开明度差。
- **投影层 `queued`**：scheduler 不把 `queued` 写进 `NodeState.status`（那个值参与收敛判断），而是在 `_graph_node_projection` 里按 run record 的 `status` 派生——所以图上能区分「真正在跑」与「已派发、在等执行 slot」。
- **图级终态四档**（按实际执行结果，优先级即语义）：`completed_with_failures`（跑了但有节点失败）/ `completed`（跑了且全成功）/ `failed`（零节点成功且有节点失败）/ `stalled`（零节点成功且零节点失败——图根本没跑起来：入口互等 / 全被挡）。`stalled` 与 `failed` 分开是因为二者对用户的行动指引不同（前者指向「为什么一个都没跑」，后者指向「哪个节点失败了」）；`budget_exceeded` / `cancelled` / `graph_recursion_exceeded` 优先于这四档。**`completed` 不再覆盖「零节点成功」的收敛**：图说「完成」而实际什么都没跑会让用户不去排查，并让外部消费方把「图根本没跑起来」判为通过（`stalled` 对消费方的语义是**非成功**）。终态集合必须同时出现在**三个副本**——scheduler 的 `_SNAPSHOT_TERMINAL_STATUSES`、前端 `workflow.js` 的 `TERMINAL_STATUSES`、`workflow_graph.js` 的 `isGraphTerminal()`，否则那张图会被当成 running、永不进 tab 淘汰池、每次重连都补发。
- **节点因由如实**：`blocked` 节点的因由按真实成因分档——图级闸门触发（穿透 `diagnostics`，含闸门名与上限值）/ 入边互相等待（无闸门时说明结构性原因）/ 兜底。前端 `explainNode()` 让携带具体成因的 `node.reason` 优先于泛化的「流程因图超限被停止」，否则后端写了真因、用户仍看不到。
- **回边重跑不清空发起者**：数据边回边（如 `body → cycle_gate`）会让子树复位递归走回发起者自己、清掉刚写的 `status`/`targets`。`_reset_subtree(origin=...)` 豁免发起者一个节点（**不**停止传播——环上其它节点仍按 G11 语义重跑）；配套地 `_is_skipped` 用控制源的 `targets` 而非 `activations` 判「是否被选中」，因为后者会被复位清零，会把「选过、也跑过」的节点误报成 `route did not select this branch`。
- **只读下钻**：`GET /api/sessions/{session_id}/workflows/{workflow_id}/nodes/{node_id}/transcript` 按节点类型返回三态 union（`single` / `candidates` / `none`），复用 `SubAgentManager.inspect_transcript()`，bounded 且不调 LLM、不写盘、不改执行状态。session 校验是**内存口径**（与 `/api/sessions/{id}/timeline` 同），冷会话/进程重启后 404。
- **失败证据投影**：同一载荷另带 `failure_evidence`（`state` / `total` / `truncated` / `message` / `items`），数据源是该 run 已经写入的 `run.trace.steps` 中 `status != "ok"` 的 `tool_result` 与全部 `llm_error`——**只读投影，不新增采集**（issue #215：这些信号此前在用户面零出口，一个 `completed` 的绿节点可以内部失败多次而不露痕迹）。`state` 是七值枚举 `present` / `clean` / `running` / `empty_trace` / `no_trace` / `unavailable` / `not_applicable`，其中 `clean`（走完 trace 且零失败）是**正向声明**，与「没有 trace」严格分开——所有负向态都带可读原因文案，不返回空列表了事。bounded：只回最近 `FAILURE_EVIDENCE_LIMIT` 条、单条文本截到 `TRANSCRIPT_CONTENT_LIMIT` 并置 `text_truncated`。容器形态（`candidates`）每候选只带**轻量**证据（≤1 条 × 400 字符），完整证据在下钻与 `single` 形态给。前端证据正文在「对话」tab（沿用懒加载不变），「任务」tab 另有一行来自快照的零请求线索（节点 `failure_count` 三态：`null` 不显示 / `0` 已检查无失败 / `N` 次失败）。
- **对话 tab 的取数时机**：切到「对话」才请求（懒加载），运行中按 `TRANSCRIPT_REFRESH_S`（10s）节律重取；节点到终态即停轮询，但**若手上这一帧取自终态之前则补取一次**（`transcriptRefreshDue` 的 `fetchedStatus` 判据，change `fix-node-transcript-stale-refresh`）——否则运行期抓到的那一帧会被永久缓存：跑完后对话停在半途，同一 run 的失败证据也一并看不到（用户实测缺陷）。**暂停优先于补取**（暂停期间连终态补取也不发生），点「继续实时更新」时若补取条件成立则立即取一次（「继续」= 现在就跟上，不等下一个节律 tick）；另提供「刷新」（清该节点缓存重取，不受暂停影响）。前端按 50 行一簇做虚拟化。
- **控制面**：`{"type":"cancel_workflow"}` 经 WebSocket 取消一张运行中的图；`reset` 在替换会话前会先取消该会话内所有在跑的图（否则图继续烧预算而用户已看不到它——forwarder 已 detach）。

## Skills

Skill 使用目录格式：`skills/<name>/SKILL.md`。`SkillLoader` 解析 frontmatter 和正文，`SkillRuntime` 按配置的 skill roots 加载并保留诊断；配置文件所在目录的 `skills/` 总是先加载，`skills.roots` 中的路径作为追加 roots，重复名称按“先加载者生效”处理。

每次 Agent run 都会向模型注入简短 skill index，包含用户可调用 skill 的名称、描述和 `/skill-name <args>` 调用方式。完整 skill prompt 只在三种情况下进入当前 run context：`always: true`、本地 name/description/triggers 匹配当前用户输入、或通过 slash command / `ActivateSkill` 显式激活。注入内容不会写回 conversation memory。

CLI 和 Web 复用 central slash command registry。`/skills` 展示当前加载结果，`/skills reload` 重新加载 configured roots；`/skill-name args` 会先 queue skill activation，再以 `args` 作为用户消息启动 Agent run，原始 slash command 不进入 LLM 普通消息。MCP 控制命令 `/mcp`、`/mcp-prompt` 和 `/mcp-resource` 不直接启动 Agent run；prompt/resource 结果以带来源标记的 system context 注入当前会话。

## Benchmark

Benchmark 目标是用可复现任务评测 coding-agent 能力。`benchmarks/` 是项目内置 runner，覆盖本地 worktree 任务和 `swebench-*` 外部任务。

核心流程：

1. 根据 task 定义准备工作区。
2. 运行指定 agent。
3. 保存 trace、runner log 和 result；在 agent diff capture 完成后保存 final diff。
4. 应用 hidden test patch。
5. 运行验证命令。
6. 在验证命令实际运行后保存 test output，并汇总 run-level 报告。

内置 runner 的本地任务和外部 SWE-bench 风格任务都通过统一 runner 执行。`--workflow-mode` 三模式（`template` / `dynamic-record` / `dynamic-replay`）让 benchmark 直接测「编排本身」的质量，报告新增独立的 workflow 编排 section。

## LLM Provider

LLM 抽象位于 `agent/llm.py`。当前包含 OpenAI-compatible 和 Anthropic-compatible provider。

Anthropic / DeepSeek 兼容路径需要注意：

- 连续 tool result 需要合并为一个 user 消息中的多个 `tool_result` block。
- 中断遗留的悬空 `tool_use` 由 run 起点自愈补合成结果；orphan/misplaced 畸形链只记录、不承诺修复（issue #304）。
- assistant 消息中 text block 必须在 tool_use block 前。
- provider 专有字段需要保守保留，避免后续请求丢字段。

## 扩展方式

- 新工具：继承 Tool，使用 `@tool_parameters` 声明 schema，注册到 ToolRegistry。
- 新 Hook：实现 Hook Protocol，加入 HookManager。
- 新 Skill：在 `skills/<name>/SKILL.md` 中创建目录式 Markdown skill，并按需配置 `triggers`、`argument_hint` 和 `user_invocable`。
- 新 LLM provider：实现 LLM Protocol。
