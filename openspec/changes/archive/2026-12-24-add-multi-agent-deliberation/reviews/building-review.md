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

**PASS（Round 6 PR #358 跟进最终修复验证：I1/I2 从严修复 + 证据重绑闭环；Round 5 代码/证据批次 PASS 见下）**

Round 5 最终修复验证（head `5d1593c4`）确认：所有代码批次项（B1/P1 evidence/I1–I3/M1–M4/N1–N2）已修复并验证；随后发现的低风险边界（`session_id` 前缀碰撞、锁文件位置）也在 `5d1593c4` 修复并复验。

Round 6（PR #358 跟进，代码提交 `e7154d48` + 最终文档/证据提交）确认：MiniMax v8 审阅提出的 I1（受保护原件脱敏可能破坏 JSON）与 I2（离线 `ReplayBundle` 自报受信观察无溯源）已按主人 2026-12-24 裁决修复；独立零上下文审阅者经多轮复验给出最终 **PASS**（无剩余 BLOCKER/IMPORTANT）；三份 witnessloop manifest 已按归档目录名重建并绑定最新内容提交（base `81658a5b`）。

**独立于代码审阅的人工/流程 gate（未由 worker 伪造）**：本 change 未在实现前执行独立零记忆 grill/adversarial 与用户 Open Question 停轮；`reviews/grill-design.md` 与 `reviews/grill-adversarial.md` 为收尾阶段诚实记录，不冒充实现前证据。收尾设计审阅提出的 OQ3 已由主人于 2026-12-24 裁决按 I2 从严并修复；OQ1/OQ2 与 `design.md` 的其余 Residual Human Decisions 尚待主人明确裁决/waiver；按仓库流程在归档/合入前需要主人处理。代码/证据批次 PASS 不等同于人工流程 gate 已满足。

## Review Rounds

| Round | Reviewed head | Reviewer verdict | Main findings | Resolution |
|---|---|---|---|---|
| 1 | `d27e8e4b` | CHANGES_REQUESTED | 10 BLOCKER + 8 IMPORTANT：checker 参数/绑定错位、diff 旧侧/删除误判、受信导入、required_checks、render likely_false、analyst 门控、持久化吞错、共享 LLM/预算、Web 鉴权/workspace、证据/任务虚报等 | `cdbe67d1` + `test_p1_hardening.py` |
| 2 | `cdbe67d1` | CHANGES_REQUESTED | 多个 Round 1 阻塞类仍可复现 + 新引入 Web 非回环认证绕过；criterion 绑定、diff 解析、导入位置、required checks、analyst 截断/重验、持久化传播、受限写/扫描、Workspace 拒绝等 | `84b8327f` + `test_round2_hardening.py` |
| 3 | `84b8327f` | CHANGES_REQUESTED | 1 BLOCKER（局部对象引用绕过 path/span 绑定）+ 8 IMPORTANT + 6 MINOR + 2 NIT（Markdown 注入、reader 空文本、WS 实时进度、owner gate、analyst 截断、commit SHA、并发、Get 工具边界等） | `5eb304d6`/`f8266554` + `test_round3_hardening.py` |
| 4 | `f8266554` | CHANGES_REQUESTED | 1 BLOCKER（实现前 grill 证据缺失/回填/虚假引用）+ 4 IMPORTANT（跨入口并发、标记伪造、旧侧 test_report、受保护事件）+ 3 MINOR + 4 NIT | `ed059ae2`：代码/事件修复、设计审阅记录诚实重写、流程偏差登记；后续 Round 5 复验 |
| 5 | `ed059ae2` | CHANGES_REQUESTED → 修复验证 **PASS** | 开批：B1 共享账本 accounting、P1 证据矛盾/流程 gate、I1 跨进程锁原子性、I2 标记转义膨胀、I3 真实 budget_exceeded 检测、M1–M4 前端/代理/lease；`24bb95f5`/`5d1593c4` 全修并复验 | Round 5 最终验证：**PASS（代码/证据批次）**；人工/流程 gate 单列 |
| 6 | `3993dbad` → `e7154d48` | CHANGES_REQUESTED → 最终验证 **PASS** | PR #358 跟进：MiniMax v8 I1（脱敏破坏 JSON/键位/重复键/源码边界）与 I2（离线自报受信观察/ProfileSpec 策略校验）；独立零上下文审阅者逐轮复验所有 IMPORTANT 项并关闭 | 修复提交 `e7154d48` + `tests/deliberation/test_pr358_followup_fixes.py`；三份 manifest 以归档目录名重绑（见 Round 6） |

## Round 6 — PR #358 跟进（I1 / I2 从严，2026-12-24）

