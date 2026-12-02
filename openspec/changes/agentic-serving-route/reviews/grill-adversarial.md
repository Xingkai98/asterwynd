# 设计对抗审阅：agentic-serving-route（D）

## Reviewer

- run id: `adversarial-agentic-serving-route-2026-12-03`
- 时间: 2026-12-03 02:20 CST（UTC+8）
- 角色: 独立零记忆设计对抗审阅者；未参与 brief、grill、proposal/design/tasks 撰写
- 输入: `/root/agentic-serving-plan.md`（§1.5、§2-D）、`openspec/changes/agentic-serving-route/{proposal,design,tasks}.md`、
  `specs/{configuration,observability}/spec.md`、`reviews/grill-design.md`、asterwynd worktree 与 `/root/code/nanoserve-repo` 源码/测试
- 方法: 逐条核对设计声明与代码事实（server.py、async_engine.py、metrics.py、block_manager.py、openai_llm.py、
  llm.py、loop.py、context sources、tokenizer、pyproject），并做最小运行时验证（`import nanoserve` RSS；
  `torch.set_num_threads` 覆盖关系）。未修改任何 design/proposal/tasks/spec，未写实现代码。

已核对的关键事实（用于下文证据）：

- `httpx` 当前只在 `nanoserve/pyproject.toml:20` 的 dev extras 中；提升为运行时依赖可行，无新框架。
- NanoServe 的 chat 流**先**发 role chunk（`nanoserve/server.py:585-591`），**后**才迭代 `_text_events`；
  queue-full/超时/内部异常以 SSE error chunk 出现在 role chunk 之后（`server.py:598-609`）。
- `nanoserve/server.py:731` 的 `--num-threads` 默认 4，`server.py:756` 显式 `torch.set_num_threads(4)`；
  OMP/MKL 环境变量会被覆盖。
- `nanoserve/__init__.py:12-16` 在包初始化时导入 `engine`/`sampling`，二者 `import torch`
  （`engine.py:20`、`sampling.py:10`）；本机实测 `import nanoserve` 峰值 RSS ≈ 227 MB，而非设计预期的
  router <150 MB（设计 `design.md:29-30`、`:311-313`）。
- asterwynd `BaseLLM._stream_events` 把 `[DONE]` 当控制流直接 `continue`，不向调用方发出流结束信号
  （`agent/llm.py:174-192`，尤其 `:186-190`）。
- 4 vCPU / 7.4 GB / 磁盘 2.2 GB 下，router + 2 tiny 副本 + driver 的资源总量可行；问题集中在方法学与语义，
  不是“跑不起来”。

## Findings

### F1 [major] chat SSE 的 role chunk 使「首个 SSE 事件 error 才重试」与「首字节 30 s 超时」对主路径失效

- 证据: `design.md:195-197`（首个 SSE 事件 error 可重试）、`design.md:206-222`（预读到**第一个**含 `data:`
  的完整事件就停止预读并解析）、`design.md:199`（首字节超时 30 s 可重试）、`design.md:234-236`
  （已写字节后不重试）；对照 `nanoserve/server.py:585-591`（chat 流先 yield role chunk，再开始
  `_text_events`）与 `server.py:598-609`（error chunk 之后才出现）。
- 失败场景: 副本 A 队列满（`QueueFullError` → 429）、请求超时（504）或引擎线程刚死时，`/v1/chat/completions`
  的第一个 SSE 事件永远是 `{"choices":[{"delta":{"role":"assistant"...}}]}`，不是 error。router 预读在
  role chunk 处判定“无错误”，创建 `StreamingResponse` 并把 role chunk 写给客户端；随后 error 事件到达，
  但 attempts 已冻结，不能重试。结果是客户端先收到一个空 role chunk，再收到 error；在 prefix-affinity
  下同一 session 的粘性目标持续命中同一过载副本，只能等 chunk-idle 120 s 或 NanoServe 300 s 超时。
  这与 proposal 用户故事“不会让请求卡到 300 s 超时”（`proposal.md:234-237`）和 Goals 里的“只在安全窗口
  重试”直接冲突。对 `/v1/completions` 不成立，但 asterwynd 实际走 chat（`agent/openai_llm.py:171-180`）。
