# Design: Agentic Serving 请求级 trace 与回放 benchmark

## Context

本 design 是 A/B/C/D 系列的 A（底座）。独立 grill（`reviews/grill-design.md`）钉死了三件事：**trace 只有新采才能回放**、**TTFT 从首个语义输出 delta 算**、**4 核上只能跑 tiny + 小规模 workload**。独立对抗审阅（`reviews/grill-adversarial.md`）又钉死了另外四件事：**prefix_group 必须 provider-neutral、不依赖只有 Anthropic 路径才有的 CachePlan**、**SLO 必须 arrival-based**、**fresh-endpoint 协议必须可执行**、**B/C 字段必须有合法生产者 seam**。本版 design 已按 F1–F13 重写。

本 design 依赖的机制事实（均已按基线源码复核）：

- 现有 `TraceRecorder` 把全部 step 收在内存、run 结束才一次写出（`agent/trace_recorder.py:81-90,109-134,312-331`）；`record_iteration` 的 timestamp 是记录时刻而非请求开始时刻；`LLMStreamEvent` 无时间字段（`agent/llm.py:122-130`）。
- Hook 的 `after_llm_call` 只拿到完整 `LLMResponse`；`AgentLoop` 只把正文 delta 暴露为 `assistant_delta`，tool_calls 在 provider 内部累积到 `complete` 才出现（`agent/hooks/manager.py:16-18`、`agent/loop.py:1290-1358`、`agent/openai_llm.py:204-259`）。
- `CachePlan` 是 **Anthropic cache_control 的断点位置**，只在 `supports_cache_control` 为真时计算（`agent/loop.py:1360-1377`）；selector 开启时它固定返回 `stable_system_block_count=0`（`agent/loop.py:1409-1414`）；`OpenAILLM` 没有该能力（只有 `agent/anthropic_llm.py:128` 声明）。因此 prefix hash **不得**从 CachePlan 反推。
- 工具 selector 的稳定集合是 `tool_registry._selector._stable`（`agent/loop.py:1416-1425`）；它与 CachePlan 无关，是 provider-neutral 的注册表事实。
- SubAgentManager 自己 `new AgentLoop(...)`，子 loop 的 `session_id=sub.session_id` 是 process-local `subagent_id`（`agent/subagent/manager.py:1214,1331-1334`）；`agent/subagent/context.py` 有 workflow/node/run 的 ContextVar，但没有 root session id。
- NanoServe `ChatMessage` 只有 `role` + `content: str`（`nanoserve/server.py:69-78`）；`/stats` 返回 `requests_started` / `requests_finished` / `generation_tokens` / `prompt_tokens` / `prefix_cache_hit_tokens`（`nanoserve/metrics.py:216-228`），prefix cache 是进程内状态；流式 usage 只在 `stream_options.include_usage` 为真时发送（`nanoserve/server.py:583-586,614-627`）；HTTP 200 也可能发 `data: {"error": ...}`（`nanoserve/server.py:501-511`）；默认 `max_model_len=2048`，byte tokenizer 近似 1 byte = 1 token。
- 客户端 TTFT 与引擎 TTFT 定义不同：引擎从 `add_request` 的 `Sequence.arrival_time` 起算，不含 HTTP 接收、鉴权、分词与 SSE 回写（`nanoserve/sequence.py:64`、`nanoserve/engine.py:114-120`）。

## Goals / Non-Goals

**Goals:**

1. 定义并锁定 B/C/D 共用的 `x-asterwynd-*` header 契约、`RequestMetadata` 接口、**provider-neutral 的 `StablePrefixPlan`/`prefix_group`**、B/C 字段的生产者 seam 与稳定 root session id。
2. 交付默认关闭的 `serving-trace/1` 请求级 trace，能回答「每条 LLM 请求的 service 延迟/ITL/usage/身份」而不改变 provider 行为。
3. 交付 chat-only 的 `serving-workload/1` 与 open-loop replay driver，能对 fake 或 NanoServe `--tiny` 复现到达序列并测 **arrival-based** TTFT/ITL。
4. 交付指标/SLO/goodput 报告、**可执行的 fresh-endpoint 3 次重复协议**与 serial vs scheduled baseline。
5. 给 B/C/D 留下稳定的 wire 契约、生产者 seam 与可复用的 trace/workload 数据形状。

**Non-Goals:**

- 不改 NanoServe 引擎、不做服务端 header 解析（B/C/D）。
- 不做 exact payload capture/replay、不发送/回放 tools 或 tool_calls。
- 不测 Anthropic wire 级 TTFT、不接 llama.cpp、不做 GPU/kernel/量化结论。
- 不做 HTML、不做多副本路由、不做自托管 USD 成本。
- 不把 trace 接入交互式 CLI/Web（benchmark 路径优先，交互路径 deferred）。
- A 不交付 `from_headers()` 的 Python 实现；引擎解析是 B/C/D 在自己仓库按 wire 契约实现的义务。

## D1: trace 落独立 append-only JSONL，schema 为 `serving-trace/1`

**选择**：新增 `<run_dir>/tasks/<task_id>/serving_trace.jsonl`（benchmark 路径），一行一条请求记录；不扩展现有 `trace.json` 的 steps，也不改其 `schema_version` 1.1。

**理由**：`TraceRecorder` 是全量 in-memory、结束才写；把请求记录塞进 step trace 会让单任务 trace 随请求数线性膨胀，并与现有 report/compare 的读取路径耦合。独立 JSONL 可 append、可轮转/截断，生命周期与 step trace 解耦；用 `run_id` + `iteration` + `request_id` 关联。

**不变量**：`serving_trace.jsonl` 只含聚合 timing 与计数，不含 prompt/回复正文、不含逐 chunk 时间戳；正文捕获是另一个 opt-in 能力，A 不承诺。trace 不是 SLO 证据（见 D3/D9）。

## D2: 双层插桩——AgentLoop 生命周期 + provider SSE 语义层

**选择**：

- **AgentLoop 层**（`_call_llm`）：在调用 provider 前打开请求记录（身份、iteration、model、stream、`StablePrefixPlan`、metadata），在 `finally` 中 finalize（总延迟、usage、tool 汇总、status；取消记 `cancelled` 并继续抛）。这一层保证即使 provider 没插桩（如 Anthropic），也有一条请求记录。
- **Provider 层**（仅 `OpenAILLM`）：在每次 HTTP attempt 前记 attempt 开始；在 SSE delta 分类点记录首个/后续**语义输出 delta**、chunk 数、usage 的 cached tokens；识别顶层 `error` 帧并标记录错误；错误向上抛，由 loop 层 finalize。
- 两层通过 **run-scoped ContextVar** 传递「当前请求的 trace handle」；provider 每个请求只读一次 contextvar，per-delta 只调本地 handle 的方法。sink 缺失时为 no-op。
- 不新增、不修改 `LLMStreamEvent` 的类型/字段（会破坏现有精确事件序列断言）；不把 trace 放进 Hook（Hook 缺首 token/attempts/流事件）。

**隔离要求**：observer 的任何异常必须 `try/except` 吞掉，只计数不打断对话；handle 的 per-delta 方法必须是非阻塞内存操作；文件写入只发生在 finalize（每条请求一次），用锁串行化。取消路径用 `finalized` 标志在 `finally` 补 `status="cancelled"`，不得吞 `CancelledError`。SSE 顶层 `error` 帧只标 trace 记录为 error（provider 控制流在 A 内不改），finalize 不得把它覆盖成 ok。

