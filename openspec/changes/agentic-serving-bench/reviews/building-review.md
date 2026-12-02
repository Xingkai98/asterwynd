# Building Review: agentic-serving-bench

## Reviewer

- run id: `building-agentic-serving-bench-2026-12-03`
- 时间: 2026-12-03T04:25+08:00
- 角色: 独立零记忆 building reviewer；未参与实现，只读审阅（未修改代码/设计/测试）
- change: `openspec/changes/agentic-serving-bench/`（issue #341）
- 审阅基线: brief 指定 HEAD `6c1fb104`；审阅期间出现并发 docs-only commit `37851a69`（仅 `reviews/grill-design.md` 证据格式），代码/测试无并发改动；本报告提交于 `37851a69` 之上
- 环境: 4 vCPU / 无 GPU；`/root/code/.venvs/asterwynd`；NanoServe 源码 `/root/code/nanoserve`
- 定向测试:
  - `pytest tests/agent/test_request_trace.py tests/agent/test_serving_metadata.py tests/benchmark/test_serving_workload.py tests/benchmark/test_serving_replay.py tests/benchmark/test_serving_trace_wiring.py -q` → **84 passed**
  - 既有回归: `pytest tests/agent/test_openai_llm.py tests/benchmark/test_benchmark_runner.py tests/benchmark/test_cli_benchmark.py -q` → **43 passed**
  - 编码守卫: `pytest tests/web_tests/test_encoding_hygiene.py tests/agent/test_session_encoding.py -q` → **11 passed**
  - `OPENSPEC_TELEMETRY=0 npx --yes @fission-ai/openspec@1.4.1 validate --all --strict` → **29/29 passed**
  - `python3 scripts/check_openspec_artifacts.py --base-ref origin/master --require-base` → **passed**
  - benchmark 复现: 用提交 evidence 的同一 smoke workload + `--endpoint-command` NanoServe `--tiny` 跑 `--repeats 3 --baseline serial` → 6/6 repeat `freshness=fresh`，report 结构/双口径/披露与提交证据一致；数值按已披露的宿主负载差异变化
  - 既有 gate smoke: `benchmark benchmarks/tasks/gate-smoke --agent fake --source-repo .` → **2/2 passed**
  - 未运行全量 pytest（按审阅约束）；committed artifacts 中未找到“174 条定向测试”的计数，上述定向文件实际收集 84 条

## Task Verification

### 0. 实现前门禁

- 0.1–0.2 **已实现**：`reviews/grill-design.md` 有 7 条 Confirmed Decisions、8 条裸 `来源:`，Q1–Q7 均有用户预授权与确认时间。
- 0.3–0.4 **已实现**：`reviews/grill-adversarial.md` 记录首轮 BLOCKED（F1–F13）与最终 PASS（`reviews/grill-adversarial.md:308`，`6a802c52`，剩余 medium+ = 0）。
- 0.5 **已实现**：`proposal.md:110-141` 有 `research_tier: full` 的 RIR；`proposal.md:90-108` 有 Impact Analysis。

### 1. 规格与设计

- 1.1–1.3 **已实现**：proposal / design / 三份 spec delta 存在且与最终实现逐项对照（见下）。
- 1.4 **已实现**：`workflow-events.jsonl` seq 1 `change_created`、seq 2 `backlog_updated`；`docs/openspec-change-backlog.md` 已登记第二十一批与第十八批。
- 1.5 **已实现**：backlog diff 见 `docs/openspec-change-backlog.md:118` 起；受保护 artifact 有事件覆盖。
- 1.6 **已实现**：proposal/design 已按 F1–F13 收敛（provider-neutral `StablePrefixPlan`、arrival-based SLO、fresh-endpoint、`MetadataOverrides`、null sentinel 等）。
- 1.7 **已实现**：planning artifacts 已提交，中文提交信息。

### 2. 测试（TDD）

