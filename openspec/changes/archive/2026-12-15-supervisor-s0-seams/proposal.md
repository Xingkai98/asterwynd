# Proposal: Super-agent S0 接缝补齐——会话级 follow-up 排队与 Web run trace 落盘

关联 issue：[#340](https://github.com/Xingkai98/asterwynd/issues/340)（S0 跟踪入口，父路线 [#339](https://github.com/Xingkai98/asterwynd/issues/339)）。

## Change Type

- primary: feature
- secondary: []

## Why

Asterwynd 的 Super-agent / 常驻 Personal Agent 路线（#339）把 **连续性** 与 **可证明性** 列为两个必须先在底座补齐的接缝。当前 Web 普通会话在这两处都会漏东西（基线 `ac3d4648`）：

1. **运行中第二条指令被静默丢弃。** 同一 session 已有 run 执行时，主 WebSocket 循环阻塞在 `await session_manager.run_session(...)`（`web/server.py:931-936`），不再读 socket；唯一消费者是 `_run_session_locked` 起的 `_receive_interactions`（`web/session.py:2065-2109`）。它只把 `approval_response` / `user_answer` / `ping` 交给 `route_interaction_message`（`web/session.py:618-674`），`chat` 帧既不命中交互路由、也不命中 `reset`/`cancel`，**直接落空**。
2. **另一条连接（另一 tab / 重连后的旧 tab）直接被拒绝。** `run_session` 看到 `session.run_lock.locked()` 就只给发起连接回 `run_in_progress` 错误并返回（`web/session.py:2042-2052`），消息不入库、不排队、不重试。
3. **Web 普通会话没有可落盘的执行 trace。** `TraceRecorder.write_to_file` 全仓只在 benchmark 路径被调用（`benchmarks/runner.py:405` 构造、`benchmarks/runner.py:666` 写出；`web/session.py` 构造 `AgentLoop` 后从未传入 `trace_recorder`，`web/session.py:2172-2179` 的 `session.agent.run(...)` 只传 `on_event` / `session_id` / `resume_snapshot`）。Web 会话结束后内存里的运行记录随进程/会话对象消失，无法离线复盘。
4. **trace 的事件链本身缺两段。** `TraceRecorder` 有 `run_started` / `llm_iteration` / `tool_call` / `tool_result` 等（`agent/trace_recorder.py:93-310`），但没有 `user_message` step；`record_completion` 由 benchmark runner 调用，Web run 从不记录；错误或取消的 Web run 没有终态 `completion` 证据。
5. **resume 首轮 trace 会缺 `run_started`。** `AgentLoop._run` 的 resume 分支（`agent/loop.py:731-771`）按既有语义不发 `run_started` 事件，也不调 `trace_recorder.record_run_started`（该调用只在非 resume 分支 `agent/loop.py:784-790`）；web 重启恢复后的首次 run 若要落盘完整因果链，必须在 Web 侧补齐，且不改既有事件语义。

对目标岗位叙事而言，这是一条 **Personal Agent 连续性 + 可证明性** 的地基：只有先做到「并发跟进不丢、顺序确定、完整落盘可回放」，后续的常驻 Worker、事件驱动 Trigger、跨 run 身份与成本闸（S1–S5）才有可靠底座。本 change 只做 S0 的两个接缝，不做 steer / 常驻 / 触发器。

## What Changes

1. **会话级内存 follow-up 队列（默认开启，有界，用户态会话）**
   - `AgentSession` 持有 session 级、FIFO 的内存队列；等待项始终留在 `session.followup_queue`（任何 `await` 之前已入队，只有即将执行的那一条被 `popleft()`），消息项保留文本与 images 参数。锁空闲 `allow_queue=True` 调用的本次消息以 `capacity_exempt` 在硬上界 `max_size + 1` 内入队（`__len__`/`position` 计入；普通 follow-up 最多 `max_size` 条，取消/收尾不改变计数）；队列达硬上界时同步 `popleft` 一条残留腾位、立即入队本次消息再执行被取出的残留，由 FIFO 自然得到「残留 → 本次 → 新消息」顺序；`reset` 清空全部等待项（含仍在等待的本次消息）。
   - 同一用户态 session（`chat` / `persona_chat`；群内 `room_member` 禁用队列以保留 `WebSessionRunner` 契约）已有 run 执行时：
     - 从**任意连接**调用 `run_session(..., allow_queue=True)` 申请运行：不再回 `run_in_progress` 拒绝，而是入队并立即返回；
     - 从**运行中的同一连接**通过 WebSocket 再发普通 `chat` 帧：`_receive_interactions` 将其入队，而不是静默丢弃（运行中 slash 帧保持忽略；slash 命令触发的 run 用 `allow_queue=False` 显式拒绝排队）。
   - 队列在持有 `run_lock` 的 drain 环路内消费：当前 run 结束后按 FIFO 每次取一条启动新的 `AgentLoop.run`；非 resume 每条消息独立产生 `run_started` / `done` / turn outcome / trace（resume 首轮沿用既有不发 `run_started` 事件语义），派发本身不调用 LLM。
   - 队列满时给提交连接回定点 `error`（`code: queue_full`），不改动已有队列和当前 run；通过锁占用分支或运行中 chat 帧入队成功时给提交连接回 `message_queued` 事件（含 `session_id`、`position`；锁空闲 `allow_queue=True` 的本次调用不发该回执，调用本身阻塞到执行完成），回执发送抗 run 结束边界取消；前端将 `queue_full` 作为非终态错误展示。
   - `allow_queue=False`（slash 命令触发 run、`WebSessionRunner`）完全绕过队列：锁占用时回 `run_in_progress`；锁空闲时单次运行、不排空残留，且运行期间暂停入队——同连接 receiver 与跨连接锁占用分支的新 chat 都显式回 `run_in_progress`（不入队、不回 `message_queued`），避免无 drain 者滞留；receiver 仍处理审批/提问/ping。slash 命令的 skill activation 仅在 run 确实会启动前排队。正常 drain 收口时 receiver 停止后继续排空边界入队项；外层取消分支只停止 receiver 并保留队列、不启动新 run。
   - `web.followup_queue_enabled`（默认 `true`）关闭时恢复既有行为：`run_session` 回 `run_in_progress`，同连接 chat 帧保持忽略。
   - `web.followup_queue_max_size`（默认 `20`，正整数校验、拒绝 bool）控制队列容量。
   - `reset`（连接内接收路径与主循环路径）、`remove_session`、`unload_session` 清空队列；`cancel` 帧保持既有语义（只失败 pending 交互，不清队列）；drain 被取消时未启动等待项保留并在下一次 drain 按 FIFO 续跑。
   - **明确不做**运行中 steer / 同 turn 注入、slash 命令排队、跨进程持久化队列、subagent manager 忙时排队。
2. **Web run trace 落盘**
   - 每个 Web run（含队列后续 run、错误 run、取消 run、恢复会话首轮 run）生成 fresh `run_id`，构造 `TraceRecorder` 并传给 `AgentLoop.run`；run 终态后把 JSON 原子写入 `<workspace_root>/.asterwynd/traces/<run_id>.json`（workspace root 缺省回退 cwd，与 `SessionStore` 的 `_store_for` 口径一致）。实现采用同目录临时文件 + 显式 UTF-8 + `os.replace`，并对 `run_id` 与目标目录做包含校验。
   - 新增 `TraceRecorder.record_user_message`（文本有界，保留 `image_count`），trace 事件链最小包含：`run_started` → `user_message` → `llm_iteration` / `tool_call` / `tool_result`（实际发生时）→ `completion`，且 `completion` 是最后一步（`AgentLoop.run` finally 配对修复等 trace step 若发生须在其之前）。
   - `completion.status`：正常终态 `completed`；run 异常 `error`（错误 run 也有 `completion=error`）；取消 `cancelled`。正常路径延迟 `done` 广播到 `AgentLoop.run` 返回且 trace finalize 之后，保证客户端收到 `done` 时文件已写完、live 事件序列不变。
   - resume 首次 run：不改 `AgentLoop` 既有「不发 `run_started` 事件」语义，Web 持久化层补录 trace 链头（按 step 存在性去重）。
   - 落盘失败（路径非法 / 权限 / 磁盘 / 序列化 / 替换）只记录 warning、清理临时文件，**不影响** run 事件、turn outcome、会话持久化与后续 run。
   - 不改 `TraceRecorder` 的 `schema_version`（保持 `1.1`，新增 step type 是既定开放性扩展）；不引入 OTel exporter、不做 trace 轮转/清理。
3. **文档与面试叙事**
   - 更新 `docs/architecture.md` 的 Web UI 章节；更新 `docs/interview-script/` 对应问题与 `docs/interview-bullets/resume-bullets.md`，把 S0 的连续性/可证明性设计纳入面试讲稿与简历亮点。
   - 在 `asterwynd.example.yaml` 的现有 `web:` 段记录两个新配置项。

## Capabilities

### New Capabilities

无新能力域。

### Modified Capabilities

- `web-ui`: Web Chat 新增会话级 follow-up 排队语义（并发连接、同连接接收任务、容量/满队列/关闭回退、reset 清理、显式 `message_queued` / `queue_full` 事件）。
- `observability`: Web run 新增 trace 落盘契约（固定路径、`run_started`/`user_message`/`completion` step、错误/取消终态、原子写与失败隔离）。

## Reference Implementation Research

- research_tier: full
- status: enabled
- reason: 涉及 WebSocket 会话并发语义、Agent run 边界调度、trace 持久化与隐私/失败隔离，且走完整 grill + 对抗设计环，命中 `full` 判据；同时对齐 Personal/Super-agent 当前业界对「运行中 follow-up」与「可回放执行记录」的公开实践。
- research questions:
  1. Personal/Super-agent 的连续性接缝：业界如何处理 agent 运行中到达的用户 follow-up？是 steer 注入当前 turn 还是排队到 turn 边界？排队状态如何对用户/调用方显式可见，避免「看起来接受、实际丢失/无限等待」？
  2. Web/服务端 run 边界的执行记录如何落盘并离线复盘？最小因果链需要哪些事件、如何绑定 run/session 身份、写盘失败或遥测失败如何与主流程隔离？
  3. 错误/取消路径的终态如何记录，隐私（prompt / tool 内容）边界如何保持与既有 trace 一致？
  4. 本仓库现有实现与上述实践的具体差异是什么，哪些在 S0 应以最小改动补齐、哪些必须推迟到后续阶段？
- findings:
  1. **Claude Code 官方交互文档**把运行中输入定义为排队而非打断：输入消息按 Enter 会被 queued，Claude 处理工具调用过程中排队消息在工具完成后**同一 turn**内送达；若 turn 结束时仍未发送，则按输入顺序发出；命令与 `!` shell 命令等 turn 结束逐个执行；`Ctrl+Enter`（`chat:sendNow`）可立即发送；`Esc` 中断 turn 但保留队列。来源：<https://code.claude.com/docs/en/interactive-mode>（`## Queue messages while Claude works`）。
  2. **Claude Agent SDK TypeScript 参考**给出更细的优先级契约：`SDKUserMessage.priority` 默认/`'next'` 为同一 turn 当前工具调用结束后读取（turn 已结束则开下一 turn），`'later'` 为等当前 turn 结束后作为新 turn 发送，`'now'` 为立即打断或在可后台化时转后台。说明「运行中消息」的语义空间至少包含 **next（同 turn 注入）/ later（turn 边界排队）/ now（中断）** 三档，S0 只能选边界明确、不破坏 tool-call 消息链的 `later` 档。来源：<https://code.claude.com/docs/en/agent-sdk/typescript>（`SDKUserMessage.priority`）。
  3. **Codex 帮助文档与社区缺陷记录**：官方帮助中心描述了运行中 follow-up 的 `Steer`（加入当前 run）与 `Queue`（保存到当前工作完成后的下一 run）两种模式（CLI 上分别对应 Enter / Tab 的交互习惯）；Codex 仓库 issue #13892 记录了把 queued follow-up 与已移除的 pending steer 状态混在一起，导致 UI 显示「pending steer」、消息看似接受却发呆/延迟执行、无法判断状态的问题；其期望是「queued follow-up 要么在当前 turn 结束后确定性地开始，要么清楚说明为何被阻塞」。对本 change 的启示：**队列必须显式可见、顺序确定、满/禁用必须有明确拒绝语义**，不能静默吞掉。来源：<https://help.openai.com/en/articles/11369540-codex-rate-card>、<https://github.com/openai/codex/issues/13892>。
  4. **Claude Code / Agent SDK 可观测性文档**：Agent SDK 跑的是带 OTel 插桩的 CLI，traces（beta）按 `claude_code.interaction` 根 span → `claude_code.llm_request` / `claude_code.tool` 子 span 组织；遥测默认关闭，提示/工具内容默认脱敏（需显式 gate 打开），**遥测 exporter 失败默认静默、不打断 agent run**；`session.id` 作为统一属性用于关联；支持 W3C `TRACEPARENT` 把外部 span 接成父上下文。这支撑「落盘失败隔离」「有界/脱敏默认」「run/session 身份绑定」三个设计点。来源：<https://code.claude.com/docs/en/agent-sdk/observability>、<https://code.claude.com/docs/en/monitoring-usage>。
  5. **Claude Agent SDK Sessions 文档**：session 持久化保存的是对话历史而非文件系统；支持 continue（最近会话）/ resume（指定 session id）/ fork（复制历史后分叉），`persistSession: false` 可关；恢复依赖稳定的 session id。说明「turn 边界队列 + 可恢复 session 身份」是 agent 连续性的底座；但 S0 不引入跨进程持久化队列，仅把当前进程内的连续性接缝补对。来源：<https://code.claude.com/docs/en/agent-sdk/sessions>。
  6. **OpenTelemetry GenAI semantic conventions（agent spans，Development）**：操作名用 `gen_ai.operation.name`（`invoke_agent` / `invoke_workflow` / `execute_tool` 等），`gen_ai.agent.id` 要求是稳定 agent 身份而不是每次 run 的随机 id，会话关联字段语义跨多条 trace；错误通过 `error.type` / span 状态记录。对本仓库的映射：我们已有稳定 `session_id` + 每次 run 的 `run_id`，本地 trace 文件应显式保留两者；不把 per-run id 冒充稳定 agent id；不引入 OTel SDK 作为 S0 依赖（本地 JSON 文件即可离线复盘）。来源：<https://github.com/open-telemetry/semantic-conventions-genai>（`docs/gen-ai/gen-ai-agent-spans.md`）。
  7. **本地参考仓库与代码图**：本工作区没有 `.dev/reference-repos.txt`（无配置的本地参考仓库），也没有可用的跨仓 codegraph 索引；因此未做本地参考仓库对比，结论以上述官方文档 + 对基线 `ac3d4648` 源码的逐行核对（`web/server.py`、`web/session.py`、`agent/loop.py`、`agent/trace_recorder.py`、`agent/config.py` 及既有测试）为依据。该限制不影响本 change 的设计收敛。
- design impact:
  - **D1**：S0 采用 **turn 边界 later 语义**（当前 run 结束后按 FIFO 起新 run），不做 steer/now；避免在 `AgentLoop` 迭代中途注入破坏 tool-call 配对，也避免引入 `Message.source`（属 S2/S3）；在文档和 spec 中明确本 change 不承诺同 turn 送达。
  - **D2/D3**：队列放在 `AgentSession` 内存并按 session 隔离；`run_lock` 仍是唯一执行权所有者，drain 在锁内完成；容量默认 20（与 `SubagentManager.max_queued_runs=20` 先例一致），超限回显式 `queue_full`，成功入队回显式 `message_queued`；提供 `followup_queue_enabled` 关闭回退到旧行为。
  - **D5**：Web run trace 落本地 `<workspace>/.asterwynd/traces/<run_id>.json`，路径与 `SessionStore` 同族；使用 `TraceRecorder` 既有有界预览语义 + 原子写 + 异常吞掉记 warning；`completion` 终态覆盖 `completed`/`error`/`cancelled`，错误路径显式 `completion=error`；resume 首轮由 Web 侧补齐 `run_started`，不改 `AgentLoop` 既有「resume 不发 run_started 事件」语义。
  - **D6**：新增 `web.followup_queue_enabled` / `web.followup_queue_max_size` 两个配置项（默认开启/20），严格校验；示例配置与架构/面试文档同步。

## Impact Analysis

| 影响面 | 说明 |
|--------|------|
| `web/followup_queue.py`（新增） | 纯数据结构 `PendingUserMessage` / `FollowupQueue`：FIFO、容量、入队结果（成功/满）、清空；不持有 asyncio 状态，便于单测。 |
| `web/session_trace.py`（新增） | `WebRunTrace`：每 run 的 `TraceRecorder` 构造、`run_started`/`user_message` 补录与链头顺序重排、终态 finalize（completed/error/cancelled）、同目录 tmp + UTF-8 + `os.replace` 原子写 `.asterwynd/traces/<run_id>.json`、失败 best-effort 清理与隔离、锚定 workspace root 的路径校验。 |
| `web/session.py` | `AgentSession` 持有队列与启用开关（由 `SessionManager` 按 `WebConfig` 注入，排除 `room_member`）；`run_session` 锁占用分支入队；锁空闲按「残留 → 本次 → 新消息」FIFO drain（等待项始终留在队列，`allow_queue=False` 完全绕过队列）；receiver 生命周期提升到整段 drain；`_receive_interactions` 捕获运行中普通 `chat` 帧入队、`reset` 清空、`cancel` 只 fail-pending；`_send_receipt` 抗取消；`_run_session_locked` 接入 `WebRunTrace`、把用户消息/图片构造移入 `run_agent` try、延迟 `done` 到 `agent.run` 返回且 finalize 后广播（可空不伪造）、取消 finalize 放在 `agent_task` 收尾后；`remove_session`/`unload_session` 清理队列；`WebSessionRunner` 传 `allow_queue=False`。 |
| `web/server.py` | slash `run_agent` 分支传 `allow_queue=False` 且仅在锁空闲时 `skill_runtime.queue_activation`（防被拒后 activation 泄漏给下一个 run）；主循环 `reset` 经 `remove_session` 清队列；其余协议不变。 |
| `agent/trace_recorder.py` | 新增 `record_user_message(content, image_count)`（非 full_trace 时按 `bound_text` 有界化）；`schema_version` 仍为 1.1。 |
| `agent/config.py` | `WebConfig` 新增 `followup_queue_enabled: bool = True` 与 `followup_queue_max_size: int = 20`（新常量 `DEFAULT_FOLLOWUP_QUEUE_MAX_SIZE`）；`_parse_web_config` 严格解析并拒绝 bool 当整数。 |
| `web/static/chat.js` | `ERROR_MESSAGES` 增加 `queue_full` 中文可读文案；新增 `isQueueFullError` 非终态判定并在 `case 'error'` / 完成态包装器使用（不清 `currentAssistantMsg`、不收尾工具行、不重置发送状态）；`message_queued` 被现有 switch 忽略，S0 不新增队列 UI。 |
| `asterwynd.example.yaml` | `web` 段补充两个配置项的示例与说明（注释/默认注释）。 |
| 测试 | 新增队列纯函数/配置解析/trace recorder/session trace 单测；新增 `tests/web_tests/` WebSocket 集成与端到端 trace 落盘测试（真实 uvicorn + websockets）；调整既有 `run_in_progress` / `test_multi_session` 并发测试为禁用配置回归；更新无参 fake agent 的 `run` 签名与 no-done 断言；更新 JS harness 提取真实 `ERROR_MESSAGES` 并测 `isQueueFullError`。 |
| 文档 | `docs/architecture.md` Web UI 章节、`docs/interview-script/questions/Q09-observability.md`（trace 落盘）、`docs/interview-script/questions/Q02-agent-loop.md`（follow-up 边界，可选小改）、`docs/interview-bullets/resume-bullets.md`、`docs/openspec-change-backlog.md`（立项与归档维护）、`openspec/specs/web-ui/spec.md` 与 `openspec/specs/observability/spec.md`（spec 同步，web-ui 含三处 MODIFIED）。 |
| 兼容性 | 默认行为变更：运行中 follow-up 不再被丢弃/拒绝，而是 FIFO 排队后执行；可用 `web.followup_queue_enabled: false` 恢复旧行为。新增 WebSocket 事件 `message_queued` 与错误码 `queue_full` 均为附加形状；新增 `.asterwynd/traces/` 运行期产物（已被 `.gitignore` 的 `.asterwynd/` 覆盖）。trace `schema_version` 1.1 不变，新增 `user_message` step 属 open-ended step type。群聊 `WebSessionRunner` 的 `run_in_progress`/`last_turn`/timeout 语义不变。 |
| 不影响 | `AgentLoop` 迭代/工具消息链协议、subagent manager、workflow scheduler 与预算、CostLedger、benchmark 报告 schema、CLI 入口、群聊编排器房间排队语义、既有 session snapshot schema。 |
| 安全 | 队列只存内存中的文本/images 参数，不绕过工具权限/审批/workspace 边界；入队不触发 LLM 调用；运行中 slash 命令不入队且被拒命令不泄漏 skill activation；trace 路径锚定 workspace root、校验 run_id 安全字符集/保留名与 symlink/junction 逃逸；trace 内容沿用 `TraceRecorder` 有界预览，不新增凭据/完整工具参数外泄面；落盘失败不改变 run 结果。 |

## Non-Goals

- 不做运行中 steer / 同 turn 注入 / `Message.source`（属 #339 的 S2/S3 与 #303）。
- 不做跨进程/崩溃恢复的持久化消息队列（#340 明确排除）。
- 不做 subagent manager 忙时 inbox 排队（S2）。
- 不做成本 ledger / 全局预算 / router / trigger / watchdog（S1/S3/S4）。
- 不做运行中 slash 命令、`set_mode`、image upload 帧的排队执行（保持既有行为，S0 只排队普通 chat 文本/images）。
- 不做 trace 轮转/清理/上传/OTel exporter；不扩展 trace `schema_version` 1.1 的结构；不做前端队列编辑/重排 UI。
- 不改群聊 `WebSessionRunner` 的 `run_in_progress` 语义、不改 benchmark 结果/基线格式。
