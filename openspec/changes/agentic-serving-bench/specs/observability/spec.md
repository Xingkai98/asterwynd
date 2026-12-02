# observability 规格 delta

## ADDED Requirements

### Requirement: 请求级 serving trace `serving-trace/1`

系统 SHALL 提供默认关闭的请求级 serving trace，schema 标识为 `serving-trace/1`。trace SHALL 写入独立 append-only JSONL（benchmark 路径为 `<run_dir>/tasks/<task_id>/serving_trace.jsonl`），SHALL NOT 扩展现有 `trace.json` 的 schema 1.1，SHALL NOT 把请求记录塞进现有 step trace。每条记录 SHALL 通过 `run_id` + `iteration` + `request_id` 与现有 trace 关联。

每条记录 SHALL 至少包含：`schema`、`request_id`、`run_id`、`session_id`（稳定 root session，允许 null）、`iteration`、`workflow_id` / `node_id`、`provider`、`model`、`stream`、`started_at_ms` / `ended_at_ms`、`total_ms`、`ttft_from_send_ms` / `ttft_source`、ITL 分位与 `semantic_delta_count`、`chunk_count`、`tpot_ms` / `tpot_source`、`prompt_tokens` / `output_tokens`、`cache_read_tokens` / `cache_source`、`prefix_group`、`prefix_epoch`、`priority`、`deadline_ms`、`tool_call_count`、`tool_args_bytes`、`attempts` / `attempts_source`、`status`、`error_type`、`finish_reason`。其中 `prefix_epoch` / `priority` / `deadline_ms` SHALL 为 nullable：null 表示该请求未设置（header 省略），显式 0 是有效值；trace SHALL NOT 把未设置归一成 0。

`ttft_from_send_ms` SHALL 是 send-based service latency（第一次 HTTP attempt 发出 → 首个语义输出 delta），SHALL NOT 被解释为到达/SLO 延迟；serving trace 不承载 workload 的 `scheduled_at_ms`，因此 SHALL NOT 作为 SLO 证据。trace SHALL NOT 包含 prompt 正文、回复正文或逐 chunk 时间戳；SHALL 只含聚合 timing 与计数。不可用字段 SHALL 记为 null 并附来源枚举，SHALL NOT 用 0 伪造。`status` SHALL 为 `ok` / `error` / `timeout` / `cancelled` 之一；`attempts` 在 provider 未插桩时 SHALL 为 null 并标 `attempts_source="loop_fallback"`。

#### Scenario: 一次流式请求产生一条记录

- **GIVEN** 开启了 serving trace 的 benchmark 运行
- **WHEN** AgentLoop 完成一次流式 LLM 请求
- **THEN** `serving_trace.jsonl` SHALL 追加一条 `schema="serving-trace/1"` 的记录
- **AND** 记录 SHALL 含 service TTFT、ITL 摘要、TPOT、总延迟、usage、身份与 tool 汇总
- **AND** SHALL NOT 含 prompt 或回复正文

#### Scenario: benchmark 的 session_id 允许 null

- **GIVEN** benchmark 路径未提供 root session id
- **WHEN** 写入请求记录
- **THEN** `session_id` SHALL 为 null
- **AND** trace SHALL 仍可通过 `run_id` 关联

#### Scenario: 默认关闭

- **GIVEN** `serving.trace_enabled` 为 false（缺省）
- **WHEN** agent 执行 LLM 请求
- **THEN** 系统 SHALL NOT 创建 `serving_trace.jsonl`
- **AND** SHALL NOT 安装 trace sink

#### Scenario: trace 不冒充 SLO 口径

- **GIVEN** 一条 `ttft_from_send_ms=50ms` 的 trace 记录，其 workload 排队为 2s
- **WHEN** 阅读 trace
- **THEN** `ttft_from_send_ms` SHALL 仍为 service latency
- **AND** SHALL NOT 被当作 arrival-based SLO TTFT

### Requirement: 双层插桩与首语义输出时限

