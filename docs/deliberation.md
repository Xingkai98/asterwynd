# 多 Agent 审议（Deliberation）使用与设计说明

> 需求来源：issue #357 v8 方案。本功能是**只读、零执行**的多模型审阅与方案设计辅助：它把独立意见、受信证据、冲突与待决事项整理为带来源和成本的可回放报告，**不自动修改代码、不评论/合并 PR、不替代人工审批**。

## 1. 定位与边界

- 普通任务不启用审议时仍保持单 Agent。只有通过 CLI、主会话 Agent 工具或 Web Deliberation 标签页显式发起，才按配置 fan-out（默认 2 路，N≥1 可配置）。
- Phase 1 只做离线/只读：输入为冻结快照（离线 bundle 或只读 git 对象/文本 bundle），`code_review` 与 `solution_design` 不执行仓库代码；`solution_design` 没有 `prototype_run` 能力，原型/可行性结论只能标 `likely` / `unsubstantiated` 并进入待验证清单。
- 明确不包含 Phase 2：定向 debate、现场沙箱执行、大规模召回优化、第三方 Python 插件、自动改代码/审批替代。

## 2. 三个入口（共享同一 `DeliberationService` 与落盘报告）

1. **CLI**
   - `asterwynd deliberate list-profiles [--app-config asterwynd.yaml]`
   - `asterwynd deliberate run --config review.yaml --dry-run`（零模型调用/零产物预览）
   - `asterwynd deliberate run --config review.yaml --workspace . --state-root /var/tmp/asterwynd-state`
   - `asterwynd deliberate show <wf_id> --view report|conclusions|conflicts|evidence|cost|trace|assertion [--format markdown]`
   - `asterwynd deliberate replay --bundle bundle.json [--profile-dir DIR] [--out derived-report.json]`（离线回放，不发布为原运行；先用受信 profile 校验 extension schema 与 policy；外部 bundle 自报的 `trusted_checker`/`verified_material` 观察按未核验来源 fail-closed 降级为 `user_supplied` 仅线索层级，不产生 `confirmed`/`must_fix`/`suggest_fix`，报告头部与 `offline_replay` 元数据标注来源未核验与降级数量）
   - `asterwynd deliberate revoke <wf_id> <group_id> [--reason ...]`（撤销可撤销展示分组，仅展示层；不改核验/结论/原件）
2. **Agent 工具（仅主会话 depth 0，默认关闭）**
   - `RunDeliberation`（inline/path 配置，支持 `dry_run`，非阻塞返回 `DeliberationHandle`）
   - `GetDeliberation`（状态/计数/归因元数据）
   - `ReadDeliberationReport`（分页 `view=report|conclusions|conflicts|evidence|cost|trace|assertion`，返回带不可信数据边界标记的脱敏投影；可选 `revoke_group_id` 只撤销展示分组）
   - `CancelDeliberation`（仅属主进程可取消；非属主/终态返回结构化 `not_owner` / `already_terminal`）
   - 普通/受限子 agent 的注册表不包含这些工具，直接调用返回 `deliberation_main_session_only` 拒绝。
3. **Web**
   - 顶层 `Deliberation` 标签页（深链 `/?tab=deliberation&id=<workflow_id>`）：列表、详情、Matter/议题、进度阶段条、disposition 分栏报告、断言卡、证据弹层、观点对比（含 DisplayGroup 撤销）、冲突/少数派、Trace、成本。
   - API：`GET/POST /api/deliberations`、`GET /api/deliberations/{id}`、`GET /api/deliberations/{id}/report?view=...`、`GET /api/deliberations/{id}/evidence/{evidence_id}`、`POST /api/deliberations/{id}/cancel`、`POST /api/deliberations/{id}/groups/{group_id}/revoke`（仅展示层撤销）、`GET /api/deliberations/{id}/workflow`、`WS /ws/deliberations/{id}`。
   - 默认关闭；默认仅回环，非回环暴露必须配置鉴权 token 与限流（实际 ASGI 绑定地址判定，非回环不能靠配置绕过鉴权）；按 workspace allowlist 隔离，并实施每 workspace 并发/速率限制。没有 approve/apply/merge 端点或按钮。

## 3. CLI 退出码

