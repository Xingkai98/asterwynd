# cli 规格

## Purpose

定义 Typer CLI 的命令入口、参数、非交互运行、Web 启动和 benchmark 启动。入口模块为 `agent/main.py`，entry point 为 `asterwynd`。
## Requirements
### Requirement: CLI 构造默认 AgentLoop

CLI SHALL 通过 provider、model、ToolRegistry、HookManager 和 MemoryManager 构造默认 AgentLoop。

#### Scenario: build_agent

- **GIVEN** 用户选择 provider 和可选 model
- **WHEN** CLI 调用 `build_agent`
- **THEN** 系统 SHALL 构造 LLM
- **AND** 注册默认工具
- **AND** 配置 LoggingHook、TracingHook 和 MemoryManager

### Requirement: CLI 接入统一配置

CLI 交互模式、`run`、`web` 和 `benchmark` 命令 SHALL 支持 `--config <path>`，并在入口层解析统一配置。未显式传入 `--mode` 时，CLI SHALL 使用配置中的 `agent.default_mode`。

#### Scenario: 交互模式使用配置默认 mode

- **GIVEN** `asterwynd.yaml` 设置了 `agent.default_mode`
- **AND** 用户未传入 `--mode`
- **WHEN** CLI 以无子命令启动交互模式
- **THEN** CLI SHALL 使用配置默认 mode 构造 AgentLoop

#### Scenario: CLI mode 覆盖配置

- **GIVEN** `asterwynd.yaml` 设置了默认 mode
- **AND** 用户显式传入 `--mode`
- **WHEN** CLI 构造运行配置
- **THEN** CLI SHALL 使用显式 mode

### Requirement: CLI 入口支持交互模式与 run 单轮执行

CLI 无子命令 SHALL 进入交互 REPL；`run` 子命令 SHALL 执行单轮 prompt 并退出。交互模式 SHOULD 显示项目品牌 banner；`run` 单轮模式 SHALL NOT 默认显示品牌 banner。

#### Scenario: 无子命令进入交互

- **GIVEN** 用户输入 `asterwynd` 无子命令
- **WHEN** CLI 启动
- **THEN** CLI SHALL 执行 `run_interactive`
- **AND** CLI SHOULD 输出 Asterwynd wordmark 和 slogan

#### Scenario: 交互模式关闭 banner

- **GIVEN** 用户输入 `asterwynd --no-banner`
- **WHEN** CLI 启动
- **THEN** CLI SHALL 执行 `run_interactive`
- **AND** CLI SHALL NOT 输出 Asterwynd wordmark

#### Scenario: run 子命令单轮

- **GIVEN** 用户提供 prompt
- **WHEN** 用户输入 `asterwynd run "<prompt>"`
- **THEN** CLI SHALL 执行 `run_single`
- **AND** CLI SHALL NOT 输出品牌 banner

### Requirement: CLI 支持 plan mode

CLI SHALL 支持通过 `--mode plan` 启动 plan mode，并将该 mode 传入 AgentLoop。

#### Scenario: CLI plan mode

- **GIVEN** 用户通过 CLI 指定 `--mode plan`
- **WHEN** CLI 运行 AgentLoop
- **THEN** 系统 SHALL 使用 plan mode 工具策略
- **AND** 输出计划说明

### Requirement: CLI interactive slash command registry

CLI 交互模式 SHALL 通过 central command registry 处理独立 slash command。未知 slash command SHALL 被本地拦截并提示 `/help`，不得作为普通用户消息发送给 AgentLoop/LLM，也不得产生新的 Run ID。普通文本中的 `/` 不应触发 command registry。具体命令处理器可以在命令语义需要时显式调用模型服务、AgentLoop 或工作流服务。command registry SHALL 支持 builtin、skill、plugin 或 MCP 等动态命令来源的元数据，并保留命令名后的完整参数文本。

#### Scenario: Slash command help

- **GIVEN** 用户处于 CLI 交互模式
- **WHEN** 用户输入 `/help`
- **THEN** CLI SHALL 输出可用 slash command 列表
- **AND** 每个命令 SHALL 包含简短说明或用法

