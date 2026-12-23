## ADDED Requirements

### Requirement: deliberation 部署配置与模型允许清单

系统 SHALL 从 `asterwynd.yaml` 的 `deliberation.*` 读取 `tools.enabled`、`web.enabled/host/auth/并发/速率`、`input_roots`、`state_root`、`profile_dir`、`models` 允许清单与 `limits` 部署上限；配置解析 SHALL 拒绝未知字段、非法 provider/模型、重复 key 与越界上限；工具/Web 入口默认关闭。

#### Scenario: 未知 provider 在运行前拒绝

- **GIVEN** `deliberation.models` 包含不支持的 provider 或请求引用不在允许清单的 model_key
- **WHEN** 加载配置或编译审议
- **THEN** 系统 SHALL 在产生任何文件/模型调用前返回结构化配置错误
