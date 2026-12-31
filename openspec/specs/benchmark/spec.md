# benchmark 规格

## Purpose

定义本地 Coding Agent benchmark 的任务 schema、runner、artifact、hidden tests、trace 和结果汇总。当前实现位于 `benchmarks/`。

> 渲染边界：结果页渲染义务（`$/resolved-task`/cache hit rate/定价表版本展示、reason × fault_owner 交叉表、报告元组、SWE-bench 污染注记、部分成功档、采样参数、小样本声明、过程效率展示）已由 C3 `evaluation-protocol-reporting` 实现；能力覆盖矩阵由「任务支持显式能力分层」Requirement 独立约束。benchmark-evaluation 指标 Requirement 在 C2 实现数据/统计/CLI 层、C3 补齐渲染层。
## Requirements
### Requirement: benchmark 使用任务目录运行

BenchmarkRunner SHALL 从 tasks 目录读取任务定义，并逐个执行。

#### Scenario: 运行全部任务

- **GIVEN** tasks_dir 包含多个任务子目录
- **WHEN** CLI 调用 benchmark 命令
- **THEN** BenchmarkRunner SHALL 执行所有可识别任务
- **AND** 在 runs_dir 下创建一次 run 输出

### Requirement: benchmark 复用入口层配置

benchmark CLI SHALL 在入口层解析统一配置，并将最终 mode、并发度、超时和工具策略传入 runner。BenchmarkRunner 和 AsterwyndRunner SHALL NOT 在任务 worktree 中重新发现 `asterwynd.yaml`。

#### Scenario: benchmark 使用配置默认 mode

- **GIVEN** `asterwynd.yaml` 设置了 `agent.default_mode`
- **AND** 用户未显式传入 `--mode`
- **WHEN** benchmark 运行任务
- **THEN** run artifact、task result 和 trace SHALL 记录最终解析后的 mode

#### Scenario: benchmark 使用配置并发度

- **GIVEN** 配置设置了 `benchmark.parallel`
- **WHEN** BenchmarkRunner 执行多个任务
- **THEN** runner SHALL 使用该并发度限制任务执行

### Requirement: 支持多种 agent runner

benchmark SHALL 支持 fake、shell、asterwynd 和 claude runner。

#### Scenario: 选择 asterwynd runner

- **GIVEN** 用户传入 `--agent asterwynd`
- **WHEN** benchmark 命令构造 runner
- **THEN** 系统 SHALL 使用当前 LLM 和 max_iterations 创建 AsterwyndRunner
- **AND** 系统 SHALL NOT 接受旧 `--agent myagent` 作为兼容入口

### Requirement: 每个任务保存核心 artifact

BenchmarkRunner SHALL 为每个任务保存 result、trace 和 runner log。final diff SHALL 在 agent 运行并完成 diff capture 后保存；test output SHALL 在验证命令实际运行后保存。

#### Scenario: 任务执行完成

- **GIVEN** 某任务运行结束
- **WHEN** runner 汇总结果
- **THEN** 任务目录 SHALL 包含 result.json、trace.json 和 runner.log

#### Scenario: setup 阶段失败

- **GIVEN** 任务在创建 workspace、clone 或安装依赖阶段失败
- **WHEN** runner 进入 finally 写入 artifact
- **THEN** 系统 SHALL 写入 result.json、trace.json 和 runner.log
- **AND** final.diff 或 test_output.txt MAY 不存在

### Requirement: hidden test patch 用于验证

benchmark SHALL 在 agent 运行后保存 agent diff；当任务提供 test patch 时，系统 SHALL 应用该 patch，再执行验证命令。

#### Scenario: hidden tests 失败

- **GIVEN** agent 修改未通过隐藏测试
- **WHEN** 验证命令返回非零
- **THEN** 结果 SHALL 标记为 failed 或 error
- **AND** 保留测试输出

### Requirement: passed_with_warnings 不等于 clean pass

benchmark SHALL 区分 clean pass 和带警告通过。

#### Scenario: 测试通过但过程不干净

- **GIVEN** 验证命令通过但 runner 发现警告
- **WHEN** 写入 result
- **THEN** 状态 SHALL 使用 `passed_with_warnings`
- **AND** 不得统计为 clean pass

### Requirement: benchmark artifact 记录 planning state 和 Plan Document

Benchmark trace SHALL 记录 planning state 和 Plan Document 事件，便于分析 agent 未完成任务时卡在哪个步骤以及计划阶段的方案。Benchmark result artifact SHOULD 包含最终 planning summary；如果运行中没有 planning state 或 Plan Document，artifact SHALL 保持向后兼容。

#### Scenario: benchmark 任务包含 planning 事件

- **GIVEN** AsterwyndRunner 运行任务时产生 planning state
- **WHEN** 写入 trace artifact
- **THEN** trace SHALL 包含 planning state 事件序列

#### Scenario: benchmark 任务包含 Plan Document 事件

- **GIVEN** AsterwyndRunner 运行任务时产生 Plan Document
- **WHEN** 写入 trace artifact
- **THEN** trace SHALL 包含 Plan Document 事件

#### Scenario: benchmark 任务完成后保存 planning 摘要

- **GIVEN** AsterwyndRunner 运行任务时产生 planning state
- **WHEN** 写入 result artifact
- **THEN** result SHALL 包含最终 planning summary

### Requirement: benchmark artifact 记录 Agent 运行标识

Benchmark artifact SHALL 记录 `agent_run_id`，便于从 benchmark result 反查 trace 和日志，同时 SHALL 保持 benchmark 批次 `run_id` 的既有含义。

#### Scenario: benchmark 任务完成

- **GIVEN** benchmark runner 完成一个任务
- **WHEN** 写入 result 和 trace artifact
- **THEN** task result artifact SHALL 包含 `agent_run_id`
- **AND** trace artifact SHALL 包含 Agent 运行的 `run_id`
- **AND** benchmark run metadata SHALL 继续使用既有 `run_id` 表示 benchmark 批次

### Requirement: benchmark 任务显式声明执行环境与任务族

