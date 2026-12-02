## ADDED Requirements

### Requirement: 消费 A 的 serving metadata 契约（唯一 producer）

本 change 的 OpenAI-compatible serving metadata SHALL 完全消费 `agentic-serving-bench`（A）已冻结的
契约：`RequestMetadata`、`to_headers()`、`serving.emit_metadata_headers` 门控、canonical
`x-asterwynd-*` header 名，以及 A 的 provider-neutral `StablePrefixPlan` /
`build_stable_prefix_plan` 与 `sha256:<64 hex>` 的 `prefix_group` 格式。`prefix_group` SHALL
由 A 的算法确定：输入为 model + **独立于 Anthropic `CachePlan`** 的 cacheable system blocks
（leading system 段中的 plain-string 消息与 `TextBlock.cache=True` 块，由 A 模块的
`collect_stable_system_blocks` 统计）+ 稳定 tools（selector 关闭时为全部 outbound tools；
selector 开启时为 outbound 顺序中属于 selector stable 集合的连续前缀，并以
`selector_enabled` 显式记录）。系统 SHALL NOT 使用 tokenizer、`CachePlan` 或第二套 hash
重算 `prefix_group`。`CachePlan` SHALL 仅作为 Anthropic `cache_control` 断点计划保留：
其 selector-on 的 `stable_system_block_count=0`（tool-only 断点）SHALL 保持不变，且 SHALL
NOT 参与 fingerprint。系统 SHALL NOT 因 fingerprint 需要而修改 `_compute_cache_plan`、
`CachePlan` 或 Anthropic 的双断点行为。系统 SHALL NOT 新增第二套 header 构造器、第二套
stable prefix hash、`serving.metadata_headers` 等平行配置键，或另一个同名 producer 模块。
`prefix_epoch` SHALL 在 serving state 存在时显式发送（含 0）；本 change 客户端 SHALL NOT
设置 `priority`（header 省略，引擎按缺省 0；非 0 priority 属 C）；A 的 sentinel 语义保证
显式 0 合法。无稳定前缀时 `prefix_group` SHALL 为 null 且 header 省略。系统 SHALL NOT
改变 A 的 `RequestMetadata` 字段到 header 的映射。

#### Scenario: header 来自唯一 producer

- **GIVEN** `serving.emit_metadata_headers` 为 true
- **WHEN** 一个请求同时需要 trace 记录与 HTTP header
- **THEN** trace 中的 `prefix_group`、`prefix_epoch`、`priority`、`workflow_id`、`node_id`
  SHALL 与 HTTP header 来自同一次 `RequestMetadata` 构造
- **AND** SHALL NOT 出现第二个模块独立计算或覆盖这些值

#### Scenario: 门控关闭时零 header

- **GIVEN** `serving.emit_metadata_headers` 为 false（缺省）
- **WHEN** 系统发起 OpenAI-compatible 请求
- **THEN** 请求 SHALL NOT 携带任何 `x-asterwynd-*` header
- **AND** 请求 body、认证 header 与现有行为 SHALL 逐字节一致

#### Scenario: selector-on fingerprint 包含 system blocks

- **GIVEN** tool selector 开启，`StablePrefixPlan.selector_enabled=true`，且只有 outbound
  顺序中的连续 stable tools 属于稳定前缀
- **WHEN** 客户端计算 `prefix_group`
- **THEN** fingerprint SHALL 包含 cacheable system blocks 的文本
  （由 `collect_stable_system_blocks` 独立统计，不读取 `CachePlan.stable_system_block_count`）
- **AND** `CachePlan.stable_system_block_count` SHALL 保持 0
- **AND** Anthropic 请求仍 SHALL 只有 tool 断点（现有 selector-on 行为不变）
- **AND** SHALL NOT 因 fingerprint 需要而修改 `_compute_cache_plan`/`CachePlan`

#### Scenario: 稳定 tools 边界由 StablePrefixPlan 决定

- **GIVEN** selector 关闭
- **WHEN** 客户端计算 `prefix_group`
- **THEN** `StablePrefixPlan.tools` SHALL 为全部 outbound tools，且 `selector_enabled=false`
- **AND** 任一 outbound tool schema 变化 SHALL 改变 `prefix_group`
- **AND** selector 开启时，仅 outbound 顺序中属于 selector stable 集合的连续前缀 SHALL
  进入 `tools`；tail tools 的变化 SHALL NOT 改变 `prefix_group`
