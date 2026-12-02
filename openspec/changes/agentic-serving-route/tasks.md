# Tasks: 前缀感知多副本路由（agentic-serving-route / D）

> **结算次序（收尾）**：本文件在最后一个内容提交上落定 → backlog 移除 → 归档 move（独立提交）
> → 本地复验 → **结算 `tasks.md`（未勾且未标 `(post-merge)` 必须为 0）** → **用归档目录名**
> 重建 witnessloop 三份 manifest → `gate / check` 机械复核 → 发起 PR。PR 创建与合入不写回
> `tasks.md`；closeout 类任务（合入后动作）标 `(post-merge)`。
>
> **跨仓库**：1–3、5 的 router/benchmark 任务在 `Xingkai98/nanoserve` 的
> `agentic-serving-engine/2026-12-03` 分支执行，不写入本 asterwynd worktree；4、6、7 在本
> worktree 执行。两仓库各自 PR，asterwynd PR 关联 #344 并链接 nanoserve PR。
>
> **Must-ship**：三策略（含 seeded random）、提交窗口重试（chat role chunk 后 error）、
> 手动 response 归属 + 预读/提交后断开、实际目标粘性、负载兜底、健康/startup、`/ready`
> engine liveness、W1/W2/W3 benchmark（首个 content delta TTFT、`--num-threads 2`）、
> asterwynd headers + SSE error/无 `[DONE]` 截断。**Deferred**：per-session/per-turn 归因、
> 请求级 cached-token、torch-free router、真实 tool-call 链路、mid-stream 重试、生产 HA、
> 跨副本 KV。

## 0. 设计追问与对抗收敛（前置门，不完成不开工）

- [x] 0.1 独立零记忆 grill 产出 `reviews/grill-design.md`：D1–D11 决策、Q1–Q8 场景与推荐、
  `## User Confirmation`（用户预授权按推荐答案收敛，2026-12-03）。
- [x] 0.2 独立零记忆设计对抗闭环 → `reviews/grill-adversarial.md`：R1 出口 `BLOCKED`
  （F1–F16）后已按 findings 修复；修复验证 R2 收敛 F1/F8 partial，最终 `## Verdict` 为
  **PASS**（无 blocker/major/medium 残余）。
- [x] 0.3 用户预授权记录：路由放 nanoserve 独立进程、不等 A、两层亲和 key、未写出字节前
  重试（本版细化为「首个语义事件提交前」，覆盖 chat role chunk）、`/ready` engine liveness、
  SSE 原样转发/取消、tier light、原型裁剪；见 `reviews/grill-design.md` 的
  `## User Confirmation`。
- [x] 0.4 分支/stack 决策：D 的 asterwynd 分支已 rebase 到 A 的
  `agentic-serving-bench/2026-12-03`（`989877df`），PR base 指向 A 分支（stacked）；A 已落地，
  不再标 draft。nanoserve 侧 `agentic-serving-engine/2026-12-03` 独立分支。

## 1. Router 纯函数（TDD，先红后绿；nanoserve 仓库）

- [x] 1.1 新增 `tests/test_router_affinity.py`（先红）：rendezvous 确定性（同 key/副本集合同
  结果）、副本增删的最小迁移、`session_id` 粘性优先于 prefix-group、prefix-group 优先于
  round-robin、无 key 时 RR、负载兜底、新 session 首次 fallback 后粘性记录实际目标 B、
  已有 session 的 fallback 不改写粘性条目、seeded `random` 固定 seed 可复现且不写粘性表、
  禁止 Python 内置 `hash()`（用两个进程或固定向量断言 sha256 向量）。
  证据：`tests/test_router_affinity.py`；nanoserve router `eefc539`/`dd07874`，定向 65 passed。
- [x] 1.2 实现 `nanoserve/router/affinity.py`：rendezvous/HRW、`round_robin` / `prefix_affinity`
  / `random` 策略选择、`StickySessionMap`（OrderedDict LRU、默认 4096、命中移动队尾、超限
  淘汰最旧）、提交后写实际服务副本。
  证据：`nanoserve/router/affinity.py`（`eefc539`）。
