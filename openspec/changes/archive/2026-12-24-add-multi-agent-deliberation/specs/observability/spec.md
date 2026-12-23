## ADDED Requirements

### Requirement: 审议事件、受限 trace 与 manifest 发布时序

系统 SHALL 在既有 workflow `events.jsonl` 追加 `deliberation.event.v1` 事件，至少覆盖 frozen、pass_validated/rejected、display_group_proposed/revoked、evidence_checked、conflict、decision、debate_skipped、report_ready/failed；受限 trace SHALL 仅落脱敏白名单字段；`delib.manifest` SHALL 最后原子发布并绑定 profile/spec/binding/input/schema/limits/participant↔node 映射、`aggregation_llm_calls` 与成本核算质量。

#### Scenario: 报告就绪事件独立于调度终态

- **GIVEN** workflow 调度完成并写出 workflow_terminal
- **WHEN** service 成功发布最终 manifest
- **THEN** events 日志 SHALL 追加独立的 `report_ready` 事件且 seq 晚于 workflow_terminal
- **AND** manifest 未发布时读取端 SHALL 将目录判为 incomplete
