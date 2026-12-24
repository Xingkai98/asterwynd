# web-ui 规格

## Purpose

定义 Web UI 的 FastAPI 服务、WebSocket 会话、Chat 页面和 Debug 页面。当前实现位于 `web/`。
## Requirements
### Requirement: FastAPI app 提供静态资源和 WebSocket

Web UI SHALL 通过 FastAPI 创建应用，提供静态页面、品牌资产静态路径和 WebSocket 交互入口。

#### Scenario: 创建 app

- **GIVEN** CLI 提供 LLM 实例
- **WHEN** 调用 `create_app(llm)`
- **THEN** 系统 SHALL 创建可由 uvicorn 运行的 FastAPI app
- **AND** Web UI SHALL 提供品牌 wordmark 静态资源访问路径

### Requirement: Web UI 展示品牌 wordmark

Web UI SHALL 在 header 中展示当前正式项目名的 wordmark，并在窄屏或图片不可用时保持可读文本降级。

#### Scenario: header 展示品牌

- **GIVEN** 用户打开 Web UI
- **WHEN** 页面静态资源加载完成
- **THEN** header SHALL 展示 Asterwynd wordmark 或等价文本
- **AND** 该展示 SHALL NOT 遮挡 session id、run id、mode 控件、tabs 或状态文本

#### Scenario: 小屏降级

- **GIVEN** 用户在很窄的移动端视口打开 Web UI
- **WHEN** wordmark 图像空间不足
- **THEN** header SHALL 使用可读文本形式展示品牌名

### Requirement: 每个 session 维护独立状态

Web session SHALL 维护独立消息历史和 AgentLoop，避免不同浏览器会话互相污染。

#### Scenario: 两个 session 并发

- **GIVEN** 两个不同 session id
- **WHEN** 它们分别发送消息
- **THEN** 系统 SHALL 使用各自消息历史运行

### Requirement: Web session 复用入口层配置

Web UI SHALL 使用 CLI/Web 入口层已经解析的统一配置构造 SessionManager 和 AgentLoop。SessionManager SHALL NOT 为每个 session 重新发现配置文件。

#### Scenario: Web 使用配置默认 mode

- **GIVEN** 入口层配置包含 `agent.default_mode`
- **WHEN** Web 创建新 session
- **THEN** session SHALL 使用配置默认 mode

#### Scenario: Web 复用工具策略

- **GIVEN** 入口层配置包含工具策略
- **WHEN** Web 创建 AgentLoop
- **THEN** 默认工具 registry SHALL 使用该工具策略

#### Scenario: Web 使用配置的 skill roots

- **GIVEN** 入口层配置包含 skill roots
- **WHEN** Web 创建新 session
- **THEN** session SHALL 创建独立 SkillRuntime
- **AND** SkillRuntime SHALL 使用入口层配置中的 skill roots

### Requirement: Chat 视图展示对话和工具过程

Web Chat SHALL 支持用户发送消息，并通过服务端事件展示 agent 回复和工具调用过程。

#### Scenario: 用户发送消息

- **GIVEN** WebSocket 已连接
- **WHEN** 用户提交聊天内容
- **THEN** 服务端 SHALL 触发 AgentLoop
- **AND** 前端 SHALL 接收并展示运行事件

### Requirement: Web Chat 支持 skill slash commands

Web Chat SHALL 在 slash command catalog 中展示用户可调用 skill commands，并在 WebSocket 收到 `/skill-name args` 时激活对应 skill 后启动 Agent run。

#### Scenario: Web command catalog includes skills

- **GIVEN** Web UI 已加载用户可调用 skills
- **WHEN** 浏览器请求 `/api/slash-commands`
- **THEN** 响应 SHALL 包含这些 skill commands
- **AND** 每个 skill command SHALL 标记 source `skill` 和 kind `prompt`

#### Scenario: Web skill command runs agent with args

- **GIVEN** Web Chat 已加载名为 `code-review` 的用户可调用 skill
- **WHEN** 用户发送 `/code-review 帮我审一下这个 change`
- **THEN** WebSocket SHALL 先发送 command result
- **AND** SHALL queue `code-review` activation，source 为 `slash_command`
- **AND** SHALL 用 `帮我审一下这个 change` 作为用户消息启动 Agent run
- **AND** SHALL NOT 将原始 slash command 作为普通用户消息发送给 AgentLoop

### Requirement: Chat 视图渲染 assistant Markdown

Web Chat SHALL 将 assistant 文本按安全 Markdown 渲染，支持常见段落、列表、代码和链接展示，同时不得执行 raw HTML 或 unsafe link。

#### Scenario: assistant 返回 Markdown

- **GIVEN** assistant 回复包含列表或代码块
- **WHEN** Chat 页面展示回复
- **THEN** 前端 SHALL 渲染对应 Markdown 结构
- **AND** 保留原始文本作为后续增量拼接来源

#### Scenario: assistant 返回不安全 HTML

- **GIVEN** assistant 回复包含 raw HTML 或 unsafe link
- **WHEN** Chat 页面展示回复
- **THEN** 前端 SHALL 转义 HTML
- **AND** SHALL 阻断 unsafe link

### Requirement: Chat 视图按 display metadata 展示工具结果

Web Chat SHALL 把每次工具执行渲染为**对话流中的一行**（`harness-style` 折叠行），并消费服务端 `tool_result` 事件中的 display metadata 生成行尾元数据。折叠态 SHALL NOT 展示结果正文；用户 SHALL 能按需展开查看完整参数与完整结果。工具结果 SHALL 作为纯文本展示，不按 Markdown 或 HTML 渲染。

**全文 SHALL NOT 随初始 tool_result 事件无条件下发**：服务端 SHALL 在事件中携带该工具结果的稳定标识（`tool_call_id`）与 preview，SHALL NOT 默认下发完整正文。用户展开某条结果时，前端 SHALL 按该标识**按需向服务端取回全文**；服务端 SHALL 返回该工具结果的最新全文（若其消息已被替换为 preview + ref，则按 ref 从落盘件读回全文）。用户收起时，前端 SHALL 释放已取回的全文缓存。

当按标识无法取回全文（消息已被压缩驱逐、ref 不可解析、或结果不再可用）时，服务端 SHALL 明确表示「全文不可用」，前端 SHALL 如实展示该状态，SHALL NOT 展示错误或空内容冒充全文。

**折叠行的判据 SHALL NOT 依赖「事件里有没有正文」**：`collapsed` 为真时事件只带 preview，此时前端 SHALL 以 preview 作为**判定与摘要的文本依据**（失败首行、结构化结果的 `exit_code` 等信号都取自它），但 SHALL NOT 把 preview 当作正文铺进对话流；展开时再按 `tool_call_id` 取回全文并据此复核行状态（取不到全文时行 SHALL 保持结论并如实标注「全文不可用」）。

具体地：

- **一行**：一次工具执行在对话流里 SHALL 恰好占一个可点击行（`[caret][标题][分隔点][摘要][元数据]`），行高 SHALL 不随参数或结果的长度变化。
- **折叠态零正文**：折叠态可见文本 SHALL NOT 含结果正文片段，SHALL NOT 含 `display.preview`（旧实现把 1200 字符预览直接铺在时间线上）；例外只有**单行摘要**（工具名 / 参数摘要 / 失败首行），它不是正文。
- **展开**：展开后 SHALL 展示缩进 JSON 形式的原始参数与完整结果文本（正文未随事件下发时按 `tool_call_id` 取回）；展开体 SHALL 是头部按钮的**兄弟节点**（在其内部点选文本 SHALL NOT 触发折叠切换）。
- **元数据**：行尾 SHALL 展示结果规模（字符数；多行时附行数），值取自 `display.char_count` / `display.line_count`。
- **纯文本**：结果与参数 SHALL NOT 被解析或执行为 HTML。
- **参数上限**：展开态的参数与结果正文 SHALL 共享同一条展示上限；触顶时 SHALL 给出可读的截断提示。

#### Scenario: 长结果默认折叠为一行

- **GIVEN** `tool_result` 事件包含 collapsed display metadata 与 `tool_call_id`
- **WHEN** Chat 页面展示该工具结果
- **THEN** 对话流 SHALL 只增加一个行高固定的工具行
- **AND** 该行的可见文本 SHALL NOT 包含结果正文预览
- **AND** SHALL NOT 在该事件中携带完整正文
- **AND** 行尾 SHALL 展示字符数与行数
- **AND** 用户 SHALL 能展开查看完整参数与完整结果

#### Scenario: 短结果同样默认折叠

- **GIVEN** 工具结果短于 display policy 的任何阈值（`collapsed` 为 false）
- **WHEN** Chat 页面展示该工具结果
- **THEN** 该行 SHALL 同样处于折叠态
- **AND** 折叠判据 SHALL NOT 依赖服务端 `display.collapsed`

#### Scenario: 用户展开长结果

- **GIVEN** Chat 页面已展示一条工具结果的行（正文未随事件下发，只有 preview）
- **WHEN** 用户展开该行
- **THEN** 前端 SHALL 按该结果的标识向服务端取回全文
- **AND** 页面 SHALL 在展开体里展示取回的完整结果
- **AND** 用户收起后前端 SHALL 释放该全文缓存

#### Scenario: 展开时全文不可用

- **GIVEN** 一条长工具结果的消息已被压缩驱逐或其 ref 不可解析
- **WHEN** 用户展开该行
- **THEN** 服务端 SHALL 明确返回「全文不可用」
- **AND** 前端 SHALL 在展开体里如实展示该状态（SHALL NOT 展示空内容冒充全文）

#### Scenario: 工具结果包含 HTML

- **GIVEN** 工具结果包含 HTML 字符串
- **WHEN** Chat 页面展示工具结果（preview 或取回的全文）
- **THEN** 页面 SHALL 以纯文本展示该字符串
- **AND** SHALL NOT 执行或解析为 HTML

#### Scenario: 展开体内部点击不触发折叠

- **GIVEN** 某工具行处于展开态
- **WHEN** 用户在该行的展开体内点选文本
- **THEN** 该行 SHALL 保持展开态

### Requirement: Debug 视图由环境变量控制

Debug 功能 SHALL 通过 `ASTERWYND_DEBUG=enabled` 开启；DebugHook SHALL 捕获 before_iteration、after_llm_call、before_tool_execute、after_tool_execute、on_error 和 on_completion 事件。当前 DebugHook 不直接捕获 MemoryManager compact 事件。

#### Scenario: Debug 未开启

- **GIVEN** 环境变量未开启 debug
- **WHEN** Web 服务启动
- **THEN** CLI SHALL 显示 debug disabled
- **AND** DebugHook 不应作为默认运行依赖

### Requirement: Web UI 展示 planning state

Web UI SHALL 接收 `planning_state_updated` 事件，并在 Chat 或 Debug 视图中展示当前计划状态。

#### Scenario: 接收 planning 事件

- **GIVEN** WebSocket 已连接
- **WHEN** 服务端发送 planning state 事件
- **THEN** 前端 SHALL 更新计划展示
- **AND** 不影响普通聊天消息和工具事件展示

### Requirement: Web UI 展示 Plan Document

Web UI SHALL 接收 `plan_document_updated` 和 `plan_document_submitted` 事件，并在 Chat 视图中展示本轮 plan mode 产出的 Markdown Plan Document。

#### Scenario: 接收 Plan Document 事件

- **GIVEN** WebSocket 已连接
- **WHEN** 服务端发送 `plan_document_updated` 或 `plan_document_submitted` 事件
- **THEN** 前端 SHALL 展示 Plan Document 标题和 Markdown 内容
- **AND** SHALL 区分草案和定稿状态
- **AND** SHALL 继续展示 planning state 和最终 assistant 回复

### Requirement: Web UI 展示 session id

Web UI SHALL 展示当前 session id，便于用户复制并关联日志。

#### Scenario: session 创建后展示 id

- **GIVEN** WebSocket 创建新 session
- **WHEN** 前端收到 session_created 事件
- **THEN** 页面 SHALL 展示该 session id

### Requirement: Web UI 接收 run id

Web UI SHALL 接收每次 Agent 运行的 run id，便于把用户消息和运行日志关联。

#### Scenario: Agent 运行开始后展示 run id

- **GIVEN** 用户在 Web UI 发送消息
- **WHEN** 前端收到 run_started 事件
- **THEN** 页面 SHALL 展示该 run id

### Requirement: Web UI 展示并切换 session mode

Web UI SHALL 展示当前 session mode，并允许用户在现有 session 中切换 mode。当前实现至少保证 mode 切换影响同一 session 的后续 run。

#### Scenario: session 创建后展示 mode

- **GIVEN** WebSocket 创建新 session
- **WHEN** 前端收到 `session_created`
- **THEN** 页面 SHALL 展示该 session 当前 mode

#### Scenario: WebSocket 切换 mode

- **GIVEN** WebSocket 已连接到某个 session
- **WHEN** 前端发送 `set_mode`
- **THEN** 服务端 SHALL 更新该 session 的当前 mode
- **AND** 前端 SHALL 收到 `mode_changed`
- **AND** 之后的 run SHALL 使用新 mode

### Requirement: Web UI 消费 assistant 流式输出

Web UI SHALL 通过 WebSocket 消费 `assistant_delta` 事件，并实时追加到当前 assistant 消息。Web UI SHALL 在 `llm_response.streamed` 为 `true` 时跳过该 `llm_response.content` 的展示；非 streaming 路径 SHALL 继续展示普通 `llm_response.content`。

#### Scenario: WebSocket 收到 text delta

- **GIVEN** WebSocket 已连接
- **WHEN** 前端收到 `assistant_delta`
- **THEN** 当前 assistant 气泡 SHALL 实时追加文本

#### Scenario: WebSocket 收到 streamed llm_response

- **GIVEN** 当前 assistant 气泡已展示 streaming 文本
- **WHEN** 前端收到 `llm_response` 且 `streamed` 为 `true`
- **THEN** 前端 SHALL NOT 再次追加 `llm_response.content`

### Requirement: Web UI 命名品牌 wordmark

Web UI SHALL 在 header 中命名当前正式项目名的 wordmark，并在窄屏或图片不可用时保持可读文本降级。

#### Scenario: header 命名品牌

- **GIVEN** 用户打开 Web UI
- **WHEN** 页面静态资源加载完成
- **THEN** header SHALL 命名 Asterwynd wordmark 或等价文本
- **AND** 该命名 SHALL NOT 遮挡 session id、run id、mode 控件、tabs 或状态文本

#### Scenario: 小屏降级

- **GIVEN** 用户在很窄的移动端视口打开 Web UI
- **WHEN** wordmark 图像空间不足
- **THEN** header SHALL 使用可读文本形式命名品牌名

### Requirement: Web UI 暴露应用初始化完成的测试接缝

Web UI SHALL 在 `chat.js` 的测试接缝命名空间 `window.AsterwyndChatTest` 上暴露布尔标志 `initDone`，表示应用的异步初始化函数 `init()` 是否已完成。该标志 SHALL 仅在 `init()` resolve 之后置为 `true`；`init()` reject 或未完成时 SHALL 保持 `false`（SHALL NOT 在失败路径置位 —— 屏障失守须 fail-loud，不得静默通过）。标志 SHALL 只增不改：SHALL NOT 改变任何既有渲染、分支或生产行为。

该接缝为**测试专用**：`initDone` 不被任何生产路径读取。SHALL NOT 因「生产代码未引用」而被当作死代码移除 —— 浏览器回归（见「浏览器回归的就绪屏障」）依赖它区分「静态初始态」与「异步初始化完成态」。依据（issue #226 根因 B）：`init()` 的完成时刻决定初始激活视图，后到的 `showHub()` 会摘掉被测视图的 `active`；缺少该信号时测试只能等一个与被测 fixture 无关的元素，退化为「超时 + 固定等待」。

#### Scenario: 初始化完成后标志置位

- **GIVEN** Web UI 页面加载且 `init()` 正常执行完毕
- **WHEN** 浏览器测试读取 `window.AsterwyndChatTest.initDone`
- **THEN** 该值 SHALL 为 `true`
- **AND** 此时初始激活视图已确定，后续派发 UI 事件 SHALL NOT 被后到的初始化改回

#### Scenario: 初始化未完成时标志不置位

- **GIVEN** Web UI 页面加载但 `init()` 依赖的请求被延迟响应（或 `init()` 失败）
- **WHEN** 浏览器测试在初始化完成前读取 `window.AsterwyndChatTest.initDone`
- **THEN** 该值 SHALL 为 `false`
- **AND** 等待该标志的测试 SHALL 在超过时限后失败，SHALL NOT 因标志被提前置位而误判就绪

### Requirement: 浏览器回归的就绪屏障

Web UI 的浏览器回归测试 SHALL 在派发 UI 事件或触发交互（发送消息、点击节点、断言渲染结果）之前，等待该交互所依赖的异步前置条件**确定就绪**。就绪判据 SHALL 能区分「静态初始态」与「异步初始化完成态」；SHALL NOT 以固定等待（`wait_for_timeout`）或「元素已存在」代替 —— 二者都不能证明异步初始化已完成。

依据（issue #226 诊断）：`chat.js` 的 `init()` 是异步的（依赖多个 fetch），WebSocket 握手亦为异步；负载下其完成时刻漂移，使「元素已存在」与「初始化已完成」之间的窗口打开，测试遂偶发失败。同一诊断实测到两种失效形态：既有的 `_wait_app_ready` 等一个**在该 fixture 中永不出现**的元素（恒退化为超时 + 固定等待），而「等 `.hub-empty` 出现」这类判据因 `index.html` 静态即含该占位而**在 0.02s 误命中**。

#### Scenario: 多标签会话测试等待连接就绪

- **GIVEN** 浏览器回归通过 hub 新建会话标签页，且该标签页的 WebSocket 尚在连接中
- **WHEN** 测试要在该标签页发送消息
- **THEN** 测试 SHALL 先等待该标签页的连接就绪（或等价的会话握手完成信号）
- **AND** 测试 SHALL NOT 在该屏障成立前点击发送
- **AND** 因连接未就绪而发送失败 SHALL NOT 被当作**被测行为**断言
  （**不适用于前置条件断言**：回归测试可以断言「未加屏障时消息发不出」以证明屏障的必要性——
  该断言证明的是缺陷可复现，与被测行为无关）

#### Scenario: Workflow 视图测试等待应用初始化落定

- **GIVEN** 浏览器回归在 Workflow 视图派发 `workflow_started` / `workflow_snapshot` 事件
- **WHEN** 应用自身的异步初始化（`chat.js` 的 `init()`）可能在该派发之后才完成
- **THEN** 测试 SHALL 在派发前等待应用初始化落定，使后到的初始化不会改动画面的激活视图
- **AND** 就绪判据 SHALL 在本测试的 fixture 下真实成立，SHALL NOT 退化为固定等待

#### Scenario: 就绪判据失效可被察觉

- **GIVEN** 某条就绪判据因被测界面变化而不再成立（元素消失、文案改写）
- **WHEN** 运行浏览器回归
- **THEN** 该失效 SHALL 表现为测试失败或有边界的时间上限，SHALL NOT 静默变成「恒真」而继续通过

### Requirement: Web UI 回归复用共享测试 LLM harness

Web server、WebSocket 和浏览器回归 SHALL 能通过共享 fake LLM harness 运行，不依赖真实 API key 或模型输出。真实 API 浏览器 E2E MAY 保留为显式 opt-in 验证。

#### Scenario: WebSocket fake LLM smoke

- **GIVEN** Web app 使用共享 fake LLM harness 创建
- **WHEN** 浏览器或测试客户端通过 WebSocket 发送聊天消息
- **THEN** Web session SHALL 通过真实 SessionManager 和 AgentLoop 运行
- **AND** WebSocket SHALL 返回 run event 和 fake assistant 回复

#### Scenario: Playwright fake LLM browser smoke

- **GIVEN** Playwright 打开使用共享 fake LLM harness 的 Web UI
- **WHEN** 用户发送普通消息
- **THEN** 页面 SHALL 展示 fake assistant 回复
- **AND** 测试 SHALL 不需要真实 API key

#### Scenario: Browser smoke 覆盖控制面基础交互

- **GIVEN** Playwright 打开 Web Chat
- **WHEN** 用户输入 slash command 前缀、执行 `/status`、执行 `/clear` 或切换 mode
- **THEN** 页面 SHALL 展示对应 suggestions、command result、消息清理和 mode 变化
- **AND** 这些控制面操作 SHALL NOT 启动普通 Agent run

### Requirement: Web UI SHALL support tool approval requests

Web UI run SHALL 将需要审批的工具调用暴露为 pending approval request，并关联正确的 session 和 run。用户决定 SHALL 被路由回等待中的 AgentLoop instance，然后工具才能被执行或拒绝。每个 Web session 同一时刻 SHALL 只有一个 pending approval。WebSocket 断开 SHALL NOT 让 pending approval 立即失败；重连后服务端 SHALL 补发该卡片（见「pending 提问与审批跨 WebSocket 连接存活」与「重连补发 pending 交互卡片」）。**群内会话（`kind: room_member`）除外**：群内会话 SHALL NOT 把审批暴露为交互式 pending，而是按 fail-closed 立即可用性判定处理（见「群内会话的交互式 pending 降级」）。（人设单聊会话 `kind: persona_chat` 是用户在场的会话，SHALL NOT 降级，照常暴露 pending。）

#### Scenario: Web 用户批准 pending 工具调用

- **GIVEN** 一个 Web UI session 有 pending approval request
- **AND** 用户批准该请求
- **WHEN** 决定被投递给 AgentLoop
- **THEN** AgentLoop SHALL 执行被批准的工具
- **AND** Web UI SHALL 展示该审批已批准

#### Scenario: Web 用户拒绝 pending 工具调用

- **GIVEN** 一个 Web UI session 有 pending approval request
- **AND** 用户拒绝该请求
- **WHEN** 决定被投递给 AgentLoop
- **THEN** AgentLoop SHALL NOT 执行工具
- **AND** Web UI SHALL 展示该审批已拒绝

#### Scenario: 并发 session 的审批路由互相隔离

- **GIVEN** 两个 Web UI session 都有 pending approval request
- **WHEN** 用户处理其中一个请求
- **THEN** 该决定 SHALL 只恢复匹配的 session/run
- **AND** SHALL NOT 影响其他 session 的 pending approval