| 退出码 | 含义 |
|---|---|
| 0 | `complete` 报告或 dry-run/replay 成功（**不表示审批通过**） |
| 2 | 输入/配置/参数错误（结构化 `error_code`） |
| 3 | `partial`（有有效原件但缺项/分析失败/必做检查缺口） |
| 4 | `insufficient`、持久化失败、`accounting_incomplete`、orphaned/incomplete、内部错误 |
| 130 | 用户取消 |

## 4. 配置

部署/会话侧固定 `deliberation.*`（见 `configs/deliberation/deployment.example.yaml`）：`tools.enabled`（部署开关）、`tools.require_owner_enable` / `tools.owner_enable_env`（会话/主人显式启用开关，默认环境变量 `ASTERWYND_DELIBERATION_OWNER_ENABLED=1`）、`web.*`、`input_roots`、`state_root`、`profile_dir`、`models` 允许清单、`limits` 部署上限。请求配置只接受 `profile`、`input`、`participants`、`analyst`、`limits`、`debate`（Phase 1 必须 `enabled: false`），不可覆盖部署字段。`auth_required_on_non_loopback` 在非回环绑定下恒为强制开启（显式设 false 会被配置校验拒绝）。
- `limits.max_concurrent_deliberations` 与 `web.per_workspace_concurrency` 由服务通过共享 state_root 的 live lease 跨服务/入口（同进程 Web/Agent 工具及共享 state_root 的跨进程）联合约束；不同 state_root 的部署仍需外部编排遵守上限。

模型只能通过 `deliberation.models` 的 `key` 指定（如 `M_A`/`M_B`/`M_C`），未知 provider/模型在产生任何文件或调用前拒绝；`family` 未知写 `unknown`，同族相关性在报告披露。

示例（自包含 dry-run 无需 API Key 或模型调用）：
- `configs/deliberation/deployment.example.yaml`：部署配置最小示例（`input_roots: ./inputs`）
- `configs/deliberation/code-review.example.yaml`：2 路 `code_review`
- `configs/deliberation/solution-design.example.yaml`：2 路 `solution_design`
- `configs/deliberation/inputs/pr-42.json` / `issue-357.json`：上述请求对应的脱敏演示输入 fixture
- `configs/deliberation/profiles/document_review.yaml`：第三应用配置样例（设置 `profile_dir: configs/deliberation/profiles` 后可通过通用 + 配置运行，不修改核心）

```bash
uv run asterwynd deliberate run --config configs/deliberation/code-review.example.yaml \
  --app-config configs/deliberation/deployment.example.yaml --workspace . --dry-run
uv run asterwynd deliberate run --config configs/deliberation/solution-design.example.yaml \
  --app-config configs/deliberation/deployment.example.yaml --workspace . --dry-run
```

运行请求示例（`review.yaml`）：

```yaml
profile: {id: code_review, version: "1.0.0"}
input: {kind: pr_snapshot, bundle: prs/pr-42.json}
participants:
  - {id: p1, role: correctness, model_key: M_A, focus: [correctness, error_paths, acceptance]}
  - {id: p2, role: regression,  model_key: M_B, focus: [security, regression_tests, maintainability]}
analyst: {id: a1, role: critic, model_key: M_C}
limits: {max_total_cost_usd: 10.0, max_active: 2, max_queued_runs: 0, max_wall_time_s: 3600}
debate: {enabled: false}
```

> 说明（2026-12-24）：为充分运行真实模型端到端测试，profile 默认与示例配置暂用宽松值（`max_calls=50`、`per_call_output_tokens=32768`、`max_tokens=1000000`、`max_time_s=600`），部署/请求的 wall time 与总 token 上限同步放大；真实 DeepSeek 跑通后应按典型调用量回收校准。

## 5. 报告与证据口径

