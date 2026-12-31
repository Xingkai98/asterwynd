# Asterwynd OpenSpec 项目说明

## 项目目标

Asterwynd 是一个面向大厂 Agent 相关开发岗位的 Coding Agent 系统项目。OpenSpec 是后续需求和能力规格的 source of truth，用来连接项目定位、实现行为、测试证据和面试叙事。

## 规格原则

- `openspec/specs/` 记录当前已经确认的系统规格。
- 当前规格只能描述代码和项目文档已经成立的行为。
- 尚未实现的能力域可以保留目录和状态说明，但不得写成已交付能力。
- 新功能必须先通过 `openspec/changes/<change-id>/` 描述需求 delta，再进入实现。
- 涉及 AgentLoop、工具协议、CLI、Web、benchmark、workspace safety 的变更必须同步测试策略。

## 文档语言

项目文档使用中文。代码、代码注释、公开 API、命令参数和文件名保持英文。提交信息使用中文。

## 能力域

- `agent-runtime`: AgentLoop、消息循环、停止条件和 tool-call 协议。
- `configuration`: 结构化配置文件、环境变量覆盖和入口层配置解析。
- `agent-modes`: 单轮、交互、Web、benchmark 等运行入口和未来模式边界。
- `planning`: Plan Document、PlanningManager、结构化 planning state、状态事件和展示语义；持久化 todo 和跨端计划执行工作流仍由后续 change 定义。
- `tool-system`: 工具协议、注册、schema、执行、错误和权限元数据。
- `coding-tools`: 文件、搜索、编辑、命令和 diff 检查工具。
- `research-tools`: WebSearch、WebFetch 等联网研究工具。
- `workspace-safety`: 路径、敏感文件、命令和 git diff 安全边界。
- `memory-context`: 消息历史、AutoCompact 和上下文保留策略。
- `skills`: Markdown skill 加载、匹配和注入。
- `subagents`: 子 agent 委托、ParentChannel、结果回传和取消。
- `mcp-integration`: MCP 集成，当前为预留能力域。
- `code-intelligence`: RepoMap、SymbolSearch、tree-sitter 多语言符号提取、Python AST 符号提取，以及 Python LSP 语义工具；多语言 LSP 官方验证、跨仓库索引和语义检索仍为后续能力。
- `browser-computer-use`: 浏览器和桌面操作，当前为预留能力域。
- `cli`: Typer 命令入口和非交互运行。
- `tui`: 终端 UI，当前为预留能力域。
- `web-ui`: FastAPI、WebSocket、Chat/Debug 页面、群聊与工作流视图，以及 Supervisor v1 的 Bots Tab（紧凑版 v2 前端与只读证据接口）。
- `benchmark`: 任务 schema、runner、artifact、hidden tests 和结果汇总。
- `change-documentation`: OpenSpec change 的 proposal、spec、design、diagnosis 和 tasks 文档流程。
- `dev-workflow-gate`: 开发流程门禁的承载边界——witnessloop `gate / check` 承载流程骨架，本仓瘦 checker 承载 6 条项目规则，Bash-only guard 提供本地写前拦截，`platform_gate.py` 保留 branch protection 配置即代码。
- `cost-governance`: CostLedger 时间戳/日 rollup/unattributed 桶、全局 USD 日预算与分派前预扣、预算 preflight 与拒绝语义（change `supervisor-s1-cost-gates`）。
- `supervisor`: Bot 持久身份/会话/home 记忆、Thread 元数据（含展示用 `route`）+ RoomLog 复用（真相源边界）、每请求 read_only Supervisor Router（9 工具白名单）、Fast/Slow 路由（去重/自激抑制/排队）、Worker inbox/结果摘要/trace/取消超时失败/预算与 CLI/Web 入口（change `supervisor-s2-bot-thread-worker`）；只读 Trigger 框架（cron/fs 源、self-write 抑制、事件证据与非 daemon `triggers list|run-once` 入口；change `supervisor-s3-readonly-triggers`）；Bots Tab 所需的活动派生字段与只读证据接口（change `web-supervisor-bots-tab`）。
- `platform-gate`: branch protection 的目标状态声明（`scripts/platform-gate.json`）、幂等 `--apply` 与漂移检测 `--verify`。

## Change 文档约束

OpenSpec 的 `spec-driven` schema 已包含 `proposal`、`specs`、`design` 和
`tasks` artifacts。Asterwynd 在此基础上采用以下项目级规则：

- 非平凡 change 必须包含 `design.md`，用于记录详细设计和关键技术取舍。
- bug、回归、工具不可用、故障复盘和调研驱动的 change 必须包含 `diagnosis.md`。
- `diagnosis.md` 记录症状、复现、证据、假设、根因、修复选项、推荐方案和回归测试要求。
- `design.md` 记录目标、非目标、当前架构、方案、接口、配置、错误处理、测试策略、替代方案和风险。
- `proposal.md` 不承载详细实现；spec delta 不承载问题定位过程；`tasks.md` 不替代设计。
- `proposal.md` 必须包含 `## Change Type`，声明 `primary` 和 `secondary` 类型。
- 瘦 checker 只读取 `primary` 判断 docs 豁免；类型并集的章节要求已退役为人工评审，不再由本地脚本机械校验。
- 新建 `tasks.md` 应参考 `openspec/templates/tasks.md`，保留通用验证项，并按影响面补充 benchmark、Web、TUI、browser 或外部集成 smoke。
- change delta spec 的语法与引用完整性由 `openspec validate --all --strict` 负责；capability 映射与 current spec 同步任务不再由瘦 checker 校验。
- 非平凡 change 开发前必须用 `grilling` 审视 `design.md`，逐项确认实现细节、依赖、风险、测试策略和文档影响；如果当前环境没有该 skill，必须按同等标准充分追问并记录最终方案。
- change 实现 PR 应同时包含归档收尾：归档到 `openspec/changes/archive/YYYY-MM-DD-<change-id>/`，并从 `docs/openspec-change-backlog.md` 移除；backlog 只记录未实现或因明确阻塞临时已完成待归档的 active change。

当前 OpenSpec CLI 可通过 `openspec status --change <id>` 检查 schema
artifact 完成状态。`diagnosis.md` 属于人工评审约定，瘦 checker 不再机械检查。

瘦项目规则 checker 只做六条机械校验：RIR、Impact Analysis、benchmark smoke 任务、tasks 与归档点完成度、backlog 一致性、building review 的 `## 闭环出口` PASS。change 契约、review manifest、grill stage 证据与受保护写入解释由 witnessloop `gate / check` 负责；设计内容是否合理不由脚本判断，开发前必须完成 `grilling` 或等价设计追问，并由人工审核 `design.md` 后确认通过。