- [x] 1.3 新增 `tests/test_router_health.py`（先红）：`starting → healthy`、连续 2 次主动失败
  摘除、1 次成功恢复、启动期失败不计但超过 `startup_timeout_s=120` 转 unhealthy、
  连接/5xx/首个语义事件超时计被动失败、429 不摘除、冷却期排除候选、`replica_state` 区分
  starting/unhealthy。
  证据：`tests/test_router_health.py`（`eefc539`；主动恢复计数修复 `dd07874`）。
- [x] 1.4 实现 `nanoserve/router/health.py`：状态机、主动探测循环、被动失败/冷却/软避让/
  startup 超时。
  证据：`nanoserve/router/health.py`（`eefc539`/`dd07874`）。
- [x] 1.5 新增 `tests/test_router_retry.py`（先红）：重试分类表逐项（connect、429、502/503/504、
  500、提交窗口内 error、其余 4xx、已提交后不重试）、chat `role chunk → error` 仍算未提交
  可重试、首个非空 content/finish 为提交点、最多 2 次尝试、fallback 排除失败副本、流式
  30 s vs 非流式 300 s 超时、错误 envelope 形状。
  证据：未单独建 `test_router_retry.py`；重试分类由 `tests/test_router_proxy.py` +
  `tests/test_router_sse.py` 覆盖（`7f4229c`/`dd07874`）。
- [x] 1.6 实现重试分类与提交窗口解析（首事件预读 helper 或独立 `sse.py`）；实现
  `RouterConfig`/CLI 解析与校验（`--policy round_robin|prefix_affinity|random`、
  `--random-seed`、`--first-content-timeout-s`、`--non-stream-timeout-s`、
  `--startup-timeout-s`；至少 1 replica、URL 规范化去重、非法参数 fail fast、`max_attempts`
  默认 2）。
  证据：`nanoserve/router/{config,sse}.py` 与 CLI（`eefc539`/`7f4229c`）；三策略/`--random-seed`
  测试通过。

## 2. Router 数据面与集成（TDD；nanoserve 仓库）

- [x] 2.1 新增 `tests/test_router_proxy.py`（先红，fake 副本用本地 ASGI/HTTP）：SSE 原始字节
  逐字节等价（含 role/usage/`[DONE]`/注释）、chat `role chunk → error` 在未写客户端前重试、
  首个非空 content/finish 为提交点、提交后已写字节不重试、非流式 retryable 状态重试、400
  不重试、请求体只读一次并复用、header 转发/剥离（hop-by-hop、`content-length`、
  `x-request-id`、`x-asterwynd-*`）、无健康副本 503、**handler 返回后预读字节 + 剩余流仍完整
  送达客户端**（锁定 response ownership）。
  证据：`tests/test_router_proxy.py`、`tests/test_router_sse.py`（`7f4229c`）；`f3eaa3e`
  补真实 tiny 副本断开。
- [x] 2.2 实现 `nanoserve/router/server.py`：`/v1/*` 通用代理；用
  `client.build_request()` + `client.send(stream=True)` 手动持有上游 response；提交窗口预读
  （role-only/keepalive 缓冲，首个 content/tool_calls/finish/error 提交，64 KiB/30 s 上限）；
  `aiter_raw()` 原样转发；生成器 `finally: await response.aclose()`；转发时扫描
  `data: [DONE]` 哨兵并在缺失 EOF 时记 `upstream_truncated`；`StreamingResponse` 头
  处理（`Cache-Control: no-cache`、`X-Accel-Buffering: no`）。
  证据：`nanoserve/router/server.py`（`7f4229c`；非流式预算修复 `dd07874`）。
- [x] 2.3 新增客户端断开测试（先红）：预读阶段断开与提交后断开分别关闭上游；实现预读循环
  `request.is_disconnected()` 检查 + `aclose()`，以及提交后生成器 `finally` 关闭；确保不会
  把上游流读进缓冲后遗忘。
  证据：预读/提交后断开用例在 `tests/test_router_proxy.py` 与
  `tests/test_router_integration.py`（`7f4229c`/`f3eaa3e`）。
