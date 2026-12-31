# Tasks: Super-agent S0 接缝补齐——会话级 follow-up 排队与 Web run trace 落盘

> **结算次序（收尾）**：本文件在最后一个内容提交上落定 → 同步 spec / 文档 → 归档 move（独立提交）→ 本地复验 → 结算 `tasks.md`（未勾且未标 `(post-merge)` 必须为 0）→ 用归档目录名重建 witnessloop 三份 manifest → `gate / check` 机械复核 → 发起 PR。

## 0. 设计追问与对抗收敛（前置门，不完成不开工）

- [x] 0.1 使用独立零记忆 subagent 完成设计追问，产出 `reviews/grill-design.md`（`## Confirmed Decisions` ≥ 3 条且每条含块级 `来源:`；`## Open Questions` 与 `## User Confirmation` 存在且所有 Q 已确认）。
- [x] 0.2 按 grill Findings 修订 `design.md` / `specs/` / `tasks.md`（含队列 drain 语义、`MODIFIED Requirements`、slash 边界、前端 `queue_full` 非终态、trace 时序/原子写/群聊隔离、既有测试适配）。
- [x] 0.3 独立零记忆 subagent 对修订后的设计做对抗验证（批次模型，出口 `PASS`/`BLOCKED`），产出 `reviews/grill-adversarial.md`；被证伪/需修订项回写 `design.md` 与 spec delta。
- [x] 0.4 整合 `design.md` 的 `## Pre-Implementation Review`（确认决策、否决方案、残余风险、测试策略）。
- [x] 0.5 核对 `## Reference Implementation Research`（full）与本 change 设计影响；如调研结论变化先回写 proposal/design。
- [x] 0.6 立项登记 `docs/openspec-change-backlog.md`（issue #340）并写入 `workflow-events.jsonl` 的 `backlog_updated` 事件。

## 1. 规格与测试先行（TDD）

