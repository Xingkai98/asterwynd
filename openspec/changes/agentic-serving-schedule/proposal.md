# Proposal: workflow-aware 优先级与 deadline 调度（agentic-serving-schedule）

关联跟踪 issue：[#343](https://github.com/Xingkai98/asterwynd/issues/343)（【feature】agentic serving 调度）。

**依赖（硬前置）**：A `agentic-serving-bench`（issue [#341](https://github.com/Xingkai98/asterwynd/issues/341)）冻结的 `x-asterwynd-*` 请求元数据契约、`RequestMetadata` 客户端接口、唯一 header 传输门控 `serving.emit_metadata_headers`（默认关闭）和 replay/workload 底座。本 change 分支从 `agentic-serving-bench/2026-12-03` 创建并 rebase；PR base 先指向 A 分支（stacked），A 合入后回落 `master`。引擎侧改动落在 `Xingkai98/nanoserve` 的 `agentic-serving-engine/2026-12-03` 分支；本仓只承载客户端契约、设计、测试和文档。

## Change Type

- primary: feature
- secondary:
  - subagent
  - configuration
  - benchmark

## Why

### 工作负载侧

Asterwynd 的 workflow 会并行拉起多个子 agent，并让它们共享同一个 LLM endpoint。不同节点的紧急度并不相同：位于关键路径上的节点、接近 workflow 完成的聚合节点、已接近 deadline 的节点，其首 token 延迟（TTFT）会直接决定整个 workflow 的完成时间。当前所有请求都以同一种身份进入引擎，workflow 结构信息在 HTTP 边界丢失。

### 引擎侧现状（已逐行核对）

NanoServe 今天是单线程 step loop + **FCFS**：

- 等待队列是 `collections.deque`，pass 3 只取 `waiting[0]`；`SchedulerConfig` 只有 `max_num_seqs` / `max_num_batched_tokens` / `max_model_len` / `enable_chunked_prefill` 四个字段（`nanoserve/scheduler.py:42,76-78,107-151`；`nanoserve/config.py:15-33`）。
- pass 1 固定先跑 running decode，pass 2 按 `running` 列表顺序继续 chunked prefill，pass 3 才准入 waiting；早先准入的低优先级长 prefill 可在每个 chunk 吃满 token budget，高优先级 waiting 只能等它跑完（`nanoserve/scheduler.py:76-135`）。
- `_make_room` 固定从 `reversed(self.running)` 选 victim，即最新入队者先被抢占；高优先级后入队序列反而可能先牺牲（`nanoserve/scheduler.py:216-235`）。
- 现有 pass 2 还有一个必须一并兜住的缺陷：`_make_room` 抢占的 victim 已移出 `running` 并回插 waiting，但仍留在 `list(self.running)` 快照里，可能在同一步被再次调度（`nanoserve/scheduler.py:107-135,216-245`）。priority-aware victim 会提高该路径触发概率，统一候选集必须基于活状态并排除本步被抢占序列。
- `Sequence` 没有 priority / deadline / admitted-at / queue-wait 字段；`arrival_time` 等全部用 `time.monotonic()`（`nanoserve/sequence.py:47-78`）。
- `observe_queue_wait` 已定义但全仓无调用点，`LatencyTracker` 无 priority 维度；deadline 达成率当前不可能测量（`nanoserve/metrics.py:27-35,50-51`）。

只给等待队列加优先级不能兑现「TTFT-critical prefill 优先」，还会引入 running prefill 与 preemption victim 两层优先级反转；而 EDF tiebreak 又会抵消单纯 aging。本 change 必须把 **prefill 候选排序、victim 选择、queue-wait aging 与 starvation guard** 一起纳入设计。

### 客户端现状

- `OpenAILLM` 的请求 payload 只含 `model` / `messages`（/`tools`），`BaseLLM._get_client` 在首次调用时缓存 headers，没有 per-request metadata 通道（`agent/openai_llm.py:43-49,175-182`；`agent/llm.py:156-181`）。
- NanoServe 的 `CompletionRequest` / `ChatRequest` 都是 `extra="ignore"`，body 未知字段会被静默丢弃；已有测试把「未知字段被容忍」当成正确行为（`nanoserve/server.py:51-52,74-75`；`tests/test_server.py:99-110`）。因此 metadata 不能走 `extra_body` 顶层字段。
- A 已声明：`serving.emit_metadata_headers` 是**唯一传输门控**（默认 false），`RequestMetadata` 负责逐请求 header 构造/透传；C 只能填充字段，不能新增第二条 header 路径。
- Asterwynd 没有在线的 DAG critical path / slack 计算。`critical_path_s` 是 `finished_at - started_at` 的墙钟总耗时，不是图关键路径（`agent/subagent/scheduler.py:3114`）。
- `WorkflowNode.deadline_s` 只对 `aggregate` 合法，唯一消费点是 `best_effort` 聚合「到点取消仍在跑的臂」（`agent/subagent/workflow.py:159,572,609-616`；`agent/subagent/aggregation.py:455-483`）。复用它给请求打调度 deadline 会改变 agent 语义，属于非目标。
- 但 workflow/node 身份的 ContextVar 已存在，并在 `_launch_run` 的入队包裹点 set、由 `copy_context()` 捕获（`agent/subagent/context.py:31-53`；`agent/subagent/scheduler.py:2249-2251`；`agent/subagent/manager.py:894`）。这是 serving metadata 的天然挂载点，无需改 `AgentLoop` 调用签名。

### 为什么是现在

A 已经立项并负责冻结统一 metadata 契约（`/root/agentic-serving-plan.md` §1.5）：所有请求元数据走可选 HTTP header，canonical 前缀 `x-asterwynd-*`；A 的 trace/replay 也消费同一组字段。C 在这个契约上做 workflow 结构推导与引擎调度原型，避免 B/C/D 各自发明一套字段。

## What Changes

1. **统一 metadata 契约（遵守 A，不另立主契约）**：A 的 `serving.emit_metadata_headers` 是唯一传输门控；C 的 `subagents.workflow.serving.enabled` 只控制是否把 workflow 派生字段填入 A 的 `RequestMetadata`，两者是 **AND** 关系。使用 `x-asterwynd-priority`（整数，可负，越大越紧急，默认 0）、`x-asterwynd-deadline-ms`（非负相对 TTL；缺省/0 = 无 deadline）、`x-asterwynd-workflow-id`、`x-asterwynd-node-id`，沿用 `x-request-id`。C 不新增 `x-nanoserve-*` 主契约，不做 body `extra_body` 别名，不直接在 `OpenAILLM` 里加 header。

2. **Asterwynd 侧（客户端契约）**：
   - 从 `ExecutionPlan` 的数据边计算 **hop-count critical-path/slack proxy**：`upstream_depth`（无数据入边节点到该节点的最长数据路径，route 目标视为新子图根）、`downstream_hops`（节点到 terminal 的最长数据路径）、`slack_proxy = critical_len - (upstream_depth + downstream_hops)`；route 控制边不计入，环图用固定点迭代有界求解。
   - 节点请求优先级 = `base_priority + critical_bonus(若在关键路径上) + min(upstream_depth, depth_cap)`，钳到 `[0, 9]`；不做时长预测，不把 trace 实测反馈进在线调度。
   - 新增 workflow 级 `subagents.workflow.serving.*` 配置（默认关闭，只控制派生/填充）：`enabled`、`workflow_deadline_s`、`base_priority`、`critical_bonus`、`depth_cap`。启用且当前上下文有 `workflow_id` 时，在每次 LLM 调用**发送时**读取 ContextVar，填入 A 的 `RequestMetadata`；deadline TTL 用 monotonic 时钟按 workflow 级 deadline 剩余时间逐请求重算。
   - 不修改 `deadline_s` 与 `critical_path_s` 的既有语义，不修改 `AgentLoop` 调用签名，不把 metadata 存到共享 LLM 对象字段上。

3. **NanoServe 引擎侧（nanoserve 仓库）**：
   - `SchedulerConfig.scheduling_policy = "fcfs" | "priority_deadline"`（默认 `fcfs`），新增 `aging_interval_s`、`max_priority`（0–9，仅 aging 上限）、`starvation_bound_s` 等安全默认配置；server 增加对应 CLI。
   - `priority_deadline` 策略：aging 用**当前 WAITING 区间的 queue wait**（不是 arrival 年龄，running 不 aging，重准入重置）；有效优先级 = `max(base, min(base + age_bonus, max_priority))`；deadline 过期提升到最高有效优先级；排序键为「starvation emergency 桶 → 有效优先级降序 → deadline 升序（EDF）→ 到达时间 → seq_id」。持续 max-priority + 紧 deadline 的流量不得让已等待超过 `starvation_bound_s` 的低优先级无 deadline 请求无限饥饿。
   - pass 1 保持 decode-first；pass 2/3 合并为统一的 prefill 候选集（running prefills + 可准入 waiting）按三档排序消费 budget：running-prefill progress-emergency → waiting emergency → priority/EDF。每个候选先做活状态校验，**本步被抢占的序列不得再被调度**；`_make_room` 的 victim 在 priority 策略下改为「最低有效优先级，同档取最新」。新增 `prefill_progress_interval_steps` 与 `progress_guard_budget_ratio` 的 running-prefill 进度保证：存在 waiting emergency 时 tier-1 每步总 token 有硬上限并至少给 waiting emergency 留 1 token，保证 running prefill 有进度且 waiting emergency 当步仍可被准入；单个 running prefill 的进度界为 `N + R` 步（R = 同时 running 的 prefill 数）。post-decode prefill budget 仅剩 1 token 时 waiting emergency 优先、running progress 不保证（显式边界）；不预留 decode 预算。默认不新增「为高优先级 waiting 主动抢占 running prefill/decode」的行为。
   - deadline 是 **TTFT deadline**：server 在 tokenization 前记录 `received_monotonic`，引擎把相对 TTL 换算成 `received_monotonic + ttl/1000` 的 monotonic 绝对 deadline；过期不拒绝、不 429、不静默丢弃，只提升优先级并记 miss/expired 指标。1 ms 是近似过期，不伪造 canonical 不存在的 expired 标志。
   - 新增 `admitted_at`（只记首次、永不清除）、分 priority 的 queue-wait、deadline 评估/命中/过期指标、`queue_full` 指标；流式 queue-full 是 HTTP 200 + in-band error，benchmark 必须解析并单列。
   - 现有 FCFS 路径保持逐位不变：没有 priority header 或 policy=fcfs 时不排序、不做 aging、不观测新指标、不改变 preemption。
   - 明确容量边界：v1 不主动抢占 running 序列；当 seq slot/KV 被低优先级占满时，高优先级 waiting 仍可能等待。本 change 只保证「有可用容量时按优先级排序」与「等待准入有 starvation guard 上界」。

4. **Benchmark 与文档**：在 A 的 replay/workload 上增加 priority/deadline 字段的 workflow workload，做 FIFO vs `priority_deadline` 的小规模对比（TTFT SLO 达成率、goodput、分 priority queue-wait、p99）；A 未就绪时退回 fake client → NanoServe 的相对机制对比。结果落 JSON + Markdown，明确 CPU-only / tiny 模型 / 非生产调度器 / 容量饱和边界；流式与队列满分别统计。

## Capabilities

### New Capabilities

无。

### Modified Capabilities

- `subagents`：新增「workflow 节点请求填充 serving 元数据」的客户端契约（ContextVar 挂载、填充 A 的 `RequestMetadata`、并发隔离、A 门控 AND）。
- `multi-agent-collaboration`：新增 workflow 结构优先级/slack proxy 推导与 workflow 级 serving deadline 语义；明确不复用 `deadline_s`、不做时长预测。
- `configuration`：新增 `subagents.workflow.serving.*` 配置项、默认值与校验规则；明确 `enabled` 只控制派生/填充，不控制 header 传输。

## 非目标

- 不做 GPU / 分布式调度，不声称生产调度器收益；不引入 kernel、量化或模型侧优化。
- 不改变 continuous batching / chunked prefill 的默认行为；默认 `fcfs` 必须与今天逐位一致。
- 不做基于历史时长的 critical path / slack 预测，不把 A 的 trace 时长在线反馈进调度。
- 不复用或改变 `WorkflowNode.deadline_s`（aggregate best_effort 的「到点取消臂」语义）和 `critical_path_s`（墙钟观测）。
- 不做拒绝式 admission control（不对低优先级返回 429）、不做配额、不做 Jain 公平性指标。
- 不做「为高优先级 waiting 主动抢占 running prefill/decode、释放 seq slot 或 KV」的 v1 行为（列为 deferred）；因此容量被占满时高优先级仍可能等待，不声称已消除该反转。
- 不为 decode 预留 token budget：running-prefill 进度保证只在 decode pass 之后仍至少剩 2 个 prefill token 的 step 生效；decode 吃满 budget 的 step 不计入保证。post-decode 仅剩 1 token 时 waiting emergency 的 1-token 预留优先，running progress 不保证（显式 deferred 边界）。
- waiting emergency 的 1-token 当步准入保证以 chunked prefill 开启为前提；chunked off 的原子 prefill 可能要求整个 prompt 一次放下，1-token 预留不足以保证当步准入（既有原子消融语义不变，显式边界）。
- 不做跨副本时钟同步、路由（D）或 KV 复用/驱逐策略（B）。
- 不解决 NanoServe 不支持工具调用的限制；benchmark workload 使用 chat-only 形状，工具调用只作为 metadata。
- 不在本仓复制引擎内部实现或引擎规格；引擎行为由 nanoserve 仓库的代码、测试和文档承载。

## Reference Implementation Research

- research_tier: full
- status: enabled
- reason: 本 change 走完整 grill、涉及跨仓 metadata 协议、调度器策略重写、客户端 ContextVar/transport 与 benchmark 口径，命中 AGENTS.md 的 `full` 判据；按 full 档记录 research questions/findings/design impact。当前工作区没有 `.dev/reference-repos.txt`，本地参考仓库不可用，findings 以本仓/nanoserve 源码核对与公开工程实践为依据。
- research questions:
  1. 生产 LLM serving 的优先级调度通常只作用于请求级，还是能利用应用层 DAG 结构？
  2. 在不知道任务时长的前提下，DAG 调度用什么结构量替代 critical path / slack？
  3. 只对等待队列排序为什么会失效，工程上如何避免 prefill 层的优先级反转？
  4. EDF + aging 在持续紧 deadline 流量下为什么仍会饥饿，工程上如何兜底？

- findings:
  - **vLLM** 提供请求级 `priority` 与 priority scheduling policy，可作为「等待队列 + 运行中序列」请求级排序的工程参照；但它的优先级不是 workflow 派生，也没有 aging/starvation guard，不能直接兑现「无 starvation」的验收。C 借鉴其请求级字段形态，排序与公平机制自行定义。
  - **Sarathi-Serve / chunked prefill** 把 prefill 切成 token-budget 块以保护 decode 的 ITL，这意味着每一步都在 running prefill 与 waiting prefill 之间分配 budget；只改 waiting 队列的 FIFO 选择无法让高优先级 prefill 抢先。本地代码的 pass 2/3 顺序与 `_make_room` 的 `reversed` victim 正是该失效模式（`nanoserve/scheduler.py:107-151,216-235`）。
  - **HEFT（Heterogeneous Earliest Finish Time）** 用 upward rank（到 sink 的最长路径，含计算/通信代价）给 DAG 任务排优先级。本 change 在无时长数据时取其 hop-count 退化形式：`downstream_hops` + `upstream_depth` + 是否位于关键路径，而不是伪造时长。
  - **Parrot（OSDI'24）** 用 semantic variable 表达 LLM 应用请求间依赖并做依赖感知调度，说明「把应用 DAG 信息带进 serving 层」有实际收益；Asterwynd 已有显式 Workflow DAG，可直接复用，不需要引入新 DSL。
  - **实时 OS 的 EDF + aging** 是防饥饿的标准组合，但纯 EDF tiebreak 会让持续紧 deadline 流量压过已 aging 的无 deadline 请求；需要独立的 starvation guard/emergency 桶或保留容量，而不是只把等待时间折进一个被封顶的 priority。C 采用前者。
  - 本地核对的关键约束：NanoServe 请求模型 `extra="ignore"`、A 的 `emit_metadata_headers` 门控、`OpenAILLM` 无 per-request header 通道、两套时钟（monotonic vs wall clock）、`observe_queue_wait` 无调用点、`Sequence.admitted` 会被 preemption 重置、`_make_room` 固定 victim 顺序。这些直接决定了单一门控、server 接收锚定、`admitted_at`/`wait_started_at` 分离与活状态候选校验的设计。

- design impact: 选择 **priority-class EDF + queue-wait aging + starvation emergency 桶**；使用 **hop-count 结构 proxy** 替代时长 critical path；服务端唯一 header 门控归 A，C 只填充 `RequestMetadata`；v1 不做主动抢占并显式披露容量饱和边界；所有跨仓字段用双侧 conformance test 锁定。

## Impact Analysis

- **asterwynd 代码**：`agent/subagent/serving.py`（新增纯函数：结构优先级/slack proxy/TTL 换算）、`agent/subagent/context.py`（新增 serving ContextVar）、`agent/subagent/scheduler.py`（`_launch_run` 设置 serving 上下文、workflow start 时钟）、`agent/config.py`（`subagents.workflow.serving.*` 解析与校验）、`agent/openai_llm.py` / `agent/llm.py`（仅配合 A 的 `RequestMetadata` 读取/透传；C 不新增 header 路径）。
- **asterwynd 测试**：纯函数图例（钻石图、不等长分支、route 子图根/环）、配置默认/非法值、ContextVar 并发隔离、A 门控真值表（A off/C on、A on/C off、both on、both off）、无 workflow 时 C 不填充、fake transport 断言 per-request metadata。
- **nanoserve 代码**（独立仓库/分支）：`nanoserve/config.py`、`sequence.py`、`scheduler.py`、`engine.py`、`async_engine.py`、`server.py`、`metrics.py`；新增测试与 benchmark 脚本；README / `docs/架构与实现.md` / `docs/基准测试报告.md`。
- **nanoserve 测试**：FCFS 快照回归、优先级/EDF/aging/starvation guard、running-prefill progress guard、deadline TTL/server 接收锚定/过期不拒、抢占同一步排除、chunked on/off 不变式分开、decode-first、priority-aware victim、server header 容错解析、指标分母、非流式 429 与流式 in-band queue_full。
- **文档**：本 change 的 OpenSpec artifacts；`docs/agentic-serving.md`（A 主文档的 C 小节）、`docs/architecture.md`（workflow serving metadata 入口）、`docs/benchmark-plan.md`（C 的 workload/指标口径）、`docs/interview-script/agentic-serving.md`（C 的 bullet，若 A 已建）、`docs/openspec-change-backlog.md`。
- **受保护路径**：当前 `docs/openspec-change-backlog.md`（`backlog_updated` 事件）；归档收尾需同步 `openspec/specs/{subagents,multi-agent-collaboration,configuration}/spec.md` 并追加 `current_spec_synced` 事件，移除 backlog 条目并追加 `backlog_updated` 事件。
- **不改**：默认 FCFS 行为；`deadline_s` / `critical_path_s` 语义；A 的 trace schema / `emit_metadata_headers` 门控；B 的 prefix cache/pin；D 的 router；Web UI；工具协议；现有 benchmark 任务集。
- **配置兼容**：新增字段全部可选、默认关闭；旧 YAML 不需要迁移，未知/禁用路径不改变现有行为。
- **风险面**：跨仓契约/门控漂移（依赖 A）、两套时钟、EDF 抵消 aging、被抢占序列同一步重复调度、`extra_body`/动态 header 陷阱、流式 queue-full 统计失真、4 vCPU 小样本分位数噪声。对应缓解见 design 的 Risks。

## 验收标准

- NanoServe：FCFS 默认路径回归逐位不变；`priority_deadline` 下优先级顺序、同 priority EDF、queue-wait aging（非 residency）、starvation guard（持续 max-priority + deadline 流下低优先级无 deadline 请求有界准入）、running-prefill progress guard（连续高优先级 waiting 下低优先级 running prefill 在 `N+R` 步内有进度、tier-1 预算受 ratio 上限约束且 waiting emergency 在持续 tier-1 进度下、chunked on 且 post-decode budget>=1 时当步仍被准入；decode 吃满 budget、post-decode budget==1 的 running progress 与 chunked off 原子 prefill 边界不保证）、deadline 过期不拒绝、decode-first、chunked on/off 不变式分开、priority-aware victim、被抢占序列本步不重复调度、server header 容错 + 接收时刻锚定 TTL 全链路测试通过。
- Asterwynd：钻石图与不等长分支的结构优先级断言通过；route 子图根/环不发散；配置默认关闭；A 门控真值表四种组合符合预期；并发子 agent 的 metadata 不串味；无 workflow / C 禁用时 C 不填充派生字段（A 门控行为遵守 A 契约）。
- Benchmark：同一 workload 下 FIFO vs `priority_deadline` 的相对对比可复现（固定 seed、3 次重复取中位、CPU-only 标注）；流式 queue_full 与非流式 429 分别统计；若 A 未就绪，交付 fake client → NanoServe 的小规模机制对比并标注边界。
- 文档：canonical header、单一门控、TTL/1 ms 近似、TTFT deadline、容量饱和边界、must-ship/deferred、SLO 分母写清楚；OpenSpec strict validate 与瘦 checker 通过。