- 2.1 **已实现**：`tests/agent/test_request_trace.py:120-203,646-656`、`tests/agent/test_serving_metadata.py:79-123`；selector ON、leading plain string、非 text block、null prefix、OpenAI 真实 header。Provider-neutral 测试的“Anthropic 路径”实际只是同函数重复调用，见 F10。
- 2.2 **已实现**：`tests/agent/test_request_trace.py:320-343` 连续 3 请求持久、`_call_llm` 不 reset overrides。
- 2.3 **已实现**：`tests/agent/test_request_trace.py:345-417` 并发 subagent 不串味、root session set 一次且子 loop 不覆盖；`tests/benchmark/test_serving_trace_wiring.py:119-149` 子 loop 继承 sink/session。
- 2.4 **已实现**：`tests/agent/test_request_trace.py:209-264` 未设置 vs 显式 0、逐字段非法省略、request_id 重生成。生产发射路径的诊断丢弃见 F8。
- 2.5 **已实现**：`tests/agent/test_request_trace.py:530-562` role/空/finish/usage/error/语义 delta；tool-call-only 的端到端 TTFT 只由分类规则间接覆盖。
- 2.6 **已实现**：`tests/agent/test_request_trace.py:423-510` begin/finalize、cancelled 继续抛、timeout、sink 异常吞掉、sink 缺失 no-op；通用 `Exception` → `status="error"` 无独立测试，见 F10。
- 2.7 **部分实现**：`tests/agent/test_request_trace.py:424-454,565-598` 验证 cached tokens 只进 trace、`Usage` 四字段不变；缺少“provider 无 cache 明细 → trace null/unavailable”的断言（F10）。
- 2.8 **已实现**：`tests/agent/test_openai_llm.py` 17 passed；diff 未新增/修改 `LLMStreamEvent`；测试无削弱。
- 2.9 **已实现**：`tests/benchmark/test_serving_trace_wiring.py:85-196` task 目录写 JSONL、子 loop 继承、truncation run 级聚合；sink 实际安装在 `benchmarks/runner.py:453-460`（任务文字写 `agent_runner.py`，行为等价）。
- 2.10 **已实现**：`tests/benchmark/test_serving_workload.py:67-181` chat-only 接受、工具/`stream=false`/非法 metadata/空/超限/未知字段逐项拒绝、稳定排序。
- 2.11 **已实现**：`tests/benchmark/test_serving_workload.py:220-293` 200 条分片 roundtrip、≤32/≤64、arrival 重基、manifest、clamp；`tests/benchmark/test_serving_replay.py:440-466` 导出→load→fake endpoint。
- 2.12 **已实现**：`tests/benchmark/test_serving_replay.py:246-364` open-loop 不阻塞、queue delay、serial 臂 arrival-based SLO 反向断言。
- 2.13 **部分实现**：freshness 分支（`tests/benchmark/test_serving_replay.py:168-196`）、`{port}` lifecycle 与 exploratory median=null（`:383-436`）、启动失败清理（`:285-295`）有测试；健康超时/端口释放无显式断言（F10）。
- 2.14 **已实现**：`tests/benchmark/test_serving_replay.py:202-314` 注入 1000ms/100ms 测量容差、usage-only、500、坏 SSE、error frame、timeout；fixture `tests/fixtures/fake_serving_server.py`。
- 2.15 **已实现**：`tests/benchmark/test_serving_replay.py:320-376` pooled ITL、无 SLO null+throughput、不可用/error/timeout 入分母、median fallback；p99 警示与 usage 缺失的 `tokens_per_completed_request` 未断言（F2/F10）。
- 2.16 **已实现**：`tests/benchmark/test_serving_replay.py:129-162,469-526` repeats 0/4、endpoint/command 组合、nonfresh、`--from-trace`；`--baseline` 非法值与 `--allow-large-workload` CLI 分支无显式测试。

### 3. 实现

