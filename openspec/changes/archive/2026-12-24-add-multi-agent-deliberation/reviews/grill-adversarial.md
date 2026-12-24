# Design Adversarial Review: add-multi-agent-deliberation

> **审阅者**：独立零记忆设计审阅者（subagent `a1e3fa98d717dc059`，只读审阅 change 文档与 v8 设计基线，不读实现作者上下文）。
> **审阅对象**：`openspec/changes/add-multi-agent-deliberation/` 的 `proposal.md`、`design.md`、`tasks.md` 与 `specs/*/spec.md`，对照 `/tmp/issue357-design/asterwynd-issue357-design-final-v8.md` 与 v8 改动清单。
> **模式与来源时点**：本 change 为 `feature`、`research_tier: full`。**重要流程偏差**：本审阅在实现完成后的收尾阶段执行，不是实现前的设计 adversarial 轮；`reviews/grill-design.md` 亦为收尾阶段依据 v8 终稿整理的决策记录。本文件不把实现前缺失的 grill/adversarial/用户停轮伪装成已完成的合规证据；归档/合入前需要人工 waiver 或按仓库流程重新执行。实现代码审阅与修复轮次见 `reviews/building-review.md`（在实现审阅闭环完成后生成）。

## 本轮判定（verdict）

**CHANGES_REQUESTED（设计文档契约层）**：v8 基线整体完整，但设计评审发现 1 项共享账本 `accounting_incomplete` 契约冲突（BLOCKER 设计问题）、若干契约缺口（Dissent、DisplayGroup 撤销、completeness/必做检查、离线 bundle 溯源、并发公平、CLI 根权限、反向代理鉴权、P1b 验收门）以及 3 项需主人裁决的问题；其中已在 `design.md` 的 Contract Clarifications / Residual Human Decisions 与实现中补齐或显式登记的项目见下。**不声称设计闭环已 PASS**。

### 设计发现与收尾处置

| id | severity | 锚点 | 设计问题 | 收尾处置 |
|----|----------|------|----------|----------|
| DESIGN-B1 | BLOCKER | v8 §9.2/§5.2/§10.2；`cost-governance/spec.md` | 共享 ledger 下任意窗口内 `workflow_id=None` 均触发 `accounting_incomplete`，与主会话非阻塞调用/并发会话冲突 | 收尾按推荐默认改为来源关联（`session_id` prefix 或窗口内 `phase == workflow_aggregation`），仍阻断隐藏聚合；是否维持此默认列入 OQ1 待主人确认 |
| DESIGN-I1 | IMPORTANT | v8 §3.3；`multi-agent-collaboration/spec.md` | `Dissent` 缺 schema/派生/稳定 ID 规则 | `design.md` Contract Clarifications 明确其为 Conflict 侧的只读投影、稳定顺序与单案处理 |
| DESIGN-I2 | IMPORTANT | v8 §9.2；`cli/spec.md`、`web-ui/spec.md` | DisplayGroup 撤销/CLI revoke 缺设计契约与授权/幂等/重放语义 | `design.md` 明确追加式覆盖层、授权/跨 workspace/幂等/replay 语义；更新 proposal CLI 列表 |
| DESIGN-I3 | IMPORTANT | v8 §3.3/§4；`multi-agent-collaboration/spec.md` | completeness/coverage 派生规则未写清 | `design.md` 明确 required checks/analyst planned/合法空审阅/0/0 与降级规则 |
| DESIGN-I4 | IMPORTANT | v8 §4.3/§9.1；`cli/spec.md` | 离线导入 ReplayBundle 的 `trusted_checker` 溯源缺失 | 登记为 OQ3；2026-12-24 主人裁决 I2 从严并按 fail-closed 修复：离线外部 bundle 自报 `trusted_checker`/`verified_material` 观察降级为 `user_supplied` 仅线索层级（清空 issuer，不产生 confirmed/must_fix/suggest_fix），报告标注未核验来源/`offline_replay`；仅在线运行时宿主内部 bundle 保留受信层级 |
| DESIGN-I5 | IMPORTANT | v8 §5.2#6/§5.3 | 并发公平/跨进程 deployment cap 未定义 | 实现层使用共享 state_root live lease 同时约束 deployment/per-workspace；`design.md` 写明公平与跨 state_root 边界；全局/进程内语义见 OQ2 |
| DESIGN-I6 | IMPORTANT | v8 §1/§10；`workspace-safety/spec.md` | CLI `--workspace/--state-root` 覆盖权限与“部署固定”表述冲突 | `workspace-safety/spec.md` 与 `design.md` 明确 CLI 受信根覆盖、工具/Web 不可覆盖、请求内 bundle 受限 |
| DESIGN-I7 | IMPORTANT | v8 §10.3；`web/deliberation.py` | 回环反向代理可绕过非回环鉴权；token/WS 契约缺失 | 实现增加 Host/X-Forwarded-Host/X-Forwarded-For 外部流量检测强制 token；`design.md` 记录 token/fail-closed/WS 契约 |
| DESIGN-I8 | IMPORTANT | v8 §11/§12.2/§12.3；`tasks.md` | P1b 评估报告/外部 Schema 冻结/2×2 实验未落入任务与证据 | 登记 `design.md` Residual Human Decisions（需 owner waiver 或后续补充）；不在本 worker 环境伪造真实模型实验 |
| DESIGN-M1 | MINOR | v8 §5.3；cost-governance | `per_call_output_tokens` 缺省/传递未契约化 | `design.md` 记录缺省 4096、provider per-call 传递与最坏预留/日志/manifest |
| DESIGN-M2 | MINOR | v8 §4.3 | 同步 checker 超时/取消未规定 | 保留实现边界说明；作为后续硬化项记录（未在本轮新增超时框架） |
| DESIGN-M3 | MINOR | v8 §3.3；policy | DecisionPolicy 条件 DSL 边界未文档化 | 作为后续 profile 扩展文档项；`document_review` 仅配置路径已测试 |