**为什么不是只放 loop 层**：tool-call-only 回合的正文 delta 为空，loop 层拿不到首个 tool_calls delta 的时间；纯 loop 层也无法区分 role-only / 空 / finish / usage chunk。

**为什么不是只放 provider 层**：provider 不知道 run/session/workflow/iteration/稳定前缀，也无法在取消时保证 finalize。

## D3: 计时口径——trace 用 send-based service latency，SLO 用 arrival-based

这是对抗审阅 F2 的修复：**两者必须分开命名、分开报告，禁止混用。**

**Agent trace 侧（service latency）**：provider 在第一次 HTTP attempt 即将发出前取 monotonic 时间；`ttft_from_send_ms` = 首个语义输出 delta 时间 − attempt 起点；`total_ms` = 请求发出 → 流结束。Agent trace 没有「workload 计划到达时刻」这个概念，因此 **trace 字段不叫 SLO TTFT，也不用于 SLO 判定**。

**Replay 侧（arrival-based）**：每个请求有三个时刻：

- `scheduled_at_ms`：workload 的到达时刻（run 起点 + `arrival_ms`）；
- `sent_at_ms`：driver 实际发出时刻；
- `queue_delay_ms = sent_at_ms − scheduled_at_ms`（即 dispatch lag；`max_in_flight` 安全阀或驱动落后都会产生）。

`ttft_from_send_ms` 仍是 send-based；**headline 与 SLO 使用**：

`ttft_from_scheduled_ms = queue_delay_ms + ttft_from_send_ms`

同理 `e2e_from_scheduled_ms = queue_delay_ms + e2e_from_send_ms`。`tpot_ms` 是 decode-only，不含排队，SLO 直接比较其数值。

**SLO 分母**：所有**已到达**的请求（`scheduled_at_ms` 落在测量窗口内），包括 error/timeout；不是只数 ok。serial 臂（`max_in_flight=1`）会产生大 `queue_delay_ms`，因此其 arrival-based TTFT 会真实反映排队，**不会再出现「每个请求 service TTFT 50ms 所以 SLO 100%」的假象**。scheduled 臂触发安全阀时同理。

**首个语义输出 delta**：

| 字段 | 是否计首 token | 说明 |
|---|---|---|
| `delta.content` 非空 | 是 | 正文 |
| `delta.reasoning_content` 非空 | 是 | 思维链也算「模型已在输出」 |
| `delta.tool_calls` 中任一 `id`/`name`/`arguments` 非空 | 是 | tool-call-only 回合必须有 TTFT |
| role-only chunk（`{"role":"assistant","content":""}`） | 否 | NanoServe 固定发首 chunk |
| 空 delta / 仅 `finish_reason` chunk | 否 | 控制帧 |
| `choices` 为空、仅 `usage` 的 chunk | 否 | usage 帧 |
| 顶层 `error` 帧 | 否，且记 `status="error"` | HTTP 200 的服务端流式错误 |
| `[DONE]` / 非 `data:` 行 | 否 | 流结束/注释 |

**ITL**：取所有语义输出 delta 的时间戳序列，相邻差值。request 级报 p50/p95/p99 与 `semantic_delta_count`；**run 级 ITL 分位数必须对所有请求的原始间隔 pooled 计算**（见 D9），不得对 per-request 分位数再做分位数。同时报 `chunk_count`（原始 SSE data 帧数，不含 `[DONE]`）与 `tpot_ms`，避免把 chunk 间隔冒充 token 间隔。

**TPOT**：优先 `(最后一个语义 delta 时间 − 首个语义 delta 时间) / (output_tokens − 1)`，`output_tokens` 来自 provider usage，`tpot_source="usage"`；usage 缺失时用 `semantic_delta_count − 1` 作分母，`tpot_source="delta_count"`。`output_tokens <= 1` 或 delta < 2 时 `tpot_ms=null`。

**非流式**：A 的 replay loader 拒绝 `stream=false`（见 D7）；agent trace 若遇到非流式 provider，`ttft_from_send_ms=null` + `ttft_source="unavailable_non_streaming"`，不插值。

**无语义 delta**：`ttft_from_send_ms=null`、`ttft_source="unavailable_no_semantic_delta"`，请求仍记录并计入不可用，不丢记录。

**Provider 未插桩**（Anthropic）：loop 层记录总延迟与 usage，`ttft_from_send_ms=null`、`ttft_source="unavailable_provider_not_instrumented"`。

**SSE 错误帧**：driver 与 trace observer 都识别顶层 `error`；driver 记 `status="error"`、`error_type`/`http_status`，不进入 ok 分母；trace 记 `status="error"`、`error_type="sse_error_frame"`，不伪造 TTFT。

## D4: `serving-trace/1` 记录 schema

JSONL 每行一个对象，字段如下（`null` 表示不可用，不用 0 伪造）：

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `schema` | string | 是 | 固定 `"serving-trace/1"` |
| `request_id` | string | 是 | 单请求关联 id；与 metadata `x-request-id` 一致 |
| `run_id` | string/null | 是 | agent run id；benchmark 路径由 TraceRecorder 提供 |
| `session_id` | string/null | 是 | **稳定 root session id**；benchmark 路径允许 null |
| `iteration` | int | 是 | AgentLoop iteration |
| `workflow_id` / `node_id` | string/null | 是 | 来自 subagent ContextVar；根 loop 为 null |
| `provider` | string | 是 | provider 层 authoritative：`openai` / `anthropic` / `fake` / `unknown` |
| `model` | string/null | 是 | provider 模型名 |
| `stream` | bool | 是 | 是否走流式 |
| `started_at_ms` / `ended_at_ms` | int | 是 | Unix epoch 毫秒 |
| `total_ms` | float | 是 | 请求发出 → 流结束（send-based） |
| `ttft_from_send_ms` | float/null | 是 | 首语义 delta − attempt 起点（service latency，非 SLO） |
| `ttft_source` | string | 是 | 四个枚举见 D3 |
| `itl_p50_ms` / `itl_p95_ms` / `itl_p99_ms` | float/null | 是 | per-request 语义 delta 间隔分位 |
| `semantic_delta_count` | int | 是 | 语义输出 delta 数 |
| `chunk_count` | int | 是 | 原始 SSE data 帧数（不含 `[DONE]`） |
| `tpot_ms` | float/null | 是 | 见 D3；附 `tpot_source` |
| `prompt_tokens` / `output_tokens` | int/null | 是 | provider usage；缺失 null |
| `cache_read_tokens` | int/null | 是 | provider 报告才填；缺失 null（不得写 0） |
| `cache_source` | string | 是 | `provider_usage` / `unavailable` |
| `prefix_group` | string/null | 是 | `sha256:<64 hex>`；即稳定前缀 hash，无稳定前缀 null |
| `prefix_epoch` | int/null | 是 | null = 未设置（header 省略）；显式 0 也是有效值 |
| `priority` | int/null | 是 | null = 未设置（header 省略）；显式 0 也是有效值 |
| `deadline_ms` | int/null | 是 | null = 未设置（header 省略）；显式 0 = 无 deadline |
| `tool_call_count` | int | 是 | 本请求 response 的 tool_calls 数 |
| `tool_args_bytes` | int | 是 | tool_calls arguments 的 UTF-8 字节和 |
| `attempts` | int/null | 是 | HTTP attempt 数；provider 未插桩时 null |
| `attempts_source` | string | 是 | `provider` / `loop_fallback` |
| `status` | string | 是 | `ok` / `error` / `timeout` / `cancelled` |
| `error_type` | string/null | 是 | loop 已分类的错误类型；SSE error 帧记 `sse_error_frame` |
| `finish_reason` | string/null | 是 | provider finish_reason |

