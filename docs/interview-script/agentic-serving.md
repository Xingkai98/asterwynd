# Agentic Serving 一页纸

> 对应 A/B/C/D 四个 OpenSpec change（issue #341–#344）与两个仓库：asterwynd（Agent 运行时/客户端契约）+ NanoServe（推理引擎/网关）。完整技术细节见 [`docs/agentic-serving.md`](../agentic-serving.md)，架构图见 [`docs/figures/agentic-serving.svg`](../figures/agentic-serving.svg)。

## 一句话定位

在自有 Coding Agent 与自研 NanoServe 推理引擎之间，建立一条从**请求元数据 → trace/replay → prefix cache → workflow 调度 → 多副本路由**的端到端可观测、可复现、可归因的 serving 证据链。

## 简历 bullets（只用已提交的真实数字）

- **A｜请求级 trace + open-loop replay 协议**：设计 `x-asterwynd-*` 跨仓契约、provider-neutral `StablePrefixPlan`、默认关闭的 `serving-trace/1` 与 chat-only replay driver。NanoServe `--tiny` 4 请求 smoke（3 次 fresh repeat + serial baseline，n=4，仅协议证据）：serial 臂 service TTFT p50 **105.6ms**、arrival TTFT p50 **522.1ms**；scheduled 臂 **204.5ms / 205.3ms**——排队被 arrival-based 指标真实暴露。
- **B｜session-aware prefix cache**：在 NanoServe 实现 session pin lease、TTL/块 cap/priority 回收与 root-only prefix epoch + write-ahead。压力组 turn-2 命中 **96 tokens/session（4/4 session）**，无 pin 为 **0**；TTFT p50 **228.99 → 146.94ms**（n=12，CPU tiny）。
- **C｜workflow-aware 调度**：从 workflow DAG 计算 hop-count structural priority，并在引擎实现 priority/deadline 排序、queue-wait aging 与 starvation guard。高优先级请求 TTFT p50/p99 **1737.39/2598.92ms → 369.66/445.93ms**（n=12，CPU tiny）。
- **D｜prefix-affinity 多副本路由**：实现独立 OpenAI-compatible router（rendezvous + session 粘性 LRU + 负载兜底 + 提交窗口重试）。W1 共享前缀命中 token 比例 **7.4% → 40.9%**（random 22.3%）；W2 多轮尾部 **53.3% → 62.8%**（2 副本，3 次重复中位；命中率为主证据）。
- **工程闭环**：4 个 stacked OpenSpec change + 2 个 NanoServe 分支，全部走 grill → 独立对抗审阅 → 实现 → building review；引擎侧 **127 tests passed**、router 侧 **135 passed**，三组基准脚本与 raw/JSON/MD 结果随分支提交。

## 2 分钟讲法

**问题**：Coding Agent 的 benchmark 只回答「任务做没做完」，不回答「每条 LLM 请求的 TTFT 尾部多差、SLO 下 goodput 多少」。而 agent 负载的形状很特殊：多轮 session 复用长稳定前缀、并行子 agent 共享同一个 LLM 实例、工具调用把一次任务拆成多次请求、compaction 会让稳定前缀失效。没有请求级观测和统一身份，就无法量化推理引擎侧的优化。

**架构**：分四层。A 是底座：客户端用可选 `x-asterwynd-*` header 携带 session / prefix-group / epoch / workflow / node / priority / deadline；`prefix_group` 是对实际 outbound payload 的 canonical JSON sha256，不依赖 tokenizer，也不从 Anthropic 的 `CachePlan` 反推；`serving-trace/1` 分 loop 生命周期与 OpenAI SSE 语义层两层插桩；replay 是 chat-only、open-loop、arrival-based。B 消费 session+prefix-group，在首次 prefill 后 pin 前缀头部，用 lease/TTL/cap 管理，root 独占 epoch；C 从 workflow DAG 算结构优先级，引擎按 priority/EDF + aging + starvation guard 排序；D 是独立 router，按 session 粘性与 prefix-group rendezvous 选副本，热点时 least-loaded 兜底。

