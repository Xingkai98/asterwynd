# Tasks: workflow-aware 优先级与 deadline 调度（agentic-serving-schedule）

> 依赖 A（`agentic-serving-bench/2026-12-03`）的 `x-asterwynd-*` 契约、`RequestMetadata` 与唯一传输门控 `serving.emit_metadata_headers`。引擎改动在 `Xingkai98/nanoserve` 的 `agentic-serving-engine/2026-12-03` 分支；本仓只承载客户端契约、测试与文档。所有实现任务测试先行（TDD），默认关闭路径必须零漂移；**C 不得新增第二条 header 路径**。
>
> **实现与交付归属（2026-12-03 benchmark 落地后更新）**：本仓负责客户端契约与文档（5.x、6.1/6.2、7.5/7.6）。引擎任务 2.x–4.x、7.1–7.4、8.1/8.3 由 nanoserve 仓 `agentic-serving-engine/2026-12-03` 交付：`6f869da`（F1 修复 + 3.7/3.8/3.10/2.1 等缺失回归）、`914c9ec`（调度/缓存 benchmark 与文档）；引擎全量 **127 passed**、ruff clean。Benchmark 产物为 nanoserve `benchmarks/results/scheduling.json` / `scheduling.md`（命令与数字见 7.x 与 `docs/benchmark-plan.md` §17）。仍 deferred：6.3（跨仓 fake client → HTTP 联调）与 6.4（A `serving-workload/1` 真实 workflow replay）；证据以引擎分支为准。

## 1. 立项与设计

- [x] 1.1 写 `proposal.md`（Change Type / Why / What Changes / Capabilities / 非目标 / RIR / Impact Analysis / 验收标准）。
- [x] 1.2 写 `design.md`（scheduler 策略、TTL 时钟、prefill 候选与 victim、admission、结构优先级、config gating、metrics、测试策略、prototype 边界、must-ship/deferred、A rebase）。
- [x] 1.3 独立 grill（`reviews/grill-design.md`）完成，Open Questions 由用户预授权按推荐答案收敛并记录 `## User Confirmation`。
- [x] 1.4 按 canonical `x-asterwynd-*` 契约修正 grill 中较早的 `x-nanoserve-*` 命名与 priority 默认值（1→0），并在 design 记录 TTL=0 冲突的解决方式（过期发 1 ms 近似）。
- [x] 1.5 设计对抗审阅首轮：`reviews/grill-adversarial.md` 已产出，verdict = BLOCKED（F1 blocker + F2/F3 major + F4–F12 medium + F13–F18 minor）；不修改 `reviews/grill-design.md`。
- [x] 1.6 按 F1–F18 修复 proposal/design/tasks/spec deltas；复验新增 F19（running prefill 被高优先级 waiting 饿死 token budget），已加 progress guard；复验新增 F20（tier-1 无上限饿死 waiting emergency），已加 tier-1 预算上限与 waiting 1-token 预留。
- [x] 1.7 独立复验至 `PASS`（修复映射见 design 的 `## Adversarial Review Fixes`）；未 PASS 不得作为写码许可。

## 2. NanoServe：metadata 契约与接收锚点（TDD）

> **引擎归属（nanoserve，已交付）**：2.1–2.6 由 `agentic-serving-engine/2026-12-03` 交付（`6f869da` 补齐 streaming metadata/接收锚点测试；`eb50e45` 核验 `nanoserve/metadata.py`、`engine.py`、`async_engine.py`、`server.py`；全量 127 passed）。本仓按引擎分支证据勾选；跨仓联合 conformance 仍见 6.3。