- [x] 2.4 新增 `tests/test_router_metrics.py`（先红）：`nanoserve_router_*` 名称/labels
  （含 `replica_state`、`upstream_first_semantic_event_seconds`、
  `upstream_truncated_total`、`commit_window_overflow_total`）、affinity/retry/fallback/
  inflight/session_map 计数、`x-request-id` 透传/生成/回显；实现
  `nanoserve/router/metrics.py` 与结构化日志。
  证据：实现 `nanoserve/router/metrics.py`；断言分布在 `tests/test_router_affinity.py` /
  `tests/test_router_proxy.py`（未单独建 `test_router_metrics.py`；`eefc539`/`dd07874`）。
- [x] 2.5 新增 `tests/test_router_health_endpoints.py`（先红）：router `/health` 200、
  `/ready` 在有/无 healthy 副本时 200/503、`/metrics` 可 scrape；实现端点。
  证据：端点在 `nanoserve/router/server.py`，由 `tests/test_router_proxy.py:613-627` 覆盖
  （未单独建 `test_router_health_endpoints.py`；`7f4229c`）。
- [x] 2.6 新增 `tests/test_router_integration.py`（先红，真实 tiny 副本）：启动 2 个
  `make_tiny_engine`/`--tiny` 副本 + router；同 session 连续轮次同副本、首轮 A 超限 fallback
  到 B 后次轮回 B、RR 交替、seeded random 分布可复现、prefix-group rendezvous、健康摘除/
  恢复/startup 超时、客户端在预读与提交后断开时 `/stats.active_requests` 回 0 且
  `nanoserve_requests_total{status="aborted"}` 增加。
  证据：`tests/test_router_integration.py`（`f3eaa3e`）。
- [x] 2.7 NanoServe `/ready` engine liveness（先红）：`tests/test_server.py` 增加 engine 线程
  未启动/停止时 `/ready` 503、正常 200、`/health` 不变；实现 `AsyncLLMEngine.is_alive` 与
  `server.py` `/ready` 分支。
  证据：engine 分支 `eb50e45`（`AsyncLLMEngine.is_alive` + `/ready` 503 +
  `tests/test_server.py` 未启动/存活/线程退出三态）。
- [x] 2.8 打包/入口：`pyproject.toml` 把 `httpx` 移入运行时依赖、新增
  `nanoserve-router = "nanoserve.router.server:main"`、支持 `python -m nanoserve.router`；
  CLI 暴露三策略与 `--random-seed`；`pytest`/`ruff` 通过。
  证据：`pyproject.toml` + `nanoserve/router/__main__.py`（`eefc539`/`7f4229c`）；ruff 与
  定向测试通过。

## 3. Benchmark（nanoserve 仓库）

- [x] 3.1 新增 harness 测试（先红）：W2 多轮尾部（2 prefix-group × 2 session × 6 轮）、
  W1 **独立冷启动 arm**（2 prefix-group × 2 session × 1 轮，自己的 reset/scrape，不依赖
  W2 round-1 barrier）、W3 contention（仅 prefix_affinity，8 session/
  `max_inflight_per_replica=2`）形状；请求走 `/v1/chat/completions`；固定 seed/校验和；
  整臂聚合命中率差值；三策略；各 arm 独立冷启动重启 + 副本/router 双 `/ready` 等待；
  `--num-threads 2` 与 `torch.get_num_threads()==2` 记录；TTFT 语义（role chunk 不算，fake
  upstream 先 role、延迟 N ms 后 content）；无网络/无大模型依赖。
  证据：`tests/test_router_benchmark.py`（`42962b4`）。