**实现**：A 的关键取舍是「trace 的 service latency」与「SLO 的 arrival-based TTFT」严格分开；serial 臂的排队必须计入 SLO，否则会虚高。B 的关键取舍是「首次 prefill 后主动 pin 有界头部」而不是 pin-on-hit，否则第一次工具暂停就会丢前缀；epoch 只有 root 能递增并 write-ahead，子 agent 只继承。C 的关键取舍是统一 running-prefill 与 waiting 的 prefill 候选，并显式排除本步刚被抢占的序列；v1 不主动抢占 running。D 的关键取舍是提交窗口：chat 流先发 role chunk，所以「首个 data 事件」不是安全重试点，必须等到首个 content/tool_calls delta 或合法终止。

**结果**：A 的 4 请求 smoke 证明协议可运行，不是引擎收益；B 在压力组把 turn-2 命中从 0 提到 96 tokens/session、TTFT p50 从 228.99 降到 146.94ms；C 把高优先级 TTFT p50 从 1737.39 降到 369.66ms；D 把 W1 命中率从 7.4% 提到 40.9%、W2 从 53.3% 提到 62.8%，代价是 affinity 热点（单副本 100% 份额）和 W2 p50 变差。

**边界**：全部是 CPU-only、tiny/随机权重、固定 seed、同机相对机制对比；A n=4，B/C n=12，D 2 副本同机；p99 在 n<100 时只作参考。不做 kernel/量化/GPU 结论，不做生产 SLO 或统计显著性声明；NanoServe 是 chat-only，replay 是 shape replay；PR 尚未发起。

## 追问 Q&A

**Q：为什么做 prefix cache，而不是只依赖引擎已有的 block hash cache？**
已有 cache 是纯 LRU：agent 在工具调用/审批期间会空闲数秒到数分钟，其他请求的容量压力会把热前缀驱逐；turn 2 命中 0 后又得重算。B 不是换掉 block cache，而是在它之上加**引擎自有的 session pin lease**：只 pin prompt 的有界头部（不 pin 一次性工具结果长尾），用 refcount 与现有 KV 记账兼容，用 TTL/cap/priority 回收，客户端不需要显式 unpin。epoch 解决 compaction 后旧前缀永久占坑的问题。

**Q：为什么需要 workflow-aware 调度？普通优先级不够吗？**
并行子 agent 的紧急度不同：关键路径上的节点、接近完成的聚合节点，其 TTFT 直接决定整个 workflow 的完成时间。普通请求级 priority 需要人工给值，而且只排序 waiting 队列会被 running prefill 与 preemption victim 两层反转抵消。C 从 DAG 的 hop-count 结构推导 priority（不做时长预测），并在引擎同时处理 running prefill 候选、victim 选择、queue-wait aging 与 starvation guard；容量饱和时仍会等待，这是明确边界。

**Q：为什么 prefix-affinity 路由？round-robin 不是更公平吗？**
RR 会把同一 session 的连续轮次打到不同副本，使每轮增长的会话尾部在目标副本 miss；同一稳定前缀也会在每个副本各建一份 KV。D 用 session 粘性 + prefix-group rendezvous：同一 session 尽量回同一副本，新 session 按前缀分组；副本增删时 rendezvous 只迁移对应 key。热点时用 in-flight 上限/429 软避让触发 least-loaded fallback，并且只把**实际服务副本**写进粘性表，避免首次 fallback 后长期钉错。

**Q：为什么只用 CPU？这些数字能代表生产吗？**
本机是 4 vCPU、7.4GB、无 GPU；目标是机制对照而不是性能上界。tiny/随机权重让不同策略在相同模型与硬件下比较，固定 seed、3 次重复中位、报告 n 与 loadavg。绝对毫秒不能外推到 GPU 或生产；A 明确是 n=4 协议证据，B/C/D 是相对机制对比。文档和报告都显著标注这些边界。

**Q：如果有 GPU，你会怎么继续？**
机制本身与设备无关，但测量会变：用更大模型与真实并发重跑 A 的 workload；在 GPU KV 预算下重新标定 B 的 cap/pin 比例；用多机多副本验证 D 的 rendezvous 与跨副本热点；把 TTFT/ITL 与 GPU 利用率、KV 占用一起报告。kernel、量化、CUDA graph 是另一条线，需要单独的 baseline 与正确性测试，不能把今天的 CPU 数字当 GPU 结论。

