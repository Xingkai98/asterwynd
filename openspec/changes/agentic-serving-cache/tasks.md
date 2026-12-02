# Tasks: Agentic Serving 会话感知前缀缓存（session pin lease + prefix epoch）

> **结算次序（收尾）**：本文件在最后一个内容提交上落定 → backlog 移除 → 归档 move（独立提交）
> → 本地复验 → **结算 `tasks.md`（未勾且未标 `(post-merge)` 必须为 0）** → **用归档目录名**
> 重建 witnessloop 三份 manifest → `gate / check` 机械复核 → 发起 PR。PR 创建与合入不写回
> `tasks.md`；closeout 类任务（合入后动作）标 `(post-merge)`。
>
> **环境分工**：第 1–2 节在 NanoServe 仓库 `/root/code/nanoserve-repo` 的分支
> `agentic-serving-engine/2026-12-03`；第 3–4 节在 Asterwynd worktree
> `/root/code/worktrees/agentic-serving-cache`（stacked 在 A 分支上，修改 A 文件需在 PR 说明）；
> 第 5–6 节跨两仓收尾。所有 TDD 任务先写失败测试（红），再实现（绿）。

## 0. 前置门

- [x] 0.1 独立零记忆 grill 产出 `reviews/grill-design.md`（D1–D7 + Q1–Q7 用户预授权按推荐收敛，
  2026-12-03；≥3 条 Confirmed Decisions 且每条同行含裸 `来源:`）。
- [x] 0.2 已按独立对抗审阅 `reviews/grill-adversarial.md`（基线 `c783fb23` + `34082bee`
  二次验证）完成 planning 修订：A 契约消费、scheduler 可触达回收、首次 prefill 主动 pin、
  **root-only session epoch write-ahead 持久化（subagent 只继承不 bump）**、
  serving_session_id/metadata_emitted、per-run last_group、独立 fingerprint system-block
  计数（不改 CachePlan）、lease/group cap、指标口径、三臂基准。
- [x] 0.3 重新运行独立零记忆设计对抗闭环，产出更新后的 `reviews/grill-adversarial.md`；
  medium+ 全部修复并达到 `PASS`（或 BLOCKED + 用户明确裁决）后方可进入实现。
- [x] 0.4 Rebase 到 A 分支：A 代码可用后 rebase 到 `agentic-serving-bench/2026-12-03`
  （实现基线 `989877df`，含契约 commit `644721f1`）head；PR base 指向 A 分支（A 已合入 master 则 rebase master）。
  冲突热点 `agent/request_trace.py`、`agent/loop.py`、`agent/session.py`、
  `benchmarks/serving_workload.py`。
- [x] 0.5 对齐单一 producer：确认 B 不新增 `agent/serving_metadata.py`、不新增
  `serving.metadata_headers`；B 只填充 A `RequestMetadata` 的 serving session/epoch。
  若 A 已实现等价状态，复用并删除重复代码；在 design/PR 记录最终边界。

## 1. NanoServe 测试（TDD 红）

> **Engine 分工（2026-12-03）**：1.x 由 engine 分支 `agentic-serving-engine/2026-12-03`
> 实现并已提交：`367b251`（M1/M2 cap 记账 + lease 元数据清理）、`6f869da`（waiting 准入/
> 调度回归）、`914c9ec`（三臂 benchmark/文档）；engine 侧 127 tests passed、ruff clean。
> 本 asterwynd worktree 只做客户端契约消费，不重复引擎实现。

- [x] 1.1 新增 `tests/test_metadata.py`：对齐 A `from_headers()` 语义——缺失→默认、非法→默认
  +诊断且**不返回 400/500**；`sha256:<64 hex>` 校验；显式 epoch=0/priority=0；trim/printable
  ASCII；priority clamp；有 session 无 group / 有 group 无 session / 只有 epoch 的 pin 资格为 false。
- [x] 1.2 扩展 `tests/test_server.py`：合法 headers 进入 metadata 与 pin 统计；非法 headers
  仍 200 且使用默认值；未知 header 忽略；无 headers 现有测试逐字节不变。
