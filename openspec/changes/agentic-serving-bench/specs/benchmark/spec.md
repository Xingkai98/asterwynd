# benchmark 规格 delta

## ADDED Requirements

### Requirement: serving replay workload `serving-workload/1`

系统 SHALL 支持声明式 serving replay workload，schema 标识为 `serving-workload/1`。workload SHALL 至少包含：`schema_version`、`name`、`seed`、`defaults`（`model` / `stream` / `temperature` / `max_tokens` / `max_in_flight` / `include_usage`）、`requests`（至少 1 条）。`slo`（`ttft_ms` / `tpot_ms` / `e2el_ms`，可选、毫秒）与已知扩展字段 `generated_from_trace` / `source_trace_schema` / `metadata` SHALL 被接受；其余未知字段 SHALL 被拒绝。每个 request SHALL 含唯一 `id`、非负 `arrival_ms`、非空 `messages`，MAY 含 `session_id` / `prefix_group` / `prefix_epoch` / `workflow_id` / `node_id` / `priority` / `deadline_ms` / `max_tokens` / `seed` / `length_truncated` / `metadata`。`arrival_ms` SHALL 是相对 run 起点的绝对 offset；loader SHALL 按 `(arrival_ms, id)` 稳定排序。

workload SHALL 是 chat-only 且流式：`messages[].role` SHALL 只能是 `system` / `user` / `assistant`，`content` SHALL 是字符串；`defaults.stream` SHALL 为 true（A 的非流式 replay deferred）。loader SHALL 显式拒绝 `role="tool"`、非字符串 content、`stream=false`，以及任何层级的 `tools` / `tool_calls` / `tool_choice` 字段，SHALL NOT 静默忽略或降级为纯文本。拒绝信息 SHALL 指出字段与原因。

loader SHALL 逐字段校验 metadata：`id` / `session_id` / `workflow_id` / `node_id` 必须为可打印 ASCII（无控制字符）、长度 ≤128；`prefix_group` 必须匹配 `^sha256:[0-9a-f]{64}$`；`prefix_epoch` 为 null 或非负 int；`priority` 为 null 或 32 位 int；`deadline_ms` 为 null 或非负 int；`arrival_ms` 为非负 int；`id` 全局唯一；null 表示未设置（不发送 header），显式 0 是有效值。违反 SHALL 显式拒绝并带字段名。driver SHALL 只通过 `RequestMetadata.to_headers()` 构造 header，SHALL NOT 直接拼接未校验字符串。

资源上限 SHALL 硬校验：请求数 ≤32（显式 `--allow-large-workload` 时 ≤64）、单请求 messages 总 UTF-8 字节 ≤8192、`max_tokens` ≤64、`max_in_flight` ≤16、workload 文件 ≤1MB；超限 SHALL fail，SHALL NOT 截断。

#### Scenario: 合法 chat-only workload 被接受

- **GIVEN** 一个只含 system/user/assistant 字符串消息、请求数 ≥1 且 ≤32 的 workload
- **WHEN** loader 解析
- **THEN** workload SHALL 被接受
- **AND** requests SHALL 按 `(arrival_ms, id)` 稳定排序

#### Scenario: 工具 workload 显式拒绝

- **GIVEN** 一个 request 含 `tools` 或 `tool_calls` 或 `role="tool"`
- **WHEN** loader 解析
- **THEN** loader SHALL 抛出带字段名的明确错误
- **AND** SHALL NOT 发送任何请求或静默降级

#### Scenario: 非流式 workload 显式拒绝

- **GIVEN** 一个 `defaults.stream=false` 的 workload
- **WHEN** loader 解析
- **THEN** loader SHALL 拒绝
- **AND** 错误 SHALL 说明非流式 replay 当前不支持

#### Scenario: 非法 metadata 显式拒绝

- **GIVEN** workload 的 `session_id` 含换行符、`prefix_group="abc"` 或 `deadline_ms=-1`
- **WHEN** loader 解析
- **THEN** loader SHALL 拒绝并指出字段
- **AND** driver SHALL NOT 用这些值构造 HTTP header

#### Scenario: 空 workload 或超上限直接失败

- **GIVEN** 一个含 0 个请求、33 个请求或单 prompt 超过 8KB 的 workload
- **WHEN** loader 解析（未显式放宽）
- **THEN** loader SHALL fail
- **AND** SHALL NOT 截断后继续

### Requirement: Open-loop replay driver 与 arrival-based 测量

