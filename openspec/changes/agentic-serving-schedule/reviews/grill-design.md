# Grill 设计追问：workflow-aware 调度（change agentic-serving-schedule，issue #343）

## Reviewer

- run id: `grill-agentic-serving-schedule-2026-12-03`
- 时间: 2026-12-03 01:52 CST
- 身份: 独立零记忆设计 grill subagent（未参与本 change 规划）
- 评审对象: `/root/agentic-serving-plan.md`、`/root/agentic-serving-issues/schedule.md`、asterwynd / NanoServe 现有实现与正式 spec
- 方法: 逐行读代码（行号已核）+ 对照正式 spec；未写实现代码、未跑真实 benchmark
- 结论摘要: **C 作为「原型 + 小规模数据」方向成立，但 plan 里至少四处承重假设与代码不符**：(1) NanoServe 今日是 FCFS 等待队列 + decode-first + chunked prefill，priority/deadline/aging/queue-wait 观测全都不存在；(2) asterwynd 没有可用的请求 metadata 传输通道，`OpenAILLM` 的 payload 只含 model/messages/tools，NanoServe 的 Pydantic 模型 `extra="ignore"` 会静默吞掉 `extra_body`；(3) 「DAG critical path」并不存在，`critical_path_s` 是墙钟耗时，`deadline_s` 只属于 aggregate best_effort 且语义是「到点取消臂」；(4) 只给等待队列加优先级**不能**兑现「TTFT-critical prefill 优先」，pass 2 的 running prefill 与 `_make_room` 的 victim 选择会造成优先级反转。C 必须在 design 中明确这些缺口，并把 A 的 metadata 接口冻结作为跨仓前置条件。

---

## Confirmed Decisions

- **决策**: D1｜NanoServe 现状是 FCFS，不存在 priority/deadline/aging；理由: 等待队列是 `collections.deque`，pass 3 只取 `waiting[0]`（FCFS），调度分三步——先 running decode、再 running prefill（chunked）、最后等待队列准入；`SchedulerConfig` 只有 `max_num_seqs` / `max_num_batched_tokens` / `max_model_len` / `enable_chunked_prefill` 四个字段。因此 C 的最小可测改动面 = `Sequence` 增加可选 priority/deadline 字段 + `SchedulerConfig` 增加策略/aging 配置 + 重写 pass 2/3 的候选排序；默认配置必须保持现行为；来源: `nanoserve/scheduler.py:42,76-78,107-135,137-151`; `nanoserve/config.py:15-33`; `nanoserve/sequence.py:47-78`。

- **决策**: D2｜请求 metadata 的端到端通道当前不存在，且 `extra_body` 会被静默丢弃；理由: asterwynd 的 `OpenAILLM.chat` / `_stream_chat_impl` 手工构造 payload，只放 `model` / `messages` / `tools`（流式再加 `stream` / `stream_options`），没有 metadata/header 透传；`BaseLLM._stream_events` 也不接受 per-request headers。NanoServe 两个请求模型都声明 `extra="ignore"`，`test_unknown_fields_tolerated` 明确验证未知字段被容忍，`engine.add_request` 签名同样没有 metadata 参数。结论：C 不能假设「请求里多带一个字段引擎就能看见」，必须由 A 冻结传输契约（推荐 header），并在 NanoServe 侧显式解析；来源: `asterwynd/agent/openai_llm.py:43-46,175-182`; `asterwynd/agent/llm.py:174-192`; `nanoserve/server.py:51-52,74-75`; `/root/code/tests/test_server.py:99-110`（NanoServe 测试位于 `/root/code/tests/`，不在 `nanoserve/` 包内）; `nanoserve/engine.py:92-122`。

- **决策**: D3｜asterwynd 没有在线「critical path / slack」计算；`critical_path_s` 是墙钟，不是 DAG 关键路径；理由: `_envelope` 里 `critical_path_s = finished_at - started_at`，只是一个 run 的总耗时；图结构侧只有 `_distances_from_leaf`（按数据边到 leaf 的层数，固定点迭代）和 `budget_for_distance`（leaf/shard/domain/root 四档 token 预算）。`WorkflowNode.deadline_s` 只对 `aggregate` 合法（字段归属表 + 解析器），且唯一消费点是 `best_effort` 聚合「到点取消仍在跑的臂」。所以 C 若「复用 node.deadline_s 给 subagent 请求打 deadline」会直接撞上解析校验，且语义从「取消臂」变成「调度紧迫度」——这是改变 agent 语义，违反非目标。必须新增**附加式**的 workflow 级 deadline 配置与纯函数优先级推导，不复用该字段；来源: `asterwynd/agent/subagent/scheduler.py:3114`; `asterwynd/agent/subagent/workflow.py:159,572,609-616`; `asterwynd/agent/subagent/scheduler.py:2371-2394`; `asterwynd/agent/subagent/aggregation.py:455-483`。

