# Grill Adversarial Review: agentic-serving-bench

## Reviewer

- run id: `adversarial-agentic-serving-bench-2026-12-03`
- 时间: 2026-12-03T02:17+08:00
- 角色: 独立零记忆对抗审阅者（未参与本 design 写作；只审设计，不写实现）
- 审阅对象: `/root/agentic-serving-plan.md` §1.5/§2、本 change 的 `proposal.md` / `design.md` / `tasks.md` / `specs/**` / `reviews/grill-design.md`
- 代码基线: `asterwynd` worktree `/root/code/worktrees/agentic-serving-bench` @ `1505a0e4`（代码与 `ac3d4648` 相同，仅 planning 文档提交）；`nanoserve-repo` @ `9972d33`
- 已核对且无异议: grill 证据完整（7 条 Confirmed Decisions + Q1–Q7 用户预授权）；`OpenSpec validate --all --strict` 当前 29/29 通过；RIR `full` 有 5 个研究问题、8 条 findings 且逐条落到 design impact；trace 双层插桩不新增/不修改 `LLMStreamEvent` 的方向与基线代码可行；chat-only workload 拒绝工具流量与 NanoServe 当前能力一致；独立 JSONL、默认关闭、异常吞掉、取消 finalize 的方向成立。
- 首轮总体判断（历史）: 方向可行，但“共享元数据契约”本身存在 1 个 blocker、3 个 major 和 9 个 medium。它们会直接让 B/C/D 拿到错误 key、让 serial baseline 的 SLO 证据失真，或让 headline 验收命令跑不通，不能作为锁定契约进入实现。**最终状态以 `## Verification`/`## Verdict` 为准：`6a802c52` 后全部 medium+ 已闭合，Verdict PASS。**

## Findings

> 以下为首轮发现与修复要求（历史记录）；逐项最终闭合状态见 `## Verification`。

### F1 [blocker] `prefix_group` 的定义与可用的 `CachePlan` 语义不一致，B/C/D 会拿到错误的前缀组 key

**证据**

- `design.md:173-179` 规定 hash 输入为 `model + cacheable system blocks + stable tools`，并规定 `stable_system_blocks` 数量以 `CachePlan.stable_system_block_count` 为准、`tool selector 关闭时（stable_tool_count == 0）取全部 tools`。
- `agent/loop.py:1409-1414`：selector 开启时 `_compute_cache_plan` 固定返回 `stable_system_block_count=0`（因为 Anthropic 断点放在 tool 上），而不是“stable system block 数量”。
- `agent/anthropic_llm.py:342-353` 证明这两个字段是 Anthropic 的**断点索引/位置**，不是 hash 输入清单；`stable_tool_count==0` 同时可能是“selector 关闭”和“selector 开启但没有任何 stable tool”（例如首个 tool 不是 stable，或本次 `tools=None`，见 `agent/loop.py:1417-1425`）。
- `agent/loop.py:1394-1404`：leading plain-string system message 会被计入 `block_index`，但 `design.md:176` 的“只取 `TextBlock.cache=True` 文本”会把它排除；实际被 Anthropic 断点覆盖的前缀与 hash 输入不一致。
- `agent/loop.py:1360-1377`：`_compute_cache_plan` 只在 `supports_cache_control` 为真时被调用；`OpenAILLM` 没有该能力（只有 `agent/anthropic_llm.py:128` 声明），而 A 的目标端点正是 OpenAI 兼容/NanoServe。
- `specs/agentic-serving/spec.md:76`、`tasks.md:27` 要求“稳定前缀变化 → hash 变化”“selector 开启时只取前 N 个稳定 tools”。

**具体失败场景**

1. 配置 `tools.selection.enabled=true`（`agent/config.py:163`、`agent/tools/factory.py:134-143`），两个请求的 cacheable system block 文本不同、tools 相同：`_compute_cache_plan` 返回 `(0, N)`，按 design 的 hash 输入 system blocks 为空 → 两个请求得到**相同** `prefix_group`。B 的 cache 分组和 D 的 affinity 会把不同前缀合并；`specs/agentic-serving/spec.md:92-96` 的场景直接失败。
2. selector 开启但本次没有 stable tool：plan 为 `(0, 0)`，与 “selector 关闭、无 cacheable block” 不可区分；design 的 `stable_tool_count==0 → 取全部 tools` 会把变化的 tail tools 纳入 hash，同时仍排除 system blocks。
3. 在 OpenAI/NanoServe 路径上，如果实现者按 design 字面“使用 CachePlan”，该路径根本不会产生 CachePlan；`prefix_group` 会为空，B/C/D 的主链路没有 key。
4. 存在 pre-existing 字符串 system message 时，hash 可能省略实际处于缓存断点之前的文本；“相同前缀 → 相同 hash”仍成立，但“不同前缀 → 不同 hash”不成立。

**修复要求**