- **触发**：PR #358 CI `gate / check` 报三份 witnessloop manifest 的审阅 head 停在 `b9fdd44c`（其后 `5105b9bb`/`f966860c` 修改了非证据文件）；MiniMax v8 审阅报告提出 I1（受保护原件脱敏可能破坏 JSON、`redactions` 仅 bool）与 I2（离线 `ReplayBundle` 自报 `source_tier: trusted_checker/verified_material` 观察无 provenance，可产出 `confirmed`/`must_fix`）。主人 2026-12-24 裁决：**一起修 I1 + I2 从严 + 重绑审阅/gate**。
- **独立审阅者**：零上下文只读 subagent `ac038f2c045b5ae2f`（DeepSeek Flash max，不共享实现上下文），对本轮改动逐轮复验（只读审阅/探针，不改文件）。
- **审阅与修复过程**（本地迭代提交按轮重写清理，最终业务内容合并为 `e7154d48`）：
  - 初版修复 `3993dbad` → 审阅 **CHANGES_REQUESTED**（4 IMPORTANT + 2 MINOR）：I1 JSON 键位凭证脱敏回归、重复键折叠丢 claim；I2 `ProfileSpec`-only 回放未校验 `decision_policy`（篡改 `fallback` 可产出 `must_fix`）；引号文本规则不平衡；OQ3 旧表述残留；manifest 证据漂移（约定最终证据提交重绑）。
  - 逐轮修复与复验（**CHANGES_REQUESTED → 修复 → 复验 PASS**，共多轮）：补齐 `ProfileSpec` 字符串 `decision_policy` 需 `ResolvedProfile`、`profile_digest`/`checkers`/`max_links`/`max_group_members`/`exact_key_experiment` 校验；拒绝重复键/非有限常量/溢出浮点并安全处理孤立代理项；文本回退改为键分类 + `finditer` 键匹配 + self-delimiting 字面量扫描（覆盖多词引号值、裸多词/单 token/YAML 列表/缩进/行内注释、对象/数组/单引号、转义 JSON、未配对引号/缩写），同时保留 Python/JS 类型注解、函数调用、f-string、TS 对象类型与 `mechanism_token`/`effect_token`/`secretary`/`passwordless`；文本扫描先于通用模式避免尾部泄漏。
  - **最终验证**：审阅者对 `e7154d48`（`git diff 3993dbad..e7154d48`）给出 **PASS**（无剩余 BLOCKER/IMPORTANT；定向测试 71 passed）。
- **安全/兼容取舍**：
  - I1：`redact_text_or_json` 对 JSON 严格解析后 `redact_value` 逐值/键脱敏，记录 `redaction_mode`（`json`/`text`）与 path+reason `redactions`，`output_hash` 绑定实际落盘脱敏后内容；非 JSON 才回退文本脱敏。文本回退对来源代码采用启发式（大小写/类型词/标点边界）以兼顾密钥遮蔽与源码保真；残余 MINOR 见下方。
  - I2：离线 `replay` 默认 `unverified` provenance fail-closed，将外部 bundle 自报 `trusted_checker`/`verified_material` 观察降级为 `user_supplied` 仅线索层级（清空 issuer），不满足必需检查，不产生 `verified_true`/`confirmed` 或 `must_fix`/`suggest_fix`；`offline_replay` 报告与 Markdown 头部标注未核验来源/降级数量/限制；仅在线 `finalize` 由宿主受控状态构造并重签观察的 bundle 显式传 `observation_provenance=host_internal` 保留受信层级；不实现自证式“假校验”。
  - 文档：`design.md`、主 spec `openspec/specs/{cli,multi-agent-collaboration}/spec.md` 与归档 delta、`README`/`README_EN`、`docs/deliberation.md` 同步 OQ3 从严默认。
- **测试与验证**（代码提交 `e7154d48`；证据提交仅改 manifest）：
  - `PYTHONPATH=. /root/code/.venvs/asterwynd/bin/python -m pytest -q tests/deliberation` → **127 passed**
  - `... -m pytest -q tests/deliberation tests/agent/subagent tests/agent/test_config.py` → **1088 passed**
  - `... -m pytest -q tests/agent/tools tests/web_tests/test_session.py` → **980 passed**；`... tests/web_tests/test_server.py tests/web_tests/test_session.py` → **113 passed**；`... tests/web_tests/test_encoding_hygiene.py tests/web_tests/test_deliberation_browser.py` → **2 passed, 1 skipped**；`... tests/benchmark/test_workflow_replay.py tests/benchmark/test_workflow_modes.py` → **52 passed**；`... tests/deliberation/test_real_llm_fixes.py tests/deliberation/test_runtime_isolation_fixes.py` → **10 passed**
  - 真实 DeepSeek v4 输出：本环境无真实模型 API 凭据，未重跑付费调用；使用 `tests/deliberation/fixtures/deepseek_real_outputs_20261224.json` 注入 `token=...` 后经 `redact_text_or_json` 仍严格解析且 claim 保留（无额外模型成本）；其余运行时验证使用 fake LLM 覆盖。
  - `npx --yes @fission-ai/openspec@1.4.1 validate --all --strict` → 通过
  - `python3 scripts/check_openspec_artifacts.py --base-ref 81658a5b --require-base` → exit 0
  - `witnessloop manifest build`（grill / grill-adversarial / building，归档目录名，base `81658a5b`）+ `/root/.local/bin/witnessloop check --root . --base 81658a5b --head HEAD` → exit 0（随证据提交复跑）

