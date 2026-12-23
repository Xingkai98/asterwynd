## ADDED Requirements

### Requirement: Deliberation Web API/WS 与前端标签页

系统 SHALL 提供 `GET/POST /api/deliberations`、详情、报告分页、证据、取消、展示分组撤销、安全 workflow 图（含 edges）与 `/ws/deliberations/{id}`，以及顶层 `Deliberation` 标签页；入口默认关闭，Web 默认回环，非回环暴露必须鉴权并限流，所有接口 SHALL 按 workspace allowlist 与状态根隔离并执行每 workspace 并发/速率限制；列表/详情/报告/证据/工作流/WS SHALL 只返回脱敏有界安全投影，不提供 approve/apply/merge 或自动改代码端点/按钮。

#### Scenario: 默认关闭与跨 workspace 拒绝

- **GIVEN** `deliberation.web.enabled=false` 或未授权 workspace
- **WHEN** 调用任一审议 API/WS
- **THEN** 系统 SHALL 返回结构化 `deliberation_web_disabled` 或 `workspace_not_allowed` 拒绝
- **AND** 非属主取消 SHALL 返回结构化 `not_owner`/`already_terminal`

#### Scenario: 前端展示断言与证据映射且无审批按钮

- **GIVEN** 一次已完成的审议
- **WHEN** 用户打开 Deliberation 标签页查看结论与证据
- **THEN** 前端 SHALL 展示 disposition 分栏、assertion 的 predicate/expected/scope/params 与逐证据 relation/effective_relation/mapping_result、冲突/少数派/trace/成本（含实际 `aggregation_llm_calls`）
- **AND** SHALL NOT 展示原始输出或 approve/merge 操作
- **AND** SHALL 展示 Matters、可撤销展示分组与进度阶段状态，并在 orphaned/incomplete 终态退出 WS
