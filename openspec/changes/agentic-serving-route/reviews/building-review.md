# Building Review: agentic-serving-route（D）

## Reviewer

- run id: `building-agentic-serving-route-2026-12-03`
- 时间: 2026-12-03 03:45 CST
- 审阅对象: asterwynd `agentic-serving-route/2026-12-03` @ `b3a472b0`（base A @ `989877df`）；
  nanoserve `agentic-serving-engine-router/2026-12-03` @ `1228e89`（base `12073c8`）。
- 方式: 独立零记忆审阅，未参与实现；只读代码/测试/文档并运行测试与一次真实 tiny 副本 smoke，
  未修改任何实现、设计或测试文件。参考 `/root/agentic-serving-plan.md`、proposal/design/tasks/
  specs 与两份 grill 报告。

## Task Verification

> **R3 最终状态**：e51382af 已结算 D 任务台账（1.x–3.x、5.1、5.5、6.1/6.2/6.5/6.7/6.8 勾选
> 并绑定跨仓库证据；6.4/6.6/7.x 有明确边界）。以下保留 R1 原始逐项记录，最终以 `## 复验`
> 的 R3 表为准。

### 0. 设计追问与对抗收敛

- **0.1** ✅ 已勾选且成立：`reviews/grill-design.md` 含 D1–D11、Q1–Q8 与 `## User Confirmation`
  （`:160-169`）。
- **0.2** ✅ R2 已修正：2000186e 已按最终 `PASS` 勾选并改写 R1/BLOCKED 残留文字；
  `reviews/grill-adversarial.md` 的最终 Verdict 为 `PASS`。
- **0.3** ✅ 已勾选且成立：Q1–Q8 的预授权记录完整（`reviews/grill-design.md:162-169`）。
- **0.4** ✅ 已勾选且成立：asterwynd 分支历史含 A 的 `989877df`；本分支未另行 rebase 到 master。

### 1. Router 纯函数（nanoserve 仓库）

- **1.1–1.2** ⚠️ 未勾选但已实现：`nanoserve/router/affinity.py` 与
  `tests/test_router_affinity.py` 覆盖 rendezvous 固定向量、最小迁移、session 优先、prefix-group
  优先、RR、负载兜底、实际目标粘性、LRU 淘汰、seeded random 不写粘性表；router 定向测试 65
  passed。计划中的 `tests/test_router_retry.py` 未单独建文件，重试行为由 proxy/sse 测试覆盖。
- **1.3–1.4** ⚠️ 未勾选但已实现：`nanoserve/router/health.py`、`tests/test_router_health.py`
  覆盖 starting→healthy、2 次主动失败摘除、1 次成功恢复、startup 超时、429 不摘除、冷却排除候选。
  “被动失败连续计数在主动探测恢复后是否重置”未覆盖，见 Findings F3。
- **1.5–1.6** ⚠️ 未勾选但已实现：`nanoserve/router/sse.py` 与 `config.py`；重试分类、提交窗口、
  chat role chunk→429/5xx/EOF、三策略 CLI 均有实现与测试。

### 2. Router 数据面与集成

- **2.1–2.3** ⚠️ 未勾选但已实现：`nanoserve/router/server.py` 手动持有上游 response、预读、
  raw SSE 转发、提交后不重试、请求体复用、header 剥离/转发、无健康副本 503、预读/提交后断开
  `aclose()`；`tests/test_router_proxy.py` 覆盖。SSE 注释/usage 的逐字节转发没有独立用例
  （见 F10 的同类测试缺口），但实现按 raw bytes 透传。
- **2.4** ⚠️ 部分：没有计划的 `tests/test_router_metrics.py`；`affinity_decisions`、
  `fallbacks`、`retries`、session map 指标在 `test_router_affinity.py`/`test_router_proxy.py`
  有断言，`upstream_first_semantic_event_seconds` 与 inflight 仅有实现、缺少独立断言。
- **2.5** ⚠️ 部分：`/health`、`/ready`、`/metrics` 在 `test_router_proxy.py:613-627` 有覆盖，
  但没有计划的 `tests/test_router_health_endpoints.py`。
- **2.6** ✅ R3 已结算：f3eaa3e 新增 `tests/test_router_integration.py`（3 passed），真实
  2 tiny 副本覆盖提交后/预读阶段断开，断言 engine aborted 计数增加与 `active_requests` 回 0；
  tasks 2.6 已勾（e51382af）。
