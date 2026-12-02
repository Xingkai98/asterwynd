# Grill 设计审阅：agentic-serving-route（D）

## Reviewer

- run id: `grill-agentic-serving-route-2026-12-03`
- 时间: 2026-12-03 01:55 CST（UTC+8）
- 角色: 独立零记忆设计 grill；未参与 brief / 计划撰写
- 输入: `/root/agentic-serving-plan.md`、`/root/agentic-serving-issues/route.md`、asterwynd 运行时与 subagent 代码、nanoserve 源码/测试/README、现有 configuration/observability/benchmark specs
- 方法: 逐条核对计划假设与代码事实；在本机启动 2 个 tiny NanoServe 副本做可行性/前缀命中/TTFT 冒烟（测量值见正文，进程已清理）；就仍有取舍的点给出推荐答案
- 预授权: 用户已按计划预授权 grill 不停轮、按推荐答案收敛（2026-12-03，原话见 `## User Confirmation`）

## Confirmed Decisions

- **决策**: D1｜数据面可以是纯反向代理，不需要改 NanoServe 的生成/SSE 路径；理由: NanoServe 已提供 `/v1/completions` 与 `/v1/chat/completions` 的流式/非流式实现，流式统一为 `text/event-stream` + `data:` + `[DONE]`；router 只需按字节转发，不必理解 KV/调度；来源: nanoserve:server.py:483-543; nanoserve:server.py:575-638

- **决策**: D2｜流式错误发生在 HTTP 200 的 SSE 体内，router 不能只看 HTTP 状态码；理由: 请求超时、队列满、内部异常都在 `_text_events` 内被转成 SSE `{"error": ...}`，再补 `[DONE]`，HTTP 状态仍是 200。因此“首个 SSE 事件前可重试、首个事件后不可透明重试”必须成为明确语义；来源: nanoserve:server.py:501-512; nanoserve:server.py:598-609

- **决策**: D3｜前缀命中收益已有现成、按副本可加的指标，不需要先改引擎；理由: `nanoserve_prefix_cache_hit_tokens_total` 与 `prompt_tokens_total` 已存在，`/stats` 也内嵌 `metrics.snapshot()`（含 `prefix_cache_hit_tokens` / `prompt_tokens`）。对比实验可直接按副本求和算命中率；来源: nanoserve:metrics.py:93-97; nanoserve:metrics.py:192-193; nanoserve:engine.py:377-388

- **决策**: D4｜引擎侧 prefix hash 是 token 级、进程内的链式 hash，router 在选副本前拿不到；理由: 块管理器用 token id 的 blake2b 链式 hash（`H_i = hash(H_{i-1}, block_tokens)`）做进程内前缀匹配；它既不在 HTTP 响应里，也要求先完成 tokenization。router 的亲和 key 只能是客户端在 tokenization 前算出的“路由标签”，不能与引擎 block hash 等同，也不应要求相等；来源: nanoserve:block_manager.py:12-13; nanoserve:block_manager.py:86-88; nanoserve:block_manager.py:95-126

- **决策**: D5｜asterwynd 当前没有任何 session/prefix metadata 透传，D 必须新增；理由: `OpenAILLM` 的请求体只有 `model`、`messages`、`tools` 和流式 `stream_options`；`chat()` / `stream_chat()` 签名也没有 metadata 参数。因此“asterwynd base_url 指向 router 就自动带 session/prefix”不成立，需要 additive 透传；来源: asterwynd:agent/openai_llm.py:43-49; asterwynd:agent/openai_llm.py:175-180; asterwynd:agent/openai_llm.py:29-34

- **决策**: D6｜base_url 已可通过环境变量指向 router，配置层无需改动；理由: OpenAI provider 读取 `OPENAI_BASE_URL` 并直接传给 `OpenAILLM`；D 的 asterwynd 侧可以只做 metadata 透传和端到端测试，不需要新增 yaml 字段；来源: asterwynd:agent/main.py:126-127

