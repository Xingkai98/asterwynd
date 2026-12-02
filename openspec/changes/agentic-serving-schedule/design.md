# Design: workflow-aware 优先级与 deadline 调度

## Context

### 已核实事实（设计地基）

1. **NanoServe 是 FCFS + decode-first + chunked prefill**：等待队列 `deque`，pass 3 只取 `waiting[0]`；`SchedulerConfig` 只有四个字段；pass 1 decode、pass 2 running prefill、pass 3 waiting 准入；`_make_room` 固定从 `reversed(self.running)` 选 victim（`nanoserve/scheduler.py:42,76-151,216-235`；`nanoserve/config.py:15-33`）。
2. **现有 pass 2 的已知缺陷（本 change 必须一并兜住）**：pass 2 迭代 `list(self.running)` 快照；`_make_room` 抢占的 victim 会被移出 `running` 并 `appendleft` 回 waiting，但它仍留在快照里，也没有 `scheduled_ids` 标记，可能在本步被再次调度（`nanoserve/scheduler.py:107-135,216-245`）。priority-aware victim 会提高该路径的触发概率，因此统一候选集必须基于活状态并显式排除本步被抢占的序列。
3. **时钟口径**：`Sequence.arrival_time` / `first_token_time` / `finish_time` 全部是 `time.monotonic()`（`nanoserve/sequence.py:64,126-164`）。Asterwynd 的 workflow 预算/`best_effort` deadline 用 `time.time()`（`agent/subagent/scheduler.py:2375`；`agent/subagent/budget.py:59`）。两套时钟不能直接比较。
4. **metadata 通道由 A 拥有**：`OpenAILLM` payload 只有 `model` / `messages` / `tools`；`BaseLLM._get_client` 把 headers 缓存在 `httpx.AsyncClient` 上，首次创建后不会逐请求刷新（`agent/openai_llm.py:43-49,175-182`；`agent/llm.py:156-181`）。A 的 `serving.emit_metadata_headers` 是**唯一传输门控**，默认 false；A 的 `RequestMetadata` 负责 header 构造与 per-request 透传，C 不新增第二条 header 路径。
5. **NanoServe 请求模型 `extra="ignore"`**，`add_request` 无 metadata 参数（`nanoserve/server.py:51-52,74-75`；`nanoserve/engine.py:92-122`）。metadata 只能走 A 的 header 通道。
6. **workflow 身份 ContextVar 已存在**：`current_workflow_id` / `current_node_id` / `current_graph_distance` 在 `_launch_run` 的入队包裹点 set，`_enqueue_run` 用 `copy_context()` 捕获（`agent/subagent/context.py:31-53`；`agent/subagent/scheduler.py:2249-2251`；`agent/subagent/manager.py:894`）。
7. **asterwynd 没有在线 critical path/slack**：`critical_path_s` 是墙钟总耗时；`WorkflowNode.deadline_s` 只对 `aggregate` 合法且语义是 best_effort「到点取消臂」（`agent/subagent/scheduler.py:3114`；`agent/subagent/workflow.py:159,572,609-616`；`agent/subagent/aggregation.py:455-483`）。
8. **队列等待不可测且 `admitted` 会被重置**：`observe_queue_wait` 无调用点，`LatencyTracker` 无 priority 维度；`reset_for_recompute()` 会把 `Sequence.admitted` 置回 False（`nanoserve/metrics.py:27-35,50-51`；`nanoserve/sequence.py:78,145-154`）。
9. **A 的契约（`/root/agentic-serving-plan.md` §1.5 与 A 的 design D5）**：canonical `x-asterwynd-*` header；`priority` 为十进制整数（可负，越大越紧急，默认 0）；`deadline-ms` 为非负十进制整数（缺省/0 = 无 deadline）；缺失/非法 header 按缺省值并记录诊断，不得 500。B/C/D 不得另立 `x-nanoserve-*` 主契约。

## Goals / Non-Goals

### Goals

- Asterwynd 从 workflow DAG 结构推导节点请求的 priority 与可选 deadline，并通过 **A 的 `RequestMetadata`/header 通道**发送（C 只填充字段，不新建传输路径）。
- NanoServe 在 `scheduling_policy=priority_deadline` 时按 priority、deadline、queue-wait aging 与 starvation guard 排序等待准入与 prefill 候选；**在存在可用 seq slot/KV 时**高优先级等待优先，且低优先级等待有有界准入。
- deadline 使用相对 TTL + server 接收时刻锚定的 monotonic 换算，过期不拒绝；指标能回答按 priority 的排队延迟、TTFT SLO 达成率、goodput 与公平性。
- 默认 FCFS 与今天逐位一致；所有新行为 config-gated。
- 交付可复现的小规模相对对比与明确边界。

### Non-Goals

- 不做 GPU/分布式调度，不做生产 SLO 声明。
- 不做基于历史时长的 critical path、slack 预测或在线学习；不把 trace 时长反馈进调度。
- 不复用 `deadline_s` / `critical_path_s`；不改变 agent 语义。
- 不做拒绝式 admission control、低优先级 429、配额。
- v1 不做「为高优先级 waiting 主动抢占 running prefill/decode、释放 seq slot 或 KV」。因此**容量被低优先级 running 占满时，高优先级仍可能等待**；本 change 只保证「有可用容量时按优先级排序」「等待准入有 starvation guard 上界」与「已准入 running prefill 在 decode 后仍有 prefill budget 时每 N 步至少一个 chunk」。
- 不做 B 的 KV pin/prefix cache 和 D 的 router；不复制引擎内部规格到 asterwynd。
- 不改造 NanoServe 的 chat-only 限制；workload 只用纯文本消息。

## Contract with A（canonical `x-asterwynd-*` headers）