#### Scenario: 断连重连后审批仍可作答

- **GIVEN** 一个 Web UI session 有 pending approval request
- **AND** 浏览器 WebSocket 断开后重连同一 session
- **WHEN** 用户在重连后的页面批准该请求
- **THEN** AgentLoop SHALL 执行被批准的工具
- **AND** Web UI SHALL 展示该审批已批准

#### Scenario: 群内会话不暴露交互式审批

- **GIVEN** 一个群内会话（`kind: room_member`）触发了需审批的工具调用
- **WHEN** 该调用到达审批判定点
- **THEN** 系统 SHALL NOT 把该审批暴露为交互式 pending 卡片
- **AND** SHALL 按 fail-closed 立即判定其可用性

### Requirement: Web session 本地持久化与恢复

Web session SHALL 在每次 Agent run 结束后持久化到 `<workspace>/.asterwynd/sessions/<session_id>/`（复用 `SessionStore`，与 CLI 同一存储位置），保存消息、mode、todos、skills 和 system prompt。WebSocket 连接 `GET /ws/<session_id>` SHALL 按 session id 恢复：内存命中则复用；未命中则从持久化快照恢复并推送 `session_resumed` 与 `session_history` 事件；快照不可用才新建 session。刷新/重开页面 SHALL 优先回到原 session，不自动新建。Web UI SHALL 提供显式恢复入口（URL `?session=<id>` 与 `GET /resume`）。恢复会话时若带 `?workspace=` 则用该 workspace 的 store 恢复；未带则按确定顺序（主 workspace → allowlist）搜索。Web 默认 host 绑定策略为 `127.0.0.1`，显式 `--host 0.0.0.0` 才开放局域网访问。

**编码 SHALL 显式且与 locale 无关**：存储层的本地文件 I/O（读与写）SHALL 显式使用 UTF-8，SHALL NOT 依赖进程 locale 的默认编码——在 locale 非 UTF-8 的平台（如 Windows 中文机器的 GBK/cp936）上，依赖默认编码会让含非 ASCII 文本（CJK、emoji、生僻字）的会话**保存失败**。含此类文本的会话 SHALL 能完整往返（写入成功且读回逐字一致）。读取时遇到不可解码的历史脏数据 SHALL 判为「损坏」并如实暴露（见 hub 列表 requirement），SHALL NOT 用替换字符把半损内容当完整会话交付。

#### Scenario: run 结束后自动落盘

- **GIVEN** Web session 完成一次 Agent run
- **WHEN** AgentLoop 结束 run
- **THEN** session 的消息、mode、todos、skills、system prompt SHALL 写入持久化目录

#### Scenario: 进程重启后按 id 恢复

- **GIVEN** 服务端进程重启，本地存在该 session 快照
- **WHEN** 浏览器连接 `/ws/<session_id>`
- **THEN** 服务端 SHALL 从快照恢复 session
- **AND** 前端 SHALL 收到 `session_resumed` 事件与 `session_history` 历史消息

#### Scenario: 刷新页面回到原 session

- **GIVEN** 用户在 Web UI 中已有 session 且本地已记忆该 session id
- **WHEN** 刷新或重开页面
- **THEN** 前端 SHALL 使用记忆的 session id 重连原 session
- **AND** SHALL NOT 自动新建 session

#### Scenario: 显式恢复入口

- **GIVEN** 用户想显式恢复某个 session
- **WHEN** 访问 `/resume?session=<session_id>` 或 `/resume?session=<session_id>&workspace=<path>`
- **THEN** Web UI SHALL 进入指定 session 并展示其历史
- **AND** 指定了 workspace 时 SHALL 使用该 workspace 的 store 恢复

#### Scenario: 未知 session id 回退新建

- **GIVEN** 浏览器连接不存在的 session id 且无快照
- **WHEN** WebSocket 连接建立
- **THEN** 服务端 SHALL 新建 session
- **AND** 前端 SHALL 收到 `session_created` 事件
- **AND** 若连接 URL 携带合法 `?workspace=`，新建的 session SHALL 使用该 workspace

#### Scenario: 含 emoji 与 CJK 的会话完整往返

- **GIVEN** 一条会话的消息里含 emoji（如 `👋`）、中文与生僻字
- **WHEN** 该会话被持久化后再读回
- **THEN** 读回的消息内容 SHALL 与写入前逐字一致
- **AND** SHALL NOT 因字符超出 locale 编码范围而保存失败

#### Scenario: 非 UTF-8 locale 下同样往返成功

- **GIVEN** 进程运行在非 UTF-8 locale（Windows 中文机器的 GBK，或 `LC_ALL=C` 的 ASCII 环境）
- **WHEN** 含非 ASCII 文本的会话被持久化并读回
- **THEN** 结果 SHALL 与 UTF-8 locale 下一致
- **AND** 存储层 SHALL NOT 使用 locale 默认编码（以 `EncodingWarning` 告警断言与静态扫描双重固定）

### Requirement: Web UI 提供 session hub 列表

Web UI SHALL 提供 session 入口页（hub），列出已保存会话并允许按 workspace 切换与新建。hub 通过 `GET /api/workspaces` 获取允许的 workspace 列表，通过 `GET /api/sessions?workspace=<path>` 获取指定 workspace 的会话列表（复用 `SessionStore.list_sessions()` 元数据：session_id、mode、created_at、updated_at、messages）。workspace 不在 allowlist 或路径不存在时 SHALL 返回结构化拒绝（HTTP 403 + `{"error": "workspace_not_allowed"}`）。缺省 `workspace` SHALL 使用主 workspace。**内部会话（人设单聊 `kind: persona_chat` 与群内会话 `kind: room_member`）SHALL NOT 出现在该列表中**（见「内部会话的生命周期保护」）；该过滤 SHALL 由 id 前缀/roster 映射判定，SHALL NOT 依赖读取会话快照，故内部会话快照损坏时也不泄漏进列表。

**单条损坏 SHALL NOT 打掉整个列表**：某条会话的落盘数据不可解码/损坏时，`GET /api/sessions` SHALL 仍返回 200；该条 SHALL 以可区分的降级形态出现在列表里——带 `damaged` 标记与可读 `reason`（`session_id` 取目录名，因为文件不可读时目录名是唯一可信标识）——SHALL NOT 静默消失（「少了几个会话但没人解释」与「不显示 = 没事」是同一种误读）。其余会话的元数据 SHALL 正常返回。（内部会话的损坏条因上述过滤不出现，不属于本条覆盖范围。）

#### Scenario: 获取 workspace 列表

- **GIVEN** Web UI 配置了主 workspace 与 allowlist
- **WHEN** 前端请求 `GET /api/workspaces`
- **THEN** 响应 SHALL 包含主 workspace 与 allowlist 内存在的路径
- **AND** 每个 workspace SHALL 标注是否为主 workspace
- **AND** 每个 workspace SHALL 标注运行期是否存在

#### Scenario: 获取会话列表

- **GIVEN** 主 workspace 下存在已保存会话
- **WHEN** 前端请求 `GET /api/sessions`
- **THEN** 响应 SHALL 返回会话列表，字段含 session_id、mode、created_at、updated_at、messages
- **AND** 列表 SHALL 按 updated_at 倒序

#### Scenario: 未授权 workspace 被拒绝

- **GIVEN** 请求指定了一个不在 allowlist 的 workspace
- **WHEN** 前端请求 `GET /api/sessions?workspace=<path>`
- **THEN** 响应 SHALL 返回 HTTP 403 与结构化错误
- **AND** SHALL NOT 返回任何会话数据

#### Scenario: 单条会话损坏不拖垮列表

- **GIVEN** 存储目录里存在一条不可解码/损坏的会话数据（例如 locale 非 UTF-8 时代写入的脏文件）
- **WHEN** 客户端请求 `GET /api/sessions`
- **THEN** 接口 SHALL 返回 200
- **AND** 该条 SHALL 以 `damaged` 标记 + 可读 `reason` 出现在列表里（`session_id` 取目录名）
- **AND** 其余会话的元数据 SHALL 正常返回

#### Scenario: 内部会话不出现且损坏也不泄漏

- **GIVEN** 一个 workspace 下同时存在一个普通会话（`kind: chat`）与一个人设单聊会话（`kind: persona_chat`）
- **WHEN** 客户端请求 `GET /api/sessions`
- **THEN** 列表 SHALL 只含该普通会话
- **AND** 即使人设单聊会话的快照损坏，它 SHALL NOT 出现在列表中

### Requirement: 新建会话可指定 mode 与 workspace

Web UI SHALL 允许通过 WebSocket 连接参数新建指定 mode 与 workspace 的会话：`GET /ws/new?mode=<mode>&workspace=<path>`。mode SHALL 为 build / read_only / plan / bypass 之一；workspace SHALL 命中 allowlist 且路径存在。非法 mode 或未授权 workspace 时 SHALL 返回结构化 error 事件且不创建 session。`/ws/new` 携带显式参数时 SHALL 跳过 `--resume` 拦截直接新建；仅裸 `/ws/new` 保留 `--resume` 语义。

#### Scenario: 指定 mode 与 workspace 新建会话

- **GIVEN** 用户请求 `/ws/new?mode=plan&workspace=<allowlist 内路径>`
- **WHEN** WebSocket 连接建立
- **THEN** 服务端 SHALL 以 plan mode 与指定 workspace 创建 session
- **AND** 前端 SHALL 收到 `session_created` 事件（含 session_id、mode、workspace）

#### Scenario: 非法 mode 被拒绝

- **GIVEN** 用户请求 `/ws/new?mode=invalid`
- **WHEN** WebSocket 连接建立
- **THEN** 服务端 SHALL 返回 `{"error": "invalid_mode"}` 事件
- **AND** SHALL NOT 创建 session

#### Scenario: 未授权 workspace 被拒绝

- **GIVEN** 用户请求 `/ws/new?workspace=<不在 allowlist 的路径>`
- **WHEN** WebSocket 连接建立
- **THEN** 服务端 SHALL 返回 `{"error": "workspace_not_allowed"}` 事件
- **AND** SHALL NOT 创建 session

### Requirement: session 按 workspace 分区存储与恢复

每个 Web session SHALL 拥有独立的 workspace_root，其持久化目录为 `<workspace>/.asterwynd/sessions/<session_id>/`。不同 workspace 的会话 SHALL 存储在其各自 workspace 目录下。恢复会话时 workspace 显式传入则用该 workspace 的 store；未传时 SHALL 按确定顺序搜索（主 workspace → allowlist 配置序）并返回首个命中。

#### Scenario: 会话归属其创建时的 workspace

- **GIVEN** 会话在 workspace A 下创建并完成一次 run
- **WHEN** AgentLoop 结束 run
- **THEN** 快照 SHALL 写入 `A/.asterwynd/sessions/<session_id>/`
- **AND** 不写入其他 workspace 的目录

#### Scenario: 按 workspace 恢复会话

- **GIVEN** workspace A 下存在会话快照
- **WHEN** 浏览器连接 `/ws/<session_id>?workspace=A`
- **THEN** 服务端 SHALL 从 A 的 store 恢复该 session
- **AND** 前端 SHALL 收到 `session_resumed` 与 `session_history`

#### Scenario: 未带 workspace 恢复时会话归属命中 workspace

- **GIVEN** workspace A 下存在会话快照且未带 workspace 参数
- **WHEN** 浏览器连接 `/ws/<session_id>` 且搜索命中 A 的 store
- **THEN** 恢复的 session SHALL 以 A 为 workspace_root
- **AND** 该 session 后续 run SHALL 仍写入 A 的 store

#### Scenario: 恢复时指定未授权 workspace 被拒

- **GIVEN** 请求 `/ws/<session_id>?workspace=<不在 allowlist 的路径>`
- **WHEN** WebSocket 连接建立
- **THEN** 服务端 SHALL 返回 `{"error": "workspace_not_allowed"}` 事件并关闭连接
- **AND** SHALL NOT 创建或恢复 session

### Requirement: 同一 session 并发发送被拒绝

Web UI SHALL 对同一 session 的并发 Agent run 提供互斥：同一 session 任一时刻 SHALL 至多有一个正在执行的 AgentLoop run，SHALL NOT 并发执行同一 AgentLoop。默认配置（`web.followup_queue_enabled=true`）下，同一 session 已有 run 进行中时新到达的用户消息 SHALL 进入 follow-up 队列并在当前 run 结束后按 FIFO 串行执行（见「Web session 运行中 follow-up 消息排队」）；仅当 `web.followup_queue_enabled=false`（或命令触发 run/`room_member` 等禁用路径）时，新发送 SHALL 被拒绝并返回 `run_in_progress` error 事件。

#### Scenario: 默认配置并发 chat 入队执行

- **GIVEN** 某 session 正在执行一次 run 且队列默认开启
- **WHEN** 该 session 收到新的 `chat` 消息
- **THEN** 服务端 SHALL 将该消息入队并回 `message_queued`（不启动并发 run）
- **AND** 当前 run 结束后 SHALL 启动该消息的 run

#### Scenario: 关闭队列时并发 chat 第二个被拒

- **GIVEN** 配置 `web.followup_queue_enabled=false` 且某 session 正在执行一次 run
- **WHEN** 该 session 收到新的 `chat` 消息
- **THEN** 服务端 SHALL 返回 `run_in_progress` error 事件
- **AND** SHALL NOT 启动第二次 run

### Requirement: Web UI 支持多标签会话

Web UI SHALL 允许同时打开多个会话标签页，每个标签页独立维护 WebSocket 连接、消息历史与运行状态；切换标签页 SHALL 只切换展示，不中断其他标签页的连接与运行状态。前端刷新 SHALL 回到最近使用的会话（localStorage 记忆 session_id 与 workspace），不自动重连全部历史标签。

#### Scenario: 两个标签页并行会话

- **GIVEN** 用户打开两个不同会话的标签页
- **WHEN** 两个标签页分别发送消息
- **THEN** 每个标签页 SHALL 使用各自会话的消息历史与 WebSocket
- **AND** 一方消息与运行状态 SHALL NOT 影响另一方

#### Scenario: 刷新回到最近会话

- **GIVEN** 用户在 Web UI 使用过某会话且本地记忆其 id
- **WHEN** 刷新或重开页面
- **THEN** 前端 SHALL 回到该会话
- **AND** 除最近会话外不自动打开其他标签

### Requirement: Web UI 提供会话删除

Web UI hub SHALL 通过 `DELETE /api/sessions/{session_id}?workspace=<path>` 提供会话删除。删除 SHALL 移除内存中的会话（若在）与指定 workspace store 下的持久化快照；workspace 参数 SHALL 经 allowlist 校验。删除已打开会话时 SHALL 关闭对应标签页。**若 `session_id` 是内部会话（人设单聊 `kind: persona_chat` 或群内会话 `kind: room_member`），该请求 SHALL 被拒绝**，删除 SHALL 只能经人设/房间接口进行（见「内部会话的生命周期保护」与「人设与房间的管理入口」）。

#### Scenario: 删除会话

- **GIVEN** hub 列表中某会话已被删除请求
- **WHEN** 前端调用 `DELETE /api/sessions/<session_id>?workspace=<path>`
- **THEN** 该会话从内存与磁盘快照移除
- **AND** 列表 SHALL 不再展示该会话
- **AND** 若存在打开的同 id 标签页，该标签页 SHALL 被关闭

#### Scenario: 删除冷会话

- **GIVEN** 某会话未在内存中打开（仅存在磁盘快照）
- **WHEN** 前端调用 `DELETE /api/sessions/<session_id>?workspace=<path>`
- **THEN** 服务端 SHALL 按请求 workspace 定位 store 并删除磁盘快照
- **AND** 返回 `{"deleted": true, "session_id": <id>, "workspace": "<resolved>"}`

#### Scenario: 删除时缺 workspace 参数

- **GIVEN** 前端调用 `DELETE /api/sessions/<session_id>`（无 `?workspace=`）
- **WHEN** 发起删除
- **THEN** 响应 SHALL 返回 HTTP 400 与结构化错误
- **AND** SHALL NOT 删除任何快照

#### Scenario: 删除时未授权 workspace 被拒

- **GIVEN** 请求 `DELETE /api/sessions/<session_id>?workspace=<不在 allowlist 的路径>`
- **WHEN** 前端发起删除
- **THEN** 响应 SHALL 返回 HTTP 403 与结构化错误
- **AND** SHALL NOT 删除任何快照

#### Scenario: 内部会话不可经会话删除接口删除

- **GIVEN** 一个人设单聊会话的内部 id
- **WHEN** 前端调用 `DELETE /api/sessions/<内部 id>?workspace=<path>`
- **THEN** 响应 SHALL 被拒绝
- **AND** 该会话快照 SHALL NOT 被删除

### Requirement: workflow 运行态流程图视图

Web UI SHALL 在模型触发多 Agent 流程（`StartWorkflow`/`RunWorkflow` 驱动的 workflow execution）时自动显示一个 Workflow 视图，SHALL 显示 workflow 的所有节点与边。该视图 SHALL 是用户态能力，SHALL NOT 受 debug 模式门禁约束。

#### Scenario: workflow 启动自动显示图

- **GIVEN** 模型调用 `StartWorkflow` 启动一个 workflow
- **WHEN** `workflow_started` 事件到达前端
- **THEN** Web UI SHALL 自动打开 Workflow 视图
- **AND** SHALL 显示该 workflow 的节点与边

#### Scenario: 模板入口驱动的图同样显示

- **GIVEN** 模型调用 `RunWorkflow(template=…)` 驱动一张内置模板图
- **WHEN** `workflow_started` 事件到达前端
- **THEN** Web UI SHALL 自动打开 Workflow 视图并显示该图
- **AND** `RunPattern` SHALL NOT 再作为触发来源出现（该工具已退役）

### Requirement: workflow 图快照

scheduler SHALL 提供 `workflow_graph_snapshot()`，返回完整运行期图（nodes + edges + 每节点 status + 每边 status）。该快照 SHALL 基于运行期 `ExecutionPlan`（含自动插层 + foreach 展开），SHALL NOT 改变现有 `_envelope`/`parent_envelope` 的父 Agent 数据契约。快照 SHALL 显式挑选字段（节点不含 `subagent_ids`/`slots`/`raw`，边只含结构字段），SHALL NOT 复用 `NodeState.to_dict()` 直出或整包复用 `_envelope`。

快照 SHALL 额外包含供可读性展示的加法字段：节点 `reason`（**在投影层**截断到与 `summary` 同口径的 bounded 上限；`state.reason` 本体 SHALL NOT 改变，它是 `_envelope` 的字段）、节点 `task`、图级 `started_at`/`finished_at`（**无值统一为 `null`**——构造期哨兵 `0.0` SHALL NOT 直出，否则前端会渲染成 epoch 0）、图级 `budget`、`kind == "foreach"` 节点的 `item_states`/`items_running`/`items_completed`/`items_failed`、以及节点级 `failure_count`（本 run 执行 trace 里的失败步骤数，**三态**：`null` = 没有可用 trace、`0` = 已检查且零失败、`N` = N 条失败；它是**有界整数**，证据正文在 transcript 载荷的`failure_evidence` 里，快照 SHALL NOT 携带证据列表）。既有字段的语义 SHALL NOT 改变。

节点状态 SHALL 支持「**已派发但仍在等执行 slot**」的投影态 `queued`：该值 SHALL 只在图投影层按 run record 的 `status` 派生，SHALL NOT 写入 `NodeState.status`（后者参与调度器收敛判断）。

#### Scenario: 快照包含边与状态

- **GIVEN** 一个运行中的 workflow
- **WHEN** 调用 `workflow_graph_snapshot()`
- **THEN** 返回 SHALL 含 nodes（每节点 status）
- **AND** SHALL 含 edges（每边 status）

#### Scenario: 快照加法字段 bounded

- **GIVEN** 一个节点带超长错误文本的 workflow
- **WHEN** 调用 `workflow_graph_snapshot()`
- **THEN** 节点 `reason` SHALL 被截断到 bounded 上限
- **AND** 快照 SHALL NOT 出现 `subagent_ids`/`slots`/`raw` 等随规模膨胀的字段
- **AND** `_envelope`/`parent_envelope` 契约 SHALL NOT 漂移

#### Scenario: 排队与在跑可区分

- **GIVEN** 一个节点已派发但底层 run 仍在排队等执行 slot
- **WHEN** 调用 `workflow_graph_snapshot()`
- **THEN** 该节点在图上的状态 SHALL 为 `queued`
- **AND** `NodeState.status` SHALL NOT 被写成 `queued`

### Requirement: 节点与边状态高亮

前端 SHALL 按状态高亮节点（pending 灰 / started 蓝 / completed 绿 / failed 红 / cancelled 深灰 / blocked 黄 / budget_exceeded 橙 / skipped 冷灰蓝）。边 SHALL 按状态高亮（inactive / ready / active / passed / blocked / **satisfied**）。route 控制边 SHALL 单列表达（`kind: "control"`），SHALL 只高亮 `targets` 中实际选中的出口。

**边 `satisfied`（依赖已满足但产出未被消费）**：scheduler SHALL 对「`required` 边 + 未被下游消费 + 源 `completed` + 目标已越过 `pending`」判定为 `satisfied`，SHALL NOT 落 `inactive` 兜底。该档表达「这条边确实门控了下游派发，但上游产出没有流过去」——纯顺序依赖（如 foreach 用字面 `items` 而不读 source 产出）SHALL NOT 显示为「没有参与」。`passed` 的语义 SHALL NOT 改变（仍是「上游产出被下游读取」）。

`satisfied` SHALL 与 `inactive`、`passed` 在**非颜色维度**上可分辨（明度差 + 线宽差 + 有无流向箭头），SHALL NOT 仅靠色相区分。目标为 `skipped`（route 未选中）的边 SHALL NOT 判定为 `satisfied`（该边从未门控派发）。

#### Scenario: 节点状态高亮

- **GIVEN** 一个 workflow 有 completed、started、pending 三种状态的节点
- **WHEN** 前端渲染快照
- **THEN** 三种节点 SHALL 分别显示绿色、蓝色、灰色
- **AND** SHALL 直观区分运行状态

