# Design: Super-agent S0 接缝补齐——会话级 follow-up 排队与 Web run trace 落盘

## Context

### 现状测绘（基线 `ac3d4648`）

1. **同连接运行中消息被丢**：WebSocket 主循环在 `web/server.py:931-936` 同步 `await session_manager.run_session(...)`，运行期间不再调用 `ws.receive_json()`。`_run_session_locked` 另起 `_receive_interactions`（`web/session.py:2226-2229`）只消费交互帧：`route_interaction_message`（`web/session.py:618-674`）处理 `approval_response` / `user_answer` / `ping`，其余帧回到 `_receive_interactions` 后仅处理 `reset`/`cancel`（`web/session.py:2106-2109`）。`chat` 帧既不匹配交互、也不匹配 reset/cancel，被消费后无副作用丢弃。
2. **跨连接并发被拒**：`SessionManager.run_session` 用 `session.run_lock.locked()` 做互斥（`web/session.py:2042-2052`）；锁被占用时只给提交连接 `channel.send_to` 发 `{"type":"error","data":{"message":"another run is already in progress","code":"run_in_progress"}}` 并 return，消息不进入任何结构。`AgentSession.run_lock` 注释（`web/session.py:1525-1527`）与 `last_turn` 约束（`web/session.py:1536-1540`）明确一轮 run 串行化是硬约束。
3. **Web 无 trace 接线**：`web/session.py:2172-2179` 调 `session.agent.run(session.messages, on_event=on_event, session_id=session.session_id, resume_snapshot=session.resume_snapshot)`，没有 `trace_recorder` / `run_id`；`web/session.py` 只导入 `iter_failure_steps`（`web/session.py:38`），用于读取 workflow 节点已有的 trace 投影。`TraceRecorder.write_to_file`（`agent/trace_recorder.py:330-331`，已有 `encoding="utf-8", errors="replace"`，但非原子、不建目录）全仓仅 `benchmarks/runner.py:666` 调用。
4. **trace 缺 user_message / completion**：`TraceRecorder` 有 `record_run_started` / `record_iteration` / `record_tool_call` / `record_tool_result` / `record_completion`（`agent/trace_recorder.py:93-310`），但无 `record_user_message`；`record_completion` 只在 benchmark runner 的终态路径调用（`benchmarks/runner.py:449/491/520/575/644/651` 与 `benchmarks/agent_runner.py:436`），Web 侧从不记录。
5. **resume 首轮无 run_started**：`AgentLoop._run` 的 resume 分支（`agent/loop.py:731-771`）只 log，不调用 `hooks.on_run_started` / `trace_recorder.record_run_started` / `on_event("run_started")`；这些只在非 resume 分支（`agent/loop.py:772-790`）执行。既有测试与注释明确保留该事件语义（`tests/web_tests/test_server.py:988`「resume run 按 AgentLoop 既有语义不重复发 run_started」）。
6. **既有错误语义与测试**：`tests/web_tests/test_reconnect_pending_interaction.py:296-319` 断言另一连接发送 chat 时**只**发起连接收到 `run_in_progress`；`tests/web_tests/test_multi_session.py:766-789` 占锁后调用 `run_session` 并断言收到 `already in progress`；`tests/web_tests/test_session.py:1077/1102/1125` 的 fake agent `run()` 签名不含 `trace_recorder` / `run_id` 且从不发 `done` 事件（`test_reasoning_disabled_emits_visible_event_once` 依赖 finally 的 `reasoning_disabled` 事件到达）；`tests/web_tests/test_llm_error_detail_js.py` 校验 `readableErrorMessage` 时 mock 了 `ERROR_MESSAGES`。`tests/web_tests/test_group_chat_team.py:278-294` 与 `web/session.py:2333-2339` 的 `WebSessionRunner` 在调用 `run_session` 前先检查锁并返回 `run_in_progress`。
7. **配置面**：`WebConfig`（`agent/config.py:438-453`）目前只有 `workspaces`、`question_timeout_seconds`、`approval_timeout_seconds`；`_parse_web_config`（`agent/config.py:1538-1569`）用 `_parse_timeout_seconds`（`agent/config.py:1572-1582`）显式拒绝 YAML bool 被当成 int；`_parse_bool(raw, path, field_name)` 已存在（`agent/config.py:1994-1997`）。示例配置在 `asterwynd.example.yaml:119-125` 的 `web` 段。
8. **既有 spec 冲突**：正式 `openspec/specs/web-ui/spec.md` 有三处与新行为直接冲突的条款：`:558-567`「同一 session 并发发送被拒绝」、`:1274-1280`「run 进行中断连重连后发新消息被拒」、`:1497/1516-1521`「工具调用与结果按到达顺序配对」中「`done` / `error` 事件到达即收尾未配对行」（与 `queue_full` 非终态错误冲突）。本 change 必须以 `## MODIFIED Requirements` 显式改写三处，不能只 ADDED。
9. **Web 前端 error 会走终态 UI**：`web/static/chat.js:672-676` 的 `case 'error'` 会清 `currentAssistantMsg` / `settleOrphanToolRows()`；`web/static/chat.js:2117-2125` 的包装器收到任何 `error` 会设 `sendInFlight=false`、重新启用 `sendBtn` 并把状态改 `connected`。因此 `queue_full` 不能按普通 error 直接透传。
10. **slash 命令路径与 activation 泄漏**：主循环 `web/server.py:869-927` 先 `command_registry.try_execute`（`agent/commands/registry.py:99-129` 仅非 `/` 返回 None），slash skill 的 `run_agent` 分支在 `web/server.py:892-915` **先** `skill_runtime.queue_activation(...)` 再 `run_session(agent_input)`；`agent_input` 无参数时回退为原始 `user_text`（含 `/`），有参数时是不含 `/` 的 args（`agent/commands/registry.py:567-568`）；`begin_run` 会消费 `_queued_activations`（`agent/skills/runtime.py:68-105`）。若命令因锁占用被拒而 activation 已入队，它会被下一个任意 run（含排队 follow-up）消费——必须只在 run 确实会启动时才排队 activation。
11. **群聊 runner 归属**：`WebSessionRunner.run`（`web/session.py:2333-2371`）在锁空闲时 `wait_for(manager.run_session(...), timeout)` 并读取 `session.last_turn`；若 `run_session` 排空额外排队消息，`last_turn` / timeout / progress 会被后续 run 影响。`_create_session` 的 `kind` 参数区分 `chat` / `persona_chat` / `room_member`（`agent/session.py:20-24`、`web/session.py:1806`）。
12. **receiver 与 setup 异常边界**：`_run_session_locked` 在 `run_agent` task 创建**之前**就把 images 转成 `Message` 并 append（`web/session.py:2155-2169`），非法 upload_id / data URL 会在 `create_image_message_from_upload` 抛 `ValueError`（`agent/uploads.py:43-44/139-149`）逃出 drain；receiver 在每轮 run 的 finally 被 cancel（`web/session.py:2258-2267`），run 结束边界可能丢掉已取出的帧/在途回执。

### 业界参考要点（完整调研见 proposal 的 `## Reference Implementation Research`）

- Claude Code 交互模式：运行中 Enter 是「排队、不打断」；排队消息在工具调用完成后于同一 turn 送达，turn 结束仍未发则按输入顺序发出；`Ctrl+Enter` 可 send-now；`Esc` 中断但保队列。
- Claude Agent SDK：`SDKUserMessage.priority` 区分 `'next'`（同 turn 工具后）/ `'later'`（turn 结束后新 turn）/ `'now'`（打断/转后台）。
- Codex：官方区分 Steer 与 Queue；issue #13892 证明 queued 与 pending steer 状态混淆会让用户无法判断消息是否被接受，期望「确定性在 turn 结束后开始，或清楚说明阻塞」。
- Claude Code / Agent SDK OTel：trace 是 interaction → llm_request / tool 的层级；遥测/exporter 失败不打断 agent run；内容默认脱敏/有界；`session.id` 关联；另有稳定的 session resume/fork 身份体系。
- OTel GenAI 语义：`gen_ai.operation.name`、稳定 `gen_ai.agent.id`（不能拿 per-run UUID 冒充）、`error.type` 结构化记录错误；规范仍在 Development，S0 只借鉴字段语义，不引入 OTel SDK。

## Goals / Non-Goals

**Goals**