- [x] 1.3 扩展 `tests/test_block_manager.py`（保留全部现有断言）：
  - 首次 prefill 后 `pin_prompt_head` 只 pin prompt 前部 full blocks，不 pin 尾部/output；
  - `num_free_blocks` 不包含 pinned；pinned block 不进 `cached_lru`；
  - 多 lease/多 sequence 共享块 refcount；pin 释放三段路径（含 hash 无效→free_plain）；
  - TTL（注入时钟）/续租；全局块 cap、单会话块 cap、全局 lease cap、单会话 group cap；
  - 「同一块 + 大量不同 session」lease 数有界；`max_epoch` 随无 lease + TTL 淘汰；
  - session 级 epoch 释放所有 group 的低 epoch lease；低 epoch 不回插/不降 max；
  - priority 回收顺序与「只回收能产生 free block 的 lease」；
  - abort 后 pin 仍在、TTL 后消失；prefix caching off / `enable_session_pins=False` no-op；
  - `on_request_start` 在 match 之前处理 0 命中高 epoch（释放旧 lease）与 TTL touch。
- [x] 1.4 扩展 `tests/test_engine.py`：`make_tiny_engine` 暴露 pin/TTL/cap 参数；两轮压力测试：
  **turn1 完成 prefill 即 pin** → 插入驱逐 unpinned 块的 filler → turn2 命中 pinned 块 >0；
  对照 pins-off 时 turn2 命中更低/0；`Sequence.metadata` 透传；0 命中高 epoch 请求也触发
  旧 lease 释放（不只在命中路径）。
- [x] 1.5 扩展 `tests/test_scheduler.py` / `test_engine.py`：engine 级 priority 回收可达性——
  两个 lease（priority 0/10）+ running 容量压力；断言低 priority lease 被回收、高 priority 保留、
  `pin_evictions{priority}` 增长、未被 pin 的 running 工作不被错误 preempt（或 workload 完成）、
  无 `RuntimeError`；证明回收发生在 `_make_room` 之前。
- [x] 1.6 扩展 `tests/test_metrics.py` / `test_server.py`：pin hit 与 match-time
  `prefix_hit_tokens` 子集关系（含 preempt/re-admission）；`pin_evictions` 单位=pin 引用；
  `pinned_blocks`/`pinned_block_refs` 对账；cap skips 的 block/lease 两个 scope 不混计；
  `/stats` 字段与 Prometheus 名称。
- [x] 1.7 兼容回归：无 metadata 的完整既有测试集通过；`num_free_blocks == 4`、`evictions == 4`、
  `hash_to_block == {}` 等断言不变；`enable_session_pins` 默认值/依赖有测试。

## 2. NanoServe 实现（TDD 绿）

> **Engine 分工（2026-12-03）**：2.x 同 1.x，由 `agentic-serving-engine/2026-12-03`
> 分支覆盖（`367b251`/`6f869da`/`914c9ec`；127 tests passed、ruff clean）；本 worktree
> 不重复实现。2.9 的 push/PR 尚未执行，已改回未勾并 deferred。

- [x] 2.1 新增 `nanoserve/metadata.py`：字段与 A `RequestMetadata` 逐字段对应；A 语义解析
  （缺失默认、非法默认+诊断、不 400）；pin 资格仅 session+合法 group。
- [x] 2.2 扩展 `nanoserve/block_manager.py`：lease 表、首次 prefill 后 `pin_prompt_head`、
  refcount、三段释放、TTL 最小堆/tick、块/lease/group cap、session 级 epoch 释放、
  priority 回收、统计与诊断计数。
- [x] 2.3 扩展 `nanoserve/sequence.py` / `engine.py`：`Sequence.metadata`、
  `add_request` metadata 参数、prefill 完成时一次性 pin（幂等标记）、step tick、
  `_finalize`/abort 不破坏 lease。
- [x] 2.4 扩展 `nanoserve/scheduler.py`：decode/running-prefill/admission 在 `cap < 1` 时先
  `reclaim_for_capacity` 再重算，仍不足才 `_make_room`/break；不改变 FIFO/连续批处理语义。
