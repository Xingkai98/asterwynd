## ADDED Requirements

### Requirement: CLI 提供 triggers 只读触发入口

CLI SHALL 在 `asterwynd supervisor` 下提供 `triggers` 子应用，至少包含：`list`（输出 triggers 配置启用状态、源列表（含 `id`/`type`/`enabled`/`implemented`/`read_only`/`bot_id`/`thread_id`）与规则列表 JSON，不需要 LLM）与 `run-once`（执行一次 poll→filter→dispatch，不进入常驻循环；支持 `--now <epoch或ISO-8601>`、`--source <source_id>`、`--wait/--no-wait`（默认 wait）、`--timeout <seconds>`、`--workspace`、`--config`、`--provider`、`--model`）。命令 SHALL 仅按需懒导入 `agent.triggers.runtime`；`supervisor.enabled=false` 时沿用 `supervisor is disabled` 非零退出；`triggers.enabled=false` 时 `run-once` SHALL 输出包含 `triggers is disabled` 的错误并在构造 LLM 前以非零码退出；`--source` 指向未知/未启用/保留源时 SHALL 在构造 LLM 前输出错误并以非零码退出；`triggers list` SHALL 可用于查看关闭状态下的配置。

#### Scenario: triggers list 输出只读源描述

- **GIVEN** 一个 `supervisor.enabled: true` 且配置了 cron 源、fs 源与未启用保留源的配置
- **WHEN** 运行 `asterwynd supervisor triggers list --workspace W --config C`
- **THEN** CLI SHALL 退出 0 并输出可解析 JSON
- **AND** 每个源描述 SHALL 包含 `read_only: true` 与 `implemented` 标记（保留源为 `false`）
- **AND** 命令 SHALL NOT 要求构造 LLM

#### Scenario: triggers run-once 默认关闭报错

- **GIVEN** `supervisor.enabled: true` 且 `triggers.enabled: false`
- **WHEN** 运行 `asterwynd supervisor triggers run-once --workspace W --config C`
- **THEN** CLI SHALL 输出包含 `triggers is disabled` 的错误信息并以非零码退出
- **AND** SHALL NOT 构造 LLM 或轮询任何源

#### Scenario: triggers run-once 未知 source 非零退出

- **GIVEN** `supervisor.enabled: true`、`triggers.enabled: true` 且配置了 cron/fs 源
- **WHEN** 运行 `asterwynd supervisor triggers run-once --source does-not-exist --workspace W --config C`
- **THEN** CLI SHALL 输出包含 `unknown trigger source` 的错误信息并以非零码退出
- **AND** SHALL NOT 构造 LLM 或轮询任何源