- **2.7** ✅ R3 已结算：engine 分支 commit `eb50e45` 实现 `AsyncLLMEngine.is_alive` 与
  `/ready` 503；`tests/test_server.py` 19 passed。router docs `2ae58ae` 已把过时的
  “静态 200 merge-follow-up”改为 engine liveness 说明；tasks 2.7 已勾。
- **2.8** ⚠️ 已实现但未勾选：`pyproject.toml` 已将 `httpx` 移入运行时依赖、增加
  `nanoserve-router` entry point；`nanoserve/router/__main__.py` 存在；ruff 全仓通过。

### 3. Benchmark

- **3.1–3.4** ✅ R3 已结算：`scripts/router_benchmark.py`、`tests/test_router_benchmark.py`、
  `benchmarks/results/router_2026-12-03.{json,md}`（21 arms、3 repeats、errors=0）；
  W1 40.9% affinity vs 7.4% RR vs 22.3% random，W2 62.8/53.3/50.9，W3 35.7%/fallback=4；
  tasks 3.1–3.4 已勾（e51382af）。

### 4. Asterwynd 客户端

- **4.1–4.3** ✅ 已勾选且成立：复用 A 的 `agent/request_trace.py`
  （`RequestMetadata.to_headers()`、`StablePrefixPlan`、`serving.emit_metadata_headers`），
  未新增 `agent/serving.py`、第二 header 生产者或配置别名；A 的
  `tests/agent/test_request_trace.py`/`test_serving_metadata.py` 通过。
- **4.4** ✅ 已勾选，基本成立：`tests/agent/test_llm_serving_headers.py` 覆盖 vision 400 重试
  复用 request id 与 Anthropic 调用签名不变；流式/非流式 header 到达、默认关闭无新 header 在
  `test_router_fake_e2e.py`；已有 `x-request-id` 不覆盖由 A 的
  `test_request_trace.py:296` 覆盖（本文件未重复断言）。
- **4.5–4.7** ✅ 已勾选且成立：`OpenAILLM._request_headers()` 按门控读取
  `RequestMetadata.to_headers()`；`AgentLoop._begin_serving_request` 构造 per-request metadata；
  `loop.py`/`main.py` 接线；并发隔离与默认关闭测试通过。
- **4.8–4.9** ✅ 已勾选且成立：`test_openai_stream_error.py` 覆盖 HTTP-200 in-band error、
  EOF-before-DONE 截断、finish_reason-without-DONE、正常流不回归；
  `test_router_fake_e2e.py` 覆盖 fake router 的 headers、流式完整内容、error/截断传播。
  定向 51 passed；与相邻 openai/anthropic/loop 组合 178 passed。
- **4.10** ⚠️ 已勾选但无可核验证据：仓库中没有变异验证记录（红/绿日志或文档）；6.8 也未勾选。
  测试本身存在，但“已做变异验证”的声明无法从 artifact 复核。

### 5. 文档与跨仓库对齐

- **5.1** ✅ R3 已结算：nanoserve `README.md` 有 router/benchmark 小节与边界，
  `docs/router.md` 覆盖启动、三策略、提交窗口、健康、指标、benchmark 与边界；tasks 5.1 已勾
  （e51382af）。
- **5.2–5.4** ✅ R2 已勾选并落地：asterwynd 2000186e 更新 README/README_EN/architecture，
  新增 `docs/agentic-serving-router.md` 与 Q07 追问入口，含双侧 canonical header/
  `sha256:<64 hex>` 契约表与 deferred 边界。
- **5.5** ✅ N/A：审阅范围内未发现需要回写 proposal/design 的新影响面（除下述 must-ship 缺口）。

### 6. 验证

- **6.1** ✅ 本审阅实测：router 定向 65 passed；`tests/test_server.py` 9 passed（74 passed）；
  `ruff check nanoserve tests scripts` → All checks passed。
- **6.2** ✅ 本审阅实测：nanoserve 全量 `pytest -q` → **116 passed**。
- **6.3** ✅ 已勾选且实测：asterwynd 指定 5 个文件 51 passed；相邻 openai/anthropic/loop
  127 passed，组合 **178 passed**，与 tasks 声明一致。
- **6.4** ⚠️ R2 残留（非 D 代码）：D 的 encoding 卫生已修，`test_encoding_hygiene.py`
  2 passed；R1 全量运行的其余 8 例为 browser 缺 playwright（2）、MCP fixture 环境（5）、
  A 的 `test_serving_replay.py` 计时（1），仍未清理；asterwynd 全量未重跑。6.4 checkbox 仍空，
  证据记录归入 F6。
