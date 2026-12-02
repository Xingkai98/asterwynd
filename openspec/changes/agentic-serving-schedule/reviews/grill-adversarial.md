# 设计对抗审阅：agentic-serving-schedule（issue #343）

## Reviewer

- run id: `adversarial-agentic-serving-schedule-2026-12-03`
- 时间: 2026-12-03 02:15 CST
- 身份: 独立零记忆 adversarial design reviewer（未参与本 change 的规划与写作）
- 评审对象: `/root/agentic-serving-plan.md` §1.5、本 change 的 `proposal.md` / `design.md` / `tasks.md` / `specs/**` / `reviews/grill-design.md`，以及 `/root/code/asterwynd`、`/root/code/nanoserve`（`/root/code/nanoserve-repo`）的实际代码与测试
- 方法: 逐条核对设计声称的 `文件:行号` 证据；对 NanoServe 调度器做只读复现；对照 A（`agentic-serving-bench`）已写出的 `x-asterwynd-*` 契约与 `serving.emit_metadata_headers` 门控；未修改 design/proposal/tasks/specs，未写实现代码

## Findings

### F1 [blocker] C 的 `subagents.workflow.serving.enabled` 与 A 的 `serving.emit_metadata_headers` 是两个独立门控，C 的规格场景在 A 默认配置下无法成立

**证据**：
- A 的 contract 明确 metadata header 由 A 顶层配置门控，默认关闭：`/root/code/worktrees/agentic-serving-bench/openspec/changes/agentic-serving-bench/design.md:193,197`；`.../specs/agentic-serving/spec.md:60-72`（`emit_metadata_headers=false` ⇒ `SHALL NOT` 出现任何 `x-asterwynd-*` header）。
- A 同时把 `workflow_id` / `node_id` / `priority` / `deadline_ms` 放进 `RequestMetadata`，由 A 的 `to_headers()` 统一构造（A design.md:152-167），且 A 只交付客户端 `to_headers()`，不交付引擎解析（A design.md:167）。
- C 的设计只按自己的开关发送：`design.md:131`（“仅在 `enabled=True` 且 `current_workflow_id()` 非空时发送”）、`design.md:137-139`；C 的规格也写成 `subagents.workflow.serving.enabled=true` ⇒ 请求携带 header（`specs/subagents/spec.md:7-22`），完全没有提 A 的 `serving.emit_metadata_headers`。

**失败场景**：
1. 用户按 C 的规格只设置 `subagents.workflow.serving.enabled=true`，A 的 `serving.emit_metadata_headers` 保持默认 `false`：A 的 `OpenAILLM` 不读取 metadata、不改变 header（A design.md:197），C 的所有场景（workflow header、并发隔离、deadline TTL）全部拿不到 header，端到端验收假阴性。
2. 反向：A 的 `emit_metadata_headers=true`、C 的 `enabled=false`，A 仍可能发送 `x-asterwynd-session-id` / `prefix-group` / `priority: 0` 等 metadata；C 的规格“默认关闭时不发送任何 `x-asterwynd-*` header”（specs/subagents/spec.md:19-22）同样不成立。
3. C 若为了绕开 A 的门控在 `OpenAILLM` 里自己加 header，就形成第二条 header 通道，违反“A 拥有 header 构造/透传、C 只在 A 的 helper/transport 上补 workflow 字段”（C design.md:47）以及 A 的 `emit=false ⇒ 零 header` 规格。

**要求修复**：在设计里明确唯一门控组合（建议：A 的 `serving.emit_metadata_headers` 是传输门控，C 的 `subagents.workflow.serving.enabled` 只控制 workflow 派生字段是否被填入 A 的 `RequestMetadata`；两者 AND），把 C 的规格场景改为“当 A 的 metadata 发射门控也开启时”，并把 C 的实现任务改为“写 workflow ContextVar → A 的 `RequestMetadata` 读取”，不得新增第二条 header 路径；增加两个门控真值表测试（A off/C on、A on/C off、both on、both off）。

### F2 [major] priority-class EDF + aging 在持续 max-priority 且带 deadline 的流量下仍可无限饥饿，D1 的“不会无限饥饿”是错的

**证据**：
- 生效优先级与排序键：`design.md:60-63`。`effective_priority = min(priority + age_bonus, max_priority)`；排序键 `(-effective_priority, deadline_at if present else +inf, arrival_time, seq_id)`。
- `design.md:64` 声称“低优先级请求等待 `max_priority` 个 aging interval 后与最高档同权……因此不会无限饥饿”。
- `max_priority` 默认 9、`aging_interval_s` 默认 1.0（`design.md:57`）；workflow deadline 默认 `null`（`design.md:121`），即大量请求可以没有 deadline。

**失败场景**：低优先级请求 L（priority 0、无 deadline）在 t=0 到达；此后每 50ms 到达一个 priority 9、deadline 10ms 的高优先级请求 H_i（例如关键路径节点在 workflow deadline 下持续产生请求）。t≥9s 后 L 的 age_bonus=9，effective=9；H_i 的 effective 也是 9。排序键第二项：L 是 `+inf`，H_i 是有限 `deadline_at`，因此每个 H_i 都排在 L 前面。只要 H 流不断，L 永远排不到，aging 的有界性被 EDF tiebreak 抵消。即使 L 有 deadline，只有在其 deadline 过期后（`deadline_at` 变成过去值）才可能反超；无 deadline 的 L 没有任何出路。`deadline_expired_total` 也不会帮助无 deadline 请求。

