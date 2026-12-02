# Design: 前缀感知多副本路由（agentic-serving-route / D）

## Context

本 change 是 agentic serving 能力线的 D：在多个 NanoServe 副本前放一个独立的
OpenAI-compatible router，按客户端提供的前缀/会话标签做亲和路由，并在健康与负载边界上做
兜底。设计依据来自 `reviews/grill-design.md` 的 D1–D11 与 Q1–Q8（用户已预授权按推荐答案
收敛，2026-12-03）。

当前事实（均已在 grill 中核实，带 `文件:行号`）：

- NanoServe 的流式/非流式 API 已完整，SSE 统一为 `text/event-stream` + `data:` + `[DONE]`
  （`nanoserve/server.py:483-543`、`:575-638`），router 不需要理解 KV/调度即可按字节转发。
- 流式错误在 HTTP 200 的 SSE 体内（`server.py:501-512`、`:598-609`），而且 chat 先发 role
  chunk；所以重试窗口必须是「首个语义事件（content/finish/error）提交前」，不能是「首个
  SSE 事件前」或「首字节前」。
- 引擎 block hash 是 token 级、进程内、链式 hash（`block_manager.py:12-21`、`:95-126`），
  router 在选副本前拿不到；亲和 key 只能是客户端 tokenization 前的路由标签。
- `nanoserve_prefix_cache_hit_tokens_total` / `prompt_tokens_total` 已存在
  （`metrics.py:93-97`），但 `nanoserve_http_request_seconds` 对 streaming 只测到响应头
  （`metrics.py:154-160`），不能当 TTFT。
- `/health` 与 `/ready` 当前是静态 200（`server.py:441-448`）；engine 线程在 `step()` 异常时
  自行退出（`async_engine.py:55-63`），HTTP 仍应答。
- asterwynd 的 metadata 契约已由 A 落地：`RequestMetadata.to_headers()` /
  `StablePrefixPlan`（`agent/request_trace.py`）、`serving.emit_metadata_headers` 门控与
  per-request headers 通道（`agent/openai_llm.py`、`agent/config.py`、`agent/main.py`）；
  `OPENAI_BASE_URL` 已能指向任意兼容端点（`agent/main.py`）。D 只复用，不新增 header 生产者。
- 子 agent 与 foreach 共享同一个 LLM 实例（`agent/subagent/manager.py:1315`、
  `agent/subagent/scheduler.py:1963`），metadata 不能挂对象字段。
- **chat 流先发 role chunk**：`/v1/chat/completions` 在进入 `_text_events`、真正 admission
  之前先 yield 一个 `{"choices":[{"delta":{"role":"assistant"}}]}` 事件
  （`server.py:585-591`）；queue-full/超时/内部异常以 error chunk 出现在它之后
  （`server.py:598-609`）。因此「首个 data 事件」和「首字节」都不是 chat 的重试/计时安全点。
- **SSE 结束控制流在本 change 前不显式上报**：asterwynd `_stream_events` 把 `[DONE]` 当
  控制流直接 `continue`（`agent/llm.py`），调用方无法区分「正常 [DONE]」与「连接在
  `[DONE]` 前断开」；D 改为显式上报 `SSE_STREAM_END` 并由 `_stream_chat_impl` 抛
  `LLMStreamError`。
- **线程默认值会覆盖环境变量**：`server.py:731` 的 `--num-threads` 默认 4，`:756` 显式
  `torch.set_num_threads`；只设 `OMP_NUM_THREADS`/`MKL_NUM_THREADS` 不足以钉核。
- **router 无法完全避开 torch**：`nanoserve/__init__.py:12-16` 导入 engine/sampling，二者
  import torch；本机实测 `import nanoserve` 峰值 RSS ≈ 227 MB，router 内存预算需按此更新。
- NanoServe chat 只接受 string content、`extra="ignore"`，chat template 会把 role/content
  拍平，top-level `tools` 不消费（`server.py:69-75`、`tokenizer.py:39-44`）；真实 asterwynd
  tool-call 链路不在 D 的 E2E 范围。
- 2 个 tiny 副本各约 282 MB RSS、约 20 s 就绪；4 vCPU / 7.4 GB / 无 GPU 足够运行 router +
  2 副本 + replay driver（grill D10；本机 `df` 剩余约 2.2 GB）。

## Goals / Non-Goals

**Goals**

- 提供一个可独立运行、可被任意 OpenAI 兼容客户端复用的 nanoserve router 进程。
- 用客户端 `x-asterwynd-prefix-group` 与 `x-asterwynd-session-id` 做可解释的亲和路由；
  session 粘性有界，副本集合变化时迁移最小；粘性记录实际服务副本。
- 在亲和与负载之间做保守兜底，避免同 prefix-group 热点压垮单副本；提供 seeded `random`
  作为 benchmark baseline。
- 只在安全窗口重试（首个语义事件提交前，最多 2 次尝试），不产生重复文本；chat 的 role
  chunk 之后、首个 content 之前的 429/504/error 仍可重试。
- SSE 原样转发、提交窗口预读、手动持有上游 response、客户端断开可传播到上游 abort
  （含预读窗口）。
- 主动 `/ready` + 被动熔断 + `starting` 超时；NanoServe `/ready` 能反映 engine 线程存活。
- 主指标（整臂聚合命中 token + 每副本份额）可复现地证明 round-robin vs affinity vs random
  的机制差异；TTFT 在首个非空 content delta 处测量。
- asterwynd 客户端以最小、默认关闭、per-request 的方式透传 metadata；SSE error chunk 与
  无 `[DONE]` 截断不再静默。

**Non-Goals**

- 跨副本 KV 传输/复制、全局 KV 索引、精确缓存事件订阅。
- 生产级 HA、TLS/OAuth/多租户/计费、动态权重、持久化路由状态、请求体改写。
- mid-stream 透明重试；已提交后的任何重试（截断只识别为失败，不续传）。
- B/C 的 priority/deadline/workflow 调度语义；D 只透传这些 header。
- 真实大模型大规模跑分；默认 tiny，真实模型仅可选。
- 真实 asterwynd→NanoServe tool-call 链路：NanoServe chat 只消费 string content、忽略
  tools 且拍平 role/content；D 只做 fake router E2E + 文本形状 tiny 副本冒烟。
- per-session/per-turn 命中归因与请求级 cached-token 暴露；D 只报告整臂聚合 + 每副本份额
  + 单轮共享前缀 vs 多轮尾部的聚合对比。
- torch-free / 懒加载 router：`import nanoserve` 拉起 torch 属既有事实，本 change 只更新预算。
- asterwynd 真实全链路 replay（依赖 A 的 replay driver 与真实 router/副本；D 只做 fake
  router E2E 与文本形状 tiny 冒烟）。

## Decision 1：router 是 nanoserve 仓库中的独立进程

**选择**：在 `nanoserve` 包新增 `nanoserve/router/`：

