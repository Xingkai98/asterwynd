# Building Review: supervisor-s0-seams

## Reviewer

- **身份**：独立零记忆实现后审阅者（building review / review-loop 第 1 轮），不继承作者上下文。
- **审阅基线**：`ac3d4648`；**审阅 HEAD**：`65f141dc`；分支 `supervisor-s0-seams/2026-12-15`；工作树 `D:/OrcaWorkspace/asterwynd/supervisor-s0-seams`。
- **审阅范围**：`openspec/changes/supervisor-s0-seams/` 下 proposal/design/spec delta/tasks/grill 证据，以及 `git diff ac3d4648...HEAD` 全部改动（实现、测试、文档、配置）。
- **只读验证**：
  - `uv run pytest -q tests/web_tests/test_followup_queue.py tests/web_tests/test_session_trace.py tests/agent/test_config.py tests/agent/test_trace_recorder.py tests/web_tests/test_llm_error_detail_js.py` → 129 passed。
  - `uv run pytest -q tests/web_tests/test_session.py tests/web_tests/test_supervisor_s0_seams.py` → 67 passed。
  - `uv run pytest -q tests/web_tests/test_multi_session.py tests/web_tests/test_reconnect_pending_interaction.py tests/web_tests/test_group_chat_team.py` → 124 passed, 1 skipped。
  - `uv run pytest -q tests/web_tests/test_supervisor_s0_seams_browser.py` → 1 passed。
  - `uv run pytest -q tests/web_tests` → 699 passed, 8 skipped, 1 failed：`test_python_version_compat.py::test_source_compiles_on_lowest_supported_python` 因 Windows 子进程命令行过长报 `WinError 206`（仓库绝对路径 + 全仓文件列表导致），属环境性失败，**不作为代码缺陷**；全量 pytest（tasks 4.2）仍未执行。
  - `npx --yes @fission-ai/openspec@1.4.1 validate --all --strict` → 29 passed, 0 failed。
  - `uv run python scripts/check_openspec_artifacts.py --base-ref origin/master --require-base` → Project rule checks passed。
  - 额外做了两个只读复现脚本验证 B1 / B2，见下文证据。

## 第 1 轮

### 开批（medium+）

- **B1** [high]: 正常收口的 `_stop_receiver` 会吞掉调用方的 `CancelledError`，被取消后仍继续启动边界排队 run，违反「取消时只停止 receiver、保留队列、不启动新 run」且取消语义上抛的契约。证据：`web/session.py:2143-2154` 的 `_stop_receiver` 无条件 `except asyncio.CancelledError: pass`，而 `await receiver_task` 在**外层任务被取消**与**仅 receiver 被取消**两种情况下都会抛 `CancelledError`，无法区分；正常收口路径 `web/session.py:2301-2311` 在该 await 之后继续 `while True: boundary = queue.popleft(); await _run_item(boundary)`；同一 helper 还用于 `web/session.py:2205-2211`（single_run finally）与 `web/session.py:2224-2234`（drain finally）。只读复现：构造一个在取消后慢清理并往队列塞 `boundary` 的 receiver，调用 `_drain_followups`，在 `_stop_receiver` 等待窗口取消外层任务，结果 `_drain_followups` 正常返回（未传播 `CancelledError`）且执行了第 2 次 LLM 调用（`boundary` 被启动）。该行为违反 `specs/web-ui/spec.md:12` / `:16` / `:97` 的取消保留与不启动新 run 语义，与 observability spec `:56`「CancelledError 继续向上传播」方向相反。修复要求：`_stop_receiver` 必须区分自身取消 receiver 与外层取消（例如记录取消前当前 task 的 cancelling 计数 / 判断当前 task 是否正在取消，外层取消时原样 re-raise），并补「正常收口 `_stop_receiver` 等待期间外层取消 → 传播 `CancelledError`、队列保留、不执行边界项」回归测试。