#### Scenario: Skill-shaped command preserves natural language args

- **GIVEN** registry 中存在名为 `review-skill` 的 slash command
- **WHEN** 用户输入 `/review-skill 帮我审一下这个 change`
- **THEN** registry SHALL 将 `review-skill` 解析为命令名
- **AND** SHALL 将 `帮我审一下这个 change` 作为完整 args 传给命令处理器

#### Scenario: Unknown slash command

- **GIVEN** 用户处于 CLI 交互模式
- **WHEN** 用户输入未知 slash command
- **THEN** CLI SHALL 输出可读错误
- **AND** SHALL NOT 将该输入作为普通用户消息发送给 AgentLoop/LLM
- **AND** SHALL NOT 产生新的 Run ID
- **AND** 会话 SHALL 继续

### Requirement: CLI 交互模式支持基本 session slash commands

CLI 交互模式 SHALL 提供 `/exit`、`/quit`、`/status`、`/mode`、`/clear` 和 `/compact`。CLI 单次运行 SHALL 继续只通过 `--mode` 指定初始 mode，不提供运行中的人工切换入口。

#### Scenario: Slash exit command

- **GIVEN** 用户处于 CLI 交互模式
- **WHEN** 用户输入 `/exit` 或 `/quit`
- **THEN** CLI SHALL 结束交互会话

#### Scenario: Bare exit remains compatible

- **GIVEN** 用户处于 CLI 交互模式
- **WHEN** 用户输入 `exit`、`quit` 或 `q`
- **THEN** CLI SHALL 结束交互会话

#### Scenario: Slash status command

- **GIVEN** 用户处于 CLI 交互模式
- **WHEN** 用户输入 `/status`
- **THEN** CLI SHALL 输出当前 session id、mode、provider 和 model
- **AND** SHOULD 输出当前消息数量或 token 估算

#### Scenario: 交互模式切换到 read_only

- **GIVEN** 用户处于 CLI 交互模式
- **WHEN** 用户输入 `/mode read_only`
- **THEN** CLI SHALL 通过 slash command registry 更新当前 session mode
- **AND** 输出切换结果
- **AND** 之后的 run SHALL 使用 `read_only`

#### Scenario: 交互模式拒绝 bypass

- **GIVEN** 用户处于 CLI 交互模式
- **WHEN** 用户输入 `/mode bypass`
- **THEN** CLI SHALL 输出可读错误
- **AND** 当前 session mode SHALL 保持不变

#### Scenario: Slash clear command

- **GIVEN** 用户处于 CLI 交互模式并已有多轮对话
- **WHEN** 用户输入 `/clear`
- **THEN** CLI SHALL 清空当前会话的非 system 消息
- **AND** SHALL 保留当前 Session ID
- **AND** 输出可读确认
- **AND** SHALL NOT 将 `/clear` 作为普通用户消息发送给 AgentLoop/LLM
- **AND** SHALL NOT 产生新的 Run ID

#### Scenario: Slash compact command

- **GIVEN** 用户处于 CLI 交互模式并已有多轮对话
- **WHEN** 用户输入 `/compact`
- **THEN** CLI SHALL 主动请求压缩当前会话上下文
- **AND** 输出压缩结果或无需压缩的可读说明
- **AND** SHALL NOT 将 `/compact` 作为普通用户消息发送给 AgentLoop/LLM
- **AND** SHALL NOT 产生新的 Run ID

### Requirement: CLI exposes skill slash commands

CLI 交互模式 SHALL 通过 central slash command registry 暴露 `/skills`、`/skills reload` 和用户可调用 skill commands。`/skills` 系列命令属于本地控制面命令，不启动 Agent run；`/skill-name args` 属于 prompt command，会显式激活 skill 并用 args 启动 Agent run。

#### Scenario: List skills

- **GIVEN** 用户处于 CLI 交互模式
- **WHEN** 用户输入 `/skills`
- **THEN** CLI SHALL 输出当前已加载 skills
- **AND** 输出 SHALL 包含每个 skill 的名称、来源和 always/user-invocable 标记