| 模块 | 职责 |
|---|---|
| `affinity.py` | rendezvous hash、`round_robin`/`prefix_affinity`/`random` 策略选择、`StickySessionMap` 纯逻辑 |
| `health.py` | 副本健康状态机（starting/healthy/unhealthy）、主动探测循环、被动失败/冷却/startup 超时 |
| `metrics.py` | `nanoserve_router_*` 指标与 registry |
| `server.py` | FastAPI/Starlette 应用、`/v1/*` 代理、提交窗口预读/转发、`/health`、`/ready`、`/metrics`、CLI `main()` |
| `config.py` | `RouterConfig` 冻结 dataclass、CLI 解析与校验 |

- entry point：`nanoserve-router = "nanoserve.router.server:main"`；同时支持
  `python -m nanoserve.router`。
- 运行形态：单进程、单事件循环、单 uvicorn worker。粘性表与 in-flight 计数是进程内状态；
  不暴露 `--workers`，文档明确多 worker 会分裂亲和与指标。
- 依赖：`httpx` 从 dev extras 提升为运行时依赖；复用已有 `fastapi`、`uvicorn`、
  `prometheus-client`。不新增框架。
- 不 import asterwynd；asterwynd 只通过 `OPENAI_BASE_URL` 与 headers 接入。

**为什么不在 NanoServe 引擎进程内**：router 要服务多个独立副本，放进某个副本会让该副本成为
单点，并把网关生命周期与 engine 生命周期绑死；独立进程也让非 asterwynd 客户端复用。

**为什么不在 asterwynd**：router 是 OpenAI-compatible gateway，放在 asterwynd 只能服务
asterwynd，违背 nanoserve issue 的通用 gateway 叙事；且 asterwynd 侧不应承担多副本健康检查。

## Decision 2：canonical header 契约与客户端 prefix-group

### 2.1 Header 表（唯一主契约）

| Header | D 的方向 | D 的用途 |
|---|---|---|
| `x-asterwynd-session-id` | client → router → replica | 粘性表 key；缺省时退化为 prefix-group/RR |
| `x-asterwynd-prefix-group` | client → router → replica | 新 session 的 rendezvous key；路由标签 |
| `x-request-id` | client（仅 metadata 开启时）→ router；router 缺省生成 → replica → response | 关联日志；已有值不覆盖；默认关闭时 asterwynd 不发送 |
| `x-asterwynd-prefix-epoch` | client → router → replica | D 不解释，原样转发（B 使用） |
| `x-asterwynd-workflow-id` | client → router → replica | D 不解释，原样转发（C 使用） |
| `x-asterwynd-node-id` | client → router → replica | D 不解释，原样转发（C 使用） |
| `x-asterwynd-priority` | client → router → replica | D 不解释，原样转发（C 使用） |
| `x-asterwynd-deadline-ms` | client → router → replica | D 不解释，原样转发（C 使用） |

- 文档与测试以 `x-asterwynd-*` 为准；不接受 `x-nanoserve-*` 作为主契约。
- body 顶层字段 / `extra_body` 别名 v1 不做：NanoServe 请求模型 `extra="ignore"`
  （`server.py:51-52`、`:74-75`）会静默丢弃，测试会假绿。
- router 对未知 header 不报错；对缺失 metadata 不拒绝请求。

### 2.2 prefix-group 来源（复用 A 的稳定前缀契约）

`x-asterwynd-prefix-group` 由 A 已落地的 provider-neutral `StablePrefixPlan`
（`agent/request_trace.py`）计算。D 不另写 prefix-group 纯函数、不维护独立常量或固定向量。
权威定义见 `openspec/changes/agentic-serving-bench/specs/agentic-serving/spec.md` 的
「StablePrefixPlan 与 prefix_group」，要点：

- 输入为本次实际 outbound 的 `messages` 与 `tools`，在调用任何 provider 之前计算；Anthropic
  与 OpenAI 路径使用同一函数，不依赖 tokenizer，也不从 `CachePlan` 的断点索引反推。
- canonical JSON 形态为
  `{"model":...,"selector_enabled":...,"system_blocks":[...],"tools":[{"description":...,"name":...,"parameters":...}]}`
  （UTF-8、`sort_keys=True`、`separators=(",", ":")`、`ensure_ascii=False`）。
- `prefix_group = "sha256:" + sha256(canonical_json_bytes).hexdigest()`（`sha256:` + 64 hex）。
  无 stable system block 且无稳定 tools 时为 null 并省略 header。
- `system_blocks` 按 outbound 顺序取 leading system 段：string content 作为一个 text block；
  list content 中 `cache=True` 的 `TextBlock` 纳入，非 text block 以 block digest 纳入。
  selector 存在时 `selector_enabled=true`，`tools` 只取 outbound 顺序中稳定集合的连续前缀
  （可为空）；selector 不存在时取全部 outbound tools。
- **稳定性边界**：model/tools/cacheable blocks 任一变化 → key 变化。`MemoryIndexSource` 等
  标记 `cacheable=True` 但每轮重渲染的内容变化会改变 prefix-group，这是“实际前缀变了”的
  正确反映。**session 级稳定由 router 粘性表保证**，不由 prefix-group 单独保证；无 session-id
  的 stateless 客户端在 memory index 变化时可能换副本，写入边界。compaction 改变稳定文本时
  key 自然变化；`prefix-epoch` 由 B 另行处理，D 不生成。禁止 Python 内置 `hash()`。
- A 已在 `tests/agent/test_request_trace.py` 锁定同一函数；D 的客户端测试只断言 header 到达且
  形如 `sha256:<64 hex>`，不再维护旧的 16-hex 固定向量。
- 子 agent 的 `session_id` 是进程内 `subagent_id`（跨 spawn 不稳定），所以子 agent 主要靠
  prefix-group 粘住同一 run 的多轮；根 session 的 session-id 稳定。

### 2.3 asterwynd 侧传递方式（复用 A 的契约，不新增第二个生产者）

- header 生产唯一实现是 A 的 `agent/request_trace.py`：`RequestMetadata.to_headers()` 负责
  canonical header 映射与逐字段校验；`AgentLoop._begin_serving_request` 在每次 `_call_llm`
  前由 root session ContextVar、`StablePrefixPlan` 与 `MetadataOverrides` 构造 per-request
  `RequestMetadata`；`OpenAILLM._request_headers()` 只在 `emit_metadata_headers` 开启时读取
  当前请求的 `RequestMetadata` 并调用 `to_headers()`。D **不新增** `agent/serving.py`、
  `ServingMetadata`、`supports_serving_metadata` / `metadata` 关键字或任何 header 常量副本。
- 配置门控：YAML `serving.emit_metadata_headers`（默认 `false`；`ServingConfig` 严格布尔解析，
  未知键 fail fast）。`agent/main.py::build_llm` 仅在开启时把 `emit_metadata_headers=True`
  传给 `OpenAILLM`。D 不新增 `serving.metadata_headers` 别名或
  `ASTERWYND_SERVING_METADATA_HEADERS` 环境变量。
