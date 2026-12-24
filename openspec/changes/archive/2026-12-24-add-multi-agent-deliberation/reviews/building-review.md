# Building Review — add-multi-agent-deliberation

## Reviewer & Scope

- **作者/实现 worker**：Orca worker session `orca_session_id:f2cf0871-5c56-419a-98b2-2449896c415e`（task `task_b42929d7638d`，dispatch `ctx_dd7ccb5a79dc`）。
- **审阅者**：每轮独立零记忆 subagent（与实现上下文隔离，只读审阅 change 文档、v8 设计基线与仓库代码/测试）：
  - Round 1–2 独立审阅记录见历史审阅轮次与 `reviews/grill-adversarial.md` 的流程说明；
  - Round 3 subagent `aef121f8e85648cd4`；Round 4 subagent `af543424b3034afd5`；Round 5 subagent `a73a4392314f57e29`；
  - 设计对抗审阅（收尾独立设计审阅，非实现前）subagent `a1e3fa98d717dc059`，见 `reviews/grill-adversarial.md`。
- **基线/版本**：设计基线为 issue #357 v8 终稿；代码基线 `81658a5b`。审阅头：`d27e8e4b`（R1）、`cdbe67d1`（R2）、`84b8327f`（R3）、`5eb304d6`/`f8266554`（R4）、`ed059ae2`（R5 开批）。
- **审阅方法**：只读代码审阅 + 定向 pytest/探针复现；逐条验证断言绑定、证据分层、受限隔离、预算/并发、持久化/manifest、三入口权限/投影/前端与回归测试；不实现 v8 排除的 P2。

## Verdict

**PASS（Round 5 最终修复验证：代码/证据批次闭环）**

Round 5 最终修复验证（head `5d1593c4`）确认：所有代码批次项（B1/P1 evidence/I1–I3/M1–M4/N1–N2）已修复并验证；随后发现的低风险边界（`session_id` 前缀碰撞、锁文件位置）也在 `5d1593c4` 修复并复验。

**独立于代码审阅的人工/流程 gate（未由 worker 伪造）**：本 change 未在实现前执行独立零记忆 grill/adversarial 与用户 Open Question 停轮；`reviews/grill-design.md` 与 `reviews/grill-adversarial.md` 为收尾阶段诚实记录，不冒充实现前证据。收尾设计审阅提出的 OQ3 已由主人于 2026-12-24 裁决按 I2 从严并修复；OQ1/OQ2 与 `design.md` 的其余 Residual Human Decisions 尚待主人明确裁决/waiver；按仓库流程在归档/合入前需要主人处理。代码/证据批次 PASS 不等同于人工流程 gate 已满足。

## Review Rounds

| Round | Reviewed head | Reviewer verdict | Main findings | Resolution |
|---|---|---|---|---|
| 1 | `d27e8e4b` | CHANGES_REQUESTED | 10 BLOCKER + 8 IMPORTANT：checker 参数/绑定错位、diff 旧侧/删除误判、受信导入、required_checks、render likely_false、analyst 门控、持久化吞错、共享 LLM/预算、Web 鉴权/workspace、证据/任务虚报等 | `cdbe67d1` + `test_p1_hardening.py` |
| 2 | `cdbe67d1` | CHANGES_REQUESTED | 多个 Round 1 阻塞类仍可复现 + 新引入 Web 非回环认证绕过；criterion 绑定、diff 解析、导入位置、required checks、analyst 截断/重验、持久化传播、受限写/扫描、Workspace 拒绝等 | `84b8327f` + `test_round2_hardening.py` |
| 3 | `84b8327f` | CHANGES_REQUESTED | 1 BLOCKER（局部对象引用绕过 path/span 绑定）+ 8 IMPORTANT + 6 MINOR + 2 NIT（Markdown 注入、reader 空文本、WS 实时进度、owner gate、analyst 截断、commit SHA、并发、Get 工具边界等） | `5eb304d6`/`f8266554` + `test_round3_hardening.py` |
| 4 | `f8266554` | CHANGES_REQUESTED | 1 BLOCKER（实现前 grill 证据缺失/回填/虚假引用）+ 4 IMPORTANT（跨入口并发、标记伪造、旧侧 test_report、受保护事件）+ 3 MINOR + 4 NIT | `ed059ae2`：代码/事件修复、设计审阅记录诚实重写、流程偏差登记；后续 Round 5 复验 |
| 5 | `ed059ae2` | CHANGES_REQUESTED → 修复验证 **PASS** | 开批：B1 共享账本 accounting、P1 证据矛盾/流程 gate、I1 跨进程锁原子性、I2 标记转义膨胀、I3 真实 budget_exceeded 检测、M1–M4 前端/代理/lease；`24bb95f5`/`5d1593c4` 全修并复验 | Round 5 最终验证：**PASS（代码/证据批次）**；人工/流程 gate 单列 |

