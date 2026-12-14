## ADDED Requirements

### Requirement: RSI configuration section

系统 SHALL 支持 `asterwynd.yaml` 中的 `rsi` 配置段：`enabled`（严格 bool，默认 false）、`store_dir`（可选 string/null，默认 null 走项目作用域；支持 `$ENV` 与 `~`，相对路径基于配置文件目录 resolve）、`max_entries`（默认 40，下限等于 root pinned 条目数 2）、`max_entry_chars`（默认 400，下限等于 root 最长 pinned 文本长度且 `<= max_total_chars`）、`max_total_chars`（默认 6000，下限 600 且不小于 root 最小渲染长度、上限 20000）、`default_generations`（默认 3）与 `gate_require_significance`（严格 bool，默认 false）。`rsi` 段缺失或为 null 时 SHALL 使用默认值；非法类型、字符串 bool、bool 作为整数字段或非正整数 SHALL fail fast 抛出带字段名的 `ConfigError`。配置 SHALL 在入口层解析并显式传入 `AgentLoop`/`AsterwyndRunner`/RSI 命令。

#### Scenario: Missing or null rsi section uses defaults

- **GIVEN** `asterwynd.yaml` 不存在、没有 `rsi` 段，或 `rsi: null`
- **WHEN** 加载配置
- **THEN** `config.rsi.enabled` SHALL 为 false
- **AND** 其余 RSI 字段 SHALL 为文档默认值，`store_dir` 为 None

#### Scenario: Parse valid rsi section

- **GIVEN** `asterwynd.yaml` 设置 `rsi.enabled: true`、`rsi.store_dir: ./rsi-store`、`rsi.max_entries: 20` 等合法值
- **WHEN** 加载配置
- **THEN** `config.rsi` SHALL 反映这些值
- **AND** 相对 `store_dir` SHALL 解析为相对配置文件目录的绝对路径

#### Scenario: Invalid rsi config fails fast

- **GIVEN** `asterwynd.yaml` 设置 `rsi.max_entries: 0` / `1`、`rsi.max_entries: true`、`rsi.max_entry_chars: 50`、`rsi.enabled: maybe`、`rsi.enabled: "true"`、`rsi.max_total_chars: 100` / `20001` 或 `rsi.max_entry_chars > rsi.max_total_chars`
- **WHEN** 加载配置
- **THEN** 系统 SHALL 抛出 `ConfigError` 并点名字段