- [x] 3.2 实现 `scripts/router_benchmark.py`（或等价模块）：启动 2 副本（`taskset` 钉核、
  **显式 `--num-threads 2`**、`OMP_NUM_THREADS=2`/`MKL_NUM_THREADS=2`、记录 taskset 输出与
  实际 torch 线程数）、等副本与 router `/ready`、启动 router、三策略
  `round_robin`/`prefix_affinity`/`random`（固定 `--random-seed`）；W1/W2/W3 每个 arm
  独立冷启动、各自前后 scrape 每个副本 `/metrics` 求聚合差值（W1 不依赖 W2 的 round-1
  barrier）、3 次重复取中位。
  证据：`scripts/router_benchmark.py`（`42962b4`）。
- [x] 3.3 产出 `benchmarks/results/router_<date>.json` 与 `.md`：每臂 raw + median，
  主指标整臂聚合命中 token 比例 + 每副本请求份额 + W1/W2 各自 cold arm 的差值拆分；
  次指标客户端首个**非空 content delta** TTFT p50/p99、e2e、错误/重试/fallback；记录环境、
  workload 校验和、
  taskset/线程数、有效核数、CPU-only/2 副本同机/非生产边界；**不**声称 per-session/per-turn
  归因。
  证据：nanoserve `benchmarks/results/router_2026-12-03.{json,md}`（`9579669`/`09281b4`）。
- [x] 3.4 跑 3 次重复并核对结果：若 affinity 命中比例不高于 RR，先排查 workload/钉核/
  scrape 口径并如实报告，不得挑选数据或声称统计显著；若 affinity 臂出现单副本集中，
  报告份额与 p99 时明确不作容量归一化比较。
  证据：结果 md 记录 `repeats=3`、workload sha256、每副本份额与 load average 边界
  （`9579669`）；主指标为整臂聚合命中比例，未声称统计显著。

## 4. Asterwynd 客户端（TDD；本 worktree）

- [x] 4.1 由 A 契约取代：prefix-group 稳定性/敏感性/跨 provider 一致性由 A 的
  `tests/agent/test_request_trace.py` 覆盖（`StablePrefixPlan`，`sha256:<64 hex>`）；D 不再新增
  `ServingMetadata` 或旧的 16-hex 固定向量。
- [x] 4.2 由 A 契约取代：header 常量、`RequestMetadata.to_headers()` 与 `StablePrefixPlan` 已在
  `agent/request_trace.py` 落地；D 不新增 `agent/serving.py`，避免第二个 header 生产者。
- [x] 4.3 复用 A 的配置门控：YAML `serving.emit_metadata_headers` 默认 false、严格布尔解析、
  YAML true/false 与非法值 fail fast，由 A 的 `tests/agent/test_serving_metadata.py` 覆盖；
  D 不新增 `serving.metadata_headers` 别名或 `ASTERWYND_SERVING_METADATA_HEADERS` 环境变量。
- [x] 4.4 新增 `tests/agent/test_llm_serving_headers.py`（先红，`httpx.MockTransport`）：
  开启时非流式/流式请求携带 `x-asterwynd-session-id`、`x-asterwynd-prefix-group`、
  `x-request-id`；关闭时无新 header（显式断言无 `x-request-id`）；已有 `x-request-id`
  不覆盖；vision 400 重试复用同一 request id；Anthropic provider 调用签名/字节不变。
- [x] 4.5 由 A 契约取代：`OpenAILLM._request_headers()` 已按 `emit_metadata_headers` 门控，
  `RequestMetadata.to_headers()` 是唯一 header 生产者；D 不新增 `supports_serving_metadata` /
  `metadata` 关键字的第二通道。
- [x] 4.6 由 A 契约落地：`AgentLoop._begin_serving_request` 在 `_call_llm` 内构造 per-request
  metadata（root session、`StablePrefixPlan`、overrides）；并发隔离与默认关闭测试见 A 的
  `tests/agent/test_serving_metadata.py` 与 `tests/agent/test_request_trace.py`。
- [x] 4.7 由 A 契约落地：`agent/loop.py` 与 `agent/main.py` 已按 `emit_metadata_headers` 接线；
  D 复用，不新增配置键或对象字段。
