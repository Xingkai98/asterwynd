# Building Review Response: agentic-serving-bench

- 响应时间: 2026-12-03T05:05+08:00
- 修复提交: `34ceac94`（基线 `ee2b28be`）
- 性质: 实现方对 `reviews/building-review.md` 的逐项处置；不修改 reviewer 报告本身。
- 定向验证: `pytest tests/agent/test_request_trace.py tests/agent/test_serving_metadata.py tests/benchmark/test_serving_workload.py tests/benchmark/test_serving_replay.py tests/benchmark/test_serving_trace_wiring.py tests/benchmark/test_benchmark_runner.py tests/agent/test_config.py tests/web_tests/test_encoding_hygiene.py -q` → **189 passed**；`tests/agent/test_openai_llm.py tests/benchmark/test_evaluation_metrics_report.py tests/benchmark/test_report.py` → **40 passed**。未跑全量。

## Medium

- **F1 已修复**：`classify_sse_chunk` 现在固定 `error_type="sse_error_frame"`，provider 的 `error.type` 保留在新字段 `provider_error_type` 并拼入 message 诊断；trace 不再写 provider 类型。回归：`test_sse_error_frame_trace_uses_fixed_error_type`、`test_classify_sse_delta_rules`。Replay raw 仍保留 provider 类型（review 允许）。
- **F2 已修复**：`tokens_per_completed_request` 仅当所有 ok 请求都报告 input/output usage 时计算；任一侧缺失（含部分可用）返回 `null`，不补 0、不用部分和。回归：`test_usage_unavailable_tokens_per_request_is_null_not_zero`、`test_partial_usage_totals_do_not_impute_zero`。
- **F3 已修复**：`benchmarks/disclosure.py` 新增 `serving_trace_rows`，markdown/HTML 聚合报告均输出 “Serving Trace 可用性”（truncated 标记 + 超限 task 列表；未启用显示 not enabled）。回归：`test_aggregated_evaluation_report_discloses_serving_trace_truncation`。

## Minor / Nit

- **F4 已修复**：带 `--endpoint-command`（即使不含 `{port}`）+ 外部 `--endpoint` 的 `repeats>1` 不再被拒；仅“裸外部 endpoint、无 lifecycle”需要 `--allow-nonfresh`，每 repeat 仍由 `/stats` freshness 兜底。回归：`test_lifecycle_command_without_port_allows_fresh_repeats`。
- **F5 已修复**：replay disclosures 增加 `trace_availability="not_applicable"`、`trace_available=false`、`trace_note`，并写入 Markdown；报告测试断言。
- **F6 已修复**：Anthropic `Usage.cache_read_input_tokens` 即使为 0 也写 `0 + provider_usage`；OpenAI 仅在 `prompt_tokens_details.cached_tokens` 存在时写，缺失仍 `null/unavailable`。回归：Anthropic 0 与 OpenAI 缺明细两个用例。
- **F7 已修复**：usage 的 `output_tokens<=1` 时 TPOT 为 `null`（`tpot_source="unavailable"`）；只有 usage 缺失才回退 `delta_count`。trace 与 replay 同步修改，回归覆盖两处。
- **F8 已修复**：`OpenAILLM._request_headers` 收集 `to_headers()` diagnostics 并以 warning 日志输出；回归 `test_header_diagnostics_are_logged`。
- **F9 已修复**：新增 `update_metadata_overrides(...)` 读-合并-写 helper（支持显式 `None` 清空），docs 明确 B/C 多生产者 MUST 使用；回归 `test_update_metadata_overrides_merges_multi_producer_fields`。
- **F10 已补测**：Anthropic trace 端到端（provider_not_instrumented/loop usage/0 cache）、通用 provider 异常 → error、OpenAI 缺 cache 明细 → null、健康超时与端口释放、非法 `--baseline`、`--allow-large-workload` CLI 分支、p99 小样本披露。剩 `--allow-large-workload` 的 loader 上限本身已有函数级测试，CLI 现补 33 条 trace 分支。
- **F12 已修复**：results/docs 命令改用 `<nanoserve-repo-root>` 占位并注明 `PYTHONPATH` 依赖；README/README_EN 增加 NanoServe 可导入说明。
- **F13 已修复**：`.gitignore` 增加 `benchmarks/serving-runs/`。

## Registered / Deferred（有明确边界）

- **F11 [nit] 面试 one-pager**：按协调方安排由 docs 分支合并统一处理；本分支不再改动 bullet/Q&A 主题，以免与并行 docs 改动冲突。
- **F14 [nit] backlog 状态文字**：`docs/openspec-change-backlog.md` 是受保护 artifact；该条目将在 6.4 归档时整体移除（tasks 6.4），避免在实现 PR 中重复修改受保护文件并补事件。

## 结论

F1/F2（medium）与 F3–F10、F12、F13 已修复并有定向回归；F11/F14 已登记边界。请 reviewer 只做修复验证。
