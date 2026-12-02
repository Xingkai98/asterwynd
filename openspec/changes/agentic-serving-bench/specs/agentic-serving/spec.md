# agentic-serving 规格 delta

> 本 capability 只描述本 change 交付的**客户端发射契约**（asterwynd 侧）：header 名称/值/缺省语义、`RequestMetadata`、`MetadataOverrides` 生产者 seam、稳定 root session、`StablePrefixPlan`/`prefix_group` 与配置门控。引擎侧解析、缺失 header 的缺省行为、compaction epoch 递增、pin/驱逐等义务由 B/C/D 各自的 spec delta 承载，**不在本 change 的实现/验收内**；本 spec 不声称这些引擎行为已经成立。

## ADDED Requirements

### Requirement: `x-asterwynd-*` 客户端发射契约

asterwynd 客户端 SHALL 使用 `x-asterwynd-*` 作为请求级 serving 元数据的 canonical 命名空间。全部 header SHALL 是可选的；客户端 SHALL 只在有非空值/显式值时发射对应 header。header 值 SHALL 为可打印 ASCII、去除首尾空白、空值省略。

header 集合与语义 SHALL 为：

- `x-asterwynd-session-id`：稳定 root session id（string ≤128），缺省省略；
- `x-asterwynd-prefix-group`：按 `StablePrefixPlan` 计算的稳定前缀组 key，格式 `sha256:<64 hex>`，缺省省略；
- `x-asterwynd-prefix-epoch`：非负十进制整数；未设置时省略 header；显式 0 是合法值并 SHALL 发送；header 缺失时消费方按 0 处理；
- `x-asterwynd-workflow-id` / `x-asterwynd-node-id`：workflow/node 关联（string ≤128），缺省省略；
- `x-asterwynd-priority`：十进制整数（可负），越大越紧急；未设置时省略 header；显式 0 是合法值并 SHALL 发送；header 缺失时消费方按 0 处理；
- `x-asterwynd-deadline-ms`：相对请求发送时刻的 TTL（非负十进制整数，毫秒）；未设置时省略 header；显式 0 是合法值并 SHALL 发送（语义为无 deadline）；header 缺失时消费方按无 deadline 处理；
- `x-request-id`：请求关联 id（string ≤128），缺省由客户端生成。

**显式 sentinel 语义**：`prefix_epoch` / `priority` / `deadline_ms` 在客户端一律是 nullable——`null` = 未设置（省略 header），整数（含 0）= 显式设置（发送 header）。「未设置」与「显式 0」是两种不同状态；客户端 SHALL NOT 把未设置归一成 0 再发送。消费方的缺省归零发生在 B/C/D 的解析规格，不发生在客户端发射侧。

非法值策略：`to_headers()` SHALL 逐字段校验；任何字段非 ASCII、含控制字符、超长、`prefix_group` 不符合 `^sha256:[0-9a-f]{64}$`、`prefix_epoch` 为负、`deadline_ms` 为负/非整数时，SHALL 省略该字段并记录诊断；SHALL NOT 抛出、SHALL NOT 截断成另一个看似合法的值。`request_id` 非法时 SHALL 由客户端重新生成内部 id 并省略 `x-request-id`。后续 change（B/C/D）的 wire 字段 SHALL 归入同一 `x-asterwynd-*` 命名空间，SHALL NOT 引入 `x-nanoserve-*` 作为主契约名。

#### Scenario: 全部缺省时不发射 header

- **GIVEN** 一个未设置 session/prefix/overrides 的客户端请求
- **WHEN** metadata 构造完成
- **THEN** 请求 SHALL 不含任何 `x-asterwynd-*` header
- **AND** `x-request-id` MAY 由客户端生成并发送

#### Scenario: 配置开启时按字段发射

- **GIVEN** `serving.emit_metadata_headers` 为 true，且 metadata 为 session=s1、prefix_group=sha256:ab…、epoch=0（显式）、priority=0（显式）、deadline=null（未设置）
- **WHEN** 客户端发送请求
- **THEN** 请求 SHALL 含 `x-asterwynd-session-id: s1`
- **AND** SHALL 含 `x-asterwynd-prefix-group: sha256:ab…`
- **AND** SHALL 含 `x-asterwynd-prefix-epoch: 0` 与 `x-asterwynd-priority: 0`
- **AND** SHALL 不含 `x-asterwynd-deadline-ms`

#### Scenario: 未设置与显式 0 区分

- **GIVEN** 请求 A 的 epoch/priority 为 null（未设置），请求 B 显式设置 epoch=0、priority=0
- **WHEN** 客户端构造 headers
- **THEN** 请求 A SHALL 不含 `x-asterwynd-prefix-epoch` 与 `x-asterwynd-priority`
- **AND** 请求 B SHALL 含这两个 header 且值为 0
- **AND** 客户端 SHALL NOT 把 A 的未设置归一成 0 后发送

#### Scenario: 非法字段被省略并记录诊断

