# Grill Design — agentic-serving-cache（issue #342）

## Reviewer

- run id: `grill-agentic-serving-cache-2026-12-03`
- 时间: 2026-12-03（Asia/Shanghai，夜间批次）
- 身份: 独立零记忆设计 grill subagent；未参与本 change 的 plan/design 写作。
- 输入: `/root/agentic-serving-plan.md`、`/root/agentic-serving-issues/cache.md`、asterwynd `agent/{context,openai_llm,llm,session,subagent}`、`docs/architecture.md`、`CONTEXT.md`、`openspec/specs/{context-engineering,observability,configuration}`、nanoserve `block_manager/scheduler/sequence/engine/async_engine/server/metrics/config` 与现有测试。
- 约束: 本文件只记录决策与问题，不写实现。

## Confirmed Decisions

- **决策**: D1 引擎侧「session」不是引擎对象，而是请求元数据键；理由: 当前 `Sequence` 没有任何 session/priority 字段（`nanoserve/sequence.py:61-78`），HTTP 请求模型也没有元数据字段（`nanoserve/server.py:51-90`），`LLMEngine.add_request` 只接收 prompt/sampling（`nanoserve/engine.py:92-122`）。因此 B 的 session 只能是「每个请求携带的 opaque `session_id` + 引擎内 `session_id -> pin lease` 表」，不新增 session 状态机、不允许客户端依赖引擎返回 session 句柄；来源: `nanoserve/sequence.py:61-78`, `nanoserve/server.py:51-90`, `nanoserve/engine.py:92-122`
- **决策**: D2 pin 是引擎自有的 refcount lease，不是「标记不可驱逐」的布尔量，也不要求 asterwynd 发显式 unpin；理由: 引擎在请求成功 prefill 出可注册 block 后按 `(session_id, epoch, prefix_hash)` 建立 pin（对 physical block 增加 pin 引用）；释放路径只有四条：显式 epoch bump、lease TTL 到期、容量压力下按优先级回收、进程关闭。理由：asterwynd 没有引擎可感知的 session-end hook——`SessionStore.remove` 只删本地目录（`agent/session.py:261-274`），HTTP 取消只在 `AsyncLLMEngine.generate` 的 finally 里 `engine.abort(seq_id)`（`nanoserve/async_engine.py:106-110`），而 abort 只释放 sequence 引用（`nanoserve/engine.py:187-195`），不会通知「会话结束」；来源: `agent/session.py:261-274`, `nanoserve/async_engine.py:106-110`, `nanoserve/engine.py:187-195`, `nanoserve/block_manager.py:187-202`
- **决策**: D3 元数据走 HTTP header，不走 OpenAI extra_body 顶层字段；理由: NanoServe 的请求模型是 `extra="ignore"`，body 里的未知字段会被静默丢弃（`nanoserve/server.py:52`, `nanoserve/server.py:75`）；asterwynd `OpenAILLM` 的 payload 只拼 `model/messages/tools`，没有 body 扩展点（`agent/openai_llm.py:43-49`, `agent/openai_llm.py:175-180`）。HTTP header 对 OpenAI/Anthropic/llama.cpp 等后端是「未知 header 忽略」，且 NanoServe 已有 `x-request-id` header 先例（`nanoserve/server.py:215`）。asterwynd 侧默认关闭，开启后只对 OpenAI-compatible provider 生效；来源: `nanoserve/server.py:52`, `nanoserve/server.py:75`, `nanoserve/server.py:215`, `agent/openai_llm.py:43-49`, `agent/openai_llm.py:175-180`
- **决策**: D4 现有 block hash cache 只覆盖「prompt 的完整 block」，不覆盖上一轮生成的 assistant token；理由: `register_hashes` 用 `seq.prompt_token_ids` 且 `num_full = min(num_computed, len(prompt)) // block_size`（`nanoserve/block_manager.py:129-149`），decode 阶段产生的 output block 永不入 hash；`match_prefix` 还刻意保留最后一个 token（`nanoserve/block_manager.py:95-106`）。因此「两轮 session 复用」实际只能命中上一轮 prompt 的 block 对齐前缀，B 的 benchmark 必须按真实命中 token 报告，不能把「整段对话复用」当作既有能力；来源: `nanoserve/block_manager.py:129-149`, `nanoserve/block_manager.py:95-106`
- **决策**: D5 compaction epoch 必须由「内容变化」驱动，而不是由「session 事件」驱动；理由: asterwynd 的 compaction 在 `AgentLoop` 迭代中原地改写 messages（`agent/loop.py:1152`），由 `MemoryManager.compact_if_needed` 触发（`agent/memory/manager.py:197-253`）；稳定前缀 P0/P1/P2 是独立的 system blocks（`agent/context/builder.py:114-127`, `agent/context/sources.py:109-112`）。决策：`prefix_epoch` 在每次 compaction 返回 True 时 +1，且稳定前缀 fingerprint（对渲染后的 cacheable layers 的字节内容做 hash）变化时也 +1；引擎只认 epoch，不解析 compaction；来源: `agent/loop.py:1152`, `agent/memory/manager.py:197-253`, `agent/context/builder.py:114-127`, `agent/context/sources.py:109-112`
- **决策**: D6 跨 subagent 共享只发生在稳定 system/tool 前缀层；`prefix_group` 不能复用 trace 的 `session_id`；理由: 每个 subagent 的 messages 以各自的 `run.task` 用户消息开头（`agent/subagent/manager.py:886`），且 loop 收到的是 `session.subagent_id` 而非父 session（`agent/subagent/manager.py:1214`）；但它们用同一 cwd/mode 构造默认 ContextBuilder，P0/P1/P2 渲染字节一致。因此共享键应取父 session/workflow，subagent 通过 contextvar 继承，而不是复用 trace 的 subagent_id；来源: `agent/subagent/manager.py:886`, `agent/subagent/manager.py:1214`, `agent/context/sources.py:109-112`
- **决策**: D7 B 的测试基线是「BlockManager 单测 + fake engine + tiny model」，不依赖 A 的 replay driver；理由: 现有测试已经直接构造 `BlockManager` 并人工模拟 prefill（`tests/test_block_manager.py:13-19`），也已有 `make_tiny_engine` 纯 CPU 确定性工厂（`nanoserve/testing.py:44-84`）。B 的 pin/epoch 测试应落在 block manager 与 `LLMEngine` 的 fake/ tiny 层；A 的 replay 只用于最终 before/after 数字，不阻塞功能测试；来源: `tests/test_block_manager.py:13-19`, `nanoserve/testing.py:44-84`

