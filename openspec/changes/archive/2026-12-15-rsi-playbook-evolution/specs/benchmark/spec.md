## ADDED Requirements

### Requirement: Benchmark runner can execute a selected task-id subset

`BenchmarkRunner.run_all` SHALL 支持可选的 `task_ids` 参数：当 `task_ids` 为 None 时 SHALL 保持现有行为（运行 tasks_dir 下全部可识别任务）；当提供集合时 SHALL 在现有排序后只加载并执行目录名属于该集合的任务；若集合包含不存在的 task id，SHALL 在开跑前抛 `ValueError` 并列出缺失 id；集合为空时 SHALL 合法产出 task_count 为 0 的 run metadata/artifacts。子集执行 SHALL 仍为每个任务写入既有 result/trace artifact，且不新增必填 metadata 字段。

#### Scenario: Default runs all tasks

- **GIVEN** tasks_dir 包含多个任务且 `task_ids=None`
- **WHEN** 调用 `run_all`
- **THEN** 所有可识别任务 SHALL 被执行
- **AND** 行为与改动前一致

#### Scenario: Filtered subset runs only selected tasks

- **GIVEN** tasks_dir 包含 task-a、task-b、task-c，`task_ids={"task-b"}`
- **WHEN** 调用 `run_all`
- **THEN** 只 SHALL 执行 task-b
- **AND** 返回的 RunMetadata task_count SHALL 为 1

#### Scenario: Unknown task ids fail before execution

- **GIVEN** `task_ids={"missing-task"}`
- **WHEN** 调用 `run_all`
- **THEN** 系统 SHALL 抛 `ValueError` 并列出缺失 id
- **AND** SHALL NOT 静默产出 0 任务成功结果

#### Scenario: Empty subset is legal

- **GIVEN** `task_ids=set()`
- **WHEN** 调用 `run_all`
- **THEN** 系统 SHALL 产出合法的 task_count 为 0 的 run metadata 与 summary
- **AND** SHALL NOT 抛错

### Requirement: Asterwynd benchmark runner supports explicit playbook injection

`AsterwyndRunner` SHALL 支持可选构造参数 `playbook` 与 `playbook_max_chars`；传入时 SHALL 将其传递给内部创建的 `AgentLoop` 以参与 system context 注入，未传入时 SHALL 保持既有行为与上下文不变。Playbook 不传给内部 `SubAgentManager`；`template` / `dynamic-replay` 工作流模式不经过该根 AgentLoop，Playbook 对这些模式无效（文档与测试注明）。

#### Scenario: Playbook passed to evaluation agent

- **GIVEN** 向 `AsterwyndRunner` 传入一个非空 Playbook
- **WHEN** runner 在默认 AgentLoop 路径执行任务
- **THEN** 内部 AgentLoop SHALL 收到该 Playbook
- **AND** LLM 请求的 system context SHALL 包含该 Playbook 文本

#### Scenario: No playbook keeps existing behavior

- **GIVEN** 构造 `AsterwyndRunner` 未传 playbook
- **WHEN** runner 执行任务
- **THEN** 内部 AgentLoop 的上下文 SHALL 与改动前一致
