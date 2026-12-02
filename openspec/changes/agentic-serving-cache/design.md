# Design: Agentic Serving 会话感知前缀缓存（session pin lease + prefix epoch）

## Context

### 引擎现状（NanoServe @ 9972d33）

- 请求模型 `CompletionRequest` / `ChatRequest` 是 `extra="ignore"`；HTTP 层已有 `x-request-id`
  （`nanoserve/server.py:51-90`、`nanoserve/server.py:215`）。
- `LLMEngine.add_request` 只接收 prompt + sampling，`Sequence` 没有 session/priority 字段
  （`nanoserve/engine.py:92-122`、`nanoserve/sequence.py:61-78`）。
- 前缀缓存是 block 对齐的链式 hash：只有完整 prompt block 入 hash，`match_prefix` 至少保留
  最后一个 token；decode 输出 block 永不注册（`nanoserve/block_manager.py:95-149`）。
- `num_free_blocks = len(free_plain) + len(cached_lru)`；refcount 0 的块进入 `cached_lru`，
  `_pop_free_block` 两者皆空时抛 `OutOfBlocksError`（`nanoserve/block_manager.py:62-64`、
  `nanoserve/block_manager.py:158-169`）。
- scheduler 在调用 `ensure_capacity` 前先做容量预检：admission `cap < 1 → break`、
  `_make_room` 只 preempt running（`nanoserve/scheduler.py:156-194`、`:200-245`）。因此
  「`ensure_capacity` 在 `needed > num_free_blocks` 时回收 pin」这条路径在真实调度中不可达
  （对抗 F3）。
- 取消只 `abort(seq_id)` → `free_sequence`，不通知会话结束（`nanoserve/async_engine.py:104-110`、
  `nanoserve/engine.py:187-195`）。

### 客户端与 A 的权威契约（A @ 989877df，含契约 commit `644721f1`）

A 已冻结 B/C/D 共用的 metadata 契约，B **只消费、不另起**：

- `agent/request_trace.py::RequestMetadata`：字段 `request_id`、`session_id`、`prefix_group`、
  `prefix_epoch`、`workflow_id`、`node_id`、`priority`、`deadline_ms`；`to_headers()` /
  `from_headers()` 语义：缺失→默认，非法→默认+诊断，不得 500。
- canonical headers `x-asterwynd-*`；`prefix_group` 格式 `sha256:<64 hex>`；`prefix_epoch` 与
  `priority` 的 0 值显式发送；header 值为可打印 ASCII、trim、空值省略。
- 配置门控 `serving.emit_metadata_headers`（默认 false）；未知 `serving.*` 键报 `ConfigError`。
- 稳定前缀 hash（A `StablePrefixPlan`）：model + **独立于 `CachePlan` 统计的 cacheable
  system blocks**（leading system 段，由 A 模块 `collect_stable_system_blocks` 扫描
  plain-string 与 `TextBlock.cache=True`）+ 稳定 tools（selector 关闭时为全部 outbound
  tools；开启时为 outbound 顺序中属于 selector stable 集合的连续前缀，并显式记录
  `selector_enabled`）；canonical JSON → `sha256:<64 hex>`；无稳定前缀时
  `prefix_group=null` 且不发 header。Anthropic `CachePlan` 仅是 `cache_control` 断点计划，
  selector-on 的 `stable_system_block_count=0` 是 tool-only 断点语义，SHALL NOT 作为
  fingerprint 输入或被修改。
- A 的 `_call_llm` 已负责逐请求构造 metadata 与 headers；B 只填充 serving session/epoch，
  **不实现第二套 producer/config/hash**。
- A 的 trace schema 将 `session_id` 定义为 run/session 身份（A 设计 D4：稳定 root session，
  benchmark 路径可为 null；B 在有 serving state 时记录本次 run 的 session id，子 agent 即
  subagent_id）；subagent 由 `SubagentManager` 以 `session.subagent_id` 调起
  （`agent/subagent/manager.py:1211-1215`）。因此 serving session 必须单独记录为
  `serving_session_id`，不能从 trace `session_id` 反推（对抗 F6）。

### 现有语义事实（B 依赖）

- AutoCompact 在两次 LLM 调用之间原地改写 messages，`compact_if_needed` 返回 True
  （`agent/memory/manager.py:197-253`、`agent/loop.py:1152`）。
- `SessionSnapshot` 已随 session store 持久化，`from_dict` 对缺省字段有兼容路径
  （`agent/session.py:64-135`、`:141-197`）；可新增带默认值的 epoch 字段。
- 子 agent 通过 `copy_context()` + `create_task(context=...)` 继承父 ContextVar
  （`agent/subagent/manager.py:894`、`:972-974`）。
- `ContextBuilder._static_cache` 的 key 不含渲染内容，不能当前缀 fingerprint
  （`agent/context/builder.py:63-67`），因此必须用 A 的 helper。

## Goals / Non-Goals

**Goals**

- NanoServe 按 A 的 `RequestMetadata` 语义消费 headers，把 session/group/epoch/priority 作为
  per-request metadata 传到 `Sequence`；不新增 session 状态机、不要求客户端 unpin。
- 携带 session+group 的请求在**首次成功 prefill 后主动 pin prompt 的有界头部**，覆盖第一次
  工具暂停；pin 使用 refcount 语义，与现有 hash cache/LRU/refcount 兼容；无 metadata 时行为不变。
- pin 有 TTL（默认 300s）、全局/单会话块 cap、lease 数 cap；容量压力下**在 scheduler 容量预检
  之前**按 priority 回收，防止 preempt running 保护低优先级 pin；有 engine 级可触达测试。
- epoch 按 serving session 单调；仅 root 的 compaction 或 root per-run 稳定前缀变化递增；
  subagent 只继承、不递增、不写盘；root epoch 随 snapshot + write-ahead sidecar 持久化，
  resume 不回退；引擎收到高 epoch 释放旧 lease，低 epoch 不回插。