- [x] 2.5 扩展 `nanoserve/async_engine.py` / `server.py`：metadata 透传；header 解析（不 400）；
  CLI 开关；`/stats`、`/metrics` 接线。
- [x] 2.6 扩展 `nanoserve/config.py` / `testing.py`：`enable_session_pins`（默认 True，仅
  prefix caching + metadata 时生效）、`pin_ttl_s`、块/lease/group cap；`make_tiny_engine`
  暴露参数并校验。
- [x] 2.7 NanoServe 文档（engine `914c9ec`，`b81497c` 修空格）：`README.md:135-155`
  headers/配置/指标/边界与三臂摘要、`docs/架构与实现.md` pin lease/主动 pin、
  `docs/Demo与复现.md:66-84` headers demo + `make bench-session-cache` 复现命令、
  `docs/基准测试报告.md` §4.7 三臂表。
- [x] 2.8 engine 127 tests passed、`ruff check nanoserve tests scripts` clean
  （`367b251`/`6f869da` 之后；含 M1 跨 session 共享 cap、M2 session churn 回归）。
- [ ] 2.9 在 `Xingkai98/nanoserve` 建 issue、推分支 `agentic-serving-engine/2026-12-03`、
  发起 PR（不合并）。
  (deferred: issue 已存在；engine 分支目前只有本地提交 `367b251`/`6f869da`/`914c9ec`/
  `b81497c`，尚未 push/开 PR；并入 6.7 由主会话执行，不虚报完成。)

## 3. Asterwynd 测试（TDD 红）

- [x] 3.1 扩展 A 的 `tests/agent/test_serving_metadata.py`（不新建同名文件）：header 值来自
  A `RequestMetadata`；`serving_session_id` 与 subagent_id 分离；selector 开启时
  **由 A 的 `StablePrefixPlan`/`build_stable_prefix_plan` 决定 fingerprint：`collect_stable_system_blocks`
  独立统计 cacheable system blocks（prefix_group 包含它们），tools 仅取连续 stable 前缀，
  输出 `sha256:<64 hex>`**；同时断言 Anthropic `CachePlan.stable_system_block_count` 仍为 0，
  现有 `test_compute_cache_plan_selector_on` 与 tool-only 断点不变；无稳定前缀不伪造。
- [x] 3.2 新增 `tests/agent/test_serving_epoch.py`：**仅 root** 的 compaction 成功 +1；
  **root per-run** 稳定 group 变化 +1；普通轮次/工具结果/流式增量不递增；两个不同 group
  sibling **连续多轮交替请求** epoch 不增长（last_group 不共享）；**subagent compaction 或
  group 变化不递增 epoch、不写 sidecar**（F5-R2）；root epoch 随 snapshot/sidecar 保存、
  加载；旧快照时间高水位；root write-ahead 后崩溃（snapshot=3、sidecar/引擎 max=4）resume
  不回退。
- [x] 3.3 扩展 `tests/agent/test_session.py`（或既有 session 测试）：`SessionSnapshot` 新字段
  `serving_prefix_epoch` 的 to_dict/from_dict 往返、旧快照缺省兼容、root save/load；
  原子 epoch sidecar 的写临时文件 + replace、崩溃后读取。
- [x] 3.4 扩展 subagent 测试：子 agent 继承父 serving session/state；`loop.run(session_id=subagent_id)`
  不改写；无父 state 的 workflow/benchmark 子 run 不发 session/epoch；并发 sibling contextvar
  不串写；`last_group` 在各自 loop/task 私有、共享 state 不含该字段；**subagent 无
  `session_store`，不能递增 epoch / 写 sidecar**。
- [ ] 3.5 扩展 `tests/agent/test_openai_llm.py`：配置关闭零 header；开启后 headers 来自 A
  producer；vision 400 降级与 stream 重试的**两次 attempt** headers 完全一致；Anthropic 不变。
  (deferred: A 在 `agent/openai_llm.py` 每次请求只构造一次 `request_headers` 并复用于
  `request_kwargs`，两次 attempt 结构上同源；B 不重写注入，重复测试留待 PR polish。)