- **6.5** ✅ 本审阅实测：OpenSpec `validate --all --strict` → **30 passed, 0 failed**。
- **6.6** ⏳ R3 边界：tasks 6.6 保持未勾，明确待本报告 PASS 后复跑 checker；R1 曾实测
  `check_openspec_artifacts.py --base-ref origin/master --require-base` 通过。
- **6.7** ✅ R2 已运行：`router_2026-12-03.json` 含 21 arms、3 repeats、errors=0；
  W1/W2/W3 均覆盖，三策略与 `--num-threads 2`/taskset 已记录。
- **6.8** ✅ R2 证据齐：benchmark JSON/MD 路径、router 135 passed、engine 127 passed、
  asterwynd 定向 51 passed、encoding 2 passed 与变异红/绿说明（2000186e）。checkbox 仍未勾，
  归入 F6。

### 7. PR 与收尾

- **7.1–7.7** ⏳ 尚未执行（building 阶段之后）；其中 7.3 要求除 `(post-merge)` 外全部勾选，
  当前 tasks 未满足。**7.8** `(post-merge)` 标记正确。

### 测试与 smoke 摘要

| 范围 | 结果（R1 → R2） |
| --- | --- |
| router 单元+benchmark 定向 | 65 → **81 passed** |
| router 真实 tiny 集成 | 未实现 → **3 passed** |
| router 全量（`pytest -q`） | 116 → **135 passed** |
| router `tests/test_server.py` | 9 passed；engine worktree 19 passed |
| ruff（nanoserve/tests/scripts） | All checks passed |
| engine 全量（`eb50e45` 工作树） | **127 passed**（另有 B/C 未提交改动） |
| asterwynd 定向（5 文件） | 51 passed |
| asterwynd 相邻（openai/anthropic/loop） | 127 passed；组合 178 passed（R1） |
| encoding 卫生守卫 | 失败 → **2 passed** |
| OpenSpec strict validate | 30 passed, 0 failed（R1） |
| 瘦项目规则 checker | passed（R1） |
| router benchmark | 21 arms、3 repeats、errors=0（R2） |
| asterwynd 全量 | R1 9 failed；D encoding 已修，剩余 8 例为环境/A 计时 |

手动 smoke（/tmp/router-smoke，未写入仓库）：2 个 `nanoserve.server --tiny` 副本 + router；
`/ready` 200 且两副本 healthy；经 router 的 chat SSE 返回 200，`Cache-Control: no-cache`、
`X-Accel-Buffering: no`、`x-request-id` 回显，body 含 role/content/finish/`[DONE]`，未被误判
截断；session sticky 表出现 1 条。客户端 0.8 s 断开长生成后，目标副本 `/stats` 的
`num_aborted` 从 0 变 1，router `requests_total{status="aborted"}` 增加，inflight 回 0：
取消传播在真实副本上成立。响应头出现重复 `date`/`server`（F11，nit）。

## Findings

> R3 最终状态：F1–F7 全部关闭（F6 于 `e51382af`/`2ae58ae` 关闭），F8–F12 已修复/已注记。
> 以下保留 R1 原始 findings 以追溯；逐项关闭证据见 `## 复验`。

### F1 — major — Benchmark must-ship 完全未交付

- **文件:行号**：`openspec/changes/agentic-serving-route/tasks.md:13-17`（Must-ship 明确列
  W1/W2/W3 benchmark）、`tasks.md:98-121`（3.1–3.4 全部未勾）、`design.md:526-528`；
  `/root/code/worktrees/nanoserve-router/docs/router.md:7-8` 明确说 harness/结果不在本分支。
- **失败场景**：D 的验收标准“2 副本 + replay workload；RR vs prefix-affinity 的命中率/TTFT/p99”
  无法执行；W1/W2/W3、三策略、3 次重复、`--num-threads 2`、每副本份额均无 artifact；
  tasks 7.6 要求的 PR benchmark 结果无可引用数据。这不是“已显式 deferred”：tasks 仍称 must-ship，
  也没有用户裁决记录把 benchmark 移出本 change。