系统 SHALL 提供 replay driver，按 workload 的绝对 `arrival_ms` 对 OpenAI 兼容端点 open-loop 调度请求；请求完成 SHALL NOT 阻塞后续到达。driver SHALL 记录每个请求的 `scheduled_at_ms`、`sent_at_ms`、`queue_delay_ms = sent_at_ms − scheduled_at_ms`、`ttft_from_send_ms`（service latency）与 `ttft_from_scheduled_ms = queue_delay_ms + ttft_from_send_ms`（arrival-based）。`max_in_flight` SHALL 只作为安全阀；达到上限的等待 SHALL 被记录为 `queue_delay_ms`，SHALL NOT 反向延迟后续请求的 scheduled 时刻。

driver SHALL 支持 `--endpoint URL`（请求与健康目标）与可选的 `--endpoint-command CMD`（每 repeat 生命周期）。命令含 `{port}` 占位符时，driver SHALL 分配/替换空闲端口、以 `http://127.0.0.1:<port>` 作为端点、启动新进程组、轮询 `/health` 或 `/ready`、结束后终止进程组并等待端口释放；含 `{port}` 时 SHALL NOT 同时接受 `--endpoint`（URL 来源二选一）；命令不含 `{port}` 时必须同时提供 `--endpoint`。`--endpoint` + `repeats>1` + 无 `--endpoint-command` + 无 `--allow-nonfresh` SHALL 在 repeat 1 启动前被拒绝。

freshness 检查 SHALL 区分：`/stats` 200 且 `requests_started==0` → fresh；200 且 `requests_started>0` → 无 `--allow-nonfresh` 则拒绝，否则标 warm；401/403/5xx → fail；404/无 `/stats` → 无显式 `--allow-unverified-freshness` 则 fail，否则标 unverified。`--allow-nonfresh` 的 run SHALL 标 `protocol_status="exploratory_warm_cache"`，SHALL NOT 产出正式 median/SLO/goodput 结论。

请求 SHALL 默认发送 `stream_options: {"include_usage": true}`（workload `include_usage=false` 可覆盖），SHALL 在 `[DONE]` 前解析 usage-only chunk。客户端测量 SHALL 与 `serving-trace/1` 的语义口径一致：首个语义输出 delta（content/reasoning/tool_calls 任一非空）计 TTFT；role-only、空 delta、finish、usage-only chunk 不计；ITL 取后续语义 delta 间隔；`[DONE]` 结束。HTTP 200 的 SSE 顶层 `error` 帧 SHALL 记 `status="error"`、`error_type`/`http_status`，SHALL NOT 进入 ok 分母或伪造 TTFT。请求超时 SHALL 记 `status="timeout"` 并继续其余请求；默认重试次数 SHALL 为 0。

每请求 raw 记录 SHALL 至少含上述三个时刻、`ttft_from_send_ms`、`ttft_from_scheduled_ms`、原始 `itl_ms[]`（有界，最多 4096 个，超出置 `itl_truncated=true`）、ITL 摘要、`tpot_ms`、`total_ms`、`e2e_from_scheduled_ms`、`chunk_count`、`semantic_delta_count`、usage tokens、`status`、`http_status`、`error`。

#### Scenario: 请求完成不阻塞后续到达

- **GIVEN** workload 两个请求在 0ms 与 10ms 到达，第一个请求耗时 2s
- **WHEN** driver 运行
- **THEN** 第二个请求 SHALL 在约 10ms 发出
- **AND** SHALL NOT 等第一个请求完成

#### Scenario: 排队延迟进入 arrival-based TTFT

- **GIVEN** `max_in_flight=1` 且第二个请求在第一个完成前到达
- **WHEN** driver 计算第二个请求
- **THEN** `queue_delay_ms` SHALL 大于 0
- **AND** `ttft_from_scheduled_ms` SHALL 等于 `queue_delay_ms + ttft_from_send_ms`
- **AND** `scheduled_at_ms` SHALL 保持原定时刻

#### Scenario: 外部端点多 repeat 启动前拒绝

- **GIVEN** `--endpoint URL --repeats 3`，无 `--endpoint-command`、无 `--allow-nonfresh`
- **WHEN** CLI 启动
- **THEN** SHALL 在 repeat 1 前 fail
- **AND** SHALL NOT 跑完 repeat 1 后才报错

#### Scenario: 非 fresh 端点按显式协议处理

