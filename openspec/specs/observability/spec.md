# 可观测性 规格

## Purpose

定义 可观测性 能力域的规格。当前为基线状态；深化需求通过 OpenSpec change 的 spec delta 演进。
## Requirements
### Requirement: 可观测性 能力域基线

可观测性 能力域 SHALL 提供基础能力，深化需求通过 OpenSpec change 的 ADDED Requirements 合入演进。

#### Scenario: 能力域可扩展

- **GIVEN** 一个针对 可观测性 能力域的 OpenSpec change
- **WHEN** 该 change 的 spec delta 被接受
- **THEN** 能力域的 requirement 随 ADDED Requirements 演进

### Requirement: Structured Token Metrics

trace recorder SHALL 记录每次 LLM 迭代的 token（input/output tokens、model、finish_reason），SHALL 为每个 trace step 附加 wall-clock 时间戳，SHALL 暴露事件 schema 版本。

#### Scenario: LLM 迭代 token 记录

- **GIVEN** 一次带 token 用量的 LLM 迭代
- **WHEN** trace recorder 记录该迭代
- **THEN** input/output tokens、model、finish_reason 被记录
- **AND** 每个 trace step 携带时间戳
- **AND** 序列化 trace 包含 schema 版本

### Requirement: Cost Attribution (CostLedger)

可观测性系统 SHALL 通过 `CostLedger` 按 session/phase/tool 归属 token 成本，SHALL 输出可查账单（`by_session`/`by_phase`/`by_tool`），SHALL 将记录持久化到 JSONL 以支持跨 session 历史统计。

#### Scenario: session 成本账单

- **GIVEN** 一个含多 phase 多 tool 的 session
- **WHEN** ledger 记录 LLM 调用
- **THEN** token 成本按 session/phase/tool 分组
- **AND** 输出可查账单
- **AND** flush 到 JSONL 再 load 恢复相同总额

### Requirement: Error Auto-Classification

可观测性系统 SHALL 将系统级错误分类为四类（permission_denied/network_timeout/model_error/parameter_error），SHALL 优先使用结构化属性（error_type/finish_reason）+ 文本兜底，SHALL 为每类分配告警策略，SHALL NOT 自动分类语义错误（幻觉）——那由 LLM judge 处理。

#### Scenario: 结构化错误分类

- **GIVEN** 一个 `error_type=permission_denied` 的错误
- **WHEN** 分类器处理
- **THEN** 分类为 permission_denied
- **AND** 告警策略为 `immediate`

#### Scenario: 非结构化错误文本兜底

- **GIVEN** 含 "timed out" 的错误文本且无结构化字段
- **WHEN** 分类器处理
- **THEN** 分类为 network_timeout
- **AND** 告警策略为 `warn`

### Requirement: 事件 schema 扩展

`agent-runtime` 的 trace 事件 SHALL 增加 timestamp（TraceStep 字段，不污染 data 负载）、schema_version、llm_iteration 的 token/model/finish_reason 字段、tool_result 的 error_type 字段——全部向后兼容扩展。

#### Scenario: 既有事件结构不破坏

- **GIVEN** 一个既有 trace 事件（无 token/timestamp 字段）
- **WHEN** 新 recorder 序列化它
- **THEN** data 负载保持不变（timestamp 是 step 字段）
- **AND** schema_version 附加在顶层

### Requirement: Benchmark Regression Gate

可观测性系统 SHALL 提供 benchmark 回归门禁：持久化基线指标（success_rate、p95 latency），将新 run 与基线对比，当成功率下降超过 5 个百分点或 p95 延迟超过 `max(基线*1.05, 基线+1.0s)`（相对 5% + 1 秒绝对值下限，避免亚秒级基线受无意义相对抖动影响）时返回非零退出码。

#### Scenario: 门禁拦截劣化 run

- **GIVEN** 基线 `success_rate=0.95`、`p95_latency_s=10.0`
- **WHEN** 新 run 的 `success_rate=0.85` 或 `p95_latency_s=11.5`
- **THEN** 门禁返回非零
- **AND** 报告列出每个指标的 delta

#### Scenario: p95 恰在绝对下限上限处通过