- 3.1 **已实现**：`agent/request_trace.py` schema、`RequestMetadata`、`MetadataOverrides`、root session、sink、`StablePrefixPlan`、SSE 分类、writer/truncation。
- 3.2 **已实现**：`agent/openai_llm.py` attempt、语义 delta、usage/cache、error 帧；`LLMStreamEvent`/`Usage` 未改。
- 3.3 **已实现**：`agent/loop.py:1331-1514` begin/finalize、只快照合并、稳定前缀计算、取消/超时/异常；不 reset run-scope。
- 3.4 **已实现**：`agent/openai_llm.py:39-47,75-110,228-256` 逐请求 headers；关闭时不读 metadata。
- 3.5 **已实现**：`agent/config.py:242-252,558-563,1617-1640`；`agent/main.py:124-131` build_llm 透传。
- 3.6 **已实现（落点不同）**：sink 安装在 `benchmarks/runner.py:453-460`，finally reset/聚合在 `:679-687`；`benchmarks/agent_runner.py` 未改但子 loop 通过 ContextVar 继承。
- 3.7 **部分实现**：`benchmarks/models.py:168-175,242-247,269-289` 与 `benchmarks/runner.py:296-302` 已承载 truncation 并在 `run.json`/`summary.md` 披露；任务与 design 明确点名的 `benchmarks/report.py` 未承载（F3）。
- 3.8 **已实现**：`benchmarks/serving_workload.py` loader、导出、分片、manifest、clamp。
- 3.9 **已实现**：`benchmarks/serving_replay.py` open-loop、endpoint lifecycle、freshness、include_usage、双口径、raw ITL、error/timeout/retry。
- 3.10 **已实现**：pooled ITL、arrival SLO/goodput、median/fallback、serial baseline、JSON+Markdown。
- 3.11 **已实现**：`agent/main.py:936-1035` `benchmark-serving` 子命令与参数。
- 3.12 **已实现**：`docs/agentic-serving.md`、`docs/benchmark-plan.md`、README/README_EN、CONTEXT、interview-script、SVG 均存在且内容与实现一致。
- 3.13–3.14 **已实现**：实现未引入新影响面，未见 RIR 修正需求。

### 4. Benchmark 证据

- 4.1 **已实现**：`tests/benchmark/test_serving_replay.py:202-243`；1000ms/100ms 注入 + keep-alive + 中位，本机通过。
- 4.2 **已实现**：提交的 smoke 证据为 4 请求 × 8 output token，实际 6 个 repeat（3 scheduled + 3 serial，超过任务要求的 1 repeat）；CPU-only/n 小已披露。
- 4.3 **已实现**：`benchmarks/results/serving_2026-12-03/` 6 份 raw、median run、sha256 `b0e01f5…04cb` 与 `benchmarks/serving-workloads/smoke.json` 实测一致，report.md/report.json/README 数字互相对齐。
- 4.4 **部分实现**：CPU-only/相对机制/n/p99/workload sha256/freshness/cache/protocol/双口径/usage 均在 disclosures；任务与 spec 要求的 `trace 可用率` 缺失（F5）。
- 4.5 **已实现**：既有 gate-smoke 2/2 复跑通过；全量 75 任务未跑完的说明与降级理由一致。
- 4.6 **已实现**：workload 超限 fail、trace 上限 + `.truncated`、`--endpoint`+repeats>1 启动前拒绝、`Usage` 不变均有测试/代码证据。

### 5. 验证

- 5.1 **已实现**：上述五份定向测试 84 passed（任务说“文件名为实现时落定的最终名”，实际为 `tests/benchmark/` 单数目录）。未在 artifacts 中找到“174 条”这一计数。
- 5.2 **未复跑**：按本次审阅约束不跑全量；任务记录的 4429 passed/8 skipped 与 playwright/MCP 环境失败说明未见与 A 相关的新增失败证据。
- 5.3 **已验证**：OpenSpec strict 29/29 passed。
- 5.4 **已验证**：瘦 checker `--base-ref origin/master --require-base` passed。
- 5.5 **已验证**：单测只使用 patched httpx 与 localhost fake server，无真实网络。
- 5.6 **已验证**：`tests/agent/test_request_trace.py:565-598` 的 `Usage` 字段不变；关闭 headers 的断言在 `:304-310`；既有 provider 事件测试 17 passed。