- [x] 1.1 新增 `tests/web_tests/test_followup_queue.py`：FIFO 顺序、容量满返回 False 且不丢旧项、popleft/clear、空队列 popleft、非法 max_size 校验；`capacity_exempt=True` 在总长度 `< max_size + 1` 时可入队、普通入队要求 `< max_size`、硬上界 `max_size + 1` 不可突破、`__len__` 计入全部等待条目。
- [x] 1.2 `tests/agent/test_config.py` 追加：`web.followup_queue_enabled` / `web.followup_queue_max_size` 默认值、YAML 覆盖、bool 严格性（字符串/整数拒绝）、max_size 0/负数/字符串/bool 拒绝；同步 `asterwynd.example.yaml`。
- [x] 1.3 `tests/agent/test_trace_recorder.py` 追加：`record_user_message` 记录 content/image_count；非 `full_trace` 超长文本有界并带标记；`full_trace` 保留全文；`schema_version` 仍为 `1.1`。
- [x] 1.4 新增 `tests/web_tests/test_session_trace.py`：`run_trace_path` 路径/非法 run_id（`..`、`/`、`:`、盘符、空、Windows 保留名）与锚定 workspace root 的包含校验（symlink/junction 逃逸负例，平台不支持 skip）；`WebRunTrace` finalize 幂等、completed/error/cancelled、resume 头补录与去重、头顺序（`run_started` 先于 `user_message`）、早取消；UTF-8（CJK/emoji）、同目录临时文件、失败清理临时文件且不抛/不留半截目标；trace 步骤链与 schema。
- [x] 1.5 `tests/web_tests/test_session.py` 追加：并发 `run_session` 入队与 drain FIFO、锁占用/接收任务入队的 position（等于入队后 `len(queue)`，含等待中的本次消息）、锁空闲本次调用不发 `message_queued`、`queue_full`、开关关闭回退 `run_in_progress`、`room_member` 禁用、reset/remove_session/unload_session 清空、cancel 保留队列、drain 取消后残留队列续跑 FIFO；**残留满队列（max_size=1）新调用先排空残留不误拒**；**残留执行期间 reset 清空仍在等待的本次调用消息（之后新消息不冒充残留/不越过）**；**硬上界 `max_size + 1` 多次取消不增长 + 后续调用可排空**；**drain 正常收口边界入队项执行 vs 外层取消保留队列不启动新 run**；**popleft 与 run 之间无 await：取消不会丢失被取出的项**；`allow_queue=False` 锁空闲只跑本次不排空残留；**`allow_queue=False` 运行期间同连接/跨连接 chat 回 `run_in_progress` 且不入队、不回 `message_queued`，运行结束队列为空**；**`allow_queue=False` 单次运行期间 receiver 仍处理 ping/审批/提问**；`_send_receipt` 抗取消（显式等待 shield 后传播取消）；receiver 跨 run 生命周期/边界帧不丢；no-done fake agent（不伪造 done、reasoning_disabled 可见、finalize 一次）；取消于工具调用中时 `tool_pairing_repaired` 在 `completion` 前；坏图片排队产生 error 终态 trace 且不打断后续队列；正常/错误/取消/resume run 的 trace 落盘与写失败隔离；适配 3 个无参 fake agent 的 `run()` 签名接受 `trace_recorder`/`run_id`。
- [x] 1.6 新增 `tests/web_tests/test_supervisor_s0_seams.py`（真实 uvicorn + websockets）：同连接运行中连发 3 条 → 0 丢/保序/无额外 LLM；第二连接入队不报 `run_in_progress`；队列满只回提交连接；禁用开关回退；slash 命令同连接不入队 + 命令触发 run 拒绝排队；**忙时 slash skill 被拒后下一个排队 follow-up 不携带该 skill activation**；**slash 命令运行期间同连接/另一连接发 chat 收到 `run_in_progress` 且无 `message_queued`/无滞留**；运行中 reset 清队列；Web run 落盘 trace 与错误 run `completion=error`；trace 写失败不影响 done；resume 首次 run trace 有链头。
- [x] 1.7 更新既有测试：`tests/web_tests/test_reconnect_pending_interaction.py:296` 改显式禁用配置回归；`tests/web_tests/test_multi_session.py:766-789` 改为禁用配置旧行为回归 + 默认队列入队/排空断言；确认 `test_group_chat_team.py:293` / `test_server.py` resume 语义不变。
- [x] 1.8 更新 `tests/web_tests/test_llm_error_detail_js.py` harness 从 `chat.js` 提取真实 `ERROR_MESSAGES`（不再 mock 固定对象，读取时归一化 CRLF），断言 `run_in_progress`/`queue_full` 真实中文映射与 `detail` 追加；**强制单测** `isQueueFullError` 非终态判定函数（`queue_full` true，`run_in_progress`/空/非对象 false）。
- [x] 1.9 新增 Playwright 浏览器回归（`tests/web_tests/test_supervisor_s0_seams_browser.py`，无 Playwright 浏览器时按既有模式 skip）：运行中 assistant 有内容/未配对工具行时触发 `queue_full`，断言错误提示出现、当前 assistant 内容与工具行保持、`sendInFlight`/发送按钮保持运行态（覆盖 LOW-5 分支接线）。

## 2. 实现

