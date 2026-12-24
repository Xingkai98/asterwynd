# Design Grilling: add-multi-agent-deliberation

> 说明：本 change 的设计基线为 issue #357 v8 终稿（`/tmp/issue357-design/asterwynd-issue357-design-final-v8.md`，已含 DeepSeek/MiniMax/GPT 独立复审记录）。实现按 v8 固定决策执行；本记录在收尾阶段整理，用于整理 v8 设计基线的固定决策与收尾独立设计审阅发现的待确认人工裁决项（见 Open Questions/User Confirmation 与 `grill-adversarial.md`），每条决策来源可回溯到 v8 设计、`design.md`。记录时点晚于实现开始，不代表实现前另行执行过独立 grill 会话。

## Confirmed Decisions

- **决策**：核心保持领域无关纯函数（`agent/deliberation/*.py` 不导入 runtime/profile/scheduler/web/LLM），profile 通过 YAML + 受信组件装配。 理由：保证离线回放无 IO/时钟/模型且可复用于后续应用。 来源：design.md Decision 1；v8 设计 §2.2/§4。
- **决策**：断言只采信注册谓词与快照内对象/revision/参数/scope 绑定；观察相对谓词 P 只做一次方向映射，证据按 source_tier 分层，低层相反证据降级 context，同层冲突 disputed，`likely_false` 永不进入 `verified_ignorable`。 理由：避免模型投票/参数字段覆盖对象绑定导致错位核验。 来源：design.md Decision 2；v8 设计 §4.3。
- **决策**：复用现有 workflow DSL/调度器，通过 `RunBinding`/`BoundCollectHandler` 显式绑定动态 N 路、层化 gather 与唯一 terminal `out`；聚合节点禁用 LLM summarizer，`aggregation_llm_calls == 0` 由实际 ledger 对账。 理由：不引入第二套运行协议，同时消除隐藏聚合与原文进入 root 的风险。 来源：design.md Decision 3；v8 设计 §5.1–§5.2。
- **决策**：逐 run LLM 路由，不写 `manager.llm`；受限 loop 使用只读 mode ceiling 与最小工具白名单（participant 快照读、analyst 仅 `ReadPacket`），`BoundLLMWrapper` 做调用计数、最坏预留与 per-call 输出上限且不修改共享 client。 理由：隔离跨 run 模型/预算并防止越权工具与共享状态污染。 来源：design.md Decision 4；v8 设计 §5.2–§5.3。
- **决策**：原件与报告分库，`StateStoreFactory` 统一定位状态根并拒绝符号链接逃逸；无模型 finalize 读取受保护原件、重放 bundle、重验 analyst 新引用、发布 manifest 最后且对实际落盘字节计算摘要；写失败返回 `persistence_error` 且不发布 manifest。 理由：满足审计可复现、发布时序与失败不假完成。 来源：design.md Decision 5–6；v8 设计 §9.1。
- **决策**：CLI、主会话专属 Agent 工具与默认关闭 Web API/WS/前端标签页共享同一 `DeliberationService` 与安全投影，展示三个分母与 DisplayGroup 撤销，不提供审批/合并/自动改代码操作。 理由：入口行为与权限边界一致，人工保留最终裁决。 来源：design.md Decision 7；v8 设计 §9.2–§10。

## Process Provenance

- 本 change 的实现开始于 v8 设计基线；实现前未在本 worker 会话内另行执行独立零记忆 grill 与用户 Open Question 停轮。
- 本记录在实现收尾阶段依据 issue #357 v8 终稿与 `design.md` 整理，**不是实现前 grill 的伪装或合规声明**；流程偏差需要人工 waiver 或按仓库流程重新执行。
- 每条决策的 `来源` 行可回溯到 v8 设计终稿与 `design.md`；收尾设计审阅提出的 OQ1–OQ3 中，OQ3 已由主人于 2026-12-24 裁决按 I2 从严（fail-closed 降级，见 `## User Confirmation`），OQ1/OQ2 与 Residual Human Decisions 尚待主人确认，见下文 Open Questions/User Confirmation。

## Open Questions

- 实现前设计追问无记录（未执行独立 grill 停轮）。
- 收尾独立设计审阅在 `reviews/grill-adversarial.md` 提出 OQ1/OQ2/OQ3（共享账本 `accounting_incomplete` 范围、并发上限作用域、离线 Bundle 溯源性）及 `design.md` Residual Human Decisions；其中 OQ3（离线 Bundle 溯源性）已由主人于 2026-12-24 裁决按 I2 从严（fail-closed 降级，见 `## User Confirmation`）；OQ1/OQ2 与 `design.md` 其余 Residual Human Decisions 尚待主人确认，不是已确认结论。每条的具体场景/选项见 `reviews/grill-adversarial.md`。

## User Confirmation

- 无实现前停轮确认记录；收尾设计审阅的 OQ1/OQ2 与 `design.md` 其余 Residual Human Decisions 尚未获得主人答复/确认（无确认时间）。归档/合入前需主人按具体场景裁决或给出明确 waiver。
- **Q3**: 用户答复：2026-12-24 主人选择 I2 从严——离线回放外部 bundle 自报 `trusted_checker`/`verified_material` 观察不得默认获得核验/正向处置资格，采用 fail-closed 降级为 `user_supplied` 仅线索层级并在报告标注未核验来源/`offline_replay` 限制；确认时间: 2026-12-24
