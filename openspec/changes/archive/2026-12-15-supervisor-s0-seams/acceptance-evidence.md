# Supervisor S0 验收证据

（change `supervisor-s0-seams`，issue #340；基线 `ac3d4648`）

## 自动化测试

- `uv run pytest -q tests/web_tests/test_followup_queue.py tests/web_tests/test_session_trace.py tests/web_tests/test_session.py tests/web_tests/test_supervisor_s0_seams.py tests/web_tests/test_supervisor_s0_seams_browser.py tests/web_tests/test_multi_session.py tests/web_tests/test_reconnect_pending_interaction.py tests/web_tests/test_issue304_web_resume.py tests/web_tests/test_group_chat_team.py tests/web_tests/test_llm_error_detail_js.py tests/agent/test_config.py tests/agent/test_trace_recorder.py`
- 结果（实现 + 审阅修复后）：**337 passed, 1 skipped**（skip 为基线既有的 Windows 大小写不敏感用例；Playwright Chromium 1223 本地安装后 browser 回归 1 passed）。
- 全目录覆盖（Windows 本机环境，Post-review）：
  - `tests/agent` → 2855 passed, 105 failed, 36 skipped（全部为基线既有 Windows 环境失败，如 `os.setsid` 缺失、CommandGuard 路径语义、LSP 子进程等；改动文件无新增失败）。
  - `tests/benchmark` + 根测试（`test_bash_write_guard.py` / `test_cli.py` / `test_platform_gate.py` / `test_round_model_alignment.py` / `test_slim_project_rules.py`）→ 831 passed, 31 failed, 1 skipped（同样为基线既有 Windows 环境失败）。
  - `tests/web_tests` → 699 passed, 8 skipped, 1 failed（`test_python_version_compat.py` 在 Windows 因全仓路径列表超过子进程命令行上限报 `WinError 206`；基线环境限制，非代码缺陷）。
  - 单独尝试一次性 `uv run pytest -q` 在 Windows 上超过 12 分钟未收口（由分目录运行覆盖相同测试集合）；上列分目录结果为完整覆盖。
- Python 3.11 编译检查（仓库最低支持版本）：用 Python 3.11 解释器对变更文件 `py_compile` → ok。

## 端到端（真实 uvicorn + websockets 客户端）

`tests/web_tests/test_supervisor_s0_seams.py` 覆盖：
- 同一 WebSocket 运行中连发 3 条消息 → 0 丢失、FIFO 顺序、LLM 调用恰 3 次、3 份 trace 文件均 `completed`；
- 第二连接入队 `message_queued(position)` 而非 `run_in_progress`；
- `queue_full` 只回提交连接、不广播给其它连接、被拒消息不执行；
- 禁用开关回退 `run_in_progress`；
- slash 命令忙时被拒后不泄漏 skill activation 到排队 follow-up；
- slash 命令单次运行期间同/跨连接新 chat 显式回 `run_in_progress`、队列为空无滞留；
- 运行中同连接 `/clear` 帧被 receiver 忽略、不入队不执行；
- 运行中 `reset` 清空队列、当前 run 继续完成；
- Web 错误 run 落盘 `completion=error`；trace 写失败不影响 `done`；
- resume 首次 run live 事件不重复 `run_started`，trace 链头完整。

## 浏览器端到端（Playwright Chromium）

`tests/web_tests/test_supervisor_s0_seams_browser.py`：
- 运行中 assistant 流式内容与未配对工具行存在时派发 `queue_full` / `run_in_progress` 非终态错误：可读错误出现，assistant 游标/未配对工具行/发送按钮/状态均不被终态逻辑清理；后续 delta 仍追加到同一 assistant 消息。

## Benchmark smoke

- 命令：`PATH="<temp python3 shim>:$PATH" uv run asterwynd benchmark-gate benchmarks/tasks/gate-smoke --source-repo . --runs-dir <tmp> --baseline benchmarks/baseline.json --require-baseline --skip-p95`
- 结果：`success_rate: baseline=1.0000 current=1.0000 delta=+0.0000`，`result: PASS`。
- 备注：本机 Windows 的 `python3` 是 Microsoft Store 空壳（exit 9009），上述运行通过临时 `python3.cmd -> python` shim 解决环境问题；未修改仓库文件。

## 流程门禁

- `npx --yes @fission-ai/openspec@1.4.1 validate --all --strict` → 29 passed, 0 failed。
- `uv run python scripts/check_openspec_artifacts.py --base-ref origin/master --require-base` → Project rule checks passed（归档前 active 阶段；归档后复跑见最终验证记录）。
- 审阅闭环：building review 第 2 轮修复验证 **PASS**；无 deferred / 阻塞项。