benchmark task schema SHALL 支持显式字段 `task_family` 与 `execution_environment`。首版允许 `execution_environment` 为 `local` 或 `docker`；未显式填写时，系统 SHALL 默认使用 `task_family=local` 与 `execution_environment=local`。

#### Scenario: 本地任务使用默认执行环境

- **GIVEN** 某 benchmark 任务未填写 `task_family` 与 `execution_environment`
- **WHEN** runner 读取 task schema
- **THEN** 系统 SHALL 将该任务视为本地任务
- **AND** SHALL 使用当前本仓库 worktree 执行路径

#### Scenario: SWE-bench Docker 任务声明实例元数据

- **GIVEN** 某 benchmark 任务填写 `task_family=swebench`
- **WHEN** runner 读取 task schema
- **THEN** 该任务 SHALL 显式提供 `instance_id`
- **AND** SHALL 显式提供 `dataset_name`
- **AND** SHALL 显式提供 `dataset_split`
- **AND** SHALL 使用 `execution_environment=docker`

### Requirement: benchmark 支持 Docker-based SWE-bench harness 验证

benchmark SHALL 保持本地任务与 Docker 任务分流。本地 `asterwynd-*` 任务继续沿用现有 worktree + hidden test 验证路径；`task_family=swebench` 且 `execution_environment=docker` 的任务 SHALL 使用 SWE-bench Docker harness 做标准验证。

#### Scenario: 本地任务使用新任务名前缀

- **GIVEN** tasks 目录包含 `asterwynd-*` 本地任务
- **WHEN** BenchmarkRunner 读取任务
- **THEN** 系统 SHALL 按活动本地 benchmark 任务执行
- **AND** 活动任务目录和 task id SHALL 使用 `asterwynd-*` 前缀

### Requirement: Docker preflight 失败时显式标记 unsupported

当 Docker-based 任务的 Docker preflight 失败时，benchmark SHALL 将该任务标记为 `unsupported`，并在 artifact 中记录明确原因。该结果 SHALL NOT 被计入 agent 失败。

#### Scenario: Docker daemon 不可用

- **GIVEN** 某 benchmark 任务的 `execution_environment` 为 `docker`
- **AND** 当前环境无法连接 Docker daemon
- **WHEN** runner 尝试执行该任务
- **THEN** 系统 SHALL 写入 `result.json`、`trace.json` 和 `runner.log`
- **AND** 结果状态 SHALL 为 `unsupported`
- **AND** `reason` SHALL 为 `docker_unavailable`
- **AND** 系统 SHALL NOT 写入伪造的 `final.diff` 或 `test_output.txt`

### Requirement: benchmark 结果使用 status + reason

benchmark 结果模型 SHALL 使用顶层 `status` 表示状态类别，并使用统一 `reason` 字段表达细节原因。`RunMetadata`、summary、compare 和 analyze 路径 SHALL 以 `status` 做统计分类，以 `reason` 展示细节归因。

#### Scenario: run-level 统计包含 unsupported

- **GIVEN** 某次 benchmark run 同时包含通过任务和 Docker unsupported 任务
- **WHEN** runner 写入 `run.json`
- **THEN** run metadata SHALL 单独统计 `unsupported`
- **AND** SHALL NOT 将该数量并入 `failed`

### Requirement: Benchmark runs SHALL fail closed for approval-required tools

Benchmark run 是无人值守运行，SHALL NOT 阻塞等待用户审批。当 benchmark task 触发被判定为 `require_approval` 的工具时，runtime SHALL fail closed，并记录 approval-unavailable 结果。

#### Scenario: benchmark 工具调用需要审批

- **GIVEN** 一个 benchmark run 正在执行
- **AND** 模型调用的工具被判定为 `require_approval`
- **WHEN** AgentLoop 请求审批
- **THEN** benchmark runtime SHALL 返回 approval unavailable
- **AND** 工具 SHALL NOT 执行
- **AND** benchmark result SHALL 记录被阻止的工具调用

### Requirement: 结果 artifact 记录重复运行与统计字段

benchmark result artifact SHALL 在保留既有字段的基础上，新增可选的重复运行、场景/难度标签与统计字段；这些字段存在时 SHALL 携带 `benchmark-evaluation` 结果，缺失时 SHALL 保持既有向后兼容行为。

#### Scenario: 记录场景与统计字段

- **GIVEN** 一次带评测扩展的 benchmark run
- **WHEN** 写入 result artifact
- **THEN** artifact SHALL 记录任务场景与难度标签
- **AND** SHALL 记录重复运行轮次与分布统计（如均值/标准差/置信区间）
- **AND** 既有 `status`/`reason`/`run_id` 语义 SHALL NOT 改变

### Requirement: benchmark CLI 支持重复运行参数

benchmark CLI SHALL 支持传入重复运行次数（如 `--repeat N`），用于评测聚合；不传时 SHALL 默认单次运行以保持既有行为。

#### Scenario: 传入重复运行次数

- **GIVEN** 用户传入 `--repeat 3`
- **WHEN** benchmark 命令执行
- **THEN** 系统 SHALL 对任务集合执行 3 次重复运行
- **AND** 汇总到评测聚合层

#### Scenario: 未传入重复运行次数

- **GIVEN** 用户未传入 `--repeat`
- **WHEN** benchmark 命令执行
- **THEN** 系统 SHALL 按既有单次运行执行

### Requirement: 任务支持显式能力分层

benchmark task schema SHALL 支持 `scenario` 与 `difficulty` 显式标签：`scenario` 使用代码改动类型 5 枚举（`bug-fix`/`feature-dev`/`refactor`/`debug`/`integration`），`difficulty` 使用 3 档枚举（`easy`/`medium`/`hard`），供评测按场景、难度聚合统计。能力层 SHALL NOT 要求任务级正交标签，改用套件级能力覆盖矩阵表达：任务集 manifest SHALL 声明覆盖的能力域（如 `tool-usage`/`context-planning`/`multi-step-solving`/`error-recovery`/`safety-boundary`/`long-term-memory`/`long-context`），结果页按套件展示能力覆盖度。

#### Scenario: 任务声明场景与难度