| Header | 类型 | 语义 | 缺省 |
|---|---|---|---|
| `x-asterwynd-priority` | int（可负） | 越大越紧急；引擎保留原值，`max_priority` 只封顶 aging，不钳 base | 0 |
| `x-asterwynd-deadline-ms` | 非负 int | 相对发送时刻的 TTL 毫秒；**TTFT deadline**；缺省/0 = 无 deadline | 无 |
| `x-asterwynd-workflow-id` | string | workflow 归因；不参与排序 | 无 |
| `x-asterwynd-node-id` | string | node 归因；不参与排序 | 无 |
| `x-request-id` | string | 请求关联 id（沿用现有 middleware） | 生成 |

规则：

- **唯一传输门控是 A 的 `serving.emit_metadata_headers`（默认 false）**。C 的 `subagents.workflow.serving.enabled`（默认 false）只控制「是否把 workflow 派生字段填入 A 的 `RequestMetadata`」，**不控制 header 传输**，也 SHALL NOT 在 `OpenAILLM` 里直接加 header。
- 真值表：

  | A `emit_metadata_headers` | C `serving.enabled` | 结果 |
  |---|---|---|
  | false | false | 无任何 `x-asterwynd-*` header（A 默认关闭） |
  | false | true | 无 header；C 可计算但不填入传输，测试不得要求 header |
  | true | false | A 可发送其基础 metadata（session/prefix/priority 默认 0 等）；C SHALL NOT 添加 workflow 派生字段 |
  | true | true | A 发送 metadata，其中 workflow/node/priority/deadline 来自 C 的派生值 |

- 只对 OpenAI-compatible provider 生效；其他 provider 行为不变。
- metadata 必须 per-request：C 写入 run-scoped ContextVar，A 的 provider 在当次请求读取并 reset（A D5.2）；不允许存在共享 LLM 对象字段上。
- header 缺失/非法：A 的 `from_headers()` 语义是「缺失→默认，非法→按缺省值并记录诊断，不得 500」。C 的 NanoServe 侧对齐：**metadata header 的缺失/格式非法不导致 4xx/5xx**；非法值按缺省值处理并记录诊断。实现上 server SHALL 读取原始 string header 后自行解析，SHALL NOT 用 FastAPI 的强类型 `Header(int)`（非法值会在进入 handler 前变成 422）。`priority` 为负是合法输入（保留，不钳）；`deadline-ms` 为负是违反 A 非负契约的非法值 → 按「无 deadline」处理并记录诊断（C 的显式解释，双侧 conformance 锁定）。
- 不实现 body `extra_body` 别名。两侧各保留常量与 conformance test；A 落地后以 A 的 `RequestMetadata` 为准对齐。

## Decisions

### D1 — `priority_deadline` 策略：priority-class EDF + queue-wait aging + starvation guard

- `SchedulerConfig` 新增：
  - `scheduling_policy: Literal["fcfs","priority_deadline"] = "fcfs"`
  - `aging_interval_s: float = 1.0`（>0）
  - `max_priority: int = 9`（**0–9**，仅作为 aging 上限；base priority 可负/可大于它）
  - `starvation_bound_s: float | None = None`（None 时取 `aging_interval_s * max(1, max_priority)`；显式值必须 >0）
  - `prefill_progress_interval_steps: int = 4`（>=1；仅 `priority_deadline` 生效的 running-prefill 进度保证间隔）
  - `progress_guard_budget_ratio: float = 0.5`（`0 < ratio <= 1`；存在 waiting emergency 时 tier-1 progress 最多占用 post-decode prefill budget 的比例）
- `Sequence` 新增：`priority: int = 0`、`deadline_ttl_ms: int | None = None`、`deadline_at: float | None = None`（monotonic 绝对）、`deadline_expired_reported: bool = False`、`admitted_at: float | None = None`（**首次**准入，永不清）、`wait_started_at: float | None = None`（当前 WAITING 区间起点）、`received_at: float | None = None`（server 接收 monotonic）、`last_prefill_step: int | None = None`（最近一次被调度 prefill chunk 的 scheduler step）。
- **queue-wait aging（不是 residency）**：
  - 序列进入 WAITING（初始 add / 被抢占 requeue）时置 `wait_started_at = now`；首次准入时清空。
  - `waited_s(seq, now) = now - wait_started_at` 当且仅当 `seq.status == WAITING`；running 序列不参与 aging。
  - `age_bonus = floor(waited_s / aging_interval_s)`
  - `effective_priority = max(priority, min(priority + age_bonus, max_priority))`。负 priority 保留；base > `max_priority` 时保持 base，不被降级。
  - 被抢占后重新排队会重置 `wait_started_at`，不会把此前运行时间算成排队时间。
- **deadline 提升**：若 `deadline_at is not None and now >= deadline_at`，`effective_priority = max(effective_priority, max_priority)`；只有序列处于 WAITING 且首次观察时置 `deadline_expired_reported` 并计数 `deadline_expired_total`。running prefill 的 deadline 过期只影响排序/victim，不计入 queue-expired。
- **starvation guard（公平兜底）**：`emergency = (seq.status == WAITING and waited_s >= starvation_bound_s)`。排序键：
  - emergency 请求：`(0, -waited_s, -effective_priority, deadline_at or +inf, arrival_time, seq_id)`
  - 非 emergency：`(1, 0, -effective_priority, deadline_at or +inf, arrival_time, seq_id)`
  - 即 emergency 桶**先于** priority 与 EDF，按已等待时间降序；持续 max-priority + 紧 deadline 的流量不能把已等待超过 bound 的低优先级无 deadline 请求永久压在后面。`fcfs` 不启用该逻辑。
  - 备选方案是预留 seq slot/KV 配额；它更直接但会牺牲小样本吞吐、且与容量饱和边界交织，v1 选择 emergency 桶作为 fair fallback，配额列为 deferred。
