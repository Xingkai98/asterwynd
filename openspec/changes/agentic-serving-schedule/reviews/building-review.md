# Building Review：agentic-serving-schedule（issue #343）

## Reviewer

- run id: `building-agentic-serving-schedule-2026-12-03`
- 时间: 2026-12-03 03:36 CST
- 身份: 独立零记忆 building reviewer（未参与本 change 的规划、设计或实现；本轮只写本报告，不改代码/设计/测试）
- 审阅对象与版本：
  - asterwynd：`/root/code/worktrees/agentic-serving-schedule`，分支 `agentic-serving-schedule/2026-12-03` @ `f9cf8e46`；基线 A 分支 `agentic-serving-bench/2026-12-03` @ `989877df`。
  - NanoServe：`/root/code/worktrees/nanoserve-engine`，分支 `agentic-serving-engine/2026-12-03` @ `eb50e45`（B/C/D 共用分支；本报告只按 C 的实现和行为审阅，B 的 pin/prefix 行为只做回归确认）。
  - 对照：`/root/agentic-serving-plan.md`、`proposal.md`、`design.md`、`tasks.md`、`specs/**`、`reviews/grill-adversarial.md`。
- 复跑的命令与结果：
  - NanoServe `python3 -m pytest -q` → **117 passed**；定向 `test_scheduler/test_engine/test_metrics/test_config/test_metadata` → 62 passed。
  - asterwynd C 单测 `tests/agent/subagent/test_serving_config.py test_serving_structural.py test_workflow_serving_metadata.py` → **39 passed**；`tests/agent/subagent` 全目录 → **888 passed**；A 的 `test_request_trace/test_serving_metadata/test_config` → **107 passed**。
  - `OPENSPEC_TELEMETRY=0 npx --yes @fission-ai/openspec@1.4.1 validate --all --strict` → **30/30 passed**；`python3 scripts/check_openspec_artifacts.py --base-ref origin/master --require-base` → **passed**。
  - FCFS 零漂移差分：把 `12073c8` 的基线 `Scheduler` 与当前 `Scheduler` 在 300 组随机配置/请求（含 `max_num_seqs=1..4`、budget 16/32/64、chunked on/off、KV 4–12 blocks）上逐步对比 scheduled/preempted 序列 → **0 组不一致**。
  - 小规模确定性 smoke（reviewer 自建，不落仓库）：in-process tiny engine 下 FIFO 高优先级 TTFT `[6002, 6265, 6265] ms`，`priority_deadline` 为 `[772, 772, 2696] ms`，deadline `evaluated/met/miss = 3/2/1`；scheduler 级持续 priority-9 流下，低优先级无 deadline 请求在 `starvation_bound_s=2.0` 的 **t=2.0s** 被准入。机制方向可复现，但仓库内没有提交对应的 benchmark 脚本/结果（见 F3）。

## Task Verification