#### Scenario: route 分支高亮

- **GIVEN** 一个 route 节点命中某条分支
- **WHEN** 前端渲染快照
- **THEN** SHALL 只高亮该 route 选中的出口控制边
- **AND** 未选中的分支 SHALL 保持 inactive

#### Scenario: 动态 foreach 读取上游产出记 passed

- **GIVEN** 一个 `foreach` 节点以 `source`/`source_field` 从上游节点的产出里解析展开项（**确实读了**上游产出）
- **WHEN** 渲染该数据边
- **THEN** 该边 SHALL 判定为 `passed`，SHALL NOT 判定为 `satisfied`

#### Scenario: 纯门控边不显示为死线

- **GIVEN** 一条 `required` 数据边，其源节点 `completed`、目标节点已因该依赖被放行并越过 `pending`，但目标**没有读取**源的产出（例如 foreach 使用字面 `items`）
- **WHEN** 渲染该边
- **THEN** 该边 SHALL 判定为 `satisfied`，SHALL NOT 判定为 `inactive`
- **AND** SHALL 与「数据被读取」的 `passed` 边在视觉上可分辨

#### Scenario: 未被消费且无门控作用的边仍是 inactive

- **GIVEN** 一条 `required: false` 的边，下游未读取其产出
- **WHEN** 渲染该边
- **THEN** 该边 SHALL 保持 `inactive`（该边从未门控派发，未消费就是真的无关）

#### Scenario: 未选中目标的数据边不染绿

- **GIVEN** 一条 `required` 数据边，其源 `completed`，目标因 route 未选中而 `skipped`
- **WHEN** 渲染该边
- **THEN** 该边 SHALL 保持 `inactive`（决定目标不跑的是控制边，不是这条数据边）
- **AND** SHALL NOT 判定为 `satisfied`

#### Scenario: 等待消费仍是 ready

- **GIVEN** 一条 `required` 边，其源 `completed` 但目标仍为 `pending`
- **WHEN** 渲染该边
- **THEN** 该边 SHALL 判定为 `ready`（等待下游消费的**进行中**态），SHALL NOT 判定为 `satisfied`

### Requirement: workflow 事件通道

WebSocket SHALL 支持 `workflow_started` 与 `workflow_snapshot` 事件。`DeclareWorkflow` SHALL NOT 触发 `workflow_started`（只声明不启动）。断线重连后 SHALL 从 workflow 注册表补发当前快照。

`workflow_started` 的触发点 SHALL 在 `scheduler.run()` 的启动 hook（`agent/subagent/scheduler.py` 的 `_record_event("workflow_started")` 处），SHALL NOT 依赖 `StartWorkflowTool`/`RunWorkflowTool` 的工具层发事件（工具只持有 manager，拿不到 session 事件 sink）。

事件出口 SHALL 是 session 级、跨 run 存活的 sender（`StartWorkflow(wait=false)` 的后台图在父 run 结束后仍 SHALL 能推送快照）。快照推送 SHALL 按时间窗合并（同一 workflow 保留最新一帧，终态立即发送）。

快照推送失败（例如 ws 已断开）SHALL NOT 影响 workflow 的执行状态或节点终态。

#### Scenario: 断线重连恢复快照

- **GIVEN** 一个 workflow 运行中、前端 ws 断线后重连
- **WHEN** 重连完成
- **THEN** 服务端 SHALL 补发当前 workflow 快照（当前 running + 最近 5 张终态，按 `started` 过滤掉仅声明未启动的图）
- **AND** 前端 SHALL 恢复图状态

### Requirement: workflow 图跨端适配

Workflow 视图 SHALL 在桌面（>720px）显示横向 DAG（左→右）、在手机/平板（≤720px）显示纵向 DAG（上→下）。SHALL 支持 pinch 缩放 + pan 平移。50–200 节点 SHALL 折叠 foreach/自动插层（折叠组聚合状态）。

折叠组的展开/收起 SHALL 由**节点详情面板**承担（不再由「点击节点」承担，也不在节点上单独画控件）：点击节点 SHALL 一律打开节点详情面板（见「workflow 节点详情面板」），面板 SHALL 为折叠组组长提供「展开成员 / 收起成员」动作。`max_nodes` 超限 SHALL 表现为「声明期被拒（无图）/ 运行期 `status == "graph_recursion_exceeded"` + `diagnostics`」两种，前端 SHALL NOT 依赖 `nodes.length > 200` 判断超限，也不存在「渲染一张 >200 节点的图再截断」的路径；超限时 SHALL 仍然绘制图并在画布上方叠加告警条（告警条 SHALL 含 `diagnostics.current_nodes` 与 `steps`）。

分层布局、状态映射与折叠归类 SHALL 与 DOM 解耦为可单独测试的纯函数。

#### Scenario: 手机端纵向布局

- **GIVEN** 一个 ≤720px 视口的移动端
- **WHEN** 渲染 workflow 图
- **THEN** SHALL 显示纵向 DAG（根在上、叶在下）
- **AND** SHALL 支持 pinch 缩放与 pan 平移

#### Scenario: 折叠组展开与节点点击语义分离

- **GIVEN** 一个折叠的 foreach 容器节点
- **WHEN** 用户点击该节点
- **THEN** SHALL 打开节点详情面板
- **AND** SHALL NOT 因此展开/收起该折叠组（展开由详情面板中的动作承担）

#### Scenario: 图超限时仍可见

- **GIVEN** 一张运行期超限的图（`status == "graph_recursion_exceeded"`）
- **WHEN** 前端渲染该快照
- **THEN** SHALL 绘制图并在画布上方显示告警条
- **AND** 告警条 SHALL 给出超限原因、超限时仍就绪的节点与已跑 superstep 数

### Requirement: workflow 图图例

Workflow 视图 SHALL 提供常驻可折叠的图例（legend），说明节点类型（`S` subagent / `F` foreach / `R` route / `A` aggregate）、节点状态八档、边状态**六档**与 channel 线型语义。图例 SHALL 在桌面（>720px）默认展开、在手机（≤720px）默认折叠。图例每条目 SHALL 包含人话解释（而非仅状态词）。图例内容 SHALL 与状态词表（颜色/线型/代号/状态名）同源生成。

#### Scenario: 手机端图例可折叠且可见

- **GIVEN** 一个 ≤720px 视口的移动端打开 Workflow 视图
- **WHEN** 图渲染完成
- **THEN** SHALL 显示一行折叠态图例入口（`图例 ▾`）
- **AND** 点击后 SHALL 展开显示节点类型、状态、边状态的完整图例

#### Scenario: 图例与状态词表同源

- **GIVEN** 状态词表（`NODE_COLORS`/`NODE_LABELS`/`EDGE_STYLES`/`KIND_GLYPHS`）发生变化
- **WHEN** 重建图例内容
- **THEN** 图例条目 SHALL 自动反映新词表，SHALL NOT 出现图例与图不一致

#### Scenario: 图例覆盖六档边状态

- **GIVEN** 边状态词表为六档（inactive / ready / active / passed / blocked / satisfied）
- **WHEN** 构建图例内容
- **THEN** 图例 SHALL 含全部六档，SHALL NOT 遗漏 `satisfied`
- **AND** 每档 SHALL 带人话解释（`satisfied` 的解释 SHALL 说明「依赖已满足但产出未被读取」）

### Requirement: workflow 未选中分支状态（skipped）

scheduler 对「只被 route 控制边门控、且没有任何 route 选中它的未派发节点」SHALL 标记为 `skipped`（未选中），SHALL NOT 标记为 `blocked`（被上游连累）。若节点同时满足「被上游失败/取消/受阻连累」与「未被选中」，SHALL 优先记 `blocked`。`skipped` SHALL 是良性终态（不使整图 failed），SHALL 进独立计数桶。

「是否被选中」的判据 SHALL 同时满足以下两条，缺一不可：

1. **控制激活信号为负**：`_has_control_incoming` 且 `activations <= 0`；
2. **已完成控制源的本次选中出口不含本节点**：对每条控制入边，源头 route 已 `completed` 时，本节点 id SHALL NOT 出现在该 route 的 `targets` 中。

条件 2 是必需的：`activations` 会被子树复位（`_reset_subtree`）清零，而回边场景下 route 可能**已经选中并派发过**本节点，仅凭 `activations <= 0` 会把「选过、也跑过」的节点报成 `route did not select this branch`——**用户读到的是假话**。`targets` 是「选没选它」的权威信号（它受发起者豁免保护，不被回边复位清空）。该判据 SHALL NOT 引入新的记账字段（只读既有 `targets`）。

前端 SHALL 用与 `blocked` 明显区分的编码表达 `skipped`（冷灰蓝 + 虚边框 + `—` 角标 + 状态词），图例 SHALL 说明「未选中：条件判断没走这条分支」。

#### Scenario: 未选中的 route 分支记为 skipped

- **GIVEN** 一个 route 节点命中 `APPROVED` 出口，`DEFAULT` 出口的下游节点未被激活
- **WHEN** workflow 正常完成
- **THEN** `DEFAULT` 下游节点 SHALL 标记为 `skipped`，SHALL NOT 标记为 `blocked`
- **AND** 前端 SHALL 以「未选中」语义（非失败、非受阻）展示该节点

#### Scenario: 控制它的 route 从未运行时不报 skipped

- **GIVEN** 一个节点 T 只被 route R 的控制边门控，而 R 自身因某个**未满足的 required 数据依赖**从未运行（R 最终为 `blocked`）
- **WHEN** workflow 收尾
- **THEN** T SHALL 标记为 `blocked`（真因是「R 没跑」，不是「R 没选它」）
- **AND** SHALL NOT 标记为 `skipped`（否则用户读到「条件没走这条」这句假话）

#### Scenario: 被上游连累优先于未选中

- **GIVEN** 一个节点既未被 route 选中，其数据上游又已 `failed`/`cancelled`/`blocked`
- **WHEN** workflow 收尾
- **THEN** 该节点 SHALL 标记为 `blocked`（反映真实阻塞原因），SHALL NOT 标记为 `skipped`

#### Scenario: 被选中且已执行过的节点不得因复位被报 skipped

- **GIVEN** 一张含数据边回边的图：`route` 节点已 `completed` 且其 `targets` 含节点 T，T 因此被派发并执行过；随后子树复位把 T 的 `activations` 清零
- **WHEN** workflow 收尾
- **THEN** T SHALL NOT 被标记为 `skipped`
- **AND** T 的因由 SHALL NOT 为 `route did not select this branch`（route 确实选中了它）

### Requirement: route 数据入边的消费记账

scheduler SHALL 在 route 节点读取数据上游产出（`_route_verdict`）处记录该数据入边已被消费，使该边的状态 SHALL 判定为 `passed`（而非 `inactive`）。记账 SHALL 与既有 per-edge 记账同构（旁加，`_mark_consumed` 本体不改），SHALL NOT 改变 `_consumed_run_ids` 基数或 C5 的 `useful_runs`/`redundancy` 口径。

#### Scenario: route 的上游数据边显示为已消费

- **GIVEN** 一个 route 节点读取了已完成上游节点的产出并据此判定
- **WHEN** 渲染该 route 的数据入边
- **THEN** 该边 SHALL 判定为 `passed`，SHALL NOT 落到 `inactive` 兜底

### Requirement: workflow 图级终态区分「有失败」

scheduler SHALL 在图收敛时按**实际执行结果**区分图级终态，判据按以下优先级（先命中先返回）：

1. 存在**任何**节点 `failed` 且**至少一个**节点 `completed` → `completed_with_failures`
2. **至少一个**节点 `completed` 且无节点 `failed` → `completed`
3. **零**节点 `completed` 且存在节点 `failed` → `failed`
4. **零**节点 `completed` 且**零**节点 `failed`（图根本没跑起来——入口互等 / 全部被挡）→ `stalled`

`completed` SHALL NOT 用于「零节点成功」的收敛：图说「完成」而实际什么都没跑，会让用户不去排查，并让外部消费方（`GetWorkflow` / benchmark / CI）把「图根本没跑起来」判为通过。

`stalled` SHALL 表达「图收敛时没有任何节点成功执行」。`stalled` 对**所有消费方**的语义 SHALL 为**非成功**：消费方 SHALL NOT 用「`status == "failed"` 才算失败」判定整图结果（该写法会把 `stalled` 悄悄算成成功，等于换一种骗法）；判「通过」的消费方 SHALL 要求 `status == "completed"`。`stalled` SHALL NOT 使整图算作 `failed`（二者对用户的行动指引不同：`failed` 指向「哪个节点失败了」，`stalled` 指向「为什么一个都没跑」）。

`completed` 的计数口径 SHALL 为 `status == "completed"` 的**节点**数，SHALL NOT 计入 `skipped`（未选中 ≠ 跑成功），也 SHALL NOT 与快照的 `completed` 计数（来自 `_unit_counts()['completed_units']`，是 `_logical_units` 口径——`foreach` 容器按展开项数计）混用；二者**不同源**。

`budget_exceeded` / `cancelled` / `graph_recursion_exceeded` SHALL 优先于以上四档（预算停与取消是更强的停止原因），SHALL NOT 被 `stalled` 覆盖。

终态集合的**三个副本** SHALL 保持集合相等：

- scheduler 侧 `_SNAPSHOT_TERMINAL_STATUSES`（`agent/subagent/scheduler.py`）
- 前端 `web/static/workflow.js` 的 `TERMINAL_STATUSES`（`pruneGraphs` 的消费方）
- 前端 `web/static/workflow_graph.js` 的 `isGraphTerminal()`（`graphTabMeta` 的计时判据）

任一副本缺失该档，图会被当成 running、永不进入 tab 淘汰池、每次 ws 重连都被补发。

#### Scenario: 有节点失败的图不再报 completed

- **GIVEN** 一张图中某个节点 `failed`，其余节点正常收敛
- **WHEN** workflow 收敛
- **THEN** 图级 status SHALL 为 `completed_with_failures`，SHALL NOT 为 `completed`
- **AND** 视图头 / tab 徽标 SHALL 明确标示「有失败」，SHALL NOT 只显示成功语义

#### Scenario: 全部成功的图仍是 completed

- **GIVEN** 一张图所有节点都 `completed`
- **WHEN** workflow 收敛
- **THEN** 图级 status SHALL 为 `completed`

#### Scenario: 零节点成功的图不得报 completed

- **GIVEN** 一张图的所有节点都未成功（如 `route` 回边的入口互等导致全部 `blocked`，或节点全被上游挡住）
- **WHEN** workflow 收敛且没有任何节点 `completed`
- **THEN** 图级 status SHALL NOT 为 `completed`
- **AND** 无节点 `failed` 时 SHALL 为 `stalled`；有节点 `failed` 时 SHALL 为 `failed`

#### Scenario: stalled 与 budget_exceeded 的优先级

- **GIVEN** 一张图既零节点成功、又因预算耗尽而停
- **WHEN** workflow 收敛
- **THEN** 图级 status SHALL 为 `budget_exceeded`（更强的停止原因）

#### Scenario: stalled 的视觉与文案可分辨

- **GIVEN** 一张图收敛为 `stalled`
- **WHEN** 用户在 tab 与图上查看该图
- **THEN** 前端 SHALL 以与 `completed`（绿）和 `budget_exceeded`（橙）均可分辨的编码表达它
- **AND** tab 徽标 SHALL 显示「停滞（无节点完成）」，图例 SHALL 说明「图收敛时没有任何节点成功执行」
- **AND** 该图 SHALL 立即进入终态 tab 淘汰池（三个副本同步），SHALL NOT 被当成 running

### Requirement: workflow 节点异常态语义表达

Workflow 视图 SHALL NOT 仅靠颜色区分节点状态。非成功状态（`failed` / `blocked` / `budget_exceeded` / `cancelled`）SHALL 至少以颜色 + 形状/角标 + 状态词三重编码表达。视图 SHALL 为异常节点提供「为什么是这个状态」的因果说明（如 `blocked` 指明被哪个上游失败挡住、`budget_exceeded` 指明预算维度）。因果说明 SHALL 可在节点上或详情面板中看到，SHALL NOT 仅依赖在移动端不显示的 `<svg:title>`。

节点因由 SHALL 指向该节点**未执行或未成功的真实成因**，SHALL NOT 用一句无区分度的兜底文案覆盖多种成因。至少 SHALL 区分：

- **图级闸门触发**（`max_routes` / `recursion_limit` / `max_nodes` / `max_runs`）：因由 SHALL 含闸门名与被牵连的事实（例：`图级闸门 max_routes 触发（…超过上限 2），本节点未派发`）
- **入边互相等待**（无图级闸门，节点因入边永远不就绪而未派发）：因由 SHALL 说明是「入边互等/永远未就绪」，SHALL NOT 表达为「工作流提前结束」——后者读起来像外部原因、被动受牵连，而真实成因是结构性的

注入的图级诊断文本 SHALL bounded（与 `summary` 同口径截断）。`state.reason` 本体的语义 SHALL NOT 改变（它是 `_envelope` 的字段，被截断的投影只发生在出口层）。

**用户可见性**：上述因由 SHALL 真正出现在用户看到的那句话里。前端因果合成（`explainNode()`）对 `blocked` 节点的取因顺序 SHALL 让**节点自身的具体因由**（含图级闸门信息的 `reason`）优先于泛化的图级停止文案（如「流程因图超限被停止，该节点没来得及执行」）；具体因由缺失时才 SHALL 回退到泛化文案。「后端写了但因前端优先级遮蔽而用户看不到」SHALL NOT 被视为满足本 Requirement。

#### Scenario: 区分 failed 与 blocked

- **GIVEN** 一张图同时存在 `failed`（红）与 `blocked`（黄）节点
- **WHEN** 用户查看该图（含色觉障碍或灰度屏场景）
- **THEN** 两者 SHALL 通过形状/角标或状态词区分，SHALL NOT 仅靠色相
- **AND** `blocked` 节点 SHALL 指明其被上游失败挡住或预算/流程原因未执行

#### Scenario: 预算超限节点的因果

- **GIVEN** 一个 foreach workflow 触发预算超限，图中出现 `failed`/`blocked`/`budget_exceeded` 混合状态
- **WHEN** 用户查看这些异常节点
- **THEN** 每个异常节点 SHALL 显示对应的人话因果（自身失败原因 / 被上游挡住 / 预算超限）
- **AND** 用户 SHALL 能分清「自己失败」「被挡住没跑」「预算停下」三种语义

#### Scenario: 图级闸门停下时节点因由说明真因

- **GIVEN** 一张图因 `max_routes` 闸门而停（`diagnostics.reason == "max_routes"`）
- **WHEN** 用户查看被牵连节点（含详情面板与节点上的因果说明）
- **THEN** 用户看到的因由 SHALL 指明是图级闸门 `max_routes` 导致未派发，SHALL NOT 仅为「workflow ended before the node became ready」或泛化的「流程因图超限被停止」

#### Scenario: 无图级闸门的死锁也要说明真因

- **GIVEN** 一张图因 `route` 回边的入口互等而死锁（**无任何图级闸门触发**、`diagnostics` 为空）
- **WHEN** 用户查看该节点的因由
- **THEN** 因由 SHALL 说明是「入边互相等待、永远未就绪」，SHALL NOT 仅为「workflow ended before the node became ready」

### Requirement: workflow 节点详情面板

Workflow 视图 SHALL 支持点击任意节点打开节点详情面板。详情 SHALL 包含该节点的 id、kind、status、因果说明、起止/耗时、runs 次数、task 与产出 summary。面板 SHALL 在桌面（>720px）以右侧抽屉、在手机（≤720px）以底部抽屉呈现（同一 DOM，按断点切换）。面板 SHALL 提供 `role="dialog"` + `aria-modal` + focus trap + Esc/遮罩/关闭按钮三种关闭方式，开合 SHALL NOT 改变图的 viewBox。点击节点的语义 SHALL 与折叠组展开/收起分离（见「workflow 图跨端适配」的 MODIFIED 口径）。

#### Scenario: 点节点打开详情

- **GIVEN** 一张已渲染的 workflow 图
- **WHEN** 用户点击任意非容器节点
- **THEN** SHALL 打开该节点的详情面板并显示其状态、因果说明与元信息
- **AND** 桌面端 SHALL 从右侧滑入、手机端 SHALL 从底部滑入

### Requirement: workflow 节点 transcript 只读接口

Web 服务 SHALL 提供只读接口 `GET /api/sessions/{session_id}/workflows/{workflow_id}/nodes/{node_id}/transcript`，复用 `SubAgentManager.inspect_transcript()`，按节点的**对话形态**返回三态之一：`single`（1 个对应 subagent：`subagent` / `aggregate(strategy="llm")` / 自动插层聚合）、`candidates`（foreach 容器，N 个展开项）、`none`（`route` / `aggregate(strategy="collect")` / 从未派发的节点——这些节点不产生 run）。接口 SHALL bounded（条数上限 + 单条内容截断 + 候选集分页上限），SHALL 默认排除工具结果。接口 SHALL NOT 调用 LLM、写盘或改变 workflow 执行状态。

`candidates` 的候选集 SHALL 以 index 空间（`item_states`）为索引源且保持完整，SHALL NOT 依赖可能稀疏的 `subagent_ids`；每条候选 SHALL 含 `index`/`subagent_id`/`run_id`/`status`/`task`/`reason`/`summary`。三个形态 SHALL 返回 scheduler 侧 `reason` 的**全文**（附 `reason_truncated` 布尔标志——前端比长度会把恰好等于上限的 reason 误判成已截断）。

#### Scenario: 读取单 subagent 节点的 transcript

- **GIVEN** 一个已执行、恰好对应 1 个 subagent 的节点（普通节点 / LLM 聚合 / 自动插层聚合）
- **WHEN** 请求该节点 transcript
- **THEN** SHALL 返回 `kind: "single"` 与该节点的 messages（bounded）与 `truncated` 标志
- **AND** SHALL NOT 触发任何 LLM 调用或状态变更

#### Scenario: foreach 容器返回候选集

