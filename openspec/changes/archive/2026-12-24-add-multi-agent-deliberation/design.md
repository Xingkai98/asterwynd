# Design: add-multi-agent-deliberation

## Context

issue #357 v8 方案要求把“多模型审阅/方案设计”从一次性提示词变成可回放、可核验、逐条可追溯的通用审议框架。实现基线为 `81658a5b`。本仓库已有 Workflow DSL/调度器、SubAgentManager、AgentLoop、CostLedger、WorkflowStore 和受控工具权限；本 change 复用这些基础设施，并在其上增加纯核心与受限运行层，避免另起第二套运行协议。

## Goals / Non-Goals

**Goals:**

- 提供领域无关的纯核心：严格契约解析、稳定 ID、断言准入、证据分层/一次方向映射、议题与分组、冲突/少数派/待决、声明式决策投影与报告；`replay`/`render` 无模型、无 IO/时钟/网络。
- 提供两个完整应用 profile（`code_review`、`solution_design`）与仅配置的 `document_review` 解耦样例。
- 复用 workflow DSL 执行显式启用的动态 N 路只读审阅（默认 N=2），至多一次 analyst run，复用同一 manager 执行许可/账本，不污染 `manager.llm`，隐式聚合零模型调用。
- 提供非阻塞 `DeliberationService` + `DeliberationSupervisor`：租约/心跳、取消/批次截止、幂等无模型 finalize、manifest 最后发布、必要件失败 `persistence_error`。
- 提供默认关闭的 CLI、主会话专属 Agent 工具、Web API/WS + Deliberation 标签页；三入口共享只读安全投影与三项分母，绝不暴露原件或自动改代码/合并 PR。

**Non-Goals:**

- 不实现 Phase 2：定向 debate、现场沙箱/原型执行、大规模召回优化、第三方 Python 插件、自动改代码、PR 评论/审批替代。
- 不把 deliberation 配方加入通用 `RunWorkflow` 模板/资产入口；不修改 `workflow.v1` 公共节点 schema。
- 不引入新 Web 框架或第三方 profile 运行时。

## Decisions

### Decision 1: 纯核心与领域 profile 解耦

`agent/deliberation/` 仅包含通用模型、解析/规范化、断言/证据绑定、决策投影与报告；不导入 profile/runtime/scheduler/web/LLM，不含 profile 名或领域枚举字面量。`code_review` / `solution_design` 通过声明式 YAML 与受信组件（input adapter、checkers、reader/search_scope、prompts、grouping/decision policy）装配；第三个 `document_review` 只靠配置 + 通用检查器运行。这样离线回放无模型且可被不同应用复用。

### Decision 2: 断言准入、证据分层与一次方向映射

只接受注册谓词；校验对象子集、快照 revision、条件、参数/范围、criteria 绑定，失败标 `assertion_invalid` 并保留合法兄弟项。观察按 `source_tier` 排序，直接证据组成核验，低层相反证据降级为 context 并保留 resolved 冲突，同层直接冲突为 disputed；`supports/refutes` 相对断言谓词 P 只映射一次，`expected`/`stance` 不二次翻转；`likely_false` 永不进入 `verified_ignorable`。`DisplayGroup` 仅影响展示、可撤销，不共享核验/来源/少数派。

### Decision 3: 绑定配方复用 workflow 调度器

编译器按 N 生成 p1..pN + index/gate/analyst/out，N > max_fan_in 时插入受信 gather 层；participant/analyst 节点不写 `max_tokens`，预算由 `RunBinding.limits` 承载。绑定调度器强制 `TruncationSummarizer`，聚合节点只调用受信 `BoundCollectHandler` 一次并跳过 merge/summarize；`out` 是唯一 terminal，只写安全摘要/确定性 ref。绑定图节点缺 binding、缺注册 handler 或自动 llm 聚合节点在计划校验期拒绝。

### Decision 4: 逐 run LLM 路由与受限执行