### 6. 审阅闭环、收尾与 PR

- 6.1 **进行中（本报告）**：出口为 CHANGES_REQUESTED，尚不能视为 PASS；F1/F2 修复后需只做修复验证并更新本报告。
- 6.2–6.4、6.6 **未勾选且非 deferred**：属于 PASS 之后的 manifest/current-spec 同步/归档/PR 收尾步骤，当前未声称完成，不构成虚报。
- 6.7–6.8 **未勾选且已标 `(post-merge)`**：符合归档门槛对 post-merge 的标注要求。

## Findings

### F1 [medium] trace 的 SSE error 帧 `error_type` 与 spec/design 钉死的 `sse_error_frame` 不一致

- 证据：`agent/request_trace.py:412-430` 将顶层 `error` 的 `type` 原样作为 `error_type`；`agent/request_trace.py:744-746` 仅在缺失时回退 `sse_error_frame`；`agent/openai_llm.py:240-250` 把该值写入 trace。对应契约要求 `status="error"` 且 `error_type="sse_error_frame"`（`design.md:102,139`、`specs/observability/spec.md:85,115`）。
- 失败场景：端点返回 HTTP 200 `data: {"error":{"type":"server_error",...}}` 时，trace 记录 `error_type="server_error"`（已用本地端到端复现）；下游按契约枚举 `sse_error_frame` 过滤/聚合会漏掉这类错误，同一字段还会因帧形状不同在 `server_error` 与 `sse_error_frame` 间摇摆。
- 要求修复：trace 侧固定写 `error_type="sse_error_frame"`（如需保留 provider 类型，放 message 或新增明确的可选字段），并补 trace 层回归测试；replay raw 记录可保持自己的 `error_type`。

### F2 [medium] usage 不可用时 `tokens_per_completed_request` 被伪造成 0.0

- 证据：`benchmarks/serving_replay.py:680-682` 在 `total_input_tokens`/`total_output_tokens` 均为 `None` 时仍返回 `(0 + 0) / n_ok = 0.0`；proposal 明确“usage 缺失时报告 null，不写 0”（`proposal.md:53`），design 也要求不可用字段记 null（`design.md:341` 及 D9 口径）。
- 失败场景：workload `include_usage=false` 或端点不返回 usage 时，summary/report 的 token 成本指标显示 `0.0 tokens/完成请求`，与 `usage_available=false` 自相矛盾，会被误读为“请求几乎不耗 token”。已用 `compute_run_metrics` 直接复现。
- 要求修复：input/output 均不可用时该字段置 `null`；明确部分可用时的口径；补 usage 缺失的单元测试（无需真实端点）。

### F3 [minor] 聚合 evaluation report 不披露 `serving_trace_truncated`

- 证据：`benchmarks/report.py:246` 的 `render_report` / `benchmarks/disclosure.py:68-108` 的披露表未包含该字段；任务 3.7 与 design D4/Impact 明确点名 `benchmarks/report.py` 承载（`tasks.md:52`、`design.md:150`）。实现只覆盖了 `benchmarks/runner.py:296-302` 的 `run.json` 与 `benchmarks/models.py:269-289` 的 `summary.md`。
- 失败场景：`asterwynd benchmark --repeat N` 且 `serving.trace_enabled=true`，某 task 的 `serving_trace.jsonl` 超 10MB；多轮聚合 `evaluation-report.md` 不会提示 trace 截断，只读聚合报告的读者无法知道 trace 数据不完整。
- 要求修复：在 report.py/disclosure.py 的聚合披露中渲染 `serving_trace_truncated` 与超限 task（或明确把任务/design 的披露范围收窄到 run.json/summary.md，并补测试）。

