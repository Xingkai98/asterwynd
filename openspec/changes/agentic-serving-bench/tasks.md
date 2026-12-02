# Tasks: Agentic Serving 请求级 trace 与回放 benchmark

> 测试先行（TDD）：每条实现任务先落回归/新测试再落代码。实现必须在独立 worktree（`/root/code/worktrees/agentic-serving-bench`）与 `agentic-serving-bench/2026-12-03` 分支进行；不得修改其他 worktree 或 NanoServe 仓库。
>
> grill 与用户预授权已完成（2026-12-03）；首轮对抗审阅 BLOCKED（F1–F13），本版已修复，实现开工前必须重新运行对抗审阅并取得 PASS（0.4）。

## 0. 实现前门禁

- [x] 0.1 独立零记忆 subagent 完成设计追问，产出 `reviews/grill-design.md`（7 条 Confirmed Decisions + Q1–Q7 + 用户预授权）
- [x] 0.2 用户已预授权 Q1–Q7 按推荐答案收敛（记录于 `reviews/grill-design.md` 的 `## User Confirmation`，2026-12-03）；`workflow-events.jsonl` 已记录
- [x] 0.3 首轮独立设计对抗审阅完成，产出 `reviews/grill-adversarial.md`（verdict=BLOCKED，F1 blocker + F2–F4 major + F5–F13 medium）；已按 F1–F13 修复 proposal/design/tasks/spec delta
- [x] 0.4 重新运行独立设计对抗审阅并取得 `PASS`（medium+ 全部修复；若仍 BLOCKED，修复后重跑，不得进入实现）
- [x] 0.5 在 `proposal.md` / `design.md` 记录 `## Reference Implementation Research`（`research_tier: full`）与 `## Impact Analysis`

## 1. 规格与设计

- [x] 1.1 写 `proposal.md`：why、what changes、non-goals、issue #341、impact、RIR、验收口径
- [x] 1.2 写 `design.md`：架构、`serving-trace/1`、插桩点、service vs arrival-based 双口径、workload、指标/SLO/goodput、baseline/repeat、配置门控、失败模式、测试策略、备选方案、must-ship vs deferred
- [x] 1.3 写 spec delta：新建 `specs/agentic-serving/spec.md`（仅客户端发射契约 + producer seam + StablePrefixPlan），修改 `specs/observability/spec.md`（trace）与 `specs/benchmark/spec.md`（workload/replay/metrics）
- [x] 1.4 写 `tasks.md`（本文件）与 `workflow-events.jsonl`（seq 1 `change_created`、seq 2 `backlog_updated`）
- [x] 1.5 在 `docs/openspec-change-backlog.md` 登记本 change（受保护 artifact，事件覆盖）
- [x] 1.6 按对抗审阅 F1–F13 修复 proposal/design/tasks/spec delta：provider-neutral `StablePrefixPlan`、arrival-based SLO、可执行 fresh-endpoint 协议、`MetadataOverrides`/root session、workload 扩展字段与 clamp、usage/error/pooled ITL/SLO null 口径
- [x] 1.7 提交修复后的 planning artifacts（含 `reviews/grill-adversarial.md`，中文提交信息）

## 2. 测试（TDD：先落测试再落代码）