**要求修复**：把“等待时间”提升为排序键的一等项，而不是只通过封顶的 effective_priority 表达。可选方案：`(-effective_priority, -min(age_bonus, wait_bound), deadline_at, arrival_time, seq_id)`，或对等待超过 `starvation_bound_s` 的请求进入最高档并按 arrival 优先（EDF 只在同等待桶内生效）；或让 aging 可超过 `max_priority` 形成独立的 emergency 档。必须增加“持续 max-priority + deadline 流下低优先级无 deadline 请求仍有上界”的确定性测试（注入 now/回填 arrival，不 sleep）。

### F3 [major] 统一 prefill 候选集会继承现有 pass 2 的“被 `_make_room` 抢占的序列仍在本步被调度”缺陷；priority-aware victim 会让它更常发生

**证据**：
- 当前 pass 2 迭代 `list(self.running)` 快照，只跳过已调度和已结束的序列：`nanoserve/scheduler.py:107-135`；`_make_room` 在 `nanoserve/scheduler.py:216-235` 从 `self.running` 移除 victim；`_preempt` 在 `:237-245` 把 victim `appendleft` 回 waiting。快照中的 victim 既不在 running（已被移除），也未 finished，也没有 `scheduled_ids` 标记，于是 pass 2 会对它再次调度。
- 只读复现（`num_blocks=8, block_size=16`，两个各 100-token、计算到 64 的 running prefill，free blocks=0）：`schedule()` 返回 `scheduled=[(1,36),(2,16)]`、`preempted=[2]`；step 后 seq2 状态是 `WAITING`、不在 `running`、却已分配 1 个 block 并被调度了 16 tokens。
- C 的 D3 设计“pass 2/3 合并为统一 prefill 候选集：running prefills（本步未调度）+ waiting”（`design.md:79-80`）；priority-aware victim 会选择任意“最低有效优先级”的未调度 running 序列（`design.md:82-84`），不再固定 `reversed(running)` 的最后一个，因此 victim 更可能是一个尚未处理的候选。设计与测试（`design.md:156-159`）都没有对“本步已被抢占”的序列做排除或成员校验。

**失败场景**：统一候选集按排序依次消费 budget。候选 A 处理时调用 `_make_room` 抢占候选 B；B 被 `reset_for_recompute()` 清零并 `appendleft` 到 waiting，但候选快照中仍有 B。随后处理 B 时，代码按“running prefill”给它 `_allocate` 并计入 `out.scheduled`，而 B 同时在 waiting 中，下一步还可能被 pass 3 再次准入。结果是同一序列单步重复调度、KV block 分配与 `num_computed_tokens` 记账错乱、preemption 计数/queue-wait 指标失真；优先级策略下 victim 不再固定为队尾，触发概率高于今天的 FCFS。

**要求修复**：统一候选集必须基于活状态（在调度每个候选前校验它在 `self.running` 且 `status==RUNNING`，或被准入的 waiting 仍在该 deque 中），并显式排除 `out.preempted` 中的序列在本步的后续调度；被抢占序列只能回到 waiting，下一步再按排序参与。增加“KV 耗尽 + priority 模式下 victim 位于候选列表中部/前部”的回归测试，断言被抢占序列本步不产生 `ScheduledSeq` 且不持有新 block。

### F4 [medium] aging 用 `arrival_time`（含运行时间）而不是排队等待时间，会过度提升已运行/被抢占的序列

**证据**：`design.md:60-62` 的 `age_bonus = floor(max(0, now - arrival_time) / aging_interval_s)`；`Sequence.arrival_time` 在构造时取 `time.monotonic()`（`nanoserve/sequence.py:64`），`reset_for_recompute()` 只清 block/进度/admitted，不清 `arrival_time`（`nanoserve/sequence.py:145-154`）。设计把 effective_priority 用于 waiting 准入、running prefill 排序和 `_make_room` victim 选择（`design.md:60-64,82-84`）。

**失败场景**：低优先级序列 L 先运行 30s（已获得大量服务）后被抢占；它的 age_bonus 立即约 30（封顶 9），下一轮就以最高有效优先级竞争，甚至压过刚到达的高优先级请求。反过来，一个低优先级长 prefill 在 running 中也会因 arrival age 变成“不可牺牲”的高有效优先级，`_make_room` 可能转而抢占更新的高优先级序列。这与设计声称的“低优先级请求等待……最终获得服务”（`design.md:64`）语义不一致：它度量的是 residency age，不是 queue wait。

**要求修复**：新增 `wait_started_at` / `waited_s`（只在 WAITING 区间累计；准入时停止、被抢占回到 waiting 时重新开始/累计），aging 用 `waited_s`，running prefill 不参与 aging；或明确把 aging 定义为“距到达年龄”并承认并测试上述抢占序列优先级的副作用。增加“已运行 30s 后被抢占的 L 不应立即压过新到 H”和“low-priority running prefill 可被 victim 选中”的测试。

### F5 [medium] deadline TTL 锚定在 `Sequence.arrival_time`（分词之后），HTTP 接收/鉴权/分词时间被“加回”而不是消耗；“保守口径”与实际相反

**证据**：`design.md:70` 写“引擎在 `Sequence` 构造/`add_request` 时把 TTL 换算为 `deadline_at = arrival_time + deadline_ttl_ms / 1000`……HTTP 接收/鉴权/分词耗时被视为已消耗 TTL（保守口径）”。实际代码：Server 先 `tokenizer.encode`（`nanoserve/server.py:324`）和 chat template（`:367-372`），再进入 `async_engine.generate`（`:398`）→ `engine.add_request`（`nanoserve/async_engine.py:95`）→ 构造 `Sequence`（`nanoserve/engine.py:114-120`），`arrival_time` 是构造时的 monotonic。也就是说截止时间被锚定在分词之后。