- **要求修复**：实现 `scripts/router_benchmark.py` 与结果 JSON/MD（W1 独立冷 arm、W2 多轮、
  W3 contention、seeded random、按副本 scrape、TTFT 首个非空 content），或取得用户明确裁决后
  同步修改 tasks/design/proposal 为显式 deferred 并说明 PR 交付方式；不能保留 must-ship 的
  空承诺。

### F2 — major — NanoServe `/ready` engine liveness 未实现（user-confirmed Q4/R1）

- **文件:行号**：`openspec/changes/agentic-serving-route/tasks.md:13-15`、`:91-93`；
  `design.md:348-351`；`reviews/grill-design.md:165`（Q4 明确“D 内给 NanoServe `/ready` 补
  engine liveness”）；实际 `/root/code/worktrees/nanoserve-router/nanoserve/server.py:446-448`
  仍返回静态 `{"status":"ready"}`，`nanoserve/async_engine.py` 无 `is_alive` 属性；
  `docs/router.md:119-122` 把它推迟到 engine merge follow-up。
- **失败场景**：engine 线程异常退出后 HTTP 进程仍存活，router 主动探测继续得到 200，健康状态
  保持 healthy，请求被持续路由到不会生成的副本；R1（假健康）与 Q4 的设计目标未达成。
- **要求修复**：实现 `AsyncLLMEngine.is_alive` 与 `/ready` 503（`engine_not_running`），补
  `tests/test_server.py` 的未启动/停止/正常三态测试；若由同 change 的 engine 分支交付，必须
  在本 change 的提交/任务中给出可核验的 commit/测试证据并重跑本审阅，不能只留文档 note。

### F3 — medium — 主动探测恢复后被动失败计数不清零，单次失败即再次摘除

- **文件:行号**：`/root/code/worktrees/nanoserve-router/nanoserve/router/health.py:102-108`
  （`record_passive_failure` 累加）与 `:142-146`（`probe_once` 成功只清 `active_failures`）；
  `design.md:339-340` 要求“连续 2 次被动失败 → unhealthy；任何成功响应清除 suspect”。
- **失败场景（已用 FakeClock 复现）**：2 次被动失败 → unhealthy；一次 `/ready` 主动探测成功 →
  healthy，但 `passive_failures` 仍为 2；随后一次普通 5xx/超时 → 计数到 3，立即再次 unhealthy，
  违反“连续 2 次”语义并导致恢复后的副本持续抖动/30 s 冷却。现有
  `tests/test_router_health.py` 只测了 `record_success`（数据面成功）清零，未覆盖主动探测恢复。
- **要求修复**：主动探测成功时清零 `passive_failures`（并确认冷却语义），新增
  “2 passive → probe success → 1 passive 仍 healthy”的回归测试。

### F4 — medium — 真实 tiny 副本集成测试缺失（Q5/R6 的 abort 只在 fake 副本验证）

- **文件:行号**：`openspec/changes/agentic-serving-route/tasks.md:86-90`；
  `design.md:524` 与 Risk R6 `:590`；实际无 `tests/test_router_integration.py`；
  `docs/router.md:161-164` 只列 fake 副本覆盖。
- **失败场景**：Q5/R6 要求分别验证预读阶段与提交后断开会触发 NanoServe
  `AsyncLLMEngine.generate` 的 `finally: engine.abort(seq_id)`，断言上游 `/stats.active_requests`
  回 0、`aborted` 计数增加；当前只有 fake `ScriptedStream.aclose()` 计数，无法锁定真实引擎/KV
  释放路径。审阅者手动 smoke 证明该路径可用（见上），但没有入库测试，后续改动可能静默回归。
- **要求修复**：新增真实 2 tiny 副本集成测试（或记录 04:00 降级并附手工 smoke 命令/结果）；
  至少覆盖两种断开阶段与 aborted 指标。

### F5 — medium — asterwynd 侧 must-ship 文档未交付

- **文件:行号**：`openspec/changes/agentic-serving-route/tasks.md:161-170`（5.2–5.4）；
  `design.md:528-530`（must-ship 文档含 asterwynd README/README_EN + architecture +
  agentic serving 文档）；实际 `git diff 989877df..b3a472b0` 不含
  `README.md`/`README_EN.md`/`docs/architecture.md`，也没有 `docs/agentic-serving-router.md`
  或跨仓库契约表。
