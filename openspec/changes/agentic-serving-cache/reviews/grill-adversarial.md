# 设计对抗审阅 — agentic-serving-cache（issue #342）

## Reviewer

- run id: `adversarial-agentic-serving-cache-2026-12-03`
- 时间: 2026-12-03 02:16 CST（Asia/Shanghai，夜间批次）
- 身份: 独立零记忆设计对抗审阅 subagent；未参与本 change 的 plan/proposal/design/tasks/spec 写作，只写本文件。
- 审阅基线: B worktree HEAD=`c783fb23`（分支 `agentic-serving-cache/2026-12-03`）；A worktree `/root/code/worktrees/agentic-serving-bench` HEAD=`1505a0e4`；NanoServe `/root/code/nanoserve-repo` HEAD=`9972d33`。
- 复审基线: B worktree HEAD=`34082bee`（diff `0ceec528..34082bee`），2026-12-03 02:30 CST；对 F1-F20 做修复验证，并追加本轮残留/新发现（见 `## Verification`）。
- 最终收口基线: B worktree HEAD=`e637f681`（diff `c3ac2fbb..e637f681`），2026-12-03 02:40 CST；F5-R2 采用 root/session-owner 独占 epoch 写者方案复审通过（见 `### F5-R2 — 已解决`）。
- 输入: `/root/agentic-serving-plan.md`；本 change 的 `proposal.md` / `design.md` / `tasks.md` / `specs/**` / `reviews/grill-design.md`；A change 的 `design.md` / `proposal.md` / `tasks.md` / `specs/**`；Asterwynd `agent/{loop,openai_llm,llm,config,session}.py`、`agent/context/{builder,sources}.py`、`agent/subagent/{manager,context}.py`、`benchmarks/agent_runner.py`；NanoServe `block_manager.py` / `scheduler.py` / `engine.py` / `sequence.py` / `async_engine.py` / `server.py` / `metrics.py` / `config.py` / `testing.py` / `tests/**`。
- 方法: 逐条复核设计中的可行性主张到 `文件:行号`；对 pin lease/epoch/调度路径做状态机推演；跑 `npx --yes @fission-ai/openspec@1.4.1 validate --all --strict`（29/29 通过，仅证明结构合法，不证明语义正确）。
- 路径记号: `[B]`=本 change 目录；`[A]`=`/root/code/worktrees/agentic-serving-bench/openspec/changes/agentic-serving-bench`；`[AW]`=`/root/code/asterwynd`；`[NS]`=`/root/code/nanoserve-repo`。

**已核对无问题的面（不作为 finding）**

- 无 body/`extra_body` 路径：`[NS] nanoserve/server.py:52,75` 的 `extra="ignore"` 与 `[AW] agent/openai_llm.py:43-49,175-180` 的 payload 构造支持「header-only」；B 的 proposal/design/spec 在这一点上一致。
- 无 metadata 的默认路径：`[NS] block_manager.py:62-64,95-127,158-169,187-202` 与 `tests/test_block_manager.py:22-32,35-57,80-93` 表明现有 `num_free_blocks`/LRU/refcount 语义可以被 pin 的额外 refcount 加法式兼容；设计不允许改写这些分支是正确的。
- per-request 传递的底座可行：`[AW] agent/subagent/manager.py:894,972-974` 用 `copy_context()` + `create_task(context=...)`，`[AW] agent/subagent/context.py:1-30` 的 contextvar 模式可继承；B 用 contextvar 而非 LLM 对象字段的方向正确（但见 F1/F6/F8 的语义冲突）。
- RIR 为 `full` 且含 findings/design impact；`deferred`（显式 unpin、token-range retention、compaction 预热、C/D、offload/量化、output-token 复用）列出基本诚实（例外见 F3/F4/F13）。

## Findings

本批共 20 条：**blocker 3 / major 3 / medium 9 / minor 3 / nit 2**，medium+ 共 15 条。

> 以下 F1-F20 是 `c783fb23` 轮次的原始记录；`34082bee` 修订后的逐项修复验证、残留项与新增 F21 见 `## Verification`。

### F1 — [blocker] A 已产出权威 metadata 契约，B 的设计、spec、配置与 producer 却另起一套，stacked 集成会直接冲突

- 证据:
  - A 已占用契约所有权：`[A] design.md:135-179`（D5.1 header/D5.2 `RequestMetadata`/D5.3 prefix_group）、`[A] specs/agentic-serving/spec.md:8-16,43-49,74-78`、`[A] tasks.md:43-47`（`agent/request_trace.py` 的 `RequestMetadata`、`_call_llm` metadata、`openai_llm.py` 逐请求 headers、`agent/config.py` 的 `serving` 配置）。
  - B 声称 A「目前只有 `reviews/grill-design.md`，metadata 接口尚未落代码」(`[B] design.md:46-48`)，但事实是 A worktree HEAD=`1505a0e4`，已有完整 proposal/design/tasks/specs；B 的 planning 读的是过期事实。
  - B 另起配置键：`[B] design.md:281`、`[B] specs/configuration/spec.md:5-9`、`[B] proposal.md:88-92`、`[B] tasks.md:104-105` 使用 `serving.metadata_headers`；A 用 `serving.emit_metadata_headers`（`[A] design.md:190-198`、`[A] specs/agentic-serving/spec.md:60-71`、`[A] tasks.md:47`），且 A 明确「未知 `serving.*` 键报 `ConfigError`」(`[A] design.md:198`)。
  - B 另起 producer：新增 `agent/serving_metadata.py`（`[B] proposal.md:134-141`、`[B] tasks.md:102-105`）；A 的 `RequestMetadata`/header 合并已在 `agent/request_trace.py` + `agent/openai_llm.py` (`[A] tasks.md:43-46`)。
  - 测试文件同名冲突：A `tests/agent/test_serving_metadata.py`（`[A] tasks.md:68`）与 B `tests/agent/test_serving_metadata.py`（`[B] tasks.md:81`）。
  - B 的 `## Impact Analysis` 完全没有覆盖「必须修改 A 的 producer/config/spec」这一跨 change 影响（`[B] proposal.md:131-177`），而 `[B] tasks.md:24-26` 只把对齐推迟到实现期。
- 失败场景: A 先合入后，用户按 B 的 README 写 `serving: {metadata_headers: true}`；A 的严格 YAML 解析器因未知键抛 `ConfigError`，进程启动失败。若 B 先合入，A 再合入时 `AsterwyndConfig` 出现两个 `serving` 定义或两套 producer，`_call_llm`/`openai_llm.py` 各自构造一份 metadata，trace 与 header 可能来自不同实现。stacked rebase 时 `tests/agent/test_serving_metadata.py` 两边都新建，必然冲突。B 的 `proposal.md:107-108` 声称「不新增第二套前缀 hash 口径」，与其 `design.md:256-267` 自己实现 fingerprint 直接矛盾。
- 必须修复: 以 A 的 D5.1-D5.3 + `serving.emit_metadata_headers` + `agent/request_trace.py:RequestMetadata` 为冻结契约。B 删除自己的 header/producer/config 设计，只保留「epoch 递增状态」与引擎侧解析；所有 B artifact（proposal/design/tasks/specs/Impact）改为消费 A 的 producer 与配置键；把对 A 文件的修改列入 Impact 与 stacked PR 范围；删除同名测试文件计划，改为扩展 A 的测试。若 B 认为必须由 B 拥有 producer，需先改 A 的 spec/design 并由用户确认，不能双轨。

### F2 — [blocker] canonical header 值与 fingerprint 语义与 A 契约不一致（格式、tools、system blocks、null、显式 0、非法值）

