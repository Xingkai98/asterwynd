# Grill Design Review: agentic-serving-bench

> 独立零记忆设计追问者产出。基线 `agentic-serving-bench/2026-12-03` @ `ac3d4648`（worktree `/root/code/worktrees/agentic-serving-bench`）。
> 本文只审设计，不写实现；所有行号均按该基线亲自读源码核验。与 brief 冲突或 brief 高估的事实，集中在 `## Findings`。
> 目标不是给方案润色，而是把「trace 到底能不能回放、TTFT 到底从哪个 chunk 算、4 核上到底能跑什么」这三件事钉死。

## Reviewer

- run id: `grill-agentic-serving-bench-2026-12-03`
- 时间: 2026-12-03T01:58+08:00
- 审阅对象: `/root/agentic-serving-plan.md`、`/root/agentic-serving-issues/bench.md` 与基线代码（`agent/`、`benchmarks/`、`nanoserve/`、`docs/`、`openspec/specs/`）
- 结论: A 可以按「请求级运行时可观测 + 独立 workload/replay harness」收敛；但 brief 中「读取 trace 回放」在现有 trace 上不成立，NanoServe 也不支持工具调用，必须把 A 的 workload 明确为 open-loop、纯 chat 消息。

## Confirmed Decisions

- **决策**：请求级 trace 采用「AgentLoop 逻辑层 + provider SSE 解析层」双层插桩，不放在 Hook、也不只放 AgentLoop——Hook 的 `after_llm_call` 只拿到完整 `LLMResponse`（无首 token、无尝试次数、无流事件）；AgentLoop 只把正文 delta 暴露为 `assistant_delta`，`tool_calls` 在 `_stream_chat_impl` 内部累积到 `complete` 才出现，因此纯 loop 层无法给 tool-call-only 回合测 TTFT；provider 层在 delta 分类点记录首个语义输出与每次 HTTP attempt，loop 层在 `_call_llm` 前后补 iteration/tool 汇总/前缀/身份，observer 未设置时为 no-op 且异常必须吞掉。来源: agent/hooks/manager.py:16-18; agent/loop.py:832,839-851,1290-1358; agent/openai_llm.py:204-259; agent/llm.py:122-130
- **决策**：TTFT/ITL 的口径钉死为「首个语义输出 delta」而不是首字节/首个 SSE chunk/首个 `assistant_delta`：`content`、`reasoning_content`、`tool_calls` 任一非空即算首 token；role-only、空 delta、`finish_reason`、usage-only chunk 一律不计；ITL 只取后续语义输出 delta 的间隔，并额外报 `tpot_ms` 与 chunk 数，避免 SSE 批处理把 ITL 当成逐 token。来源: agent/openai_llm.py:204-246; nanoserve/server.py:586-589,610-625; nanoserve/scripts/bench_client.py:39-52
- **决策**：请求级 trace 落独立 append-only JSONL（如 `<run_dir>/serving_trace.jsonl`，schema `serving-trace/1`），不塞进现有 `trace.json` 的 steps——TraceRecorder 是全量 in-memory steps、结束才 `write_to_file`，`schema_version` 为 `1.1`，塞进去会让每任务 trace 随请求数线性膨胀并耦合现有 report/compare 读取路径；JSONL 只含聚合 timing（ttft/total/chunk_count/ITL 摘要）不含逐 chunk 时间戳或正文，用 `run_id`+`iteration`+`request_id` 与 `trace.json` 关联。来源: agent/trace_recorder.py:81-90,109-134,312-331; benchmarks/runner.py:395-414
- **决策**：稳定前缀 hash 以 `CachePlan` 的稳定边界为准（`cacheable` TextBlock + 稳定 tools），不是整条 system message——注入的 todo/skill/planning 状态每轮变化；selector 关闭时 `CachePlan` 返回 `stable_tool_count=0`，但语义上全部 tools 随 system 断点一起缓存，hash 必须把全部 tools 纳入；selector 开启时才只取前 N 个稳定 tools。来源: agent/loop.py:1379-1425,1685-1712; agent/message.py:34,54-55; agent/context/builder.py:117-125
- **决策**：A 的 replay 是 open-loop、纯 chat/completions 字符串消息；workload 不得包含 `tools`/`tool_calls`，因为 NanoServe `ChatMessage` 只有 `role`+`content: str` 且 README 明示不支持工具调用；trace 只有 token 计数与时间戳、没有请求正文，所以 trace→workload 只能导出「形状」（到达 offset、会话分组、长度分桶、工具调用计数），不能做 exact payload replay；exact capture 需单独 opt-in，A 不做。来源: nanoserve/server.py:69-78; nanoserve/README.md:99; agent/trace_recorder.py:119-134
- **决策**：usage 口径按 provider 原样记录并标来源：OpenAI 路径把 `prompt_tokens_details.cached_tokens` 映射到现有 `Usage.cache_read_input_tokens`（当前只读 `prompt_tokens`/`completion_tokens`），NanoServe `_usage` 不返回 cache 明细，故 `cache_read` 记 `null` + `cache_source:"unavailable"`，不得写 0；客户端 TTFT 是验收口径，NanoServe `/stats` 的 engine TTFT 以 `add_request` 时 `Sequence.arrival_time` 起算、不含 HTTP 接收与分词，只作诊断，不能与客户端阈值混用。来源: agent/llm.py:99-106; agent/openai_llm.py:90-94; nanoserve/server.py:164-171; nanoserve/sequence.py:64; nanoserve/engine.py:114-120; nanoserve/metrics.py:170-176
- **决策**：3 次重复的协议是「每次重复一个新 endpoint 进程 + 同一 workload + 同模型 seed + 温度 0，三份原始 run 全保留，报告中取中位 run」，不是同进程连跑三次；NanoServe 的 prefix cache 与 metrics 是进程生命周期状态，同进程重复会把上一轮命中/计数带进下一轮；baseline 用同一 endpoint 的 serial（concurrency=1）对照 scheduled 并发，不跨硬件、不跨 provider 比较。来源: nanoserve/metrics.py:184-193; nanoserve/bench.py:155-172; nanoserve/block_manager.py:95-120; agentic-serving-plan.md:44-46,107
- **决策**：默认关闭由显式 sink 控制，sink 通过 run-scoped ContextVar 注入（仿 sandbox sink），因为 subagent manager 会新建自己的 AgentLoop 且不共享父 loop 实例，只有 contextvar 能在不改 manager/runner 签名的前提下覆盖 workflow node 请求；sink 缺失时 provider 只做一次 contextvar 读取然后走原路径，per-delta 不再查。来源: agent/sandbox_events.py:37-39; agent/subagent/manager.py:1314-1334; agent/subagent/context.py:92-113; agent/loop.py:642-657