- 要求修复: 把预读窗口从“第一个 data 事件”改为“直到出现第一个**带非空 content/tool_calls 的 delta**
  或 error 事件”，期间所有事件仅进缓冲、不提交；role-only 事件视为未提交。相应增加 chat 专用的
  queue-full/504/dead-engine 测试（role chunk 后 error 必须仍可重试）；为 chat 明确 first-content 超时
  （30 s），不要沿用“首字节”语义。

### F2 [major] benchmark 的 TTFT 定义在 chat 流上测到的是 role chunk，不是首 token

- 证据: `design.md:336-343`（TTFT 在 replay driver 的“首个 SSE `data:`”处测）；对照
  `nanoserve/server.py:585-591`（role chunk 在引擎 admission 之前立即发送）。
- 失败场景: 若 benchmark 使用 `/v1/chat/completions`（asterwynd 的唯一聊天路径，也是“agentic serving”的
  现实负载），首个 `data:` 是 role chunk，测到的是 HTTP handler/响应头延迟，而不是首 token 延迟；
  RR vs affinity 的 TTFT 差值会被系统性压扁，甚至出现 affinity 更差/无差别的伪结论。该设计在 D9 已经
  指出 `nanoserve_http_request_seconds` 只测响应头不能当 TTFT，却在 replay 侧犯了同类错误。
- 要求修复: TTFT 统一定义为“首个 `choices[].delta.content` 非空（或 completions 的 `choices[].text` 非空）
  的客户端时间戳”；或明确 benchmark 只用 `/v1/completions` 并说明该选择使结果不代表 chat 路径。建议
  同时用副本侧 `nanoserve_ttft_seconds` 做交叉校验，并加一个 fake upstream（先 role、延迟 N ms 后 content）
  的单测锁定语义。

### F3 [medium] 预读与 `httpx.AsyncClient.stream()` 的上游流归属存在设计矛盾

- 证据: `design.md:215-222`（预读完成后返回 `StreamingResponse`，生成器先 yield 预读字节）、
  `design.md:226-227`（转发使用 `httpx.AsyncClient.stream(...)` + `aiter_raw()`）、`design.md:234-236`
  （生成器 `finally` 持有/关闭上游流）。
- 失败场景: `client.stream()` 是 async context manager，`async with` 退出即关闭上游流。若 handler 在
  `async with client.stream(...)` 内预读后 `return StreamingResponse(...)`，上下文在 handler 返回时退出，
  上游已关闭，生成器后续 `aiter_raw()` 读不到数据或立即结束，客户端收到 role chunk 后被截断；若把预读
  放进生成器内，则 Starlette 已先发送 200 响应头，不能再按 error 状态码重试。按设计文字实现必然落入
  二者之一；核心 SSE 路径会坏，而现有测试计划未覆盖“handler 返回后预读字节仍能流出”。
- 要求修复: 在设计中明确可行的归属模式，例如 `client.build_request()` + `await client.send(request,
  stream=True)` 手动持有 response，预读后交给 `StreamingResponse` 生成器，生成器 `finally: await
  response.aclose()`；或自定义 ASGI response，在 `http.response.start` 之前完成预读和重试决策。补一条
  fake-upstream 测试断言预读字节在 handler 返回后确实送达客户端。

### F4 [medium] asterwynd 会把“上游中途断开且没有 [DONE]”的截断流当成成功完成

- 证据: `agent/llm.py:174-192` + `:186-190`（`[DONE]` 被直接 `continue`，不产生任何流结束信号）；
  `agent/openai_llm.py:194-203`（无 `choices` 的 chunk 被 `continue`）、`:216-223`（循环结束后无条件
  构造 `LLMResponse` 并 yield `complete`）；`design.md:239-240`（mid-stream 错误原样转发）；
  `specs/observability/spec.md:9` 与 `:26-34`（只把 `data: {"error": ...}` 视为失败）。