`RunBinding` 携带模型 key/provider/model/限额/工具/上下文 profile，不可含凭据/回调/路径；manager 通过注入的 `resolve_model(model_key)` 创建每个 run 的 LLM，`AgentLoop(manage_subagent_llm=False)` 不写共享 `manager.llm`。受限 loop 使用白名单工具（participant: 快照/证据读取；analyst: ReadPacket）、`read_only` mode ceiling、`runtime_tool_defaults=False`、无 spawn 工具、无默认记忆/技能/计划上下文、无工具重试；`set_mode` 迁移被拒并记录 capability_violation。`BoundLLMWrapper` 在每次真实调用前按最坏输入+输出预留图预算，失败/取消释放差额并执行 `max_calls`。

### Decision 5: 受限写点、读取强制与状态根

`StateStoreFactory(state_root)` 统一 workflow store、checkpoint、tool artifact、ledger、trace 与受保护原件 store，拒绝符号链接逃逸。受限 run 不写可恢复 checkpoint，`resume_subagent` 明确拒绝绑定 run；原始输出/完整 transcript/trace 仅落 `protected/deliberation/<wf>/`。restricted/binding 标记贯穿 session/run/scheduler 节点；`GetSubagentRun`/`InspectSubagentTranscript`/`GetWorkflow`/`ReadWorkflowResult`/ArtifactResolver/Web 只返回安全投影或拒绝；通用 artifact 读取对绑定 workflow 直接拒绝。必要报告/decision/成本/manifest 经不吞错 wrapper 写入；manifest 最后发布，root 失败只记 `root_missing`。

### Decision 6: 服务生命周期与成本对账

`DeliberationService.start()` 完成授权/编译/持久化/建图后在 supervisor 后台 task 中执行并立即返回 `DeliberationHandle`；`get` 在终态返回 `ReportHandle`；`cancel` 仅属主进程可请求并同步标记排队/pending 节点；service 自持单调批次截止，到期以 `cancelled: batch deadline` 取消未完成臂（报告完整性为 partial/insufficient，非 cancelled）。`finalize` 无模型重放 bundle、附加运行元数据，从 `CostLedger.entries()` 统计 `aggregation_llm_calls`、`phase==workflow_aggregation` 与运行窗口 `workflow_id=None` 条目；不为 0/存在未归因即 `accounting_incomplete` 并阻断 manifest。lease 过期或属主 pid 不存在判 orphaned/incomplete，不显示永久 running。

### Decision 7: 三入口共享服务与安全投影

CLI、Agent 工具、Web API/WS 均复用 `DeliberationService` 与 `views` 模块的脱敏有界投影：固定输出三个分母、actual accounting 统计、assertion_view 的 predicate/expected/scope/params/validation 与逐证据 relation/effective_relation/mapping_result。CLI 退出码 0/2/3/4/130；Agent 四工具仅主会话 depth 0 注册并在调用时重查部署/owner/上下文，普通与受限子 agent 不可见且直接调用被拒；Web 默认关闭，默认回环，非回环必须 token 鉴权与限流，所有接口按 workspace allowlist 与状态根隔离，提供并发上限与速率限制，不提供 approve/apply/merge 端点或按钮。

## Contract Clarifications (closeout)

以下澄清用于补齐设计评审发现的可实现契约（不改变 v8 基线的范围与排除项）：