- 证据:
  - 格式：A 定义 `x-asterwynd-prefix-group` 为 `sha256:<64 hex>`（`[A] design.md:142`、`[A] specs/agentic-serving/spec.md:12,76`）；B 的 spec 写「十六进制 SHA-256」/「输出十六进制字符串」（`[B] specs/context-engineering/spec.md:13,43-48`），proposal 写「固定长度十六进制」(`[B] proposal.md:90-92`)，engine 表只校验 1..128（`[B] design.md:83`）。
  - tools：A 只纳入 CachePlan 的稳定 tools（selector 开启时前 `stable_tool_count` 个，`[A] design.md:173-178`、`[A] specs/agentic-serving/spec.md:76`、`[A] tasks.md:27`）；B 纳入「本次请求实际传给 provider 的全部 tools」（`[B] design.md:259-260`、`[B] specs/context-engineering/spec.md:44-45`）。
  - system blocks：A 以 `CachePlan.stable_system_block_count` 为准（`[A] design.md:176`）；B 只取 `_messages_with_run_context` 注入 message 中 `cache=True` 的块（`[B] design.md:261-262`），忽略调用方预置 system message 中的 cacheable 块。
  - null：A 在「无 cacheable block 且无 tools」时 `prefix_group=null` 且不发 header（`[A] design.md:179`、`[A] specs/agentic-serving/spec.md:102-103`）；B 用固定空标记，总是产出 hash（`[B] design.md:259-260`）。
  - 显式 0：A 要求 `prefix_epoch` 与 `priority` 的 0 值显式发送（`[A] specs/agentic-serving/spec.md:45,67-71`、`[A] design.md:161-164`）；B 只在有 session id 时发 epoch（`[B] design.md:287`）。
  - 非法值：A 的 `from_headers()` 语义是「缺失→默认，非法→按缺省值并记录诊断，不得 500」（`[A] design.md:167`）；B 对非整数 epoch/priority 直接 400（`[B] design.md:84-85`、`[B] specs/context-engineering/spec.md` 未定义 engine 行为）。
  - 可复现的 A 侧实现缺口：`[AW] agent/loop.py:1417-1425` 在 selector 开启时返回 `CachePlan(stable_system_block_count=0)`，A 的 D5.3 若直接使用该边界会漏掉全部 system blocks；B 不能在不修 A 的情况下声称「与 A 口径一致」。
- 失败场景: 开启 `tools.selection.enabled` 后，selected tail 随最近 user message/tool hints 变化（`[AW] agent/loop.py:1212-1233`）。B 把全部 tools 纳入 hash，prefix_group 每轮变化 → 新 group/新 lease 每轮产生；per-session cap 被旧 group 占满，新 group 的 `pin_cap_skips` 持续增加，pin 命中率趋近 0。A 的 trace `stable_prefix_hash`/`prefix_group` 与 B header 值不同，A 的 replay/trace 关联失效。A 客户端发送 `sha256:...` 时，B 的 spec/tests 却按裸 hex 断言，测试出现假绿/假红。
- 必须修复: 统一为 A 的 `sha256:<64 hex>` 与「稳定 tools + CachePlan 稳定边界」算法；先修 `[AW] agent/loop.py:1417-1425`（selector 开启时仍应给出正确 system block 数），再由 B 复用同一 helper；决定 null 语义与显式 0 语义并写进 B spec；与 A owner 明确非法值是 400 还是 default+diagnostic，若保留 400 必须在 B spec/README 明示为对 A D5.2 的显式偏离并获确认；补 selector-on 的 fingerprint 稳定性测试。

### F3 — [blocker] 优先级 pin 回收在 scheduler/admission 路径不可达；must-ship 第 3 项实际未交付

- 证据:
  - 设计把 priority 回收放在 `ensure_capacity`：「`ensure_capacity` 在 `needed > num_free_blocks` 时先触发过期/优先级回收」(`[B] design.md:211-212`)，排序表也要求容量压力下回收活跃 lease（`[B] design.md:188-203`）。
  - 现有调度器在调用 `ensure_capacity` 之前先做容量预检：admission `cap < 1 → break`（`[NS] nanoserve/scheduler.py:170-173`），`_token_capacity = (len(block_table)+num_free_blocks)*block_size - num_computed`（`[NS] nanoserve/scheduler.py:200-205`）；`ensure_capacity` 只在 `_allocate` 中调用（`[NS] nanoserve/scheduler.py:207-214`），而此时 `n <= cap` 已经保证 `needed <= num_free_blocks`，所以 `needed > num_free_blocks` 分支永远不会从 scheduler 进入（全仓 `ensure_capacity` 调用点仅此一处生产路径，`tests/` 除外：`[NS] scheduler.py:210`）。
  - 容量不足时真正被调用的是 `_make_room`，它只 preempt running sequence（`[NS] nanoserve/scheduler.py:216-245`），完全不碰 pin lease。
  - B 的测试任务也只覆盖 BlockManager 直接调用和 scheduler backpressure（`[B] tasks.md:46,52-53`），没有 engine 级「低优先级 lease 在真实 admission 压力下被回收」的用例。
- 失败场景: 全局 cap 允许 25% blocks 被 pin；running sequences 占满其余 75% 时 `num_free_blocks==0`。新请求或 decode 需要 block 时，scheduler 先 preempt running sequence（重算、TTFT 抖动），而不是回收 priority=0 的 lease；`nanoserve_pin_evictions_total{reason="priority"}` 永远不会增长，`[B] design.md:334-345` 的 must-ship 第 3 项与 issue #342 的「按优先级驱逐」验收无法由真实引擎路径证明。BlockManager 单测可以直接构造 `needed > free` 让回收代码变绿，但引擎从不触发它，形成「测试绿、功能不存在」。
- 必须修复: 在 scheduler 的容量决策前增加显式回收入口（例如 `BlockManager.reclaim_for_capacity(needed_unique_blocks)`，first expired then priority），由 `_make_room`/pass 3 admission 在 `cap < 1` 时调用并重算 `_token_capacity`；或者把「可回收 pin」纳入容量核算但保证回收副作用先于分配。补 `LLMEngine` 级测试：两 lease（priority 0/10）+ running 压力，断言低优先级 lease 被回收、高优先级保留、`pin_evictions{priority}` 增长、workload 完成且无 `RuntimeError`。若今晚不做，必须按 grill Q3 的退路把优先级回收显式标 deferred，并从 must-ship/issue 验收中移除。

### F4 — [major] pin-on-hit 与用户已确认的 grill D2 相反，且无法保护「第一次工具暂停」——proposal 的第一个核心问题仍然存在

- 证据:
  - grill D2（用户已确认）：「引擎在请求成功 prefill 出可注册 block 后按 `(session_id, epoch, prefix_hash)` 建立 pin」(`[B] reviews/grill-design.md:14`)，Q7 也把 session pin lease 列为 must-ship（`:56`）。
  - B design 改为只在 match 命中时 pin（`[B] design.md:113-128`），并明确「第一个请求不受保护」（`:126-127`）；`design.md:400-408` 却声称 D1-D7 均已采纳，没有记录对 D2 的偏离或重新确认。
  - 现有生命周期：请求结束 `_finalize → free_sequence`，refcount 归零且有 hash 的块进入 `cached_lru`（`[NS] nanoserve/engine.py:342-347`、`[NS] nanoserve/block_manager.py:187-202`）。turn 1 的块默认是 unpinned cached block。
  - proposal 明确要解决的问题正是「工具调用暂停期间热前缀被驱逐」（`[B] proposal.md:23-24`）。
- 失败场景: session S turn 1（约 100 token，6 个 full block）完成 → 6 块进入 `cached_lru`，无 lease。用户在工具调用/审批中等待数分钟；其他请求在容量压力下按 LRU 驱逐这 6 块。turn 2 的 `match_prefix` 命中 0 → 按 pin-on-hit 不建立 lease，重新 prefill。整个会话可能一直循环「turn N 被驱逐 → turn N+1 命中 0 → 不 pin」，pin 机制永远无法在这条主工作负载上生效。只有 turn 2 碰巧在驱逐前命中，才在 turn 2 之后有保护。设计用「第一个请求本来也没有可复用 KV，收益为 0」(`[B] design.md:126-127`) 论证，但混淆了「turn 1 自身收益」与「turn 1 的 KV 对 turn 2 的未来价值」。
- 必须修复: 二选一：(a) 保留引擎自有 pin，但在携带 session/group 的请求首次完成/首次 prefill 后，对 prompt 的**有界头部**（例如前 `per_session_cap` 个按前缀顺序的 full blocks）建立 pin，避免长尾污染，同时覆盖第一次 idle gap；或 (b) 明确向用户重新确认偏离 D2，并把 proposal 的 Why #1、issue #342 的「pin 防驱逐」验收收窄为「已证明复用的前缀」，增加「turn 1→压力→turn 2」测试记录该限制。不能维持当前「采纳 D2」的表述而行为相反。