- 有界性声明：
  - **等待准入**：在存在至少一个可用 seq slot、KV 足够且该 step 的 post-decode prefill budget ≥1 时，任何 WAITING 请求在 `starvation_bound_s` 内会被选中准入；容量被占满或 decode 吃满 budget 时不做抢占，见 D3/D4 的边界。
  - **running prefill 进度**：在 decode pass 之后仍有 **至少 2 个 prefill token** 时，tier-1 每个 step 至少调度一个 progress-emergency chunk；单个 running prefill 在 `prefill_progress_interval_steps + R` 个调度 step 内至少获得一个 chunk（R = 同时 running 的 prefill 数）；tier-1 总 token 受 `progress_guard_budget_ratio` 与「给 waiting emergency 至少留 1 token」双重约束。decode 吃满 budget 的 step 不计入保证；post-decode 仅剩 1 token 时 waiting emergency 优先，running progress 不保证（显式边界，见 D3/D10）。
- `Scheduler.schedule(now: float | None = None)` 允许注入 `now`（默认 `time.monotonic()`），引擎在每次 step 取一次；有效优先级/排序 key 为纯函数，测试全部注入固定 `now`，不 sleep。
- `fcfs` 路径保留现有 pass 1/2/3 循环与 `waiting[0]` / `reversed(running)` 逻辑，不排序、不做 aging/emergency、不观测新指标；priority/deadline header 即使存在也不影响行为。

### D2 — 相对 deadline TTL、server 接收锚定与 monotonic 换算

- wire 语义：`x-asterwynd-deadline-ms` 是**发送时刻起的剩余 TTL**，不是绝对 epoch；避免跨机器时钟偏差。
- **锚点**：server middleware 在请求进入时（tokenization 之前）记录 `received_monotonic = time.monotonic()`，随请求传给 engine；引擎设 `deadline_at = received_monotonic + deadline_ttl_ms / 1000`。直接调用 engine（无 HTTP）时回退到 `Sequence.arrival_time`。HTTP 传输/鉴权/分词不再被错误地“加回” deadline。
- `deadline_at` 一旦按接收时刻锚定，分词等前置耗时自然消耗 TTL；客户端发送到 server 接收之间的网络时间仍不可见（residual，文档写明）。
- TTL 缺省或 0 = 无 deadline；负数是非法值 → 按无 deadline 处理并记录诊断，不拒绝请求。asterwynd 在 workflow deadline 已耗尽时发送 **1 ms**；这是**近似过期**：引擎会得到 1 ms 剩余，若在 1 ms 内被调度则不会立即判定过期。该近似行为在测试与文档中显式记录，不伪造 canonical 不存在的 expired 标志。
- 过期不拒绝：不返回 429/503，不丢弃；下一次 `schedule()` 即提升到最高有效优先级并继续执行。deadline 产品语义钉死为 **TTFT deadline**；e2e 另测，不复用同一个键。
- miss 判定：请求产生首 token 时比较 `first_token_time > deadline_at`；无首 token（abort/错误）不计入分母。`deadline_evaluated_total` 只统计带 deadline 且产生首 token 的请求。

### D3 — prefill 候选排序、活状态校验与 priority-aware victim

- pass 1 **保持 decode-first 且保持 running 列表顺序**：v1 不对 decode 重排，避免改变 ITL/公平性基线。
- pass 2/3 合并为统一 prefill 候选集（running prefills + waiting），排序分三档消费 token budget：
  1. **progress-emergency running prefill**：`current_step - last_prefill_step >= prefill_progress_interval_steps` 的已准入 running prefill，按距上次调度最久优先；
  2. **waiting emergency**（D1 的 starvation guard）；
  3. 其余候选按 D1 的 priority/EDF key。
  progress-emergency 排在 waiting emergency 之前，但 **tier-1 有硬预算上限**：存在 waiting emergency 时，tier-1 每 step 总 token ≤ `min(max(1, floor(post_decode_prefill_budget * progress_guard_budget_ratio)), post_decode_prefill_budget - 1)`，从而至少留 1 token 给 waiting emergency；每个 running sequence 每 step 最多一个 chunk。不存在 waiting emergency 时，tier-1 可用完 post-decode prefill budget。因此 tier-1 不会阻止 waiting emergency 在当步被准入。progress guard 只在 decode pass 之后仍有 prefill budget 时生效；decode 本身仍严格优先。
- 处理每个候选前必须做**活状态校验**：
  - running 候选：`seq in self.running`、`status == RUNNING`、未 finished、`id(seq) not in scheduled_ids`、**不在本步 `out.preempted` 中**；
  - waiting 候选：仍在 `self.waiting`、未 finished、未 abort。
- `_make_room` 抢占的 victim 由 `_preempt` 移出 `running` 并 `appendleft` 回 waiting；本步用 identity 集合记录被抢占序列，后续候选循环**显式跳过**它们。被抢占序列只能下一步再按排序参与，本步不得产生 `ScheduledSeq`、不得持有新 block、不得同时留在 running。
- `_make_room` 的 victim 选择：
  - `fcfs`：保持 `reversed(self.running)`。
  - `priority_deadline`：在未调度 running 序列中选最低有效优先级（running 无 aging，只有 base + deadline 提升）；同档取最新到达，再按 seq_id 降序。
  - victim 自身若在候选快照中，被排除于本步后续处理（见上）。