- 失败场景: router 到 NanoServe 的连接在 3 个 delta 后断开（NanoServe 进程崩溃/被 kill/网络断），
  没有 error chunk、没有 `[DONE]`。router 按设计已写字节不重试并关闭下游；asterwynd 的 `_stream_events`
  因 EOF 正常结束，`_stream_chat_impl` 用已有增量构造 `LLMResponse` 并 yield `complete`，AgentLoop 把
  半截文本当最终回复。这违反 proposal 需求 12“SSE 错误不得静默、不得以空/半回复成功结束”的精神，也让
  “router 不假装成功”在连接层失效。
- 要求修复: 让 `_stream_events` 显式上报 `[DONE]`/EOF（例如 yield 结束哨兵或返回 done 状态）；
  `_stream_chat_impl` 在未收到 `[DONE]` 且没有 `finish_reason` 时抛 `LLMStreamError` 并记录 `llm_error`。
  相应在 `observability` delta 增加“流在 [DONE] 前结束”场景；或要求 router 在合成 error chunk + `[DONE]`
  后再关闭下游（二选一，需写入 spec）。

### F5 [medium] 新 session 的负载 fallback 会写入错误的粘性目标，下一轮必然丢会话尾部前缀

- 证据: `design.md:149-156`：第 6 步先把“亲和目标”写入 LRU，第 7 步才做 in-flight/429 的 least-loaded
  fallback，并明确“不改写粘性表”。
- 失败场景: 新 session 首次请求 rendezvous 到副本 A；A 达到 `max_inflight_per_replica` 或处于 429 软避让，
  fallback 到 B 并成功生成，前缀实际缓存在 B；但粘性表仍记录 A。下一轮 A 已不忙，粘性命中 A，而 A 上
  没有该 session 的 KV，尾部前缀全 miss，并可能长期把 session 钉在错误副本。这个错误在低并发顺序
  workload 下不可见，但在 C 的 workflow 并发场景或 router 负载兜底启用时会出现。
- 要求修复: 对“尚无粘性条目的新 session”，只有实际被选中并成功返回的副本才写入粘性表；或当首次请求
  发生 load fallback 时先不写，等该 session 的首个成功响应所在副本确定后再记录。补充 fake 副本测试：
  A 超限 → 首轮落 B → 次轮必须回 B。

### F6 [medium] benchmark 要求 random 臂，但 router 的 policy 枚举没有 random

- 证据: `design.md:384-388` 的 CLI/配置只有 `--policy round_robin|prefix_affinity`；`design.md:326-329`
  与 `proposal.md:72`、`tasks.md:77-80` 都要求 `random`（seeded uniform）作为第三臂。
- 失败场景: harness 无法按设计启动 random 臂；实现者只能在 router 里偷偷加未设计的策略，或让 random 臂
  名不副实（例如无 header 的 prefix_affinity 实际退化为 RR）。random baseline 是设计 R5 用来区分
  “RR 特有问题”与“无亲和的一般问题”的关键，缺了就削弱主结论。
- 要求修复: 在 `RouterConfig`/CLI 增加 `random` 策略与 `--random-seed`，并加单测（固定 seed 可复现、
  不写粘性表、与 RR/affinity 的决策序列可区分）；或在设计中明确 random 由 benchmark 侧独立实现并给出
  等价性测试。同步更新 proposal/design 的接口表与 `docs/router.md`。

### F7 [medium] benchmark workload 让负载兜底完全失效，且 affinity/RR 两臂的副本资源不对等

- 证据: `design.md:153-156`（`max_inflight_per_replica` 默认 8）、`design.md:172-177`（同 prefix-group
  热点“2 副本时可能 4/0”）、`design.md:320-329`（4 个 session 并发、所有 session 共享同一 128-token
  system/tools）、`design.md:336-343`（TTFT/p99 作为次指标）。