#### Scenario: Reload skills

- **GIVEN** 用户处于 CLI 交互模式
- **WHEN** 用户输入 `/skills reload`
- **THEN** CLI SHALL 重新加载 configured skill roots
- **AND** 输出加载数量和诊断摘要
- **AND** 后续 run SHALL 使用刷新后的 skill set

#### Scenario: Skill command starts agent run with args

- **GIVEN** 已加载一个名为 `code-review` 的用户可调用 skill
- **WHEN** 用户输入 `/code-review 帮我审一下这个 change`
- **THEN** CLI SHALL queue `code-review` activation，source 为 `slash_command`
- **AND** SHALL 用 `帮我审一下这个 change` 作为用户消息启动 Agent run
- **AND** SHALL NOT 将原始 `/code-review ...` 作为普通用户消息发送给 AgentLoop

### Requirement: Web slash command suggestions

Web Chat SHALL 基于后端 command catalog 提供 slash command 提示。

#### Scenario: Web command catalog

- **GIVEN** Web UI 正在运行
- **WHEN** 浏览器请求 `/api/slash-commands`
- **THEN** 响应 SHALL 包含可用 slash command 的命令名、用法、说明、别名、参数提示、来源和执行类型

#### Scenario: Slash 前缀实时更新提示

- **GIVEN** 用户在 Web Chat 输入框中输入 `/`
- **WHEN** 用户继续输入命令前缀
- **THEN** Web UI SHALL 将提示列表更新为命令名或别名匹配当前前缀的命令
- **AND** 包含 `/` 的普通文本 SHALL NOT 显示 slash command 提示

#### Scenario: Web slash command 作为控制面输入处理

- **GIVEN** 用户处于 Web Chat
- **WHEN** 用户发送本地控制面 slash command
- **THEN** WebSocket SHALL 执行该命令并发送 command result
- **AND** SHALL NOT 启动 Agent run
- **AND** SHALL NOT 将该输入作为普通用户消息发送给 AgentLoop/LLM

#### Scenario: Web skill command starts agent run with args

- **GIVEN** Web Chat 已加载一个名为 `code-review` 的用户可调用 skill
- **WHEN** 用户发送 `/code-review 帮我审一下这个 change`
- **THEN** WebSocket SHALL 先发送 command result
- **AND** SHALL queue `code-review` activation，source 为 `slash_command`
- **AND** SHALL 用 `帮我审一下这个 change` 作为用户消息启动 Agent run
- **AND** SHALL NOT 将原始 `/code-review ...` 作为普通用户消息发送给 AgentLoop

### Requirement: CLI interactive exposes MCP slash commands

CLI 交互模式 SHALL 通过 central slash command registry 暴露 `/mcp`、`/mcp-prompt` 和 `/mcp-resource`。这些命令 SHALL 保留来源 metadata，不得伪造 user/assistant 历史消息。

#### Scenario: List MCP status

- **GIVEN** 用户处于 CLI 交互模式
- **WHEN** 用户输入 `/mcp`
- **THEN** CLI SHALL 输出 MCP server ready/failed 状态
- **AND** SHOULD 输出每个 server 的 tools/prompts/resources 数量

#### Scenario: MCP prompt command injects context

- **GIVEN** 用户处于 CLI 交互模式
- **WHEN** 用户输入 `/mcp-prompt docs review_pr {"repo":"asterwynd"}`
- **THEN** CLI SHALL 按 mode policy 请求或校验权限
- **AND** 读取 MCP prompt
- **AND** 将带来源标记的 system context 注入当前会话
- **AND** SHALL NOT 将原始 slash command 作为普通用户消息发送给 AgentLoop

#### Scenario: MCP resource command injects context

- **GIVEN** 用户处于 CLI 交互模式
- **WHEN** 用户输入 `/mcp-resource docs docs://architecture/agent-loop`
- **THEN** CLI SHALL 按 mode policy 请求或校验权限
- **AND** 读取 MCP resource
- **AND** 将带来源标记的 system context 注入当前会话
- **AND** SHALL NOT 将原始 slash command 作为普通用户消息发送给 AgentLoop

