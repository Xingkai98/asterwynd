## ADDED Requirements

### Requirement: Active evolved playbook injection

当配置 `rsi.enabled` 为 true 且项目 RSI store 存在 active 候选，或调用方显式向 AgentLoop/AsterwyndRunner 传入 Playbook 时，系统 SHALL 通过 `PlaybookSource` 将活动 Playbook 作为 system context 注入。该 source SHALL 使用 stable prefix 优先级层（P2）、`cacheable=true`、`static=true`；使用默认 ContextBuilder 时注册位置 SHALL 在 `MemoryIndexSource` 之后、`WorkflowAssetIndexSource` 与 `TodoSource` 之前，使 cacheable 前缀连续且最后一个 cacheable block 不覆盖动态源；传入自定义 context_builder 时不自动注册。构造 `PlaybookSource` 时 SHALL 校验 `max_total_chars >= playbook.min_render_chars()`（不足则 fail fast 抛 `ValueError`）；渲染 SHALL 使用 `max_total_chars` 上限：header、优先级声明与全部 pinned safety 条目置顶且永不截断，随后按固定 section 顺序逐条追加，放不下整条即停止，不输出半截条目或伪造 section 标题；文本 SHALL 明确声明其为 advisory guidance、任务指令与工作区安全约束优先级更高。Playbook SHALL NOT 被追加进对话历史 messages，SHALL NOT 注入子 agent loop 或由 benchmark CLI 自动加载；默认关闭时 system context SHALL 与改动前逐字节一致。

#### Scenario: Enabled playbook appears in system blocks

- **GIVEN** AgentLoop 显式收到一个非空 Playbook 与 max_total_chars
- **WHEN** AgentLoop 组装 LLM 请求上下文
- **THEN** model-visible system context SHALL 包含固定标题的活动 Playbook 文本与各 section 条目
- **AND** 该文本 SHALL 带有任务指令/安全约束优先的声明
- **AND** Playbook block SHALL 位于 MemoryIndex 之后且 cacheable 前缀连续
- **AND** 对话 messages SHALL 不包含该 Playbook 文本

#### Scenario: Disabled default is byte-identical

- **GIVEN** `rsi.enabled` 未开启且 AgentLoop 未收到 Playbook
- **WHEN** AgentLoop 组装 LLM 请求上下文
- **THEN** 不注册 PlaybookSource
- **AND** 现有 system context 的层顺序与内容 SHALL 保持不变

#### Scenario: Playbook rendering is bounded and safety-preserving

- **GIVEN** Playbook 累计文本长度超过渲染上限，或非 pinned 条目无法完整放下
- **WHEN** PlaybookSource 渲染
- **THEN** header、优先级声明与全部 pinned safety 条目 SHALL 完整保留
- **AND** 只追加完整条目，输出 SHALL 被限制在上限内且不得出现半截条目或伪造 section 标题

#### Scenario: Web session snapshot semantics

- **GIVEN** Web 长生命周期 session 构造时加载了 active Playbook
- **WHEN** 之后发生 promote/rollback
- **THEN** 既有 session 的 Playbook 保持构造期快照
- **AND** 新 session/重启后 SHALL 使用新的 active Playbook