- 新增一个 provider-independent 的显式描述对象（例如 `StablePrefixPlan`），字段为 `model`、按顺序的**全部**稳定 system block 文本（含 leading system message 的确定性渲染）、稳定 tools 的规范化定义、`selector_enabled` 布尔；不要从 `CachePlan` 的断点索引反推。
- `_call_llm` 在调用任何 provider 前计算该对象（不依赖 `supports_cache_control`），`RequestMetadata.prefix_group` 与 trace 的 `stable_prefix_hash` 都由它产生。
- 在 spec 中钉死 canonical JSON 形态（字段名、list 顺序、system block 字符串拼接、tool dict 规范化、`sort_keys`/separators/UTF-8）。
- 测试必须覆盖：selector ON 且 system block 变化；selector ON 且稳定 tool 数为 0；leading 字符串 system message；OpenAILLM 路径真实产生 `x-asterwynd-prefix-group`；`stable_prefix_hash == prefix_group`（若两者保留）。

### F2 [major] SLO/TTFT 用 send-based 计时，`max_in_flight` 安全阀和 serial 臂可以制造“假 SLO”

**证据**

- `design.md:242-252`：请求起点在 `client.send` 前，`ttft_ms` 从 send 起算；`dispatch_lag_ms = sent_at − scheduled_at` 只记录。
- `design.md:258-276`：SLO 达成率与分位数都使用这个 `ttft_ms`；`design.md:280-294` 的 serial 臂固定 `max_in_flight=1`。
- `specs/benchmark/spec.md:34-38,68-72` 同样以客户端 send 后测量定义 TTFT/SLO。

**具体失败场景**

workload 10 个请求在 0..90ms 到达，每个服务耗时 1s。serial 臂在 0ms 发出第 1 个，第 2 个直到 1s 才发出，第 3 个 2s……每个请求的 `ttft_ms` 仍约 50ms，于是 TTFT SLO 达成率 100%；但请求实际被延迟了最多 9s。scheduled 臂则按到达发送并真实承受排队。两臂的 `ttft`/SLO 不是同一口径，serial baseline 的 SLO 结论会系统性偏乐观；任何触发安全阀的 scheduled run 也会隐藏排队延迟。

**修复要求**

- 定义 arrival-based 延迟 `ttft_from_scheduled_ms = dispatch_lag_ms + ttft_ms`，SLO 与 headline 分位数用它；send-based 数值单独报告为“service latency”，不得与 SLO 阈值混用。
- 若坚持 send-based SLO，则必须声明 serial 臂是闭环/限流对照、不可做 SLO 对照，并删除“serial vs scheduled SLO 对比”的验收表述。
- 增加测试：serial 臂产生大 `dispatch_lag` 时必须体现为 arrival-based SLO 失败。

### F3 [major] fresh-endpoint 协议与“外部端点 + repeats=3”的 headline 验收命令互斥

**证据**

- `design.md:244-247`：`--endpoint URL` 每个 repeat 前 GET `/stats`，`requests_started != 0` 即拒绝该 repeat。
- `design.md:280-287`：每个 repeat 必须新 endpoint；任一 repeat 失败即整个 run 失败。
- `proposal.md:120` 的验收命令是 `asterwynd benchmark-serving --workload <file> --endpoint <url> --repeats 3 --baseline serial`，并明确可用“已启动的 NanoServe --tiny”。
- NanoServe `/stats` 始终存在（`nanoserve/server.py:464-466`），`requests_started` 是进程 lifetime 计数（`nanoserve/metrics.py:163-168,218`）。

**具体失败场景**

对已启动的 NanoServe `--tiny` 运行验收命令：repeat 1 通过；repeat 2 的 `/stats` 显示 `requests_started>0`，被 driver 拒绝；按 D10 整个 run 失败。因此该 headline 命令对真实 NanoServe 不可复现，只有无 `/stats` 的 fake（freshness=unverified）或 `--endpoint-command` 才能通过。另有一个 freshness 旁路：若端点开启了 API key 而 driver 未拿到可用 key，`/stats` 返回 401，会被当成“不可用”继续并标记 unverified；真实的 warm NanoServe 可以借此绕过 freshness 校验。

**修复要求**

- `--endpoint` + `repeats>1` 要么直接 CLI 拒绝，要么要求显式 `--allow-nonfresh`，并把 cache_state 标为 `warm/unverified`、禁止用它产生 median/正式结论。
- 验收命令改为 `--endpoint-command`（每 repeat 新进程）或在文档明确外部端点每 repeat 由人重启，driver 不能保证。
- 区分“端点不支持 /stats（fake）”与“/stats 鉴权失败/5xx”；后者不得降级为 unverified 继续跑。
- 增加 CLI/集成测试：external endpoint + repeats=3 必须在启动前 fail，而不是跑完 repeat 1 后失败。

### F4 [major] `RequestMetadata` 的“生产者语义”缺失：B/C/D 字段没有注入 seam，subagent 的 session_id 也不是稳定 session

**证据**