- **GIVEN** 某 benchmark 任务填写了 `scenario` 与 `difficulty` 标签
- **WHEN** runner 读取 task schema
- **THEN** 系统 SHALL 保留该双标签用于按场景/难度汇总
- **AND** 结果页 SHALL 能按场景与难度展示通过率与统计指标

#### Scenario: 任务未声明场景或难度

- **GIVEN** 某 benchmark 任务未填写 `scenario` 或 `difficulty`
- **WHEN** 评测汇总结果
- **THEN** 系统 SHALL 将缺失维度归入默认值
- **AND** 不得因缺少标签导致评测失败

#### Scenario: 任务集 manifest 声明能力覆盖矩阵

- **GIVEN** 某任务集 manifest 声明了能力域覆盖矩阵
- **WHEN** 评测渲染结果页
- **THEN** 结果页 SHALL 按能力域展示任务覆盖度与聚合指标
- **AND** 每个已声明能力域 SHALL 至少覆盖一个任务

### Requirement: 输出统计指标与置信区间

benchmark-evaluation SHALL 对重复运行结果计算均值、标准差，并给出置信区间；对通过类任务支持 `pass^k` 稳定性指标，并区分 `pass@1`（有效轮次经验通过率，用户实际获得的质量）、`pass@k`（k 次任一成功，能力上限）、`pass^k`（全部 k 轮成功，可靠性）。统计方法 SHALL 可复现（固定随机种子或记录统计参数）；统计语义 SHALL 声明 n 与 k 关系（n=k 时仅 pass@1 与 pass^k 有统计意义，中间档 1<k<n 高方差不推荐展示）。

#### Scenario: 计算分布统计

- **GIVEN** 某任务已完成 N>=3 次重复运行
- **WHEN** 评测汇总统计
- **THEN** 结果 SHALL 包含均值与标准差
- **AND** SHALL 包含置信区间（如 95% CI）
- **AND** SHALL 包含任务通过率与 `pass^k` 稳定性指标

#### Scenario: 声明统计有效性条件

- **GIVEN** 某任务的重复运行次数 N 与 pass@k 的 k
- **WHEN** 结果页展示统计指标
- **THEN** 系统 SHALL 声明 n 与 k 的有效性条件
- **AND** 无效轮次（`unsupported`/`approval-unavailable`/`docker_unavailable`）SHALL NOT 计入 pass@1 与 pass^k 的分母

### Requirement: 判分统一走确定性 VerifierAdapter

benchmark SHALL 以确定性验证为判分主干：任务通过确定性 hidden test/脚本/状态比对判定（产出 diff 应用 hidden test、跑 test 命令等），不使用 LLM 主观 judge 打分。judge 判分（含 LLM judge 与人工回流校准）作为开放产出评测的可选后续项，不在当前判分主干中实现。

#### Scenario: 代码任务确定性判定

- **GIVEN** 某任务产出 diff 且提供 test 命令/hidden test
- **WHEN** 评测验证该任务
- **THEN** 系统 SHALL 用确定性验证（应用 hidden test、跑 test 命令）判定通过/失败
- **AND** 不使用 LLM 主观 judge 打分

#### Scenario: 无 hidden test 任务的确定性验证

- **GIVEN** 某任务无 test_patch 但仍可通过确定性命令验证（如 `grep`）
- **WHEN** 评测验证该任务
- **THEN** 系统 SHALL 使用该确定性命令判定，不引入 judge

### Requirement: 失败归因分类

benchmark-evaluation SHALL 按失败 `reason` 对重复运行结果分类统计，输出失败模式占比与样例回查入口，供性能退化定位（如 git bisect）使用。

#### Scenario: 失败模式占比

- **GIVEN** 某次评测包含多种失败原因
- **WHEN** 结果页渲染失败归因
- **THEN** 结果 SHALL 按 reason 展示失败模式占比
- **AND** 每个失败模式 SHALL 可回查到具体任务与运行轮次

### Requirement: 渲染可引用的量化结果页

benchmark-evaluation SHALL 把上述指标汇总渲染为一个可在面试中直接引用的结果页（markdown/HTML），覆盖 Pass@k、均值/标准差、置信区间、延迟分布和 token 成本，并按能力层级组织、保留并展示任务所属评测框架（task_family）。结果页 SHALL 同时渲染披露段：报告元组（model/harness/task_set_hash/grader/成本口径）、SWE-bench 污染注记（保留条件域）、反作弊泄漏披露（A 轨回归基线定位）、reason × fault_owner 交叉表、$/resolved-task + cache hit rate + 定价表版本、f2p/p2p 部分成功档、采样参数（temperature/seed/model version）、小样本声明（N=3–5）、过程效率展示。

#### Scenario: 生成结果页

- **GIVEN** 一次带重复运行和统计的评测完成
- **WHEN** 评测输出结果页
- **THEN** 结果页 SHALL 包含 Pass@k、均值/标准差、置信区间、延迟分布与 token 成本
- **AND** SHALL 按能力层级组织，便于按层引用
- **AND** SHALL 保留并展示任务所属评测框架（task_family），可按框架标注或过滤

#### Scenario: 结果页披露段齐全

- **GIVEN** 一次带评测扩展的 benchmark run
- **WHEN** 渲染结果页
- **THEN** 结果页 SHALL 包含报告元组、SWE-bench 污染注记、反作弊泄漏披露、reason × fault_owner 交叉表、$/resolved-task、部分成功档、采样参数、小样本声明与过程效率展示
- **AND** 缺失字段（如旧 run.json）SHALL 渲染兜底占位而不报错

### Requirement: 评测框架用 VerifierAdapter 抽象验证阶段

benchmark SHALL 用 adapter 模式抽象评测框架的验证/评分阶段，支持无缝接入不同评测框架。adapter 的 input 为任务定义 + agent 产出，output 为标准化 Verdict；选择逻辑 SHALL 以 `task_family` 为 key 查 registry，不得在共享 runner 中累积 if 分支。新增框架 SHALL 通过新增 adapter + 注册实现，不修改共享 runner/统计/结果页。

#### Scenario: 通过 registry 选择框架验证器