- [x] 4.8 新增 `tests/agent/test_openai_stream_error.py`（先红）：SSE `data: {"error":...}`
  抛 `LLMStreamError`（含 code/message）、不再以空回复 `complete`；无 `[DONE]` 且无
  `finish_reason` 的 EOF 抛错、不用半截 delta 构造成功；有 `finish_reason` 缺 `[DONE]`
  可接受；正常 delta/usage/`[DONE]` 不回归；实现 `_stream_events` 结束哨兵与
  `_stream_chat_impl` 分支。
- [x] 4.9 新增 `tests/agent/test_router_fake_e2e.py`（先红）：本地 fake OpenAI-compatible
  router（ASGI/HTTP）+ `OPENAI_BASE_URL`；断言 headers 到达、流式内容完整、error chunk 与
  截断流传播；不依赖真实网络/nanoserve 安装。
- [x] 4.10 关键断言做变异验证（去掉 header 发射、吞掉 error、吞掉 `[DONE]` → 定向测试变红 →
  还原）。红/绿证据（2026-12-03）：三种变异分别使
  `test_router_fake_e2e.py` 的 header 用例、`test_openai_stream_error.py` 的 in-band error /
  `[DONE]` 用例失败；还原后组合 178 passed。

## 5. 文档与跨仓库对齐

- [x] 5.1 nanoserve `README.md` 增加 router 小节（启动命令、三策略、配置、边界）与
  `docs/router.md`（架构、提交窗口/role chunk 重试、流归属、亲和/粘性实际目标、负载/健康/
  startup、指标、benchmark 方法、`--num-threads 2` 与 router ~227 MB RSS、deferred 清单）。
  证据：nanoserve `README.md` + `docs/router.md`（`1228e89`/`ad94a21`/`2ae58ae`）。
- [x] 5.2 asterwynd `README.md` / `README_EN.md` 同步 `serving.emit_metadata_headers`
  （含 `x-request-id` 仅开启时；无 env 别名）与 `OPENAI_BASE_URL` 指向 router 的用法；
  `docs/architecture.md` 补 A 的 metadata producer、SSE error 与无 `[DONE]` 截断语义。
- [x] 5.3 `docs/agentic-serving.md` 分支上不存在，已新增 `docs/agentic-serving-router.md`
  （文首标注「待 A 文档合并后归并」）；`docs/interview-script/questions/Q07-llm-provider.md`
  补 router 追问入口；文档明确真实 asterwynd→NanoServe tool-call 链路 deferred。
- [x] 5.4 跨仓库 conformance：asterwynd 测试断言 canonical header 名与 A 的
  `StablePrefixPlan` `sha256:<64 hex>` 契约（provider-neutral，Anthropic/OpenAI 同一函数，
  不依赖 tokenizer）；asterwynd 侧契约表在 `docs/agentic-serving-router.md`，nanoserve 侧在
  `docs/router.md`，避免单边漂移。
- [x] 5.5 N/A：building review 5.5 判定未发现需回写的新影响面；`## Reference Implementation
  Research` 无需修正。

## 6. 验证

- [x] 6.1 nanoserve 定向：`pytest tests/test_router_*.py tests/test_server.py -q` 与
  `ruff check nanoserve tests scripts`；确认 fake 副本测试覆盖 chat role chunk 后 error 重试、
  预读后流归属、预读/提交后断开、seeded random、实际目标粘性、无 `[DONE]` 截断。
  证据：building review 实测 router 定向 65 passed + `tests/test_server.py` 9 passed；
  `ruff check nanoserve tests scripts` 通过（`dd07874..ad94a21`）。
- [x] 6.2 nanoserve 全量：`pytest -q`（记录既有失败/环境限制，不掩盖）。
  证据：building review 实测 nanoserve 全量 116 passed。
- [x] 6.3 asterwynd 定向：`python3 -m pytest tests/agent/test_serving_metadata.py
  tests/agent/test_request_trace.py tests/agent/test_llm_serving_headers.py
  tests/agent/test_openai_stream_error.py tests/agent/test_router_fake_e2e.py -q`
  （本地以 `/root/code/.venvs/asterwynd/bin/python` 运行；含相邻 `test_openai_llm.py` /
  `test_anthropic_llm.py` / `test_loop.py` 的组合 178 passed）。