- `design.md:152-169`：A 只交付 `RequestMetadata` 客户端接口与 `to_headers()`；metadata 必须 per-request ContextVar、在 `_call_llm` finally reset。
- `design.md:181`：`prefix_epoch` 的 compaction 递增由 B 在 context builder 实现；`/root/agentic-serving-plan.md:93-95` 规定 C 从 workflow DAG 计算 `priority`/`deadline`。
- 但 design 没有定义 B/C 如何把 epoch/priority/deadline 注入 A 在 `_call_llm` 构造的 `RequestMetadata`；也不存在对应的 run-scoped/per-request ContextVar 或 provider 接口。
- `agent/subagent/manager.py:1214`（子 loop `session_id=session.subagent_id`）与 `agent/subagent/manager.py:1331-1334`（注释明确 `subagent_id` 是 process-local、不跨 resume 存活）；`agent/subagent/context.py:41-45` 只有 workflow/node/run 的 ContextVar，没有 root session id。
- `agent/subagent/manager.py:887-900,972-974` 用 `copy_context()` / `create_task(context=...)` 传播 run 上下文。

**具体失败场景**

1. B 要实现 compaction epoch、C 要实现 DAG priority/deadline，但 A 的 `_call_llm` 只会用默认值构造 metadata。B/C 必须在各自 stacked 分支里改 A 的 loop；如果它们改为把 per-request 值挂到 LLM 对象或共享 sink 上，就违反“并发 subagent 不串味”的硬约束。
2. 交互式 root session 下，子 agent 的请求会把 process-local `subagent_id` 作为 `x-asterwynd-session-id` 发出（或因为 F1 的 hash 路径而省略）；B 的 session-aware pin 会把它当成稳定 session，进程重启/恢复后无法命中；同一 workflow 的并行子 agent 也各自是不同 session，跨子 agent 共享只能靠 prefix_group。

**修复要求**

- 定义 per-request `MetadataOverrides` ContextVar（`prefix_epoch`、`priority`、`deadline_ms` 可选，未设置取默认）或等价 provider hook；由 `_call_llm` 读取、finally reset；B/C 只写这个 ContextVar，不改 A 的 header 语义。
- 明确 `session_id` 的生产者：建议 root run 在 ContextVar 中放 stable session id，子 loop 继承 root session id；若要保留 subagent 身份，新增独立 header/metadata 字段而不是复用 session-id。
- 增加并发测试：两个 subagent 各自写入不同的 priority/deadline/epoch/session，provider 捕获的 headers 不串味；A 的 trace 记录与 header 同值。

### F5 [medium] trace→shape 导出产物会被同一 change 的 loader/端点拒绝

**证据**

- `design.md:232-238`：导出输出显式标 `generated_from_trace: true`、`source_trace_schema: "serving-trace/1"`，工具计数写入 workload 的 `metadata` 旁注；长度按 `4 chars ≈ 1 token` 映射为 filler 与 `max_tokens`。
- `tasks.md:34`：loader 的负向测试要求“未知字段拒绝”；`design.md:228` 资源上限为单请求 messages ≤8192 UTF-8 bytes、`max_tokens ≤64`。
- `specs/benchmark/spec.md:141-143` 要求导出这些标记；但 workload schema（`specs/benchmark/spec.md:7-9`）没有 `generated_from_trace` / `source_trace_schema` / `metadata` 字段。
- NanoServe byte tokenizer 1 byte = 1 token（`nanoserve/tokenizer.py:24-30`），且 `prompt_ids + max_tokens > max_model_len` 直接 400（`nanoserve/server.py:327-334`）；默认 `--max-model-len 2048`。

**具体失败场景**

从一份 `prompt_tokens=1000`、`output_tokens=300` 的真实 trace 导出 workload：输出含三个 schema 外顶层字段，loader 按“未知字段拒绝”直接 fail；即使放行，`4 chars≈1 token` 的 4000 字符 filler 在 byte tokenizer 下约 4000 tokens，超过 NanoServe 默认 2048 context；`max_tokens=300` 也超过 loader 的 64 上限。trace→shape 这条 D14 的 must-ship 路径无法端到端跑通。

**修复要求**

- 把 `generated_from_trace` / `source_trace_schema` / `metadata` 正式纳入 workload schema 与 loader 白名单，unknown-field 测试相应覆盖“已知扩展字段接受、真未知字段拒绝”。
- 导出时按 loader 上限 clamp，并写 `length_truncated:true` 与原始长度；或为导出的 workload 显式放宽 `--allow-large-workload`，但不得静默。
- 文档明确 NanoServe `--tiny` 需要 `--max-model-len` ≥ prompt tokens + max_tokens（byte tokenizer 不能按 4 chars/token 估）；增加 export→load→fake/NanoServe 的 roundtrip 测试。

### F6 [medium] replay 请求没有定义 `stream_options.include_usage`，usage 相关指标对 NanoServe 全为 null

**证据**

- `design.md:250` 只列了 messages、`max_tokens`、`temperature`、`seed` 原样发送，没有 `stream_options`。
- NanoServe 只在 `stream_options.include_usage` 为真时发送 usage chunk（`nanoserve/server.py:583-586,614-627`）。
- agent 路径的 `OpenAILLM` 已经显式发送 `{"include_usage": True}`（`agent/openai_llm.py:176-180`），replay driver 却没有对齐。
- `design.md:268-272` 的 `output_tokens_per_s`、`tokens_per_completed_request`、`tpot_source="usage"`、`cache_read_tokens` 都依赖 usage。