- **AND** `prefix_group` SHALL 始终为 `sha256:<64 hex>` 或 null（无稳定前缀）

#### Scenario: 无稳定前缀时不伪造 group

- **GIVEN** 一次请求既无 cacheable system block 也无 tools
- **WHEN** 系统构造 `RequestMetadata`
- **THEN** `prefix_group` SHALL 为 null
- **AND** 请求 SHALL 不含 `x-asterwynd-prefix-group` header
- **AND** SHALL NOT 用空字符串、固定占位或随机值代替

### Requirement: Serving session 身份与子 agent 继承

`x-asterwynd-session-id` SHALL 使用父 serving session id，而不是 trace 的 run session id 或
subagent_id。根 agent run SHALL 以真实 session id 建立 serving session 状态；子 agent SHALL
从父执行上下文继承同一 serving session id 与状态，SHALL NOT 因为 `loop.run(session_id=...)`
接收 subagent_id 而改写 serving session。没有父 serving 状态的 workflow/benchmark 子 run
SHALL NOT 安装 serving session，SHALL NOT 发送 `x-asterwynd-session-id` 或
`x-asterwynd-prefix-epoch`；可发送 workflow/node/prefix-group，但引擎仅在 session 与 group
同时存在时建立 pin。系统 SHALL 在 trace 中另行记录 `serving_session_id` 与
`metadata_emitted`（该请求是否实际发送了 serving headers），使 run 身份与 serving 身份可
区分，并让 replay 能判断是否应发送 session/epoch header。

#### Scenario: 子 agent 使用父 session

- **GIVEN** 父 agent 的 serving session 为 `S`
- **WHEN** 父 agent spawn 一个子 agent 并发起 LLM 请求
- **THEN** 子 agent 请求的 `x-asterwynd-session-id` SHALL 为 `S`
- **AND** SHALL NOT 为子 agent 的 subagent_id
- **AND** trace 的 `serving_session_id` SHALL 为 `S`

#### Scenario: 无父 serving 状态不伪造

- **GIVEN** 一个直接由 benchmark/workflow 入口创建、没有父 serving state 的子 run
- **WHEN** 它发起 OpenAI-compatible 请求
- **THEN** 请求 SHALL NOT 携带 `x-asterwynd-session-id`
- **AND** SHALL NOT 携带 `x-asterwynd-prefix-epoch`
- **AND** SHALL NOT 把该子 run 的 subagent_id 当作 serving session id

#### Scenario: 并发 sibling 不串写

- **GIVEN** 两个并行子 agent 继承同一父 serving state
- **WHEN** 两个请求并发读取 metadata
- **THEN** 每个请求 SHALL 只看到自己 Task 上下文中的 epoch/priority 与父 session
- **AND** 一个请求的构造 SHALL NOT 修改另一个请求已生成的 header

### Requirement: Session 级 prefix epoch 与 resume 持久化

系统 SHALL 按 serving session 维护非负单调的 `prefix_epoch`，而不是按 prefix group 独立维护。
`prefix_epoch` SHALL 归 **root/session-owner AgentLoop 独占写入**；子 agent 以及没有
`session_store` 的 AgentLoop SHALL 只继承并发送父 epoch，SHALL NOT 递增 epoch、SHALL NOT
写 write-ahead sidecar。`prefix_epoch` SHALL 仅在以下条件由 root 递增：
`compact_if_needed` 成功返回 True；或 root 自己的稳定 prefix group 与 root run 上一次请求的
group 不同（首次请求不递增）。`last_group` SHALL 保存在 per-AgentLoop/per-run 作用域，
SHALL NOT 放进跨 sibling 共享的 serving state。子 agent 的稳定 prefix 变化 SHALL 只产生新的
`prefix_group`（fingerprint 未变则 group 不变），并继续发送继承的 epoch；子 agent 的
compaction SHALL NOT 递增 epoch。引擎同一 epoch 下允许多个 group lease 并存，旧 group/
旧块由 TTL/session cap 回收。普通消息、工具结果、流式增量、resume 本身、
以及并发 sibling 之间的 group 差异 SHALL NOT 递增 epoch。每个请求 SHALL 通过
`x-asterwynd-prefix-epoch` 发送当前 session epoch（显式 0）。root 的 epoch 递增后、首次使用
新 epoch 发请求之前 SHALL write-ahead 持久化（snapshot 字段 + 原子 sidecar）；resume/
客户端重启后 SHALL 取 `max(durable epoch, wall-clock 高水位)`，SHALL NOT 回退；旧快照缺少
该字段时 SHALL 使用时间高水位兜底并写回。客户端 SHALL NOT 依赖引擎返回 session 句柄或
unpin 响应。