- 同一用户态 Web session（`chat` / `persona_chat`；群内 `room_member` 除外）在 run 执行期间收到的后续用户消息（普通 chat 文本/图片）**不丢失、不丢弃、不乱序**：从任意连接调用 `run_session(..., allow_queue=True)` 与同连接 WebSocket `chat` 帧都进入会话级 FIFO 队列。
- 当前 run 结束后按 FIFO 逐条启动新的 `AgentLoop.run`；派发不额外调用 LLM；每条消息有独立的 run 事件、turn outcome 与 trace；残留队列一定有 drain 者且不被本次调用容量误拒。
- 排队语义显式可观察：通过锁占用分支或运行中 chat 帧入队成功回 `message_queued`（含 `session_id`/`position`；锁空闲 `allow_queue=True` 的本次调用不发该回执，调用本身阻塞到执行完成）；队列满回 `error(code="queue_full")`；关闭开关或 slash 命令触发的 run 被拒时回旧行为 `run_in_progress`；`reset` 清空队列。
- 每个 Web run 产出一份可离线回放的本地 trace JSON 到 `<workspace>/.asterwynd/traces/<run_id>.json`，包含 `run_started` → `user_message` → `llm_iteration` / `tool_call` / `tool_result` → `completion` 的因果链；错误 run 有 `completion.status="error"`，取消 run 有 `"cancelled"`；`completion` 为最后一步（含 `AgentLoop.run` finally 的配对修复 step，以及取消路径的收尾顺序）。
- trace 落盘原子、失败隔离（不改变 run 结果/事件/`last_turn`/后续 run），内容沿用 `TraceRecorder` 的有界预览口径，路径锚定 workspace root 防 symlink/junction 逃逸。
- 保持既有约束：`run_lock` 仍是唯一执行权；tool-call 消息链协议与 `AgentLoop` 迭代注入纪律不动；群聊 `WebSessionRunner` 的 `run_in_progress`/`last_turn`/timeout/progress 语义不变；resume 不发 `run_started` 事件的既有语义不变。

**Non-Goals**

- 不做 steer / 同 turn 注入 / `Message.source`（S2/S3、#303）。
- 不做跨进程持久化队列、崩溃恢复队列、daemon（#340 排除）。
- 不做 subagent manager 忙时 inbox 排队（S2）；不做成本 ledger/预算（S1）；不做 trigger/router/watchdog（S3/S4）。
- 不做运行中 slash 命令 / `set_mode` / image upload 帧的排队（S0 只排队普通 chat 文本/images；slash 命令运行中保持既有忽略行为，slash 触发的 agent run 显式拒绝且不入队）。
- 不做 trace 轮转/清理/上传/OTel exporter；不升 `schema_version`；不做前端队列重排/编辑 UI；`queue_full` 只做非终态错误提示与 `ERROR_MESSAGES` 映射。
- 不改 benchmark report/baseline、CostLedger、workflow 调度器、session snapshot schema。

## Decisions

### Decision 1：S0 选「turn 边界 later 排队」，不做同 turn steer 注入（D1）

**选择**：运行中到达的用户消息进入 `AgentSession` 队列；当前 run 完全结束后，按入队顺序**逐条开新的 `AgentLoop.run`**。不把消息注入当前 run 的 messages，不在工具调用之间插入 user 消息。

**为什么**：

- 业界三档语义中（`next` 同 turn / `later` turn 边界 / `now` 打断），本仓库 `AgentLoop` 的消息链对 tool-call 配对有严格约束（`agent/loop.py:1053-1135` 按配对顺序回填 tool 消息；#304 刚修过悬空 `tool_calls`）。同 turn 注入必须引入 `Message.source`、在 iteration 顶部唯一注入点 drain，并重做「本 turn 结束/取消时未消费注入消息去哪」的生命周期——这是 #339 明确排在 S2/S3 的不可逆点。
- `later` 语义在现有 `run_lock` 串行化上天然落地：当前 run 结束后，锁内每次同步 `popleft()` 一条并调用 `_run_session_locked`；不新增并发原语，不触碰 AgentLoop 主循环。
- 与 Codex issue #13892 的教训一致：先保证「确定性地在当前 turn 结束后启动」并且状态显式可见，比做半吊子 steer 更可靠。

**替代方案与否决**：

- A. 同 turn steer（`next`）：改动 `AgentLoop`、消息来源字段与注入纪律，超出 S0，且风险面远大于收益 → 否决，留给 S2/S3。
- B. 只在 `_receive_interactions` 缓存、不接入 `run_session`：跨连接/多 tab 仍被 `run_in_progress` 拒绝，且缓存与锁生命周期脱节 → 否决。
- C. 用 `asyncio.Queue` 无限缓冲 + 独立消费者任务：需要第二套执行权/锁，和多连接写入口竞态；与现有 `run_lock` 单一所有权冲突 → 否决。
- D. drain 时把等待队列一次性搬入本地待办列表：会破坏 `reset`/`remove_session` 清空全部等待项、让容量与 `position` 失真、且 drain 被取消时本地待办中的未启动消息丢失 → 否决（见 Decision 3）。
- E. 锁空闲时先把本次调用消息 `enqueue` 进有界队列再排空：残留队列达到 `max_size` 时本次调用会被误拒 `queue_full` 且无 drain 者，残留项永久饥饿 → 否决（见 Decision 3）。

### Decision 2：队列是 `AgentSession` 级内存 FIFO，有界、可清空、默认开启，群内会话禁用（D2）

**选择**：

- 新增纯模块 `web/followup_queue.py`：`PendingUserMessage(content: str, images: tuple[dict, ...])` 与 `FollowupQueue(max_size: int)`：
  - `enqueue(message, *, capacity_exempt: bool = False) -> bool`：**总条目硬上界 `max_size + 1`**（普通 follow-up 最多 `max_size` 条；`capacity_exempt=True` 只用于锁空闲 `run_session` 的本次调用消息，可在 `len < max_size + 1` 时额外占用 +1 槽位）。普通入队要求 `len < max_size`，豁免入队要求 `len < max_size + 1`；不满足返回 False 且不修改既有队列。
  - `popleft() -> PendingUserMessage | None`、`clear()`、`__len__`（全部等待条目）。
  - 最大容量构造时校验正整数。因为容量按**总长度**判定且不保存/转换任何豁免计数，任何取消/收尾路径都不会累计超过 `max_size + 1` 条（修复 ADV-13）。
- `AgentSession.__init__` 增加关键字参数（保留既有位置参数兼容）：
  - `followup_queue: FollowupQueue | None = None`（缺省新建 `FollowupQueue(DEFAULT_FOLLOWUP_QUEUE_MAX_SIZE)`）
  - `followup_queue_enabled: bool = True`
  - `kind: str = KIND_CHAT`（保存 `session.kind`，供可见性与测试）
  - 属性 `followup_queue_suspended: bool = False`（`allow_queue=False` 单次运行期间暂停入队）
- `SessionManager._create_session` 用 `config.web.followup_queue_enabled` / `config.web.followup_queue_max_size` 注入队列与开关，并**显式排除 `kind == KIND_ROOM_MEMBER`**（群内会话队列禁用；`WebSessionRunner` 仍只走原有 `run_in_progress` / 单 run 契约）。普通 `chat` 与 `persona_chat` 启用。
- 容量缺省 `DEFAULT_FOLLOWUP_QUEUE_MAX_SIZE = 20`（与 `SubagentsConfig.max_queued_runs=20` 的仓内先例对齐）；队列只统计**等待中**消息，不含当前运行中的消息。
- 队列是内存态、不跨进程（#340 明确非目标）；等待项始终留在 `session.followup_queue` 中，`reset`（receiver 与主循环两条路径）、`remove_session`、`unload_session` 清空；`cancel` 帧沿用既有语义（仅失败 pending 交互，不清队列、不取消 run）。

**为什么**：session 是「同一对话上下文」的自然边界；队列与 `run_lock` 同生命周期可让状态判断变成单线程同步操作。容量默认 20 足以覆盖个人用户连续跟进，同时限制内存滥用；普通满队列显式 `queue_full` 拒绝且不静默丢旧项；硬上界 `max_size + 1` 给锁空闲当前调用留一个不误拒的槽位且不随取消累积。群内 `room_member` 会话由编排器 `WebSessionRunner` 驱动，语义是单 turn 的 `TurnOutcome`/timeout/progress，不经普通用户 follow-up 路径，禁用队列避免排空改写 `last_turn` 或拉长成员超时。

### Decision 3：等待项全部留在队列；锁空闲 drain 严格按「残留 → 本次 → 新消息」；`allow_queue=False` 单次运行期间暂停入队（D3）

**选择**：

1. **消息规范化 helper**：`_normalize_queue_message(content, raw_images)` 把文本 `strip()`（与主循环一致）、`images` 规范为非空 `tuple[dict, ...]`（非 list 或非 dict 项丢弃），两者皆空返回 None。入队/执行都经它；坏 `upload_id`/data URL 留给 run 启动错误路径处理（见 D5/adversarial ADV-10）。
2. **跨连接（含第二 tab）入队**：`SessionManager.run_session(..., allow_queue: bool = True)` 发现 `session.run_lock.locked()` 时：
   - 若 `allow_queue` 为真、`session.followup_queue_enabled` 为真且 `not session.followup_queue_suspended`：把消息同步 `enqueue`（普通、`capacity_exempt=False`；在 `locked()` 之后、任何 `await` 之前）：
     - 成功：向提交连接定点发送 `message_queued`（`position = len(queue)`，1-based），return；
     - 满（`len >= max_size`）：向提交连接定点发送 `error(code="queue_full")`，**不**改动队列与当前 run，return。
   - 若 `allow_queue=False`、队列禁用或当前处于 `followup_queue_suspended`（见第 4 点）：保持既有 `run_in_progress` 定点 error 行为并 return。