- [x] 2.1 先写失败测试：两个 endpoint（streaming + non-streaming）携带 `x-asterwynd-priority` / `x-asterwynd-deadline-ms` / `x-asterwynd-workflow-id` / `x-asterwynd-node-id` 时，`Sequence` 字段正确；缺省/0 deadline 为 `None`；负 priority 合法保留；格式非法 header 按缺省值 + 诊断处理，**不返回 4xx/5xx**；负 deadline 按无 deadline + 诊断处理。
- [x] 2.2 写失败测试：metadata 经 `AsyncLLMEngine.generate` → `LLMEngine.add_request` 透传；现有无 metadata 调用签名保持兼容。
- [x] 2.3 先写测试再实现 server 接收锚点：middleware 在 tokenization 前记录 `received_monotonic` 并随请求传入 engine；注入 50 ms 接收/分词延迟时，`deadline_at` 必须早于 `arrival_time + TTL`；直接 engine 调用回退 `arrival_time`。
- [x] 2.4 实现 `Sequence` 的 priority/deadline/`received_at`/workflow/node 字段（安全默认）、`add_request` 可选参数、async engine 透传。
- [x] 2.5 实现 server header 容错解析（读取原始 string header 后自行解析，不用强类型 `Header(int)`；`x-asterwynd-*` 常量集中处，供 conformance test 引用）；不实现 body alias，不新增第二条 header 路径。
- [x] 2.6 写 conformance 测试：header 名、默认值、priority 可负且方向（越大越紧急）、deadline 非负相对 TTL、非法/缺失诊断语义与 A 的 `from_headers()` 一致。

## 3. NanoServe：调度策略、公平兜底与 FCFS 零漂移（TDD）

> **引擎归属（nanoserve，已交付）**：3.1–3.10 由引擎分支交付（`nanoserve/scheduler.py`、`config.py`、`tests/test_scheduler.py`；`6f869da` 补齐 3.7 同 step 抢占、3.8 KV 满、3.10 `N+R` 进度界与持续 max-priority 流 starvation guard 回归）。review 另做 300 组 FCFS 差分，0 mismatch；全量 127 passed。

- [x] 3.1 先写 FCFS 快照回归：10 个混合 prompt 长度请求的调度序列与改动前逐项相等；默认配置 preemption 计数/顺序不变。
- [x] 3.2 先写 `priority_deadline` 失败测试：高 priority 先准入；同 priority 早 deadline 先；**queue-wait aging**（不是 arrival/residency）让低 priority 在有限等待后追上；负 priority 排序低于 0；deadline 过期提升；**持续 max-priority + 紧 deadline 流下，低 priority 无 deadline 请求等待超过 `starvation_bound_s` 后仍被准入**（固定 `now`，不 sleep）。
- [x] 3.3 实现 `SchedulerConfig` 新字段与校验（`scheduling_policy`、`aging_interval_s`、`max_priority` 0–9、`starvation_bound_s`、`prefill_progress_interval_steps >= 1`、`0 < progress_guard_budget_ratio <= 1`）；fcfs 保留原循环代码路径。
- [x] 3.4 实现 `Scheduler.schedule(now: float | None = None)` 的注入点、`wait_started_at`/`waited_s`、有效优先级与排序 key 纯函数（含 starvation emergency 桶）；running 序列不参与 aging。
- [x] 3.5 先写测试再实现：pass 2/3 合并的 prefill 候选排序（running prefill + waiting），decode 仍严格先于任何 prefill；**每个候选做活状态校验，本步 `out.preempted` 中的序列不得再被调度**；排序三档 = running-prefill progress-emergency → waiting emergency → priority/EDF；chunked on/off 不变式分开（on ⇒ `num_batched_tokens <= budget`；off ⇒ 单个原子 prompt 可超 budget 一次、`max_num_seqs` 不超、既有原子顺序/超发上限不变）。
- [x] 3.6 先写测试再实现 priority-aware victim：只在既有抢占路径改变 victim 选择（最低有效优先级，同档取最新）；running 无 aging；fcfs 仍 `reversed(running)`。
- [x] 3.7 写抢占同一步回归：构造 KV 耗尽且 victim 位于候选列表中部/前部，断言被抢占序列本步不产生 `ScheduledSeq`、不持有新 block、不同时在 running，只在下一步 waiting 中参与。
- [x] 3.8 写容量边界测试：`max_num_seqs=1` 且低优先级 running 时高优先级 waiting 仍等待；KV 满同理；确认 v1 不主动抢占并在报告披露。
- [x] 3.9 写负向测试：非法策略值/非正 aging interval/越界 `max_priority`/非正 `prefill_progress_interval_steps`/越界 `progress_guard_budget_ratio` 被拒绝；fcfs 下携带 priority/deadline header 的行为与无 header 完全一致。
- [x] 3.10 先写确定性测试再实现 running-prefill progress guard 与 tier-1 预算上限：低优先级已准入 prefill 进入 progress-emergency，同时构造每步到达的高优先级 waiting 与一个越过 `starvation_bound_s` 的 waiting emergency；断言同一步 (a) waiting emergency 至少分到 1 token 并被准入，(b) tier-1 消费 ≤ `min(max(1, floor(budget*ratio)), budget-1)` 且至少一个 running prefill 有 chunk，(c) normal priority/EDF 候选不越过 waiting emergency，(d) budget/`max_num_seqs` 不变式不破；再用 post-decode budget=1、decode 吃满 budget、chunked off 原子 prefill 三个构造断言边界（waiting 优先 / 无进度保证 / 原子 prefill 不保证当步准入），并记录 trade-off。