- `x-request-id` 是同一门控的一部分：仅开启时由 `new_request_id()` 生成（`req-<uuid4 hex>`）；
  同一逻辑请求的 vision 400 重试与 router 重试复用同一值；调用方显式提供合法
  `RequestMetadata.request_id` 时沿用、不覆盖。关闭时 asterwynd 不生成、不发送
  `x-request-id`（NanoServe 仍可在服务端自行生成请求 id）。
- `session_id` 来自 root run 的 `current_root_session_id()`，**不存 AgentLoop/LLM 对象字段**；
  `prefix_group` 每次调用从局部消息经 `StablePrefixPlan` 计算；并发 run 无共享可变状态。
- router 接入：`OPENAI_BASE_URL` 指向 router 的 `/v1` 基址即可，客户端仍请求
  `{OPENAI_BASE_URL}/chat/completions`；D 不新增 router 专用客户端配置。

## Decision 3：亲和选择、粘性表与负载兜底

### 3.1 选择算法

1. `candidates` = 健康且不在冷却期的副本；为空则返回 503 JSON error。
2. **policy=`random`**：用 seeded RNG 在 `candidates` 上均匀选择；固定 `--random-seed` 可复现；
   **不写粘性表**。这是 benchmark baseline，不是生产默认。
3. **policy=`round_robin`**：在 `candidates` 上轮转；不写粘性表。
4. **policy=`prefix_affinity`**：
   1. 若 `session_id` 存在且粘性表命中且目标在 `candidates`：选粘性目标。
   2. 否则 `key = prefix_group or session_id`；若 key 存在：在 `candidates` 上做 rendezvous
      （HRW），选得分最高者。
   3. 若 key 不存在：在 `candidates` 上 round-robin。
   4. **负载兜底**：若候选目标 in-flight ≥ `max_inflight_per_replica`（默认 8）或处于近期
      429 软避让窗口，且存在另一个更空闲的 candidate，则改选 least-loaded 作为**实际目标**；
      记录 `affinity_decisions_total{result="load_fallback"}`。
   5. **粘性写入**：只有实际目标在响应提交（首个语义事件）后才写入粘性表。对尚无条目的新
      session，若发生 load fallback，写入的是 fallback 目标 B（不是 rendezvous 目标 A）；
      对已有条目的 session，fallback SHALL NOT 改写原条目。失败/未提交的尝试不写。
   6. 若未开启 metadata（无 session id），不写粘性表；prefix-group 每次重新 rendezvous。

rendezvous 定义：`score(key, replica) = 前 8 字节 sha256(utf8(key + "\x00" + replica_key))`
按无符号大端解释；取最大者，平局按 replica_key 字典序。`replica_key` 使用配置中的规范化
base URL。HRW 在副本增删时只迁移到该副本的 key，无需维护环状态。`random` 的 RNG 是
`random.Random(seed)`（或等价确定性 PRNG），不消耗全局随机状态。

### 3.2 粘性表

- `OrderedDict` 实现的有界 LRU，默认 4096；命中即移到队尾；插入超限淘汰最旧。
- 条目只存 `session_id -> 实际 replica_key`；不存 prefix-group（prefix-group 每次重新
  rendezvous，副本集合变化时自然最小迁移）。
- 写入时机见 3.1 第 5 步：提交后写实际目标；fallback 成功时修正为 fallback 目标。这样
  「首轮 A 超限 → 落 B → 次轮回 B」成立，避免下一轮回到没有 KV 的 A。
- 副本不健康/冷却时条目保留但不使用；重选并提交后覆盖该 session 条目。
- router 重启丢失整表：下一次请求重新 rendezvous；不持久化（Non-Goal）。
- 单事件循环内同步读写，无需锁；不得在修改过程中 `await`。

### 3.3 公平性与热点（已知边界）

同一 `prefix-group` 的所有新 session 会 rendezvous 到同一副本（2 副本时可能 4/0），这是
「跨 session 共享稳定前缀」与「session 分散」之间的取舍。缓解是 in-flight 上限/429 的负载
兜底与 seeded random baseline；W2 用 2 个 prefix-group × 2 session 让份额有机会分散，W3
用 8 session/低 in-flight 上限显式触发 fallback。benchmark 必须报告每副本请求份额与有效
核数，p99 不作容量归一化比较；不在 D 内实现动态权重/迁移。

## Decision 4：提交窗口前重试（最多 2 次尝试）

### 4.1 提交窗口的定义

- **提交点统一定义**：首个带非空 content 的语义 delta（chat 为 `delta.content`，completions
  为 `choices[].text`）或首个非空 `delta.tool_calls` 是提交点；提交后只转发/记录，不再重试。
  合法空完成（尚无任何语义 delta 的 finish chunk 或 `[DONE]`）作为终止提交，转发并结束。
- **error/EOF 不是提交点**：在首个语义 delta 或合法终止之前收到 error chunk、上游 EOF 或
  连接错误，router 一律按可重试失败处理（≤2 次尝试）；SHALL NOT 把 error/EOF 当提交点直接
  转发。attempts 用尽后才向客户端返回错误（JSON 502/504 或最后一个 error 响应）。
- 对 `/v1/chat/completions`：NanoServe 在 admission 前先发 role-only chunk
  （`{"delta":{"role":"assistant"}}`），随后才可能发 error（`server.py:585-591`、`:598-609`）。
  **role-only chunk、usage-only chunk 与 SSE 注释/keepalive 都只进缓冲、不提交**。因此
  queue-full/超时/engine-dead 在 role chunk 之后到达时，客户端仍未收到任何字节，router 仍可
  fallback。
- 提交之后 `attempts` 冻结：只原样转发/记录，不再重试。
- 预读上限 `prefetch_max_bytes=64 KiB`；达到上限仍未出现提交点：提交当前缓冲并转发（无法再
  保证“未写字节”），记录 `commit_window_overflow` 日志/指标，不重试。
- 流式首语义事件超时 `first_content_timeout_s=30`（从 request 发出起算）；超时且未提交 →
  按可重试超时处理。**不再使用“首字节 30 s”语义**，因为 chat 的 role chunk 会在毫秒级到达。
- 非流式请求：独立 `non_stream_timeout_s=300`（与 NanoServe `request_timeout_s` 对齐），
  只对连接错误/5xx 等**早失败**重试一次；生成本身超过 300 s 时预算已耗尽，不再发起第二次
  300 s 尝试，直接 504。不得复用 30 s 流式超时（F13）。

### 4.2 尝试预算与分类

- `max_attempts = 2`（首次 + 1 次 fallback）；配置可设 1，但原型不暴露 >2。
- 请求体一次性读入内存（上限 `max_body_bytes`，默认 8 MiB；超限 413），重试复用同一 bytes
  与同一 headers；不依赖 `request.stream()` 二次读取。

