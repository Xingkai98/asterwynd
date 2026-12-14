# Q16：RSI 自演进 Playbook —— 有界递归自改进怎么做到可信、可回滚？

## 讲稿（约 450 字）

RSI（Recursive Self-Improvement）是 2025–2026 年 Agent 领域最受关注的方向之一。我调研了 DGM（Darwin Gödel Machine：变体档案 + 谱系 + 子代反向加权父代采样）、ACE（结构化 playbook 增量 delta + Curator 防 context collapse）、GEPA（执行轨迹自然语言反思 + Pareto 前沿）、以及 RSIHub / A-Evolve 的 train/gate/sealed 三段划分与 holdout 回滚，然后在 Asterwynd 里实现了有边界的 RSI Playbook 自演进系统。

我刻意把演进面限制在**结构化 Playbook 数据工件**：固定 section、有界 bullet、每条带 evidence_ids，不改模型权重、源码、测试和 evaluator。整个闭环是：从 benchmark `result.json` / `trace.json` 挖掘失败经验（脱敏、去重、split 标记）→ Reflector 基于权威 train 经验集合生成 ADD/UPDATE/REMOVE 增量（Heuristic 离线确定性 + LLM 严格 JSON，经验视为不可信数据）→ 确定性 Curator 校验证据绑定、pinned safety 只读、数量/体积、Unicode+CJK 近重复与分句级反奖励黑客 → 内容哈希候选档案 + parent_id/generation 谱系 + Pareto 前沿 + DGM 式父代采样 → train 反馈 / gate 零回归严格提升（可选 McNemar 显著性与 bootstrap CI）/ sealed 零回归泛化检查 → 默认人工 promote、可原子 rollback、append-only 事件审计。

运行时通过 P2 cacheable/static `PlaybookSource` 注入 system context，位置固定在 MemoryIndex 之后、动态源之前，保证 Prompt Cache 前缀连续；默认 `rsi.enabled=false` 零行为变化。面试时我会强调：`suite_hash` 只冻结任务目录文件快照而非全部 evaluator 代码，短语扫描是纵深防御而不是唯一边界，synthetic 后端只是离线 wiring smoke——这些边界我都会主动说清楚。

## 代码走读

- `agent/rsi/model.py`：`Playbook` / `PlaybookEntry` / `content_hash()` / `render(max_chars)` / root pinned safety 常量与结构校验；`PlaybookConfig` 上下限。
- `agent/rsi/mining.py`：`redact_secrets()`（先脱敏后截断）、`classify_result_reason()`、`_trace_candidates()`（tool_result/llm_error/test step）、symlink/大小/深度防护、固定优先级取前 3。
- `agent/rsi/reflector.py`：`HeuristicReflector` 模板映射；`LLMReflector` 严格 JSON、响应长度上限、untrusted-data 声明、`ReflectionError` 不静默降级。
- `agent/rsi/guard.py`：`apply_proposal()` 顺序应用；权威 `allowed_experience_ids` 校验；pinned/safety 拒绝；大小/remove/mutation 上限；`texts_are_similar` 近重复；分句级否定作用域扫描。
- `agent/rsi/suite.py` / `evaluation.py` / `gate.py`：三段 manifest 校验、任务树快照哈希、Arena pre/post 篡改检测、结果完整性、`EvalIntegrityError`/invalid fail-closed、缓存 key 指纹、`mcnemar_exact`/`bootstrap_ci`、gate/sealed 判定。
- `agent/rsi/selection.py` / `engine.py`：Pareto 四目标支配、`(0.1+success)/(1+child_count)` 确定性采样、`EvolutionEngine.run` 端到端循环与报告。
- `agent/rsi/store.py`：project scope、schema 版本校验、原子写、先 candidate 后 state 提交点、events seq 与末尾半行截断、promote/rollback 状态机、experiences 原子重写。
- `agent/rsi/context.py` / `agent/loop.py` / `agent/main.py` / `web/session.py` / `benchmarks/runner.py` / `benchmarks/agent_runner.py`：`PlaybookSource` 注册顺序与 Prompt Cache 断点、`config.rsi.enabled` 门控、benchmark CLI 不自动加载 active、`run_all(task_ids=...)`、`AsterwyndRunner(playbook=...)`。
- `agent/rsi/cli.py`：`asterwynd rsi status|mine|evolve|list|show|promote|rollback`，统一 JSON 契约与退出码。
