## ADDED Requirements

### Requirement: CLI 提供 supervisor 子命令入口

CLI SHALL 提供 `asterwynd supervisor` 子应用，至少包含命令：`create-bot`（创建持久 Bot 身份并输出含 `bot.id`/`session_id` 的 JSON）、`bots`（列出 Bot）、`bot-chat`（对 Bot 级持久会话发消息）、`send`（提交任务，支持 `--thread`/`--dedupe-key`/`--source`/`--actor-run-id`/`--wait/--no-wait`/`--timeout`）、`threads`（列出 Thread 元数据）、`thread-show`（查看 Thread 元数据 + 有界日志）。命令 SHALL 仅按需懒导入 `agent.supervisor`；`supervisor.enabled=false` 时 SHALL 输出明确禁用错误并以非零退出码退出。不需要 LLM 的 Bot 创建/列表与 Thread 查看命令 SHALL NOT 要求构造 LLM。

#### Scenario: CLI 创建并列出持久 Bot

- **GIVEN** 一个 `supervisor.enabled: true` 的配置文件与 workspace
- **WHEN** 运行 `asterwynd supervisor create-bot --name Aster --persona assistant --workspace W --config C` 再运行 `asterwynd supervisor bots ...`
- **THEN** 创建命令 SHALL 输出含稳定 `bot.id` 与 `session_id="bot-<id>"` 的 JSON
- **AND** 列表命令 SHALL 在同一 workspace 新进程中读回同一 Bot
- **AND** `threads` 命令 SHALL 输出可解析的 Thread 列表 JSON

#### Scenario: CLI 禁用时明确报错

- **GIVEN** `supervisor.enabled: false`
- **WHEN** 调用任一 `asterwynd supervisor` 命令
- **THEN** CLI SHALL 输出包含 `supervisor is disabled` 的错误信息并以非零码退出