**失败场景**：客户端在 T0 发送 TTL=1000ms；HTTP 传输 + 鉴权 + 分词耗时 50ms；`arrival_time=T0+50`；引擎算出 `deadline_at=T0+1050`。引擎实际给了 1050ms，而不是 1000ms；客户端在 T0+1040 收到首 token（TTFT 1040ms，客户端已 miss）时，引擎仍可能判 met（1040<1050），并且 deadline 过期提升也被推迟 50ms。对长 prompt 的 CPU tokenizer，这个偏差不是常数小量。设计把它称为“保守口径”恰好说反了。

**要求修复**：在 server 入口/middleware 取 `received_monotonic=time.monotonic()`，把它传给 `add_request`，引擎用 `deadline_at = received_monotonic + ttl/1000`（或 `arrival_time + max(0, ttl/1000 - (arrival_time - received_monotonic))`）；增加“人为注入 50ms 接收/分词延迟，引擎 deadline 必须早于 `arrival_time+TTL`”的测试。

### F6 [medium] 无主动抢占时，低优先级 running 序列占满 seq slot / KV 仍可阻塞高优先级 waiting；Goal 的“避免优先级反转”过强

**证据**：`design.md:20` 的 Goal 写“避免等待队列和 running prefill 两层优先级反转”；D3 只统一 prefill 候选排序（`design.md:79-81`），D4 明确“v1 不新增拒绝式准入”（`design.md:90`），D10 deferred 明确不主动抢占 running prefill（`design.md:178`）。当前准入受 `max_num_seqs`（`nanoserve/scheduler.py:144-148`）和 KV（`:170-173` 的 `cap < 1: break`）约束；`_make_room` 只在某个已运行序列自身 capacity<1 时触发（`:216-235`），不会为“waiting 高优先级”腾 slot/KV。

**失败场景**：`max_num_seqs=1`，一个低优先级长 decode/长 prefill 占着唯一 slot；高优先级 waiting 到达。`schedule()` pass 1 继续调度低优先级 decode，pass 3 `len(running) < max_num_seqs` 为 false，直接 break；高优先级必须等低优先级完成。KV 版本同理：低优先级 running prefill 持有全部 free blocks，高优先级 waiting 的 `_token_capacity<1`，设计说“跳过并尝试下一候选”（`design.md:80`），但跳过不会释放 KV，高优先级仍进不来。设计中的测试“低优先级长 prefill 在 running 时高优先级 waiting 的下一步准入”（`design.md:199`）只有在恰好有空 slot/KV 时才成立。

**要求修复**：二选一：(a) 把 slot/KV 维度的优先级驱动抢占纳入 v1（与 deferred 的主动抢占不同，需要明确 victim/抖动/`not out.preempted` 语义），或 (b) 把 Goal/验收改成“在有可用 slot/KV 时排序优先；低优先级 running 占满容量时高优先级仍可能等待”，增加“slot 满”和“KV 满”两个边界测试并在 benchmark 报告里披露。不能既声称“避免反转”又把唯一能消除反转的机制 deferred。

### F7 [medium] `admitted_at` 的“首次准入”与现有 `Sequence.admitted` 语义冲突；抢占后重准入会污染 queue-wait 指标

**证据**：设计新增 `admitted_at` 并在“首次准入时观测 `admitted_at - arrival_time`”（`design.md:58,145,150`）。现有 `Sequence.admitted` 是“首次准入”标志，但 `reset_for_recompute()` 会把它重置为 `False`（`nanoserve/sequence.py:78,152`）；pass 3 的 `if not seq.admitted:` 分支正是重准入路径（`nanoserve/scheduler.py:156-161`）。

**失败场景**：请求在 t=1s 首次准入，t=5s 被抢占并 `reset_for_recompute()`，t=6s 重准入。若实现按现有 `if not seq.admitted: seq.admitted_at = now` 的形态写，`admitted_at` 会被覆盖为 6s；`nanoserve_queue_wait_seconds{priority}` 观测到 6s - arrival，把 1s 排队 + 5s 运行/等待混在一起，分 priority 的 queue-wait 与公平性结论失真。设计只写“首次准入”，但没有指出不能复用 `Sequence.admitted` 作为首次判断，测试任务 4.3 也没有覆盖“准入→抢占→重准入”。

**要求修复**：`admitted_at` 必须用 `if seq.admitted_at is None` 守卫，并只观测一次；`reset_for_recompute()` 不得清 `admitted_at`。增加抢占/重准入回归测试，断言 histogram 只观测一次且值等于首次准入等待时间；`/stats` 的 per-priority 统计同样只计一次。

### F8 [medium] 测试策略写“chunked on/off 的 `num_batched_tokens <= budget`”，与现有原子 prefill 语义和现有测试直接矛盾

**证据**：`design.md:156` 的测试策略写“chunked on/off 的 `num_batched_tokens <= budget` 与 `max_num_seqs` 不变式”；但同一设计的 D3 明确“关闭 chunked 时（原子 prefill 消融）保持原子 prefill 的既有语义”（`design.md:81`），Scheduler 的模块不变量也写明原子 prefill 例外（`nanoserve/scheduler.py:1-9`）。现有测试 `tests/test_scheduler.py:53-58` 断言 `budget=32` 时 100-token 原子 prefill 产生 `num_batched_tokens=100`。

