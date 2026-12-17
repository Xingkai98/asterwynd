## ADDED Requirements

### Requirement: triggers 配置段与默认回退开关

系统 SHALL 支持 `asterwynd.yaml` 顶层 `triggers` 配置段：`enabled`（bool，默认 `false`，回退开关）、`default_bot_id`（字符串，默认空）、`max_pending_events`（正整数，默认 100）、`sources`（源配置列表，默认空）、`rules`（Fast Path 规则映射列表，默认空）。`triggers` 段及字段 SHALL 严格解析：显式 `triggers: null`、非映射、`enabled` 非 bool、`max_pending_events` 为 bool/0/负数/非整数、`sources`/`rules` 非列表或条目非映射 SHALL 抛 `ConfigError`。

`TriggerSourceConfig` SHALL 包含：`id`（非空、符合 `[A-Za-z0-9_-]+`、同配置内唯一）、`type`（`cron|fs|benchmark|ci|im`）、`enabled`（bool，默认 true）、`bot_id`/`thread_id`/`prompt`（字符串，默认空）、cron 的 `schedule`/`every_seconds`、fs 的 `paths`/`ignore_patterns`。`cron` 源 SHALL 要求 `schedule`（合法 5 字段表达式）与正整数 `every_seconds` 二选一（同时出现或同时缺省报错）；`fs` 源 SHALL 要求非空 `paths` 且每项为 workspace 相对路径（拒绝绝对路径、`..`、`~` 与非法形态）；`benchmark`/`ci`/`im` 保留源 SHALL 允许声明 `enabled: false`，但 `enabled: true` SHALL 抛 `ConfigError`（未实现、不启用）。`TriggerRuleConfig` SHALL 支持 `id`/`source`/`source_id`/`event_type`/`path_prefix`/`bot_id`/`thread_id`，其中 `thread_id` 必须非空以承担 Fast Path 映射。

#### Scenario: triggers 未配置时默认关闭

- **GIVEN** `asterwynd.yaml` 未包含 `triggers` 段
- **WHEN** 加载配置
- **THEN** `triggers.enabled` SHALL 为 `false`，`sources`/`rules` SHALL 为空
- **AND** `TriggerRuntime` 构造 SHALL 因 disabled 被拒绝

#### Scenario: 合法 cron/fs/rules 解析

- **GIVEN** `asterwynd.yaml` 声明 `triggers.enabled: true`、一个 `type: cron` 源（`schedule: "*/5 * * * *"`）、一个 `type: fs` 源（`paths: ["docs"]`）和一条 `thread_id` 映射规则
- **WHEN** 加载配置
- **THEN** 各源/规则字段 SHALL 按声明值解析为对应配置对象
- **AND** 缺省 `ignore_patterns` 为空且由 fs 源叠加默认忽略列表

#### Scenario: 非法 triggers 配置 fail fast

- **GIVEN** 配置中出现 `triggers: null`、`enabled: "yes"`、重复或非法 source id、未知 source type、cron 同时声明/缺失 schedule 与 every_seconds、非法 cron 表达式、every_seconds 为 bool/0/负数、fs 路径为绝对路径或含 `..`、rule 缺失 `thread_id`、或保留源 `benchmark`/`ci`/`im` 设置 `enabled: true`
- **WHEN** 加载配置
- **THEN** 系统 SHALL 抛 `ConfigError` 并指出对应字段
- **AND** SHALL NOT 以宽容解析继续运行

#### Scenario: 保留源声明为 disabled 可被列出但不启用

- **GIVEN** `triggers.sources` 声明 `type: ci, enabled: false`
- **WHEN** 加载配置并运行 `triggers list`
- **THEN** 配置加载 SHALL 成功，列出项 SHALL 标明 `implemented=false`、`read_only=true`、`enabled=false`
- **AND** `TriggerRuntime` SHALL NOT 构造或轮询该源