| Task | 结论 | 证据 / 说明 |
|---|---|---|
| 1.1 proposal.md | 完成 | `proposal.md` 含 Change Type/Why/What/Capabilities/非目标/RIR/Impact/验收。 |
| 1.2 design.md | 完成 | `design.md` 含 D1–D11、Risks、Pre-Implementation Review、Adversarial Review Fixes。 |
| 1.3 grill | 完成 | `reviews/grill-design.md` 有 ≥3 决策、Open Questions、`## User Confirmation`（预授权）。 |
| 1.4 canonical 修正 | 完成 | `design.md:280-281` 记录 header 名与 priority 默认值 1→0 以 §1.5/A 为准；grill 原文保留为历史记录。 |
| 1.5–1.7 对抗审阅闭环 | 完成 | `reviews/grill-adversarial.md` F1–F20 修复映射与最终 PASS；`design.md:283-306`。 |
| 2.1–2.2 metadata 接收/透传 | 已实现（任务未勾） | `nanoserve/metadata.py:152-192`、`nanoserve/engine.py:107-154`、`nanoserve/async_engine.py:85-110`；`tests/test_metadata.py`、`tests/test_engine.py:221-248`。任务行 `tasks.md:17-18` 仍为未勾。 |
| 2.3 server 接收锚点 | 已实现（任务未勾） | middleware 记录 `received_monotonic`（`nanoserve/server.py:214-220`），engine 用 `received_monotonic` 换算 `deadline_at`（`engine.py:143-151`）；`tests/test_engine.py:362-385`。缺 server 级注入延迟测试。 |
| 2.4–2.5 字段/header 容错 | 已实现（任务未勾） | `nanoserve/sequence.py:82-98`、`metadata.py:71-192`；非法/负 deadline 仅诊断不 4xx，`tests/test_server.py:220-237`。 |
| 2.6 conformance | 部分完成 | 两侧各自用字面常量锁定 header 名（`tests/test_metadata.py:138-150`、`tests/agent/subagent/test_workflow_serving_metadata.py:332-357`），但没有跨仓导入/联合 conformance 测试。 |
| 3.1 FCFS 快照 | 已实现（任务未勾） | `tests/test_scheduler.py:203-219` 只覆盖首批与后续两个请求，不是任务要求的 10 请求逐步序列；reviewer 另做 300 组差分（0 mismatch）补强。 |
| 3.2 priority/EDF/aging/starvation | 已实现（任务未勾） | `scheduler.py:253-506`；测试 `test_scheduler.py:229-308`。starvation 测试只有单个高优先级请求，不是“持续 max-priority + 紧 deadline 流”。 |
| 3.3 config 字段/校验 | 已实现（任务未勾） | `config.py:28-62`；`tests/test_config.py:23-40`。 |
| 3.4 now 注入/aging 纯函数 | 已实现（任务未勾） | `scheduler.py:92-101,370-395`；`schedule(now=...)`。 |
| 3.5 统一 prefill 三档/活状态/tier 上限 | 已实现（任务未勾） | `scheduler.py:298-506`；`tests/test_scheduler.py:310-352`。 |
| 3.6 priority-aware victim | 已实现（任务未勾） | `scheduler.py:584-612`；`test_scheduler.py:354-381`。 |
| 3.7 抢占同一步回归 | **未实现** | 没有构造“KV 耗尽 + victim 位于候选列表中部/前部”并断言被抢占序列本步不产生 `ScheduledSeq`/不持有新 block/不同时在 running 的测试；现有 victim 测试只覆盖 pass 1 decode。实现本身有 `preempted_ids` + 活状态判断，但任务要求的关键回归缺失。 |
| 3.8 容量边界 | 部分实现（任务未勾） | `max_num_seqs=1` 的 slot 边界有测试（`test_scheduler.py:383-393`）；KV 满时高优先级 waiting 的边界测试缺失。 |
| 3.9 负向测试 | 已实现（任务未勾） | `tests/test_config.py:23-40`；`test_fcfs_ignores_priority_and_deadline_fields`。 |
| 3.10 progress guard + waiting emergency | 部分实现（任务未勾） | `test_progress_guard_and_waiting_emergency_share_budget`、`test_waiting_emergency_gets_token_when_post_decode_budget_is_one` 覆盖单步；缺 `prefill_progress_interval_steps + R` 多步进度界与持续高优先级 waiting 下的组合测试。 |
| 4.1–4.2 TTL/deadline/过期不拒 | 已实现（任务未勾） | `engine.py:143-151`、`scheduler.py:99-101,626-637`；`tests/test_engine.py:362-385`、`test_scheduler.py:279-292`。 |
| 4.3 admitted_at / queue-wait 一次性 | 已实现（任务未勾），但存在 F1 缺陷 | `scheduler.py:523-558`、`sequence.py:165-180`；`tests/test_metrics.py:50-78`。F1 使“首次准入观测”在 KV 满时提前发生在一次失败准入上。 |
| 4.4 指标 / stats | 已实现（任务未勾） | `metrics.py:234-277,370-434`；`tests/test_metrics.py`、`test_server.py:288-312`。 |
| 4.5 分母与 queue-full | 已实现（任务未勾） | `metrics.py:296-312,390-392`、`async_engine.py:99-110`、`server.py:469-470,594-606`；`tests/test_metrics.py:90-108`、`test_server.py:258-286`。 |
| 4.6 fcfs 不观测新指标 | 部分完成 | `test_metrics.py:79-88` 断言 queue-wait/deadline/starvation 为 0；但 `nanoserve_queue_full_total` 在 fcfs 仍观测，且 `/stats.metrics.scheduling` 恒存在（见 F9 nit）。 |
| 5.1 纯函数图例 | 完成 | `tests/agent/subagent/test_serving_structural.py:105-195`（钻石、不等长、route 子图根/环）。 |
| 5.2 serving.py 实现 | 完成 | `agent/subagent/serving.py:82-195`。 |
| 5.3 serving 配置 | 完成 | `agent/config.py:387-431,1861-1965`；`tests/agent/subagent/test_serving_config.py`。 |
| 5.4 ContextVar 传播/隔离/reset | 完成 | `agent/subagent/scheduler.py:2315-2358`；`test_workflow_serving_metadata.py:139-239`。并发测试的隔离强度见 F7（minor）。 |
| 5.5 A 门控真值表 | 完成 | `test_workflow_serving_metadata.py:276-360`；C 无第二条 header 路径。 |
| 5.6 monotonic workflow deadline / 1ms | 完成 | `scheduler.py:676-710,870-879`、`serving.py:198-235`；`test_serving_structural.py:210-248`、`test_workflow_serving_metadata.py:247-273`。 |
| 5.7 conformance | 部分完成 | 常量字面锁定 + 真值表；未见星/引两侧常量的联合测试（6.3 亦未做）。 |
| 6.1 rebase 到 A | 完成 | C 的 merge-base/祖先为 `agentic-serving-bench/2026-12-03@989877df`。 |
| 6.2 对齐 RequestMetadata/emit gate | 完成 | C 只写 A 的 `MetadataOverrides` ContextVar；A `_begin_serving_request` 读取（`agent/loop.py:1431-1490`），测试真值表通过。 |
| 6.3 fake client → NanoServe 跨仓集成 | **未实现** | 仓库内没有该测试；A 的 replay 已在本 base（`benchmarks/serving_replay.py`），不是“A 未就绪”可解释的 deferred。 |
| 6.4 接入 serving-workload workflow workload | **未实现，未标 deferred** | A 的 `serving-workload/1` 已支持 workflow/node/priority/deadline 字段与 replay；C 未提供 workload 或 deferred 记录。 |
| 7.1–7.3 priority workload + FIFO vs priority + JSON/MD | **未实现** | NanoServe `benchmarks/results/` 只有既有 batching/prefix/spec 结果；`scripts/run_benchmarks.py` 未改；asterwynd C 分支无 benchmark 文件。`tasks.md:65-67` 未勾。 |
| 7.4 引擎文档 | 部分完成 | README/架构文档有 C 小节（`nanoserve-engine/README.md:137-148`、`docs/架构与实现.md:243-258`），`docs/基准测试报告.md` 无 C 结果。 |
| 7.5–7.6 asterwynd 文档/口径检查 | **未实现** | 本 worktree 无 `docs/agentic-serving.md`；`docs/architecture.md`、`docs/benchmark-plan.md` 未更新；`asterwynd.example.yaml` 无 `subagents.workflow.serving` 示例。 |
| 8.1 engine 全量 pytest | 已验证 | 117 passed（reviewer 实跑）。 |
| 8.2 asterwynd pytest | 定向已验证 | C 单测 39、subagent 888、A trace/config 107 passed；未跑全仓（夜间预算）。任务未勾。 |
| 8.3 benchmark smoke | **未提交** | 只有 reviewer 的 ad-hoc smoke；仓库无可复现脚本/JSON/MD。 |
| 8.4 OpenSpec strict validate | 已验证 | 30/30 passed。 |
| 8.5 瘦 checker | 已验证 | exit 0。 |
| 8.6 RIR full | 完成 | `proposal.md:94-113` 含 status/reason/questions/findings/design impact。 |
| 9.1 building review | 本报告 | 出口见末节。 |
| 9.2–9.4 spec 同步/归档/PR | 未到收尾阶段 | 应在 review 闭环后执行；非本轮 finding。 |
| 9.5 post-merge 关闭 issue | 未到（已标 post-merge） | `tasks.md:87`。 |