- **GIVEN** 一个可读 `/stats` 且 `requests_started>0` 的端点
- **WHEN** driver 开始一个 repeat
- **THEN** 无 `--allow-nonfresh` 时 SHALL 拒绝
- **AND** 有 `--allow-nonfresh` 时 SHALL 标 warm + `exploratory_warm_cache`
- **AND** SHALL NOT 产出正式 median/SLO/goodput

#### Scenario: stats 鉴权失败不降级

- **GIVEN** `/stats` 返回 401 或 5xx
- **WHEN** driver 做 freshness 检查
- **THEN** SHALL fail 并给明确错误
- **AND** SHALL NOT 标 unverified 继续跑

#### Scenario: SSE error 帧记为 error

- **GIVEN** HTTP 200 流中含 `data: {"error": ...}` 后接 `[DONE]`
- **WHEN** driver 收集结果
- **THEN** 该请求 SHALL 记 `status="error"`
- **AND** SHALL NOT 计入 ok 分母或伪造 TTFT

### Requirement: serving 指标、SLO 与 goodput

系统 SHALL 为每次 replay run 聚合并报告：`n_scheduled` / `n_sent` / `n_ok` / `n_error` / `n_timeout`、arrival-based TTFT/E2E 与 send-based service TTFT 的 p50/p95/p99、ITL/TPOT 分位、SLO 达成率、goodput、throughput、output tokens/s、总 input/output tokens、每完成请求 token 成本、cache_read tokens（带来源）。分位数 SHALL 只在可用样本上计算，并 SHALL 披露剔除规则。

**SLO 使用 arrival-based 指标**：`ttft_from_scheduled_ms`、`tpot_ms`、`e2e_from_scheduled_ms`；send-based `ttft_from_send_ms` SHALL 单独报告为 service latency，SHALL NOT 用于 SLO 阈值。SLO 分母 SHALL 为 `n_scheduled`（所有已到达请求），包含 error/timeout；单请求 SHALL 在全部已配置阈值满足且未被计为 error/timeout 时才算 good。

`itl` 的 run 级分位数 SHALL 对所有 ok 请求的原始 `itl_ms[]` pooled 计算，SHALL NOT 对 per-request 分位数二次聚合。`goodput` SHALL 为「满足全部 SLO 的完成请求数 / 测量窗口秒数」，窗口 SHALL 为首个 scheduled 到达时刻 → 最后一个请求完成时刻，SHALL NOT 包含端点启动/健康检查。

未配置任何非空 SLO 阈值时，`slo_attainment` 与 `goodput_req_s` SHALL 为 null，报告 SHALL 给 `throughput_req_s = n_ok / 窗口` 并披露「未配置 SLO」，SHALL NOT 显示 100% attainment。任何已配置阈值若对应测量不可用（TTFT null、TPOT null、请求 error/timeout），该请求 SHALL 视为不满足，SHALL NOT 跳过比较。

报告 SHALL 为 JSON + Markdown，并 SHALL 披露：n、全部 raw run、n<100 时「p99 仅参考」、CPU-only、模型/seed/temperature、workload 文件 sha256、endpoint 类型与 freshness/cache/protocol 状态、是否 priming、是否启用 metadata header、usage 可用性、trace 可用率。自托管模型 SHALL NOT 输出 USD 成本。

#### Scenario: serial 臂不会产生假 SLO

- **GIVEN** serial 臂（`max_in_flight=1`）的请求有 2s queue delay，service TTFT 为 50ms，SLO 为 ttft≤500ms
- **WHEN** 计算 arrival-based SLO
- **THEN** 该请求 SHALL 因 `ttft_from_scheduled_ms≈2050ms` 而不满足
- **AND** serial 臂 SHALL NOT 显示 100% TTFT SLO

#### Scenario: pooled ITL 而非二次分位

- **GIVEN** 请求 A 的 ITL 样本很多且普遍 10ms，请求 B 只有 1 个 200ms 间隔
- **WHEN** 计算 run 级 ITL p99
- **THEN** 结果 SHALL 等于所有原始间隔 pooled 后的 p99
- **AND** SHALL NOT 等于 per-request p99 的再分位

#### Scenario: 未配置 SLO 时 null

- **GIVEN** workload 没有 `slo` 或三键均为 null
- **WHEN** 渲染报告
- **THEN** `slo_attainment` 与 `goodput_req_s` SHALL 为 null
- **AND** 报告 SHALL 给 `throughput_req_s` 并披露「未配置 SLO」

