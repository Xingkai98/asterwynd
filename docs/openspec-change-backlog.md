# OpenSpec Change 实现队列

本文档记录当前 active OpenSpec changes 中尚未实现的需求，并按建议实现顺序排列。它不是规格本身；每个 change 的 source of truth 仍是 `openspec/changes/<change-id>/` 下的 proposal、design、specs 和 tasks。

维护规则：

- 新增 OpenSpec change 后，如果不是纯占位，应把它加入本队列。
- change 实现 PR 必须同时包含归档收尾：归档到 `openspec/changes/archive/YYYY-MM-DD-<change-id>/` 并从本文档移除；如果因冲突、校验失败或其他明确阻塞暂时无法归档，才移到“已完成待归档”。
- change 状态变化时，必须同步更新“并行开发批次”和“未实现队列”两个章节，避免批次章节保留过期状态。
- 调整实现顺序时，应写清楚依赖原因，而不是只移动条目。
- 本文档只记录可提交的 change id 和稳定判断，不记录本地参考仓库路径。

## 并行开发批次

后续 change 不应全部串行，也不应全量并行。建议按以下批次推进；同一批次内可以并行开 PR，但如果两个 change 同时修改 AgentLoop、ToolRegistry、Web session 或 trace 语义，应在实现阶段错开合入，避免协议和事件模型互相覆盖。

### 第一批：已完成

- `add-repo-map-code-intelligence`：已合入并归档。
- `implement-structured-planning-state`：已合入并归档。
- `add-tool-result-display-controls`：已合入并归档。
- `harden-web-research-tools`：已合入并归档。
- `render-markdown-in-chat-surfaces`：已合入并归档。
- `add-tree-sitter-symbol-extraction`：已合入并归档。
- `add-plan-mode`：已合入并归档。
- `add-streaming-agent-output`：已合入并归档。
- `add-runtime-mode-switching`：已合入并归档。

### 第二批：benchmark 基础设施，已完成关键收敛

- `add-swebench-docker-harness`：已合入，后续 benchmark 相关 change 可以直接复用 Docker preflight、`status + reason` 和 SWE-bench harness 路径。

### 第三批：Coding Agent 基本操作面和入口回归

- 当前无未实现 change。

### 第四批：工具权限模型前置，已完成

当前无未实现 change。

### 第五批：MCP 与 TUI 基本扩展

- `add-lsp-code-intelligence`：已合入并归档。
- `add-mcp-tool-adapter`：已合入并归档。

### 第六批：包结构和分发基础，已完成

- `improve-package-structure`：已合入（PR #49），未走完整 OpenSpec 流程，无需归档。

### 第七批：基础能力补全

基于与其他 coding agent（Claude Code、Codex、Cursor、Aider 等）的系统性对比，以下 6 个 change 覆盖了 Asterwynd 当前必备基础能力的核心缺口。第一批（1/3/4）可并行推进，第二批 2 等 1 合入后开始（共享 AgentLoop 改动面），第三批 5/6 可并行。

- `improve-agent-execution-foundation`：已合入并归档。
- `add-semantic-code-search`：已合入并归档。

### 第八批：高风险 browser 能力，已完成

- `add-browser-use-safety-foundation`：已合入并归档。

### 第九批：Wayfinder 面试深度深化（#73-79）

基于 wayfinder 地图 #72（面试深度路线）拆解的 6 个深化方向，已全部立项为 OpenSpec change（2026-08-01）。按批次推进；同一批次可并行开 PR，但共享 AgentLoop/ToolRegistry/trace 语义的 change 需错开合入。

- **Batch 1（并行，低冲突）**：`tool-governance-deepening`（✅ 已合入并归档，2026-08-02）‖ `sandbox-hardening`（✅ 已合入并归档，2026-08-02）。最独立、无硬依赖，各开独立 worktree。先立 `agent/embedding/` 公共模块（#77 提供，供 #75 复用）。
- **Batch 2（高冲突，拆分）**：`context-engineering-deepening`（✅ 已合入并归档，2026-08-02）。拆 3 子 change（增量 token 计数+四字段摘要+pending+L1/L2 / Prefix Cache 注入顺序 / 分页进度+深层 MD 按需加载）；已与 #77 约定「稳定层/可变层」注入契约并落实现。
- **Batch 3（并行）**：`observability-deepening`（✅ 已合入并归档，2026-08-03）‖ `long-term-memory-deepening`（✅ 已合入并归档，2026-08-02）。observability 依赖 PR #80 statistics（已合入）做回归门禁；#75 先 ADR 论证三层存储，低风险切片先行。
- **Batch 4（最后）**：`multi-agent-collaboration`（✅ 已合入并归档，2026-08-03）。依赖最重，先 grill 设计；复用 #67 `agent/workflow/` 持久化纪律而非阶段机器。

关键依赖：`#78 observability` 依赖 `#77 tool-governance` 质量事件 schema；`#75 long-term-memory` 依赖 `#77` embedding 模块；`#79` 依赖 `#74/#78`。

**#89 follow-up**：`structured-error-type-wiring`（✅ 已合入并归档，2026-08-03）。#78 的数据源接入下一步：工具错误在产生点打结构化 `error_type` 而非文本猜测（`ToolResult` 通道 + Bash/MCP/approval/LLM 打标）。
- **#99 follow-up**：`long-term-memory-reversibility`（✅ 已合入并归档，2026-08-03）。#75 长期记忆可逆性 follow-up：git commit-before-write + resolve_conflict + MemoryGitBackend（ADR-0002）。

### 第十批：Agent 侧 worktree 隔离工具

- `add-worktree-tool`（issue #111）：✅ 已合入并归档（2026-08-08）。对标 Claude Code EnterWorktree/ExitWorktree，把 worktree 隔离做成 agent 工具面能力（agent 运行时自主创建/进入/退出）。与外部编排层现有 worktree 机制（workflow 状态机 building 强制、benchmark runner、`--keep-worktrees`）并行共存，不改动编排层。主要影响 tool-system 与 workspace-safety。

### 第十一批：评测升级系列（wayfinder map #144 决策落地）

基于 wayfinder 地图 #144（Agent 评测升级）已完成的全部决策（G1 分层/G2 任务集/G3 指标/G4 落地形态/T1 协议/T2 叙事）拆解的系列 change。**串行主链 C1→C2→C3→C4**：C1/C2 共享 `adapters.py`（子集接入 vs f2p/p2p 保留）、C2/C3 共享 `statistics/compare` 需顺序；**C3/C4 在 C2 合入后并行**（C4 叙事引用 C3 协议与数字）。每 change 独立 worktree、`<change-id>/<YYYY-MM-DD>` 分支、各自 grill/review/archive。

