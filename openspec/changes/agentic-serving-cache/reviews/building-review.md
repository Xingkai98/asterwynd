# 实现审阅 — agentic-serving-cache（issue #342）

## Reviewer

- run id: `building-agentic-serving-cache-2026-12-03`
- 时间: 2026-12-03 03:50 CST（Asia/Shanghai，夜间批次）
- 身份: 独立零记忆 building reviewer；未参与本 change 的 plan/design/实现/测试写作，只写本文件。
- 审阅基线:
  - B worktree `/root/code/worktrees/agentic-serving-cache` HEAD=`865c9098`（分支
    `agentic-serving-cache/2026-12-03`）；stacked base = A 分支 `989877df`
    （`git merge-base HEAD agentic-serving-bench/2026-12-03` = `989877df`）。
  - A worktree `/root/code/worktrees/agentic-serving-bench` HEAD=`095a8a77`（A 已在 B 的
    stacked base 之后继续修复；B 尚未 rebase 到该 head，本审阅按 A base + B diff 判定）。
  - engine worktree `/root/code/worktrees/nanoserve-engine`，B 基线 HEAD=`eb50e45`
    （B 提交 `ab9b053`、`3048dbc`、`9276731`；同分支还有 C 与 D 的 `/ready` 提交）。
    审阅期间该 worktree 后续出现 C 的未提交 benchmark 改动（`Makefile`、`nanoserve/metrics.py`、
    `nanoserve/scheduler.py`、`tests/test_scheduler.py`、`tests/test_server.py`、
    `scripts/bench_scheduling.py`、`benchmarks/results/scheduling.*`），不属于 B，不计入本报告结论。
- 方法: 逐项复核 tasks、阅读 B 的 client/engine diff 与测试、跑定向/全引擎测试与 ruff、
  构造两个独立 smoke/probe（session cap 记账、lease 元数据清理、三臂命中复跑），
  并逐条核对全量回归的 9 个失败。

## Task Verification

> 以下 0–6 为首轮（2026-12-03 03:50）核验状态；修复后的复验结论见 `## 复验`，
> 最终出口以 `## 闭环出口` 为准。

### 0. 前置门

- 0.1 [x] `reviews/grill-design.md` 存在，含 D1–D7 / Q1–Q7 与同行裸 `来源:`。
- 0.2 [x] planning 修订体现在 design/tasks：A 契约消费、首次 prefill 主动 pin、
  scheduler 可触达回收、root-only epoch + write-ahead、`serving_session_id`/`metadata_emitted`。
- 0.3 [x] `reviews/grill-adversarial.md` 最终 verdict PASS（基线 `e637f681`，medium+ 归零）。
- 0.4 [x] rebase 事实成立：merge-base = A `989877df`，B 相对 A 只有本 change 的 18 个提交。
- 0.5 [x] 无第二套 producer/config：`agent/serving_metadata.py` 不存在；客户端只读
  A 的 `RequestMetadata`；`serving.emit_metadata_headers` 是唯一开关
  （`agent/loop.py:720,1491`、`agent/openai_llm.py:29-47`、`agent/config.py:1619-1638`）；
  B 未新增 `serving.metadata_headers` 或第二套 hash。

### 1. NanoServe 测试（engine worktree）

- 1.1 [x] `tests/test_metadata.py`（11 用例）覆盖缺失默认、非法默认+诊断、显式 0、
  `sha256:<64 hex>`、trim/printable/超长、priority clamp、pin 资格和 canonical header 锁定。
- 1.2 [x] `tests/test_server.py` 覆盖合法 headers 进入 pin/stats、非法 headers 200+诊断、
  未知 header 忽略、显式 0；无 header 既有测试未改动且通过。
- 1.3 [x] `tests/test_block_manager.py` 新增 281 行覆盖主动 pin、三路释放、TTL/续租、
  全局/会话/lease/group cap、epoch 失效、priority 回收、abort 后 pin 保留、no-op；
  但「同一块 + 大量 session」压力、partial tail/output 不 pin 的直接断言较弱（见 m2）。