**具体失败场景**

replay 到 NanoServe `--tiny`：所有请求的 `prompt_tokens`/`output_tokens` 为 null，`output_tokens_per_s` 与每请求 token 成本为 null，TPOT 退化为 `delta_count`，`cache_read_tokens` 永远 unavailable；验收中的 tokens/s 指标不可得。

**修复要求**

- driver 默认发送 `stream_options: {"include_usage": true}`（除非 workload 显式关闭），并测试 usage-only chunk 在 `[DONE]` 前被正确解析。
- 在 workload schema/文档中声明 usage 可选；报告在 usage 缺失时明确标注，不把 null 当 0。

### F7 [medium] SSE error frame 未建模：HTTP 200 的服务端流式错误会被记成 ok

**证据**

- NanoServe 流式错误返回 HTTP 200 + `data: {"error": {...}}` + `[DONE]`（`nanoserve/server.py:501-511`）。
- `design.md:252` 的 driver 只解析 `data:` 直到 `[DONE]`/EOF，并按 content/reasoning/tool_calls 判定语义 delta；`design.md:310` 只覆盖“SSE 坏行 / 非 data 行”，没有 `error` payload。
- OpenAI provider 同样把无 `choices` 且无 `usage` 的帧当控制帧跳过（`agent/openai_llm.py:188-198`）。

**具体失败场景**

NanoServe 生成超时（`nanoserve/server.py:431`）或内部异常（`:438`）时，客户端收到 `{"error": ...}`；driver 因无 choices 不记语义 delta，最终 `status="ok"`、`ttft_ms=null`，被计入 ok/分母，污染 SLO 达成率、goodput 与 TTFT 可用率。trace 的供应端 observer 也会把该请求记成 `unavailable_no_semantic_delta` 而不是 error。

**修复要求**

- driver 与 trace observer 都识别顶层 `error`（以及 provider 常见 `data: {"error": ...}`），记 `status="error"`、`error_type`/`http_status`，不进入 ok 分母。
- 增加 fake endpoint 用例：HTTP 200 + error frame + `[DONE]` 必须被记为 error；trace 记录 status=error 且不伪造 TTFT。

### F8 [medium] run-level ITL 分位数无法由现有存储计算

**证据**

- `design.md:104-106`：trace 每请求只存 `itl_p50/p95/p99` 与 count；`design.md:75` 明确不存逐 chunk 时间戳。
- `design.md:252`：replay raw 请求只存“itl 摘要”。
- `design.md:264`：run 级却要报 `itl_p50/p95/p99_ms`（“语义 delta 间隔；至少 2 个 delta 的请求”）；`specs/benchmark/spec.md:70` 同样要求 run 级分位数。

**具体失败场景**

把每个请求的 ITL p99 再做 p99（或对 per-request 中位数求中位数）不是所有语义 delta 间隔的 p99：一个请求 1 个慢间隔、另一个请求很多快间隔时，结果会系统性偏差。当前 schema 没有任何字段能恢复真实 pooled 分布。

**修复要求**

- 在 replay raw `requests.jsonl` 中保存每个 ok 请求的原始 `itl_ms[]`（或等价的 bounded histogram），run 级分位数对所有 pooled 间隔计算；trace 端只承诺 per-request 摘要，若需跨请求聚合则增加有上限的 interval 数组并写明口径。
- 测试固定两组 ITL 样本，断言 run-level p50/p95/p99 等于 pooled 计算值，而不是 per-request 摘要的二次分位。

### F9 [medium] `slo` 缺省或测量不可用时，SLO attainment/goodput 会空洞为真

**证据**

- `design.md:224`：`slo` 可选；`design.md:267-274` 与 `specs/benchmark/spec.md:72` 定义“同时满足全部非空阈值”的请求为 good。
- 若没有任何非空阈值，该条件在逻辑上恒真；design 没有定义此时 `slo_attainment`/`goodput` 应为 null 还是“success throughput”。
- design 只写了 TPOT 不可用视为不满足（`design.md:274`），没有写 TTFT 不可用（non-streaming / no semantic delta / provider 未插桩）在 `slo.ttft_ms` 存在时的处理。

**具体失败场景**

1. 合法的无 `slo` workload → 报告显示 100% SLO attainment、goodput=ok 请求吞吐，读者会误以为这是 SLO goodput。
2. `stream=false`（或全程无语义 delta，例如只返回空响应）→ 所有请求 `ttft_ms=null`；若 `slo.ttft_ms=500`，实现可能因 null 比较被跳过而判 good，达成率虚高。
3. 只要求 `e2el_ms` 的 workload 中，timeout/error 请求被 `n_total` 计入但 e2e 缺失，口径未说明。

**修复要求**

- 无任何 SLO 阈值时 `slo_attainment=null`、`goodput=null`（或显式改名为 `throughput`），报告披露“未配置 SLO”。
- 任何被配置的非空阈值，若对应测量不可用，一律视为不满足；`ttft`、`tpot`、`e2el` 都适用。
- 明确 error/timeout 在 attainment 分母中的处理，并加测试。