3. **同连接运行中 `chat` 帧**：`_receive_interactions` 在 `route_interaction_message` 返回 False 后新增 `msg_type == "chat"` 分支：
   - 用 `_normalize_queue_message` 解析；两者皆空忽略；`content.startswith("/")` 的运行中 slash 帧保持既有忽略行为（不入队、不执行、不回错误）；
   - 若队列禁用：保持既有忽略行为；
   - 若 `session.followup_queue_suspended`（当前是 `allow_queue=False` 单次 run）：向提交连接定点发送 `error(code="run_in_progress")`（显式拒绝，不入队、不回 `message_queued`；见第 4 点/ADV-12）；
   - 否则：走同一 `_enqueue_followup(...)`（普通入队/满队列回执）。
   - `set_mode` / image upload / 其它非 chat 帧维持既有 receiver 行为（被消费后忽略）。
4. **单次运行路径（`allow_queue=False` 或队列禁用）**：
   - 取得锁后仍按 `ws_receive` 创建 receiver（**LOW-6**：slash 命令运行期间审批/提问/ping 仍可处理），但本次只执行 `_run_session_locked` 一次，不入队、不读取/不排空既有等待队列（残留留给后续 `allow_queue=True` drain；`WebSessionRunner` / slash 命令的 `last_turn`、timeout、progress 与 skill activation 归属不受残留影响）。
   - 当 `not allow_queue and session.followup_queue_enabled` 时：在获得锁后、创建 receiver 前（首个 `await` 前）同步置 `session.followup_queue_suspended = True`；用嵌套 `try/finally` 保证即使 `_stop_receiver` 等待期间再次收到取消也会清除；清除在 `_stop_receiver` 完成之后，**清除到 `run_lock.release()` 之间不得有 `await`**（避免「锁仍占用但 suspended=False」窗口导致消息入队后无人 drain；修复 LOW-7）。运行期间同连接 receiver 与其它连接的锁占用分支都走 `run_in_progress` 显式拒绝（ADV-12）。
   - 队列禁用时保持旧行为：同连接 receiver 忽略 chat；锁占用回 `run_in_progress`。
5. **drain 路径（`allow_queue=True` 且队列启用）**：
   - 取得锁后创建 receiver（整段 drain 只创建一次，见第 7 点）。构造本次调用消息 `pending_current = PendingUserMessage(user_message, normalized_images)`。
   - **锁空闲本次调用消息不发 `message_queued`**：调用本身阻塞直到该消息执行完成；`message_queued` 只用于**锁占用分支或运行中 chat 帧**异步入队的 follow-up（见第 2/3 点与 D7）。这同时消除了 ack 等待与 position 歧义（修复 ADV-16/ADV-17）。
   - 循环（所有 admit/popleft 与进入 run 之间**没有任何 `await`**）：
     1. 同步尝试 admit：若 `pending_current` 非空且 `queue.enqueue(pending_current, capacity_exempt=True)` 成功（`len < max_size + 1`）：`pending_current = None`。
     2. 同步 `item = queue.popleft()`。
     3. 若 `item` 非空且 `pending_current` 仍非空（只可能因为步骤 1 时队列处于硬上界 `max_size + 1`）：`popleft` 已腾出一个槽位，**立即同步** `queue.enqueue(pending_current, capacity_exempt=True)`（此时必成功，len 回到 ≤ `max_size + 1`），`pending_current = None`。于是本次消息在任何 `await` 之前已入队。
     4. 若 `item` 非空：立即 `await self._run_session_locked(session, item...)`（`popleft` 与启动 run 之间无 `await`，被取出的项立刻成为正在执行的 run，不跨越取消窗口）；随后 `await asyncio.sleep(0)`；回到步骤 1。
     5. 若 `item is None`：`await asyncio.sleep(0)` 让 receiver 处理已就绪帧；再同步重试步骤 1–2；仍 `item is None` 则进入**正常最终收口分支**（见第 7 点；此时 `pending_current` 必为空，因为空队列 admit 必然成功）。对 `_run_session_locked` 的非取消异常记录并继续（不吞 `CancelledError`）。
   - 不变量：所有等待项（残留、已 admit 的本次消息、运行中新入队）都在 `session.followup_queue` 中，只有**正在执行**的那一条被 `popleft()`；`pending_current` 只是无 `await` 同步段的局部变量，任何 `await` 之前已入队，因此取消不会丢失它、reset 也总能清掉它；`len(queue)` 始终等于实际等待数（`message_queued.position = len(queue)` 对锁占用/接收任务入队准确），总长度硬上界 `max_size + 1`；`reset` 清空全部等待项，之后新消息按清空后的队列正常 FIFO；drain 被取消时未启动项留在队列（不改容量计数），下一次 `allow_queue=True` drain 先排空它们；残留已满（`max_size=1`）时本次调用通过豁免入队，**不会**被 `queue_full` 误拒、残留一定有 drain 者；队列已达硬上界时先同步 `popleft` 一条残留腾位、入队本次消息再执行被取出的残留，重复取消不会让队列总长度超过 `max_size + 1`（ADV-13/ADV-15/ADV-16/ADV-17）。
   - 每条排队消息独立运行 `_run_session_locked`：append 一条 user `Message`、生成独立 run_id/trace、更新 `session.last_turn`、触发 `turn_listeners`；派发不调用 LLM。
   - 单条 run 的 setup/运行异常隔离：图片消息构造移入 `run_agent` 的 try 块（见 D5），坏图片产生该 run 的 `error`/`done(stop_reason="error")` 与 `completion=error` trace，不打断 drain 后续项。
6. **reset / cancel / unload 清理**：`_receive_interactions` 收到 `reset` 时 `session.followup_queue.clear()`（保留既有 `fail_pending_interactions`）；`web/server.py:1084` 主循环 reset 最终走 `remove_session`（其清空队列）；`unload_session` 也清空后丢引用；`cancel` 帧只 `fail_pending_interactions`，不清队列、不取消 run。
7. **receiver 生命周期、正常收口与取消分支（ADV-14）**：
   - receiver task 的生命周期覆盖整段 `run_session`（单次运行与 drain 路径都在获得锁后创建，**不在每轮 run 之间 cancel**）。`_send_receipt(channel, handle, payload)`：创建 `send_task = asyncio.create_task(channel.send_to(handle, payload))`，`await asyncio.shield(send_task)`；捕获 `asyncio.CancelledError` 时**显式 `await send_task`**（等被 shield 的写完成，抛错吞掉），再原样 re-raise；捕获其他异常吞掉/记录。确保消息已入队但 receiver 在 run 结束边界被 cancel 时，`message_queued`/`queue_full`/`run_in_progress` 仍先发完。
   - **正常最终收口分支**（主循环确认队列空且 current 已空后，未取消）：先 `await _stop_receiver(receiver_task)`（取消并等待；其间可能完成在途入队/回执）；把 `receiver_task = None`；随后**边界排空**：同步 `popleft()` 直到 None，对每个条目继续执行 `_run_session_locked`（期间其他连接仍可能经锁占用分支入队；让出只在 `popleft` 之前，`popleft` 与启动 run 之间无 await；最终同步 `popleft()` 为 None 后直接返回，释放锁在 `run_session` 外层 finally 且其间无 await，其他连接无法在最终检查与释放锁之间插入入队）。这样「已回 `message_queued` 必有执行」且无需在每轮 run 之间重启 receiver。
   - **取消分支（`CancelledError`）**：不进入边界排空；直接由 finally 执行 `await _stop_receiver(receiver_task)`（若仍存在）后向上传播 `CancelledError`，队列中未启动项保留给下一次 `allow_queue=True` drain（不额外启动任何 run，符合 spec 的取消保留语义）。
   - 取消后未读帧留在 websocket 传输缓冲由主循环下一次 `receive_json` 读取；receiver 在最终收口取消时若恰有「帧刚被底层取出」的传输边界竞态，属基线同源残余风险（见 Risks）。
8. **slash/命令 run 不入队且 activation 不泄漏**：
   - `websocket_endpoint` 的 slash `run_agent` 分支（`web/server.py:892-915`）传 `allow_queue=False`；`WebSessionRunner.run` 调 `manager.run_session` 时也传 `allow_queue=False`；receiver 对原始 chat 帧 `startswith("/")` 忽略。
   - **只在 run 确实会启动前才 `skill_runtime.queue_activation`**：server 在主循环检查 `session.run_lock.locked()`；若锁被占用，不排队 activation，直接 `run_session(..., allow_queue=False)` 让其回 `run_in_progress`；锁空闲时才 `queue_activation` 后立即调用 `run_session(allow_queue=False)`（同一任务同步段内无 await 间隔，不会被其他连接抢先拿锁），使 activation 只被本次命令触发的 run 的 `begin_run` 消费。