### Requirement: web 命令启动 Web UI

`web` 命令 SHALL 接收 host、port、provider 和 model 参数，构造 LLM 并启动 FastAPI 应用。启动提示 SHOULD 使用当前正式项目名，同时保留运行时配置和 debug 状态。

#### Scenario: 启动 web

- **GIVEN** 用户执行 `uv run asterwynd web --port 8000`
- **WHEN** 命令启动成功
- **THEN** CLI SHALL 输出访问地址、provider、model 和 debug 状态
- **AND** 使用 uvicorn 运行 app

### Requirement: benchmark 命令选择 runner

`benchmark` 命令 SHALL 支持 fake、shell、asterwynd 和 claude runner，并把任务目录交给 BenchmarkRunner。

#### Scenario: shell runner 缺少命令

- **GIVEN** 用户选择 `--agent shell`
- **WHEN** 未提供 `--shell-command`
- **THEN** CLI SHALL 输出错误
- **AND** 退出

### Requirement: CLI 展示 session id 和 run id

CLI SHALL 在启动会话时展示 session id，并在每次 Agent 运行开始时展示 run id。

#### Scenario: CLI 启动 agent

- **GIVEN** 用户通过 CLI 启动 Agent
- **WHEN** 运行开始
- **THEN** CLI SHALL 输出可用于排查的 run id

#### Scenario: CLI 交互模式复用 session id

- **GIVEN** 用户通过 CLI 交互模式启动 Agent
- **WHEN** 用户连续发送多轮消息
- **THEN** CLI SHALL 为该交互会话保持同一个 session id
- **AND** 每轮 Agent 运行 SHALL 输出新的 run id

### Requirement: CLI 实时输出 assistant delta

CLI SHALL 在支持 streaming 的运行路径中实时打印 `assistant_delta.delta`。当最终 `llm_response` 带 `streamed: true` 时，CLI SHALL NOT 再次打印该完整文本；非 streaming 路径 SHALL 继续打印 `llm_response.content`。

#### Scenario: CLI 收到 text delta

- **GIVEN** CLI 正在运行 Agent
- **WHEN** runtime 发布 `assistant_delta`
- **THEN** CLI SHALL 实时输出该 delta
- **AND** 当 runtime 随后发布 `llm_response(streamed=true)` 时，CLI SHALL NOT 重复输出该 content

#### Scenario: CLI 非流式输出

- **GIVEN** provider 不支持 streaming
- **WHEN** runtime 发布普通 `llm_response`
- **THEN** CLI SHALL 输出 `llm_response.content`

### Requirement: CLI 入口回归复用共享测试 LLM harness

CLI 测试 SHALL 覆盖通过真实 `build_agent` 和 AgentLoop 执行的 fake LLM runtime smoke。已有 adapter 级 `FakeAgent` 测试 MAY 保留，但不得作为 CLI 入口逻辑的唯一回归形态。

#### Scenario: CLI 单轮 fake LLM smoke

- **GIVEN** CLI 测试注入共享 fake LLM harness
- **WHEN** 执行 CLI 单轮 prompt
- **THEN** CLI SHALL 通过真实 `build_agent` 构造 AgentLoop
- **AND** 输出 fake LLM 返回的 assistant 内容
- **AND** 测试 SHALL 能断言 fake LLM 收到的用户消息

#### Scenario: CLI streaming fake LLM smoke

- **GIVEN** fake LLM 脚本返回 streaming delta 和 streamed completion
- **WHEN** CLI 执行单轮 prompt
- **THEN** CLI SHALL 实时输出 delta
- **AND** SHALL NOT 重复打印最终完整文本

#### Scenario: CLI control command 不触发 LLM

- **GIVEN** CLI 交互模式使用共享 fake LLM harness
- **WHEN** 用户输入 `/status`、`/clear` 或未知独立 slash command
- **THEN** CLI SHALL 按控制面输入处理该命令
- **AND** fake LLM 调用次数 SHALL 保持不变