- **决策**: D7｜并发子 agent 共享同一个 LLM 实例，metadata 不能存成 LLM 对象字段；理由: 子 agent loop 构造时传入 `llm=self.llm`（manager 级共享实例）；foreach 用 `asyncio.gather` 并发跑多个 run。若把 `session_id`/`prefix_group` 存到 `llm` 属性上，并发请求会互相覆盖。必须走每次调用的参数或 contextvar；来源: asterwynd:agent/subagent/manager.py:1315; asterwynd:agent/subagent/scheduler.py:1963

- **决策**: D8｜现有 `/health`、`/ready` 是静态 200，不能证明引擎线程还活着；理由: `/health` 与 `/ready` 只返回常量；引擎线程在 `step()` 异常时会自行 `_stop.set()` 退出，HTTP 服务仍继续应答。router 若以 200 作为健康判据，会把请求送进“HTTP 活着但不再生成”的副本；来源: nanoserve:server.py:441-448; nanoserve:async_engine.py:55-63

- **决策**: D9｜NanoServe 的 HTTP 延迟直方图不是 TTFT；理由: `nanoserve_http_request_seconds` 对 streaming 请求只测到响应头返回；若拿它当 TTFT，会系统性低估。TTFT 必须在 replay driver / router 的首个 SSE `data:` 处测；来源: nanoserve:metrics.py:154-160

- **决策**: D10｜2 个 tiny 副本 + 独立 router 在本机资源上可行，最小 demo 不需要真实模型；理由: 本 review 实测：两个 `--tiny` 副本各约 282 MB RSS、约 20 s 就绪、每个 12 线程；tiny 配置是 4 层、hidden 128、GQA、vocab 256，权重与 KV 都可忽略。router 作为独立 Python 进程量级远小于副本，4 vCPU / 7.4 GB 足够；来源: nanoserve:testing.py:15-30; nanoserve-repo/README.md:28; 实测（本 review 运行：两个 `python -m nanoserve.server --tiny` 进程 RSS 282128/282008 KB）

- **决策**: D11｜round-robin 并非“必然低命中”；单轮共享前缀会被两个副本各自缓存；理由: 实测同一个 162-token prompt：副本 1 第二次请求命中 160 tokens；副本 2 第一次 0、第二次同样命中 160。也就是说，只要 workload 是“共享 system prompt 的独立单轮请求”，RR 在预热后每个副本都能命中共享前缀。亲和路由的真实收益主要来自**每个 session 持续增长的会话尾部**，以及避免同一前缀在多个副本重复占 KV；来源: 实测（本 review 运行，副本 2 两次请求后 `prefix_cache_hit_tokens_total` 从 0 → 160）; nanoserve:block_manager.py:12-21

## Open Questions

- **Q1**: router 放在 nanoserve 仓库还是 asterwynd？是否等 A 的 metadata 接口？

  **场景**：D 的 worktree 当前基于 `master@ac3d4648`，`openspec/changes/` 下没有 `agentic-serving-bench`；但计划要求 B/C/D 从 A 分支创建并复用 A 定义的 metadata 接口。如果 D 等 A，今晚无法产出可运行原型；如果把 router 放 asterwynd，则它只能服务 asterwynd，nanoserve issue 里的“OpenAI-compatible gateway”叙事落空，而且以后其他客户端无法复用。

  **推荐**：router 放 nanoserve 仓库，作为 `nanoserve router` 独立进程/模块，不 import asterwynd；asterwynd 只改 `OPENAI_BASE_URL` + 请求头透传。不要在 D 里等待 A：D 自行定义最小 header 契约（`x-asterwynd-session-id`、`x-asterwynd-prefix-group`、沿用 `x-request-id`），A 实现 trace 时消费同一组 header；若 A 后来定义 body metadata，router 可同时接受、header 优先。nanoserve 主依赖需补 `httpx`（当前只在 dev extras）。
  来源: /root/agentic-serving-plan.md:26-29; /root/agentic-serving-plan.md:86-91; nanoserve-repo/pyproject.toml:11-23