| 失败形态 | 重试 | 被动健康动作 |
|---|---|---|
| 连接拒绝 / DNS / 连接超时 | 是 | 记录失败，冷却 30 s |
| HTTP 429（队列满） | 是 | 只记过载信号，软避让 2 s，不摘除 |
| HTTP 502/503/504 | 是 | 记录失败，冷却 30 s |
| HTTP 500（非流式或提交窗口内） | 是 | 记录失败，冷却 30 s |
| 提交窗口内 error chunk `code ∈ {429,500,502,503,504}` | 是 | 同上按 code 分类 |
| 提交点前上游 EOF / 连接断开（无语义 delta） | 是 | 记录失败，冷却 30 s |
| 其余 4xx（400/401/403/404/413） | 否 | 直接返回上游响应 |
| 提交点之后（已写字节）的任何失败 | 否 | 记录 `stream_errors_total`，原样转发错误/EOF |
| 首个语义事件超时（流式 30 s） | 是 | 记录失败，冷却 30 s |
| 非流式连接/5xx 早失败 | 是（一次） | 记录失败，冷却 30 s |
| 非流式生成超过 `non_stream_timeout_s=300` | 否（请求预算已耗尽） | 记录超时，返回 504 |

- fallback 目标排除刚失败的副本，并在其余健康/非冷却副本中按 least-loaded（平局用
  rendezvous / RR）选择；找不到候选则返回最后一次错误（连接错误 → 502/504 JSON）。
- 重试不改变已有 session 的粘性条目；新 session 的粘性条目按 Decision 3 在**提交后**写入
  实际服务副本。
- 重试的 headers 复用同一 `x-request-id`；body 只读一次。

### 4.3 提交窗口预读与上游流归属

- 上游响应 `Content-Type: text/event-stream` 时：
  1. 用 `client.build_request()` + `await client.send(request, stream=True)` 取得手动持有的
     `httpx.Response`；**不使用 `async with client.stream(...)`**，因为该上下文在 handler
     返回时退出会关闭上游，导致 `StreamingResponse` 生成器后续读不到数据（F3）。
  2. 用 `response.aiter_raw()` 读取并缓存原始字节，逐事件推进（空行分隔）；只对 `data:`
     的 JSON 做最小解析：若对象含 `error`，按 `error.code`（回退 `error.status`）分类；
     若 delta 有非空 content/tool_calls，或出现 finish_reason / `[DONE]` 作为合法终止，
     判定提交点。
  3. 预读循环每轮检查 `await request.is_disconnected()`；为真时 `await response.aclose()`、
     丢弃缓冲并立即结束（返回空/中止响应），保证预读窗口内也能释放上游 KV（F10）。
  4. 若出现可重试 error 或**提交点前 EOF**且 attempt 未用尽：`await response.aclose()`，
     丢弃缓冲，重试；此时客户端尚未收到任何字节。attempts 用尽才返回错误。
  5. 否则：返回 `StreamingResponse`；生成器先 yield 预读的原始字节，再继续
     `response.aiter_raw()`，并在 `finally: await response.aclose()` 中释放上游。
     `response` 的所有权在 handler 与生成器之间显式转移，不在 handler 返回时关闭。
- 预读期间遇到注释/keepalive 行：计入缓冲并按原顺序转发，不当作提交点；继续等待
  content/finish/error，受 64 KiB/`first_content_timeout_s` 约束。
- 非 SSE 响应：先完整读取（有界）body，再决定状态码/是否重试；避免把 retryable 状态码
  在已提交后才发现。
- 该机制把「提交前可重试」从口头语义变成代码保证：重试决策发生在 `StreamingResponse`
  创建与任何下游字节写出之前；chat 的 role chunk 不再破坏该保证。

## Decision 5：SSE 原样转发与取消传播

- 转发使用 `client.build_request("POST", url, content=body, headers=forward_headers)` +
  `await client.send(request, stream=True)` 手动持有 `response`，再 `aiter_raw()`；不解析、
  不重编码 JSON，保留 `[DONE]`、usage chunk、role chunk、空行与注释。**不得**在
  `async with client.stream(...)` 内预读后返回 `StreamingResponse`（F3）。
- 所有权：handler 完成预读与重试决策；`StreamingResponse` 的生成器接管 `response`，在
  `finally` 中 `await response.aclose()`。预读阶段异常/断开也走 `aclose()`。
- 请求头：转发所有 end-to-end headers（Authorization、Content-Type、Accept、User-Agent、
  `x-request-id`、所有 `x-asterwynd-*`）；去掉 hop-by-hop（`connection`、`keep-alive`、
  `proxy-*`、`te`、`trailer`、`transfer-encoding`、`upgrade`）、`host`、`content-length`。
- 响应头：去掉 hop-by-hop 与 `content-length`；保留 `content-type`；SSE 补
  `Cache-Control: no-cache` 与 `X-Accel-Buffering: no`；`x-request-id` 回显。
- 客户端断开：预读阶段每轮检查 `request.is_disconnected()`，为真立即 `aclose()` 上游并结束；
  提交后 ASGI 取消响应任务，生成器 `finally` 关闭上游连接，NanoServe 的
  `AsyncLLMEngine.generate` 在 `finally: engine.abort(seq_id)` 中释放 KV
  （`async_engine.py:106-110`）。
- 测试必须断言：客户端在预读阶段与提交后分别断开，上游 `/stats.active_requests` 都回到 0，
  且 `nanoserve_requests_total{status="aborted"}` 增加；不能只测「连接断了不报错」。
- **提交点前的 error/EOF**：router `aclose()` 上游、丢弃预读缓冲，在 ≤2 次尝试内重试
  fallback（见 Decision 4）；attempts 用尽才返回 502/504 JSON，SHALL NOT 把预提交 EOF 转发
  给客户端。
- **提交点后的 mid-stream error**：原样转发 error chunk + `[DONE]`，记录
  `stream_errors_total`；router 不假装成功。
- **提交点后的 EOF**：router 原样转发 EOF（不伪造 error chunk），记录 `upstream_truncated`
  日志/指标；**asterwynd 必须在 `[DONE]` 前 EOF 且无 `finish_reason` 时抛
  `LLMStreamError`**（Decision 7 / F4）。责任划分写死为“提交后 router 透传、客户端判失败”。
  router 判断 EOF 是否截断只需在转发字节流中扫描 `data: [DONE]` 哨兵（不解析/不重编码
  JSON）。
- 超时：connect 2 s、流式首个非空 content/提交点 30 s、chunk 间 idle 120 s、总时长 300 s；
  非流式 `non_stream_timeout_s=300`。超时分类见 Decision 4。

## Decision 6：健康检查与 engine `/ready` 存活

### 6.1 状态机

副本状态：`starting` → `healthy` ↔ `suspect` → `unhealthy`；`unhealthy` 探测成功 → `healthy`。

- 主动探测：每 `health_interval_s=1.5` GET `{replica}/ready`，connect/read 超时
  `health_timeout_s=0.5`；连续 `health_failures_to_remove=2` 次失败 → `unhealthy`；1 次成功 →
  `healthy`。启动期 `starting` 的失败不计入摘除（允许模型加载），但 `starting` 超过
  `startup_timeout_s=120` SHALL 转 `unhealthy` 并记录 `startup_timeout` 原因（F14）。
  `nanoserve_router_replica_state{replica,state}` 与日志必须区分 starting / unhealthy。