- **决策**: D4｜workflow/node 身份 contextvars 已存在且是 metadata 的天然挂载点；理由: `current_workflow_id` / `current_node_id` / `current_graph_distance` 在 `_launch_run` 里 set，`manager._enqueue_run` 用 `copy_context()` 在入队时捕获，执行期能正确读到。C 只需在同一 `_launch_run` 包裹点新增 `serving_priority` / `serving_deadline` contextvars（或扩展 context.py），由 A 的 LLM 传输层在 `chat/stream_chat` 发送时读取——这不需要改 `AgentLoop` 调用签名，也不改 node 执行语义；来源: `asterwynd/agent/subagent/context.py:31-34`; `asterwynd/agent/subagent/scheduler.py:2249-2251`; `asterwynd/agent/subagent/manager.py:894`; `asterwynd/agent/loop.py:1299-1307`。

- **决策**: D5｜两套时钟不可混用，deadline 必须是相对 TTL（或显式换算）；理由: NanoServe 的 `Sequence.arrival_time` / `first_token_time` / `finish_time` 全部是 `time.monotonic()`；asterwynd 的 workflow 预算与 `best_effort` deadline 用 `time.time()`（epoch）。若直接传绝对 epoch 毫秒并在引擎里与 monotonic 比较，排序会完全错误。C 的契约必须写明在引擎侧换算：`deadline_monotonic = seq.arrival_time + deadline_ttl_ms/1000`；来源: `nanoserve/sequence.py:64,126-164`; `asterwynd/agent/subagent/scheduler.py:2375`; `asterwynd/agent/subagent/budget.py:59`。

- **决策**: D6｜「按 priority 的排队延迟 / SLO 达成率」当前无法测量；理由: `LatencyTracker` 无 priority 维度；`observe_queue_wait` 定义了却没有任何调用点（全仓仅 metrics.py 自身命中）；`Sequence` 没有「首次被准入」时间戳，无法从已有字段反推排队延迟。C 必须新增 `admitted_at`（或等价的首次调度时间）与 priority 标签的队列等待/截止 miss 指标，否则验收里的指标会是空话；来源: `nanoserve/metrics.py:27-35,50-51,184-193`; `nanoserve/sequence.py:47-78`; `nanoserve/engine.py:342-359`。

- **决策**: D7｜只改等待队列优先级会产生优先级反转，并不能兑现「TTFT-critical prefill 优先」；理由: pass 1 固定先跑所有 running decode；pass 2 按 `self.running` 的列表顺序继续 running prefill；pass 3 只在 `not out.preempted` 且 `budget > 0` 时准入。一个早先被准入的低优先级长 prefill 每个 chunk 可以吃满 `max_num_batched_tokens`，高优先级请求只能等它跑完；`_make_room` 又固定从 `reversed(self.running)` 选 victim（最新入队者），高优先级后入队者反而先被抢占。C 的设计必须显式处理「running prefill 与 waiting 准入」的优先级竞争，否则测试只能证明「等待队列内部有序」，证明不了 TTFT 目标；来源: `nanoserve/scheduler.py:76-105,107-135,144-148,216-235,240-245`。

---

## Open Questions

