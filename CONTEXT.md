# Asterwynd 上下文

Asterwynd 是一个以拿到大厂 offer 为目标的 Coding Agent 项目。本词汇表定义需求、路线图、面试材料和设计文档中使用的项目语言。

## 语言

**Offer 导向项目**:
一个以能否帮助拿到大厂工程岗位 offer 为判断标准的项目；设计、范围、证据和叙述都必须服务于这个目标。
_避免_: 兴趣项目、通用框架、演示项目

**目标岗位**:
以 Agent 相关开发为主线的工程岗位，同时要求候选人具备 AI Infra、LLM 应用、RAG 和后端工程基本能力。
_避免_: 纯后端岗位、纯算法岗位、纯前端岗位、泛 AI 应用岗位

**Coding Agent 系统**:
一个能够理解代码仓库、修改代码、运行验证、记录过程并报告结果的 agent 系统。
_避免_: 通用聊天机器人、泛化 agent 框架

**Code Intelligence**:
服务 Coding Agent 系统的只读代码理解能力；当前阶段包含 workspace-aware repo map、文件级结构摘要、Python AST 符号提取、tree-sitter 多语言语法级符号提取，以及 Python LSP 语义工具（定义跳转、引用、hover、文档符号、工作区符号和诊断）。
_避免_: 纯文本 grep、通用 RAG 知识库、无降级策略的全量语义索引承诺

**LSP**:
Language Server Protocol；一种为代码编辑器和 agent 提供定义跳转、引用、hover、诊断等语义能力的标准协议。当 LSP server 不可用时，系统可降级到 repo map 和 tree-sitter 符号提取。
_避免_: 语法高亮器、轻量 repo map、通用知识库

**Repo Map**:
面向 agent 上下文选择的仓库结构摘要，帮助 agent 快速识别源码、测试、配置、入口模块和可提取符号；它是运行时可再生成的只读产物，不是需要提交的长期索引文件。
_避免_: 全量文件树转储、语义引用图、持久向量索引

**Project Root Marker**:
用于标识某个子目录属于一个独立项目边界的文件或目录名，例如 `pyproject.toml`、`package.json`、`go.mod` 和 `Cargo.toml`。
_避免_: 语言后缀、本身就是 workspace root、任意文件路径

**主线能力**:
围绕 Agent 运行时、工具调用、上下文管理、任务执行、可观测性和评测闭环展开的核心能力。
_避免_: 平均铺开所有 AI 方向、只堆功能点

**支撑能力**:
服务于主线能力表达的 AI Infra、LLM、RAG 和后端工程能力；它们用于增强项目深度，而不是替代 Agent 开发主线。
_避免_: 无边界扩展、为了覆盖而覆盖

**能力证明链**:
从面试要求到项目能力、实现、测试、benchmark 证据和面试讲述点之间的可追踪链路。
_避免_: 功能列表、路线图条目、简历 bullet

**需求讨论**:
针对单个能力点，在开发前明确目标、边界、行为、测试和验收标准的讨论过程。
_避免_: 随口想法、实现备注

**Agent Mode**:
一次 Agent 运行的顶层权限意图，用于约束工具可见性、工具执行权限和运行记录；具体路径、文件和命令安全仍由工作区策略约束。
_避免_: 仅靠 prompt 的行为建议、具体工具实现细节、工作区路径规则

**Tool Capability**:
工具能力；描述一个工具能够执行哪类操作，例如读取工作区、写入工作区、执行命令、读取网络资源、产生外部副作用、修改 agent state 或控制浏览器。它回答“工具能做什么”，不回答“工具来自哪里”或“风险多高”。
_避免_: 工具来源、风险等级、具体工具名称

**Tool Risk Level**:
工具风险等级；描述工具默认安全风险，例如 low、medium、high。它回答“这个工具默认风险多高”，不回答“工具来自哪里”。高风险工具可能来自内置工具，也可能来自外部工具。
_避免_: 外部来源标记、是否只读、mode 名称

**Tool Origin**:
工具来源；描述工具由哪个来源提供，例如 builtin、mcp、plugin、subagent 或 browser。它用于审计、展示、默认策略推导和排查，不应直接替代权限判定。
_避免_: dangerous 标记、风险等级、工具能力

**Permission Profile**:
Agent Mode 绑定的工具权限配置，用 capability、risk level、origin 和 allow/deny override 决定工具可见性和执行权限。它让 `plan`、`read_only`、`build` 等 mode 不必硬编码为某个 boolean 组合。
_避免_: 单个工具权限、WorkspacePolicy 路径规则、用户审批流程

**Plan Mode**:
一种面向分析、方案制定和人工确认的 Agent Mode；它在只读权限边界内产出可审批的 Plan Document，并可同步生成机器可读的 Planning State。
_避免_: 执行实现、任务调度器、执行期 todo list

**Planning State**:
一次 Agent 运行中的结构化计划状态，描述 Plan Document 中可跟踪的步骤、每个步骤的状态以及简要说明；它是运行时可观察状态，不是 Plan Document 本身，也不是执行调度器。
_避免_: 完整设计文档、任务队列、人工审批流

**Plan Item**:
Planning State 中的单个可跟踪步骤，包含稳定标识、内容、状态和可选说明；它可作为执行期 todo 的输入，但不等同于已经开始执行的任务。
_避免_: 整个计划文档、后台任务、工具调用记录

**Plan Document**:
Plan Mode 产出的人读 Markdown 方案，说明目标理解、实施步骤、风险、边界和建议验证方式；它可以先作为草案随讨论更新，定稿后成为人工确认和后续 build mode 执行的依据。
_避免_: Planning State、执行期 todo list、自动审批结果

