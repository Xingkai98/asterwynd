## ADDED Requirements

### Requirement: Trace 记录 serving session 身份与发射标记

请求级 trace SHALL 在现有 run/session 身份之外记录两个字段：`serving_session_id`（父
serving session id，允许为 null）与 `metadata_emitted`（该请求是否**实际发送了
session/epoch 身份**）。`metadata_emitted=false` SHALL NOT 被理解为「零 `x-asterwynd-*`
header」：`prefix_group`/workflow/node 仍可能发送并照常导出，false 只表示
`x-asterwynd-session-id` 与 `x-asterwynd-prefix-epoch` 未发射。trace 的 `session_id` SHALL
继续表示 run/session 身份（根 session 或 subagent_id），SHALL NOT 被 serving session
覆盖。当
`metadata_emitted=true` 时，`serving_session_id`、`prefix_group`、`prefix_epoch`、
`priority`、`workflow_id`、`node_id` SHALL 与同一请求实际发送的 header 逐字段一致，且
`serving_session_id` SHALL 等于 `x-asterwynd-session-id`。当 `metadata_emitted=false`
（metadata 发射关闭，或没有父 serving state）时，`serving_session_id` SHALL 为 null、
`metadata_emitted` SHALL 为 false；trace MAY 记录内部 prefix/epoch 供诊断，但这些字段
SHALL NOT 被 replay 当作已发送的 header 使用，SHALL NOT 用 subagent_id 填充
`serving_session_id`。旧 trace schema 缺少 `metadata_emitted` 字段时 SHALL 按 false 处理。

#### Scenario: 子 agent trace 区分两种身份

- **GIVEN** 父 serving session 为 `S`，子 agent 的 subagent_id 为 `run-7`，metadata 正常发射
- **WHEN** 子 agent 发起一次 LLM 请求并写入 trace
- **THEN** trace `session_id` SHALL 为 `run-7`（或该 run 的既有身份）
- **AND** trace `serving_session_id` SHALL 为 `S`
- **AND** trace `metadata_emitted` SHALL 为 true
- **AND** trace `prefix_group` / `prefix_epoch` SHALL 与 HTTP header 相同

#### Scenario: 无 serving 身份时为 null

- **GIVEN** 一个没有父 serving state 的 benchmark 子 run
- **WHEN** 它写入请求 trace
- **THEN** `serving_session_id` SHALL 为 null
- **AND** `metadata_emitted` SHALL 为 false
- **AND** trace SHALL NOT 用 subagent_id 填充 `serving_session_id`

#### Scenario: 关闭 metadata 时 trace 不伪造

- **GIVEN** `serving.emit_metadata_headers` 为 false（trace 仍可开启）
- **WHEN** 系统写入请求 trace
- **THEN** `metadata_emitted` SHALL 为 false
- **AND** `serving_session_id` SHALL 为 null
- **AND** SHALL NOT 记录一个未实际发送的 session header 值
- **AND** replay/export SHALL NOT 因该 trace 发送 session/epoch header

#### Scenario: 旧 trace schema 不误判为已发射

- **GIVEN** 一条旧 `serving-trace/1` 记录没有 `metadata_emitted` 字段
- **WHEN** trace→shape 导出读取该记录
- **THEN** 系统 SHALL 按 `metadata_emitted=false` 处理
- **AND** SHALL NOT 把 trace `session_id` 当作已发送的 serving session