- 被动失败：连接错误、连接超时、5xx、首个语义事件超时 → 记录一次失败；连续 2 次被动失败 →
  `unhealthy`；任何成功响应清除 `suspect`。被动失败同时设置 `passive_cooldown_s=30` 的
  临时冷却，路由候选排除冷却中的副本。
- 429：只记过载信号 + `overload_soft_avoid_s=2`，不增加健康失败计数，不摘除。
- 主动探测不使用推理请求（避免污染前缀缓存/指标）；`/health` 只用于进程 liveness，
  `/ready` 用于可服务性。

### 6.2 NanoServe `/ready` 改动

- `AsyncLLMEngine` 暴露只读 `is_alive`：`_running and _thread is not None and
  _thread.is_alive() and not _stop.is_set()`。
- `server.py` 的 `/ready`：`is_alive` 为真 → 200 `{"status":"ready"}`；为假 → 503
  `{"status":"not_ready","reason":"engine_not_running"}`。`/health` 保持静态 200。
- 测试：engine 未启动/线程被停止后 `/ready` 503；正常启动 200；`/health` 不受影响。
- 这是 router 能区分「HTTP 活着但不再生成」的唯一可靠信号（grill D8/Q4）。

### 6.3 router 自身端点

- `/health`：200，返回 `{"status":"ok","replicas":{...}}`（进程存活，不代表可服务）。
- `/ready`：至少 1 个 healthy 副本 → 200；否则 503。
- `/metrics`：router 自有 registry。
- 无 healthy 副本时 `/v1/*` 返回 503 JSON（非 SSE），错误体为 OpenAI error envelope。

## Decision 7：指标、日志与 asterwynd SSE 错误

### 7.1 router 指标（独立命名空间）

| 指标 | 类型 / labels | 用途 |
|---|---|---|
| `nanoserve_router_requests_total` | counter `{replica,status,policy,stream}` | 请求终态；status 含 ok/upstream_error/client_error/no_replica/aborted |
| `nanoserve_router_affinity_decisions_total` | counter `{key_type,result}` | key_type=session/prefix_group/round_robin/random；result=sticky/rendezvous/rr/random/load_fallback |
| `nanoserve_router_retries_total` | counter `{reason}` | 原因：connect/429/5xx/first_event_error/commit_timeout |
| `nanoserve_router_fallbacks_total` | counter `{reason}` | 负载/健康 fallback |
| `nanoserve_router_upstream_first_semantic_event_seconds` | histogram `{replica}` | router→副本首个 content/finish/error 事件，只用于定位，不替代端到端 TTFT |
| `nanoserve_router_inflight` | gauge `{replica}` | 负载兜底输入 |
| `nanoserve_router_replica_state` | gauge `{replica,state}` | state=starting/healthy/unhealthy；区分启动与故障 |
| `nanoserve_router_session_map_entries` | gauge | 粘性表水位 |
| `nanoserve_router_stream_errors_total` | counter `{replica}` | mid-stream error chunk |
| `nanoserve_router_upstream_truncated_total` | counter `{replica}` | 上游无 `[DONE]`/finish 的 EOF（仅日志/指标，不合成 chunk） |
| `nanoserve_router_commit_window_overflow_total` | counter | 64 KiB 内未出现提交点，被迫提交 |

- 不聚合/拼接副本的 `nanoserve_*` 指标（同名冲突）；benchmark harness 在每臂前后分别 scrape
  每个副本 `/metrics`，对 `prefix_cache_hit_tokens_total` 与 `prompt_tokens_total` 求差汇总。
- 日志：结构化字段 `request_id`、`policy`、`key_type`、`replica`、`attempt`、`status`、
  `first_byte_ms`、`retry_reason`；不记录 prompt/body 内容。
- `x-request-id`：客户端已有则原样转发；缺失则 router 生成并在响应回显；上游 NanoServe
  已有从请求头继承 `x-request-id` 的行为（`server.py:215`）。

### 7.2 asterwynd SSE 错误

- `_stream_chat_impl` 遇到 `data` 含非空 `error` 且无正常 choices 时，抛
  `LLMStreamError(message, code)`（`agent/llm.py` 新增异常类型），不再 `continue` 成空回复。
- `_stream_events` SHALL 显式上报 `[DONE]`（例如 yield 一个结束哨兵/返回 done 状态），
  `_stream_chat_impl` 跟踪 `saw_done` 与 `finish_reason`。若流在 `[DONE]` 前 EOF 且
  `finish_reason` 为空，抛 `LLMStreamError("stream ended before [DONE]")`；不得用已有半截
  delta 构造成功 `complete`（F4）。若已收到 `finish_reason` 但缺 `[DONE]`，数据已完整，可接受。
- 异常沿既有 run 失败路径传播；trace/`llm_error` 记录 `error_type` 与有界 detail。
- 该行为只影响错误/截断流；正常 delta、usage、finish、`[DONE]` 语义不变。
- spec delta：`observability` 的「LLM 错误可观测化」MODIFIED（含 error chunk 与无 `[DONE]`
  截断两个场景）。

## Decision 8：副本资源约束与 benchmark 方法

### 8.1 资源与钉核

- 环境：4 vCPU、7.4 GB RAM、无 GPU、磁盘剩余约 2.2 GB。
- 2 个 `--tiny` 副本：实测各约 282 MB RSS，合计 <0.6 GB；router 因 `import nanoserve` 会
  拉起 torch，实测峰值 RSS ≈ 227 MB（不是早期估计的 <150 MB）；router + driver + 2 副本
  <1.5 GB，内存足够。
- 钉核：副本 1 `taskset -c 0,1`、副本 2 `taskset -c 2,3`；**必须显式传
  `--num-threads 2`**（`server.py:731` 默认 4，`:756` 会覆盖 OMP/MKL），同时设
  `OMP_NUM_THREADS=2`、`MKL_NUM_THREADS=2`。harness 记录每条副本命令、taskset 输出与
  `torch.get_num_threads()` 实际值；若 `taskset` 不可用，记录回退并降低结论强度。
- tiny 模型：4 层、hidden 128、GQA、vocab 256、随机权重；不下载大模型。真实 SmolLM-135M
  仅可选，需先确认磁盘，非本 change 验收。

### 8.2 Workload（三策略 × 两个独立 cold arm + contention）

- **W2-primary 多轮尾部**：2 个 prefix-group × 2 个 session = 4 session × 6 轮 = 24 请求/臂；
  每个 session 串行，4 个 session 并发，最多 4 in-flight。请求走
  `/v1/chat/completions`（asterwynd 的唯一聊天路径），每轮 prompt = 128-token 共享
  system/tools（每组一份；ASCII；ByteTokenizer 下 1 token = 1 byte）+ 每 session 独有、每轮约
  96 tokens 递增的会话历史。2 组设计让 rendezvous 有机会把负载分到两个副本；harness 必须
  报告实际每副本份额，若仍 4/0 则如实记录，不能把它解释成容量对等。
- **W1-shared 独立冷启动 arm**：单独一臂，2 prefix-group × 2 session × 1 轮 = 4 请求；
  每臂前重启副本并等副本/router `/ready`，臂前后分别 scrape 每个副本，得到该臂自己的聚合
  命中比例。W1 与 W2 各自冷启动、各自 reset/scrape，不依赖 W2 的 round-1 barrier；两者
  差值仍只是「共享前缀 vs 多轮尾部」的聚合代理，不是逐请求分解。