- [x] 2.1 **StablePrefixPlan/prefix_group（F1）**：selector ON 且 cacheable system block 变化 → hash 变化；selector ON 且稳定 tool 数为 0 → tools 为空但 `selector_enabled=true`；leading plain-string system message 纳入；非 text block digest 稳定；无 tokenizer 参与；相同 outbound payload 在 Anthropic/OpenAI 路径得到相同 hash；OpenAI 路径真实产生 `x-asterwynd-prefix-group`
- [x] 2.2 **metadata 生产者 seam 生命周期（F4）**：`MetadataOverrides` 由 run/orchestration scope set 一次、reset 一次；`_call_llm` 只快照合并、不 reset；同一 run 连续 3 次 LLM 请求都携带同一 epoch/priority/deadline（第 2/3 次不丢失）；未设置时 metadata 字段为 null 且省略 header，显式 0 时发送 header
- [x] 2.3 **root session、继承与并发隔离（F4）**：根 `AgentLoop.run` 对稳定 root session set 一次、reset 一次；子 agent 继承 root session 与父 run 的 overrides，且子 loop 不覆盖父已设置的 session；子 agent 不使用 process-local `subagent_id` 作为 `x-asterwynd-session-id`；两个并发 subagent 在各自 task context 写入不同 overrides/session，provider 捕获的 headers 不串味；trace 与 header 同值
- [x] 2.4 **header sentinel 与非法值（F11）**：未设置 vs 显式 0 逐字段区分（未设置省略、显式 0 发送）；非 ASCII、控制字符、超长、坏 `prefix_group`、负 `prefix_epoch`/`deadline_ms` 逐字段省略并记录诊断，不抛出、不截断成另一个合法值；`request_id` 非法时内部重生成
- [x] 2.5 **SSE 语义 delta 与 error 帧**：role-only、空 delta、finish-only、usage-only、`[DONE]` 不计；content/reasoning/tool_calls 任一非空计首 token；HTTP 200 顶层 `error` 帧记 `status="error"`；tool-call-only 回合有 TTFT；ITL/TPOT 两种来源
- [x] 2.6 **trace 生命周期**：`_call_llm` begin/finalize；provider 异常 → error；超时 → `status="timeout"`；`CancelledError` → cancelled 且继续抛；observer 异常被吞掉；sink 缺失 no-op；trace 不写正文
- [x] 2.7 **usage/cache 与 `Usage` 不变（F10）**：OpenAI cached tokens 只进 trace 的 `cache_read_tokens`/`cache_source="provider_usage"`；`LLMResponse.usage` 的四个字段在 trace 开关前后逐字段不变；缺失 → null + `unavailable`（断言不是 0）
- [x] 2.8 **provider 回归**：现有 `tests/agent/test_openai_llm.py` 事件序列断言保持绿；未新增 `LLMStreamEvent` 类型/字段；trace/metadata 关闭时请求 body/headers 与基线逐字节一致（fake transport 捕获）
- [x] 2.9 **runner/子 agent 接线与 truncation**：benchmark task output 下生成 `serving_trace.jsonl`；父 loop 有 sink、子 loop 无构造参数仍写入；`build_llm` 的 `emit_metadata_headers` 透传；超 `trace_max_bytes` 后 `.truncated` 标记 + run 级 `serving_trace_truncated` 聚合 + 超限 task 列表
- [x] 2.10 **workload loader（负向优先，F5/F11）**：合法 chat-only 接受（含 `generated_from_trace`/`source_trace_schema`/`metadata`/`length_truncated` 已知扩展字段）；`tools`/`tool_calls`/`tool_choice`/`role="tool"`/非字符串 content/`stream=false` 逐项拒绝；空 requests 拒绝；metadata 字段类型/ASCII/长度/sha256/负值逐项拒绝；超请求数/prompt bytes/max_tokens/max_in_flight 上限 fail；未知字段拒绝；arrival 稳定排序
- [x] 2.11 **trace→shape 分片导出（F5）**：~200 条合成 trace → 多个分片（每片 ≤32，或 ≤64 with allow-large）、每片可 load、总数 200、manifest/`part_index`/`part_count`/`original_request_count` 正确；arrival 重基到片首并记录 `part_start_offset_ms`；长度映射/clamp（prompt ≤1024 bytes、max_tokens ≤64）、`length_truncated`、原始长度 metadata、工具计数旁注；roundtrip export→load→fake endpoint；不生成 tools/tool_calls；不含正文
- [x] 2.12 **replay arrival-based 口径（F2）**：`queue_delay_ms`、`ttft_from_send_ms`、`ttft_from_scheduled_ms`；serial 臂大 queue delay → arrival-based SLO 失败（不是 100%）；scheduled 安全阀同理；open-loop 不因完成阻塞后续到达
- [x] 2.13 **freshness 与 endpoint 生命周期（F3/F12）**：`--endpoint` + repeats>1 无 lifecycle/nonfresh 在 repeat 1 前 fail；`{port}` 替换、进程组启动/终止、端口释放、健康超时；`/stats` 200 fresh / 200 warm / 401 / 5xx / 404 分支；`--allow-nonfresh` 产 exploratory 且 median=null
- [x] 2.14 **fake endpoint 集成（F6/F7）**：默认发送 `stream_options.include_usage`，usage-only chunk 在 `[DONE]` 前解析；500、坏 SSE、超时、error frame 逐项覆盖；注入 ≥100ms/≥50ms 延迟的测量正确性容差
- [x] 2.15 **指标/报告（F8/F9）**：两组不同长度 ITL 样本的 pooled p50/p95/p99 等于直接 pooled 计算；无 SLO → attainment/goodput=null + `throughput_req_s`；配置阈值但测量不可用 → 不满足；error/timeout 入分母；median fallback（TTFT null → E2E）；n<100 p99 警示；JSON 可复现、Markdown 渲染
- [x] 2.16 **CLI**：`benchmark-serving` 参数校验（repeats 1..3、baseline、endpoint/endpoint-command/`{port}` 组合、allow-nonfresh/allow-unverified-freshness/allow-large-workload、`--from-trace`）