- **Q1**: metadata 的传输格式、字段名与优先级方向

  **具体场景**：workflow `wf_ab12` 的节点 `worker_b` 是高优先级（deadline 300ms），`OpenAILLM` 发出 `POST /v1/chat/completions`。今天 payload 只有 `{"model","messages","tools","stream":true,"stream_options":...}`；即使 A 在请求里塞 `extra_body={"priority":9}`，NanoServe 的 `CompletionRequest/ChatRequest` 因 `extra="ignore"` 直接丢弃，请求以默认 FCFS 进入 `waiting`，benchmark 得到「priority 无效果」的假阴性。

  **推荐答案**：A 冻结**HTTP header** 为唯一权威通道：`x-nanoserve-priority`（整数，**数值越大越紧急**，默认 1，范围 0–9）、`x-nanoserve-deadline-ms`（可选，相对 TTL 毫秒）、`x-nanoserve-workflow-id`、`x-nanoserve-node-id`；NanoServe 的 `/v1/{completions,chat/completions}` 用 FastAPI `Header(...)` 显式解析后传入 `engine.add_request`。理由：Pydantic `extra="ignore"` 使 body 方案必须同时改 schema 且易被中间网关/客户端丢掉；header 对以后 D（gateway/router）透传最自然。同时保留 body 顶层同名字段作为兼容别名（header 优先）是可选项，**v1 不做**。测试：fake OpenAILLM 断言发出的 header；server 测试带 header 的请求得到对应 `Sequence.priority/deadline_ttl_ms`；无 header 时默认值不改变现有排序。

- **Q2**: deadline 是绝对还是相对、时钟口径、已过期怎么办

  **具体场景**：workflow 在 `T0` 启动，workflow deadline 为 `T0+10s`。子 agent 在 `T0+8.5s` 发出请求，若传绝对 epoch 时间戳而 NanoServe 用 monotonic 比较，判断必然错乱；若路由/多副本机器间有 200ms 时钟偏差，绝对时间也会漂移。若请求到引擎时 deadline 已过（`deadline_ttl_ms<=0` 或排队期间耗尽），拒绝会直接把 workflow 节点打成 failed（改变 agent 语义），执行又会被 SLO 计为 miss。

  **推荐答案**：`deadline_ms` 定义为**发送时刻起的相对 TTL**（剩余毫秒），引擎按决策 D5 换算成 monotonic 绝对 deadline；**过期请求不拒绝、不 429、不静默丢弃**：把有效优先级钳到最高档、`deadline_missed=true` 继续执行，并计入 `deadline_expired_total` 指标。deadline 的产品语义先钉死为 **TTFT deadline**（首 token 在 deadline 前产出），e2e 完成时间另测；以后若要 e2e deadline 再加字段，不复用同一个键。测试：TTL=0 的请求仍完成且被标记 miss；TTL 在大 prefill 排队中被耗尽时下一轮即按最高有效优先级被调度。

- **Q3**: 如何从 workflow DAG 计算 critical path / slack 而不改 agent 语义

  **具体场景**：钻石图 `planner -> {A, B} -> collect`，`A` 与 `B` 并行，`collect` 需要两者。没有历史耗时数据时，无法知道 A 或 B 谁在时间关键路径上；若把 `node.max_time_s`（per-run 预算，默认 None）当预估时长，绝大多数节点没有值；若复用 `node.deadline_s`，`workflow.py` 的字段归属校验会拒绝非 aggregate 节点。

  **推荐答案**：v1 **只用图结构**，不做时间预测：在 `ExecutionPlan` 上计算 `remaining_hops(node)` = 从该节点沿数据边到任一 terminal 的最长跳数（复用 `_distances_from_leaf` 的固定点迭代思路，反向即可；route 控制边不计入数据路径），并统计前沿宽度。请求优先级 = 基础档 + `remaining_hops` 主导（越接近根/下游链越长越紧急）；deadline 仅在配置了 **workflow 级** `subagents.workflow.serving.workflow_deadline_s`（新增、默认 None）时启用，每个请求的 TTL = `max(0, workflow_start + deadline_s - now)`，同一节点的每次 LLM 调用共用同一 TTL 重新计算。明确写进 design 的边界：这不是基于时长的 critical path，而是 hop-count proxy；有了 A 的 trace 后可用离线 replay 的实测时长做对照，但**不把 trace 时长反馈进在线调度**（否则会变成另一个 change）。测试：对钻石图断言 A/B 的 priority 相同、collect 更高；带 route 环的图不因回路发散；无 deadline 配置时只发 priority、不发 deadline。