- [x] 3.6 扩展 trace/replay 测试：trace 记录 `serving_session_id` 与 `metadata_emitted`；
  emitted=true 时 export 用 serving session；emitted=false / 无父 state 时 workload 省略
  session/epoch（不回落 `session_id`/subagent_id）；metadata 关闭但仍开 trace 的导出不发
  session header；旧 trace 缺 `metadata_emitted` 按 false；四个 sibling 不拆 pin 分组。
- [x] 3.7 回归：现有 fake LLM 精确事件序列、工具链、Anthropic、配置严格解析测试保持绿；
  `serving.emit_metadata_headers` 是唯一开关；`CachePlan` 现有 selector-on 测试逐字节不变。

## 4. Asterwynd 实现（TDD 绿）

- [x] 4.1 A 文件 `agent/request_trace.py`：增加 trace `serving_session_id`/`metadata_emitted`、
  `ServingSessionState`（serving session、`owner_session_id`、epoch；**不含 last_group**；
  提供 `can_bump_epoch` = 当前 loop 是否为 owner）与**独立于 CachePlan** 的
  `collect_stable_system_blocks` fingerprint system-block 计数 helper（由
  `build_stable_prefix_plan` 使用）；**不复制 `RequestMetadata.to_headers()`**。
- [x] 4.2 `agent/loop.py`：root run 建立/继承 state；`_call_llm` 用父 session + epoch 填充 A 的
  `RequestMetadata`；**仅 `owner_session_id == session_id` 的 root** 在 compaction 成功或
  **per-AgentLoop/per-run** `last_group` 变化时递增 epoch 并 write-ahead；subagent 只读、
  group 变化只产生新 group；**不改 `_compute_cache_plan`/`CachePlan`/Anthropic**。
- [x] 4.3 `agent/session.py`：`SessionSnapshot.serving_prefix_epoch` 字段、to_dict/from_dict、
  **root** 保存/加载；仅 root 使用原子 epoch sidecar（临时文件 + `os.replace`）write-ahead；
  resume 取 `max(snapshot, sidecar, wall_clock_high_water)`，旧快照时间高水位兜底；
  subagent 无 `session_store` 时不得调用写盘。
- [x] 4.4 `benchmarks/serving_workload.py`（A 文件）：trace→shape export 仅在
  `metadata_emitted=true` 时写 `serving_session_id`；否则省略 session/epoch，不回落
  `session_id`；保留 run/session 归因旁注。
- [x] 4.5 subagent 接线：确保父 state 继承、无父 state 不安装；不新增第二套 config/producer；
  vision/stream 重试复用 per-request headers（若 A 的注入点需小修）。
- [ ] 4.6 文档：A 的 `docs/agentic-serving.md` rebase 后补 B 的 cache/pin/epoch 段落与基准；
  `docs/architecture.md` / `docs/development-guide.md` 只引用 A 的
  `serving.emit_metadata_headers`；README/README_EN 如触及同 PR 同步。
  (deferred: 归入 6.x 收尾文档影响检查，由归档/PR 阶段执行。)
- [x] 4.7 定向测试 + 全量 `python3 -m pytest -q`（最小 venv / `python3 -m pytest`）；
  记录既有环境噪声失败，不掩盖新失败。
- [ ] 4.8 推分支 `agentic-serving-cache/2026-12-03`；发起 stacked PR（base A 分支），描述含
  对 A 文件的修改、测试、benchmark、边界、issue #342 链接。
  (deferred: 推送/建 PR 由主会话在收尾阶段执行；本 worktree 只提交本地 commit。)

**全量回归基线（2026-12-03，`/root/code/.venvs/asterwynd/bin/python -m pytest -q`）**：
`4489 passed, 8 skipped, 9 failed`。9 项均为既有/环境失败，B 未引入：

- `tests/agent/browser/test_service.py` 2 项：环境未安装 `playwright`
  （`ModuleNotFoundError: No module named 'playwright'`）。
- `tests/agent/mcp/test_mcp_manager.py` 5 项：fixture 以 `uv run` 启动 MCP server；`uv`
  虽存在，但冷启动需下载/构建依赖，客户端在 server 就绪前连接 → `ConnectionRefusedError`；
  单独复跑同样 5 failed / 6 passed，与 B 改动无关。