- 1.4 [x] `tests/test_engine.py` 覆盖 `make_tiny_engine` 参数、两轮 turn1 pin→filler→turn2 hit、
  pins-off 对照、`Sequence.metadata` 透传、0 命中高 epoch 释放。
- 1.5 [x] `test_engine.py::test_engine_priority_reclaim_is_reachable` 证明真实引擎路径回收
  低 priority lease、保留高 priority、`pin_evictions{priority}` 增长、`preemptions == 0`。
- 1.6 [x] 指标字段/口径大体覆盖；**缺少 preempt/re-admission 后 `pin_hit_tokens <=
  match-time prefix_hit_tokens` 的断言**（任务要求，见 m2）。其余 evictions 单位、pinned refs
  对账、cap skips 两 scope 已测。
- 1.7 [x] 既有 block manager 断言未改动，全部 engine 测试通过（117 passed, ruff clean）。

### 2. NanoServe 实现（engine worktree）

- 2.1 [x] `nanoserve/metadata.py` 与 A 契约对齐：缺失默认、非法默认+诊断、不 4xx、
  trim/printable/长度、`sha256:` 校验、`can_pin` 需 session+group、pin priority clamp。
- 2.2 [x] `block_manager.py` 实现 lease/refcount/TTL/caps/epoch/priority/reclaim；但
  单会话块 cap 的跨 session 共享记账有误（M1），`session_lease_keys` 清理缺失（M2）。
- 2.3 [x] `Sequence.metadata`、`add_request(metadata=)`、prefill 完成一次性
  `pin_prompt_head`（`engine.py:285-291`，先 `register_hashes`）、每 step `tick`
  （`engine.py:188`）、abort/finalize 不清 lease。
- 2.4 [x] `scheduler.py` 在 decode/running-prefill/admission 的 `cap < 1` 时先
  `reclaim_for_capacity` 再重算，仍不足才 `_make_room`/break（`scheduler.py:123-131,165-172,
  223-229`）；FCFS 其余路径与既有测试不变。
- 2.5 [x] metadata 透传、header 解析不 400、CLI 开关、`/stats`/`/metrics` 接线
  （`server.py:294-315,774-849`、`async_engine.py:102-127`）。
- 2.6 [x] `CacheConfig` pin 字段（默认 True，仅 prefix cache+metadata 生效）、
  `make_tiny_engine` 暴露 pin/TTL/cap 参数并有校验测试。
- 2.7 [~] README（`README.md:135-148`）与 `docs/架构与实现.md:348-363` 已更新；
  **`docs/Demo与复现.md` 没有 pin/session 复现命令**（任务 2.7 明确要求）。
- 2.8 [x] 在 `eb50e45` 上 `python3 -m pytest -q tests` = 117 passed；`ruff check nanoserve
  tests scripts` = All checks passed。