## Open Questions

- **Q1**: 请求级记录放现有 `trace.json` 还是独立文件？schema 契约放哪？
  - 场景：一个 40 轮任务加 5 个并行 subagent，约 200 次 LLM 调用；每次调用记 1KB 元数据就是 200KB；若再开 8KB prompt 正文，单任务 1.6MB，27 个任务 × 3 重复约 130MB，而根盘只剩 2.3G。现有 `trace.json` 把全部 steps 收在内存、run 结束一次写出（`trace_recorder.py:312-331`），塞请求记录会让现有 report/compare 的读取路径和 schema 1.1 一起膨胀。
  - 选项：A 扩展 `TraceRecorder` 加 `llm_request` step；B 独立 `serving_trace.jsonl`（schema `serving-trace/1`，代码 `agent/request_trace.py`），OpenSpec observability spec delta 定义字段契约，默认关闭。
  - 推荐：B。请求记录 append-only、可截断/轮转，不与 step trace 生命周期耦合；`trace.json` 保持 1.1；用 `run_id`+`iteration`+`request_id` 关联。prompt 正文捕获另开 opt-in，A 不承诺。
- **Q2**: 首 token 从哪个 chunk 算？tool-only 回合怎么办？非流式怎么办？
  - 场景：某轮模型只发 tool call：t=5ms 收到 role chunk（`content=""`），t=140ms 收到第一个 `tool_calls` delta，t=2s 收到 finish。按 loop 的 `assistant_delta` 测，TTFT 缺失；按首个 SSE chunk 测，TTFT=5ms（错）。另一轮先出 `reasoning_content` 再出正文，是否算首 token？
  - 推荐：首个语义输出 delta（content/reasoning/tool_calls 任一）算 TTFT；role/空/finish/usage chunk 不计；ITL 用后续语义 delta 间隔，另报 `tpot_ms=(最后一个输出 delta 时间-首个 delta 时间)/(output_tokens-1)` 与 `chunk_count`；非流式记 `ttft_ms=null` + `ttft_source=unavailable_non_streaming`，不插值；报告披露 TTFT 可用率。