- **B2** [medium]: 用户消息/图片构造移入 `run_agent` try 后，启动阶段异常（坏 `upload_id`/坏 data URL）会经 `finally` 无条件清空 `session.resume_snapshot`，导致恢复会话在未真正 resume 的情况下丢失上下文（下一次 run 只看到新消息）。证据：`web/session.py:2452-2486` 在 `session.agent.run` 之前构造图片/追加用户消息；坏图片抛 `ValueError` 进入 `web/session.py:2492-2511` 错误分支；随后 `web/session.py:2519-2522` 的 finally 无条件执行 `session.resume_snapshot = None`（注释假设「run 完成后恢复上下文已并入 session.messages」，但 `agent.run` 从未被调用，resume 分支 `agent/loop.py:731-771` 未执行）。只读复现：以含 `old-history` 的 `SessionSnapshot` 创建会话，先用 `images=[{"upload_id":"../bad"}]` 触发错误 run，再发正常消息 `next-ok`；第二次 LLM 调用的 messages 仅包含 `next-ok`，`old-history` 丢失（此前基线把图片构造放在 `run_agent` 之外，错误直接上抛，不会清空 snapshot）。修复要求：仅当 `AgentLoop.run` 确实被调用并开始消费 resume 快照后才清空 `session.resume_snapshot`（可用 consumed 标志或在 `agent.run` 调用点之后清理；启动构造失败/早退必须保留快照），并补「resume + 坏图片启动失败后下一条消息仍带恢复历史」回归测试。

- **B3** [medium]: `tasks.md` 多个测试项已勾 `[x]`，但对应回归测试在仓库中不存在（含若干本次设计反复强调的取消/硬上界/无 done/清理路径），造成测试覆盖与任务完成度失真，且 B1/B2 正落在这些未覆盖路径上。证据：
  - `tasks.md:20`（1.5）声称已有但 `tests/web_tests/test_session.py:1210-1786` 未包含：`max_size+1` 多次取消不增长并续跑、`popleft` 到 `run` 之间无 await 的取消测试、正常收口/外层取消边界（现有 `tests/web_tests/test_session.py:1536-1566` 只测直接调用 `_drain_followups` 的成功边界排空，未测外层取消）、`remove_session`/`unload_session` 清空队列、`cancel` 帧保留队列、`allow_queue=False` receiver 处理审批/提问（`tests/web_tests/test_session.py:1502-1534` 只测 `_send_receipt` 与 ping 的独立测试，实际 `allow_queue=False` 测试 `:1373-1413` 只断言 ping）、receiver 跨 run 生命周期/真实 receiver 边界帧不丢、no-done fake agent 不伪造 done / finalize 一次（现有 `_DegradingAgent` 测试 `:1060-1140` 只断言 reasoning 事件与回写，未断言无伪造 done 与 trace finalize 次数）。
  - `tasks.md:19`（1.4）声称的「早取消」trace 与「symlink/junction 逃逸负例」缺失：`tests/web_tests/test_session_trace.py:47-58` 只有 symlink 一项，无 junction 用例，也无早取消生成 `completion=cancelled` 的用例。
  - `tasks.md:22`（1.7）声称 `test_multi_session` 增加「默认队列入队/排空断言」，但 `tests/web_tests/test_multi_session.py:766-795` 只测了 `followup_queue_enabled=False` 的旧拒绝行为（默认排队虽在 `test_supervisor_s0_seams.py` 覆盖，但本文件断言并未添加）。
  - `tasks.md:21`（1.6）声称「slash 命令同连接不入队」，但 `tests/web_tests/test_supervisor_s0_seams.py:292-379` 只测了命令触发 run 被拒/暂停，未测运行中同连接发送 `/clear` 等 slash 帧被 receiver 忽略且不入队、不产生 LLM/回执。
  - `tasks.md:24`（1.9）的浏览器用例 `tests/web_tests/test_supervisor_s0_seams_browser.py:100-141` 未直接断言 `sendInFlight`/真实发送流程（仅手工置按钮 disabled/status 后 dispatch 事件），覆盖偏浅（分支接线仍被按钮/状态断言间接捕获，见 L4）。
  影响：多项关键不变量只靠实现自证，变异不会被测试捕获（B1 的取消窗口即无测试保护）。修复要求：补齐上述回归测试（优先按 tasks 原始清单补真实行为断言，而非仅改文字），或如实回退对应 `[x]` 并说明；B1/B2 修复必须同时带回归测试。