- **GIVEN** 基线 `p95_latency_s=10.0`
- **WHEN** 新 run 的 `p95_latency_s=11.0`
- **THEN** 门禁通过（上限为 `max(10.5, 11.0)=11.0`，严格 `>`）

#### Scenario: 从信任的 run 更新基线

- **GIVEN** 一个信任的 run
- **WHEN** 门禁以 `--update-baseline` 运行
- **THEN** 基线文件被重写为该 run 的指标
- **AND** 后续 run 与新的基线对比

### Requirement: Session Timeline

可观测性系统 SHALL 暴露每个 session 的工具调用 timeline，按耗时（ms）降序排列，带成功状态，为 Web UI 整形条宽数据。

#### Scenario: session timeline 查询

- **GIVEN** 一个含不同耗时工具调用的 session
- **WHEN** 查询 timeline 端点
- **THEN** calls 按耗时降序返回
- **AND** 每条 call 携带 `tool_name`、`duration_ms`、`success`、`arguments`、`index`、`bar_pct`

### Requirement: error_type 在产生点打标

可观测性系统 SHALL 在关键错误产生点打标结构化 `error_type`，使 `record_tool_result` 收到的是结构化 signal 而非文本猜测。文本分类 SHALL 仅作为对未打标工具的兜底。

#### Scenario: Bash 超时打标

- **GIVEN** Bash 命令在沙箱中超时（`SandboxResult.timed_out=True`）
- **WHEN** loop 记录该工具结果
- **THEN** trace 的 tool_result SHALL 携带 status=`"error"`
- **AND** error_type SHALL 为 `"timeout"`

#### Scenario: approval 预拒绝打标

- **GIVEN** 工具调用要求审批但被拒绝（approval DENIED）
- **WHEN** loop 记录该工具结果
- **THEN** trace 的 tool_result SHALL 携带 status=`"error"`
- **AND** error_type SHALL 为 `"approval_denied"`

#### Scenario: 结构化优先于文本兜底

- **GIVEN** 一个打标工具返回 error_type=`"permission_denied"` 的结构化结果
- **WHEN** loop 判定该工具结果状态
- **THEN** 系统 SHALL 使用结构化 error_type 判定 status=`"error"`
- **AND** SHALL NOT 依赖文本前缀猜测

#### Scenario: 未打标工具仍走文本兜底

- **GIVEN** 一个未打标工具返回 `"[Error: timed out]"` 文本
- **WHEN** loop 判定该工具结果状态
- **THEN** 系统 SHALL 通过文本兜底分类为 `"network_timeout"`（文本兜底返回粗粒度 category.value）
- **AND** status SHALL 为 `"error"`

### Requirement: LLM 错误可观测化

可观测性系统 SHALL 在 LLM 调用失败时记录结构化 `llm_error` 事件（含 error_type），不改变 run 失败语义。

当失败是 provider 返回的 HTTP 错误（`httpx.HTTPStatusError`）且响应体可读时，`llm_error` 事件 SHALL 同时记录有界 `detail`（响应体文本，超出长度截断并标记）。`detail` SHALL 是附加字段：既有 `error_type`、`message` 与异常向上传播语义 SHALL 保持不变；非 HTTP 错误或无响应体时 SHALL NOT 新增 `detail`。

#### Scenario: LLM 网络错误记录

- **GIVEN** LLM 调用因连接错误失败
- **WHEN** loop 捕获该异常
- **THEN** trace SHALL 记录 error_type=`"network_timeout"` 的 llm_error 事件
- **AND** 异常 SHALL 继续向上传播（run 失败语义不变）

#### Scenario: LLM HTTP 400 记录响应体

- **GIVEN** LLM provider 返回 HTTP 400，响应体为 `{"type":"error","error":{"message":"..."}}`
- **WHEN** loop 捕获该 `httpx.HTTPStatusError`
- **THEN** trace 的 `llm_error` SHALL 记录 `detail` 为有界响应体文本
- **AND** `error_type` 与 `message` SHALL 保持既有口径
- **AND** 异常 SHALL 继续向上传播

### Requirement: Web run trace 持久化