### F5 — [major] epoch 只在进程内保存；resume/客户端重启后 epoch 回退到 0，引擎按 stale-lower-epoch 永久拒绝建立 pin

- 证据:
  - 客户端状态是内存 `group → epoch`（`[B] design.md:269-277`），spec 只说「非负单调」(`[B] specs/context-engineering/spec.md:72-75`)，未要求持久化。
  - Asterwynd 的 resume 明确复用旧 session id：`[AW] agent/main.py:423,476`（`session_id = resume_snapshot.session_id`）、`[AW] agent/session.py:141-187`（SessionStore 持久化 messages/snapshot）、`[AW] agent/loop.py:599-613`（`run(resume_snapshot=...)`）。引擎是独立进程，resume 时通常不重启。
  - 引擎侧 `max_epoch[(session, group)]` 单调且对更低 epoch「不建立新 pin、不刷新 lease、不降 epoch」(`[B] design.md:217-223`)。
- 失败场景: session S 在 epoch 3 时发生 compaction，引擎 `max_epoch=3`，旧 lease 被释放。用户退出 CLI；之后 `--resume S` 启动新进程，`ServingMetadataState` 从空开始，对 group G 发送 epoch 0。引擎认为 0<3，永久走 stale 分支：不 pin、不刷新；后续 compaction 只把 0 升到 1、2、3，仍不大于 3，直到引擎重启或 TTL 后旧 lease 消失，但当前请求仍不 pin（max_epoch 不降）。该 session 的 pin 功能被静默关闭。
- 必须修复: 把 `(session_id, prefix_group) → epoch` 持久化到 `SessionSnapshot`/session store（resume 恢复），或 resume 时更换 serving session id（并明确放弃跨进程 pin 连续性），或引擎在「长时间无活跃 lease + 新高 epoch 未来」时提供受控的重置语义（风险高，不推荐）。补 resume 测试：compaction→保存→新进程加载→下一请求 epoch 仍为 3、引擎正常 pin；把「跨进程单调性」写进 spec。

### F6 — [major] subagent 的 trace `session_id` 仍是 `subagent_id`，与 B 要求的「父 serving session」冲突，replay 无法复现 pin 分组

- 证据:
  - A 的 trace 身份来自 `TraceRecorder.set_run_identity(session_id=session_id)`（`[AW] agent/loop.py:609-613`）；subagent loop 由 `SubagentManager` 以 `session_id=session.subagent_id` 调起（`[AW] agent/subagent/manager.py:1211-1215`）。
  - B 要求子 agent 请求的 header 继承父 serving session，且「SHALL NOT 默认改写为 subagent_id」（`[B] proposal.md:96-98`、`[B] specs/multi-agent-collaboration/spec.md:5-13,19-21`）。
  - B 又要求「trace/metadata 复用同一 session/prefix-group 定义」（`[B] proposal.md:107-108`）；A 的 trace→shape export 会原样复制 `session_id` 到 replay workload（`[A] specs/benchmark/spec.md:143`、`[A] design.md:235`）。
- 失败场景: 并行 subagent 的 trace 记录 `session_id=subagent_id`，但实际 HTTP header 是父 session S；A 的 trace→workload 导出后，replay driver 按 subagent_id 发 header。B 引擎为每个 subagent 建独立 lease（正是 grill Q5 要避免的 4 份 pin 表），replay 的 pin 共享/命中率与线上不一致；同时违反「no trace subagent_id」的验收口径。
- 必须修复: 在 A 的 trace schema 增加 `serving_session_id`（或对 subagent 调用把 trace `session_id` 定义为 serving 父 session，另存 `run_session_id=subagent_id`），并在 trace→shape export 中输出该字段；B 的 req 10 改为引用该字段；同步修改 A 的 design/spec/observability delta 与 B 的 spec；补 subagent 并发 + trace/replay 身份一致性测试。这需要与 A owner 协调，不能只在 B 侧改 B 的 spec。

### F7 — [medium] 在没有父 AgentLoop serving context 的 workflow/benchmark 入口，子 run 会把自己的 `subagent_id` 当作 serving session

- 证据: `[B] design.md:236-241` 只规定「根 run 安装；子 agent 由父 Context 复制继承」，没有定义「上下文中没有 state 时」的行为；`[AW] benchmarks/agent_runner.py:519-522` 直接创建 `WorkflowScheduler` 并 `run(spec)`，不经过根 AgentLoop 的 run 上下文；每个节点仍以 `session_id=session.subagent_id` 调起 `loop.run`（`[AW] agent/subagent/manager.py:1211-1215`）。B design 的安装条件是「仅当前上下文尚未设置时安装」(`:236-241`)，于是这些 run 会安装 `subagent_id` 作为 serving session。
- 失败场景: benchmark 或 workflow 以 serving 配置开启运行，但没有父 serving state；每个 subagent 请求带不同的 `x-asterwynd-session-id=<subagent_id>`，而 spec 要求继承父 session；pin 被拆成每个 subagent 一份，per-session cap 独立，跨 subagent 的前缀保护失效。若父 run 本身 `session_id=None`（脚本运行），配置 spec 的「无 session 不伪造」也会在该路径被绕过。
- 必须修复: 定义显式的 serving session 来源（workflow/benchmark 入口传入父 session id），或在无继承 state 时**不安装、不发 session/epoch header**（只发可选的 workflow/node），并补 workflow-root/benchmark 入口测试；spec 增加「无父 session 的子 run」场景。

### F8 — [medium] BlockManager↔Scheduler 的 pin/epoch API 与顺序未定义，且设计内部对「epoch 在 match 前还是后」自相矛盾

- 证据: `[B] design.md:115-117` 说「match_prefix 返回命中块之后：处理 epoch，再 touch lease」；`[B] design.md:217-223` 的 Decision 5 说「请求 epoch 大于 max_epoch：先释放旧 lease，更新 max_epoch，再按新请求正常 match/pin；释放发生在 match 之前」。tasks 只出现 `begin_request` 名称（`[B] tasks.md:66-68`），design 没有给出签名、调用点、参数（匹配块列表从哪来）、TTL tick 调用点。测试任务 `[B] tasks.md:39-51` 需要直接驱动 BlockManager 的 pin-on-hit，但没有公开 API 可调。
- 失败场景: 实现者把 pin 注册放在 Scheduler `match_prefix` 之后（因为只有那里有 blocks 返回），但 epoch 释放放在 `begin_request`（match 之前）；0 命中的高 epoch 请求如果只走 pin-on-hit 分支，可能不处理 epoch，旧 lease 不释放；或者两处都做导致重复释放/refcount underflow。不同实现者会产出不同测试语义，BlockManager 单测与 engine 行为分叉。
- 必须修复: 在 design 中定义明确接口与顺序，例如 `BlockManager.on_admission(seq, matched_blocks) -> AdmissionResult`（内部先处理 epoch，再 touch/refresh，再 pin matched blocks，独立于 matched 数量）、`BlockManager.reclaim_for_capacity(needed)`、`BlockManager.tick(now)`；Scheduler 只在 `not seq.admitted` 分支调用一次；补 scheduler/engine 级测试覆盖 0 命中高 epoch、低 epoch、TTL tick、abort。

### F9 — [medium] pin 释放的「否则保持 active」措辞与现有 free 路径不一致，照字面实现会泄漏物理块

- 证据: `[B] design.md:150-151`：「pin 释放：ref_count -= 1；减到 0 且 hash 仍指向该块 → 进入 cached_lru；否则保持 active。」现有 `free_sequence` 在 refcount 归零且 hash 不再指向该块时执行 `block_hash=None; free_plain.append(bid)`（`[NS] nanoserve/block_manager.py:194-201`）。
- 失败场景: 若 pin 释放时 refcount 减到 0、但 hash 已被 `_drop_hash`/不再指向该 bid（重复内容/实现边界），按设计字面「保持 active」会把块留在 `free_plain`/`cached_lru` 之外；`num_free_blocks` 不增加，`_pop_free_block` 永远看不到它，容量泄漏直到进程结束。即使当前不变量让该分支罕见，设计文本不能教实现者写一个与现有 free 路径不同的释放逻辑。
- 必须修复: 明确写成与 `free_sequence` 相同的三段：ref>0 → active；ref==0 且 hash 有效 → `cached_lru`；ref==0 且 hash 无效 → `block_hash=None` + `free_plain`。补一个直接构造「pin 释放时无 hash」的 BlockManager 单测（可用内部注入或变异证明分支可达）。