- 2.9 [ ] 勾选但未实现：`Xingkai98/nanoserve` issue #1 存在；`gh api
  repos/Xingkai98/nanoserve/pulls?state=all` = `[]`，远端 `agentic-serving-engine/2026-12-03`
  仍指向初始提交 `6c4e55fa`，B 代码未推送（见 m1）。

### 3. Asterwynd 测试

- 3.1 [x] `test_serving_metadata.py` 扩展：header 与 trace 同源、selector-on fingerprint
  含独立统计的 system blocks、连续 stable tools、`CachePlan.stable_system_block_count` 仍 0；
  既有 `test_context_cache.py` 通过（57 passed 组内）。
- 3.2 [x] `test_serving_epoch.py` 覆盖 root compaction +1、root per-run group 变化 +1、
  tool turn 不 bump、sibling 交替不 bump、subagent compaction/group 不 bump 不写 sidecar、
  snapshot/sidecar save/load、旧快照时间高水位、snapshot=3+sidecar=4 resume 不回退。
- 3.3 [x] `test_session.py` 覆盖 snapshot 字段往返、旧字段缺省、非法值、原子 sidecar
  （临时文件+replace）、损坏 sidecar、负 epoch 拒绝。
- 3.4 [~] 覆盖子 loop 继承/不按 subagent_id 改写/并发 contextvar/`last_group` 私有；
  但用直接构造的 child `AgentLoop` 模拟，未走真实 `SubagentManager` 的 `copy_context()`
  路径（见 m2）。
- 3.5 [ ] deferred，理由成立：A 的 `agent/openai_llm.py:79-82,99-102` 每次 chat 构造一次
  `request_headers` 并复用于 vision 400 重试；stream 重试重新读取同一 per-request metadata，
  结构同源；B 未改注入点。重复测试留 PR polish 可接受。
- 3.6 [x] `test_serving_workload.py` 覆盖 emitted/未 emitted/旧 trace/四个 sibling 不拆组；
  trace `serving_session_id`/`metadata_emitted` 有测试。
- 3.7 [x] B 定向 79 passed；`test_context_cache.py`/`test_openai_llm.py`/`test_request_trace.py`
  共 57 passed；A 既有测试只新增/夹具调整，无删除既有断言。

### 4. Asterwynd 实现

- 4.1 [x] `request_trace.py:173-191` 增加 `ServingSessionState`（无 `last_group`、
  `can_bump_epoch`）；`collect_stable_system_blocks`（`:347-380`）由
  `build_stable_prefix_plan` 复用；未复制 `RequestMetadata.to_headers`。
- 4.2 [x] `loop.py:704-726` root-only 安装 state；`:1503-1555,1592-1628` root-only bump +
  write-ahead；compaction 标记 pending（`:1238-1244`）；subagent/无 store 不 bump；
  `_compute_cache_plan`/`CachePlan` 未改。
- 4.3 [x] `session.py:213-254` snapshot 字段 + 原子 sidecar；resume 取
  `max(snapshot, sidecar, wall-clock)`（`loop.py:1562-1590`）；sidecar 写失败仅告警（F5-R3 low）。
- 4.4 [x] `serving_workload.py:539-566` 仅 `metadata_emitted=true` 时使用
  `serving_session_id`；旧 trace 按 false；不回落 `session_id`/subagent_id；保留
  `trace_session_id`/`trace_run_id` 归因。
- 4.5 [x] 父 state 继承、无父 state 不安装、无第二套 config；vision/stream 复用 A headers。
- 4.6 [ ] deferred 到 6.x 文档影响检查，理由成立（但 `docs/agentic-serving.md` 的 B 段落
  归档前必须补，否则属于文档影响遗漏）。
- 4.7 [x] 79 B 定向；更广 57 passed；全量 9 失败见下。
- 4.8 [ ] deferred 到主会话收尾，理由成立；但与 2.9 已勾选矛盾（m1）。

### 5. Benchmark 与验证

- 5.1 [~] 三臂 smoke 实际存在但只在 `/tmp/agentic_cache_smoke.py` + `/tmp/agentic_cache_smoke.json`，
  未进 repo。命中可复现：off/on+pins_off/on+pins_on = 0/0/96；但 pins-on 的
  **每 session 命中是 `[96,0,0,0]`**：`pin_block_cap=6` 被第一个 session 的 lease 占满，
  另外 3 个 session 的 turn2 命中为 0。脚本 summary 把 4 个 session 的总和当作
  `turn2_hit_median`、却把 `turns[0]` 当作 `turn2_hit_per_turn`，口径会误导（见 M3）。
- 5.2 [~] 只跑了压力臂；没有无压力「验证命中」组，也没有 p99/报告。TTFT 复跑（当前机器有并发负载）
  p50 约 468/365/352 ms，与声称的 ~223/205/134 ms 不一致，TTFT 对负载敏感（见 M3）。
- 5.3 [ ] 未落 `benchmarks/results/` 或 change evidence；repo 中没有新增 benchmark 脚本/结果。
- 5.4 [ ] `docs/基准测试报告.md` 与 README 没有 pin/session 数字口径、n、p99 说明；
  `docs/Demo与复现.md` 无复现命令。
- 5.5 [ ] deferred，理由成立。

### 6. 收尾与 PR

- 6.1–6.7 [ ] 未勾选，文件头注明由主会话在归档/PR 阶段执行；building 阶段可接受。
- 6.8 [ ] 已标 `(post-merge)`，符合收尾约定。
- 归档前必须把 6.x 勾选或标注，否则 completion gate 会红；2.9 也应与 6.7 统一。

### 全量回归基线（与任务声明核对）

- 在 B worktree 复现 9 个失败：`browser/test_service.py` 2（playwright 未装）、
  `mcp/test_mcp_manager.py` 5（fixture `uv run` 冷启动连接拒绝）、
  `web_tests/test_encoding_hygiene.py` 1（A base 三个测试文件缺 `encoding=`）、
  `test_serving_replay.py::test_injected_latency_measurement_within_tolerance` 1（负载抖动，
  单独复跑通过）。
- 9 个失败均非 B 引入：失败文件相对 A base 的 B diff 为空；encoding 失败在 A 最新
  `095a8a77` 已修复（B rebase 后应消失）；playwright/uv/replay 为环境/负载问题。
- engine 侧无 metadata 既有测试未改动并全绿；`num_free_blocks==4`、`evictions==4`、
  `hash_to_block=={}` 等断言原样通过。

## Findings

以下为 2026-12-03 03:50 首轮发现（3 medium / 3 minor / 3 nit）；逐项复验状态与
最终结论见 `## 复验` 与 `## 闭环出口`。

