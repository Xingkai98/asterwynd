## ADDED Requirements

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
