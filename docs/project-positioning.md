# 项目定位

## 目标

Asterwynd 的项目目标是服务于拿到大厂 Agent 相关开发岗位 offer。所有功能设计、技术取舍、文档组织、测试证据、benchmark 结果和面试叙事都必须服务于这个目标。

## 目标岗位

目标岗位以 Agent 相关开发为主线，同时覆盖 AI Infra / 推理服务（serving）、LLM 应用、RAG 和后端工程基本能力。

不把项目定位成纯算法、纯后端、纯前端或泛 AI 应用项目。Asterwynd 的核心价值应该体现为：能够设计、实现、验证和解释一个真实可运行的 Coding Agent 系统。

## 能力结构

Asterwynd 采用“一条主线 + 四个支撑面”的叙事结构。

**主线：Coding Agent 系统**

- Agent 运行时
- 工具调用协议
- 上下文管理
- 代码仓库理解
- 代码修改与验证
- 可观测性
- benchmark 闭环

**支撑面 1：AI Infra**

- 运行时边界
- 沙箱与权限
- 并发任务
- 可观测性
- 评测系统
- 资源与成本意识

#### AI Infra / 推理服务方向（Agentic Serving）

在 AI Infra 支撑面下，项目明确建设一条 **Agentic Serving** 能力线：不是一个孤立的推理引擎 demo，而是把 Coding Agent 的真实请求形状带到 serving 层，并用可复现证据验证引擎机制。

- **双仓库分工**：`asterwynd` 负责 Agent 运行时与客户端契约——`x-asterwynd-*` 请求元数据、provider-neutral `StablePrefixPlan`、`serving-trace/1`、chat-only open-loop replay；`nanoserve` 负责自研推理引擎与网关——session-aware prefix cache、workflow-aware 调度、prefix-affinity 多副本 router。两个仓库通过同一组可选 HTTP header 与 OpenAI-compatible API 解耦。
- **A/B/C/D 四层证据**：A 建立请求级 trace/replay 与 arrival-based 指标（n=4 协议证据）；B 用 session pin lease + prefix epoch 把压力组 turn-2 命中从 0 提到 96 tokens/session；C 用 DAG 结构优先级 + priority/deadline 调度把高优先级 TTFT p50 从 1737.39ms 降到 369.66ms；D 用前缀亲和路由把 W1 命中 token 比例从 7.4% 提到 40.9%。所有数字均为 CPU-only、tiny/随机权重、固定 seed、同机相对机制对比。
- **能力证明链**：每个机制都能回答「解决什么 agent 真实问题 → 代码在哪里 → 测试在哪里 → benchmark 证据是什么 → 边界是什么」。B/C/D 的工程取舍（软 pin 无客户端 unpin、v1 不主动抢占 running、affinity 热点 vs 命中率）都写进设计与报告，而不是只报好看的数字。
- **与主线的关系**：这条能力线服务于 Coding Agent 主线——多轮会话、并行子 agent、工具调用暂停、workflow 关键路径、多副本部署都是 agent 负载的真实问题；它不把项目改写成纯推理引擎或纯算法项目，也不声称 GPU/kernel/量化收益。当前实现已提交在各自分支，PR 尚未发起。

**支撑面 2：LLM 应用**

- 多 provider 适配
- tool call 协议兼容
- 模型响应差异处理
- 上下文压缩
- prompt 与任务包装

**支撑面 3：RAG**

RAG 是后续增强方向，重点应该服务于代码仓库理解，例如 repo indexing、代码检索、上下文召回和任务相关文件定位。RAG 不能喧宾夺主，不能把项目带偏成知识库问答系统。

**支撑面 4：后端工程**

- FastAPI / WebSocket
- CLI
- 异步任务
- 配置与环境变量
- 日志
- 测试体系
- 工程结构

## 能力证明链

每个重要功能都要能回答：

- 它对应什么面试要求？
- 它解决什么真实 Agent 工程问题？
- 代码在哪里？
- 测试在哪里？
- benchmark 或运行证据是什么？
- 面试时如何讲清楚设计深度和取舍？

不能只堆功能列表。没有证据链的功能，不应该作为重点投入。

## 当前阶段判断

当前仓库已有 AgentLoop、工具系统、WorkspacePolicy、Hook、Memory、Skill、SubAgent、Trace、CLI/Web、Benchmark 等基础资产。主要问题不是从零重写，而是目标口径、功能阶段、文档结构和开发流程需要重新对齐。