**为什么**：两入口共享同一入队/错误/回执契约，避免行为分叉；唯一消费者是持锁的 `run_session`；队列总长度硬上界 `max_size + 1` 兼顾「残留满不被误拒」与「多次取消不增长」，本次消息在任何 `await` 前即入队所以 reset 能清掉、取消不会丢失；锁空闲的「残留 → 本次 → 新消息」排序由插入顺序与同步 admit 循环自然得到；锁空闲本次调用不发 `message_queued`，避免 ack 等待夹在 popleft 与 run 之间导致残留项丢失或 position 歧义；`allow_queue=False` 期间暂停入队并显式拒绝，彻底避免「回了 `message_queued` 无人 drain」滞留；正常收口边界排空与取消保留队列两条分支显式分离，receiver 提升到 run_session 外层消除 run 间取消丢帧。

### Decision 4：运行中 slash 命令与其它非 chat 帧不排队，显式写入 Non-Goal（D4）

**选择**：`_receive_interactions` 只捕获普通 `chat` 文本/图片；若文本 `stripped` 以 `/` 开头则不排队、保持既有忽略行为；`set_mode` / image upload 帧保持既有 receiver 行为。主循环空闲时仍照旧执行 slash 命令；slash 触发的 agent run 用 `allow_queue=False`（锁占用时回 `run_in_progress`，锁空闲时单次运行且不排空残留队列；activation 仅在 run 会启动时排队）。

**为什么**：slash 命令在 `web/server.py:869-927` 主循环由 `command_registry.try_execute` 执行，带有 `command_result` 事件、`skill_runtime.queue_activation`、`continue_session`、关闭连接等副作用；把它当普通 prompt 塞进队列会错误地把 `/clear` 之类文本发给 LLM，且 `queue_activation` 会被下一个任意 run 的 `begin_run` 消费。支持运行中命令排队需要独立定义命令执行器与 activation 归属，属于独立需求，S0 明确排除。

### Decision 5：Web run trace 按 run_id 落盘 `.asterwynd/traces/`，`done` 延迟到 `AgentLoop.run` 返回后与 trace finalize 同拍广播；取消 finalize 放在 agent_task 收尾之后（D5）

**选择**：

- 新增 `web/session_trace.py`：
  - `run_trace_path(workspace_root, run_id) -> Path`：
    - `base = (workspace_root or Path.cwd()).resolve()`；
    - `run_id` 必须匹配 `^[A-Za-z0-9_-]+$`（内部由 `new_run_id()` 生成 12 位 hex；拒绝空、路径分隔符、冒号、空白、`.`/`..` 以及 Windows 保留设备名 `CON/PRN/AUX/NUL/COM1-9/LPT1-9`（大小写不敏感））；
    - `traces_dir = (base / ".asterwynd" / "traces").resolve()`；
    - **锚定 workspace root 的包含校验**：先 `traces_dir.relative_to(base)`（`ValueError` ⇒ 拒绝，防 `.asterwynd`/`traces` 为 symlink/junction 指向 workspace 外）；再 `target = traces_dir / f"{run_id}.json"`，`target.resolve().parent == traces_dir` 且 `target.resolve().relative_to(base)` 成功；返回 `target`。
  - `WebRunTrace`：
    - 构造：`TraceRecorder(task_id=session_id, mode=mode, session_id=session_id, run_id=run_id)`，保存 workspace_root、user_message、image_count、mode、finalized 状态。
    - 默认（非 resume）run：`AgentLoop._run` 先 `trace_recorder.record_run_started` 再发 `on_event("run_started")`；Web `on_event` 包装器在该事件调用 `record_user_message`（保证顺序 `run_started` → `user_message` → 后续 LLM/tool steps）。
    - resume 首轮 run：`AgentLoop` 不发 `run_started`（既有语义，不改）；Web 层在调用 `agent.run` 前依据 `session.resume_snapshot is not None` 预录 `run_started` + `user_message`（只在该 step 不存在时补，防「loop 已记 run_started 但 on_event 前被取消」的重复）；WebSocket 事件序列保持既有行为（`tests/web_tests/test_server.py:988` 不被破坏）。
    - `_ensure_header_steps()`（finalize 前调用）：保证 `run_started` 与 `user_message` 各恰一条且**位于链头、顺序固定**：若缺失，用 `record_run_started`/`record_user_message` 生成后，将 `run_started`、`user_message` 及所有其它 step 重排为 `[run_started, user_message, *rest]` 并重编号 `step`（修复 ADV-LOW-3 的补录顺序问题）。
    - `finalize(status, content="") -> bool`：幂等（first-finalize-wins，记 `finalized` 标志）；`_ensure_header_steps()` → 写 `record_completion(status, bounded_or_full(content))`（`full_trace=False` 时用 `bound_text` 有界化，错误摘要同理）→ 原子写入目标路径：
      - 目标父目录 `mkdir(parents=True, exist_ok=True)`；
      - `tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))` 同目录临时文件，`os.fdopen(fd, "w", encoding="utf-8", errors="replace")` 写 `self._trace.to_json() + "\n"`，flush/close 后 `os.replace(tmp, target)`；
      - 任何异常（路径非法、mkdir、临时文件、写、replace）都 best-effort 清理临时文件（清理自身失败也只 warning）并 `logger.warning` 吞掉，返回 False，不抛；目标文件不会留下半截（原子替换）。
    - 状态口径：正常终态（含 `max_iterations` 的 `done` 事件）记 `completed`；`session.agent.run` 抛异常记 `error`（内容为 `"<Type>: <message>"` 有界）；`asyncio.CancelledError` 记 `cancelled` 后原样重抛。
- 在 `_run_session_locked` 中：
  - 先确定 `run_id = new_run_id()`（`agent/run_identity.py:10-11`）并构造 `WebRunTrace`（即使图片消息构造失败也能产出 error trace）。
  - **`done` 延迟广播**：`on_event` 包装器（仍先通知 `observer`）对 `event_type == "done"` 不立即入队，而是保存到变量 `done_event`；其余事件照常入队。`run_agent` 中：
    - 在 try 块内先构造并 append 用户消息（含 images 解析；坏图片抛错落入下面的 `except Exception`），再 `await session.agent.run(session.messages, on_event=on_event, trace_recorder=web_trace.trace_recorder, session_id=session.session_id, run_id=run_id, resume_snapshot=session.resume_snapshot)`；
    - 正常返回后（此时 `AgentLoop.run` 的 finally 配对修复 step 已写入 trace）调用 `web_trace.finalize("completed", done_content)`，**仅当 `done_event is not None` 时** `await queue.put(done_event)`（不伪造 done 事件）；随后 finally 处理 `session.resume_snapshot = None`、reasoning 回写事件、幂等兜底 finalize（若尚未 finalized 记 completed）、最后 `await queue.put(None)` sentinel（保持 `reasoning_disabled` 先于 sentinel）。
    - `except Exception as exc`：先 `web_trace.finalize("error", f"{type(exc).__name__}: {exc}")` 再 `queue.put(error)` / `queue.put(done(stop_reason="error"))`；
    - `except asyncio.CancelledError`：先 `web_trace.finalize("cancelled")` 再 raise（此时 `AgentLoop.run` finally 已执行配对修复，因为异常从 `await session.agent.run` 传播出来）。
  - `_run_session_locked` 的 `finally` 顺序：
    1. `fail_pending_interactions(session, "session run ended")`；
    2. 若 `agent_task` 未完成：`agent_task.cancel()` 后 `await agent_task`（捕获 `CancelledError`）——确保 `AgentLoop.run` 的 finally（配对修复 trace step）先完成；
    3. **之后**若 `web_trace` 尚未 finalized：根据外层是否被取消（`except asyncio.CancelledError` 置 `outer_cancelled=True` 后 re-raise）幂等 `finalize("cancelled" if outer_cancelled else "completed", "")`——保证早期取消（agent_task 未启动）也有 cancelled 终态，且任何 finally trace step 都在 completion 之前（修复 ADV-8）；
    4. observer 钩子清理。receiver 由 `run_session` 管理，不在此取消。
- `TraceRecorder` 仅新增 `record_user_message(content, image_count=0)`（`not full_trace` 时对 content 做 `bound_text`），不改 `schema_version`（保持 `1.1`）、不改现有方法签名/行为。

**为什么**：