### F4 [minor] `--endpoint-command` 不含 `{port}` 时 `repeats>1` 被误拒

- 证据：`benchmarks/serving_replay.py:76-99` 对“外部 `--endpoint` + 无 `{port}` 的 lifecycle command + repeats>1”直接抛错，错误信息还提示“needs --endpoint-command”；design 只要求“无 `--endpoint-command`”时拒绝（`design.md:308-309`、`proposal.md:58`、`specs/benchmark/spec.md:54`），D8 明确允许命令不含 `{port}` 时配合 `--endpoint`。
- 失败场景：用户用固定端口的服务 + `--endpoint-command` 每次重启（命令不含 `{port}`）跑 3 次 fresh repeat，会被启动前拒绝；只能改用 `--allow-nonfresh`（降级为 exploratory，失去正式 median/SLO）或改命令。
- 要求修复：允许 lifecycle command（即使不含 `{port}`）配合外部 endpoint 跑 repeats>1，并依赖每 repeat 的 freshness 检查兜底；补 CLI 组合测试。

### F5 [minor] 报告缺少任务要求的 `trace 可用率` 披露

- 证据：`benchmarks/serving_replay.py:813-839` 的 disclosures 无 trace 可用率字段；`tasks.md:66` 与 `specs/benchmark/spec.md:116` 明确要求报告披露 trace 可用率。
- 失败场景：读者无法从 replay 报告判断本次 benchmark 是否有 serving trace 数据可用；虽然 replay 指标本身不依赖 trace，但这是任务明列的披露项。
- 要求修复：在 disclosures 加显式字段（如 `trace_available: false` / `trace_availability: "n/a"` 并说明原因），或回写任务/spec 将其限定为 agent benchmark 报告字段。

### F6 [minor] provider 报告 0 cached tokens 被记成 null/unavailable

- 证据：`agent/request_trace.py:792-796` 只在 `cache_read_input_tokens > 0` 时填 `provider_usage`；Anthropic `Usage` 总是带 `cache_read_input_tokens`（默认 0，`agent/llm.py:104`、`agent/anthropic_llm.py:524,593,642`），因此 provider 明确报告 0 时 trace 仍写 null + unavailable。
- 失败场景：Anthropic 无 prefix cache 命中时，trace 无法区分“provider 报告 0”和“provider 未提供明细”，与 spec “provider 原样记录/缺失才 null”（`specs/observability/spec.md:127-129`）不符；B 若消费该字段会把真实 0 当成不可用。
- 要求修复：区分“字段缺失”与“provider 报告 0”，provider 报告 0 时写 0 + `provider_usage`；补对应测试。

### F7 [minor] `output_tokens==1` 时 TPOT 仍从 delta 数计算，而非 design 要求的 null

- 证据：`agent/request_trace.py:822-831` 与 `benchmarks/serving_replay.py:383-391` 在 usage `output_tokens==1` 且语义 delta ≥2 时回退 `delta_count` 计算 TPOT；design D3 明确“`output_tokens <= 1` 或 delta < 2 时 `tpot_ms=null`”（`design.md:94`）。
- 失败场景：端点 usage 报 1 个 output token 但流式吐出多个语义 delta（tokenizer/分块差异）时，报告生成一个非 null 的 TPOT，并可能被 SLO 阈值比较，违背“不可用不伪造”的口径。
- 要求修复：usage 存在且 `output_tokens <= 1` 时置 null；只有 usage 缺失时才走 delta_count 回退；补测试。

### F8 [minor] 生产 header 发射路径丢弃逐字段诊断

- 证据：`RequestMetadata.to_headers(diagnostics)` 支持诊断（`agent/request_trace.py:107-157`），但 `OpenAILLM._request_headers` 以无参调用（`agent/openai_llm.py:39-47`），非法 session/workflow/node 等字段只被静默省略；spec 要求“省略该字段并记录诊断”（`specs/agentic-serving/spec.md:23`）。
- 失败场景：B/C 设置的值含换行/超长/非 ASCII 时，header 不发送且没有任何日志或 trace 诊断，集成方无法定位“metadata 为什么没生效”。
- 要求修复：在发射路径收集 diagnostics 并记录（日志或 trace 字段），补运行时测试。