- **Q3**: 如何得到可重复的到达序列？workload 文件长什么样？
  - 场景：16 个请求 offset `[0,5,10,...]` ms、concurrency=8、重复 3 次。`asyncio.sleep` 调度抖动、服务端 prefix cache 跨 run 命中、turn 2 的 prompt 内容并不是 turn 1 输出（open-loop），三者都会让三次数值不可比。
  - 推荐：open-loop 绝对 offset，workload 固定 JSON：`{schema_version:"serving-workload/1", name, seed, defaults:{model,stream,temperature,max_tokens}, slo:{ttft_ms,tpot_ms}, requests:[{id,session_id,prefix_group,workflow_id,node_id,arrival_ms,messages:[{role,content}],max_tokens,seed}]}`；driver 记录 `scheduled_at`/`sent_at` 与 dispatch lag；每次重复启动新 endpoint 并校验 `/stats.requests_started==0`（无 stats 的 fake 端跳过）；固定模型/采样 seed、温度 0；三份 raw + 中位；session continuation 只作可选 pacing，仍不把响应内容回填下一轮；tool 调用只作为 metadata，不发送。
- **Q4**: 测试用 fake 还是真 NanoServe？哪些必须 mock？
  - 场景：单测不能依赖 nanoserve 仓库/进程；但 `httpx.MockTransport` 立刻返回全部 chunk 时 TTFT≈0，测不出到达时序；真 NanoServe `--tiny` 启动秒级、模型随机，但不是每个 CI 都有。
  - 推荐：三层——(1) 纯解析器单测注入 `(timestamp, chunk)` 序列，确定性断言 role/finish/usage 跳过与 tool-call 首 token；(2) 本地 fake OpenAI endpoint（httpx MockTransport 或 loopback uvicorn）做 replay 集成，断言调度/聚合/错误路径；(3) 真 NanoServe `--tiny` 只做 benchmark 冒烟与 baseline，不 mock 其内部、不把真跑放进单测。llama.cpp 本机无二进制（`which` 无结果），本轮不纳入。
- **Q5**: A 不改引擎，验收里的“before/after”到底和谁比？
  - 场景：拿 hosted trace 的 TTFT 和 CPU NanoServe tiny 的 TTFT 直接比会得出荒谬结论；串行跑同一 workload 又只是引擎 batching 的旧结论。验收要求有 baseline。
  - 推荐：baseline 固定为「同 workload、同 endpoint、同模型 seed 的 serial（concurrency=1）vs scheduled（concurrency=8）」，一次命令出两份结果和差值；另用 fake endpoint 的注入延迟做测量正确性校验（参考值 vs 测得值，容差）；不在 A 里声称引擎收益，不跨 CPU/GPU、不跨 provider；B 的 cache off/on 另立 baseline。
- **Q6**: 4 vCPU / 7.4G / 2.3G free 下能跑多大？
  - 场景：4 层 hidden 128 tiny 引擎实测 64 prompt+32 output 单请求约 0.8s（本机）；SmolLM-135M 约 4 tok/s（NanoServe README），32 请求 × 32 token × 3 repeats 会到十几分钟；开 prompt 正文捕获或多任务全量 trace 会超过 2.3G。
  - 推荐：默认 tiny + 每 workload ≤32 请求、prompt ≤8KB、output ≤64、concurrency ≤8（延迟）/≤16（吞吐）、3 repeats、JSONL ≤10MB/run、无 payload；SmolLM 仅 4 请求 × 8 token × 1 repeat 可选（缓存已有，不下载）；不与 pytest/其他 benchmark 并行；超阈值直接 fail 并提示降级，不静默截断。
