## ADDED Requirements

### Requirement: 审议 CLI 子命令与退出码

系统 SHALL 提供 `asterwynd deliberate run|show|list-profiles|replay|revoke`；`run` 在显式启动前完成无写入位置检查并支持 `--dry-run` 零模型/零产物预览；`show` 读取落盘安全投影并固定展示三个分母与成本实际统计；退出码 SHALL 区分完整报告 0、输入/配置错误 2、partial 3、insufficient/持久化/核算/孤儿 4、取消 130，0 不代表审批通过。离线 `replay` SHALL 对外部 bundle 自报的 `trusted_checker`/`verified_material` 观察按未核验来源 fail-closed 降级为 `user_supplied` 仅线索层级（清空 `issuer`），不得据此满足必需检查或产生 `confirmed`/`must_fix`/`suggest_fix`，并在报告元数据/头部标注 `offline_replay` 与未核验 provenance 限制；仅在线运行时由宿主受控状态构造并重签观察的 bundle 保留受信层级。

#### Scenario: dry-run 不产生模型调用与产物

- **GIVEN** 用户运行 `asterwynd deliberate run --config review.yaml --dry-run`
- **WHEN** 预演完成
- **THEN** 输出 SHALL 包含每路解析模型/有效限额/总限额/派生公式/预计节点与费用
- **AND** SHALL NOT 调用 provider、发起检查或创建状态根产物

#### Scenario: 离线 replay 不发布为原运行

- **GIVEN** 一个冻结回放包
- **WHEN** 用户运行 `asterwynd deliberate replay --bundle pkg.json [--out report.json]`
- **THEN** 系统 SHALL 无模型、无网络重放并写出派生报告
- **AND** 不创建 workflow lease/manifest，不把结果伪装为原运行
- **AND** SHALL 先解析/校验收信 profile 的 extension schema 与 policy，再执行离线 replay
- **AND** SHALL 将外部 bundle 自报的 `trusted_checker`/`verified_material` 观察降级为 `user_supplied`（仅线索层级）且清空 `issuer`，不得据此满足必需检查或产生 `confirmed`/`must_fix`/`suggest_fix`
- **AND** 报告头部与 `offline_replay` 元数据 SHALL 标注来源未核验/`offline_replay` 限制与降级数量，不把外部自称受信当作线上核验资格