- 失败场景: 4 个 session 的 prefix-group 完全相同，prefix_affinity 的 rendezvous 把它们全部送到同一副本
  （24/0 份额）；总并发 4 < in-flight 上限 8，所以负载兜底一次都不会触发。affinity 臂实际只用 1 个副本
  的 2 个核，RR 臂用 2 个副本的 4 个核。此时 TTFT/p99 的跨臂比较混合了“缓存亲和”和“可用算力减半”两个
  变量，报告若按原计划只解释“机制指标优先”仍不足以支撑公平性结论；同时 design 声称验证的
  “避免同 prefix-group 热点压垮单副本”在该 workload 下完全未被测量。
- 要求修复: 二选一并写清楚：(a) 增加一个触发兜底的配置/负载（例如 8-16 并发或把 `max_inflight_per_replica`
  调到 2–4，并单列 fallback 指标），使 affinity 臂的 24/0 被打破；(b) 至少设计一个
  “2 prefix-group × 2 session”的混合 workload，让副本份额不退化到 24/0。无论哪种，报告必须逐臂给出
  每副本请求份额、总并发、有效核数，并明确 p99 不是容量归一化后的比较。另需在每臂启动后等待
  **router 自身** `/ready`（不只是副本 `/ready`），否则首批请求可能因 health 状态仍是 starting 而 503。

### F8 [medium] 并发 session 下“每请求后 scrape 相关副本”无法归因到 per-session/per-turn 命中

- 证据: `design.md:332-339`（主指标含“每 session 后几轮的尾部命中比例”，harness 每请求后 scrape
  “相关副本”并记录 per-turn delta）；`tasks.md:81-83`（每请求后 scrape 副本 `/metrics`）。
- 失败场景: 4 个 session 并发时，session S 的某轮返回后，scrape 到的 `prefix_cache_hit_tokens_total` /
  `prompt_tokens_total` 增量包含同一窗口内其他 session 完成的请求；无法把增量归到 S 的该轮。即使 harness
  知道 S 被路由到哪个副本，其他 session 的完成事件也会混入。更糟的是，“相关副本”需要
  session→replica 的实时映射，而 router 只暴露聚合计数（`session_map_entries` 是 gauge）和日志，没有
  给 harness 的机器可读路由决策接口。
- 要求修复: 明确定义可测量的口径：(a) 主指标为整臂聚合命中比例 + 每副本份额（可测）；(b) 若坚持 per-session
  尾部命中，则把该子实验串行化（一次只跑一个 session），或新增请求级 cached-token 暴露（例如 NanoServe
  usage 增加 cache hit token、router 增加按 `x-request-id` 的决策查询/结构化日志并让 harness 解析）；
  (c) 把命中 token 拆成“共享 system/tools 前缀命中”和“session 尾部命中”，否则无法证明设计声称的
  “尾部增长才是 affinity 主要收益”。同步修改 tasks 的 scrape 描述。

### F9 [medium] 钉核方案无效：`--num-threads` 默认 4 会覆盖 OMP/MKL=2

- 证据: `design.md:314-315`（`taskset -c 0,1` / `-c 2,3`，`OMP_NUM_THREADS=2`、`MKL_NUM_THREADS=2`；
  任务 `tasks.md:77-80` 也只写了这些）；对照 `nanoserve/server.py:731`（`--num-threads` 默认 4）与
  `server.py:756`（`torch.set_num_threads(max(1, args.num_threads))`）。
- 失败场景: 副本各自被限制到 2 个核，但 torch intra-op 仍是 4 线程，两个副本 8 个计算线程在 4 个核上
  超卖；再叠加 router/driver，CPU 噪声和排队抖动会污染 TTFT/ITL 结果，所谓“钉核 + 2 线程”的公平性
  前提不成立，3 次重复也难以收敛。
- 要求修复: benchmark 启动副本命令必须显式 `--num-threads 2`（或让 server 尊重 `OMP_NUM_THREADS`/
  根据 affinity 推导），并在报告/JSON 中记录实际 `torch.get_num_threads()` 与 taskset 结果；`tasks.md`
  同步补该参数。