- `evaluation-task-spec`（issue #154）：**C1** 评测任务集组成与任务 schema 扩展（**已归档 2026-08-17**）。任务 schema 加 `scenario`×`difficulty` 双标签、能力层改套件级覆盖矩阵；任务集三来源（A 轨 20–24 存量重打标 + B 轨 12–16 新增 + Verified 50 子集）≈ 82–90；spec delta 落定评估升级完整规格（能力分层修订 + pass^k 改名 + M1–M11 Requirement，指标实现归 C2）。先行解锁 C2–C4。
- `evaluation-metrics`（issue #157）：**C2** 评测指标层实现（**已合入归档 2026-08-17**）。实现 C1 已落 spec 的 M1–M11 Requirement 指标层：pass^k 聚合、cost@pass cache-aware（四档定价 + cache tokens 数据模型）、fault_owner 正交 + 交叉表、配对比较统计（per-task delta/差异 CI/win-rate）、f2p/p2p 保留、小 N 声明、采样显式化 CLI（--seeds/--temperature/--model-version）；清理 spec「实现归 C2」注记。依赖 C1；关联 follow-up #156（C3 前置 Verified 40 fixture）。
- `evaluation-protocol-reporting`（issue #159）：**C3** 运行协议文档 + 结果页披露 + compare 增强（**已归档 2026-08-18**）。T1 协议转正 `docs/benchmark-run-protocol.md`；结果页渲染披露 9 项 + 能力覆盖矩阵（报告元组/污染注记/反作弊/fault_owner 交叉表/$/resolved-task/部分成功档/采样参数/小N/过程效率）；compare HTML 配对段 + 元数据；CLI `--budget-cap`/`--no-cap`/`--preflight`（per-round cap、truncated）；self_check 五门禁；spec 渲染边界注记→已实现。依赖 C2；关联 follow-up #156（C3 前置 Verified 40 fixture）。
- `evaluation-narrative`（issue #160）：**C4** 面试叙事（**已归档 2026-08-17**）。T2 改动清单 + grill 实测落 Q13/W07/FINAL/resume/walkthrough-README 五份面试文档：现状口径修正（23→27、450+→~1997、Claw 重锚为统一 harness 口径）+ 升级叙事段（升级目标 ~90/pass^k/cost@pass/fault_owner/预算，双要素标注「当前已落 37」，标 C1–C3 实现中）。依赖 C3，与 C3 并行。
- `evaluation-btrack-expansion`（issue #164）：**B 轨扩展（follow-up #156 后续项 2，已归档 2026-08-18）**。B 轨 5→12（新增 7 条：CP-1 工具装配链 / CP-2 statechart 新态 / CP-3 结果页 track 分组 / CP-4 SwebenchAdapter 合成回归 / LT-MEM-1 project scope 隔离 / LC-1 memory 注入归属拆分 / BF-1 绝对路径 shell 拦截修复），每任务 issue.md 不给路径 + 确定性 test_command + base 红/gold 绿红绿可复现；manifest coverage 登记 + `validate_coverage` per-track B 扩展；面试叙事数字校准 37→44（34 本地 = 22 A + 12 B）。任务集 37→44。依赖 C1（候选 OQ-B1）；与 `evaluation-verified-subset` 并行（manifest 只改 coverage 段）。

- `evaluation-verified-subset`（issue #163）：**follow-up #156 后续项 1** Verified fixture 生成管线（**已归档 2026-08-18**）。接通 `swebench_subset build-subset` 管线：hf-mirror 实测生成 28 条新 Verified fixture，总计 38 条（10 既有 + 28 新）——flask 池 1 条/seaborn 池 2 条全被既有占用，轻量池上限即 28；difficulty 归一化（真实列值映射，17 easy/16 medium/5 hard）、validate 全过、L3 抽样自检 3 PASS（gitee 系）/github 系未自检（github 本机不可达）、manifest verified 摘要登记 + disclosure 披露段；review-loop Round 2 PASS。依赖 C1；与 `evaluation-btrack-expansion` 并行（manifest 只改 verified 段，错开合入）。

### 第十二批：subagent 编排自由度系列（wayfinder map #170 决策落地）

基于 wayfinder 地图 #170（subagent 编排自由度）已完成的全部决策（R1 调研 / G1 架构方向 / G2 并发护栏 / G3 DSL / G4 汇聚 / G5 预算归因 / G6 benchmark / G7 落地形态）拆解的系列 change。**串行主链 C1→C2→C3→C4→C5**：C1 是地基（队列化并发 + 身份字段），C2（DSL 调度器）依赖 C1 的队列化与身份，C3（结果引用 + 分层汇聚）依赖 C2 的 DAG，C4（预算归因 + 动态 route）依赖 C2 的调度器 + C1 的身份，C5（benchmark replay）依赖 C2 的 spec 可哈希。每 change 独立 worktree、`<change-id>/<YYYY-MM-DD>` 分支、各自 grill/review/archive。