- **Q2**: 亲和 key 用 prefix hash 还是 session id？在 tokenization 前哪个稳定可用？

  **场景**：一个 6 轮 coding session：第 1 轮 prompt 200 tokens，第 6 轮约 1200 tokens，其中 system+tools 稳定前缀 128 tokens，会话尾部每轮增长。若按完整 prompt hash 路由，每轮 key 都变，6 轮可能落在不同副本，会话尾部前缀每轮都 miss；若只按 session id，6 轮稳定在同一副本，但两个不同 session 即使 system+tools 完全相同也不会共享那 128 tokens；若只按 system+tools hash，所有同配置 session 都被打到同一副本，2 副本时直接热点。

  **推荐**：采用两层 key，且都在客户端 tokenization 前计算：
  1. `x-prefix-group` = `sha256(canonical(model) + canonical(tools JSON) + 仅 cache=True 的 system TextBlock 文本)` 的前 16 hex。它是路由标签，不要求等于引擎 block hash；`ContextBuilder` 已保证 P0/P1/P2 稳定前缀逐字节一致，且 tools 顺序按代码固定。
     > 历史注记（2026-12-03）：A 契约落地后 prefix-group 统一为 `StablePrefixPlan` 的
     > `sha256:<64 hex>`，不再使用 16 hex；现行定义见 `design.md` Decision 2.2。本记录保留
     > 当时 grill 结论原貌。
  2. 新 session 用 `prefix-group` 做 rendezvous hash 选副本，并写入有界 LRU（如 4096）的 `session_id → replica` 粘性表；已有 session 优先粘性表；无 session 且无 prefix group 时 round-robin。
  3. 禁止使用 Python 内置 `hash()`（带随机盐）；用 sha256/blake2b，并在副本集合变化时用 rendezvous 减少迁移。
  4. 子 agent 的 `session_id` 是 `subagent_id`（进程内、非持久），跨 spawn 不稳定；因此子 agent 主要靠 prefix-group，且同一 run 内多轮仍因 prefix-group 稳定而粘住。
  来源: asterwynd:agent/context/builder.py:75-79; asterwynd:agent/loop.py:1695-1707; asterwynd:agent/message.py:30-34; asterwynd:agent/subagent/manager.py:1214; asterwynd:agent/subagent/manager.py:1331

- **Q3**: fallback / retry 的边界到底是什么？

  **场景**：affinity 选中副本 A。情况 a：A 连接拒绝；情况 b：A 返回 HTTP 429（队列满）；情况 c：A 已返回 200 并吐出 3 个 SSE chunk 后引擎异常；情况 d：A 的第一个 SSE 事件就是 `{"error": "request timed out", "status": 504}`。若 c/d 也重试，客户端会看到重复文本；若 a/b 不重试，一个副本抖动就放大成用户错误。

  **推荐**：
  - 只在**尚未向客户端写出任何字节**时重试；最多 2 次尝试（首次 + 1 次 fallback）。
  - 可重试：连接错误、连接超时、HTTP 429、502/503/504，以及“首个 SSE 事件是 error”的 d；不可重试：其余 4xx（400/401/403/404/413）。
  - 重试必须打破原亲和并临时把 A 标 unhealthy（如 30 s），避免后续请求继续撞 A；fallback 目标用“排除 A 后的 least-loaded / round-robin”。
  - 首个事件前需要预读：在返回 `StreamingResponse` 之前先 `await` 上游第一条 `data:`；若是 error 事件则关闭上游并重试，否则把已读事件 + 剩余流一起下传。这样不会在状态码已提交后才发现不可重试。
  - 已开始流式后失败（c）：不透明重试；向客户端发标准 error chunk + `[DONE]` 并关闭。非流式请求可安全重试一次（无副作用），但仍要保留 body 以便重放。
  - 请求体只读一次进内存（chat body 很小），重试时复用；不要依赖 `request.stream()` 二次读取。
  来源: nanoserve:server.py:275-287; nanoserve:server.py:430-438; nanoserve:server.py:501-512; asterwynd:agent/openai_llm.py:195-203