## Findings

### F1 [major] waiting admission 在容量失败前就提交 `admitted_at`/清空 `wait_started_at`，KV 满一次后 starvation guard 与 queue-wait 指标永久失真

- 位置：`/root/code/worktrees/nanoserve-engine/nanoserve/scheduler.py:523-558`（`_schedule_prefill_candidate` 的 `is_waiting` 分支）；调用点 `scheduler.py:346-381`（tier 2）、`scheduler.py:393-412`（tier 3）。
- 失败场景：
  1. KV 已被占满、seq slot 仍可用时，tier 2/3 选中一个 waiting 候选并进入 `_schedule_prefill_candidate`；第 523-534 行先执行 `match_prefix`、`seq.admitted = True`、`seq.admitted_at = now`、观测 `queue_wait_seconds`，并把 `seq.wait_started_at = None`；随后第 541-546 行发现 `cap < 1`（`reclaim_for_capacity` 后仍无空闲块）直接 `return 0`。该请求实际没有被准入，但状态已经被写成“已首次准入”，queue-wait histogram 也已观测一次。
  2. 更严重的是 `wait_started_at` 被永久清空：后续步骤即使 KV 释放、slot 可用，`_waited_s()` 都返回 0（未构造出新的 waiting 区间），`_effective_priority()` 不再 aging、`_is_waiting_emergency()` 永远为 false（`scheduler.py:370-395`）。一个已经等待远超 `starvation_bound_s` 的低优先级无 deadline 请求，只要经历过一次 KV 满的准入尝试，就会失去 emergency 资格；持续 priority-9 流量下可继续无限等待。这与 design D1 的“存在可用 slot、KV 足够且 post-decode budget ≥1 时任何 WAITING 请求在 `starvation_bound_s` 内被选中准入”冲突（容量恢复后条件已满足，但请求的等待时间被抹掉）。
  3. 同一早退路径也影响 chunked off 的原子 prefill：`scheduler.py:547-557` 的 `n < remaining`/`budget < n and out.scheduled` 早退发生在状态提交之后，同样会清空等待/提前记指标。
  4. repo 内无覆盖：现有 capacity 测试 `tests/test_scheduler.py:383-393` 是 slot 满（根本不会进入 waiting admission branch），没有 KV 满时 waiting 候选的回归。