- 子 agent 使用父 serving session + prefix group，不使用 trace 的 subagent_id；trace 增加
  `serving_session_id`，replay export 与 header 一致。
- 指标可回答：pin 命中多少 token、保护多少 block/ref、因何回收、cap 跳过多少。
- CPU tiny 三臂（off / cache-on-pins-off / cache-on-pins-on）可复现对比；已由 engine
  `914c9ec` 落库 `benchmarks/results/session_cache.{json,md}`（pressure pins-on
  turn-2 96 hits/session，pins-off/off 为 0）。

**Non-Goals**

- 不新建第二套 metadata 契约/producer/config/hash；不重写 A 的 `RequestMetadata` 序列化。
- 不在 Asterwynd spec 中规定引擎内部数据结构；NanoServe 行为由自身 README/测试承载。
- 不做 token-range retention、显式 unpin、pin 持久化/跨副本、compaction 预热、output token pin。
- 不做 deadline/critical-path 调度（C）、prefix-aware routing（D）。
- 不改变 Anthropic 路径、工具/消息/事件语义。

## Decision 1：消费 A 的权威契约（唯一 producer）

- **接口来源**：`RequestMetadata`、`to_headers()`、`from_headers()`、`serving.emit_metadata_headers`
  与稳定前缀 hash 全部来自 A 的 `agent/request_trace.py` / `agent/config.py` / `agent/loop.py`。
- **B 的增量**：只提供 serving session 解析与 epoch 状态（`ServingSessionState`），在 A 的
  `_call_llm` metadata 构造处填充 `metadata.session_id`（父 serving session）与
  `metadata.prefix_epoch`；不新增 `agent/serving_metadata.py` producer，不新增配置键。
- **格式**：`x-asterwynd-prefix-group` 必须是 A 规定的 `sha256:<64 hex>`；引擎按该格式校验。
  无稳定前缀时 A 发 null/省略 header；引擎不得把 null 当空字符串 lease key。
- **稳定边界（A 的 `StablePrefixPlan`，与 Anthropic CachePlan 解耦）**：B 复用 A 的
  `build_stable_prefix_plan`；system blocks 由 A 模块的独立 helper
  （`collect_stable_system_blocks`，leading system 段的 plain-string 与
  `TextBlock.cache=True`）统计，tools 边界由 selector 关闭/开启语义决定并显式记录
  `selector_enabled`。**不得**把 `CachePlan.stable_system_block_count` 当作 fingerprint
  输入：selector 开启时该值为 0 是 Anthropic `cache_control` 的 tool-only 断点语义
  （`agent/loop.py:1417-1425`、`agent/anthropic_llm.py:342-352`），修改它会破坏现有
  `test_compute_cache_plan_selector_on` 并让 Anthropic 从 tool-only 变成 system+tool 双断点。
  B 补两条回归：「selector-on fingerprint 含 cacheable system blocks 且 tools 仅连续
  stable 前缀」与「Anthropic selector-on 仍为 `stable_system_block_count=0` / tool-only」。
  该修改属于 stacked PR 对 A 文件的加法，需在 PR 描述中写明。
- **显式 0 与缺省**：A 的 sentinel 语义保证显式 `prefix_epoch: 0` / `priority: 0` 合法并发送，
  缺省则省略 header、消费方按 0。B 在有 serving state 时显式填充 epoch（含 0）；priority
  本 change 不设置（`MetadataOverrides.priority` 缺省），header 省略、引擎按 0；非 0
  priority/deadline 属 C。
- **非法值**：完全沿用 A 的 `from_headers()`：缺失→默认；非法（非整数、负 epoch、非法 group
  格式、控制字符、超长）→按默认值并记录诊断；**不得 400/500**。header trim、可打印 ASCII、
  空值省略；非法字符串不进入 lease key。
- **测试命名**：扩展 A 的 `tests/agent/test_serving_metadata.py`；B 新增
  `tests/agent/test_serving_epoch.py` 等独立文件，避免与 A 同名冲突。

## Decision 2：Serving session 身份（父 session，不是 trace subagent_id）

- **根 run**：CLI/Web 入口把真实 session id 传给 `AgentLoop.run(session_id=...)`；serving 配置
  开启时，`run()` 建立 `ServingSessionState(owner_session_id=session_id, epoch=...)` 并安装到
  ContextVar；`RequestMetadata.session_id` 使用该值。
- **子 agent**：父 Context 已含 `ServingSessionState` 时直接继承；`SubagentManager` 以
  `session_id=subagent_id` 调 `loop.run` **不得改写** serving state。子 agent 的
  `RequestMetadata.session_id` 仍是父 serving session id。
- **无父 state 的 workflow/benchmark 入口**：若 workflow/benchmark 根没有显式 serving state，
  子 run **不安装、不发** `x-asterwynd-session-id` 与 `x-asterwynd-prefix-epoch`；仍可发
  workflow/node/prefix-group（但引擎要求 session+group 同时存在才 pin，因此不会产生拆分 lease）。
  这避免把 subagent_id 当 serving session（对抗 F6/F7）。
- **trace 身份分离**：trace 的 `session_id` 继续表示 run/session 身份（根 session 或
  subagent_id）；新增 `serving_session_id` 与 `metadata_emitted` 字段。
  `metadata_emitted=true` 当且仅当该请求**实际发送了 session/epoch 身份**（即
  `serving.emit_metadata_headers` 开启且存在父 serving state）；此时 `serving_session_id`
  与 header 同源来自同一次 `RequestMetadata` 构造。未发射时 `metadata_emitted=false`、
  `serving_session_id=null`，trace SHALL NOT 记录一个未发送的 session 值；
  `prefix_group`/workflow/node 仍可能发送并照常导出，`false` 不表示「零 `x-asterwynd-*`
  header」。
