## ADDED Requirements

### Requirement: Worker inbox 忙时排队（opt-in）与终态 listener

`SubAgentManager` SHALL 提供 opt-in 构造参数 `worker_inbox_enabled`（默认 `false`）与 `worker_inbox_max_size`（默认等于 `max_queued_runs`）。默认关闭时，同一 session 已有 active run 的 `run_subagent` SHALL 保持既有行为（抛 `RuntimeError("... already has an active run")`）。开启后，忙时 `run_subagent` SHALL NOT raise，而 SHALL 将任务写入该 subagent 的有界 inbox 并返回结构化结果：成功入队返回 `status="inbox_queued"`、`queued=true`、`active_run_id`、`inbox_item_id`、`inbox_position`（inbox 条目的 `source` 为 `inbox`）；inbox 满返回 `status="queue_full"` 与可读原因且不修改已有 inbox。manager SHALL 暴露 `enqueue_worker_inbox`、`drain_worker_inbox`、`drain_worker_inbox_for_run`、`inbox_items`、`inbox_size` 与已 drain 历史用于测试/观测，且子 agent loop 的 `inbox_drainer` SHALL 仅在 iteration 顶部 drain 当前 run 的 inbox。

`SubAgentManager` SHALL 提供 `add_run_listener(listener)`，在 run 进入任一终态（completed/failed/cancelled/budget_exceeded）时同步通知每个已注册 listener 至多一次（`_terminal_notified` 幂等）；listener 抛异常 SHALL 只记 warning 不影响 run 终态。既有并发/排队/深度许可证数值（max_active=5、max_queued_runs=20、max_depth=3）SHALL 保持不变。

#### Scenario: 忙时写 inbox 并在下一轮 drain

- **GIVEN** 开启 `worker_inbox_enabled` 的 manager 与一个运行中的 Worker run
- **WHEN** 对同一 subagent 再次 `run_subagent`
- **THEN** 调用 SHALL 返回 `status=inbox_queued`（不抛异常）且 inbox 有 1 条
- **AND** 运行中 loop 下一轮 iteration 顶部 drain 后，LLM 输入包含 `Message(role="user", source="inbox")`
- **AND** 终态后 inbox 为空

#### Scenario: inbox 满与默认关闭兼容

- **GIVEN** 开启 inbox 且 `worker_inbox_max_size=1`，或默认关闭 inbox
- **WHEN** 忙时先后提交两条/一条新任务
- **THEN** 开启时第二条 SHALL 返回 `status=queue_full` 且已有 inbox 不变
- **AND** 关闭时 `run_subagent` SHALL 仍抛 `RuntimeError` 保持旧行为

#### Scenario: 终态 listener 至多通知一次

- **GIVEN** 注册了一个终态 listener 的 manager
- **WHEN** 一个 run 完成（或失败/取消/超预算）并触发收尾
- **THEN** listener SHALL 恰好收到一次该 run 的终态通知
- **AND** listener 异常 SHALL NOT 改变 run 的终态状态