### M1 — [medium] 单会话块 cap 在跨 session 共享前缀时记账错误：可超 cap pin 块，且旧 session 的 cap 额度永久被占

- 文件: `nanoserve/block_manager.py:461-469`（`_pin_block` 只在 `block_pin_count[bid] == 0`
  时把 bid 加进 `session_pinned_blocks[lease.session_id]`）、`:390-397`（cap 检查使用该 set）、
  `:472-494`（`_release_lease` 只在 `block_pin_count` 归零时才可能从 set 移除）。
- 失败场景（已用独立 probe 复现）: 两个 serving session 共享同一 stable prefix（同一仓库的
  两个 CLI session 常见）。session A 先 pin 2 块（`pin_session_block_cap=2`）；session B
  匹配并 pin 同一批共享块，但这些块的 `block_pin_count` 已 >0，B 的 `session_pinned_blocks[B]`
  保持空集。B 随后还能再 pin 2 个新 unique 块，实际 B 的 lease union 达到 4 块，超过
  cap=2；全局块 cap 仍然成立，所以问题限定在单会话公平性/资源上限。反向场景：A 的 lease
  先释放、B 仍 pin 共享块时，共享块 pin count 未归零，A 的 set 中的 bid 永不清除；A 之后
  pin 新块会被错误 `pin_cap_skips{block}` 拒绝（probe: A 的 set 仍为 `{0,1}`，新 pin 4 块全 skip）。
- 必须修复: 每个 lease pin 都把 bid 计入该 lease 所属 session 的 unique 集合（不管
  `block_pin_count` 是否已 >0）；释放时仅当该 session 没有其他 lease 仍包含该 bid 时才从
  session 集合移除（与全局 pin count 解耦）；cap 检查直接使用修正后的 session 集合。
  补测试：两个 session 共享前缀后各自 pin 到 cap、释放一方后另一方仍可正常使用自己的
  cap 额度；断言每个 session 的 unique pinned blocks ≤ `pin_session_block_cap`。

### M2 — [medium] `session_lease_keys` 空集合永不清理，session churn 下元数据无界增长

- 文件: `nanoserve/block_manager.py:132-133`（`defaultdict(set)`）、`:443`（每次创建 lease
  写入）、`:496-499`（`_remove_lease` 只 discard key，不删空 set）、`:547-559`（`tick`
  只清理 `max_epoch`/`session_last_active`/`session_pinned_blocks`，不清理
  `session_lease_keys`）。
- 失败场景（已复现）: 100 个不同 `x-asterwynd-session-id` 各发一个 16-token 请求（合法
  group、prefix caching on），lease 在 TTL 后全部释放；`leases_by_key` → 0、`max_epoch`
  之后被清，但 `session_lease_keys` 仍保留 100 个空 set。请求可携带任意 session id，
  长时间运行/大量短 session 会让该 dict 按累计 session 数无界增长（每项很小但无上限），
  与 design F11/R9 的「lease/元数据有界」目标冲突。