- **W3-contention fallback 子轮次**：只跑 `prefix_affinity`，8 个 session、2 个 prefix-group、
  `max_inflight_per_replica=2`，显式触发负载兜底并单独报告 fallback 计数/份额；用于验证 F5
  的“首轮 fallback → 次轮粘到实际副本”。它是 fallback 机制子实验，不参与三策略主表。
- 三策略：`round_robin`、`prefix_affinity`、`random`（`--random-seed` 固定；不写粘性表）。
  random 是区分「RR 特有问题」与「无亲和一般问题」的 baseline（F6）。
- 每臂开始前重启两个副本，等副本 `/ready` **且 router `/ready`** 再发首批请求（F7）。
- 3 次重复取中位；固定 seed、到达顺序与 workload JSON/校验和。

### 8.3 指标与报告（可归因口径）

- **主指标（整臂聚合，可测）**：命中 token 比例 =
  `ΣΔprefix_cache_hit_tokens / ΣΔprompt_tokens`（harness 在每臂前后分别 scrape 每个副本并
  求和）。同时报告每副本请求份额、总并发、有效核数、fallback/retry 计数。
- **收益拆分（聚合代理，不做 per-request 归因）**：W1 独立冷 arm 的 1 轮命中比例 vs W2
  独立冷 arm 的全 6 轮命中比例；两臂各自 reset/scrape，差值近似解释为尾部贡献。**不承诺**
  精确的 per-session/per-turn 命中归因：并发窗口内 scrape 增量会混入其他 session，请求级
  cached-token 暴露 deferred（F8）。
- **次指标**：客户端 TTFT p50/p99、e2e、错误/重试数。TTFT 定义为客户端收到首个**非空
  content delta**（completions 为首个非空 `text`）的时间，不是 role chunk、不是首个 `data:`
  （F2）。同时用副本 `nanoserve_ttft_seconds` 交叉校验；加 fake upstream（先 role、延迟 N ms
  后 content）单测锁定语义。
- **公平性**：逐臂报告每副本份额与实际使用核数；p99 不是容量归一化后的比较——affinity 若
  集中到单副本，p99 变差是机制取舍，必须与命中指标一起解释，不能只报 p99 结论。
- 报告：JSON（环境、workload 校验和、实际 `torch.get_num_threads()`/taskset、每臂 raw +
  median、份额、fallback/retry、限制）+ Markdown 摘要；明确 CPU-only、2 副本同机、tiny 随机
  权重、非生产 HA、不声称统计显著。
- tiny 模型 cold/warm TTFT 实测重叠（grill Q6），所以主证据是命中 token；若 TTFT 无显著差异，
  报告必须解释机制指标才是主证据，而不是得出「亲和无效」的结论。

## Decision 9：测试策略

| 层 | 覆盖 | 断言要点 |
|---|---|---|
| 纯函数单测 | rendezvous 确定性/最小迁移、粘性 LRU、选择优先级、三策略（含 seeded random 不写粘性表）、负载兜底、重试分类、提交窗口解析、startup 超时 | 相同输入相同结果；副本增删只迁移对应 key；无 Python `hash()`；random 固定 seed 可复现 |
| router 集成（fake 副本） | chat 先 role 后 error 仍可重试、SSE 原样字节、提交窗口预读后 response ownership、预读阶段断开、已提交不重试、非流式重试、400 不重试、body 复用、header 转发/剥离、503 no replica | 客户端收到的字节与上游一致；handler 返回后预读字节仍送达；重试次数/metric 精确；断开后上游被 `aclose()` |
| router 集成（真实 tiny 副本） | 亲和/粘性、首轮 fallback 后次轮粘到实际副本、RR 交替、健康摘除/恢复、startup 超时、客户端断开 abort | `/stats.active_requests` 回 0、aborted 计数增加；同 session 次轮回 fallback 副本 |
| asterwynd 单测 | A 的 `serving.emit_metadata_headers` 门控、header 发出、`StablePrefixPlan` prefix-group 稳定/敏感/跨 provider、并发隔离、SSE error、无 `[DONE]` 截断、`x-request-id` 默认关闭不发送 | 默认关闭请求无新 header；两并发 run 的 session id 不交叉；截断流抛 `LLMStreamError` |
| asterwynd E2E | fake router（本地 ASGI/HTTP）+ `OPENAI_BASE_URL` | headers 到达 router；流式内容完整；error/截断传播 |
| benchmark harness | workload 形状（W1/W2/W3 各自 cold reset 与臂前后 scrape）、metric 差值、固定 seed、`--num-threads 2`、router `/ready` 等待、TTFT 语义（role 不算） | 无网络/无大模型；重复结果可复现；W1 不依赖 W2 round-1 barrier；份额/线程数/校验和写入 JSON |

- 先红后绿：每个行为先加失败测试；关键断言做变异验证（改坏策略/去掉预读/去掉 abort →
  测试变红 → 还原）。
- 所有测试不依赖真实网络/外部 provider；真实 tiny 副本用本地端口与随机初始化权重。

## Interfaces

### HTTP

| 端点 | 行为 |
|---|---|
| `POST /v1/completions`、`POST /v1/chat/completions` | 代理；流式 SSE 原样转发；支持重试/fallback |
| `GET /v1/models` | 代理到健康副本（按策略选择，通常 RR/rendezvous） |
| 其他 `/v1/*` | 通用反向代理（方法/body 原样；SSE 按 content-type 处理） |
| `GET /health` | router 进程 liveness |
| `GET /ready` | 至少 1 个 healthy 副本 |
| `GET /metrics` | router 自有 Prometheus 指标 |
| 非 `/v1/*` | 404 |

### CLI / 配置

```text
python -m nanoserve.router \
  --replica http://127.0.0.1:8001 \
  --replica http://127.0.0.1:8002 \
  --policy prefix_affinity \
  --host 0.0.0.0 --port 8000
```

可调项（全部有安全默认）：`--policy round_robin|prefix_affinity|random`、`--random-seed 0`、
`--session-map-size 4096`、`--max-inflight-per-replica 8`、`--health-interval-s 1.5`、
`--health-timeout-s 0.5`、`--startup-timeout-s 120`、`--passive-cooldown-s 30`、
`--overload-soft-avoid-s 2`、`--connect-timeout-s 2`、`--first-content-timeout-s 30`、
`--non-stream-timeout-s 300`、`--chunk-idle-timeout-s 120`、`--total-timeout-s 300`、
`--max-attempts 2`、`--max-body-bytes 8388608`、`--prefetch-max-bytes 65536`。
非法值 fail fast；至少 1 个 replica；replica URL 规范化后去重。

### 错误 envelope

- 无健康副本 / 连接失败耗尽重试：`503` 或 `502` JSON `{"error":{"message","type","code"}}`，
  与 NanoServe 的 error 形状一致；流式请求在未提交前也用 JSON 状态码（客户端
  `raise_for_status_with_body` 可读）。
