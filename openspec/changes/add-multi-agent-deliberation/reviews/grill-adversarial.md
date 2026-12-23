# Design Adversarial Review: add-multi-agent-deliberation

> **审阅者**：独立零记忆审阅者（Round 1 general-purpose 独立审阅，产出 10 BLOCKER + 8 IMPORTANT 报告；随后由实现侧逐项修复并由下一独立零记忆审阅轮复核）。与实现作者会话上下文隔离，只读审阅 change 文档与仓库代码。
> **审阅对象**：`openspec/changes/add-multi-agent-deliberation/`（proposal/design/tasks/spec delta）与 `81658a5b..cdbe67d1` 实现；设计基线为 issue #357 v8 终稿（`/tmp/issue357-design/asterwynd-issue357-design-final-v8.md`）。
> **模式**：设计/实现对抗验证；一轮 = 一个非空 medium+ 批次（开批 → 全修 + 回归 → 只验证 → 收口）。本记录在收尾阶段整理，Round 2 复核结论见 `building-review.md`。

## 本轮判定（verdict）

第 1 轮对抗审阅开批发现 10 个 BLOCKER + 8 个 IMPORTANT；全部修复并追加回归测试后由后续独立零记忆审阅轮复核（见 `building-review.md` Round 2/3）。收口确认：无未解决 BLOCKER/IMPORTANT 后 **PASS**。

### 第 1 轮 · 批次（开批）

| id | severity | 锚点 | 问题 |
|----|----------|------|------|
| ADV-B1 | BLOCKER | `agent/deliberation/checkers.py`、`code_review/checkers.py`、`solution_design/checkers.py` | checker `params` 可覆盖 assertion key 对象，观察绑定错位仍支撑断言 |
| ADV-B2 | BLOCKER | `code_review/adapter.py`、`code_review/checkers.py` | deletion/old-side/非 Python/语法错误/空 changed_lines 返回 direct 结论 |
| ADV-B3 | BLOCKER | `code_review/checkers.py` | test_report/ci 导入缺 head_sha/input_hash 或 case 与目标未绑定仍直接支撑 |
| ADV-B4 | BLOCKER | `agent/deliberation/replay.py`、`runtime/compiler.py` | required_checks 不校验 source_tier/issuer/checker 版本，targetless 扩大匹配 |
| ADV-B5 | BLOCKER | `agent/deliberation/render.py` | 模型 assessment 覆盖已验证 cell、not_applicable 计入 hard_met、likely_false fallback 可为 verified_ignorable、无 hard criteria 真空 all_hard_met |
| ADV-B6 | BLOCKER | `agent/deliberation/replay.py`、`runtime/finalize.py`、`runtime/tools.py` | analyst skip_allowed/空 analysis 绕过门控；host group 掩盖 unmentioned；无 index.after 写入与 ReadPacket 页跟踪/新引用重验 |
| ADV-B7 | BLOCKER | `agent/subagent/scheduler.py`、`runtime/finalize.py`、`runtime/views.py` | PersistenceError 被吞；index_missing 仍发布 manifest；accounting_incomplete 误判 orphaned；root_missing 口径 |
| ADV-B8 | BLOCKER | `runtime/service.py`、`subagent/scheduler.py`、`bound_llm.py`、`runtime/models.py`、`openai_llm.py` | 共享 manager 容量/预算失效、BoundLLMWrapper 修改共享 client、resolver 缓存忽略 cap、OpenAI 无 max_tokens、usage missing 未阻断后续调用 |
| ADV-B9 | BLOCKER | `web/deliberation.py`、`agent/main.py` | Web 非回环鉴权按配置 host 而非实际绑定地址；cancel 缺 workspace 校验；assert_workspace fail-open；WS orphaned 不退出 |
| ADV-B10 | BLOCKER | `openspec/changes/add-multi-agent-deliberation/` | grill/building review 证据缺失、tasks 5.6 虚报、归档任务误标 post-merge |
| ADV-I1 | IMPORTANT | `assertions.py` | 请求级坏 check_id 使整条断言无效；scope 路径前缀未归一；跨 claim 请求静默丢弃 |
| ADV-I2 | IMPORTANT | `replay.py`、`finalize.py`、`views.py`、`report_md.py`、`deliberation.js` | Matter/DisplayGroup/分组策略未接入运行时与产品面、无 revoke 入口 |
| ADV-I3 | IMPORTANT | `parse.py`、`replay.py` | analyst 可伪造 group origin=host；未知 assertion/claim 引用未拒绝 |
| ADV-I4 | IMPORTANT | `normalize.py`、`parse.py`、`cli_helpers.py`、`policy.py` | digest 仅排除顶层 host 字段；raw validation_gaps 注入；离线 CLI 未带 profile_spec；parse_resolved_policy 信任面过宽；criterion id 碰撞静默丢约束 |
| ADV-I5 | IMPORTANT | `finalize.py`、`compiler.py` | commit_sha 恒空、artifact digest 非落盘字节、cost/attribution 同摘要、pass_validated 仅看节点状态、事件缺失 |
| ADV-I6 | IMPORTANT | `views.py`、`handlers.py`、`service.py`、`report_md.py`、`deliberation.js` | protected refs 误替换非 protected ref；list 缺 owner 泄漏；graph 无 edges/跨进程事件不全；Markdown/ANSI 注入；denied target 丢失；前端缺 Matter/revoke/进度 |
| ADV-I7 | IMPORTANT | `tests/deliberation/` | 默认 fixture 掩盖 analyst skip；核心纯度测试无效；关键失败路径缺回归测试 |
| ADV-I8 | IMPORTANT | `README*.md`、`docs/deliberation.md`、specs | quickstart 缺部署配置与输入 fixture；文档宣称与实现/规格不一致 |