### F10 — [medium] 指标口径歧义：pin_hit 与现有两个 prefix_hit 计数器不同源，子集关系在 preemption/重 admission 下不成立；pin_evictions 单位未定义

- 证据: 设计声称「现有 `prefix_hit_tokens` 继续统计所有 match 命中；`pin_hit_tokens` 是其中子集」(`[B] design.md:302-303`)，指标表定义 `pin_evictions_total{reason}` 为「按 ttl/priority/epoch 释放的块数」(`:298`)。现实中 `BlockManager.prefix_hits` 在每次 match_prefix 时累加（`[NS] nanoserve/block_manager.py:126`，`stats` 暴露为 `prefix_hit_tokens` `:214`），而 `Metrics.prefix_cache_hits_total` 在 `on_finish` 时用 `seq.num_cached_tokens` 累加（`[NS] nanoserve/metrics.py:184-194`）。序列被 preempt 后 `reset_for_recompute` 清 `num_cached_tokens` 并重新 match（`[NS] nanoserve/sequence.py:145-154`、`[NS] scheduler.py:156-161`）。
- 失败场景: 一个请求 match 10 块 → 被 preempt → 重 admit 再 match 10 块 → 最终 finish 时 metrics 只加 10，但 match-time 计数器加 20；若 pin_hit 也在 match 时累加，则 `pin_hit_tokens` 可能大于 `Metrics.prefix_cache_hit_tokens`，不满足「子集」；报告同时贴两个数会被解读为矛盾。`pin_evictions` 若按 pin ref 递减计数，一个被两个 lease 共享的块会被计两次「驱逐」但实际没有物理块被驱逐；若按真正进入 LRU/free_plain 的块计数，则与 `pinned_blocks` gauge 的下降不同步。
- 必须修复: 在 design 中固定父计数器：pin_hit 与 BlockManager.prefix_hit_tokens 同在 match 时计数，并明确 Metrics 的 finish-time 计数器是另一个口径、不在报告里混用；或按 seq 去重（每个 seq 只在其最终 admission 上累计）。`pin_evictions` 明确计数单位（pin ref 释放数 / lease 回收数 / 物理块变为可驱逐数）并与 gauge 变化定义一致。补 preemption + re-admission 的指标测试，断言选定关系恒成立。

### F11 — [medium] 「全局 cap 限制总占用」不限制 lease 表：伪造 session 可让大量 lease 共享同一物理块，R10/R11 的缓解论证不成立

- 证据: 全局 cap 「按唯一物理块计数」(`[B] design.md:164-169,207-208`)；lease 表 `leases_by_key`、`max_epoch[(session,group)]` 无 TTL/数量上限（`[B] design.md:138-141`）；R10/R11 声称「全局 cap 限制总占用」「TTL + 全局 cap 限制规模」(`[B] design.md:391-394`)。
- 失败场景: 攻击者/异常客户端用 N 个不同 `x-asterwynd-session-id`（或同一 session 下 N 个不同 prefix_group）请求同一段 cached 前缀；每个请求都 match 同一批块并建立 lease（pin ref +1），但唯一 pinned block 数仍为 1，全局 25% cap 永远不触发。`pin_leases` 与 `max_epoch` 条目随请求数线性增长；每个 lease 在 300s TTL 内可被刷新，持续流量下内存无界。R11 的「deferred hardening」实际上需要一个硬性 lease/ref 数量 cap，否则不能声称容量有界。
- 必须修复: 增加全局 lease 数 cap 或 pin ref 总 cap（或按 session 数 cap），超过时拒绝新 lease/淘汰最旧 lease；给 `max_epoch` 加 TTL/上限；在 R10/R11 改为如实描述「块容量有界、lease 元数据无界（deferred）」或实现 cap。补一个「同一块 + 大量 session」的压力单测，断言 lease 数有界。

### F12 — [medium] 有 session 但无 prefix_group 的请求语义未定义（A 的 null prefix_group 会真实出现）

- 证据: B 的 lease key 要求 `(session_id, prefix_group, epoch)`（`[B] design.md:109-111`），只规定「无 session_id 的请求完全不进入 pin 逻辑」(`:111`)；header 全可选，engine 表只管 prefix-group 超长 400（`:82-83`）。A 的契约明确 `prefix_group` 可为 null 且 header 省略（`[A] design.md:179`、`[A] specs/agentic-serving/spec.md:102-103`）。B 的客户端发送规则又写「只在有 session id 时发送 session-id / prefix-group / prefix-epoch」(`[B] design.md:287`)，若 group 为 null 则 session 有、group 无。
- 失败场景: 第三方 OpenAI-compatible 客户端或 A 的 null-prefix 路径发送 `x-asterwynd-session-id: S` + `x-asterwynd-prefix-epoch: 0` 但没有 group。实现者若用 `(session, None)` 当 key，会形成一个共享的「无 group」lease，把不同稳定前缀的块混在一个 epoch 命名空间里；若直接拒绝，可能 500/KeyError 或静默不 pin，而 spec 没有规定，server 测试也没有覆盖。
- 必须修复: 明确「pin 需要 session_id 与 prefix_group 同时存在；缺任一 → 不建立/不刷新 lease，仅享受普通 prefix match，并计入 `pin_cap_skips` 或独立 skip 计数」；`prefix_epoch` 无 group 时忽略；补 metadata 解析/引擎测试覆盖「有 session 无 group」「有 group 无 session」「只有 epoch」。

### F13 — [medium] grill Q4/D5 的「fingerprint 变化也递增 epoch」被静默改成「新 group、不递增」；group churn 下旧 lease 占用 per-session cap

- 证据: grill D5/Q4（用户已确认）要求 epoch 由 compaction **或稳定前缀 fingerprint 变化**驱动（`[B] reviews/grill-design.md:17,41,63`）；B design 改为「fingerprint 变化意味着新 group（新键，从 0 开始），不需要也不应该递增旧 group；旧 group 由引擎 TTL 回收」(`[B] design.md:271-277`)，spec 也写成 fingerprint 变化 SHALL NOT 递增（`[B] specs/context-engineering/spec.md:72-75`）。设计没有像 Q5 那样记录该偏离或重新确认。
- 失败场景: `MemoryIndex` 是 P2 cacheable 且非 static，`SaveMemory` 会在会话内改写 summary（`[AW] agent/context/sources.py:284-290`），fingerprint 变化 → 新 group；tool selector 开启时 B 的全量 tools 也随 selected tail 变化（`[AW] agent/loop.py:1212-1233`）。每次变化产生新 group/新 lease；旧 group lease 只能等 TTL，且与当前 group 共享 per-session cap（`[B] design.md:164-169`）。会话内若干次 SaveMemory/工具切换后，旧 lease 可占满单会话 cap，当前 group 的命中被 `pin_cap_skips`，pin 保护反而下降；`max_epoch`/client group map 也持续增长。设计没有 cap-pressure 下淘汰同 session 旧 lease 的路径（cap 只跳过，不回收）。
- 必须修复: 要么按用户已确认的 Q4 在 fingerprint 变化时递增当前 session 的 epoch 并释放旧 group lease（注明并发兄弟可能被保守失效），要么显式记录偏离、重新确认，并增加「per-session cap 压力下回收同 session 最旧 lease」或 per-group cap；补 SaveMemory/selector 切换的 churn 测试，断言当前 group 仍能 pin 且 lease 数有界。

### F14 — [medium] benchmark 没有规定能制造驱逐的容量压力；按默认 tiny engine 会得到两臂都命中、pin 效果不可测

