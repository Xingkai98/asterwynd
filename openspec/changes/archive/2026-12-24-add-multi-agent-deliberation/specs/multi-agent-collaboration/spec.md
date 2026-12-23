## ADDED Requirements

### Requirement: 通用多 Agent 审议核心与来源可追溯

系统 SHALL 提供领域无关的纯核心 `replay(bundle) -> DecisionSet` 与 `render(decisions, policy) -> Report`，使用固定快照、严格契约、稳定 ID、来源身份与结构锚点；Matter 组织议题，DisplayGroup 可撤销且不共享核验，Conflict/Dissent 保留双方，结论保留 claim → source/raw_ref 追溯。核心 SHALL NOT 读取时钟、文件、网络、存储或模型。

#### Scenario: 同一输入回放结果确定

- **GIVEN** 一个冻结的 ReplayBundle（快照、预期参与者、passes、observations、可选 analysis、policy）
- **WHEN** 在不同时刻/进程重复调用 `replay` 与 `render`，并扰动 pass/claim/observation 顺序或重复投递
- **THEN** 稳定 ID、结论、冲突、待决与报告内容 SHALL 保持一致

#### Scenario: 零有效原件只给诊断

- **GIVEN** 预期参与者都没有有效独立原件
- **WHEN** 核心完成覆盖判定
- **THEN** 报告 completeness SHALL 为 `insufficient`
- **AND** SHALL NOT 生成肯定结论或推荐

### Requirement: 断言准入、方向映射与证据分层

系统 SHALL 只采信注册谓词与合法断言；断言对象不在主张对象集合、revision 不符、参数/范围不合法或检查请求改写断言时 SHALL 标 `assertion_invalid` / `assertion_binding_mismatch` 并隔离该断言，保留合法兄弟项。宿主 SHALL 按证据分层结算，将低层相反证据降级为 context、同层直接冲突标 disputed，并相对谓词 P 做一次方向映射；`stance` 不翻转方向，`likely_false` 不得标为已证伪或进入 `verified_ignorable`。

#### Scenario: 断言绑定错配不采信旧观察

- **GIVEN** 一条主张的断言指向另一个合法但不属于该主张的对象
- **WHEN** 宿主执行断言准入
- **THEN** 该断言 SHALL 为 `assertion_invalid`，原因包含 `assertion_binding_mismatch`
- **AND** 不生成 CheckSpec、不采信任何观察，合法兄弟断言仍可结算

#### Scenario: 高层直接证据压过低层相反证据

- **GIVEN** 同一有效断言存在 trusted_checker 直接支持和 verified_material 直接反驳
- **WHEN** 宿主结算证据
- **THEN** 有效关系 SHALL 取高层证据，低层观察的原始 relation 保留但 effective_relation 为 `context`
- **AND** 不自动变成 disputed

### Requirement: 两个首批 profile 与配置样例

系统 SHALL 提供 `code_review` 与 `solution_design` 内置 profile 以及只靠配置 + 通用检查器运行的 `document_review` 样例；profile 从受信目录显式加载，拒绝重复键、未知字段、内置覆盖与未注册能力；`solution_design` 一期 SHALL NOT 提供 `prototype_run`。

#### Scenario: 第三样例无需核心改动

- **GIVEN** 仅加载 `document_review` profile 配置与通用 `exact_excerpt`/`criteria_read` 检查器
- **WHEN** 使用 text bundle 运行离线/服务流程
- **THEN** 系统 SHALL 生成有效报告，核心 SHALL NOT 包含该 profile 的名称或领域分支