### Requirement: Interactive CLI SHALL support tool approval

Interactive CLI run SHALL 提供 ApprovalHandler，在执行被判定为 `require_approval` 的工具调用前提示用户审批。提示 SHALL 展示工具名、mode、capability、risk、origin、判定原因和脱敏参数摘要；`y/yes` 批准，`n/no/empty` 拒绝。

#### Scenario: 用户在 interactive CLI 批准

- **GIVEN** AgentLoop 请求审批一个工具调用
- **AND** 用户在 interactive CLI 中批准
- **WHEN** AgentLoop 恢复该工具调用
- **THEN** 工具 SHALL 执行
- **AND** CLI SHALL 在运行输出中展示审批决定

#### Scenario: 用户在 interactive CLI 拒绝

- **GIVEN** AgentLoop 请求审批一个工具调用
- **AND** 用户在 interactive CLI 中拒绝
- **WHEN** AgentLoop 恢复该工具调用
- **THEN** 工具 SHALL NOT 执行
- **AND** CLI SHALL 展示该工具调用已被拒绝

### Requirement: Non-interactive CLI SHALL fail closed for approval-required tools

Single-prompt 和非 TTY CLI run SHALL NOT 阻塞等待审批。它们 SHALL 对被判定为 `require_approval` 的工具调用使用 fail-closed 审批行为。

#### Scenario: single-prompt run 需要审批

- **GIVEN** 一个 single-prompt CLI run
- **AND** 模型调用的工具被判定为 `require_approval`
- **WHEN** AgentLoop 请求审批
- **THEN** CLI SHALL 返回 approval unavailable
- **AND** 工具 SHALL NOT 执行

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

### Requirement: 审议 CLI 子命令与退出码

系统 SHALL 提供 `asterwynd deliberate run|show|list-profiles|replay|revoke`；`run` 在显式启动前完成无写入位置检查并支持 `--dry-run` 零模型/零产物预览；`show` 读取落盘安全投影并固定展示三个分母与成本实际统计；退出码 SHALL 区分完整报告 0、输入/配置错误 2、partial 3、insufficient/持久化/核算/孤儿 4、取消 130，0 不代表审批通过。离线 `replay` SHALL 对外部 bundle 自报的 `trusted_checker`/`verified_material` 观察按未核验来源 fail-closed 降级为 `user_supplied` 仅线索层级（清空 `issuer`），不得据此满足必需检查或产生 `confirmed`/`must_fix`/`suggest_fix`，并在报告元数据/头部标注 `offline_replay` 与未核验 provenance 限制；仅在线运行时由宿主受控状态构造并重签观察的 bundle 保留受信层级。

#### Scenario: dry-run 不产生模型调用与产物

- **GIVEN** 用户运行 `asterwynd deliberate run --config review.yaml --dry-run`
- **WHEN** 预演完成
- **THEN** 输出 SHALL 包含每路解析模型/有效限额/总限额/派生公式/预计节点与费用
- **AND** SHALL NOT 调用 provider、发起检查或创建状态根产物

#### Scenario: 离线 replay 不发布为原运行

- **GIVEN** 一个冻结回放包
- **WHEN** 用户运行 `asterwynd deliberate replay --bundle pkg.json [--out report.json]`
- **THEN** 系统 SHALL 无模型、无网络重放并写出派生报告
- **AND** 不创建 workflow lease/manifest，不把结果伪装为原运行
- **AND** SHALL 先解析/校验收信 profile 的 extension schema 与 policy，再执行离线 replay
- **AND** SHALL 将外部 bundle 自报的 `trusted_checker`/`verified_material` 观察降级为 `user_supplied`（仅线索层级）且清空 `issuer`，不得据此满足必需检查或产生 `confirmed`/`must_fix`/`suggest_fix`
- **AND** 报告头部与 `offline_replay` 元数据 SHALL 标注来源未核验/`offline_replay` 限制与降级数量，不把外部自称受信当作线上核验资格
