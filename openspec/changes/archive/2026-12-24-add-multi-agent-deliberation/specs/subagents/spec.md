## ADDED Requirements

### Requirement: 绑定运行配置与读取侧安全投影

系统 SHALL 提供仅由受信组合层构造的 `RunBinding`（禁止凭据/回调/任意路径）与 `BoundCollectHandler`；manager SHALL 按 binding 逐 run 解析模型并写入 run/session 记录，`manager.llm` SHALL 保持不变。带 binding/restricted 标记的 run 与 workflow SHALL 在通用读取通道（GetSubagentRun、InspectSubagentTranscript、GetWorkflow、ReadWorkflowResult、ArtifactResolver、Web）被拒绝或仅返回安全投影，`resume_subagent` SHALL 拒绝受限 run。

#### Scenario: 通用读取绑定 workflow 被拒

- **GIVEN** 已完成的审议 workflow 与受限 run
- **WHEN** 通过通用 `ReadWorkflowResult` / `ArtifactResolver` 读取其 artifact，或通过 `GetSubagentRun`/`InspectSubagentTranscript` 读取
- **THEN** 系统 SHALL 返回拒绝或状态/计数/安全摘要投影
- **AND** SHALL NOT 返回原始输出、transcript 或 protected ref

#### Scenario: spawn 桶与结构闸

- **GIVEN** 一个绑定图编译结果
- **WHEN** 调度器派发 run
- **THEN** workflow spawn 桶 SHALL 为 `2 × max_runs`，`max_runs` SHALL 与 `max_total_runs` 对齐，`max_depth` SHALL 按入口深度派生且不接受 0