- **GIVEN** metadata 的 `session_id` 含换行符、`prefix_group` 为 `"abc"`、`deadline_ms=-1`
- **WHEN** 客户端构造 headers
- **THEN** 这三个字段 SHALL 被省略
- **AND** SHALL 记录诊断
- **AND** SHALL NOT 抛出异常或把它们截断成其他合法值

### Requirement: RequestMetadata 逐请求接口与配置门控

客户端 SHALL 提供 `RequestMetadata` 接口，字段 SHALL 至少包含：`request_id`、`session_id`、`prefix_group`、`prefix_epoch`、`workflow_id`、`node_id`、`priority`、`deadline_ms`。`prefix_epoch` / `priority` / `deadline_ms` SHALL 为 nullable（null = 未设置），SHALL NOT 用 0 代替未设置。字段到 header 的映射 SHALL 与「`x-asterwynd-*` 客户端发射契约」逐字段一致。

metadata SHALL 逐请求构造并通过 run-scoped ContextVar 传播给当次 provider 调用，SHALL NOT 存放在 LLM 对象字段、模块全局变量或跨请求共享的容器上。请求结束 SHALL 只 reset **本次请求的 metadata/trace handle**，SHALL NOT reset `MetadataOverrides` 或 `current_root_session_id()`（它们的 owner 是 run/orchestration scope）。并发子 agent 共享同一个 LLM 实例时，各请求的 metadata SHALL NOT 相互串味。

metadata 发射 SHALL 由配置门控，缺省关闭；关闭时 OpenAI 兼容请求的 body 与 headers SHALL 与未引入本能力时逐字节一致。配置开启时，header 发射 SHALL NOT 改变请求 body、认证头、usage 对象或既有重试语义。

#### Scenario: 配置关闭时请求不变

- **GIVEN** `serving.emit_metadata_headers` 为 false（缺省）
- **WHEN** 客户端发送 OpenAI 兼容请求
- **THEN** 请求 headers SHALL 与未启用本能力时逐字节一致
- **AND** SHALL NOT 出现任何 `x-asterwynd-*` header

#### Scenario: 并发子 agent 的 metadata 隔离

- **GIVEN** 一个父 agent 同时运行两个 subagent，共享同一个 LLM 实例
- **WHEN** 两个 subagent 各自的 LLM 请求到达 provider
- **THEN** 每个请求 SHALL 携带自己 session/workflow/node 对应的 header
- **AND** SHALL NOT 携带另一个 subagent 的值

### Requirement: MetadataOverrides 生产者 seam 与稳定 root session

客户端 SHALL 提供 run-scoped `MetadataOverrides` ContextVar，承载 nullable 的 `prefix_epoch`、`priority`、`deadline_ms`。`MetadataOverrides` 的 owner SHALL 是设置它的 run/orchestration scope：设置方在 run 开始 set 一次、在 run 结束的 `finally` reset 一次；按请求更新时只写同一个 run-scoped 值。`_call_llm` SHALL 只快照并合并当前 overrides 到 `RequestMetadata`，SHALL NOT reset overrides；请求结束只 reset 本次请求的 handle。B（compaction epoch）与 C（DAG priority/deadline）SHALL 只通过这个 seam 注入字段，SHALL NOT 修改 header 语义或把值挂到 LLM 对象/共享 sink 上。未设置（null）时 metadata 字段为 null 并省略 header，SHALL NOT 归一成 0；显式 0 是合法值并发送。

客户端 SHALL 提供 `current_root_session_id()` ContextVar。owner SHALL 是根 run：根 `AgentLoop.run` SHALL 用调用方传入的 session id set 一次，并在 run 结束的 `finally` reset 一次；若该 ContextVar 已被父 run 设置，子 agent 的 `AgentLoop.run` SHALL NOT 覆盖它。子 agent SHALL NOT 用 process-local subagent id 充当 `x-asterwynd-session-id`，也 SHALL NOT 在每次 `_call_llm` 后 reset 它。root session 为 null（如 benchmark 路径）时 SHALL 省略 session header，trace 记 null；子 agent 身份只用 trace 的 `run_id` 关联。

#### Scenario: B/C 字段通过 seam 注入

- **GIVEN** B 在 run scope 设置 `prefix_epoch=3`，C 设置 `priority=7`、`deadline_ms=250`
- **WHEN** `_call_llm` 构造 metadata
- **THEN** metadata SHALL 为 epoch=3、priority=7、deadline=250
- **AND** header SHALL 对应 `x-asterwynd-prefix-epoch: 3`、`x-asterwynd-priority: 7`、`x-asterwynd-deadline-ms: 250`

#### Scenario: 未设置 seam 时字段为 null 且省略 header

- **GIVEN** B/C 都没有设置 overrides
- **WHEN** `_call_llm` 构造 metadata
- **THEN** epoch SHALL 为 null、priority SHALL 为 null、deadline SHALL 为 null
- **AND** 请求 SHALL 不含对应的 `x-asterwynd-*` header
- **AND** 客户端 SHALL NOT 把它们归一成 0 后发送

#### Scenario: 同一 run 连续请求持久

