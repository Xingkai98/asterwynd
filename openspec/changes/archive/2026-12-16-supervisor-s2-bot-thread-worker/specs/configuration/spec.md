## ADDED Requirements

### Requirement: supervisor 配置段与默认回退开关

系统 SHALL 支持 `asterwynd.yaml` 顶层 `supervisor` 配置段：`enabled`（bool，默认 `false`，作为回退开关）、`router_model`（字符串，默认空=复用基础模型）、`router_max_iterations`（正整数，默认 8）、`summary_chars`（正整数，默认 100）、`max_inbox_items`（正整数，默认 20）。`supervisor` 段及字段 SHALL 严格类型解析：显式 `supervisor: null`、非映射、`enabled` 非 bool、`router_model` 非字符串、整数项为 bool/0/负数/非整数 SHALL 抛 `ConfigError`。`supervisor.enabled=false` 时 Supervisor 模块 SHALL NOT 被构造，且 Web/CLI 入口 SHALL 保持既有行为并明确报告禁用状态。

#### Scenario: 默认配置关闭 supervisor

- **GIVEN** 未配置 `supervisor` 段的 `AsterwyndConfig`
- **WHEN** 读取配置
- **THEN** `enabled` SHALL 为 `false`，`router_model` SHALL 为空，其余取默认值
- **AND** `SupervisorService` 构造 SHALL 抛禁用错误

#### Scenario: 合法 supervisor 配置解析与非法值拒绝

- **GIVEN** `asterwynd.yaml` 声明 `supervisor.enabled: true`、`router_model: gpt-4o-mini` 与正整数项
- **WHEN** 加载配置
- **THEN** 各字段 SHALL 按声明值解析
- **AND** 当整数项写成 `true`、0、负数，或 `enabled` 写成字符串等非法形态时 SHALL 抛 `ConfigError`