- `subagent-concurrency-queue`（issue #179）：**C1** 并发队列化 + 护栏改造 + 父子身份（**已合入归档 2026-09-14**）。并发护栏从 fail-fast 改为队列化（`max_active=5` + `max_queued_runs=20` + `queue_full`）；并发许可绑执行不绑等待（修父持槽等子自我饥饿）；深度到限撤 spawn 工具（复用 `expose_subagent_tools`）；per-orchestration 累计 spawn 计数（`max_spawns=200`）；run 状态机 `declared→queued→running→terminal`；`SubagentSessionRecord` 增 `parent_run_id`/`workflow_id`/`node_id`/`depth`；`RunSubagent`/`GetSubagentRun` 标 parallelizable。spec delta 已同步进 `openspec/specs/subagents/` + `openspec/specs/multi-agent-collaboration/`（并发护栏 requirement 旧口径「超限一律 reject」已改为「深度 reject / 瞬时并发排队」）。
- `workflow-dsl-scheduler`（issue #181）：**C2** Workflow DSL 调度器（**已合入归档 2026-09-14**）。Workflow DSL 分离式入口（`DeclareWorkflow`/`StartWorkflow`/`GetWorkflow`/`CancelWorkflow` + `RunWorkflow` 便捷语法）+ 4 节点（subagent/aggregate/route/foreach）+ 2 汇合语义（all_required/best_effort，失败不 fail-fast 只在 aggregate 层）+ reducer 声明 + 图级 recursion_limit=25 + DAG 调度器（依赖门控 + 复用 C1 队列作物理并发背闸）+ 4 pattern 降级为 DSL 模板（`run_pattern()` 保留兼容 adapter，新增 workflow_id/workflow_spec_hash/critical_path_s/peak_active/total_cost）。spec delta 已同步进 `openspec/specs/multi-agent-collaboration/`（ADDED 5 + MODIFIED Orchestration Pattern Library）与 `openspec/specs/subagents/`（MODIFIED 深度到限撤 spawn 工具 + 累计 spawn 计数上限）。**C1 遗留前置项已随本 change 落地**：D5 累计 spawn 计数桶由「root_run_id」（无载体）改用既有 `workflow_id`，一个 workflow run 的展开项共享一桶、嵌套 workflow 各自独立成桶。依赖 C1 的队列化 + 身份字段。
- `workflow-result-aggregation`（issue #183）：**C3** 结果聚合（**已合入归档 2026-09-14**）。result_ref 落盘 workflow store（独立 subtree，每 run 独立文件 + 原子写 + 事件日志，失败/取消分支复用 checkpoint 纪律）+ `SubagentRunRecord.to_result_dict` 增 `summary_ref`/`transcript_ref`/`artifact_refs`（成功路径显式触发落盘，artifact_refs 填充时机本 change 定义）+ 树状分层汇聚（模型显式 aggregate 树 + 调度器自动兜底：单 aggregate 直接上游 >10 或总叶子数 >10 时按 fan-in 分组逐层插层，部分显式树只补缺失层）+ 四档 token 预算（leaf 300 / shard 800 / domain 1500 / root 3000，非递减校验，入 `AggregationConfig`）+ 父 agent 永远 bounded envelope（分母 = 逻辑执行单元，blocked/cancelled/budget_exceeded 分列）+ `GetWorkflow` detail 参数 / `ReadWorkflowResult` 分页读 + `WorkflowAggregator` 复用 `Summarizer` 抽象 + 三种结果表示（artifact / scheduler internal / parent envelope）+ bus 降级为非权威（丢消息不影响完成与结果正确性）。spec delta 已同步进 `openspec/specs/multi-agent-collaboration/`（ADDED 4 条）。依赖 C2 的 DAG。
- `workflow-budget-attribution`（issue #185）：**C4**（**已合入归档 2026-09-14**）。workflow 级四维度总预算（max_total_tokens/max_total_cost_usd/max_total_runs/max_wall_time_s，任一维度 `0`=该维度不限、但 `max_total_runs=0` 不解除 C2 结构闸；超限停新 + 取消排队 + drain 在跑 + 根节点 `budget_exceeded`，超限出口不逃出 run、映射为 envelope）+ 成本归因四维账单（`CostLedger` 增 by_workflow/by_node/by_depth/by_edge，归因键随每次 LLM 调用透传；by_depth 口径 = workflow 图距 ≠ spawn_depth；不带归因键时保持既有 by_session/by_phase/by_tool 三维不变）+ 动态 route（`when` 支持 `$ref:<node>:<slot>` 引用上游结果槽，只读已声明/已落盘 slots、不执行模型生成代码，槽缺失走 default + diagnostics）/ 动态 foreach（跨层 source 递归解析：只沿数据边、多入边歧义拒绝、环检测复用 Tarjan SCC；`source_field` 只应用一次；`max_items=0` 展开到图级 run 预算耗尽、按剩余容量截断）。修复 C3 遗留：`_mark_budget_exceeded` 补填 usage，避免被预算杀的 run 在 by_node 里 cost 为 0。spec delta 已同步进 `openspec/specs/multi-agent-collaboration/`（ADDED 4 条 Requirement / 9 个 Scenario）。依赖 C2 调度器 + C1 身份 + C3 result_ref。
- `benchmark-workflow-replay`（issue #187）：**C5**（**已合入归档 2026-09-15**）。benchmark 三模式（`template` 固定 Pattern/DSL 回归 baseline / `dynamic-record` 模型自由生成 workflow + 旁路保存规范化记录（spec + spec_hash + scheduler_version + budget_config + seed/model/temperature）、不打断自由生成 / `dynamic-replay` 不重跑规划模型、离线重放已保存 `workflow_record.json`；CLI `--workflow-mode` + `--workflow-record <run-dir>` 透传 `AsterwyndRunner` 构造参数，`AgentRunner.run` 五参签名不动）+ 编排质量指标（冗余度 = 有用产出 / spawn 总数，消费口径 = `_collect_slots` 打标被消费的 run + terminal 进 root result；图级步数 = 调度器 steps；拒绝降级计数四类 queue_full + 深度撤工具 + spawn 拒绝 + 图级超限并入，`depth_capped_runs` 按构造次数计、`queue_cancelled_runs` 单列不并入）+ workflow 全字段报告（workflow_mode/workflow_spec_hash/scheduler_version/node_count/run_count/peak_active/queue_wait_s/critical_path_s/workflow_cost_usd，无 workflow 任务全为 null、报告不崩；渲染为**独立 section**，主表只加一列 `workflow_mode`）+ 比较口径扩展（完成率 + 总 token + $/resolved-task + wall time + 节点数 + 峰值并发 + 关键路径 + 失败原因；对照臂 `configs/workflow-arm-small-k.yaml`（3/60）vs `workflow-arm-large-n.yaml`（16/24））+ 端到端真实 LLM fan-out 验证（`benchmarks/tasks-e2e/workflow-fanout/`，不进主任务集）。实现要点：`workflow_record.json` 一任务一份、顶层 `workflows` 列表（grill Q1 写法 B）、只记真正 `run()` 过的图、`collection_status` 区分 `ok`/`no_workflow`/`failed`；`AsterwyndRunner` 注入 `CostLedger` 并透传 manager（此前 benchmark 路径没挂 ledger，`workflow_cost_usd` 会是假 0）；`TaskResult`/`AgentRunResult` 成对增字段、`runner.py` 三处重建点改 `dataclasses.replace` 增量写法；编排指标挂 scheduler envelope、spawn/拒绝计数在 `run()` finally 释放桶前快照、`_first_started_scheduler` 跳过 `declared` 态图避免顶掉真实图指标；`dynamic-replay` 不走 verifier、标 `replayed`、在 `_valid_results` 显式排除（不进 pass@k 分母）。spec delta 已同步进 `openspec/specs/benchmark/spec.md`（ADDED 5 条 Requirement / 14 个 Scenario）。依赖 C2 的 spec 可哈希 + C4 的预算归因数据。C5 为串行主链 C1→C2→C3→C4→C5 的终点，完成后 wayfinder #170 的「subagent 编排自由度」目的地全部落地。

### 第十六批：subagent 编排入口归一（#245/#246 follow-up）

