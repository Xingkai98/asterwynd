## MODIFIED Requirements

### Requirement: LLM 错误可观测化

可观测性系统 SHALL 在 LLM 调用失败时记录结构化 `llm_error` 事件（含 error_type），不改变 run 失败语义。

当失败是 provider 返回的 HTTP 错误（`httpx.HTTPStatusError`）且响应体可读时，`llm_error` 事件 SHALL 同时记录有界 `detail`（响应体文本，超出长度截断并标记）。`detail` SHALL 是附加字段：既有 `error_type`、`message` 与异常向上传播语义 SHALL 保持不变；非 HTTP 错误或无响应体时 SHALL NOT 新增 `detail`。

当失败发生在流式响应体内（HTTP 状态为 200，但 SSE `data:` 行包含非空 `error` 对象且没有可用的 `choices`）时，系统 SHALL 将其视为 LLM 调用失败：抛出 `LLMStreamError`（`agent/llm.py`，携带 provider 返回的 message 与 code，若存在），SHALL NOT 以空回复成功结束；`llm_error` SHALL 记录该失败。`_stream_events` SHALL 显式上报 `[DONE]` 哨兵，正常的 delta、usage chunk 与 `[DONE]` 语义 SHALL 保持不变。

当流在 `[DONE]` 之前 EOF 且没有收到 `finish_reason` 时，系统 SHALL 将其视为截断失败：抛出 `LLMStreamError("stream ended before [DONE]")`，SHALL NOT 用已收到的半截 delta 构造成功完成；`llm_error` SHALL 记录该失败。若已收到 `finish_reason` 但缺少 `[DONE]`，数据已完整，系统 MAY 视为正常完成。上述错误 SHALL 沿既有 run 失败路径传播；`llm_error` SHALL 携带 error_type，serving trace SHALL 记录 `status=error`（in-band SSE error 时 error_type 为 `sse_error_frame` 或 provider 提供的 type）。

#### Scenario: LLM 网络错误记录

- **GIVEN** LLM 调用因连接错误失败
- **WHEN** loop 捕获该异常
- **THEN** trace SHALL 记录 error_type=`"network_timeout"` 的 llm_error 事件
- **AND** 异常 SHALL 继续向上传播（run 失败语义不变）

#### Scenario: LLM HTTP 400 记录响应体

- **GIVEN** LLM provider 返回 HTTP 400，响应体为 `{"type":"error","error":{"message":"..."}}`
- **WHEN** loop 捕获该 `httpx.HTTPStatusError`
- **THEN** trace 的 `llm_error` SHALL 记录 `detail` 为有界响应体文本
- **AND** `error_type` 与 `message` SHALL 保持既有口径
- **AND** 异常 SHALL 继续向上传播

#### Scenario: 流式 SSE 错误不再静默

- **GIVEN** LLM provider 返回 HTTP 200 `text/event-stream`
- **AND** 流中出现 `data: {"error":{"message":"request timed out","code":504}}` 且没有可用 choices
- **WHEN** 客户端消费该流
- **THEN** 系统 SHALL 抛出 `LLMStreamError`，携带 code=`504` 与 message=`"request timed out"`
- **AND** trace SHALL 记录对应的 `llm_error`
- **AND** serving trace SHALL 记录 `status=error`
- **AND** 该次调用 SHALL NOT 以空回复成功结束

#### Scenario: 无 [DONE] 的截断流判失败

- **GIVEN** LLM provider 返回 HTTP 200 `text/event-stream`
- **AND** 流在发出若干 delta 后 EOF，既没有 `[DONE]` 也没有 `finish_reason`
- **WHEN** 客户端消费该流
- **THEN** 系统 SHALL 抛出 `LLMStreamError("stream ended before [DONE]")`
- **AND** SHALL NOT 用已收到的半截 delta 构造成功完成
- **AND** trace SHALL 记录对应的 `llm_error`
- **AND** serving trace SHALL 记录 `status=error`

#### Scenario: finish_reason 后缺 [DONE] 可接受

- **GIVEN** LLM provider 返回 HTTP 200 `text/event-stream`
- **AND** 流已发出带 `finish_reason` 的 chunk，但连接在 `[DONE]` 前结束
- **WHEN** 客户端消费该流
- **THEN** 系统 MAY 视为正常完成
- **AND** 已收到的 delta 与 finish_reason SHALL 保留

#### Scenario: 正常流不回归

- **GIVEN** LLM provider 返回 HTTP 200 `text/event-stream`
- **AND** 流依次发出 role chunk、content delta、`finish_reason` chunk、usage chunk 与 `[DONE]`
- **WHEN** 客户端消费该流
- **THEN** 系统 SHALL 产出 content delta 并以 `complete` 结束
- **AND** usage SHALL 保留
- **AND** SHALL NOT 抛 `LLMStreamError`