## Tasks Verification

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
| 6.1–6.5 PR #358 跟进（I1/I2/审阅/重绑） | 通过 | 见上方 Round 6、`tests/deliberation/test_pr358_followup_fixes.py`；三份 witnessloop manifest 以归档目录名重建 |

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
- Round 6（`e7154d48`）：`pytest -q tests/deliberation` → **127 passed**；`pytest -q tests/deliberation tests/agent/subagent tests/agent/test_config.py` → **1088 passed**；`pytest -q tests/agent/tools tests/web_tests/test_session.py` → **980 passed**；`tests/web_tests/test_server.py tests/web_tests/test_session.py` → **113 passed**；`tests/web_tests/test_encoding_hygiene.py tests/web_tests/test_deliberation_browser.py` → **2 passed, 1 skipped**；`tests/benchmark/test_workflow_replay.py tests/benchmark/test_workflow_modes.py` → **52 passed**；`tests/deliberation/test_pr358_followup_fixes.py` 独立审阅者定向复验 → **71 passed**（审阅者只读探针）
- Round 6：真实 DeepSeek 输出 fixture 回归（注入 `token=...` 后 `redact_text_or_json` 仍严格解析并保留 claim）；本环境无真实模型 API 凭据，未重跑真实调用；`witnessloop manifest build`（3 stages，归档目录名，base `81658a5b`）+ `witnessloop check` → exit 0；OpenSpec strict validate 与瘦 checker 复跑通过。

## Residual Risks / Human Decisions

- **流程偏差（人工/流程 gate）**：实现前未执行独立零记忆 grill/adversarial 与用户 Open Question 停轮；`reviews/grill-*.md` 为收尾诚实记录，不冒充实现前证据。归档/合入前需主人明确 waiver 或重跑流程。
- **OQ1**：共享账本 `accounting_incomplete` 当前按推荐默认收窄为 deliberation 可归因条目（仍阻断隐藏聚合）；需主人确认是否维持或改回字面全局窗口。
- **OQ2**：`max_concurrent_deliberations` 当前在共享 `state_root` 上经 live lease + 文件锁全局执行；需主人确认全局语义。
- **OQ3（已裁决并修复，2026-12-24）**：主人选择 I2 从严。离线 `replay` 对外部 bundle 自报 `trusted_checker`/`verified_material` 观察按未核验来源 fail-closed 降级为 `user_supplied` 仅线索层级（清空 issuer，不满足必需检查，不产生 `confirmed`/`must_fix`/`suggest_fix`），报告头部与 `offline_replay` 元数据标注未核验来源/限制；在线运行时 `finalize` 由宿主受控状态构造并重签观察的 bundle 显式保留受信层级；不实现自证式“假校验”。回归测试见 `tests/deliberation/test_pr358_followup_fixes.py`。
- **P1b 评估/外部 Schema 冻结/真实模型 2×2 实验**：本 worker 环境仅 fake LLM 验证；真实模型成本/延迟校准、评估报告与外部 schema 冻结需人工 waiver 或后续任务。
- **设计审阅残余 MINOR/DEFERRED**：同步 checker 超时框架未新增（按批 deadline/节点超时边界记录）；会话聊天中的 Deliberation 可点击卡片（M5 的 chat card 子项）未实现，标签页入口完整；Playwright 浏览器真实运行因环境未安装仅 skip；7 个既有环境测试失败（browser/MCP）。
- **Round 6 残余 MINOR（审阅者 PASS 时记录，非阻断）**：文本脱敏对来源代码使用启发式，CamelCase/全大写无数字短值或类型词值在无引号键下按类型注解保留（安全与源码保真取舍）、带引号/数字的类型字面量仍可能按键名脱敏、带点的限定注解可能被脱敏；`ProfileSpec`-only 离线回放仅比较 checker `check_id` 集合而非完整 checker 版本/谓词 schema（生产 CLI/`ResolvedProfile` 路径完整比对，默认 `unverified` 降级确保 I2 fail-closed；后续启用 `host_internal` 外部调用需改传 `ResolvedProfile`）。
- **人工裁决**：最终审批/合并仍由人决定；不自动改代码、不评论/合并 PR；issue #357 保持 `(post-merge)` 关闭。

## 闭环出口

PASS（Round 6 PR #358 跟进最终修复验证：I1/I2 修复与证据重绑闭环；历史 Round 5 代码/证据批次 PASS；实现前 grill/人工裁决 gate 见上方 Residual Risks，需合入前主人 waiver/确认）