#### Scenario: 测量不可用视为不满足

- **GIVEN** workload 要求 `ttft_ms=500`，某请求 `ttft_from_scheduled_ms=null`
- **WHEN** 计算 SLO
- **THEN** 该请求 SHALL 不被计为 good
- **AND** SHALL NOT 因 null 比较被跳过

#### Scenario: error/timeout 进入分母

- **GIVEN** 10 个已到达请求中 2 个 error/timeout
- **WHEN** 计算 SLO 达成率
- **THEN** 分母 SHALL 为 10
- **AND** 2 个 error/timeout SHALL 计为不满足

#### Scenario: 小样本 p99 被标注

- **GIVEN** 一次 run 的 ok 请求数小于 100
- **WHEN** 渲染报告
- **THEN** 报告 SHALL 标注「p99 仅参考」
- **AND** SHALL 同时给出 n 与全部 raw run

#### Scenario: 自托管不报 USD

- **GIVEN** 端点模型不在价格表
- **WHEN** 渲染报告
- **THEN** 报告 SHALL 只给 token 与 tokens/s
- **AND** SHALL NOT 输出伪造的 USD 成本

### Requirement: fresh endpoint 重复与 serial baseline

正式 benchmark SHALL 默认重复 3 次，每个 repeat SHALL 使用由 `--endpoint-command` 启动的新端点，或通过 freshness 校验的 fresh 外部端点，并保持同 workload、同模型 seed、温度 0。三份 raw run SHALL 全部保留；报告 SHALL 同时列出三次全部指标，并按 `ttft_from_scheduled_p50_ms` 升序取第 2 个作为 median run（为 null 时 fallback 到 `e2e_from_scheduled_p50_ms`，再 tie-break run id）。任一 repeat 失败或 freshness 不通过 SHALL 使整个 run 失败，SHALL NOT 用较少次数凑中位。`exploratory_warm_cache` 协议 SHALL NOT 选择 median。

baseline SHALL 在同一命令内对比同 workload、同 endpoint 类型、同模型 seed 的 `serial`（`max_in_flight=1`）与 `scheduled`（workload 并发）两臂；每臂 SHALL 各自使用 3 个 fresh repeat。报告 SHALL 用 arrival-based 指标做 SLO 对比，并同时给两臂的 service TTFT；SHALL 声明这是 CPU-only 的同机机制对照，SHALL NOT 声称 GPU/kernel/量化收益或跨 provider 结论。

系统 SHALL 用 fake endpoint 的注入延迟做测量正确性校验：注入首 delta ≥100ms、后续间隔 ≥50ms，测得的 `ttft_from_send_ms`/ITL SHALL 在约定容差内（±25ms 或 ±10%，取宽者），否则 SHALL fail。

#### Scenario: 每次 repeat 使用新端点

- **GIVEN** `--repeats 3 --endpoint-command "... --port {port}"`
- **WHEN** driver 跑正式 benchmark
- **THEN** 每个 repeat SHALL 启动并终止一个新进程组
- **AND** 端口 SHALL 在 repeat 间释放
- **AND** SHALL NOT 在同一个 warm 进程上连跑三次

#### Scenario: 中位选择确定且可 fallback

- **GIVEN** 三次 run 的 `ttft_from_scheduled_p50_ms` 分别为 120 / 150 / 200
- **WHEN** 选择 median run
- **THEN** SHALL 选择 150 对应的 run
- **AND** 若该字段为 null，SHALL fallback 到 `e2e_from_scheduled_p50_ms` 再按 run id

#### Scenario: baseline 两臂同条件

- **GIVEN** `--baseline serial` 且 workload 的 `max_in_flight=8`
- **WHEN** 跑 benchmark
- **THEN** scheduled 臂 SHALL 使用 `max_in_flight=8`
- **AND** serial 臂 SHALL 使用 `max_in_flight=1`
- **AND** 两臂 SHALL 使用同 workload、同 endpoint 类型、同模型 seed
- **AND** SLO 对比 SHALL 使用 arrival-based TTFT

#### Scenario: 注入延迟校验失败即 fail

- **GIVEN** fake endpoint 注入 TTFT=100ms，driver 测得 500ms
- **WHEN** 运行测量正确性校验
- **THEN** 校验 SHALL fail
- **AND** SHALL NOT 输出正式 benchmark 结论

### Requirement: trace 到 workload 的形状导出（分片）

