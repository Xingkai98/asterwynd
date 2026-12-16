# Q16: Supervisor v1（Personal Agent S0–S3）——常驻身份、事件驱动与成本闸

> 对应路线：issue [#339](https://github.com/Xingkai98/asterwynd/issues/339)（S0–S5）；本页覆盖已完成的 **S0–S3 / Personal Agent v1**，跟踪 issue [#340](https://github.com/Xingkai98/asterwynd/issues/340) / [#352](https://github.com/Xingkai98/asterwynd/issues/352) / [#353](https://github.com/Xingkai98/asterwynd/issues/353) / [#354](https://github.com/Xingkai98/asterwynd/issues/354)。S4 Watchdog / S5 写事件与编译**未做**；PR #351 当前仍 OPEN。
> 完整架构/演示记录：[docs/supervisor-v1.md](../../supervisor-v1.md)。

## 60–90 秒讲法

Supervisor v1 解决的是「Agent 从一问一答变成能持续接活的个人 Agent」中间的三处接缝，而不是再造一套运行时。我把工作拆成 S0–S3 四个独立 OpenSpec change：S0 先把 Web 会话的 follow-up 队列和 run trace 落盘补上——运行中再发消息不丢、保序，每次 run 都有可离线回放的 trace；S1 做成本闸——ledger 加 UTC 时间戳、Web 侧共享记账、`unattributed` 桶、全局 USD 日预算和 `_call_llm` 前预扣，超预算在 provider 调用前拒绝；S2 做 Bot 持久身份/记忆/会话、复用 RoomLog 的 Thread、每请求构造的只读 9 工具 Supervisor Router、Fast/Slow 路由和复用 SubAgentManager 的单 Worker/inbox，Worker 只回 ≤100 字摘要 + trace 链接；S3 做只读 Trigger，cron/fs 事件经 `Message(source="trigger")` 进入同一条路由，fs 必须 self-write 抑制防自激。四阶段都有独立零记忆审阅 + 归档证据：S3 定向含 Web 回归 85 passed、相关回归 2026 passed、OpenSpec strict 30 passed、witnessloop check 通过。

## 架构图讲法

可以按「一条事件/消息怎么流动」讲：

1. **入口**：用户消息（`source=user`）或只读 Trigger（`cron`/`fs` → `TriggerBus` → filter/规则映射；事件统一变成 `Message(source="trigger")`）。
2. **路由**：都进 `SupervisorService.send_message`。命中显式 `thread_id`/规则映射走 **Fast Path**（程序化，不调 Router，`(source, source_id, dedupe_key)` 持久去重 + `actor_run_id` 自激抑制）；缺 thread_id/自由文本/规则冲突才构造一次性 **read_only Router**（恰好 9 工具，无 Bash/Edit/Write，不落 `router_state.json`）。
3. **状态与执行**：Bot 是持久身份 + home 记忆 + 独立 `SessionStore`；Thread 只做归属/摘要/ref，日志复用现有 `RoomLog`（seq、per-member 游标、有界注入）；执行复用 `SubAgentManager` 单 Worker（5/20/3 许可 + 有界 inbox），Worker 忙时新指令入 inbox，只在 `AgentLoop._run` 下一轮 iteration 顶部 drain 成 `Message(source="inbox")`，不破 tool_call 配对。
4. **结果与成本**：Worker 终态把全文落 `result_ref`，Thread 只回 ≤100 字摘要 + trace 链接；trace 原子写 `.asterwynd/traces/<run_id>.json`；所有 LLM 调用进共享 `CostLedger`（UTC ts / 日 rollup / unattributed / 日预算 reserve）。
5. **真相源边界**：`SessionStore` 管 transcript、`WorkflowStore` 管单图节点事件、`CostLedger` 管金额、Thread 管归属/摘要/ref；Trigger 的 state/evidence 只是运行证据，不新建第五套消息/账本。

## S0 / S1 / S2 / S3 各 1 分钟亮点与证据

### S0 补漏（issue #340，`2026-12-15-supervisor-s0-seams`）

一句话：**先保证连续性和可证明性**。Web session 运行中再发消息不再 `run_in_progress` 丢弃，而是进入 session 级 FIFO 队列（turn 边界 later 语义，硬上界 `max_size+1`，`queue_full` 显式拒绝、`message_queued` 显式回执，`reset`/取消/`allow_queue=False` 边界都覆盖）；每次 Web run 的 trace 原子写 `<workspace>/.asterwynd/traces/<run_id>.json`，错误/取消也有 `completion`，写盘失败只 warning 不反噬 run。证据：commits `ef7f2937` / `2244128d` / `b6de3855`；验收 `337 passed, 1 skipped`（`openspec/changes/archive/2026-12-15-supervisor-s0-seams/acceptance-evidence.md`）；本次 E 阶段复跑代表性测试 `35 passed, 1 skipped`。

### S1 补闸（issue #352，`2026-12-16-supervisor-s1-cost-gates`）

一句话：**成本必须能按日、能归因、能提前拦**。`CostLedger` 每条 entry 加 UTC `ts`，支持按 UTC 日 cache-aware rollup 与 `unattributed` 桶；Web `SessionManager` 共享全局 ledger 并注入 `AgentLoop`/`SubAgentManager`/团队服务；`cost_budget.daily_usd` + `reserve_usd_per_call` 做跨 run/workflow 的全局日预算与分派前预扣，`_call_llm` 前 preflight 超限直接抛带结构化 reason 的 `DailyBudgetExceeded`（provider 不被调用）；loop 外的 summarizer/judge 等调用统一接预算封装。证据：commits `45c29c73` / `f6a24ce4`，Final 审阅 PASS 证据 `cbb65de7`；审阅后修复跨 UTC 午夜预扣、失效凭证、ephemeral ledger 不污染 home ledger 等真实问题；Final 审阅记录定向 157 passed、核心 950 passed、Web 75 passed；本次复跑 S1 四文件 `46 passed`。

### S2 Bot + Thread + Router + 单 Worker（issue #353，`2026-12-16-supervisor-s2-bot-thread-worker`）

一句话：**先落不可逆的 `Message.source`，再用薄层把 Bot/Thread/Router/Worker 接起来**。`Message.source` 默认 `user`，`inbox`/`trigger`/`watchdog` 随快照持久化/resume 保留；Bot 身份/会话/home 记忆复用 `SessionStore`/`PersistentMemory`/`ContextBuilder`（Bot loop 只挂记忆工具，不配 Bash/Edit/Write）；Thread 元数据 <200 行并复用 `RoomLog`，不复制消息/金额/节点事件；Router 每请求新建、read_only、恰好 9 工具白名单且做 Bot 归属鉴权；Fast Path 覆盖 thread/规则/去重/actor 抑制/排队；Worker 复用 `SubAgentManager`，忙时 inbox + 终态 `end_turn` 提升后续 run，终态回写 ≤100 字摘要 + trace 链接 + `result_ref`。证据：commit `e042a56c`，Final PASS 证据 `4e5aa8da`；Final 审阅记录 S2 定向 58 passed、核心+S1 1276、Web 141、OpenSpec 30、witnessloop 通过；本次复跑 S2 相关 `56 passed`。

### S3 只读 Trigger（issue #354，`2026-12-16-supervisor-s3-readonly-triggers`）

一句话：**让 Bot 在没有用户请求时也能被事件唤醒，但源必须只读、且不能自己触发自己**。`agent/triggers/` 引入 bus/filter/有界队列/证据记录；`cron` 按 UTC 桶生成事件、补发错过分钟并以 pending ack/release 支持派发失败重试；`fs` 做快照 diff，dedupe key 带持久化单调序号 `seq<N>`（删除→重建→再删除、内容回退都是新事件），扫描 OSError 保留旧指纹不误报 deleted/created；self-write 指纹由 `SupervisorService` 构造时挂到共享 Worker `WorkspacePolicy`（Web/CLI supervisor send 也覆盖，独立于 TriggerRuntime），fs poll 命中即抑制并写 `self_write_suppressed` 证据；`benchmark`/`ci`/`im` 只保留未实现接口。非 daemon 入口是 `asterwynd supervisor triggers list|run-once`，默认 `triggers.enabled=false` 回退。证据：commits `46939699` / `051700c5`（审阅修复）/ `4d0dd5fc`（Final PASS 证据）；Final 独立零记忆审阅 PASS：S3 定向含 Web 回归 **85 passed**、相关回归 **2026 passed**、OpenSpec strict **30 passed**、witnessloop check 通过，无新 medium/high。

## 3–5 个关键取舍

1. **Follow-up 选 turn 边界 later，不选同 turn steer**：同 turn 注入要改 `AgentLoop` 迭代中消息链，容易破坏 assistant tool_call / tool result 配对；later 在当前 run 结束后按 FIFO 起独立 run，复用 `run_lock` 串行不变量。代价是同 turn 内看不到补充，换来协议稳定与可回退（`web.followup_queue_enabled=false`）。
2. **Slow Path 才用 LLM Router，且每请求新建 read_only**：让 thread/规则命中走纯程序 Fast Path（零 Router LLM 调用），只有自由文本/缺 thread_id/规则冲突才调 Router；不落 `router_state.json`，状态由 Thread log 重建。代价是 Router 必须严格只读、工具/归属白名单化，换来成本/延迟可控与无持久状态不一致。
3. **Thread 复用 RoomLog，不建第四套日志**：只存归属/摘要/ref，完整结果走 `result_ref`，金额走 ledger，transcript 走 SessionStore。代价是 Thread log 只能看摘要（≤100 字结果 + trace 链接），换来四真相源边界清晰、重连/游标/有界注入直接复用既有能力。
4. **成本闸放在分派前 + reserve，而不是事后统计**：`_call_llm` 前 preflight + 预扣，超日预算直接拒绝且不调 provider；默认 `daily_usd=0` 不限作为回退。明确边界是预扣为单进程内存态，跨进程只汇总已落盘成本、不保证原子配额。
5. **只读 Trigger：源结构性只读 + self-write 抑制 + 单调 seq + pending ack/release**：源只暴露 `poll()`，不接受工具/审批；fs 用 Write/Edit 观察者指纹防自激（跨进程持久化）；去重 key 带单调 `seq<N>` 防止删除/重建/内容回退被 Thread 永久去重吞掉；cron 用 pending ack/release 保证派发失败可重试。不做 daemon、不做写事件/审批（S4/S5）。

## 失败 / 踩坑与修复（来自真实审阅与实现记录）

- **S2 不可逆点顺序**：先加 `Message.source` 再接入 any 注入；注入只在 `AgentLoop._run` iteration 顶部（禁止 `on_event` 回调注入），否则 provider 会因 tool_call 配对破坏报 400。
- **S2 审阅 HIGH（end_turn 忙时 inbox 丢失）**：Worker 忙时收到的 inbox 消息若当前 run 以 `end_turn` 结束就没有下一轮 iteration 可 drain；修复为终态收尾确定性提升为同 session 后续 run（保序、`Message(source="inbox")`、预算准入失败形成明确终态并通知 listener）。
- **S2 审阅 MEDIUM（跨 Bot 归属绕过 / workflow fail-open）**：`SteerWorker`/`CancelRun` 同时对 `thread_id` 与 `subagent_id` 独立按当前 Bot 校验且要求绑定同一 Thread；workflow 归属无证据时 fail-closed（`workflow_ownership_unavailable`），避免跨 Bot 读/取消。
- **S1 多轮审阅**：修复了跨 UTC 午夜陈旧预扣凭证被误当当日额度、resume 预扣基于截断历史、ephemeral ledger 不应 flush 到 home ledger、foreach/run 中途 `DailyBudgetExceeded` 统一收敛为 `budget_exceeded` 等真实边界。
- **S0 审阅 B1/B2**：修了 `_stop_receiver` 吞掉外层取消仍启动边界队列 run 的取消传播 bug，以及坏图片启动失败却清空 `resume_snapshot` 导致恢复历史丢失的 bug。
- **S3 审阅 MEDIUM（fs dedupe 吞事件 / self-write 漏挂）**：fs dedupe key 加持久化单调 `seq<N>`，覆盖删除→重建→再删除与内容回退；self-write observer 改为 `SupervisorService` 构造时挂到共享 `WorkspacePolicy`（Web/CLI supervisor send 的 Worker 写也覆盖），TriggerRuntime 复用共享 registry。
- **S3 LOW/NIT**：self-write 证据顶层 `actor_run_id` 补齐；fs 文件/目录扫描 OSError 保留旧指纹不误报 deleted/created；cron 补发错过分钟/区间并以 pending ack/release 重试派发失败；修复 example 重复 `sources` 键、remove observer 空转单测、CLI 未知 `--source` 退出码 0。

## 诚实边界（不要说满）

- **PR #351 仍 OPEN 未合入**；issue #340/#352/#353/#354 仍 OPEN，关闭是合入后的 `(post-merge)` 收尾。
- **S4/S5 未做**：Watchdog 三信号/四级行动、GitHub 写事件审批队列、Router→WorkflowSpec 编译、投机执行均未实现；无常驻 daemon/systemd、云端 Loop、BYOM、IM/CI/benchmark 实际触发源（`benchmark/ci/im` 只是保留接口，启用即配置拒绝）。
- **72 任务配对基准未跑**：只跑并保持 `gate-smoke --skip-p95` PASS（`success_rate` 基线 1.0）；不要宣称 72 任务 drop ≤5pp 已实测。
- **v1 已知边界**：fs 派发失败无自动重试（cron 有 pending ack/release 重试）；fs 是轮询快照 diff（无 inotify，两次 poll 间改后还原不可见）；Bash 写文件不经过 Write/Edit self-write 观察者（默认 build 模式高风险 Bash fail-closed 审批）；Bash 精确归因与实时监听未做。
- **并发/持久化边界**：trigger 状态/self-write 表无跨进程锁（多进程并发 `run-once` 单写者 last-write-wins）；S1 日预算预扣是单进程内存态，跨进程只汇总已落盘成本、不保证原子预留；Bot 会话锁是同进程 per-Bot `asyncio.Lock`，跨进程快照 last-write-wins；Thread metadata 的读改写无跨进程锁。
- **演示口径**：统一 demo 与测试用确定性 `ScriptedLLM`（无网络/无 API key），证明协议/接缝/预算/证据链；真实模型自由文本 Slow Path 质量未调优。

## 简历 bullet 草稿（基于真实事实与数字）

1. **Personal Agent v1 / Supervisor（S0–S3）**：设计并实现本地 Personal Agent 的薄 Supervisor 架构（issues #340/#352/#353/#354，父路线 #339）：持久 Bot 身份/会话/home 记忆 + 复用 RoomLog 的 Thread（四真相源边界）+ 每请求只读 9 工具 Supervisor Router + Fast/Slow 路由（(source, dedupe_key) 去重、actor_run_id 自激抑制、超限排队）+ 复用 SubAgentManager 单 Worker（iteration 顶部 inbox 注入、≤100 字摘要 + trace/result_ref）；补齐 CostLedger UTC ts/日 rollup/unattributed 与全局 USD 日预算分派前预扣；新增只读 Trigger（cron/fs、self-write 抑制、单调 seq dedupe、事件证据、非 daemon run-once），全部带默认关闭回退开关；S3 定向（含 Web）85 passed、相关回归 2026 passed、OpenSpec strict 30 passed、witnessloop check 通过，S0–S3 均经独立零记忆审阅 PASS。
2. **工程流程与审阅闭环**：以 4 个独立 OpenSpec change（proposal/design/spec delta/tasks/reviews）交付 S0–S3，每阶段经历 grill 设计追问与多轮独立零记忆审阅修复（如 S2 end_turn 忙时 inbox 提升与跨 Bot 归属鉴权、S1 跨 UTC 午夜预扣、S3 fs 持久化 seq dedupe 与共享 self-write observer），并用确定性端到端 demo + 机械门禁（check_openspec_artifacts、witnessloop check、benchmark gate-smoke）留证。