### F9 [minor] `MetadataOverrides` 多生产者合并协议未定义，B/C 各自 set 会互相覆盖

- 证据：`set_metadata_overrides` 只能整体替换 `MetadataOverrides`（`agent/request_trace.py:206-215`）；spec 场景要求 B 设 epoch、C 设 priority/deadline 后三者同时可见（`specs/agentic-serving/spec.md:85-90`），但未规定 C 必须读取现值再合并，也未提供 merge helper。
- 失败场景：B 在 run 开始 `set_metadata_overrides(MetadataOverrides(prefix_epoch=3))`，C 随后 `set_metadata_overrides(MetadataOverrides(priority=7, deadline_ms=250))`，epoch 被静默清空；同一 run 的请求丢失 B 的 epoch。
- 要求修复：提供原子的 merge/update helper，或在 docs/spec 中明确“单一 owner 设置合并值 + B 更新时读取-合并”，并补 B/C 双生产者回归测试。

### F10 [minor] 测试覆盖缺口（实现存在但断言缺失）

- 证据/缺口：
  - “Anthropic/OpenAI 同 payload 同 hash”测试只是同一函数调用两次（`tests/agent/test_request_trace.py:186-196`），未走 Anthropic provider/loop 路径；Anthropic trace 记录（provider_not_instrumented、loop usage）也无端到端测试。
  - 通用 provider 异常 → `status="error"` 无测试；`tests/agent/test_request_trace.py:473-485` 只覆盖 `TimeoutError`。
  - cache 明细缺失 → trace `cache_read_tokens=null`/`unavailable` 无断言（2.7 要求）。
  - 健康超时、端口释放无显式断言；`--baseline` 非法值与 `--allow-large-workload` CLI 分支无测试。
  - `p99_reference_only` 标注与 usage 缺失指标（F2）无测试。
- 要求修复：为上述行为补最小回归测试，避免“实现存在但契约退化无人发现”。

### F11 [nit] 面试 one-pager 的 bullet 数量与 Q&A 主题偏离 brief

- 证据：`docs/interview-script/agentic-serving.md:9-15` 有 5 条简历 bullet（plan §5 要求 3–4 条）；`docs/interview-script/agentic-serving.md:38-53` 的 Q&A 未覆盖 plan §5 点名的“为什么 prefix cache / 为什么 workflow-aware / 为什么 router / CPU-only 怎么讲”。
- 影响：内容真实且可用，但与交付口径不完全一致；建议精简为 4 条并补上述 Q&A 或说明 B/C/D 的 Q&A 归各自 change。
- 要求修复：文档调整即可。

### F12 [nit] 证据命令含本机绝对路径，README 命令缺少可执行的依赖说明

- 证据：`docs/agentic-serving.md:185` 与 `benchmarks/results/serving_2026-12-03/README.md:10` 使用 `/root/code` 绝对路径；`README.md:181-184` / `README_EN.md:181-184` 的 `python -m nanoserve.server` 未说明需要 NanoServe 可导入（本机证据实际用了 `PYTHONPATH=/root/code`）。
- 影响：provenance 真实，但外部读者直接复制 README 命令可能失败；建议标注 nanoserve 安装/PYTHONPATH 前提，或把绝对路径改为占位说明。
- 要求修复：文档调整即可。

### F13 [nit] `.gitignore` 未忽略默认 `benchmarks/serving-runs/`

- 证据：`agent/main.py:948` 默认 `--runs-dir benchmarks/serving-runs`；`docs/agentic-serving.md:143` 也建议该目录；`.gitignore` 只有 `benchmarks/runs/`。
- 影响：按文档跑 benchmark 会在工作区留下未忽略的 raw run，存在误提交风险（AGENTS 要求不提交 benchmark runs）。
- 要求修复：`.gitignore` 增加 `benchmarks/serving-runs/`。

