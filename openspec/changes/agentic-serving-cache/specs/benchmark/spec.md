## ADDED Requirements

### Requirement: Replay 只重放实际发射的 serving 身份

trace→shape 导出 SHALL 检查 trace 的 `metadata_emitted`：仅当其为 true 且
`serving_session_id` 非 null 时，导出 SHALL 把 `serving_session_id` 写入
`serving-workload/1` 请求的 `session_id`（replay 时映射为 `x-asterwynd-session-id`），并
SHALL 原样复制 `prefix_epoch`。当 `metadata_emitted=false`、`serving_session_id=null`，或旧
trace schema 缺少 `metadata_emitted`（按 false 处理）时，导出 SHALL 省略该请求的
`session_id`、`prefix_epoch` 与 `priority`（或写入 null/缺省），replay SHALL NOT 发送
`x-asterwynd-session-id` 或 `x-asterwynd-prefix-epoch`。导出 SHALL NOT 回落到 trace 的
`session_id`，更 SHALL NOT 使用 subagent_id 作为 replay session；否则会重放线上从未发送的
header、凭空创建 pin lease，或把并行 sibling 拆成多个 pin 分组。
`metadata_emitted=false` SHALL NOT 被理解为「零 `x-asterwynd-*` header」：
`prefix_group`、`workflow_id`、`node_id` SHALL 继续从 trace 复制。导出结果 SHALL 在
`metadata`/报告字段中保留来源 trace 的 run/session 身份以便归因，但该归因字段 SHALL NOT
覆盖 replay 的 serving session。

#### Scenario: 子 agent trace 导出为父 serving session

- **GIVEN** 一条 trace 记录 `session_id="run-7"`、`serving_session_id="S"`、
  `metadata_emitted=true`
- **WHEN** 执行 trace→shape 导出
- **THEN** 生成的 workload 请求 `session_id` SHALL 为 `S`
- **AND** replay 请求 SHALL 携带 `x-asterwynd-session-id: S`

#### Scenario: metadata 未发射时省略 session

- **GIVEN** 一条 trace 记录 `session_id="run-7"`、`serving_session_id=null`、
  `metadata_emitted=false`（例如 live 只开 trace、不开 metadata headers）
- **WHEN** 执行 trace→shape 导出并 replay
- **THEN** 生成的 workload 请求 SHALL NOT 含 `session_id`
- **AND** replay 请求 SHALL NOT 携带 `x-asterwynd-session-id` 或
  `x-asterwynd-prefix-epoch`
- **AND** SHALL NOT 回落为 `run-7`

#### Scenario: 无父 serving 状态不按 subagent_id 分组

- **GIVEN** 四个并行子 agent 的 trace 均无父 serving state，
  `metadata_emitted=false`、`serving_session_id=null`
- **WHEN** 导出并 replay 该 workload
- **THEN** 四个 replay 请求 SHALL NOT 携带 session/epoch header
- **AND** SHALL NOT 各自使用 subagent_id 形成四个独立 pin 分组

#### Scenario: 同 workflow 的 sibling 不被拆组

- **GIVEN** 四个并行子 agent 的 trace 均记录 `metadata_emitted=true`、同一
  `serving_session_id="S"` 与相同 prefix_group
- **WHEN** 导出并 replay 该 workload
- **THEN** 四个 replay 请求 SHALL 使用同一 `x-asterwynd-session-id: S`
- **AND** SHALL NOT 各自使用 subagent_id 形成四个独立 pin 分组

#### Scenario: 旧 trace 缺发射标记

- **GIVEN** 一条旧 trace 没有 `metadata_emitted` 字段
- **WHEN** 执行 trace→shape 导出
- **THEN** 系统 SHALL 按 `metadata_emitted=false` 处理
- **AND** workload/replay SHALL NOT 发送 session/epoch header