- 上游非重试 4xx：原样返回状态与 body。

## Prototype Boundaries：must-ship vs deferred

### Must-ship（D 的验收面）

- nanoserve：独立 router 进程/entry point/CLI；`round_robin` + `prefix_affinity` + seeded
  `random`；rendezvous；有界 session LRU 且记录实际服务副本；负载兜底；提交窗口前重试
  （≤2 次，chat role chunk 后 error 仍可重试）；手动持有上游 response + 提交窗口预读 + 原样
  转发；预读与提交后断开均关闭上游；主动 `/ready` + 被动熔断 + startup 超时；
  `nanoserve_router_*` 指标（含 replica_state）；`/health`、`/ready`；NanoServe `/ready`
  engine liveness；httpx 运行时依赖。
- asterwynd：复用 A 的 `RequestMetadata.to_headers()` / `StablePrefixPlan` 与
  `serving.emit_metadata_headers` 门控（新 header 含 `x-request-id` 仅开启时）；D 不新增
  header 生产者；`OPENAI_BASE_URL` 指向 router；SSE error 与无 `[DONE]` 截断抛
  `LLMStreamError`；默认关闭无行为变化；fake router 端到端。
- 测试：上述 Decision 9 的单元/集成/E2E；真实 2 tiny 副本冒烟；预读阶段与提交后断开 abort
  断言；chat role chunk 后 error 重试；TTFT 首个 content delta 语义。
- Benchmark：3 策略 × W1/W2 + W3 contention × 3 次重复；JSON + MD；整臂聚合命中 token +
  每副本份额为主指标；TTFT 为首个 content delta；记录 `--num-threads 2` 实际值；边界说明。
- 文档：nanoserve `README.md` + `docs/router.md`；asterwynd README/README_EN + architecture
  + agentic serving 文档；backlog/change 归档；PR 关联 #344。

### Deferred（显式不承诺）

- mid-stream 透明重试 / 断点续传。
- 跨副本 KV 传输、全局 KV 索引、订阅引擎 KV 事件（precise routing）。
- 动态权重、一致性哈希迁移、副本集合变化时迁移粘性表（rendezvous 只做最小重映射）。
- TLS 终止、OAuth、多租户、认证/计费、请求体改写、多模型路由。
- 粘性表持久化/分布式状态；router 多 worker/多进程。
- body 顶层 metadata / `extra_body` 别名。
- priority/deadline/workflow 调度语义（C）；prefix epoch/compaction 语义（B）。
- 真实 asterwynd→NanoServe tool-call 链路（NanoServe chat 只消费 string content、忽略
  tools 且拍平 role/content）；D 只做 fake router E2E + 文本形状 tiny 冒烟。
- per-session/per-turn 命中归因、请求级 cached-token 暴露、串行 tail 子实验；D 只做 W1/W2
  聚合对比。
- torch-free / 懒加载 router；本 change 接受 `import nanoserve` 拉起 torch（约 227 MB RSS）。
- 真实 SmolLM 大规模跑分、跨机/GPU、统计显著性声明。
- asterwynd 真实 replay 全链路（依赖真实 router + 副本；D 只做 fake router E2E 与文本形状
  tiny 冒烟）。
- router Web UI、trace 可视化、按 session 限流/admission control。

### 04:00 降级线

若时间不足，按以下顺序砍：① random baseline 保留（结论需要）；② W1 独立冷启动共享前缀
arm 降为可选（W2 与 W3 保留）；③ 真实 tiny 副本集成测试改为手动 smoke（保留 fake 副本
集成）；
④ 文档压缩为 README 小节 + benchmark 摘要。**不砍**：亲和/粘性（含实际目标写入）/负载兜底/
提交窗口重试（含 role chunk）/SSE/健康/`/ready`/无 `[DONE]` 截断/默认关闭的 asterwynd
行为与对应测试。

## Impact Analysis

- 代码：asterwynd 侧复用 A 已落地的 `agent/request_trace.py`
  （`RequestMetadata.to_headers()`、`StablePrefixPlan`、ContextVar 生产者）与
  `agent/loop.py` / `agent/config.py` / `agent/main.py` 的 `emit_metadata_headers` 接线；
  D 只改 `agent/llm.py`（`LLMStreamError`、`[DONE]` 哨兵上报）、`agent/openai_llm.py`
  （in-band error / 截断抛错、复用 A 的 `_request_headers()` 门控）、
  `agent/request_trace.py`（`SSEChunkInfo.error_code`）并新增客户端测试。nanoserve 侧新增
  `nanoserve/router/`，修改 `nanoserve/server.py`、`nanoserve/async_engine.py`、
  `pyproject.toml`。
- 行为：默认关闭时 asterwynd 请求字节不变（含不发送 `x-request-id`）；开启后只新增 headers。
  NanoServe `/ready` 在 engine 不存活时由 200 变 503（明确的行为变更，文档与测试同步）。
  asterwynd 流式调用在 error chunk 或 `[DONE]` 前截断时由「成功空/半回复」变为失败。
- 资源：router 因 `import nanoserve` 拉起 torch，实测约 227 MB RSS；benchmark 副本必须显式
  `--num-threads 2`，否则 OMP/MKL 设置被覆盖。
- 规格：`configuration` ADDED 1 条；`observability` MODIFIED 1 条（新增无 `[DONE]` 截断场景）。
- 文档/benchmark：见 proposal 与 tasks；benchmark 结果落在 nanoserve `benchmarks/results/`。
- 不影响：AgentLoop 停止条件、tool-call 协议、上下文构建顺序、benchmark runner、NanoServe
  生成/调度/KV 实现（除 `/ready`）。
- 未决影响面：无。A 的 metadata/配置契约已落地（D 已 rebase 到
  `agentic-serving-bench/2026-12-03` @ `989877df`），D 只复用、不复制。

## Risks