**失败场景**：实现按测试策略写 `assert out.num_batched_tokens <= 32`（chunked=False），会立刻红；若为了让测试变绿去“修正”调度器，就会破坏现有的 atomic prefill ablation 基线。任务 3.5 的“chunked on/off 的 budget/max_num_seqs 不变式”（`tasks.md:27`）同样含糊。

**要求修复**：把不变式拆开写：chunked on ⇒ `num_batched_tokens <= budget`；chunked off ⇒ 只允许“单个原子 prompt 可超 budget 一次”、`max_num_seqs` 不超、且不因优先级重排改变原子 prompt 的既有顺序/超发上限。测试与文档措辞同步修正。

### F9 [medium] C 的 invalid-header / negative-priority 语义与 A 的 `from_headers()` 契约不一致

**证据**：
- A 的 `from_headers()` 语义是“缺失→默认，非法→按缺省值并记录诊断，不得 500”（A design.md:167；A design.md:371 再次要求“必须容忍缺失/非法值并记录诊断”）。
- A 的 `x-asterwynd-priority` 明确“十进制整数（可负）”（A design.md:146；A spec:15）；`x-asterwynd-deadline-ms` 是“非负十进制整数”（A design.md:147；A spec:16）。
- C 写“负数 deadline = 非法请求”（C design.md:40），任务 2.1 写“非法 priority/deadline 返回 400”（`tasks.md:15`）；同时 C 又把 priority 钳到 `[0,9]`（C design.md:39），即照设计应接受负 priority 并钳到 0。

**失败场景**：A 的 replay driver/真实客户端发送 `x-asterwynd-priority: -1`（A 契约合法）→ C 的 server 若按任务 2.1 的“非法 priority 400”拒绝，跨仓 conformance 与 benchmark 直接失败；若按 C 设计钳到 0，则 A 的负 priority 语义在 C 侧被静默改写。负 deadline 同理：C 的 400 是 A `from_headers()` 默认值语义的显式例外，但 design/tasks 没有把它写成“C-specific exception”，A 的 conformance 测试可能按默认值断言。

**要求修复**：与 A 对齐并写清楚：negative priority 是合法输入（钳到 `[0,max_priority]` 或记录诊断后钳制，不 400）；只有非整数/格式非法才走 400 或 A 的 default+diagnostic（二选一并写明）；negative deadline 若选择 400，必须标注为 C 对 A 契约的显式 exception，并在 A/C 双侧 conformance 测试中锁定。不要同时存在“非法 priority 400”“priority 可负”“钳到 [0,9]”三种口径。

### F10 [medium] 流式 queue-full 实际是 HTTP 200 + in-band error，不是 429；“benchmark 单列 429 数”无法按 HTTP status 统计

**证据**：设计 D4 写“`max_queue_size` 满时保持现状 429，benchmark 单列 429 数，不混入 SLO 分母”（`design.md:90`），D8 也把 queue-full 429 单列（`design.md:151`）。NanoServe 的非流式路径确实由 `QueueFullError` handler 返回 429（`nanoserve/server.py:275-287`）；但流式路径在 `_text_events` 内捕获 `QueueFullError` 后 `yield {"error": ..., "status": 429}`（`nanoserve/server.py:432-433`），而 StreamingResponse 一旦开始就是 HTTP 200（`nanoserve/server.py:490-543,582-638`）。A 的 replay driver 默认 `stream=true`（A design D7/D8）。

**失败场景**：流式 workload 触发 queue-full 时，A 的 replay driver 看到 `http_status=200`，可能把 in-band `{"error":{"code":429}}` 记成普通 error 或忽略；C 的 benchmark 按 HTTP status 数 429 会得到 0，queue-full 请求可能被错误计入 SLO 分母或混入 error 率，而不是按设计“单列、不进分母”。

**要求修复**：benchmark 侧必须解析 SSE error 的 `code/queue_full` 并单独分类（或对 queue-full 统计使用非流式探测）；C/A 的 replay 结果 schema 增加 `queue_full` 标记，报告写明“流式 429 是 in-band error”。测试要覆盖流式 queue-full 的 HTTP 200 + in-band error 记录。

### F11 [medium] 归档时同步 `openspec/specs/**` 与 Impact Analysis“不修改 specs”矛盾；tasks 缺少 spec sync 任务和受保护 artifact 事件

**证据**：`design.md:215` 写“受保护路径：仅 `docs/openspec-change-backlog.md`……不修改 `openspec/specs/**`；归档时再按流程同步/归档”；`tasks.md:78` 的 9.2 只写归档 change 和从 backlog 移除，没有“把三份 spec delta 同步进 `openspec/specs/`”。计划 §3.7 明确要求“同步 spec、backlog、归档”（`/root/agentic-serving-plan.md:120`）。AGENTS.md 规定修改 `openspec/specs/**` 必须有 `workflow-events.jsonl` 结构化解释事件；当前该 change 的 `workflow-events.jsonl` 只有 `change_created` 和 `backlog_updated` 两条。

**失败场景**：收尾时若执行 spec sync，Impact Analysis 的“仅 backlog 受保护”是错的，缺少 spec 事件会被受保护 artifact gate 拦；若不执行 sync，三份 spec delta 永远不会进入正式 specs，change 的规格承诺丢失。两条路径都不满足“tasks 完整、Impact Analysis 准确”。

