# Proposal: Agentic Serving 请求级 trace 与回放 benchmark

关联跟踪 issue：[#341](https://github.com/Xingkai98/asterwynd/issues/341)。同系列后续 change（依赖本 change 的 metadata 契约）：B `agentic-serving-cache`（issue #342）、C `agentic-serving-schedule`（issue #343）、D `agentic-serving-route`（issue #344）。

## Change Type

- primary: feature

## Why

Asterwynd 现有 benchmark 衡量的是任务成功率、token、成本和 wall time，回答的是「agent 能不能把任务做完」；它**不回答「LLM serving 侧每一条请求有多快、尾部有多差、满足 SLO 的吞吐是多少」**。而 agent 负载与聊天负载的形状不同：多轮会话复用长稳定前缀、并行子 agent 同时打一个 LLM 实例、工具调用把一次用户任务拆成多次请求、compaction 会让稳定前缀失效。没有请求级观测，就无法量化推理引擎侧的优化，也无法给 B/C/D 提供共同底座。

现状的三个硬缺口由独立 grill 逐条核实（`reviews/grill-design.md` 的 F1–F7）：

1. **现有 trace 没有延迟字段**：`TraceRecorder.record_iteration` 只记 iteration、正文预览、tool_calls、input/output tokens、model、finish_reason，没有 TTFT、总延迟、attempts（`agent/trace_recorder.py:109-134`）；`LLMStreamEvent` 也没有时间字段（`agent/llm.py:122-130`）。
2. **现有 trace 不能回放**：它不记请求正文、tool schemas 和请求开始时间，`record_iteration` 的时间戳是「记录时刻」（响应完成后），所以「读取 trace 按到达时间回放」在现有数据上不成立。
3. **benchmark 路径没有 session 身份**：`TraceRecorder` 构造只传 task_id/mode/run_id，`session_id` 默认 `None`（`benchmarks/runner.py:405-408`），schema 必须允许 null。

独立对抗审阅（`reviews/grill-adversarial.md`）又证伪了四个设计假设，本 proposal 已按修复后的契约收敛：**prefix hash 不能依赖只有 Anthropic 路径才有的 `CachePlan`**、**SLO 必须 arrival-based 而不是 send-based**、**fresh-endpoint 协议必须对真实 NanoServe 可执行**、**B/C 的 epoch/priority/deadline 必须有合法生产者 seam 且 session 必须是稳定 root session**。

同时，NanoServe 的 `ChatMessage` 只有 `role` + `content: str`，没有 tools/tool_calls（`nanoserve/server.py:69-78`），README 明确不支持工具调用。因此 A 的 replay 必须是**chat-only 的 open-loop 形状回放**，不能假装能精确重放 agent 的工具调用流量；遇到工具 workload 必须显式拒绝，不能静默降级。

本 change 是 A/B/C/D 系列的**底座**：A 定义并实现共享的 `x-asterwynd-*` 请求元数据契约、请求级 trace、chat-only replay、指标与 baseline 协议；B/C/D 在引擎侧消费同一 wire 契约。A 不实现任何新的推理引擎机制。

## What Changes

1. **统一请求元数据契约（A 拥有客户端侧，B/C/D 消费 wire 契约）**
   - 新增 canonical `x-asterwynd-*` HTTP header 发射契约（全部可选、逐请求）：`session-id` / `prefix-group` / `prefix-epoch` / `workflow-id` / `node-id` / `priority` / `deadline-ms`，外加通用 `x-request-id`。**A 不解析服务端 header**，引擎解析/缺省行为归 B/C/D 的 spec delta。
   - 新增 `RequestMetadata` 客户端接口与 run-scoped ContextVar 传播：metadata 必须 per-request 传递，不得挂在 LLM 对象字段上；并发子 agent 共享 LLM 实例时互不串味。非法/超长/非 ASCII 字段逐字段省略并记录诊断，不抛出、不截断成另一个合法值。
   - 新增 **`MetadataOverrides` producer seam**：B（compaction epoch）与 C（DAG priority/deadline）只写这个 **run/orchestration scope** ContextVar，由设置方在 run 开始 set 一次、结束 reset 一次；`_call_llm` 只快照合并、**不 reset**（否则同一 run 的第二个请求会丢失 B/C 值）。A 拥有接口，B/C 填值。
   - **显式 sentinel 语义**：`prefix_epoch` / `priority` / `deadline_ms` 在客户端是 nullable——未设置 = 省略 header，整数（含 0）= 显式设置并发送；未设置不归一成 0。消费方（B/C/D）在 header 缺失时按缺省值处理。
   - 新增**稳定 root session id**：根 `AgentLoop.run` 设置，子 agent 继承；不得用 process-local `subagent_id` 充当 `x-asterwynd-session-id`。
   - 稳定前缀组 key（`prefix_group`）改由 **provider-neutral 的 `StablePrefixPlan`** 计算：基于实际 outbound payload 的 model + stable system blocks（含 leading plain-string system message）+ stable tools，显式记录 `selector_enabled`；**不依赖 `CachePlan`**（它是 Anthropic 断点位置，selector ON 时 system block 数为 0，OpenAI 路径不计算），**不依赖 tokenizer**。典型 outbound payload 在 Anthropic/OpenAI 路径得到同一 hash。

2. **请求级 trace `serving-trace/1`**
   - 新增独立 append-only JSONL（benchmark 路径落 `<run_dir>/tasks/<task_id>/serving_trace.jsonl`），不扩展现有 `trace.json` 的 schema 1.1；用 `run_id` + `iteration` + `request_id` 关联。
   - 双层插桩：`AgentLoop._call_llm` 负责请求生命周期、身份、稳定前缀、tool 汇总与最终状态；OpenAI provider 的 SSE 解析层负责每次 HTTP attempt、首个语义输出 delta、后续输出 delta 时间、chunk 数与 usage。
   - 记录 **send-based service latency**（`ttft_from_send_ms`）、ITL 摘要、TPOT、总延迟、chunk 数、prompt/output tokens、`cache_read_tokens`（带来源）、tool 调用次数/参数字节、attempts/attempts_source、状态（ok/error/timeout/cancelled）/错误类型、finish_reason。
   - 识别 HTTP 200 的 SSE 顶层 `error` 帧：trace 记 `status="error"`，不伪造 TTFT。默认关闭；observer 缺失时 provider 只做一次 contextvar 读取后走原路径；observer 异常必须吞掉；取消/超时在 `finally` 补状态。
   - **cached tokens 只进 trace，不改 `Usage`**：避免在 serving 配置关闭时改变 cost ledger/workflow budget/benchmark 既有数字；接入账本是独立计费修正 change（deferred）。
   - `trace_max_bytes` 是每个 task 文件上限；benchmark run 级结果/报告聚合 `serving_trace_truncated`。

3. **Chat-only replay workload `serving-workload/1`**
   - 声明式 workload：name、seed、defaults（model/stream/temperature/max_tokens/max_in_flight/include_usage）、SLO（ttft/tpot/e2el，ms）、requests（id、session/prefix/workflow/node 身份、arrival_ms、messages、max_tokens/seed）。
   - loader 显式拒绝 `tools` / `tool_calls` / `tool_choice` / `role="tool"` / 非字符串 content / `stream=false`；显式校验 metadata 字段（ASCII、长度、sha256 格式、非负范围）；已知扩展字段 `generated_from_trace` / `source_trace_schema` / `metadata` / `length_truncated` 白名单接受，未知字段拒绝。
   - 支持从 `serving-trace/1` 导出**形状** workload（到达 offset、会话分组、长度、并发、工具计数），导出按 loader 上限 clamp 并标 `length_truncated`；真实 trace（~200 次调用）按 ≤32/≤64 请求**分片**为多个 workload + manifest（不提高 loader 上限），每片 arrival 重基并记录 `part_start_offset_ms`；不捕获/回放 prompt 正文；exact payload replay 明确 deferred。

4. **Replay driver 与客户端指标**
   - 按绝对 `arrival_ms` open-loop 调度到 OpenAI 兼容端点（NanoServe / fake），记录 `scheduled_at_ms` / `sent_at_ms` / `queue_delay_ms`。
   - 客户端测量双口径：**`ttft_from_send_ms` = service latency**（单独报告，不用于 SLO）；**`ttft_from_scheduled_ms = queue_delay_ms + ttft_from_send_ms` = arrival-based**，用于 headline 与 SLO。serial 臂（`max_in_flight=1`）的排队会真实反映在 arrival-based 指标里，不再产生假 SLO。
   - ITL 在 raw `requests.jsonl` 保存原始 `itl_ms[]`，run 级分位数 pooled 计算，避免 per-request 摘要二次分位偏差。
   - 指标：arrival-based TTFT/E2E 与 service TTFT 分开、ITL/TPOT 的 p50/p95/p99、SLO 达成率（分母 = 已到达请求）、goodput（满足全部 SLO 的完成请求数/窗口秒数；未配置 SLO 时 `null` + `throughput_req_s`）、tokens/s、总 token、每完成任务 token 成本、cache hit tokens（带来源）；报告固定为 JSON + Markdown。
   - 默认发送 `stream_options: {"include_usage": true}`；usage 缺失时报告 null，不写 0。
   - baseline 固定为同 workload、同 endpoint、同模型 seed 的 **serial（max_in_flight=1） vs scheduled（workload 并发）**；SLO 对比使用 arrival-based 指标；不跨 CPU/GPU、不跨 provider。

5. **可执行的重复与洁净协议**
   - 3 次重复，每个 repeat 使用**新 endpoint 进程**：`--endpoint-command` 支持 `{port}` 占位符，driver 分配/释放端口、按进程组启停并等待健康；`--endpoint URL` 始终是请求/健康目标。
   - 外部端点 + `repeats>1` 且无 lifecycle、无 `--allow-nonfresh` 时，CLI **在 repeat 1 前拒绝**；`--allow-nonfresh` 是显式的 warm-cache 探索模式，标 `protocol_status="exploratory_warm_cache"`、不产出 median/正式 SLO/goodput 结论。
   - freshness 检查区分：200+fresh、200+非 fresh、401/403/5xx（直接 fail）、404/无 `/stats`（需显式 `--allow-unverified-freshness`）。fake 端点测试显式传该 flag。
   - 固定模型/采样 seed、温度 0；三份 raw run 全保留，报告取中位 run 并同时列出三次全部数值；median 在 TTFT 为 null 时 fallback 到 E2E；n<100 时标注「p99 仅参考」；报告显著标注 CPU-only 与相对机制对比。

6. **文档与证据**
   - 新增 `docs/agentic-serving.md`（trace schema、metadata 契约、StablePrefixPlan、replay 协议、指标定义、边界）；更新 `docs/benchmark-plan.md`、`README.md` / `README_EN.md` 入口；新增 `docs/interview-script/agentic-serving.md` 与架构图。
   - fake endpoint 的测量正确性校验（注入延迟 ≥100ms/≥50ms，容差 ±25ms 或 ±10%）+ NanoServe `--tiny` 冒烟；单测不依赖真实网络。

## Capabilities

### New Capabilities

- `agentic-serving`: A 拥有的**客户端侧**跨 change 请求元数据契约——`x-asterwynd-*` header、`RequestMetadata`、`MetadataOverrides` producer seam、稳定 root session、`StablePrefixPlan`/`prefix_group`、配置门控。引擎侧解析/缺省/epoch 递增归 B/C/D 的 spec delta，不在 A 验收。

### Modified Capabilities

- `observability`: 新增 `serving-trace/1` 请求级 trace、双层插桩、首语义输出 service latency/ITL 定义、usage/cache 来源标注、SSE error 帧与 provider 行为隔离。
- `benchmark`: 新增 `serving-workload/1` chat-only workload、open-loop replay driver、arrival-based SLO/goodput、pooled ITL、fresh-endpoint 3 次重复与 serial baseline 协议。

## Non-Goals

- **不实现任何推理引擎机制**：prefix cache、session-aware 调度、prefix-aware 路由全部归 B/C/D；本 change 不改 NanoServe 仓库。
- **不交付服务端 header 解析**：A 只定义客户端发射契约并提供生产者 seam；B/C/D 在自己仓库按 wire 表实现 `from_headers()` 等价逻辑。
- **不声称 GPU/kernel/量化收益**：只做 CPU-only 的机制对照，报告不跨硬件、不跨 provider。
- **不做 exact payload capture/replay**：A 的 trace 不含 prompt 正文，workload 是声明式形状；exact replay 需单独的 opt-in payload capture，明确 deferred。
- **不回放工具调用流量**：工具 workload 显式拒绝；tool 调用只作为 trace 中的计数/字节元数据。
- **不实现 Anthropic wire 级指标**：Anthropic 路径只记 loop 层总延迟与 usage，TTFT 记 `null` + `unavailable_provider_not_instrumented`。
- **不把 cached tokens 接入 `Usage`/cost ledger**：A 只写 trace；账本修正另立独立 change（需成本测试与影响分析）。
- **不纳入 llama.cpp**：本机无二进制，fake + NanoServe `--tiny` 足够验收。
- **不输出自托管模型的 USD 成本**：价格表未知，只报 token 与 tokens/s；USD 仅对价格表已知模型可选。
- **不做 HTML 报告、跨 provider 对比、SmolLM 多次重复、多副本路由、非流式 replay**。

## Impact Analysis

- **能力域**：新增 `agentic-serving`（仅客户端契约）；修改 `observability`、`benchmark`。当前规格同步点：`openspec/specs/observability/spec.md`、`openspec/specs/benchmark/spec.md`，新建 `openspec/specs/agentic-serving/spec.md`；`openspec/project.md` 的能力域地图在归档同步时补入（不强制在本 change 实现前改动）。
- **代码（asterwynd）**：
  - 新增 `agent/request_trace.py`：`serving-trace/1` schema、`RequestMetadata`、`MetadataOverrides`、root session ContextVar、sink/ContextVar、append-only writer、**`StablePrefixPlan`/`prefix_group`**（provider-neutral）。
  - 修改 `agent/openai_llm.py`：SSE 语义 delta 时间、attempts、SSE `error` 帧、trace-only cached tokens 解析、逐请求 metadata header（配置门控）；**不改 `Usage` 对象**。
  - 修改 `agent/loop.py`：`_call_llm` begin/finalize、metadata/overrides 读取、`StablePrefixPlan` 计算（不检查 `supports_cache_control`）、root session 设置、取消/超时路径。
  - 修改 `agent/config.py`：`serving` 配置段（`trace_enabled` / `trace_max_bytes` / `emit_metadata_headers`），默认关闭并做类型/范围校验。
  - 修改 `agent/main.py`：新增 `benchmark-serving` 子命令（workload/endpoint/endpoint-command/repeats/baseline/SLO 覆盖/`--from-trace`/`--allow-nonfresh`/`--allow-unverified-freshness`）；`build_llm` 透传 `emit_metadata_headers`。
  - 修改 `benchmarks/agent_runner.py`：在 benchmark task output 目录安装 trace sink，子 agent 通过 ContextVar 继承；run 级 truncation 聚合。
  - 修改 `benchmarks/models.py` / `benchmarks/report.py`：`TaskResult`/run-level report 承载 `serving_trace_truncated` 与超限 task 列表。
  - 新增 `benchmarks/serving_workload.py`（schema、loader、trace→shape 导出）、`benchmarks/serving_replay.py`（open-loop driver + service/arrival 双口径测量 + pooled ITL + 指标/报告）。
- **行为变更**：仅有配置门控下的新增 trace/header；`Usage`、cost ledger、workflow budget、benchmark 既有 `cache_read_tokens` **不变**（cached tokens 只进 trace）。关闭两个开关时 OpenAI 请求 body/headers 逐字节不变。
- **测试**：StablePrefixPlan conformance（selector ON/leading string/OpenAI 路径）、MetadataOverrides 的 run-scoped 生命周期/**同一 run 连续请求持久**/并发隔离/root session 继承、未设置 vs 显式 0 header、SSE 语义 delta/error 帧/usage、trace 生命周期/取消/超时/溢出、provider 事件序列回归、workload 拒绝/扩展字段/**~200 条分片 roundtrip**、arrival-based SLO/serial queue delay、freshness 分支/endpoint-command、pooled ITL、无 SLO 的 null 口径、CLI 参数、`build_llm` 透传、`Usage` 不变。现有 `tests/agent/test_openai_llm.py`、loop/trace 回归必须保持绿。
- **文档**：`docs/agentic-serving.md`（新）、`docs/benchmark-plan.md`、`README.md` / `README_EN.md`、`docs/interview-script/`（新入口 + 图）、`CONTEXT.md`（新增「serving trace / goodput / prefix group / arrival-based latency」词汇）、`docs/openspec-change-backlog.md`（受保护，事件覆盖）。
- **流程**：触及受保护路径 `openspec/specs/**` 与 `docs/openspec-change-backlog.md`，需要 `current_spec_synced` / `backlog_updated` 结构化事件；实现前需要 `grill-adversarial.md` PASS；实现后需要 `/review-loop` 的 building review PASS；独立 worktree + `agentic-serving-bench/2026-12-03` 分支。
- **跨仓库/跨 change 影响**：B/C/D 必须 rebase 到本 change 分支并复用 `x-asterwynd-*` + `RequestMetadata` + `MetadataOverrides`；不得另起 `x-nanoserve-*` 主契约。本 change 只交付客户端契约，不交付 NanoServe 解析；B/C/D 的 spec delta 承载引擎侧义务。
- **不影响**：现有 `trace.json` schema 1.1 与 report/compare 读取路径；现有 provider 默认行为（配置关闭时逐字节不变）；现有 benchmark 任务集与 gate；NanoServe 仓库。
- **待确认影响面**：无。grill 的 Q1–Q7 已由用户预授权按推荐答案收敛（2026-12-03），对抗审阅 F1–F13 已在本版修复；如实现中出现新影响面，先回写本节再继续。

## Reference Implementation Research

- status: enabled
- research_tier: full
- reason: 命中 `full` 判据——本 change 是架构级新增（请求级 trace 协议 + 跨 change 元数据契约 + 新的 benchmark harness），引入新数据格式 `serving-trace/1` / `serving-workload/1`，并对标 vLLM / NVIDIA GenAI-Perf / OpenTelemetry GenAI 等业界 serving benchmark 与可观测性实践。TTFT/ITL/TPOT/goodput 的定义边界、open-loop 到达模型、cache 洁净协议如果选错，B/C/D 的所有数字都会不可比；对抗审阅又证明 prefix key 与 arrival-based SLO 也必须由业界口径支撑。**不判 light/exempt 的理由**：调研结论会反向约束设计——OTel 的 client TTFC vs server TTFT、vLLM 的 goodput SLO 键、SGLang 的 cache 污染实测、llm-d 的 affinity header 实践，分别改变了本设计对 `tpot_ms`、`slo` schema、repeat 协议和 `x-asterwynd-*` 命名空间的写法。
- research questions:
  - **RQ1**：业界如何定义请求级 LLM serving 指标（TTFT / ITL / TPOT / E2E / goodput）？客户端口径与服务端口径的边界在哪里？
  - **RQ2**：serving benchmark 如何生成/回放真实到达序列，如何避免 closed-loop 的 coordinated omission，以及如何避免 warm prefix cache 污染重复实验？
  - **RQ3**：客户端把 per-request 身份/亲和元数据传给 OpenAI 兼容端点时，业界有哪些 header 约定？应该自造命名空间还是复用？
  - **RQ4**：可观测性标准推荐在哪一层采集首 token / token 用量？如何在不改变 provider 行为的前提下做插桩？
  - **RQ5**：trace-based replay 在缺少请求正文时如何保持诚实？业界 trace（Azure / Mooncake）保留哪些字段、session/turn 如何表达？
- findings:
  1. **RQ1：TTFT/TPOT/goodput 已有可复用的业界口径，但「ITL 是否含首 token」各工具不一致。** OpenTelemetry GenAI 语义约定给出 client 侧 `gen_ai.client.operation.time_to_first_chunk` / `time_per_output_chunk` 与 server 侧 `gen_ai.server.time_to_first_token` / `time_per_output_token`，并明确 **client TTFC ≠ server TTFT**：前者含排队、网关、网络与回传，后者只含模型侧 prefill；TPOT 定义为 `(request_duration − TTFT) / (output_tokens − 1)`。vLLM `benchmark_serving.py` 的 TTFT 是「提交 → 首个输出 token」，TPOT 排除首 token，ITL 取逐 token 间隔；goodput 为「满足全部 SLO 的完成请求数 / 秒」，CLI 用 `--goodput ttft:500 tpot:14 e2el:2500`（毫秒，DistServe 定义）。NVIDIA GenAI-Perf 的 ITL 则明确用 `(e2e − TTFT) / (output_tokens − 1)`，并忽略空的首响应、丢弃 `[DONE]`、用滑动窗口排除 warmup/cool-down。**设计影响**：本设计以客户端 arrival-based 口径作为 SLO 唯一口径（见 finding 3），同时记录 `tpot_ms` 与 `chunk_count`/`semantic_delta_count`，并公开 ITL 是「语义 delta 间隔」而非逐 token；`slo` schema 采用 `ttft_ms` / `tpot_ms` / `e2el_ms` 三键，与 vLLM/GenAI-Perf 可对照；引擎 `/stats` 的 TTFT 只作诊断，不与客户端阈值混用。
  2. **RQ2：open-loop 到达是暴露过载的正确方式，closed-loop 会掩盖 coordinated omission。** vLLM `bench serve` 用 `--request-rate` + `--burstiness` 从 Gamma 分布生成到达间隔（burstiness=1 退化为 Poisson），并明确 `--request-rate inf` + `--max-concurrency` 才是最大吞吐测试；AIPerf 提供 `poisson / constant / gamma / concurrency_burst` 四种 arrival pattern。方法论资料给出的实测是：同一吞吐下 closed-loop 报 1.4s p90 TTFT，open-loop 在同一时刻已是 3.6s 且继续增长。**设计影响**：workload 用绝对 `arrival_ms`（固定 schedule），driver 按单调时钟 open-loop 发送，并记录 `queue_delay_ms`；**SLO 使用 arrival-based TTFT（queue delay + service TTFT），而不是 send-based**——这正是对抗审阅 F2 的修复：serial/安全阀造成的排队必须计入 SLO，否则会虚高。
  3. **RQ2 补充：warm prefix cache 会系统性污染重复实验，必须每次新进程/清 cache；外部端点无法保证 fresh 时必须显式降级。** SGLang 的可复现 prefix-cache benchmark PR 明确把生命周期拆成「生成请求 → warmup → flush cache → prime prefix groups → 测量流量 → 校验命中」，priming 请求不计入 TTFT/TPOT/ITL/吞吐；「flush-before-you-compare」实测未 flush 的重复运行把 TTFT 压低 6×（vLLM）/4.8×（SGLang）；OpenDC-Infer-LC 把 cache 状态分成 cold/benchmark-warmed/prefilled/persistent-session/cross-run 五类并要求分开报告。**设计影响**：3 次重复默认用 `--endpoint-command` 每 repeat 启动新进程；外部端点 + repeats>1 必须显式 `--allow-nonfresh`，标 `exploratory_warm_cache` 且不产出正式 median/SLO；`/stats` 401/5xx 不得降级为 unverified。
  4. **RQ3：请求关联 header 没有唯一标准，应该用自有命名空间并保持可选。** OpenAI 家族常用 `x-request-id`，客户端侧常见 `X-Client-Request-Id`；Azure 入站用 `x-ms-client-request-id`、出站用 `x-ms-request-id`/`x-request-id`；W3C `traceparent`/`tracestate` 是跨网关的分布式追踪机制，Azure 的 GenAI SDK 仅在显式开关下注入，且 `baggage` 因 PII 风险默认不传；llm-d 的 prefix-cache-aware routing 用 affinity filter + 专用 header（如 `x-llm-d-kv-cache-source-p2p-host-port`）做副本亲和。**设计影响**：本 change 用 `x-asterwynd-*` 自有命名空间承载 agent 语义（session/prefix/workflow/node/priority/deadline），加通用 `x-request-id`；全部可选、客户端逐字段校验；不发送 `baggage`，不依赖 `traceparent` 作为业务亲和键；B/C/D 不得另起 `x-nanoserve-*` 主契约。
  5. **RQ4：插桩应分「客户端请求生命周期」与「provider 流解析」两层，且默认关闭。** OTel GenAI 同时定义 client 与 server 指标，并强调高基数标签（trace_id、response.id、conversation.id、用户 ID、prompt 正文）不应进指标；Azure SDK 的 trace context 注入默认关闭、显式 opt-in。**设计影响**：loop 层记录身份/生命周期/汇总，provider 层记录首语义 delta/attempts/usage；trace 用 run-scoped ContextVar sink（仿 `agent/sandbox_events.py`），默认 no-op；不新增 `LLMStreamEvent` 类型/字段，observer 异常全吞，配置关闭时请求逐字节不变；trace 不写 prompt 正文；**cached tokens 只进 trace，不改 `Usage`**，避免改变账本。
  6. **RQ5：业界 trace replay 明确区分「保留到达/长度/session 关系」与「保留正文」。** Azure LLM Code Trace 与 Mooncake Conversation Trace 的 JSONL 行只有 `timestamp` / `input_length` / `output_length`（Mooncake 另有 512-token 块的 `hash_ids`）；Mooncake Bench 保留 session 起始时间、inter-turn 间隔与完整 turn 序列；NVIDIA Dynamo 的 replay 用 `session_id` 把同一会话的后续 turn 做成依赖前一轮完成的 closed-loop session，并支持 `--inter-turn-delay-ms`、`--arrival-speedup-ratio`；AIPerf 支持「不回填响应」的 conversation context 模式。**设计影响**：`serving-workload/1` 以 `arrival_ms` + `session_id` + 形状字段为核心；A 只做 open-loop 形状回放，不把响应回填下一轮，也不声称因果回放；trace→workload 导出只导出形状（到达、会话分组、长度、并发、工具计数），并按 loader 上限 clamp；exact payload 明确 deferred；工具 workload 因 NanoServe 不支持而显式拒绝。
  7. **RQ5 补充：真实 agent trace 的缺口是 A 的立项依据，而不是可复用资产。** 上述业界 trace 都不含 prompt 正文与 tool schemas；本仓现有 `trace.json` 同样只含预览和 token 计数。**设计影响**：A 不把「从现有 trace 精确回放」写进验收；新 `serving-trace/1` 也不捕获正文，只提供形状导出。需要 exact replay 时另开 opt-in payload capture。
  8. **RQ4 补充：prefix key 不应用 tokenizer，而应用实际 outbound payload 的 canonical 文本 hash。** 业界 prefix-aware router（llm-d/SGLang）依赖 token 级 hash，是因为它们掌握 tokenizer/block size 并对齐引擎；本 change 的客户端侧没有这个保证，且 Anthropic/OpenAI 的 outbound 渲染不同。**设计影响**：`StablePrefixPlan` 用 model + stable system blocks + stable tools 的 canonical JSON 文本 hash，显式 `selector_enabled`，不依赖 `CachePlan`/tokenizer；B/C/D 只消费该 key，不自行重算。
- design impact: 上述 findings 直接决定了 D2（双层插桩）、D3（service vs arrival-based 双口径）、D4（trace 字段、status/timeout/attempts_source、trace-only cache）、D5（`x-asterwynd-*`、`StablePrefixPlan`、`MetadataOverrides`、root session）、D6（配置门控）、D7（workload chat-only + 扩展字段白名单 + clamp + 分片导出）、D8（open-loop、queue delay、endpoint-command、SSE error）、D9（arrival-based SLO、pooled ITL、无 SLO 的 null 口径）、D10（fresh endpoint + 3 次重复 + serial baseline）和 D14（must-ship vs deferred）。调研没有给出可直接复用的实现，本 change 的实现必须自建，但字段命名、公式与协议均与 vLLM/GenAI-Perf/OTel 可对照。

## 验收（本 change 的验收口径，只进 proposal、不进 spec）

- **一条命令可复现**（fresh endpoint 协议）：`asterwynd benchmark-serving --workload <file> --endpoint-command "python -m nanoserve.server --tiny --port {port}" --repeats 3 --baseline serial`；driver 为每个 repeat 分配端口、启动/终止进程组，6 个 repeat 串行跑完。
- **外部端点模式**：`--endpoint <url> --repeats 1` 可直接跑；`--endpoint <url> --repeats 3` 必须显式 `--allow-nonfresh`，此时标 `exploratory_warm_cache` 且不产出正式 median/SLO/goodput 结论。
- **baseline 对比**：同一 workload、同一 endpoint 类型、同一模型 seed 的 serial vs scheduled；SLO 使用 arrival-based TTFT，serial 臂的排队被真实计入；报告给两份结果与差值，不跨硬件/不跨 provider。
- **测量正确性**：fake endpoint 注入已知延迟（首 delta ≥100ms、ITL ≥50ms），driver 测得值在 ±25ms 或 ±10% 容差内；否则 fail。
- **测试**：StablePrefixPlan conformance（含 selector ON/OpenAI 路径）、MetadataOverrides 的 run-scoped 生命周期/连续请求持久/并发隔离、未设置 vs 显式 0 header、arrival-based SLO/serial queue delay、freshness 分支/endpoint-command、pooled ITL、SSE error 帧、workload 拒绝/**~200 条分片 roundtrip**、无 SLO 的 null 口径全部有定向测试；单测不依赖真实网络。
- **CPU-only 标注**：报告与文档显著写明 CPU-only、相对机制对比，不声称 kernel/量化收益。
- **真实冒烟**：NanoServe `--tiny` 跑 4 请求 × 8 output token × 1 repeat，结果落盘并披露 n 很小、p99 仅参考。
- **文档**：`docs/agentic-serving.md`、`docs/benchmark-plan.md`、README/README_EN、interview-script 入口同步。