### F10 [medium] 预读阶段（StreamingResponse 创建前）没有断开检测，取消传播存在空窗

- 证据: `design.md:215-222`（预读最多 30 s / 64 KiB，然后才返回 `StreamingResponse`）、
  `design.md:234-236`（断开处理只描述“ASGI 取消响应任务 → 生成器 finally”）。
- 失败场景: 客户端在预读期间断开（尤其 chat 的 role chunk 很快到达、但首 content 因排队迟迟不来时）。
  此时还没有 `StreamingResponse` 生成器，Starlette/uvicorn 不会自动取消尚未开始发送响应的 handler；
  handler 继续等待上游，NanoServe 继续生成并占用 KV，直到 router 的 30 s 预读超时或上游完成。设计与
  Q5/R6 的“客户端断开即关上游并释放 KV”在预读窗口内不成立，取消测试也只覆盖“流已开始后断开”。
- 要求修复: 预读循环内周期检查 `await request.is_disconnected()`，为真时 `aclose()` 上游并立即返回；
  加一个“预读阶段断开”的集成测试（断言上游 `active_requests` 回 0 / aborted 计数增加）。若改用 F3 的
  自定义 response，则断开检测放在 response 的预读阶段。

### F11 [minor] router 会通过 `nanoserve/__init__` 间接 import torch，内存预算与启动成本被低估

- 证据: `nanoserve/__init__.py:12-16` 导入 `engine`/`sampling`；`nanoserve/engine.py:20` 与
  `nanoserve/sampling.py:10` 导入 torch；设计 `design.md:29-30`、`:311-313` 预计 router <150 MB。
  本机实测 `import nanoserve` 峰值 RSS ≈ 227 MB（含 torch 2.15 CPU）。
- 失败场景: 资源仍够（2×282 MB 副本 + 227 MB router + driver < 1.5 GB），但报告的“router <150 MB”
  与启动时间不实；若未来把 router 单独部署到更小内存或希望不依赖 torch，会被包初始化阻塞。
- 要求修复: 更新设计/报告的内存数字；可选项是把 `nanoserve/__init__.py` 改为懒导入，或明确 router
  仍需 torch（因为 nanoserve 是基础依赖）。

### F12 [minor] prefix-group canonical 顺序未在 spec delta 中固定，且 `cache=True` 包含非 static 的 MemoryIndex

- 证据: `design.md:105-119` 与 `specs/configuration/spec.md:13-17` 只规定了 JSON canonical 与
  tools 顺序，没有规定多个 system 消息/多个 block 的遍历顺序、空块处理、UTF-8 编码边界；另
  `agent/context/sources.py:285-290` 的 `MemoryIndexSource` 标记 `cacheable=True` 但明确“每轮重渲染
  （非 static）”。
- 失败场景: A/B/C 三个实现若一个按消息顺序、一个把 block 文本排序后哈希，同一 model/tools/cacheable
  blocks 会得到不同 prefix-group，router 把同一逻辑前缀拆到不同副本；MemoryIndex 在会话中变化时
  prefix-group 也会变，因此“同一 session 的连续两轮 prefix-group 相同”并不总成立（会话粘性表兜住了，
  但无 session-id 的 stateless 客户端会中途换副本）。
- 要求修复: 在 configuration delta 中固定遍历顺序（消息顺序 → block 顺序）、空块与编码规则，并给出
  A/D 共享的测试向量；文档明确“prefix-group 只保证在 cacheable 输入不变时稳定，session 级稳定由
  sticky 表保证”。

### F13 [minor] 非流式请求复用 30 s first-byte 超时，与 NanoServe 300 s 生成预算不匹配

- 证据: `design.md:199`（first-byte 超时 30 s，可重试）；`nanoserve/server.py:739`
  （`--request-timeout-s` 默认 300）。
- 失败场景: 真实模型/长生成（非流式）耗时超过 30 s 时，router 会先超时、重试一次、再失败；而 NanoServe
  本身允许 300 s。tiny 基准看不出来，但作为“通用 OpenAI-compatible gateway”的原型边界会误导使用方。