- **Q4**: 健康检查是否足够？router 该探什么、失败几次摘除？

  **场景**：副本 A 的 engine 线程因一次 `step()` 异常退出（`_stop.set()`），但 uvicorn 仍在，`/health` 与 `/ready` 都返回 200。router 继续按亲和把 30% 流量发给 A，所有请求都卡到 300 s 超时。另一个场景是模型 20 s 启动期：router 先起来，过早把 503/连接拒绝当成永久故障。

  **推荐**：
  - 主动探测：每 1–2 s `GET /health`，连接/读取超时 300–500 ms；连续 2 次失败才摘除，1 次成功即恢复；启动期允许 `starting` 状态（不以失败计）。
  - 被动熔断：连接错误、5xx、首字节超时计入失败；429 只作为过载信号，不摘除。
  - 不建议用“发一个 max_tokens=1 的推理探针”做健康检查：会污染前缀缓存与指标，且放大小模型抖动。
  - D 内对 NanoServe 做一个小改动：`/ready` 在 engine 线程不存活或未 running 时返回 503（`/health` 保持 liveness 语义）。否则健康检查只能测到“HTTP 进程还活着”，无法覆盖 D8。
  来源: nanoserve:server.py:441-448; nanoserve:async_engine.py:55-63; nanoserve:config.py:87

- **Q5**: 流式 SSE 如何代理？客户端断开/上游中断如何传播？

  **场景**：客户端在收到第 3 个 chunk 后关闭连接；router 若已把上游响应读进缓冲或忘记关闭，NanoServe 会继续 decode 到 300 s 超时，KV block 一直被占。另一个场景：上游在第 5 个 chunk 后发 `{"error": ...}` + `[DONE]`；asterwynd 的 `_stream_chat_impl` 对 `choices=[]` 且无 usage 的 chunk 直接 `continue`，会把它当成正常空回复。

  **推荐**：
  - 用 `httpx.AsyncClient.stream("POST", ...)` + `StreamingResponse`，`aiter_raw()` 原样转发字节；不解析、不重编码 JSON，保留 `[DONE]`、usage chunk、role chunk。
  - 保留 `Content-Type: text/event-stream`，去掉 hop-by-hop 头与 `Content-Length`，补 `Cache-Control: no-cache`、`X-Accel-Buffering: no`。
  - 生成器用 `async with` 持有上游流，`finally` 里 `aclose()`；同时检查 `await request.is_disconnected()`，断开时取消转发任务。下游断开必须让上游连接关闭，从而触发 `AsyncLLMEngine.generate` 的 `finally: engine.abort(seq_id)`。
  - 测试必须断言：客户端提前断开后，上游 `/stats` 的 `active_requests` 回到 0，`nanoserve_requests_total{status="aborted"}` 增加；不能只测“连接断了不报错”。
  - 上游中途错误：router 原样转发该 error chunk + `[DONE]`；asterwynd 侧至少把 `data["error"]` 识别为失败（当前会静默忽略）。若不想扩大 D 的 asterwynd 改动，就明确写“mid-stream 错误只透传、由调用方处理”，但不能让 router 假装成功。
  - 超时建议：connect 2 s、首字节 30 s（可配置）、chunk 间 idle 120 s；总时长不超过 NanoServe 的 `request_timeout_s=300`。
  来源: nanoserve:server.py:493-543; nanoserve:async_engine.py:106-110; asterwynd:agent/openai_llm.py:194-203; asterwynd:agent/llm.py:174-203