## Open Questions

- **Q1**: 元数据到底用 header 还是 extra_body？具体场景

  场景：asterwynd session `S` 第二轮请求经 `base_url` 指向 NanoServe；如果 asterwynd 把 `metadata.session_id` 放进 body 顶层，NanoServe 因 `extra="ignore"` 静默丢弃（`nanoserve/server.py:52`），请求仍 200 但命中率 0；如果把同一字段发往 OpenAI 官方端点，可能因未知参数 400。header 方案下，OpenAI/llama.cpp 忽略 `x-asterwynd-*`，NanoServe 显式解析。
  推荐：header 为主，字段固定为 `x-asterwynd-session-id`、`x-asterwynd-prefix-group`、`x-asterwynd-prefix-epoch`、`x-asterwynd-priority`；由 B 在本 change 锁定并同步 A 的 producer 实现（A 当前尚无该接口）。不实现 body extra_body 别名；若 D 的 gateway 需要，由 D 负责转发/降级。

- **Q2**: pin 生命周期由谁负责？取消/超时/进程崩溃如何不漏？

  场景：请求流式输出中途客户端断开，`async_engine.generate` 的 finally 调 `engine.abort`（`nanoserve/async_engine.py:106-110`），sequence block 被 `free_sequence` 释放，但若 pin 是独立引用且无 TTL，这批 block 永远不可驱逐；下一次会话把 KV 占满后，`_token_capacity` 为 0，admission 直接 `break`（`nanoserve/scheduler.py:170-173`），所有新请求排队到超时。
  推荐：pin = 带 TTL 的 lease（默认 idle 300s，可配置；同 `session_id` 的任一请求刷新），全局 pin 上限（默认 25% blocks）与 per-session 上限（默认 10%）；TTL/上限触发时先回收最低优先级 session 的 pin，再 LRU。引擎不需要客户端发 unpin；epoch bump 也立即释放旧 epoch。

