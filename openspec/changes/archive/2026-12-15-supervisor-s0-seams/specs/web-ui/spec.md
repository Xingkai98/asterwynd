## ADDED Requirements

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

## MODIFIED Requirements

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