- **Q7**: 04:00 只有 A 能收，哪些必须留、哪些砍？
  - 场景：A 是 B/C/D 的 metadata/trace 底座；如果 A 只交 replay 而没锁 workload/metadata 字段，B/C/D 全部返工；如果为了 A 加 Anthropic/llama.cpp/正文捕获则会拖垮最小闭环。
  - 推荐：保 OpenAI wire trace + loop 身份/前缀 + workload schema + replay + TTFT/ITL/JSON/MD + fake 测试 + NanoServe tiny 冒烟 + metadata 字段定义（header 名与 `RequestMetadata`，不在 A 解锁 server 侧）；砍 Anthropic wire 指标（记 null+source）、llama.cpp、payload capture、USD 成本、HTML、SmolLM 多跑、跨 provider 对比。C/D 的 PR 不占 A 的验收。

## User Confirmation

- **Q1**: 用户答复：采用独立 `serving_trace.jsonl`，schema `serving-trace/1`，由 `agent/request_trace.py` 定义，默认关闭，不扩展现有 `trace.json`，按 `run_id`+`iteration`+`request_id` 关联，prompt 正文捕获延后、不作为 A 验收。用户预授权：按推荐答案收敛（2026-12-03，用户原话“按你推荐就行”）；确认时间: 2026-12-03
- **Q2**: 用户答复：TTFT 取首个语义输出 delta（content/reasoning/tool_calls）减请求发出时间，ITL 取后续输出 delta 间隔，忽略 role/空/finish/usage chunk；非流式记 null；同时报 `tpot_ms` 与 chunk 数；tool-call-only 回合必须有 TTFT。用户预授权：按推荐答案收敛（2026-12-03，用户原话“按你推荐就行”）；确认时间: 2026-12-03
- **Q3**: 用户答复：open-loop 绝对 offset；记录 dispatch lag；每次重复新 endpoint 并校验 `/stats.requests_started==0`（有 stats 时），固定 seed、温度 0；三份 raw + 中位；session continuation 仅作可选 pacing，不声称因果回放；workload 按推荐的 `serving-workload/1` 字段。用户预授权：按推荐答案收敛（2026-12-03，用户原话“按你推荐就行”）；确认时间: 2026-12-03
- **Q4**: 用户答复：三层拆分——纯解析器单测、本地 fake OpenAI endpoint 集成、真 NanoServe `--tiny` 只做 benchmark 冒烟；不 mock NanoServe 内部、不下载模型、不纳入 llama.cpp。用户预授权：按推荐答案收敛（2026-12-03，用户原话“按你推荐就行”）；确认时间: 2026-12-03
- **Q5**: 用户答复：baseline 用同 workload 的 serial（concurrency=1）vs scheduled（concurrency=8），同 endpoint/同模型；fake 注入延迟只做测量正确性校验；不做 hosted vs CPU 对比、不声称引擎收益；B 的 cache off/on 另立 baseline。用户预授权：按推荐答案收敛（2026-12-03，用户原话“按你推荐就行”）；确认时间: 2026-12-03
- **Q6**: 用户答复：默认 tiny，每 workload ≤32 请求、prompt ≤8KB、output ≤64、并发 ≤8（延迟）/≤16（吞吐）、3 repeats、JSONL ≤10MB/run、无 payload；SmolLM 仅 4 请求 × 8 token × 1 repeat 可选；超阈值 fail，不静默截断。用户预授权：按推荐答案收敛（2026-12-03，用户原话“按你推荐就行”）；确认时间: 2026-12-03
- **Q7**: 用户答复：保 OpenAI wire trace、loop 身份/前缀、workload schema、replay、TTFT/ITL/JSON/MD、fake 测试、NanoServe tiny 冒烟、metadata 字段定义；砍 Anthropic wire 指标（记 null+source）、llama.cpp、payload capture、USD、HTML、SmolLM 多跑、跨 provider 对比。用户预授权：按推荐答案收敛（2026-12-03，用户原话“按你推荐就行”）；确认时间: 2026-12-03