### F10 [medium] OpenAI cached tokens 映射会改变 provider 可见 usage 与成本，即使 serving 配置关闭

**证据**

- `design.md:129`：OpenAI 路径把 `usage.prompt_tokens_details.cached_tokens` 映射到 `Usage.cache_read_input_tokens`；当前 `agent/openai_llm.py:90-94` 只解析 prompt/completion。
- `agent/loop.py:1268-1286` 把 `usage.cache_read_input_tokens` 写入 cost ledger / workflow budget；`agent/cost_tracker.py:88-100` 用 cache_read 价格计算成本，`benchmarks/agent_runner.py:482,500` 把它带到 benchmark `cache_read_tokens`。
- `proposal.md:93` 声称“不影响现有 provider 默认行为（配置关闭时逐字节不变）”；`design.md:372` 也把回滚限定为 header/请求不变，但 Usage 对象本身会变。

**具体失败场景**

对一个返回 `prompt_tokens_details.cached_tokens>0` 的 OpenAI 兼容端点，即使 `serving.trace_enabled=false`、`serving.emit_metadata_headers=false`，`LLMResponse.usage.cache_read_input_tokens` 也会从 0 变为缓存 token 数；benchmark 的 cache 命中率、cost ledger 的 USD、workflow budget 都变了。这是行为变更，当前 Impact Analysis 没有声明，现有成本/缓存测试也没有覆盖。

**修复要求**

- 明确这是有意的计费/usage 修正并更新 Impact Analysis、成本与 benchmark 测试；或在 `serving` 配置门控下才启用该映射（trace 用独立字段），关闭时 Usage 保持基线。
- 不得继续写“provider 默认行为不变”而不限定“wire 请求不变”。

### F11 [medium] header 非法值行为未定义；workload 元数据字段无校验，driver 可能直接崩

**证据**

- `design.md:137-150`：header 值必须 printable ASCII、trim、空值省略；`specs/agentic-serving/spec.md:19` 说“超长或非法值 SHALL NOT 被原样发送”，但没有定义 omit/raise/truncate。
- `tasks.md:25` 把“非法/超长值拒绝或截断规则”留给实现时决定；`tasks.md:34` 的 workload loader 负向测试只覆盖 tools/tool 角色/长度上限，没有覆盖 `session_id`/`workflow_id`/`node_id`/`prefix_group`/`priority`/`deadline_ms`/`id` 的类型、ASCII、长度、sha256 格式。
- `design.md:250` 规定 replay driver 直接从 workload 构造 metadata header（“不依赖 asterwynd 的 agent config”），因此 loader 不校验就会把用户数据原样送进 HTTP header。

**具体失败场景**

workload 的 `session_id` 含 `\n`、非 ASCII 或超过 128 字符：loader 接受；driver 构造 httpx header 时抛 `LocalProtocolError`/`UnicodeEncodeError`（或行为依赖 httpx 版本），整个 repeat 失败且错误指向不明确。`prefix_group` 写成 `"abc"` 时 B 的解析可能把它当合法 key。`to_headers()` 对非法值的行为不确定，B/C/D 无法依赖。

**修复要求**

- spec 钉死 `to_headers()` 的非法值策略（建议：逐字段校验，非法则省略并记录诊断，不抛出、不截断成另一个合法值）；`x-request-id` 同理。
- workload loader 对全部 metadata 字段做类型/范围/ASCII/长度/sha256 格式校验并显式拒绝；driver 只通过 `RequestMetadata.to_headers()` 构造 headers。
- 增加 header 注入/超长/非 ASCII 测试与 workload 负向测试。

### F12 [medium] `--endpoint-command` 缺 URL/端口契约，freshness 生命周期无法闭环

**证据**

- `design.md:246-248`：`--endpoint` 是外部端点；`--endpoint-command CMD` 为每个 repeat 启动新进程并轮询 `/health` 或 `/ready`，但没有说明 driver 从哪里得到该进程的 URL/端口，也没有说明 `--endpoint` 与 `--endpoint-command` 是互斥还是可组合。
- `tasks.md:52` 的 CLI 只要求“endpoint 与 endpoint-command 二选一”，没有 URL 来源或端口分配任务。

**具体失败场景**

用户给 `--endpoint-command "python -m nanoserve.server --tiny --port 8000"`：driver 能启动进程，但请求与 health 检查的目标 URL 未定义；如果 driver 假设 8000，baseline 6 个 repeat 的端口复用/残留进程会造成不可复现；如果命令使用动态端口，driver 无法发现。

**修复要求**

- 定义 `--endpoint URL`（始终是请求与 health 的目标）与 `--endpoint-command CMD`（可选生命周期）的组合语义，或支持 `{port}` 占位符并由 driver 分配/释放端口。
- 明确进程组终止、端口释放、启动失败/超时的错误信息；更新 CLI 测试与验收命令。

### F13 [medium] Impact Analysis 与 spec delta scope 不完整/不诚实

**证据**

