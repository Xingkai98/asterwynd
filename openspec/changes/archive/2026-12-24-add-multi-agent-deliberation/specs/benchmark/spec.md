## ADDED Requirements

### Requirement: 审议离线回放与普通任务单 Agent 回归

系统 SHALL 支持从冻结 ReplayBundle 无模型离线回放验证两应用 fixtures，并保持未显式启用审议时普通 benchmark/任务仍走单 Agent；benchmark smoke 验证 SHALL 继续通过。

#### Scenario: 普通任务不 fan-out

- **GIVEN** 未显式启用 deliberation 的普通任务或 benchmark task
- **WHEN** 执行任务
- **THEN** 系统 SHALL 使用既有单 Agent 路径，不创建审议 workflow 或额外模型调用