- **失败场景**：用户无法从 asterwynd 文档发现 `serving.emit_metadata_headers`、`x-request-id`
  仅开启时发送、`OPENAI_BASE_URL` 指向 router、SSE error/无 `[DONE]` 截断语义；A 的
  `docs/agentic-serving.md` 在 D 分支不存在（A worktree 中也是未提交文件），5.3 的 fallback
  文档路径未执行。跨仓库 canonical header/sha256 契约只有单边文档。
- **要求修复**：按 tasks 5.2–5.4 更新 README/README_EN/architecture，新增 router 文档与双侧
  契约表；若 A 文档稍后合入，按 5.3 做归并并保留链接。

### F6 — medium — tasks.md 状态与实际实现/缺口不一致，无法作为完成度证据

- **文件:行号**：`tasks.md:23`（0.2 未勾但 grill-adversarial 已 PASS）；
  `tasks.md:38-96`（1.x/2.x 大部分已实现却未勾，2.6/2.7 真实缺失）；
  `tasks.md:98-121`（3.x 缺失且无 deferred 标记）；`tasks.md:133-154`（4.10 已勾但无变异
  证据，4.4 的“已有 x-request-id 不覆盖”未在本文件断言）；`tasks.md:158-170`（5.1 已实现
  未勾，5.2–5.4 缺失）；`tasks.md:185-192`（6.4/6.7/6.8 未完成）。
- **失败场景**：审阅者/归档门禁无法区分“已实现但未勾”“真实缺失”“按用户裁决 deferred”；
  7.3 要求除 `(post-merge)` 外全部勾选，当前状态会在归档点失败；同时 0.2 的 BLOCKED 残留
  文字与最终 PASS 矛盾。checked 任务 4.10 的声明也无证据可复核。
- **要求修复**：已实现项勾选并给证据；2.6/2.7/3.x/5.2–5.4 要么实现，要么在 tasks 与 design
  中显式记为 deferred 并写原因/用户裁决；补 4.10 变异记录或改任务措辞；修正 0.2 状态。

### F7 — medium — 新增测试违反全仓 encoding 卫生守卫，全量 pytest 变红

- **文件:行号**：`/root/code/worktrees/agentic-serving-route/tests/agent/test_openai_stream_error.py:198,229`
  （`read_text("utf-8")` 位置参数）；守卫
  `tests/web_tests/test_encoding_hygiene.py:191` 只接受 `read_text(encoding="utf-8")`。
- **失败场景**：本审阅全量 `pytest -q` 失败（9 failed / 4480 passed）；该守卫明确列出 D 新增
  的这两处，违反仓库“本地文件 I/O 必须显式 encoding”规则。同一失败还列出 A 既有的
  `tests/agent/test_request_trace.py:454`、`tests/benchmark/test_serving_replay.py:357`、
  `tests/benchmark/test_serving_trace_wiring.py:179`，但 D 不应再新增违规。
- **要求修复**：两处改为 `.read_text(encoding="utf-8")` 并重跑该守卫；A 既有三处在 PR/任务
  中如实记录为 pre-existing（或顺手修正）。

### F8 — minor — retry 被计入 affinity/fallback 指标，污染 fallback 语义

- **文件:行号**：`/root/code/worktrees/nanoserve-router/nanoserve/router/affinity.py:276-297`
  （`select_retry` 构造 `result="load_fallback"`）与 `:194-201`（`_record_decision` 同时增加
  `affinity_decisions_total{result="load_fallback"}` 和 `fallbacks_total{reason="retry"}`）。
- **失败场景**：任何重试都会让 `affinity_decisions_total` 的 `load_fallback` 计数增加，哪怕
  没有发生负载兜底；benchmark 若用它统计 W3 fallback 份额会混入重试。`retries_total` 已单独
  存在，信息并非不可得，但与设计指标语义（affinity 决策 vs fallback）不一致。
- **要求修复**：重试使用独立 result/reason（或只记 `retries_total`），并补一条断言；
  更新 `docs/router.md` 指标说明。

### F9 — minor — 非流式超时可叠加为两个 300 s 预算

- **文件:行号**：`/root/code/worktrees/nanoserve-router/nanoserve/router/server.py:293`
  （等待响应头用 `non_stream_timeout_s`）与 `:452`（读 body 再用一次
  `non_stream_timeout_s`）；`design.md:247-248` 要求非流式生成超过 300 s 时预算耗尽直接 504。
- **失败场景**：上游先慢发响应头、再慢发 body 时，单次请求的最坏耗时可达约 600 s，超过
  design 的 300 s 预算，且会长期占用连接/客户端超时语义。