- **Q6**: 2 个副本 + router 的资源约束是什么？最小可信 demo 怎么做？

  **场景**：4 vCPU / 7.4 GB / 无 GPU。若两个副本各用默认线程数，CPU 会超卖；若用 tiny 随机模型，冷/热前缀的 TTFT 差异可能被进程调度噪声淹没（本 review 实测 162-token prompt：cold 107–176 ms、warm 100–132 ms，基本重叠），此时若只看 TTFT 会得出“亲和没用”的错误结论。

  **推荐**：
  - 资源：两个 tiny 副本实测各约 282 MB RSS，合计 <0.6 GB；router 预计 <150 MB；剩余内存充足。CPU 必须显式钉核：副本 1 `taskset -c 0,1`、副本 2 `taskset -c 2,3`，并设 `OMP_NUM_THREADS=2`、`MKL_NUM_THREADS=2`；router 与 replay driver 共享剩余时间片，报告里注明。若做真实模型（SmolLM-135M），权重+KV 约 1 GB/副本，2 副本仍可行，但 4 tok/s 量级会让实验变长，非必需。
  - 最小可信 demo（不依赖 A、不依赖 asterwynd）：tiny 模型、2 副本、2 种 policy（round-robin vs affinity）、4 个 session × 6 轮；每轮 prompt = 128-token 共享 system/tools + 每 session 独有的、约 96 tokens/轮递增的会话历史；`max_tokens=8`、`temperature=0`、固定 seed；每 arm 24 请求、3 次重复取中位；每个 arm 前重启两副本保证冷缓存。
  - 主指标：`prefix_cache_hit_tokens_total / prompt_tokens_total`（按副本求和）与每 session 尾部命中；次指标：客户端首 SSE 字节 TTFT p50/p99、e2e、每副本请求份额（公平性）、错误/重试数。TTFT 在 tiny 模型上允许“无显著差异”，报告必须解释机制指标才是主证据；真实模型 TTFT 作为可选边界。
  - 必须增加 random baseline：2 副本下严格 RR 会让同一 session 的相邻轮次必然落到另一个副本，这是 RR 的最坏排列；random 能区分“RR 特有问题”与“无亲和的一般问题”。
  来源: 实测（本 review：两副本 RSS 282 MB、就绪约 20 s）; nanoserve:testing.py:15-30; nanoserve-repo/README.md:32; nanoserve-repo/README.md:37; nanoserve-repo/README.md:39; nanoserve:config.py:18-25

- **Q7**: router 与副本的 metrics 怎么分工，才能支撑 RR vs affinity 结论？

  **场景**：两个副本各自暴露同名 `nanoserve_*` 指标；若 router 直接把两个 `/metrics` 文本拼接或把两个 `CollectorRegistry` 合并，同名 metric 会冲突/重复。若用 `/stats`，配置了 API key 时还需要额外凭据。若用 `nanoserve_http_request_seconds` 当 TTFT，会得到错误结论（见 D9）。

  **推荐**：
  - router 自己暴露 `nanoserve_router_*`：`requests_total{replica,status,policy}`、`affinity_decisions_total{key_type,result}`、`retries_total{reason}`、`fallbacks_total{reason}`、`upstream_first_byte_seconds{replica}`、`inflight{replica}`、`replica_healthy{replica}`。不要复用 `nanoserve_*` 前缀。
  - 对比实验的命中率由 benchmark harness 在每 arm 前后分别 scrape 每个副本的 `/metrics`，对 `prefix_cache_hit_tokens_total` 与 `prompt_tokens_total` 求差再汇总；不经过 router 聚合，避免口径混淆。
  - 透传 `x-request-id`（NanoServe 已支持从请求头继承），router 日志与副本日志可按同 id 关联；router 生成 ID 时不要覆盖客户端已有值。
  - 客户端 TTFT 由 replay driver 在首个 SSE `data:` 处测量；router 的 `upstream_first_byte_seconds` 只用于定位“router→副本”段，不替代端到端 TTFT。
  - 报告遵守 benchmark spec 的小样本口径：N=3、中位数/范围、CPU-only、不声称统计显著或 kernel 收益。
  来源: nanoserve:server.py:215; nanoserve:metrics.py:93-97; nanoserve:metrics.py:154-160; asterwynd:openspec/specs/benchmark/spec.md:471; asterwynd:openspec/specs/benchmark/spec.md:497