- **Q3**: 驱逐优先级在 B 里到底实现到什么程度？

  场景：workflow 主 session `priority=10` 与后台 subagent session `priority=1` 同时活跃，KV 只剩 1 block；纯 LRU 可能先驱逐主 session 的 pinned 前缀，导致主路径 TTFT 退化。若 B 声称「按优先级/关键路径驱逐」，必须有可测语义。
  推荐：B 实现三级：① 绝不驱逐正被 running/waiting sequence 引用的 block；② unpinned cached block 按 LRU；③ 容量压力下按 session priority 低→高回收 lease（回收后其 block 进入 LRU 可驱逐）。`priority` 为 header 传入的整数，缺省 0，clamp 到 [-100,100]。deadline/critical-path 属于 C，B 不实现。若今晚必须砍，砍③，只保留 ①②，并在验收里把「优先级驱逐」标为 deferred。

- **Q4**: compaction 后旧前缀如何失效？epoch 如何做到可测？

  场景：session `S` 第 3 轮 compaction 把 12 条消息换成四段摘要；第 4 轮 prompt 的 system blocks 不变，但 messages 区在摘要处与旧前缀分叉。旧 pin 若继续存在，既浪费 KV 又可能让 `match_prefix` 命中一段不再属于当前对话的 block。
  推荐：epoch 单调递增，只由两个条件 bump：`compact_if_needed` 返回 True（`agent/loop.py:1152`），或稳定前缀 fingerprint 变化。引擎侧以 `(session_id, epoch)` 存 pin；收到更高 epoch 的请求时先释放该 session 全部旧 epoch pin，再按新请求的前缀注册。测试：block manager 单测直接构造两代 token 前缀，断言旧 pin 数归零、旧 block 可被驱逐；`LLMEngine` + `ByteTokenizer` 测试发 epoch=1、epoch=2 两请求，断言 epoch=2 后再次请求的 `num_cached_tokens > 0`；asterwynd 用 fake summarizer 强制 compaction，断言 epoch +1 且 fingerprint 改变。

- **Q5**: 跨 subagent 共享如何落地？共享键是什么？

  场景：workflow 并行 spawn 4 个 subagent，system prompt + 工具 schema 完全相同，task 不同。若直接复用 loop 的 `session_id`，每个 subagent 是不同 id（`agent/subagent/manager.py:1214`），pin 表被拆成 4 份，且各自只 pin 自己的对话前缀，system 前缀被重复计入容量。
  推荐：新增请求元数据 provider（contextvar）：`session_id` 继承父 Agent 的真实 session id，`prefix_group` = workflow_id，`run_id`/`node_id` 只做归因。引擎侧 pin 仍按 `session_id`，block 共享靠 token hash 自然发生；`prefix_group` 用于 priority/lease 归并。若砍：只给根 loop 发元数据，subagent 不发；它们仍能因 system 前缀 hash 相同而命中 unpinned cache，但没有 pin 保护。