- **replay 一致性**：trace→workload export 只有在 `metadata_emitted=true` 时才把
  `serving_session_id` 写入 workload 的 `session_id`（replay header 用）；为 false 或
  `serving_session_id=null` 时**省略 session 与 epoch 字段**，replay 不发
  `x-asterwynd-session-id`/`x-asterwynd-prefix-epoch`。SHALL NOT 回落 trace `session_id`，
  更 SHALL NOT 使用 subagent_id，避免重放发出线上从未发送的 header、凭空创建 pin 分组。
  旧 trace schema 缺少 `metadata_emitted` 时按 false 处理（安全边界）；
  `run_id`/node 归因旁注不受影响。

## Decision 3：首次 prefill 后主动 pin 有界头部（修正 grill D2）

### 3.1 建立时机

对携带 `session_id` 与合法 `prefix_group` 的请求，在**首次成功 prefill 完成**时（
`num_computed_tokens >= len(prompt_token_ids)` 且 full prompt blocks 已 `register_hashes`）
执行一次 `pin_prompt_head(seq, now)`：

- 取 `seq.block_table` 中前 `num_full = len(prompt) // block_size` 个 full prompt block，
  按前缀顺序（最早/最稳定在前）尝试 pin；
- 只 pin 已有 hash 的块；最多 pin 到 per-session cap 的剩余额度；
- 同一 `(session, group, epoch)` 的 lease 已存在时，追加尚未 pin 的头部块；
- 每个 sequence 只执行一次（`Sequence` 增加内部标记），chunked prefill/speculative 不影响幂等。

### 3.2 为什么不 pin 全部 prompt / 不只 pin-on-hit

- **不 pin 全部**：prompt 尾部常是一次性工具结果/长文档；per-session cap 应优先给最稳定的头部，
  否则长尾占满配额，真正的稳定前缀反而被 `pin_cap_skips`。
- **不只 pin-on-hit**：grill D2 要求「成功 prefill 出可注册 block 后建立 pin」；pin-on-hit 会让
  turn 1 完全不受保护，第一次工具暂停即可被 LRU 驱逐，turn 2 命中 0 后仍不会建 lease，pin 机制
  可能永不生效（对抗 F4）。
- **头部 cap 的证据**：Anthropic 的 `tools → system → messages` 前缀层级、vLLM/SGLang 的
  prefix 前缀共享都表明头部最稳定；Continuum/生产 trace 表明首次保留对 agent idle gap 有价值。
- 该设计是「首次保留 + 有界」：用 cap 控制一次性尾部污染，用 TTL/priority 控制容量。

### 3.3 取消/失败

- prefill 完成前取消/失败：不 pin（没有完整可注册块）。
- prefill 完成后取消：已 pin 的 prompt 头部块是有效 KV，保留到 TTL/压力回收；这与 D2 的
  「成功 prefill」一致。
- `pin_prompt_head` 只增加 pin refs，不依赖 sequence 后续状态；abort 的 `free_sequence`
  只减 sequence refs。

## Decision 4：Pin lease（refcount + TTL + caps）

### 4.1 结构

lease 键 `(session_id, prefix_group, epoch)`，记录 `priority`、`last_used`、`created_at`、
`blocks`（bid 集合）、每块 pin ref（通常 1）。全局记录 `leases_by_key`、`block_pin_count[bid]`、
`session_lease_ids[session]`、`max_epoch[session]`、到期最小堆。`block_pin_count > 0` 的块不在
`free_plain`/`cached_lru`。

### 4.2 Refcount 与释放路径

- pin：`ref_count[bid] += 1`；同 lease 重复 pin 同一块不重复加。
- `free_sequence`：只减 sequence refs；减后 `>0` 的块保持 active、不进 `cached_lru`
  （现有分支天然满足）。
- `match_prefix`：pinned block 走 `ref_count > 0` 正常路径，不触发 stale-map 删除。
- pin 释放必须与现有 free 路径**逐分支一致**：
  1. `ref_count > 0` → 保持 active；
  2. `ref_count == 0` 且 `block_hash[bid]` 有效且 `hash_to_block` 指向它 → 进 `cached_lru`；
  3. `ref_count == 0` 且 hash 无效/不指向它 → `block_hash[bid] = None` + `free_plain.append(bid)`。
  禁止「否则保持 active」这种会泄漏物理块的写法；补「pin 释放时无 hash」可达测试（对抗 F9）。

### 4.3 TTL

- 默认 `pin_ttl_s = 300`；任何携带相同 `(session, group)` 且 epoch 不旧的请求 start 刷新
  `last_used`（即使 0 命中）。
- 懒回收：request start、scheduler 回收入口、engine step tick（最小堆）。
- TTL 是软期限：容量压力允许提前回收（Mooncake soft-pin 语义）。

### 4.4 Caps 与元数据有界

- 全局块 cap：默认 `floor(num_blocks * 0.25)`，可配绝对块数；按**唯一物理块**计数。
- 单会话块 cap：默认 `max(1, floor(num_blocks * 0.10))`；跨该 session 所有 group 的唯一块计数。
- 全局 lease 数 cap：默认 1024；达到时淘汰最久未使用的 lease（`reason=lease_cap`）再创建；
  仍不可行则跳过 pin。
- 单会话 lease/group 数 cap：默认 16；达到时优先淘汰同 session 最久未使用、非当前 group 的
  lease（`reason=session_cap`）给当前 group 让位；仍不足则 `pin_cap_skips`。
- `max_epoch[session]` 只在 session 仍有 lease 或最近 TTL 内活动时保留；lease 全部释放且
  超过 TTL 后移除，避免伪造 session 把表撑大（对抗 F11）。