## Round 5 Batch Verification（最终修复验证）

- **B1 共享账本 `accounting_incomplete` — RESOLVED**：`compute_accounting` 只对 deliberation 可归因未归因条目（`session_id == workflow:<wf>` 或 `workflow:<wf>:...`，或窗口内 `phase == workflow_aggregation`）阻断，普通主会话/会话调用不误伤，隐藏聚合仍阻断；`tests/deliberation/test_round5_hardening.py` 验证前缀精确匹配（`wf_1` vs `wf_10` 不碰撞）。
- **P1 流程/设计证据 — 记录诚实但人工 gate 未满足**：`grill-design.md` 移除“无未决 Open Question”虚假表述，Open Questions/User Confirmation 明示 OQ1/OQ2 与其余 Residual Human Decisions 未确认（OQ3 已由主人于 2026-12-24 裁决按 I2 从严并修复）；`grill-adversarial.md` 为收尾独立设计审阅并给出 OQ2/OQ3 具体场景；`design.md` 登记残余人工裁决。**实现前 grill/adversarial 与用户停轮缺失是独立人工/流程 gate，需主人 waiver/裁决。**
- **I1 跨进程并发 — RESOLVED**：非 dry-run `start` 持有进程 `RLock` + `exclusive_file_lock(state_root/.deliberation-start.lock)` 覆盖“检查→lease 写入”；`start_task` 失败将 lease 置 `failed`；同进程跨服务/跨 workspace 与跨进程锁均有实现/测试。
- **I2 标记转义膨胀 — RESOLVED**：`_wrap_untrusted` 对转义后的 payload 重新限长到 `_MAX_TOOL_JSON_CHARS`，保持有效 JSON 与唯一标记对；最坏用例回归通过。
- **I3 真实预算耗尽 — RESOLVED**：`finalize` 从 `run_index.records`/`node_states` 的 `budget_exceeded` 识别真实 per-run `max_calls`/token 耗尽；真实运行时回归通过。
- **M1/M2/M3/M4 — RESOLVED**：WS snapshot 消费 `msg.events` 恢复 trace；`Host`/`X-Forwarded-Host` 全部逗号段校验；无 analyst 时不误标 budget-skip 覆盖；`partial`/`insufficient` 视为 lease 终态且失败启动清理 lease。
- **N1/N2 — RESOLVED**：event 2 reason 更新；核心纯度测试移除 no-op 分支。

## Tasks Verification

| tasks.md 条目 | 状态 | 证据 |
|---|---|---|
| 1.1–1.5 规格/设计/RIR/backlog/文档 | 通过 | `proposal.md`（full RIR）、`design.md`、`specs/*`、README/README_EN/docs/configs；归档时同步主 spec 并更新 backlog |
| 2.1–2.5 纯核心与 Profile | 通过 | `agent/deliberation/`、`agent/deliberation_profiles/`；`tests/deliberation/test_core_replay.py`、`test_profiles_offline.py` 等 |
| 3.1–3.5 最小运行时闭环 | 通过 | `runtime/`、`agent/subagent/binding.py` 等；runtime/隔离/预算/lease/finalize 测试 |
| 4.1–4.5 产品入口（CLI/Agent tools/Web/Frontend） | 通过 | `DeliberationService`/`views`/CLI/Tools/FastAPI/WS/JS；`test_entries.py`、`test_web_frontend.py`、`test_deliberation_browser.py`（Playwright 未安装时 skipped） |
| 5.1 新增/修改区域回归 | 通过 | `tests/deliberation` 107 passed；deliberation+config+subagent 1068 passed；全量见 5.2 |
| 5.2 全量 pytest | 通过（环境例外） | 4824 passed / 12 skipped / 7 failed（既有环境依赖：browser 2 + MCP 5，与本次改动无关） |
| 5.3 benchmark smoke | 通过 | 单任务 `asterwynd-readme-title` 临时副本 + fake runner：1 passed（`/tmp/delib-smoke-final/2026-12-23T19-55-03`）；路由/权限已由测试覆盖；未跑真实模型基准实验 |
| 5.4 OpenSpec strict validate | 通过 | `validate --all --strict` 通过（归档前后复跑） |
| 5.5 瘦项目规则 checker | 通过 | `scripts/check_openspec_artifacts.py --base-ref 81658a5b --require-base` exit 0（归档后复跑） |
| 5.6 独立审阅闭环 | 通过（代码/证据）；人工 gate 单列 | 5 轮独立零记忆审阅 + Round 5 修复验证 PASS；过程偏差与 OQ1/OQ2 及已裁决 OQ3 记录在案 |
| 5.7 归档/backlog/主 spec/manifest | 本收尾提交完成 | `openspec/changes/archive/2026-12-24-add-multi-agent-deliberation/`、backlog 移除、10 个主 spec 同步、三份 witnessloop manifest |
| 5.8 关闭 issue #357 | `(post-merge)` | 任务约束禁止 push/PR/评论 GitHub；合入后由人工关闭 |