- **Q6**: pin 与现有 block hash cache 如何交互？会不会破坏 refcount？

  场景：session `S` pin 了 H1..H5 对应的 physical block；另一请求经 `match_prefix` 命中同一批 block，`ref_count` 从 pin 的基数上继续 +1；如果 pin 被实现成「从 `cached_lru` 拿出来加个 boolean」，`match_prefix` 的 revive 分支会因 `bid not in cached_lru` 把 hash 从 map 删除（`nanoserve/block_manager.py:114-121`），直接破坏现有缓存。
  推荐：pin 一律用 refcount 语义：`pin_count[bid]` 计入现有 `ref_count`，pinned block 不进入 `cached_lru`；`match_prefix` 对 pinned block 走 `ref_count > 0` 的正常路径；`num_free_blocks` 必须扣除 pinned block（当前它等于 `free_plain + cached_lru`，`nanoserve/block_manager.py:62-64`），否则 admission 会高估容量；`_pop_free_block` 在只有 pinned 时抛 `OutOfBlocksError`，由调度器形成背压而不是崩溃（`nanoserve/block_manager.py:158-169`）。新增统计：`pinned_blocks`、`pin_hits`、`pin_evictions`，并挂到 `/stats` 与 `/metrics`。

- **Q7**: 如果 B 今晚必须交付，砍什么？

  场景：时间只够一轮实现 + 一轮审阅，A 的 trace/replay 接口尚不存在（B worktree 当前 HEAD 是 `ac3d4648`，A 分支无元数据实现）。
  推荐 must-ship：① header 元数据解析并透传到 `Sequence`；② session pin lease（TTL + 上限）；③ epoch 失效；④ hit/pin 指标；⑤ block manager + engine + server 单测；⑥ 用 `make_tiny_engine` 做 cache on/off 的 TTFT/命中 token 相对对比。可砍：优先级驱逐（Q3③）、subagent 分组 pin（只保留 hash 自然共享）、compaction 后新前缀预热（只失效，不主动 register）、body extra_body 别名、A 的 replay 集成。砍掉的项在 tasks/验收里显式标 deferred，不写成已完成。

## User Confirmation

- **Q1**: 用户答复：按推荐答案收敛——HTTP header 为主，字段名与语义由 B 锁定并同步 A；确认时间: 2026-12-03。依据：用户预授权：按推荐答案收敛（2026-12-03，用户原话“按你推荐就行”）。
- **Q2**: 用户答复：按推荐答案收敛——引擎自有 pin lease，TTL + 全局/单会话上限，无需显式 unpin；确认时间: 2026-12-03。依据：用户预授权：按推荐答案收敛（2026-12-03，用户原话“按你推荐就行”）。
- **Q3**: 用户答复：按推荐答案收敛——B 实现 running 保护 + LRU + 低优先级 lease 回收；若砍则显式 deferred；确认时间: 2026-12-03。依据：用户预授权：按推荐答案收敛（2026-12-03，用户原话“按你推荐就行”）。
- **Q4**: 用户答复：按推荐答案收敛——epoch 由 compaction 与 fingerprint 变化驱动，引擎按 `(session_id, epoch)` 失效；确认时间: 2026-12-03。依据：用户预授权：按推荐答案收敛（2026-12-03，用户原话“按你推荐就行”）。
- **Q5**: 用户答复：按推荐答案收敛——元数据 provider 用父 session + workflow prefix_group，subagent 继承；确认时间: 2026-12-03。依据：用户预授权：按推荐答案收敛（2026-12-03，用户原话“按你推荐就行”）。
- **Q6**: 用户答复：按推荐答案收敛——pin 用 refcount 语义，修正 `num_free_blocks` 并保持 match_prefix 兼容；确认时间: 2026-12-03。依据：用户预授权：按推荐答案收敛（2026-12-03，用户原话“按你推荐就行”）。
- **Q7**: 用户答复：按推荐答案收敛——按 must-ship / cut 清单交付，deferred 显式登记；确认时间: 2026-12-03。依据：用户预授权：按推荐答案收敛（2026-12-03，用户原话“按你推荐就行”）。

## 风险