- 达到块 cap：新头部块不 pin，计 `pin_cap_skips`；已有 pin 保留到 TTL/压力回收。
- 全局块 cap 保证至少 75% KV 可用于 running/admission；lease 元数据另有独立上限。

### 4.5 无客户端 unpin

释放路径：更高 epoch 请求、TTL 到期、容量压力 priority/session/lease cap 回收、进程关闭。
不依赖 session-end；`SessionStore.remove`/HTTP 取消不会通知引擎，显式 unpin 会漏。

## Decision 5：可触达的 priority 回收（修正 ensure_capacity 不可达）

### 5.1 接口与调用点

`BlockManager` 暴露：

- `on_request_start(metadata, now) -> PinAdmission`：在 `match_prefix` **之前**调用，处理
  session epoch 提升/旧 lease 释放、stale 判定、已有 lease 的 TTL touch；无 session/group
  直接返回 no-op，不影响普通 match。
- `pin_prompt_head(seq, now)`：prefill 完成时调用一次（Decision 3）。
- `reclaim_for_capacity(needed_free_blocks, now) -> int`：先释放过期 lease，再按
  `(priority asc, last_used asc)` 释放能产生 free block 的 lease；返回新增可分配块数。
- `tick(now)`：engine step 中清理过期 lease。

复用 `reclaim_for_capacity` 的调用点（真实可达）：

1. **decode pass**：`cap = _token_capacity(seq); if cap < 1: reclaim_for_capacity(1); 重算 cap;
   仍 <1 才 _make_room`（`scheduler.py:78-104`）。
2. **running prefill pass**：同样在 `_make_room` 前调用（`scheduler.py:106-135`）。
3. **admission pass 3**：`cap < 1` 时先 reclaim 再重算；仍 <1 才 `break`，不 preempt 新工作
   （`scheduler.py:170-173`）。
4. `ensure_capacity` 仍保留同一 helper 作为防御路径，但**不是唯一触发点**。

### 5.2 语义

- 回收顺序：过期 lease → 低 priority lease → 同 priority 最久未使用 → lease/session cap 候选。
- 只回收「释放后至少一个块变为 free」的 lease；若块仍被 running sequence 引用（pin 释放后
  `ref_count > 0`），回收它不产生立即可用容量，跳过。
- priority 在 lease 生命周期取已观测最大值：高优先级请求不会被后续低优先级兄弟降级；
  lease 重建后重新取新值。priority clamp 到 [-100,100] 仅用于排序。
- 负载/调度顺序不变：priority 只影响 pin 回收，不改变 FIFO/连续批处理。
- 必须有 engine 级测试：两个 lease（priority 0/10）+ running 容量压力，断言低 priority lease
  被回收、高 priority 保留、`pin_evictions{priority}` 增长、workload 完成、无 `RuntimeError`；
  BlockManager 直接单测不能作为唯一证据（对抗 F3）。

## Decision 6：Session 级 prefix epoch、持久化与 resume

- **粒度**：epoch 按 **serving session**（不是 per group）单调；引擎 `max_epoch[session_id]`。
  lease 键仍含 group，但高 epoch 请求释放该 session **所有**低 epoch lease。
- **所有权**：epoch 是 **root/session-owner loop 独占的写者状态**；子 agent 以及没有
  `session_store` 的 AgentLoop SHALL 只读继承值，SHALL NOT 递增 epoch、SHALL NOT 写
  write-ahead sidecar。这条约束使「新 epoch 必定已经被唯一写者持久化」成为不变量。
- **递增条件**（仅 root，B 实现）：
  1. root 的 `compact_if_needed` 返回 True；
  2. root 自己的稳定 prefix group 变化（首次请求不 bump；之后
     `last_group != current_group` 时 bump）。
  `last_group` SHALL 存在 **per-AgentLoop 实例字段或 per-run/per-task ContextVar** 中，
  SHALL NOT 放进跨 sibling 共享的 `ServingSessionState`；共享 state 只保存 serving
  session id、epoch 计数与 `owner_session_id`。root 的 sibling 概念不适用；不同并发
  subagent 的 group 交替只影响各自请求的 group，不会触发 epoch bump。
- **子 agent 前缀变化**：子 agent 的 compaction 或稳定 prefix 变化 SHALL 只产生**新的
  prefix_group**，继续发送继承的 epoch；引擎同一 epoch 下允许多个 group lease 并存，
  旧 group 由 TTL/session cap 回收。子 agent SHALL NOT 借 compaction/group 变化提升
  epoch。因此即使子 agent 先发出新 group 请求，也不存在「引擎见到未持久化新 epoch」
  的崩溃窗口（F5-R2）。
- 普通消息/工具结果/流式增量/resume 不递增。
- **引擎**：`on_request_start` 时
  - epoch > max：释放该 session 全部 `epoch < new` 的 lease，更新 max，再正常 match/pin；
  - epoch == max：touch 现有 lease；
  - epoch < max：stale 请求，不建立/不刷新 pin，不降 max；普通 prefix match 仍可用。
- **持久化（write-ahead + 高水位）**：`SessionSnapshot` 增加
  `serving_prefix_epoch: int = 0`（旧快照缺省 0），**仅当
  `ServingSessionState.owner_session_id == run(session_id)` 的 root loop** 写入；
  subagent 的 snapshot 不写该字段，且 subagent AgentLoop 通常没有 `session_store`
  （`agent/subagent/manager.py:1272-1335` 不传），因此它既不能 bump 也没有写盘通道。
  除 run 末尾的 snapshot 外，root loop 在 **epoch 递增后、首次使用新 epoch 发请求之前**，
  通过 SessionStore 原子写一个
  小型 epoch sidecar（例如 `<session_dir>/serving_epoch.json`，写临时文件后 `os.replace`）；
  这一步是 write-ahead，崩溃窗口最多丢失尚未发送的 epoch，不会出现「引擎已见 epoch 4、
  磁盘仍是 3」。若 sidecar 写入失败（磁盘满/权限），root loop SHALL 记录诊断并继续发送
  已递增 epoch（fail-open，已登记降级 n2）；resume 仍由 wall-clock 高水位兜底，但极端时钟
  回拨下不保证强单调。resume 时 root loop SHALL 取
  `max(snapshot.serving_prefix_epoch, sidecar_epoch, wall_clock_high_water)` 初始化
  `ServingSessionState`；旧快照/无 sidecar 时同样用 `wall_clock_high_water =
  int(time.time()*1000)` 兜底。`from_dict` 兼容旧字段；下一次 snapshot 保存把最终值写回。
  wall-clock 高水位只做大方向单调保证，数值大小本身无业务含义。
