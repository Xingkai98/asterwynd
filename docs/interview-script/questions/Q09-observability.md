# Q09: 可观测性——trace、metrics、成本归属、异常分类

## 讲稿

可观测性解决"怎么知道 agent 在干什么、花多少钱、为什么失败"。Asterwynd 的可观测性分四块：**trace、成本归属、异常分类、Session 看板**（#78）。

**trace**。`TraceRecorder` 记录每步：run started / user_message / iteration（assistant 预览 + tool calls + token + model + finish_reason）/ tool call / tool result（耗时 + 状态 + error_type）/ sandbox 事件 / approval 事件 / completion。trace 是**过程记录**，带 session_id + run_id，可重放完整时序。

**Web run trace 落盘（Super-agent S0）**。Web 普通会话每次 run 生成 fresh `run_id` 并构造 `TraceRecorder`，终态后原子写入 `<workspace>/.asterwynd/traces/<run_id>.json`；正常链最小为 `run_started` → `user_message` → `llm_iteration` / `tool_call` / `tool_result` → `completion`，错误/取消分别记 `completion(status="error"/"cancelled")`。正常路径把 `done` 广播延迟到 `AgentLoop.run` 返回且 finally 配对修复完成之后，先写文件再广播 `done`——保证客户端收到 `done` 时磁盘 trace 已有、且 `completion` 是最后一步；写盘失败只 warning，不改变 run 结果与 live 事件（参考 OTel exporter 失败不打断 agent 的取舍）。前端把 `queue_full` 与运行中拒绝的 `run_in_progress` 都按非终态错误展示，避免打断仍在流式输出的 slash/当前 run。resume 首轮沿用 AgentLoop 既有"不发 `run_started` 事件"语义，由 Web 层在 trace 里补齐链头。

**成本归属**。`CostLedger` 在每轮 LLM 调用后记录 token，按 **session × phase × tool** 三维记账，`compute_cost` 按模型单价算成本，flush 落 JSONL。每个 session 能出"哪个 phase、哪个工具花了多少"的账单。

**异常分类**。`ErrorClassifier` 把错误映射到 `ErrorCategory`（permission_denied / network_timeout / parameter_error / model_error / unknown）。两条路径：**产生点打标**（#89，工具层直接给结构化 error_type）+ **文本兜底分类**（对没打标的错误，按文本模式分类）。trace 里每条 tool result 带 error_type，可聚类告警。

**Session 看板**。Debug 视图展示 session 的 timeline，一眼看到哪些 tool call 耗时最长、哪里失败了。Web 层通过 DebugHook 捕获每轮 LLM 输入输出、工具调用、错误/完成事件，`memory_compaction` 事件带 before/after tokens + 压缩层级。

面试重点：被问"怎么保证改进不导致衰退"时，答案是可观测性 + CI 回归门禁——benchmark 对比基线，P95 延迟/成功率劣化超阈值自动判失败（#78 第二批；**阶段 C 之后该 job 不再拦合并**，只产出结论）。

## 代码走读

### 入口与调用链

```
AgentLoop._run (loop.py) → trace_recorder.record_iteration/record_tool_call/record_tool_result
  → TraceRecorder (agent/trace_recorder.py)
  cost_ledger.record (loop.py:636) → CostLedger (agent/cost_tracker.py)
  错误 → ErrorClassifier.classify (agent/observability.py) → error_type 进 trace
  Web DebugHook (web/debug_hook.py) → 前端 timeline
```

### 关键文件逐段

**`agent/trace_recorder.py` `class TraceRecorder`**
- `record`：通用 step 记录。
- `record_run_started`：run 开始，带 session_id/run_id。
- `record_user_message`：记录本次 run 的用户输入（非 `full_trace` 时按 `bound_text` 有界化，带 `image_count`）。
- `record_iteration`：每轮 assistant 预览 + tool calls + token + model + finish_reason。
- `record_tool_call`（100 行）/`record_tool_result`（103 行）：工具调用与结果，`error_type` 参数（121 行）——#89 打标点。
- `record_sandbox_event`（145 行）/`record_approval_request`（155 行）：沙箱与审批事件。

**`agent/observability.py`**
- `ErrorCategory`（20 行）：错误类别枚举。
- `_ERROR_TYPE_TO_CATEGORY`（45 行）：结构化 error_type → 类别映射。
- `_TEXT_PATTERNS`（66 行）：文本模式 → 类别（兜底分类用）。
- `ErrorClassifier.classify`：先看 error_type，没有则按文本分类。

**`agent/cost_tracker.py` `class CostLedger`**
- `record`（54 行）：按 session/phase/tool 累计。
- `compute_cost`（18 行）：模型单价算成本。
- `bill`（81 行）：三维账单。
- `flush`（102 行）：JSONL 落盘，`_flushed_count` 游标幂等。

**`web/debug_hook.py` `DebugHook`**
- 捕获每轮 LLM 输入输出、工具调用、错误/完成事件。
- `memory_compaction` 事件：before/after messages·tokens + 压缩层级元数据。

**`web/session_trace.py` `WebRunTrace` / `run_trace_path`（Super-agent S0）**
- `run_trace_path(workspace_root, run_id)`：目标 `<workspace>/.asterwynd/traces/<run_id>.json`；`run_id` 仅允许 `[A-Za-z0-9_-]+` 且拒绝 Windows 保留设备名；`traces` 目录与目标都锚定 workspace root 做包含校验（防 symlink/junction 逃逸）。
- `WebRunTrace`：每 run 一个 `TraceRecorder`（session_id/run_id/mode）；resume 首轮在调用前补录 `run_started` + `user_message`；`finalize(status, content)` 幂等、保证链头顺序、先写 `record_completion`（内容有界）再原子落盘（同目录 `mkstemp` + UTF-8 + `os.replace`），任何异常只 warning 并吞掉。
- `web/session.py` `_run_session_locked`：`on_event("done")` 暂存不广播；`AgentLoop.run` 返回后（AgentLoop finally 的 `tool_pairing_repaired` 等 step 已写入 trace）先 `finalize("completed")` 再 `queue.put(done)`；异常/取消分别 finalize error/cancelled，且取消路径先 cancel/await `agent_task` 再兜底 finalize，保证 `completion` 最后一步。

**`agent/loop.py` 打点处**
- `record_iteration`（644 行）、`cost_ledger.record`（635 行）、`record_tool_call`/`record_tool_result`（717-723、878 行左右）。

### 设计理由

- **trace 与成本分离**：trace 是过程记录（每步耗时/成败/error_type），ledger 是财务记录（session/phase/tool 账单）。分离让两套消费（时序分析 vs 成本账单）互不污染（#78）。
- **error_type 双路径**：产生点打标（数据源接入，可靠）+ 文本兜底（兼容未打标旧路径）。打标优先，兜底补漏（#89）。
- **CI 回归门禁**：可观测性不只是看板，还接 CI——benchmark 对比基线自动判失败，把"怎么保证不衰退"从口头变成门禁（#78 第二批）。**阶段 C 之后它不再拦合并**：required 只有 witnessloop 的 `gate / check`，该 job 照跑但不拦。
- **Session 看板**：Debug 视图可重放 session 时序，面试能现场展示"这条 tool call 为什么慢、哪里失败"。
- **Web run trace 落盘**：把"进程结束 trace 就消失"补成可离线回放的文件证据；`done` 延迟到 trace finalize 后广播解决"AgentLoop finally 修复 step 落在 completion 之后"的时序问题，失败隔离保证可观测性不反噬主流程；路径锚定与原子写是本地持久化的安全/完整性底线。