- **GIVEN** 某任务声明 `task_family=swebench`
- **WHEN** runner 对该任务做验证
- **THEN** 系统 SHALL 按 `task_family` 从 registry 选择对应 adapter 执行验证
- **AND** 输出标准化 Verdict（status/reason/detail/score?）

#### Scenario: 未知任务族回退

- **GIVEN** 某需要通过框架 adapter 验证的任务（如 docker 任务）声明了 registry 中不存在的 `task_family`
- **WHEN** runner 尝试验证该任务
- **THEN** 系统 SHALL 将任务标记为 `unsupported`
- **AND** 记录明确 reason（`task_family_unsupported`），不得伪造验证结果
- **AND** 本地任务（`execution_environment=local`）仍走确定性 `test_command` 判定，不受 adapter registry 影响

#### Scenario: adapter 契约可测试

- **GIVEN** 某 adapter 已注册
- **WHEN** 运行 adapter 契约测试
- **THEN** 每个 adapter SHALL 通过同一套契约断言（Verdict 的 status/reason/detail/score? 映射）
- **AND** 契约测试 SHALL 锁住接口，防止 adapter 漂移破坏下游

#### Scenario: 迁移既有 SWE-bench 验证

- **GIVEN** 既有 `_run_swebench_harness` 逻辑迁移为 `swebench` adapter（SWE-bench Verified 验证协议）
- **WHEN** 运行既有 SWE-bench 兼容测试
- **THEN** 迁移前后 status/reason 映射 SHALL 一致
### Requirement: 任务集由三来源组成

benchmark 任务集 SHALL 由三来源组成：A 轨历史重建任务（存量回归基线）、B 轨当前演进任务（当前 HEAD 真实缺陷/增强，面试核心）、外部开源测试集精选子集（如 SWE-bench Verified）。任务集 manifest SHALL 为每个任务标注 `track`（`A`/`B`/`verified`）。

#### Scenario: 任务集声明三来源

- **GIVEN** 一次带评测扩展的 benchmark run
- **WHEN** 汇总任务集组成
- **THEN** 任务集 SHALL 按 track 分组展示数量与占比
- **AND** 每个 track SHALL 至少包含一个任务
### Requirement: 外部测试集精选子集接入

benchmark SHALL 支持接入外部开源测试集精选子集（如 SWE-bench Verified 50 条）：从轻量/中等难度实例池逐条过滤已知坏实例（KNOWN_BAD）与重实例（如 django/sphinx），验证路径按资源可用性分级（L1 本地轻量验证、L2 Docker harness 验证、L3 金补丁自检剔除 flaky/坏实例），结果页携带子集污染与偏置披露。

#### Scenario: 精选子集元数据校验

- **GIVEN** 某 external 子集 fixture 已生成
- **WHEN** runner 读取任务
- **THEN** fixture SHALL 提供完整实例元数据（instance_id/dataset_name/dataset_split）
- **AND** SHALL 不包含 KNOWN_BAD 或重实例

#### Scenario: 验证路径分级

- **GIVEN** 某 external 子集任务可本地轻量验证（L1）
- **WHEN** runner 尝试验证
- **THEN** 系统 SHALL 优先走本地 test_command 验证
- **AND** Docker 不可用或内存不足时 L2 路径 SHALL 标记为 `unsupported` 而非伪造结果
- **AND** 子集接入时 SHALL 提供 L3 金补丁自检能力以剔除 flaky/坏实例

### Requirement: 外部测试集子集生成管线

benchmark SHALL 提供外部测试集（如 SWE-bench Verified）精选子集的生成管线：从数据集加载实例 → 按配比过滤（KNOWN_BAD/重 repo/空 test_patch）选择 → 落盘为任务 fixture（task.json/test.patch/gold.patch）→ 元数据校验。生成管线 SHALL 支持通过镜像端点（如 `HF_ENDPOINT`）访问数据集，并支持 L3 金补丁自检剔除 flaky/坏实例。

#### Scenario: 生成子集 fixture

- **GIVEN** 数据集可访问（含镜像端点）
- **WHEN** 运行生成管线
- **THEN** 系统 SHALL 按配比选择实例并落盘 fixture
- **AND** fixture 元数据 SHALL 通过校验（instance_id/dataset_name/dataset_split/track/scenario/difficulty/task_family/execution_environment）

#### Scenario: 镜像端点访问数据集

- **GIVEN** 直连数据集不可达但镜像端点可达
- **WHEN** 运行生成管线（设置 `HF_ENDPOINT`）
- **THEN** 系统 SHALL 经镜像端点加载数据集
- **AND** 生成的 fixture 字段与直连一致

#### Scenario: 金补丁自检剔除坏实例

- **GIVEN** 生成的 fixture 中某实例金补丁无法复现
- **WHEN** 运行 L3 自检
- **THEN** 系统 SHALL 标记/剔除该实例
- **AND** 结果页/文档 SHALL 记录自检覆盖与剔除情况
### Requirement: 反作弊泄漏披露

benchmark SHALL 对存在反作弊泄漏面的任务集（如 A 轨历史重建任务在完整 git 历史中运行、agent 可见后续提交）在结果页/任务集 manifest 披露泄漏事实，并声明任务集定位（如"回归基线、非公平评测"），不得冒充公平评测。

#### Scenario: A 轨任务披露泄漏

- **GIVEN** 某任务集包含 A 轨历史重建任务
- **WHEN** 评测产出结果页
- **THEN** 结果页 SHALL 披露该任务集的反作弊泄漏面（任务集来源、运行环境、训练 cutoff 未知性）
- **AND** SHALL 声明该 track 定位为回归基线而非公平评测
### Requirement: 评测采样显式化

benchmark-evaluation SHALL 支持显式采样：重复运行次数 `--repeat N` 取 3–5（N>=3 才有 pass^k 意义）；每次运行记录采样参数（`seed`、`temperature`、模型版本）；`seed` 使用固定集合（如 seed 0..N-1）保证可复现；`temperature` 默认 0.2（pass@1 口径）。CLI SHALL 提供 `--seeds`（显式 seed 集合，缺省推导为 0..N-1）、`--temperature`（缺省 0.2）与 `--model-version` 参数；每轮 run artifact SHALL 记录 (temperature, seed, model version)。可复现声明 SHALL 限定在（模型版本、provider、harness）内，部分 provider 不承诺 seed 语义。