- reviewer 复现（scheduler 级）：`BlockManager(num_blocks=2, block_size=16)` 上一个 running prefill 占满 KV；waiting L（priority 0，`wait_started_at=0`）在 `schedule(now=100.0)`、`starvation_bound_s=9` 下未产生 `ScheduledSeq`，但结果为 `L.admitted=True`、`L.wait_started_at=None`、`L.admitted_at=100.0`、`queue_wait_by_priority['0'].count == 1`；释放 KV 后 L 的 `_is_waiting_emergency(..., now)` 仍为 False。
- 要求修复：
  - 只有真正把序列移入 `running` 且 `n >= 1` 时才设置 `admitted_at`、观测 queue-wait、清空 `wait_started_at`；容量不足或原子 prefill 不满足时保持原 `wait_started_at` 且不观测指标（`match_prefix` 的块状态可以保留，但必须把“prefix matched”与“admitted”语义分开，或在失败时回滚块引用）。
  - 增加回归测试：KV 满 → waiting emergency 尝试失败 → 释放 KV 且持续高优先级流到达 → 断言该请求仍是 emergency/继续 aging、在 bound 内被准入、queue-wait 只在真正准入时观测一次且值覆盖完整等待；另加 chunked off 原子 prefill 失败路径。
- 备注：F1 同时解释了 task 4.3/4.4“首次准入观测”在容量压力下为何不成立，修复时一并补测试。

### F2 [medium] serving 结构优先级缓存不随运行时 `ExecutionPlan` 扩展失效；foreach 展开后的 auto aggregate 节点退化为 base priority