- **Q4**: aging 防饥饿的具体机制与可证明的测试

  **具体场景**：`max_num_batched_tokens=128`，低优先级 200-token prefill 在 `t=0` 到达；此后每 10ms 到一个高优先级短请求，持续 2s。若只按 priority 排序，低优先级请求永远排在高优先级之后，等待时间无上界，验收要求的「aging 防饥饿」不成立。

  **推荐答案**：用**有效优先级 = base_priority + floor(wait_s / aging_interval_s)**（`aging_interval_s` 默认 1.0，上限封顶到最高档），每次 `schedule()` 对**整个 waiting 队列**线性扫描选 key 最小者（`(effective_priority, arrival_time, seq_id)` 稳定序），不再只 `waiting[0]`；被抢占后 `appendleft` 的序列也走同一套 key，不能靠队头插回绕过 aging。默认 `aging_interval_s` 生效但只在 `policy=priority_deadline` 时启用。测试：直接用 `Sequence.arrival_time` 回填模拟等待时长、不真实 sleep；构造「低优先级先到 + 每步注入高优先级」的确定性序列，断言低优先级在 `ceil((max_priority - base_priority) * aging_interval / step_time)` 个调度步内被准入；再加一条默认 FCFS 回归测试断言排序逐位不变。公平性指标 = 按 priority 分桶的 queue_wait p50/p99 + 最大等待，而不是 Jain 指数（后者对 3–5 个请求样本不可解释）。

- **Q5**: 与 continuous batching / chunked prefill / preemption 的相互作用

  **具体场景**：低优先级 512-token prefill 已在 running；下一步高优先级 16-token prefill 到达。pass 1 无 decode；pass 2 先继续低优先级 prefill 的 chunk（`desired = min(remaining, budget, cap)`，可吃满 128/1024）；pass 3 因 `budget<=0 and out.scheduled` 直接 break，高优先级请求无法准入。再下一步若 KV 紧张，`_make_room` 可能为低优先级 decode 抢占**后入队的高优先级**序列（victim 取自 `reversed(self.running)`），造成优先级反转。若为了腾位抢占 running prefill，`reset_for_recompute()` 会清空 `num_computed_tokens` 并重算，preemption 次数上升。

  **推荐答案**：v1 把 prefilling 的候选统一排序——pass 1 仍保留 decode-first（ITL 不变）；pass 2/3 合并为「prefill 候选集」（running prefills + 可准入 waiting），按 Q4 的有效优先级排序后依次消费 budget；admission 仍受 `max_num_seqs` / KV / `pending` 约束。**默认不因优先级抢占 running prefill**（`preempt_for_priority=false`）：先做排序 + aging；只有配置开启且存在空闲 seq slot 不足时才允许抢占最低有效优先级的 running **prefill**（不抢 decode），并接受「抢后本步不再准入」的 `not out.preempted` 守卫（`_make_room` 的既有防抖动语义），即最坏多等一步。`_make_room` 的 victim 选择改为「最低有效优先级，同档取最新」，默认全同档时退化为现有 reversed 行为。测试：chunked on/off 各一组，断言 `num_batched_tokens<=budget`（chunked on）、`max_num_seqs` 不超、decode 仍先于任何 prefill、高优先级 waiting 在低优先级 running prefill 的下一个 chunk 前被准入、默认配置下 preemption 数与 FIFO 基线一致。**范围声明**：v1 不承诺「抢占 running prefill 之后 TTFT 仍不退化」，只测行为与计数。

- **Q6**: admission control / queue-full / 公平性各自的 v1 边界

  **具体场景**：`max_queue_size=256` 被一个 high-priority workflow 的并行子 agent 突发打满；此时低优先级请求到达。今天 `engine.add_request` 直接抛 `QueueFullError` → server 429，replay driver 若把 429 计为失败，FIFO vs priority 的对比会被拒绝率污染，而不是被排队延迟解释。

  **推荐答案**：v1 **不新增拒绝式准入**（不做 low-priority 429）；「admission control」在原型里定义为「排序 + 过期不拒 + 可观测」，queue-full 行为保持现状并在报告里单列 429 数。公平性用 Q4 的 aging + 分 priority 的等待统计证明，不做配额（配额会改变吞吐且难以在 4 vCPU 小样本上显著）。若用户坚持拒绝式准入，必须 config-gated 且默认 off，并把它作为 C 的 cut line；测试覆盖「默认 off 时 429 行为与今天完全一致」。deadline SLO 的分母必须显式报告：只统计**带 deadline 的请求**（`deadline_samples`），否则 10 个无 deadline + 2 个有 deadline 的批次会把达成率算成 91.7% 而不是 50%。