每个 Web session run SHALL 创建一个 `TraceRecorder`（携带 `session_id`、本次 run 的 fresh `run_id` 与当前 mode），并在 run 到达终态后把 trace JSON 持久化到 `<workspace_root>/.asterwynd/traces/<run_id>.json`（`workspace_root` 为空时回退当前工作目录，与 `SessionStore` 的路径归属口径一致）。`run_id` SHALL 由服务端 `new_run_id()` 生成并传入 `AgentLoop.run`，使 trace 文件、`run_started` 事件与 trace 顶层身份一致。

- trace 文件 SHALL 保持既有 `schema_version: "1.1"` 与顶层 `session_id` / `run_id` 字段，新增的 step type 属开放性扩展（不升 schema 版本）。
- 一次正常 Web run 的 trace steps SHALL 具备可离线重建因果链的最小序列：`run_started` → `user_message` → 实际发生的 `llm_iteration` / `tool_call` / `tool_result` → `completion`；`run_started` 与 `user_message` SHALL 位于链头且各恰一条（`run_started` 先于 `user_message`，缺失时补录并重排 step 序号）；`completion` SHALL 是最后一步（`AgentLoop.run` 的 finally 配对修复等 trace step 若发生，SHALL 出现在 `completion` 之前，取消路径同样如此）。`user_message` step SHALL 记录有界 user 文本（与 `TraceRecorder` 既有 `bound_text` 口径一致）与 `image_count`。
- `completion` step SHALL 在终态记录 `status`：正常结束（含 `max_iterations` 的 `done` 事件）为 `completed`；run 抛异常（含用户消息/image 构造等 run 启动阶段异常）为 `error`，且 `content` 记录有界的错误摘要；run 被取消为 `cancelled`；取消路径 SHALL 先等待 `AgentLoop.run` 的 finally（含配对修复 trace step）完成再 finalize，保证 `completion` 最后。
- 正常路径 SHALL 在向客户端广播 `done` 事件之前完成 trace 落盘（实现上允许延迟 `done` 广播到 `AgentLoop.run` 返回且 finally 修复完成之后）；若 run 未产生 `done` 事件（例如自定义/fake agent 正常返回），SHALL NOT 伪造 `done` 事件，但仍 SHALL 以 `completion(status="completed")` finalize；live 事件序列保持既有语义。
- resume 首次 run：`AgentLoop` 既有「resume 不发 `run_started` 事件」语义 SHALL 保持不变；Web 层 SHALL 在落盘 trace 中补齐 `run_started` 与 `user_message`（按 step 存在性去重，避免早取消/预录导致重复 step），使恢复后的首次 run 同样具备完整因果链。
- trace 落盘 SHALL 使用**同目录**临时文件 + 显式 UTF-8 编码 + `os.replace` 原子替换；目标路径 SHALL 限制在 `<workspace>/.asterwynd/traces/` 内：`run_id` SHALL 仅允许安全字符集（字母/数字/下划线/连字符），且 SHALL 拒绝 Windows 保留设备名（`CON`/`PRN`/`AUX`/`NUL`/`COM1-9`/`LPT1-9`，大小写不敏感）；解析后的 `traces` 目录 SHALL 先通过相对 workspace root 的包含校验，目标文件 SHALL 通过相对 `traces` 目录的包含校验（防 Windows 盘符/冒号/`..`/symlink/junction 逃逸）。
- trace 落盘失败（路径非法、目录创建/临时文件/写入/序列化/替换失败）SHALL 只记录 warning 并隔离：SHALL NOT 改变 run 的 `done`/`error` 事件、`TurnOutcome`、session 快照持久化或后续 run 行为；目标文件 SHALL 通过原子替换避免半截文件，临时文件 SHALL best-effort 清理（清理自身失败也只记 warning）。
- `completion`/错误摘要内容 SHALL 在写入前有界化（与 `TraceRecorder` 的 `bound_text` 同口径）；`TraceRecorder.record_user_message` 在 `full_trace=False` 时 SHALL 对 user 文本做有界化。

#### Scenario: 普通 Web run 生成可离线回放 trace