**要求修复**：在 Impact Analysis 中把 `openspec/specs/{subagents,multi-agent-collaboration,configuration}/spec.md` 列为归档期修改面；在 tasks 9.x 增加“同步三份 spec delta 到正式 specs + 写 workflow-events 事件”；或明确本 change 不做 sync 并给出替代流程（但这与计划 §3.7 冲突，需用户裁决）。

### F12 [medium] `research_tier: light` 与 AGENTS.md 的 `full` 判据冲突：本 change 是走完整 grill 的非平凡 change

**证据**：`proposal.md:91` 和 `design.md:221` 均写 `research_tier: light`；AGENTS.md 的调研门禁表明确“走 grill 的非平凡 change”命中 `full` 必调研（`AGENTS.md:37`），且 `full` 要求 status/reason/research questions/findings/design impact 全字段。本 change 走的是用户要求的“完整 grill”，且涉及跨仓协议、调度器重写、客户端 ContextVar/transport，不是“常规功能增强”。

**失败场景**：归档点的 RIR 机械校验按 tier 检查完成闭环时，`light` 与仓库规则的 `full` 判据不一致；即使内容接近 full，tier 声明本身会被审阅者/checker 认为不诚实。当前 RIR 内容其实已包含 research questions/findings/design impact，修正成本低。

**要求修复**：把 proposal/design 的 `research_tier` 改为 `full`（保留现有 findings 和“本地参考仓库不可用”的披露），或写一段引用 AGENTS.md 判据的明确豁免理由；不要用 `light` 静默绕过 full 判据。

### F13 [minor] `upstream_depth` 的规格写“任一 entry”，实现计划复用的 helper 实际以“无数据入边节点”为 0，route 目标节点会被当成 entry

**证据**：`specs/multi-agent-collaboration/spec.md:7` 写“`upstream_depth` 为任一 entry 到节点的最长数据边跳数”；设计 D5 说复用 `_distances_from_leaf` 的固定点迭代思路（`design.md:98-100`）。`_distances_from_leaf` 的初始化是“无数据入边的节点距离 0”（`agent/subagent/aggregation.py:455-478`）。Workflow 的 route 目标节点可能只有 route 控制入边、没有数据入边（`agent/subagent/workflow.py:261-280`，route 出边是控制边），因此会被算成 `upstream_depth=0`，即使它位于 route 之后的下游。

**失败场景**：`entry -> A -> route -> B -> collect` 的数据边只有 `entry->A`、`B->collect`；按 helper，B 的 upstream=0，priority 只有 base+depth 0，而它实际在 route 之后、collect 之前，结构上更接近下游。规格“entry 到节点”与实现的“无数据入边节点为根”不一致，route 分支的 priority 可能被系统性低估。

**要求修复**：在规格/设计中把 `upstream_depth` 的基准统一定义为“无数据入边的节点”（并说明 route 目标节点是新数据子图的根），或显式使用 workflow declared entry 集合并补 route 分支的图例测试；不要让规格写 entry、实现用 no-data-incoming。

### F14 [minor] `deadline_expired_total` 写“排队期间”，但 effective_priority 也会在 running prefill 排序和 victim 选择中对运行中序列求值

**证据**：`design.md:147` 定义 `deadline_expired_total` 为“排队期间观察到 deadline 已过、被提升优先级的请求数”；`design.md:60-63` 的 effective_priority 会被 D3 的统一 prefill 候选（running prefills + waiting）与 `_make_room` victim 选择使用（`design.md:82-84`）。运行中 prefill 的 deadline 过期也会被观察并置 flag。

**失败场景**：一个已经 running、尚未产出首 token 的长 prefill 在 prefill 排序/victim 选择中被标记 `deadline_expired=True`，计入“排队期间过期”，但它并没有在 waiting 中排队。指标语义与报告口径不一致，可能夸大队列 deadline 过期数。

**要求修复**：只在 `seq.status == WAITING`（或在 waiting 集合中）时计数/置 expired；running 的 deadline 过期只影响排序，不计入 queue-expired；在 `/stats` 文档中写明。

### F15 [minor] “过期发 1ms”无法在 wire 上表达“已过期”，引擎只能把它当成 1ms 剩余 TTL

**证据**：`design.md:71` 写“workflow deadline 已耗尽时发送 1 ms（而不是 0），让引擎能表达「已过期但仍需执行」”；canonical wire 只有非负 TTL（A spec:16），没有 expired 标志。引擎会算 `deadline_at = arrival_time + 1ms`（`design.md:70`），而不是“已经过期”。

**失败场景**：客户端在 workflow deadline 已耗尽时发 1ms；若引擎在 1ms 内调度到该请求，`now < deadline_at`，不会被提升为最高有效优先级，也不会被标 `deadline_expired`；它仍按普通 deadline 请求参与 EDF，可能排在更早 deadline 的请求之后。发送 1ms 只是近似，不是“表达已过期”。

**要求修复**：要么接受并写明“1ms 是近似，引擎可能在 <1ms 内不把它当过期”，要么在 canonical 契约中增加显式 expired 标志/负值语义（需要 A 同意）；测试要覆盖“1ms 请求在立即调度时不被误判为过期”的行为。

### F16 [nit] 设计 D11 的 A 状态描述已过时；grill Q1 的旧 header 名/default=1 与 canonical/design 的 default=0 未在 Pre-Implementation Review 完全对齐

**证据**：`design.md:188` 写 A 的 worktree“目前只有 grill 记录，尚无 metadata 实现”；实际 A worktree 已有 proposal/design/tasks/specs（时间戳 2026-12-03 02:04-02:05），只是尚无实现。`reviews/grill-design.md:87` 的 User Confirmation 写 `x-nanoserve-priority` 默认 1；`design.md:227` 只说明“header 名已按 canonical 修正”，没有说明默认值从 1 改为 0 也属于 canonical 修正。

