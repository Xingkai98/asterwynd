# Agentic Serving Router 客户端接入（asterwynd D）

> **范围**：router 本体（多副本选择、粘性表、健康检查、SSE 转发）在 nanoserve 仓库的
> `nanoserve/router/`；本文件只描述 asterwynd 客户端如何接入 OpenAI-compatible router。
> A（`agentic-serving-bench`）的 `docs/agentic-serving.md` 尚未合入本分支，本文先承载客户端
> 契约；A 文档合并后归并到该文件并保留本链接。

## 使用方式

router 对客户端就是一个 OpenAI-compatible 端点，业务代码无需改动：

```bash
export OPENAI_BASE_URL=http://127.0.0.1:8080/v1
```

```yaml
# asterwynd.yaml
serving:
  emit_metadata_headers: true   # 默认 false；开启后只新增 headers，不改变请求 body
```

`OPENAI_BASE_URL` 决定端点地址，客户端仍请求 `{OPENAI_BASE_URL}/chat/completions`。
`serving.emit_metadata_headers` 是 A 落地的 YAML 门控（默认 false，严格布尔解析）；D 不提供
`serving.metadata_headers` 别名，也没有 `ASTERWYND_SERVING_METADATA_HEADERS` 环境变量。

## canonical header 契约（与 nanoserve `docs/router.md` 同表）

| Header | 生产者 | router/副本用途 | 缺省 |
|---|---|---|---|
| `x-asterwynd-session-id` | A 的 `AgentLoop._begin_serving_request`（root run 的 `session_id`） | session 粘性表 key；缺失时退化为 prefix-group/RR | 省略 |
| `x-asterwynd-prefix-group` | A 的 `StablePrefixPlan`，格式 `sha256:<64 hex>` | 新 session 的 rendezvous key | 无稳定前缀时省略 |
| `x-request-id` | A 的 `new_request_id()`，仅门控开启时生成；调用方合法值不覆盖 | 日志关联；router 缺失时生成并回显 | 门控关闭时不发送 |
| `x-asterwynd-prefix-epoch` | A 的 `MetadataOverrides` seam（B 使用） | 原样转发；D 不解释 | 未设置时省略 |
| `x-asterwynd-workflow-id` / `x-asterwynd-node-id` | A 的 per-request seam（C 使用） | 原样转发；D 不解释 | 未设置时省略 |
| `x-asterwynd-priority` / `x-asterwynd-deadline-ms` | A 的 per-request seam（C 使用） | 原样转发；D 不解释 | 未设置时省略 |

- 唯一主契约是 `x-asterwynd-*`；文档与测试不以 `x-nanoserve-*` 为主契约。
- header 生产唯一实现是 A 的 `RequestMetadata.to_headers()`（`agent/request_trace.py`）；
  D 不新增第二个 producer、常量副本或 `agent/serving.py`。
- 默认关闭时请求 body 与 headers 与改动前一致，`x-request-id` 也不会发送。

## StablePrefixPlan 边界

`x-asterwynd-prefix-group` 由 A 的 provider-neutral `StablePrefixPlan` 计算（权威定义见 A 的
`agentic-serving` spec「StablePrefixPlan 与 prefix_group」）：

- 输入为本次实际 outbound 的 `messages` 与 `tools`，在调用 provider 之前计算；
  Anthropic/OpenAI 路径使用同一函数，不依赖 tokenizer，也不从 `CachePlan` 断点索引反推。
- canonical JSON 为 `{"model":...,"selector_enabled":...,"system_blocks":[...],"tools":[...]}`，
  UTF-8、`sort_keys=True`、紧凑分隔符；`prefix_group = "sha256:" + sha256(json).hexdigest()`。
- `system_blocks` 取 outbound 顺序的 leading system 段：string content 作为 text block；
  list content 只纳入 `cache=True` 的 `TextBlock`，非 text block 以 digest 纳入。
- selector 开启时 `selector_enabled=true`，tools 只取稳定集合的连续前缀（可为空）；关闭时取
  全部 outbound tools。
- 无 stable system block 且无稳定 tools 时 `prefix_group` 为 null 并省略 header。
- 稳定性边界：model/tools/cacheable blocks 任一变化都会改变 key；`MemoryIndexSource` 等
  `cache=True` 但每轮重渲染的内容变化会改变 key（实际前缀变了）。**session 级稳定由 router
  粘性表保证**，不由 prefix-group 单独保证。
- D 不维护独立的 16-hex 向量；跨进程/跨 provider 的一致性由 `StablePrefixPlan` 保证。

## SSE 错误与截断语义

router 在提交点后只做原样字节转发；是否“成功”由客户端判断。asterwynd 的行为：

- `_stream_events` 把 `[DONE]` 显式上报为 `SSE_STREAM_END` 哨兵，不再静默吞掉。
- HTTP 200 且 `data:` 行含非空 `error`、没有可用 `choices` 时，抛
  `LLMStreamError(message, code)`（`agent/llm.py`），不会以空回复成功结束。
- 流在 `[DONE]` 前 EOF 且没有收到 `finish_reason` 时，抛
  `LLMStreamError("stream ended before [DONE]")`，不会用半截 delta 构造成功回复。
- 已收到 `finish_reason` 但缺 `[DONE]` 时数据已完整，允许视为正常完成。
- 正常 delta、usage chunk 与 `[DONE]` 语义不变；失败沿既有 run 失败路径传播，
  `llm_error` / serving trace 记录 `status=error`。

## 测试与跨仓库 conformance

- asterwynd 定向测试：
  `tests/agent/test_llm_serving_headers.py`（vision 400 复用 request id、Anthropic 不变）、
  `tests/agent/test_router_fake_e2e.py`（本地 ASGI fake router + `OPENAI_BASE_URL`，
  stream/non-stream headers、error/截断传播）、
  `tests/agent/test_openai_stream_error.py`（in-band error、EOF 截断、finish_reason 缺 DONE）。
- A 契约测试：`tests/agent/test_request_trace.py`（`StablePrefixPlan`/header 发射）、
  `tests/agent/test_serving_metadata.py`（配置门控与 loop 接线）。
- 跨仓库 conformance：两侧文档/测试使用同一组 canonical header 名与
  `sha256:<64 hex>` prefix-group 契约；nanoserve 侧对应 `docs/router.md`。

## 边界与 deferred

- 跨副本 KV 传输、mid-stream 透明重试、生产级 HA/TLS/OAuth、多租户、router 多 worker。
- 真实 asterwynd→NanoServe tool-call 链路（NanoServe chat 当前只消费 string content）。
- benchmark 与 router 性能结果由 nanoserve 仓库交付；asterwynd 侧只做 fake router E2E。
- 真实 router 端到端 smoke 不在本分支自动化范围；A 文档合并后归并本文件。

## 面试追问入口

- 为什么按 session/prefix-group 两层亲和？session 保证多轮尾部命中，prefix-group 让新
  session 按稳定前缀 rendezvous，避免启动即热点。
- 为什么 prefix-group 不用引擎 block hash？router 在 tokenization 之前选副本，拿不到 token
  级 chain hash；客户端只能提供文本级 canonical hash。
- 为什么 metadata 默认关闭？保持默认请求字节不变，只有指向 router 时才开启。
- SSE error/截断为什么要客户端再判？HTTP 200 的 flow 体内仍可能失败；router 提交后只透传，
  客户端必须把 error frame 与无 `[DONE]` 截断判为失败，不能半回复成功。