- 要求修复: 为非流式响应单独定义 `non_stream_timeout_s`（默认接近 NanoServe 预算），或明确非流式只保证
  短生成并写入边界。

### F14 [minor] `starting` 状态没有超时/失败预算，永久坏副本不会进入 unhealthy

- 证据: `design.md:248-258`：`starting` 期失败不计入摘除，只有成功才转 `healthy`；没有从 `starting`
  转 `unhealthy` 的超时。
- 失败场景: 一个副本因配置错误永远启动不了；router 永远停在 `starting`，`/ready` 一直 503（如果它是唯一
  副本），`replica_healthy=0` 之外没有明确的失败计数/日志；排障困难。
- 要求修复: 给 `starting` 增加 `startup_timeout_s`（例如 120 s），超时转 `unhealthy` 并记录原因；或至少
  在 metrics/log 中区分 `starting` 与 `unhealthy`。

### F15 [nit] `x-request-id` 在“默认关闭”场景是否发送未说清

- 证据: `design.md:138-139`（`OpenAILLM` 在每次逻辑请求入口生成 `x-request-id`）与
  `specs/configuration/spec.md:32-37`（默认关闭时 request body 与 headers 与改动前一致）。
- 失败场景: 实现者可能把 `x-request-id` 实现为无条件发送，导致默认关闭时请求字节/头变化，违反 spec
  场景；tasks 4.4 的测试意图是“关闭时无新 header”，但 design 文字没有把它归入 metadata 开关。
- 要求修复: 明确 `x-request-id` 只在 `serving.metadata_headers=true` 时生成/发送（或单独开关），并在
  design 与 spec 中保持一致。

### F16 [nit] “asterwynd coding session”用户故事与 NanoServe chat 能力边界需显式对齐

- 证据: `proposal.md:234-240` 用户故事声称多轮 coding session 可落到同一 NanoServe 副本；
  `design.md:53` 只把“真实全链路 replay”列为 Non-Goal；但 NanoServe 的 `ChatMessage` 只有
  string content 且 `extra="ignore"`（`nanoserve/server.py:69-71`、`:74-75`），chat template 还会把
  role/content 拍平成文本（`nanoserve/tokenizer.py:39-44`），top-level `tools` 被忽略。
- 失败场景: 读者会把“base_url 指向 router”理解为真实 asterwynd tool-calling 会话已被支持；实际
  Asterwynd 的 tool_calls/tool role 在 NanoServe 侧会被丢弃或拍平，D 的 E2E 只到 fake router，benchmark
  是 completion/chat 形状的文本负载。
- 要求修复: 在 proposal/design/README 的边界中明确“真实 asterwynd→NanoServe 的 tool-call 链路 deferred，
  原因是 NanoServe chat 不消费 tools/tool_calls”；用户故事改为“文本聊天/前缀形状的 agent 负载”，
  避免面试材料过度承诺。

## Verification

审阅对象：`c2a13d44 docs(openspec): 收敛 agentic-serving-route 修复验证 R2 的 F1/F8 partial`；
基线 `7d7c9a1d`（R2）。逐项重读更新后的 design/proposal/tasks/specs，并对照代码事实。结论：
R2 遗留的 2 项 medium（F1 提交语义、F8 W1 归因）均已解决；F1–F16 全部为已解决或明确 deferred，
无 medium+ 残余。以下为最终状态。

### 专项复核

1. **提交语义统一（F1）**：`design.md:231-245` 把提交点统一为“首个非空 content/tool_calls delta”；
   合法空完成（finish chunk 或 `[DONE]`）作为终止提交；`design.md:234-237` 明确 error chunk、
   上游 EOF、连接错误在首个语义 delta/合法终止前**不是提交点**，一律按可重试失败处理（≤2 次），
   attempts 用尽才返回错误。`design.md:264` 分类表新增“提交点前上游 EOF/连接断开 → 是”；
   `design.md:283-289` 预读 step 4 同时覆盖可重试 error 与提交前 EOF；`design.md:320-326` 区分
   提交前 retry 与提交后 raw passthrough + `upstream_truncated` 截断检测；`design.md:449-452`
   TTFT 仍是首个非空 content delta。tasks 1.5/2.1（`tasks.md:52-55`、`:64-69`）覆盖提交窗口、
   chat role→error；建议再补一条“completions error-first”用例（non-blocking）。