示例（单行 JSON，仅为格式示意，不是实现代码）：

```json
{"schema":"serving-trace/1","request_id":"req-1","run_id":"run-1","session_id":null,"iteration":3,"workflow_id":null,"node_id":null,"provider":"openai","model":"tiny","stream":true,"started_at_ms":1764700000000,"ended_at_ms":1764700000800,"total_ms":800.0,"ttft_from_send_ms":120.0,"ttft_source":"first_semantic_delta","itl_p50_ms":18.0,"itl_p95_ms":31.0,"itl_p99_ms":35.0,"semantic_delta_count":32,"chunk_count":32,"tpot_ms":20.0,"tpot_source":"usage","prompt_tokens":1024,"output_tokens":32,"cache_read_tokens":null,"cache_source":"unavailable","prefix_group":"sha256:ab12…","prefix_epoch":0,"priority":0,"deadline_ms":null,"tool_call_count":0,"tool_args_bytes":0,"attempts":1,"attempts_source":"provider","status":"ok","error_type":null,"finish_reason":"stop"}
```

**usage/cache 来源（F10 修复）**：A **只把** `usage.prompt_tokens_details.cached_tokens` 写进 trace 的 `cache_read_tokens`/`cache_source="provider_usage"`，**不改 `Usage` 对象**，因此 cost ledger、workflow budget、benchmark `cache_read_tokens` 的基线行为不变。NanoServe 当前 `_usage` 不返回 cache 明细，故 trace 记 `null` + `cache_source="unavailable"`。若需要引擎侧命中，只能从 `/stats` 的 `prefix_cache_hit_tokens` 差值推算并标 `cache_source="engine_stats_delta"`（诊断，不作为 SLO）。**不得把不可用写成 0。** 把 cached tokens 接入 `Usage`/成本账本是一个独立的计费修正 change，本 change 明确 deferred（需要单独的成本测试与影响分析）。

**截断（F13/minor 修复）**：`trace_max_bytes` 是**每个 task 的 `serving_trace.jsonl` 文件上限**；超限后停止写并在旁写 `<file>.truncated` 计数标记。benchmark 的 run 级结果/报告 SHALL 聚合 `serving_trace_truncated=true`（任一 task 超限即真），并给出超限 task 列表。`benchmarks/models.py` 的 `TaskResult` / `benchmarks/report.py` 需要承载该字段（见 Impact Analysis 与 tasks）。

## D5: 统一元数据契约（A 拥有客户端侧，B/C/D 消费 wire 契约）

### D5.1 canonical header（客户端发射契约）

所有 header 均为可选；值必须为可打印 ASCII、去除首尾空白、空值省略；**A 不实现服务端解析**，引擎侧解析/缺省行为由 B/C/D 的 spec delta 定义。

| Header | 类型/编码 | 缺省 | 语义 |
|---|---|---|---|
| `x-asterwynd-session-id` | string ≤128 | 省略 | **稳定 root session id**（子 agent 继承，不是 process-local subagent id） |
| `x-asterwynd-prefix-group` | `sha256:<64 hex>` | 省略 | 客户端按 `StablePrefixPlan` 计算的稳定前缀组 key |
| `x-asterwynd-prefix-epoch` | 非负十进制 int | 省略（未设置） | compaction 使稳定前缀失效时递增；**显式 0 是合法值并发送**；header 缺失时消费方按 0 处理 |
| `x-asterwynd-workflow-id` | string ≤128 | 省略 | workflow 关联 |
| `x-asterwynd-node-id` | string ≤128 | 省略 | workflow node 关联 |
| `x-asterwynd-priority` | 十进制 int（可负） | 省略（未设置） | 越大越紧急；**显式 0 是合法值并发送**；header 缺失时消费方按 0 处理 |
| `x-asterwynd-deadline-ms` | 非负十进制 int | 省略（未设置） | 相对请求发送时刻的 TTL（毫秒）；**显式 0 是合法值并发送**（语义为无 deadline）；header 缺失时消费方按「无 deadline」处理 |
| `x-request-id` | string ≤128 | loop 生成 | 请求关联 id；trace 的 `request_id` |

**显式 sentinel 语义（F11 修复）**：`prefix_epoch` / `priority` / `deadline_ms` 在客户端一律是 **nullable**：`null` = 未设置（省略 header），整数（含 0）= 显式设置（发送 header）。「未设置」与「显式 0」是两种不同状态；客户端 SHALL NOT 把未设置归一成 0 再发送。消费方（B/C/D）在 header 缺失时按各自规格的缺省值处理（epoch/priority=0、无 deadline），但该归一不发生在客户端发射侧。

**非法值策略（F11 修复）**：`to_headers()` SHALL 逐字段校验；任何字段非 ASCII、含控制字符、超长、`prefix_group` 不符合 `^sha256:[0-9a-f]{64}$`、`prefix_epoch` 为负、`deadline_ms` 为负/非整数时，**省略该字段并记录诊断**；SHALL NOT 抛出、SHALL NOT 截断成另一个看似合法的值。`request_id` 非法时由客户端重新生成内部 id 并省略 `x-request-id`。缺省时引擎按缺省值工作（该义务由 B/C/D 规格承载）。

**兼容规则**：B/C/D 不得另起 `x-nanoserve-*` 主契约；引擎可兼容别名，但文档/测试以 `x-asterwynd-*` 为准。A 不交付 `from_headers()` 的 Python 实现；B/C/D 在 nanoserve 仓库按本表实现解析。

### D5.2 `RequestMetadata` 接口、生产者 seam 与 root session（F4 修复）

客户端接口字段（B/C/D 的解析实现必须逐字段对应）：

| 字段 | 类型 | 默认 | 生产者 | 序列化 |
|---|---|---|---|---|
| `request_id` | string | 必填/内部生成 | A（loop） | `x-request-id` |
| `session_id` | string/null | null | A（root session） | `x-asterwynd-session-id` |
| `prefix_group` | string/null | null | A（StablePrefixPlan） | `x-asterwynd-prefix-group` |
| `prefix_epoch` | int/null | null | B（MetadataOverrides） | `x-asterwynd-prefix-epoch`；null 省略，显式 0 发送 |
| `workflow_id` | string/null | null | A（subagent ContextVar） | `x-asterwynd-workflow-id` |
| `node_id` | string/null | null | A（subagent ContextVar） | `x-asterwynd-node-id` |
| `priority` | int/null | null | C（MetadataOverrides） | `x-asterwynd-priority`；null 省略，显式 0 发送 |
| `deadline_ms` | int/null | null | C（MetadataOverrides） | `x-asterwynd-deadline-ms`；null 省略，显式 0 发送 |

**MetadataOverrides 的 owner 与生命周期（F4 验证修复）**：`MetadataOverrides` 是 **run/orchestration scope 的 ContextVar**，由设置它的那一方拥有：