- 位置：`/root/code/worktrees/agentic-serving-schedule/agent/subagent/scheduler.py:693-710`（`_serving_priority_for` 惰性缓存）与 `:2151-2206`（`_expand_plan` 替换 `self._plan` 但不清 `self._serving_priorities`）。
- 失败场景：workflow `planner -> foreach(fan, 20 items) -> collect`，serving 开启。planner 首次 LLM 请求时缓存按声明期 plan 计算 `{planner:3, fan:4, collect:5}`；随后 `_execute_foreach` 调 `_expand_plan("fan", 20)`，运行时插入 `__auto_agg__collect_0_*` 两个 `strategy="llm"` 的 aggregate 节点，并改变 `collect` 的结构位置。缓存未失效，于是：
  - 两个 auto aggregate 节点（会实际发起 LLM run）不在缓存，`_serving_priority_for` 回退到 `base_priority`（默认 0），而按扩展后 plan 它们应为 5；
  - 已声明的 `collect` 仍用旧值 5，而扩展后应为 6。
  reviewer 用同一 spec 直接调用 `serving_plan` 验证：扩展前 `collect=5`；扩展后 `collect=6`、两个 auto 节点=5。该差异会持续到 workflow 结束，使“从 ExecutionPlan 数据边派生 critical-path 优先级”的客户端核心承诺在 foreach 场景下失真。
- 要求修复：在 `_expand_plan` 的两条替换路径都使 `self._serving_priorities = None`（或按 `self._plan` 版本号重算），并为 foreach 展开后的节点 priority 增加测试（含 auto aggregate 与 `collect` 的新值）。

### F3 [medium] C 的“FIFO vs priority_deadline 小规模对比”must-ship 与 benchmark 验收没有落仓，任务 7.1–7.3/8.3 未实现也未标 deferred

- 位置/证据：`tasks.md:65-67,76` 均未勾；`/root/code/worktrees/nanoserve-engine/benchmarks/results/` 只有本 change 之前的 batching/prefix/spec 结果，`scripts/run_benchmarks.py` 未新增调度工况；asterwynd C 分支 diff 不含 benchmark/workload/results；`docs/基准测试报告.md` 无 C 数据。design D10 must-ship 第 9 条与 proposal 验收标准要求固定的 JSON+Markdown、3 次重复取中位、CPU-only/容量饱和边界。
- 用户给出的 smoke 数字（1345→269 ms、deadline met 2–3/3、starvation guard 6–8）在仓库内找不到对应脚本/结果文件，无法从提交物复现。reviewer 的 ad-hoc smoke 只证明方向：in-process FIFO 高优先级 TTFT `[6002,6265,6265] ms`、priority `[772,772,2696] ms`、deadline 3/2/1；scheduler 级持续高优先级流下低优先级请求在 bound=2.0s 时于 2.0s 被准入。方向合理，但“可复现”的验收证据缺失。
- 要求修复（二选一）：补一个仓库内可一条命令运行的 benchmark（可用 A 的 replay/`serving-workload/1`；workload 带 priority/deadline/workflow/node；FIFO 与 priority 各 3 次、固定 seed/温度 0/请求上限；输出 JSON+Markdown，披露 CPU-only/tiny/非生产/容量饱和/p99 小样本/streaming queue-full 分类）；或按 04:00 降级规则显式把 7.1–7.3/8.3 标 deferred 并同步 proposal/design 验收与 PR draft 说明，不能保持“未勾且未说明”。

### F4 [medium] `tasks.md` 与实现状态严重不一致：engine 2.x–4.x 已实现却全部未勾，6.3/6.4/7.x 未实现也未写 deferred 理由

- 位置：`tasks.md:17-44`（2.1–4.6 全部 `[ ]`，但引擎分支已实现并有测试：`nanoserve/{metadata,sequence,engine,async_engine,server,metrics,scheduler}.py` 与 `tests/test_*.py`）；`tasks.md:60-61,65-70`（6.3/6.4/7.1–7.6 未实现，无 deferred 注记）。
- 失败场景：按 AGENTS 的归档点完成度门禁，未勾且无 `(post-merge)` 的任务会直接报红；同时审阅者/收尾者无法区分“已实现未勾”“真 deferred”“遗漏”。即便本轮只做 prototype，也需要在台账上如实反映。
- 要求修复：按实际证据勾选 2.1–4.6（引用引擎文件/测试）与 8.4–8.6；对 6.3/6.4/7.1–7.3 等真正未做的条目写入 deferred 理由与降级边界；不要把已实现项留空。