- **GIVEN** 一个 foreach 容器节点（N 个展开项各自独立 subagent，且 N>1）
- **WHEN** 请求该节点 transcript
- **THEN** SHALL 返回 `kind: "candidates"` 与至多 `limit` 条候选（每条含 `index`/`subagent_id`/`run_id`/`status`/`task`/`reason`/`summary`），附 `total`/`has_more`
- **AND** 用户点某一项后 SHALL 能按该项的 `subagent_id` 取到该项自己的 transcript，SHALL NOT 混入同容器其它项的 messages
- **AND** 被取消/失败的展开项 SHALL 仍出现在候选集里

#### Scenario: 不产生 run 的节点优雅降级

- **GIVEN** 一个 `route` 节点、一个 `strategy="collect"` 的聚合节点，或一个从未派发的 `pending`/`blocked` 节点
- **WHEN** 请求该节点 transcript
- **THEN** SHALL 返回 `kind: "none"` 与结构化说明（route 附命中标签与选中出口、collect 附合并产出、未派发节点说明未执行）
- **AND** SHALL NOT 编造 transcript

前端 SHALL 在切到「对话」tab 时才请求（懒加载），SHALL 按**定死的刷新节律**按需重取：节点在运行中时按节律周期重取，用户暂停后 SHALL NOT 自动重取（**暂停优先于补取**：暂停期间连终态补取也 SHALL NOT 发生）。**节点到达终态后 SHALL NOT 再周期性重取**，但**若最后一次取数发生在该节点到达终态之前，SHALL 补取一次**（终态补取）——否则运行期抓到的那一帧会被永久缓存，「跑完后对话停在半途」且该 run 的失败证据一并不可见。补取判据 SHALL 基于「取数时记录的节点状态」而不是「是否曾经取过数」，且补取后 SHALL NOT 再次触发（终态帧只补一次）；取数时状态**未记录**时按「非终态」处理（允许一次补取，且同样自收敛）。对话区 SHALL 提供**暂停/继续实时更新**与**手动刷新**两个动作；手动刷新 SHALL 绕过缓存重新取数、SHALL NOT 改变暂停状态、也 SHALL NOT 影响其它节点的缓存。transcript 的渲染 SHALL 按行聚簇做 UI 虚拟化（SHALL NOT 按行建 DOM）。

#### Scenario: 对话内容的刷新与暂停

- **GIVEN** 一个仍在运行的节点，用户已切到该节点的「对话」tab
- **WHEN** 达到刷新节律
- **THEN** SHALL 重取该节点的 transcript
- **AND** 用户点「暂停实时更新」后 SHALL NOT 再自动重取

#### Scenario: 运行中取过数、随后节点到终态

- **GIVEN** 用户在节点仍在运行时切到「对话」tab（此时已取数一次，载荷是运行中的快照）
- **WHEN** 该节点到达终态（快照状态变为终态）
- **THEN** 前端 SHALL **补取一次** transcript，使用户看到完整对话与终态失败证据
- **AND** 补取后 SHALL NOT 再周期性重取（终态帧只补一次：再来一张终态快照也 SHALL NOT 再发请求）
- **AND** 若最后一次取数本身已发生在终态之后，则 SHALL NOT 补取

#### Scenario: 暂停期间到达终态

- **GIVEN** 用户已点「暂停实时更新」，且手上这一帧取自运行期
- **WHEN** 该节点到达终态（抽屉可能因快照重绘）
- **THEN** 前端 SHALL NOT 自动取数（暂停优先于终态补取），面板保持用户正在读的那一帧
- **AND** 用户随后点「继续实时更新」或「刷新」时，SHALL 立即取到终态帧（「继续」= 现在就跟上，SHALL NOT 让用户再等一个刷新节律）

#### Scenario: 手动刷新绕过缓存

- **GIVEN** 某节点的「对话」tab 已渲染（缓存中存在一帧载荷）
- **WHEN** 用户点该区的「刷新」动作
- **THEN** 前端 SHALL 忽略缓存重新取数并按新载荷重绘
- **AND** 该动作 SHALL NOT 改变暂停状态，也 SHALL NOT 影响其它节点的缓存

### Requirement: workflow 节点失败证据只读投影

Web 服务的 workflow 节点 transcript 只读接口 SHALL 在同一个载荷中以键名 `failure_evidence` 提供该 run 的**失败证据**投影（bounded）——`candidates` 容器形态下该键 SHALL 挂在**每个候选**上而不是容器顶层（容器没有单一的 run，见下方该 Scenario），数据来源 SHALL 是该 run 的执行 trace（`run.trace.steps`）中 `status` 不为 `ok` 的 `tool_result` step 与全部 `llm_error` step；该投影 SHALL NOT 新增采集、SHALL NOT 调用 LLM、SHALL NOT 写盘或改变 workflow 执行状态。

`failure_evidence` SHALL 含 `state`（节点级状态枚举）、`total`（**真实失败总数**，不是返回条数）、`truncated`（布尔，`total` 是否大于返回条数）、`message`（可读原因文案）与 `items`（条目列表）。

`state` 的取值集合 SHALL 为且仅为：`present`、`clean`、`running`、`empty_trace`、`no_trace`、`unavailable`、`not_applicable`。该枚举 SHALL NOT 把「没有 trace」与「trace 里没有失败步骤」折叠成同一个取值——用户在后者可以放心，在前者不能；`not_applicable`（结构上不可能产生 run）SHALL NOT 与 `unavailable`（本该有 run 但取不到）折叠。

`items` 的每条 SHALL 含 `type`（`tool_result` 或 `llm_error`）、`step`（trace 步骤序号）、`status`、`error_type`、`tool_name`（`llm_error` 条目为 `null`）、`text_truncated`（布尔），并按条目类型二选一携带文本：`tool_result` 条目 SHALL 用 `observation`，`llm_error` 条目 SHALL 用 `message`。`llm_error` 的 trace step 不携带 `status` 字段，其条目 `status` SHALL 由投影固定为 `"error"`。

投影 SHALL bounded：`items` 只含**最近** `N` 条失败条目（按 trace 步骤序号），且每条的可变长文本 SHALL 不超过节点 transcript 的单条内容上限（`content_limit`），超出 SHALL 置 `text_truncated` 为 `true` 并把文本截到该上限。「是否被截断」SHALL 由 `truncated` 标量给出，使调用方不必靠长度比较推断。

被截断或不可用时 SHALL 给出**可读的原因文案**（`message`），SHALL NOT 只给空列表或 `null`。

该投影 SHALL NOT 改变前端取数时机：前端 SHALL 保持「切到『对话』tab 才请求该载荷」的懒加载行为。

#### Scenario: run 完成但中途有工具失败

- **GIVEN** 某个 subagent run 已到终态 `completed`，其 trace 中存在 `status` 为 `error` 的 `tool_result` step（例如一次失败的 `Bash`）
- **WHEN** 请求该节点的 transcript
- **THEN** 载荷 SHALL 携带 `failure_evidence`，其 `state` SHALL 为 `present`
- **AND** 每条条目 SHALL 至少包含 `tool_name`、`step`、`status` 与 `error_type`
- **AND** 条目的变长文本 SHALL 不超过单条内容上限，超出时 SHALL 置 `text_truncated` 为 `true`

#### Scenario: trace 存在且没有任何失败步骤

- **GIVEN** run 已到终态，其 trace 存在且 `steps` 非空，但没有任何 `status` 不为 `ok` 的 `tool_result`、也没有 `llm_error`
- **WHEN** 请求该节点的 transcript
- **THEN** `state` SHALL 为 `clean`（「已检查、未发现失败」），SHALL NOT 为 `no_trace`
- **AND** `items` SHALL 为空，且 SHALL 带一个说清「已检查过」的 `message`

#### Scenario: run 仍在运行

- **GIVEN** run 尚未到终态（trace 按设计只在终态写入）
- **WHEN** 请求该节点的 transcript
- **THEN** `state` SHALL 为 `running`（「运行中，尚无失败证据」），SHALL NOT 为 `clean`
- **AND** SHALL NOT 因 trace 为 `None` 而报 `no_trace`

#### Scenario: run 到终态但从未记录 trace

- **GIVEN** run 已到终态，且 `run.trace` 为 `None`
- **WHEN** 请求该节点的 transcript
- **THEN** `state` SHALL 为 `no_trace`（「未记录执行 trace」），SHALL NOT 为 `clean`
- **AND** `message` SHALL 说明这是「没有采集到」而不是「采集到了、是空的」

#### Scenario: trace 存在但该 run 没有执行过任何步骤

- **GIVEN** run 已到终态，其 trace 存在但 `steps` 为空（run 在排队阶段被取消、或取消路径新建了空 trace）
- **WHEN** 请求该节点的 transcript
- **THEN** `state` SHALL 为 `empty_trace`（「该 run 未执行任何步骤」），SHALL NOT 为 `no_trace`、SHALL NOT 为 `clean`
- **AND** 该取值 SHALL 与 `no_trace` 是两个不同的取值

#### Scenario: 解析不到该节点的 run 记录

- **GIVEN** 节点本该有 run，但对应 run 记录已不在 session 的 runs 列表里（例如被队列上限拒绝而弹出），或节点尚未派发
- **WHEN** 请求该节点的 transcript
- **THEN** `state` SHALL 为 `unavailable`（「无法解析该 run」），SHALL NOT 为 `clean`
- **AND** 该取值 SHALL 与 `no_trace` 是两个不同的取值

#### Scenario: 结构上不可能产生 run 的节点

- **GIVEN** 该节点是 route 节点，或是 `aggregate(strategy="collect")` 纯逻辑聚合节点
- **WHEN** 请求该节点的 transcript
- **THEN** `state` SHALL 为 `not_applicable`，SHALL NOT 为 `unavailable`
- **AND** `message` SHALL 说明该节点类型不产生 run

#### Scenario: 失败条目超过上限

- **GIVEN** 某 run 的 trace 中有多于 `N` 条失败步骤
- **WHEN** 请求该节点的 transcript
- **THEN** `items` 的条数 SHALL 不超过 `N`
- **AND** `total` SHALL 为**真实失败总数**（大于返回条数），且 `truncated` SHALL 为 `true`
- **AND** 返回的条目 SHALL 是**最近**的 `N` 条（按 trace 步骤序号），显示顺序 SHALL 为时间正序

#### Scenario: 候选集形态只带轻量证据

- **GIVEN** 某个 foreach 容器节点展开出多个候选，每个候选各自有 run
- **WHEN** 请求该容器节点的 transcript
- **THEN** 每个候选 SHALL 各自携带 `failure_evidence`，且其为**轻量**形态：`state` / `total` / `truncated` 齐全，`items` SHALL 至多 1 条最新失败条目且该条文本 SHALL 不超过 400 字符
- **AND** 候选项下钻（指名 `subagent_id`）时，载荷顶层的 `failure_evidence` SHALL 为**完整**形态（最近 `N` 条 × 单条内容上限），SHALL NOT 被轻量上限约束

### Requirement: workflow 多图与 foreach 可读性

Workflow 视图的多图 tab SHALL 显示可区分不同运行的元信息（序号 + 起止/相对时间 + 耗时 + 完成计数）。`#N` SHALL 是按图级 `started_at` 排序的秩，且 tab 的空间顺序 SHALL 与编号一致（运行中 SHALL 用徽标而非位置区分）；`started_at` 缺失的图 SHALL 排在最后。foreach 容器节点 SHALL 常显并行计数（`完成 M/N`，缺失信息时退化为项数）并表达并行项的状态分布。图的统计行 SHALL 如实反映实际绘制的边数，SHALL 在存在同对节点并行边或折叠合并时给出可解释的口径差异；同一对节点的多条可见边 SHALL 在法向等距铺开，SHALL NOT 完全重合。

#### Scenario: 区分多次运行

- **GIVEN** 同一 session 内模型启动了 3 次 workflow
- **WHEN** 用户查看多图 tab
- **THEN** 每个 tab SHALL 显示序号、时间与完成计数等可区分信息
- **AND** 用户 SHALL 能判断「第几次 run」「何时起」「结果差异」

#### Scenario: foreach 并行可见

- **GIVEN** 一个 foreach 容器节点（含 N 个并行项）
- **WHEN** 渲染该节点（无论是否折叠）
- **THEN** SHALL 常显「完成 M/N」计数并表达项的状态分布

#### Scenario: 边统计与可见线条一致

- **GIVEN** 一个图有 11 条边，其中若干为同一对节点的并行边 / 被折叠合并
- **WHEN** 渲染统计行
- **THEN** SHALL 显示实际绘制的路径数
- **AND** 存在差异时 SHALL 给出可解释口径（如原始边数）

### Requirement: workflow 运行过程可见性与取消

Workflow 视图 SHALL 为运行中的节点显示本地跳动的耗时，SHALL 显示图的「最后更新于 N 秒前」以区分「慢」与「死」；这两者 SHALL 由独立于快照到达的本地计时器驱动，SHALL NOT 只在快照到达时更新。

Web 服务 SHALL 支持经 WebSocket 消息 `cancel_workflow` 取消一张正在运行的图，`reset` SHALL 在替换会话前取消该会话内所有在跑的图。取消 SHALL 与既有 `{"type":"cancel"}` 的消息语义区分（后者只让待审批失败、不停止 run）。

#### Scenario: 运行中的节点耗时跳动

- **GIVEN** 一个节点处于 `started` 状态且没有新快照到达
- **WHEN** 用户在 Workflow 视图停留观察
- **THEN** 该节点的耗时 SHALL 按秒继续增长
- **AND** 节点进入终态后耗时 SHALL 冻结为起止之差

#### Scenario: 取消运行中的图

- **GIVEN** 一张正在运行的图
- **WHEN** 用户经 WebSocket 发送 `cancel_workflow`
- **THEN** 该图的 scheduler SHALL 收到取消
- **AND** `reset` 场景下 SHALL NOT 留下仍在后台继续跑的图

### Requirement: pending 提问与审批跨 WebSocket 连接存活

Web session SHALL 把「运行中等待用户响应的 pending 提问/审批」当作 session 级状态，而不是某条 WebSocket 连接的状态。WebSocket 断开 SHALL NOT 让仍在等待用户响应的 pending 提问/审批失败；服务端 SHALL NOT 因断开而返回 `[Error: websocket disconnected]` 之类的失败答复给 AgentLoop。**群内会话（`kind: room_member`）除外**：它 SHALL NOT 建立交互式 pending（见「群内会话的交互式 pending 降级」），故本 Requirement 对其不适用。

pending 状态 SHALL 由 `WebQuestionHandler` / `WebApprovalHandler` 在建立时保留完整的可重放载荷（提问的 `title`/`body`/`options`、审批的 `tool_name`/`risk`/`redacted_args` 等 `to_event_data()` 全部字段），供重连补发使用。

#### Scenario: 切后台断连不判定 pending 审批失败

- **GIVEN** 一个 Web session 有 pending approval request，AgentLoop 正在等待用户决定
- **WHEN** 浏览器 WebSocket 断开（移动端切后台）
- **THEN** pending approval SHALL 保持有效，SHALL NOT 被判定为 `unavailable`
- **AND** AgentLoop SHALL 继续等待用户响应，SHALL NOT 收到 `websocket disconnected` 失败

#### Scenario: 切后台断连不判定 pending 提问失败

- **GIVEN** 一个 Web session 有 pending question，AgentLoop 正在等待用户作答
- **WHEN** 浏览器 WebSocket 断开
- **THEN** pending question SHALL 保持有效，SHALL NOT 被判定为超时或失败

### Requirement: 重连补发 pending 交互卡片

WebSocket 重连（`GET /ws/<session_id>` 命中同一内存 session）时，服务端 SHALL 在推送 `session_resumed` 与 `session_history` 之后，补发当前仍然 pending 的交互卡片事件：pending question 补发 `user_question`，pending approval 补发 `approval_request`。补发的载荷 SHALL 与首次发出时一致，并 SHALL 带上 `session_id` 字段。

补发 SHALL 排在 `session_history` 之后（前端收到 `session_history` 会整体重绘消息区）。

已作答、已超时、已被拒绝或已取消的请求 SHALL NOT 被补发。

#### Scenario: 重连后补发 pending 提问卡片

- **GIVEN** 一个 Web session 有 pending question，客户端 WebSocket 断开后重新连上同一 session
- **WHEN** 服务端完成 `session_resumed` 与 `session_history` 推送
- **THEN** 服务端 SHALL 补发一条 `user_question` 事件，`question_id` 与该 pending question 一致
- **AND** 前端 SHALL 重新渲染提问卡片，用户 SHALL 能提交答案

#### Scenario: 重连后补发 pending 审批卡片

- **GIVEN** 一个 Web session 有 pending approval request，客户端 WebSocket 断开后重新连上同一 session
- **WHEN** 服务端完成 `session_resumed` 与 `session_history` 推送
- **THEN** 服务端 SHALL 补发一条 `approval_request` 事件，`approval_id` 与该 pending approval 一致
- **AND** 用户 SHALL 能批准或拒绝，决定 SHALL 被路由回等待中的 AgentLoop

#### Scenario: 没有 pending 时不补发

- **GIVEN** 一个 Web session 没有 pending 提问也没有 pending 审批
- **WHEN** 客户端重连该 session
- **THEN** 服务端 SHALL NOT 发送 `user_question` 或 `approval_request` 事件

### Requirement: pending 交互的放弃语义

pending 审批 SHALL 有显式超时：等待时长 SHALL 由配置项 `WebConfig.approval_timeout_seconds` 决定（缺省 600 秒），从 pending 建立时开始计时，连接断开与保持 SHALL NOT 影响计时。超时且仍无用户响应时，服务端 SHALL 判定为失败（`ApprovalDecisionStatus.UNAVAILABLE`，fail-closed）并让 AgentLoop 继续。

提问保留既有超时，等待时长 SHALL 由配置项 `WebConfig.question_timeout_seconds` 决定（缺省 300 秒），该超时 SHALL NOT 因 WebSocket 断开而重置或提前。

会话被显式重置（`reset`）或取消（`cancel`）、或 run 真正结束时，pending SHALL 立即失败（保持既有语义）。

#### Scenario: 超时窗口内断连后仍可作答

- **GIVEN** 一个 Web session 有 pending approval，WebSocket 断开
- **WHEN** 用户在超时窗口内重连并提交决定
- **THEN** 该决定 SHALL 被接受并路由回 AgentLoop
- **AND** AgentLoop SHALL 按该决定执行或拒绝工具

#### Scenario: 超过超时窗口判定失败

- **GIVEN** 一个 Web session 有 pending approval，WebSocket 断开且用户始终未重连
- **WHEN** `approval_timeout_seconds` 到期
- **THEN** pending approval SHALL 被判定为 `unavailable`
- **AND** AgentLoop SHALL 收到失败答复并继续运行，SHALL NOT 永久挂起

#### Scenario: 超时时长可配置

- **GIVEN** 配置中将 `approval_timeout_seconds` / `question_timeout_seconds` 设为某正整数
- **WHEN** pending 审批或提问建立
- **THEN** 其超时窗口 SHALL 按该配置值生效
- **AND** 非法值（0 / 负数 / 非整数）SHALL 被拒绝并给出结构化错误

#### Scenario: reset 或 cancel 立即失败

- **GIVEN** 一个 Web session 有 pending 提问或审批
- **WHEN** 收到 `reset` 或 `cancel`
- **THEN** pending SHALL 立即被判定为失败
- **AND** SHALL NOT 等待超时窗口到期

#### Scenario: 多连接首答者胜

- **GIVEN** 一个 Web session 有多条连接且存在 pending 审批
- **WHEN** 两条连接先后提交了不同的决定
- **THEN** 先提交的决定 SHALL 胜出并路由回 AgentLoop
- **AND** 后提交者 SHALL 收到 `unavailable`，SHALL NOT 覆盖先到的决定
- **AND** 作答成功后所有连接 SHALL 收到该审批的终态事件

#### Scenario: 各作答路径的终态广播行为一致

- **GIVEN** 一个 Web session 有多条连接，存在 pending 审批
- **WHEN** 一条连接提交决定，无论 run 是否仍在执行
- **THEN** 所有连接 SHALL 收到一致的终态事件
- **AND** SHALL NOT 出现「run 存活广播、run 不存活只回提交者」的不一致

「被接受的决定」与「被拒绝的回执」区分对待，两条路径 SHALL 一致地遵循同一规则：被接受的
决定（先答者胜出的那次）SHALL 广播给所有连接；被拒绝的回执（提交时已无匹配 pending，
status `unavailable`）SHALL 只回提交者，SHALL NOT 广播——它表示「你这条提交没有生效」，
不是该审批的状态变更，广播会违背终态单调（会把已收到终态的胜出方卡片改写成 `unavailable`）。

### Requirement: run 事件出口跨连接存活

Web session 的 run 事件出口 SHALL 是 session 级、与单条 WebSocket 连接解耦的：WebSocket 断开 SHALL 只解绑该连接，SHALL NOT 终止正在执行的 run。断连期间 run SHALL 继续执行；重连 SHALL 把新连接绑上同一个出口，之后产生的事件 SHALL 送达当前所有已绑定连接。

同一 session 存在多条已绑定连接（多 tab / 多设备）时，run 事件 SHALL 广播给全部连接；某条连接断开 SHALL NOT 影响其他连接继续接收。

断连期间无人接收的事件 SHALL 允许丢弃（该期间的消息历史由重连后的 `session_history` 兜底）。

#### Scenario: 断连不终止运行中的 run

- **GIVEN** 一个 Web session 的 run 正在执行
- **WHEN** WebSocket 断开
- **THEN** run SHALL 继续执行
- **AND** 重连后 SHALL 能继续收到该 run 的后续事件

#### Scenario: 多连接广播

- **GIVEN** 一个 Web session 有两条已绑定的 WebSocket 连接
- **WHEN** run 产生事件
- **THEN** 两条连接 SHALL 都收到该事件
- **AND** 其中一条断开后另一条 SHALL 继续收到后续事件

#### Scenario: 断连期间没有 pending 时 run 可正常跑完

- **GIVEN** 一个 Web session 的 run 正在执行且没有 pending 交互
- **WHEN** WebSocket 断开且 run 在断连期间完成
- **THEN** run SHALL 正常结束并释放 session 的 run 锁
- **AND** 重连后 SHALL 通过 `session_history` 看到完整消息历史

