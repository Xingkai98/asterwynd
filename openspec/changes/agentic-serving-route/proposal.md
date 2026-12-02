# Proposal: 前缀感知多副本路由（agentic-serving-route）

关联 issue：[#344](https://github.com/Xingkai98/asterwynd/issues/344)（本 change 跟踪入口）。

设计证据：`reviews/grill-design.md`（独立零记忆 grill，Q1–Q8 已按用户预授权收敛，2026-12-03）。

跨仓库边界：router 进程、NanoServe `/ready` 引擎存活判定与 benchmark 落在 `Xingkai98/nanoserve`
的 `agentic-serving-engine/2026-12-03` 分支/PR；本 change 的 OpenSpec delta 只覆盖 asterwynd
客户端契约（canonical metadata headers、prefix-group、SSE 错误可观测性）。router 内部控制流
由 nanoserve 仓库的代码、测试与 `docs/router.md` 承载，不在 asterwynd spec 中重复定义。

## Change Type

- primary: feature
- secondary: []

## Why

多副本 NanoServe 下，round-robin（RR）会把同一 session 的连续轮次打到不同副本，使每轮增长的
会话尾部前缀在目标副本上 miss；同时同一稳定前缀可能在每个副本各建一份 KV。Agent 负载具有
强 session 粘性与共享稳定前缀，适合按前缀/会话亲和路由。现状与代码事实：

- **NanoServe 没有路由层**：`server.py` 只服务单进程单引擎；caching 的 block hash 是 token 级、
  进程内、链式 hash（`nanoserve/block_manager.py:12-21`、`:95-126`），router 在 tokenization
  之前拿不到，也不能假设与客户端标签相等（grill D4）。
- **RR 的真实收益边界**：grill 实测同一 162-token prompt 在预热后两个副本都能各自命中
  160 tokens（grill D11）。亲和路由的主要收益来自**每个 session 持续增长的会话尾部**以及
  **避免同一前缀在多个副本重复占 KV**，而不是单轮共享 system prompt。
- **asterwynd 客户端契约由 A 提供**：A 已落地 `RequestMetadata.to_headers()` 与
  `StablePrefixPlan`（`agent/request_trace.py`）以及 `serving.emit_metadata_headers` 门控
  （`agent/openai_llm.py`、`agent/config.py`、`agent/main.py`）；`BaseLLM._stream_events`
  已接受 per-request headers（`agent/llm.py`）。D 只复用该契约，不新增第二个 header 生产者；
  `OPENAI_BASE_URL` 决定 OpenAI-compatible 端点。
- **并发子 agent 共享同一个 LLM 实例**：manager 构造子 loop 时传入 `llm=self.llm`
  （`agent/subagent/manager.py:1315`），foreach 用 `asyncio.gather` 并发（`scheduler.py:1963`）。
  metadata 必须 per-request 传递，不能挂成 LLM 对象字段（grill D7）。
- **SSE 错误发生在 HTTP 200 的体内**：NanoServe 把超时/队列满/内部异常转成
  `{"error": ...}` 再补 `[DONE]`，HTTP 状态仍是 200（`nanoserve/server.py:501-512`、
  `:598-609`）；本 change 前 asterwynd 对无 `choices` 的 chunk 直接 `continue`
  （`agent/openai_llm.py`），可能把失败当成空回复（grill R2）；D 改为抛 `LLMStreamError`。
- **健康端点当前是静态 200**：`/health` 与 `/ready` 只返回常量
  （`nanoserve/server.py:441-448`），引擎线程在 `step()` 异常时会自行退出
  （`nanoserve/async_engine.py:55-63`），HTTP 进程仍应答；router 需要真正的引擎存活信号
  （grill D8/Q4）。
- **指标口径已具备但不可直接聚合**：`nanoserve_prefix_cache_hit_tokens_total` 与
  `nanoserve_prompt_tokens_total` 已存在（`nanoserve/metrics.py:93-97`），但两个副本同名
  metric 不能直接拼接/合并 registry；命中率必须由 harness 按副本 scrape 求差（grill Q7/R9）。

## What Changes

1. **nanoserve 新增独立 router 进程**：`nanoserve/router/` 包 + `nanoserve-router` entry point，
   不 import asterwynd；`httpx` 从 dev extras 提升为运行时依赖。
2. **OpenAI-compatible 数据面**：`/v1/*` 反向代理（含 `/v1/models`），SSE 原样字节转发；
   `POST /v1/completions` 与 `/v1/chat/completions` 支持流式/非流式。
3. **客户端侧亲和 key**：canonical `x-asterwynd-*` headers；`x-asterwynd-prefix-group` 复用 A 的
   provider-neutral `StablePrefixPlan`（`sha256:<64 hex>`，输入为 model、leading system blocks
   与稳定 tools 的 canonical JSON；Anthropic/OpenAI 同一函数，不依赖 tokenizer）；新 session 用
   prefix-group 做 rendezvous（HRW）选副本。D 不新增第二个 header 生产者或独立 prefix 向量。
4. **三策略与有界粘性表**：router 支持 `round_robin` / `prefix_affinity` / `random`（seeded
   baseline，固定 seed 可复现，不写粘性表）；`session_id -> replica` LRU（默认 4096）；已有
   session 优先粘性表；无 session/prefix 时 round-robin；副本集合变化用 rendezvous 减少迁移。
5. **负载兜底与真实目标粘性**：亲和目标 in-flight 达到上限或近期 429 时，选择健康副本中
   least-loaded；粘性表只记录**实际服务该请求的副本**——新 session 首次请求发生 fallback 时
   记录 fallback 目标（B），而不是亲和目标（A），避免下一轮回到没有 KV 的副本。
6. **提交窗口前重试**：最多 2 次尝试（首次 + 1 次 fallback），仅在尚未向客户端提交任何语义
   事件时重试。对 chat 流，NanoServe 会先发 role chunk 再发 error（`server.py:585-591`、
   `:598-609`），因此 role-only chunk 与 keepalive 只缓冲、不提交；提交点是首个非空
   content/tool_calls delta（合法空完成的 finish/`[DONE]` 例外）；error chunk 与提交点前 EOF
   不是提交点，按可重试处理。可重试连接错误、429、502/503/504、error chunk、提交点前 EOF；
   其余 4xx 与已提交后不重试。流式用首个 content 超时（30 s），非流式用独立生成预算（300 s），
   不把两者混为一个 first-byte 超时。
7. **SSE 提交窗口预读与流归属**：用 `client.build_request()` + `client.send(request,
   stream=True)` 手动持有上游 response；预读 role-only/keepalive 字节但不提交，直到首个
   content/tool_calls delta 或合法 finish；提交点前的 error/EOF 触发重试，不转发。预读期间
   周期检查 `request.is_disconnected()`，断开即 `aclose()` 上游。提交后 `StreamingResponse`
   生成器接管 response，`finally: await response.aclose()`，触发 NanoServe 的 `abort` 释放
   KV。
8. **健康检查**：主动 `/ready` 探测（1–2 s 间隔、300–500 ms 超时、连续 2 次失败摘除、1 次成功
   恢复；`starting` 超过 120 s 转 unhealthy）+ 被动熔断；NanoServe `/ready` 改为在 engine
   线程不存活时返回 503，`/health` 保持 liveness 语义。
9. **router 自有指标**：`nanoserve_router_*`（请求、亲和决策、重试、fallback、上游首语义事件、
   in-flight、健康/starting、session map）；透传/生成 `x-request-id`（仅 metadata 开启时）；
   不聚合副本同名指标。
10. **asterwynd 客户端**：config-gated 的 per-request metadata headers（session id、prefix-group、
    x-request-id），不改变默认关闭时的请求字节；SSE error chunk 不再被静默吞掉；上游在
    `[DONE]` 前 EOF 且没有 `finish_reason` 时抛 `LLMStreamError`，不把截断流当成功。
11. **benchmark**：2 个 tiny 副本 + router，round-robin / prefix-affinity / random 三臂；
    primary 为 2 prefix-group × 2 session 的多轮尾部 workload，secondary 为独立冷启动的
    单轮共享前缀 arm（2 prefix-group × 2 session × 1 轮，各自 reset/scrape）；另设
    prefix_affinity-only 的 contention 子轮次（8 session、`max_inflight_per_replica=2`）
    显式触发 fallback；3 次重复取中位；主指标为整臂聚合命中 token 比例 + 每副本份额，
    TTFT 定义为**首个非空 content delta**（不是 role chunk）；JSON + MD。
12. **文档与边界**：nanoserve README/`docs/router.md`、asterwynd 客户端配置文档、CPU-only /
    2 副本同机 / 非生产 HA / 真实 tool-call 链路 deferred 的边界说明。

## Capabilities

### New Capabilities

无新 asterwynd 能力域。router 是 nanoserve 仓库能力，不进入 asterwynd spec。

### Modified Capabilities

- `configuration`：ADDED「OpenAI 兼容路由元数据透传」——canonical headers、prefix-group
  计算稳定性和并发隔离、默认关闭、非 OpenAI provider 不受影响。
- `observability`：MODIFIED「LLM 错误可观测化」——流式 SSE `data: {"error": ...}` 必须作为
  失败抛出并被 `llm_error` 记录，不得静默返回空回复。

## 需求

1. **独立进程**：router SHALL 作为 nanoserve 仓库中的独立进程/模块运行，SHALL NOT import
   asterwynd；asterwynd 只通过 `OPENAI_BASE_URL` 与请求头接入。
2. **canonical headers**：所有请求元数据 SHALL 使用 `x-asterwynd-*` canonical 前缀与
   `x-request-id`：`x-asterwynd-session-id`、`x-asterwynd-prefix-group`、
   `x-asterwynd-prefix-epoch`、`x-asterwynd-workflow-id`、`x-asterwynd-node-id`、
   `x-asterwynd-priority`、`x-asterwynd-deadline-ms`。D 只生产/消费前两个与 `x-request-id`；
   其余 header 若存在 SHALL 原样转发。文档与测试 SHALL NOT 以 `x-nanoserve-*` 为主契约。
3. **prefix-group**：asterwynd SHALL 复用 A 的 `StablePrefixPlan` 与
   `RequestMetadata.to_headers()` 计算/发射 `x-asterwynd-prefix-group`，格式
   `sha256:<64 hex>`；输入为实际 outbound 的 model、leading system blocks 与稳定 tools，
   canonical JSON 使用 `sort_keys=True`、`ensure_ascii=False` 与紧凑分隔符；不依赖 tokenizer，
   Anthropic/OpenAI 路径使用同一函数。无 stable system block 且无稳定 tools 时 SHALL 省略
   header。selector、非 static cacheable 块与稳定性边界以 A 的 spec 为准；session 级稳定由
   router 粘性表保证。禁止使用 Python 内置 `hash()`。D 不维护独立的 16-hex 向量或第二套
   prefix 实现。
4. **三策略**：router SHALL 支持 `round_robin`、`prefix_affinity` 与 `random`（seeded uniform）
   三种策略。`prefix_affinity` 的顺序 SHALL 为：健康粘性表命中 > prefix-group（或 session-id）
   rendezvous > round-robin。`random` SHALL 由 `--random-seed` 固定可复现，SHALL NOT 写粘性表。
5. **粘性表有界且记录真实目标**：session 粘性表 SHALL 为有界 LRU（默认 4096 项）；条目 SHALL
   在副本不健康时被忽略并允许重新选择；router 重启后丢失粘性表 SHALL 只影响一次亲和，不得报错。
   新 session 的粘性条目 SHALL 记录**实际服务该请求的副本**；若首次请求发生 load fallback，
   SHALL 记录 fallback 目标而不是亲和目标；未成功提交的尝试 SHALL NOT 写入粘性表。
6. **负载兜底**：亲和目标 in-flight 达到 `max_inflight_per_replica`（默认 8）或近期 429 时，
   router SHALL 选择健康副本中 least-loaded 的一个，并记录 fallback 原因；fallback 目标 SHALL
   成为该未粘性 session 的实际粘性目标（见需求 5），但 SHALL NOT 改写已有 session 的粘性条目。
7. **提交窗口前重试**：router SHALL 最多尝试 2 次（首次 + 1 次 fallback），且 SHALL 仅在尚未向
   客户端提交任何语义事件时重试。对 chat 流，role-only chunk 与 keepalive SHALL 只缓冲、不提交；
   提交点为首个非空 content/tool_calls delta（合法空完成的 finish/`[DONE]` 例外）；在首个
   语义 delta 或合法终止之前的 error/EOF SHALL NOT 视为提交。可重试：连接错误、连接超时、
   HTTP 429、502/503/504、error chunk、提交点前 EOF。不可重试：其余 4xx、已提交后的任何失败。
   流式 SHALL 使用首个 content 超时（默认 30 s）；非流式 SHALL 使用独立生成预算（默认 300 s），
   SHALL NOT 复用 30 s 流式超时。请求体 SHALL 只读一次并在重试间复用。
8. **SSE 转发**：router SHALL 用 `aiter_raw()` 原样转发字节，不解析、不重编码 JSON；SHALL 保留
   `[DONE]`、usage chunk、role chunk；SHALL 去除 hop-by-hop 头与 `Content-Length`，补
   `Cache-Control: no-cache` 与 `X-Accel-Buffering: no`。上游 response SHALL 由
   `client.send(stream=True)` 手动持有并在转发生成器的 `finally` 中 `aclose()`。
9. **取消传播**：客户端断开时 router SHALL 关闭上游连接；预读窗口内 SHALL 周期检查
   `request.is_disconnected()` 并立即 `aclose()` 上游；nanoserve 的上游 SHALL 触发
   `AsyncLLMEngine.generate` 的 `finally: engine.abort(seq_id)`，释放 KV。
10. **健康**：router SHALL 主动探测每个副本的 `/ready`（默认 1.5 s 间隔、0.5 s 超时）；
    连续 2 次失败 SHALL 摘除，1 次成功 SHALL 恢复；`starting` 超过 `startup_timeout_s`
    （默认 120 s）SHALL 转 unhealthy 并记录原因。连接错误、5xx、首个语义事件超时 SHALL 计入
    被动失败；429 SHALL 只作为过载信号，不摘除副本。指标/日志 SHALL 区分 starting 与 unhealthy。
11. **asterwynd 客户端**：复用 A 的 YAML 配置门控 `serving.emit_metadata_headers`（默认
    false；`ServingConfig` 严格布尔解析）。开启时 A 的 `RequestMetadata.to_headers()` 让
    OpenAI-compatible 请求携带 `x-asterwynd-session-id`（root run 的 `session_id`）、
    `x-asterwynd-prefix-group`（`StablePrefixPlan`）与 `x-request-id`（每次逻辑请求生成，
    重试复用；调用方合法值不覆盖）。关闭时 SHALL NOT 新增 `x-request-id` 或
    `x-asterwynd-*`。D SHALL NOT 新增 `serving.metadata_headers` 别名、
    `ASTERWYND_SERVING_METADATA_HEADERS` 环境变量或第二个 header 生产者。metadata SHALL
    per-request 传递；并发 run SHALL NOT 交叉污染；非 OpenAI provider SHALL 不受影响。
    客户端 SHALL 通过 `OPENAI_BASE_URL` 指向 router 的 `/v1` 基址。
12. **SSE 错误与截断不静默**：流式响应中出现 `data: {"error": {...}}` 且没有可用 choices 时，
    asterwynd SHALL 抛 `LLMStreamError`（携带 provider message 与 code，若存在）并在
    trace/`llm_error` 中记录；`_stream_events` SHALL 显式上报 `[DONE]` 哨兵；上游在 `[DONE]`
    前 EOF 且没有 `finish_reason` 时 SHALL 抛
    `LLMStreamError("stream ended before [DONE]")`；有 `finish_reason` 缺 `[DONE]` 时 MAY 视为
    正常完成；SHALL NOT 以空回复或半截回复成功结束。
13. **benchmark 口径**：TTFT SHALL 定义为客户端收到首个**非空 content delta**（completions 为
    首个非空 `text`）的时间，SHALL NOT 使用 role chunk 或首个 `data:` 作 TTFT；主指标 SHALL 为
    整臂聚合命中 token 比例与每副本份额；per-session/per-turn 归因与请求级 cached-token 暴露
    deferred。副本启动 SHALL 显式 `--num-threads 2` 并记录实际 `torch.get_num_threads()`。

## Non-Goals

- **不做跨副本 KV 传输**：router 只做亲和路由，不搬运/复制 KV。
- **不做生产级网关**：不做 TLS 终止、OAuth、多租户、动态权重、一致性哈希迁移、持久化路由状态、
  多模型路由、请求体改写、认证/计费。
- **不做 mid-stream 透明重试**：已提交后只转发错误/EOF；asterwynd 负责把 error chunk 与
  `[DONE]` 前截断识别为失败，但不自动重试。
- **不定义 B/C 的元数据语义**：`prefix-epoch`、`priority`、`deadline-ms`、`workflow-id`、
  `node-id` 由 B/C 使用；D 只透传，不解释。
- **不把 engine block hash 暴露给 router**：亲和 key 是客户端路由标签，不要求与引擎 token 级
  hash 相等。
- **不做真实 asterwynd→NanoServe tool-call 链路**：NanoServe 的 `ChatMessage` 只有 string
  content、忽略 tools，chat template 会把 role/content 拍平；D 的 E2E 只到 fake router +
  文本形状的 tiny 副本冒烟，真实 tool-call agent 链路归 A/B/后续。
- **不做 per-session/per-turn 命中归因或请求级 cached-token 暴露**：今晚只报告整臂聚合命中
  比例、每副本份额与「单轮共享前缀 vs 多轮尾部」两组聚合对比；更细归因 deferred。
- **不做 asterwynd 真实全链路 benchmark**：D 的 benchmark 在 nanoserve 侧用 tiny 副本 + replay；
  asterwynd 侧只做 fake router 端到端和 header 断言。
- **不做 torch-free / 懒加载 router**：`import nanoserve` 会经 `nanoserve/__init__.py` 拉起
  torch，router 实测 RSS 约 227 MB；本 change 接受该依赖并更新预算，懒加载 deferred。
- **不下载大模型**：默认 tiny 随机模型；真实模型仅可选且受 2.2 GB 磁盘约束。
- **不声称 kernel/量化/GPU 收益**：所有数字为 CPU-only、同机、小样本相对机制对比。

## Impact Analysis

- 影响代码（asterwynd，本 worktree）：
  - 复用 A 已落地的 `agent/request_trace.py`（`RequestMetadata.to_headers()`、
    `StablePrefixPlan`、ContextVar 生产者）与 `agent/loop.py` / `agent/config.py` /
    `agent/main.py` 的 `serving.emit_metadata_headers` 接线；D 不新增 `agent/serving.py`、
    `ServingMetadata` 或第二个 header 生产者。
  - `agent/llm.py`：新增 `LLMStreamError`；`_stream_events` 显式上报 `[DONE]` 哨兵。
  - `agent/openai_llm.py`：in-band error frame 与 `[DONE]` 前截断抛 `LLMStreamError`；
    复用 A 的 `_request_headers()` 门控透传。
  - `agent/request_trace.py`：`SSEChunkInfo.error_code`（结构化错误携带 provider code）。
- 影响代码（nanoserve，engine 分支）：
  - 新增 `nanoserve/router/`（affinity/random、health/startup 超时、metrics、server 的提交窗口
    预读与手动 response 归属、config）；
  - `nanoserve/server.py` 的 `/ready` 增加 engine liveness 判定；
  - `nanoserve/async_engine.py` 暴露 `is_alive`；
  - `pyproject.toml` 把 `httpx` 提升为运行时依赖并新增 `nanoserve-router` entry point；
  - `scripts/router_benchmark.py` + workload：三策略、双 workload、contention 子轮次、
    `--num-threads 2`、router `/ready` 等待、聚合命中/份额报告。
- 影响测试：
  - asterwynd：`tests/agent/test_serving_metadata.py`（A 契约的配置门控与 loop 接线）、
    `tests/agent/test_request_trace.py`（`StablePrefixPlan`/header 发射）、
    `tests/agent/test_openai_stream_error.py`（error chunk + 无 `[DONE]` 截断）、
    `tests/agent/test_llm_serving_headers.py`、`tests/agent/test_router_fake_e2e.py`
    （fake ASGI router + `OPENAI_BASE_URL`）；扩展 `tests/agent/test_openai_llm.py`。
  - nanoserve：`tests/test_router_affinity.py`（含 random）、`test_router_health.py`、
    `test_router_proxy.py`（chat role chunk 后 error 可重试、预读后 ownership、预读阶段断开）、
    `test_router_metrics.py`、`test_router_integration.py`、`tests/test_server.py`（`/ready`）。
- 影响规格：`configuration` ADDED 1 条；`observability` MODIFIED 1 条。
- 影响文档：
  - `docs/openspec-change-backlog.md`（登记本 change，关联 #344）；
  - nanoserve `README.md` 与 `docs/router.md`；
  - asterwynd `README.md` / `README_EN.md`、`docs/architecture.md`；
  - `docs/agentic-serving.md`（若 A 已落地则追加 router 小节，否则新增
    `docs/agentic-serving-router.md` 并在 PR 标注待归并）；
  - `docs/interview-script/` 的 agentic serving 讲稿（建议性，随 A 的入口更新）。
- 不影响：
  - AgentLoop 的停止条件、tool-call 协议、上下文构建顺序、benchmark runner 语义；
  - NanoServe 的生成/调度/KV 实现（除 `/ready` 存活判定）；
  - 默认关闭时的 asterwynd 请求字节与非 OpenAI provider。
- 未决影响面：无。A 的 metadata/配置契约已落地（D 已 rebase 到
  `agentic-serving-bench/2026-12-03` @ `989877df`）；D 复用 A 的 canonical header /
  `StablePrefixPlan` / `emit_metadata_headers` 契约，不复制 header 生产者。

## Reference Implementation Research

- research_tier: light
- status: enabled
- reason: D 是路由原型，属于成熟模式的局部应用（前缀亲和 + 负载兜底 + 健康检查 + SSE 反向代理），
  不是新框架/新协议；但路由策略、缓存感知与失败语义直接决定实验结论，需浅调研业界做法以校准
  设计边界。`.dev/reference-repos.txt` 在当前 worktree 不存在，本地参考仓库不可用；改用官方
  文档/博客与 grill 在本机的实测作为依据。
- findings:
  - **SGLang cache-aware router**：独立 router 为每个 worker 维护近似 radix tree（按文本而非
    token id，避免 tokenization），每请求在「负载均衡分支 / cache-hit 分支 / cache-miss 最小负载」
    间选择；`--policy` 支持 round_robin、cache_aware 等。LMSYS v0.4 报告共享前缀负载下
    cache-aware 相比 round-robin 约 1.9× 吞吐、命中率 20% → 75%。这说明「缓存感知 + 负载兜底」
    是业界标准组合，而不是纯亲和。来源：
    [LMSYS SGLang v0.4](https://www.lmsys.org/blog/2024-12-04-sglang-v0-4)、
    [SGLang cache-aware router PR #2114](https://github.com/sgl-project/sglang/pull/2114)。
  - **vLLM / llm-d**：llm-d 消费 vLLM 的 KV-cache 事件做 prefix-aware 路由，报告 3× 输出吞吐与
    2× TTFT 改善（Llama 3.1 70B）；其博客明确 cache-blind LB 会让 APC（automatic prefix caching）
    在分布式部署下抖动。Alibaba ACK 的 Gateway with Inference Extension 区分 estimation mode
    （根据已路由请求估计缓存）与 precise mode（订阅引擎 KV 事件）。D 的原型无法拿到引擎 KV 事件，
    只能做客户端标签的 estimation 级亲和，因此必须以命中 token 为主指标、TTFT 为次指标。
    来源：[vLLM llm-d 集成文档](https://docs.vllm.ai/en/latest/deployment/integrations/llm-d/)、
    [llm-d "KV-Cache Wins You Can See"](https://llm-d.ai/blog/kvcache-wins-you-can-see)、
    [Alibaba ACK prefix-aware routing](https://www.alibabacloud.com/help/en/ack/ack-managed-and-ack-dedicated/user-guide/prefix-aware-load-balancing-using-intelligent-inference-routing)。
  - **本地实测（grill，2026-12-03）**：2 个 `--tiny` NanoServe 副本各约 282 MB RSS、约 20 s 就绪；
    同一 162-token prompt 在副本 2 的第二次请求即命中 160 tokens——RR 在单轮共享前缀下会各自
    预热，亲和收益必须用多轮 session 尾部才能暴露。tiny 模型 cold/warm TTFT 实测重叠
    （107–176 ms vs 100–132 ms），只报 TTFT 会得出错误结论。来源：`reviews/grill-design.md`
    的 D10/D11/Q6（本机实测）。
  - **本地代码事实**：NanoServe 的 block hash 是 token 级进程内链式 hash，router 在选副本前
    拿不到；`nanoserve_http_request_seconds` 对 streaming 只测到响应头，不能当 TTFT；两个副本
    同名 `nanoserve_*` 指标不能合并 registry；chat 流先发 role chunk 再发 error，使「首个 data
    事件」与「首字节」都不是安全的重试/计时点；`server.py` 默认 `--num-threads 4` 并用
    `torch.set_num_threads` 覆盖 OMP/MKL；`import nanoserve` 会拉起 torch（实测约 227 MB RSS）。
    来源：`nanoserve/block_manager.py:12-21`、`nanoserve/metrics.py:154-160`、
    `nanoserve/server.py:585-591`、`:598-609`、`:731`、`:756`、`nanoserve/__init__.py:12-16`。
- design impact:
  - 采用「客户端 prefix-group + session 粘性 + rendezvous」的两层 key，而不是要求引擎暴露
    KV 事件；对应业的 estimation mode，边界写清。
  - 采用 SGLang 同构的「亲和优先、负载兜底」双分支：in-flight 上限与 429 触发 least-loaded，
    避免同 prefix-group 热点压垮单副本；粘性表记录实际服务副本，避免首次 fallback 后长期
    钉错副本。
  - NanoServe chat 流先发 role chunk（`server.py:585-591`）这一本地事实决定重试窗口必须是
    「首个非空 content/tool_calls 或 finish/error」，而不是「首个 data 事件」；TTFT 也必须在
    首个 content delta 处测。否则 chat 主路径的 429/504 重试与基准 TTFT 都会失效。
  - 预读后上游流必须手动持有（`client.send(stream=True)` + 生成器 `aclose()`），不能用
    `async with client.stream()` 的上下文在 handler 返回时关闭流。
  - 主指标选整臂聚合命中 token 比例（按副本 scrape 求差），并用单轮共享前缀 vs 多轮尾部两组
    聚合对比拆分收益；TTFT 只作次指标；不声称统计显著。per-session/per-turn 归因 deferred。
  - 健康检查用 `/ready` 而非推理探针，避免污染前缀缓存与指标；这与 Kubernetes
    liveness/readiness 分离一致。
  - 原型不做跨副本 KV 索引、精确缓存事件、动态权重与生产 HA；这些在 design 的 deferred 清单中
    显式登记。

## 用户故事

- 作为使用文本聊天/前缀形状 agent 负载的用户，多轮 session 的后续轮次尽量落在同一 NanoServe
  副本，减少重复 prefill 与 TTFT 抖动（真实 tool-call 链路 deferred：NanoServe chat 当前
  不消费 tools/tool_calls，且会拍平 role/content）。
- 作为运维者，一个副本引擎线程死亡时 router 能摘除它并把请求 fallback 到健康副本，而不是让
  请求卡到 300 s 超时；chat 流在 role chunk 之后才出现的 429/504 仍可在提交前 fallback。
- 作为客户端开发者，我只需设置 `OPENAI_BASE_URL` 指向 router；开启配置后 session/prefix
  headers 自动带上，不需要改业务代码。
- 作为面试官/评审者，我能看到 round-robin vs prefix-affinity vs random 的可复现实验、主指标
  （整臂聚合命中 token + 每副本份额）、首个 content delta TTFT 与明确的 CPU-only/2 副本/
  非生产/工具链路 deferred 边界。

## 验收标准

- router 单测覆盖三策略（含 seeded random）、亲和选择、session 粘性 LRU 与真实目标写入、
  负载兜底、重试分类、提交窗口（chat role chunk 后 error 仍可重试）、健康/startup 超时；
  集成测试覆盖 fake 副本（预读后流归属、预读阶段断开）与真实 2 个 tiny 副本、客户端断开取消。
- asterwynd 测试覆盖：A 的 `serving.emit_metadata_headers` 门控与 `RequestMetadata.to_headers()`
  headers 发出（stream/non-stream）、`StablePrefixPlan` prefix-group 稳定性/敏感性与跨 provider
  一致性、并发隔离、默认关闭无新 header（含 `x-request-id`）、`OPENAI_BASE_URL` 指向 fake router、
  SSE in-band error 抛 `LLMStreamError`（code/message）、无 `[DONE]` 截断抛错、
  `finish_reason` 缺 `[DONE]` 可接受。
- `pytest`（两仓库相关测试）通过；asterwynd 全量测试在无网络条件下通过（环境噪声单独说明）。
- benchmark 可一条命令复现：3 策略 × 2 workload + contention 子轮次 × 3 次重复、JSON + MD、
  整臂聚合命中 token 比例与每副本份额为主指标、TTFT 为首个 content delta；报告写清环境、
  `--num-threads 2` 实际线程数、固定 seed、有效核数与限制。
- OpenSpec strict validate 与瘦项目规则 checker 通过；change 归档、backlog 移除、PR 创建并关联
  #344。