## Findings

- **F1（brief 高估：trace 不能直接回放）**：现有 `TraceRecorder` 只记 `llm_iteration` 的 `assistant_preview`/`tool_calls`/token 数，不记请求正文、tool schemas、请求开始时间；`record_iteration` 的时间戳是**记录时刻**（响应完成后，`trace_recorder.py:84-90,109-134`）。因此「读取 trace 按到达时间回放」只在 A 新增请求级记录后才成立，且只能导出形状，不能 exact replay。
- **F2（硬约束：NanoServe 不支持工具调用）**：`ChatMessage` 是 `role` + `content: str`，无 `tool_calls`/`tools`；README 明确「不支持……工具调用」。任何带工具消息的 workload 会 422 或被 `extra="ignore"` 静默吞掉，benchmark 会“看起来在跑 agentic，实际全是纯文本”。
- **F3（现有 trace 没有延迟字段）**：`record_iteration` 只有 iteration/assistant_preview/tool_calls/input_tokens/output_tokens/model/finish_reason（`trace_recorder.py:109-134`），没有 TTFT/总延迟/attempts；`LLMStreamEvent` 也没有时间字段（`llm.py:122-130`）。A 必须新增采集，不能“复用现有 trace 指标”。
- **F4（“重试”口径很窄）**：OpenAI/Anthropic 的 retry 只有 400 降级（vision/`cache_control`/reasoning，`openai_llm.py:151-164`、`anthropic_llm.py:390-449`）；`RetryHook` 只包工具执行（`loop.py:242,1472`）。请求级 `attempts` 大多数时候是 1，报告不要把“重试率”当主要指标。
- **F5（benchmark 路径的 session_id 为空）**：`TraceRecorder` 构造只传 `task_id/mode/run_id`，`session_id` 默认 `None`（`runner.py:405-408`），`AgentLoop.run(session_id=trace.session_id)` 也是 `None`（`agent_runner.py:426-427`）。trace 的 `session_id` 必须允许 null，benchmark 以 `run_id` 为 scope。
- **F6（cache_read 语义不统一）**：OpenAILLM 只映射 `prompt_tokens`/`completion_tokens`（`openai_llm.py:90-94`），`Usage.cache_read_input_tokens` 在 OpenAI 路径永远 0；NanoServe `_usage` 也没有 cached 字段（`server.py:164-171`）。若要 A 的 `cache_read tokens` 有意义，必须补 OpenAI `prompt_tokens_details.cached_tokens` 解析，NanoServe 侧只能借助 `/stats` 的 lifetime 计数差值并标来源。
- **F7（已有客户端测量脚本，避免第二套口径）**：NanoServe `scripts/bench_client.py` 已经在做客户端 TTFT/ITL（忽略空 chunk、遇 `[DONE]` 停止，`bench_client.py:19-52`），A 的 replay 应复用同一语义（首语义 delta、忽略 role/finish/usage），否则两份报告的数不可比。

## 风险