#### Scenario: 采样参数记录

- **GIVEN** 一次带重复运行的评测
- **WHEN** 写入 run artifact
- **THEN** 每轮 SHALL 记录 (temperature, seed, model version)
- **AND** 结果页 SHALL 展示采样参数

#### Scenario: 显式 seed 集合

- **GIVEN** 用户传入 `--seeds 0 1 2` 与 `--repeat 3`
- **WHEN** benchmark 命令执行
- **THEN** 三轮 run SHALL 分别使用 seed 0/1/2
- **AND** 每轮 artifact SHALL 记录对应 seed
### Requirement: 成本与延迟联合展示

benchmark-evaluation SHALL 在结果页并列展示 Pass@1 与成本指标 `$/resolved-task`，并报告 token 缓存命中率（cache hit rate）。成本 SHALL 采用 cache-aware 定价（区分 fresh input / cache read / cache write / output 四档），声明定价表版本与日期，并显式定义 `$/resolved-task` 口径（层内全部 run 总成本含失败 run / resolved 数；仅 LLM token 计费，不含沙箱/CI/计算）。成本核算 SHALL 使用 cache-aware 计费函数与四档定价表，未知模型 SHALL 回退为估算并警告（不得静默返回 0），self-hosted 模型 SHALL 标注不计费或估算口径。

#### Scenario: 成本指标展示

- **GIVEN** 一次带统计的评测完成
- **WHEN** 结果页渲染成本
- **THEN** 结果 SHALL 包含 Pass@1 与 `$/resolved-task` 并列
- **AND** SHALL 包含 cache hit rate（按模型、能力层拆分）
- **AND** SHALL 声明定价表版本/日期与成本口径

#### Scenario: 未知模型成本回退

- **GIVEN** 某 run 使用的模型不在定价表
- **WHEN** 核算该 run 成本
- **THEN** 系统 SHALL 输出估算成本并标注未知模型警告
- **AND** SHALL NOT 静默输出零成本
### Requirement: 失败归因与 fault_owner

benchmark-evaluation SHALL 保留失败 `reason` 分类，并新增正交的 `fault_owner` 维度（`agent`/`task`/`environment`/`unknown`）。fault_owner 标注来源 SHALL 声明（主选人审抽样 + 双人标注 κ 报告，可选强 judge 首标 + 人审抽样校准）；未标注的失败 SHALL 归入 `unknown` 聚合。统计层 SHALL 提供 reason × fault_owner 交叉表聚合；fault_owner 绑定 (task, round) 标注，不做 reason→owner 查表推导。

#### Scenario: 失败归因交叉表

- **GIVEN** 一次带失败归因的评测
- **WHEN** 结果页渲染失败
- **THEN** 结果 SHALL 按 reason 展示失败模式占比
- **AND** SHALL 展示 reason × fault_owner 交叉表
- **AND** 每个失败 SHALL 可回查到具体任务与运行轮次
- **AND** 未标注 fault_owner 的失败 SHALL 归入 `unknown` 并单独展示
### Requirement: 报告元组结构化披露

benchmark 报告 SHALL 以结构化元组披露运行环境：模型（`model`: name/version/provider/seed 支持）、harness（`harness`: adapter/prompt_version/tools/max_turns/timeout/patch_collection/network on-off）、`task_set_hash`（任务集版本钉住）、grader 版本、成本口径（定价表版本/日期 + cache hit rate）。run artifact SHALL 记录对应字段（task_set_hash、adapter/grader 版本、max_iterations、timeout、network、温度/seed、cache tokens）；缺失字段 SHALL 保持向后兼容（可空）。结果页 SHALL 渲染该元组供面试引用。

#### Scenario: 报告元组完整

- **GIVEN** 一次带评测扩展的 benchmark run
- **WHEN** 写入报告/run artifact
- **THEN** 报告 SHALL 包含 model/harness/task_set_hash/grader/成本口径元组
- **AND** 缺失字段 SHALL 保持向后兼容（可空）
### Requirement: SWE-bench 污染披露

引用 SWE-bench 数字时，benchmark 报告 SHALL 携带污染与缺陷披露：OpenAI 2026-02 已弃用 SWE-bench Verified（审计 138 个高失败率实例中 59.4% 有实质缺陷），数字只能作为对照参考、不得作为无保留金标准；披露 SHALL 覆盖子集层面风险（KNOWN_BAD 过滤条数、现有 fixture 偏置、数据集版本与 swebench 包版本钉住）。run metadata SHALL 记录 swebench 数据集版本与 swebench 包版本，供披露引用。

#### Scenario: 结果页污染注记

- **GIVEN** 结果页引用 SWE-bench 数字
- **WHEN** 渲染结果页
- **THEN** 结果页 SHALL 带保留条件域的污染注记
- **AND** SHALL 注明子集过滤与版本钉住信息
### Requirement: 配对比较统计

compare 路径 SHALL 支持配对比较统计：per-task delta + 差异置信区间（paired bootstrap / McNemar）+ win-rate，用于"同任务同 harness 换 agent/模型"的对照展示，不得只给两个点估计。统计方法 SHALL 可复现（固定随机种子）。

#### Scenario: 换 agent 对照

- **GIVEN** 两组 run 在同一任务集、同一 harness 下使用不同 agent/模型
- **WHEN** compare 渲染对照
- **THEN** 结果 SHALL 包含 per-task delta、差异 CI 与 win-rate
- **AND** SHALL 按任务展示逐项差异

#### Scenario: 配对统计可复现

- **GIVEN** 同一对 run 重复执行 paired comparison
- **WHEN** 计算差异 CI 与 win-rate
- **THEN** 结果 SHALL 可复现（固定 seed）
### Requirement: SWE-bench 部分成功保留

SWE-bench adapter SHALL 保留 report.json 的部分成功字段（`f2p_rate`/`p2p_rate`/`reward`），失败归因与结果页建立在更细粒度信息上，不得只保留整体 resolved 布尔值。