- **B4** [medium]: `allow_queue=False`（slash 命令触发的单次 run）期间，同连接新 chat 帧被服务端显式回 `run_in_progress`，但前端仍把 `run_in_progress` 当终态 error：会清空当前 slash run 的 `currentAssistantMsg`、`settleOrphanToolRows()`、重置 `sendInFlight`/发送按钮/状态，破坏当前仍在流式输出的 slash run 展示与工具行配对。证据：`web/session.py:2369-2373` 在 `followup_queue_suspended` 时向同连接回 `run_in_progress`（这是本 change 新增的同连接路径；基线同连接 chat 是被静默忽略的）；`web/static/chat.js:672-680` 只有 `isQueueFullError(data)` 走非终态分支，其余 error 一律 `currentAssistantMsg = null; settleOrphanToolRows(); addMessage(...)`；包装器 `web/static/chat.js:2131-2138` 对非 `queue_full` 的 error 一律 `sendInFlight = false`、恢复按钮与状态。`specs/web-ui/spec.md:218` 要求「非终态错误（例如 `code="queue_full"` 的 `error` 事件）SHALL NOT 触发收尾、SHALL NOT 清空未配对队列、SHALL NOT 打断当前 run 的流式展示」，而 `run_in_progress` 在运行中拒绝新消息同样是相对当前 run 的非终态错误。影响：slash run 长任务期间用户在输入框回车发送后续 chat（前端未阻止发送）即会看到流式输出被拆分、进行中工具行被异常收尾、发送按钮提前恢复。修复要求：前端按「是否仍有活动 run / 错误是否属于当前 run 终态」区分非终态错误（至少将运行期间收到的 `run_in_progress` 拒绝按非终态处理），保留 `currentAssistantMsg`、未配对工具行与发送状态；同步更新 `specs/web-ui/spec.md`（若非终态判定不止 `queue_full`）与 JS/浏览器回归测试。

### low / nit 登记

- **L1**（文档/任务口径）：`tasks.md:41`（3.3）要求简历/面试亮点「引用 #339/#340 与真实实现/测试证据」，但 `docs/interview-bullets/resume-bullets.md:3`、`:9` 与 `docs/interview-bullets/interview-prep.md` 的新增句均未出现 `#339/#340` 或实现/测试文件证据引用；建议补齐 issue/证据指针，或把任务描述改为与实际一致。不修不影响功能。
- **L2**（验收证据）：`tasks.md:53`（4.6）勾选 `[x]` 声称保存端到端验收证据（change 根目录非 `reviews/` 文档或 tasks 记录），但 `openspec/changes/supervisor-s0-seams/` 下无对应证据文件/记录；`tasks.md:52`（4.5）benchmark smoke 也无记录结果。建议补一条简短验收记录或改为未勾选；属过程证据 nit。
- **L3**（测试布局）：`tasks.md:22` 声称的 `test_multi_session` 默认排队断言未落在该文件，但默认入队/排空已由 `tests/web_tests/test_supervisor_s0_seams.py:131-205` 等价覆盖；建议修正任务措辞或补一条断言以保持文件级回归意图。已并入 B3 的证据清单，不单独要求。
- **L4**（浏览器测试强度）：`tests/web_tests/test_supervisor_s0_seams_browser.py:100-141` 通过手工改 DOM 模拟运行态而非走真实发送/流式流程，且未直接断言 `sendInFlight`；当前断言仍能捕获 wrapper 分支回归，但「LOW-5 分支接线」的真实发送链路覆盖有限。可选增强，不阻断。
- **L5**（实现健壮性）：`web/session_trace.py:76-94` `_atomic_write_text` 在 `tempfile.mkstemp` 之后若 `os.fdopen` 抛异常，已创建的 `fd` 可能泄漏（未显式 close）；建议在 `try` 外先持有 fd 并在异常路径关闭（或 `try/finally` 关闭）。另未 `fsync`（设计已接受同步写+replace 语义），仅低风险 nit。
- **L6**（数据一致性 nit）：`web/session.py:2408` 的 `image_count=len(images) if images else 0` 会把非 dict 图片项计入（`run_agent` `:2459-2461` 直接 `continue` 跳过），在直接 single-run 传入畸形 images 时 trace 的 `image_count` 与实际构造块数不一致；队列路径已在 `_normalize_queue_images` 过滤，影响仅限直接调用边缘，建议按有效图片项计数。
- **L7**（spec/test 清晰度 nit）：`specs/web-ui/spec.md:85-90` 的 Scenario 构造「队列总长度达到 `max_size + 1 = 2` 时 run_session 在收尾前被取消」在公开 `run_session` 流程下不可观察（同步段 `enqueue`→`popleft` 之间无 await，取消只能发生在队列已回到 ≤ `max_size` 之后）；实现硬上界本身成立，但该 Scenario 若要作为回归用例，应明确通过直接构造队列（或测试内部同步段钩子）验证，否则实现者可能写出无法真正覆盖目标分支的测试。建议修订场景措辞。