- `workflow-builtin-templates`（issue #246）：**已归档 2026-09-29**（含 backfill 记录：三轮独立 grill、Q1–Q7 全部拍板、`/review-loop` R1 CHANGES_REQUESTED→修）。把 `RunPattern` 融合进统一 Workflow 入口——`RunWorkflow` 接受 exactly one of `{spec, template}`（`template` = 四个内置模板名 + `task`/`params`），父 agent 从编排入口收到的形状不随入参变化（统一 `parent_envelope()` bounded 投影，`bus` 不进父上下文），删除 `run_pattern()` 兼容 adapter 与四个 pattern 专属扁平字段。模板参数化继续留在 Python（`compile_pattern`）；`params` 键/值/上界校验落 `compile_pattern`（唯一 choke point，fan-out 键对 `max_items` 拒绝，`max_rounds` 不做静态上界、由截断诊断报告 `declared_max_rounds`/`rounds_actually_run`/`limit_source`）。`GetWorkflow(detail='nodes')` 补 foreach `item_refs`（仅成功项有 ref）。与 #245 归一：内置模板 = 随代码走的配方，用户资产 = 随 workspace 走的配方，共用同一条编译路径与 `recipe` 概念；`asset_source` 溯源写入点从 `run_pattern` 迁到统一入口的 template 分支（保 #245 的 recipe 资产能力不静默退化）。spec delta 已同步进 `openspec/specs/`（`multi-agent-collaboration` ADDED 2 / MODIFIED 5，`subagents`/`agent-runtime`/`web-ui` 各 MODIFIED 1）并归档到 `openspec/changes/archive/2026-09-29-workflow-builtin-templates/`。research_tier = full。


- `workflow-tool-discoverability`（issue #248）：**已归档 2026-09-29**。把 `DeclareWorkflow`/`RunWorkflow` 的 `spec` 从裸 `{"type":"object"}` 升级为**嵌套 schema**（`properties`/`items`/`enum`），`kind`/`channel`/`reducer`/`strategy`/`join`/`mode` 六个封闭域**从 `agent/subagent/workflow.py` 的源码常量程序化派生**（`NODE_MODES` 从 `_parse_node` 内联元组提为模块常量，`CreateSubagentTool` 的 `mode` enum 一并引用它）；描述分节化并纠错——删掉 4 处 `control`（其中 3 处是非法 `channel` 示例，来源是**可观测层** `edge.kind ∈ {control,data}` 与 **DSL 层** `edge.channel` 混词）、新增 `cases` 匹配语义（行首 `startswith` + first-match-wins + 具体在前正反例）、门控与 `channel` 正交、per-kind 字段适用表；route 节点带 `task` 的处置按用户拍板选 **(b) 声明期 warnings**——`DeclareWorkflow` 的 `declared` 返回体与 `RunWorkflow(spec=...)` 的 run envelope **两条入口**都给**可行动**提示（「route 从不执行 `task`，判定逻辑写进 `cases[].when`」）；per-kind 字段错配的误导性报错改按节点**实际** kind 命名（`{"kind":"route","strategy":"concat"}` 不再误报 `aggregate node`）。grill 8 条设计修正（C1–C8，含 `workflow.py` 行号系统性漂移的订正）已逐条落实。spec delta 已同步进 `openspec/specs/multi-agent-collaboration/spec.md`（MODIFIED 1 + ADDED 1）并归档到 `openspec/changes/archive/2026-09-29-workflow-tool-discoverability/`。research_tier = full。Q4 的只读 `ValidateWorkflow` 决策**不引入、另开** issue #268 承载（含「模型是否会用它探路」的实测验证）。**验收如实记录**：改后 3 次 rollout 的探针数 S0 = 6/7/4（基线 9），严格门槛（S0=0 且任务完成）**0/3 达标**（初次跑出的「run 3 S0=0」经查是 run 2 末尾 `SaveMemory` 写入的记忆被 `MemoryIndexSource` 注入 run 3 起始上下文所致，已 quarantine 后干净重跑修正为 4），**基线里 4/5 次 `invalid_spec` 属「域不可见」类**（自造 `channel` 值 / 自造字段名）改后降为 **1/4**（未归零；残留 1 条是 run 3b 的 `unknown node field 'desc_placeholder'`）；改后探针全部转向**运行期语义**（foreach item 注入、route 读谁的文本），**不在本 change 范围**，故严格门槛 0/3 不达标——归因已如实记录，交主 session 决定是否迭代。证据落 `reviews/acceptance-evidence.md` + 三个 transcript。

### 第十七批：开发流程工具化（witnessloop 接入）

本仓自建的流程门禁（checker / guard / 事件投影 / 平台闸门）已与本仓抽出的独立工具 **witnessloop** 高度重合，最终形态是「接入 witnessloop（`init` + CC plugin）+ 只保留 asterwynd 项目特有的检查」。这是一条**多阶段**迁移线，不整体并行、严格串行：