请求级 trace SHALL 采用双层插桩：AgentLoop 的 `_call_llm` 负责请求生命周期、身份、稳定前缀、tool 汇总与最终状态；OpenAI provider 的 SSE 解析层负责每次 HTTP attempt、首个语义输出 delta、后续语义输出 delta 时间、chunk 数与 usage。系统 SHALL NOT 仅依赖 Hook 或仅依赖 AgentLoop 完成时限采集。

首次语义输出 delta SHALL 为 `delta.content` 非空、`delta.reasoning_content` 非空、或 `delta.tool_calls` 中任一 `id`/`name`/`arguments` 非空的 chunk。role-only chunk、空 delta、仅 `finish_reason` 的 chunk、`choices` 为空且仅含 `usage` 的 chunk、`[DONE]` 与非 `data:` 行 SHALL NOT 计入首 token。tool-call-only 回合 SHALL 有 service TTFT。

ITL SHALL 取后续语义输出 delta 的相邻时间差；系统 SHALL 同时报告 `semantic_delta_count`、`chunk_count` 与 `tpot_ms`，SHALL NOT 把 SSE chunk 间隔无条件等同于逐 token 间隔。TPOT SHALL 优先按 `(最后一个语义 delta 时间 − 首个语义 delta 时间) / (output_tokens − 1)` 计算并标 `tpot_source="usage"`；usage 缺失时 MAY 用 `semantic_delta_count − 1` 并标 `tpot_source="delta_count"`。

非流式请求 SHALL 记 `ttft_from_send_ms=null` + `ttft_source="unavailable_non_streaming"`，SHALL NOT 插值。无语义 delta 时 SHALL 记 `ttft_from_send_ms=null` + `ttft_source="unavailable_no_semantic_delta"`。provider 未插桩（如 Anthropic）时 SHALL 记 `ttft_from_send_ms=null` + `ttft_source="unavailable_provider_not_instrumented"`，但 SHALL 仍记录 loop 层总延迟与 usage。

#### Scenario: role-only 首 chunk 不计 TTFT

- **GIVEN** provider 在 t=5ms 收到 `{"role":"assistant","content":""}`，在 t=140ms 收到第一个非空 content delta
- **WHEN** 记录 service TTFT
- **THEN** `ttft_from_send_ms` SHALL 约等于 140ms 减去 attempt 起点
- **AND** SHALL NOT 约等于 5ms

#### Scenario: tool-call-only 回合有 TTFT

- **GIVEN** 一个回合只产生 `delta.tool_calls`，没有 content
- **WHEN** 记录 service TTFT
- **THEN** `ttft_from_send_ms` SHALL 取首个非空 tool_calls delta 的时间
- **AND** SHALL NOT 为 null

#### Scenario: 非流式不伪造 TTFT

- **GIVEN** 一个非流式 LLM 请求
- **WHEN** 记录请求
- **THEN** `ttft_from_send_ms` SHALL 为 null
- **AND** `ttft_source` SHALL 为 `unavailable_non_streaming`

#### Scenario: provider 未插桩仍留记录

- **GIVEN** 一次 Anthropic provider 调用
- **WHEN** AgentLoop finalize 请求记录
- **THEN** 记录 SHALL 存在且含总延迟与 usage
- **AND** `ttft_source` SHALL 为 `unavailable_provider_not_instrumented`
- **AND** `attempts` SHALL 为 null 且 `attempts_source="loop_fallback"`

### Requirement: trace 不改变 provider 行为

serving trace SHALL 是旁路观测：observer 缺失时 provider SHALL 只做一次 contextvar 读取然后走原路径；observer 的任何异常 SHALL 被吞掉并计数，SHALL NOT 打断 LLM 调用或 agent 运行。系统 SHALL NOT 新增或修改 `LLMStreamEvent` 的类型/字段。trace sink 的文件写入 SHALL 只在请求 finalize 时发生，per-delta 路径 SHALL NOT 做 I/O。

请求被取消或超时时，系统 SHALL 在 `_call_llm` 的 `finally` 中补写 `status="cancelled"` 或 `status="timeout"` 并继续传播相应异常，SHALL NOT 吞掉 `CancelledError`，SHALL NOT 把 timeout 与 cancelled 混为一谈。provider 观察到 HTTP 200 的 SSE 顶层 `error` 帧时，trace SHALL 记 `status="error"`、`error_type="sse_error_frame"`，SHALL NOT 伪造 TTFT，finalize SHALL NOT 把它覆盖成 ok。