- **B/C 或缺省安装点负责 set/reset**：在 run/编排开始前 set 一次，在 run/编排结束的 `finally` reset 一次；B 的 context builder 按请求更新 epoch 时也是**写同一个 run-scoped 值**，不是每请求 set/reset。
- **`_call_llm` 只读快照并合并，SHALL NOT reset**。它每次请求读取当前 overrides 值，合并成 `RequestMetadata`；请求结束只 reset **per-request 的 trace handle / metadata handle**，不得清掉 overrides，否则同一次 run 的第二个、第三个请求会丢失 B/C 值。
- 未设置（`None`）时 metadata 字段为 `null`（省略 header），而不是 0；显式 0 是合法值。消费方缺省归零由 B/C/D 规格承载。
- 并发 subagent 继承同一个 run-scoped ContextVar（`copy_context()` / `create_task(context=...)`）；若子 agent 需要不同值，应在自己的 task context 内 set/reset，不得改父上下文。

**验证测试（必须）**：① 同一 run 连续 3 次 LLM 请求，B/C 只 set 一次 overrides → 3 个请求都携带相同 epoch/priority/deadline（第二次不再丢失）；② 子 agent 继承父 run 的 overrides 与 root session；③ 两个并发 subagent 在各自 task 内 set 不同值 → 不串味。

**稳定 root session id**：A SHALL 提供 `current_root_session_id()` ContextVar，owner 是**根 run**：根 `AgentLoop.run` 用调用方传入的 `session_id` set 一次，并在 run 结束的 `finally` reset 一次；若 ContextVar 已被父 run 设置，子 agent 的 `AgentLoop.run` SHALL NOT 覆盖它（只继承）。子 agent SHALL NOT 用 process-local `subagent_id` 当 `x-asterwynd-session-id`，也 SHALL NOT 在每次 `_call_llm` 后 reset 它。benchmark 路径 root session 为 null 时省略 header，trace `session_id=null`；子 agent 身份只用 trace 的 `run_id` 关联，不新增 header。

**传播要求**：metadata 必须 per-request **构造**（从 run-scoped overrides/root session 快照合并），通过 ContextVar 传给 provider 的**当次** HTTP 调用；`_call_llm` 的 `finally` 只 reset 本次请求的 trace/metadata handle，SHALL NOT reset `MetadataOverrides` 或 `current_root_session_id()`。禁止把 metadata 存在 LLM 对象字段或全局变量上。并发子 agent 共享同一个 LLM 实例时，各自的 ContextVar 必须互不串味（测试必须覆盖）。

**为什么 headers 而不是 body/extra_body**：NanoServe 的 `ChatRequest` 是 `extra="ignore"`，未知 body 字段会被静默吞掉；headers 不需要改请求 schema，且与网关/路由（D）和 llm-d 的亲和实践一致。`extra_body` 会把 serving 元数据混进 prompt API，B/C/D 还要改 Pydantic 模型。

### D5.3 `StablePrefixPlan` 与 `prefix_group`（F1 blocker 修复）

**不再使用 `CachePlan`。** `CachePlan` 是 Anthropic 断点位置：selector 开启时 `stable_system_block_count=0`（`agent/loop.py:1409-1414`），`OpenAILLM` 根本不计算它；`stable_tool_count==0` 无法区分「selector 关闭」与「selector 开启但没有 stable tool」。因此 hash 输入改为一个 **provider-neutral、基于实际 outbound payload** 的显式对象。

**计算时机**：`AgentLoop._call_llm` 在调用**任何** provider 之前计算（不检查 `supports_cache_control`），输入是本次即将发送的 `messages` 与 `tools`（`_messages_with_run_context` / `_select_tool_schemas` 之后、provider 转换之前）。Anthropic 与 OpenAI 路径使用同一函数、同一结果。

**`StablePrefixPlan` 字段**：

- `model`：模型名。
- `system_blocks`：按 outbound 顺序的 stable system 内容列表。只取**leading system 段**（从 messages 开头到第一个非 system 消息之前）：
  - string content → `{"kind":"text","text":<原字符串>}`；
  - list content → 每个 `TextBlock.cache=True` 的块 → `{"kind":"text","text":<文本>}`；非 text 块 → `{"kind":"block","type":<type>,"digest":"sha256:<canonical block JSON>"}`，避免不同图片/附件碰撞。
  - 非 cacheable 的 structured block 不纳入（它们是每轮变化的注入层）；leading plain-string system message 纳入（它实际处于 outbound 前缀）。
- `tools`：稳定 tools 列表。若工具 selector 存在（`tool_registry._selector is not None`）→ `selector_enabled=true`，只取 outbound 顺序中 `function.name ∈ selector._stable` 的连续前缀（可能为空）；若 selector 不存在 → `selector_enabled=false`，取全部 outbound tools。**显式记录 `selector_enabled`，消除 `stable_tool_count==0` 的歧义。**
- `selector_enabled`：bool。

**canonical JSON**（必须逐字钉死，保证跨进程/跨 provider 稳定）：

```json
{"model":"...","selector_enabled":false,"system_blocks":[{"kind":"text","text":"..."}],"tools":[{"description":"...","name":"...","parameters":{...}}]}
```

- UTF-8，`sort_keys=true`，separators 为 `(",", ":")`（无空格），不转义非 ASCII（`ensure_ascii=false`）。
- tool 条目只含 `name` / `description`（缺失用 `""`）/ `parameters`（outbound 的 JSON schema 原样，内部键排序）。
- `prefix_group = "sha256:" + sha256(canonical_json_bytes).hexdigest()`。
- 无 stable system block 且无稳定 tools → `prefix_group=null`，省略 header。
- **不依赖 tokenizer**：这是 text-level canonical JSON hash；B 不得另用 tokenizer 重算一套 key（对 B/C/D 文档写明）。
- trace 只保留 `prefix_group` 一个字段（即稳定前缀 hash）；**不设** `stable_prefix_hash` 副本（minor 修复）。

**Conformance 测试**（必须）：selector ON 且 cacheable system block 变化 → hash 变化；selector ON 且稳定 tool 数为 0 → tools 为空但 `selector_enabled=true`；leading plain-string system message 纳入；OpenAILLM 路径真实产生 `x-asterwynd-prefix-group`；相同 outbound payload 在 Anthropic/OpenAI 路径得到相同 hash；非 text system block 的 digest 稳定；无 tokenizer 参与。

## D6: 配置门控

新增 `serving` 配置段（`AsterwyndConfig` 下的 dataclass，YAML 顶层）：

```yaml
serving:
  trace_enabled: false          # 默认关闭：不安装 sink，不写 JSONL
  trace_max_bytes: 10000000     # 每个 task 的 serving_trace.jsonl 上限；正整数
  emit_metadata_headers: false  # 默认关闭：请求逐字节不变
```

- 两个开关**独立**：可以只开 trace 不发送 metadata（本地 fake 测量），也可以只发送 metadata 不落 trace（B/C/D 联调）。
- 关闭 `emit_metadata_headers` 时，`OpenAILLM` 不读取 metadata，也不改变请求 header；关闭 `trace_enabled` 时，不安装 sink，provider 只做一次 contextvar 读取（得到 no-op）后走原路径。
- 配置校验：两个 bool 严格解析（拒绝字符串歧义）；`trace_max_bytes` 必须 ≥1024 的正整数；未知 `serving.*` 键报 `ConfigError`；不新增环境变量覆盖（A 范围）。
- `agent/main.py` 的 `build_llm` SHALL 把 `serving.emit_metadata_headers` 透传给 `OpenAILLM`（构造参数），并保持默认关闭时构造参数与基线一致。
- trace 路径：benchmark 路径 `<run_dir>/tasks/<task_id>/serving_trace.jsonl`；交互式 CLI/Web 的 sink 接线 deferred，文档如实说明。
- **usage 解析不新增开关**：A 不改变 `Usage`（F10），cached tokens 只进 trace。