## 3. 实现

- [x] 3.1 `agent/request_trace.py`：`serving-trace/1` 常量与记录 schema、`RequestMetadata`（epoch/priority/deadline nullable）、`MetadataOverrides`（run-scoped，owner set/reset 一次）、root session ContextVar（根 run set/reset 一次）、run-scoped sink ContextVar、append-only writer（锁/每文件上限/truncated 标记/诊断）、`StablePrefixPlan`/`prefix_group`（provider-neutral canonical JSON）
- [x] 3.2 `agent/openai_llm.py`：在 `chat` / `_stream_chat_impl` 的 attempt 起点、语义 delta 分类点、usage 解析处接入 trace handle；识别顶层 `error` 帧；cached tokens 只写 trace；不新增/修改 `LLMStreamEvent`；不改 `Usage`
- [x] 3.3 `agent/loop.py`：`_call_llm` begin/finalize、**只快照合并** overrides/root session（不 reset 它们；仅 reset 本次请求 handle）、`StablePrefixPlan` 计算（不检查 `supports_cache_control`）、tool 汇总、取消/超时/异常路径；trace 关闭时不新增可观察行为
- [x] 3.4 `agent/openai_llm.py`：配置开启时把 `RequestMetadata.to_headers()` 合并进逐请求 HTTP headers（逐字段校验；不改变共享 client 的 base headers；关闭时零改动）
- [x] 3.5 `agent/config.py`：新增 `serving` 配置 dataclass 与 YAML 解析/校验（`trace_enabled` / `trace_max_bytes` / `emit_metadata_headers`），默认关闭；`agent/main.py` 的 `build_llm` 透传 emit 开关
- [x] 3.6 `benchmarks/agent_runner.py`：按配置在 task output 目录安装 `serving_trace.jsonl` sink，run 结束 reset；子 agent 继承；run 级 truncation 聚合
- [x] 3.7 `benchmarks/models.py` / `benchmarks/report.py`：`TaskResult` / run-level report 承载 `serving_trace_truncated` 与超限 task 列表；Markdown/JSON 披露
- [x] 3.8 `benchmarks/serving_workload.py`：`serving-workload/1` schema/loader（chat-only、`stream=false` 拒绝、已知扩展字段白名单、metadata 校验、上限、稳定排序）、trace→shape 导出（**≤32/≤64 分片 + manifest + arrival 重基**、clamp + `length_truncated` + ~200 条 roundtrip）
- [x] 3.9 `benchmarks/serving_replay.py`：open-loop driver、endpoint/endpoint-command/`{port}`、freshness 分支、`stream_options.include_usage`、service/arrival 双口径计时、raw `itl_ms[]`、error frame、超时/重试
- [x] 3.10 `benchmarks/serving_replay.py`：pooled ITL、arrival-based SLO/goodput（无 SLO 时 null + throughput）、median/fallback、serial baseline、JSON + Markdown 报告与披露字段
- [x] 3.11 `agent/main.py`：`benchmark-serving` 子命令（workload、endpoint/endpoint-command、repeats、baseline、slo 覆盖、runs-dir、`--from-trace`、allow-nonfresh/allow-unverified-freshness）
- [x] 3.12 文档：新增 `docs/agentic-serving.md`（含 StablePrefixPlan canonical 形态、arrival-based 口径、endpoint-command 协议、NanoServe byte tokenizer/`max-model-len` 提醒）；更新 `docs/benchmark-plan.md`、`README.md` / `README_EN.md`、`CONTEXT.md`、`docs/interview-script/agentic-serving.md` 与架构图
- [x] 3.13 若实现中发现新影响面，先回写 `## Impact Analysis` 与本任务清单，再继续（实现中未发现新影响面）
- [x] 3.14 若实现中修正 RIR 结论，先回写 `## Reference Implementation Research`（无需修正）

## 4. Benchmark 证据