| ID | 风险 | 缓解 |
|---|---|---|
| R1 | `/health`/`/ready` 静态 200 导致假健康 | D 内改 NanoServe `/ready` 为 engine liveness；router 只以 `/ready` 为主动判据 |
| R2 | SSE error / 无 `[DONE]` 截断被静默吞掉 | router 提交窗口预读重试；asterwynd 对 error chunk 与无 `finish_reason` 的 EOF 抛 `LLMStreamError`；测试覆盖 |
| R3 | 共享 LLM 的 metadata 竞态 | per-request 参数/局部变量，不挂对象字段；并发隔离测试 |
| R4 | CPU 噪声/tiny TTFT 重叠导致错误结论 | `taskset` + 显式 `--num-threads 2`（覆盖 server 默认 4）+ 命中 token 主指标 + 3 次重复 + 记录实际线程数 |
| R5 | RR baseline 被单轮 workload 美化 | W2 多轮尾部 + W1 独立冷启动共享前缀 arm + random baseline + 每副本份额 |
| R6 | 取消传播未覆盖 HTTP 层/预读窗口 | 真实 tiny 集成分别测预读阶段与提交后断开，断言 upstream active_requests=0 + aborted 计数 |
| R7 | A 契约漂移；httpx 依赖 | A 已落地（rebase `989877df`）；D 只复用 `RequestMetadata.to_headers()` / `StablePrefixPlan` / `serving.emit_metadata_headers`，不复制 header 生产者；PR base 指向 A 分支（stacked）；双侧 conformance test |
| R8 | 亲和热点/公平性 | in-flight 上限 + 429 软避让 + least-loaded fallback；报告每副本份额/有效核数，p99 不作容量归一化 |
| R9 | 指标口径/命名冲突 | router 独立 `nanoserve_router_*`；harness 按副本 scrape 求差；TTFT 在首个非空 content delta 测 |
| R10 | 磁盘/模型边界 | 只用 tiny；真实模型可选且需先确认 2.2 GB 空间 |
| R11 | 新 session 首次 fallback 写错粘性目标 | 提交后只写实际服务副本；首轮 A 超限 → 落 B → 次轮回 B 的集成测试 |
| R12 | 粘性表重启丢失 | 有界内存、不持久化；一次冷重亲和可接受并写入边界 |
| R13 | chat role chunk 使“首事件 error 重试”失效 | 提交窗口扩展到首个 content/tool_calls/finish/error；role-only 只缓冲；chat 专用 queue-full/504 测试 |
| R14 | `client.stream` 上下文提前关闭上游 | 手动 `client.send(stream=True)`；生成器接管 `response` 并 `finally aclose()`；handler 返回后字节仍送达的测试 |
| R15 | `starting` 永久不摘除 | `startup_timeout_s=120` 转 unhealthy；`replica_state` 区分 starting/unhealthy |

## Alternatives Considered

- **把 router 做进 NanoServe 进程**：单副本成为网关单点，生命周期耦合，其他客户端无法复用。
- **router 放 asterwynd**：只能服务 asterwynd，违背通用 gateway 目标，且 asterwynd 需承担
  多副本健康检查与 SSE 代理。
- **body metadata / `extra_body`**：NanoServe `extra="ignore"` 静默丢弃，OpenAI 官方端点可能
  400；header 是唯一跨 provider 安全通道。
- **一致哈希环**：需要环状态与副本变更迁移；rendezvous（HRW）无状态且最小迁移更简单。
- **只用 session id 或只用 prefix-group**：前者不共享跨 session 稳定前缀，后者无法区分
  session 尾部；两层 key + 粘性表覆盖两者。
- **完整缓冲上游响应再转发以换取重试**：破坏流式与 TTFT；D 只做提交窗口预读。
- **以「首个 data 事件」为提交点**：chat 的 role chunk 会在 error 之前到达，使重试与首字节
  超时失效；改为首个 content/tool_calls/finish/error。
- **在 `async with client.stream(...)` 内预读后返回 StreamingResponse**：上下文退出即关闭上游；
  改为手动 `client.send(stream=True)` 并由生成器 `aclose()`。自定义 ASGI response 在
  `http.response.start` 前预读也可行，但实现面更大，原型不选。
- **推理探针健康检查**：污染前缀缓存/指标并放大小模型抖动；用 `/ready`。
- **合并副本 Prometheus registry**：同名 metric 冲突；harness 分副本 scrape。

## Pre-Implementation Review

- 本设计吸收 grill 的 D1–D11 与 Q1–Q8 用户确认（记录在 `reviews/grill-design.md` 的
  `## User Confirmation`，用户预授权 2026-12-03）。
- 已解决的取舍：router 位置（Q1）、两层亲和 key（Q2）、重试边界（Q3）、健康（Q4）、
  SSE/取消（Q5）、资源与 demo（Q6）、指标口径（Q7）、原型裁剪（Q8）。
- **对抗审阅 R1（`reviews/grill-adversarial.md`）出口 `BLOCKED`，本版逐项修复**：
  - F1 major：提交窗口改为首个 content/tool_calls/finish/error；chat role-only 只缓冲，
    queue-full/504/dead-engine 在 role chunk 后仍可重试；流式超时改为首个 content 超时。
  - F2 major：TTFT 改为首个非空 content delta，增加 fake upstream role→delay→content 测试
    与副本 `nanoserve_ttft_seconds` 交叉校验。
  - F3 medium：改用 `client.send(stream=True)` 手动持有 response，生成器 `finally aclose()`；
    增加 handler 返回后预读字节仍送达的测试。
  - F4 medium：asterwynd 显式跟踪 `[DONE]`/`finish_reason`，无 `[DONE]` 且无 `finish_reason`
    的 EOF 抛 `LLMStreamError`；observability delta 增加场景。
  - F5 medium：粘性表在提交后写实际服务副本；新 session 首次 load fallback 写 B 而非 A；
    增加「首轮 A 超限→落 B→次轮回 B」测试。
  - F6 medium：`RouterConfig`/CLI 增加 `random` + `--random-seed`，不写粘性表，固定 seed 可
    复现；benchmark 使用该策略。
  - F7 medium：workload 改为 2 prefix-group × 2 session，并增加 W3 contention（8 session 或
    `max_inflight_per_replica=2`）触发 fallback；每臂等 router `/ready`；报告份额/有效核数，
    p99 不作容量归一化。
  - F8 medium：删除并发下 per-turn scrape 归因；主指标为整臂聚合 + 每副本份额，W1/W2 聚合
    差值拆分共享前缀/尾部；per-session 归因 deferred。
  - F9 medium：benchmark 副本显式 `--num-threads 2`，记录 `torch.get_num_threads()`/taskset。
  - F10 medium：预读循环检查 `request.is_disconnected()` 并 `aclose()` 上游；增加预读阶段
    断开测试。
  - F11–F16 minor/nit：router RSS 更新为约 227 MB（torch 依赖，懒加载 deferred）；prefix-group
    曾按固定遍历/16-hex 向量设计，A 落地后改为复用其 `StablePrefixPlan`（`sha256:<64 hex>`）
    并写清 MemoryIndex 稳定性边界；非流式独立 300 s 超时；
    `starting` 120 s 转 unhealthy + `replica_state`；`x-request-id` 仅在 metadata 开启时发送；
    proposal/README 显式声明真实 tool-call 链路 deferred。
- **修复验证 R2 的两个 partial medium 已收敛**：
  - F1 partial：统一提交语义为「首个语义 content/tool_calls delta 或合法空完成终止」；
    error/EOF 在提交前一律可重试、不转发；提交后才透传 error/EOF。
  - F8 partial：W1 改为独立冷启动 arm（自己的 reset 与臂前后 scrape），不再依赖 W2 的
    round-1 barrier；W1/W2 差值只是聚合代理。
- 本版不预写 PASS：在独立修复验证把 medium+ 清零、出口更新为 `PASS`（或用户明确裁决）之前
  不进入实现。
- 剩余风险：tiny 模型 TTFT 噪声（R4）、亲和热点（R8）、`random` 策略仅作 baseline（R5）；
  A 契约已落地并 rebase（R7 已关闭，只保留分支漂移的 conformance 检查）。均已给出缓解与
  报告口径。
