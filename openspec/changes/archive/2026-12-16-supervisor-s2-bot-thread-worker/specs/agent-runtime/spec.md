## ADDED Requirements

### Requirement: Message 来源字段与持久化/resume 语义

`Message` SHALL 携带来源字段 `source`，默认值为 `user`，并支持至少 `inbox`/`trigger`/`watchdog` 等注入来源常量。`to_dict()` SHALL 对非默认来源写入 `source` 字段（默认 `user` 可省略以保持旧消息序列化兼容）；`from_dict()` 对缺失或空白 `source` SHALL 回落为 `user`。`SessionStore` 保存/加载 `messages.json` 与 `AgentLoop` resume 重建历史 SHALL 保留每条消息的 `source`，使注入消息在持久化/恢复后仍与真人输入可区分。provider 请求体 SHALL NOT 因该字段改变（仍只消费 role/content/tool_calls/reasoning 等既有字段）。

#### Scenario: source 默认与 JSONL/快照往返

- **GIVEN** 一条默认构造的 `Message(role="user", content="hi")`
- **WHEN** 读取 `source` 并做 `to_dict`/`from_dict` 往返
- **THEN** `source` SHALL 为 `user`
- **AND** 含 `source="inbox"` 的消息在 `SessionSnapshot` 保存与 `SessionStore.load` 后 `source` SHALL 仍为 `inbox`
- **AND** 旧快照中缺 `source` 的消息 SHALL 读回为 `user`

### Requirement: AgentLoop iteration 顶部 inbox 注入与运行时工具开关

`AgentLoop` SHALL 支持构造参数 `inbox_drainer`：仅在 `_run` 每轮 iteration 顶部（与 background 完成任务注入同址，早于本轮上下文组装与 LLM 调用）调用 drainer，并把返回条目追加为 `Message(role="user", source=<条目 source，默认 inbox>)`。系统 SHALL NOT 在 `on_event` 回调路径中注入 user 消息，且该注入 SHALL 位于上一轮 tool_call/tool_result 已完整配对之后，不破坏消息链合法性。`AgentLoop` SHALL 另提供 `runtime_tool_defaults: bool = True` 开关；传 `False` 时 SHALL 跳过自动注册 TodoWrite、Plan、子 agent 与 Question 等运行时附加工具，保持调用方自定义 ToolRegistry 的精确工具集（供 Router 9 工具白名单使用）。

#### Scenario: inbox 注入只在下一轮顶部且配对合法

- **GIVEN** 一个运行中 AgentLoop 第一轮 LLM 返回 tool_call 并执行对应工具
- **WHEN** 第二轮开始前 inbox 有等待条目
- **THEN** 第二轮 LLM 输入 SHALL 在 iteration 顶部追加带 `source` 的 user 消息
- **AND** 第一轮 assistant tool_call 与 tool result SHALL 保持相邻配对
- **AND** `on_event` 回调 SHALL NOT 产生注入

#### Scenario: runtime_tool_defaults=False 保持白名单精确

- **GIVEN** 以 `runtime_tool_defaults=False` 构造 AgentLoop 并传入仅含指定工具的 ToolRegistry
- **WHEN** 读取可见工具 schema
- **THEN** 工具集合 SHALL 与传入 registry 一致，SHALL NOT 出现自动注册的 TodoWrite 等运行时工具