- [x] 4.1 fake endpoint 测量正确性：注入首 delta ≥100ms、后续间隔 ≥50ms，断言 `ttft_from_send_ms`/ITL 在 ±25ms 或 ±10% 容差内（测试用 1000ms/100ms 注入 + keep-alive + 3 次中位；宿主高负载下曾观测约 55ms 调度抖动，已在 docs/agentic-serving.md 记录，不重试掩盖）
- [x] 4.2 NanoServe `--tiny` 冒烟：4 请求 × 8 output token × 1 repeat；使用 `--endpoint-command` 或 fresh 外部端点；记录 freshness、n、p99 警示与 CPU-only 标注（无 NanoServe 可用时如实记录 N/A，不伪造数字）
- [x] 4.3 正式小规模 workload：≤32 请求、prompt ≤8KB、output ≤64、concurrency ≤8；`--endpoint-command` 跑 scheduled 3 次 fresh repeat + serial baseline 3 次 fresh repeat；报告取中位并保留 6 份 raw
- [x] 4.4 报告披露：CPU-only、相对机制对比、n 与 p99 小样本、workload sha256、freshness/cache/protocol 状态、arrival-based vs service 双口径、usage 可用性、trace 可用率；不跨硬件/不跨 provider
- [x] 4.5 既有 benchmark smoke：`asterwynd benchmark benchmarks/tasks/gate-smoke --agent fake --source-repo . --runs-dir /tmp/bench-smoke` 通过 2/2；全量 75 任务在本机 4 vCPU 上超时未跑完，改用既有 gate-smoke 子集验证路径未回归
- [x] 4.6 守卫：workload 超上限 fail 而非静默截断；trace 单文件 ≤10MB；`--endpoint`+repeats>1 在启动前拒绝；`Usage` 不变有回归证据

## 5. 验证

- [x] 5.1 运行定向测试：`pytest tests/agent/test_request_trace.py tests/agent/test_serving_metadata.py tests/benchmarks/test_serving_workload.py tests/benchmarks/test_serving_replay.py -q`（文件名为实现时落定的最终名）
- [x] 5.2 运行全量测试：`python3 -m pytest -q --ignore=tests/agent/browser --ignore=tests/agent/mcp`（4429 passed, 8 skipped；被忽略目录中 2 项 browser 依赖未安装 `playwright`、5 项 MCP 依赖环境无 `uv`，均与本 change 无关）
- [x] 5.3 运行 OpenSpec strict validate：`OPENSPEC_TELEMETRY=0 npx --yes @fission-ai/openspec@1.4.1 validate --all --strict`
- [x] 5.4 运行瘦项目规则 checker：`python3 scripts/check_openspec_artifacts.py --base-ref origin/master --require-base`
- [x] 5.5 确认单测不依赖真实网络；fake endpoint 全部本地
- [x] 5.6 确认 trace/metadata 关闭时既有测试/请求逐字节不变，`Usage`/cost/benchmark cache 数字不变（回归证据）

## 6. 审阅闭环、收尾与 PR

- [ ] 6.1 跑 `/review-loop`（独立零记忆 reviewer → 开批 → 全修 → 修复验证），产出 `reviews/building-review.md`，`## 闭环出口` 必须为 `PASS`；最多 2 轮，未收敛记 deferred
- [ ] 6.2 tasks 最终化并归档 move 后，按归档目录名重建 witnessloop 形态 manifests（grill / grill-adversarial / building）
- [ ] 6.3 把 spec delta 同步到 current specs：新建 `openspec/specs/agentic-serving/spec.md`（仅 A 的客户端契约），更新 `openspec/specs/observability/spec.md`、`openspec/specs/benchmark/spec.md`；检查 `openspec/project.md` 能力域地图并补入 `agentic-serving`/`observability`（或记录不强制同步的理由）；落 `current_spec_synced` 事件
- [ ] 6.4 归档到 `openspec/changes/archive/2026-12-03-agentic-serving-bench/`，从 `docs/openspec-change-backlog.md` 移除并同步并行批次；落 `change_archived` / `backlog_updated` 事件
- [x] 6.5 确认 Impact Analysis / RIR 无占位、无自认未完成短语；文档关键词扫描完成（`TBD`/`待确认` 仅命中 proposal 的「待确认影响面：无」明确结论）
- [ ] 6.6 推送分支并创建 PR（base master；PR 描述含目标、设计、测试、benchmark、边界、issue #341 链接）；不发合并
- [ ] 6.7 (post-merge) PR 合入后给 issue #341 添加完成说明 comment 并关闭
- [ ] 6.8 (post-merge) 确认本地 master 已快进到 origin/master、active change 目录不存在、backlog 干净