- 文件命名用 `<run_id>.json` 与 #340 验收一致；路径与 session store 同族、锚定 workspace 防逃逸，`.asterwynd/` 已在 `.gitignore:11`。
- 延迟 `done` 到 `AgentLoop.run` 返回后广播，解决「`on_event("done")` 早于 `AgentLoop.run` finally 配对修复 step」导致 trace completion 之后还会出现内存 step 的问题；同时仍保证客户端收到 `done` 前文件已落盘，live 事件序列不变。
- 无 `done` 的 fake agent：不伪造 done、不误放 `None` sentinel 提前结束、`reasoning_disabled` 仍能送达、turn outcome 与基线一致。
- 取消路径先收尾 `agent_task` 再 finalize，保证 `completion` 是最后一步；早取消由外层幂等 finalize 兜底。
- 图片/用户消息构造放进 `run_agent` try，使 setup 异常（坏 upload_id/data URL）也被统一错误路径处理（error + done + trace completion=error），不打断 drain 后续项。
- 原子写 + 同目录临时文件 + 显式 UTF-8 + 失败吞掉参照 Claude Code OTel exporter 失败不影响 run 与 `SessionStore._write` 先例（`agent/session.py:298-315`）。

**替代方案与否决**：

- 在 `AgentLoop._run` 统一记录 `user_message`/`completion`：会改变 benchmark/CLI 既有 trace step 集合与 `completion` 记录职责，且要改 resume 事件语义 → 否决。
- 在 `on_event("done")` 即时 finalize：早于 AgentLoop finally 配对修复 → 否决。
- 每次 done 后异步写盘 / 不同目录临时文件：写盘竞态、取消路径难保证终态、跨盘 replace 非原子 → 否决。
- finalize 捕获到异常时重试或抛错：会反噬 run → 否决（first-finalize-wins + 吞掉记 warning）。

### Decision 6：配置项、校验与 session kind 适用范围（D6）

**选择**：

- `agent/config.py` 新增常量 `DEFAULT_FOLLOWUP_QUEUE_MAX_SIZE = 20`。
- `WebConfig` 追加字段（dataclass frozen 带缺省）：
  - `followup_queue_enabled: bool = True`
  - `followup_queue_max_size: int = DEFAULT_FOLLOWUP_QUEUE_MAX_SIZE`
- `_parse_web_config` 解析：
  - `followup_queue_enabled` 走既有 `_parse_bool(mapping.get("followup_queue_enabled", True), path, "web.followup_queue_enabled")`（只接受 bool，字符串/数字拒绝）；
  - `followup_queue_max_size` 沿用 `_parse_timeout_seconds` 模式：先显式拒绝 bool，再 `_validate_positive_int(..., "web.followup_queue_max_size", path=path)`；0/负数/非整数/bool 拒绝。
- `asterwynd.example.yaml` 的现有 `web:` 段（`asterwynd.example.yaml:119-125`）追加两个配置项注释示例（默认 `true` / `20`）。
- 无环境变量覆盖（与既有 web 配置一致；只走 YAML 配置文件）。
- session kind：`_create_session` 对 `KIND_ROOM_MEMBER` 把 `followup_queue_enabled` 置为 False；`AgentSession.kind` 保存 kind 供测试/审计。

**为什么**：`web.followup_queue_enabled` 满足 #340「关闭后回旧行为」回退开关；容量可配置便于运维与测试（用小容量测试 `queue_full`）。显式拒绝 bool 防止 YAML `true` 被静默当 1 个槽位；`room_member` 排除避免破坏群聊 `WebSessionRunner` 的 `last_turn`/timeout/progress 契约。

### Decision 7：可观测性/事件形状与前端边界（D7）

**选择**：

- 新增 WebSocket 服务端事件（additive）：
  - `message_queued`: `{"type":"message_queued","data":{"session_id": "<id>", "position": <int>}}`，只发给提交连接（`send_to`，不走广播）。
  - `error` with `code="queue_full"`: `{"type":"error","data":{"message":"follow-up message queue is full","code":"queue_full"}}`，只发给提交连接；是**非终态**错误，不结束当前 run。
- 前端 `web/static/chat.js`：
  - `ERROR_MESSAGES` 增加 `queue_full` 中文可读文案；
  - 新增纯函数 `isQueueFullError(data)`（或 `errorEventIsNonTerminal(data)`），在 `case 'error'` 与完成态包装器共用：`queue_full` 只 `addMessage('error', readableErrorMessage(data))`，不清 `currentAssistantMsg`、不 `settleOrphanToolRows()`、不重置 `sendInFlight`/`sendBtn`/状态；
  - `message_queued` 被现有 `handleEvent` switch 忽略（`handleTabEvent` 的 `data.session_id` rekey 对已匹配 tab 是 no-op）；S0 不新增队列 UI/重排。默认排队场景的用户可见提示由发送时的本地回显 + `message_queued` 协议事件承载；被拒场景（`queue_full` / 禁用时的 `run_in_progress`）由可读错误事件承载。
- JS 契约测试 `tests/web_tests/test_llm_error_detail_js.py`：改写 harness 从 `chat.js` 源码提取真实 `ERROR_MESSAGES` 常量（不再 mock 固定对象），断言 `run_in_progress` 与 `queue_full` 的真实中文映射与 `detail` 追加逻辑；并提取 `isQueueFullError` 做强制单测（`queue_full` 为 true、`run_in_progress`/空/非对象为 false）。
- 保留 `run_in_progress` 错误码与前端映射，仅作为禁用开关 / slash 命令 run / 群聊 runner 的旧行为。
- spec delta 同步三处 `MODIFIED Requirements`：并发发送被拒（改为默认排队 + 禁用旧行为）、run 事件出口跨连接存活（改运行中发新消息 Scenario）、工具调用与结果按到达顺序配对（收尾改为 `done` 与终态 `error`，`queue_full` 等非终态错误除外）。

### Decision 8：测试策略与既有测试更新（D8）

**选择**：

1. **纯函数单测** `tests/web_tests/test_followup_queue.py`：FIFO 顺序、容量满返回 False 且不丢旧项、popleft/clear、空队列 popleft、非法 max_size。
2. **配置单测** `tests/agent/test_config.py` 追加：两个新字段默认值、YAML 覆盖、bool 严格性（字符串/整数拒绝）、max_size 0/负数/字符串/bool 拒绝。
3. **TraceRecorder 单测** `tests/agent/test_trace_recorder.py` 追加：`record_user_message` 记录类型/content/image_count；非 `full_trace` 超长内容被 `bound_text` 截断并带标记；`full_trace` 保留全文；序列化 `schema_version` 仍 `1.1`。
4. **Session trace 单测** `tests/web_tests/test_session_trace.py`：`run_trace_path` 路径/非法 run_id（`..`、`/`、`:`、盘符、空、Windows 保留名）与锚定 workspace root 的包含校验（symlink junction 逃逸负例，平台不支持时 skip）；`WebRunTrace` finalize 幂等、completed/error/cancelled、resume 头补录与去重、头顺序（`run_started` 先于 `user_message`）、早取消；UTF-8（CJK/emoji）、同目录临时文件、失败清理临时文件且不抛/不留半截目标；文件内容 schema/`session_id`/`run_id`/步骤顺序。
5. **SessionManager 单测** `tests/web_tests/test_session.py`（或新文件）：
   - 并发 `run_session`（锁占用）入队 + 排空 FIFO、`message_queued` position、LLM 调用次数 = 消息数、`session.messages` 顺序；
   - 容量满（`max_size=1`）运行中第二条 `queue_full` 且不执行、不动旧项；
   - **ADV-1 回归**：`max_size=1` + 残留队列 + 下一次 `run_session` 正常先跑残留再跑本次、不误报 `queue_full`、不走失；
   - **ADV-11/13/15/16/17 回归**：残留执行期间 `reset` 清空队列（含仍在等待的本次调用消息，即使之后又有新消息入队，新消息也不会冒充残留或越过被清的本次消息）；`position` 在锁占用/接收任务入队时等于入队后 `len(queue)`（包含等待中的本次消息），锁空闲调用本消息不发送 `message_queued`；`len(queue)` 与硬上界 `max_size + 1` 单测；满残留 + 当前消息在收尾/取消后队列总长度 ≤ `max_size + 1`、多次取消不增长、下一次 `run_session` 仍能排空并执行；**在硬上界时同步 popleft-腾位-入队当前消息后才进入 await，取消时当前消息仍在队列中不丢失；popleft 与启动 run 之间无 await，取消不会丢失被取出的项**；
   - **ADV-4 回归**：`allow_queue=False` 锁空闲时只跑本次消息、不排空残留；`persona_chat` / `WebSessionRunner` + 残留队列不改 `last_turn`/timeout；
   - **ADV-12 回归**：`allow_queue=False` 单次运行期间（如 slash skill）同连接 receiver 与另一连接锁占用分支的新 chat SHALL 收到 `run_in_progress`、不入队、不回 `message_queued`，运行结束后队列为空无滞留；
   - **LOW-6 回归**：`allow_queue=False` 单次运行期间 receiver 仍处理 ping / 审批 / 提问；
   - 禁用开关 `run_in_progress`、不入队不执行；`room_member` 会话队列禁用；
   - `reset` 在残留/第二个 run 执行期间清空剩余等待项；`remove_session`/`unload_session` 清空；`cancel` 保留队列；
   - drain 被取消后剩余等待项留在队列，下一次 `run_session` 先排空残留再本消息（FIFO）；
   - `_send_receipt` 抗取消：receiver 在发送 `message_queued` 时被 cancel，显式等待后回执仍发出且取消继续传播；
   - **ADV-6/14 边界**：run 结束边界同时发 chat 帧不丢；receiver 在 run 间不重建/不丢在途回执；正常收口时 receiver 停止后边界入队项在释放锁前继续执行；外层取消（`CancelledError`）时只停止 receiver、保留队列且不启动任何排队 run；
   - **ADV-7 no-done fake agent**：不伪造 done、`reasoning_disabled` 可送达、finalize 恰好一次、turn outcome 不变；
   - **ADV-8 取消顺序**：工具调用中取消且存在悬空 tool_calls → trace 中 `tool_pairing_repaired` 在 `completion` 之前、`completion` 最后一步；
   - **ADV-10 坏图片**：排队中的坏 `upload_id`/data URL 产生 error/done/`completion=error` trace，不打断后续队列项；
   - 正常/错误/取消/resume run 的 trace 落盘与写失败隔离；`run_id`/`session_id` 关联；正常路径 trace completion 是磁盘最后一步；
   - 适配 `tests/web_tests/test_session.py:1077/1102/1125` 三个 fake agent `run()` 签名接受 `trace_recorder=None, run_id=None`。