- 必须修复: `_remove_lease` 在 `session_lease_keys[session]` 变空时删除该 key（并考虑
  `session_pinned_blocks` 空集合的 TTL 清理）；补一个多 session churn 测试，断言租约
  过期后上述 dict 尺寸回到 0/有界。

### M3 — [medium] 三臂 benchmark/文档交付未落库且口径不可复现，任务 2.7/5.1–5.4 的勾选与事实不符

- 文件/证据: `tasks.md:88-89`（2.7 要求 `docs/Demo与复现.md`）、`:182-192`（5.1–5.4）、
  `README.md:135-148`（无 pin 数字）、`docs/基准测试报告.md`（无 pin/session 章节）、
  `docs/Demo与复现.md`（无 pin 复现命令）；`benchmarks/results/` 无新增结果；repo 内无
  三臂脚本（只有 `/tmp/agentic_cache_smoke.py`、`/tmp/agentic_cache_smoke.json`）。
- 失败场景: reviewer/后续维护者无法从仓库复现实验；`turn2_hit_median=96` 实际是 4 个
  session 的总和，pins-on 的 per-session 命中是 `[96,0,0,0]`——只有第一个 session 受益，
  却被表述为三臂 turn2 命中 0/0/96。TTFT 声称 ~223/205/134 ms；我在当前负载下复跑得到
  约 468/365/352 ms（命中仍为 0/0/96），说明 TTFT 对负载高度敏感，未落原始 JSON/环境说明
  不可复核。5.2 要求的无压力组缺失，p99/n 未报告。直接违反 5.3「结果落 benchmarks/results/
  或 change evidence」和 5.4 的文档更新要求。
- 必须修复: 把三臂脚本与结果（含 seed、3 次重复、每 session 命中明细、n、CPU-only、
  TTFT/ITL p50/p99、pin_evictions、pinned_blocks）提交到 `scripts/` + `benchmarks/results/`
  或 change evidence；修 smoke 使 global/session cap 能容纳多个 session（或如实报告 1/4
  session 受益）；更新 `docs/基准测试报告.md`、README 与 `docs/Demo与复现.md`；如无法在
  本 PR 完成，则把 2.7/5.1–5.4 改回未勾并标注 deferred，不能声称已完成。

### m1 — [minor] 任务 2.9 声称已推分支并发起 NanoServe PR，但实际不存在

- 文件: `tasks.md:91-93`（2.9 [x]）。
- 证据: `gh api repos/Xingkai98/nanoserve/issues?state=all` 有 issue #1；
  `gh api 'repos/Xingkai98/nanoserve/pulls?state=all'` 返回 `[]`；远端
  `agentic-serving-engine/2026-12-03` 分支实际指向初始提交 `6c4e55fa`（与 master 相同），
  不包含 `ab9b053`/`3048dbc`/`9276731`。
- 失败场景: PR 评审者按 2.9 去仓库看不到实现；与 4.8/6.7 的「PR 由主会话收尾阶段创建」
  自相矛盾，completion/traceability 失真。
- 必须修复: 将 2.9 改回未勾并并入 6.7，或实际用 `gh api` 推 blob/tree/commit/ref 并开 PR，
  在 tasks/PR 记录 sha 与 URL。

### m2 — [minor] 若干 tasks 要求的测试只有弱覆盖

- 文件/任务: `tasks.md:54-56`（1.6 preempt/re-admission 的 pin_hit 子集）、
  `:41-42`（1.3「同一块 + 大量不同 session」lease 数有界）、`:46-49`（1.3 partial
  tail/output 不 pin）、`:111-114`（3.4 真实 subagent 继承）。
- 现状: 1.6 只有无 preemption 的 `pin_hit <= prefix_hit`；1.3 的 partial tail 用例实际是
  10 个完整 block；1.3 无大量 session 压力；3.4 用直接构造 child loop 模拟，未走
  `SubagentManager` 的 `copy_context()`。这些不影响当前已实现行为（结构上 pin hit 是
  match-time 子集；pin 只取 full blocks），但任务要求没有逐项证据。
- 必须修复: 补 4 个针对性测试，或在 tasks 中明确标 deferred 并说明结构论证替代。

### m3 — [minor] 客户端 priority=0 的 proposal/spec 声明与实现不一致

