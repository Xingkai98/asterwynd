## ADDED Requirements

### Requirement: 审议调用前预算预留与归因明细

系统 SHALL 在绑定审议的每次真实 LLM 调用前按非缓存输入估算与最大输出 token 做原子最坏预留，并在完成/取消/异常时释放差额；`CostLedger.record` SHALL 支持可选 `run_id`、`participant_id` 与 `usage_missing`，`CostLedger.entries()` SHALL 返回 cache/usage/estimated 明细供报告与 UI 实际统计。

#### Scenario: 调用取消释放预留

- **GIVEN** 一个受限 run 已为 LLM 调用预扣 tokens/cost
- **WHEN** 调用被取消或抛错
- **THEN** 未使用的预留 SHALL 被释放，预算账本不保留幽灵占用

#### Scenario: 缺 usage 显式标记

- **GIVEN** provider 返回响应但不返回 usage
- **WHEN** 受限 loop 记录成本
- **THEN** ledger SHALL 产生 `usage_missing=true` 条目，报告/manifest 标 `usage_unknown`
- **AND** 不得把缺失用量当作真实零用量静默完成

### Requirement: 零隐藏聚合与 accounting_incomplete 发布阻断

绑定图 SHALL 永不构造 `LLMSummarizer`，受信 collect 节点只调用无模型 handler 一次；报告与 manifest SHALL 从 ledger 实际条目统计 `aggregation_llm_calls`、`phase == workflow_aggregation` 条数与运行窗口 `workflow_id=None` 条数。任一非零或存在未归因条目 SHALL 判 `accounting_incomplete` 并阻断 manifest 发布。

#### Scenario: 隐藏汇聚调用阻断发布

- **GIVEN** 运行窗口内出现 `phase=workflow_aggregation` 或 `workflow_id=None` 的账本条目
- **WHEN** service 执行无模型 finalize
- **THEN** 必要报告仍按不完整标注写出，但 manifest SHALL NOT 发布
- **AND** `wait()` SHALL 返回结构化 `accounting_incomplete` 错误