- `proposal.md:81-89` 的代码影响面未列 `benchmarks/models.py` / `benchmarks/report.py`（但 `design.md:131` 要求 benchmark 结果/报告暴露 `serving_trace_truncated=true`，`tasks.md:33` 要求报告字段，却没有对应实现任务）；未列 `agent/main.py:build_llm` 如何把 `serving.emit_metadata_headers` 传给 `OpenAILLM`（`agent/main.py:97-129`），也未列成本行为变化（见 F10）。
- `design.md:232` 写了 `--from-trace` CLI 入口，但 `tasks.md:52` 的 CLI 任务没有该参数，任务清单也没有独立导出命令入口。
- `specs/agentic-serving/spec.md:7,21-41,74-78` 写入了引擎侧 SHALL 与引擎解析场景（忽略未知 header、缺省值工作、compaction 递增 epoch），但 `proposal.md:69` 明确“不实现任何推理引擎机制、不改 NanoServe”，`design.md:365` 也把引擎解析/epoch 递增列为 deferred；`openspec/project.md:12-13` 规定当前 specs 只能描述已经成立的代码/文档行为。
- `design.md:167` 写了 `from_headers()` 供 B/C/D 引擎解析，但 A 不交付引擎解析，且 B/C/D 在独立 nanoserve 仓库，不能导入这个函数。

**具体失败场景**

A 归档后，`openspec/specs/agentic-serving/spec.md` 声称引擎会忽略未知 header、缺省工作并在 compaction 递增 epoch，但 A 的合并代码里没有任何引擎实现，B/C/D 尚未合入；这与 project.md 的 spec 原则冲突。实现阶段也容易漏掉 `serving_trace_truncated` 的 report 接线、`build_llm` 的配置透传、`--from-trace` 的 CLI 入口。

**修复要求**

- 补齐 Impact Analysis 与 tasks：`benchmarks/models.py`/`report.py` 的 truncation 字段、`build_llm`/LLM 构造的 emit 开关、`--from-trace` CLI、成本行为与测试。
- 把 `agentic-serving` spec 拆成“A 交付的客户端契约”与“B/C/D 交付的引擎义务”；后者移到 B/C/D 的 spec delta，或在 A 的 spec 中明确标注为后续 change 的实现义务且不进入 A 验收。
- `from_headers` 改为跨仓库的 wire 契约描述（字段/默认值/非法值），不要作为 A 要交付的 Python 实现。

### Minor / nit 登记（可登记不修但须写明理由）

- **[minor] provider/attempts 字段在基准路径可能失真**：`design.md:97,118` 要求 `provider` 枚举与 `attempts`；`benchmarks/agent_runner.py:370,377,385` 把 LLM 包成 `CountingLLM`，若按 `type(self.llm)` 识别会记成 unknown；Anthropic 有 reasoning/cache_control/vision 多次 400 重试（`agent/anthropic_llm.py:390-449`），未插桩时 `attempts` 只能填 1 或 null。修复：provider 层 authoritative 写 `provider`，`attempts` 允许 null 或加 `attempts_source`。
- **[minor] timeout 与 cancelled 被混为一谈**：`design.md:305` 把“超时”放进了 `status="cancelled"`；`agent/loop.py:138` 已有 `network_timeout` 分类。修复：schema 增加 `timeout` 或明确用 `status="error"+error_type="network_timeout"`。
- **[minor] `stable_prefix_hash` 与 `prefix_group` 字段职责未定义**：`design.md:111-113,126` 两者示例同值；若是同一值则冗余，若不同则 B/D 不知道该信哪个。修复：定义差异或删除一个。
- **[minor] `/stats` 字段名与设计不符**：`design.md:13,129,276` 写 `prompt_tokens_total` / `prefix_cache_hits_total`；实际 payload 是 `prompt_tokens` / `prefix_cache_hit_tokens`（`nanoserve/metrics.py:218-222`）。修复：文档改为实际 key，避免实现按错字段取差值。
- **[minor] `stream=false` workload 未定义测量路径**：design 的 workload 允许 `stream`（`design.md:225`）且 driver 说 stream 可覆盖（`:250`），但只描述 SSE 解析；non-streaming JSON 响应没有 TTFT/ITL 的解析规则。修复：要么 loader 拒绝 `stream=false`，要么定义 JSON 响应与 null 指标。
- **[minor] `trace_max_bytes` 作用域歧义**：`design.md:191-193` 注释“单 run 上限”，但路径是 per-task 文件（`:199`）；多任务 run 的总量和 `serving_trace_truncated` 聚合未定义。修复：明确 per-file 与 per-run 聚合。
- **[minor] median run 选择在 `ttft_p50=null` 时未定义**：`design.md:287` 按 `ttft_p50_ms` 升序取第二个；non-streaming/fake 无 TTFT 时排序会失败。修复：定义 fallback（e2e_p50）并测试。
- **[minor] fake 测量正确性容差偏宽**：`design.md:296` 对 10ms 的注入 ITL 用 ±25ms 绝对容差，测到 0ms 或 35ms 都算通过，无法证明 ITL 正确。修复：按指标分别设定容差或把注入间隔提高到 ≥100ms。
- **[minor] workload 可能为空**：`design.md:224-226` 只要求 `requests` 存在，未要求非空；空 workload 会让 goodput 窗口/除零/median 选择未定义。修复：loader 要求至少 1 个 request，`defaults` 各键补默认值。
- **[nit] 能力域地图未更新**：`openspec/project.md:20-39` 当前没有 `observability`/`agentic-serving` 条目；归档同步时检查是否补入，或说明该地图不强制同步。
- **[nit] brief 与 design 的前缀 hash 口径措辞冲突**：`/root/agentic-serving-plan.md:43` 写“客户端预分词计算”，design 实际是 UTF-8 canonical JSON 文本 hash；请在设计/文档中明确“无 tokenizer 依赖”，避免 B 按 tokenizer 另算一套。