**失败场景**：审阅者/实现者按旧描述判断 A 状态或按 grill 的 default=1 写测试，会造成不必要的返工或 conformance 偏差。

**要求修复**：更新 D11 的 A 状态描述；在 Pre-Implementation Review 中补一句“Q1 的 header 名与默认值（1→0）均以 §1.5 canonical 为准”。

### F17 [nit] 测试策略要求“注入 now”，但 `Scheduler.schedule()` 当前没有 now/clock 参数，设计未说明注入点

**证据**：`design.md:155` 写“全部注入固定 now 或回填 arrival_time，不 sleep”；`nanoserve/scheduler.py:71` 的 `schedule(self)` 没有 now 参数，effective_priority 需要 `now`。

**失败场景**：实现者要么在测试里 monkeypatch `time.monotonic`（与“纯函数注入”不一致），要么用真实 sleep（违反测试确定性）；aging/deadline 的边界测试会不稳定。

**要求修复**：明确在 `Scheduler.schedule(now: float | None = None)` 或注入 clock（仅测试用）上取一次 now，并在纯函数中传参；测试全部使用固定 now。

### F18 [nit] `max_priority` 的配置范围与“C 侧钳到 [0,9]”未对齐

**证据**：`design.md:57` 新增 `max_priority: int = 9`，`design.md:39` 的 contract 表写“C 侧钳到 [0,9]”；任务 3.3 只说“新字段与校验”（`tasks.md:25`），没有规定 `max_priority` 必须 >=0 或 <=9。若配置 `max_priority=15`，header priority 仍被 server 钳到 9，配置的 15 永远不可达；若配置负数，effective_priority 可能为负。

**要求修复**：在 SchedulerConfig 校验中明确 `0 <= max_priority <= 9`（或取消 server 的 [0,9] 钳制并让 max_priority 成为唯一上限），并写测试。

### F19 [medium] F4 的“running 不 aging”修复使 running prefill 在 token budget 被高优先级 waiting 饱和时可无限不获 chunk；D3 的“aging/emergency 保证长 prompt 最终被选中”与 D4 的“starvation guard 只约束 WAITING 准入上界”冲突

**证据**：
- `design.md:74-79`：queue-wait aging 只在 `seq.status == WAITING` 时用 `wait_started_at`；被抢占 requeue 重置；running 不参与 aging。
- `design.md:106-110`：priority victim 对 running 只使用 base + deadline；D3 同时写“aging/emergency 保证长 prompt 最终被选中”（`design.md:110`）。
- `design.md:118-121`：D4 写“starvation guard 只约束 WAITING 准入上界；被反复抢占或容量饱和时的完成时间不设上界”。
- `design.md:184-191` 的 D9 只有 waiting aging/starvation、queue-wait、容量边界测试；没有“running prefill 连续多步未获 chunk”的测试。

**失败场景**：R 是一个 running 的低优先级长 prefill（priority 0、remaining 100 tokens、无 deadline），`max_num_seqs`/KV 仍有可用容量；此后每步都有 priority 9、短 prompt、可准入的 waiting H。统一候选集按 key 排序时 H 先消费 budget；R 是 running，不满足 emergency（只对 `status == WAITING`），running 无 aging，`waited_s` 不适用；R 每步得到 0 个 chunk，可一直持续到 H 流停止。D3 的“长 prompt 最终被选中”在该路径上不成立；D4 的“容量饱和”只被写成完成时间无界，没有明确覆盖“running prefill 在 token budget 被高优先级 waiting 饱和”的 case，也没有边界测试。该问题是 F4 修复（去掉 running 的 arrival/residency aging）后的直接 tradeoff，不能用“WAITING 准入有界”替代。

**要求修复**：二选一：
1. 为 running prefill 增加独立的 **progress guard**（如 `last_chunk_at` / `prefill_progress_at`；超过 `starvation_bound_s` 未获得 chunk 时进入 prefill emergency 桶或保证至少一个 chunk），不要复用 arrival/residency aging，以免重新引入 F4 的过度提升；或
2. 若 v1 不做，必须在 D3 把“长 prompt 最终被选中”修正为“waiting 长 prompt”，在 D4/D10 明确写“running prefill 在 token budget 饱和时 completion 无上界”，并增加对应边界测试与 benchmark 披露。

当前设计既声称 guarantee 又没有机制/测试，属于 medium claim/test gap。**该 F19 已由 `18002e9c` 的 progress guard 解决；其引入的新回归见 F20。**

### F20 [major] progress-emergency 先于 waiting emergency 且不限制 tier-1 的 chunk 数/budget，回归 F2 的 WAITING 准入上界（F19 修复引入的新回归）

**证据**：
- `design.md:86-87`：等待准入声明“在存在至少一个可用 seq slot 且 KV 足够时，任何 WAITING 请求在 `starvation_bound_s` 内会被选中准入”。
- `design.md:40-44`：三档顺序为 progress-emergency running prefill → waiting emergency → priority/EDF，且没有对 tier-1 每步 chunk 数或 budget 占比设上限。
- `design.md:53-55`：progress guard 的 chunk 可先于高优先级 waiting 消费 budget；D3 只承认“可能增加这些 waiting 的 TTFT”，没有承认 waiting **准入**饥饿。
- `design.md:209`（R12）同样只写“可能推迟高优先级 waiting 的 TTFT”；`design.md:80-81` 的 D9 progress 测试只断言 running prefill 获得 chunk，没有构造 waiting emergency 与 progress-emergency 同时存在的准入上界测试。