## 4. NanoServe：deadline 与指标（TDD）

> **引擎归属（nanoserve，已交付）**：4.1–4.6 由引擎分支交付（`nanoserve/engine.py`、`metrics.py`、`server.py`、`tests/test_engine.py`、`tests/test_metrics.py`；`6f869da` 修复 review F1 的 KV 满提前提交 `admitted_at`/清空 `wait_started_at`，补 queue-wait 一次性与 priority label clamp；全量 127 passed）。

- [x] 4.1 先写失败测试：相对 TTL 按 `received_monotonic + ttl/1000` 换算 deadline；TTL 递减与 1 ms 近似语义（立即调度时可能不判过期）；过期请求不拒绝、不 429、继续完成。
- [x] 4.2 实现 `deadline_at`、过期提升与 `deadline_expired_reported`（只在 WAITING 首次计数）。
- [x] 4.3 先写测试再实现 `admitted_at` 与 `wait_started_at`：`admitted_at` 只在首次准入写、`reset_for_recompute()` 不清；queue-wait histogram 只观测一次且不含运行后重准入；aging 的 wait 在重准入时重置。
- [x] 4.4 实现指标：`nanoserve_queue_wait_seconds{priority}`、`deadline_evaluated_total` / `deadline_met_total` / `deadline_miss_total` / `deadline_expired_total` / `queue_full_total` / `scheduling_policy_info`；`/stats` 输出分 priority 的 count/p50/p99/max 与 starvation guard 次数。
- [x] 4.5 写测试锁定分母与 queue-full：无 deadline 请求不进入 evaluated；abort/无首 token 不进入分母；非流式 HTTP 429 与流式 HTTP 200 + in-band `queue_full` 分别计数，不混入 SLO 分母。
- [x] 4.6 写测试确认 fcfs 下不观测新指标、不改变现有 `/metrics`/`/stats` 既有字段。

## 5. Asterwynd：结构优先级与 A metadata 填充（TDD）