- **子 agent**：继承共享 state（session id + epoch）；`last_group` 仍是各 AgentLoop/task
  私有，不放共享 state；不把自己的 subagent_id/snapshot epoch 写回父 session。
  子 agent SHALL NOT 递增 epoch（无 `session_store`、无 write-ahead 通道）；其稳定
  prefix 变化只产生新 prefix_group（fingerprint 未变则 group 不变），compaction 不 bump
  epoch；旧 group/旧块由 TTL/session cap 回收。需有「subagent compaction/group 变化 →
  epoch 不变、无 sidecar 写入」测试，以及「root 递增→write-ahead→resume」测试（F5-R2）。
- **旧 group**：root fingerprint 变化 bump epoch → 引擎释放该 session 全部低 epoch lease；
  子 agent 同 epoch 的旧 group 不靠 epoch 释放，靠 TTL/session cap 淘汰。
  这样不会让旧 lease 永久占用 per-session cap（对抗 F13），也不引入 subagent 写 epoch。
- **不预热**：新 group 的下一次请求自然 prefill/注册；本 change 不主动 prefill。

## Decision 7：引擎 metadata 解析（对齐 A 的 `from_headers()`）

- B 实现 `nanoserve/metadata.py`，字段与 A 的 `RequestMetadata` 逐字段对应：
  `request_id`、`session_id`、`prefix_group`、`prefix_epoch`、`workflow_id`、`node_id`、
  `priority`、`deadline_ms`。
- 解析语义：缺失→默认；非法→默认 + 诊断计数（日志/`/stats` 可诊断），**不 400、不 500**。
  非法包括：非整数、负 epoch、非 `sha256:<64 hex>` 的 group、控制字符、超长（>128）、空值。
  字符串 trim；priority 越界 clamp 到 [-100,100] 用于 pin 排序（原始值记录日志）。
- **Pin 资格**：必须同时有非空 `session_id` 与合法 `prefix_group`；缺任一 → 不建立/不刷新
  lease、不处理 epoch，只走普通 prefix match，并计 `pin_skips_no_identity`。
  `prefix_epoch` 无 group 时忽略。`prefix_group` 有但无 session：不 pin（可留给 D 路由使用）。
- body 仍 `extra="ignore"`；不读取 body 元数据；未知 header 忽略。
- metadata 流：HTTP request → `AsyncLLMEngine.generate(..., metadata=)` →
  `LLMEngine.add_request(..., metadata=)` → `Sequence.metadata`；默认 `None` 兼容所有旧调用。

## Decision 8：指标口径

| 指标 | 类型 | 单位/口径 |
|---|---|---|
| `nanoserve_pinned_blocks` | Gauge | 唯一物理块（`block_pin_count > 0`） |
| `nanoserve_pinned_block_refs` | Gauge | pin 引用总数（共享块按 lease 计多次） |
| `nanoserve_pin_leases` | Gauge | 活跃 lease 数 |
| `nanoserve_pin_hit_tokens_total` | Counter | match-time 命中且**此前已被任一 lease pin** 的 token；与 `block_manager.prefix_hit_tokens` 同为 match-time 口径，是其子集 |
| `nanoserve_pin_evictions_total{reason}` | Counter | 释放的 **pin 引用数**，reason=`ttl`/`priority`/`epoch`/`session_cap`/`lease_cap`；共享块两次释放计 2 |
| `nanoserve_pin_cap_skips_total{scope}` | Counter | `scope=block`：因全局/单会话块 cap 未 pin 的块尝试；`scope=lease`：因 lease/group cap 未创建的 lease 尝试；两个单位分开，不混计 |
| `nanoserve_pin_skips_no_identity_total` | Counter | 缺 session 或 group 的请求数 |

- `block_manager.prefix_hit_tokens`（match-time，含 preemption 重 admission 的重复匹配）与
  `Metrics.prefix_cache_hits_total`（finish-time，`seq.num_cached_tokens`）是两个既有口径；
  报告不得混用。`pin_hit_tokens` 与前者同源，因此子集关系在 preemption 下仍成立。
- `pin_evictions` 与 `pinned_blocks` 不同步是正常的：前者是引用释放，后者是唯一块；文档同时给出
  `pinned_block_refs` 便于对账。
- 不新增按 session 标签的高基数指标。

## Decision 9：与现有 block hash cache 的兼容

- **无 metadata / 无 session+group**：不创建 lease、不加 pin ref、不改 `free_sequence`/
  `match_prefix` 分支、不改 `num_free_blocks` 默认值；现有 `test_block_manager.py` 的
  `num_free_blocks == 4`、`evictions == 4`、`hash_to_block == {}` 等断言原样通过。
- `enable_prefix_caching=False`：pin 必然 no-op；`enable_session_pins`（默认 **True**，
  仅在前两者与 metadata 同时满足时生效）关闭时同样 no-op。
- 不改变「匹配保留最后一个 token」、不 pin output token、不改变 `register_hashes` 的 `num_full`。
- C/D 未发 headers 时完全走旧路径；发 headers 时 priority 只影响 pin 回收。
- `make_tiny_engine` 增加 pin/TTL/cap 参数并列入 Impact，测试可构造非默认策略。