**失败场景**：`max_num_seqs=32`、`max_num_batched_tokens=1024`，有 32 个已准入的低优先级 running prefill；`prefill_progress_interval_steps=4`，它们的 `last_prefill_step` 错峰。每一步都至少有一个 running prefill 满足 progress-emergency；tier-1 先处理（且可处理多个），每个 chunk 为 `min(remaining, budget, cap)`，一个长 prefill 的 chunk 就能吃满 1024 budget；tier-2 的 waiting emergency W（已等待超过 `starvation_bound_s`）预算为 0，无法准入。下一步另一个错峰的 running prefill 进入 progress-emergency，再次吃满；W 可以无限期等待。F2 的“任何 WAITING 在 bound 内被选中准入”不成立；同时 F6 的 Goal“有可用容量时高优先级等待优先”也被 tier-1 先于所有 waiting 所破坏。该路径不是 decode 吃满 budget 的边界（decode 后仍有全部 prefill budget），也不是 slot/KV 饱和，而是 tier-1 自己消耗了 prefill budget。

**要求修复**：保留 F2 的等待准入上界，同时保留 F19 的 running prefill 进度，需要给 tier-1 设预算/数量约束：
1. 每步最多处理一个 progress-emergency chunk（或限制其总 token 占 `max_num_batched_tokens` 的比例），其余 budget 留给 waiting emergency 和 priority/EDF；或
2. 在存在 waiting emergency 时交替 progress-emergency / waiting emergency，保证 W 在 bound 内被准入；或
3. 为 waiting emergency 预留最小 prefill budget（例如 1 个 chunk 的 token）。

无论选哪种，都必须加“progress-emergency running prefill + waiting emergency 同时存在”的确定性测试，断言 W 在 `starvation_bound_s` 内被准入且 running prefill 仍在 `prefill_progress_interval_steps` 内获得 chunk；若选择弱化 F2，则必须显式修改 D1/F2 的验收措辞并得到用户裁决，不能保留现有 guarantee。同步修正 D3 line 55/R12 的 trade-off 描述：不只是 TTFT，而是可能影响 waiting 准入上界。**该 F20 已由 `f8d8a0b3` 的 `progress_guard_budget_ratio` 硬上限 + waiting emergency 1-token 预留 + 组合测试解决；见 Verification。**

## Verification

复验对象：planning 修复提交 `f8d8a0b3`（F20 修复；相对 `b4437026` / `18002e9c` 的 diff）；复验时间：2026-12-03 CST。逐条核对 updated `proposal.md` / `design.md` / `tasks.md` / `specs/**`，并重跑 `OPENSPEC_TELEMETRY=0 npx --yes @fission-ai/openspec@1.4.1 validate --all --strict`（29/29 通过）。

| Finding | 状态 | 证据 / 残余 |
|---|---|---|
| F1 blocker | resolved | Contract 唯一传输门控 + 真值表（`design.md:49-61`）；D6 门控组合（`:147-162`）；`specs/subagents/spec.md:5-30` 改为 AND；tasks 2.5/2.6/5.5/5.7。 |
| F2 major | resolved | D1 waiting 声明增加 post-decode budget ≥1 条件（`design.md:19`）；F20 的 tier-1 硬上限 `min(max(1, floor(budget*ratio)), budget-1)` 至少为 waiting emergency 留 1 token（`design.md:29,41`），当步可准入；D9 line 59 组合测试覆盖 waiting emergency。 |
| F3 major | resolved | D3 活状态校验 + 本步 `out.preempted` identity 排除（`design.md:102-109`）；tasks 3.5/3.7 回归测试。 |
| F4 medium | resolved | D1 `wait_started_at` / 只在 WAITING 的 queue-wait aging（`design.md:73-79`）；D9 测试；但该修复引入 F19。 |
| F5 medium | resolved | D2 server middleware `received_monotonic` 锚定（`design.md:90-95`）；tasks 2.3/4.1 注入 50ms 延迟测试。 |
| F6 medium | resolved with boundary（minor wording） | Goals/Non-Goals/D3/D4/D10 明确“有可用容量才排序优先，容量饱和仍等待”（`design.md:22-33,112,118-121,211-219`）；tasks 3.8 边界测试。残余 minor：Goal line 22 的“高优先级等待优先”未显式加 progress guard 例外，而 R12 已承认 chunk 会先于高优先级 waiting 消费 budget（`design.md:86`）。 |
| F7 medium | resolved | D8 `admitted_at` 只记首次、`reset_for_recompute` 不清、只观测一次（`design.md:175`）；tasks 4.3 重准入测试。 |
| F8 medium | resolved | D3/D9 拆分 chunked on/off 不变式（`design.md:111,190`）；tasks 3.5 引用 `tests/test_scheduler.py:53-58`。 |
| F9 medium | resolved | Contract `design.md:61`：负 priority 合法保留；非法/负 deadline 按缺省 + 诊断、不 4xx/5xx；server 读原始 string header；tasks 2.1/2.5/2.6。 |
| F10 medium | resolved（minor residual） | D4/D8/D9 流式 in-band queue_full 分类 + `nanoserve_queue_full_total`（`design.md:117,178,192`）；tasks 4.5/7.2。残余 minor：A replay record 宜显式带 `error_code=queue_full`，C 的 benchmark 才能不靠 error 字符串匹配。 |
| F11 medium | resolved（minor residual） | Impact 列出归档 `openspec/specs/**`（`design.md:251-253`）；tasks 9.2/9.3 加 spec sync + `current_spec_synced` / `backlog_updated`。残余 minor：三个 spec 文件建议用三条事件（或明确 aggregate path），避免受保护路径匹配口径。 |
| F12 medium | resolved | `proposal.md:94` / `design.md:259` 改为 `research_tier: full`；proposal 含 status/reason/questions/findings/design impact；tasks 8.6。 |
| F13 minor | resolved | D5 与 `specs/multi-agent-collaboration/spec.md:7,24-29` 统一为“无数据入边节点”为根；route 子图根测试。残余 nit：route 图例只写“由新的 critical_len 重新计算”，未给具体优先级值，实现测试需自行固定期望。 |
| F14 minor | resolved | `design.md:80,177`：`deadline_expired_total` 只在 WAITING 首次计数；running 过期只影响排序。 |
| F15 minor | resolved | `design.md:95` 明确 1 ms 是近似过期，不伪造 canonical expired 标志；D9 测试。 |
| F16 minor | resolved | `design.md:223` 更新 A 状态；`design.md:265` 记录 priority 默认 1→0 的 canonical 修正。 |
| F17 minor | resolved | `Scheduler.schedule(now: float | None = None)`（`design.md:87`）；D9 固定 now。 |
| F18 minor | resolved | `max_priority` 0–9、仅 aging 上限、base 不钳（`design.md:71,167`）；tasks 3.3/3.9。 |
| F19 medium | resolved | `18002e9c` 新增 `prefill_progress_interval_steps`、`last_prefill_step` 与 progress-emergency 三档（`design.md:19,40-44,53-55,209`）；`f8d8a0b3` 保持 progress guard 并给出 `N+R` 精确界（`design.md:20,39`）；tasks 3.10 + D9 line 59 组合测试覆盖 tier-1 + waiting emergency + priority/EDF。 |
| F20 major（本轮新增） | resolved | `f8d8a0b3` 增加 `progress_guard_budget_ratio`（默认 0.5；`design.md:9,29`）：存在 waiting emergency 时 tier-1 每步总 token ≤ `min(max(1, floor(post_decode_budget*ratio)), post_decode_budget-1)`，至少留 1 token；每个 running sequence 每步最多一个 chunk；D3 line 41 明确 waiting emergency 当步准入（chunked on、slot/KV 可用、budget≥1）；D10 item 8/9 写明 post-decode budget==1 与 chunked off 原子 prefill 的 deferred 边界（`design.md:229-230`）。 |