### F14 [nit] backlog 状态文字过时

- 证据：`docs/openspec-change-backlog.md` 第二十一批仍写“待实现（planning 完成，待独立 grill-adversarial PASS）”，而 adversarial 已 PASS、实现与证据已完成；6.4 归档时会移除该条，当前不影响功能。
- 要求修复：归档收尾时同步移除；如保留到 PR，可顺手更新状态文字。

## 复验

- 复验时间: 2026-12-03T05:25+08:00
- 复验对象: 修复 `34ceac94`、处置记录 `17ff7007`、docs merge `3883a674`；复验时 HEAD `3883a674`，工作树 clean
- 验证方式: 只读复核 diff/文档与独立最小复现；未改代码/设计/测试
- 定向测试（实现方同一命令独立复跑）:
  - `pytest tests/agent/test_request_trace.py tests/agent/test_serving_metadata.py tests/benchmark/test_serving_workload.py tests/benchmark/test_serving_replay.py tests/benchmark/test_serving_trace_wiring.py tests/benchmark/test_benchmark_runner.py tests/agent/test_config.py tests/web_tests/test_encoding_hygiene.py -q` → **189 passed**
  - `pytest tests/agent/test_openai_llm.py tests/benchmark/test_evaluation_metrics_report.py tests/benchmark/test_report.py -q` → **40 passed**
- 独立复现:
  - F1: 本地端到端 SSE error 帧 → trace `status="error"`、`error_type="sse_error_frame"`（修复前为 `server_error`），`provider_error_type="server_error"` 只存在于 `SSEChunkInfo`，trace JSONL 不序列化该字段。
  - F2: `compute_run_metrics` + usage 缺失 record → `tokens_per_completed_request is None`（修复前 `0.0`）。
  - F3: `render_report(aggregate_results([[TaskResult(serving_trace_truncated=True)]]))` 输出 “Serving Trace 可用性 / truncated_tasks”。
  - F4: `validate_replay_options(endpoint=..., endpoint_command="python restart.py", repeats=3)` 对不含 `{port}` 的 lifecycle command 放行。

### 复验 Finding 状态