#### Scenario: 部分成功字段透传

- **GIVEN** SWE-bench harness 返回 report.json
- **WHEN** adapter 标准化 Verdict
- **THEN** Verdict SHALL 保留 f2p_rate/p2p_rate/reward 字段
- **AND** 结果页 SHALL 展示部分成功档
### Requirement: 小样本统计声明

小样本（N=3–5）下 per-task bootstrap CI 统计意义弱，结果页渲染层 SHALL 添加小样本声明，或仅在 layer/aggregate 层级展示 CI 权重。统计层 SHALL 输出样本量 N 供渲染层判断。

#### Scenario: 小 N 声明

- **GIVEN** 某任务重复运行次数 N 为 3–5
- **WHEN** 结果页渲染 per-task CI
- **THEN** 结果页 SHALL 附带小样本统计声明
### Requirement: 过程效率指标

benchmark-evaluation SHALL 从 trace 记录采集过程效率指标：time-to-first-successful-edit（首次成功编辑耗时）与 exploration fraction（探索占比），作为结果页可选项展示。

#### Scenario: 过程效率采集

- **GIVEN** 某任务 trace.json 记录了步骤事件
- **WHEN** 结果页渲染过程指标
- **THEN** 结果 SHALL 可展示 time-to-first-successful-edit 与 exploration fraction
### Requirement: 运行协议文档

benchmark SHALL 提供运行协议文档（`docs/benchmark-run-protocol.md`），定义任务集口径、模型与采样参数、预算上限、对照口径、artifact 布局与自洽门禁，作为评测执行的权威约定。

#### Scenario: 协议文档可执行

- **GIVEN** 开发者要跑一次评测
- **WHEN** 按协议文档执行
- **THEN** 命令 SHALL 可复现（含 repeat/seeds/temperature/budget-cap 参数）
- **AND** artifact 布局 SHALL 与文档一致（run.json/trace.json/summary）

### Requirement: 预算上限可配置可取消

benchmark CLI SHALL 支持 `--budget-cap <USD>` 设置成本上限（建议值 $50，写于运行协议文档），任一轮累计成本超限时停止剩余轮次，并将该轮标记为 `truncated`（新增运行字段）；`--budget-cap 0`（或 `--no-cap`）取消上限。缺省 SHALL 不设上限保持既有行为。

#### Scenario: 预算超限

- **GIVEN** 某轮累计成本超过 `--budget-cap`
- **WHEN** runner 继续执行
- **THEN** 系统 SHALL 停止剩余轮次（已启动的并发任务自然完成，不 cancel）
- **AND** 该轮结果 SHALL 标记为 `truncated`（不伪造通过/失败）

#### Scenario: 取消预算上限

- **GIVEN** 用户传入 `--budget-cap 0` 或 `--no-cap`
- **WHEN** benchmark 命令执行
- **THEN** 系统 SHALL 不设成本上限

### Requirement: 预检命令

benchmark CLI SHALL 支持 `--preflight` 检查环境：Docker daemon 可用性 + 可用内存检测；内存 <8GiB 时提示走 L1 本地轻量路径。预检结果 SHALL 以退出码表达（0=可跑全量、1=内存不足需 L1 降级、2=Docker 不可用）。

#### Scenario: 内存不足提示 L1

- **GIVEN** 当前环境可用内存 <8GiB
- **WHEN** 运行 `--preflight`
- **THEN** 系统 SHALL 提示 Docker 路径可能受限、建议走 L1 本地验证
- **AND** 退出码 SHALL 为 1

### Requirement: 自洽五门禁检查

benchmark SHALL 提供 `self_check` 脚本校验结果自洽性五门禁：同模型同 harness 复现、seed 复现、失败归因闭环（fault_owner + 校准证据 + reason×owner 交叉表）、披露段齐全（污染注记 + 严格 resolved + f2p/p2p 保留 + A 轨泄漏 + 小 N 声明）、报告元组完整。每门禁缺失 SHALL 报告具体项并以非零退出码表达。

#### Scenario: 五门禁全过

- **GIVEN** 一次披露齐全、归因完整、可复现的评测
- **WHEN** 运行 self_check
- **THEN** 五门禁 SHALL 全部通过
- **AND** 退出码 SHALL 为 0

#### Scenario: 门禁缺失报告

- **GIVEN** 某评测缺少 fault_owner 标注
- **WHEN** 运行 self_check
- **THEN** 系统 SHALL 报告「失败归因闭环」门禁缺失具体项
- **AND** 退出码 SHALL 非零

### Requirement: B 轨任务补齐能力空白

benchmark 任务集 SHALL 通过 B 轨任务补齐能力覆盖空白：context-planning、long-term-memory、long-context 等能力列 SHALL 有 B 轨任务覆盖（不依赖 A 轨兜底）；每任务 SHALL 测试先行（确定性 test_command 判别力 + 红绿可复现）。B 轨任务 SHALL 设计为不给目标文件路径、迫使 agent 先 repo-map 再规划。

#### Scenario: context-planning 有 B 轨覆盖

- **GIVEN** 能力覆盖矩阵中 context-planning 列仅由 A 轨覆盖
- **WHEN** B 轨任务补齐
- **THEN** context-planning 列 SHALL 有 B 轨任务登记
- **AND** 每任务 SHALL 通过「base 红 + gold 绿」判别力验证

#### Scenario: 每场景至少一个 B 轨任务

- **GIVEN** 任务集包含 bug-fix/feature-dev/refactor/debug/integration 五场景
- **WHEN** 校验场景覆盖
- **THEN** 每场景 SHALL 至少有一个任务（A 轨或 B 轨）

### Requirement: 面试叙事任务数同步

benchmark 任务数变化（如 B 轨扩展）SHALL 同步到引用该数字的面试文档（FINAL-master-script/walkthrough/resume/README），保持「现状口径与当前实现一致」。

#### Scenario: 任务数变化同步

- **GIVEN** B 轨扩展合入后任务数变化
- **WHEN** 检查面试文档
- **THEN** 引用任务数的文档 SHALL 更新为当前实测值
- **AND** 升级方向标注（如「当前已落 N」）SHALL 同步