- 文件: `proposal.md:126-128`（「本 change 客户端 SHALL 发送 priority=0」）、
  `agent/loop.py:1530`（`priority=overrides.priority if overrides is not None else None`）；
  B 不设置 overrides，所以默认请求不发送 `x-asterwynd-priority`。引擎缺失默认 0，行为等价。
- 失败场景: 按 spec 做 wire 级断言的客户端测试会红；文档声称的 header 集合与实际不符。
- 必须修复: 二选一：在 serving state 路径显式填 `priority=0` 并补 header 测试；或把
  proposal/spec 改为「默认省略，引擎按 0」并加说明。

### n1 — [nit] `metadata_emitted` 的语义边界仍未写清（已知 F21-L）

- `metadata_emitted=false` 时实现仍会发送 `prefix-group`/workflow/node（无 session 时），
  并照常导出这些字段；observability spec 的「实际发送了 serving headers」措辞把
  prefix-group 也算作 serving header，与实现/导出语义（只对 session/epoch/priority/
  deadline 负责）不完全一致。建议在 spec/README 明确 false 只表示 session/epoch 身份未发射。

### n2 — [nit] sidecar 写失败仍 fail-open（已知 F5-R3）

- `agent/loop.py:1622-1628`：`save_serving_epoch` 失败只 warning，随后仍用新 epoch 发请求，
  违反 design「新 epoch 必定已 write-ahead」的强不变量。磁盘满/权限异常下引擎已见未持久化
  epoch，resume 可能回退。建议 fail-closed（不发新 epoch，退回旧 epoch 并诊断）或把该降级
  写进 spec 并补测试。

### n3 — [nit] F2-L 回归仍缺

- selector-on 下 A trace 的 `stable_prefix_hash` 与 B/header 的 `prefix_group` 是否相等
  没有回归测试；当前实现都走 `build_stable_prefix_plan`，风险低，但建议按 grill-adversarial
  的 F2-L 登记补一条 equality 断言。

## 复验

复验时间 2026-12-03 04:25 CST。B client HEAD=`34f57d31`（含首轮报告提交 `6f15133a` 与闭环
文档提交 `34f57d31`）；engine HEAD=`b81497c`（修复提交 `367b251`、`6f869da`、`914c9ec`、
`b81497c`）；两个 worktree 均 clean。A stacked base 仍为 `989877df`。复验按独立 probe、
提交的 benchmark 1-repeat 复跑与全量测试完成。

### M1 — 已修复（engine `367b251`）

- 代码：`nanoserve/block_manager.py:390-404` 的 cap 检查改为「全局唯一块 cap + 本 session
  unique 集合 cap」两个独立条件；`:465-478` 的 `_pin_block` 每次 pin 都把 bid 计入所属
  session 集合（不依赖全局 `block_pin_count`）；`:479-501` 的 `_release_lease` 仅在本 session
  无其他 lease 仍 pin 该块时才移除 session 记账。
- 独立 probe（复跑首轮同一场景，`pin_session_block_cap=2`）：session B 共享 A 的 2 块后
  `session_pinned_blocks[B] == {0,1}` 且 lease union=2（首轮为 4，已修复）；A 释放 lease 后
  A 集合清空，随后 A 可重新 pin 2 个新块；双向超 cap/永久占额均消失。
- 回归：`tests/test_block_manager.py:408` `test_session_block_cap_accounts_for_cross_session_shared_pins`；
  engine 全量 127 passed。

### M2 — 已修复（engine `367b251`）

- 代码：`_remove_lease`（`nanoserve/block_manager.py:505-514`）在 `session_lease_keys[session]`
  变空时删除 key，并清理空 `session_pinned_blocks`；`tick`（`:565-580`）增加空集合清理。
- 独立 probe：100 个唯一 session（各 1 block）在 TTL 后 `leases_by_key=0`、
  `session_lease_keys=0`、`session_pinned_blocks=0`；再过 idle TTL，`max_epoch=0`、
  `session_last_active=0`。首轮的 100 个空 set 泄漏消失。
- 回归：`tests/test_block_manager.py:459` `test_session_metadata_is_bounded_after_session_churn`；
  engine 全量 127 passed。