- 证据: 设计基准是「tiny 模型、共享 192-token 前缀、8 sessions × 2–3 turns」(`[B] design.md:369`)；`make_tiny_engine` 默认 `num_blocks=256`、`block_size=16`（`[NS] nanoserve/testing.py:48-50`）。192 token = 12 blocks；8 sessions 全量约 96 blocks，小于 256，turn 1 与 turn 2 之间不会发生 LRU 驱逐。tasks 5.1 要求对比 `prefix cache only` vs `prefix cache + pins` 并报告 `pin_evictions`（`[B] tasks.md:121-123`）。
- 失败场景: 两臂 turn 2 都命中 192 token；pin 臂的 `pin_hit_tokens` 可能非零，但 `pin_evictions` 为 0，二者 TTFT/hit 基本一致，无法证明 pin 相对 unpinned LRU 的价值，也无法展示优先级回收（后者还受 F3 阻塞）。报告若只写「cache on/off 有差异」，实际证明的是 prefix cache（已有能力），不是 pin。CPU tiny 的 TTFT 噪声（R8）会进一步掩盖差异。
- 必须修复: 明确 workload 容量参数：例如用 `num_blocks` 小于总工作集、增加 filler/pressure 请求、或在 turn 1 与 turn 2 之间插入足以驱逐 unpinned 前缀的并发流量；分别定义 `cache off`、`cache on + pins off`、`cache on + pins on` 三臂；预先写出期望的 hit tokens/`pin_evictions` 判据。若时间不足，报告只写 cache on/off 的 hit tokens 并标注 n、CPU-only、pin 效果未测，不把 pin 收益写进结论。

### F15 — [medium] `enable_session_pins` 的默认值与测试工厂未定义；`make_tiny_engine`/Impact Analysis 未覆盖 pin 配置

- 证据: design 只说「若 session_id 存在且 pin 开启」(`[B] design.md:117`) 和新增 `enable_session_pins`（`[B] tasks.md:71-72`），没有给默认值，也没有说明与 `enable_prefix_caching` 的依赖关系；`make_tiny_engine` 构造 `CacheConfig(block_size, num_blocks, enable_prefix_caching)`（`[NS] nanoserve/testing.py:69,83-87`），没有 pin 参数；Impact Analysis 的 NanoServe 影响面未列 `nanoserve/testing.py`（`[B] proposal.md:144-153`）。tasks 1.3 又要求用 `make_tiny_engine` 做两轮 session 并断言 pin 统计增加（`[B] tasks.md:36-38`）。
- 失败场景: 若 `enable_session_pins` 默认 false，tasks 1.3 在 `make_tiny_engine`（无法开启 pin）上发送 metadata，`num_cached_tokens>0` 仍成立但 pin 统计恒为 0，测试与设计互相矛盾；若默认 true，则在 `enable_prefix_caching=False` 时必须有明确 no-op 规则，且任何发送 session header 的第三方请求都会开始 pin（默认行为变化）。测试无法构造非默认 TTL/cap 的 engine。
- 必须修复: 在 design/config spec 中写明默认值（建议 `enable_session_pins=True` 但仅在 `enable_prefix_caching=True` 且请求带 session+group 时生效，或明确默认 false 并在 README 要求显式开启）与校验；扩展 `make_tiny_engine` 接受 pin/TTL/cap 参数并列入 Impact；补「默认值」「prefix caching off」「cap 打满」三条测试。

### F16 — [minor] proposal 的「priority SHALL 允许配置或调用方覆盖」没有对应设计/任务/配置

- 证据: `[B] proposal.md:101-102`；design 只写「priority 缺省 0」(`[B] design.md:287`)，tasks 2.5 的 CacheConfig 新字段不含 priority，specs 也没有 priority 配置要求。当前 Asterwynd 端无法配置/覆盖非 0 priority，端到端只能测默认 0。
- 失败场景: 用户按 proposal 期望在 `asterwynd.yaml` 设置优先级以保护主路径，配置无此键；或实现者自行加键但无 spec/测试。引擎优先级回收只能靠手工 header 测试，客户端集成缺口。
- 必须修复: 选择其一：在 configuration spec/design/tasks 增加明确的 priority 配置或调用方 override 字段并测试；或把 proposal 的 SHALL 降级为「本 change 固定发送 0，priority 覆盖由调用方/后续 change 提供」。

### F17 — [minor] OpenAILLM 的 vision 400 重试第二次 POST 可能丢失 per-request serving headers

- 证据: `[B] design.md:284-285` 与 `[B] tasks.md:109-110` 描述 per-request headers 合并进非流式/流式 POST；`[AW] agent/openai_llm.py:58-73` 在非流式 400 视觉降级时发起第二次 `client.post`，`stream_chat` 也会重试 `_stream_chat_impl`（`:151-164`）。如果只在第一次 POST 加 headers，重试请求的 session/epoch 身份不同（A 的 trace `attempts` 也会增加）。
- 失败场景: vision 模型第一次请求 400 后重试成功；重试 POST 不带 `x-asterwynd-*`，B 引擎看到无 metadata 的请求，不 pin；同一逻辑请求在 trace 里是两个 attempt但只有一次 pin 机会。
- 必须修复: 把 per-request headers 作为本次 `chat`/`stream_chat` 调用的局部值传给所有 attempt（包括 vision 降级重试和 stream 重试）；补 MockTransport 400→重试测试，断言两次请求 headers 一致。

### F18 — [minor] proposal 的 NanoServe 基线 SHA 已过期

- 证据: `[B] proposal.md:5` 写 `/root/code/nanoserve-repo @ 12073c8`；实际 HEAD 为 `9972d33`（`12073c8` 之后的「移除 CI workflow」提交）。
- 失败场景: 实现者按旧基线建分支/对比，diff 与 PR 描述不一致；影响 Evidence 可追溯性，不影响设计语义。
- 必须修复: 更新基线 SHA，或在实现分支创建时明确记录实际 base。

### F19 — [nit] spec 的「任一输入字节变化 SHALL 使 fingerprint 变化」与规范化（键排序）措辞冲突

- 证据: `[B] specs/context-engineering/spec.md:45-47` 要求 tools 递归键排序后再 hash，又说「任一输入字节变化 SHALL 使 fingerprint 变化」；dict 键顺序变化会改变原始字节但不应改变规范化 hash。
- 失败场景: 测试作者按字面构造「仅键顺序变化」用例，期望 hash 变化，与规范化目标矛盾。
- 必须修复: 改为「规范化输入的任何语义变化 SHALL 使 fingerprint 变化；仅键顺序/空白差异 SHALL NOT」。

### F20 — [nit] header 值校验应明确 printable ASCII 与 trim，B 只写「opaque ASCII」

- 证据: A 契约要求「可打印 ASCII、去除首尾空白、空值省略」(`[A] design.md:139`、`[A] specs/agentic-serving/spec.md:18`)；B engine 表写「opaque ASCII，1..128」(`[B] design.md:82`)，未定义控制字符、首尾空白、CR/LF 的处理。
- 失败场景: 客户端发送带首尾空白的 session id，B 将其作为 lease key 的一部分，而 A 客户端会 trim；同一逻辑 session 分裂成两个 lease；控制字符进入日志/指标。
- 必须修复: 在 B 的 metadata 解析 spec/design 中明确 trim + printable ASCII 校验，非法值按 F2 统一后的策略处理；补边界测试。

## Verification

复审历史：`34082bee` 轮次的逐项状态见下表与「34082bee 轮次残留」；`b59fb74f` 修复 4 项残留，`e637f681` 收口 F5-R2。最终状态见 `### 最终修复验证（b59fb74f → e637f681）`。

### finding → status 表