### F5 [medium] design 明确要求的关键回归测试缺失（3.7、3.8 KV 边界、3.10 N+R/持续流、分流端点字段）

- 位置/缺口：
  - task 3.7：无“KV 耗尽 + victim 位于候选列表中部/前部 → 被抢占序列本步不产生 `ScheduledSeq`/不持有新 block/不同时 running”的测试（现有 `test_scheduler.py:354-381` 只覆盖 pass 1 decode victim）。
  - task 3.8：只有 slot 满边界（`test_scheduler.py:383-393`），缺 KV 满时高优先级 waiting 仍等待的边界。
  - task 3.10：只有单步 `test_scheduler.py:310-336` 与 post-decode budget=1 的单步测试；缺“持续高优先级 waiting 下 running prefill 在 `prefill_progress_interval_steps + R` 步内有 chunk”的多步确定性测试。
  - task 3.2/F2：`test_scheduler.py:294-308` 只有一个高优先级请求，未构造“持续 max-priority + 紧 deadline 流下低优先级无 deadline 请求在 bound 后仍被准入”；reviewer 的 scheduler 复现证明实现可用，但仓内无回归。
  - task 2.1：streaming endpoint 的 priority/deadline 字段未断言（`test_server.py:239-256` 只断言 pin），server 级 50ms 接收延迟锚定测试也缺（只有 engine 级 `test_engine.py:362-385`）。
- 要求修复：补齐上述确定性测试（固定 `now`/回填 `wait_started_at`，不 sleep），并把 F1 的 KV 满回归一并纳入。

### F6 [minor] asterwynd 侧 C 文档未更新；`docs/agentic-serving.md` 不存在，example config 无 serving 段

- 位置：`tasks.md:68-70`；当前 worktree 无 `docs/agentic-serving.md`（A 尚未在该分支落文档），`docs/architecture.md`、`docs/benchmark-plan.md` 无 C 内容，`asterwynd.example.yaml` 无 `subagents.workflow.serving` 示例。
- 失败场景：用户/面试材料无法从文档发现 `subagents.workflow.serving.*`、A/C 双门控、TTL 1ms 近似与容量饱和边界；与 proposal Impact Analysis 的文档面不一致。
- 要求修复：更新上述文档；若依赖 A 的 `docs/agentic-serving.md` 尚未落地，至少在本 change 的文档面写 C 小节并显式标 deferred 依赖。

### F7 [minor] `test_concurrent_siblings_do_not_cross_talk` 不能真正证明跨节点隔离

- 位置：`tests/agent/subagent/test_workflow_serving_metadata.py:219-239`。
- 失败场景：使用钻石图，`a`/`b` 的结构优先级同为 4、deadline 相同；即使两个 run 共享同一个 override 对象，断言仍会通过。真正能暴露串味的场景需要不同 priority/deadline 的并发节点（如不等长图 `b=1` 与 `a=4`），并让 fake LLM 在读取 metadata 时有 await/barrier 以交错。
- 要求修复：把该测试改成不同派生值的并发节点 + 交错读取；现有 `test_enabled_propagates_derived_priority_and_deadline` 可作为补充但不是并发隔离证明。

### F8 [minor] 引擎 README 的测试数与“fcfs 逐位一致”表述已过时/过强

- 位置：`nanoserve-engine/README.md:23` 仍写“51 个单测/集成测试”，同文档 `:166` 写“116 passed”（reviewer 实跑 117）；`README.md:145` 写“默认 `fcfs` 与旧路径逐位一致”，而 `docs/架构与实现.md:258` 已披露“除修复被抢占序列同 step 再次入批的活状态校验”。
- 失败场景：面试/审阅材料自相矛盾；FCFS 的已知例外未在 README 同处披露。
- 要求修复：统一测试数；在 README 的 fcfs 表述中补一句例外（活状态校验 + session pin reclaim）。