#### Scenario: run 进行中断连重连后发新消息

- **GIVEN** 一个 Web session 的 run 因断连仍在后台执行
- **WHEN** 用户重连后在页面发送新消息
- **THEN** 默认配置下服务端 SHALL 将新消息入队并回 `message_queued`，在当前 run 结束后执行（不并发启动第二个 run）
- **AND** 关闭队列配置时服务端 SHALL 拒绝该 run 并只回发起连接 `run_in_progress`，前端 SHALL 展示可读错误提示
- **AND** 默认排队场景的前端可读反馈由发送时的本地回显与 `message_queued` 协议事件承载（S0 不要求额外队列提示 UI）

### Requirement: 前端交互卡片幂等渲染

前端 SHALL 按 `question_id` / `approval_id` 幂等渲染交互卡片：同一 id 的卡片事件重复到达时 SHALL NOT 产生第二张卡片，SHALL 复用已存在的卡片。

前端收到 `session_history` 整体重绘消息区时 SHALL 清理该会话的卡片注册表，避免留下指向已移除 DOM 的条目。

交互卡片提交时若 WebSocket 未处于 OPEN 状态，前端 SHALL 给出可见反馈并保留卡片可提交（SHALL NOT 静默丢弃用户的决定）。

#### Scenario: 重复卡片事件不产生第二张卡片

- **GIVEN** 前端已经渲染了某个 `approval_id` 的审批卡片
- **WHEN** 服务端因重连补发再次推送同一 `approval_id` 的 `approval_request`
- **THEN** 消息区 SHALL 只有一张该 `approval_id` 的卡片
- **AND** 该卡片 SHALL 可正常提交决定

#### Scenario: ws 未就绪时提交不被静默丢弃

- **GIVEN** 前端渲染了提问卡片但 WebSocket 尚未重连完成
- **WHEN** 用户提交答案
- **THEN** 前端 SHALL 给出可见反馈（例如提示连接未就绪）
- **AND** 卡片 SHALL 保持可提交状态，用户 SHALL 能在重连后再次提交

### Requirement: 回边重跑不得清空本次派发的发起者

当 `route` 节点完成并派发下游时，若下游完成触发的子树复位沿**数据边回边**递归走回该 `route` 自身，复位 SHALL NOT 清空该 `route` 刚写入的执行结果（`status` / `targets` / `summary` / `verdict`）。

发起者豁免 SHALL 只豁免**本次派发链的发起者**这一个节点，SHALL NOT 停止复位的传播——回边环上的其它节点 SHALL 仍按既有语义重跑。

复位 SHALL 仍然让环上的其它节点按既有语义重跑（清 `reason` / `error` / `summary` / `finished_at` / `status` / `activations` / `verdict` / `targets`），SHALL NOT 因本豁免而减少任何清理项。

#### Scenario: 数据边回边不清空发起者

- **GIVEN** 一张图含回边 `body → cycle_gate`（`body` 为聚合节点，即该边为**数据边**）
- **WHEN** `cycle_gate` 完成并派发 `body`，`body` 完成触发子树复位
- **THEN** `cycle_gate` 的 `status` SHALL 保持 `completed`，SHALL NOT 被复位成 `pending`
- **AND** `cycle_gate` 的 `targets` SHALL 保持其选中的出口，SHALL NOT 为空
- **AND** 该 `route` 选中的控制边 SHALL 判为 `passed`，SHALL NOT 为 `inactive`

### Requirement: 多标签页瞬态交互状态按标签页隔离

Web UI 的**瞬态交互状态**（以 slash 建议列表为代表：随输入实时出现/收起、不进入消息历史的 UI 状态）SHALL 按标签页归属。任一标签页的输入框失焦、定时器回调或其他异步事件 SHALL NOT 改变**其他**标签页的瞬态 UI 状态。

切换标签页 SHALL 使目标标签页的 slash 建议可见性收敛到**由该标签页自身的输入内容与命令匹配结果所决定**的状态：输入框内容匹配到命令时可见，否则收起。该收敛 SHALL 由「切换」这一动作触发，SHALL NOT 依赖切换动作的墙钟时序（例如「切走与切回之间的间隔是否超过某个宽限期」），也 SHALL NOT 因同一标签页内的按键处理而触发。

收敛 SHALL NOT 因**同一标签页内的按键处理**而触发：`input` / `keydown` 处理器会调切换入口，但那是「确保当前标签页处于活跃状态」，不是切换，SHALL NOT 借机重算可见性。

用户按 `Enter` 时的意图判定 SHALL 以「应用建议项是否为空操作」为准，而 SHALL NOT 仅以「列表当前是否可见」为准：当被选中的建议项的插入文本与输入框现有内容相同时（例如 `/status`），`Enter` SHALL 发送消息，SHALL NOT 把它重填一遍并吞掉发送。列表可见本身不表示用户想选它——收敛会让列表重新可见（见「收起后切走再切回」Scenario），而用户此前可能已经用 `Escape` 表达过「不从列表里选」。

既有「Web UI 支持多标签会话」Requirement 覆盖的是**消息历史与运行状态**的隔离，不覆盖瞬态 UI 状态；本条补充后者。

#### Scenario: 切入再切回不丢失本标签页的建议

- **GIVEN** 标签页 A 的输入框内容为 `/s` 且其 slash 建议可见
- **AND** 标签页 B 已打开
- **WHEN** 用户切到标签页 B 后切回标签页 A
- **THEN** 标签页 A 的 slash 建议 SHALL 可见
- **AND** 该结果 SHALL 在**切走时挂起的延迟收起动作已经执行之后**仍然成立
  （即断言点必须落在内部宽限期之后；仅断言「切回瞬间可见」不足以覆盖本 Scenario，
  因为挂起的收起动作可能尚未触发，坏实现也能读到可见）

#### Scenario: 非活跃标签页的失焦不干扰活跃标签页

- **GIVEN** 标签页 A 与标签页 B 各自输入过内容，标签页 B 的 slash 建议可见
- **WHEN** 一个属于标签页 A 的失焦事件在标签页 B 为活跃标签页之后才被处理
- **THEN** 标签页 B 的 slash 建议 SHALL 保持可见
- **AND** 标签页 A 的失焦 SHALL NOT 收起标签页 B 的建议列表

#### Scenario: 收起后切走再切回按输入内容重新判定

- **GIVEN** 标签页 A 的输入框内容为 `/s` 且其 slash 建议**已被收起**
- **WHEN** 用户切到标签页 B 后再切回标签页 A
- **THEN** 标签页 A 的 slash 建议 SHALL 按输入内容重新判定为**可见**
- **AND** 该行为 SHALL 区别于「切回后仍保持收起」的实现

#### Scenario: 同标签页内按键不触发收敛

- **GIVEN** 某标签页的输入框内容匹配到命令且建议可见
- **WHEN** 用户按 `Escape` 收起建议后按 `Enter`
- **THEN** `Enter` SHALL 发送消息（该输入 SHALL 作为普通消息进入消息历史）
- **AND** SHALL NOT 被解释为「应用建议项」而吞掉发送

#### Scenario: 收敛重新展开的列表不劫持发送

- **GIVEN** 某标签页的输入框内容为 `/status`，用户曾按 `Escape` 收起其建议
- **WHEN** 用户切到另一标签页后切回（列表按输入内容收敛为可见），然后按 `Enter`
- **THEN** `Enter` SHALL 发送消息
- **AND** SHALL NOT 因「被选中的建议项插入文本与输入框内容相同」而吞掉发送

#### Scenario: 关闭当前活跃标签页后被切到的标签页按输入内容收敛

- **GIVEN** 标签页 A 与标签页 B 均已打开，B 的输入框内容为 `/s` 且其 slash 建议**已被收起**
- **WHEN** 用户切到标签页 A 并将 A（当前活跃标签页）关闭
- **THEN** 被切到的标签页 B 的 slash 建议 SHALL 按其自身输入内容重新判定为**可见**
- **AND** 该行为 SHALL 区别于「关闭后停在未收敛的收起状态」的实现

关闭当前活跃标签页会走到「切换到下一个标签页」的路径；本条约束该路径同样执行收敛。

### Requirement: Web UI 折叠展示思维链

Web UI SHALL 在 assistant 消息**含 reasoning 时**提供思维链的折叠展示区，且该区 SHALL 满足：**默认关闭**、**单击展开**、**与正文分离**、**跨 provider 统一样式**、**折叠态只占一行**。

具体地：

- **默认关闭**：初次渲染时该区处于折叠态，正文 SHALL NOT 被思维链挤占。
- **单击展开**：用户单击标题行切换展开/折叠；展开后可见思维链文本。
- **与正文分离**：思维链 SHALL NOT 混入 assistant 的 Markdown 正文。
- **跨 provider 统一**：形态 SHALL NOT 按 provider 分叉（Anthropic / OpenAI 兼容端点呈现同一交互）。
- **无则不渲染**：assistant 消息不含 reasoning 时 SHALL NOT 渲染该区。
- **折叠态一行**：折叠态 SHALL 与工具执行行同款（单行、行高不随思维链长度变化），SHALL NOT 用带边框的整块容器。

依据（issue #256）：思维链 token 已计入 output token（用户已付费）但当前完全不展示；用户拍板展示形态为「通用样式、默认关闭、单击展开」。折叠态一行是 change `harness-style-web-transcript` 的统一口径补充：对话区只保留正文为"块"，其余过程信息一律单行。

#### Scenario: 含 reasoning 的 assistant 消息默认折叠

- **GIVEN** assistant 消息含 reasoning 内容
- **WHEN** Web UI 渲染该消息
- **THEN** UI SHALL 渲染思维链折叠区
- **AND** 该区初始状态 SHALL 为折叠（正文不被思维链占据）
- **AND** 思维链文本 SHALL NOT 出现在 assistant 的 Markdown 正文里

#### Scenario: 单击标题行切换展开

- **GIVEN** 思维链折叠区已渲染且处于折叠态
- **WHEN** 用户单击该区标题行
- **THEN** 该区 SHALL 切换为展开态并显示思维链文本
- **AND** 再次单击 SHALL 切换回折叠态

#### Scenario: 无 reasoning 的消息不渲染该区

- **GIVEN** assistant 消息不含 reasoning 内容
- **WHEN** Web UI 渲染该消息
- **THEN** UI SHALL NOT 渲染思维链折叠区
- **AND** 该消息的展示 SHALL 与未引入本能力时一致

#### Scenario: 折叠态与工具行同款单行

- **GIVEN** assistant 消息含极长的 reasoning 内容
- **WHEN** Chat 页面以折叠态展示该消息
- **THEN** 思维链折叠区的可见高度 SHALL 等于单行高度
- **AND** 思维链正文 SHALL NOT 出现在折叠态的可见文本里

### Requirement: Web UI 流式消费思维链增量

Web UI SHALL 通过 WebSocket 消费思维链的流式增量事件，并在**已展开**的折叠区内实时追加；未展开时 SHALL 静默累积，展开后可看到完整内容。

- 思维链增量 SHALL NOT 混入 assistant 正文的增量渲染。
- 该区 SHALL 对 Anthropic 与 OpenAI 兼容端点的增量使用同一消费路径（跨 provider 统一）。

依据（issue #256）：思维链在生成过程中即应可见（展开态），而非等响应结束才出现；且不能污染正文渲染。

#### Scenario: 展开态下实时追加

- **GIVEN** 思维链折叠区已展开
- **WHEN** 前端收到思维链增量事件
- **THEN** 该区 SHALL 实时追加文本

#### Scenario: 折叠态下静默累积

- **GIVEN** 思维链折叠区处于折叠态且已收到增量
- **WHEN** 用户展开该区
- **THEN** 该区 SHALL 显示此前累积的完整思维链文本

#### Scenario: 思维链增量不污染正文

- **GIVEN** 前端同时接收思维链增量与 assistant 正文增量
- **WHEN** 前端渲染两者
- **THEN** 思维链文本 SHALL 只出现在折叠区内
- **AND** assistant Markdown 正文 SHALL 只包含可见回复内容

### Requirement: 工具执行行的失败信号在折叠态可见

Web Chat SHALL 在**折叠态**就让用户看出「这次工具执行失败了」，并给出可读的因由；失败 SHALL NOT 触发自动展开。

具体地：

- **状态可辨**：失败行 SHALL 带 `data-state="error"`，并在视觉上与成功行可分辨（行首导轨与行尾因由用错误色）。
- **因由可读**：可读的失败首行（后端 canonical 错误前缀）SHALL 顶到折叠摘要上；**结构化结果**（`Bash` 的单行 JSON 信封、`TaskOutput` 的多行 `[Task <id>]` + `status:` / `exit_code:` 信封）SHALL 保留参数摘要（命令/任务 id 是第一定位符），把失败因由（如 `exit 1` / `failed` / `timeout`）放在行尾元数据。
- **不自动展开**：失败行 SHALL 保持折叠。
- **前缀对齐**：失败判定 SHALL 覆盖后端自身的 canonical 错误通道（`[Error`、`Error`、`[Permission denied`、`[Approval denied`、`[Approval unavailable`、`[Approval required`、`[MCP tool error`）、浏览器族的自有文案（`[Browser Error`、`[Browser not available`、`[URL denied`）、非零退出码，以及 `TaskOutput` 的 `[Task <id>]` + `status: failed|timeout|orphaned|killed` / 非零 `exit_code:` 形态。
- **不误报**：失败特征 SHALL 锚定行首；结果正文里出现的失败字样（如 `Grep` 命中的源码行）SHALL NOT 被判为失败；多行形态（`TaskOutput`）SHALL 以首行 `[Task …]` 为门，SHALL NOT 仅凭「某行写着 `status: failed`」判失败，且 SHALL 在 `stdout:` 行停止扫描（其后是命令输出正文，不是元数据）；裸 `Error` 前缀 SHALL 只在结果整体为单行时判失败（读一个首行写着 `Error:` 的文件不是失败，而后端的工具失败文案都是单行消息）；判定 SHALL 以**首个非空行**为准（结果可能以空行开头）。
- **等待超时**：等待后台任务的包装形态（`[Task <id> timeout] [Task <id>]`，`agent/loop.py::_wait_task_output`）SHALL 判为失败并把因由显示为 `timeout`——任务可能仍在跑，但这次调用确实没拿到结果。

依据（grill R-A/Q1/Q2）：`agent/loop.py` 的 `_text_prefix_guess` 与 registry/approval 的拒绝文案才是真实失败的主路径；漏掉它们会让「审批被拒」「权限拒绝」在折叠行上显示为成功，而 `Bash` 永远是单行 JSON 信封，把首行顶到摘要上等于删掉命令。

#### Scenario: 审批被拒的调用在折叠行上可见

- **GIVEN** 一次需要审批的工具调用被拒绝，服务端结果文本以 `[Approval denied:` 开头
- **WHEN** Chat 页面展示该工具结果
- **THEN** 该行 SHALL 带 `data-state="error"`
- **AND** 折叠摘要 SHALL 显示该失败首行
- **AND** 该行 SHALL NOT 自动展开

#### Scenario: 命令非零退出

- **GIVEN** `Bash` 返回 `{"exit_code": 1, ...}` 形式的单行 JSON 结果
- **WHEN** Chat 页面展示该工具结果
- **THEN** 该行 SHALL 带 `data-state="error"`
- **AND** 折叠摘要 SHALL 保留原始命令
- **AND** 行尾元数据 SHALL 给出退出码

#### Scenario: 成功结果中的失败字样不误报

- **GIVEN** `Grep` 成功返回，某命中行的正文里包含 `failed with exit status 128`
- **WHEN** Chat 页面展示该工具结果
- **THEN** 该行 SHALL 保持成功态
- **AND** 折叠摘要 SHALL 保留搜索 pattern 与作用域

### Requirement: 工具调用与结果按到达顺序配对

Web Chat SHALL 把 `tool_call` 与 `tool_result` 事件配成**同一行**，且配对方向 SHALL 为「最早未配对」；没有配对调用的结果 SHALL 自建一行而 SHALL NOT 被丢弃。run 结束时仍未配对的行 SHALL 被收尾标记，SHALL NOT 保持「运行中」或跨 run 残留。

具体地：

- **顺序**：同一 run 内按到达顺序 FIFO 配对；同名调用优先匹配同名未配对项。
- **兜底**：取不到未配对项时新建一行（覆盖参数解析失败路径的重排与重连补发）。
- **收尾**：`done` 与终态 `error` 事件到达时，剩余未配对行 SHALL 被标记为异常并清空队列，避免僵尸行认领下一轮的结果；**非终态错误**（`code="queue_full"` 或运行中拒绝的 `code="run_in_progress"` 等）SHALL NOT 触发该收尾、SHALL NOT 清空未配对队列、SHALL NOT 打断当前 run 的流式展示。
- **重绘**：`session_history` 与 `/clear` SHALL 清空未配对队列（消息区已整体重绘，行引用已失效）。

依据（grill Q4/D5）：`agent/loop.py` 的两处发射点都成对相邻，`_execute_tool_calls` 对每个 entry 恰好返回一条结果并按原顺序回放，所以「最早未配对」是正确的一侧；取最近会把同名多次调用整体错位。不新增协议 id 是本 change 的刻意取舍（无 id 也能配准，加了会把展示层 change 变成协议 change）。

#### Scenario: 同名多次调用按顺序配对

- **GIVEN** 同一轮里连续三次 `Read`（路径各不相同），结果按同样顺序到达
- **WHEN** Chat 页面渲染这些结果
- **THEN** 第 i 个结果 SHALL 落在第 i 行上
- **AND** 每行的折叠摘要 SHALL 保留各自调用的参数

#### Scenario: 结果先到

- **GIVEN** 收到一个 `tool_result` 事件但队列里没有未配对的调用
- **WHEN** Chat 页面渲染该结果
- **THEN** 页面 SHALL 新建一行承载它
- **AND** 该行 SHALL 同样默认折叠

#### Scenario: run 结束时收尾未配对行

- **GIVEN** 某次工具调用一直没有等到结果
- **WHEN** 该 run 的 `done` 或终态 `error` 事件到达
- **THEN** 该行 SHALL NOT 保持「运行中」
- **AND** 未配对队列 SHALL 被清空

#### Scenario: queue_full 非终态错误不收尾未配对行

- **GIVEN** 当前 run 有一个尚未收到结果的工具调用行
- **WHEN** 前端收到 `{"type":"error","data":{"code":"queue_full","message":"..."}}`
- **THEN** 该未配对行 SHALL NOT 被标记为异常或清空
- **AND** 当前 run 的后续 `tool_result` / `done` 仍按原有配对与收尾规则处理

### Requirement: 对话区以单列文档流展示，不使用聊天气泡

Web Chat 的对话区 SHALL 呈现为**单列定宽文档流**：assistant 正文无气泡底色与边框，用户轮为整列宽的输入块并带角色标签，system 提示居中；工具执行行 SHALL 作为同一列的兄弟节点按到达顺序排列。

#### Scenario: 用户轮不是右对齐气泡

- **GIVEN** Web Chat 已渲染一条用户消息
- **WHEN** 用户查看对话区
- **THEN** 用户消息 SHALL 占满正文列宽并带角色标签
- **AND** SHALL NOT 表现为右对齐的圆角气泡

#### Scenario: assistant 正文是文档流

- **GIVEN** assistant 回复包含段落与列表
- **WHEN** Web UI 渲染该回复
- **THEN** 正文 SHALL 无气泡底色与边框
- **AND** 其宽度 SHALL 与同列的工具执行行一致

### Requirement: 工具执行行在对话区与工作流抽屉间共享同一渲染口径

Web UI SHALL 用同一个渲染模块（`window.AsterwyndToolRows`）生成工具执行行，供对话区与工作流节点详情抽屉的「对话」标签页共用，SHALL NOT 在两处各写一份。

具体地：

- **共享模块**：摘要生成 SHALL 是 DOM 无关的纯函数（可被 node 直接单测），DOM 构建 SHALL 接受调用方注入的 `document`。
- **兼容类名**：工具行外壳 SHALL 保留 `tool-call-block` 类名（工作流抽屉的既有断言依赖），标题 SHALL 保留 `tool-name`。
- **截断提示可见**：工作流节点 transcript 的 `arguments_truncated` 提示 SHALL 渲染在**可见**位置（头部行），SHALL NOT 藏在折叠 body 内。

依据（grill Q3/D2/D10）：抽屉侧原先手搓同类名（注释自称"与主 chat 同口径"），口径漂移会让两个面慢慢分叉；截断提示此前写在 `hidden` body 里，用户永远看不到而 `text_content` 型断言照样绿。

#### Scenario: 抽屉与对话区同一行形态

- **GIVEN** 工作流节点详情抽屉的「对话」标签页渲染了一条工具调用
- **WHEN** 用户查看该调用
- **THEN** 该调用 SHALL 呈现为与对话区一致的单行折叠行
- **AND** 标题 SHALL 显示工具名

#### Scenario: 参数被投影截断时提示可见

- **GIVEN** 节点 transcript 的工具调用参数被后端投影截断（`arguments_truncated` 为 true）
- **WHEN** 抽屉渲染该调用
- **THEN** 折叠行上 SHALL 出现可见的截断提示
- **AND** 该提示 SHALL NOT 需要展开才能看到

### Requirement: 重连历史携带工具名以还原工具执行行

`session_history` 载荷 SHALL 携带每条消息的 `tool_call_id` 与 assistant 消息的 `tool_calls`（至少 `id` 与 `name`），使前端能把 `role: "tool"` 的历史消息还原成**带工具名与参数摘要**的折叠工具行。`role: "tool"` 的历史消息 SHALL NOT 被渲染成用户消息；工具名 SHALL NOT 通过新增 provider 字段或改变 provider 消息转换来获得。

具体地：

- **投影**：`tool_calls` 投影 SHALL 只含 `id` 与 `name`，SHALL NOT 外发 `arguments`（量级不可控，且历史补发在重连首屏关键路径上）。
- **降级**：拿不到对应 `tool_calls` 的历史工具消息 SHALL 退化为通用标题 + 结果首行摘要，SHALL NOT 抛错或丢行。
- **不变量**：历史消息的 `content` / `reasoning` / opaque 不外发等既有语义 SHALL 保持不变。

