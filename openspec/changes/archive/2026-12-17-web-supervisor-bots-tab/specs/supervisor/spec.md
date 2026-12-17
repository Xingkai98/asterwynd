## ADDED Requirements

### Requirement: Thread 路由展示标记

Thread 元数据 SHALL 包含展示用 `route` 字段（取值 `fast` / `router` / 空串，缺省空串），用于前端 Bots Tab 展示该 Thread 最近一次 Worker 派发走的 Fast Path 还是 Slow Path Router：

- Slow Path Router 经 `DispatchWorker` 派发（`dispatch_worker_tool`）SHALL 在派发前将 Thread `route` 置为 `router` 并随 Thread metadata 持久化；
- Fast Path 命中已有 Thread 的派发（`_fast_action` 的 dispatch 分支，含 `thread_id` / `/thread <id>` / `@thread:<id>` / 规则路由）SHALL 将 Thread `route` 置为 `fast` 并持久化；
- `GET /api/supervisor/threads` 列表项与 `GET /api/supervisor/threads/{thread_id}` 的 `thread` 对象 SHALL 暴露 `route`；
- 旧 Thread 记录缺少 `route` 字段时 `from_dict` SHALL 读回空串；
- `route` SHALL 仅作展示，SHALL NOT 参与 Fast/Slow 决策、`(source, dedupe_key)` 去重、`actor_run_id` 抑制、预算或 Worker 调度语义。

#### Scenario: Slow Path 与 Fast Path 派发更新 route

- **GIVEN** `supervisor.enabled=true` 的确定性脚本 LLM 与一个 Bot
- **WHEN** 先以自由文本经 Slow Path Router 派发创建 Thread，再以同一 `thread_id` 提交第二条消息走 Fast Path
- **THEN** 第一次派发后该 Thread `route` SHALL 为 `router`
- **AND** 第二次派发后同一 Thread `route` SHALL 为 `fast`
- **AND** 两条消息的 `route` 身份字符串（`fast` / `router`）与既有 Fast/Slow 路由结果一致

#### Scenario: 旧 Thread 缺省兼容

- **GIVEN** 磁盘上的旧 Thread JSON 不包含 `route` 字段
- **WHEN** `Thread.from_dict` 或 `SupervisorStore.get_thread` 读取该记录
- **THEN** `route` SHALL 为空串，其余 metadata 与 RoomLog 行为不变