### F9 [nit] 指标/分类口径的若干小问题

- `nanoserve_queue_full_total` 在 fcfs 下也会观测（`async_engine.py:107-110`），与 task 4.6“fcfs 下不观测新指标”的措辞不完全一致；`/stats` 的 `metrics.scheduling` 段和 `admitted_at_tracked: True`（`metrics.py:423-433`）在 fcfs 也恒存在。建议在文档中把 queue_full 定义为 policy-independent，或按策略 gate 并同步 task 4.6。
- 流式 in-band queue-full 的 `code` 是数字 `429`（`server.py:544-549`），非流式是字符串 `queue_full`；A 的 `classify_sse_chunk`（`agent/request_trace.py:412-430`）不保留 error code，未来 C benchmark 若要按 `queue_full` 单列，需要扩展 A 或解析 status/message。
- `nanoserve_queue_wait_seconds{priority}` 与 `queue_wait_by_priority` 使用 header 原始 priority 作 label（`metrics.py:234-240,374-376`）；优先级可任意整数，直接暴露给外部客户端会造成 Prometheus label/`/stats` 字典无界增长。建议 label 侧 clamp/分桶（调度仍用原始值）。

## 复验

- run id: `building-agentic-serving-schedule-2026-12-03`（复验轮）
- 时间: 2026-12-03 04:15 CST
- 复验 head：asterwynd `ac3fdf2c`（含 `f1154405` 与 docs-only 的 grill 证据格式提交）；NanoServe `b81497c`（关键修复 `6f869da`、benchmark `914c9ec`；B 修复 `367b251` 与 `/ready` `eb50e45` 一并回归）。
- 复跑结果：
  - NanoServe `python3 -m pytest -o addopts="" -q` → **127 passed**；`python3 -m ruff check .` → **All checks passed**。
  - asterwynd C 三份测试 → **40 passed**；`tests/agent/subagent` 全目录 → **889 passed**；A 的 `test_request_trace/test_serving_metadata/test_config` → **107 passed**。
  - 独立重跑 `scripts/bench_scheduling.py --repeats 1 ... --out /tmp/review-sched`：FCFS 高优先级 p50 **331.64 ms** → priority_deadline **112.59 ms**，两臂 client deadline **4/4**；方向与提交的 3 次中位（高优先级 1737.39/2598.92 → 369.66/445.93 ms）一致，脚本可独立复现（绝对数受 loadavg 影响，脚本/文档已声明）。
  - `OPENSPEC_TELEMETRY=0 npx --yes @fission-ai/openspec@1.4.1 validate --all --strict` → **30/30 passed**；改判 PASS 后重跑瘦 checker（见末节）。
  - 原 F1 复现脚本重跑：KV 满的等待 emergency 不再写 `admitted_at`、不清 `wait_started_at`、不观测 queue-wait；释放 KV 后仍为 emergency 并在真正准入时只观测一次。