- **阶段 A（已归档 2026-10-13）**：`witnessloop-adoption`（issue [#305](https://github.com/Xingkai98/asterwynd/issues/305)）——影子接入，只跑不拦。**七条 Open Question 已由用户于 2026-10-13 停轮拍板、全部按推荐值裁定**（生效口径见该 change 的 `design.md` 的 `## User Rulings`（U1–U7），答复记录见 `reviews/grill-design.md` 的 `## User Confirmation`）⇒ 前置门**全部已过**：0.4「设计阶段审阅闭环」已由独立对抗轮判 **PASS**（最终版 `reviews/grill-adversarial.md`；R1 的 `grill-adversarial-v1.md` 保留为证伪过程记录）。**阶段 A 的实现已落地**——4 个接入产物（`.witnessloop/policy.json` / `.witnessloop/init-manifest.json` / `.github/workflows/witnessloop.yml` / `.github/witnessloop-tests.txt`）+ `gate / check` 只跑不拦，`.github/workflows/ci.yml` 逐字节未变（sha256 前后一致），**已实现并归档到 `openspec/changes/archive/2026-10-13-witnessloop-adoption/`**；该 change 的 tasks 里阶段 B/C 标 `(post-merge)`，由 issue #305 继续跟踪。
- **阶段 B**：用真实小需求在新流程上跑一遍验证——**载体是 `guard-write-allowlist`**（issue [#272](https://github.com/Xingkai98/asterwynd/issues/272)），它的 tasks 第 6 节逐条承接了归档 change 的 B.1–B.8。选它当「真实小需求」的理由：它**触达 `require_change_for`**（改 `agent/**` / `web/**` ⇒ `code_hits` 非空 ⇒ `building` 与 `grill-adversarial` 两条 stage 判定真的会触发，与阶段 A 自己 `code_hits` 为空形成对照），且**产生 spec delta 与受保护写入**。**阶段 B 已完成**：观测报告见该 change 根目录的 `stage-b-observations.md`（三态探针 2→4→`通过 ✓`；已知红按「工具不兼容 / 配置问题」分类；`值不值得真打开` 的结论是倾向打开但须先修 `events_file` 只扫一级这条工具缺口）。
- **阶段 C（已翻开关 2026-10-17）**：`stage-c-required-switch`（issue [#305](https://github.com/Xingkai98/asterwynd/issues/305)）——**翻开关**：`master` 的 required 由 `["validate","benchmark-gate"]` 改为**唯一**的 `gate / check`；本仓自建的 `validate` / `benchmark-gate` / `windows-platform` **继续照跑、只是不再拦合并**（降级不是关闭）。**行为本体已由 PR [#311](https://github.com/Xingkai98/asterwynd/pull/311)（merge `4b5cc7d1`）先行落地并 `--apply`**（`platform_gate.py --verify` 全一致），本 change 承载**记录与规格对账**（把 `openspec/specs/platform-gate` 与 `dev-workflow-gate` 同步到实况）。翻开关的**代价**已实测并记录：改动 `agent/**`/`scripts/**`/`web/**` 的 PR 现在必须挂 change 目录才可能绿（PR #311 自己因此判红 2 项，两条都属实、未放宽判据）。
- **后续批次**：逐项下掉与 witnessloop 重合的旧件（原 C.2，**必须等 witnessloop 侧证据齐**，不是勾完 required 就下）。**第一刀已完成并归档**：`retire-manifest-check`（issue [#316](https://github.com/Xingkai98/asterwynd/issues/316)）下掉与 witnessloop 重复的本仓 review manifest 校验；**第二刀已完成并归档**：`retire-manifest-module`（issue #316）删除 legacy 模块、CLI 写通道、受保护规则与忽略项；其余项（`handoff.json` 清理、N.4 schema 统一、归档与 backlog 口径定案）仍未立项。
依赖关系：阶段 A 与任何改动 `scripts/`、`agent/workflow/`、`.github/workflows/ci.yml` 的 change **互斥**（阶段 A 明确一行不改这些文件），因此本批应与它们错开合入。

### 第十八批：Agentic Serving 系列（#341–#344，A 为前置）

面向 agent 负载的 serving 观测与优化系列，四 change 分级交付。**A `agentic-serving-bench`（issue [#341](https://github.com/Xingkai98/asterwynd/issues/341)）是底座**：交付 `x-asterwynd-*` 请求元数据 header 契约与 `RequestMetadata` 逐请求接口、默认关闭的 `serving-trace/1` 请求级 trace、chat-only `serving-workload/1` 与 open-loop replay driver、TTFT/ITL/SLO/goodput 报告、fresh-endpoint 3 次重复与 serial baseline。B/C/D **均依赖 A 的 metadata 接口**，实现前必须 rebase 到 `agentic-serving-bench/2026-12-03`，PR base 先指向 A 分支（stacked），A 合入后回落到 master；B/C/D 不得另起 `x-nanoserve-*` 主契约。B `agentic-serving-cache`（#342）做 session-aware prefix cache 与 compaction epoch；C `agentic-serving-schedule`（#343）做 priority/deadline-aware 调度；D `agentic-serving-route`（#344）做前缀感知多副本路由。B/C/D 的引擎改动在独立 nanoserve 私有仓库的一个分支/PR；A 不改引擎。数字口径统一为 CPU-only 相对机制对比，不声称 kernel/量化收益。

## 未实现队列

### 第二十一批：Agentic Serving 请求级 trace 与回放 benchmark（#341）

- `agentic-serving-bench`（issue [#341](https://github.com/Xingkai98/asterwynd/issues/341)）：**待实现**（planning 完成，待独立 grill-adversarial PASS）。A/B/C/D agentic-serving 系列的 A 底座，**目标**是让 agent 请求级 serving 指标（TTFT/ITL/TPOT、SLO 达成率、goodput、prefix 命中、tokens/s）可采集、可回放、可对比。**交付**：① canonical `x-asterwynd-*` header（session/prefix-group/prefix-epoch/workflow/node/priority/deadline + x-request-id）+ `RequestMetadata` 逐请求 ContextVar 接口，配置门控默认关闭，B/C/D 复用；② `serving-trace/1` 独立 append-only JSONL（不扩展现有 trace.json 1.1），AgentLoop 生命周期 + OpenAI SSE 语义层双层插桩，默认关闭、observer 异常全吞、取消 finally 补记录、溢出显式标记；TTFT 取首个语义输出 delta（content/reasoning/tool_calls），role/空/finish/usage chunk 不计，另报 ITL/TPOT/chunk 数；③ chat-only `serving-workload/1` loader（`tools`/`tool_calls`/`tool_choice`/`role=tool`/非字符串 content 显式拒绝，不静默降级）+ trace→shape 导出；④ open-loop replay driver（绝对 arrival、dispatch lag、freshness `/stats.requests_started==0`、endpoint-command 每 repeat 新进程）+ 客户端 TTFT/ITL 测量；⑤ 指标/SLO/goodput（vLLM/GenAI-Perf 同口径三键 ttft/tpot/e2el）+ JSON/Markdown 报告 + 3 次 fresh repeat 中位 + serial vs scheduled baseline；⑥ `docs/agentic-serving.md`、`docs/benchmark-plan.md`、README/README_EN、interview-script。**Non-Goals**：不改 NanoServe 引擎、不做 exact payload capture/replay、不回放工具流量、不做 Anthropic wire 指标、不纳入 llama.cpp、不做 GPU/kernel/量化结论、不做 USD/HTML/多副本路由。**验收**：一条命令可复现；fake 注入延迟测量正确性校验；NanoServe `--tiny` 冒烟；定向测试不依赖真实网络；CPU-only 标注。research_tier = full。grill Q1–Q7 已由用户预授权按推荐答案收敛（2026-12-03），实现前仍需 `grill-adversarial.md` PASS。

### 第二十一批：Agentic serving 会话感知前缀缓存（#342）

- `agentic-serving-cache`（issue [#342](https://github.com/Xingkai98/asterwynd/issues/342)）：**规划已按对抗审阅修订，待重审/实现**。Agentic serving 四 change 中的 B（A=`agentic-serving-bench` #341 @ `1505a0e4`），分支从 A 分支创建，PR base 先指向 A（stacked）。**唯一 producer**：消费 A 已冻结的 `agent/request_trace.py::RequestMetadata`/`to_headers()`、`serving.emit_metadata_headers` 门控、`sha256:<64 hex>` prefix-group 与 `CachePlan` 稳定 tools 边界；B 不新增 `agent/serving_metadata.py`、不新增 `serving.metadata_headers` 平行键、不重算 hash，只补父 serving session 解析 + **root 独占的 session 级 epoch**（subagent 只继承不 bump；write-ahead sidecar + `max(snapshot, sidecar, wall-clock)`，resume 不回退）、trace `metadata_emitted` 与 replay 条件语义，以及独立于 `CachePlan` 的 fingerprint system-block 计数（不改 Anthropic tool-only 断点）。**NanoServe 引擎**：首次成功 prefill 后主动 pin prompt 的**有界头部**（覆盖第一次工具暂停；不 pin 尾部/output），refcount + idle TTL 300s + 全局 25%/单会话 10% 块 cap + lease/group cap，无客户端 unpin；**scheduler 容量预检前** `reclaim_for_capacity` 使 priority 回收真实可达（先回收低 priority lease，再考虑 preempt running），有 engine 级测试；session 级 epoch 高代释放低代 lease，低 epoch 不回插。**身份**：`x-asterwynd-session-id` 用父 serving session；trace 新增 `serving_session_id`/`metadata_emitted`，trace→workload export 仅在 emitted 时用 serving session，否则省略 session/epoch，严禁 subagent_id 拆 pin 分组。**Must-ship**：A 契约消费、主动头部 pin、scheduler 可达回收、epoch 持久化、lease 有界、指标口径、BlockManager+Engine+Scheduler+server 测试、tiny 三臂（off / pins-off / pins-on）压力基准、客户端 epoch/继承/重试 headers 测试。**Deferred**：显式 unpin、token-range retention directives、compaction 预热、客户端非 0 priority（C）、deadline/critical-path（C）、多副本路由（D）、pin 跨进程/offload。**关键约束**：无 metadata 时引擎行为逐字节不变；现有 hash 只覆盖 prompt 完整块，benchmark 不得把「整段对话复用」当既有能力。设计证据：`reviews/grill-design.md`、`reviews/grill-adversarial.md`（BLOCKED 后已修订，待重审）、`design.md`；research_tier = full。

### 第二十批：workflow foreach 预算截断可见性（#286）

- `foreach-budget-truncation-visibility`（issue [#286](https://github.com/Xingkai98/asterwynd/issues/286)）：**已归档 2026-10-03**。#279（静态截断可见）的独立对抗验证拆出的**同缺陷类、范围外**项——治 `max_items=0` 路径下的**预算**截断静默。`_resolve_items`（`scheduler.py:2675-2678`）在 `max_items==0` 时返回 `items[:remaining_expansion_capacity()]`，切片使 `_check_foreach_budget`（`:2167`）的 `run+delta>limit` **刚好不触发** ⇒ 超预算项**静默丢弃**（实测：60 声明 / 24 展开 / 36 静默丢，`status=completed`、`diagnostics={}`）。**交付**：扩展 #279 共享 helper `_foreach_visibility_fields`（去 `max_items>0` 前置、加成因判别字段 `items_omitted_cause`），**三出口**一致报告「声明 N / 展开 M / 省略 K」+ 成因（`max_items` vs `budget`）——dry-run 条目、`GetWorkflow(detail='nodes')` 投影、**`RunWorkflow` 结果信封**（用户拍板 OQ2=(b) 新增出口，一并补 #279 静态字段缺口）；字段**后写**绕过 `_bounded_node` 白名单；成因字段不复用既有 `reason` 键。**对抗验证修正**：proposal 的「非 terminal 一律响亮」被实测证伪（切片 ≤ `max_fan_in` 时非 terminal 同样静默），边界文字改「切片后预算仍够图跑完即静默」；design「静态路径逐字节不变」改为「既有字段值不变 + 新增成因键」。**Non-Goal**：不改 `max_items` 默认值（#276）、不改 `max_items=0` 语义、不改 #279 静态面、成因不细化到绑定维度、不改 `GetWorkflow` 默认 `detail='summary'` 出口。research_tier = light。**验收**：review-loop 2 轮 PASS（R1 PASS + 3 Low → 修 → R2 确认 PASS）；新测试 7 条（`test_foreach_truncation_visibility.py` 25 passed）；`agent/{subagent,tools}` 1710 passed；benchmark-gate PASS（1.0000）；全量除 2 处预存在 `/tmp` 环境失败外全绿。

### 第十九批：workflow foreach 截断可见性（#279）

- `foreach-truncation-visibility`（issue [#279](https://github.com/Xingkai98/asterwynd/issues/279)）：**已归档 2026-10-03**。`foreach` 的 `max_items`（默认 20）静默截断 `items`（`scheduler.py:2669`）是全仓**唯一**不报告的截断点。**交付**：三出口一致报告「声明 N / 展开 M / 省略 K」——声明期 warnings（`DeclareWorkflow` + `RunWorkflow(spec=)`，仅字面 `items`）、dry-run foreach 条目（`items_declared`/`items_omitted`）、运行期 `GetWorkflow` 投影（**后写**绕过 `_bounded_node` 白名单）；**Q4 空集合不静默**（`empty_collection`）。**对抗验证修正**（grill 三处被证伪）：字段名用扁平 `items_declared`/`items_omitted`（绝不复用既有 `items_total`——会同键覆盖）；source 驱动声明期完全静默；M1 声明期 warnings 无界如实记。**Non-Goal / 后续**：`max_items=0` 预算截断静默 → 另立 [issue #286](https://github.com/Xingkai98/asterwynd/issues/286)；不改默认值（#276）。research_tier = light。**验收**：review-loop 1 轮 PASS；新测试 18/18；全量 3972 passed（2 环境噪声）。

### 第十八批：agent 常驻上下文上界（#278 诊断 follow-up / #280）

**拆两步：均已完成**（#280 对抗验证的结论：先打源头，用实测决定后续；B 的 E0 证明「只治单条不够、累积是主因」）：

- `read-output-bound`（issue #280，**第一步 B**）：**已归档 2026-10-02**。Read 默认输出上界（2000 行 / 128KB，先到者截）+ 三处逃逸面封堵（`limit=0`/`offset` 无 limit/少行超长行）+ 修 offset 回退 bug + config 可覆盖。**E0 实测结论**：B 后 RSS 峰值 **1172MB** vs #278 基线 **1228MB**（同量级）——**证明「只治单条不够、累积是主因」**，为后续 change 提供立项判据。

- `tool-result-lifecycle`（issue [#282](https://github.com/Xingkai98/asterwynd/issues/282)，**第二步 A 的归宿**）：**已归档 2026-10-03**。原 `agent-context-bound`（A）不再单独立项，其核心（`messages` 工具结果 spill/ref）折叠进本 change。**决定性实测**：同一工具结果字符串被 `messages` / `run.trace` / `tool_calls_made` **三处持有、同一对象**（`is` 判定全真）——单做任一处皆白做。**交付**：统一工具结果入库通道 + `messages` spill/ref（无损回读）+ `trace`/`tool_calls_made` bounded（含 `arguments`）+ agent 通用 ref 存储（`artifact://agent/...`）+ 泛化 `ReadWorkflowResult` 回读 + 压缩硬顶（token/字节双维度）+ spill 可观测 + Web Expand 按需回读（取消全文随事件外发）。**已内化 #280 对抗验证全部修正**（「已消费一轮」才剪、子 agent ref 用 `run_id`、图片按字节、`_tokens` 重置）。**验收**：review-loop 2 轮（R1 CHANGES_REQUESTED：M1 幂等裸子串误判 / M2 resume 历史永不剪 → 修 → R2 PASS）；全量 pytest 除 2 个 pre-existing `/tmp` 环境失败外全绿；E0 常驻工具结果文本 **-95%/-97%**。**Non-Goal / 后续**：`_workflows` slots / 跨图壳清理 + **非工具大内容残余边界**均另立 [issue #283](https://github.com/Xingkai98/asterwynd/issues/283)；图片 `MAX_IMAGE_SIZE` 矛盾记入 `docs/known-debt.md`。research_tier = full。

### 第十七批：workflow 闸门可见性与上限重估（#273 follow-up）

**串行依赖**：#275 是 #276 的**硬前置**——已由 #275 兑现（见下），#276 的定值依据现已就绪。

- `workflow-limit-raise`（issue #276）：**前置已就绪，待立项**。**#275 已落地并给出实测输入**：本 change 的 N=3 验收（`openspec/changes/archive/2026-10-01-workflow-limit-visibility/reviews/acceptance-evidence.md`）显示模型实际画的图**余量极大**——三次 `max_nodes` headroom 分别为 **192 / 191 / 191**（`limit=200`），`expanded_nodes` 5–9；即默认 200 远未逼近（用掉 2.5%–4.5%）。**这直接支持「暂不需要为常规图提升 max_nodes」**，与 #276 立项时的假设（「模型会画更大的图所以该提上限」）相反——**实测不支持「都该提」**。**唯一仍有前瞻风险的是 `max_nodes` 的展开系数**（声明 ≠ 运行时；Run 3 实测 `declared=5 → expanded_nodes=9`，foreach 展开 1.8×），若未来出现超大 foreach 图才可能逼近。**约束**：`recursion_limit` 默认 100 与 `max_routes` 默认 1 被 spec 明文钉死（`multi-agent-collaboration` spec 第 125 / 411 行），改它们必须先走本 change。**建议**:按实测将 #276 降级为「仅在实测出现逼近闸门的图时再立项」，或直接以本证据评估后关闭。research_tier 待立项时判。

### 第十五批：workflow 四维预算默认无上限（C4 follow-up）

- `workflow-budget-unbounded-default`（issue #196）：**已合入归档 2026-09-17**。C4 的四维预算默认值（200k / 5.0 / 300 / 1800）对 token 消耗大的任务偏紧（12 文件 foreach 体检实测约 18 万 token 即被 `budget_exceeded` 腰斩），参照 #192（AgentLoop 迭代默认无上限）先例改为**默认不设上限、只有显式配置才设限**。实现要点：**零新增机制**——沿用 C4 Q11 既有 `0 = 不限` 哨兵（四维全部真值判定），`WorkflowBudgetConfig` 四字段默认值改 0、`_parse_workflow_budget` 逐字段 `mapping.get` 默认同步、`WorkflowBudget.__init__` 的 `getattr` 兜底同步（三处默认值必须一致，否则「直构 config」与「yaml 加载」分叉）。**段落级 null 收紧（grill Q2 用户拍板）**——新增 `_require_section`，`subagents` / `subagents.workflow` / `subagents.workflow.budget` 三级「键存在但值为 null」一律 `ConfigError`（键缺失仍=不限）：默认改 0 后段落级 null 会静默把四道闸全关掉，与字段级 null 的明确拒绝口径不一致；范围边界明确不含 `subagents.budget.*`（单 run 预算，另一个概念）。**CLI 不改**（grill Q1 用户拍板）——只走配置文件设上限。**回归测试配对照组（grill 标注的假保护风险）**：`_chain_spec(8)` + 每 run 50k token（累计 400k，真越过旧 200k）默认下 `completed`，同图显式 `max_total_tokens=200000` 时 `budget_exceeded`；另锁住 `max_items=0` 在预算不限时按 C2 `max_runs` 展开（grill 标的「静默空展开」暗雷）。**设计追问**：独立零记忆 subagent 产出 10 Confirmed Decisions + 2 Open Questions（用户答复记录在 `reviews/grill-design.md` 的 `## User Confirmation`）。**审阅闭环**：1 轮 PASS（reviewer run `review-workflow-budget-unbounded-default-20260917-r1`，4 组变异验证全部「改坏→变红→还原」，含 2.3 的假保护检测）。spec delta MODIFIED 1 条 Requirement（默认值口径 + 3 个新 Scenario）已同步进 `openspec/specs/multi-agent-collaboration/spec.md`。行为变更（默认不限、段落级 null 报错）已写进 design/proposal 与 spec。

### 第十四批：Web 移动端断线重连恢复 pending 交互

- `web-reconnect-pending-interaction`（issue #195）：**已合入归档 2026-09-17**。移动端切后台/锁屏导致 WebSocket 断开后，重连同一会话时恢复仍 pending 的提问/审批卡片，用户可直接作答。实现要点：**pending 跨连接存活（D1/D2）**——`WebQuestionHandler`/`WebApprovalHandler` 的槽位从 `(id, future)` 扩为 `_PendingInteraction{id, future, payload}`，保留建立时的 `to_event_data()` 可重放载荷，新增**原子**访问器 `pending_*_payload()`（一次返回 `(id, payload)`，杜绝「读到 id、读不到载荷」的中间态），已 resolve 的立即从可补发集合排除（终态单向推进、已决请求不重放）；断连不再 `fail_pending("websocket disconnected")`。**放弃语义改为显式超时（D2/D6）**——审批 `WebConfig.approval_timeout_seconds` 缺省 **600s**、提问 `question_timeout_seconds` 缺省 300s，均为**总等待时长**（从 pending 建立时起算，断连与保持不影响计时，避免「断连重置计时」无限延长）；超时一律 **fail-closed** 判 `UNAVAILABLE`，绝不放行不可逆操作；`_parse_web_config` 补正整数校验且显式拒绝 YAML `true`（`isinstance(True, int)` 会让它静默退化成 1 秒超时）。**run 事件出口 session 化（D3/D7）**——新增 `ConnectionHandle{send, label, detach}` + `SessionEventChannel`（attach/detach/detach_all/broadcast/send_to），run 事件按 sender 集合广播，drain 循环**永不退出、永远消费 queue**（无界队列防内存堆积，无观察者时丢弃事件），单条连接 send 失败只摘该连接、SHALL NOT break / SHALL NOT cancel `agent_task`；断连检测点唯一（session 级接收任务 `await ws_receive()`，主循环在 `await run_session` 期间不读 socket）；`run_lock` 占用错误改为**定点发送**且带 `code: run_in_progress`（不广播到别的 tab）。**重连补发（D4）**——`bind_pending_interaction_channel` 把顺序钉死为 `session_resumed → session_history → 补发卡片 → workflow 快照`（`session_history` 会整体重绘消息区，补发必须在它之后）；服务端测试用**事件类型序列断言**锁住该不变量。**前端（D5）**——按 `approval_id`/`question_id` 幂等渲染；`renderHistory` 与 `/clear` 两条清空路径都清卡片注册表（否则留下僵尸条目、补发卡片被静默跳过）；`session_history` 重置 `currentAssistantMsg`（否则重连后的 `assistant_delta` 写进已脱离文档的僵尸节点）；提交改为**先判 `ws.readyState` 再改 UI**，未就绪给出可见反馈且卡片保持可提交；run 占用提示改用户可读中文。**终态单调（审阅闭环产出）**——服务端 `_deliver_interaction_receipt`：**被接受**的决定广播给所有连接（Q3 各路径一致），**被拒绝**的回执只回提交者（否则会把已收到终态的胜出方卡片改写成 `unavailable`，用户看到「自己批准过的卡片被判为不可用」而工具其实已执行）；前端 `APPROVAL_TERMINAL_STATUSES` + `card.accepted`/`card.settled` 守卫（`received` 是中间回执，`approved`/`denied`/`unavailable` 落定后不再改写）。**行为变更**：审批从「无超时」变为「缺省 600 秒」，已在 proposal Impact Analysis / README / README_EN / `docs/architecture.md` 显式标注。spec delta 5 个 ADDED + 1 个 MODIFIED Requirement 已同步进 `openspec/changes/archive/2026-09-17-web-reconnect-pending-interaction/` 与 `openspec/specs/web-ui/spec.md`。building 审阅闭环 **4 轮封顶内收敛、最终 verdict = PASS**（reviewer run `review-web-reconnect-pending-interaction-20260917-r4`，report 已绑定 review manifest），四轮共发现 19 个问题（3 中 16 低）全部修复并补回归：R1 修 reset 后连接永久静默、终态非单调、drain 测试变异存活等 10 项；R2 修二进制帧被当断连、`except RuntimeError` 作用域过宽、reset 漏重绑 workflow 图出口等 6 项；R3 修 R2 自身引入的 flaky 断言（等 12ms 瞬态文案）与讲稿行号；R4 用 `capfd` 闭环 RuntimeError 逃逸的覆盖缺口。每条修复均做变异验证（改坏实现 → 测试变红 → 还原），未留假保护。

### 第十三批：多 Agent 运行态可视化（wayfinder #170 的观测面 follow-up）

- `workflow-graph-visualization`（issue #189）：**已合入归档 2026-09-15**。多 Agent 运行态流程图可视化（模型触发 StartWorkflow/RunWorkflow 时自动显示图，节点七档状态高亮 + 边五档状态 + route 控制边单列；桌面横向 DAG / 手机纵向 DAG，pinch 缩放 + pan 平移，复用 720/380 断点）。实现要点：**数据面**——scheduler 新增独立 `workflow_graph_snapshot()`（`scheduler.py:2199-2249`），基于运行期 `ExecutionPlan`（含自动插层 + foreach 展开）输出完整 nodes + edges + 每节点/每边 status，**不动** `_envelope`/`parent_envelope` 父 Agent 数据契约（逐字节未变，回归 `test_snapshot_does_not_drift_envelope_contract`）；节点投影走显式挑字段（`_graph_node_projection`，不复用 `NodeState.to_dict()`，排除 `subagent_ids`/`slots`/`raw`/`error`/`verdict`，`summary` 截断 400），边界白名单断言严格（`SNAPSHOT_NODE_KEYS`/`SNAPSHOT_EDGE_KEYS`）。**状态语义**——节点七档 = `_SNAPSHOT_TERMINAL_STATUSES` + `started`/`pending`，与 scheduler 终态集合对齐；边五档 inactive/ready/active/passed/blocked（`_edge_status` 优先级链），`passed` 是 per-edge 记账、加在三个消费循环的 `_mark_consumed` **旁**（`_mark_consumed` 本体未改 → `_consumed_run_ids` 基数与 C5 有用产出口径逐位不变）；route 控制边 `kind: "control"` 单列、只高亮 `targets` 实际选中出口、容忍 `_reset_subtree` 清空 targets 的瞬时态；channel 用线型区分（summary/result_ref 实线、artifact 虚线、bus 点线）。**事件通道**——触发点在 `scheduler.run()` 的 `_record_event("workflow_started")` hook（**不是**工具层：工具只持有 `SubAgentManager` 拿不到 session sink；`DeclareWorkflow` 只注册不 `run()` 天然零事件），六处节点迁移点推快照（`_dispatch`/`_run_node` 终态/`run()` 启动收尾/`_mark_budget_stop`/`_mark_graph_recursion_exceeded`/`cancel()`）；出口是 session 级、跨 run 存活的 manager sink → `web/session.py` forwarder → WebSocket（`workflow_started`/`workflow_snapshot`），按 100ms 时间窗按 workflow 合并、终态立即发；重连经 `build_workflow_resume_payloads` 按 `started` property 过滤 declared、补发 running + 最近 5 张终态，`bind_workflow_graph_channel` **先补发再 rebind**；快照推送失败（ws 已断）不影响 workflow 执行状态或节点终态（三层隔离测试）。**前端**——`#workflow-tab`/`#workflow-view` 在 debug 门禁外，零依赖 SVG 自绘（`workflow_graph.js` 分层布局），`chat.js` 由 `workflow_started` 自动跳转；规模分级 <50 全展开 / 50–200 折叠 foreach（组状态聚合，点击展开）+ `__auto_agg__` 自动插层 / >200 不按 `nodes.length` 判断而只看 `status === 'graph_recursion_exceeded'` 且超限不画图（声明期被拒无 scheduler 无图）。**跨端**——>720 横向 / <720 纵向 DAG（`graphOrientation`），pointer events + viewBox transform 实现 pinch 缩放 + pan 平移，复用既有 720/380 断点 + safe-area，不加新断点；CI 加装 Playwright chromium 真跑浏览器 smoke（`test_workflow_graph_browser.py` 此前恒 skip）。spec delta 5 个 ADDED Requirement 已同步进 `openspec/specs/web-ui/spec.md:475-544`（相对 delta 有三处经 grill Q5/Q10/Q11 确认的口径补强：快照显式挑字段、session 级跨 run 事件出口 + 100ms 合并、推送失败不影响执行）。依赖 C2 的 ExecutionPlan 运行期图数据 + C5 的观测口径。building 审阅闭环 3 轮封顶内收敛、最终 verdict = **PASS**（reviewer run `review-workflow-graph-visualization-20260915-r3`，report 已绑定 review manifest），逐轮修掉 4 个缺陷：折叠组点击无法展开、折叠组聚合状态词表外、pan-after-pinch 手势 capture 未按指针记账、`cancel()` 把「只声明未启动」的图误标为已运行（C5 观测回归）。

## 已完成待归档