- [x] 5.1 先写纯函数测试：钻石图（A/B 优先级相同、collect 更高）、不等长分支（off critical path 更低）、route 目标节点作为新数据子图根、route 控制边不计入、route 环有界不发散。
- [x] 5.2 实现 `agent/subagent/serving.py`：`upstream_depth`（无数据入边节点为根）/ `downstream_hops` / `slack_proxy` / `structural_score` / priority 推导（hop-count，不做时长预测）。
- [x] 5.3 先写配置测试再实现 `subagents.workflow.serving.*`：默认 disabled；合法值解析；越界/非法值 fail fast；`critical_bonus + depth_cap <= 9`；明确 `enabled` 只控制派生/填充，不控制 header 传输。
- [x] 5.4 先写 ContextVar 测试再实现：`_launch_run` 在既有身份旁设置 serving priority/deadline，finally reset；并发子 agent 不串味；无 workflow 不设置。
- [x] 5.5 先写 A 集成测试再实现：C 只把 workflow 派生字段填入 A 的 `RequestMetadata`/ContextVar；**不直接在 `OpenAILLM` 加 header**；A 门控真值表（A off/C on、A on/C off、both on、both off）全部符合 A 契约。
- [x] 5.6 实现 workflow start monotonic 与 deadline TTL 逐请求重算（剩余 <= 0 发 1 ms 近似）；不修改 `deadline_s` / `critical_path_s`。
- [x] 5.7 写 conformance 测试：asterwynd 常量与 NanoServe 侧一致；C `enabled` 不等于 header 发射；`RequestMetadata` 对齐在 A 落地后补齐。（本仓已锁定 canonical header 名与门控真值表；**跨仓联合 conformance 见 6.3，deferred 到引擎侧**。）

## 6. 跨仓集成与 A rebase

- [x] 6.1 rebase 到 `agentic-serving-bench/2026-12-03`（若 A 已推送）；A 未就绪则记录事实并保持 draft 计划。
- [x] 6.2 与 A 对齐 `RequestMetadata`/`emit_metadata_headers`：C 只填充字段，冲突以 A 的 helper 为准；跑双侧 conformance。
- [ ] 6.3 写 fake client → NanoServe tiny 的跨仓集成测试：A 门控 + C 派生后 metadata 经 header 进入调度器；FIFO vs priority 的排序差异可断言。（**deferred，边界**：引擎已交付的 `scripts/bench_scheduling.py` 是 in-process closed-loop，不经过 HTTP header/真实客户端；A 门控 + C 派生 → header → 引擎调度的跨仓联调仍未做，C 侧暂由门控真值表与 ContextVar 隔离测试锁定客户端契约。）
- [ ] 6.4 若 A 的 replay 已就绪：接入 `serving-workload/1` 的 workflow workload；未就绪则把真实 workflow replay 标 deferred，保留 fake/小规模数据。（**deferred，边界**：引擎 benchmark 使用内置 closed-loop workload，不读取 A 的 `serving-workload/1`；A 的 schema 已支持 workflow/node/priority/deadline，真实 workflow replay 留作后续联调，不再声称由本 change 覆盖。）

## 7. Benchmark 与文档

- [x] 7.1 新增/补齐 priority/deadline workload：**由 nanoserve 引擎分支交付** @ `914c9ec`：`scripts/bench_scheduling.py`（closed-loop 12 请求、seed=400、repeats=3、threads=2、temperature 0；每 3 个 1 个 priority=9 + deadline_ms=3000）；C 不复制 workload，链接脚本与产物。
- [x] 7.2 跑 FIFO vs `priority_deadline` 的小规模对比：**引擎分支交付** @ `914c9ec`（3 次重复中位）。高优先级 TTFT p50/p99：FCFS **1737.39/2598.92 ms** → priority_deadline **369.66/445.93 ms**；低优先级 **2081.73 → 1539.91 ms**；整体 1737.39/3082.08 → 1311.17/2443.27 ms；client deadline met **4/4 两臂**；starvation guard **0 vs 1**；preemptions/queue_full 均 0。
- [x] 7.3 输出 JSON + Markdown：**引擎分支交付** @ `914c9ec`：nanoserve `benchmarks/results/scheduling.json` / `scheduling.md`（含 raw runs、样本数、loadavg 11.85、命令）。边界如实披露：CPU-only tiny 随机权重、n=12（p99 接近最大值、高方差）、非生产调度器、容量饱和未构造；C 在 `docs/benchmark-plan.md` §17 链接并引用数字。
- [x] 7.4 更新 nanoserve `README.md` / `docs/架构与实现.md` / `docs/基准测试报告.md`：**引擎分支交付** @ `914c9ec`（测试数更新为 127、C 调度/缓存小节与 benchmark 结果；fcfs 例外已披露）。
- [x] 7.5 更新 asterwynd `docs/agentic-serving.md`（C 小节）、`docs/architecture.md`、`docs/benchmark-plan.md`；若 A 已建 one-pager，补 C 的 bullet 与边界。**本仓已更新** `docs/architecture.md`（Workflow-aware serving metadata 小节）与 `docs/benchmark-plan.md` §17（链接 nanoserve JSON/MD + 实际数字）；`docs/agentic-serving.md` 仍由 A 的一页纸承载，本分支不重复创建。
- [x] 7.6 文档检查：canonical header、A 单一门控、TTL=0/1 ms 近似、TTFT deadline、容量饱和边界、must-ship/deferred、`deadline_s`/`critical_path_s` 不复用已写入 design D2/D6/D10 与 `docs/benchmark-plan.md` §17；`docs/architecture.md` 交叉引用。