**Q：最难修的 bug / 最大的设计取舍是什么？**
最难的 bug 在 C：pass 2 迭代 `running` 快照时，`_make_room` 刚抢占的 victim 已被移出 running 并回插 waiting，但仍留在快照里，可能在同一步被再次调度，造成 KV 记账错乱；priority-aware victim 会提高触发概率。修复是统一候选集的活状态校验 + 本步 `out.preempted` identity 排除 + 回归测试。最大的取舍在 D：affinity 把同一前缀的 session 集中到一个副本，W1 命中率 7.4%→40.9%，但 W2 的 p50 从 458.72 变差到 513.02ms、副本份额 100%/0%；我们把它作为机制取舍如实报告，而不是只报命中率或只报 p99。

**Q：为什么不直接用 vLLM，而是自己写 NanoServe？**
NanoServe 的目标是**可读、可测、可解释地实现机制**：分页 KV、连续批处理、chunked prefill、prefix cache、抢占、投机解码，以及本线的 pin/调度/router。vLLM 是生产引擎，强在 GPU kernel 与生态；本机无 GPU，也无法在 vLLM 内部验证 B/C 的调度与 pin 语义。我们复用业界指标定义与 open-loop/fresh-endpoint 协议（TTFT/TPOT/goodput、避免 warm cache 污染），但不声称替代 vLLM。若接 vLLM 作为后端，A 的客户端契约与 D 的 router 仍可复用，但引擎内部机制会变成黑盒。

## 代码入口

| 仓库 | 层 | 入口 |
|---|---|---|
| asterwynd | A 契约/trace | `agent/request_trace.py`（`RequestMetadata`、`StablePrefixPlan`、`ServingRequestTrace`、`JsonlTraceSink`）；`agent/loop.py::_call_llm`；`agent/openai_llm.py` |
| asterwynd | A workload/replay | `benchmarks/serving_workload.py`；`benchmarks/serving_replay.py`；`benchmarks/disclosure.py`；`agent/main.py::benchmark_serving` |
| asterwynd | B 客户端 | `agent/request_trace.py::ServingSessionState`；`agent/loop.py`；`agent/session.py::save_serving_epoch` |
| asterwynd | C 客户端 | `agent/subagent/serving.py`；`agent/subagent/scheduler.py`；`agent/subagent/context.py`；`agent/config.py` |
| asterwynd | D 客户端 | `agent/llm.py`（`LLMStreamError`）；`agent/openai_llm.py`；`agent/request_trace.py`（`SSEChunkInfo.error_code`） |
| NanoServe | B/C 引擎 | `nanoserve/metadata.py`；`nanoserve/block_manager.py`（`pin_prompt_head`、`reclaim_for_capacity`）；`nanoserve/scheduler.py`；`nanoserve/metrics.py` |
| NanoServe | D router | `nanoserve/router/affinity.py`（`ReplicaSelector`、`StickySessionMap`）；`nanoserve/router/server.py`；`nanoserve/router/sse.py`；`nanoserve/router/health.py` |
| NanoServe | 基准 | `scripts/bench_session_cache.py`；`scripts/bench_scheduling.py`；`scripts/router_benchmark.py` |

## 结果速查

| 证据 | 关键数字 | 口径 |
|---|---|---|
| A trace/replay | serial service TTFT p50 105.6ms / arrival 522.1ms；scheduled 204.5 / 205.3ms | n=4，3 fresh repeats，协议证据 |
| B session pin | pressure turn-2 96 tokens/session vs 0；TTFT p50 228.99 → 146.94ms | n=12，seed=300，CPU tiny |
| C scheduling | 高优先级 TTFT p50/p99 1737.39/2598.92 → 369.66/445.93ms | n=12，seed=400，CPU tiny |
| D router | W1 命中 7.4% → 40.9%；W2 53.3% → 62.8% | 2 副本，3 次重复中位，CPU tiny |

完整表格、复现命令与边界见 [`docs/agentic-serving.md`](../agentic-serving.md)。