## D7: replay workload `serving-workload/1`（chat-only）

```json
{
  "schema_version": "serving-workload/1",
  "name": "tiny-agentic-smoke",
  "seed": 0,
  "generated_from_trace": false,
  "source_trace_schema": null,
  "metadata": {"tool_call_count": 0},
  "defaults": {"model": "tiny", "stream": true, "temperature": 0.0, "max_tokens": 64, "max_in_flight": 8, "include_usage": true},
  "slo": {"ttft_ms": 500, "tpot_ms": 50, "e2el_ms": 5000},
  "requests": [
    {
      "id": "r1", "session_id": "s1", "prefix_group": "sha256:…", "prefix_epoch": 0,
      "workflow_id": "w1", "node_id": "n1", "priority": 0, "deadline_ms": null,
      "arrival_ms": 0,
      "messages": [{"role": "system", "content": "…"}, {"role": "user", "content": "…"}],
      "max_tokens": 32, "seed": 0, "length_truncated": false, "metadata": {}
    }
  ]
}
```

**字段规则**：

- 顶层必填 `schema_version` / `name` / `seed` / `defaults` / `requests`；`requests` 至少 1 条（minor 修复）。`slo` 可选，三键均为毫秒正整数，缺省表示该维度不约束。**已知扩展字段** `generated_from_trace`（bool）、`source_trace_schema`（string|null）、`metadata`（object）被 loader 白名单接受；其余未知字段拒绝。
- `defaults`：`model` / `stream` / `temperature` / `max_tokens` / `max_in_flight` / `include_usage`；`max_in_flight` 1..16；`stream` 缺省 true，**A 的 loader 拒绝 `stream=false`**（非流式 replay deferred，避免无指标静默）；`include_usage` 缺省 true。
- 每个 request 必填 `id`（全局唯一）、`arrival_ms`（≥0）、`messages`（非空）；其余可选并覆盖 defaults；`length_truncated`（bool）与 `metadata`（object）是已知扩展字段。`arrival_ms` 是相对 run 起点的绝对 offset，loader 按 `(arrival_ms, id)` 稳定排序。
- **metadata 字段校验（F11）**：`id` / `session_id` / `workflow_id` / `node_id` 必须是非空/可空的可打印 ASCII（无控制字符），长度 ≤128；`prefix_group` 必须匹配 `^sha256:[0-9a-f]{64}$`；`prefix_epoch` 为 null 或非负 int；`priority` 为 null 或 32 位 int；`deadline_ms` 为 null 或非负 int；`arrival_ms` 为非负 int；`id` 全局唯一。null 表示未设置（不发送 header），显式 0 是有效值。违反则 loader 显式拒绝，错误带字段名。
- **chat-only 强制**：`messages[].role ∈ {system,user,assistant}`；`content` 必须是字符串。显式拒绝 `role="tool"`、非字符串 content、以及任何 `tools` / `tool_calls` / `tool_choice` 字段（顶层、defaults、request、message 任一层级）。拒绝信息必须指出字段与原因（NanoServe 不支持工具调用），**不得静默忽略或降级**。
- 资源上限（loader 硬校验，超限 fail 不截断）：请求数 ≤32（CLI 可放宽到 64，需显式 `--allow-large-workload`）；单请求 messages 总 UTF-8 字节 ≤8192；`max_tokens` ≤64；`max_in_flight` ≤16；workload 文件 ≤1MB。
- `session_id` 仅用于分组/pacing 语义与 header；A 不把响应回填下一轮（open-loop），文档必须写明「不是因果回放」。
- `prefix_group` / `prefix_epoch` / `priority` / `deadline_ms` 由 workload 生成方提供；driver 不自行计算（无 tokenizer 假设），只原样透传为 header；null 表示未设置、省略 header，显式 0 发送。
- **NanoServe byte tokenizer 提醒**：`--tiny` 的 tokenizer 近似 1 byte = 1 token，默认 `max_model_len=2048`；workload 的 prompt bytes + `max_tokens` 不得超过端点 `max_model_len`。文档给出 `--max-model-len` 要求；冒烟 workload 必须足够小。

**trace→shape 导出（F5 验证修复：分片）**：`--from-trace <serving_trace.jsonl>` 生成**一个或多个** `serving-workload/1` 分片，解决 loader 的 ≤32/≤64 请求上限与真实 trace（~200 次调用）不可 roundtrip 的矛盾。不提高 loader 上限；用分片并给出可执行协议：

- 按 `started_at_ms` 升序把记录切成连续分片，默认每片 ≤32 条（`--allow-large-workload` 时 ≤64 条），文件名为 `<name>.part-001.json`、`<name>.part-002.json`…；
- 每片都是合法 `serving-workload/1`：`arrival_ms` 重基到**该片首个请求**（`arrival_ms = started_at_ms − 片首 started_at_ms`），使每片从 0 开始、不在开头空等；`metadata.part_start_offset_ms` 记录片首相对整条 trace 首请求的偏移；
- `session_id` / `workflow_id` / `node_id` / `prefix_group` / `prefix_epoch` / `priority` 原样复制；`prefix_epoch` / `priority` 未设置（trace 为 null）时保持 null，不归一成 0；
- 长度用 `prompt_tokens` / `output_tokens` 映射为确定性 filler messages 与 `max_tokens`；**默认 clamp**：prompt bytes ≤1024、`max_tokens` ≤64；被 clamp 的 request 标 `length_truncated=true`，原始长度写 `metadata.original_prompt_tokens` / `metadata.original_output_tokens`；显式 `--allow-large-workload` 才放宽到 loader 上限（8192 bytes / 64 max_tokens）；
- 工具计数只写入 workload 的 `metadata` 旁注，不生成 tools/tool_calls；
- 每片显式标 `generated_from_trace: true`、`source_trace_schema: "serving-trace/1"`，并在 `metadata` 标 `part_index` / `part_count` / `original_request_count` / `part_start_offset_ms`；
- 另写 `<name>.manifest.json`（不是 workload，loader 不加载）：列出分片文件、各片请求数、总请求数、源 trace 文件与 schema；调用方可按 manifest 逐片运行并自行聚合报告；
- 输出必须能被本 change 的 loader 接受（roundtrip 测试：~200 条合成 trace → 全部分片 load → 总数 200；每片 ≤ cap）；文档写明「shape replay，不是 exact replay」，且跨片报告聚合不在 driver 内自动完成（各片是独立 run，arrival 时间已重基）。

## D8: replay driver（open-loop，arrival-based 记录）

**调度**：driver 在 run 起点取 monotonic `t0`；每个请求的目标到达时刻 = `t0 + arrival_ms`。用 asyncio 定时/`sleep_until` 发送；请求完成后不阻塞后续到达（open-loop）。`max_in_flight` 是**安全阀**：达到上限时请求等待，记录 `queue_delay_ms`；该等待不得反向延迟后续请求的 scheduled 时刻。

**端点生命周期（F3/F12 修复）**：