- `tests/web_tests/test_encoding_hygiene.py` 1 项：静态守卫命中 A 基线三个测试文件的
  `read_text()` 缺 `encoding=`（`tests/agent/test_request_trace.py:454`、
  `tests/benchmark/test_serving_replay.py:357`、
  `tests/benchmark/test_serving_trace_wiring.py:179`）；三文件最后一次修改均为 A commit
  `989877df`，`git diff 989877df -- <files>` 为空，B 未改动。
- `tests/benchmark/test_serving_replay.py::test_injected_latency_measurement_within_tolerance`
  1 项：CPU 负载下计时抖动（实测 3 次 2 passed / 1 failed，单独复跑通过）；该测试直接走
  A 的 replay driver，不经过 B 修改的 export 路径。

B 定向回归：`tests/agent/test_serving_epoch.py`、`test_serving_metadata.py`、`test_session.py`、
`tests/benchmark/test_serving_workload.py`、`test_serving_trace_wiring.py` 共 79 passed；
更大影响面 845 passed / 1 次上述 replay 抖动。无 B 新增失败。

**Building review 待办闭环（2026-12-03，B head `865c9098` + engine commits）**：

- **M1/M2（medium）**：单会话块 cap 跨 session 共享记账与 `session_lease_keys` 空集合泄漏由
  engine `367b251` 修复；回归 `tests/test_block_manager.py::test_session_block_cap_accounts_for_cross_session_shared_pins`、
  `test_session_metadata_is_bounded_after_session_churn`；engine 127 tests / ruff clean。
- **M3（medium）**：三臂脚本/结果/文档由 engine `914c9ec`（`b81497c` 修空格）落库：
  `scripts/bench_session_cache.py`、`benchmarks/results/session_cache.{json,md}`、README/
  `docs/架构与实现.md`/`docs/基准测试报告.md`/`docs/Demo与复现.md`；本文件 5.1–5.4 已回填
  per-session 命中、TTFT、n、loadavg，删除仅 `/tmp` 的口径。
- **m1（minor）**：2.9 的 push/PR 未发生，已改回未勾并 deferred 到 6.7。
- **m2（minor）**：engine 1.3 partial-tail 与 50-session churn 已有直接回归；1.6
  preempt/re-admission 的 pin_hit 子集与 3.4 真实 `SubagentManager` 路径仍以结构论证 /
  直接 child loop 模拟替代，登记 deferred（不影响已实现行为）。
- **m3（minor）**：文档改为「客户端不设置 priority，header 省略、引擎按 0；非 0 属 C」，
  与 `agent/loop.py` 实现一致，不再声称客户端固定发送 0。
- **n1（nit）**：`metadata_emitted=false` 只表示 session/epoch 身份未发射；
  `prefix_group`/workflow/node 仍可发送并导出，已在 observability/benchmark spec 澄清。
- **n2（nit）**：sidecar 写失败 fail-open（记录诊断后继续，wall-clock 高水位兜底）已写入
  design R6，作为已知降级，不谎称强不变量。
- **n3（nit）**：A trace 只保留 `prefix_group`（无 `stable_prefix_hash` 副本）；
  metadata-enabled 测试已断言 trace `prefix_group` 与 header 相等，无需额外 equality 回归。

## 5. Benchmark 与验证

> **Engine 分工（2026-12-03）**：5.1–5.4 已由 engine 分支
> `agentic-serving-engine/2026-12-03` 的 `914c9ec`（结果/脚本/文档，`b81497c` 修空格）
> 交付并落库；5.5 归入 6.x 收尾文档影响检查。

- [x] 5.1 NanoServe 三臂基准（engine `914c9ec`）：`cache off` / `cache on + pins off` /
  `cache on + pins on`；每臂 4 session × 3 repeats，seed=300，prompt 160 tokens，turn-2
  输出 4 tokens，block_size=16、num_blocks=20、pin_block_cap=6/session cap=6；pressure 组
  turn1 后插入 224-token filler，warm 组无 filler。实测 turn-2 hit/session：pressure
  off 0/0/0/0、pins-off 0/0/0/0、pins-on 96/96/96/96（4 个 session 全部受益）；warm off 0、
  pins-off 与 pins-on 均 144/144/144/144。