| Finding | 原 severity | 状态 | 复验证据 |
|---|---|---|---|
| F1 SSE error_type | medium | **RESOLVED** | `agent/request_trace.py:458-472` 固定 `error_type="sse_error_frame"` 并把 provider 类型放入 `provider_error_type`（`:435`）；`tests/agent/test_request_trace.py:675`；独立端到端复现通过。 |
| F2 usage 缺失 token 成本 | medium | **RESOLVED** | `benchmarks/serving_replay.py:688-700` 仅在全部 ok 请求都有 input/output usage 时计算，否则 `null`；`tests/benchmark/test_serving_replay.py:547,555`；独立复现通过。 |
| F3 聚合报告 truncation 披露 | minor | **RESOLVED** | `benchmarks/disclosure.py:64-75,337-344,466-473` 新增 `serving_trace_rows` 并接入 Markdown/HTML 披露；`tests/benchmark/test_serving_trace_wiring.py:199`；独立 `render_report` 复现通过。 |
| F4 lifecycle command 无 `{port}` | minor | **RESOLVED** | `benchmarks/serving_replay.py:60-94` 改为仅“裸外部 endpoint”需 `--allow-nonfresh`；`tests/benchmark/test_serving_replay.py:536`；独立调用通过。 |
| F5 trace 可用率披露 | minor | **RESOLVED** | `benchmarks/serving_replay.py:858-860,810-811` 增加 `trace_availability="not_applicable"`、`trace_available=false`、`trace_note` 并渲染 Markdown；`tests/benchmark/test_serving_replay.py:405-406` 断言。 |
| F6 Anthropic 0 cached tokens | minor | **RESOLVED** | `agent/request_trace.py:841-848` 对 anthropic 写入 provider 报告的 0 + `provider_usage`；OpenAI 缺明细仍 null；`tests/agent/test_request_trace.py:700,742`。 |
| F7 TPOT at output_tokens==1 | minor | **RESOLVED** | `agent/request_trace.py:879-886` 与 `benchmarks/serving_replay.py:390-396` 在 usage 存在且 `<=1` 时置 null；`tests/agent/test_request_trace.py:767`、`tests/benchmark/test_serving_replay.py:566`。 |
| F8 header diagnostics | minor | **RESOLVED** | `agent/openai_llm.py:46-54` 收集并 warning 输出；`tests/agent/test_request_trace.py:794`。 |
| F9 MetadataOverrides 多生产者 | minor | **RESOLVED** | `agent/request_trace.py:221-252` 新增 `update_metadata_overrides` 读-合并-写；`tests/agent/test_request_trace.py:814`；`docs/agentic-serving.md:87` 明确 B/C MUST 使用。 |
| F10 测试覆盖缺口 | minor | **RESOLVED** | 新增 Anthropic 端到端/0 cache、OpenAI 缺 cache、通用异常、health timeout/端口释放、非法 baseline、`--allow-large-workload` CLI、p99 披露等测试；上述 189+40 全绿。 |
| F11 one-pager bullets/Q&A | nit | **RESOLVED（docs merge）** | `docs/interview-script/agentic-serving.md:9-15` 5 条 bullet 覆盖 A/B/C/D + 工程闭环（umbrella 范围）；`:29-50` 7 条 Q&A 覆盖 prefix cache / workflow-aware / router / CPU-only 等 plan 主题；无未完成占位。 |
| F12 绝对路径/依赖说明 | nit | **RESOLVED** | `<nanoserve-repo-root>` 作为显式替换变量并注明 `PYTHONPATH` 依赖（`docs/agentic-serving.md:352-356`、`benchmarks/results/serving_2026-12-03/README.md:12-16`）；README/README_EN 增加 NanoServe 可导入说明。 |
| F13 `.gitignore` | nit | **RESOLVED** | `.gitignore` 增加 `benchmarks/serving-runs/`。 |
| F14 backlog 文字 | nit | **DEFERRED（有边界）** | 条目将在 tasks 6.4 归档时整体移除；不改受保护文件、不重复事件，边界明确，不阻塞。 |

### 新增登记（非阻塞）

- **N1 [nit]** `docs/agentic-serving.md:127,405` 的 `provider_error_type` 是 `SSEChunkInfo`/`classify_sse_chunk` 的诊断字段（replay raw 可保留 provider 类型），trace JSONL 只序列化固定 `error_type`；建议文档明确字段归属，避免读者误以为 trace 记录含 `provider_error_type`。复验已确认 trace 记录无该字段。
- **N2 [nit]** 提交的 `benchmarks/results/serving_2026-12-03/report.json` 早于 F5 修复，disclosures 中没有新加的 `trace_availability`/`trace_available`/`trace_note`；当前代码会输出这些字段。历史 raw 证据仍有效，建议在证据 README 标注“该次 run 早于披露字段新增”或在后续复跑时重生成。
- **N3 [nit]** `docs/agentic-serving.md:397` 仍写 A “待最终复验”；本报告已 PASS，建议在 PR/归档时改为“复验 PASS（见 reviews/building-review.md）”。

## 闭环出口

PASS

- 复验后 medium+ = **0**：F1/F2 已修复并由独立端到端/函数级复现验证；F3–F13 已修复，F11 由 docs merge 覆盖，F14 明确 deferred；剩余仅 N1–N3 三项非阻塞 nit。
- 定向回归 189 + 40 全绿；docs merge 的 A/B/C/D 数字与各分支已提交证据/审阅一致（A 为 n=4 协议证据，B/C/D 为 CPU-only 相对机制对比），未发现新 medium+ 或占位/夸大。