- `--endpoint URL`：请求与健康检查的目标；始终可用。
- `--endpoint-command CMD`：可选生命周期。命令可含 `{port}` 占位符；driver 为每个 repeat 分配一个空闲端口、替换占位符，并令端点 URL 为 `http://127.0.0.1:<port>`；**含 `{port}` 时不得同时给 `--endpoint`**（URL 来源二选一，避免歧义）。若命令不含 `{port}`，则必须同时给 `--endpoint`。driver 以新进程组启动命令，轮询 `/health` 或 `/ready`（最多 30s），结束后终止整个进程组并等待端口释放。
- `--endpoint` + `repeats>1` + 无 `--endpoint-command` + 无 `--allow-nonfresh`：**在 repeat 1 启动前 CLI 直接拒绝**，错误提示改用 `--endpoint-command` 或显式 `--allow-nonfresh`。
- `--allow-nonfresh`：允许同一外部端点连跑多个 repeat；`cache_state="warm"`、`protocol_status="exploratory_warm_cache"`；报告列出所有 run，但 **`median_run=null`、不产出正式 goodput/SLO 结论**，并显著披露。
- freshness 检查：GET `/stats`。
  - 200 且 `requests_started==0` → `fresh`；
  - 200 且 `requests_started>0` → 无 `--allow-nonfresh` 则拒绝，否则 `warm`；
  - 401/403/5xx → **fail**（鉴权/服务错误不得降级为 unverified）；
  - 404/连接失败且端点无 `/stats` → 需要显式 `--allow-unverified-freshness` 才继续，标 `freshness="unverified"`；否则 fail。fake endpoint 的测试显式传该 flag。
- 基线 6 个 repeat 的端口复用在 driver 内串行分配/释放；进程启动失败/健康超时给出明确错误，不留残留进程。

**请求**：POST `/v1/chat/completions`，`stream=true`（loader 已拒绝 false）；messages 原样发送；`max_tokens`、`temperature`、`seed` 原样发送；流式默认发送 `stream_options: {"include_usage": true}`（F6；workload 的 `include_usage=false` 可覆盖）；metadata 按 D5 通过 `RequestMetadata.to_headers()` 构造（driver 不绕过校验）。**重试默认 0**；`--retries` 显式开启并单独报告。

**测量**：用 `time.perf_counter()`；请求起点在 `client.send` 前；解析 `data:` 行直到 `[DONE]`/EOF；语义 delta 与 D3 完全一致。顶层 `error` 帧（HTTP 200）立即记 `status="error"`、`error_type`/`http_status`，不进入 ok 分母（F7）。每请求 raw 记录 SHALL 含：`id`、`scheduled_at_ms`、`sent_at_ms`、`queue_delay_ms`、`ttft_from_send_ms`、**`ttft_from_scheduled_ms`**、`itl_ms[]`（原始间隔，有界：最多 4096 个，超出置 `itl_truncated=true`）、`itl` 摘要、`tpot_ms`、`total_ms`、`e2e_from_scheduled_ms`、`chunk_count`、`semantic_delta_count`、usage tokens、`status`（ok/error/timeout）、`http_status`、`error`。超时（默认 120s）记 `status="timeout"` 并继续其余请求。

**输出**：`<runs-dir>/<run-id>/repeat-<n>/requests.jsonl`、`summary.json`；run 级 `report.json` + `report.md`。raw run 全保留，不覆盖。

## D9: 指标、SLO 与 goodput

每次 run 聚合：

| 指标 | 定义 |
|---|---|
| `n_scheduled` / `n_sent` / `n_ok` / `n_error` / `n_timeout` | 到达/发送/成功/错误/超时计数；SLO 分母用 `n_scheduled` |
| `ttft_from_scheduled_p50/p95/p99_ms` | **headline/SLO**：arrival-based TTFT，样本为有 TTFT 的 ok 请求 |
| `ttft_from_send_p50/p95/p99_ms` | service latency，单独报告，不用于 SLO |
| `itl_p50/p95/p99_ms` | **pooled**：对所有 ok 请求的原始 `itl_ms[]` 合并后计算（F8） |
| `tpot_p50/p99_ms` | D3 公式 |
| `e2e_from_scheduled_p50/p95/p99_ms` | arrival-based 总延迟 |
| `slo_attainment` | 同时满足 workload `slo` 中**所有已配置**阈值的 ok 请求 / `n_scheduled` |
| `goodput_req_s` | good 请求数 / 测量窗口秒数 |
| `throughput_req_s` | `n_ok` / 测量窗口秒数；未配置 SLO 时作为替代指标 |
| `output_tokens_per_s` | 总 output tokens / 同一窗口 |
| `total_input_tokens` / `total_output_tokens` | 所有 ok 请求的 usage 之和；缺失则 null |
| `tokens_per_completed_request` | (input+output) / ok 请求数；自托管只报 token，不报 USD |
| `cache_read_tokens` | 所有 ok 请求的 trace/usage cache 之和；全部不可用时报告 `unavailable`，不写 0 |

**SLO 规则（F9 修复）**：

- `slo` 未配置任何非空阈值 → `slo_attainment=null`、`goodput_req_s=null`；报告给 `throughput_req_s` 并披露「未配置 SLO」，SHALL NOT 显示 100% attainment。
- 任何已配置阈值（`ttft_ms` / `tpot_ms` / `e2el_ms`），若对应测量不可用（TTFT null、TPOT null、请求 error/timeout/未完成），该请求 SHALL 视为不满足，SHALL NOT 跳过比较。
- 分母 = `n_scheduled`（所有已到达请求，含 error/timeout）；`n_ok` 只作分子候选。
- goodput 窗口 = 首个 scheduled 到达时刻 → 最后一个请求完成时刻（不含端点启动/健康检查）。
- 若协议为 `exploratory_warm_cache`（`--allow-nonfresh`），不产出正式 median/goodput/SLO 结论。

**ITL pooled**：run 级分位数从 replay raw 的所有 `itl_ms[]` 计算；trace 只承诺 per-request 摘要，**不得**用 trace 的 per-request 分位数二次聚合出 run 级分位数。

**披露义务**：报告必须包含 n、全部 raw run、p99 小样本警示（n<100）、CPU-only、模型/seed/temperature、workload 文件 sha256、endpoint 类型与 freshness/cache 状态（fresh/warm/unverified）、protocol status、是否 priming、是否启用 metadata header、usage 可用性、trace 可用率。prefix cache 命中：客户端 trace 的 `cache_read_tokens`（provider 可读时）与 `/stats` 的 `prefix_cache_hit_tokens` 差值（诊断）分开标注。

## D10: baseline 与重复协议

**重复**：`--repeats 3`（默认 3，最小 1，最大 3 用于正式基准；>3 需显式）。每个 repeat：

1. 若给 `--endpoint-command`：分配端口/替换 `{port}`、启动新进程组、等待健康；
2. 否则连接外部 `--endpoint` 并做 freshness 检查（`--allow-nonfresh` 时标 warm）；
3. 固定 workload、模型、采样 seed、温度 0；
4. 跑完整 workload，落 raw；
5. 终止端点进程组（若由 driver 启动）并等端口释放。

**中位选择**：报告同时列出 3 个 run 的全部指标；「median run」按 `ttft_from_scheduled_p50_ms` 升序取第 2 个；若为 null（如无 TTFT 的非流式/异常 run），fallback 到 `e2e_from_scheduled_p50_ms`，再 tie-break run id。任何 repeat 失败/freshness 不通过 → 整个 run 失败，不用 2 次凑中位。`exploratory_warm_cache` 不选 median。