### M3 — 已修复（engine `914c9ec`/`b81497c` + client `34f57d31`）

- 落库：`scripts/bench_session_cache.py`、`benchmarks/results/session_cache.{json,md}`；
  README、`docs/架构与实现.md`、`docs/基准测试报告.md` §4.7、`docs/Demo与复现.md` §3.2 更新；
  tasks 2.7/5.1–5.4 引用实际文件与数字；2.9 改回未勾并 deferred 到 6.7，不再虚报。
- 结果核对：pressure per-session 命中 off 0/0/0/0、pins-off 0/0/0/0、pins-on 96/96/96/96；
  warm off 0、pins-off/pins-on 144/144/144/144；TTFT p50/p99、n=12、loadavg=9.9、pinned=6、
  priority/ttl evictions=0 与 tasks/README/md 一致。
- 独立复跑（`--repeats 1`，本轮 loadavg≈8.24，输出到 `/tmp` 未改 repo）：命中模式与
  per-session 值一致（pressure 0/0/96，warm 0/144/144）；TTFT 绝对毫秒不同（pressure
  175.97/79.01/50.30 ms vs 提交的 228.99/180.43/146.94 ms），但三臂排序方向一致，文档已披露
  loadavg、n 小样本与 CPU tiny 高方差。M3 的证据/文档/口径问题闭环。
- 边界（minor 登记，不阻塞）：该 benchmark 为每个 session 新建独立 tiny engine（脚本
  docstring 已说明），因此验证的是 session 内 pin 保护，不直接验证跨 session 共享 pin；
  后者由 engine 单测覆盖。结果 md 未显式写 fresh-engine-per-session，建议补一句。另
  `_to_markdown` 对非 `--repeats 3` 的运行仍硬编码「3 次重复」（我用 1 次复跑时观察到）；
  提交的 artifact 是 3 次运行，当前无事实影响，登记 nit。

### 其余 minor/nit 状态

- m1 已闭环：2.9 未勾 + deferred 到 6.7（issue #1 已有；engine 分支尚未 push/开 PR），不虚报。
- m2 部分闭环：新增跨 session cap 与 50-session churn 直接回归；1.6 preempt/re-admission 的
  pin-hit 子集与 3.4 真实 `SubagentManager` 路径按结构论证登记 deferred。但 tasks 闭环映射
  声称「partial-tail 已有直接回归」不准确：现有 pin 测试仍使用 full-block prompt，没有非整除
  partial tail / output 的直接断言；「同一块 + 大量 session」也只有 2-session 共享与
  50-session 不同块 churn。保留为 minor，不阻塞本 change。
- m3/n1/n2/n3 已闭环：proposal/design/spec 改为客户端不设置 priority（header 省略、引擎按 0）；
  `metadata_emitted` 的 session/epoch 边界已写清；sidecar fail-open 作为已知降级写入 design R6；
  A trace 只保留 `prefix_group`（无 `stable_prefix_hash` 副本），n3 无需额外 equality 回归。
- 复验测试：engine `pytest -q` 127 passed、`ruff check nanoserve tests scripts` clean；
  B client 79 passed；A 回归 `test_context_cache.py`/`test_openai_llm.py`/`test_request_trace.py`
  57 passed；committed benchmark 1-repeat 复跑命中一致。
- 说明：本轮 engine worktree 已 clean（无首轮观察到的 C 未提交改动）；`6f869da` 只改 C 的
  waiting 准入/metrics 标签并补 C 回归，127 tests 全绿，未见 B 行为回归。

## 闭环出口

PASS

- 复验后 medium+ = 0：M1/M2/M3 均已由提交修复并独立验证，没有新增 medium+。
- 剩余 minor/nit 已登记：m2 的 partial-tail/same-block-many-session 测试缺口与 closure map
  措辞、benchmark fresh-engine-per-session 边界与 markdown 固定「3 次」文案；不影响本
  change 的验收结论。
- 后续收尾仍受 deferred 边界约束：2.9/4.6/4.8/5.5/6.x 由主会话在归档/PR 阶段执行；
  tasks 归档时需全部勾选或标注 `(post-merge)`，并补 `docs/agentic-serving.md` 的 B 段落。