trace 超过 `trace_max_bytes`（每个 task 文件）时 SHALL 停止写入并留下显式截断标记，SHALL NOT 静默丢弃；sink 写失败 SHALL NOT 传播到 agent，并 SHALL 在运行/报告中可见。benchmark run 级结果/报告 SHALL 聚合 `serving_trace_truncated=true`（任一 task 超限即真）并列出超限 task。

#### Scenario: observer 异常不影响对话

- **GIVEN** 一个会在 delta 回调中抛异常的 trace observer
- **WHEN** LLM 流式请求执行
- **THEN** 请求 SHALL 正常完成
- **AND** 异常 SHALL 被吞掉并计数

#### Scenario: 事件序列回归不变

- **GIVEN** 未开启 trace 的既有 provider 测试
- **WHEN** 运行 `LLMStreamEvent` 序列断言
- **THEN** 事件类型与顺序 SHALL 与基线逐字一致
- **AND** SHALL NOT 出现新的事件类型或字段

#### Scenario: 取消与超时分别落记录

- **GIVEN** 一个被取消的请求与一个超时请求
- **WHEN** 异常向上传播
- **THEN** 取消请求 SHALL 记 `status="cancelled"`
- **AND** 超时请求 SHALL 记 `status="timeout"`
- **AND** 相应异常 SHALL 继续向上抛出

#### Scenario: SSE error 帧记为 error

- **GIVEN** 一个 HTTP 200 的流式响应，`data:` 中含顶层 `{"error": ...}`
- **WHEN** provider 处理该帧
- **THEN** trace SHALL 记 `status="error"`、`error_type="sse_error_frame"`
- **AND** SHALL NOT 记成 ok 或伪造 TTFT

#### Scenario: 溢出显式标记并聚合

- **GIVEN** 某个 task 的 `serving_trace.jsonl` 已达到 `trace_max_bytes`
- **WHEN** 后续请求尝试写记录
- **THEN** sink SHALL 停止写入并生成截断标记
- **AND** benchmark run 级结果/报告 SHALL 暴露 `serving_trace_truncated=true` 与超限 task 列表

### Requirement: usage 与 cache 来源标注

请求记录 SHALL 按 provider 原样记录 prompt/output tokens，并 SHALL 标注 cache 字段来源。OpenAI 兼容路径 SHALL 从 `usage.prompt_tokens_details.cached_tokens` 提取 cached tokens 写入 trace 的 `cache_read_tokens`，来源标 `provider_usage`；该提取 SHALL NOT 修改 `LLMResponse.usage`（`Usage.cache_read_input_tokens` 等四个字段 SHALL 保持基线值），因此 cost ledger、workflow budget 与 benchmark 既有 cache 数字 SHALL NOT 改变。把 cached tokens 接入 `Usage`/成本账本是一个独立的计费修正 change，明确不在本 change 内。

provider 未返回 cache 明细时 `cache_read_tokens` SHALL 为 null、`cache_source="unavailable"`，SHALL NOT 写 0。引擎 `/stats` 的 `prefix_cache_hit_tokens` 差值 MAY 作为诊断，来源 SHALL 标 `engine_stats_delta`，SHALL NOT 与客户端 SLO 口径混用。

#### Scenario: OpenAI cached tokens 只进 trace

- **GIVEN** OpenAI 兼容响应含 `usage.prompt_tokens_details.cached_tokens=128`
- **WHEN** 记录请求
- **THEN** trace 的 `cache_read_tokens` SHALL 为 128
- **AND** `cache_source` SHALL 为 `provider_usage`
- **AND** `LLMResponse.usage.cache_read_input_tokens` SHALL 保持基线值

#### Scenario: 无 cache 明细不写假 0

- **GIVEN** NanoServe 响应不含 cached token 明细
- **WHEN** 记录请求
- **THEN** `cache_read_tokens` SHALL 为 null
- **AND** `cache_source` SHALL 为 `unavailable`