### 第 1 轮 · 修复

- B1–B3：checker 以 assertion key 对象/criterion/params 为权威，参数不一致返回 denied/assertion_binding_mismatch；diff 分离 old/new 侧与删除路径；不完整 scope（非 Python/语法错误/空/删除）返回 missing/context/inconclusive；test/CI 导入要求稳定 id/名称 + head_sha/input_hash（adapter host 盖章）+ 位置绑定。
- B4–B5：required_checks 复用 host 信任/版本口径并增加 criterion_id 定向；render 不经模型 assessment 覆盖、not_applicable 不计 hard_met、all_hard_met 需存在 hard criteria、likely_false 禁止 verified_ignorable、evidence rule 校验 role/expected/direct/trust。
- B6：completed 必须存在解析后的 analysis 且 coverage 完整/omitted_ids 为空；skipped 仅合法空审阅；host group 不计 analyst 提及；运行时写 `delib.index.after`、ReadPacket 记页并在 coverage 审计未读页；finalize 用 host-signed checker 重验 analyst 新 evidence_requests。
- B7：scheduler 传播 PersistenceError；service 返回持久化错误且不发布 manifest；index_missing 阻断 manifest（`cancelled`/`batch_deadline`/`budget_exceeded` 停因显式豁免并记入核算状态）；views 区分 incomplete（报告/失败 lease）与 orphaned（无报告过期 lease）；root_missing 保持诊断并统一文档/测试。
- B8：BoundLLMWrapper 不修改共享 client，按调用传递 max_tokens；OpenAI/Anthropic 接受 per-call max_tokens；usage missing 阻断同 run 后续调用；绑定 scheduler 应用 plan max_active/dispatch 容量；max_fan_in 统一进入 EffectiveLimits 与请求/profile 校验。
- B9：Web 按 ASGI scope 实际绑定地址判定非回环鉴权（含 IPv6 loopback 与反向代理实际 bind host），非回环不可关闭鉴权；所有按 id 路由 assert_workspace 且缺 owner fail-closed；WS 在 orphaned/incomplete 终态退出。
- I1–I8：见修复提交与 `building-review.md`；新增 `tests/deliberation/test_p1_hardening.py`、`tests/deliberation/test_round2_hardening.py` 覆盖主要反例，默认 fixture 改为 analyst 未计划，纯度测试改为模块白名单，README/README_EN/docs/specs 同步并加入自包含输入 fixture。

### 第 1 轮 · 闭环出口

修复完成并进入后续独立复核；本轮关闭未解决 medium+ 问题（见 `building-review.md` Round 2/3 复核结果）。