- **要求修复**：用 `attempt_start` 计算剩余总预算，header 与 body 共享同一 deadline；补一个
  “headers 快/body 慢”的超时测试。

### F10 — nit — 提交后 EOF 未 `tracker.close()`，最后一个无空行事件可能误报截断

- **文件:行号**：`/root/code/worktrees/nanoserve-router/nanoserve/router/server.py:638-640`
  （`StopAsyncIteration` 直接 `break`，未调用 `tracker.close()`；对照
  `sse.py:79-87` 的 `close()` 会 flush 未终止行）。
- **失败场景**：上游最后一条 `finish_reason`/`[DONE]` 事件没有以空行结束（或最后一行无换行）时，
  tracker 不会看到终止事件，`_stream_body` 会记 `upstream_truncated_total` 并把状态记为
  `upstream_error`，指标/日志误报截断（客户端字节仍原样收到）。
- **要求修复**：提交后流结束/异常前调用 `tracker.close()`，并补无尾空行用例。

### F11 — nit — 响应头重复 `date`/`server`

- **文件:行号**：`/root/code/worktrees/nanoserve-router/nanoserve/router/server.py:84-96`
  （`_response_headers` 只剥离 hop-by-hop 与 `content-length`）。
- **失败场景**：真实 smoke 中 router 响应出现两个 `date` 与两个 `server`（上游 + uvicorn），
  虽不影响客户端，但 header 语义不干净；代理场景可能让下游记录器误判。
- **要求修复**：剥离/覆盖 `date`、`server`，或明确文档化为透传上游值。

### F12 — nit — 历史 grill-design 仍保留旧 16-hex `x-prefix-group`

- **文件:行号**：`openspec/changes/agentic-serving-route/reviews/grill-design.md:83`。
- **失败场景**：当前 design/spec 已统一为 A 的 `sha256:<64 hex>`，但 grill 记录正文仍写
  “前 16 hex”，读者可能误以为 D 维护独立向量；review 维度要求“无 stale 16-hex vector”。
- **要求修复**：在 grill-design 该条加历史注记（“A 契约落地后改为 sha256:64 hex，见 design
  Decision 2.2”），不改历史结论。

## 复验

复验基线：R1 报告 `36db30dd`；router `1228e89` → `ad94a21` → `2ae58ae`；engine 分支
`eb50e45`；asterwynd `b3a472b0` → `2000186e` → `e51382af`。本复验未修改实现/设计/测试，
只更新本报告。

### 逐项关闭状态

| Finding | R1 severity | R2 状态 | 证据 |
|---|---|---|---|
| F1 benchmark | major | **关闭** | `scripts/router_benchmark.py`、`tests/test_router_benchmark.py`、`benchmarks/results/router_2026-12-03.{json,md}`；21 arms × 3 repeats、errors=0；W1 affinity 40.9% / RR 7.4% / random 22.3%，W2 62.8 / 53.3 / 50.9，W3 35.7%/fallback=4；结果绑定 harness commit `42962b4` |
| F2 engine `/ready` | major | **关闭（R3）** | engine `eb50e45`：`AsyncLLMEngine.is_alive` + `/ready` 503；`tests/test_server.py` 19 passed；router docs `2ae58ae` 已更新为 engine liveness/`engine_not_running`，tasks 2.7 已勾（e51382af） |
| F3 health 计数 | medium | **关闭** | `health.py:142-150` 主动探测成功清零 `passive_failures` 与 cooldown；`test_active_probe_recovery_resets_passive_failure_streak` 通过 |
| F4 真实 tiny 集成 | medium | **关闭** | `tests/test_router_integration.py` 3 passed：预读/提交后断开的 engine aborted 计数与 `active_requests=0` |
| F5 asterwynd 文档 | medium | **关闭** | `2000186e` 更新 README/README_EN/architecture，新增 `docs/agentic-serving-router.md`、Q07 追问、双侧契约表；tasks 5.2–5.4 已勾 |
| F6 tasks 账本 | medium | **关闭（R3）** | `e51382af` 勾选 1.x–3.x、5.1、5.5、6.1/6.2/6.5/6.7/6.8 并绑定 router `dd07874..ad94a21`、engine `eb50e45`、client `2000186e`、benchmark 结果证据；未单独建的文件注明覆盖位置；6.4/6.6 有环境/审阅边界，7.1–7.7 closeout、7.8 post-merge |
| F7 encoding | medium | **关闭** | 2000186e 修正 D 2 处 + A 既有 3 处为 `encoding="utf-8"`；`test_encoding_hygiene.py` 2 passed；定向 51 passed |
| F8 retry 指标 | minor | **关闭** | `select_retry` 改为 `result="retry"`、不写 fallbacks；新增 `test_retry_is_not_counted_as_load_fallback_metric` |
| F9 非流式预算 | minor | **关闭** | header/body 共享 `non_stream_timeout_s`；新增 `test_non_stream_header_and_body_share_one_timeout_budget` |
| F10 SSE EOF | nit | **关闭** | 提交后 EOF 调 `tracker.close()`；新增无尾空行 finish 用例 |
| F11 响应头 | nit | **关闭** | 剥离 `date`/`server`，强制 `Accept-Encoding: identity`；测试断言 |
| F12 历史 16-hex | nit | **关闭** | grill-design 旧结论已加历史注记 |