- **GIVEN** Web session 在 workspace `W` 上发起一次普通 run，LLM 调用一次并执行一个工具后正常结束
- **WHEN** 客户端收到 `done` 事件
- **THEN** `<W>/.asterwynd/traces/<run_id>.json` SHALL 存在且为合法 UTF-8 JSON
- **AND** 顶层 `schema_version` SHALL 为 `"1.1"`，`session_id` 与 `run_id` SHALL 与本次 run 一致
- **AND** steps SHALL 依次包含 `run_started`、`user_message`、`llm_iteration`、`tool_call`、`tool_result`、`completion`（允许其间出现既有扩展 step type）
- **AND** `completion` SHALL 是 steps 最后一步且 `completion.data.status` 为 `"completed"`

#### Scenario: 错误 run 也有 completion=error

- **GIVEN** Web session 的一次 run 因 LLM provider 抛出 `RuntimeError` 失败
- **WHEN** 服务端广播 `error` 与 `done(stop_reason="error")` 事件
- **THEN** trace 中 SHALL 存在 `completion` step 且 `status` 为 `"error"`
- **AND** `completion.data.content` SHALL 为有界的错误摘要
- **AND** trace 文件 SHALL 在客户端收到终态事件时可读取

#### Scenario: resume 首次 run 补齐 trace 链头且事件语义不变

- **GIVEN** Web session 从持久化快照恢复，用户发送第一条消息触发首次 run
- **WHEN** 该 run 正常结束
- **THEN** WebSocket 事件序列 SHALL 保持既有语义（不新增重复 `run_started` 事件）
- **AND** trace steps 开头 SHALL 含 `run_started` 与 `user_message`（各恰一条，不重复）
- **AND** trace SHALL 以 `completion` 结尾

#### Scenario: trace 写失败不影响 run

- **GIVEN** trace 目标路径不可写（或落盘 helper 抛出 `OSError`）
- **WHEN** Web run 正常执行完成
- **THEN** 客户端 SHALL 照常收到 `done` 事件且 `last_turn` 正常更新
- **AND** SHALL NOT 因 trace 失败产生 `error` 事件或取消 run
- **AND** 后续 run SHALL 正常运行
- **AND** 目标 trace 文件 SHALL NOT 以半截内容出现，临时文件 SHALL best-effort 清理

#### Scenario: 早取消仍留下 cancelled 终态

- **GIVEN** 一个 Web run 的任务在 `AgentLoop.run` 尚未真正执行前被取消（或执行中被取消）
- **WHEN** 取消传播完成
- **THEN** trace 文件 SHALL 存在且以 `completion(status="cancelled")` 收尾
- **AND** 若取消发生在工具调用中，`AgentLoop.run` finally 的 `tool_pairing_repaired`（若产生）SHALL 出现在 `completion` 之前
- **AND** `CancelledError` SHALL 继续向上传播（不被吞掉）
- **AND** 空/非法路径或写失败时 SHALL 按失败隔离处理，不影响取消语义

#### Scenario: 坏图片/启动阶段异常也产出 error 终态

- **GIVEN** 一个排队或直接执行的 Web 消息携带非法图片（无效 upload_id 或坏 data URL），构造用户消息时抛 `ValueError`
- **WHEN** 该 run 进入错误路径
- **THEN** 客户端 SHALL 收到 `error` 与 `done(stop_reason="error")` 事件（drain 后续队列消息 SHALL 继续执行）
- **AND** trace SHALL 以 `completion(status="error")` 收尾且 `content` 为有界错误摘要
- **AND** trace 链头 SHALL 仍含 `run_started` 与 `user_message`

### Requirement: 审议事件、受限 trace 与 manifest 发布时序

系统 SHALL 在既有 workflow `events.jsonl` 追加 `deliberation.event.v1` 事件，至少覆盖 frozen、pass_validated/rejected、display_group_proposed/revoked、evidence_checked、conflict、decision、debate_skipped、report_ready/failed；受限 trace SHALL 仅落脱敏白名单字段；`delib.manifest` SHALL 最后原子发布并绑定 profile/spec/binding/input/schema/limits/participant↔node 映射、`aggregation_llm_calls` 与成本核算质量。

#### Scenario: 报告就绪事件独立于调度终态

- **GIVEN** workflow 调度完成并写出 workflow_terminal
- **WHEN** service 成功发布最终 manifest
- **THEN** events 日志 SHALL 追加独立的 `report_ready` 事件且 seq 晚于 workflow_terminal
- **AND** manifest 未发布时读取端 SHALL 将目录判为 incomplete
