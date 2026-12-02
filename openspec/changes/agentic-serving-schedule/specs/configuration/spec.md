# configuration 规格 delta：workflow serving 配置

## ADDED Requirements

### Requirement: workflow serving 元数据配置

系统 SHALL 支持在 `subagents.workflow.serving` 下配置可选的 workflow 派生策略：`enabled`（bool，默认 false）、`workflow_deadline_s`（正数或 null，默认 null）、`base_priority`（0–9，默认 0）、`critical_bonus`（0–9，默认 3）、`depth_cap`（0–9，默认 6）。系统 SHALL 在加载配置时 fail fast 拒绝非法值（非 bool 的 enabled、非正数的 deadline、越界 priority、`critical_bonus + depth_cap > 9`、段落级显式 null）；缺省配置 SHALL 保持关闭且不改变任何现有行为。`enabled` SHALL 只控制是否派生/填充 workflow 字段，SHALL NOT 控制 header 传输；header 发射由 A 的 `serving.emit_metadata_headers` 唯一门控。

#### Scenario: 缺省配置保持关闭

- **GIVEN** 配置文件没有 `subagents.workflow.serving` 段
- **WHEN** 系统加载配置
- **THEN** C 的 serving 策略 SHALL 为 disabled
- **AND** agent 运行时 SHALL NOT 填充 workflow 派生 serving 字段

#### Scenario: 合法配置被解析

- **GIVEN** 配置 `enabled=true`、`workflow_deadline_s=10.0`、`base_priority=1`、`critical_bonus=3`、`depth_cap=6`
- **WHEN** 系统加载配置
- **THEN** 五个字段 SHALL 按给定值生效
- **AND** `critical_bonus + depth_cap` SHALL 不超过 9

#### Scenario: enabled 不等于 header 发射

- **GIVEN** `subagents.workflow.serving.enabled=true`，但 A 的 `serving.emit_metadata_headers=false`
- **WHEN** 发起 LLM 请求
- **THEN** C 可完成派生/填充，但请求 SHALL NOT 因 C 的 enabled 而出现 `x-asterwynd-*` header
- **AND** 只有 A 的门控可以决定 header 是否发射

#### Scenario: 非法配置 fail fast

- **GIVEN** `workflow_deadline_s=0`、`base_priority=10`、`critical_bonus=8` 且 `depth_cap=2`，或段落值为显式 null
- **WHEN** 系统加载配置
- **THEN** 系统 SHALL 返回可读的配置错误
- **AND** SHALL NOT 以部分默认值静默启动