- **Q8**: 如果 D 只做原型，砍什么、保什么？

  **场景**：夜间 04:00 检查点要求 C/D 未收敛时冻结为 design + 可运行原型；D 若追求生产级网关（动态负载、TLS、跨副本 KV、持久状态、完整 auth）会拖垮 A/B。

  **推荐**：
  - 砍：跨副本 KV 传输（本就是非目标）、动态权重/一致性哈希迁移、TLS 终止与 OAuth、多模型/多租户、持久化路由状态、mid-stream 透明重试、asterwynd 的真实全链路 benchmark（用 fake 副本端到端即可）、真实 SmolLM 大规模跑分。
  - 保：`/v1/*` 通用反向代理（含 `/v1/models`）、round-robin + affinity 两策略、session 粘性、prefix-group、HTTP/连接错误与 429 的 fallback、首事件错误检测、健康检查/熔断、SSE 原样转发、客户端断开取消、router 自有 metrics、单测/集成测试（fake 副本 + 真 tiny 副本各一组）。
  - asterwynd 侧只保：header 透传（root session id + prefix group）、`OPENAI_BASE_URL` 指向 router 的 fake E2E、SSE error chunk 至少不被静默吞掉（可只加日志/异常，不扩 UI）。
  - 文档明确“CPU-only、2 副本同机、tiny/随机权重、非生产 HA”，与 README 的边界口径一致。
  来源: /root/agentic-serving-plan.md:75-82; /root/agentic-serving-plan.md:120-125; nanoserve-repo/README.md:39; asterwynd:openspec/specs/benchmark/spec.md:497

## User Confirmation

- **Q1**: 用户答复：采用推荐答案——router 放 nanoserve 仓库、独立进程、不等待 A，D 先定义 header 契约。用户预授权：按推荐答案收敛（2026-12-03，用户原话“按你推荐就行”）；确认时间: 2026-12-03
- **Q2**: 用户答复：采用推荐答案——prefix-group（客户端 sha256，tokenization 前）+ session 粘性表，禁止 Python 内置 hash；子 agent 以 prefix-group 为主。用户预授权：按推荐答案收敛（2026-12-03，用户原话“按你推荐就行”）；确认时间: 2026-12-03
- **Q3**: 用户答复：采用推荐答案——只在未写出任何字节前重试，最多 2 次尝试，429/5xx/连接错误可重试，首事件 error 可重试，流中错误不重试；重试打破亲和并熔断原副本。用户预授权：按推荐答案收敛（2026-12-03，用户原话“按你推荐就行”）；确认时间: 2026-12-03
- **Q4**: 用户答复：采用推荐答案——主动 `/health` 探测 + 被动熔断，连续 2 次失败摘除；D 内给 NanoServe `/ready` 补 engine liveness。用户预授权：按推荐答案收敛（2026-12-03，用户原话“按你推荐就行”）；确认时间: 2026-12-03
- **Q5**: 用户答复：采用推荐答案——SSE 原样字节转发、首事件预读、断开即关上游并断言 abort 指标；mid-stream 错误透传，asterwynd 不静默吞掉。用户预授权：按推荐答案收敛（2026-12-03，用户原话“按你推荐就行”）；确认时间: 2026-12-03
- **Q6**: 用户答复：采用推荐答案——两 tiny 副本钉核，最小 demo 用多轮 session 尾部，主指标为命中 token 比例，TTFT 为次指标，加 random baseline。用户预授权：按推荐答案收敛（2026-12-03，用户原话“按你推荐就行”）；确认时间: 2026-12-03
- **Q7**: 用户答复：采用推荐答案——router 用独立 `nanoserve_router_*` 指标，命中率由 harness 直接 scrape 各副本，TTFT 在客户端首 SSE 字节测，透传 x-request-id。用户预授权：按推荐答案收敛（2026-12-03，用户原话“按你推荐就行”）；确认时间: 2026-12-03
- **Q8**: 用户答复：采用推荐答案——按原型裁剪表执行，保代理/亲和/fallback/健康/SSE/取消/指标，砍生产级 HA、动态迁移、真实全链路跑分。用户预授权：按推荐答案收敛（2026-12-03，用户原话“按你推荐就行”）；确认时间: 2026-12-03