| Finding | 原严重度 | 当前状态 | 修复证据 / 残留说明 |
|---|---|---|---|
| F1 A 契约/唯一 producer | blocker | **已解决** | `[B] design.md:78-97,305-316` 明确消费 A 的 `RequestMetadata`/`to_headers`/`serving.emit_metadata_headers`/`sha256:<64 hex>`/CachePlan helper；`[B] proposal.md:42-47,90-101,138-153` 同步；`[B] specs/agentic-serving/spec.md:3-11` 禁止第二套 producer/config/hash；`[B] tasks.md:26-28,104-106` 删除重复实现并要求复用 A。旧 `serving.metadata_headers`/`agent/serving_metadata.py` 仅以「禁止」形式出现。 |
| F2 值/格式/fingerprint | blocker | **部分解决，残留 F2-R（major）** | 格式/显式 0/非法默认/trim/printable 已在 `[B] design.md:30-31,85-95`、`[B] tasks.md:32-34`、`[B] proposal.md:90-105` 对齐 A。但 selector-on 修复仍按「修改 `CachePlan.stable_system_block_count`」写（`[B] design.md:87-90`、`[B] tasks.md:107-109`），会与现有 Anthropic 行为/测试冲突，见 F2-R。 |
| F3 priority 回收不可达 | blocker | **已解决** | `[B] design.md:197-230` 定义 `reclaim_for_capacity` 并在 decode/running-prefill/admission 的 `_make_room`/break 前调用；`[B] tasks.md:49-52,69-70` 要求 engine 级测试证明 `pin_evictions{priority}` 增长、低 priority lease 被回收且高 priority 保留。 |
| F4 pin-on-hit 首次空窗 | major | **已解决** | `[B] design.md:118-149` 改为首次成功 prefill 后 `pin_prompt_head` 有界头部，并说明不 pin 尾部；`[B] proposal.md:23-26,32-36` 同步 Why；`[B] tasks.md:46-48,63-68` 要求 turn1 prefill pin→filler 压力→turn2 命中。 |
| F5 epoch resume | major | **部分解决，残留 F5-R（medium）** | `[B] design.md:232-258` 增加 `SessionSnapshot.serving_prefix_epoch`、root-only 写入、旧快照高水位；`[B] specs/agentic-serving/spec.md:70-112` 要求 resume 不回退；`[B] tasks.md:87-91` 有 save/load/resume 测试。但 epoch 只在 run finally 保存，崩溃窗口仍会使 snapshot 低于已发送给引擎的 epoch，见 F5-R。 |
| F6 trace 使用 subagent_id | major | **已解决（live 路径），replay 侧残留 F21** | `[B] design.md:99-116` 增加 `serving_session_id`、header 用父 session、trace `session_id` 保留 run 身份；`[B] specs/observability/spec.md:3-33`；`[B] tasks.md:84-98,104-114` 有 subagent/trace/export 测试。 |
| F7 无父 state 的 workflow/benchmark | medium | **已解决（live 路径），replay 侧残留 F21** | `[B] design.md:107-110` 无父 serving state 时子 run 不安装/不发 session/epoch；`[B] specs/agentic-serving/spec.md:55-61`；`[B] tasks.md:92-94`。 |
| F8 API/顺序未定义 | medium | **已解决（design）** | `[B] design.md:201-218` 定义 `on_request_start`（match 前）、`pin_prompt_head`、`reclaim_for_capacity`、`tick` 及调用点。低残留：`[B] tasks.md:66-70` 未显式列出 `on_request_start` 调用点/0-hit epoch 测试，见 F8-R（low）。 |
| F9 pin 释放三段路径 | medium | **已解决** | `[B] design.md:160-170` 明确 ref>0 / ref==0+有效 hash→LRU / ref==0+无效 hash→free_plain，并要求无 hash 可达测试；`[B] tasks.md:37-45`。 |
| F10 指标口径 | medium | **已解决** | `[B] design.md:275-292` 固定 pin_hit 为 match-time `prefix_hit_tokens` 子集、pin_evictions 单位=pin 引用、pinned_block_refs 对账；`[B] tasks.md:53-55` 含 preemption 测试。低残留：`pin_cap_skips_total` 仍混合「块/lease 尝试」单位（low）。 |
| F11 lease 表无界 | medium | **已解决** | `[B] design.md:179-190` 增加全局 lease 数 cap 1024、单会话 group cap 16、`max_epoch` 随无 lease+TTL 淘汰；`[B] tasks.md:41-42` 有「同一块+大量 session」有界测试。 |
| F12 session+group 资格 | medium | **已解决** | `[B] design.md:268-270` 明确缺 session 或合法 group 不 pin、不处理 epoch、计 `pin_skips_no_identity`；`[B] specs/agentic-serving/spec.md:41-44`；`[B] tasks.md:32-34` 覆盖三种缺项。 |
| F13 Q4/group churn | medium | **部分解决，残留 F13-R（medium）** | `[B] design.md:232-258` 改为 session 级 epoch，compaction 或 run-local group 变化递增并释放旧 lease；`[B] specs/agentic-serving/spec.md:88-99`。但 `last_group` 的存储归属在 design（run-local）与 tasks 4.1（放进共享 `ServingSessionState`）之间不一致，见 F13-R。 |
| F14 benchmark 无压力 | medium | **已解决** | `[B] design.md:353-366` 三臂（off/pins-off/pins-on）+ pressure sizing；`[B] tasks.md:126-130` 预写 pins-on turn2 hit/evictions 判据。低残留：tasks 5.1 要求 `pin_evictions{priority}`，而客户端固定 priority=0，需确认 benchmark 用原始 header 构造两优先级 lease（low）。 |
| F15 默认值/测试工厂 | medium | **已解决** | `[B] design.md:299-303` 明确 `enable_session_pins` 默认 True 且仅 metadata+prefix cache 生效；`[B] proposal.md:164-165`、`[B] tasks.md:73-75` 将 `testing.py`/`make_tiny_engine` 列入 Impact。 |
| F16 客户端 priority 配置 | minor | **已解决（显式 deferred）** | `[B] proposal.md:109-111,136` 固定客户端发送 0，非 0 priority/自动赋值标 C deferred；design 不再声称客户端可配置。 |
| F17 vision 重试 headers | minor | **已解决** | `[B] design.md:284-288`、`[B] proposal.md:107-108`、`[B] tasks.md:95-96,114-115` 要求 vision/stream 重试 attempt 复用同一 per-request headers。 |
| F18 基线 SHA 过期 | minor | **已解决** | `[B] proposal.md:5-6` 更新 A=`1505a0e4`、NanoServe=`9972d33`；design Context 同步。 |
| F19 fingerprint 措辞 | nit | **已解决/移出 B** | 旧 `specs/context-engineering` 已删除；B 只消费 A 的 fingerprint helper（`[B] specs/agentic-serving/spec.md:3-11`），不再拥有该措辞。 |
| F20 printable/trim | nit | **已解决** | `[B] design.md:30-31,93-95`、`[B] tasks.md:32-34` 明确 trim、printable ASCII、空值省略、非法值默认+诊断。 |

### 34082bee 轮次残留（历史；b59fb74f 已修复或部分修复，最终状态见下节）

#### F2-R — [major] selector-on「修复 CachePlan.stable_system_block_count」会改变 Anthropic 行为并打破现有测试

- 证据: `[B] design.md:87-90` 要求修复 `[AW] agent/loop.py:1417-1425` 的 selector-on 分支；`[B] tasks.md:107-109` 直接写「修复 selector-on 的 `stable_system_block_count`」。该值被 Anthropic `_apply_cache_plan` 消费（`[AW] agent/anthropic_llm.py:342-352`）；现有测试明确断言 selector-on 时该值为 0（`[AW] tests/agent/test_context_cache.py:347-362`）。B 自己要求 Anthropic 不变（`[B] design.md:76`、`[B] proposal.md:114-115`）且现有测试保持绿（`[B] tasks.md:99`）。
- 失败场景: 按 tasks 修改 `_compute_cache_plan` 使 selector-on 返回非 0 → 现有 `test_compute_cache_plan_selector_on` 红；Anthropic 请求同时获得 system + tool 两个 cache_control 断点，行为从「tool-only」变为「system+tool」，违反 Non-Goal；若保留 0 → fingerprint 仍漏掉全部 system blocks，F2 原文的 blocker 未真正修复。两种实现都不可能同时满足当前 design/tasks/tests。
- 必须修复: 把「fingerprint 用的 system block 数」与 Anthropic 的 `CachePlan` 解耦。可新增独立 helper/字段（例如 `fingerprint_system_block_count`，不被 `AnthropicLLM._apply_cache_plan` 消费），或在 A 的 fingerprint helper 内直接统计 cacheable system blocks；保持 `CachePlan` selector-on 仍为 0、Anthropic payload 不变。更新 `[B] tasks.md:107-109` 与 3.1 的测试描述；补「selector-on fingerprint 含 system blocks」+「Anthropic selector-on 仍 tool-only」两条回归。