## Decision 10：A 文件修改、rebase 与实现顺序

1. B planning 基线 `ac3d4648`；实现前 rebase 到 A `agentic-serving-bench/2026-12-03`
   （实现基线 `989877df`，含契约 commit `644721f1`），PR base 指向 A 分支。
2. B 在 A 文件上做**加法式修改**：`agent/request_trace.py`（trace `serving_session_id`/
   `metadata_emitted`、serving epoch state 辅助、独立 fingerprint system-block 计数 helper）、
   `agent/loop.py`（填充 serving session/epoch、write-ahead 调用）、
   `agent/session.py`（snapshot epoch 字段 + 原子 epoch sidecar）、
   `benchmarks/serving_workload.py`（仅在 `metadata_emitted=true` 时导出 serving session）。
   **不修改** `_compute_cache_plan`/`CachePlan`/Anthropic 断点语义。
   `agent/openai_llm.py` 的 header 注入由 A 交付；A 每次请求只构造一次
   `request_headers` 并复用于 vision 400 降级重试，B 不重写、不新增重复测试（tasks 3.5
   记录该结构覆盖并 deferred）。
3. 若 A 实现与本文冲突（例如 A 已把 session_id 语义定为 run session），以 A 的契约为 base，
   B 增加 `serving_session_id`/`metadata_emitted` 字段并在 design/PR 记录；不得双 producer。
4. NanoServe 引擎改动独立仓库/分支 `agentic-serving-engine/2026-12-03` + 独立 issue/PR。
5. A replay driver 已随 `989877df` 就绪；端到端 replay 对比在 NanoServe engine 工作完成后
   补跑，未补跑时以 tiny 三臂基准作为验收并在 PR 如实标注。

## Must-ship vs Deferred

**Must-ship**

1. 消费 A 的 `RequestMetadata`/`to_headers()`/`serving.emit_metadata_headers`/
   `StablePrefixPlan`/`build_stable_prefix_plan`；B 不新增配置键/producer/hash；
   `collect_stable_system_blocks` 独立于 Anthropic `CachePlan` 统计 stable system blocks，
   `CachePlan`/Anthropic selector-on 行为保持不变；补两条回归。
2. 使用 A 的 `RequestMetadata.session_id` 承载父 serving session（字段不变）；trace 增加
   `serving_session_id`/`metadata_emitted`；export 仅在 emitted 时使用 serving session，
   否则省略 session/epoch；子 agent 继承父 session，不用 subagent_id。
3. NanoServe 按 A 语义解析 headers（缺失默认、非法默认+诊断、不 400）；metadata→Sequence。
4. **首次 prefill 后主动 pin prompt 有界头部**；refcount/TTL/块 cap/lease cap；无 session/group
   不 pin；两轮压力测试（turn 1 pin → 压力 → turn 2 命中 >0）。
5. scheduler 容量预检前的 `reclaim_for_capacity`；engine 级 priority 回收测试证明
   `pin_evictions{priority}` 增长、低 priority lease 被回收、running 保护不被破坏。
6. session 级 epoch **仅 root 写入**：root compaction / root per-run fingerprint 变化递增；
   递增后 write-ahead 持久化；resume 取 durable/wall-clock 高水位，崩溃/强杀后不回退；
   子 agent 只继承、不递增、不写 sidecar，其 group 变化只产生新 group；
   引擎高 epoch 释放、低 epoch 不回插；subagent bump 禁止测试 + root crash/resume 测试。
7. lease 数/group cap 与 `max_epoch` 有界；指标口径（pin hit 子集、evictions 单位、
   cap skips 按 block/lease 分 scope）与测试。
8. 兼容回归：无 metadata 路径、prefix caching off、Anthropic/fake LLM、现有测试不变。
9. CPU tiny 三臂基准（off / cache-on-pins-off / cache-on-pins-on）+ 压力 sizing
   **已完成并落库**（engine `914c9ec`，`benchmarks/results/session_cache.{json,md}`）：
   pressure turn-2 命中/session off 0、pins-off 0、pins-on 96（4/4 session）；warm 两缓存臂
   均 144/session；TTFT p50/p99 off 228.99/318.47、pins-off 180.43/393.25、pins-on
   146.94/262.80 ms；pinned=6、priority/ttl evictions=0；n=12，loadavg 9.9，CPU tiny 高方差。
   priority 容量回收由 engine 可达性测试覆盖（该 workload 不触发 capacity reclaim）。
10. 文档：NanoServe README/架构/基准；A 的 `docs/agentic-serving.md` rebase 后补 B 段落；
    README/README_EN/development-guide 只引用 A 的配置键。

**Deferred（显式不做，不得写成已完成）**

- 显式 unpin/session-end 控制面；
- token-range retention directives（vLLM RFC #37003 式）；
- compaction 后主动预热/预注册新前缀；
- 客户端非 0 priority 的 YAML 配置/自动赋值、deadline/critical-path（C）；
- 多副本前缀感知路由（D）；
- pin 跨进程持久化/跨副本共享、KV offload/量化；
- pin output token / 整段对话复用；
- 每 token 区间 TTL、按 group 独立 epoch；
- 大规模/真实模型 benchmark 与生产 SLO 声明。

## Testing Strategy