#### Scenario: compaction 后 epoch 递增并持久化

- **GIVEN** serving session 的当前 epoch 为 3
- **WHEN** 一次 AutoCompact 成功，随后 session snapshot 被保存
- **THEN** 当前 epoch SHALL 变为 4
- **AND** 下一次请求 SHALL 发送 `x-asterwynd-prefix-epoch: 4`
- **AND** 新进程 resume 该 snapshot 后 SHALL 继续发送 4，不回退为 0

#### Scenario: root 的稳定前缀变化递增 epoch

- **GIVEN** root loop 上一次请求的 prefix group 为 `sha256:A`
- **WHEN** root 下一次请求的稳定 tools 或 cacheable system blocks 变化为 `sha256:B`
- **THEN** session epoch SHALL 递增
- **AND** 请求 SHALL 发送递增后的 epoch

#### Scenario: 子 agent 不得递增 epoch

- **GIVEN** 子 agent 继承了父 serving session 的当前 epoch
- **WHEN** 子 agent 发生 compaction，或其稳定 prefix group 从 A 变为 B
- **THEN** session epoch SHALL 保持不变
- **AND** 子 agent 请求 SHALL 继续发送继承的 epoch
- **AND** 子 agent SHALL NOT 写 write-ahead sidecar（其 AgentLoop 无 `session_store`）

#### Scenario: 子 agent 前缀变化只产生新 group

- **GIVEN** 子 agent 继承 epoch 4，上一次请求的 prefix group 为 `sha256:A`
- **WHEN** 子 agent 下一次请求的 prefix group 变为 `sha256:B`
- **THEN** 请求 SHALL 发送 epoch 4 + group B
- **AND** SHALL NOT 发送 epoch 5
- **AND** group A 的旧 lease SHALL 由 TTL/session cap 回收

#### Scenario: 并发 sibling 交替 group 不误递增

- **GIVEN** 两个并行子 agent 继承同一 session 与 epoch，但 stable prefix group 分别为 A 与 B
- **WHEN** 两个子 agent 连续多轮交替发起请求（A、B、A、B…）
- **THEN** session epoch SHALL NOT 因 sibling 之间的 group 差异而增长
- **AND** 两个子 agent SHALL NOT 写 sidecar

#### Scenario: root 崩溃后 resume 不回退

- **GIVEN** root 已把 epoch 4 发给引擎（引擎 max=4），随后进程在 run finally 之前崩溃
- **AND** 磁盘 snapshot 仍是 epoch 3，但 root 的 write-ahead sidecar 已持久化 4
- **WHEN** 新进程 resume 该 session
- **THEN** 初始 epoch SHALL 为 `max(snapshot, sidecar, wall_clock 高水位)`，至少为 4
- **AND** 下一次请求 SHALL NOT 被引擎按 stale-lower-epoch 永久拒绝 pin

#### Scenario: 普通轮次不递增

- **GIVEN** serving session 的当前 epoch 为 4
- **WHEN** 一次普通 LLM 调用完成且没有 compaction、稳定前缀未变化
- **THEN** epoch SHALL 保持 4

#### Scenario: 旧快照 resume 不回退

- **GIVEN** 一个旧版 `SessionSnapshot` 不含 serving epoch 字段
- **WHEN** 新进程 resume 该 session 并首次建立 serving state
- **THEN** 初始 epoch SHALL 取时间高水位（不小于此前进程可能使用的小计数）
- **AND** 下一次保存 SHALL 把该值写入 snapshot