#### F5-R — [medium] epoch 只在 run finally 写 snapshot；「已发送新 epoch 后崩溃」仍会在 resume 回退并被引擎永久判 stale

- 证据: `[B] design.md:246-252` 的持久化点仍是「root loop 保存 snapshot 时」；`[AW] agent/loop.py:667-684` 的 `_save_session` 只在 `run()` 的 `finally` 执行；`[AW] agent/session.py:141-156,158-197` 是整份 snapshot 的 save/load。`[B] specs/agentic-serving/spec.md:80-86,107-112` 承诺「resume/客户端重启后不回退」，tasks 3.2/3.3 只覆盖 clean save/load。
- 失败场景: 某 run 中 compaction 把 epoch 从 3 升到 4，下一请求已把 epoch 4 发给引擎（引擎 `max_epoch=4`），进程在 run finally 之前被杀；磁盘 snapshot 仍是 epoch 3。`--resume` 用 3 初始化，引擎按 `epoch < max` 永久 stale：不建/不刷新 pin，后续 compaction 只从 3→4→5，4 仍不 >4，直到引擎重启。普通 clean 退出能保存，但崩溃/强制终止是 agent 长跑的常见路径，spec 的「不回退」不成立。
- 必须修复: epoch 采用 write-ahead（递增后、下一次请求前立即持久化 epoch，或写独立小文件），或在 resume 时始终取 `max(snapshot_epoch, wall_clock_high_water)`（不只对缺失字段），并保证引擎 max 不大于客户端值；补「snapshot epoch=3 + 引擎 max=4 + resume」的 crash 语义测试与「旧快照缺字段」测试。

#### F13-R — [medium] `last_group` 的 run-local 归属与 shared `ServingSessionState` 冲突，sibling 交替 group 仍可能每轮 bump epoch

- 证据: `[B] design.md:102-106` 规定子 agent 继承同一 `ServingSessionState`；`[B] design.md:236-255` 说 `last_group` 是 run-local（AgentLoop/执行上下文）状态；但 `[B] tasks.md:104-106` 把「run-local last group」列进 `ServingSessionState`。`[B] specs/agentic-serving/spec.md:95-99` 只测「两个 sibling 各自首次请求」，未测后续交替。若实现按 tasks 把 `last_group` 放进共享 state，两个不同 group 的 sibling 会互相改写 `last_group`。
- 失败场景: sibling A（group A）与 B（group B）共享 session/state；A 第 1 次请求设 last=A；B 第 1 次请求（last=A≠B）bump epoch；A 第 2 次请求（last=B≠A）再 bump；每轮 release 该 session 全部 lease，pin 保护在两个 sibling 之间被反复清空。spec 只覆盖首次请求，无法暴露。
- 必须修复: 明确 `last_group` 存在 per-AgentLoop / per-task ContextVar 或按 `run_id` 分槽的 run-local map 中，绝不放进跨 sibling 共享的 `ServingSessionState`；修 tasks 4.1/3.2 的措辞并增加「两个不同 group sibling 连续多轮请求，epoch 不因交替而增长」的测试。

#### F21 — [medium] metadata 发射关闭/无父 serving state 时，trace→replay 回落 `session_id` 会发送线上从未发送的 session header，并用 subagent_id 拆 pin 分组

- 证据: `[B] design.md:111-116` 规定 `serving_session_id` 仅在 `serving.emit_metadata_headers` 开启且存在父 serving state 时记录，否则 null；`[B] specs/observability/spec.md:5-11` 同时写「trace 的 `prefix_group`/`prefix_epoch`/... SHALL 与实际发送的 header 逐字段一致」；`[B] specs/benchmark/spec.md:5-24` 又规定 `serving_session_id` 为 null 时回落 trace `session_id`。A 的 trace 与 metadata header 是两个独立开关（`[A] design.md:196-197`），trace 可以记录 internal metadata 而 header 不发射。
- 失败场景: (a) trace on + `emit_metadata_headers` off：live 请求没有 session header，trace `serving_session_id=null`；export 回落 trace `session_id`，replay 发送 `x-asterwynd-session-id`/epoch，凭空产生 pin lease，replay 行为与线上不同。(b) 无父 serving state 的 subagent trace：`serving_session_id=null`，trace `session_id=subagent_id`；export 回落 subagent_id，四个 sibling 被拆成四个 pin 分组，正是 `[B] specs/benchmark/spec.md:26-31` 禁止的行为，也与 `[B] specs/agentic-serving/spec.md:55-61` 的「不发送 session/epoch」矛盾。
- 必须修复: 在 trace 增加 `metadata_emitted` / `serving_session_id_sent`（或等价标记），export 只有在该标记为 true 时才使用 serving_session_id；`serving_session_id=null` 时 workload 的 `session_id` 应省略（不是回落 subagent_id）。对旧 trace schema（无该字段）明确 fallback 仅适用于 root/已知发射场景并写边界；同时把 observability 的「与实际 header 逐字段一致」限定为 metadata 已发射，或为未发射值增加独立字段。更新 benchmark/observability spec 场景与测试。

### 低严重度登记（不阻塞，但需在 tasks 补齐）

- **F8-R [low]**: `[B] design.md:201-218` 定义了 `on_request_start` 在 match 前，但 `[B] tasks.md:66-70` 的 2.3/2.4 只写 prefill pin/reclaim，未列出 `on_request_start` 的调用点与「0 命中高 epoch 也 release/TTL touch」测试；实现时需补任务行，否则 epoch 释放可能只在命中时发生。
- **F10-R [low]**: `[B] design.md:284` 的 `pin_cap_skips_total` 混合「块/lease 尝试」单位；建议拆成 block/lease 两个计数器或改名说明。
- **F14-R [low]**: `[B] tasks.md:126-128` 要求 benchmark 断言 `pin_evictions{priority}`，但客户端固定 priority=0（`[B] proposal.md:109-111`）；需在 benchmark 用原始 header 构造两优先级 lease，或把优先级回收证据只放在 engine test 1.5。

### 最终修复验证（b59fb74f → e637f681）

本轮先验证 `fdcbfebb..b59fb74f` 对 4 个残留的修复，再验证 `c3ac2fbb..e637f681` 对 F5-R2 的收口；结果：