### 任务逐项核验摘要

- **0.1-0.6**：`reviews/grill-design.md` 的 Confirmed Decisions（含 `来源:`）、Open Questions + User Confirmation 齐备；`reviews/grill-adversarial.md` 以 `PASS` 收口；`design.md` 有 `## Pre-Implementation Review`；proposal 有 full RIR；`docs/openspec-change-backlog.md` 与 `workflow-events.jsonl` 有立项/backlog_updated 记录 → 真实存在。
- **1.1-1.3**：`tests/web_tests/test_followup_queue.py`、`tests/agent/test_config.py` 追加、`tests/agent/test_trace_recorder.py` 追加与 `asterwynd.example.yaml` 两个配置项均存在且通过 → verified。
- **1.4**：路径校验、finalize/头顺序/UTF-8/清理/写失败隔离存在；**缺 junction 负例与早取消 trace 用例**（见 B3）。
- **1.5**：已存在 FIFO/position/queue_full/禁用/room_member/reset/残留排空/allow_queue=False 暂停/边界成功/取消续跑/坏图片/取消配对修复/写失败隔离等；**缺失清单见 B3**（硬上界多次取消、popleft→run 取消、closeout 外层取消、remove/unload、cancel 帧保留、审批/提问 receiver、no-done 断言、真实 receiver 生命周期等）。
- **1.6**：真实 uvicorn 集成测试覆盖同连接 3 条、第二连接、queue_full 定向、禁用回退、slash activation 不泄漏、slash 运行暂停 chat、reset、trace 落盘/错误/写失败/resume → 大部分 verified；运行中同连接 slash 帧忽略场景未测（B3）。
- **1.7**：`test_reconnect_pending_interaction.py:296` 已显式禁用配置；`test_multi_session.py` 仅禁用配置路径（默认队列断言未落该文件，见 B3/L3）；`test_group_chat_team.py` / `test_server.py` resume 语义测试通过 → 部分 verified。
- **1.8**：JS harness 提取真实 `ERROR_MESSAGES`、CRLF 归一、`isQueueFullError` 单测存在且通过 → verified。
- **1.9**：浏览器回归存在并通过；未直接断言 `sendInFlight` / 真实发送链路（L4）→ 部分 verified。
- **2.1-2.8**：新增/修改模块与关键接线均存在；但实现存在 B1（`_stop_receiver` 吞取消）、B2（resume 快照误清）、B4（前端 `run_in_progress` 终态处理）三个问题 → 主体存在但需修复。
- **3.1、3.2、3.4、3.5、3.6**：文档、README/README_EN 同步、backlog 登记与 TBD 检查真实存在 → verified；**3.3** issue/证据引用缺失（L1）。
- **4.1**：相关测试实测通过（除 `test_python_version_compat.py` 的环境性 `WinError 206`，不计为代码缺陷）→ verified；**4.3/4.4** 复审实测通过；**4.5** 无记录、**4.6** 无验收证据文件（L2）；**4.2 / 5.x** 未勾选，按规则不视为本轮缺陷。