2. **W1 独立冷 arm（F8）**：`design.md:428-433` 将 W1 定义为独立 cold arm：2 prefix-group ×
   2 session × 1 轮 = 4 请求，每臂前重启副本并等副本/router `/ready`，臂前后分别 scrape；
   W1 不依赖 W2 round-1 barrier。`design.md:445-448` 明确 W1/W2 各自 cold arm 的差值只是
   聚合代理；`proposal.md:86-88`；`tasks.md:102-113` 要求 W1/W2/W3 每个 arm 独立冷启动、
   各自前后 scrape。W1 的指标因此可独立复现，per-session/per-turn 仍 deferred。

### Finding 最终状态

| Finding | 状态 | 证据与核对 | 备注 |
|---|---|---|---|
| F1 major：chat role chunk 后的错误重试 | **已解决** | `design.md:231-245` 统一提交点与 error/EOF 非提交；`design.md:264` 预提交 EOF 可重试；`design.md:283-289` 预读重试；`design.md:320-326` 提交后 raw/截断；`tasks.md:52-55`、`:64-69` | 仅余文字范围：表/需求中的“其余 4xx”应明确指 HTTP 状态响应；SSE error chunk 的 4xx code 按 4.1 仍应重试（NanoServe 实际仅发 429/500/504）。补一条 SSE 4xx code 测试即可，non-blocking |
| F2 major：TTFT 口径 | 已解决 | `design.md:449-452` 首个非空 content delta；`proposal.md:135-140`；`tasks.md:102-114` fake upstream role→delay→content | 无 |
| F3 medium：`httpx` 流归属 | 已解决 | `design.md:278-303` 手动 `client.send(stream=True)` + 生成器 `finally aclose()`；`tasks.md:65-75` | 无 |
| F4 medium：无 `[DONE]` 截断 | 已解决 | `design.md:337-343`、`:390-398`；`specs/observability/spec.md:11`、`:37-52`；`tasks.md:145-149` | 实现期保证 `_stream_events` 的 `[DONE]`/EOF 哨兵不改变 `anthropic_llm.py:467/:556` 消费者行为（minor） |
| F5 medium：新 session fallback 写错目标 | 已解决 | `design.md:190-215` 提交后写实际服务副本；新 session fallback 写 B；已有 session load fallback 不改写；`proposal.md:124-130`；`tasks.md:38-45` | 3.2 的“fallback 成功时修正”按 3.1 第 5 步/需求 6 理解为仅新 session（minor 措辞） |
| F6 medium：seeded random | 已解决 | `design.md:186-206`、`:489-494`；`proposal.md:121-123`；`tasks.md:38-60` | 无 |
| F7 medium：负载兜底/资源不对等 | 已解决 | `design.md:417-440` W2 2 prefix-group × 2 session、W3 contention；副本/router 双 `/ready`；份额/有效核数、p99 不容量归一化；`tasks.md:102-114` | W2 若仍 4/0 如实记录（已写） |
| F8 medium：并发下 per-turn 命中归因 | **已解决** | `design.md:428-433` W1 独立冷启动 arm（4 请求，独立 reset/scrape，不依赖 W2 round-1 barrier）；`design.md:445-448` W1/W2 各自 cold arm 聚合差值；`proposal.md:86-88`；`tasks.md:102-113` 每 arm 独立冷启/前后 scrape | W1/W2 差值仍是聚合代理；per-session/per-turn 与请求级 cached-token deferred（已写） |
| F9 medium：线程数覆盖 | 已解决 | `design.md:404-407`、`:456-458`；`tasks.md:102-114`；`server.py:731`、`:756` | 无 |
| F10 medium：预读阶段断开 | 已解决 | `design.md:283-289`、`:321-326` 预读 `is_disconnected` + `aclose`；`tasks.md:77-79` | 阻断式 `aiter_raw` 下最晚在下一事件/30 s 检测；窗口已从 300 s 收敛，non-blocking |
| F11 minor：router torch RSS | 已解决/已 deferred | `design.md:39-45`、`:401-403`、`:537`；`proposal.md:179-180` | torch-free/懒加载 deferred |
| F12 minor：prefix-group 顺序/MemoryIndex | 已解决 | `design.md:143-161`；`specs/configuration/spec.md:17-27`、`:71-76`；向量 `54883da87ef08266` 复算一致 | 无 |
| F13 minor：非流式超时 | 已解决 | `design.md:244-246`、`:265`；`proposal.md:135-136` | 无 |
| F14 minor：starting 无超时 | 已解决 | `design.md:330-334`；`proposal.md:144-147`；`tasks.md:46-51` | 无 |
| F15 nit：x-request-id 默认关闭 | 已解决 | `design.md:114`、`:175-178`；`specs/configuration/spec.md:42-48`；`tasks.md:134-137` | 无 |
| F16 nit：tool-call 链路边界 | 已解决 | `design.md:73-74`、`:533-534`；`proposal.md:172-174`、`:286-288`；`tasks.md:164-166` | 无 |

