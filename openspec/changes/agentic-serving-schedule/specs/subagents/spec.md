# subagents 规格 delta：workflow serving 元数据

## ADDED Requirements

### Requirement: Workflow 节点请求填充 serving 元数据

当 `subagents.workflow.serving.enabled` 为 true 且当前执行上下文存在 `workflow_id` 时，子 agent 的每一次 OpenAI-compatible LLM 请求 SHALL 把 workflow 派生字段（`priority`、配置了 workflow deadline 时的 `deadline_ms`、`workflow_id`、`node_id`）填入 A 的 `RequestMetadata` 客户端接口/run-scoped ContextVar。header 的实际发射 SHALL 由 A 的顶层 `serving.emit_metadata_headers`（默认 false）唯一门控；C SHALL NOT 在 `OpenAILLM` 中直接添加 header，SHALL NOT 新增第二条 header 路径，SHALL NOT 另立 `x-nanoserve-*` 主契约或 body `extra_body` 顶层字段。元数据 SHALL per-request 构造，SHALL NOT 存放在共享的 LLM 对象字段上；并发子 agent 的元数据 SHALL 互不覆盖。`subagents.workflow.serving.enabled` 只控制是否派生/填充，不控制 header 传输。

#### Scenario: 两个门控同时开启时携带 workflow 派生 metadata

- **GIVEN** A 的 `serving.emit_metadata_headers=true`，C 的 `subagents.workflow.serving.enabled=true`，当前子 agent run 属于 workflow `wf_ab12` 的节点 `worker_b`
- **WHEN** 该 run 发起一次 OpenAI-compatible LLM 请求
- **THEN** 请求 SHALL 携带 A 发射的 metadata，其中 `x-asterwynd-workflow-id` 为 `wf_ab12`、`x-asterwynd-node-id` 为 `worker_b`
- **AND** `x-asterwynd-priority` SHALL 为 C 派生的优先级
- **AND** 配置了 workflow deadline 时 SHALL 携带相对 TTL 的 `x-asterwynd-deadline-ms`

#### Scenario: A 门控关闭时 C 不得绕过

- **GIVEN** A 的 `serving.emit_metadata_headers=false`（A 默认），C 的 `subagents.workflow.serving.enabled=true`
- **WHEN** 子 agent 发起 LLM 请求
- **THEN** 请求 SHALL NOT 携带任何 `x-asterwynd-*` header
- **AND** C SHALL NOT 直接修改 `OpenAILLM` 的 header 或另建传输通道

#### Scenario: C 关闭时 A 的基础 metadata 仍遵守 A 自己

- **GIVEN** A 的 `serving.emit_metadata_headers=true`，C 的 `subagents.workflow.serving.enabled=false`
- **WHEN** 子 agent 发起 LLM 请求
- **THEN** C SHALL NOT 填充 workflow 派生的 priority/deadline 字段
- **AND** A MAY 按其契约发射基础 metadata（如 session/prefix、priority 默认 0）
- **AND** 本 change SHALL NOT 断言此时必然零 `x-asterwynd-*` header

#### Scenario: 两个门控都关闭时零 header

- **GIVEN** A 的 `serving.emit_metadata_headers=false`，C 的 `subagents.workflow.serving.enabled=false`
- **WHEN** 子 agent 发起 LLM 请求
- **THEN** 请求 SHALL NOT 携带任何 `x-asterwynd-*` header
- **AND** 请求行为 SHALL 与未引入本能力时一致

#### Scenario: 并发兄弟子 agent 的 metadata 不串味

- **GIVEN** 两个门控均开启，两个并发子 agent run 分别属于同一 workflow 的不同节点，优先级/剩余 deadline 不同
- **WHEN** 它们在同一个 LLM client 上交错发起请求
- **THEN** 每个请求 SHALL 携带各自 ContextVar 的 priority 与 deadline
- **AND** 任一请求 SHALL NOT 读到另一个 run 的 serving 元数据

#### Scenario: 无 workflow 身份时 C 不填充

- **GIVEN** C 的 serving 已启用但当前执行上下文没有 `workflow_id`（例如根 agent run）
- **WHEN** 发起 LLM 请求
- **THEN** C SHALL NOT 填充 workflow/node/priority/deadline 派生字段
- **AND** 系统 SHALL NOT 伪造 workflow/node 身份
- **AND** A MAY 按自己的门控发射基础 metadata，本 change 不将其视为 C 的行为

#### Scenario: 非 OpenAI-compatible provider 不受影响

- **GIVEN** 当前 provider 不是 OpenAI-compatible 实现
- **WHEN** serving 已启用并发起 LLM 请求
- **THEN** C SHALL NOT 注入 serving header 或改变 provider 的既有请求行为