## Verification

- 验证对象: `6a802c52`（2026-12-03）；本轮规划修复 diff `d8769395..6a802c52` 仅触及 proposal/design/tasks/specs，未改实现代码。
- 验证方法: 逐条复核 F1–F13 的最终修复与上一轮残余（F4/F5/F11）；`OpenSpec validate --all --strict` 重新运行 29/29 通过。
- 结论: F1（原 blocker）、F2/F3（原 major）保持闭合；F4、F5、F11 的残余 medium 已闭合；F6–F10、F12、F13 无回归。剩余 medium+ = **0**。

| Finding | Status | Evidence / 判断 |
|---|---|---|
| F1 prefix_group | **RESOLVED**（minor residual） | `design.md:196-225` 改为 provider-neutral `StablePrefixPlan`：`_call_llm` 在任何 provider 前计算、显式 `selector_enabled`、leading plain-string system message 纳入、OpenAI/Anthropic 同函数同 hash；`specs/agentic-serving/spec.md:101-155` 与 `tasks.md:27` 的 conformance 覆盖 selector ON/system block 变化、稳定 tool 为 0、OpenAI 路径。非 cacheable block 与后续 cacheable block 交错、以及非 text block 在 OpenAI 被丢弃时的“actual outbound”边界仍只算 minor，不影响当前 builder 的 cacheable-prefix 形态。 |
| F2 SLO 口径 | **RESOLVED** | `design.md:57-96` 分离 service/send 与 arrival-based；`design.md:290-341` 记录 queue_delay、`ttft_from_scheduled`，SLO 分母 `n_scheduled`；`design.md:345-365` serial 臂用 arrival-based 对比；`specs/benchmark/spec.md:50-60,106-114,167-171`、`tasks.md:38` 一致。原“serial 臂 100% TTFT SLO”场景已有反向断言。 |
| F3 fresh endpoint | **RESOLVED** | `design.md:294-305` 定义 `{port}`/endpoint-command 生命周期、外部端点 repeats>1 启动前拒绝、401/403/5xx 直接 fail、404 需显式 unverified flag；`specs/benchmark/spec.md:54-56,77-97`、`proposal.md:131-135`、`tasks.md:39` 一致；验收命令已改为 endpoint-command。 |
| F4 生产者 seam/session | **RESOLVED** | `design.md:190-199` 明确 `MetadataOverrides` 由 run/orchestration scope 的 owner set 一次、reset 一次；`_call_llm` 只快照合并、**SHALL NOT reset**，请求结束只 reset 本次 handle；并新增连续 3 次请求持久、子 agent 继承 overrides/root session、并发不串味三条必须测试（`design.md:197`、`specs/agentic-serving/spec.md:79-116`、`tasks.md:28-29`）。root session 由根 run set/reset 一次，子 loop 不覆盖（`design.md:199`、`specs/agentic-serving/spec.md:112-116`）。 |
| F5 trace→shape 导出 | **RESOLVED** | `design.md:290-299` 改为按 loader 上限分片（默认 ≤32，`--allow-large-workload` ≤64），每片 `<name>.part-001.json`、arrival 重基到片首、`metadata.part_start_offset_ms`/`part_index`/`part_count`/`original_request_count`，并写 `<name>.manifest.json`；`specs/benchmark/spec.md:206-238` 增加 ~200 条 trace 分片 roundtrip 与 arrival 重基场景；`tasks.md:36-37,53` 覆盖。 |
| F6 include_usage | **RESOLVED** | `design.md:255,272,307` 默认发送 `stream_options.include_usage=true`；`specs/benchmark/spec.md:58`；`tasks.md:40`。 |
| F7 SSE error frame | **RESOLVED** | `design.md:47,96,309,380` 同时要求 driver 与 trace observer 识别顶层 `error` 帧；`specs/observability/spec.md:85,113`、`specs/benchmark/spec.md:58,99-104`；`tasks.md:31,40`。 |
| F8 pooled ITL | **RESOLVED** | `design.md:309` 保存 `itl_ms[]`（有界 4096），`design.md:322,341` 规定 pooled 计算且禁止二次分位；`specs/benchmark/spec.md:60,112`；`tasks.md:41`。 |
| F9 SLO null/不可用 | **RESOLVED** | `design.md:333-338` 规定无 SLO 时 attainment/goodput=null、给 throughput；不可用测量视为不满足；`specs/benchmark/spec.md:114,132-151`；`tasks.md:41`。 |
| F10 cached tokens/Usage | **RESOLVED** | `design.md:148,243,428` 规定 cached tokens 只进 trace、不改 `Usage`；`specs/observability/spec.md:127-137`；`tasks.md:33`。 |
| F11 header 校验/nullable 0 | **RESOLVED** | `design.md:162-169,184-194` 与 `specs/agentic-serving/spec.md:15-21,41-47,59,81` 统一为 nullable sentinel：null=未设置（省略 header），整数含 0=显式设置（发送）；“未设置与显式 0 区分”场景已加，`design.md:197`/`tasks.md:28,30` 要求逐字段 header 测试；`specs/observability/spec.md:9` 与 `specs/benchmark/spec.md:11,212` 同步 trace/workload nullable 语义。 |
| F12 endpoint-command URL | **RESOLVED** | `design.md:294-305` 定义 `--endpoint URL` 与可选 `--endpoint-command`、`{port}` 二选一、进程组/端口释放、健康超时；`specs/benchmark/spec.md:54`；`tasks.md:39`。 |
| F13 Impact/spec scope | **RESOLVED** | `proposal.md:89-107` 补齐 models/report、build_llm、from-trace、Usage 不变；`design.md:456-458` 与 `specs/agentic-serving/spec.md:3` 将引擎义务移出 A；`tasks.md:52,56,83` 覆盖。 |