### 回归确认

- F2–F7、F9–F10 在 c2a13d44 中未被削弱：TTFT 首个 content delta、`client.send(stream=True)` 所有权、
  无 `[DONE]` 截断、实际目标粘性、seeded random、W2/W3 份额与线程数记录均保留。
- F11–F16 仍为已解决或明确 deferred；specs 未回退。
- 仅剩 non-blocking 文字/实现注记：F1 的“其余 4xx”范围、F4 的 Anthropic 哨兵兼容、F5 的
  3.2 措辞、F10 的阻断式读取检测延迟。均不构成 medium+。

## Verdict

`PASS` — 无 blocker/major/medium 残余。R2 的 F1（提交语义）与 F8（W1 独立冷 arm）两项 partial
已在 `c2a13d44` 收敛；F1–F16 全部为已解决或明确 deferred。允许进入实现，实现期按 tasks 补齐
F1 的 SSE 4xx code 测试、F4 的 Anthropic 兼容注记、F5 措辞与 F10 的断开检测边界即可。


## 边界

今晚（04:00 检查点）必须显式 deferred 的内容：

- **真实 asterwynd→NanoServe 全链路**：NanoServe chat 不消费 tools/tool_calls 且会拍平 chat roles，
  D 只保留 fake router E2E + 文本形状的 tiny 副本冒烟；tool-call 的真实 agent 链路归 A/B/后续。
- **mid-stream 透明重试/续传**：只保证 mid-stream error/截断被识别为失败（F4），不做自动重试。
- **per-session/per-turn 尾部命中归因**：今晚只报告整臂聚合命中比例 + 每副本份额 + 共享前缀/尾部
  拆分的聚合值；串行 tail 子实验或请求级 cached-token 暴露留到后续。
- **精确 cache 感知**：不订阅引擎 KV 事件、不做跨副本 KV 传输/全局索引、不做动态权重/一致性哈希迁移。
- **生产级网关**：TLS/OAuth/多租户/认证计费/多 worker/粘性表持久化全部不做；router 明确单进程单
  worker。
- **B/C 语义**：prefix-epoch/compaction、priority/deadline/workflow 调度只透传，不在 D 解释。
- **真实模型/GPU/统计显著性**：只做 tiny CPU-only 相对机制对比；不下载大模型、不声称统计显著。
- **benchmark 降级**（若时间不足，按设计 04:00 列表）：per-turn scrape 降为每臂聚合，保留 random
  臂、每副本份额与主命中指标；真实 tiny 集成可降为手动 smoke，但 fake 副本的 SSE/重试/取消测试不可砍。