## 第 2 轮（修复验证）

验证范围：`65f141dc` → 修复提交 `9f30b32a`；本轮只做第 1 轮批次 B1–B4 的修复验证与 low/nit 核对，验证期发现只登记不扩批。

### 逐条核验（B1–B4）

- **B1**：**verified**。`web/session.py:2143-2161` 的 `_stop_receiver` 在捕获 `CancelledError` 后检查 `asyncio.current_task().cancelling() > 0` 并 re-raise，仍吞掉仅 receiver 自身被取消的 `CancelledError`；外层取消因此不会继续进入 `web/session.py` 正常收口边界排空（`_drain_followups` 的 `await self._stop_receiver(receiver_task)` 之后的 `while True: boundary = queue.popleft()` 不再可达）。回归 `tests/web_tests/test_session.py:1795-1833` `test_stop_receiver_outer_cancel_propagates_and_no_boundary_run` 断言 `CancelledError` 上抛、`llm.call_count == 1`、queue 保留 `boundary`。复审复跑第 1 轮同款只读复现脚本：修复前为正常返回且 `llm.call_count == 2`，修复后输出 `DRAIN propagated CancelledError, calls: 1 queue: 1`。相关测试 161 passed。

- **B2**：**verified**。`web/session.py:2459-2498` 在 `session.agent.run(...)` 调用前设置 `agent_run_started = True`（此前完成图片/用户消息构造，构造异常时仍为 False）；`web/session.py:2531-2536` finally 仅在 `agent_run_started` 为真时清空 `session.resume_snapshot = None`。回归 `tests/web_tests/test_session.py:1836-1881` `test_resume_snapshot_preserved_after_image_setup_error` 断言坏图片 run 后 `resume_snapshot is not None`、下一 run LLM 看到 `old-history`，真正运行后快照被消费。复审同款只读复现确认：坏图片后 `resume_snapshot=True`，下一 run users 为 `['old-history', '[Session resumed. ...]', 'next-ok']`，之后 `resume_snapshot=False`。

- **B3**：**verified**。第 1 轮缺失的回归已落地且通过（本轮实测 `test_session.py`/`test_session_trace.py`/`test_multi_session.py`/`test_supervisor_s0_seams.py` 等 161 passed, 1 pre-existing skip）：`tests/web_tests/test_session.py:1795`（B1 closeout 外层取消）、`:1836`（B2 resume 快照）、`:1883`（硬上界取消保留并续跑 FIFO）、`:1914`（residual 运行中取消保留 current）、`:1944`（remove/unload 清队列）、`:1960`（cancel 帧保留/reset 清空）、`:1986`（`allow_queue=False` receiver 路由 `user_answer`）、`:2015`（no-done fake agent 不伪造 done 且 trace completion 恰一次）、`:2046`（取消写 `completion=cancelled` trace 且链头完整）、`:2084`（整段 drain 只创建一次 receiver）；`tests/web_tests/test_session_trace.py:165-182`（Windows junction 逃逸负例，本机实际运行通过未 skip）；`tests/web_tests/test_multi_session.py:799-825`（默认队列入队/排空）；`tests/web_tests/test_supervisor_s0_seams.py:485-507`（运行中同连接 `/clear` 帧被忽略）。`tasks.md` 第 6 节同步记录修复项。