### Requirement: benchmark workflow 三模式

系统 SHALL 支持三种 workflow benchmark 运行模式：`template`（固定 Pattern/DSL 回归 baseline）、`dynamic-record`（模型自由生成 workflow 并旁路记录规范化 spec + spec_hash + scheduler_version + budget_config + seed/model/temperature）、`dynamic-replay`（不重跑规划模型，离线重放已保存的 workflow_record.json）。`dynamic-record` 与 `dynamic-replay` 的 `spec_hash` SHALL 一致（`WorkflowSpec.spec_hash` 是 replay 锚点）。接线 SHALL 走 CLI 标志 `--workflow-mode`（`dynamic-replay` 另要求 `--workflow-record <run-dir>`），透传到 agent runner 的构造参数，`AgentRunner.run` 的五参签名 SHALL NOT 改变、模式 SHALL NOT 塞进 `TaskSpec`。

#### Scenario: dynamic-record 落盘可重放记录

- **GIVEN** 一个 dynamic-record 模式的任务运行
- **WHEN** 模型自由生成并执行 workflow
- **THEN** 系统 SHALL 旁路保存规范化 workflow 记录（spec/spec_hash/scheduler_version/budget_config/seed/model/temperature）
- **AND** SHALL NOT 打断模型自由生成

#### Scenario: 一任务多图按序落盘

- **GIVEN** 一个任务起了 0 张、1 张或多张 workflow
- **WHEN** dynamic-record 采集记录
- **THEN** 落盘 SHALL 为「一任务一份 `workflow_record.json`、顶层 `workflows` 列表」
- **AND** SHALL 只记真正 `run()` 过的图（`DeclareWorkflow` 只注册不执行的 `declared` 态 SHALL NOT 进列表）
- **AND** `collection_status` SHALL 区分 `ok`/`no_workflow`/`failed`（失败附原因与已采到的部分列表）

#### Scenario: dynamic-replay 离线重放

- **GIVEN** 一份已保存的 workflow_record.json
- **WHEN** dynamic-replay 模式运行
- **THEN** 系统 SHALL 不重跑规划模型、直接重放 spec
- **AND** SHALL 得到与 record 一致的 spec_hash
- **AND** spec 解析 SHALL 注入 record 时的三闸默认值（`_spec_bounds`），不得退回模块常量

#### Scenario: 端到端可比性断言口径

- **GIVEN** 一次 record → replay round-trip
- **WHEN** 断言两次跑的可比性
- **THEN** fake LLM 场景 SHALL 全等断言 `spec_hash`/`node_count`/`run_count`/`status`
- **AND** 真实 LLM 场景 SHALL 只硬断言 `spec_hash` 相等 + 无异常完成；`cost`/`run_count`/`peak_active`/`critical_path_s` SHALL 只报不判（不设容差）

#### Scenario: 真实 LLM 不可用时降级不静默

- **GIVEN** 真实 LLM 不可用，端到端验证降级为 fake round-trip
- **WHEN** 结果被记录
- **THEN** 每个任务的 `result.json` SHALL 记机器可读事实（`e2e_llm_verified: false` / `e2e_verification_mode` / `e2e_skip_reason` / `e2e_assertions`）
- **AND** SHALL NOT 静默当已验证

### Requirement: workflow 报告字段

benchmark 任务结果 SHALL 记录 workflow 字段：workflow_mode / workflow_spec_hash / scheduler_version / node_count / run_count / peak_active / queue_wait_s / critical_path_s / workflow_cost_usd。无 workflow 的任务这些字段 SHALL 为 null，报告 SHALL 不崩。`TaskResult` 与 `AgentRunResult` SHALL 成对增字段且默认 `None`（不建 manager 的 runner 不得构造失败）；`runner.py` 中完整重建 `TaskResult` 的路径 SHALL 保留这些字段。`workflow_cost_usd` SHALL NOT 是恒 0 的假数据——benchmark 路径 SHALL 给 subagent manager 注入 CostLedger 并透传。

#### Scenario: workflow 任务记录完整字段

- **GIVEN** 一个 workflow 模式的 benchmark 任务完成
- **WHEN** 结果被记录
- **THEN** 系统 SHALL 记录全部 workflow 字段
- **AND** 报告 SHALL 渲染这些字段

#### Scenario: 无 workflow 的既有任务不受影响

- **GIVEN** 一个未启用 workflow 模式的既有 benchmark 任务
- **WHEN** 结果被记录与渲染
- **THEN** workflow 字段 SHALL 全为 null
- **AND** 报告 SHALL 正常渲染、SHALL NOT 崩

### Requirement: 编排质量指标

系统 SHALL 记录编排质量指标：冗余度（有用产出 / spawn 总数）、图级步数、拒绝降级计数（queue_full + 深度撤工具 + spawn 拒绝 + 图级超限）、`depth_capped_runs`（按构造次数计、并入拒绝总量）、`queue_cancelled_runs`（单列、不并入）。这些指标 SHALL 从 scheduler/manager 既有状态字段汇总或新增 instrumentation 计数器取得，SHALL NOT 新增执行路径分支。

#### Scenario: 拒绝降级计数

- **GIVEN** 一个 workflow 运行中护栏拒绝或降级了 spawn
- **WHEN** 结果被记录
- **THEN** 系统 SHALL 记录拒绝降级计数
- **AND** 冗余度 SHALL = 有用产出 / spawn 总数

#### Scenario: 冗余度用消费口径与 spawn 快照

- **GIVEN** 一张 fan-out 图跑完
- **WHEN** 计算冗余度
- **THEN** 分子 SHALL = 被下游**实际消费**的 run 数（`_collect_slots` 合并时打标；terminal 进入 root result 亦算一次消费）
- **AND** 分母 SHALL = workflow 级 spawn_count 的**快照**（含 create_subagent + 真实 run、不含 queue_full），SHALL 在 `run()` finally 释放桶前取值
- **AND** spawn 总数为 0 时冗余度 SHALL 记 `None`，不记 0

#### Scenario: 深度降级与排队取消的计数边界