- budget 耗尽、`max_num_seqs` 满：停止准入；单个候选 KV 不足时在 priority 策略下跳过并尝试下一候选。**running prefill 的进度不再依赖 waiting aging/emergency**：post-decode prefill budget ≥ 2 时，tier-1 每 step 至少能分到 1 token；单个 running prefill 在 `prefill_progress_interval_steps + R` 个调度 step 内至少被调度一次（R = 同时 running 的 prefill 数）。`last_prefill_step` 在每次 prefill chunk（running 或新准入）被调度时更新，首次准入的 chunk 也计入（`None` 仅存在于尚未被调度过的序列，按最久未调度处理）。
- progress guard 的代价是被保证的 chunk 会先于高优先级 waiting 消费 budget，可能增加这些 waiting 的 TTFT；间隔与 ratio 可配置，报告需披露该 trade-off。**post-decode prefill budget 仅剩 1 token 时，waiting emergency 的 1-token 预留优先，tier-1 当步不获得 chunk，running progress 不保证**（显式边界，见 D10）。
- waiting emergency 的准入保证：存在 waiting emergency 且 post-decode prefill budget ≥ 1 时，tier-1 上限公式至少留下 1 token，因此 waiting emergency 在当步即可被准入（假设 chunked prefill 开启、seq slot/KV 可用），不受 tier-1 连续进度影响。chunked off 的原子 prefill 可能要求整个 prompt 一次放下，1-token 预留不足以保证当步准入（既有原子消融语义不变，显式边界）。fcfs 保持原 pass 2 先于 pass 3 的行为，不启用该 guard。
- chunked prefill 开启是主路径。**关闭 chunked 时保持原子 prefill 的既有消融语义**：单个原子 prompt 可以超过 per-step budget 一次（现有测试 `tests/test_scheduler.py:53-58` 锁定 `budget=32` 时 100-token prompt 产生 `num_batched_tokens=100`）；priority 重排不得改变原子 prompt 的既有顺序/超发上限。测试不变式必须分开写（见 D9）。
- **容量饱和边界**：由于 v1 不主动抢占 running prefill/decode，当 `max_num_seqs` 或 KV 被低优先级 running 占满时，高优先级 waiting 仍会等待；这是已知边界，不写成「已消除优先级反转」。

### D4 — Admission control 的 v1 边界

- v1 不新增拒绝式准入：不做低优先级 429，不做配额。`max_queue_size` 满时行为保持不变。
- queue-full 观测口径：非流式返回 HTTP 429；**流式请求在 SSE 开始后是 HTTP 200 + in-band error（`code` 为 429/`queue_full`）**。benchmark/replay 必须解析 SSE error 并单独分类，不能按 HTTP status 统计流式 429；报告分别列「非流式 429」与「流式 in-band queue_full」。
- 「admission control」在本 change 中定义为：排序准入、starvation guard、过期不拒、可观测（queue wait / deadline / goodput）。公平性由 aging + emergency + 分 priority 等待统计证明，不使用 Jain 指数。
- 抢占仍受既有 `not out.preempted` 防抖动守卫约束：本步抢占后不再准入新 waiting，最坏多等一步。
- starvation guard 只约束 **WAITING 准入**上界；被反复抢占或容量饱和时的完成时间不设上界（v1 不改 preemption policy），报告与文档如实写明。running prefill 的 token-budget 进度由 D3 的 progress guard 单独保证，不由 waiting starvation guard 承担。
- 容量边界测试：`max_num_seqs=1` 且低优先级 running 时高优先级 waiting 仍等待；KV 满同理。测试记录该行为并在 benchmark 报告中披露。

### D5 — Asterwynd 的 DAG critical-path / slack proxy

在 `ExecutionPlan` 的数据边上计算（route 控制边不计入；workflow 校验保证数据边无环，route 环只存在于控制边）：

- `upstream_depth(node)`：从**无数据入边的节点**到该节点的最长数据边跳数。基准统一为「无数据入边的节点」，因此 route 目标节点（只有控制入边、没有数据入边）会成为新数据子图的根，而不是按 declared entry 计算导致低估。可复用 `_distances_from_leaf` 的固定点迭代思路（该 helper 的初始化正是无数据入边为 0）。
- `downstream_hops(node)`：从该节点到任一 terminal 的最长数据边跳数（反向固定点迭代）。
- `through_len(node) = upstream_depth + downstream_hops`；`critical_len = max(through_len)`。
- `slack_proxy(node) = critical_len - through_len(node)`（0 = 位于某条关键路径上）。
- `structural_score = (critical_bonus if slack_proxy == 0 else 0) + min(upstream_depth, depth_cap)`。
- `priority = clamp(base_priority + structural_score, 0, 9)`（asterwynd 侧派生值；引擎不钳负数，见 D1）。

这是 **hop-count proxy，不是时长 critical path**：有 A 的 trace 后可离线对照，但 v1 不把实测时长反馈进在线调度。环图用「迭代次数 ≤ 节点数 + 1」的有界固定点，避免发散；route 控制边不参与。

图例（默认 `critical_bonus=3`, `depth_cap=6`）：

| 图 | 节点 | upstream | downstream | slack | priority |
|---|---|---|---|---|---|
| 钻石 `planner -> {A,B} -> collect` | planner | 0 | 2 | 0 | 3 |
| 同上 | A / B | 1 | 1 | 0 | 4（两者相同） |
| 同上 | collect | 2 | 0 | 0 | 5（高于 A/B） |
| 不等长 `planner -> A -> A1 -> collect`，`planner -> B -> collect` | B | 1 | 1 | 1 | 1（off critical path） |
| 同上 | A / A1 / collect / planner | — | — | 0 | 4 / 5 / 6 / 3 |
| route `entry -> A -> route -> B -> collect` | B | 0（无数据入边的新子图根） | 1 | — | 由新的 critical_len 重新计算 |

### D6 — Workflow serving deadline 与 metadata 传播（单一门控）

- 新增配置（默认关闭，**只控制派生/填充，不控制传输**）：
  - `subagents.workflow.serving.enabled: false`
  - `subagents.workflow.serving.workflow_deadline_s: null`（正数或 null）
  - `subagents.workflow.serving.base_priority: 0`（0–9）
  - `subagents.workflow.serving.critical_bonus: 3`（0–9）
  - `subagents.workflow.serving.depth_cap: 6`（0–9；`critical_bonus + depth_cap <= 9`）