依据（grill Q6）：`Message` 已带 `tool_call_id` 与 `tool_calls`，成本是 `web/session.py` 一处载荷投影 + 前端一张 id→name 表，不是协议改造；不做则重连后 N 行一模一样的「工具结果」无法分辨。

#### Scenario: 重连后工具行显示真名

- **GIVEN** 历史里有 assistant 消息带 `tool_calls: [{id: "t1", name: "Bash"}]`，随后是对应的 `role: "tool"` 消息
- **WHEN** 前端渲染 `session_history`
- **THEN** 该工具行标题 SHALL 显示 `Bash`
- **AND** 折叠摘要 SHALL 降级为**结果首行**（历史投影只带 id/name，不含 `arguments`，参数摘要无法还原）
- **AND** 该消息 SHALL NOT 被渲染成用户消息

#### Scenario: 拿不到调用信息时降级

- **GIVEN** 历史里的 `role: "tool"` 消息没有 `tool_call_id`，或对应调用不在本次载荷中
- **WHEN** 前端渲染 `session_history`
- **THEN** 该行标题 SHALL 退化为通用文案
- **AND** 折叠摘要 SHALL 取结果首行
- **AND** 渲染 SHALL NOT 抛异常

### Requirement: 群聊视图与房间级 WebSocket

Web UI SHALL 提供群聊视图，展示某个群聊的消息流（来自房间日志）、成员列表与当前发言者；用户 SHALL 能在该视图中发送群消息，并以 `@<名称>` 点名成员。群聊视图 SHALL 通过**房间级 WebSocket** 订阅该房间的成员输出（现有 WS 路由按 session 绑定，不适用于房间聚合）。

#### Scenario: 打开群聊视图

- **GIVEN** 存在一个群聊
- **WHEN** 用户在 Web UI 打开该群聊
- **THEN** 视图 SHALL 展示该群聊的消息流与成员列表

#### Scenario: 在群聊视图中点名成员

- **GIVEN** 用户处于某群聊视图
- **WHEN** 用户输入以 `@<名称>` 开头的消息并发送
- **THEN** 系统 SHALL 将该消息作为群消息处理
- **AND** SHALL 让被点名的成员成为本轮首先发言者

### Requirement: 多 agent 消息按来源区分

群聊视图 SHALL 按发言人区分来自不同 agent 的消息，SHALL NOT 把不同 agent 的消息渲染为同一来源。

#### Scenario: 多个 agent 先后发言

- **GIVEN** 群聊轮次中两个不同 agent 先后发言
- **WHEN** 视图渲染这些消息
- **THEN** 两条消息 SHALL 可见地来自不同的 agent

### Requirement: 群聊成员状态栏

Web UI 的群聊视图 SHALL 展示每个成员的运行状态：空闲 / 运行中 / 正在思考 / 正在输入 / 正在使用工具（SHALL 含工具名；多个工具 SHALL 显示名称列表与数量）。状态 SHALL 只由房间级 WebSocket 的真实事件驱动（`member_status`、终态事件、`room_state` 快照；旧服务端降级时另含 `member_speaking`），SHALL NOT 使用定时器推进、推断或伪造。桌面视图 SHALL 在群聊布局左侧（时间线左侧）展示 per-member 状态栏；在 `max-width: 720px` 视口下 SHALL 采用不挤压时间线的移动端形态，并 SHALL 保证 390px 视口下群聊主区可用。状态栏 SHALL 位于房间头部之后，SHALL NOT 覆盖或复用连接/错误/轮次提示区域。状态更新 SHALL NOT 触发时间线整体重绘或打断用户滚动；群公告 SHALL 在状态栏取代成员 chip 行后仍然可见。状态 SHALL 以文字表达，SHALL NOT 只靠颜色区分；`aria-live` SHALL 使用独立区域且只在成员 phase 变化时写入单条文案；动效 SHALL 尊重 `prefers-reduced-motion`。断线期间最后已知状态 SHALL 被标记为可能过期，重连后 SHALL 以 `room_state` 快照整体替换。服务端未提供 `member_status` 时，前端 SHALL 降级为用 `member_speaking` 表示运行中、终态事件回空闲，SHALL NOT 空白或报错。

#### Scenario: 桌面展示五档状态与工具名

- **GIVEN** 一个群聊房间有成员甲、乙
- **WHEN** 甲开始执行工具 `Bash`，乙空闲
- **THEN** 状态栏 SHALL 显示甲为「正在使用工具 · Bash」
- **AND** SHALL 显示乙为「空闲」
- **AND** SHALL NOT 在同一视图对同一成员显示互相矛盾的状态

#### Scenario: 状态随真实事件变化

- **GIVEN** 房间 WS 先推送包含甲 `thinking` 的状态表，再推送包含甲 `typing` 的状态表
- **WHEN** 前端处理这两条 `member_status`
- **THEN** 状态栏 SHALL 依次显示「正在思考」「正在输入」

#### Scenario: 无事件时状态不变

- **GIVEN** 状态栏当前显示甲「正在使用工具 · Bash」
- **WHEN** 在没有任何新事件的情况下经过一段时间
- **THEN** 状态 SHALL 保持不变
- **AND** 前端 SHALL NOT 用定时器自行推进或清除状态

#### Scenario: 状态更新不打断时间线

- **GIVEN** 用户正在向上滚动查看较早的群消息
- **WHEN** 收到新的 `member_status`
- **THEN** 状态栏 SHALL 更新
- **AND** 时间线 SHALL NOT 整体重绘、SHALL NOT 强制滚动到底部

#### Scenario: 状态栏与提示区域互不覆盖

- **GIVEN** 房间头部正在显示「已连接」或「连接断开，重连中...」
- **WHEN** 收到新的 `member_status`
- **THEN** 头部提示 SHALL 保持
- **AND** 成员状态 SHALL 在独立状态栏中更新

#### Scenario: 静默/失败后头部不残留发言文案

- **GIVEN** 成员甲曾发言，随后静默或失败
- **WHEN** 前端处理 `member_silent` / `member_failed`
- **THEN** 房间头部 SHALL NOT 残留「甲 正在发言...」
- **AND** 状态栏 SHALL 显示甲为「空闲」
- **AND** 同一视图 SHALL NOT 对甲显示互相矛盾的状态

#### Scenario: 新一轮开始清除上一轮结束提示

- **GIVEN** 房间头部显示「本轮结束」或「本轮因达上限结束」
- **WHEN** 用户发送新消息（`user_message`，`queued = false`）或收到首个非空闲 `member_status`
- **THEN** 头部的上一轮结束提示 SHALL 被清除
- **AND** 连接/错误提示 SHALL 保持更高优先级

#### Scenario: 自动滚入不打断时间线滚动

- **GIVEN** 用户在手机端向上滚动查看较早消息
- **WHEN** 某成员状态变化触发状态条自动滚入
- **THEN** 自动滚入 SHALL 只影响状态条自身的横向滚动
- **AND** 时间线的纵向滚动位置 SHALL 保持不变

#### Scenario: 群公告不因取代 chip 行而丢失

- **GIVEN** 一个房间配置了群公告
- **WHEN** 打开房间并显示成员状态栏
- **THEN** 群公告 SHALL 仍然可见

#### Scenario: 重连从快照恢复

- **GIVEN** 成员甲正在执行工具，用户断线后重连
- **WHEN** 前端收到 `room_state`
- **THEN** 状态栏 SHALL 立即恢复甲的工具状态
- **AND** 缺失的成员 SHALL 显示为空闲
- **AND** 断线期间的状态 SHALL 不再被视为权威

#### Scenario: 移动端主区可用

- **GIVEN** 视口宽度为 390px
- **WHEN** 用户打开一个群聊
- **THEN** 群聊主区 SHALL 可用（SHALL NOT 因固定 260px 侧栏而只剩约 100px）
- **AND** 成员状态 SHALL 以 design 选定的移动端形态可见，且位于房间头部之后
- **AND** 房间头部 SHALL NOT 横向溢出（设置/删除等次要动作可收纳）
- **AND** 未选择房间时的空状态 SHALL 提供可见的「打开群聊/人设」入口，SHALL NOT 只提示「从左侧选择」

#### Scenario: 旧服务端降级

- **GIVEN** 服务端不发送 `member_status`
- **WHEN** 前端收到 `member_speaking`
- **THEN** 对应成员 SHALL 显示为「运行中」
- **AND** 收到终态事件后 SHALL 回到「空闲」
- **AND** 视图 SHALL NOT 空白或报错

#### Scenario: 迟到的状态不回退

- **GIVEN** 前端已应用较早的终态重置（`status_seq = 20`）
- **WHEN** 收到 `status_seq = 18` 的 `member_status`
- **THEN** 前端 SHALL 丢弃该事件
- **AND** 该成员 SHALL 保持「空闲」

#### Scenario: 可访问性播报

- **GIVEN** 状态栏中有多个成员
- **WHEN** 只有当甲从 `thinking` 变为 `typing` 时
- **THEN** 独立的 `aria-live` 区域 SHALL 只写入与甲变化相关的单条文案
- **AND** SHALL NOT 重复播报未变化成员
- **AND** 在 `prefers-reduced-motion` 下 SHALL NOT 依赖动画传达状态

### Requirement: 人设与房间的管理入口

Web UI SHALL 提供以下管理入口：创建/改名/改指令/改模型/删除人设；创建/改名/改成员/改 admin/删除房间；以及进入某人设单聊的入口。删除 SHALL 执行级联，级联顺序 SHALL 为「先删会话底座与该人设/房间的**全部记忆 scope**，最后删 roster/房间条目」，且 SHALL 幂等（中断后重试 SHALL 可继续）。

#### Scenario: 进入人设单聊

- **GIVEN** 已存在一个人设
- **WHEN** 用户从管理入口进入该人设单聊
- **THEN** Web UI SHALL 打开该人设的独立单聊视图

#### Scenario: 删除人设触发级联

- **GIVEN** 一个人设同时是某房间成员且有自己的单聊会话与多份记忆 scope
- **WHEN** 用户删除该人设
- **THEN** 系统 SHALL 删除其单聊会话底座与**该人设的全部记忆 scope**（含各群 scope），并从所有房间移除该成员
- **AND** 该人设的群内会话底座 SHALL 一并删除

#### Scenario: 删除房间触发级联

- **GIVEN** 一个房间有若干成员、房间日志、(人设, 房间) 群内会话与 (人设, 房间) 记忆目录
- **WHEN** 用户删除该房间
- **THEN** 系统 SHALL 删除房间记录、房间日志、所有该房间的群内会话底座与所有该房间的 (人设, 房间) 记忆目录
- **AND** 相关人设本身 SHALL NOT 被删除

#### Scenario: 级联中断可重试且不留孤儿

- **GIVEN** 一次删除人设的级联在中途失败
- **WHEN** 用户重试该删除
- **THEN** 级联 SHALL 从不完整状态继续并完成
- **AND** SHALL NOT 留下「既不出现在 hub、又拒绝被删除」的孤儿内部会话

### Requirement: 内部会话的生命周期保护

Web UI SHALL NOT 把人设单聊会话与群内会话作为普通会话展示在会话列表；且 SHALL NOT 允许任何会销毁内部会话底座的路径（会话删除接口、WS `reset`）直接作用于它们——删除 SHALL 只能经人设/房间接口进行。内部会话 id SHALL 使用可判定的前缀约定（`persona-` / `room-`），使 hub 过滤与保护判定不依赖读取会话快照。

#### Scenario: hub 不列出内部会话

- **GIVEN** 已存在一个人设与一个群聊
- **WHEN** 用户打开 hub
- **THEN** 该人设的单聊会话与 (人设, 群) 群内会话 SHALL NOT 作为普通会话出现

#### Scenario: 内部会话不可经会话删除接口删除

- **GIVEN** 某个人设单聊会话的底座 id
- **WHEN** 调用会话删除接口删除该 id
- **THEN** 该删除 SHALL 被拒绝
- **AND** 人设 SHALL 只能经人设/房间的删除接口清理

#### Scenario: 内部会话不可经 WS reset 换底座

- **GIVEN** 某个人设单聊会话的 WS 连接
- **WHEN** 客户端对该连接发送 `reset`
- **THEN** 系统 SHALL 拒绝销毁其底座（或复用原 session id 并回写 roster）
- **AND** roster 中的「人设 → 单聊会话 id」映射 SHALL 保持有效

### Requirement: 群内会话的交互式 pending 降级

群内会话（`kind: room_member`）SHALL NOT 暴露交互式提问工具；其审批类工具调用 SHALL 按 fail-closed 立即判定为不可用，SHALL NOT 阻塞可能无人值守的轮次。人设单聊会话（`kind: persona_chat`）是用户在场的会话，SHALL NOT 降级，照常暴露交互式 pending。

#### Scenario: 群聊轮次不因审批阻塞

- **GIVEN** 一个群聊轮次中某成员触发了需审批的工具调用
- **WHEN** 该调用到达审批判定点
- **THEN** 系统 SHALL 立即按 fail-closed 判定其不可用
- **AND** 轮次 SHALL NOT 阻塞等待用户响应

#### Scenario: 群内会话无交互式提问工具

- **GIVEN** 一个人设的群内会话
- **WHEN** 检查该会话可用的工具面
- **THEN** 交互式提问类工具 SHALL NOT 在其中

#### Scenario: 人设单聊照常暴露交互式 pending

- **GIVEN** 一个人设单聊会话（`kind: persona_chat`）
- **WHEN** 其触发了需审批的工具调用或交互式提问
- **THEN** 系统 SHALL 照常向用户暴露该 pending
- **AND** SHALL NOT 按群内会话的降级口径处理

### Requirement: Web session 恢复历史的只读配对展示

当 Web 会话从持久化快照恢复、且尚未发起新 run（`session.messages` 为空）时，`session_history` SHALL 基于 `resume_snapshot.messages` 的**副本**调用与 run 起点相同的 tool-call 配对修复后再投影，使悬空 `tool_use` 在首次连接的历史中即显示为明确标记的合成 `tool` 结果。该展示层修复 SHALL 只读：SHALL NOT 修改持久化文件、SHALL NOT 发 `tool_pairing_repaired` 事件、SHALL NOT 改变 `resume_snapshot` 本身；run 起点仍是权威修复点，且合成内容 SHALL 与 run 起点生成的确定性内容一致（不因先展示后落盘而跳变）。

#### Scenario: 重启后首次连接即看到合成结果

- **GIVEN** 会话快照包含悬空 assistant `tool_calls`，Web 重新连接且尚未发新消息
- **WHEN** 服务端发送 `session_history`
- **THEN** 历史中 SHALL 含对应 id 的合成 `tool` 结果（带固定前缀）
- **AND** 磁盘快照与 `resume_snapshot` SHALL NOT 被该投影修改
- **AND** SHALL NOT 因此发出 `tool_pairing_repaired` 事件

### Requirement: Web UI 展示 LLM HTTP 错误详情

当一次 run 因 LLM provider 返回 HTTP 错误而失败，且服务端已保留可读响应体时，Web 错误事件 SHALL 在既有 `message` 之外携带**有界** `detail`（响应体文本）与 `status_code`。前端 SHALL 在基础错误文案之后展示该 `detail`，并使用纯文本渲染（`textContent` 或等价方式），SHALL NOT 将其作为 HTML/Markdown 注入。

- `message` 的既有内容与 `code` 映射 SHALL 保持不变；`detail` / `status_code` 是附加字段，仅在响应体可用时出现；
- `detail` SHALL 有界（超出截断并标记），SHALL NOT 拼接请求 payload 或凭据；
- 非 HTTP 错误、无响应体的 HTTP 错误、既有 `ERROR_MESSAGES` 友好码 SHALL 保持当前事件/展示行为；
- 群聊成员 run 因 HTTP 错误失败时，失败原因 SHALL 进入房间系统日志（经 `TurnOutcome.message`），但该共享日志 SHALL 使用**保守固定摘要**：`HTTP <status>` + **已知错误类型枚举**中的值（如 `invalid_request_error` / `authentication_error` / `permission_error` / `not_found_error` / `request_too_large` / `rate_limit_error` / `api_error` / `overloaded_error` / `billing_error`；不在枚举内写 `unknown`）；SHALL NOT 包含 `error.message`、首行正文、任意 provider 字符串、原始 provider body、请求 payload、system prompt、工具参数或凭据。成员自己的连接仍可收到 bounded 原始 `detail`。

#### Scenario: 普通 Chat 展示 400 响应体

- **GIVEN** 普通 Web 会话的一次 run 收到 LLM provider HTTP 400，响应体可读
- **WHEN** 服务端广播 error 事件
- **THEN** 事件 SHALL 含既有 `message` 与附加 `detail` / `status_code`
- **AND** 前端错误消息 SHALL 以纯文本展示 `message` 后跟 `detail`
- **AND** SHALL NOT 因 `detail` 中的尖括号/HTML 片段执行脚本

#### Scenario: 无响应体或非 HTTP 错误保持不变

- **GIVEN** 一次 run 因非 HTTP 异常失败，或 HTTP 错误没有可读响应体
- **WHEN** 服务端广播 error 事件
- **THEN** 事件 SHALL 与当前形状一致（不新增 `detail` / `status_code`）
- **AND** 前端 SHALL 继续只展示既有 `message` / `ERROR_MESSAGES` 文案

#### Scenario: 群聊成员失败原因可见且不泄漏原始 body

- **GIVEN** 群聊成员的 run 因 LLM provider HTTP 400 失败，且响应体可读
- **WHEN** 编排器记录成员失败
- **THEN** 房间系统日志 SHALL 包含 `HTTP <status>` + 已知错误类型枚举值（未知写 `unknown`）的固定摘要
- **AND** SHALL NOT 包含 `error.message`、首行正文、任意 provider 字符串、原始 provider body、请求 payload、system prompt、工具参数或凭据
- **AND** 既有成员状态、envelope 字段与失败计数语义 SHALL 不变

#### Scenario: 超长响应体截断

- **GIVEN** provider 返回的 HTTP 错误响应体超过展示上限
- **WHEN** 服务端放入 error 事件或群聊失败原因
- **THEN** Web error 事件的 `detail` SHALL 被截断并带明确的截断标记
- **AND** 群聊共享日志的 `error.type` 枚举值 SHALL 属于已知集合（未知写 `unknown`），不需要自由文本截断
- **AND** 事件/日志 SHALL NOT 因无界 body 而失去可读性

### Requirement: Web session 运行中 follow-up 消息排队

同一用户态 Web session（`kind` 为 `chat` 或 `persona_chat`）已有一个 run 在执行时，新到达的用户消息（普通 `chat` 文本与可选 `images`）SHALL 进入该 session 的内存 FIFO 等待队列，而 SHALL NOT 被静默丢弃或以 `run_in_progress` 直接拒绝（默认配置下）。

- 两个捕获入口 SHALL 共用同一排队语义：任意连接调用 `SessionManager.run_session(..., allow_queue=True)` 申请运行时若 `run_lock` 被占用，消息 SHALL 入队；运行中同一 WebSocket 连接发来的普通 `chat` 帧也 SHALL 由 session 级接收任务入队（不再被接收循环静默丢弃）。
- 等待中的消息（包括锁空闲 `allow_queue=True` 调用中仍在等待的本次调用消息）SHALL 始终保存在 `AgentSession.followup_queue` 中（任何 `await` 之前必须已入队；只有即将执行的那一条被取出）；`__len__` 与 `message_queued.position` SHALL 统计全部等待条目；`reset`/`remove_session` 能清空全部等待项（含仍在等待的本次调用消息）并使后续新消息不冒充残留。锁空闲 `allow_queue=True` 的本次调用消息 SHALL 以 `capacity_exempt` 在硬上界内入队：普通 follow-up 入队要求队列总长度 `< max_size`，豁免入队要求 `< max_size + 1`；队列总长度 SHALL NOT 超过 `max_size + 1`（取消/收尾不得使计数累计增长）。本次调用 SHALL NOT 因残留队列已满被 `queue_full` 拒绝；若队列已达硬上界，SHALL 在同一同步段先 `popleft` 一条残留腾出槽位、将本次消息入队，再执行被取出的残留（期间新普通消息因总长度不小于 `max_size` 按 `queue_full` 拒绝，不得越过本次消息）。
- 队列消费 SHALL 由持有 `run_lock` 的 drain 环路独占：当前 run 结束后按 FIFO 逐条启动新的 `AgentLoop.run`（等待队列为空才释放锁）；`popleft()` 与启动该 run 之间 SHALL NOT 有 `await`（被取出的项立即成为正在执行的 run，不跨越取消窗口）；非 resume 的每条消息独立产生 `run_started` / `done` 事件、`TurnOutcome` 与 trace；resume 首轮沿用既有「不重复发 `run_started` 事件」语义，但仍产生 `done` / `TurnOutcome` / trace；队列派发本身 SHALL NOT 调用 LLM。
- 锁空闲且 `allow_queue=True` 的 `run_session` SHALL 按「获取锁时已有的残留等待项（FIFO）→ 本次调用消息 → 随后新入队消息（FIFO）」顺序执行（由 `followup_queue` 条目插入顺序自然得到）；残留等待项 SHALL 一定有 drain 者（不得饥饿）；残留执行期间发生 `reset` 后，仍在等待的本次调用消息与新入队消息都 SHALL 按重置语义处理，新消息 SHALL NOT 冒充残留或越过被清掉的本次消息。
- `allow_queue=False`（slash 命令触发 run、`WebSessionRunner` 等）SHALL 完全绕过队列的排空：锁被占用时回 `run_in_progress`；锁空闲时只执行本次调用消息一次，SHALL NOT 入队、SHALL NOT 排空或读取既有等待队列（残留留给后续 `allow_queue=True` drain）。`allow_queue=False` 单次运行期间（队列启用时）SHALL 暂停入队：同连接 receiver 与其它连接的锁占用分支收到普通 `chat` 都 SHALL 只向提交连接回定点 `run_in_progress`，SHALL NOT 入队、SHALL NOT 回 `message_queued`；receiver SHALL 仍保持运行以处理审批/提问/ping。运行中 receiver 对原始 `chat` 帧以 `/` 开头者保持忽略；slash 命令触发的 run SHALL NOT 在会被拒绝时留下 skill activation（activation 仅在 run 确实启动前排队）。
- 运行中同连接 `chat` 帧的接收任务 SHALL 由整段 drain 生命周期持有（不在每轮 run 之间重建/取消）；run 结束边界已入队消息的 `message_queued` 回执 SHALL 先完成再传播取消（显式等待被 shield 的发送任务）。正常最终收口时 receiver 停止后若仍有边界入队项，SHALL 在释放锁前继续按 FIFO 执行到空（保证已回 `message_queued` 必有执行）；整个 `run_session` 被取消（`CancelledError`）时 SHALL 只停止 receiver 并保留队列、SHALL NOT 继续启动排队 run。
- 通过**锁占用分支**或**运行中 chat 帧接收任务**入队成功时，服务端 SHALL 只向提交连接发送 `message_queued` 事件：`{"type":"message_queued","data":{"session_id":"<id>","position":<int>}}`，其中 `position` 为该消息**入队后**在等待队列中的 1-based 位置（`len(queue)`）；回执发送 SHALL 抗 run 结束边界的接收任务取消（不得出现消息已入队但回执因取消丢失）。锁空闲 `allow_queue=True` 的本次调用消息不发送 `message_queued`（调用本身阻塞直到执行完成）。
- 队列容量 SHALL 有上界（由配置 `web.followup_queue_max_size` 决定，缺省 20，必须为正整数）；队列满时服务端 SHALL 只向提交连接发送 `error` 事件且 `code="queue_full"`，SHALL NOT 入队、SHALL NOT 丢弃已有队列项、SHALL NOT 中断当前 run；被拒消息 SHALL NOT 进入 `session.messages` 或产生 run。
- 队列消息只包含普通用户消息内容（文本与 images 参数）；以 `/` 开头的运行中 chat 帧、`set_mode`、image upload 等非普通 chat 帧 SHALL NOT 入队（保持既有行为；运行中 slash 命令不属于 S0 队列能力）。slash 命令触发的 agent run SHALL 通过 `allow_queue=False` 拒绝排队，锁占用时回 `run_in_progress`。
- 队列 SHALL 为 session 级内存状态、不跨进程持久化；`reset`（主循环与运行中接收任务两条路径）、`SessionManager.remove_session` 与 `unload_session` SHALL 清空队列；`cancel` 帧沿用既有语义（仅失败 pending 交互，SHALL NOT 清空队列、SHALL NOT 取消 run）；drain 任务被取消时未启动的等待项 SHALL 保留在队列中，后续获得锁的 drain 按 FIFO 继续消费（新消息排在残留项之后）。
- 群内会话（`kind == room_member`）SHALL 禁用 follow-up 队列（保持 `WebSessionRunner` 的 `run_in_progress` / 单 run `last_turn` / timeout / progress 契约）。
- 多条连接并存时，run 事件仍按既有 session 级事件出口广播给所有连接；`message_queued` / `queue_full` 为定点回执，不广播给其他连接。