**baseline**：`--baseline serial` 在同一命令里跑两臂：

- `scheduled`：workload 的 `max_in_flight`（通常 8）；
- `serial`：`max_in_flight=1`（每臂仍 3 个 fresh repeats）；
- 两臂同 endpoint 类型、同 workload、同模型 seed；
- **SLO 对比使用 arrival-based TTFT**；serial 臂的 `queue_delay_ms` 会计入 `ttft_from_scheduled_ms`，因此不会虚高 SLO；同时单独报告两臂的 service TTFT，避免读者混淆排队与服务时间。
- 报告声明这是**同机 CPU-only 的批次/并发机制对照**，不是引擎收益结论，不跨 CPU/GPU、不跨 provider。

**测量正确性校验**：fake endpoint 注入已知延迟（首 delta ≥100ms、后续间隔 ≥50ms），driver 测得的 `ttft_from_send_ms` 与 ITL 必须在容差内（±25ms 或 ±10%，取宽者）；超差 fail。该校验是单测/CI 的一部分，不需要真实网络。

## D11: 失败模式与处置

| 失败模式 | 处置 |
|---|---|
| trace sink 写失败/磁盘满 | 吞异常、计数、旁路 `.errors` 标记；不打断 agent；报告披露 |
| trace 超 `trace_max_bytes`（每 task 文件） | 停止写 + `.truncated` 标记；run 级报告 `serving_trace_truncated=true` + 超限 task 列表 |
| observer 异常 | 全吞并计数；provider 行为不变 |
| `CancelledError` | `_call_llm` `finally` 补 `status="cancelled"`；继续抛，不吞取消 |
| 超时 | `status="timeout"`（或 `status="error"+error_type="network_timeout"` 的 loop 分类）；不混同 cancelled |
| vision 400 降级重试 | `attempts` 计 2（provider 插桩时）；未插桩时 `attempts=null` + `attempts_source="loop_fallback"` |
| 非流式 | agent trace `ttft_from_send_ms=null` + `unavailable_non_streaming`；replay loader 直接拒绝 `stream=false` |
| 无语义 delta | `ttft_from_send_ms=null` + `unavailable_no_semantic_delta`；请求仍记录 |
| Anthropic 未插桩 | `ttft_from_send_ms=null` + `unavailable_provider_not_instrumented`；`attempts=null` |
| SSE 顶层 `error` 帧（HTTP 200） | driver/trace 记 `status="error"`、`error_type`，不进入 ok 分母；不伪造 TTFT |
| SSE 坏行 / 非 data 行 | 跳过并计数；不影响其他请求；`[DONE]` 正常结束 |
| 端点不可达 / 健康超时 | 整个 repeat/run 失败并给明确错误；不产出中位数 |
| `/stats` 200 且非 fresh | 无 `--allow-nonfresh` 则拒绝；否则标 warm + exploratory |
| `/stats` 401/403/5xx | 直接 fail（不得降级为 unverified） |
| `/stats` 缺失且无 `--allow-unverified-freshness` | fail；fake 测试显式传 flag |
| `--endpoint` + repeats>1 无 lifecycle/nonfresh | CLI 在 repeat 1 前拒绝 |
| 请求超时 | 单请求 `status="timeout"`，其余继续；计入 SLO 分母且不满足 |
| workload 含 tools/tool_calls/tool 角色 | loader 直接拒绝并指出字段；不发送任何请求 |
| workload metadata 非法（非 ASCII/超长/坏 sha256/负值） | loader 直接拒绝；driver 只经 `to_headers()` 构造 header |
| workload 超资源上限 / 空 requests | 直接 fail 并提示降级；不静默截断 |
| 到达调度抖动/queue delay | 记录 `queue_delay_ms` 与 arrival-based 指标；报告 offered vs achieved |
| `median run` 的 ttft p50 为 null | fallback `e2e_from_scheduled_p50` → run id |
| n<100 的 p99 | 报告标注「p99 仅参考」，同时给 raw |
| 自托管模型 USD | 不输出 USD；只报 token/tokens-s |

## D12: 测试策略

1. **StablePrefixPlan/prefix_group（F1）**：selector ON 且 cacheable system block 变化 → hash 变化；selector ON 且稳定 tool 数为 0 → tools 为空、`selector_enabled=true`；leading plain-string system message 纳入；非 text block digest；no tokenizer；Anthropic/OpenAI 同 payload 同 hash；OpenAI 路径真实发射 header。
2. **metadata/producer seam（F4/F11）**：`MetadataOverrides` 由 run/orchestration scope set 一次、reset 一次，`_call_llm` 只快照合并且**不 reset**；同一 run 连续 3 次 LLM 请求都携带同一 epoch/priority/deadline（第二次不丢失）；子 agent 继承父 run 的 overrides 与 root session；两个并发 subagent 在各自 task 内设置不同值 → header 不串味；子 agent 不使用 `subagent_id` 当 session；未设置时字段为 null/省略 header，显式 0 时发送 header；非法/超长/非 ASCII 字段被省略且记录诊断；`request_id` 非法时内部重生成。
3. **纯解析器单测**：注入 `(timestamp, chunk)` 序列，断言 role/空/finish/usage 跳过、content/reasoning/tool_calls 首 token、ITL/TPOT 公式、非流式 null、ttft_source 枚举、SSE `error` 帧。
4. **loop/trace 生命周期**：begin/finalize、取消、超时（status=timeout）、provider 异常、observer 异常吞掉、sink 缺失 no-op、溢出标记与 run 级聚合、trace 不含正文；`Usage` 在 trace 开启前后逐字段不变（F10）。
5. **provider 回归**：现有 `tests/agent/openai_llm` 的事件序列断言保持绿；未新增 `LLMStreamEvent` 类型/字段；trace/metadata 关闭时请求 body/headers 与基线逐字节一致（fake transport 捕获）。
6. **runner/子 agent 接线**：benchmark task output 下生成 `serving_trace.jsonl`；父 loop 有 sink、子 loop 无构造参数仍写入；root session/workflow/node 正确；session 可为 null；`build_llm` 的 emit 开关透传。
7. **workload loader 与分片导出（F5/F11）**：合法 chat-only 接受（含已知扩展字段）；tools/tool_calls/tool_choice/role=tool/非字符串 content/`stream=false` 逐项拒绝；metadata 字段类型/ASCII/长度/sha256/负值逐项拒绝；空 requests 拒绝；超上限 fail；未知字段拒绝；arrival 稳定排序；**~200 条合成 trace 的分片导出 roundtrip**：每片 ≤32（或 ≤64 with allow-large）、全部分片可 load、总数 200、`part_index`/`part_count`/`part_start_offset_ms`/manifest 正确；单请求 clamp/`length_truncated` 断言。
8. **replay 调度与到达口径（F2/F3/F12）**：绝对 arrival offset 容差；`queue_delay_ms` 记录；open-loop 不因完成阻塞；serial 臂大 queue delay → arrival-based SLO 失败；`--endpoint` + repeats>1 在启动前 fail；`{port}` 替换、进程组终止、健康超时；`/stats` 200/401/404 分支；`--allow-nonfresh` 产 exploratory 且 median=null。
9. **fake endpoint 集成（F6/F7）**：`stream_options.include_usage` 默认发送、usage-only chunk 在 `[DONE]` 前解析；HTTP 200 + error frame + `[DONE]` 记 error；500、坏 SSE、超时逐项覆盖；注入延迟测量正确性。
10. **指标/报告（F8/F9）**：pooled ITL 分位数（两组不同长度样本，断言等于直接 pooled 计算）；无 SLO 时 attainment/goodput=null 且给 throughput；配置阈值但测量不可用 → 不满足；error/timeout 在分母；median fallback；p99 小样本警示；JSON 可复现、Markdown 渲染。
11. **CLI**：`benchmark-serving` 参数校验（repeats 1..3、baseline、endpoint/endpoint-command/{port} 组合、allow-nonfresh/allow-unverified-freshness、allow-large-workload、`--from-trace`）。
12. **真实冒烟（不进单测 CI）**：NanoServe `--tiny` 4 请求 × 8 token × 1 repeat；结果落盘并在 PR 中披露 n 很小。