### 复验实测

- router：`pytest -q` → **135 passed**；单元+benchmark **81 passed**；真实集成 **3 passed**；
  `ruff check nanoserve tests scripts` → All checks passed。
- engine：`eb50e45` 工作树全量 **127 passed**（该 worktree 另有 B/C 未提交改动；`test_server.py`
  19 passed，含新增 liveness 测试）。
- asterwynd：定向 5 文件 **51 passed**；`test_encoding_hygiene.py` **2 passed**；未重跑全量
  （R1 全量的 browser/MCP 环境失败与 A replay 计时失败仍在，非 D 代码）。
- benchmark：JSON 可解析，21 arms、`errors=[]`、`summary` 含 W1/W2/W3/comparison；MD 与 JSON
  数字一致；结果记录 taskset/`--num-threads 2`/实际 torch 线程/load average/workload sha256。
  运行期 load average ≈13（4 核）已在结果与 README 标注；TTFT/p99 为次指标、命中 token 为主
  证据，符合模板边界。

### F6 最终关闭（R3）

- **Router docs `2ae58ae`**：`docs/router.md:126-129` 已删除“当前 `/ready` 仍是静态 200 /
  merge follow-up”说明，改为引用 engine commit `eb50e45` 的
  `503 {"status":"not_ready","reason":"engine_not_running"}` / 200 running 语义；router 主动
  探测对非 2xx 计失败，连续 2 次摘除。F2 的文档残留关闭。
- **Tasks `e51382af`**：1.x–3.x、5.1、5.5、6.1/6.2/6.5/6.7/6.8 全部勾选并绑定
  router `dd07874..ad94a21`、engine `eb50e45`、client `2000186e`、
  `benchmarks/results/router_2026-12-03.{json,md}`；未单独建
  `test_router_retry/metrics/health_endpoints` 的文件已注明覆盖位置，不是虚假勾选。
- **剩余未勾项均有明确边界**：6.4 记录 R1 全量 8 个非 D 失败（playwright/MCP 环境、A 计时），
  不阻塞 D；6.6 明确待本报告 PASS 后复核 checker；7.1–7.7 为 PASS 后 closeout（归档/backlog/
  manifest/PR/issue），7.8 为 `(post-merge)`。
- **R3 diff 仅文档/账本**：router `ad94a21..2ae58ae` 只有 `docs/router.md`；asterwynd
  `2000186e..e51382af` 只有 `tasks.md`；engine 未变。故 F1–F5、F7 的 R2 代码/测试/benchmark
  证据保持有效，无代码或测试层面的 medium 回归。
- 非阻塞 nit（不改变 PASS）：benchmark `prefix_group_for()` 的 canonical JSON 字段与 A 的
  `StablePrefixPlan` 不完全相同（router 当不透明标签，测量有效；docstring 称 A contract 宜
  改口径）；engine `/ready` 503 body 为 `{"status":"unavailable","model":...}` 而 design
  `:350-351` 写 `not_ready/reason`（router 仅看 2xx，不影响行为）。

**最终：0 条 medium+ 剩余。**

## 闭环出口

PASS — 0 条 medium+ 剩余。F1–F7 全部关闭（F1/F2 major，F3–F7 medium），R3 仅含 docs/tasks
变更且无代码/测试回归；6.4/6.6/7.x 的未勾项均有环境/审阅重跑/closeout/post-merge 的明确
边界。允许进入 closeout；复跑 `check_openspec_artifacts.py` 与归档 manifest 由 7.x 处理。