- **R1 A 依赖是纸面依赖（阻塞级）。** 计划要求 A 定义并锁定 metadata 接口，但 B worktree 当前在 `ac3d4648`（master），A worktree 分支 `agentic-serving-bench/2026-12-03` 同样在 `ac3d4648` 且无 `openspec/changes/agentic-serving-bench/`；`OpenAILLM` 今天没有任何 metadata/extra_body 通道（`agent/openai_llm.py:26-27`, `agent/openai_llm.py:43-49`）。B 若直接改 `openai_llm.py`/`llm.py`，与 A 后续改动存在冲突。缓解：B 先按 D3/Q1 锁定 header 契约并写成 B 侧接口测试；A 实现 producer 时必须对齐；或在 A 分支 rebase 后再接。
- **R2 pin 漏掉会造成容量死锁。** 当前 `num_free_blocks = len(free_plain) + len(cached_lru)`（`nanoserve/block_manager.py:62-64`）；若 pin 的 block 仍计入 free，admission 会误判有空间，随后 `_pop_free_block` 在全是 pinned 时抛 `OutOfBlocksError`（`nanoserve/block_manager.py:158-169`），而 scheduler 的 admission 在 `cap < 1` 时直接 `break`（`nanoserve/scheduler.py:170-173`），新请求只能等超时（server 默认 300s，`nanoserve/server.py:397`）。必须用 Q2 的 TTL/上限 + Q6 的 free 口径，并加「单 session 占满 pin 上限时新请求仍能推进」的回归测试。
- **R3 「两轮复用」收益可能被高估。** hash 只注册 prompt 完整 block（`nanoserve/block_manager.py:129-149`），且匹配保留最后一个 token（`nanoserve/block_manager.py:95-106`）；现有测试也固化了 `matched == 48`（50 token prompt）与 `matched == 16`（32 token prompt）的行为（`tests/test_block_manager.py:35-67`）。B 的 benchmark 必须报告真实 hit token，并保留 baseline 对比；否则会把「block 对齐前缀命中」误讲成「整段对话缓存」。
- **R4 compaction 与请求不是原子的。** compaction 在两次 LLM 调用之间发生（`agent/loop.py:1152`），epoch bump 若只在本地内存而 header 未发出/被网关丢弃，旧 pin 只能靠 TTL 回收。另：`ContextBuilder` 的静态缓存键是 `(name, cwd, mode, user_system_prompt)`（`agent/context/builder.py:63-67`），不含内容，fingerprint 不能直接复用该 key，必须对实际渲染字节做 hash。
- **R5 body 元数据会被静默吞掉。** `extra="ignore"`（`nanoserve/server.py:52`, `nanoserve/server.py:75`）意味着如果实现误用 body 字段，测试仍会 200；现有 `test_unknown_fields_tolerated` 正好把「未知字段被忽略」当成正确行为（`tests/test_server.py:99-110`）。server 测试必须断言 header 元数据确实进入 `Sequence`/pin 表，而不是只看 HTTP 200。
- **R6 取消/超时只释放 sequence，不释放 pin。** `AsyncLLMEngine.generate` 在未完成时 abort（`nanoserve/async_engine.py:106-110`），`_abort_sequence` 走 `free_sequence`（`nanoserve/engine.py:187-195`），pin 若挂在 sequence 上会随 abort 消失（无法跨轮），若挂在 session 上又需要 TTL；两者必须解耦，测试要覆盖「取消后 pin 仍在、TTL 后消失」。
- **R7 现有测试对 free/eviction 语义有硬假设。** `test_allocate_and_free_roundtrip` 断言 `num_free_blocks == 4`（`tests/test_block_manager.py:22-32`），`test_lru_eviction_drops_hash` 断言 evictions 与 `hash_to_block == {}`（`tests/test_block_manager.py:80-93`）；引入 pin 后必须保持默认无 pin 路径逐字节兼容，否则会误伤现有引擎行为与 C/D 的基线。
- **R8 CPU tiny-model 的 TTFT 对比噪声大。** 现有 tiny 工厂是随机权重 + 256 vocab（`nanoserve/testing.py:44-65`），短 prompt 下 prefill 节省会被调度/HTTP 开销淹没。对比必须固定 seed、足够长的共享前缀（至少数个 block）、3 次取中位，并同时报告 hit tokens 与 TTFT，不能只报 TTFT。