- **GIVEN** 一个 workflow 里有子 agent 因达到 max_depth 被撤掉 spawn 工具，另有 run 排了队但未开跑就被取消
- **WHEN** 结果被记录
- **THEN** `depth_capped_runs` SHALL 按**构造次数**计并**并入**拒绝降级总量
- **AND** `queue_cancelled_runs` SHALL 单列、SHALL NOT 并入拒绝降级总量
- **AND** `queue_wait_s` SHALL 按 `max` 聚合，`started_at is None` 的取消 run SHALL NOT 计入

### Requirement: 编排比较口径

benchmark 比较 SHALL 从「pass rate」扩展为：完成率 + 总 token + $/resolved-task + wall time + 节点数 + 峰值并发 + 关键路径 + 失败原因。对照臂 SHALL 含「小 k 高质量 vs 大 N 暴力」（用 `SubagentsConfig.max_active`/`max_spawns` 的两份 config YAML 表达；大 N 臂的 `spawn budget exceeded` 属预期压力结果，报告 SHALL 标注而非当故障）。判分 SHALL 沿用确定性 verifier，SHALL NOT 把「模型选了哪条路径」当主观 judge 分。`$/resolved-task` 的分母 SHALL 复用 `PASS_STATUSES` + `is_valid_round` 口径，SHALL NOT 自造；新增字段 SHALL 按 compare 的 raw-dict 宽松读风格，读旧 artifact SHALL NOT KeyError。

#### Scenario: 多口径比较

- **GIVEN** 两个 workflow benchmark 运行结果
- **WHEN** 比较
- **THEN** 系统 SHALL 输出多口径（不只 pass rate）
- **AND** SHALL 含 $/resolved-task 与峰值并发等编排口径

#### Scenario: 旧 artifact 向后兼容

- **GIVEN** 一份不含任何 workflow 键的旧 `result.json`
- **WHEN** 生成比较报告
- **THEN** 系统 SHALL 用宽松读取出缺省值
- **AND** SHALL NOT 抛 KeyError

### Requirement: workflow 报告渲染与 replay 判分边界

workflow 字段 SHALL 渲染为**独立 section**（只统计有 workflow 的记录，主表仅加一列 `workflow_mode`），SHALL NOT 让 null 单元格污染主表与 pass@k 聚合口径。`dynamic-replay` 的结果 SHALL 只比编排指标、SHALL NOT 走 benchmark verifier 判分，SHALL 在 `is_valid_round`/`_valid_results` 中显式排除（不进 pass@k 分母），避免与 record 双重计数。

#### Scenario: 独立 section 渲染

- **GIVEN** 一批同时含「有 workflow」与「无 workflow」的 benchmark 结果
- **WHEN** 报告渲染
- **THEN** 系统 SHALL 把 workflow 字段放进独立 section
- **AND** 主表 SHALL 只加一列 workflow_mode、SHALL NOT 被 null 污染

#### Scenario: replay 不进判分分母

- **GIVEN** 一个 dynamic-replay 模式的 benchmark 结果
- **WHEN** 计算 pass@k 与 $/resolved-task
- **THEN** 系统 SHALL 把 replay 记录从分母显式排除
- **AND** SHALL 只比编排指标、SHALL NOT 判 pass/fail

### Requirement: Benchmark runner can execute a selected task-id subset

`BenchmarkRunner.run_all` SHALL 支持可选的 `task_ids` 参数：当 `task_ids` 为 None 时 SHALL 保持现有行为（运行 tasks_dir 下全部可识别任务）；当提供集合时 SHALL 在现有排序后只加载并执行目录名属于该集合的任务；若集合包含不存在的 task id，SHALL 在开跑前抛 `ValueError` 并列出缺失 id；集合为空时 SHALL 合法产出 task_count 为 0 的 run metadata/artifacts。子集执行 SHALL 仍为每个任务写入既有 result/trace artifact，且不新增必填 metadata 字段。

#### Scenario: Default runs all tasks

- **GIVEN** tasks_dir 包含多个任务且 `task_ids=None`
- **WHEN** 调用 `run_all`
- **THEN** 所有可识别任务 SHALL 被执行
- **AND** 行为与改动前一致

#### Scenario: Filtered subset runs only selected tasks

- **GIVEN** tasks_dir 包含 task-a、task-b、task-c，`task_ids={"task-b"}`
- **WHEN** 调用 `run_all`
- **THEN** 只 SHALL 执行 task-b
- **AND** 返回的 RunMetadata task_count SHALL 为 1

#### Scenario: Unknown task ids fail before execution

- **GIVEN** `task_ids={"missing-task"}`
- **WHEN** 调用 `run_all`
- **THEN** 系统 SHALL 抛 `ValueError` 并列出缺失 id
- **AND** SHALL NOT 静默产出 0 任务成功结果

#### Scenario: Empty subset is legal

- **GIVEN** `task_ids=set()`
- **WHEN** 调用 `run_all`
- **THEN** 系统 SHALL 产出合法的 task_count 为 0 的 run metadata 与 summary
- **AND** SHALL NOT 抛错

### Requirement: Asterwynd benchmark runner supports explicit playbook injection

`AsterwyndRunner` SHALL 支持可选构造参数 `playbook` 与 `playbook_max_chars`；传入时 SHALL 将其传递给内部创建的 `AgentLoop` 以参与 system context 注入，未传入时 SHALL 保持既有行为与上下文不变。Playbook 不传给内部 `SubAgentManager`；`template` / `dynamic-replay` 工作流模式不经过该根 AgentLoop，Playbook 对这些模式无效（文档与测试注明）。

#### Scenario: Playbook passed to evaluation agent

- **GIVEN** 向 `AsterwyndRunner` 传入一个非空 Playbook
- **WHEN** runner 在默认 AgentLoop 路径执行任务
- **THEN** 内部 AgentLoop SHALL 收到该 Playbook
- **AND** LLM 请求的 system context SHALL 包含该 Playbook 文本

#### Scenario: No playbook keeps existing behavior

- **GIVEN** 构造 `AsterwyndRunner` 未传 playbook
- **WHEN** runner 执行任务
- **THEN** 内部 AgentLoop 的上下文 SHALL 与改动前一致