## D13: 备选方案与否决理由

| 备选 | 否决理由 |
|---|---|
| 从 `CachePlan` 反推 prefix hash | CachePlan 是 Anthropic 断点位置；selector ON 时 `stable_system_block_count=0`，OpenAI 路径根本不计算；会碰撞/缺失（F1） |
| 用 tokenizer 算 prefix key | B/C/D 与客户端可能用不同 tokenizer/版本；跨进程不稳定；用 text canonical JSON hash |
| 扩展 `trace.json` 加 `llm_request` step | 内存全量、结束写；请求级记录线性膨胀；与 report/compare 读取路径耦合（D1） |
| 只用 Hook 插桩 | Hook 无首 token/attempts/流事件；tool-call-only 回合测不到 TTFT（D2） |
| 只用 AgentLoop 插桩 | 看不到 role/空/finish/usage chunk 的区分与 tool_calls delta 时间（D2） |
| 首 SSE chunk / 首字节算 TTFT | NanoServe 固定先发 role-only chunk，会把 TTFT 测成 5ms；语义口径才可跨 provider 比较（D3） |
| send-based SLO | 安全阀/serial 臂的排队被隐藏，SLO 虚高；必须 arrival-based（F2） |
| 闭环节流（完成一个再发一个） | coordinated omission，过载时掩盖排队；open-loop 才能暴露 SLO 悬崖（D8） |
| 外部端点直接 repeats=3 不加约束 | 第二次 repeat 被 warm cache 污染且 `/stats` 拒绝；必须 endpoint-command 或显式 warm 协议（F3） |
| exact payload replay | 现有/新 trace 都不存正文；需单独 opt-in capture，A 明确 deferred（D7） |
| 直接复用 vLLM bench / GenAI-Perf | 外部工具不带 asterwynd 的 session/workflow/node/prefix metadata，也无法复用 agent trace；新增依赖/网络不适合本机约束。设计借鉴其指标定义，但 driver 自建（RIR） |
| 用 body/extra_body 传 metadata | NanoServe `extra="ignore"` 静默吞；需改请求 schema；headers 与网关/路由实践一致（D5） |
| 与 hosted provider 的公开数字对比 | 硬件/模型/协议不可比；baseline 固定为同 endpoint serial vs scheduled（D10） |
| 把 cached tokens 写进 `Usage` | 会改变 cost ledger/workflow budget/benchmark 既有数字；A 只写 trace，账本修正另立 change（F10） |
| 自托管报 USD | 价格表未知，会伪造无意义成本；只报 token（D9） |

## D14: 必须交付 vs 延后

**必须交付（A 的验收）**

- `x-asterwynd-*` header 契约 + `RequestMetadata` + **`MetadataOverrides` producer seam** + stable root session id + `StablePrefixPlan`/`prefix_group`（provider-neutral，含 conformance tests）+ 配置门控下逐请求发送。
- `serving-trace/1` schema + sink + AgentLoop/OpenAI 双层插桩 + benchmark runner 接线 + run 级 truncation 聚合；默认关闭、异常隔离、取消/超时 finalize、SSE error 帧识别。
- `serving-workload/1` chat-only loader（工具/`stream=false`/非法 metadata 显式拒绝，已知扩展字段白名单）+ trace→shape 导出（**按 ≤32/≤64 分片 + manifest + arrival 重基**，~200 条 roundtrip）。
- open-loop replay driver（绝对到达、queue delay、arrival-based 指标、endpoint-command/`{port}`、freshness 分支、`--allow-nonfresh`）+ 客户端 service/arrival 双口径测量 + pooled ITL。
- 指标/SLO/goodput（无 SLO 时 null + throughput、不可用测量视为不满足、error/timeout 入分母）+ JSON/Markdown 报告 + 3 次 fresh repeat 中位 + serial baseline。
- fake endpoint 测量正确性校验、单测/集成测试、NanoServe `--tiny` 冒烟、文档与 benchmark smoke。
- `agent/main.py build_llm` 的 emit 透传、`benchmark-serving --from-trace` CLI、`benchmarks/models.py`/`report.py` 的 truncation 字段。

**延后（明确记录，不在本 change 验收）**

- exact payload capture/replay。
- Anthropic wire 级 TTFT/ITL（只记 null + source）。
- 交互式 CLI/Web 的 trace sink。
- llama.cpp、SmolLM 多轮、HTML 报告、USD 成本、跨 provider 对比。
- 引擎侧 header 解析、prefix epoch 的 compaction 递增、session-aware pin/驱逐、priority/deadline 调度、多副本路由（B/C/D）。
- 把 cached tokens 接入 `Usage`/cost ledger（独立计费修正 change，需成本测试与影响分析）。
- 非流式 replay（loader 暂拒绝 `stream=false`）。
- trace 轮转之外的长期存储/压缩。

## D15: 跨 change 契约与回滚

- **A 交付客户端 wire 契约**：header 名称/值/缺省语义、`RequestMetadata` 字段、`MetadataOverrides` seam、root session id、`StablePrefixPlan` 算法。**A 不交付** `from_headers()` 的 Python 实现；B/C/D 在 nanoserve 仓库按 wire 表实现解析、缺省与 compaction epoch 递增。
- **B/C/D 的前置**：A 合入前，B/C/D 若需联调 metadata，必须 rebase 到 `agentic-serving-bench/2026-12-03`，PR base 指向 A 分支（stacked）；A 合入后回落到 master。B/C/D 不得修改 A 的 header 名/字段语义；如需扩展，先改 A 的 spec。
- **引擎侧**：B/C/D 的 spec delta 承载「引擎忽略未知 header / 缺失按缺省工作 / compaction 递增 epoch」等义务；A 的 `agentic-serving` spec 只描述客户端发射契约，不声称引擎行为已成立（对抗审阅 F13）。
- **回滚**：两个配置默认关闭；关闭 `emit_metadata_headers` 时 OpenAI 请求 header 逐字节不变；关闭 `trace_enabled` 时不装 sink；`Usage`/cost 路径不受影响；移除新模块不影响现有 benchmark/agent 路径。replay driver 是独立 CLI，不影响现有 `asterwynd benchmark`。

## Pre-Implementation Review

- grill 已产出 7 条 Confirmed Decisions + Q1–Q7，全部由用户预授权按推荐答案收敛（`reviews/grill-design.md` 的 `## User Confirmation`）。
- 本版 design 已按 `reviews/grill-adversarial.md` 的 F1–F13 与 minor 登记逐条修复；修复后必须重新运行独立对抗审阅，出口 PASS 才能进入实现。
- 本 design 无 Open Question；剩余风险见 D11 与 proposal 的 Impact Analysis。