- [x] 2.1 新增 `web/followup_queue.py`：`PendingUserMessage` + `FollowupQueue`。
- [x] 2.2 `agent/config.py`：`DEFAULT_FOLLOWUP_QUEUE_MAX_SIZE`、`WebConfig` 两字段、`_parse_web_config` 严格解析（bool 严格 + 正整数拒绝 bool）；`asterwynd.example.yaml` 现有 `web:` 段注释示例。
- [x] 2.3 `agent/trace_recorder.py`：新增 `record_user_message(content, image_count=0)`（`bound_text` 有界）。
- [x] 2.4 新增 `web/session_trace.py`：`run_trace_path`（safe run_id + Windows 保留名 + 锚定 workspace root 的 traces 目录/目标包含校验）与 `WebRunTrace`（resume 链头去重与链头顺序重排、on_loop_event、finalize 幂等、有界 content、同目录 tmp + UTF-8 + `os.replace`、失败 best-effort 清理与吞掉）。
- [x] 2.5 `web/session.py`：`AgentSession` 构造关键字参数（队列/开关/kind/`followup_queue_suspended`）；`SessionManager` 注入配置并排除 `room_member`；`run_session(..., allow_queue=True)` 锁占用入队/满/暂停/禁用；锁空闲单次路径（接收器仍创建，不排空残留，`allow_queue=False` 期间首个 await 前置 suspended 并在嵌套 finally 清除、清除后到锁释放无 await）与 drain 路径（同步 admit 本次消息：队列达硬上界时先 popleft 残留腾位、入队本次消息再执行；任何 await 前本次消息已在队列中；popleft 与启动 run 之间无 await；锁空闲本次调用不发 `message_queued`；硬上界 `max_size+1`，FIFO 得「残留 → 本次 → 新消息」；receiver 整段持有；正常收口先 stop receiver 再边界排空；取消分支只 stop receiver + 保留队列）；`_receive_interactions` 普通 chat 入队 / 暂停时回 `run_in_progress` / 禁用忽略、slash 忽略、reset 清队列、cancel 只 fail_pending；`_send_receipt` shield + 取消时显式等待；`_run_session_locked` 接入 `WebRunTrace`/`run_id`/`trace_recorder`、用户消息与图片构造移入 `run_agent` try、延迟 `done`（可空不伪造）到 `agent.run` 返回且 finalize 后再广播、异常/取消 finalize、finally 先 cancel/await `agent_task` 再幂等 finalize 兜底；`remove_session`/`unload_session` 清队列；`WebSessionRunner.run` 传 `allow_queue=False`。
- [x] 2.6 `web/server.py`：slash `run_agent` 分支传 `allow_queue=False`，且仅在 `not session.run_lock.locked()` 时 `skill_runtime.queue_activation`（避免被拒后 activation 泄漏）；主循环 reset 清队列（remove_session）；确认跨连接 run_session 入队路径无需协议改动。
- [x] 2.7 `web/static/chat.js`：`ERROR_MESSAGES` 增加 `queue_full` 中文文案；新增 `isQueueFullError` 纯函数并在 `case 'error'` 与完成态包装器使用（非终态分支不清 `currentAssistantMsg`/不收尾工具行/不重置发送状态）。
- [x] 2.8 复核边界：运行中 slash 不入队；`WebSessionRunner` 语义不动；`Message`/AgentLoop/工具协议未改；trace 路径锚定 workspace 不逃逸；`completion` 为 disk trace 最后一步（含取消路径）。

## 3. 文档与面试材料

- [x] 3.1 更新 `docs/architecture.md` 的 Web UI 章节（session follow-up 队列语义、配置项、`.asterwynd/traces/<run_id>.json` 与失败隔离、`queue_full` 非终态）。
- [x] 3.2 更新 `docs/interview-script/questions/Q09-observability.md`（Web trace 落盘、`user_message`/`completion` 链、失败隔离）与 `docs/interview-script/questions/Q02-agent-loop.md`（follow-up 队列与 turn 边界语义）。
- [x] 3.3 更新 `docs/interview-bullets/resume-bullets.md`（及必要的 `interview-prep.md`）加入 Personal/Super-agent 连续性与可证明性亮点（引用 #339/#340 与真实实现/测试证据）。
- [x] 3.4 检查 `README.md` / `README_EN.md` 是否需要同步（若改 README 则必须同变更同步 README_EN）；检查 `docs/development-guide.md` 等配置/使用说明的相关段落。
- [x] 3.5 更新 `docs/openspec-change-backlog.md`：立项时登记本 change（issue #340），归档前移除。
- [x] 3.6 核对 proposal/design/spec/tasks 中无残留未解释的 `unknown`/`TBD`/`待确认`（RIR 内容门槛）。

## 4. 验证

- [x] 4.1 运行相关单测/集成/JS 测试（队列、配置、trace、web session/server、multi_session、reconnect、issue304 resume、group chat、chat JS 等）并确认全绿。
- [x] 4.2 运行全量 `uv run pytest -q` 并记录结果（Windows 本机按目录完整覆盖：tests/agent 2855 passed / 105 pre-existing env failures；tests/benchmark + root tests 831 passed / 31 pre-existing env failures；tests/web_tests 699 passed / 1 环境失败（Windows 命令行长度 `WinError 206`）；review 修复后 S0 相关 web 测试 337 passed；详见 `acceptance-evidence.md`）。
- [x] 4.3 运行 `npx --yes @fission-ai/openspec@1.4.1 validate --all --strict`。
- [x] 4.4 运行 `uv run python scripts/check_openspec_artifacts.py --base-ref origin/master --require-base`。
- [x] 4.5 运行 benchmark smoke（fake / gate-smoke 路径）确认 Web 改动未影响 coding-agent 主路径回归门禁。
- [x] 4.6 端到端验证：真实 uvicorn + websockets 客户端发 3 条消息并读取 `.asterwynd/traces/<run_id>.json`，验收证据记录于 `acceptance-evidence.md`。