- **GIVEN** 一个 run 在开始前设置 overrides 为 epoch=3、priority=7、deadline=250，之后不再 set
- **WHEN** 同一 run 连续发起 3 次 LLM 请求
- **THEN** 3 次 metadata SHALL 都是 epoch=3、priority=7、deadline=250
- **AND** `_call_llm` 的 finally SHALL NOT 清掉 overrides
- **AND** 第 2、3 次请求 SHALL NOT 退化为 null/省略

#### Scenario: 子 agent 继承 root session 与 overrides

- **GIVEN** 根 run 的 session id 为 `root-s1`，overrides 为 epoch=3，子 agent 的 process-local id 为 `sub-9`
- **WHEN** 子 agent 发起 LLM 请求
- **THEN** `x-asterwynd-session-id` SHALL 为 `root-s1`
- **AND** `x-asterwynd-prefix-epoch` SHALL 为 3
- **AND** SHALL NOT 用 `sub-9` 当 session

#### Scenario: 并发写入不串味

- **GIVEN** 两个并发 subagent 在各自 task context 内分别设置 epoch=1/priority=1 与 epoch=2/priority=9
- **WHEN** provider 捕获两次请求的 headers
- **THEN** 每个请求 SHALL 只看到自己的值

### Requirement: StablePrefixPlan 与 prefix_group

客户端 SHALL 用一个 provider-neutral 的 `StablePrefixPlan` 计算 `prefix_group`，SHALL NOT 从 `CachePlan` 的断点索引反推，SHALL NOT 依赖 tokenizer。计算 SHALL 发生在调用任何 provider 之前，输入为本次实际 outbound 的 `messages` 与 `tools`，并在 Anthropic/OpenAI 路径上使用同一函数。

`StablePrefixPlan` SHALL 包含：

- `model`：模型名；
- `system_blocks`：按 outbound 顺序的 leading system 段内容；string content 作为一个 text block 纳入；list content 中 `cache=True` 的 `TextBlock` 纳入，非 text block 以 `{"kind":"block","type":<type>,"digest":"sha256:<canonical block JSON>"}` 纳入；
- `tools`：稳定 tools；工具 selector 存在时 `selector_enabled=true`，只取 outbound 顺序中属于 selector 稳定集合的连续前缀（可为空）；selector 不存在时 `selector_enabled=false`，取全部 outbound tools；
- `selector_enabled`：bool。

canonical JSON SHALL 为 UTF-8、`sort_keys=true`、separators `(",",":")`、`ensure_ascii=false`，形态为 `{"model":...,"selector_enabled":...,"system_blocks":[...],"tools":[{"description":...,"name":...,"parameters":...}]}`。`prefix_group` SHALL 为 `"sha256:" + sha256(canonical_json_bytes).hexdigest()`。无 stable system block 且无稳定 tools 时 SHALL 为 null 并省略 header。trace SHALL 只保留 `prefix_group` 一个稳定前缀 hash 字段。

#### Scenario: selector ON 且 system block 变化 → hash 变化

- **GIVEN** 工具 selector 开启，两个请求的 stable tools 相同但 cacheable system block 文本不同
- **WHEN** 客户端计算 `prefix_group`
- **THEN** 两个 hash SHALL 不同
- **AND** SHALL NOT 因为 selector ON 而把 system blocks 排除

#### Scenario: selector ON 且稳定 tool 数为 0

- **GIVEN** 工具 selector 开启，但 outbound tools 中没有任何 stable tool
- **WHEN** 构造 `StablePrefixPlan`
- **THEN** `tools` SHALL 为空
- **AND** `selector_enabled` SHALL 为 true
- **AND** SHALL NOT 退化为「纳入全部 tools」

#### Scenario: leading plain-string system message 纳入

- **GIVEN** messages 以一个 plain-string system message 开头，随后是 user message
- **WHEN** 计算 `prefix_group`
- **THEN** 该 system message 文本 SHALL 纳入 hash 输入
- **AND** 不同文本 SHALL 得到不同 hash

#### Scenario: Anthropic/OpenAI 同 payload 同 hash

- **GIVEN** 相同的 model、messages、tools
- **WHEN** 分别经 Anthropic 路径与 OpenAI 路径计算
- **THEN** `prefix_group` SHALL 逐字相同
- **AND** OpenAI 路径 SHALL NOT 因没有 `CachePlan` 而缺失 key

#### Scenario: 无稳定前缀时省略 header

- **GIVEN** 一个既无 stable system block 又无 tools 的请求
- **WHEN** 客户端构造 metadata
- **THEN** `prefix_group` SHALL 为 null
- **AND** 请求 SHALL 不含 `x-asterwynd-prefix-group` header

#### Scenario: 不依赖 tokenizer

- **GIVEN** 客户端没有加载与实际端点一致的 tokenizer
- **WHEN** 计算 `prefix_group`
- **THEN** 结果 SHALL 仍确定且可跨进程复现
- **AND** 文档 SHALL 说明这是文本级 canonical JSON hash