- **R1（provider 热路径与测试面）**：provider 是所有 LLM 调用的必经之路，observer 若抛异常会直接打断对话；且测试里有大量只实现 `chat` 的 fake 和精确断言事件序列的用例（`tests/agent/test_tool_result_lifecycle_loop.py:79-99`、`tests/agent/test_openai_llm.py:74-92`）。缓解：observer 一次获取、逐 delta 只调本地对象、所有回调包 `try/except`，且**不新增** `LLMStreamEvent` 类型/字段（会破坏精确序列断言）。
- **R2（工具调用 workload 不可回放）**：workload 一旦包含 `tools`/`tool_calls`/tool 角色消息，NanoServe 要么 422 要么静默忽略（`server.py:69-78`、`README.md:99`），指标会失真且难以察觉。缓解：workload schema 在 loader 层直接拒绝非字符串 `content` 和 `tools` 字段；文档明确 A 只 measure prompt/arrival 形状。
- **R3（重复之间串味）**：prefix cache 是进程内块状态（`block_manager.py:95-120`），`prompt_tokens_total`/`prefix_cache_hits_total` 是 lifetime 计数（`metrics.py:184-193`）；同进程连跑 3 次会把 warm cache 带入后两次，中位数无意义。缓解：每次重复新进程 + `/stats.requests_started==0` 校验；fake 端跳过校验并标注。
- **R4（客户端/引擎 TTFT 定义不一致）**：引擎的 `arrival_time` 在 `add_request` 构造 `Sequence` 时打点（`sequence.py:64`、`engine.py:114-120`），不含 HTTP 接收、鉴权、分词与 SSE 回写；客户端 TTFT 包含这些。拿引擎 `/stats` 的 TTFT 去对客户端 SLO 会把排队/传输算丢。缓解：报告只把客户端 TTFT 作为 SLO 口径，`/stats` 仅作 queue/prefill 诊断，并写明两者差值。
- **R5（磁盘与 CPU 预算）**：根盘仅 2.3G（`agentic-serving-plan.md:102`），4 vCPU/7.4G；开 prompt 正文捕获或 27 任务 × 3 重复的全量请求 trace 很容易超盘；SmolLM-135M 在 CPU 约 4 tok/s（NanoServe README），3 次重复会拖过检查点。缓解：默认 tiny、请求/输出/并发硬上限、JSONL 轮转；SmolLM 只做单次小样本冒烟，且不下载。
- **R6（subagent 请求可能漏采）**：SubAgentManager 自己 `new AgentLoop(...)`（`manager.py:1314-1334`），不接收父 loop 的 sink；若只给根 loop 构造参数注入，workflow/node 请求会静默缺失。缓解：sink 放 run-scoped ContextVar（仿 `sandbox_events.py:37-39` 的 sink），由根 run 设置、子任务继承；测试必须覆盖“父 loop 有 sink、子 loop 无构造参数仍能写入”。
- **R7（取消路径不落记录）**：`_call_llm` 只 `except Exception`（`loop.py:1347`），`asyncio.CancelledError` 是 `BaseException`，超时/取消时请求记录可能永远不 finalize，出现“有开始无结束”的悬空请求。缓解：在 `_call_llm` 的 `finally` 用 `finalized` 标志补 `status="cancelled"`，且不得吞取消。
- **R8（cache/成本假 0）**：OpenAI 路径没有 cache_read、NanoServe 没有 cached 字段（`openai_llm.py:90-94`、`server.py:164-171`）；同时 `compute_cost_cached` 对未知模型会用价格表均值估算（`cost_tracker.py:73-90`），对 self-hosted tiny 会造出没有意义的 USD。缓解：cache 记 `null` 并标来源，USD 只对价格表已知模型出，自托管只报 token/tokens/s。
- **R9（小样本分位数）**：32 请求 × 32 token 的 p99 实际上接近最大值，不能当稳定尾部指标；`bench.py` 的 16 请求基准同样如此。缓解：报告同时给 n、p50/p95/p99 与全部 raw run，并在 n<100 时标注“p99 仅参考”。

## 与 brief 的冲突（需主会话知悉）

- brief 第 44 行「读取 trace/workload，按到达时间回放」：现有 trace 没有 payload/开始时间，A 只能回放**新采集的请求级 trace 的形状**或声明式 workload；exact replay 需要新的 payload capture，建议显式 defer。
- brief 第 42 行 trace 字段包含 `session_id`：benchmark 路径实际为 `None`（F5），schema 必须 nullable，B/C/D 不得假设 session 一定存在。
- brief 第 44 行端点列表包含 llama.cpp：本机没有 `llama-cli`/`llama-server` 二进制，A 的验收不要依赖它；fake + NanoServe tiny 足够。