## Tests & Validation

- `PYTHONPATH=. /root/code/.venvs/asterwynd/bin/python -m pytest -q tests/deliberation` → **107 passed**
- `PYTHONPATH=. /root/code/.venvs/asterwynd/bin/python -m pytest -q tests/deliberation/test_round5_hardening.py tests/deliberation/test_profiles_offline.py` → **16 passed**
- `PYTHONPATH=. /root/code/.venvs/asterwynd/bin/python -m pytest -q tests/deliberation tests/agent/test_config.py tests/agent/subagent` → **1068 passed**
- `PYTHONPATH=. /root/code/.venvs/asterwynd/bin/python -m pytest -q tests/deliberation tests/agent/subagent tests/agent/tools tests/benchmark` → **2450 passed, 1 skipped**（Round 4 后）
- 全量 `pytest -q` → **4824 passed, 12 skipped, 7 failed**（7 个失败为既有环境依赖：browser 2 + MCP 5；非本 change 改动文件）
- `tests/web_tests/test_encoding_hygiene.py` → 通过
- Benchmark fake smoke → **1 passed**
- `npx --yes @fission-ai/openspec@1.4.1 validate --all --strict` → 通过
- `python scripts/check_openspec_artifacts.py --base-ref 81658a5b --require-base` → exit 0
- `witnessloop manifest build`（3 stages）+ `witnessloop check --base 81658a5b` → 归档收尾后复跑通过（随证据提交）

## Residual Risks / Human Decisions

- **流程偏差（人工/流程 gate）**：实现前未执行独立零记忆 grill/adversarial 与用户 Open Question 停轮；`reviews/grill-*.md` 为收尾诚实记录，不冒充实现前证据。归档/合入前需主人明确 waiver 或重跑流程。
- **OQ1**：共享账本 `accounting_incomplete` 当前按推荐默认收窄为 deliberation 可归因条目（仍阻断隐藏聚合）；需主人确认是否维持或改回字面全局窗口。
- **OQ2**：`max_concurrent_deliberations` 当前在共享 `state_root` 上经 live lease + 文件锁全局执行；需主人确认全局语义。
- **OQ3（已裁决并修复，2026-12-24）**：主人选择 I2 从严。离线 `replay` 对外部 bundle 自报 `trusted_checker`/`verified_material` 观察按未核验来源 fail-closed 降级为 `user_supplied` 仅线索层级（清空 issuer，不满足必需检查，不产生 `confirmed`/`must_fix`/`suggest_fix`），报告头部与 `offline_replay` 元数据标注未核验来源/限制；在线运行时 `finalize` 由宿主受控状态构造并重签观察的 bundle 显式保留受信层级；不实现自证式“假校验”。回归测试见 `tests/deliberation/test_pr358_followup_fixes.py`。
- **P1b 评估/外部 Schema 冻结/真实模型 2×2 实验**：本 worker 环境仅 fake LLM 验证；真实模型成本/延迟校准、评估报告与外部 schema 冻结需人工 waiver 或后续任务。
- **设计审阅残余 MINOR/DEFERRED**：同步 checker 超时框架未新增（按批 deadline/节点超时边界记录）；会话聊天中的 Deliberation 可点击卡片（M5 的 chat card 子项）未实现，标签页入口完整；Playwright 浏览器真实运行因环境未安装仅 skip；7 个既有环境测试失败（browser/MCP）。
- **人工裁决**：最终审批/合并仍由人决定；不自动改代码、不评论/合并 PR；issue #357 保持 `(post-merge)` 关闭。

## 闭环出口

PASS（Round 5 最终修复验证：代码/证据批次闭环；实现前 grill/人工裁决 gate 见上方 Residual Risks，需合入前主人 waiver/确认）