6. **WebSocket 集成/E2E** 新 `tests/web_tests/test_supervisor_s0_seams.py`（真实 uvicorn + websockets 客户端）：
   - 同一 WebSocket 运行中连发 3 条（首条 gate 卡住，再发 2 条）→ 全部执行、顺序正确、0 丢失、LLM 调用 = 3、每次独立 done、`message_queued` 位置正确；
   - 第二连接运行中发 chat → 不报 `run_in_progress`，收到 `message_queued`，原 run 不被中断，释放后按 FIFO 执行；
   - 队列满 → 提交连接收到 `queue_full`，其他连接收不到，被拒消息不执行；
   - 禁用开关 → 第二连接收到 `run_in_progress` 且只回发起连接；
   - 运行中 slash 命令（同连接）不被入队/不执行；slash 命令触发 run 在锁占用时被 `run_in_progress` 拒绝且不排队；**ADV-2 回归**：忙时 slash skill 被拒后下一个排队 follow-up 不携带该 skill activation；
   - **ADV-12 回归**：slash 命令运行期间同连接与另一连接发普通 chat → 收到 `run_in_progress`（无 `message_queued`），slash run 结束后队列为空、无滞留消息；
   - 运行中 `reset` 帧清空队列，当前 run 继续完成、排队消息不执行；
   - Web 跑一次后读取 `<tmp>/.asterwynd/traces/<run_id>.json` 验证步骤链；错误 run 文件有 `completion=error`；trace 写失败不影响 WebSocket 收到 done；
   - resume 首次 run 能从磁盘读到含 `run_started`/`user_message` 的 trace。
7. **前端 E2E（LOW-5）**：新增 Playwright 浏览器回归（`tests/web_tests/test_supervisor_s0_seams_browser.py`，`pytest.importorskip("playwright")`；无浏览器时按既有 browser 测试模式 skip）：运行中 assistant 已产生内容/工具行时触发 `queue_full`，断言错误提示出现、当前 assistant 内容与未配对工具行不被清理、`sendInFlight`/发送按钮保持运行态；同时保留 `test_llm_error_detail_js.py` 的纯函数与 `isQueueFullError` 单测。
8. **既有测试适配**：`tests/web_tests/test_reconnect_pending_interaction.py:296` 改显式禁用配置回归；`tests/web_tests/test_multi_session.py:766-789` 改禁用配置旧行为回归 + 默认队列入队/排空断言；`tests/web_tests/test_group_chat_team.py:293` 保持不变；`tests/web_tests/test_server.py:212/241/297` 精确事件序列不变；`test_llm_error_detail_js.py` harness 改写。
9. **变异验证思路**：去掉入队分支 / 去掉 drain（或改回本地待办）/ 去掉 finalize / 去掉失败吞掉 / 去掉 `_send_receipt` 取消等待 / 去掉 `queue_full` 非终态分支 / 去掉 slash activation 锁检查，对应测试应逐条变红。
10. **回归与门禁**：相关测试集 → 全量 `uv run pytest -q` → `npx --yes @fission-ai/openspec@1.4.1 validate --all --strict` → `uv run python scripts/check_openspec_artifacts.py --base-ref origin/master --require-base` → benchmark smoke（gate-smoke / fake smoke）。

**为什么**：队列与 trace 都跨「纯函数 → SessionManager 并发 → WebSocket 协议 → 磁盘产物」四层，单层测试无法证明 0 丢失/顺序/失败隔离；真实 uvicorn + websockets 客户端才能复现同连接 receiver 与主循环阻塞行为（与既有 `test_reconnect_pending_interaction.py` 同一理由）。

## Interfaces & Data

### `web/followup_queue.py`

```python
@dataclass(frozen=True)
class PendingUserMessage:
    content: str
    images: tuple[dict, ...] = ()

class FollowupQueue:
    def __init__(self, max_size: int) -> None: ...
    def __len__(self) -> int: ...  # 全部等待条目
    @property
    def max_size(self) -> int: ...
    def enqueue(self, message: PendingUserMessage, *, capacity_exempt: bool = False) -> bool: ...
    def popleft(self) -> PendingUserMessage | None: ...
    def clear(self) -> None: ...
```

### `web/session_trace.py`

```python
TRACES_SUBDIR = (".asterwynd", "traces")
_RUN_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_WINDOWS_RESERVED = frozenset({"CON","PRN","AUX","NUL", *...})

def run_trace_path(workspace_root: Path | str | None, run_id: str) -> Path: ...

class WebRunTrace:
    def __init__(self, *, workspace_root, session_id, run_id, mode, user_message, image_count=0) -> None: ...
    @property
    def trace_recorder(self) -> TraceRecorder: ...
    @property
    def finalized(self) -> bool: ...
    def record_resume_header(self) -> None:  # run_started + user_message，按 step 存在性去重
    def on_loop_event(self, event_type: str, data: dict) -> None:  # run_started -> user_message
    def finalize(self, status: str, content: str = "") -> bool:  # 幂等；never raises
```

### `web/session.py` 关键点

- `AgentSession.__init__(self, session_id, agent, approval_handler=None, question_handler=None, *, followup_queue=None, followup_queue_enabled=True, kind=KIND_CHAT)`；保存 `kind`、`followup_queue_suspended: bool = False`。
- `SessionManager.run_session(self, session, user_message, ws_send=None, ws_receive=None, images=None, *, handle=None, progress=None, allow_queue=True)`。
- 内部 helper：`_normalize_queue_images(raw_images) -> tuple[dict, ...]`、`_normalize_queue_message(content, raw_images) -> PendingUserMessage | None`、`_send_receipt(channel, handle, payload)`（shield + 取消时显式等待）、`_enqueue_followup(session, message, channel, handle) -> bool`。
- receiver task 生命周期由 `run_session` 在获得锁后创建（**单次运行与 drain 两条路径都创建**）、在整段运行结束后的 finally 取消一次；`_run_session_locked` 不再管理 receiver。drain 正常收口分支在确认空队列后先 `_stop_receiver` 再边界排空到空并返回；`CancelledError` 分支只停止 receiver 并保留队列、不额外启动 run（容量硬上界 `max_size+1` 由队列总长度统一约束）。
- `_receive_interactions`：`chat` 分支（队列禁用忽略 / 暂停中回 `run_in_progress` / 正常入队；普通文本/images；slash 忽略）、`reset` clear queue + fail_pending、`cancel` fail_pending only。
- `_run_session_locked`：`WebRunTrace` 构造、`run_agent` try 内先构造/append 用户消息再 `agent.run`、`on_event` `run_started` 记录 user_message、延迟 `done`（可空）、正常返回 finalize 后再投递 done、异常/取消 finalize、finally 先 cancel/await `agent_task` 再幂等 finalize 兜底、sentinel 最后。
- `remove_session` / `unload_session`：clear queue。
- `WebSessionRunner.run`：调用 `manager.run_session(..., allow_queue=False)`。
- `web/server.py` slash `run_agent` 分支：`allow_queue=False`，且仅在 `not session.run_lock.locked()` 时 `skill_runtime.queue_activation(...)`。

### `agent/trace_recorder.py`

- `TraceRecorder.record_user_message(self, content: str, image_count: int = 0) -> None`
  - `self.record("user_message", content=bounded_or_full, image_count=int(image_count))`
  - 仅在 `not full_trace` 时对 content 使用 `bound_text`（与 `record_iteration` 同口径）。