#### Scenario: 同一 WebSocket 运行中连发 3 条消息

- **GIVEN** 一个用户态 Web session 的第一个 run 正在执行（LLM/工具尚未完成）
- **WHEN** 同一连接在运行期间再发送两条普通 `chat` 消息
- **THEN** 两条消息 SHALL 被按发送顺序入队，并分别收到 `message_queued` 事件（position 递增）
- **AND** 第一个 run 结束后，系统 SHALL 按 FIFO 顺序依次执行第二、第三条消息
- **AND** 三条消息 SHALL 全部进入各自 run 且 0 丢失
- **AND** LLM 调用次数 SHALL 仅对应三条用户消息各一次（队列派发不额外调用 LLM）

#### Scenario: 第二条连接在 run 运行中提交 chat

- **GIVEN** session 的两个 WebSocket 连接（tab A 正在执行 run，tab B 已连接）
- **WHEN** tab B 发送普通 `chat` 消息
- **THEN** 服务端 SHALL 将消息入队并向 tab B 发送 `message_queued`（而非 `run_in_progress`）
- **AND** tab A 的当前 run SHALL NOT 被中断
- **AND** 当前 run 结束后 SHALL 自动执行 tab B 的消息

#### Scenario: 队列满返回 queue_full

- **GIVEN** `web.followup_queue_max_size=1` 且当前 run 正在执行，队列中已有 1 条等待消息
- **WHEN** 提交连接再发送一条普通 `chat` 消息
- **THEN** 服务端 SHALL 向提交连接发送 `error` 事件且 `code="queue_full"`
- **AND** 队列中已有消息 SHALL 保持不变
- **AND** 被拒绝的消息 SHALL NOT 进入 `session.messages` 或产生 run
- **AND** 当前 run SHALL 正常完成

#### Scenario: 运行中 reset 清空等待队列

- **GIVEN** 一个 run 正在执行且队列中有 1 条等待中的 follow-up 消息（或第二个 run 执行中仍有残留等待项）
- **WHEN** 运行中的连接发送 `reset` 帧（由 session 级接收任务处理）或主循环执行 reset
- **THEN** 等待队列 SHALL 被清空
- **AND** 当前 run SHALL 继续正常完成
- **AND** 被清空的排队消息 SHALL NOT 被后续执行

#### Scenario: drain 被取消后等待项保留并继续 FIFO

- **GIVEN** 当前 run 执行中队列已有 1 条等待消息，随后持有锁的 `run_session` 任务被取消
- **WHEN** 下一次 `run_session` 获得锁并提交新消息
- **THEN** 未启动的旧等待项 SHALL 仍留在队列中
- **AND** 旧等待项 SHALL 先于新消息执行（FIFO）
- **AND** 两者 SHALL 均不丢失

#### Scenario: 残留队列已满时新调用先排空残留

- **GIVEN** `web.followup_queue_max_size=1`、队列中有 1 条残留等待项（来自被取消的 drain），且当前无活跃 run
- **WHEN** 下一次 `run_session(..., allow_queue=True)` 提交新消息
- **THEN** 本次调用 SHALL NOT 因等待队列满而收到 `queue_full`
- **AND** 系统 SHALL 先执行残留项，再执行本次调用消息
- **AND** 两条消息 SHALL 均不丢失

#### Scenario: 残留执行期间 reset 清空当前等待消息与新消息

- **GIVEN** 队列有残留 `[r1, r2]`，锁空闲 `run_session(..., allow_queue=True)` 提交 `m3`（作为排队项排在 `[r1, r2, m3]`），`r1` 正在执行
- **WHEN** 运行中收到 `reset` 清空队列，随后又有新消息 `m4` 入队
- **THEN** `m3` SHALL 被 reset 清空且不再执行
- **AND** `m4` SHALL 在队列清空后正常入队并在后续 drain 执行（不得冒充残留或先于被清的 `m3` 执行）
- **AND** `m4` 的 `message_queued.position` SHALL 等于清空后队列的实际等待位置

#### Scenario: 运行中新入队消息的 position 包含等待中的本次消息

- **GIVEN** 一次锁空闲 `run_session(..., allow_queue=True)` 的本次消息 `m3` 正在等待残留 `r2` 执行（队列为 `[r2, m3]`），当前队列容量足够
- **WHEN** 另一连接通过锁占用分支提交 `m4`
- **THEN** `m4` SHALL 入队到队尾，`len(queue)` 为 3
- **AND** `message_queued.position` SHALL 为 3（与实际等待位置一致）

#### Scenario: 多次取消后队列总长度不增长且保留已有项

- **GIVEN** `web.followup_queue_max_size=1`，一次 gated run 执行中队列已有 1 条等待消息（总长度 `max_size`）
- **WHEN** 该 `run_session` 被取消（等待项保留在队列），随后新的 `allow_queue=True` 调用提交新消息并在运行中再次取消
- **THEN** 队列总长度 SHALL 始终 ≤ `max_size + 1`（硬上界；直接构造满队列 + 豁免条目时同样不得突破）
- **AND** 新调用 SHALL 先按 FIFO 排空残留/已有项，再将本次消息纳入并最终执行，不得丢失既有消息

#### Scenario: drain 正常收口与取消分支的边界入队语义

- **GIVEN** drain 主循环确认队列为空但 receiver 仍可能有在途入队帧
- **WHEN** 正常最终收口停止 receiver 后边界入队项出现，或整个 `run_session` 被外层取消
- **THEN** 正常收口下，receiver 停止后新入队的边界项 SHALL 在释放锁前继续按 FIFO 执行
- **AND** 外层取消下，SHALL 只停止 receiver 并保留未启动队列项，SHALL NOT 在取消路径继续启动新的 run

#### Scenario: slash 命令与命令触发的 run 不入队

- **GIVEN** 一个 run 正在执行
- **WHEN** 同一连接发送 `/clear` 帧，且另一连接执行了会触发 agent run 的 slash skill 命令（`allow_queue=False`）
- **THEN** 同连接 `/clear` 帧 SHALL 保持既有忽略行为（不被当作普通 prompt 入队）
- **AND** 锁占用时命令触发的 run SHALL 收到 `run_in_progress` 且 SHALL NOT 入队

#### Scenario: slash 命令运行期间新 chat 被显式拒绝且不滞留

- **GIVEN** 一个空闲用户态 session 正在执行 slash skill 命令触发的 `allow_queue=False` 单次 run
- **WHEN** 同一连接 receiver 或另一连接的锁占用分支发送普通 `chat`
- **THEN** 提交连接 SHALL 收到定点 `run_in_progress` 错误
- **AND** SHALL NOT 入队、SHALL NOT 回 `message_queued`
- **AND** slash run 结束后等待队列 SHALL 为空、无滞留消息
- **AND** 该运行期间 ping/审批/提问等交互帧 SHALL 仍被 receiver 正常处理

### Requirement: Web follow-up 队列配置与关闭回退

Web session 的 follow-up 排队行为 SHALL 由 `WebConfig` 配置项控制：

- `web.followup_queue_enabled`（默认 `true`）：为 `false` 时 SHALL 恢复既有行为——锁被占用时 `run_session` 只向提交连接发送 `error`（`code="run_in_progress"`）并返回；同连接运行中 `chat` 帧保持既有忽略行为。
- `web.followup_queue_max_size`（默认 20）：必须为正整数（显式拒绝 YAML `true`/`false` 等 bool 与非整数），配置解析失败 SHALL fail-fast 抛 `ConfigError`。
- 两个配置项 SHALL 与既有 `web` 配置在 `asterwynd.example.yaml` 中有对应示例说明。
- 群内会话（`room_member`）即使全局开关为 `true` SHALL 也禁用队列。
- `allow_queue=False` 或队列禁用时，`run_session` 锁空闲路径 SHALL 只执行本次消息一次、不读取/不排空既有队列；`allow_queue=False` 且队列启用时，运行期间 SHALL 暂停新 chat 入队并显式回 `run_in_progress`（同连接 receiver 与跨连接锁占用分支一致）；不得改变 `WebSessionRunner` 的 `last_turn`/timeout/progress 语义。

#### Scenario: 关闭开关恢复 run_in_progress

- **GIVEN** 配置 `web.followup_queue_enabled=false`
- **WHEN** 一个 session 的 run 正在执行且另一连接提交 `chat`
- **THEN** 提交连接 SHALL 收到 `error` 事件且 `code="run_in_progress"`
- **AND** 该消息 SHALL NOT 入队或执行
- **AND** 其他连接 SHALL NOT 收到该错误（既有定点发送语义不变）

#### Scenario: 非法队列容量配置被拒绝

- **GIVEN** 配置文件将 `web.followup_queue_max_size` 设置为 `0`、负数、字符串或 `true`
- **WHEN** 加载配置
- **THEN** 配置加载 SHALL 抛出 `ConfigError` 并指出 `web.followup_queue_max_size`
- **AND** 系统 SHALL NOT 以「1 个槽位」或静默默认值继续运行

### Requirement: Web UI 将运行中拒绝类错误按非终态展示

Web 前端 `readableErrorMessage` SHALL 在 `ERROR_MESSAGES` 中映射 `code="queue_full"` 与 `code="run_in_progress"` 为用户可读中文文案；其他错误码与 `detail` 追加逻辑 SHALL 保持不变。前端收到 `queue_full` 或运行中拒绝类 `run_in_progress` 错误时 SHALL 将其作为**非终态**错误处理：只追加可读错误提示，SHALL NOT 清空当前 assistant 流式游标、SHALL NOT 收尾未配对工具行、SHALL NOT 重置 `sendInFlight` / 发送按钮为完成态或把连接状态改为完成。前端 SHALL 通过可独立单测的非终态判定函数（按事件 `data.code` 判定 `queue_full`/`run_in_progress`）区分非终态与终态 `error`。

#### Scenario: queue_full 渲染可读文案且不打断当前 run

- **GIVEN** 一个 run 正在流式输出中，前端发送的另一条消息被后端队列满拒绝
- **WHEN** 服务端发送 `{"type":"error","data":{"message":"follow-up message queue is full","code":"queue_full"}}`
- **THEN** 前端 SHALL 展示 `ERROR_MESSAGES.queue_full` 对应的中文提示
- **AND** 非终态判定 SHALL 返回 true（终态判定为 false）
- **AND** 当前 assistant 流式输出与工具行状态 SHALL 保持不变
- **AND** 当前 run 的 `done` 事件仍会按正常终态处理

#### Scenario: 运行中 run_in_progress 拒绝不打断当前 slash run 展示

- **GIVEN** 一次 slash 命令触发的单次 run 正在流式输出/执行工具
- **WHEN** 同连接再发普通 chat，服务端回 `{"type":"error","data":{"code":"run_in_progress","message":"..."}}`
- **THEN** 前端 SHALL 展示对应可读错误
- **AND** 非终态判定 SHALL 返回 true，当前 assistant 流式游标、未配对工具行、`sendInFlight`/发送按钮与状态 SHALL 保持不变
- **AND** 当前 slash run 的后续 `done` 仍按正常终态处理

### Requirement: Web API 提供 Supervisor Bot/Thread 入口

Web 服务 SHALL 提供 Supervisor API（默认 `supervisor.enabled=false` 时返回 403 `{"error":"supervisor_disabled"}`）：`GET /api/supervisor/bots`、`POST /api/supervisor/bots`（创建持久 Bot）、`GET /api/supervisor/bots/{bot_id}`、`POST /api/supervisor/bots/{bot_id}/chat`（Bot 级持久会话一轮）、`POST /api/supervisor/bots/{bot_id}/messages`（提交消息/任务，支持 `thread_id`/`dedupe_key`/`source`/`actor_run_id`/`explicit_action`/`wait`/`timeout_s`）、`GET /api/supervisor/threads`、`GET /api/supervisor/threads/{thread_id}`。这些路由 SHALL 复用对应 workspace 的 `SupervisorService`（与 Web `SessionManager` 共享 `CostLedger`）；workspace 参数遵守既有 `resolve_workspace` 校验（非法返回 403 `workspace_not_allowed`），未知 Bot/Thread 返回 404，空消息返回 400。`web/server.py` SHALL NOT 在模块顶层导入 `agent.supervisor`（懒导入，禁用时零构造副作用）。

#### Scenario: 禁用时端点返回 403 且模块懒导入

- **GIVEN** 默认配置启动的 Web app
- **WHEN** 请求 `GET /api/supervisor/bots`
- **THEN** 响应 SHALL 为 403 且 `error="supervisor_disabled"`
- **AND** 仅 `import web.server` 后 `agent.supervisor.service` SHALL NOT 出现在 `sys.modules`

#### Scenario: Web 创建 Bot 并完成消息路由闭环

- **GIVEN** `supervisor.enabled=true` 的 Web app 与确定性脚本 LLM
- **WHEN** 依次 POST 创建 Bot、POST `/chat`、POST `/messages`（`wait=true`，带 `dedupe_key`）并 GET `/api/supervisor/threads/{id}`
- **THEN** Bot 创建/读取 SHALL 返回含 `session_id="bot-<id>"` 的持久身份
- **AND** `/chat` SHALL 走 Bot 级持久会话并返回 assistant 内容
- **AND** `/messages` SHALL 经 Slow Path Router 建立 Thread、派发 Worker 并返回 `thread_id` 与等待后的 completed 状态
- **AND** Thread 日志 SHALL 含用户条目与 ≤100 字摘要 + trace 链接，trace 文件存在
- **AND** 随后以 `thread_id` 提交第二条 `/messages` SHALL 走 Fast Path 且不增加 Router LLM 调用

### Requirement: Web UI 提供 Bots Tab（Supervisor v1 紧凑版前端）

Web UI SHALL 在顶部导航提供与 Sessions / Chat / Group 并列的「Bots」Tab，并展示 Supervisor v1 的三栏只读/对话界面：

- 顶部导航 SHALL 新增 `data-tab="bots"` 的 Bots Tab；进入 Bots 视图时 SHALL 复用现有全局 workspace 选择概念（`#bots-workspace-select` 与 `#hub-workspace-select` 共享状态双向同步，`applyWorkspaceOptions` 重建 options 时保留当前有效选择/回退 `localStorage['asterwynd.bots_workspace']`/主 workspace，不以主 workspace 覆盖 Bots 选择）、header 布局与连接状态语义；Bots 视图内 SHALL 展示当前 workspace、supervisor enabled/disabled、只读 worker mode 与自有 HTTP connected/offline 状态。header 的 mode 下拉/Apply 仅作用于 Chat WebSocket 会话（不再向 Worker 传递），Bots 视图激活时 SHALL 禁用并给出提示，离开 Bots 时恢复。
- 桌面（>=960px）SHALL 采用三栏布局：左栏 Bot 列表（头像、name、idle/working/queued 状态点、persona、thread 计数/摘要）+「＋新建 Bot」弹窗（`role="dialog"`/Esc/焦点管理；name/persona/system_prompt，提交到 `POST /api/supervisor/bots`，创建后刷新并选中新 Bot）+ Triggers 只读面板（cron/fs 源状态、最近触发时间、Run once）；中栏当前 Bot 的标题区（name、状态 badge、persona、bot_id、home memory 数）+ Chat / Threads 切换 + New Thread；右栏只读证据抽屉 Tabs（Overview / Memory / Cost / Triggers / Trace）。
- Bot 列表状态 SHALL 来自后端 Bot payload 派生字段（`status`、`active_threads`、`thread_count`、`latest_thread`、`memory_count` 等），不依赖截断的 threads 列表自行推导；无 active Bot 时 SHALL 自动选中第一个 Bot，无 Bot 时显示新建引导；发送被接受、任意发送响应刷新、轮询停止与 Run once 后 SHALL 刷新 `GET /api/supervisor/bots` 以更新左栏状态点/计数/摘要。
- 中栏 Chat SHALL 为紧凑逐行 transcript（非气泡/大卡片）：用户消息一行（显示 Thread 日志保存的有界文本）；系统事件行（如 `message_queued` / `queue_full` / `budget_exceeded`）；Bot/Thread 回复一行，含 thread_id、Fast Path / Slow Path Router 徽标、状态、≤100 字摘要（前端对摘要 clamp 到 ≤100 字）与内联 `Trace` / `Thread` / `result_ref` 链接；回复行点击或链接 SHALL 可展开 goal / trace 路径 / result_ref / run_id 细节。回复的 trace_ref SHALL 以条目文本尾部 ` | trace: <ref>` 为候选，仅当匹配 `^\.asterwynd/traces/[A-Za-z0-9_-]+\.json$` 且属于该 Thread 的 `worker.trace_refs`（`trace_refs` 为空时同样拒绝）时才采信（否则剥离后缀且 trace_ref 为 null）；run_id/result_ref SHALL 按位对应，缺失时为 null 且不得回退到最后一个 ref。
- Chat feed SHALL 由 active Bot 的 `GET /api/supervisor/threads?bot_id=&limit=100` 与各 Thread `GET /api/supervisor/threads/{id}?limit=100`（并发有界）聚合并按时间排序；列表或 Thread 返回 `truncated=true` 时 SHALL 显示「仅显示最近 100 个 Thread / 100 条日志」提示。Thread `running`（派生）为真且 `active_run_id` 尚无对应已完成 worker 结果（或 `running=false && inbox_size>0`）时 SHALL 显示合成 running/queued 行（含排队的 `inbox_size` 信息），不得仅以 `worker.run_ids` 长度判断。
- Threads 视图 SHALL 为紧凑列表行（thread_id | goal + 摘要 + meta（gate/budget.used/dedupe_key）| 状态徽标 | updated），点击行 SHALL 展开该 Thread 详情（元数据 + RoomLog 时间线）并可从详情设为目标 Thread 继续发送；New Thread SHALL 清除目标 Thread 让下一条消息走自动路由/创建新 Thread。
- 右栏 Tabs 为只读证据展示：Overview（Bot 身份 persisted、session、home memory 路径/数量、Bot 级会话注入源标注；Supervisor read_only、9 工具白名单、Fast Path、Worker 许可（默认 active 5 / queue 20 / depth 3，取实际配置值）、worker_mode、当前 Worker；最近活动）、Memory（home memory 条目 + 注入检查，并明确标注 home memory 注入属于 Bot 级会话 `/chat`、Thread/Worker 派发不注入）、Cost（UTC 当日 used/limit/bar/reserved/unattributed/budget_exceeded + 最近 ledger 调用）、Triggers（cron/fs 状态、self-write 抑制、dedupe key、最近 evidence）、Trace（最近 run 列表 + 选中 run 的 step 时间线，按真实 step data 字段映射（`inbox_injection` 读取 `data.items`）并对未知类型做有界通用预览）。右栏 SHALL NOT 提供 router_model / triggers 启停 / budget 等配置修改入口。
- 发送响应归一化 `dispatched` 嵌套字段（合并 `error`/`message`/`reason`（对象安全提取）/`status`/`inbox_position`/`queued`）后 SHALL 完整分类且错误优先：HTTP >=400/网络失败/JSON 无效 → 错误并保留输入；`queue_full`（顶层/`dispatched`/error）→ 错误提示并**保留 composer 输入文本**；`budget_exceeded`/`daily_usd_budget_exceeded` → 错误提示并保留输入；`effective_status` 属于 `error/unknown_thread/thread_not_owned/unknown_action/missing_thread_id` 或 error 非空或 `router_error` → 错误提示并保留输入（`unknown_thread`/`thread_not_owned` 清除目标 thread）；`status="routed"` 仅当 `effective_status ∈ {running, queued, inbox_queued}` 且无 error 且有 `thread_id` 时视为已接受派发（清输入、刷新并轮询）；Fast Path `running/queued/inbox_queued` 同样视为已接受；`router_completed` 的 `actions` 含副作用动作（`SteerWorker/CancelRun/UpdateThread/DispatchWorker/AskUser`）时 SHALL 展示动作名与 `router_response` 并清输入（随后刷新/按活动轮询）；仅含只读工具（`ListThreads/ReadThread/ReadArtifact/GetWorkflow`）或无 actions 时展示 `router_response` 并保留输入；`duplicate`/`suppressed` 仅作防御性提示。任何 POST 响应后（含错误/side-effect/router_completed）SHALL 刷新 threads/feed/bots，再按刷新后的派生活动字段决定是否轮询。
- 响应 `queued=true` 或 `status=inbox_queued` 时 SHALL 显示包含「已排队 · 位置 N」的 `message_queued` 提示（`N` 取顶层或 `dispatched` 内的 `inbox_position`，缺失时显示「已排队」）；瞬态提示 SHALL 可关闭/可收敛（`message_queued` 在该 thread 刷新为 `running=false && inbox_size=0` 后自动移除），Bot/workspace 切换时清空。
- 发送/刷新后 SHALL 在 active Bot 任一 Thread 的派生活动字段 `running=true` 或 `inbox_size>0` 时每 1200ms 轮询 threads/详情直至全部空闲（单次 `pollInFlight` 防重叠；活动轮询仅请求活动/`updated_at` 变化或未缓存的 Thread 详情并复用空闲缓存；Bot/workspace 切换递增 `epoch` 丢弃旧响应且重置目标 Thread/缓存/定时器/发送状态；离开 Bots 视图暂停定时器、返回时刷新恢复），完成后刷新 bot 列表/详情、traces、cost、triggers；Run once 后同样刷新并进入该轮询直至派发任务终态。
- 窄屏（<960px）SHALL 折叠为单栏并提供等效面板导航（`Bots / 对话 / 证据`）：无 active Bot 默认显示 `Bots` 面板，有 active Bot 默认显示「对话」面板；点击 Bot 切到对话，点击 Trace 链接切到证据，点击 Thread 链接切到对话并展开详情；桌面隐藏面板导航。顶部导航在 390px 视口 SHALL 可横向滚动/换行而不遮挡。
- 所有服务端字符串（Bot 名/persona、记忆、RoomLog、摘要、trace/evidence）SHALL 以纯文本 DOM 渲染，不得作为 HTML 注入执行。
- `GET /api/supervisor/bots` 等接口返回 403 `supervisor_disabled` 时，Bots 视图 SHALL 显示 supervisor 未启用提示与配置说明，不得抛出未捕获异常或阻塞其他 Tab。