- workflow `run()` 启动时记录 `workflow_start_monotonic = time.monotonic()`；若配置了 deadline，则 `workflow_deadline_at = start + workflow_deadline_s`。
- `_launch_run` 在既有身份 ContextVar 旁设置 `serving_priority` 与 `serving_deadline_at`（absolute monotonic），`finally` reset；`_enqueue_run` 的 `copy_context()` 保证延迟 run 仍看到正确值。
- 每次 LLM 请求发送时读取 ContextVar，填充 A 的 `RequestMetadata` 字段：
  - `priority` 已在派发时算好；
  - `deadline_ms = max(1, ceil((deadline_at - now_monotonic) * 1000))`；剩余 <= 0 发 1 ms（近似过期，见 D2）；
  - `workflow_id` / `node_id` 来自既有 ContextVar。
- **门控组合**：只有 `A.serving.emit_metadata_headers=true` **且** C `enabled=true` 且当前有 `workflow_id` 时，C 派生字段才会随 A 的 metadata 发射；A 门控关闭时 C 不绕过、不直接改 header。C 禁用时 A 仍可发送自己的基础 metadata，C 不得声称「零 header」。
- per-request headers 由 A 的 transport 负责（`client.post(..., headers=...)` / `client.stream(..., headers=...)` 合并，不能依赖 `httpx.AsyncClient` 创建时缓存的默认 headers）。C 的测试覆盖「同一 A client 连续两次不同 ContextVar → 两次不同 metadata」，不新增第二条 header 路径。
- 不复用 `WorkflowNode.deadline_s`；不修改 `critical_path_s`；不修改 `aggregate best_effort` 的取消语义。

### D7 — Config gating 与默认零漂移

- NanoServe：`scheduling_policy="fcfs"` 时保留原调度代码路径；server CLI 新增 `--scheduling-policy`、`--aging-interval-s`、`--max-priority`、`--starvation-bound-s`、`--prefill-progress-interval-steps`、`--progress-guard-budget-ratio`，默认值即旧行为。`max_priority` 校验为 `0 <= max_priority <= 9`；`prefill_progress_interval_steps >= 1`；`0 < progress_guard_budget_ratio <= 1`；base priority 不受此校验（负/大值合法）。headers 可被解析进 `Sequence`，但在 fcfs 下不参与排序/指标。
- Asterwynd：`serving.enabled=false`（默认）时不填充 workflow 派生字段、不改变 A 的请求；新配置缺省不改变任何现有 tests 的断言。A 的 `emit_metadata_headers` 独立默认 false。
- 双侧都新增「默认配置下行为与改动前逐位一致」的回归测试；`priority_deadline` 测试显式打开策略。

### D8 — Metrics

NanoServe Prometheus / `/stats`：

- `nanoserve_queue_wait_seconds{priority}` Histogram：**首次准入时观测一次**，值为 `admitted_at - (received_at or arrival_time)`；`admitted_at` 用 `if admitted_at is None` 守卫，`reset_for_recompute()` 不清除；被抢占重准入不重复观测。
- `nanoserve_deadline_evaluated_total` / `nanoserve_deadline_met_total` / `nanoserve_deadline_miss_total`：只统计带 deadline 且产生首 token 的请求；miss = evaluated - met。
- `nanoserve_deadline_expired_total`：**只在 WAITING 且首次观察**时计数；running prefill 的 deadline 过期只影响排序，不计入该指标。
- `nanoserve_queue_full_total`：非流式 429 与流式 in-band `queue_full` 都递增；benchmark 分别披露。
- `nanoserve_scheduling_policy_info{policy}` Gauge。
- `/stats` 增加 `scheduling` 段：policy、分 priority 的 queue-wait `count/p50/p99/max`、deadline 计数、`admitted_at` 可用性、starvation guard 生效次数。
- 现有 TTFT/ITL/E2E、prefix hit、preemption 指标不变；`on_finish` 不重复观测 queue wait。
- Benchmark 的 SLO 达成率/goodput 以**客户端** TTFT 为准（A 的 replay 口径），引擎指标只作诊断；报告显式写 `deadline_samples` 分母和无 deadline 请求被排除的规则，并单列流式 in-band queue_full。

### D9 — Test strategy

- **纯函数/确定性单测**：有效优先级、queue-wait aging、starvation guard、TTL→monotonic 换算、结构优先级图例；全部通过 `Scheduler.schedule(now=...)` 注入固定 now 或回填 `wait_started_at`/`arrival_time`，不 sleep。
- **FCFS 快照**：10 个混合长度请求的调度序列逐项相等；默认 preemption 计数/顺序不变。
- **调度器行为**：priority 顺序；同 priority EDF；负 priority 保留且排序更低；aging 使用 queue wait（运行 30s 后被抢占的序列不会立即压过新到高优先级）；starvation guard 在持续 max-priority + 紧 deadline 流下让低优先级无 deadline 请求在 bound 后被准入；deadline 过期提升且只计 WAITING；decode-first；priority-aware victim。
- **running-prefill 进度 + waiting emergency 组合**：一个低优先级、已准入且进入 progress-emergency 的 running prefill，面对每步到达的高优先级 waiting 长 prompt，并让一个请求越过 `starvation_bound_s` 成为 waiting emergency；断言同一步内 (a) waiting emergency 至少分到 1 token 并被准入，(b) tier-1 只消费 `min(max(1, floor(budget*ratio)), budget-1)` 且至少一个 running prefill 获得 chunk，(c) normal priority/EDF 候选不越过 waiting emergency，(d) budget/`max_num_seqs` 不变式不破。另用 post-decode budget=1 构造断言 waiting emergency 拿 1 token、tier-1 该步 0 token（显式边界）；decode 吃满 budget 的 step 不提供进度保证。
- **抢占同一步回归**：构造 KV 耗尽且 victim 位于候选列表中部/前部；断言被抢占序列本步不产生 `ScheduledSeq`、不持有新 block、不同时在 running，且只在下一步 waiting 中参与。
- **chunked 不变式分开**：chunked on ⇒ `num_batched_tokens <= budget`；chunked off ⇒ 单个原子 prompt 可超 budget 一次、`max_num_seqs` 不超、原子 prompt 的既有顺序/超发上限不变（引用 `tests/test_scheduler.py:53-58`）。
- **容量边界**：`max_num_seqs=1` / KV 满时高优先级 waiting 仍等待；记录并披露，不假装消除反转。
- **server/engine 集成**：两个 endpoint（streaming + non-streaming）携带 headers → `Sequence` 字段正确；缺失/0/非法值按缺省 + 诊断、不 4xx/5xx；`received_monotonic` 锚定 deadline（注入 50ms 接收延迟，deadline 必须早于 `arrival_time+TTL`）；`/metrics` 与 `/stats` 计数；非流式 429 与流式 HTTP 200 + in-band queue_full 分别断言。
- **asterwynd**：`ExecutionPlan` 图例、route 子图根、route 环有界、配置默认/非法值、ContextVar 并发隔离、A 门控真值表（A off/C on、A on/C off、both on、both off）、无 workflow 时 C 不填充、deadline TTL 随发送时刻递减、1 ms 近似行为。
- **跨仓 conformance**：两侧常量断言 header 名/默认值；A 落地后增加 `RequestMetadata` 对齐测试。跨仓端到端 fake 测试优先；真实 replay 依赖 A，未就绪则标 deferred。
- **benchmark**：A 的 replay workload 携带 priority/deadline/workflow/node；FIFO vs priority_deadline 各 3 次重复取中位；固定 seed、温度 0、tiny 模型、CPU-only；报告 JSON + Markdown + raw runs；流式 queue_full 解析测试。