| Finding | 原严重度 | 最终状态（e637f681） | 证据 |
|---|---|---|---|
| F1 唯一 producer | blocker | **已解决/无回归** | 契约消费与禁止第二套 config/producer/hash 未变（`[B] design.md:80-101`、`[B] proposal.md:42-47,90-107`、`[B] specs/agentic-serving/spec.md:3-18`）。 |
| F2 + F2-R | blocker/major | **已解决** | 新增独立 system-block 计数 helper：`[B] design.md:33-35,87-97`、`[B] proposal.md:99-108`、`[B] specs/agentic-serving/spec.md:4-10,29-37`；明确不改 `CachePlan`/`_compute_cache_plan`/Anthropic tool-only 断点，`[B] design.md:88-97,333-338`、`[B] tasks.md:90-97,114-122`。现有 `[AW] tests/agent/test_context_cache.py:347-362` 的 `stable_system_block_count==0` 未被要求修改；任务 3.1 新增两条回归。 |
| F3 priority 回收 | blocker | **已解决/无回归** | `reclaim_for_capacity` 调用点与 engine 测试未变（`[B] design.md:209-242`、`[B] tasks.md:49-52,69-70`）。 |
| F4 首次 prefill pin | major | **已解决/无回归** | `pin_prompt_head` 有界头部与两轮压力测试未变（`[B] design.md:130-161`、`[B] tasks.md:46-48,63-68`）。 |
| F5 + F5-R + F5-R2 | major/medium | **已解决（e637f681）** | root loop 的 write-ahead sidecar（临时文件 + `os.replace`）与 `max(snapshot, sidecar, wall_clock)` 见 `[B] design.md:272-283`、`[B] specs/agentic-serving/spec.md:87-102`、`[B] tasks.md:94-99,126-129`；F5-R2 改为 root/session-owner 独占 epoch 写者：subagent 只继承、不 bump、不写 sidecar（`[B] design.md:251-283`、`[B] specs/agentic-serving/spec.md:87-128`、`[B] tasks.md:94-99,103-105,119-129`）。subagent group 变化只产生同 epoch 新 group，旧 group 由 TTL/session cap 回收（`[B] design.md:285-295`）。 |
| F6/F7 身份 | major/medium | **已解决/无回归** | 父 serving session、无父 state 不安装、trace `serving_session_id` 未变（`[B] design.md:102-116`、`[B] specs/agentic-serving/spec.md:49-78`、`[B] tasks.md:92-94`）。 |
| F8 API/顺序 | medium | **已解决（含 low 任务）** | design 保留 `on_request_start`/`pin_prompt_head`/`reclaim_for_capacity`/`tick`（`[B] design.md:213-230`）；tasks 1.3/1.4 已补「match 前 0 命中高 epoch」测试（`[B] tasks.md:46-52`）。 |
| F9 pin 释放三段 | medium | **已解决/无回归** | `[B] design.md:176-186`；任务未变。 |
| F10 指标 | medium | **已解决（含 low 任务）** | `pin_cap_skips_total{scope}` 拆 block/lease（`[B] design.md:305-307`）；tasks 1.6 校验两个 scope（`[B] tasks.md:58-60`）。 |
| F11 lease 有界 | medium | **已解决/无回归** | lease/group cap、max_epoch 淘汰未变（`[B] design.md:191-200`）。 |
| F12 session+group | medium | **已解决/无回归** | `[B] design.md:284-286`、`[B] specs/agentic-serving/spec.md:41-44`。 |
| F13 + F13-R | medium | **已解决** | `last_group` SHALL 在 per-AgentLoop/per-run/per-task，共享 state 只存 session+epoch（`[B] design.md:255-267`、`[B] specs/agentic-serving/spec.md:87-91`）；tasks 4.1 明确 state 不含 last_group（`[B] tasks.md:114-117`），3.2/3.4 有 sibling 连续多轮交替测试（`:93-100`）。 |
| F14 benchmark | medium | **已解决（含 low 任务）** | 三臂/压力未变；tasks 5.1 明确 priority 0/10 用原始 header 构造或只归 engine test（`[B] tasks.md:137-141`）。 |
| F15 默认值/工厂 | medium | **已解决/无回归** | `enable_session_pins` 默认 True、`make_tiny_engine` 暴露参数未变（`[B] design.md:315-319`）。 |
| F16-F20 | minor/nit | **已解决/无回归** | 旧 spec 已删除、基线/trim/vision 重试等修复未回退（`[B] proposal.md:5-6,107-108,121-136`、`[B] design.md:30-31,93-95,300-304`）。 |
| F21 metadata_emitted | medium | **已解决** | trace 增加 `metadata_emitted`；未发射时省略 session/epoch，禁止回落 `session_id`/subagent_id；旧 trace 缺字段按 false：`[B] design.md:118-131`、`[B] specs/observability/spec.md:3-53`、`[B] specs/benchmark/spec.md:3-58`、`[B] tasks.md:105-110,123-126`。 |

### F5-R2 — 已解决（e637f681）

- 采用 option (b)：epoch 是 **root/session-owner AgentLoop 独占写者状态**；子 agent 与无 `session_store` 的 loop 只读继承，SHALL NOT 递增、SHALL NOT 写 sidecar（`[B] design.md:251-266,272-283`、`[B] specs/agentic-serving/spec.md:87-102`、`[B] tasks.md:119-129`）。新 epoch 只能由唯一写者产生，因此「引擎已见 epoch N ⇒ 该 epoch 已 write-ahead」成为不变量，原崩溃窗口消失。
- 子 agent 的 compaction/prefix 变化只产生同 epoch 的新 `prefix_group`；引擎允许同 epoch 多 group lease 并存，旧 group 由 TTL/session cap 回收（`[B] design.md:267-270,285-295`、`[B] specs/agentic-serving/spec.md:104-129`）。
- 测试已写入：tasks 3.2「subagent compaction/group 变化不递增 epoch、不写 sidecar」、3.4「subagent 无 session_store 不能 bump/写盘」、root crash/resume、sibling 交替多轮不 bump（`[B] tasks.md:94-105,119-129`）。
- 该方案不重新引入 F13 的 group churn 无界问题：per-session lease/group cap 16 会在新 group 创建时淘汰同 session 最久未使用、非当前 group 的 lease（`[B] design.md:191-200`）；旧 group 有界。`root` 的 fingerprint/compaction 仍 bump epoch 并释放全部低 epoch lease。
- 结论：F5-R2 的 subagent 未持久化 epoch 窗口被消除，medium+ 归零；不新增 medium+。

### 本轮 low 登记（不阻塞）

- **F2-L [low]**: 独立 helper 改变 `prefix_group` 的 system-block 输入后，A trace 的 `stable_prefix_hash` 与 B header 的 `prefix_group` 是否仍相等未明确；建议新增 selector-on 下两者相等的回归，避免 A trace 两个 hash 字段分叉。
- **F21-L [low]**: `metadata_emitted` 的定义需显式加两条边界：非 OpenAI-compatible provider（Anthropic）永远 false；无父 state 但仍发送 workflow/node/prefix-group 时 false，并说明这些 header 中只有 session/epoch 由 export 省略。补对应 trace/replay 测试。
- **F5-R3 [low]**: sidecar 写失败（磁盘满/权限）时是否 fail-closed（不得发送新 epoch）未定义；建议写明失败时至少不推进引擎可见 epoch，或记录诊断并接受 fallback。

## Verdict

**PASS**

`e637f681` 已解决 F5-R2：epoch 改为 root/session-owner 独占写者，subagent 只继承、不递增、不写 sidecar；subagent prefix 变化只产生同 epoch 新 group，旧 group 由 TTL/session cap 回收。由此「引擎已见新 epoch ⇒ 已 write-ahead」成为不变量，原 subagent 崩溃窗口消失，F13 的 group churn 仍由 session cap 有界。

F1-F21 全部无 medium+：F2-R、F13-R、F21 在 `b59fb74f` 已修复，F1/F3/F4/F6/F7/F8/F9/F10/F11/F12/F14/F15/F16-F20 无回归。F2-L/F21-L/F5-R3 为 low 登记，不阻塞。可进入实现（仍受 A 分支 rebase/stacked PR 与实现后 review-loop 门禁约束）。

## 边界

今晚必须守住/必须显式延后的边界（不得把未完成项写成已完成）:

- **本版 medium+ 归零**: F5-R2 已由 `e637f681` 的 root/session-owner 独占 epoch 写者方案解决（subagent 只继承、不 bump、不写 sidecar；新 group 同 epoch，旧 group 由 TTL/session cap 回收）；无剩余 medium+。
- **low 登记**: F2-L（selector-on 下 A trace `stable_prefix_hash` 与 B `prefix_group` 相等的回归）、F21-L（Anthropic provider / 无父 state 的 `metadata_emitted` 边界与测试）、F5-R3（sidecar 写失败的 fail-closed/诊断语义）。已在 design/tasks 关闭的 F8-R/F10-R/F14-R 不再登记。
- **本 change 明确不做、今晚不得扩 scope**: 显式 unpin/session-end 控制面；token-range retention directives；compaction 后主动预热/预注册；deadline/critical-path 调度（C）；prefix-aware 多副本路由（D）；pin 跨进程持久化/跨副本共享；KV offload/量化；pin output token/整段对话复用；按 token 区间 TTL；GPU/大模型/生产 SLO。
- **benchmark 口径**: 只做 CPU-only tiny/随机权重、固定 seed、3 次中位；若 F14 的压力 sizing 未完成，只能报告 cache on/off 的真实 hit tokens 与 TTFT，并标注 n、p99 仅参考、pin 相对收益未测；不得把 prefix cache 的既有收益写成 pin 的收益。
- **A 依赖**: A 的 metadata 代码尚未落地；B 的 Asterwynd 客户端任务在 A 契约冻结/代码可用前保持 blocked（PR draft/stacked base）。NanoServe 引擎侧可独立按 F1/F2 对齐后的 header 语义推进，但不得自行定义第二套契约。
- **架构红线**: 无 session/group 的请求逐字节走旧路径；无 metadata 时不得改变 `num_free_blocks`/LRU/eviction 语义；不可把 pin 当安全隔离（session id 可伪造），全局块 cap 之外还需按 F11 处理元数据资源上限。