复验备注（不阻塞 PASS 的 minor/nit）：
- F2 的“任何 WAITING 在 `starvation_bound_s` 内准入”在**多个 waiting emergency 同时存在且 post-decode budget=1** 时按 waited_s 每步准入一个；第二个的额外等待为调度步数（实现/文档可注明 `bound + k*step`），原 F2 单请求场景已由 cap/1-token 预留解决。
- F19/F2 progress 保证在 **KV 不足** 时仍可能拿不到 chunk；D3 的容量饱和边界/D4 已覆盖，但 D1 line 20 的 progress 声明可补“KV 足够”字样。
- F6 Goal line 22 的“高优先级等待优先”可补“progress guard 例外”；R12 已披露 trade-off。
- F10/F11 的 minor residual（A replay `queue_full` 字段、三条 spec sync 事件）与 F13 的 route 图例 nit 不变。

## Verdict

**PASS**

复验 `f8d8a0b3`：F19 的 running-prefill progress guard 与 F20 的 tier-1 硬预算上限/1-token waiting emergency 预留均已落地；F2 的 waiting 准入上界在 stated conditions（chunked on、slot/KV 可用、post-decode budget≥1）下恢复，F1、F3–F18 未回归；D9 line 59 + tasks 3.10 的联合测试覆盖 tier-1、waiting emergency、priority/EDF 与边界；D10 item 8/9、R12 的 deferred 边界明确。OpenSpec strict validate 29/29 通过。剩余 medium+ 数量：**0**。仅余 F2 多 emergency 步进、KV 条件、F6 Goal 措辞、F10/F11/F13 的 minor/nit，不阻塞写码许可。

## 边界

今晚可 defer、且已在设计中落字的：

- 主动抢占 running prefill/decode、为高优先级 waiting 释放 seq slot 或 KV（D10；F6/R10 已披露容量饱和时高优先级仍可能等待）。
- post-decode prefill budget == 1 时 running-prefill 进度不保证，waiting emergency 的 1-token 预留优先（D10 item 8）。
- chunked off 的原子 prefill 不保证 waiting emergency 当步准入；保持既有原子消融语义（D10 item 9）。
- 基于历史时长的 critical path / slack 预测、A trace 时长在线反馈（只保留 hop-count proxy）。
- e2e deadline（只做 TTFT deadline）、跨副本时钟同步、D 的 router/多副本、GPU/生产调度器结论。
- A 未就绪时的真实 workflow replay：只保留 fake client → NanoServe 的小规模机制对比，PR 标 draft。
- F2 多 emergency 的每步步进、D1 progress 的 KV 条件、F6 Goal 的 progress-guard 例外措辞、F10/F11/F13 的 minor/nit：登记为 low，不阻塞 PASS。

不能回退的：F19/F20 的 progress guard、tier-1 ratio 上限、waiting emergency 1-token 预留及联合测试；F1–F18 其余修复。若后续弱化 F2 的等待准入 guarantee，必须显式修改 D1/F2 验收措辞并取得用户裁决。