### D10 — Prototype boundaries、must-ship vs deferred

Must-ship：

1. NanoServe canonical header 解析 → `Sequence` 字段；缺失/非法容错；两个 endpoint + async engine + `received_monotonic` 透传。
2. `scheduling_policy`、`aging_interval_s`、`max_priority`（0–9）、`starvation_bound_s` 配置；FCFS 零漂移。
3. queue-wait aging + priority-class EDF + starvation guard；等待准入 ordered。
4. 统一 prefill 候选排序（running prefill + waiting），**活状态校验 + 本步被抢占序列排除**；**running-prefill progress guard**（`prefill_progress_interval_steps` + `progress_guard_budget_ratio`，tier-1 上限为 waiting emergency 预留至少 1 token）；decode-first；chunked on/off 不变式分开。
5. priority-aware victim（仅改既有抢占的 victim 选择）。
6. relative TTL → server 接收时刻锚定的 monotonic deadline；过期不拒；TTFT miss 指标；1ms 近似边界。
7. `admitted_at` 只记首次 + 分 priority queue-wait + deadline 指标 + streaming queue_full 计数；`/stats` / `/metrics`。
8. asterwynd 结构优先级/slack proxy 纯函数 + 配置 + ContextVar + **填充 A 的 RequestMetadata** + 门控真值表/并发隔离测试。
9. 小规模 FIFO vs priority 对比（A replay 或 fake client fallback）+ 文档边界（含容量饱和时高优先级仍可能等待）。

Deferred（明确不写成已完成）：

1. 主动抢占 running prefill/decode、为高优先级 waiting 释放 seq slot 或 KV（`preempt_for_priority`）。
2. 时长预测 critical path / 学习型 slack / trace 在线反馈。
3. 拒绝式 admission control、低优先级 429、配额。
4. e2e deadline（与 TTFT deadline 分开的新字段）。
5. 跨副本时钟同步、router/多副本（D）。
6. 工具调用/exact payload replay（A 的 replay 是 chat-only）。
7. 生产调度器/GPU 结论；4 vCPU tiny 模型只做相对机制对比。
8. post-decode prefill budget == 1 时的 running-prefill 进度：waiting emergency 的 1-token 预留优先，tier-1 该步不获得 chunk；running progress 保证只在 post-decode budget ≥ 2 时成立（显式边界，不扩大 scope）。
9. chunked off（原子 prefill 消融）下的 waiting emergency 当步准入：1-token 预留不足以放下整个原子 prompt；保持既有原子消融语义，不保证当步准入（显式边界）。

### D11 — Rebase onto A 与分支/PR 策略

- 基线：本 worktree 当前在 `agentic-serving-schedule/2026-12-03`（基于 `master@ac3d4648`）。A 的 worktree 已有 `agentic-serving-bench/2026-12-03` 的 proposal/design/tasks/specs（`x-asterwynd-*` 契约与 `serving.emit_metadata_headers` 门控），但尚无实现。
- 实现前必须：
  1. `git fetch` A 分支；若 A 已推送，`git rebase agentic-serving-bench/2026-12-03`，解决 `agent/openai_llm.py` / `agent/llm.py` / `agent/config.py` 冲突时以 A 的 transport/`RequestMetadata` 为准，C 只写 ContextVar 并填充字段。
  2. 跑双侧 conformance test 与 FCFS 快照；A 未就绪则把 C 的 PR 标 draft，跨仓 E2E 标 deferred，但引擎内核与纯函数测试仍必须通过。
- PR base：先指向 `agentic-serving-bench/2026-12-03`（stacked）；A 合入后 rebase 到 `master` 并把 base 改为 `master`。
- 引擎分支：`Xingkai98/nanoserve` 的 `agentic-serving-engine/2026-12-03`；B/C/D 共用该分支时，C 的提交按 metadata → scheduler → deadline/metrics 分层。
- 不修改 A 的 `openspec/changes/agentic-serving-bench/**`；A 的 trace schema 与 replay 口径是只读依赖。

## Risks