#### Scenario: 顶部导航进入 Bots 并新建 Bot

- **GIVEN** `supervisor.enabled=true` 的 Web app 与浏览器打开页面
- **WHEN** 点击顶部导航 Bots Tab 并点击「＋新建 Bot」填写 name/persona/system_prompt 后提交
- **THEN** 导航 SHALL 激活 Bots Tab 且 Bots 视图显示
- **AND** 前端 SHALL POST `/api/supervisor/bots`（带当前 workspace）并在成功后刷新 Bot 列表、选中新 Bot、展示其 title/Overview 信息
- **AND** 弹窗 SHALL 可被 Esc 关闭且无未捕获 JS 错误

#### Scenario: 紧凑逐行 Chat 展示发送结果与证据链接

- **GIVEN** 已选中 Bot 且 `POST /api/supervisor/bots/{id}/messages` 经 Slow Path Router 返回 `status="routed"` 与 `dispatched.status="running"`，Worker 最终终态完成
- **WHEN** 用户在 composer 输入消息并按 Enter
- **THEN** Chat 视图 SHALL 先展示用户一行，随后展示 Bot/Thread 回复一行（thread_id、Fast/Slow 徽标、completed 状态、≤100 字摘要、Trace/Thread/result_ref 链接）
- **AND** 左栏 Bot 状态与 thread_count SHALL 随刷新（idle→working→idle）更新
- **AND** 前端 SHALL 继续轮询派生活动字段直至 `running=false && inbox_size=0`（覆盖 inbox 提升的后续 run）
- **AND** 点击 Trace 链接 SHALL 切到右栏 Trace Tab 并加载该 run 的 step 时间线
- **AND** 点击 Thread 链接 SHALL 切到 Threads 视图并展开该 Thread 详情（含 RoomLog 条目）
- **AND** 点击回复行 SHALL 展开 goal/trace/result_ref/run_id 细节

#### Scenario: message_queued 与 queue_full 反馈

- **GIVEN** 一个忙 Worker 的 Thread 已有活跃 run 且其 inbox 未满/已满
- **WHEN** 用户向该 Thread 再次发送消息且后端分别返回 `status=inbox_queued, queued=true, inbox_position=N`（Fast Path）与 `status=queue_full`（或 Slow Path `dispatched.status=queue_full`）
- **THEN** 前者 SHALL 显示包含「已排队 · 位置 N」的 `message_queued` 提示行，输入框清空；该 thread 刷新为 `running=false && inbox_size=0` 后该提示 SHALL 自动移除
- **AND** 后者 SHALL 显示可读的 `queue_full` 错误提示，输入框 SHALL 保留原文、发送按钮恢复可用、不出现未捕获错误

#### Scenario: Slow Path 错误与 router_completed 分类

- **GIVEN** Slow Path Router 返回 `status="routed"` 但 `dispatched.status="error"/"thread_not_owned"`（或 HTTP 4xx、`router_error`、`queue_full`）
- **WHEN** 用户发送消息
- **THEN** 前端 SHALL 按错误分支显示可读提示（优先于 `routed`）、保留输入、不误清目标（除非 `unknown_thread`/`thread_not_owned`），并刷新 threads/bots
- **AND** 当 `router_completed` 的 `actions` 含副作用动作（`SteerWorker/CancelRun/UpdateThread/DispatchWorker/AskUser`）时 SHALL 显示动作与 `router_response` 并清输入；仅只读查询或无 actions 时保留输入并展示 `router_response`

#### Scenario: 切换 Bot 与工作区保护

- **GIVEN** 用户在 Bots 选择非主 workspace 并选中 Bot A 后发起发送
- **WHEN** 发送未返回时切换到 Bot B 或切换到 Sessions 再回到 Bots
- **THEN** active Bot/workspace 切换 SHALL 递增 epoch 并重置目标 Thread/feed/notices/定时器/发送状态；旧响应 SHALL 被丢弃且不清空新 Bot 输入
- **AND** 切换 Sessions 再回 Bots 后 workspace 选择 SHALL 保持非主 workspace B

#### Scenario: Run once 刷新 triggers 证据且新建 Bot 选中

- **GIVEN** `supervisor.enabled=true`、`triggers.enabled=true` 且 fs trigger 源基线已建立
- **WHEN** 用户修改被监视文件后在 Bots 左栏/Triggers Tab 点击 Run once
- **THEN** 前端 SHALL POST `/api/supervisor/triggers/run-once`（当前 workspace），请求中按钮禁用
- **AND** 完成后 SHALL 按 `result.status`/`counts.errors`/`results` 显示结果提示并刷新 triggers 状态与最近 evidence、对话流、bots 与 traces/cost，并在有活动 thread 时轮询至终态
- **AND** 未知 source 的 HTTP 200 `status="error", error="unknown_source"` SHALL 显示错误提示

#### Scenario: 窄屏折叠与面板切换

- **GIVEN** 浏览器视口宽度小于 960px
- **WHEN** 打开 Bots Tab
- **THEN** 三栏 SHALL 折叠为单栏并显示 `Bots / 对话 / 证据` 面板切换控件
- **AND** 无 active Bot 时默认 `Bots`，有 active Bot 时默认「对话」；点击 Bots 显示左栏，点击 Bot 后切回对话，点击 Trace 链接切到证据面板

#### Scenario: Supervisor 禁用时优雅降级

- **GIVEN** 默认配置（`supervisor.enabled=false`）的 Web app
- **WHEN** 打开 Bots Tab
- **THEN** 前端收到 403 `supervisor_disabled` SHALL 显示 supervisor 未启用的说明
- **AND** 页面无未捕获 JS 错误，新建/发送/Run once 控件不可用或给出同一说明

### Requirement: Web Supervisor 只读证据 API、活动派生与 Thread 路由展示

Web 服务 SHALL 在既有 `/api/supervisor/*` 基础上提供以下只读证据接口与最小展示/活动字段（全部保持 `supervisor.enabled=false` 返回 403 `supervisor_disabled`（优先于 triggers 判断）、workspace 走 `resolve_workspace` 校验、`web/server.py` 顶层不 import `agent.supervisor`/`agent.triggers`）：

- `GET /api/supervisor/bots`、`POST /api/supervisor/bots`、`GET /api/supervisor/bots/{bot_id}` 的 `bot` payload SHALL 在既有字段上追加只读派生字段：`status`（`working` 若任一 Thread running/active；否则 `queued` 若任一 Thread `inbox_size>0`；否则 `idle`）、`thread_count`、`active_threads`、`queued_threads`、`latest_thread`（最近更新 Thread 的 `{id,goal,status,updated_at}` 或 null）、`memory_count`。
- `GET /api/supervisor/threads` 列表项 SHALL 追加 `route`（`fast`/`router`/空串）与派生活动字段 `active_run_id`/`running`/`inbox_size`/`queued`；`GET /api/supervisor/threads/{thread_id}` SHALL 在顶层追加同结构 `activity` 字段，且 `limit` 默认 24/上限 100 与 `truncated` 语义保持既有。派生 `running` SHALL 为 `active_run(subagent_id)` 存在或（`thread.status=="running"` 且该 subagent 仍存在于 manager）；`inbox_size` SHALL 来自 `SubAgentManager.inbox_size`。这些字段只读，SHALL NOT 改变路由/预算/Worker 语义。
- `GET /api/supervisor/bots/{bot_id}` SHALL 在既有 `{bot, workspace}` 基础上追加 `memory`（home memory 目录（workspace 相对）、`count`、按 name 排序最多 100 条 `entries` 与 `entries_truncated`、条目 `name/description/type/importance/created_at/last_accessed_at/body_preview`（body 截断 400 字）、`context_sources: ["BotIdentity","MemoryIndex","ThreadDigest"]`、`injection: {context_builder: true, memory_index: true, scope: "bot_session_only"}`、`note` 说明 Thread/Worker 不注入）与 `supervisor`（`enabled/read_only/router_model/router_max_iterations/summary_chars/max_inbox_items/tool_whitelist`（9 工具）/`fast_path`/`worker_license`（取实际配置值，默认 `max_active=5/max_queued_runs=20/max_depth=3`）/`worker_inbox_enabled`/`worker_mode`）。
- `GET /api/supervisor/cost?workspace=` SHALL 返回 `{workspace, snapshot, budget_exceeded, recent}`：`snapshot` 来自共享 `CostLedger.daily_budget_snapshot()`（UTC 日、enforced、limit/used/reserved/remaining/unattributed）；`budget_exceeded` 仅在 `enforced && remaining_usd is not None && remaining_usd <= 0` 时为 true（`enforced=false` 时不得比较 None）；`recent` 为该 UTC 日 ledger 倒序最近至多 10 条调用摘要。
- `GET /api/supervisor/triggers/status?workspace=` SHALL 返回 `{workspace, enabled, config, sources, rules, self_writes, recent_evidence, evidence_total, error_count, last_evidence}`：`config` 为 `describe_triggers_config` 描述；全量读取一次 evidence 后由同一列表计算 `evidence_total`、`error_count`（`summary in {error,queue_full,rejected}` 或 `status in {error,router_error,queue_full,budget_exceeded}`）、`last_evidence`（最后一条或 null）与每个 source 的 `last_triggered_at`（全量 evidence 中该 source_id 最新 `ts` 或 null）；`recent_evidence` 为 oldest→newest 最近至多 20 条；`sources` 在配置描述上追加 `state` 摘要（cron：`version/mode/last_evaluated/last_bucket/pending` 计数与至多 20 个 pending buckets；fs：`initialized/tracked_files/seq`——不得返回完整 fs files 快照）、`last_triggered_at` 与 `pending` 计数；`self_writes` 含 `count` 与最近至多 10 条 newest-first 摘要（相对路径/sha256/size/tool/actor_run_id/`recorded_at` 归一化为 UTC ISO 字符串）。`supervisor.enabled=true && triggers.enabled=false` 时 status SHALL 返回 200 且 `enabled=false`（sources 按配置列出、state/evidence 仍返回）。
- `POST /api/supervisor/triggers/run-once` SHALL 调用既有 `TriggerRuntime.run_once` 执行一次只读 Trigger poll/dispatch（`source` 可为空；`wait` 默认 false）；同一 workspace 的 run-once SHALL 用 asyncio.Lock 串行化（避免 runtime 内 `_offered`/bus pending 交错）；返回 `{workspace, ...run_once_result}`；`supervisor.enabled=false` 时 403 `supervisor_disabled`；`supervisor.enabled=true && triggers.enabled=false` 时 SHALL 返回 400 `{error:"triggers_disabled"}`；未知 source SHALL 返回 HTTP 200 `status="error", error="unknown_source"`；单事件派发失败体现在 `counts.errors` 与 `results[*].status/error`；runtime 构造/执行失败返回结构化错误。只读源派发的 Worker 仍按 supervisor/manager 默认模式执行，文档与 UI 须说明 Run once 并非零副作用。
- `GET /api/supervisor/traces?workspace=&bot_id=&limit=` SHALL 扫描 `<workspace>/.asterwynd/traces/*.json` 返回最近 trace 摘要 `{run_id, trace_ref, task_id, session_id, mode, status, duration_seconds, step_count, updated_at, size_bytes, thread_id?}`（按 mtime/updated_at 倒序，limit 1..100 默认 20，返回 `count`（返回条数）/`matched_total`/`truncated`）；给定 `bot_id` 时校验 Bot 存在（否则 404 `unknown_bot`）并用该 Bot 全量 Threads 的 worker run_id/trace_ref 建立 run→thread 映射后仅返回映射内 run；traces 目录本身为符号链接或逃逸 workspace 时返回空/不访问外部；非法 run_id/目录内或目录外符号链接文件/损坏 JSON SHALL 被跳过而非整表 500。
- `GET /api/supervisor/traces/{run_id}?workspace=` SHALL 拒绝符号链接路径并用 `web.session_trace.run_trace_path` 做 workspace 锚定解析返回 `{workspace, run_id, trace_ref, trace}`；非法 run_id/保留名/符号链接返回 400 `invalid_run_id`，不存在返回 404 `trace_not_found`，JSON 损坏返回 500 `trace_corrupt`，不得读取 workspace `.asterwynd/traces/` 之外的文件。
- Thread 元数据 SHALL 新增展示用 `route` 字段（`fast` / `router` / 空串，缺省空串）：Slow Path Router 派发（`dispatch_worker_tool`）SHALL 将 Thread `route` 置为 `router`；Fast Path thread 命中/规则路由派发（`_fast_action` dispatch）SHALL 置为 `fast`；`route` SHALL 在 Thread metadata 持久化并经 threads 列表/详情暴露；旧 Thread 记录缺 `route` 时 SHALL 读回空串；`route` 仅作展示，SHALL NOT 改变路由/去重/预算/抑制语义。
- 懒导入约束：`web/server.py` 模块顶层 SHALL NOT 导入 `agent.supervisor` 或 `agent.triggers`（`import web.server` 后两者不在 `sys.modules`；`web.session_trace` 经 `web.session` 顶层已加载，不声称懒加载；trace handler 内导入 `run_trace_path` 即可）。

#### Scenario: Bot 详情返回 memory 与 supervisor 概览

- **GIVEN** `supervisor.enabled=true`，Bot 的 home memory 中保存了若干条目
- **WHEN** 请求 `GET /api/supervisor/bots/{bot_id}`
- **THEN** 响应 SHALL 保留既有 `bot` 字段并包含 `memory.count == 条目数`、条目字段（body_preview 有界、按 name 排序）与 `injection.scope == "bot_session_only"`
- **AND** `supervisor.tool_whitelist` SHALL 恰好为 9 个白名单工具且 `worker_license` 等于实际配置值（默认 5/20/3）、含 `worker_mode`
- **AND** Bot payload 的派生 `status`/`thread_count`/`latest_thread`/`memory_count` SHALL 与 Threads/memory 事实一致

#### Scenario: Thread 活动字段覆盖 inbox 提升窗口

- **GIVEN** 某 Thread 的 Worker 正在运行，用户又向同一 Thread 发送一条消息使 inbox 非空
- **WHEN** 第一个 run 完成并提升 inbox 后续 run 期间查询 `GET /api/supervisor/threads` 与 `GET /api/supervisor/threads/{id}`
- **THEN** 派生活动字段 SHALL 在后续 run 运行/排队期间保持 `running=true`（`active_run_id` 指向后续 run，`inbox_size` 可能已被 drain 为 0，即使 `thread.status` 已为 idle）
- **AND** 直到后续 run 终态且 inbox 为空后 `running=false && inbox_size=0`

#### Scenario: Cost 与 Triggers 只读证据

- **GIVEN** `supervisor.enabled=true`、共享 ledger 有当日调用记录，且存在 triggers enabled 与 triggers disabled 两种配置
- **WHEN** 请求 `GET /api/supervisor/cost` 与 `GET /api/supervisor/triggers/status`
- **THEN** cost 响应 SHALL 含与 ledger 一致的 UTC 日期/used/reserved/unattributed 与最近 ledger 调用列表；`enforced=false` 时 `budget_exceeded=false`
- **AND** triggers 启用时 status SHALL 含源状态摘要（fs `tracked_files`/`initialized`）、self_writes（`recorded_at` ISO）、recent_evidence 与 last_evidence（`evidence_total`/`error_count` 非负，且 >20 条 evidence 时 `last_triggered_at` 仍由全量计算）
- **AND** `supervisor.enabled=true && triggers.enabled=false` 时 status 返回 200 且 `enabled=false`，`POST /api/supervisor/triggers/run-once` 返回 400 `triggers_disabled`

#### Scenario: Trace 列表与安全详情读取

- **GIVEN** 某 Bot 的 Worker run 产生了 `.asterwynd/traces/<run_id>.json`，目录中另有其他 Bot 的 trace、损坏 JSON、非法文件名与符号链接
- **WHEN** 请求 `GET /api/supervisor/traces?bot_id=<bot_id>` 与 `GET /api/supervisor/traces/{run_id}`
- **THEN** 列表 SHALL 只含该 Bot 的 run 摘要（status/duration_seconds/trace_ref/thread_id），跳过损坏/非法/符号链接文件且不 500
- **AND** 详情 SHALL 返回含 `steps` 的 trace 对象
- **AND** 非法 run_id（含路径穿越/绝对路径/保留名）或符号链接 SHALL 返回 400 且不访问 workspace 之外文件；不存在 run 返回 404

#### Scenario: Thread route 随 Fast/Slow 派发更新

- **GIVEN** `supervisor.enabled=true` 与确定性脚本 LLM
- **WHEN** 先以自由文本经 Slow Path Router 派发创建 Thread，再以同一 `thread_id` 提交第二条消息走 Fast Path
- **THEN** 第一次派发后 Thread `route` SHALL 为 `router`
- **AND** 第二次派发后 Thread `route` SHALL 为 `fast`
- **AND** `GET /api/supervisor/threads` 与 `GET /api/supervisor/threads/{thread_id}` 的 `thread.route` SHALL 反映最新值
- **AND** 旧 Thread JSON 缺少 `route` 字段时读取结果 `route` 为空串

#### Scenario: 禁用配置下新接口 403 且模块保持懒导入

- **GIVEN** 默认配置（`supervisor.enabled=false`）启动的 Web app
- **WHEN** 请求 `GET /api/supervisor/cost`、`GET /api/supervisor/triggers/status`、`POST /api/supervisor/triggers/run-once`、`GET /api/supervisor/traces`、`GET /api/supervisor/traces/x`
- **THEN** 每个响应 SHALL 为 403 且 `error="supervisor_disabled"`
- **AND** 仅 `import web.server` 后 `agent.supervisor` 与 `agent.triggers` 模块 SHALL NOT 出现在 `sys.modules`

### Requirement: Deliberation Web API/WS 与前端标签页

系统 SHALL 提供 `GET/POST /api/deliberations`、详情、报告分页、证据、取消、展示分组撤销、安全 workflow 图（含 edges）与 `/ws/deliberations/{id}`，以及顶层 `Deliberation` 标签页；入口默认关闭，Web 默认回环，非回环暴露必须鉴权并限流，所有接口 SHALL 按 workspace allowlist 与状态根隔离并执行每 workspace 并发/速率限制；列表/详情/报告/证据/工作流/WS SHALL 只返回脱敏有界安全投影，不提供 approve/apply/merge 或自动改代码端点/按钮。

#### Scenario: 默认关闭与跨 workspace 拒绝

- **GIVEN** `deliberation.web.enabled=false` 或未授权 workspace
- **WHEN** 调用任一审议 API/WS
- **THEN** 系统 SHALL 返回结构化 `deliberation_web_disabled` 或 `workspace_not_allowed` 拒绝
- **AND** 非属主取消 SHALL 返回结构化 `not_owner`/`already_terminal`

#### Scenario: 前端展示断言与证据映射且无审批按钮

- **GIVEN** 一次已完成的审议
- **WHEN** 用户打开 Deliberation 标签页查看结论与证据
- **THEN** 前端 SHALL 展示 disposition 分栏、assertion 的 predicate/expected/scope/params 与逐证据 relation/effective_relation/mapping_result、冲突/少数派/trace/成本（含实际 `aggregation_llm_calls`）
- **AND** SHALL NOT 展示原始输出或 approve/merge 操作
- **AND** SHALL 展示 Matters、可撤销展示分组与进度阶段状态，并在 orphaned/incomplete 终态退出 WS