| 层 | 用例 | 证据 |
|---|---|---|
| metadata 解析 | A 语义：缺失默认、非法默认+诊断不 400、trim/printable、`sha256:` 格式、显式 0、priority clamp；有 session 无 group / 有 group 无 session / 只有 epoch 不 pin | `tests/test_metadata.py` |
| BlockManager | 无 metadata 现有断言不变；首次 prefill 后 header pin；pin 后 `num_free_blocks` 排除；TTL/续租；全局/单会话块 cap；lease/group cap 有界；同块多 session 大量 lease 仍受 cap；priority 回收顺序；session 级 epoch 释放所有 group；低 epoch 不回插；pin 释放三段路径含无 hash 分支；取消后 pin 仍在、TTL 后消失；prefix caching off no-op | `tests/test_block_manager.py` 扩展 |
| Engine 集成 | `make_tiny_engine`（暴露 pin 参数）两轮：turn1 prefill pin → 压力驱逐其他块 → turn2 命中 >0；scheduler 可触达 priority 回收（低 priority lease 回收、高 priority 保留、无 preempt 优先、收益计数增长）；preempt/re-admission 指标关系；abort | `tests/test_engine.py`、`tests/test_scheduler.py` |
| Server | 合法 headers 进入 stats；非法 header 默认+诊断不 400；未知 header 忽略；无 headers 现有测试不变；显式 0 | `tests/test_server.py` |
| 配置/指标 | `enable_session_pins` 默认与依赖、TTL/cap 边界；Prometheus 名称/标签；`/stats` 字段；pin hit 与 match-time prefix hit 子集；evictions 单位 | 新增 `tests/test_config.py` / `tests/test_metrics.py` |
| Asterwynd 契约 | 扩展 A 的 `test_serving_metadata.py`：header 值来自 A `RequestMetadata`；`serving_session_id` 不等于 subagent_id；selector-on fingerprint 由 A 的 `StablePrefixPlan` 决定，**包含独立统计的 cacheable system blocks 且 tools 仅连续 stable 前缀**（`sha256:<64 hex>`）；`CachePlan.stable_system_block_count` 仍为 0、现有 Anthropic selector-on 测试不变；非法值不会让请求失败 | A 测试文件扩展 + `test_context_cache.py` 回归 |
| Asterwynd epoch/ resume | 新增 `tests/agent/test_serving_epoch.py`：root compaction 成功 +1；root per-run group 变化 +1；两个不同 group sibling 连续多轮交替请求 epoch 不增长；**subagent 的 compaction/group 变化不递增 epoch、不写 sidecar**（F5-R2）；普通轮次不变；snapshot/sidecar save/load；root write-ahead 后崩溃恢复；snapshot=3 + engine max=4 + sidecar=4 的 crash/resume 不回退；旧快照时间高水位 | 新测试 |
| Asterwynd 集成 | 配置关闭零 header；开启后 OpenAILLM 请求 header 来自 A producer；vision 400/stream 重试结构上复用同一 per-request `request_headers`（重复测试 deferred，tasks 3.5）；子 agent 继承父 session/state；workflow 无父 state 不发 session/epoch；并发 sibling 不串写；trace `metadata_emitted` 与 live header 一致 | `test_openai_llm.py`、subagent/session 测试 |
| Benchmark | 三臂 + pressure/warm（engine `914c9ec`）：pressure turn-2 hits/session off 0、pins-off 0、pins-on 96（4/4）；warm 两缓存臂 144/session；TTFT p50/p99、pinned=6、evictions=0、n=12、loadavg 9.9；priority 容量回收由 engine 可达性测试承担（workload 未触发 capacity reclaim）；客户端不设置 priority（省略 header、引擎按 0） | `scripts/bench_session_cache.py` + `benchmarks/results/session_cache.{json,md}` |
| 变异/回归 | 去掉 scheduler reclaim→priority 测试红；去掉主动 pin→两轮压力测试红；去掉 snapshot 持久化→resume 测试红；配置关闭仍发 header→测试红 | review-loop 记录 |

## Risks / Trade-offs

- **R1 A 依赖/契约冻结**：A 文件仍在演进；B 必须在 A 代码可用后 rebase，且修改 A 文件需在
  stacked PR 写明。缓解：契约冻结在 A design D5；B 只加 `serving_session_id` 与 epoch 状态。
- **R2 pin 容量死锁**：refcount 语义 + 全局块 cap + 单会话 cap + lease cap + 「打满后新请求仍
  推进」回归。
- **R3 priority 回收仍不可达**：回收点放在 scheduler 容量预检前，并用 engine 级测试证明；
  BlockManager 单测不作唯一证据。
- **R4 首次主动 pin 污染尾部**：只 pin prompt 头部、有界 cap；尾部一次性工具结果不 pin。
- **R5 epoch 所有权**：epoch 仅 root/session-owner 可写；subagent 只继承、绝不 bump，
  `last_group` 放 per-AgentLoop/per-run 作用域。代价是 subagent 自己的前缀变化不会立即释放
  其旧 group lease（靠 TTL/session cap），换取「不存在 subagent 未持久化新 epoch」的不变量。
- **R6 resume epoch 回退**：唯一写者 root 在 bump 后 write-ahead sidecar + snapshot +
  wall-clock 高水位；crash/resume 测试覆盖「已发送 epoch 4、snapshot 3、sidecar 4」；
  subagent 无写盘通道，因此不产生新的崩溃窗口（F5-R2）。sidecar 写失败为 fail-open
  （记录诊断后继续，wall-clock 兜底），已在 design 明确为已知降级（building review n2）。
- **R7 trace/replay 身份**：新增 `serving_session_id`/`metadata_emitted`，export 仅在 emitted
  时使用；未发射时省略 session/epoch，不回落；test 覆盖 metadata off 与 subagent。
- **R8 指标混用**：pin_hit 与 match-time prefix_hit 同源；finish-time 计数单独说明；evictions
  单位=pin 引用；cap skips 按 block/lease 分 scope。
- **R9 恶意/异常 session**：块 cap + lease/group cap + max_epoch 有界；不把 pin 当安全隔离
  （session 可伪造，部署层鉴权）。