## 8. 验证

- [x] 8.1 NanoServe：`python3 -m pytest -q` 全绿；定向调度器/server/metrics 测试全绿。（**引擎分支交付**：`6f869da`/`914c9ec` 后全量 **127 passed**、ruff clean；协调者/引擎侧核验。）
- [ ] 8.2 Asterwynd：`uv run pytest -q`（或最小 venv `python3 -m pytest`）全绿；新增纯函数/配置/ContextVar/门控/transport 测试全绿。（**定向已绿**：`tests/agent/subagent` 889 passed；A `test_request_trace`/`test_serving_metadata`/`test_config` 亦通过；全量留 PR 前跑。）
- [x] 8.3 运行 benchmark smoke：nanoserve tiny 模型 FIFO vs priority_deadline 各 1 次小规模跑通并产出 JSON/MD；确认无回归。（**引擎分支交付** @ `914c9ec`：`scripts/bench_scheduling.py` + `benchmarks/results/scheduling.{json,md}`；3 次重复、无 queue_full/preemption 回归；数字见 7.2。）
- [x] 8.4 `npx --yes @fission-ai/openspec@1.4.1 validate --all --strict` 通过。
- [ ] 8.5 `python3 scripts/check_openspec_artifacts.py --base-ref origin/master --require-base`（或仓库等价命令）通过；清理 Impact Analysis 的 `unknown`/`TBD`。（当前仅因 `building-review.md` 出口为 CHANGES_REQUESTED 而报错；修复推送后需独立复验改判 PASS 再重跑。）
- [x] 8.6 确认 RIR 为 `full` 且 status/reason/questions/findings/design impact 完整，未把本地参考仓库路径写成项目依赖。

## 9. PR 收尾

- [ ] 9.1 独立实现审阅闭环（`/review-loop`）：产出 `reviews/building-review.md` 与 witnessloop 形态 manifest，`## 闭环出口` 为 `PASS`；medium+ 全修。（首轮 review 为 CHANGES_REQUESTED：F2 缓存失效与 F7 回归已在客户端修复；F3 的 benchmark 已由引擎分支 `914c9ec` 交付并链接到 7.x/`docs/benchmark-plan.md` §17；F4 台账已按引擎交付证据与实际 deferred 边界对齐；待独立复验改判 PASS。）
- [ ] 9.2 同步三份 spec delta 到 `openspec/specs/{subagents,multi-agent-collaboration,configuration}/spec.md`，并在 `workflow-events.jsonl` 追加对应 `current_spec_synced` 事件（受保护路径）。
- [ ] 9.3 归档 change 到 `openspec/changes/archive/2026-12-03-agentic-serving-schedule/`；从 `docs/openspec-change-backlog.md` 移除并追加 `backlog_updated` 事件；同步并行开发批次。
- [ ] 9.4 推 `agentic-serving-schedule/2026-12-03` 分支，创建 stacked PR（base 先指向 A 分支，A 合入后回落 `master`）；描述含目标、设计、测试、benchmark、边界与 issue 链接。
- [ ] 9.5 (post-merge) PR 合入后给 issue #343 添加完成说明 comment 并关闭。