### 需用户裁决的 Open Questions（未确认）

- **OQ1（账本严格性）**：共享 ledger 下 `accounting_incomplete` 是按当前 v8 字面“运行窗口内任意 `workflow_id=None` 条目阻断”，还是收窄为 deliberation 来源关联调用？示例：主会话启动审议后立即发起一次普通 LLM 调用，按字面会使该次审议 manifest 发布被阻断。推荐收窄并保留隐藏聚合注入测试，但需主人裁决。
- **OQ2（并发上限范围）**：`max_concurrent_deliberations` 是仅进程内还是共享 `state_root` 全局？**具体场景**：部署配置 `limits.max_concurrent_deliberations: 2`、共享 `state_root=/var/tmp/state`，Web 进程 A 正在跑 2 个审议（workflow `wf_a1`/`wf_a2`），操作者在终端执行 `asterwynd deliberate run --config review.yaml --workspace . --state-root /var/tmp/state --workflow-id wf_cli`。选项 A（进程内）会允许 `wf_cli` 启动（总活跃 3 个，超出配置字面上限）；选项 B（共享 state_root 全局）返回 `max_concurrent_deliberations_exceeded` 并保持总活跃 ≤2。当前按选项 B 用 live lease + 文件锁执行；不同 `state_root` 的部署仍需外部编排。需主人确认是否维持全局语义。
- **OQ3（离线 bundle 溯源性）**：外部提供的 `ReplayBundle` 是否必须携带可验证 manifest/签名，否则降级自报 `trusted_checker` 观察？**具体场景**：同事交付 `bundle.json`，其中含一条 claim 与一条 `Observation{source_tier:"trusted_checker", status:"ok", strength:"direct", relation:"supports", checker_version:"1.0.0"}`，但没有任何 manifest/签名；执行者运行 `asterwynd deliberate replay --bundle bundle.json --out report.json`。选项 A（受信操作者输入）按现有 profile/policy 校验后输出 `verified_true/confirmed` 并附 `offline_replay` 标记；选项 B（溯源必需）因缺少可验证 manifest/签名把该观察降为 `user_supplied`/context 或拒绝 `confirmed` 渲染。当前按选项 A；需主人确认是否收紧为 B。**2026-12-24 主人裁决：I2 从严（采用 B 的 fail-closed 降级，不实现自证式“假校验”）；已实现并补充回归测试，OQ3 关闭；OQ1/OQ2 仍待主人确认。**

### 设计决策核实（A，可由 v8/变更文档判定）

- P2 明确排除（定向 debate、现场沙箱/`prototype_run`、大规模召回优化、第三方 Python 插件、自动改代码/PR/审批替代）。
- `stance` 不二次翻转，方向仅相对谓词 P 映射一次；`likely_false` 永不进入 `verified_ignorable`。
- Matter 为核心单位，DisplayGroup 仅展示、可撤销、不共享核验/处置。
- 证据先 applicability 后按 `trusted_checker > verified_material > user_supplied > model_claim` 分层；低层反证降 context，同层未决 disputed。
- 普通任务不 fan-out；工具/Web 入口默认关闭，非回环必须鉴权与限流。
- 稳定 ID 与离线回放顺序无关；零有效原件为 `insufficient` 且无肯定结论/推荐。

## 流程溯源

- 实现代码与文档在 `d27e8e4b` 起进入实现轮；本设计审阅由独立零记忆 subagent 在收尾阶段执行，记录时点晚于实现，`reviews/grill-design.md`/`reviews/grill-adversarial.md` 不冒充实现前证据。
- 对缺失的实现前 grill/adversarial 与用户 Open Question 停轮，需在合入/归档前取得人工 waiver 或按仓库流程重跑；不得将此文档作为自动豁免。
- 2026-12-24 后续更新：主人就 PR #358 跟进裁决 I2/OQ3 从严（见上文 OQ3 追加说明）；实现采用离线回放 fail-closed 降级（外部自报 `trusted_checker`/`verified_material` → `user_supplied`，报告标注未核验来源/`offline_replay`；不实现自证式签名校验），并同步更新 `design.md`、主 spec、README/README_EN 与 `docs/deliberation.md`。