## 风险

- **R1 健康检查假阳性**：`/health`/`/ready` 静态 200，engine 线程死亡后仍返回 200；router 会把流量发给不再生成的副本，直到 300 s 超时。来源: nanoserve:server.py:441-448; nanoserve:async_engine.py:55-63; nanoserve:config.py:87
- **R2 SSE 错误被静默吞掉**：NanoServe 以 HTTP 200 返回 error chunk；asterwynd `_stream_chat_impl` 对无 choices 的 chunk 直接 continue，用户可能看到空回复而日志无异常。来源: nanoserve:server.py:501-512; asterwynd:agent/openai_llm.py:194-203
- **R3 共享 LLM 的 metadata 竞态**：子 agent 与 foreach 并发共享一个 LLM 实例；若把 session/prefix 存在 LLM 属性上，会交叉污染亲和 key。来源: asterwynd:agent/subagent/manager.py:1315; asterwynd:agent/subagent/scheduler.py:1963
- **R4 基准混淆（CPU/线程）**：两副本同机、无钉核时 CPU 超卖；tiny 模型冷/热 TTFT 实测重叠，只报 TTFT 会得出错误结论。来源: 实测（cold 107–176 ms vs warm 100–132 ms）; nanoserve-repo/README.md:39
- **R5 RR baseline 被单轮 workload 美化**：共享前缀在 RR 下会被两个副本各自缓存（实测副本 2 第二次即命中 160 tokens），只有多轮 session 尾部才能暴露亲和收益；若 workload 设计错，结论会反转。来源: 实测（本 review）; nanoserve:block_manager.py:12-21
- **R6 取消传播未在 HTTP 层覆盖**：现有测试只测引擎 `abort` 释放资源，没有“客户端断开后上游停止并释放”的 HTTP 级回归；router 若缓冲/忘记关闭上游，KV 会占到达 300 s 超时。来源: asterwynd:tests/test_engine.py:72-82（仅有引擎级）; nanoserve:async_engine.py:106-110; nanoserve:config.py:87
- **R7 依赖/分支漂移**：D 的 worktree 基于 master，A 的 metadata 接口尚不存在；若 D 按“A 已定义接口”写死字段，stacked PR 合并时会冲突。router 在 nanoserve 还需把 httpx 从 dev 提升为运行时依赖。来源: /root/agentic-serving-plan.md:26-29; nanoserve-repo/pyproject.toml:11-23
- **R8 亲和热点/公平性**：所有同 system+tools 的 session 共享一个 prefix-group，2 副本时可能全压一个副本；必须有 in-flight/队列上限兜底并报告每副本请求份额，否则 p99 与公平性会退化。来源: nanoserve:metrics.py:131-136（running/waiting gauges 可作负载信号）
- **R9 metrics 口径/命名冲突**：两副本同名 `nanoserve_*` 指标不能直接拼接/合并 registry；router 必须用独立命名空间，命中率由 harness 按副本差值汇总，否则命中率与请求数会重复计数。来源: nanoserve:metrics.py:1-6; nanoserve:metrics.py:79-97
- **R10 磁盘/模型边界**：根盘仅剩约 2.3 GB，不能为 D 下载大模型或保存大量 benchmark run；最小 demo 必须用 tiny，真实模型仅作可选且需先确认空间。来源: 本机 `df -h /root` 实测（2.3 GB 可用）; /root/agentic-serving-plan.md:102-103