| Finding | 状态 | 复验证据 / 残余 |
|---|---|---|
| F1 [major] waiting 准入提前提交 | resolved | `nanoserve/scheduler.py:520-570`：`admitted_at`/`wait_started_at=None`/queue-wait 观测移到容量分配成功之后；KV 满与 chunked off 原子 prefill 两条早退路径不再提交。回归 `tests/test_scheduler.py:405-486`（两次 KV 满尝试保持 aging/emergency、指标为空；恢复后 p50=完整等待）。reviewer 原复现脚本确认状态恢复。 |
| F2 [medium] serving 优先级缓存不失效 | resolved | `agent/subagent/scheduler.py:659-660,2167-2170` 在 spec setter 与 `_expand_plan` 两条替换路径清空缓存；回归 `tests/agent/subagent/test_workflow_serving_metadata.py:246-...` 断言展开后 `collect=6`、两个 auto aggregate=5、planner=3、fan=4；测试通过。 |
| F3 [medium] benchmark/must-ship #9 缺失 | resolved | 引擎 `914c9ec` 提交 `scripts/bench_scheduling.py` 与 `benchmarks/results/scheduling.{json,md}`（3 runs/臂、raw runs、命令、loadavg、边界）；JSON 中位数与 tasks 7.2、`docs/benchmark-plan.md` §17、design `Benchmark Evidence` 一致。reviewer 独立重跑脚本方向一致。 |
| F4 [medium] tasks 与实现状态不一致 | resolved | 引擎 2.x–4.x、7.1–7.4、8.1/8.3/8.4/8.6 已按交付证据勾选；6.3/6.4 保持未勾并写明具体 deferred 边界（in-process benchmark 不覆盖 HTTP header 跨仓路径 / 不读取 A `serving-workload/1`）；8.2/8.5、9.x 为收尾前待办并写明原因，台账可解释。 |
| F5 [medium] 关键回归测试缺失 | resolved | 3.7 `tests/test_scheduler.py:487-518`（同 step 抢占不重复入批）；3.8 KV 满 `:520-534`；3.10 N+R 进度界 `:558-...` 与持续 max-priority 流 `:536-556`；流式 metadata `tests/test_server.py:340-366`；server 接收锚点注入 50ms `:367-401`。均通过。 |
| F6 [minor] asterwynd C 文档 | partial（minor） | `docs/architecture.md` 新增 C 小节；`docs/benchmark-plan.md` 新增 §17（命令、数字、边界）；`docs/agentic-serving.md` 仍由 A 的一页纸承载（tasks 7.5 已写明归属）；`asterwynd.example.yaml` 仍未加 serving 示例。 |
| F7 [minor] 并发隔离测试过弱 | resolved | `test_workflow_serving_metadata.py:224-...` 改为不等长图（a=4/b=1 不同值），fake LLM 内 `await asyncio.sleep(0.01)` 强制交错；通过。 |
| F8 [minor] README 过时/过强表述 | resolved | `nanoserve-engine/README.md:23,119,161` 已更新为 127；`:145` 改为“保留旧循环；仅修复被抢占序列同 step 再次入批与 pin reclaim（无 pin no-op）”；`docs/基准测试报告.md:208-219` 新增调度结果。 |
| F9 [nit] 指标/分类口径 | partial（nit） | queue-wait priority label 已 clamp `[-100,100]`（`nanoserve/metrics.py:371-378`）；`queue_full` 仍为 policy-independent、`admitted_at_tracked` 仍恒为 true、流式 in-band code 仍为 `429` 且 A 的 SSE 分类不保留 code；已记录，不阻塞。 |

复验残余 minor/nit（不影响 PASS）：

- benchmark `_to_markdown` 固定写“3 次重复取中位”，即使用 `--repeats 1` 重跑也如此（仅展示文案；提交产物确为 3 次）；17.2 未在表格展示 goodput/分 priority queue-wait（raw queue-wait 在 JSON 中），且两臂 deadline 均 4/4，deadline 达成率不是区分项——文档已声明只支持机制方向。
- benchmark 为 in-process closed-loop（不经 HTTP header/真实客户端），6.3/6.4 已显式 deferred 并写明边界；真实跨仓 header 联调与 A `serving-workload/1` replay 留待后续。
- 3.7 回归的 victim 按 priority 排序位于末位（物理 running 中部），并非字面“候选列表中部/前部”；该测试仍覆盖被抢占后后续候选处理不重复入批，作为残余 minor 登记。
- `docs/agentic-serving.md` 与 example config 仍未落地（A 归属）。

## 闭环出口

PASS

复验结论：首轮 F1–F5 五个 medium+ 均已修复并由代码/测试/benchmark 证据验证；复验未发现新的 medium+。剩余 F6/F9 与 benchmark/3.7 的残余均为 minor/nit，已登记；6.3/6.4 的 deferred 边界、8.2/8.5/9.x 的收尾待办均已明确。NanoServe 127 passed + ruff clean；C 测试 40 passed；subagent 889 passed；OpenSpec 30/30；benchmark 可独立复现。瘦 checker 在改判 PASS 后重跑通过（见复验命令）。
