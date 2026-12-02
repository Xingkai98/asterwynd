## ADDED Requirements

### Requirement: OpenAI 兼容路由客户端配置与元数据透传

系统 SHALL 复用 `agentic-serving-bench`（A）已落地的客户端发射契约，SHALL NOT 新增第二套
header 生产者或配置别名。配置门控 SHALL 为 YAML `serving.emit_metadata_headers`（默认
`false`；严格布尔解析，未知 `serving` 键 SHALL fail fast）。D SHALL NOT 新增
`serving.metadata_headers` 别名或 `ASTERWYND_SERVING_METADATA_HEADERS` 环境变量。

开启后，A 的 `RequestMetadata.to_headers()`（`agent/request_trace.py`）SHALL 在每次
OpenAI-compatible HTTP 请求中发射非空 canonical headers：`x-asterwynd-session-id`
（root run 的 `session_id`，若存在）、`x-asterwynd-prefix-group`（由 A 的
`StablePrefixPlan` 计算）与 `x-request-id`（每次逻辑请求生成；调用方提供合法值时沿用、
SHALL NOT 覆盖）。关闭时 SHALL NOT 发送新增的 `x-asterwynd-*` 或 `x-request-id`，请求字节
SHALL 与开启前一致；开启/关闭 SHALL NOT 影响 Anthropic 等其他 provider 的请求。

metadata SHALL 按请求通过 ContextVar 传递，SHALL NOT 存储为共享 LLM 对象的可变字段；
并发发起的多个 run SHALL NOT 交叉污染彼此的 session id 或 prefix-group。

`OPENAI_BASE_URL` SHALL 继续决定 OpenAI-compatible 端点地址，可直接指向 gateway/router；
客户端请求路径 SHALL 为 `{OPENAI_BASE_URL}/chat/completions`。D SHALL NOT 新增 router 专用
客户端配置键。

`x-asterwynd-prefix-group` SHALL 由 A 的 provider-neutral `StablePrefixPlan` 计算，格式
`sha256:<64 hex>`。输入、canonical JSON、selector、leading system blocks 与“无稳定前缀时
省略 header”的语义 SHALL 以 A 的 `agentic-serving` spec「StablePrefixPlan 与 prefix_group」
要求为准；D SHALL NOT 维护独立的 16-hex prefix-group 向量或第二套 prefix 计算。

#### Scenario: 开启后发送 canonical headers

- **GIVEN** `serving.emit_metadata_headers = true`
- **AND** 一个 root run 的 `session_id` 为 `sess-1`，稳定前缀由 model、system blocks 与 tools 决定
- **WHEN** AgentLoop 发起一次 OpenAI-compatible 请求
- **THEN** 请求 SHALL 携带 `x-asterwynd-session-id: sess-1`、`x-asterwynd-prefix-group`
  （形如 `sha256:<64 hex>`）与 `x-request-id`
- **AND** SHALL NOT 携带非 canonical 的 `x-nanoserve-*` 主契约 header

#### Scenario: 默认关闭无行为变化

- **GIVEN** `serving.emit_metadata_headers` 未配置（默认 false）
- **WHEN** AgentLoop 发起 OpenAI-compatible 请求
- **THEN** 请求 SHALL NOT 包含 `x-asterwynd-session-id`、`x-asterwynd-prefix-group` 或
  `x-request-id`
- **AND** 请求体与 headers SHALL 与改动前一致

#### Scenario: prefix-group 跨轮稳定

- **GIVEN** 同一 session 的连续两轮请求，model、稳定 tools 与 leading system blocks 字节一致
- **WHEN** 两次请求分别由 `StablePrefixPlan` 计算 prefix-group
- **THEN** 两次 SHALL 得到相同的 `sha256:<64 hex>` 值
- **AND** 会话中非 cacheable 的 user/assistant 消息变化 SHALL NOT 改变该值

#### Scenario: prefix-group 对输入变化敏感

- **GIVEN** 两次请求仅 model、稳定 tool schema 或某个 cacheable system block 不同
- **WHEN** 分别计算 prefix-group
- **THEN** 两次 SHALL 得到不同的值
- **AND** user/assistant 消息或非 leading system 内容的变化 SHALL NOT 改变该值

#### Scenario: provider-neutral 与不依赖 tokenizer

- **GIVEN** 相同的 model、messages 与 tools
- **WHEN** 分别经 Anthropic 路径与 OpenAI 路径计算 prefix-group，或客户端未加载 tokenizer
- **THEN** 两次 SHALL 得到逐字相同的 `sha256:<64 hex>` 值
- **AND** 系统 SHALL NOT 从 Anthropic `CachePlan` 的断点索引反推该值

#### Scenario: 无稳定前缀时省略 header

- **GIVEN** 一个既无 stable system block 又无稳定 tools 的请求
- **WHEN** 客户端构造 metadata
- **THEN** `RequestMetadata.prefix_group` SHALL 为 null
- **AND** 请求 SHALL 不含 `x-asterwynd-prefix-group` header

#### Scenario: 并发 run 不交叉污染

- **GIVEN** 两个并发 run 共享同一个 LLM 实例，session id 分别为 `a` 与 `b`
- **WHEN** 两个 run 同时发起请求
- **THEN** 每个请求 SHALL 携带自己的 `x-asterwynd-session-id`
- **AND** SHALL NOT 出现 `a` 的请求带 `b` 的 session 或 prefix-group

#### Scenario: 非 OpenAI provider 不受影响

- **GIVEN** `serving.emit_metadata_headers = true`
- **WHEN** 使用 Anthropic provider 发起请求
- **THEN** 请求 SHALL NOT 新增 `x-asterwynd-*` headers
- **AND** 其调用签名与请求语义 SHALL 保持不变

#### Scenario: OPENAI_BASE_URL 指向 router

- **GIVEN** `OPENAI_BASE_URL` 指向一个 OpenAI-compatible router 的 `/v1` 基址
- **AND** metadata 门控开启
- **WHEN** AgentLoop 发起流式或非流式请求
- **THEN** 请求 SHALL 发往 `{OPENAI_BASE_URL}/chat/completions`
- **AND** fake router SHALL 收到 `x-asterwynd-session-id`、`x-asterwynd-prefix-group` 与
  `x-request-id`
- **AND** 流式内容 SHALL 完整返回客户端，in-band error 与无 `[DONE]` 截断 SHALL 向客户端传播
