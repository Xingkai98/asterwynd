## ADDED Requirements

### Requirement: 受限审议工具白名单与 mode ceiling

绑定审议的 participant loop SHALL 只能看到受控只读审议工具（ReadSnapshotObject/FindInSnapshot/ReadCriterion/ReadEvidenceRecord），analyst loop SHALL 只能看到 ReadPacket；loop SHALL 以 `read_only` 启动并设置 mode ceiling，`set_mode` 迁移到非只读 SHALL 被拒并记录 `capability_violation`，且不得新增工具或派生新子 run。

#### Scenario: 受限 loop 越权切换 mode

- **GIVEN** 一个已构造的受限 participant loop
- **WHEN** 尝试迁移到 PLAN 或 BUILD mode
- **THEN** 系统 SHALL 拒绝迁移并保持 `read_only`
- **AND** 工具白名单不增加任何工具

### Requirement: 审议 Agent 工具仅主会话可见且默认关闭

`RunDeliberation`/`GetDeliberation`/`ReadDeliberationReport`/`CancelDeliberation` SHALL 仅在部署显式启用且主会话 depth 0 装配处注册；普通/受限子 agent 注册表 SHALL NOT 包含它们，直接调用 SHALL 返回结构化拒绝；工具注册与调用 SHALL 重查部署开关与 owner 授权。

#### Scenario: 子 agent 直接调用审议工具

- **GIVEN** 执行上下文处于子 agent 深度或存在当前 run/workflow
- **WHEN** 直接调用任一审议工具
- **THEN** 系统 SHALL 返回 `deliberation_main_session_only` 拒绝
- **AND** 不启动任何审议或模型调用