**Session ID**:
一次交互式会话的可复制标识；Web 中对应一个浏览器聊天会话，CLI 交互模式中对应一个 REPL 会话，未来 TUI 中对应一个 TUI 会话。
_避免_: 单次 Agent 运行、benchmark 批次编号、鉴权凭证

**Run ID**:
一次 Agent 运行的可复制标识；同一个 Session ID 下可以产生多个 Run ID。
_避免_: 交互式会话、benchmark 批次编号、分布式 tracing 标识

**CLI 交互模式**:
一个低依赖的多轮终端入口，适合 SSH、无浏览器环境和最小调试路径；它长期保留，但不承接复杂多面板终端体验。
_避免_: TUI 替代品、完整终端工作台、废弃入口

**TUI**:
未来面向复杂多轮终端体验的交互界面，承接工具结果展开、Planning State、diff/test 面板和快捷键等能力；它复用核心运行语义，不替代 CLI 单轮运行或 CLI 交互模式的低依赖入口价值。
_避免_: 另起一套运行协议、普通 CLI 输出、多轮 CLI 的简单别名

**Tool Result Spill**:
把陈旧的工具结果正文从对话消息中替换为「有界预览 + 可回读引用」的有界化过程；新鲜结果保留全文，已消费一轮且（滑出近期窗口或单条超阈）后替换，被替换处可按引用无损回读。它约束的是工具结果这一池子的常驻体量，不等于压缩摘要（后者有损、面向整段历史）。
_避免_: 有损摘要压缩、静默丢弃工具结果、无限期常驻全文

**ToolResultSpiller**:
承载工具结果有界化（spill）的单一深模块（`agent/memory/tool_result_spiller.py`）；对外只暴露「标记消费」「重置消费状态」「执行剪枝并返回统计」三类操作，把剪枝判据调用、迭代消费状态与 token 缓存失效等实现细节全部隐藏。它只产出统计，不持有事件发射或轨迹记录器——可观测由 AgentLoop 编排。
_避免_: MemoryManager 内联的剪枝方法、事件发射职责、把可观测账本有界化混入同一模块

**Agentic Serving**:
把 Coding Agent 的真实请求形状（多轮会话、共享稳定前缀、并行子 agent、工具调用拆分、workflow 关键路径、多副本）带到推理 serving 层的跨仓库能力线；asterwynd 负责客户端契约/trace/replay，NanoServe 负责 prefix cache、调度与路由。它服务于 Agent 主线，不把项目改写成纯推理引擎。
_避免_: 通用推理框架、GPU kernel/量化优化、只跑吞吐数字的 serving demo

**Serving Trace**:
请求级 append-only JSONL（`serving-trace/1`），记录每条 LLM 请求的身份、send-based TTFT、语义 delta 间隔、usage/缓存 token、重试与最终状态；它不捕获 prompt/回复正文，默认关闭，与任务级 `trace.json` 解耦。
_避免_: 任务 step trace、exact payload capture、SLO 证据

**Prefix Group**:
对实际 outbound payload（model + 稳定 system 段 + 稳定 tools）做 canonical JSON 文本 hash 得到的稳定前缀组 key（`sha256:<64 hex>`）；不依赖 tokenizer，也不从 Anthropic `CachePlan` 反推。
_避免_: token 级 block hash、每轮变化的注入层、CachePlan 断点位置

**Prefix Epoch**:
按 serving session 单调递增的稳定前缀代数；只有 root/session-owner loop 在 compaction 成功或自己的稳定 prefix group 变化时递增，并先 write-ahead 持久化。引擎收到更高 epoch 时释放该 session 的低 epoch lease；子 agent 只继承、不递增。
_避免_: 按 prefix group 独立 epoch、子 agent 自行 bump、每轮普通消息递增

**Session Pin（Pin Lease）**:
NanoServe 引擎内的软保留机制：携带 session + prefix-group 的请求在首次成功 prefill 后，按前缀顺序 pin prompt 的有界头部；pin 使用 refcount 语义，带 idle TTL、块/lease cap 与 priority 回收，客户端不需要显式 unpin。它不等于跨副本持久化或整段对话复用。
_避免_: 显式 unpin 控制面、KV offload、pin 输出 token、无限期保留

**Arrival-based TTFT**:
从 workload 计划到达时刻起算的 TTFT（`queue_delay + service TTFT`），是 replay 的 headline 与唯一 SLO 口径；它把 serial 臂/安全阀造成的排队真实计入。
_避免_: send-based service TTFT、只统计成功请求、引擎内部 TTFT

**Goodput**:
单位测量窗口内同时满足全部已配置 SLO 阈值的完成请求数（req/s）；SLO 分母是所有已到达请求（含 error/timeout），未配置 SLO 时 goodput 为 null，改报 throughput。
_避免_: 总吞吐、只对成功请求算的 SLO 达成率、USD 成本

**Workflow-aware Scheduling**:
利用 workflow DAG 的结构信息给每个节点请求派生 priority（hop-count critical path/slack proxy，不做时长预测）和可选 deadline，并由 NanoServe 的 `priority_deadline` 策略按 priority/EDF + queue-wait aging + starvation guard 排序；v1 不主动抢占 running，容量饱和时高优先级仍可能等待。
_避免_: 纯请求级 priority、在线时长预测、复用 `deadline_s`、声称消除所有优先级反转

**Prefix-affinity Routing**:
NanoServe router 的多副本选择策略：已有 session 优先粘性表，新 session 用 prefix-group（或 session-id）做 rendezvous，热点时按 in-flight/429 触发 least-loaded fallback；粘性表只记录实际服务副本。它只做亲和路由，不搬运跨副本 KV。
_避免_: 全局 KV 索引、精确缓存事件订阅、round-robin 别名、生产级 HA 承诺