- **Dissent**：Dissent 是 Conflict 的只读投影记录，每个非拒绝冲突的每一侧按稳定顺序生成一条 `dissent`；`dissent_ids` 指向该侧在冲突中的主张/来源保留，不共享核验或处置；独立单案主张不生成 Dissent，仍通过 `unmentioned_by_analyst`/Matter 保留。
- **DisplayGroup 撤销**：撤销是独立于 `delib.report`/`delib.decisions` 的追加式展示覆盖层（`delib.group_revocations` + `display_group_revoked` 事件），仅影响读取投影；CLI `deliberate revoke`、Web owner 路由与工具只读投影参数共用该覆盖层；跨 workspace 校验与取消/终态规则一致；`replay(bundle)` 保持原样不复原/不应用覆盖层；不提供 un-revoke 或 regroup。
- **Completeness 与必做检查**：在线运行时必做检查由快照 criteria 中声明 `check_id` 的项派生；缺 `check_id` 的硬约束不虚构检查器，报告显式展示 `0/0` 与限制说明；analyst 仅在配置 analyst lane 时 planned，合法空审阅需所有有效参与者均合法空且无 claims/options 且显式 `skip_allowed`；缺失必做检查/分析截断/新引用拒绝或预算跳过/未读 packet 页均产生 missing gap 并降为 `partial`。
- **并发与公平**：服务在共享 `state_root` 上通过 live lease 计数同时执行 `max_concurrent_deliberations` 与 `per_workspace_concurrency`，覆盖同进程 Web/Agent 工具与共享 state-root 的跨进程入口；不同 state_root 的部署需外部编排；共享 manager 的执行许可沿用既有 FIFO 队列，排队终止由批次截止兜底，不承诺绕过共享池的预留容量。
- **CLI 根权限**：CLI `--workspace`/`--state-root`/`--config` 是受信操作者本地入口；工具/Web 请求不可覆盖部署根；请求内 `input.bundle` 始终受 `input_roots` 限制。
- **Web 鉴权**：默认仅回环；非回环配置或实际绑定地址非回环、或反向代理 `Host`/`X-Forwarded-Host`/`X-Forwarded-For` 指示外部流量时强制 token 鉴权；token 来自 `auth_token_env`（常量时间比较），缺失/错误 fail-closed；WS 使用同一鉴权路径。
- **调用输出上限**：`per_call_output_tokens` 缺省 4096，支持时按调用传给 provider 并计入最坏预留与调用日志；manifest 记录有效 caps。
- **离线回放来源与信任边界（OQ3 / I2 从严）**：离线 `replay(bundle)` 默认按 `unverified` provenance 处理，不采信外部 bundle 自报的 `trusted_checker` / `verified_material` 观察；缺少可验证签名或 manifest 摘要链时（当前不实现自证式“假校验”），这些观察降级为 `user_supplied` 仅线索层级并清空 `issuer`，不得满足必需检查、不得产生 `verified_true`/`confirmed` 或 `must_fix`/`suggest_fix`；`offline_replay` 报告元数据与 Markdown 头部标注未核验来源、降级数量与限制。仅在线运行时 `finalize` 由宿主受控状态构造并重签观察的 bundle 可显式传 `observation_provenance=host_internal` 保留受信层级。未来若引入签名 manifest，需另立可验证格式与失败降级规则。离线库调用（ProfileSpec-only）同时校验 `decision_policy`/`profile_digest`/`checkers`（`check_id` 集合）/`max_links`/`max_group_members`/`exact_key_experiment`；字符串引用 `decision_policy` 必须显式传 `ResolvedProfile`，否则 fail-closed 拒绝；checker 版本/谓词 schema 的完整比对仅在 `ResolvedProfile` 路径执行（列为残余风险）。

### Residual Human Decisions（未在实现前停轮确认）

- 共享 ledger 的 `accounting_incomplete` 范围：收尾按推荐默认收窄为 deliberation 可归因条目（`session_id` 以 `workflow:<wf>` 开头，或窗口内 `phase == workflow_aggregation`），仍然阻断隐藏聚合/未归因调用；该默认是否维持仍需主人确认（v8 字面为窗口内任意 `workflow_id=None`）。
- `max_concurrent_deliberations` 是否按共享 state_root 全局执行（当前已用 live lease 全局执行）或仅进程内。
- 外部离线 `ReplayBundle` 溯源性：**已由主人于 2026-12-24 裁决 I2 从严并实现**。当前离线回放没有可验证签名/manifest 链，默认 fail-closed 将外部 bundle 自报的 `trusted_checker`/`verified_material` 观察降级为 `user_supplied` 仅线索层级（清空 issuer），不满足必需检查、不产生 `confirmed` 或 `must_fix`/`suggest_fix`，报告头部与 `offline_replay` 元数据标注未核验来源/`offline_replay` 限制；仅在线运行时宿主内部构造的 bundle 显式保留受信层级。不实现自证式摘要“假校验”。
- P1b 评估报告/外部 JSON Schema 冻结/真实模型对照实验未在本 worker 环境执行，是否需要人工 waiver。