- **R1｜A 契约/门控漂移（阻塞级）**：C 的 `enabled` 与 A 的 `emit_metadata_headers` 若各走一套，规格在 A 默认关闭下不成立。缓解：唯一传输门控 = A；C 只填充 `RequestMetadata`；真值表测试 + rebase + conformance。
- **R2｜只排序等待队列会优先级反转**：pass 2 running prefill 与 `_make_room` victim 会让高优先级请求仍被阻塞/先牺牲。缓解：统一 prefill 候选排序 + priority-aware victim；但容量饱和时不主动抢占（D3/D4 边界）。
- **R3｜EDF 抵消 aging**：持续 max-priority + deadline 流量可让无 deadline 低优先级永远排后。缓解：starvation guard emergency 桶先于 priority/EDF，确定性测试覆盖。
- **R4｜本步被抢占序列重复调度**：候选快照 + victim 移除 + waiting 回插会造成 KV 记账错乱。缓解：活状态校验 + `out.preempted` identity 排除 + 回归测试。
- **R5｜两套时钟静默排错**：绝对 epoch 与 monotonic 直接比较不会报错，只会排错。缓解：wire 只传相对 TTL，server 接收时刻锚定；asterwynd 用 monotonic workflow start。
- **R6｜`extra_body`/动态 header 陷阱**：body 被 `extra="ignore"` 吞；httpx client 默认 headers 被缓存。缓解：只用 A 的 per-request metadata 通道；C 不直接改 client headers。
- **R7｜指标不可测/分母漂移**：queue wait 无调用点、`admitted` 会重置、deadline 可能被解释成 e2e。缓解：`admitted_at` 只记首次、`wait_started_at` 单独、TTFT deadline 钉死、`deadline_samples` 分母显式。
- **R8｜流式 queue-full 统计失真**：HTTP 200 + in-band error。缓解：解析 SSE error 并单列；`nanoserve_queue_full_total` + benchmark 分类测试。
- **R9｜CPU 小样本噪声**：4 vCPU / tiny 模型 / 32 请求的 p99 接近最大值。缓解：3 次重复取中位、固定 seed、报告 n 与 raw runs、标注 p99 仅参考。
- **R10｜容量饱和时的高优先级等待**：v1 不抢占，slot/KV 被低优先级占满时反转仍在。缓解：Goal/验收/报告显式披露 + 边界测试；主动抢占列为 deferred。
- **R11｜「critical path」名不副实**：hop-count proxy 不是时长关键路径。缓解：文档统一叫 structural proxy / slack proxy，区分 `critical_path_s` 墙钟观测。
- **R12｜running prefill 与等待 emergency 互相饿死 token budget**：merging pass 2/3 后，(a) 连续高优先级 waiting 可饿死低优先级 running prefill；(b) tier-1 无上限又会饿死 waiting emergency。缓解：progress-emergency 先于 waiting emergency，但 tier-1 每步总 token 上限为 `min(max(1, floor(post_decode_budget*ratio)), post_decode_budget-1)`，保证等待 emergency 至少拿 1 token 并在当步准入；单个 running prefill 的进度界为 `prefill_progress_interval_steps + R` 步。代价是被保证的 chunk 可能推迟高优先级 waiting 的 TTFT，间隔/ratio 可配置并在报告披露；decode 吃满 budget 的 step 不在保证内；post-decode budget==1 时 waiting emergency 优先、running progress 不保证；chunked off 原子 prefill 不保证 waiting emergency 当步准入（均为显式 deferred 边界）。

## Impact Analysis

- **asterwynd 运行时**：新增 `agent/subagent/serving.py` 纯函数；`agent/subagent/context.py` 增 ContextVar；`agent/subagent/scheduler.py` 设置 serving 上下文与 workflow start 时钟；`agent/config.py` 增配置解析；`agent/openai_llm.py` / `agent/llm.py` 仅配合 A 的 `RequestMetadata` 读取/透传（C 不新增 header 路径）。C 默认关闭时不填充派生字段；A 门控关闭时无 header、无行为变化。
- **nanoserve 运行时**：`config.py`/`sequence.py`/`scheduler.py`/`engine.py`/`async_engine.py`/`server.py`/`metrics.py`；fcfs 默认路径保持旧循环；新策略全部 gated。
- **测试**：asterwynd 纯函数/配置/ContextVar/门控真值表/A metadata 集成；nanoserve 调度器/server/metrics；跨仓 conformance；benchmark smoke。无新增依赖。
- **文档**：`docs/agentic-serving.md`（C 小节，A 主文档）、`docs/architecture.md`、`docs/benchmark-plan.md`、`docs/interview-script/agentic-serving.md`（若 A 已建）、`docs/openspec-change-backlog.md`；nanoserve README/`docs/架构与实现.md`/`docs/基准测试报告.md`。
- **受保护路径**：
  - 当前：`docs/openspec-change-backlog.md`（`backlog_updated` 事件已覆盖）。
  - 归档收尾：`openspec/specs/{subagents,multi-agent-collaboration,configuration}/spec.md`（三份 delta 同步）需要 `current_spec_synced` 事件；`docs/openspec-change-backlog.md` 移除条目需要 `backlog_updated` 事件；归档目录由 witnessloop 校验。
- **不影响**：默认 FCFS 调度、`deadline_s`、`critical_path_s`、A 的 trace/replay schema、B 的 cache/pin、D 的 router、Web UI、工具协议、现有 benchmark 任务集。
- **待确认影响面**：无遗留 `unknown` / `TBD`；A 的 transport 具体 helper 名在 rebase 时以实际代码为准，但 canonical header 名、门控组合与语义已在本设计锁定。

## Reference Implementation Research

- research_tier: full
- 结论摘要：业界请求级优先级调度（vLLM）可作字段与策略参照，但不感知 workflow；chunked prefill 的工程经验说明必须同时排序 running/waiting prefill；HEFT 的 upward rank 与 Parrot 的依赖感知调度支持「用 DAG 结构做 hop-count proxy」；EDF + aging 是防饥饿的标准组合，但 EDF tiebreak 需要 starvation guard 兜底。完整 findings 与设计影响见 `proposal.md` 的 `## Reference Implementation Research`，本设计不重复展开。
- 本地参考仓库：`.dev/reference-repos.txt` 不存在，本轮无法做本地仓库对比；以 nanoserve/asterwynd 源码逐行核对和公开工程实践为依据。