- **Q7**: config gating 与默认行为零漂移

  **具体场景**：现有 `tests/test_scheduler.py`、`test_engine.py` 与 benchmark 都按 FCFS 行为写了断言（例如 `test_max_num_seqs_caps_admission` 的顺序、chunked prefill 的 `[32,32,32,4]`）。若新增策略改变默认排序，全量回归会红，且 FIFO baseline 数据不可比。

  **推荐答案**：`SchedulerConfig` 增加 `scheduling_policy: Literal["fcfs","priority_deadline"] = "fcfs"`、`aging_interval_s`、`preempt_for_priority`、`max_priority` 等字段，全部有安全默认；server 增加 `--scheduling-policy` / `--aging-interval-s` 等 CLI。**没有 priority header 或 policy=fcfs 时，代码路径必须与今天逐位一致**：不排序、不观测新指标、不改变 preemption。新增一条「默认配置下 10 请求混合 prompt 长度，调度序列与改动前快照逐项相等」的回归测试；`priority_deadline` 的测试全部显式打开策略。asterwynd 侧同样 config-gated：`subagents.workflow.serving.enabled=false`（默认）时不 set 新 contextvars，请求不带 header。

- **Q8**: A 依赖未落地时 C 的切分与降级

  **具体场景**：A 的 worktree（`/root/code/worktrees/agentic-serving-bench`）当前仍停在 `ac3d4648`，没有 `openspec/changes/agentic-serving-bench` 目录，也没有任何 metadata 接口代码；而 C 的 PR base 按计划要指向 A 分支（stacked）。若 C 现在按「A 已定义 header 名」写死实现，A 稍后改字段名/改 body 方案，C 的跨仓契约测试会直接失效；若等 A，C 的 40 分钟原型窗口会被耗尽。

  **推荐答案**：把 C 切成**不依赖 A 的引擎内核**与**依赖 A 的端到端**两段：NanoServe 调度器/core 改动（Sequence 字段、排序、aging、preemption victim、metrics）只依赖本仓测试，可直接在 `agentic-serving-engine/2026-12-03` 分支实现；asterwynd 侧的结构化 priority 纯函数与 contextvars 也可独立测试。跨仓契约用一份常量 + 两侧各自的 conformance test（header 名、取值范围、TTL 语义），并作为 A/C 的共同验收项；端到端 workflow replay（A 的 replay driver + 真实 header）放在 A 落地后，若未就绪则 C 的 PR 标 draft，报告只给「fake client → NanoServe」的小规模数据并显式写边界。**若时间不足，C 的 cut line（按优先级）**：① 预测时长/真实 slack（只保留 hop-count proxy）；② 拒绝式 admission control；③ 抢占 running prefill；④ per-turn deadline 重算（同节点所有请求共用 TTL）；⑤ 跨副本时钟/路由。保留：等待队列 EDF+priority、aging 扫描、decode-first 与 chunked 共存、priority-aware victim、`admitted_at`/分 priority 指标、结构 priority 纯函数。

---

## User Confirmation

- **预授权**：用户预授权：按推荐答案收敛（2026-12-03，用户原话“按你推荐就行”）。以下每条 Q 的用户答复均按各 Q 的「推荐答案」执行，不再逐条停轮。
- **Q1**: 用户答复：按推荐答案——A 冻结 HTTP header `x-nanoserve-priority`（数值越大越紧急，默认 1）与 `x-nanoserve-deadline-ms`（相对 TTL），NanoServe 显式解析；body alias v1 不做；确认时间: 2026-12-03。
- **Q2**: 用户答复：按推荐答案——相对 TTL、引擎换算 monotonic；过期不拒绝，钳到最高有效优先级执行并记 `deadline_missed`；deadline 先定义为 TTFT deadline；确认时间: 2026-12-03。
- **Q3**: 用户答复：按推荐答案——v1 用 `remaining_hops` 结构 proxy 推导 priority，不做时长预测；deadline 仅由新增的 workflow 级配置驱动，复用节点 `deadline_s` 的方案否决；确认时间: 2026-12-03。
- **Q4**: 用户答复：按推荐答案——有效优先级随等待时长按 `aging_interval_s` 递增，全队列扫描选择；用回填 `arrival_time` 的确定性测试证明有界等待；确认时间: 2026-12-03。
- **Q5**: 用户答复：按推荐答案——decode-first 保留，running prefill 与 waiting 准入统一按有效优先级排序；默认不抢占 running prefill，开启时只抢最低优先级 prefill 并接受一步延迟；victim 选择优先级感知；确认时间: 2026-12-03。
- **Q6**: 用户答复：按推荐答案——v1 不新增拒绝式准入；公平性由 aging + 分 priority 等待统计证明；SLO 分母只算带 deadline 的请求；确认时间: 2026-12-03。
- **Q7**: 用户答复：按推荐答案——新策略由 `SchedulerConfig.scheduling_policy` 与 asterwynd `serving.enabled` 双重 config-gated，默认 fcfs/关闭，默认路径逐位不变；确认时间: 2026-12-03。
- **Q8**: 用户答复：按推荐答案——引擎内核与 A 解耦先行，跨仓契约用 header 常量 + 双侧 conformance test；端到端 replay 依赖 A，未就绪则 draft + 小规模 fake 数据；按列出的 cut line 降级；确认时间: 2026-12-03。