### 配置样例（`asterwynd.example.yaml` web 段）

```yaml
web:
  # 运行中到达的后续用户消息是否进入 session 级 FIFO 队列（默认开启）。
  # 关闭后恢复旧行为：并发 run 回 run_in_progress，同连接运行中 chat 帧被忽略。
  followup_queue_enabled: true
  # 等待中的 follow-up 队列上限（不含当前运行中的消息）；满时返回 queue_full。
  followup_queue_max_size: 20
```

## Error Handling & Failure Isolation

- **队列满**：`queue_full` 定点 error，不修改已有队列，不取消/影响当前 run；被拒消息不进 `session.messages`、不产生 trace；前端按非终态错误展示。锁空闲 `run_session(allow_queue=True)` 的本次消息以 `capacity_exempt` 在硬上界 `max_size + 1` 内入队，不会因残留队列满被误拒；普通 follow-up 最多占 `max_size` 条，取消/收尾不改变计数，总长度始终 ≤ `max_size + 1`。
- **残留队列满 + 新调用**：锁空闲的本次调用以 `capacity_exempt` 在硬上界 `max_size + 1` 内入队（队列达硬上界时同步 `popleft` 一条残留腾位、立即入队本次消息再执行被取出的残留）；本次消息在任何 `await` 之前已在队列中，不会被 `queue_full` 误拒、不会因取消丢失、残留一定有 drain 者。
- **开关关闭 / `allow_queue=False`**：`run_session` 既有 `run_in_progress` 定点 error 路径保持原样（锁占用）；锁空闲时单次运行、不排空残留；`allow_queue=False`（队列启用）运行期间 `session.followup_queue_suspended=True`：同连接 receiver 与跨连接锁占用分支的新 chat 都回定点 `run_in_progress`，SHALL NOT 入队/回 `message_queued`（避免无 drain 者滞留）；receiver 仍运行以处理审批/提问/ping。开关关闭时同连接运行中 chat 帧按旧行为忽略；slash 命令触发 run 与 `room_member` 走 `allow_queue=False` 路径。
- **bad image / setup 异常**：用户消息/图片构造在 `run_agent` try 内，抛错走统一 `except Exception`：error 事件 + `done(stop_reason="error")` + trace `completion=error`，drain 继续下一条队列消息。
- **trace 路径非法 / 写盘失败**：`WebRunTrace.finalize` 捕获 `Exception` 并 `logger.warning`，返回 False，不抛；临时文件 best-effort 清理；`on_event`/`run_agent` 继续正常入队事件；测试需证明 run 的 `done`/error 事件、`last_turn`、session snapshot 均不受影响。
- **run 异常**：`run_agent` 既有 `error` + `done(stop_reason="error")` 事件语义不变；trace 记 `completion(status="error", content="<Type>: <message>")`（有界）。
- **run 取消**：`CancelledError` 不吃掉；`agent_task.cancel()` + await 完成 AgentLoop finally（配对修复 trace step）后，由 `run_agent`/外层幂等 finalize(`cancelled`) 写盘再传播；等待队列中的未启动消息保留在 session 队列，下一次 `allow_queue=True` drain 先处理（FIFO）；外层早取消也由幂等 finalize 兜底。
- **resume**：不改 AgentLoop 既有事件语义（不发 `run_started`）；`WebRunTrace` 在调用前预录 trace 链头并按 step 去重/重排；不改变 snapshot 恢复/tool-call pairing 修复逻辑。
- **队列里的 slash 命令**：运行中同连接 slash 帧不入队、不发送到 LLM；slash 触发的 run 用 `allow_queue=False` 显式拒绝排队；activation 仅在 run 会启动时排队。
- **重复 finalize**：`WebRunTrace.finalize` 幂等（first-finalize-wins），防止 `done` + `finally` 或早取消路径覆盖终态。
- **多连接 send 失败**：复用 `SessionEventChannel.send_to` 的吞错/摘连接语义；`_send_receipt` 的 shield + 取消等待只保护当前回执写完成，不改变连接摘除规则；入队不受连接失败影响。
- **群内 `room_member`**：队列禁用，`WebSessionRunner` 在调用前先检查锁返回 `run_in_progress`；`run_session` 也不会把其消息排空成多个 run，`last_turn`/timeout/progress 语义保持。

## Testing Strategy

见 Decision 8。重点验证矩阵：

| 维度 | 测试 |
|------|------|
| 队列纯函数 | FIFO、容量、满不变、clear、popleft 空、非法容量 |
| 配置 | 默认值、YAML 覆盖、bool 严格、正整数严格（拒绝 0/负/字符串/bool） |
| 并发/多连接 | 真实 uvicorn+ws：同连接 3 条 0 丢/保序/无额外 LLM；第二连接入队；队列满；禁用回退；slash 拒绝 + activation 不泄漏；reset 清队列；cancel 保留队列；残留队列 + 满容量续跑；allow_queue=False 不排空残留；run 边界帧不丢 |
| trace 持久化 | 路径校验/锚定 workspace、Windows 保留名、UTF-8、同目录原子写、步骤链（completion 最后、header 顺序）、错误/取消/早取消/坏图片/resume、写失败隔离、run_id/session_id 关联、有界预览 |
| 既有回归 | `test_reconnect_pending_interaction.py`（禁用配置路径）、`test_multi_session.py`（禁用配置路径 + 默认队列）、`test_session.py` fake agent/no-done、`test_server.py` resume、`test_group_chat_team.py`、`test_trace_recorder.py`、`test_llm_error_detail_js.py` |
| 门禁 | 全量 pytest、OpenSpec strict validate、瘦 checker、benchmark smoke |

## Risks / Trade-offs

- **排队 ≠ 同 turn 注入的体验上限**：用户在长 run 中发第二条消息要等当前 run 结束才看到回应；这是 S0 的明确取舍（避免 tool-call 注入破坏与 `Message.source` 不可逆点），S2/S3 再上 steer。缓解：文档/面试讲清楚选择；`message_queued` 显式告知排队状态（前端 UI 队列可视化留后续）。
- **内存队列在进程重启/崩溃时丢失**：明确非目标；不新增持久化层。缓解：队列有界且 reset 清理；重启后用户消息可从 session 快照恢复已有历史，未消费队列不承诺。
- **多次 run 串行可能拉长 HTTP/WebSocket 调用生命周期**：`run_session` 会在同一连接上兜底跑完队列；长队列会延长该连接 handler 的占用，但这是单 session 串行化的既有模型；`message_queued` 让客户端知道已接受；队列默认 20 可配置。
- **trace 文件无限增长（磁盘占用）**：每 run 一个文件，内容有界但次数不清理；S0 不做轮转，风险低（本地单机），后续 change 处理；`run_id` 文件名不可预测且位于 workspace 内。
- **trace 写盘同步阻塞事件循环**：trace 默认有界（4000 字符/条），文件小；同步写保证 done 前落盘与取消路径可靠；如未来 trace 变大再考虑 executor/异步落盘。
- **`done` 延迟到 AgentLoop.run 返回后广播**：比原路径晚一次 finally 执行（含同步 session 保存/配对修复），延迟为毫秒级；换来 trace 与内存步骤一致、完成前文件可读。
- **两份事件源（live WebSocket 事件 vs 落盘 trace）**：live 事件不因 trace 生成而改变；trace 仅追加 `user_message`/补链头，不会反向注入 live 事件，避免前端兼容面扩大。
- **receiver 在最终收口取消时的传输边界**：receiver 生命周期覆盖整个 drain 并先让出事件循环处理已就绪帧；极端「帧刚被底层取出即被 cancel」仍可能由 websocket 传输层决定（与基线同源），不承诺 SIGKILL/进程崩溃级投递；正常同连接连发由测试覆盖。
- **slash 命令运行中仍不工作**：S0 明确不做；`allow_queue=False` 单次运行期间新 chat 明确回 `run_in_progress`（不静默丢弃也不滞留），后续可按需引入命令队列。
- **锁空闲当前调用使用的 +1 槽位**：队列总长度硬上界为 `max_size + 1`（普通 follow-up ≤ `max_size`，当前调用消息可作第 +1 条），由总长度直接判定而不做任何豁免计数转换，因此多次取消也不会增长；队列在硬上界时同步 `popleft` 一条残留腾位、立即把本次消息入队再执行被取出的残留，**本次消息在任何 `await` 前就在队列中**，不误拒、不丢失、不饥饿。
- **前端 `queue_full` 非终态提示**：不改变运行中 assistant 流式输出；用户可能发多条时看到多条错误提示；可接受。

## Open Questions

（设计追问阶段收敛后的最终答案；逐条确认记录见 `reviews/grill-design.md` 的 `## User Confirmation`。）