## Pre-Implementation Review

- 本设计基于 `reviews/grill-design.md` 的 D1–D7 事实与 Q1–Q8 用户预授权结论；Q1 的 header 名（`x-nanoserve-*` → `x-asterwynd-*`）与默认值（priority 1 → 0）**均以 `/root/agentic-serving-plan.md` §1.5 与 A 的契约修正**。Q2 的「TTL=0 标 miss」与 canonical「0=无 deadline」冲突按「过期发送 1 ms（近似）」解决。
- 首轮 `reviews/grill-adversarial.md` 为 BLOCKED（F1–F18）；复验新增 F19（running prefill 被高优先级 waiting 饿死 token budget）与 F20（tier-1 无上限反而饿死 waiting emergency，F2 回归）。本版已逐条修复；下方 `## Adversarial Review Fixes` 给出 finding→fix 映射。修复后需独立复验至 PASS，方可作为写码许可。

## Adversarial Review Fixes

| Finding | 修复落点 |
|---|---|
| F1 blocker | A 的 `serving.emit_metadata_headers` 为唯一传输门控；C `enabled` 只控制派生字段填充；Contract/D6 真值表；subagents spec 场景改为 AND；tasks 2.5/2.6/5.5/5.7 门控测试 |
| F2 major | D1 starvation guard（emergency 桶先于 priority/EDF）+ `starvation_bound_s` + 确定性测试；D4 容量边界；tasks 3.2 |
| F3 major | D3 活状态校验 + 本步 `out.preempted` identity 排除；D9 抢占同一步回归测试；tasks 3.5/3.7 |
| F4 medium | D1 queue-wait aging（`wait_started_at`，仅 WAITING）；running 不 aging；reset on re-admission；D9 测试 |
| F5 medium | D2 server middleware `received_monotonic` 锚定；D9 50ms 延迟测试；tasks 2.3/4.1 |
| F6 medium | Goals/Non-Goals/D3/D4/D10 明确「有可用容量才排序优先；容量饱和仍等待」；tasks 3.8 slot/KV 满边界测试 |
| F7 medium | D1 `admitted_at` 只记首次、`reset_for_recompute` 不清；D8 只观测一次；D9 重准入测试 |
| F8 medium | D3/D9 拆分 chunked on/off 不变式；tasks 3.5 |
| F9 medium | Contract 对齐 A：负 priority 合法保留；非法/负 deadline 按缺省 + 诊断、不 4xx/5xx；tasks 2.1/2.5 |
| F10 medium | D4/D8/D9 streaming queue-full 分类 + `nanoserve_queue_full_total`；tasks 4.5/7.2 |
| F11 medium | Impact 列出 specs 受保护面；tasks 9.2/9.3 加 spec sync + `current_spec_synced` 事件 |
| F12 medium | proposal/design `research_tier: full` |
| F13 minor | D5/spec 统一 `upstream_depth` 基准为「无数据入边的节点」，route 目标为新子图根 |
| F14 minor | D1/D8 `deadline_expired_total` 只在 WAITING 计数 |
| F15 minor | D2 明确 1 ms 是近似过期，不伪造 expired 标志；D9 测试 |
| F16 minor | D11 更新 A 状态；Pre-Implementation Review 记录默认值 1→0 |
| F17 minor | D1 `Scheduler.schedule(now=...)` 注入点；D9 固定 now |
| F18 minor | D7 `max_priority` 校验 0–9，仅 aging 上限；base 不受钳 |
| F19 medium（复验新增） | D1/D3 新增 running-prefill progress guard（`prefill_progress_interval_steps` + `last_prefill_step` + progress-emergency 桶先于 waiting emergency），D9/D10/tasks 3.10 加确定性测试与 must-ship；明确 decode 吃满 budget 时不保证、chunk 会推迟高优先级 waiting 的 trade-off |
| F20 major（复验新增，F2 回归） | D1/D3 给 tier-1 加硬预算上限 `progress_guard_budget_ratio` 并至少给 waiting emergency 留 1 token；waiting emergency 当步即可准入；D9/tasks 3.10 加 tier-1 + waiting emergency + priority/EDF 组合确定性测试；R12/D10 精确写明 per-seq `N+R` 界、post-decode budget==1 与 chunked off 原子 prefill 的 deferred 边界 |

## Benchmark Evidence（2026-12-03）

引擎分支 `agentic-serving-engine/2026-12-03` 已交付 C 的调度 benchmark 与 review 修复（`6f869da`：F1 准入提交时序 + 3.7/3.8/3.10/2.1 回归；`914c9ec`：benchmark/文档；引擎全量 127 passed、ruff clean）：

- 脚本：nanoserve `scripts/bench_scheduling.py`；产物：`benchmarks/results/scheduling.json` / `scheduling.md`。
- workload：closed-loop 12 请求（每 3 个 1 个 `priority=9` + `deadline_ms=3000`），seed=400，repeats=3，threads=2，`max_num_seqs=4`，`max_num_batched_tokens=128`，`starvation_bound_s=2.0`。
- 结果（3 次重复中位）：高优先级 TTFT p50/p99 FCFS **1737.39/2598.92 ms** → priority_deadline **369.66/445.93 ms**；低优先级 **2081.73 → 1539.91 ms**；整体 1737.39/3082.08 → 1311.17/2443.27 ms；client deadline met **4/4 两臂**；starvation guard **0 vs 1**（一次重复）；preemptions/queue_full 均 0。
- 边界：CPU-only tiny 随机权重、loadavg 11.85、n=12（p99 接近最大值、高方差），只支持机制方向，不支持吞吐/公平性结论；容量饱和（slot/KV 被低优先级占满）未构造，v1 不主动抢占的边界不变。
- 链接：asterwynd `docs/benchmark-plan.md` §17 记录复现命令、数字与边界；`tasks.md` 7.x/8.x 引用同一证据。
