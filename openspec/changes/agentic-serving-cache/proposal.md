# Proposal: Agentic Serving 会话感知前缀缓存（session pin lease + prefix epoch）

关联 issue：[#342](https://github.com/Xingkai98/asterwynd/issues/342)（本 change 的跟踪入口）。
系列前置：`agentic-serving-bench`（A，issue #341）；本 change 是 B，分支从 A 分支创建，PR base 先指向 A 分支（stacked）。
基线：Asterwynd `master` @ `ac3d4648`；A 分支 `agentic-serving-bench/2026-12-03` @ `989877df`
（含权威 metadata 契约 commit `644721f1`，`StablePrefixPlan`/`collect_stable_system_blocks`
为唯一前缀 hash 实现）；NanoServe `/root/code/nanoserve-repo` @ `9972d33`。

## Change Type

- primary: feature
- secondary: []

## Why

Agent 会话天然多轮：同一 workflow 的多个并行子 agent 共享 system prompt、工具 schema 与仓库上下文；
一轮对话里绝大多数 token 是上一轮已经算过的前缀。asterwynd 目前依赖 Anthropic `cache_control`
获得服务端前缀缓存，但本地/自托管 OpenAI-compatible 推理后端（NanoServe）只有**请求内**的
block hash prefix cache：缓存块在容量压力下按纯 LRU 驱逐，decode 产生的输出块从不入 hash，
且客户端没有稳定的 session/prefix 标识（`nanoserve/block_manager.py:95-149`、
`nanoserve/block_manager.py:158-169`）。

这会造成三个具体问题：

1. **第一次工具暂停就可能丢掉热前缀**：turn 1 完成后，prompt 块只是 unpinned 的 `cached_lru`；
   agent 在工具执行/审批中等待数秒到数分钟，其他请求在容量压力下按 LRU 驱逐这些块；turn 2 命中 0，
   整段会话可能反复「重算 → 被驱逐」。
2. **跨子 agent 共享只靠偶然命中**：并行子 agent 的 system/tool 前缀字节一致，但没有统一
   serving session/prefix 分组，缓存命中没有 pin 保护，也无法按 workflow 优先级保护关键路径。
3. **compaction / 稳定前缀变化后旧 lease 无法显式失效**：AutoCompact 或稳定 system 内容变化后，
   旧 pin 只能等 LRU/TTL 自然淘汰，既浪费 KV，也占用 per-session cap。

本 change 在 NanoServe 引擎侧实现**引擎自有的会话 pin lease**（不要求客户端显式 unpin）：
携带 session+prefix-group 的请求在**首次成功 prefill 后主动 pin prompt 的有界头部**（不 pin
一次性长尾），TTL/cap/priority 回收；在 asterwynd 客户端侧**消费 A 已冻结的 metadata 契约**
（`agent/request_trace.py::RequestMetadata`、`serving.emit_metadata_headers`、稳定前缀 helper），
只补充「父 serving session 解析 + root 独占的 session 级 epoch 状态 + resume 持久化 + root 的 compaction/指纹变化递增；subagent 只继承不 bump」。
纯 CPU tiny 模型上可复现 cache on/off 与 pins on/off 的命中 token/TTFT 相对对比；不声称 GPU、
kernel 或量化收益。

## What Changes

1. **消费 A 的权威 metadata 契约（唯一 producer）**：使用 A 的 `RequestMetadata` 与
   `to_headers()`：`x-asterwynd-session-id`、`x-asterwynd-prefix-group`（`sha256:<64 hex>`）、
   `x-asterwynd-prefix-epoch`、`x-asterwynd-workflow-id`、`x-asterwynd-node-id`、
   `x-asterwynd-priority`、`x-asterwynd-deadline-ms`、`x-request-id`；配置门控使用 A 的
   `serving.emit_metadata_headers`。**B 不新增配置键、不新增 producer、不重算 prefix hash。**
   NanoServe 按 A 的 `from_headers()` 语义解析：缺失→默认，非法→默认+诊断，不得 500。
2. **Serving session / trace 身份分离**：`x-asterwynd-session-id` 使用父 serving session；
   子 agent 的 trace `session_id`（subagent_id）不再冒充 serving session。A 的 trace schema
   增加 `serving_session_id` 与 `metadata_emitted`，trace→workload 导出仅在
   `metadata_emitted=true` 时用 `serving_session_id` 作为 replay header 的 session；
   否则省略 session/epoch，不回落 subagent_id。
3. **Session pin lease（引擎）**：请求带 session+prefix-group 时，首次成功 prefill 后按前缀顺序
   pin prompt 的**有界头部**（最多 per-session cap 个 full block），不 pin 输出 token/一次性尾部；
   pin 使用 refcount 语义，pinned block 不进入 `cached_lru`，`num_free_blocks` 自然扣除。
   lease 带 idle TTL（默认 300s）、全局/单会话块 cap、全局 lease 数 cap；到期、epoch 提升、
   容量压力自动回收；客户端无需 unpin，取消/崩溃不永久泄漏。无 session 或 group 的请求不 pin，
   只享受普通 prefix match。
4. **可触达的优先级回收**：在 scheduler 的容量预检之前增加显式 `reclaim_for_capacity` 入口：
   admission / decode / prefill 在 `cap < 1` 时先回收过期与低 priority lease，再决定是否 preempt
   running；保证 `pin_evictions{reason=priority}` 由真实引擎路径产生，并有 engine 级压力测试。
5. **Prefix epoch / 失效**：epoch 按 **serving session** 单调递增；`compact_if_needed` 返回 True
   或同一 run 的稳定 prefix group 变化时 +1；引擎收到更高 epoch 时释放该 session 全部低 epoch lease；
   更低 epoch 的迟到请求不建立/不刷新 pin。epoch 随 `SessionSnapshot` 持久化，resume/客户端重启后
   不回退（旧快照无字段时用时间高水位兜底）。
6. **客户端增量（不做第二套契约）**：在 A 的 `_call_llm` metadata 构造处填充 serving session
   与 epoch；子 agent 继承父 serving session/state；无父 state 的 workflow/benchmark 子 run
   不发 session/epoch header（不把 subagent_id 当 serving session）；compaction/fingerprint
   变化递增 session epoch；vision 400 重试的所有 attempt 复用同一 per-request headers。
7. **指标**：pin 命中 token（与 block_manager match-time 口径同源）、pinned blocks、pin refs、
   lease 数、pin evictions（按 reason，单位=释放的 pin 引用）、cap/skip 计数；挂 `/stats` 与 `/metrics`。
8. **兼容**：无 metadata 或未开启配置时，引擎与客户端行为逐字节保持现状；现有 block hash cache、
   `match_prefix`、`free_sequence`、LRU 测试不变；Anthropic 路径不变。

## Capabilities

### New Capabilities

无。B 不新建能力域。

### Modified Capabilities

- `agentic-serving`（A 新建的能力域）：追加「serving session 身份与 epoch 状态」Requirement；
  明确 B 消费 A 的 `RequestMetadata`/header/配置门控，不另起 producer 或配置键。
- `observability`：追加 trace `serving_session_id` 与 `metadata_emitted` 字段，区分
  run/session（subagent_id）与 serving 父 session；header 与 trace 必须来自同一
  `RequestMetadata`，未实际发射 headers 时 `metadata_emitted=false`。
- `benchmark`：追加 trace→shape 导出的条件语义——仅 `metadata_emitted=true` 时使用
  `serving_session_id` 作为 replay header session；否则省略 session/epoch，禁止回落
  subagent_id，保证 replay 的 pin 分组与线上一致。

## 需求（客户端契约，engine internals 见 design / NanoServe docs）

1. **唯一 producer**：OpenAI-compatible 请求 metadata SHALL 来自 A 的
   `agent/request_trace.py::RequestMetadata` 与 `to_headers()`；B SHALL NOT 新增第二套 header
   构造器、`serving.metadata_headers` 配置键或 `agent/serving_metadata.py` producer。
   SHALL NOT 重算第二套 prefix hash；稳定前缀 SHALL 完全使用 A 的
   `StablePrefixPlan`/`build_stable_prefix_plan`：cacheable system blocks 由 A 模块的
   `collect_stable_system_blocks` 独立统计，稳定 tools 按 selector 关闭（全部 outbound）/
   开启（连续 stable 前缀）语义确定，结果 `prefix_group` 为 `sha256:<64 hex>`。
2. **配置门控**：metadata 发射 SHALL 由 A 的 `serving.emit_metadata_headers`（默认 false）控制；
   B SHALL NOT 新增平行开关；关闭时请求 body/headers 与现状逐字节一致。
3. **Serving session 身份**：`x-asterwynd-session-id` SHALL 是父 serving session id；子 agent
   SHALL 继承父 session，SHALL NOT 使用 trace 的 subagent_id 作为该 header。没有父 serving
   state 的 workflow/benchmark 子 run SHALL NOT 发送 session/epoch header（可发 workflow/node）。
4. **Prefix group**：SHALL 使用 A 的 `StablePrefixPlan` 算法：`sha256:<64 hex>`，输入为
   model + **独立于 Anthropic `CachePlan` 统计的 cacheable system blocks** + 稳定 tools
   （selector 关闭时全部 outbound tools；开启时为 outbound 顺序中连续 stable 前缀）。
   fingerprint SHALL NOT 读取 tokenizer、`CachePlan.stable_system_block_count` 或另算第二套
   hash（selector 开启时该值为 0 只是 Anthropic tool-only 断点语义）。无稳定前缀时 group
   为 null 且不发送 header；B 复用 A 的 `collect_stable_system_blocks`，保持 `CachePlan` 与
   Anthropic `cache_control` 行为不变，并补「selector-on fingerprint 含 system blocks 且
   tools 仅连续 stable 前缀」+「Anthropic selector-on 仍 tool-only」测试。
5. **Epoch**：SHALL 按 serving session 维护非负单调整数，**归 root/session-owner loop 所有**；
   仅 root 的 `compact_if_needed` 成功或 root 自己的稳定 prefix group 变化时 +1。
   子 agent SHALL 只继承父 epoch，SHALL NOT 递增 epoch；子 agent 的稳定前缀变化 SHALL 形成
   新 prefix group（同一 epoch），旧 group 由 TTL/会话 cap 回收。普通消息/工具结果/流式增量
   不递增；epoch SHALL 在**唯一写者（root）**递增后、首次使用新 epoch 发请求之前
   **write-ahead 持久化**（snapshot 字段 + 原子 sidecar），resume 时 SHALL 取
   `max(durable epoch, wall-clock 高水位)`，保证崩溃/强杀后也不回退；旧快照无字段时同样用
   时间高水位兜底。epoch 只通过 header 通知引擎。
6. **Per-request 传递**：metadata SHALL 逐请求构造、经 ContextVar 传给当次 provider 调用，
   SHALL NOT 存在 LLM 对象字段/全局可变容器；并发子 agent 不串写；vision 400 重试的所有
   attempt SHALL 复用同一 headers。
7. **Priority**：本 change 客户端 SHALL NOT 设置 priority（`MetadataOverrides.priority`
   缺省 → header 省略，引擎按 0）；非 0 priority 的调用方覆盖、deadline/critical-path 计算
   属 C；引擎 SHALL 能解析并按 priority 回收 pin，测试可直接构造 header。
8. **无 unpin 依赖**：客户端 SHALL NOT 被要求发送显式 unpin 或 session-end 请求；引擎 SHALL
   通过 TTL、cap、epoch、容量压力回收。
9. **Anthropic 不变**：Anthropic provider 的 `cache_control` 行为 SHALL NOT 改变；serving
   metadata 只影响 OpenAI-compatible 路径；fingerprint 的 system-block 计数由
   `collect_stable_system_blocks` 独立完成，SHALL NOT 读取或修改 `CachePlan`。
10. **Trace/replay 一致**：trace SHALL 记录 `serving_session_id` 与
    `metadata_emitted`（该请求是否真的发送了 session/epoch 身份；false 不表示零
    `x-asterwynd-*` header——`prefix_group`/workflow/node 仍可发送），二者 SHALL 与 live
    header 同源。trace→workload export SHALL 仅在 `metadata_emitted=true` 时把
    `serving_session_id` 写入 replay 的 session header；为 false 或
    `serving_session_id=null` 时 SHALL 省略 session/epoch header，SHALL NOT 回落 trace
    `session_id` 或 subagent_id。

## Non-Goals

- **不新建第二套 metadata 契约/producer/config**：A 已冻结的 `RequestMetadata`、header、
  `serving.emit_metadata_headers`、前缀 hash 算法是本 change 的硬依赖；B 只做 thin consumer
  与 session/epoch 状态。
- **不做引擎内部语义的 Asterwynd spec**：pin lease、refcount、回收算法由 NanoServe 文档与测试承载。
- **不做 KV 量化/offload/持久化**：pin 只在进程内；重启即清空。
- **不改变 Anthropic provider**。
- **不做 deadline/critical-path 调度**（C）与多副本前缀感知路由（D）。
- **不做显式 unpin API / 管理端点**。
- **不做 token-range retention directives**（vLLM RFC #37003 式）。
- **不做 compaction 后主动预热**：只失效旧 lease。
- **不 pin 输出 token/assistant 生成块**，不宣称「整段对话复用」。
- **不做 exact replay/工具调用回放**：A replay 是 chat-only；A 的 replay driver 已就绪，
  端到端对比依赖 NanoServe engine 工作完成；未补跑时以 tiny engine 三臂对比作为验收，
  PR 如实标注。
- **不承诺生产 SLO/公平性**：CPU tiny 相对机制对比。
- **不做客户端 priority YAML 配置/非 0 优先级赋值**（C 负责；本 change 不设置 priority，
  header 省略、引擎按缺省 0）。

## Impact Analysis

- 影响代码（Asterwynd，分支 `agentic-serving-cache/2026-12-03`；多数为在 A 文件上追加）：
  - A 的 `agent/request_trace.py`：trace schema 增加 `serving_session_id`、
    `metadata_emitted` 与 serving session/epoch 状态辅助；新增/复用**独立于 `CachePlan`**
    的 `collect_stable_system_blocks`（`build_stable_prefix_plan` 使用）；**`RequestMetadata`
    字段冻结不变**，只把其 `session_id` 填充为父 serving session；**不复制 producer**。
  - `agent/loop.py`：`run()` 建立/继承 `ServingSessionState`；`_call_llm` 用父 session + epoch
    填充 A 的 `RequestMetadata`；**仅 root/session-owner** 在 compaction 成功或自己的
    per-run prefix group 变化时递增 session epoch；子 agent 只读继承值、不递增。root 递增后
    write-ahead 持久化。**不改** `_compute_cache_plan`/`CachePlan`/Anthropic 断点语义。
  - `agent/session.py`：`SessionSnapshot` 增加 serving epoch 字段（默认 0，旧快照兼容）并
   在 to_dict/from_dict/save/load 中透传；新增仅 root 使用的原子 epoch sidecar
    save/load（write-ahead）；subagent 没有 `session_store`，不写 sidecar。
  - `benchmarks/serving_workload.py`（A 文件）：trace→shape 导出仅在 `metadata_emitted=true`
    时写 `serving_session_id`；否则省略 session/epoch，不做 `session_id` 回落。
  - A 的 `agent/openai_llm.py`：B 不重写 header 注入；A 在每次请求构造一次
    `request_headers` 并复用于 vision 400 降级重试，两次 attempt 结构上同源；B 不新增
    重复的 header 重试测试（任务 3.5 记录该覆盖方式）。
  - `agent/subagent/manager.py` / `agent/subagent/context.py`：确保子 run 继承父 serving state，
    且 `loop.run(session_id=subagent_id)` 不改写 serving session；无父 state 时不安装。
- 影响代码（NanoServe，独立仓库/PR）：
  - 新增 `nanoserve/metadata.py`（解析/校验，语义对齐 A 的 `from_headers()`：缺失默认，
    非法默认+诊断，不 500）。
  - `nanoserve/block_manager.py`：session pin lease、首次 prefill 后主动 pin 有界头部、
    refcount、TTL、块 cap、lease 数 cap、priority 回收、epoch 释放、统计。
  - `nanoserve/sequence.py`、`engine.py`、`scheduler.py`、`async_engine.py`：
    metadata 透传、prefill 完成 pin、scheduler 容量预检前 `reclaim_for_capacity`、
    epoch/tick 生命周期。
  - `nanoserve/server.py`：header 解析（不 400）；CLI 开关；`/stats`、`/metrics`。
  - `nanoserve/config.py`、`nanoserve/testing.py`：pin 默认值、TTL/cap/lease 配置；
    `make_tiny_engine` 暴露 pin 参数。
  - 文档：`README.md`、`docs/架构与实现.md`、`docs/基准测试报告.md`、`docs/Demo与复现.md`。
  - **已提交证据（2026-12-03）**：engine 分支 `agentic-serving-engine/2026-12-03`
    `367b251`（M1/M2 cap 记账 + lease 元数据清理）、`6f869da`（waiting 准入/调度回归）、
    `914c9ec` + `b81497c`（三臂脚本/结果/文档）；127 tests passed、ruff clean。结果
    `benchmarks/results/session_cache.{json,md}`：pressure turn-2 命中/session off 0、
    pins-off 0、pins-on 96（4/4 session）；warm 两缓存臂 144/session；TTFT p50/p99 off
    228.99/318.47、pins-off 180.43/393.25、pins-on 146.94/262.80 ms；pinned=6、
    priority/ttl evictions=0；n=12，loadavg 9.9，CPU tiny 高方差。
- 影响测试：
  - NanoServe：BlockManager（主动 pin/TTL/cap/lease cap/epoch/priority/无 group）、
    LLMEngine（两轮压力、scheduler 可触达回收、preemption 指标）、server（A 语义解析/指标）、
    现有测试无 metadata 路径不变。
  - Asterwynd：扩展 A 的 `tests/agent/test_serving_metadata.py`（不新建同名文件）、
    新增 `tests/agent/test_serving_epoch.py`、session snapshot 持久化/resume、
    subagent serving session + trace 一致性、selector-on fingerprint；vision 400 重试
    结构上复用 A 的同一 per-request `request_headers`，重复 header 测试 deferred（tasks 3.5）。
- 影响规格：`agentic-serving`、`observability`、`benchmark` 三个 ADDED Requirement delta；
  A 的 spec 为 stacked base，B 不复制 A 已定义的 header/fingerprint 契约。
- 影响文档：
  - `docs/openspec-change-backlog.md`（登记/修订本 change，关联 #342）；
  - A 的 `docs/agentic-serving.md` rebase 后补 B 的 cache/pin/epoch 段落与基准；
  - `docs/architecture.md` LLM Provider、`docs/development-guide.md` 配置说明（引用 A 的
    `serving.emit_metadata_headers`，不新增 B 键）；README/README_EN 如触及同 PR 同步。
- 风险面：
  - A 契约已落地（`989877df`）；风险转为 stacked 分支需随 A 演进 rebase，B 以 A 契约为
    base 并在 PR 记录边界，不复制 producer/hash。
  - pin 若未计入容量会造成 admission 死锁；用 refcount 语义、全局/单会话/lease cap 与
    「打满后新请求仍推进」回归锁住。
  - epoch 归 root/session-owner 所有：子 agent 只继承、不递增，`last_group` 放
    per-AgentLoop/per-run 作用域（不放共享 serving state）；子 agent 前缀变化只产生新 group，
    由 TTL/会话 cap 回收，不触发需要写盘的新 epoch。
  - CPU tiny TTFT 噪声大；三臂对比、固定 seed、3 次中位、同时报告 hit tokens 与 loadavg
    （本次生成时 loadavg(1m)=9.9，绝对毫秒仅作相对机制参考）。

## Reference Implementation Research

- research_tier: full
- status: enabled
- reason: 架构级改造（新增引擎 pin/lease 驱逐机制 + 消费跨 change 的 wire 契约），走 grill；
  需要对照业界 prefix cache / agentic KV retention 的成熟做法，判断「显式 pin/unpin、TTL 软 pin、
  优先级驱逐、主动首次保留、epoch 失效」的取舍。
- research questions:
  - 主流推理引擎（vLLM、SGLang）的前缀缓存如何驱逐？是否提供 pin/retention 能力？
  - Agentic serving 场景下，session/prefix 的保留策略如何建模：TTL、优先级、工作流感知？
    首次请求的 KV 是否值得主动保留？
  - 显式 pin/unpin 控制面在 agent 没有可靠 session-end 钩子时是否可行？
  - 商用 provider 的 prompt cache TTL 与失效语义是什么？能否作为默认值依据？
  - compaction / 上下文改写后，前缀失效如何表达，业界有没有 epoch/generation 一类做法？

- findings:
  - **vLLM Automatic Prefix Caching**：block hash（父块 hash + 本块 token + `cache_salt` 等
    extra hashes）→ block 映射；`KVCacheBlock` 有 `ref_cnt`，free queue 按 LRU 淘汰；
    运行中请求引用的块受保护。**没有 pin/retention API**；`cache_salt` 只做租户隔离。
    来源：[vLLM APC design](https://docs.vllm.ai/en/stable/design/prefix_caching/)。
  - **vLLM RFC #37003（Context-Aware KV-Cache Retention API）**：为 agentic 负载提出
    token-range retention directives（priority 0–100 + 可选 TTL），evictor 用「普通 LRU 队列 +
    优先级堆」双结构；明确指出 hard pinning 不可扩展，编排层应表达相对优先级。动机数据：
    agent 每轮 >90% token 是复用前缀，但 40–60% 墙钟时间停在工具调用期间，LRU 会在这段时间
    驱逐热前缀；Alibaba trace 中 10% KV block 承载 77% 复用。来源：
    [vLLM issue #37003](https://github.com/vllm-project/vllm/issues/37003)。
  - **SGLang RadixAttention**：radix tree 按 token 序列共享 KV，node `ref_count > 0` 的运行中
    请求受保护，空闲节点按 LRU 从叶子淘汰；2026-08 Unified Radix Cache 做 session-aware
    eviction，偏向活跃会话而不硬 pin，报告 SWE-bench TTFT 降低 2.9%–16.6%。来源：
    [SGLang Unified Radix Cache blog](https://www.lmsys.org/blog/2026-08-11-unified-radix-cache/)、
    [Mini-SGLang cache management](https://mintlify.wiki/sgl-project/mini-sglang/configuration/cache-management)。
  - **LMCache**：提供 `pin/unpin(tokens, instance, storage_device)` 控制 API 与 coordinator
    `POST/DELETE /cache/pins`；pin 是引用计数（N 次 pin 需 N 次 unpin），用于保护高频文档/
    跨查询前缀与 KV-aware routing。来源：
    [LMCache paper](https://arxiv.org/html/2510.09665v2)、
    [LMCache coordinator docs](https://github.com/LMCache/LMCache/blob/dev/docs/source/mp/coordinator.rst)。
    **启示**：refcount 语义正确；但 asterwynd 没有引擎可感知的 session-end hook，显式 unpin
    会漏，因此采用引擎自有 lease + TTL 的隐式 pin。
  - **Mooncake Store**：master 侧 watermark 双阈值 near-LRU 淘汰，对象有 soft-pin/hard-pin
    与 lease-on-read min-residency TTL；读取续租，高水位压力下 soft-pin 仍可提前驱逐，候选按
    `lease_timeout` 排序。来源：
    [Mooncake FAST'25 slides](https://www.usenix.org/system/files/fast25_slides-qin.pdf)、
    [Mooncake repo](https://github.com/kvcache-ai/Mooncake)、
    [Radix Tree Index RFC #1998](https://github.com/kvcache-ai/Mooncake/issues/1998)。
    支持「软 pin、读续租、压力下按优先级提前回收」。
  - **Anthropic Prompt Caching**：默认 5 分钟 TTL，每次 cache read 免费续期；可选 1 小时；
    前缀层级 `tools → system → messages`，任一层字节变化使其及下游失效；最多 4 个 breakpoint。
    来源：[Anthropic prompt caching docs](https://platform.claude.com/docs/en/build-with-claude/prompt-caching)。
    **启示**：300s idle TTL 与 5 分钟默认值一致；fingerprint 覆盖 tools + system；compaction
    改写 messages 后需要显式失效信号。
  - **生产 agentic trace（Microsoft M365，arXiv 2610.22863）**：1.21 亿次模型调用中约 80%
    context token 由 prefix cache 提供；「保留所有活跃会话」约需 501.8 TB HBM，设 1 小时 idle cap
    后降为 3.6 分之一，重算率只从 4.07% 升到 4.53%；跨轮 idle 中位数约 172s。
    来源：[Understanding KV Residency in Production-Scale Agentic LLM Workloads](https://export.arxiv.org/pdf/2610.22863)。
    **启示**：固定 TTL + 容量上限是现实折中，不需要追求全量保留。
  - **Agentic retention 研究**：Continuum/CacheScout 等工作把 TTL pin 与 agent 状态转移结合；
    RR-Evict 指出 agentic 负载下纯 LRU 不足。来源：
    [A Policy-Driven Runtime Layer for Agentic LLM Serving](https://dl.acm.org/doi/pdf/10.1145/3838177.3841725)、
    [RR-Evict](https://www.semanticscholar.org/paper/8352f4032a901287b6757b81f807d9ca4f462a4a)。
    **启示**：本 change 的 priority 只作为 lease 回收排序；更细粒度保留留给后续 change。
  - **本地参考仓库可用性**：本工作区 `.dev/reference-repos.txt` 未配置可用的 vLLM/SGLang 源码
    镜像；上述结论来自官方文档、论文与 issue/RFC 原文（链接见上），未做本地源码逐行比对。

- design impact:
  - 拒绝显式 `pin/unpin` 主路径（LMCache 式），采用 **引擎自有 lease + TTL + cap + 容量压力回收**
    的软 pin；客户端零生命周期依赖（grill Q2/D2）。
  - pin 使用 **refcount** 语义并与现有 `ref_cnt` 合并（LMCache/Mooncake/vLLM 共同做法），
    pinned block 不进 `cached_lru`，`num_free_blocks` 自然扣除。
  - **首次 prefill 后主动 pin prompt 的有界头部**（按前缀顺序，最多 per-session cap），而不是
    pin-on-hit：修正 grill D2 与「第一次工具暂停」目标；头部 cap 避免一次性工具结果长尾污染。
  - TTL 默认 **300s**（Anthropic 5 分钟默认值、生产 trace idle 量级），按 request 续租；
    软 pin 允许容量压力下提前回收（Mooncake soft-pin 语义），并记录 reason 指标。
  - **回收必须接在 scheduler 容量预检之前**：`reclaim_for_capacity` 在 admission/decode/prefill
    `cap < 1` 时先回收低 priority lease，再决定是否 preempt running；否则 `ensure_capacity`
    分支不可达（对抗 F3）。
  - 采用 **session 级 prefix epoch**：仅 root 在 compaction 或 per-run 稳定 fingerprint 变化时递增；subagent 只继承；
    引擎释放该 session 全部低 epoch lease；epoch 随 snapshot 持久化，resume 不回退。
  - 消费 **A 的 `RequestMetadata`/`serving.emit_metadata_headers`/稳定前缀 helper** 作为唯一
    producer；B 只提供 serving session 解析与 epoch 状态，避免 trace/header 两套口径。

## 用户故事

- 作为使用本地 NanoServe 的 asterwynd 用户，我连续多轮/多个子 agent 使用同一 system prompt 和
  工具集时，第二次请求起能稳定命中 KV 前缀，而不是每次重算。
- 作为在工具调用之间等待很久的用户，我的会话前缀在第一次工具暂停后就被保留，不会因为一次性
  工具结果长尾被 LRU 挤掉。
- 作为维护者，compaction/稳定前缀变化后旧 lease 会显式失效；resume 后 epoch 不回退；
  取消/崩溃的会话在 TTL 后回收。
- 作为后续实现调度/路由的开发者，我复用 A 已冻结的 metadata 契约，不需要重新定义 header。