- **三个分母**固定展示：预期参与者 / 实际有效原件 / 检查覆盖（必做检查）。调度 `workflow_status` 与领域 `completeness`（`complete|partial|insufficient|cancelled`）分开。
- **断言视图**：`assertion_id`、`predicate`、`expected`、`scope`、脱敏 `params`、`validation`、逐条证据 `source_tier` / 原始 `relation` / `effective_relation` / `mapping_result`、`verification`、`gap_reasons`、`verification_next`。方向相对断言谓词 P 只映射一次，`stance` 不翻转；`likely_false` 不会进入 `verified_ignorable`。
- **Matter / DisplayGroup**：运行时会调用 profile 声明的分组策略生成 `host_groups`（如 `code_review` 同机制/后果的展示分组），仅影响展示和阅读顺序，可经 CLI/Web/工具撤销；不共享核验、来源、少数派或处置；未被 analyst 引用的有效项仍列 `unmentioned_by_analyst`。
- **analyst 复核与覆盖**：analyst 输出中的 `evidence_requests` 经宿主用同一断言绑定/检查器路径重验并重签观察；`ReadPacket` 记录已读页并写入 `delib.index.after`，未读页/`omitted_ids`/裁剪对象计入 analyst coverage 并在截断时降级完整性；host groups 不掩盖未提及项。
- **manifest 审计**：`artifacts` 摘要按实际落盘字节计算，`cost`/`attribution` 各自摘要，`delib.analysis`/`delib.trace` 在可用时纳入；`commit_sha` 取 Asterwynd 源仓的 git HEAD（或 `ASTERWYND_COMMIT_SHA`，不取目标 workspace HEAD）；事件覆盖 frozen、pass_validated/rejected（基于解析/校验后的有效原件）、display_group_proposed/revoked、debate_skipped、report_ready/failed。
- **成本**：`aggregation_llm_calls`、`phase == workflow_aggregation` 条数、`workflow_id == None` 条数从 `CostLedger.entries()` 实际统计；`accounting_incomplete` / `usage_unknown` / `estimated` 显式标注；隐藏聚合及归属本次审议的未归因条目（`session_id` 以 `workflow:<wf>` 开头或窗口内 `phase == workflow_aggregation`）会阻断 manifest 发布，共享 ledger 中其他主会话/会话调用不误伤。
- **原件与报告分库**：participant 原始输出、完整 transcript/trace 只落 `state_root/protected/deliberation/<workflow_id>/`；通用 artifact/子 agent/工作流读取通道对绑定对象拒绝或只返回安全投影。受保护原件脱敏对 JSON 输出先解析结构再逐值脱敏（保留结构/引号，记录 `redaction_mode` 与 path+reason `redactions`），非 JSON 才回退文本脱敏；`output_hash` 对应实际落盘的脱敏后内容。
- **离线回放来源边界**：离线 `replay` 没有可验证的签名/manifest 溯源链，不实现自证式“假校验”；外部 bundle 自报的 `trusted_checker`/`verified_material` 观察默认降级为 `user_supplied` 线索层级并清空 `issuer`，不能通过必需检查，也不能产生 `verified_true`/`confirmed` 或 `must_fix`/`suggest_fix`。只有在线运行时 `finalize` 由宿主受控状态构造并重签观察的 bundle 才显式使用 host-internal provenance 保留受信层级。外部自称受信不获得线上核验资格。

## 6. 状态与生命周期

- `StateStoreFactory(state_root)` 统一管理 workflow 结果/事件、checkpoint、tool artifact、ledger、trace 与 protected store；写前拒绝符号链接穿越。
- 目录状态：`delib.manifest` 已发布为终态；无 manifest 但已有报告/decisions 或失败 lease 为 `incomplete`（含 `accounting_incomplete`/`persistence_error`）；无报告的过期 lease 或属主 pid 不存在为 `orphaned`；WS 在 `terminal`/`published`/`orphaned`/`incomplete` 终态退出。
- `start()` 非阻塞返回 `DeliberationHandle`；`wait()` 等终态返回 `ReportHandle`；批次截止到期将未完成臂标为 `cancelled: batch deadline`，结果按覆盖判 `partial`/`insufficient`。
- 必要件（`delib.report` / `delib.manifest` / `delib.decisions` / `delib.index` / 成本归因等）写失败或缺失返回 `persistence_error`，不发布 manifest、不静默显示完成；`delib.index` 缺失在 `cancelled` / `batch_deadline` / `budget_exceeded` 停因下豁免 manifest 阻断并在核算状态标注 `index_missing`；root 属非必要审计件，写失败记 `root_missing` 诊断。

## 7. 测试

```bash
uv run pytest tests/deliberation -q
uv run pytest tests/deliberation/test_p1_hardening.py -q
uv run pytest -q
npx --yes @fission-ai/openspec@1.4.1 validate --all --strict
uv run python scripts/check_openspec_artifacts.py --base-ref origin/master --require-base
```

实现范围与验收矩阵见 `openspec/changes/add-multi-agent-deliberation/` 与 issue #357 v8 设计。