Minor 登记复核：provider/attempts（provider authoritative + attempts nullable/source）已修；timeout 已从 cancelled 分离（D11:375 仍保留 `error+network_timeout` 替代写法，属 minor 文档不一致）；`stable_prefix_hash` 已删除；`/stats` key 已修正；`stream=false` 已拒绝；`trace_max_bytes` 已明确 per-task + run 级聚合；median fallback 已加；测量注入已提升到 ≥100ms/≥50ms（±25ms 对 50ms ITL 仍偏宽，minor）；空 workload 已拒绝；project.md 已列入归档任务；无 tokenizer 口径已写入 design/RIR。

### 上一轮三项残余的闭合证据

1. **F4 reset 所有权已闭合**：`design.md:190-199` 与 `specs/agentic-serving/spec.md:79-116` 明确 owner 在 run/orchestration scope set 一次、reset 一次，`_call_llm` 只快照合并且不 reset；`tasks.md:28-29` 要求连续 3 次请求持久、子 agent 继承 overrides/root session、并发不串味。
2. **F5 分片导出已闭合**：`design.md:290-299` 与 `specs/benchmark/spec.md:206-238` 规定按 ≤32/≤64 分片、manifest、arrival 重基与 part metadata；`tasks.md:36-37,53` 要求 ~200 条 trace 分片 roundtrip（总数 200、每片 ≤cap）。
3. **F11 sentinel 已闭合**：`design.md:162-169,184-194` 与 `specs/agentic-serving/spec.md:15-21,41-47` 统一 null=省略、整数含 0=发送；`tasks.md:28,30` 增加未设置 vs 显式 0 的 header 断言。

F1 的 minor residual（非 cacheable 结构 block 交错/非 text block 在 OpenAI 被丢弃时的 “actual outbound” 边界）仍只登记为不阻塞的 minor，不影响当前 builder 的 cacheable-prefix 形态；不构成 medium+。

## Verdict

**PASS**

依据：F1（原 blocker）、F2/F3（原 major）与 F4–F13（medium）在 `6a802c52` 全部闭合；上一轮 F4/F5/F11 三项残余均有 design/spec/tasks 证据与定向测试要求；OpenSpec strict validate 29/29 通过。剩余 medium+ = **0**，允许进入实现。

## 边界

**今晚必须留在 A 内且已闭合的**：F1–F13 的 blocker/major/medium（`6a802c52` 全部闭合，剩余 medium+ = 0）；`x-asterwynd-*` 客户端契约、`serving-trace/1` schema、chat-only workload、open-loop driver 与指标/报告的基础闭环。

**明确 deferred、不得在 A 内实现或验收**：

- B/C/D 的引擎侧 header 解析、session-aware prefix pin/驱逐、compaction epoch 递增、priority/deadline 调度、admission/aging、多副本 prefix-affinity 路由；A 只定义 wire 契约并提供生产者 seam。
- exact payload capture/replay；A 只做 shape replay。
- Anthropic wire 级 TTFT/ITL；只记录 null + source。
- 交互式 CLI/Web 的 trace sink；A 只在 benchmark 路径接线。
- llama.cpp、跨 provider 对比、HTML 报告、自托管 USD、SmolLM 多次重复、>32 请求的正式 workload。
- `from_headers()` 的 Python 交付；B/C/D 在自己仓库按 wire 契约实现。

**降级线**：本轮无未闭合 medium+，不触发设计降级；实现阶段若出现新 medium+，按 tasks 3.13/3.14 先回写 Impact Analysis/RIR 与任务清单，再继续。