## 5. 审阅闭环与 PR 收尾

- [x] 5.1 独立零记忆 reviewer 运行 `/review-loop`（building）→ `reviews/building-review.md`，`## 闭环出口` 首个非空行为 `PASS`；所有 medium+ 修复并加回归测试，low/nit 登记理由。
- [x] 5.2 同步 spec delta 进 `openspec/specs/web-ui/spec.md`（ADDED + 三处 MODIFIED：并发发送被拒、跨连接 run 事件出口、工具调用配对收尾）与 `openspec/specs/observability/spec.md`，并写入每份受保护路径对应的 `workflow-events.jsonl` `current_spec_synced` 事件；backlog 维护写入 `backlog_updated` 事件。
- [x] 5.3 将 change 归档到 `openspec/changes/archive/2026-12-15-supervisor-s0-seams/`（独立提交，纯 move），从 backlog 移除本 change。
- [x] 5.4 用归档目录名重建 `reviews/grill.manifest.json` / `reviews/grill-adversarial.manifest.json` / `reviews/building.manifest.json` 并单独提交证据。
- [x] 5.5 复跑 OpenSpec strict validate 与瘦项目规则 checker，确认 archive-point 完成度门通过；检查 `git diff origin/master...HEAD` 未包含 `.asterwynd/` 等生成物。
- [x] 5.6 推送分支 `supervisor-s0-seams/2026-12-15` 到远端并创建 PR（base 为 `master`，不合并 master）；PR 描述写明 issue #340、验证命令与结果、非目标边界。
- [ ] 5.7 (post-merge) PR 合入后为 issue #340 补完成说明 comment 并关闭，确认本地 master 快进、active change 目录不存在、backlog 干净。

## 6. 审阅修复（building review 第 1 轮）

- [x] B1 [high]：`_stop_receiver` 区分 receiver 自身取消与外层 `run_session` 取消（`current.cancelling()>0` 时 re-raise），正常收口遇外层取消不再启动边界排队 run。回归：`tests/web_tests/test_session.py::test_stop_receiver_outer_cancel_propagates_and_no_boundary_run`。
- [x] B2 [medium]：`run_agent` 仅在 `AgentLoop.run` 实际被调用（`agent_run_started=True`）后才清空 `session.resume_snapshot`；图片/消息构造失败保留恢复历史。回归：`tests/web_tests/test_session.py::test_resume_snapshot_preserved_after_image_setup_error`。
- [x] B3 [medium]：补齐缺失回归——硬上界多次取消续跑、popleft→run 取消保留 current、remove/unload 清队列、cancel 帧保留队列、`allow_queue=False` receiver 路由 `user_answer`、no-done fake agent 不伪造 done 且 finalize 一次、早取消 canceled trace、receiver 整段 drain 只创建一次、trace junction 逃逸、`test_multi_session` 默认队列入队断言、slash 帧运行中忽略 E2E（见 `tests/web_tests/test_session.py` / `test_session_trace.py` / `test_multi_session.py` / `test_supervisor_s0_seams.py`）。
- [x] B4 [medium]：前端新增 `isNonTerminalChatError`，把运行中拒绝类 `run_in_progress` 与 `queue_full` 一并按非终态处理（不改流式游标/工具行/发送状态）；spec delta 与 JS/浏览器回归同步。
- [x] L1：简历/面试材料补 #339/#340 与测试文件证据；L2：新增 `acceptance-evidence.md` 并更新 4.6；L4：浏览器回归补 `run_in_progress` 非终态断言；L5：`_atomic_write_text` fdopen 失败关闭 fd；L6：`image_count` 只计 dict 图片项；L7：spec 多次取消 Scenario 改为可观察流程并注明硬上界单测。