## Pre-Implementation Review

- 设计依据：issue #357 v8 终稿（含 DeepSeek/MiniMax/GPT 审阅修订），核心决策已在 v8 §5.1/§5.2/§6/§9 固定。
- Resolved decisions: 纯核心无 IO/模型；`RunBinding` 与 `BoundCollectHandler` 为受信组合层契约；受限原件与报告分库；`out` 唯一 terminal；批次截止不依赖 `deadline_s`；三入口默认关闭且共享只读投影；profile 仅声明式且 `document_review` 为配置样例。
- Remaining risks: 实现面大、真实模型调用仅以 fake LLM 验证路由/隔离，真实 provider 差异需后续限额实验校准；**流程偏差**：实现前未在本 worker 会话内执行独立零记忆 grill/adversarial 与用户 Open Question 停轮，`reviews/grill-design.md`、`reviews/grill-adversarial.md` 是在实现收尾阶段依据 v8 终稿/design.md 与真实独立设计审阅整理的诚实证据（不冒充实现前记录），归档/合入前需要人工 waiver 或按仓库流程重新执行。

## Risks / Trade-offs

- [风险] 复用调度器改动面广可能回归普通 workflow。缓解：绑定路径以 `bound=True` 和显式 binding/handler 开关隔离，普通路径默认行为保持；基线回归测试全跑。
- [风险] 报告或成本审计漏归因会被误读为完成。缓解：manifest 最后发布、`aggregation_llm_calls`/`workflow_id=None` 从实际 ledger entries 计算，异常阻断并显式标 `accounting_incomplete`/`usage_unknown`。
- [风险] 受限 run 原文通过内存/envelope/artifact 泄露。缓解：受限写点统一脱敏，scheduler/manager 安全投影，通用读取拒绝，测试扫描非 protected 状态文件。
- [风险] 前端误提供审批/合并语义。缓解：APIs 无对应端点，前端无对应按钮/文案并用静态与行为测试断言。
- [风险] 多 workspace 共用显式 state_root 造成跨 workspace 读取。缓解：计划记录 workspace_root，Web 列表/详情/报告/证据/工作流/WS 均校验归属。

## Testing Strategy

- 纯核心：确定性/无 IO 探针、顺序/重复扰动、partial/insufficient/cancelled/单路/合法空审阅、断言准入与绑定错配、一次方向映射、证据分层与冲突、likely_false 安全、复合断言、少数派、分组撤销、遗漏清单、核心纯度和 profile 加载拒绝非法 YAML。
- Profile：code_review 各检查器（含受信测试/CI 导入与 stale）、根因分组正反例、solution_design 矩阵/无可行解/无独立备选/unknown 条件推荐/无 `prototype_run`、document_review 仅配置离线与服务运行。
- 运行时：动态 N 与层化、限额/部署上限/路径拒绝、成功/partial/insufficient/analyst 失败、逐 run 路由与 `manager.llm` 不变、受限工具/mode/白名单、无隐藏聚合、读取隔离与无 checkpoint、写失败/persistence/root_missing、批次截止、取消/非属主/orphaned、幂等 finalize、usage_missing、ledger 未归因。
- 入口：CLI list/dry-run/run/show/replay 与退出码；Agent 工具主会话注册/生命周期/分页/拒绝子 agent/默认关闭；Web API/WS 默认关闭、鉴权、限流、并发、workspace allowlist 与跨 workspace 隔离、无审批端点；前端 JS 语法/静态契约。
- 回归：修改区域既有测试与全量 pytest、OpenSpec validate、瘦项目规则 checker、benchmark smoke。
