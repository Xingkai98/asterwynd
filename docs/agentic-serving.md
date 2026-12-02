# Agentic Serving：从 Agent 负载到推理引擎的端到端证据链

本文档是 Agentic Serving 能力线的总入口，覆盖 A/B/C/D 四个 OpenSpec change 与两个仓库：

- **asterwynd**（`https://github.com/Xingkai98/asterwynd`）：Agent 运行时侧。负责请求元数据契约、稳定前缀指纹、请求级 trace、chat-only workload 与 open-loop replay。
- **NanoServe**（`https://github.com/Xingkai98/nanoserve`）：推理引擎与网关侧。负责 session-aware prefix cache（B）、workflow-aware 调度（C）与前缀感知多副本路由（D）。

四个 change 的跟踪 issue 分别为 [#341](https://github.com/Xingkai98/asterwynd/issues/341)（A）、[#342](https://github.com/Xingkai98/asterwynd/issues/342)（B）、[#343](https://github.com/Xingkai98/asterwynd/issues/343)（C）、[#344](https://github.com/Xingkai98/asterwynd/issues/344)（D）。实现已分别提交在 asterwynd 的四个分支与 NanoServe 的两个分支上；**PR 尚未发起，合入路径与最终文件位置以 PR 为准**。

> **统一口径**：所有数字均为 **CPU-only、tiny/随机权重模型、固定 seed、同机相对机制对比**。A 是 n=4 的协议证据，不是引擎收益；B/C/D 是相对机制对比，不是 GPU 或生产环境声明。本文不包含 kernel、量化或 GPU 收益结论。

## 0. 一分钟总览

| 层 | change | 仓库 / 分支 | 交付 | 已提交证据 |
|---|---|---|---|---|
| A 契约 + trace/replay | `agentic-serving-bench` | asterwynd `agentic-serving-bench/2026-12-03` | `x-asterwynd-*`、`serving-trace/1`、`serving-workload/1`、open-loop replay、arrival-based 指标 | `benchmarks/results/serving_2026-12-03/` |
| B 会话感知前缀缓存 | `agentic-serving-cache` | asterwynd `agentic-serving-cache/2026-12-03` + NanoServe `agentic-serving-engine/2026-12-03` | session pin lease、TTL/cap/priority 回收、session 级 prefix epoch + write-ahead | `benchmarks/results/session_cache.{json,md}` |
| C workflow-aware 调度 | `agentic-serving-schedule` | asterwynd `agentic-serving-schedule/2026-12-03` + NanoServe `agentic-serving-engine/2026-12-03` | DAG 结构优先级、priority/deadline 调度、aging + starvation guard | `benchmarks/results/scheduling.{json,md}` |
| D 前缀感知路由 | `agentic-serving-route` | asterwynd `agentic-serving-route/2026-12-03` + NanoServe `agentic-serving-engine-router/2026-12-03` | 独立 router、rendezvous + session 粘性、负载兜底、提交窗口重试、SSE 透传 | `benchmarks/results/router_2026-12-03.{json,md}` |

能力关系：

```text
A: asterwynd 客户端契约 + trace + replay（底座）
   │  同一组 x-asterwynd-* 请求头
   ├── B: NanoServe session pin + prefix epoch（KV 复用）
   ├── C: NanoServe priority/deadline 调度（TTFT 关键路径）
   └── D: NanoServe router（多副本前缀亲和）
```

架构图见 [`docs/figures/agentic-serving.svg`](./figures/agentic-serving.svg)。面试 one-pager 见 [`docs/interview-script/agentic-serving.md`](./interview-script/agentic-serving.md)。

## 1. 端到端架构

```text
┌──────────────────────────── asterwynd ────────────────────────────┐
│ AgentLoop / ContextBuilder / WorkflowScheduler                    │
│   ├─ StablePrefixPlan ──────────────► x-asterwynd-prefix-group    │
│   ├─ MetadataOverrides（B epoch / C priority+deadline）           │
│   ├─ serving-trace/1（默认关闭，send-based service latency）       │
│   └─ benchmark-serving：serving-workload/1 + open-loop replay      │
└───────────────────────────────┬───────────────────────────────────┘
                                │ HTTP /v1/chat/completions
                                │ + x-asterwynd-*（配置门控）
                                ▼
┌──────────────────── NanoServe router（D，独立进程）───────────────┐
│ session 粘性 LRU → prefix-group rendezvous → 负载兜底              │
│ 提交窗口预读/重试（≤2 次）→ SSE 原样转发 → 断开传播 abort          │
└───────────────────────────────┬───────────────────────────────────┘
                 ┌──────────────┴──────────────┐
                 ▼                             ▼
      ┌────────────────────┐        ┌────────────────────┐
      │ NanoServe replica  │        │ NanoServe replica  │
      │ B: prefix cache +  │        │ B: prefix cache +  │
      │    session pin     │        │    session pin     │
      │ C: priority/       │        │ C: priority/       │
      │    deadline 调度   │        │    deadline 调度   │
      └────────────────────┘        └────────────────────┘
```

四个层次各自回答不同问题：

1. **客户端契约与观测（A）**：每条 LLM 请求是谁发的、属于哪个 session/workflow/node、稳定前缀是什么、TTFT/ITL/usage/错误如何。
2. **回放与测量（A）**：同一 workload 能否以 open-loop 方式复现到达序列，并把排队与引擎服务时间分开。
3. **路由（D）**：多副本下如何让同一 session / 稳定前缀尽量落到同一副本，同时在热点时兜底。
4. **引擎机制（B/C）**：副本内如何保留多轮前缀（B），以及如何让 TTFT 关键节点优先获得 prefill 容量（C）。

## 2. Canonical `x-asterwynd-*` 契约

所有请求元数据走可选 HTTP header；A 是唯一客户端生产者，B/C/D 只消费，不得另起 `x-nanoserve-*` 主契约。引擎对缺失值取默认、对非法值取默认并记录诊断，**不得因此返回 4xx/5xx**。

| Header | 类型 | 缺省 | 生产者 | 消费方与语义 |
|---|---|---|---|---|
| `x-asterwynd-session-id` | string ≤128 | 省略 | A（稳定 root session） | B 的 pin/epoch 键；D 的粘性键 |
| `x-asterwynd-prefix-group` | `sha256:<64 hex>` | 省略 | A（`StablePrefixPlan`） | B 的 lease 键；D 的 rendezvous key |
| `x-asterwynd-prefix-epoch` | 非负 int | 省略（按 0） | B（root 独占写） | B 释放低 epoch lease |
| `x-asterwynd-workflow-id` / `x-asterwynd-node-id` | string ≤128 | 省略 | A（subagent ContextVar） | C 归因；D 原样转发 |
| `x-asterwynd-priority` | int（可负） | 省略（按 0） | C（DAG 派生） | C 排序与 aging |
| `x-asterwynd-deadline-ms` | 非负 int | 省略（无 deadline） | C（workflow 剩余时间） | C 的 TTFT deadline TTL |
| `x-request-id` | string ≤128 | loop 生成 | A（仅 metadata 开启时发送） | 全链路关联；router 不覆盖已有值 |

关键语义：

- **显式 sentinel**：`prefix_epoch` / `priority` / `deadline_ms` 是 nullable。`null` = 未设置（省略 header），整数（含 `0`）= 显式设置（发送 header）。客户端不会把「未设置」归一成 0 再发送。
- **唯一传输门控**：`serving.emit_metadata_headers`（默认 `false`）。C 的 `subagents.workflow.serving.enabled` 只控制是否把 workflow 派生值填入 A 的 `RequestMetadata`，**不控制 header 传输**，两者是 AND 关系。门控关闭时请求 body/headers 与基线逐字节一致。
- **per-request 传播**：`MetadataOverrides` 是 run/orchestration scope ContextVar，由 B/C 在 run 开始 set/reset；`AgentLoop._call_llm` 只读取快照并合并，不 reset。并发子 agent 共享同一 LLM 实例时互不串味。
- **多生产者合并**：B（epoch）与 C（priority/deadline）各自设置不同字段时，SHALL 使用 `update_metadata_overrides(...)` 做读-合并-写，而不是整体 `set_metadata_overrides(MetadataOverrides(...))`，否则会清掉对方的字段。`AgentLoop._call_llm` 只读取快照并合并，因此同一 run 的第 2..N 次请求不会丢值。
- **稳定 root session**：根 `AgentLoop.run(session_id=...)` 设置一次并由子 agent 继承；子 agent 不得用 process-local `subagent_id` 冒充 serving session。

### 2.1 StablePrefixPlan / prefix_group

`prefix_group` 是对**实际 outbound payload** 的文本级 canonical JSON hash，不依赖 tokenizer，也不从 Anthropic `CachePlan` 反推（`CachePlan` 是 cache_control 断点位置，selector-on 时 `stable_system_block_count` 为 0，且 OpenAI 路径根本不计算）。

- 输入：`model`、leading system 段、稳定 tools。
- leading system：messages 开头到第一个非 system 消息之前；string content 纳入；list 中 `TextBlock.cache=true` 纳入；非 text block 用 block digest 防碰撞。
- tools：selector 关闭时取全部 outbound tools；开启时取 outbound 顺序中 `selector._stable` 的连续前缀，并显式记录 `selector_enabled=true`（即使稳定 tool 数为 0）。
- canonical JSON：UTF-8、`sort_keys=true`、separators `(",", ":")`、`ensure_ascii=false`；`prefix_group = "sha256:" + sha256(bytes).hexdigest()`。
- 无稳定 system 且无稳定 tools 时为 `null` 并省略 header。同一 outbound payload 在 Anthropic/OpenAI 路径得到同一 hash。

### 2.2 配置示例

```yaml
serving:
  trace_enabled: false          # 默认关闭：不安装 sink、不写 JSONL
  trace_max_bytes: 10000000     # 每个 task 的 serving_trace.jsonl 上限
  emit_metadata_headers: false  # 默认关闭：请求逐字节不变
```

B/C 不新增平行开关；C 的 workflow 派生配置（默认关闭）只影响填入 `RequestMetadata` 的值。

## 3. A：请求级 trace 与 replay

### 3.1 `serving-trace/1`

独立 append-only JSONL：benchmark 路径为 `<run_dir>/tasks/<task_id>/serving_trace.jsonl`，不扩展现有 `trace.json` 的 schema 1.1。默认关闭。

双层插桩：

- `AgentLoop._call_llm`：请求身份、iteration、model、stream、`StablePrefixPlan`、metadata、总延迟、tool 汇总、最终状态（ok/error/timeout/cancelled）。
- `OpenAILLM` SSE：每次 HTTP attempt、首个语义输出 delta、后续语义 delta 时间、chunk 数、usage 的 cached tokens、HTTP 200 顶层 `error` 帧。

计时口径（trace 是 **send-based service latency**，不是 SLO）：

- `ttft_from_send_ms` = 首个语义输出 delta − attempt 起点；`total_ms` = 请求发出 → 流结束。
- 首个语义 delta：`content` / `reasoning_content` 非空，或 `tool_calls` 的 `id`/`name`/`arguments` 非空；role-only、空 delta、finish-only、usage-only 不算。
- ITL = 相邻语义 delta 间隔（per-request 摘要 p50/p95/p99）；TPOT 优先用 usage 的 output tokens，usage 缺失时用 delta 数量并标 `tpot_source`；usage 存在但 `output_tokens<=1` 时 TPOT 为 `null`，不回退。
- 非流式：`ttft=null` + `unavailable_non_streaming`；provider 未插桩：`unavailable_provider_not_instrumented`；无语义 delta：`unavailable_no_semantic_delta`；SSE 顶层 `error` 帧记 `status="error"`、`error_type="sse_error_frame"`，provider 的 `error.type` 保留在 `provider_error_type` 诊断字段，不伪造 TTFT。
- `cache_read_tokens` 只来自 provider usage；provider 报告的 `0` 是有效值（尤其 Anthropic 的 `cache_read_input_tokens`），字段缺失才是 `null` + `cache_source="unavailable"`，不写 0；不改 `Usage`/cost ledger。
- 异常隔离：observer/sink 异常全部吞掉并计数；`CancelledError` 在 finally 补 `status="cancelled"` 后继续抛；超 `trace_max_bytes` 停止写并落 `.truncated`，run 级聚合 `serving_trace_truncated`。

B 在 trace 上追加 `serving_session_id` 与 `metadata_emitted`，用于区分 run/session 身份与真实发射的 serving session；trace→workload 导出仅在 `metadata_emitted=true` 时使用该 session。

### 3.2 `serving-workload/1`（chat-only）

- 顶层必填 `schema_version` / `name` / `seed` / `defaults` / `requests`；`slo` 可选（`ttft_ms` / `tpot_ms` / `e2el_ms`）。
- 每个 request 必填 `id` / `arrival_ms` / `messages`；metadata 字段逐项校验（ASCII、长度、`sha256:<64 hex>`、非负范围）。
- loader 显式拒绝 `tools` / `tool_calls` / `tool_choice` / `role="tool"` / 非字符串 content / `stream=false`；不静默降级。
- 资源上限：请求数 ≤32（显式放宽 ≤64）、单请求 prompt ≤8192 bytes、`max_tokens` ≤64、`max_in_flight` ≤16、文件 ≤1MB；超限 fail，不截断。
- `arrival_ms` 是相对 run 起点的绝对 offset，按 `(arrival_ms, id)` 稳定排序。
- `--from-trace` 按 `started_at_ms` 切片导出形状 workload：每片 ≤32/64、arrival 重基、写 manifest；prompt/output 长度映射为确定性 filler，并标 `length_truncated`。这是 **shape replay**，不是 exact payload replay。

### 3.3 Open-loop replay 与 fresh-endpoint 协议

- driver 在 run 起点取 monotonic `t0`；每个请求目标到达时刻 = `t0 + arrival_ms`，请求完成不阻塞后续到达；`max_in_flight` 只是安全阀，等待产生 `queue_delay_ms`，不反向延迟后续 scheduled。
- **SLO/headline 使用 arrival-based**：`ttft_from_scheduled_ms = queue_delay_ms + ttft_from_send_ms`；`ttft_from_send_ms` 单独报告，不用于 SLO。serial 臂（`max_in_flight=1`）的大 queue delay 会真实进入指标。
- ITL 在 run 级 pooled 计算；raw `requests.jsonl` 保存原始 `itl_ms[]`（有界 4096）。
- `--endpoint-command` 支持 `{port}`，每个 repeat 启动新进程组并轮询 `/health` 或 `/ready`；`--endpoint URL` 是外部端点。只有**裸外部 `--endpoint`** + `repeats>1` 且无 `--endpoint-command`、无 `--allow-nonfresh` 时才在 repeat 1 前拒绝；带 lifecycle command（即使不含 `{port}`）允许 fresh repeats，并由每 repeat 的 `/stats` 检查兜底。
- freshness：`/stats` 200 且 `requests_started==0` → fresh；200 且 >0 → 无 `--allow-nonfresh` 拒绝，否则 warm；401/403/5xx → fail；404/无 `/stats` → 需显式 `--allow-unverified-freshness`。
- `--allow-nonfresh` 标 `protocol_status="exploratory_warm_cache"`：不产出 median、正式 SLO/goodput 结论。

### 3.4 指标与报告

- SLO 分母是**所有已到达请求**（含 error/timeout）；任何已配置阈值对应测量不可用时该请求视为不满足。
- 无 SLO 配置：`slo_attainment=null`、`goodput_req_s=null`，报告 `throughput_req_s` 并披露「未配置 SLO」。
- median run 按 arrival-based TTFT p50 升序取第 2 个；null 时 fallback 到 E2E p50，再以 run id tie-break；exploratory warm 不选 median。
- `tokens_per_completed_request` 只在所有 ok 请求都报告 input/output usage 时计算；任一侧缺失即 `null`，不用 0 或部分和补齐。
- 披露项：CPU-only、相对机制对比、n 与 p99 小样本警示（n<100）、workload sha256、freshness/cache/protocol、双口径 TTFT、usage 可用性、priming、trace 可用性（replay 为 `not_applicable`）、是否启用 metadata header。
- 自托管模型只报 token/tokens-s，不报 USD。

## 4. B：Session-aware prefix cache（session pin lease + prefix epoch）

### 4.1 问题

Agent 会话多轮，且同一 workflow 的并行子 agent 共享 system prompt、工具 schema 与仓库上下文。NanoServe 只有进程内 block hash prefix cache：容量压力下按纯 LRU 驱逐，decode 输出块从不入 hash，客户端也没有稳定的 session/prefix 标识。结果是第一次工具暂停就可能丢掉热前缀，turn 2 命中 0。

### 4.2 机制

- **pin 资格**：请求必须同时带非空 `session_id` 与合法 `prefix_group`；缺一不 pin，只走普通 prefix match，并计 `pin_skips_no_identity`。
- **首次成功 prefill 后主动 pin 有界头部**：按前缀顺序 pin 前 `num_full` 个 full prompt block，最多到 per-session cap；不 pin 一次性工具结果长尾。每个 sequence 只执行一次，chunked prefill 不影响幂等。
- **lease 键**：`(session_id, prefix_group, epoch)`；记录 priority、last_used、created_at、blocks、每块 pin ref。pin 使用 refcount 语义，pinned block 不进入 `cached_lru`，`num_free_blocks` 自然扣除。
- **TTL 与 caps**：默认 `pin_ttl_s=300`；全局块 cap 约 25% KV、单会话块 cap 约 10%、全局 lease cap 1024、单会话 group cap 16。软 pin：容量压力允许提前回收。
- **可触达的 priority 回收**：`reclaim_for_capacity` 接在 scheduler 容量预检之前（decode / running-prefill / admission 的 `cap < 1` 分支），先回收过期与低 priority lease，再决定是否 preempt running；只回收「释放后至少一个块变为 free」的 lease。
- **无客户端 unpin**：释放路径为更高 epoch、TTL、容量压力、lease/session cap、进程关闭。客户端不需要 session-end 控制面。

### 4.3 Prefix epoch

- epoch 按 **serving session** 单调，归 root/session-owner loop 独占写；仅 root 的 `compact_if_needed` 成功或 root 自己的稳定 prefix group 变化时 +1。
- 子 agent 只继承 epoch，不递增、不写 sidecar；子 agent 的前缀变化只产生新 `prefix_group`，旧 group 由 TTL/session cap 回收。
- 引擎收到更高 epoch 时释放该 session 全部低 epoch lease；更低 epoch 的迟到请求不建立/不刷新 pin。
- root 递增后先写 atomically `<session_dir>/serving_epoch.json`（write-ahead），再发新 epoch 请求；resume 取 `max(snapshot.serving_prefix_epoch, sidecar_epoch, wall_clock_high_water)`，崩溃后不回退。

### 4.4 核心证据

pressure 组中 pins-on 的 6 个 pinned 头部块跨 224-token filler 存活，turn-2 每 session 命中 96 tokens（4/4），pins-off/off 为 0；TTFT p50 228.99（off）→ 180.43（cache on, pins off）→ 146.94 ms（pins on）。warm 组两缓存臂均为 144 tokens/session。完整表格见 §7.2。

### 4.5 边界

- pin 只在进程内，重启即清空；不跨副本、不做 KV offload/量化。
- 不做显式 unpin API、token-range retention、compaction 后主动预热、output token pin。
- 该 workload 的 filler 触发 LRU 驱逐但不触发 capacity reclaim；priority 容量回收由 engine 级可达性测试覆盖。
- CPU tiny、n=12、loadavg 9.9；绝对毫秒只作相对机制参考。

## 5. C：Workflow-aware 优先级与 deadline 调度

### 5.1 客户端：DAG 结构优先级

asterwynd 在 `ExecutionPlan` 的数据边上计算 hop-count structural proxy（route 控制边不计入）：

- `upstream_depth(node)`：从无数据入边节点到该节点的最长数据边跳数；route 目标节点视为新数据子图根。
- `downstream_hops(node)`：节点到任一 terminal 的最长数据边跳数。
- `through_len = upstream_depth + downstream_hops`；`critical_len = max(through_len)`；`slack_proxy = critical_len − through_len`。
- `priority = clamp(base_priority + critical_bonus(若 slack=0) + min(upstream_depth, depth_cap), 0, 9)`。

这是 **hop-count proxy，不是时长 critical path**；不做在线时长预测，也不复用 `WorkflowNode.deadline_s` / `critical_path_s`。workflow 启动时记录 monotonic `workflow_start`；每次 LLM 请求发送时按剩余时间计算 `deadline_ms = max(1, ceil((deadline_at − now) * 1000))`，剩余 ≤0 发 1 ms 作为近似过期。派生值通过 ContextVar 填入 A 的 `RequestMetadata`，受 A 的 `emit_metadata_headers` 与 C 的 `subagents.workflow.serving.enabled` 双重门控。

### 5.2 引擎：priority-class EDF + aging + starvation guard

`SchedulerConfig.scheduling_policy = "fcfs" | "priority_deadline"`（默认 `fcfs`）。`priority_deadline` 下：

- **queue-wait aging**：只对 WAITING 区间计时；`effective_priority = max(base, min(base + age_bonus, max_priority))`；被抢占重排队会重置等待起点，running 不 aging。
- **deadline 提升**：`now >= deadline_at` 时提升到最高有效优先级；过期不拒绝、不 429、不丢弃。
- **starvation guard**：等待超过 `starvation_bound_s` 的请求进入 emergency 桶，排在 priority/EDF 之前，按等待时间降序。
- **统一 prefill 候选排序**：decode-first 不变；pass 2/3 合并为 running prefill + waiting 候选，顺序为 running-prefill progress-emergency → waiting emergency → priority/EDF。每个候选先做活状态校验，**本步被抢占的序列不得再被调度**。
- **priority-aware victim**：`_make_room` 在 priority 策略下选最低有效优先级的未调度 running 序列，同档取最新到达。
- **running-prefill progress guard**：存在 waiting emergency 时，tier-1 每步总 token 有硬上限，并至少给 waiting emergency 留 1 token；单个 running prefill 的进度界为 `prefill_progress_interval_steps + R` 步。
- **deadline 锚点**：server 在 tokenization 前记录 `received_monotonic`，引擎换算 `deadline_at = received_monotonic + ttl/1000`；负 deadline 按无 deadline 处理并诊断，不 4xx/5xx。
- **指标**：分 priority queue-wait histogram、deadline evaluated/met/miss/expired、queue_full（非流式 429 与流式 in-band 分开）、`scheduling_policy_info`。

### 5.3 核心证据

12 请求（每 3 个 1 个 `priority=9` + `deadline_ms=3000`）下，高优先级 TTFT p50/p99 从 FCFS **1737.39/2598.92 ms** 降到 priority_deadline **369.66/445.93 ms**；整体 p50 1737.39 → 1311.17 ms；client deadline met 两臂均 4/4。完整表格见 §7.3。

### 5.4 边界

- v1 不主动抢占 running prefill/decode 为高优先级 waiting 释放容量；`max_num_seqs`/KV 被低优先级占满时高优先级仍会等待（容量饱和未构造）。
- post-decode prefill budget 仅剩 1 token 时 waiting emergency 优先，running progress 不保证；chunked off 的原子 prefill 不保证 waiting emergency 当步准入。
- 不做拒绝式 admission control、低优先级 429、配额、Jain 公平性指标。
- CPU tiny、n=12、loadavg 11.85；p99 接近最大值，仅作机制参考。

## 6. D：Prefix-affinity 多副本路由

### 6.1 进程与选择

router 是 NanoServe 仓库中的独立进程（`nanoserve/router/`，entry point `nanoserve-router`），不 import asterwynd；asterwynd 只通过 `OPENAI_BASE_URL` 与请求头接入。

`prefix_affinity` 选择顺序：

1. `session_id` 命中粘性表且目标健康 → 粘性目标。
2. 否则 `key = prefix_group or session_id`，在健康副本上做 rendezvous（HRW）。
3. 无 key → round-robin。
4. 目标 in-flight ≥ `max_inflight_per_replica`（默认 8）或近期 429 → 选 least-loaded 作为实际目标，记 `load_fallback`。
5. **提交后才写粘性表**，且写实际服务副本；新 session 首次 fallback 写 B 而不是亲和目标 A，已有 session 的条目不被 fallback 改写。

另有 `round_robin` 与 seeded `random` 作为 benchmark baseline；random 不写粘性表。

### 6.2 重试、SSE 与健康

- **提交窗口**：首个非空 content / tool_calls delta 或合法 finish 终止之前，客户端尚未收到字节；role-only/keepalive/usage chunk 只缓冲、不提交。提交前的连接错误、429、502/503/504、error chunk、EOF 可重试，最多 2 次尝试；提交后只透传，不重试。
- 上游 response 用 `client.send(stream=True)` 手动持有，`aiter_raw()` 原样转发；生成器 `finally: aclose()`；客户端断开触发上游 abort，释放 KV。
- 健康：主动探测 `/ready`（1.5s 间隔、0.5s 超时、连续 2 次失败摘除、1 次成功恢复）；`starting` 超过 120s 转 unhealthy；429 只作过载信号，不摘除。NanoServe `/ready` 改为反映 engine 线程存活，`/health` 保持 liveness。
- asterwynd 侧：SSE in-band `error` 抛 `LLMStreamError`；`[DONE]` 前 EOF 且无 `finish_reason` 也抛错，不再把截断流当空/半成功回复。

### 6.3 核心证据

2 个 tiny 副本、3 次重复中位：W1 独立冷启动共享前缀 arm 的命中 token 比例 **round_robin 7.4% → prefix_affinity 40.9%**（random 22.3%）；W2 多轮尾部 6 轮 arm **53.3% → 62.8%**（random 50.9%）。W1 的 TTFT p50 252.49 → 171.64 ms；W2 的 p99 1070.73 → 750.66 ms，但 p50 458.72 → 513.02 ms，且 affinity 份额为 100%/0%，是明确的热点取舍。完整表格见 §7.4。

### 6.4 边界

- 4 vCPU 同机、2 副本、tiny 随机权重；不是 GPU/真实模型容量结论，不声称统计显著。
- 主证据是整臂聚合命中 token；TTFT/p99 是次指标，未按副本数/核数归一化；affinity 集中到单副本时 p50 变差属机制取舍。
- 不做跨副本 KV 传输、全局 KV 索引、精确缓存事件、动态权重、生产 HA/TLS/OAuth。
- per-session/per-turn 命中归因与请求级 cached-token 暴露 deferred。
- 真实 asterwynd→NanoServe tool-call 链路 deferred（NanoServe chat 只消费 string content、忽略 tools）。

## 7. 已提交 benchmark 证据（2026-12-03，CPU-only）

### 7.1 环境与共同方法

- 4 vCPU、7.4 GB RAM、无 GPU；tiny/随机初始化模型（A/B/C 为 NanoServe `--tiny`；D 为 2 个 tiny 副本）。
- 固定 seed、温度 0、3 次重复取中位；报告同时保留 raw runs。
- p99 在 n<100 时只作参考；A 为 n=4 协议证据，B/C 为 n=12，D 为 3 次重复中位。
- **A 不是引擎收益结论；B/C/D 是同机相对机制对比，不跨硬件/provider。**

### 7.2 A：trace/replay 协议证据

workload `tiny-agentic-smoke`（4 请求 × 8 output token，`max_in_flight=4`，SLO ttft=500ms / tpot=50ms / e2el=5000ms，sha256 `b0e01f5ba2bdd426edb1581038c54295058736a72942f434adcff049482f04cb`）；3 次 fresh repeat/臂 + serial baseline。

| arm | arrival TTFT p50/p99 (ms) | service TTFT p50 (ms) | ITL p50/p99 (ms) | E2E p99 (ms) | SLO | goodput (req/s) | throughput (req/s) |
|---|---|---|---|---|---|---|---|
| scheduled（median rep3） | 205.33 / 245.86 | 204.53 | 51.07 / 85.03 | 659.07 | 0% | 0.00 | 5.68 |
| serial（median rep1） | 522.09 / 796.70 | 105.58 | 25.57 / 70.00 | 1077.70 | 50% | 1.61 | 3.23 |

三个 scheduled repeat 的 arrival TTFT p50：115.99 / 352.67 / 205.33 ms；serial：522.09 / 654.09 / 370.12 ms。serial 的 service TTFT 更低（105.58 vs 204.53 ms），但排队把 arrival TTFT 推到 522.09 ms——这是 arrival-based SLO 要暴露的排队，不是「serial 更快」的引擎结论。scheduled 的 SLO 0%、serial 50%，n=4、高方差，p99 仅参考；不能据此推断哪一臂的引擎更优。

**产物**：asterwynd 分支 `agentic-serving-bench/2026-12-03` 的 `benchmarks/results/serving_2026-12-03/`（`report.json`、`report.md`、每 repeat `requests.jsonl` + `summary.json`）。

### 7.3 B：session pin / prefix cache

4 sessions × 3 repeats，seed=300，prompt 160 tokens，turn-2 输出 4 tokens；pressure 组在 turn 1 后插入 224-token filler；block_size=16、num_blocks=20、块 cap=6；n=12；loadavg 9.9。

| workload | arm | turn-2 hit tokens/session（中位） | total hit / pin hit | TTFT p50/p99 (ms) | pinned blocks | priority/ttl evictions |
|---|---|---|---|---|---|---|
| pressure | off | 0 / 0 / 0 / 0 | 0 / 0 | 228.99 / 318.47 | 0.0 | 0.0 / 0.0 |
| pressure | on, pins off | 0 / 0 / 0 / 0 | 0 / 0 | 180.43 / 393.25 | 0.0 | 0.0 / 0.0 |
| pressure | on, pins on | 96 / 96 / 96 / 96 | 384 / 384 | 146.94 / 262.80 | 6.0 | 0.0 / 0.0 |
| warm | off | 0 / 0 / 0 / 0 | 0 / 0 | 181.07 / 441.51 | 0.0 | 0.0 / 0.0 |
| warm | on, pins off | 144 / 144 / 144 / 144 | 576 / 0 | 83.71 / 206.63 | 0.0 | 0.0 / 0.0 |
| warm | on, pins on | 144 / 144 / 144 / 144 | 576 / 384 | 75.76 / 181.67 | 6.0 | 0.0 / 0.0 |

pressure 组证明 pinned 头部块跨 filler 存活；warm 组证明 pin 不降低命中。该 workload 未触发 capacity reclaim；priority 容量回收由 engine 级可达性测试覆盖。

**产物**：NanoServe 分支 `agentic-serving-engine/2026-12-03` 的 `benchmarks/results/session_cache.json` / `.md`。

### 7.4 C：FIFO vs priority/deadline 调度

12 请求（每 3 个 1 个 `priority=9` + `deadline_ms=3000`），prompt 64/96 tokens、output 3 tokens，closed-loop；`max_num_seqs=4`、`max_num_batched_tokens=128`、prefix_cache=off、`starvation_bound_s=2.0`、seed=400；n=12；loadavg 11.85。

| policy | TTFT p50/p99 (ms) | 高优先级 TTFT p50/p99 (ms) | 低优先级 TTFT p50/p99 (ms) | client deadline met/miss | starvation guard | preemptions | queue_full |
|---|---|---|---|---|---|---|---|
| fcfs | 1737.39 / 3082.08 | 1737.39 / 2598.92 | 2081.73 / 3082.08 | [4,4,4] / [0,0,0] | [0,0,0] | [0,0,0] | [0,0,0] |
| priority_deadline | 1311.17 / 2443.27 | 369.66 / 445.93 | 1539.91 / 2443.27 | [4,4,4] / [0,0,0] | [1,1,0] | [0,0,0] | [0,0,0] |

高优先级 TTFT 下降来自排序准入；本 workload 中低优先级 p50 也从 2081.73 降到 1539.91ms，但设计不保证这一点——持续高优先级流量下低优先级仍可能承受更高延迟，starvation guard 在 `starvation_bound_s` 后以 emergency 桶兜底。两臂 deadline met 都是 4/4；本 workload 的 `deadline_ms=3000` 相对 TTFT 较宽，因此 miss 为 0，不能据此声称 deadline 保障。

**产物**：NanoServe 分支 `agentic-serving-engine/2026-12-03` 的 `benchmarks/results/scheduling.json` / `.md`。

### 7.5 D：round-robin vs prefix-affinity vs random

2 个 tiny 副本、同机 4 vCPU、`--num-threads 2`、taskset 0,1/2,3、seed=0、3 次重复；workload sha256 `e9bbe106ccd1d6d971659972b7c337367b1c6ebf24990774c0b6a1263143482b`；运行期 loadavg ≈ 12–13（4 核）。

| workload | policy | hit ratio（中位） | TTFT p50 (ms) | TTFT p99 (ms) | retries | fallbacks |
|---|---|---|---|---|---|---|
| W1 共享前缀（4 请求串行） | round_robin | 7.4% | 252.49 | 394.45 | 0 | 0 |
| W1 | prefix_affinity | **40.9%** | 171.64 | 252.74 | 0 | 0 |
| W1 | random | 22.3% | 216.35 | 376.95 | 0 | 0 |
| W2 多轮尾部（4 并发 × 6 轮） | round_robin | 53.3% | 458.72 | 1070.73 | 0 | 0 |
| W2 | prefix_affinity | **62.8%** | 513.02 | 750.66 | 0 | 0 |
| W2 | random | 50.9% | 449.34 | 1153.28 | 0 | 0 |

| workload | policy | 副本份额（median） | W2 − W1 命中差（聚合代理） |
|---|---|---|---|
| W1 | prefix_affinity | 100% / 0% | — |
| W2 | prefix_affinity | 100% / 0% | 21.9pp |
| W1 | round_robin | 50% / 50% | — |
| W2 | round_robin | 50% / 50% | 45.9pp |

W3 contention（仅 prefix_affinity，`max_inflight_per_replica=2`）：hit ratio 35.7%，fallbacks 中位 4，TTFT p50 816.69 ms，份额 50%/50%。W3 是 fallback 机制子实验，不参与三策略主表。

**读法**：主证据是整臂聚合命中 token 比例；W1 的 TTFT 随命中率改善，而 W2 的 p50 反而变差、p99 改善，且 affinity 把全部请求集中到一个副本——这是「跨 session 共享前缀」与「session 分散」的取舍，不能只报命中率或只报 p99。p99 未按副本数/核数归一化。

**产物**：NanoServe 分支 `agentic-serving-engine-router/2026-12-03` 的 `benchmarks/results/router_2026-12-03.json` / `.md`。

## 8. 复现

### 8.1 A：trace/replay

在 asterwynd 的 `agentic-serving-bench/2026-12-03` 分支：

```bash
python -m agent.main benchmark-serving \
  --workload benchmarks/serving-workloads/smoke.json \
  --endpoint-command "env PYTHONPATH=<nanoserve-repo-root> python -m nanoserve.server --tiny --port {port} --max-model-len 2048" \
  --repeats 3 --baseline serial --runs-dir /tmp/serving-formal-final
```

- `PYTHONPATH` 需指向 NanoServe 源码仓库（使 `python -m nanoserve.server` 可导入）；`<nanoserve-repo-root>` 为外部读者替换的占位路径。
- 原始运行命令与 6 个 repeat 的 fresh 状态见 `benchmarks/results/serving_2026-12-03/README.md`。

### 8.2 B：session cache

在 NanoServe 的 `agentic-serving-engine/2026-12-03` 分支：

```bash
python3 scripts/bench_session_cache.py --repeats 3 --sessions 4 --seed 300 --threads 2
```

### 8.3 C：scheduling

在 NanoServe 的 `agentic-serving-engine/2026-12-03` 分支：

```bash
python3 scripts/bench_scheduling.py --repeats 3 --threads 2 --requests 12 \
  --deadline-ms 3000 --max-tokens 3 --max-num-seqs 4 \
  --max-num-batched-tokens 128 --starvation-bound-s 2.0 --seed 400
```

### 8.4 D：router

在 NanoServe 的 `agentic-serving-engine-router/2026-12-03` 分支：

```bash
python3 scripts/router_benchmark.py --repeats 3 --threads 2
```

该脚本会启动 2 个 tiny 副本与 router，执行 W1/W2/W3 三策略臂，并写 `benchmarks/results/router_<date>.json` / `.md`。复现前确认 4 个空闲端口与 `taskset` 可用；结果中的绝对 TTFT 会受宿主负载影响。

## 9. 边界与非声明

- **CPU-only / tiny / 固定 seed / 高方差**：所有数字只支持机制方向，不支持吞吐、容量或生产 SLO 结论；p99 在 n<100 时接近最大值，仅作参考。
- **A 是协议证据**：n=4 的 smoke 证明 fresh-endpoint、open-loop、arrival-based 双口径与 raw 保留可运行，不是引擎收益数字。
- **B/C/D 是相对机制对比**：不跨 CPU/GPU、不跨 provider、不跨模型规模；不声称统计显著。
- **无 kernel / 量化 / GPU 结论**：本能力线没有实现或评测这些机制。
- **B**：pin 是进程内软保留，容量压力可提前回收；不跨副本、不做 KV offload；workload 未触发 capacity reclaim。
- **C**：v1 不主动抢占 running；容量饱和时高优先级仍可能等待；不做拒绝式 admission control。
- **D**：2 副本同机，不做跨副本 KV 传输/精确缓存事件/生产 HA；affinity 热点是已知取舍。
- **端到端范围**：NanoServe chat 是 chat-only，不支持 tools/tool_calls；A 的 replay 是 shape replay，不是 exact payload replay；真实 asterwynd→NanoServe tool-call 链路 deferred。
- **状态**：四个 change 的实现与基准已提交在各自分支，PR 尚未发起；A 已完成 building review 的 F1/F2/F3–F10、F12、F13 修复并提交 response，待最终复验；B/C/D 的 building review 仍有后续修复/复验记录。合入前以 PR 中的最终审阅结论为准。

## 10. 代码入口

### 10.1 asterwynd

| 层 | 入口 | 职责 |
|---|---|---|
| A | `agent/request_trace.py` | `RequestMetadata` / `MetadataOverrides` / `update_metadata_overrides` / root session ContextVar、`StablePrefixPlan`、`build_stable_prefix_plan`、`ServingRequestTrace`、`JsonlTraceSink`、`classify_sse_chunk`（`error_type` 固定、`provider_error_type` 诊断） |
| A | `agent/loop.py::_call_llm` / `AgentLoop.run` | 请求生命周期、metadata 快照合并、root session 设置、trace finalize |
| A | `agent/openai_llm.py` | SSE 首语义 delta、attempts、usage/error 帧、配置门控 header |
| A | `benchmarks/serving_workload.py` | `load_serving_workload`、`parse_serving_workload`、`export_workloads_from_trace` |
| A | `benchmarks/serving_replay.py` | `ReplaySettings`、`EndpointProcess`、`compute_run_metrics`、`render_markdown_report` |
| A | `benchmarks/disclosure.py` | 聚合报告的 serving trace 可用性/截断披露（`serving_trace_rows`） |
| A | `agent/main.py::benchmark_serving` | `benchmark-serving` CLI |
| B | `agent/request_trace.py::ServingSessionState`；`agent/loop.py`；`agent/session.py` | serving session、root-only epoch bump、write-ahead sidecar、`SessionSnapshot.serving_prefix_epoch` |
| C | `agent/subagent/serving.py` | `structural_metrics`、`serving_plan`、`remaining_deadline_ms`、`overrides_for_node` |
| C | `agent/subagent/scheduler.py` / `agent/subagent/context.py` / `agent/config.py` | `_launch_run` 设置 serving 上下文、ContextVar、`subagents.workflow.serving.*` |
| D | `agent/llm.py` / `agent/openai_llm.py` | `LLMStreamError`、`[DONE]` 哨兵、in-band error/截断抛错 |
| D | `agent/request_trace.py` | `SSEChunkInfo.error_code` |

### 10.2 NanoServe

| 层 | 入口 | 职责 |
|---|---|---|
| B/C/D | `nanoserve/metadata.py` | canonical `x-asterwynd-*` 解析/校验/缺省；非法值诊断不 4xx |
| B | `nanoserve/block_manager.py` | `PinLease`、`BlockManager.on_request_start`、`pin_prompt_head`、`reclaim_for_capacity`、`tick` |
| B/C | `nanoserve/engine.py` / `scheduler.py` / `sequence.py` | metadata 透传、prefill 完成 pin、scheduler 容量预检前回收、priority/EDF/aging/starvation/progress guard |
| B/C | `nanoserve/block_manager.py` 的 `max_epoch` 状态与 `nanoserve/metrics.py` | 高 epoch 释放旧 lease、pin/调度/deadline/queue-wait 指标 |
| D | `nanoserve/router/affinity.py` | `ReplicaSelector`、`StickySessionMap`、`rendezvous_select` |
| D | `nanoserve/router/server.py` | `/v1/*` 代理、提交窗口预读/重试、SSE 转发、`/health`、`/ready`、`/metrics` |
| D | `nanoserve/router/sse.py` / `health.py` / `config.py` / `metrics.py` | SSE 分类、健康状态机、配置、router 指标 |
| D | `nanoserve/server.py` / `nanoserve/async_engine.py` | `/ready` engine liveness、`is_alive` |
| B/C/D | `scripts/bench_session_cache.py` / `bench_scheduling.py` / `router_benchmark.py` | 三组已提交基准 |

## 11. 相关链接

- 仓库：[Xingkai98/asterwynd](https://github.com/Xingkai98/asterwynd) · [Xingkai98/nanoserve](https://github.com/Xingkai98/nanoserve)
- 跟踪 issue：[#341](https://github.com/Xingkai98/asterwynd/issues/341) · [#342](https://github.com/Xingkai98/asterwynd/issues/342) · [#343](https://github.com/Xingkai98/asterwynd/issues/343) · [#344](https://github.com/Xingkai98/asterwynd/issues/344)
- OpenSpec change：`openspec/changes/agentic-serving-{bench,cache,schedule,route}/`
- 面试一页纸：[`docs/interview-script/agentic-serving.md`](./interview-script/agentic-serving.md)
- 架构图：[`docs/figures/agentic-serving.svg`](./figures/agentic-serving.svg)
- Benchmark 方案：[`docs/benchmark-plan.md`](./benchmark-plan.md)
- NanoServe router 文档：`docs/router.md`（NanoServe 分支 `agentic-serving-engine-router/2026-12-03`）
- NanoServe 引擎文档：`README.md` / `docs/架构与实现.md` / `docs/基准测试报告.md`（分支 `agentic-serving-engine/2026-12-03`）