- [ ] 6.4 asterwynd 全量：`python3 -m pytest -q`（无网络；既有 `/tmp` 环境失败单独说明）。
  边界：building review 记录的 9 failed 中 D 的 2 处 encoding 已修复；剩余 8 例为既有环境/A
  失败（playwright/MCP/A 计时），待重跑全量确认，不阻塞 D 代码路径。
- [x] 6.5 `OPENSPEC_TELEMETRY=0 npx --yes @fission-ai/openspec@1.4.1 validate --all --strict`。
  证据：2026-12-03 本地实测 30 passed, 0 failed。
- [ ] 6.6 `python3 scripts/check_openspec_artifacts.py --base-ref origin/master --require-base`。
  边界：当前唯一失败是 `reviews/building-review.md` 的 `## 闭环出口` 仍为
  `CHANGES_REQUESTED`；待审阅重跑 PASS 后复核。
- [x] 6.7 benchmark smoke：按 3.3 的命令重跑一次小规模 benchmark smoke（至少 1 次重复，
  含三策略与 W2/W3），确认 JSON/MD 生成、命中率/份额口径可解释、`--num-threads 2` 与
  router `/ready` 等待生效、TTFT 为首个 content delta。
  证据：nanoserve `benchmarks/results/router_2026-12-03.{json,md}`；结果记录三策略、
  W1/W2/W3、`repeats=3`、`--num-threads 2` 与首个非空 content delta TTFT。
- [x] 6.8 记录证据：测试日志摘要、benchmark JSON/MD 路径、变异验证记录；更新
  `reviews/building-review.md` 所需的证据清单。
  证据：client 定向 178 passed、encoding 守卫 2 passed、OpenSpec strict 30/30、变异红/绿记录
  见 4.10；benchmark JSON/MD 路径见 6.7。

## 7. PR 与收尾

> **未勾项边界**：7.1–7.7 是 building review 重跑 PASS 之后的收尾步骤（归档 / backlog /
> manifest / PR / issue），不是实现缺口；7.8 为 `(post-merge)`。

- [ ] 7.1 把本 change 归档到 `openspec/changes/archive/2026-12-03-agentic-serving-route/`
  （日期前缀硬性要求）。
- [ ] 7.2 从 `docs/openspec-change-backlog.md` 移除本 change 条目；`workflow-events.jsonl`
  追加 `backlog_updated`/`change_archived` 事件（受保护写入解释）。
- [ ] 7.3 确认 `tasks.md` 除 `(post-merge)` 外全部勾选；`## Impact Analysis` 无
  `unknown`/`TBD`/`待确认`；RIR 无自认未完成短语。
- [ ] 7.4 用归档目录名重建 witnessloop 三份 `reviews/<stage>.manifest.json`
  （grill / grill-adversarial / building），绑定 reviewer/author、base/head sha、tasks/spec/
  report hash。
- [ ] 7.5 推 asterwynd 分支 `agentic-serving-route/2026-12-03` 与 nanoserve 分支
  `agentic-serving-engine/2026-12-03`；创建两个 PR（asterwynd PR base 先 master，A 落地后
  改为 A 分支；nanoserve PR 独立）。
- [ ] 7.6 PR 描述包含：目标、设计要点、亲和/粘性/负载/重试/SSE/健康测试、benchmark 结果、
  CPU-only/2 副本/非生产边界、issue #344 链接、nanoserve PR 链接；不声称统计显著。
- [ ] 7.7 PR 创建后评论 issue #344 记录 OpenSpec change 路径、两仓库 PR、验证命令与证据。
- [ ] 7.8 (post-merge) PR 合入后给 issue #344 添加完成说明 comment 并关闭；确认 active
  change 目录不存在、backlog 干净、本地 `master` 快进到 `origin/master`。