---

## 风险

- **R1｜A 接口未落地/未冻结，C 的跨仓契约是最大进度与正确性风险**：计划要求 A 先实现共享 metadata 接口、C 从 A 分支 stack（`/root/agentic-serving-plan.md:25-29`），但 A worktree 当前停在 `ac3d4648` 且无 change 目录；一旦 A 选择 body 方案或改字段名，C 的 header 测试与 server 解析全部返工。缓解：Q8 的双侧 conformance test + 引擎内核解耦。
- **R2｜只加等待队列优先级无法兑现 TTFT 目标，且会引入优先级反转**：pass 2 的 running prefill 先于 pass 3 吃满 budget（`nanoserve/scheduler.py:107-135,144-148`），`_make_room` 固定抢占最新 running 序列（`:216-235`），高优先级后入队者可能先被牺牲。缓解：Q5 的统一 prefill 候选排序 + priority-aware victim；否则 design 必须把「TTFT-critical prefill 优先」降级为「等待队列排序」并改验收措辞。
- **R3｜deadline 时钟口径错误会让排序静默失效**：引擎全程 monotonic（`nanoserve/sequence.py:64,126-164`），workflow 侧 wall clock（`asterwynd/agent/subagent/scheduler.py:2375`、`budget.py:59`）；绝对 epoch 直接比较不会报错，只会排错。缓解：Q2 的相对 TTL 契约 + 跨仓测试断言「TTL 换算后 deadline 单调」。
- **R4｜`extra_body` 被静默丢弃，benchmark 可能得出「priority 无效果」的假阴性**：NanoServe 请求模型 `extra="ignore"`（`nanoserve/server.py:52,75`），且已有测试确认未知字段被容忍（`/root/code/tests/test_server.py:99-110`）。缓解：Q1 的 header 通道 + server 显式 Header 解析 + 端到端断言 header 到达 `Sequence`。
- **R5｜指标不可测或口径含糊会导致「SLO 达成率」不可信**：`observe_queue_wait` 无调用点、`LatencyTracker` 无 priority 标签（`nanoserve/metrics.py:27-35,50-51`），`Sequence` 无准入时间戳（`sequence.py:47-78`）；且 deadline 若既指 TTFT 又指 e2e，达成率会随定义漂移。缓解：Q2 钉死 TTFT deadline、Q6 显式 `deadline_samples` 分母、D6 增加 `admitted_at` 与分 priority 指标。
- **R6｜抢占 running prefill 会清空进度并可能抖动**：`reset_for_recompute()` 把 `num_computed_tokens` 归零（`nanoserve/sequence.py:145-154`），而调度器已有「本步抢占后不再准入」的防抖动守卫（`scheduler.py:144-148`）；强行用优先级抢占可能让 preemption 与重算成本吞掉收益。缓解：Q5 默认 `preempt_for_priority=false`，只做排序；开启时单测 preemption 计数与 token 预算不变式，报告里明确 CPU-only 小模型的结论边界。
- **R7｜`critical path` 名不副实可能误导设计与面试材料**：现有 `critical_path_s` 是 `finished_at - started_at` 墙钟（`asterwynd/agent/subagent/scheduler.py:3114`），并非图关键路径；若 C 的 design/文档沿用这个词，会把「总耗时」当成「DAG 关键路径」。缓解：Q3 的 `remaining_hops` 命名与边界声明，文档区分 observed wall time 与 structural proxy。
- **R8｜4 vCPU / 7.4G RAM / CPU-only 的样本量不足以支撑公平性结论**：计划明确只用 tiny 模型、3 次重复、CPU-only（`/root/agentic-serving-plan.md:102-107`），priority/aging 的收益在噪声范围内可能不可分辨。缓解：报告只做相对机制对比、固定 seed、给出中位数与样本数，不声称生产调度器结论。