系统 SHALL 支持从 `serving-trace/1` 导出 `serving-workload/1` 的**形状** workload，并按 loader 的请求数上限**分片**，使真实 trace（如 ~200 次 LLM 调用）可被完整 roundtrip，而 SHALL NOT 提高 loader 的 ≤32/≤64 请求上限。

导出 SHALL 按 `started_at_ms` 升序把记录切成连续分片，默认每片 ≤32 条（`--allow-large-workload` 时 ≤64 条），文件名 SHALL 为 `<name>.part-001.json` 等；每个分片 SHALL 是合法 `serving-workload/1`。每片的 `arrival_ms` SHALL 重基到该片首个请求（从 0 开始），`metadata.part_start_offset_ms` SHALL 记录片首相对整条 trace 首请求的偏移；`metadata` SHALL 另含 `part_index` / `part_count` / `original_request_count`。系统 SHALL 另写 `<name>.manifest.json`（不是 workload，loader 不加载），列出分片、各片请求数与总数。

每个 request 的 `session_id` / `workflow_id` / `node_id` / `prefix_group` / `prefix_epoch` / `priority` SHALL 原样复制；trace 中为 null 的 `prefix_epoch` / `priority` SHALL 保持 null，SHALL NOT 归一成 0。prompt/output 长度 SHALL 映射为确定性 filler messages 与 `max_tokens`，默认 clamp 到 prompt ≤1024 UTF-8 bytes、`max_tokens` ≤64；被 clamp 的 request SHALL 标 `length_truncated=true`，原始长度 SHALL 写入 `metadata.original_prompt_tokens` / `metadata.original_output_tokens`。显式 `--allow-large-workload` 时才可放宽到 loader 上限。

导出 SHALL NOT 生成 tools/tool_calls，SHALL NOT 捕获或回放 prompt/回复正文；工具计数 SHALL 只作为旁注元数据。每个分片 SHALL 含 `generated_from_trace=true` 与 `source_trace_schema="serving-trace/1"`，且 SHALL 能被本 change 的 loader 接受（roundtrip）；文档 SHALL 声明这是 shape replay 而非 exact replay、跨片报告聚合不在 driver 内自动完成，并说明 NanoServe `--tiny` 的 byte tokenizer 与 `max-model-len` 约束。

#### Scenario: 形状导出含已知扩展字段且可被 loader 接受

- **GIVEN** 一份 `serving-trace/1` JSONL
- **WHEN** 导出 workload 并重新 load
- **THEN** 输出 SHALL 含 `generated_from_trace` / `source_trace_schema` / `metadata`
- **AND** loader SHALL 接受该输出
- **AND** SHALL NOT 因这些字段被判为 unknown

#### Scenario: ~200 条 trace 分片 roundtrip

- **GIVEN** 一份含 ~200 条请求记录的 `serving-trace/1`
- **WHEN** 使用 `--from-trace` 导出
- **THEN** 系统 SHALL 生成多个分片，每片请求数 ≤32（或 ≤64 with `--allow-large-workload`）
- **AND** 每个分片 SHALL 被 loader 接受
- **AND** 所有分片请求数之和 SHALL 等于 200
- **AND** manifest SHALL 列出全部分片与总数

#### Scenario: 分片 arrival 重基且保留偏移

- **GIVEN** 第二片首个请求在原 trace 中的 `started_at_ms` 偏移为 5000ms
- **WHEN** 导出第二片
- **THEN** 该片首个请求的 `arrival_ms` SHALL 为 0
- **AND** `metadata.part_start_offset_ms` SHALL 为 5000
- **AND** 片内后续请求 SHALL 保持相对片首的偏移

#### Scenario: 长度超限被显式 clamp

- **GIVEN** trace 的 `prompt_tokens=1000`、`output_tokens=300`
- **WHEN** 导出 workload
- **THEN** filler prompt SHALL 被 clamp 到 ≤1024 bytes、`max_tokens` ≤64
- **AND** request SHALL 标 `length_truncated=true`
- **AND** 原始长度 SHALL 记录在 metadata

#### Scenario: 形状导出不含正文与工具

- **GIVEN** trace 记录中 `tool_call_count>0`
- **WHEN** 导出 workload
- **THEN** 输出 SHALL NOT 含原始 prompt/回复正文
- **AND** SHALL NOT 含 tools/tool_calls
- **AND** 工具计数 SHALL 只出现在旁注元数据中