- **B4**：**verified**。`web/static/chat.js:749-751` 新增 `isNonTerminalChatError`（`queue_full` 或 `run_in_progress`），`case 'error'`（`:672-682`）与完成态包装器（`:2136-2145`）共用该判定；`run_in_progress` 只追加可读错误、不清 `currentAssistantMsg`/不收尾工具行/不重置 `sendInFlight`/发送按钮/状态。Spec delta `openspec/changes/supervisor-s0-seams/specs/web-ui/spec.md:140-159` 与 `:226` 同步更新，JS 单测 `tests/web_tests/test_llm_error_detail_js.py:92-100` 覆盖 `isNonTerminalChatError`，浏览器回归 `tests/web_tests/test_supervisor_s0_seams_browser.py:143-150` 补充 `run_in_progress` 非终态断言且通过。

### low / nit 核对

- **L1**：部分处理——`docs/interview-bullets/resume-bullets.md:3`、`:9` 已补 `#339/#340` 与测试文件证据；`docs/interview-bullets/interview-prep.md` 未补 issue/证据引用，属可选文档 nit，不阻断。
- **L2**：已处理——新增 `openspec/changes/supervisor-s0-seams/acceptance-evidence.md`，含自动化测试、E2E、浏览器、benchmark smoke 与门禁记录；`tasks.md:53` 4.6 指向该文件。
- **L3**：已处理——`tests/web_tests/test_multi_session.py:799-825` 增加默认队列入队/排空断言。
- **L4**：已处理——浏览器回归新增 `run_in_progress` 断言（仍为手工 DOM 设置运行态，未直接断言 `sendInFlight`，但按钮/状态/工具行分支已覆盖）。
- **L5**：已处理——`web/session_trace.py:84-92` `os.fdopen` 失败时显式 `os.close(fd)` 后重抛，不泄漏 fd。
- **L6**：已处理——`web/session.py:2409-2411` `image_count` 只统计 `isinstance(img, dict)`。
- **L7**：已处理——`specs/web-ui/spec.md:85-90` 改为公开 `run_session` 可观察的取消流程并注明硬上界单测；`tasks.md` 第 6 节记录。

### 本轮验证期 low / nit 登记（不扩批、不阻断）

- **L8**：`tests/web_tests/test_session.py:1883` 名为「multiple_cancel」但实际只执行一次取消后直接完成续跑，而 spec Scenario `specs/web-ui/spec.md:87-90` 写「新的调用…并在运行中再次取消」；硬上界与取消保留已有覆盖，建议后续补第二次取消断言以与 Scenario 字面完全一致。
- **L9**：`tests/web_tests/test_session.py:1986` 只显式覆盖 `user_answer`，`allow_queue=False` 下 `approval_response` 路由复用同一 `route_interaction_message` 逻辑但无专门断言；可选补一条审批路由回归。
- **L10**：`tests/web_tests/test_session.py:1914` 测试中对 current 做了手工 `popleft`+`enqueue` 复原，直接证明力略弱于从时序上锁定「popleft 与启动 run 之间无 await」；当前实现与断言均通过，不阻断。

### 第 2 轮验证结果

- `uv run pytest -q tests/web_tests/test_session.py tests/web_tests/test_session_trace.py tests/web_tests/test_multi_session.py tests/web_tests/test_supervisor_s0_seams.py tests/web_tests/test_llm_error_detail_js.py tests/web_tests/test_supervisor_s0_seams_browser.py` → 161 passed, 1 skipped（skip 为基线既有的 Windows 大小写不敏感用例 `test_multi_session.py:486`）。
- `npx --yes @fission-ai/openspec@1.4.1 validate --all --strict` → 29 passed, 0 failed。
- `uv run python scripts/check_openspec_artifacts.py --base-ref origin/master --require-base` → 本轮报告改 `PASS` 后应通过（第 1 轮 BLOCKED 文本触发的拦截已随出口更新解除）。
- B1/B2 只读复现脚本分别确认取消传播且无边界 run、resume 快照保留并在下一次真实 run 消费。

## 闭环出口

PASS

核验摘要：第 1 轮 B1–B4（4 条 medium+）均已修复并由新增回归测试与只读复现验证 verified；low/nit L1–L7 已处理或仅余可选文档 nit，本轮新增 L8–L10 为不阻断的可选增强登记，无 deferred、无阻塞项，进入 building review 下一阶段。