- **R10 CPU tiny 噪声**：三臂、固定 seed、3 次中位、同时报 hit tokens；n<100 p99 只参考。
- **R11 selector-on 边界**：fingerprint 由 A 的 `StablePrefixPlan` 决定（独立统计的
  cacheable system blocks + 连续 stable tools）；直接改 `CachePlan.stable_system_block_count`
  会破坏 Anthropic tool-only 断点与现有测试，因此 `CachePlan` 不动。

## Pre-Implementation Review

- grill（`reviews/grill-design.md`，D1–D7 + Q1–Q7 用户预授权）已确认：session 是请求元数据键、
  pin 是引擎自有 refcount lease、header 不走 body、epoch 由 compaction 驱动、子 agent 复用父
  session、测试不依赖 A replay。
- 独立对抗审阅（`reviews/grill-adversarial.md`，基线 `c783fb23`）判 **BLOCKED**。本版逐项修复：
  - F1/F2：改为消费 A 的 `RequestMetadata`/`serving.emit_metadata_headers`/`sha256:<64 hex>`/
    `StablePrefixPlan` 稳定 tools 与 system blocks 边界；删除 B 的重复 config/producer/hash；
    system block 计数改由 A 模块的 `collect_stable_system_blocks`（独立于 `CachePlan`）
    完成，`CachePlan`/Anthropic 不动；trace 增加 `serving_session_id`。
  - F3：新增 scheduler 容量预检前的 `reclaim_for_capacity` 与 engine 级 priority 测试。
  - F4：改为首次 prefill 后主动 pin prompt 有界头部；补 turn1→压力→turn2 测试。
  - F5：session epoch 随 `SessionSnapshot` 持久化 + 旧快照时间高水位兜底 + resume 测试。
  - F6/F7：header/trace 使用父 serving session；无父 state 的 workflow/benchmark 子 run 不发
    session/epoch；trace export 用 `serving_session_id`。
  - F8：定义 `on_request_start`（match 前）、`pin_prompt_head`（prefill 完成）、
    `reclaim_for_capacity`、`tick` 的调用点与顺序。
  - F9：pin 释放三段路径与 `free_sequence` 一致，补无 hash 分支测试。
  - F10：固定 match-time pin hit 口径、evictions 单位与 pinned refs 对账。
  - F11：lease/group cap、max_epoch 随 lease 生命周期淘汰。
  - F12：session+group 同时存在才 pin，缺一 no-op 并计数。
  - F13：root fingerprint/compaction 按用户确认的 Q4 递增 session epoch，释放旧 group lease；subagent 只继承不 bump。
  - F14：三臂 + 压力 sizing（num_blocks/filler）并预写判据。
  - F15：`enable_session_pins` 默认 True（仅 metadata+prefix cache 时生效），
    `make_tiny_engine` 暴露参数并列入 Impact。
  - F16/F17/F18/F19/F20：priority 客户端不设置（header 省略、覆盖 deferred 给 C）、
    vision 重试结构复用（重复测试 deferred）、基线 SHA 更新、fingerprint 措辞改为规范化
    语义、header trim/printable ASCII。
- 第二轮验证（`34082bee`）残留 4 项 medium+，本版修复：
  - F2-R：fingerprint system-block 计数与 `CachePlan`/Anthropic `cache_control` 解耦；
    `CachePlan` selector-on 仍为 0（tool-only），新增「fingerprint 含 system blocks」与
    「Anthropic selector-on 不变」两条回归。
  - F5-R：epoch 递增后 write-ahead 原子 sidecar；resume 取
    `max(snapshot, sidecar, wall_clock_high_water)`；补「引擎已见 4、snapshot 为 3」crash 测试。
  - F5-R2：epoch 明确为 root/session-owner 独占写者；subagent 无 `session_store`，只继承
    epoch、不 bump、不写 sidecar；其 group 变化只产生新 group，旧 group 由 TTL/session cap
    回收；补「subagent compaction/group 变化 → epoch 不变、无 sidecar」测试。
  - F13-R：`last_group` 移入 per-AgentLoop/per-run 作用域，不放进共享
    `ServingSessionState`；补 sibling 交替多轮测试；subagent 的 group 变化不递增 epoch。
  - F21：trace 增加 `metadata_emitted`；export 仅在 emitted 时写 serving session，否则省略
    session/epoch，禁止回落 `session_id`/subagent_id；observability/benchmark spec 同步。
  - 低严重度顺手闭合：tasks 补 `on_request_start` 0 命中高 epoch 测试；cap skips 拆
    block/lease scope；benchmark priority 回收臂用原始 header 构造 0/10。
- **本版仍需重新运行独立对抗审阅并达到 PASS（或 BLOCKED + 用户裁决）后才可进入实现**；
  当前报告与本次修订都不构成写码许可。

## Impact Analysis

- Asterwynd（stacked 修改 A 文件）：`agent/request_trace.py`（trace schema 增加
  `serving_session_id`/`metadata_emitted`、epoch state 辅助、独立 fingerprint system-block
  计数；`RequestMetadata` 字段冻结不变）、`agent/loop.py`（把 `RequestMetadata.session_id`
  填为父 serving session、root-only epoch bump/write-ahead、per-run last_group；
  **不改 CachePlan**）、
  `agent/session.py`（snapshot epoch 字段 + 原子 epoch sidecar）、
  `benchmarks/serving_workload.py`（仅 emitted 时导出 serving session）、subagent 继承测试；
  不新增 `agent/serving_metadata.py`、不新增 `serving.metadata_headers`。
- NanoServe：`nanoserve/metadata.py`（新）、`block_manager.py`、`sequence.py`、`engine.py`、
  `scheduler.py`、`async_engine.py`、`server.py`、`config.py`、`testing.py`、`metrics.py`、
  `bench.py`、`tests/`、README/docs。
- 规格：`agentic-serving`、`observability`、`benchmark` 三个 ADDED Requirement delta。
- 兼容性：无 metadata/未开启配置 = 现状；Anthropic 不变；C/D 未发 headers 走旧路径。