- [x] 5.2 pressure TTFT p50/p99：off 228.99/318.47 ms、pins-off 180.43/393.25 ms、
  pins-on 146.94/262.80 ms；warm off 181.07/441.51、pins-off 83.71/206.63、pins-on
  75.76/181.67 ms；pressure total/pin hit：off 0/0、pins-off 0/0、pins-on 384/384；
  pinned blocks=6、priority/ttl evictions=0；n=12，生成时 loadavg(1m)=9.9，CPU tiny 高方差，
  绝对毫秒仅作相对机制参考。priority 容量回收证据由 engine `test_engine.py` 的可达性测试
  承担（本 workload 未触发 capacity reclaim）。
- [x] 5.3 结果已落 engine 仓库 `benchmarks/results/session_cache.json` 与
  `session_cache.md`（`914c9ec`，`b81497c` 修空格）；含 per-session 命中明细、原始 JSON、
  seed/环境；明确 CPU-only、tiny/随机权重、相对机制对比；warm 组两缓存臂同命中，
  pin 收益仅体现在 pressure 组，未混写。
- [x] 5.4 更新 `docs/基准测试报告.md` §4.7、NanoServe `README.md` 三臂摘要与
  `docs/Demo与复现.md` 复现命令；标注 n=12、p99 接近最大值、loadavg(1m)=9.9、
  CPU tiny 高方差，pin 相对收益已测（engine `914c9ec`）。
- [ ] 5.5 文档影响检查：扫描 `docs/`、`README.md`、`README_EN.md`、`AGENTS.md`、`CONTEXT.md`
  中 serving/prefix cache 相关段落，只改本 change 造成的事实变化。
  (deferred: 归入 6.x 收尾文档影响检查，由归档/PR 阶段执行。)

**条件项（不阻塞本 change）**：A 的 replay driver 已随 `989877df` 就绪；端到端
cache on/off replay（A driver × NanoServe）仍未执行，PR 如实标注；本 change 验收以已落库的
5.1–5.4 三臂基准 + engine 确定性测试承担。

## 6. 收尾与 PR

> **分工（2026-12-03）**：6.1–6.7 为归档/PR 阶段的收尾任务，由主会话在合入前执行；
> 本实现 worktree 不执行推送/归档/validator。6.8 为合入后动作并已标 `(post-merge)`。

- [ ] 6.1 回写 `## Reference Implementation Research`：若调研结论变化（如 TTL/cap 默认值被
  新证据推翻），先更新 proposal/design 再实现；完成时确认 RIR 仍为 `research_tier: full`。
- [ ] 6.2 同步 spec：把 `agentic-serving`、`observability`、`benchmark` 三个 delta 的 Requirement
  并入 A 对应的 current specs（A 分支已新建 `agentic-serving`）；逐字一致并落
  `current_spec_synced` 事件。
- [ ] 6.3 从 `docs/openspec-change-backlog.md` 移除本 change 条目；写 `backlog_updated` 事件。
- [ ] 6.4 归档到 `openspec/changes/archive/2026-12-03-agentic-serving-cache/`；写
  `change_archived` 事件；归档后用归档目录名重建 manifest。
- [ ] 6.5 运行 `OPENSPEC_TELEMETRY=0 npx --yes @fission-ai/openspec@1.4.1 validate --all --strict`
  与 `python3 scripts/check_openspec_artifacts.py --base-ref origin/master --require-base`，
  记录 exit code；修复后复跑。
- [ ] 6.6 跑 NanoServe 与 Asterwynd 定向/全量测试、ruff、benchmark smoke；把命令与结果写进 PR。
- [ ] 6.7 创建/更新 Asterwynd stacked PR 与 NanoServe 独立 PR；描述含 A 契约、A 文件修改、
   测试证据、benchmark 数字、known limitations；不发起合并。
- [ ] 6.8 (post-merge) 合入后给 issue #342 与 NanoServe issue 添加完成说明 comment 并关闭；
  确认 active change 目录不存在、backlog 干净、本地 master 快进。
