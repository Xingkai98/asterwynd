## ADDED Requirements

### Requirement: 审议路径权威与安全状态根

系统 SHALL 由部署/会话配置固定 `workspace`、`state_root`、`input_roots`、`profile_dir`；工具/Web 的配置路径与所有入口（含 CLI 请求文件内部）的 `input.bundle` 只接受相对 `input_roots` 的路径与更小限额，并 SHALL 拒绝绝对路径、`..`、URI、符号链接逃逸与请求覆盖部署字段；CLI `--config` 作为受信操作者本地入口可读取本地路径，但其嵌入的 `input.bundle` 仍受 `input_roots` 约束；CLI `--workspace` / `--state-root` 是受信操作者显式指定的根覆盖，工具/Web 请求仍不可设置。所有审议 artifact、checkpoint、ledger、trace、工具溢出与 protected 原件 SHALL 经 `StateStoreFactory(state_root)` 定位，写前检查父目录无符号链接且不越界。

#### Scenario: 路径穿越在模型调用前拒绝

- **GIVEN** 工具/Web 的 config 路径或任一入口请求内的 `input.bundle` 为 `../outside.json` 或绝对路径
- **WHEN** 工具/Web 解析配置或 service 编译/冻结输入
- **THEN** 系统 SHALL 返回结构化 `invalid_input_path` 且不调用模型、不创建运行产物

#### Scenario: 写盘失败不显示完成

- **GIVEN** 必要报告或 manifest 写入失败
- **WHEN** finalize 执行
- **THEN** service SHALL 返回 `persistence_error` 且 manifest 不发布
- **AND** 只读视图 SHALL 显示 incomplete 而非 completed