- **Q1**: 运行中第二条消息采用 later（turn 边界排队开新 run）还是 next（同 turn 注入/steer）？
  - 场景：当前 run 正执行 20 秒 `Bash`，另一 tab 发「顺便把 README 测试命令也改了」。later：入队，当前 run 完成后自动独立 run（独立 `run_started`/`done`/trace）；next：工具完成后把文本插入当前 turn 的 messages，需新增 `Message.source` 与注入纪律（#339 排到 S2/S3）。
  - 最终方案：**later**。
- **Q2**: 队列容量/满行为/关闭开关与 session kind 适用范围？
  - 场景：`max_size=1`，当前 run 执行中队列已有 1 条再发一条 → 返回定点 `queue_full`、不动旧项、不中断当前 run；默认 `max_size=20`；`followup_queue_enabled=false` 回 `run_in_progress`；群聊 `room_member` 不启用队列以免改写 `WebSessionRunner` 的 `last_turn`/timeout/progress。
  - 最终方案：**默认 20、满时 `queue_full` 不动旧项、开关可回退；仅用户态 `chat`/`persona_chat` 启用，`room_member` 禁用**。
- **Q3**: Web run trace 的落盘路径、终态状态词、resume 与失败语义？
  - 场景：workspace `/home/me/proj` 一次带 `Bash` 的成功 run → `/home/me/proj/.asterwynd/traces/<run_id>.json`，steps `run_started`、`user_message`、`llm_iteration`、`tool_call`、`tool_result`、`llm_iteration`、`completion(status="completed")`；LLM 抛 `RuntimeError` → `completion(status="error", content="RuntimeError: ...")`；磁盘只读 → run 照常 done/会话照常落盘、仅 warning；resume 首轮 live 事件仍无 `run_started` 但 trace 有 `run_started`+`user_message`。
  - 最终方案：**路径 `.asterwynd/traces/<run_id>.json`（锚定 workspace root 防逃逸）、状态词 `completed`/`error`/`cancelled`、`done` 延迟到 `AgentLoop.run` 返回后与 trace finalize 同拍广播、同目录临时文件 + UTF-8 + `os.replace` 原子写、失败吞掉且目标不留半截**。
- **Q4**: 运行中 slash 命令/非 chat 帧/命令触发 run 的边界，以及 `cancel` 语义？
  - 场景 1：run 中同连接发 `/clear` → receiver 忽略（不执行、不排队、不回执）。场景 2：另一连接发 `/code-review 帮我审一下` → 命令立即回 `command_result`；锁占用时 server 不排队 activation，`run_session(agent_input, allow_queue=False)` 回 `run_in_progress`；锁空闲时才 `queue_activation` 后单次运行，不因 `agent_input` 有无 `/` 而分叉，也不让 skill activation 被其它 follow-up 抢先消费。场景 3：slash 命令运行期间（`allow_queue=False`）同连接或另一连接发普通 chat 都回 `run_in_progress`（不入队、不回 `message_queued`），避免无人 drain 滞留。场景 4：`cancel` 帧只让 pending 交互失败（既有语义），不清队列、不取消 run；`reset` 清队列（含仍在排队的本次调用消息）；`unload_session` 随对象释放队列。
  - 最终方案：**显式 `allow_queue=False` 拒绝命令触发 run（锁空闲时单次运行、不排空残留；运行期间暂停入队并显式回 `run_in_progress`），activation 仅在会启动时排队；receiver 对原始 chat `/` 忽略；非 chat 帧保持既有；`cancel` 不清队列；`reset`/`remove_session`/`unload_session` 清队列**。
- **Q5**: 前端 S0 范围？
  - 场景：同 tab 第一 run 流式输出中按 Enter 发第二条 → 后端回 `message_queued(position=1)`；若队列满回 `type:"error", code:"queue_full"`；当前前端会把 error 当终态（清 `currentAssistantMsg`、收尾工具行、启用发送按钮）。选项 A：映射中文文案 + `queue_full` 非终态分支 + 更新 JS harness 提取真实 `ERROR_MESSAGES`/纯函数，不做完整队列 UI；选项 B：增加队列可见 UI（更大前端状态机改动）；选项 C：不动前端（接受副作用）。
  - 最终方案：**A**（默认排队提示由本地回显 + `message_queued` 协议事件承载；被拒场景展示可读错误）。

## Impact Analysis

（完整逐面分析见 proposal 的 `## Impact Analysis`；本节仅记录设计决策落点。）修改 `web/`、`agent/trace_recorder.py`、`agent/config.py`、测试与文档；不改 `AgentLoop`、subagent manager、workflow scheduler、benchmark schema、session snapshot schema。

## Pre-Implementation Review

- **设计追问**：独立零记忆 grill（`reviews/grill-design.md`）确认 12 条决策并给出 12 条 Findings / 5 条 Open Questions；Open Questions 在 2026-12-15 用户端到端目标授权下按推荐答案收敛（记录见 `## User Confirmation`，含具体场景与前后对比）。
- **对抗验证闭环**：独立零记忆对抗审阅（`reviews/grill-adversarial.md`）共 6 轮。第 1 轮 ADV-1..ADV-10（残留满队列饥饿、`allow_queue=False` 边界、receiver 生命周期/回执取消、slash activation 泄漏、no-done fake agent、取消 finalize 顺序、路径包含锚定、坏图片隔离、第三条 spec MODIFIED、前端非终态提示/测试缺口）；第 2 轮 ADV-11/12（reset 边界与 `allow_queue=False` 期间入队滞留）；第 3 轮 ADV-13/14（容量硬上界累计、正常收口 vs 取消排空）；第 4 轮 ADV-15（队列外等待消息取消丢失）；第 5 轮 ADV-16/17（ack await 夹在 popleft 与 run 之间 / position 歧义）；第 6 轮无新 medium+，**闭环出口 PASS**。所有 LOW-1..LOW-13 已逐条处理或澄清。
- **最终确认方案要点**：
  1. turn 边界 later 语义（每条排队消息独立 `AgentLoop.run`），不做同 turn steer / `Message.source`。
  2. `FollowupQueue` 总长度硬上界 `max_size + 1`（普通 follow-up 入队 `len < max_size`，锁空闲本次调用 `capacity_exempt` 入队 `len < max_size + 1`）；所有等待项（含本次调用消息）都在 `session.followup_queue`；队列在硬上界时同步 `popleft` 残留腾位、立即入队本次消息、popleft 与启动 run 之间无 await；锁空闲调用不发 `message_queued`。
  3. `allow_queue=False`（slash 命令触发 / `WebSessionRunner`）完全绕过队列排空，运行期间 `followup_queue_suspended=True` 让同连接/跨连接新 chat 显式回 `run_in_progress`；receiver 单次路径也创建以处理审批/提问/ping；slash activation 仅在 run 会启动时排队。
  4. receiver 生命周期覆盖整段 `run_session`，正常收口停止 receiver 后边界排空到空，`CancelledError` 分支只停止 receiver 并保留队列；`_send_receipt` shield + 取消时显式等待被 shield 的发送。
  5. `WebRunTrace` 每 run 落 `.asterwynd/traces/<run_id>.json`（锚定 workspace root 的两级包含校验、run_id 正则 + Windows 保留名拒绝、同目录 tmp + UTF-8 + `os.replace`、失败隔离）；`done` 延迟到 `AgentLoop.run` 返回后 finalize 再广播；错误/取消/早取消/坏图片/setup 异常均有 `completion` 终态；header 固定为 `run_started` → `user_message` 且位于链头；取消路径先收尾 `agent_task` 再 finalize。
  6. 前端只增加 `queue_full` 文案与非终态分支（`isQueueFullError`），不新增队列 UI；spec delta 含三处 `MODIFIED Requirements`（并发发送、跨连接 run 出口、工具调用配对收尾）。
- **被证伪/否决的方案**：本地待办预取队列（ADV-1/F1）、队列外 `pending_current`/裸 `residual_count`（ADV-11/F1）、`clear_exemptions` 豁免计数转换（ADV-13）、`allow_queue=False` 期间继续入队（ADV-12）、在 `on_event("done")` 即时 finalize（F6/ADV-8）、popleft 后 await ack 再 run（ADV-16）、锁空闲本次调用发 `message_queued`（ADV-17）、在 `AgentLoop` 内统一改 trace/resume 事件语义（D5 替代方案）。
- **残余风险**：receiver 在最终收口取消时的 websocket 传输边界竞态（基线同源，见 Risks）；队列内存态不跨进程；trace 文件不做轮转；运行中 slash 命令仍不执行（S0 明确 Non-Goal，改为显式拒绝新 chat 避免滞留）。
- **测试策略落点**：见 Decision 8（纯函数/配置/trace/session/真实 uvicorn+websockets E2E/Playwright 浏览器回归 + 既有测试适配 + 变异验证 + 门禁）。

## User Rulings

（无额外用户裁决；设计阶段 Open Questions 的确认记录见 `reviews/grill-design.md` 的 `## User Confirmation`。）
