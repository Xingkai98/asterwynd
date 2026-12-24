## 1. 规格与设计

- [x] 1.1 创建 OpenSpec change、proposal、design 与受影响 capability 的 spec delta。
- [x] 1.2 维护 `## Reference Implementation Research`（tier=full，记录调研依据与 design impact）。
- [x] 1.3 在 `docs/openspec-change-backlog.md` 登记 active change。
- [x] 1.4 同步 `openspec/specs/<capability>/spec.md` 的未归档 delta 与文档口径（归档时由 `/opsx:archive` 合并）。
- [x] 1.5 检查文档影响并更新 `docs/deliberation.md`、README/README_EN 与配置示例。

## 2. 纯核心与 Profile（P1a）

- [x] 2.1 实现严格解析/规范化/稳定 ID/anchors 与 `ReplayBundle` 契约。
- [x] 2.2 实现断言准入、证据分层/一次方向映射、冲突/少数派/待决/遗漏与决策投影/报告。
- [x] 2.3 实现 `code_review`、`solution_design` profile packs 与 `document_review` 仅配置样例。
- [x] 2.4 通过离线确定性、partial/insufficient/cancelled、绑定错配、likely_false、核心纯度与 profile 测试。
- [x] 2.5 运行离线核心/profile 测试（`tests/deliberation/test_core_replay.py`、`test_profiles_offline.py`）。

## 3. 最小运行时闭环（P1b）

- [x] 3.1 实现 `RunBinding` / `BoundCollectHandler` / 绑定图编译与校验（动态 N、层化 gather、唯一 `out`）。
- [x] 3.2 实现逐 run LLM 路由、受限 loop/工具白名单/mode ceiling、无隐藏聚合与预算预留。
- [x] 3.3 实现 `StateStoreFactory`、受限写点/恢复闸、读取侧安全投影/拒绝与原件分库。
- [x] 3.4 实现无模型 `finalize`、成本 entries 统计、manifest 最后发布与 `accounting_incomplete` 阻断。
- [x] 3.5 通过运行时隔离、批次截止、取消/leased/orphaned、写失败、usage_missing 与幂等测试。

## 4. 产品入口（P1c）

- [x] 4.1 实现 `DeliberationService` / `DeliberationSupervisor` 与共享视图投影。
- [x] 4.2 实现 CLI `deliberate run|show|list-profiles|replay|revoke` 与退出码。
- [x] 4.3 实现主会话专属 Agent 工具四件套与权限拒绝。
- [x] 4.4 实现 Web API/WS、workspace/鉴权/限流/并发边界与 `Deliberation` 前端标签页。
- [x] 4.5 通过 CLI、工具、Web API/WS 与前端静态/JS 测试。

## 5. 验证与审阅闭环

- [x] 5.1 运行新增测试套件与修改区域回归测试（`tests/deliberation` 107 passed；deliberation+config+subagent 1068 passed；全量 pytest 见 5.2）。
- [x] 5.2 运行全量 `uv run pytest -q`（本环境使用可用 Python 解释器：4824 passed / 12 skipped / 7 个既有环境失败——browser 2 + MCP 5，与本次改动无关；`tests/web_tests/test_deliberation_browser.py` 因 Playwright 未安装而 skip）。
- [x] 5.3 运行至少一个 benchmark smoke 验证普通任务单 Agent 路径（`asterwynd-readme-title` 单任务临时副本 + fake runner：1 passed；仓库自带完整任务集基线提交较旧，本环境未跑全量）。
- [x] 5.4 运行 OpenSpec strict validate（`validate --all --strict` 通过；归档后复跑）。
- [x] 5.5 运行瘦项目规则 checker（`scripts/check_openspec_artifacts.py --base-ref origin/master --require-base`；本环境离线以可用基线 `81658a5b` 运行）。
- [x] 5.6 运行独立零记忆 subagent 审阅闭环（≤5 轮）并记录 `reviews/building-review.md`（Round 1 CHANGES_REQUESTED→cdbe67d1；Round 2 CHANGES_REQUESTED→84b8327f；Round 3 CHANGES_REQUESTED→5eb304d6/f8266554；Round 4 CHANGES_REQUESTED→ed059ae2；Round 5 CHANGES_REQUESTED→24bb95f5/5d1593c4，Round 5 修复验证代码/证据批次 PASS；实现前 grill/人工裁决 gate 见报告）。
- [x] 5.7 归档 change 到 `openspec/changes/archive/2026-12-24-add-multi-agent-deliberation/`、从 backlog 移除、同步主 spec 并重建 witnessloop 形态三阶段 manifest。
- [ ] 5.8 (post-merge) 合入实现 PR 后关闭关联 issue #357。

## 6. PR #358 跟进修复（2026-12-24）

- [x] 6.1 修复 I1：受保护原件 JSON 结构化脱敏（含键位/敏感键名、多词引号值、YAML 列表/缩进/注释、重复键/非有限数/代理项安全回退）、`redaction_mode` 与 path+reason `redactions`、`output_hash` 绑定；补回归测试。
- [x] 6.2 修复 I2（从严）：离线 `replay` 外部 bundle 自报 `trusted_checker`/`verified_material` 观察降级为 `user_supplied` 仅线索层级（清空 issuer，不满足必需检查，不产生 `confirmed`/`must_fix`/`suggest_fix`），报告头与 `offline_replay` 元数据标注未核验来源与降级数量；ProfileSpec-only 校验 `decision_policy`/`profile_digest`/`checkers`/limits，字符串引用 `decision_policy` 需 `ResolvedProfile`（fail-closed）；在线 `finalize` 宿主内部 bundle 显式保留受信层级；同步 design/主 spec/README/README_EN/docs 的 OQ3 表述。
- [x] 6.3 运行受影响测试与真实 DeepSeek 输出 fixture 回归（本环境无真实模型 API 凭据，使用 fixture + fake runtime 验证 I1；I2 使用离线 fixture 覆盖）。
- [x] 6.4 独立零上下文 DeepSeek Flash max 审阅本轮改动（多轮 CHANGES_REQUESTED → 修复 → 最终验证 PASS），记录见 `reviews/building-review.md` Round 6。
- [x] 6.5 重绑三份 witnessloop manifest（归档目录名、base `81658a5b`）并复跑 witnessloop check、OpenSpec strict validate、瘦项目规则 checker 与相关测试。
