from __future__ import annotations

import asyncio
import hashlib
import os
import shutil
import subprocess
import time
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path

from agent.config import ServingConfig
from agent.cost_tracker import PRICING_TABLE_VERSION
from agent.request_trace import JsonlTraceSink, install_trace_sink, reset_trace_sink
from agent.run_config import AgentRunConfig, parse_agent_mode
from agent.run_identity import new_run_id as new_agent_run_id
from agent.trace_recorder import TraceRecorder
from benchmarks.adapters import get_verifier
from benchmarks.agent_runner import AgentRunner
from benchmarks.models import (
    BenchmarkReason,
    RunMetadata,
    TaskResult,
    render_summary,
)
from benchmarks.report import REPLAY_STATUS
from benchmarks.statistics import swebench_versions
from benchmarks.task_schema import LoadedTask, load_task
from benchmarks.workflow_e2e import (
    MODE_NOT_EXECUTED,
    UNHEALTHY_WORKFLOW_STATUSES,
    compare_record_and_replay,
    e2e_fields,
)
from benchmarks.workflow_replay import read_workflow_record


@dataclass
class TaskArtifacts:
    result_json: Path
    trace_json: Path
    final_diff: Path
    test_output: Path
    runner_log: Path


@dataclass(frozen=True)
class DockerPreflightResult:
    available: bool
    reason: str
    detail: str = ""


# Harness report-tuple facts (C3): recorded into run.json so the result page
# can render a complete, referenceable report tuple.
HARNESS_ADAPTER_VERSION = "1"
HARNESS_PROMPT_VERSION = "default"
HARNESS_NETWORK = "on"


def _available_memory_gib() -> float | None:
    """Available memory in GiB from /proc/meminfo, or None when unreadable."""
    try:
        with open("/proc/meminfo", encoding="utf-8") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    kb = int(line.split()[1])
                    return kb / (1024 * 1024)
    except (OSError, ValueError, IndexError):
        return None
    return None


def _task_set_hash(loaded_tasks: list) -> str:
    """Deterministic hash over the task set (id + version) for version pinning."""
    digest = hashlib.sha256()
    for loaded in sorted(loaded_tasks, key=lambda lt: lt.task.id):
        digest.update(loaded.task.id.encode())
        digest.update(b"\x00")
        digest.update(str(getattr(loaded.task, "version", "") or "").encode())
        digest.update(b"\x00")
    return digest.hexdigest()[:12]


class BenchmarkRunner:
    def __init__(
        self,
        agent_runner: AgentRunner,
        source_repo: str | Path,
        runs_dir: str | Path,
        agent_name: str = "asterwynd",
        model: str = "",
        mode: str = "build",
        parallel: int = 1,
        keep_worktrees: bool = False,
        clone_cache_dir: str | Path | None = None,
        temperature: float | None = None,
        model_version: str | None = None,
        provider: str | None = None,
        max_iterations: int | None = None,
        timeout_seconds: int | None = None,
        workflow_mode: str | None = None,
        workflow_record_dir: str | Path | None = None,
        serving_config: ServingConfig | None = None,
    ):
        # C5: workflow mode is a property of the run (it decides whether the
        # verifier runs at all), so the runner carries it alongside the agent
        # runner that actually implements the three paths.
        self.workflow_mode = workflow_mode
        self.serving_config = serving_config
        self.workflow_record_dir = (
            Path(workflow_record_dir).resolve() if workflow_record_dir else None
        )
        self.agent_runner = agent_runner
        self.source_repo = Path(source_repo).resolve()
        self.runs_dir = Path(runs_dir).resolve()
        self.agent_name = agent_name
        self.model = model
        self.temperature = temperature
        self.model_version = model_version
        self.provider = provider
        self.max_iterations = max_iterations
        self.timeout_seconds = timeout_seconds
        self.run_config = AgentRunConfig(mode=parse_agent_mode(mode))
        self.parallel = parallel
        self.keep_worktrees = keep_worktrees
        self.clone_cache_dir = (
            Path(clone_cache_dir).resolve() if clone_cache_dir else None
        )
        self._docker_preflight_result: DockerPreflightResult | None = None

    def _prefill_clone_cache(self, loaded_tasks: list) -> None:
        """Serial pre-fill of bare clone cache for all external repos.

        Called before parallel execution to eliminate TOCTOU races on the
        shared clone cache directory.
        """
        if not self.clone_cache_dir:
            return
        seen: set[str] = set()
        for loaded in loaded_tasks:
            if not loaded.task.external_repo:
                continue
            repo_key = loaded.task.external_repo.rstrip("/").split("/")[-1].replace(".git", "")
            if repo_key in seen:
                continue
            seen.add(repo_key)
            cache_dir = self.clone_cache_dir / f"{repo_key}_bare"
            if cache_dir.exists():
                continue
            cache_dir.mkdir(parents=True, exist_ok=True)
            self._git_clone_with_retry(loaded.task.external_repo, str(cache_dir), bare=True)

    def _get_docker_preflight_result(self) -> DockerPreflightResult:
        if self._docker_preflight_result is None:
            self._docker_preflight_result = self._probe_docker()
        return self._docker_preflight_result

    def preflight(self) -> tuple[int, str]:
        """Environment preflight check.

        Returns ``(exit_code, message)``: 0 = full run OK, 1 = available memory
        below 8 GiB (prefer L1 local path), 2 = Docker daemon unavailable.
        """
        mem_gib = _available_memory_gib()
        if mem_gib is not None and mem_gib < 8.0:
            return (
                1,
                f"可用内存 {mem_gib:.1f} GiB < 8 GiB：建议走 L1 本地轻量路径",
            )
        docker = self._get_docker_preflight_result()
        if not docker.available:
            return (
                2,
                f"Docker daemon 不可用：{docker.detail or docker.reason}",
            )
        return (0, "环境可跑全量：Docker 可用，内存充足")

    def _probe_docker(self) -> DockerPreflightResult:
        try:
            proc = subprocess.run(
                ["docker", "info"],
                capture_output=True,
                text=True,
                timeout=15, errors="replace",
            )
        except Exception as exc:
            return DockerPreflightResult(
                available=False,
                reason=BenchmarkReason.DOCKER_UNAVAILABLE.value,
                detail=str(exc),
            )
        if proc.returncode == 0:
            return DockerPreflightResult(
                available=True,
                reason="ok",
                detail="docker info succeeded",
            )
        detail = (proc.stderr or proc.stdout or "").strip()
        return DockerPreflightResult(
            available=False,
            reason=BenchmarkReason.DOCKER_UNAVAILABLE.value,
            detail=detail or "docker info failed",
        )

    async def run_all(
        self,
        tasks_dir: str | Path,
        run_id: str | None = None,
        seed: int | None = None,
    ) -> RunMetadata:
        task_dirs = sorted(
            path for path in Path(tasks_dir).iterdir()
            if path.is_dir() and (path / "task.json").exists()
        )
        run_id = run_id or _new_run_id()
        run_dir = self.runs_dir / run_id
        run_dir.mkdir(parents=True, exist_ok=True)

        # Pre-fill clone cache serially before parallel execution
        loaded_tasks = [load_task(d) for d in task_dirs]
        self._prefill_clone_cache(loaded_tasks)

        semaphore = asyncio.Semaphore(self.parallel)

        async def run_one(task_dir: Path) -> TaskResult:
            async with semaphore:
                return await self.run_task(task_dir, run_dir=run_dir, seed=seed)

        started_at = _now()
        results_raw = await asyncio.gather(
            *(run_one(td) for td in task_dirs),
            return_exceptions=True,
        )
        results: list[TaskResult] = []
        for i, r in enumerate(results_raw):
            if isinstance(r, BaseException):
                results.append(TaskResult(
                    task_id=task_dirs[i].name,
                    agent=self.agent_name,
                    model=self.model,
                    mode=self.run_config.mode.value,
                    status="error",
                    reason=BenchmarkReason.SETUP_ERROR.value,
                    temperature=self.temperature,
                    seed=seed,
                ))
            else:
                results.append(r)
        ended_at = _now()

        _dataset_version, _package_version = swebench_versions(loaded_tasks)

        truncated_tasks = sorted(
            result.task_id for result in results if result.serving_trace_truncated
        )
        serving_trace_enabled = bool(
            self.serving_config is not None and self.serving_config.trace_enabled
        )

        # Clean up shared resources after all tasks complete
        try:
            await self.agent_runner.close()
        except Exception:
            pass

        metadata = RunMetadata(
            run_id=run_id,
            agent=self.agent_name,
            model=self.model,
            mode=self.run_config.mode.value,
            started_at=started_at,
            ended_at=ended_at,
            task_count=len(results),
            passed=sum(result.status == "passed" for result in results),
            warnings=sum(result.status == "passed_with_warnings" for result in results),
            unsupported=sum(result.status == "unsupported" for result in results),
            failed=sum(
                result.status in {"failed", "error"}
                for result in results
            ),
            temperature=self.temperature,
            seed=seed,
            model_version=self.model_version,
            swebench_dataset_version=_dataset_version,
            swebench_package_version=_package_version,
            # C3 report tuple: runner now fills the fields it knows so the
            # result page renders a referenceable tuple instead of nulls.
            task_set_hash=_task_set_hash(loaded_tasks),
            max_iterations=self.max_iterations,
            timeout_seconds=self.timeout_seconds,
            network=HARNESS_NETWORK,
            adapter_version=HARNESS_ADAPTER_VERSION,
            prompt_version=HARNESS_PROMPT_VERSION,
            pricing_table_version=PRICING_TABLE_VERSION,
            provider=self.provider,
            truncated=False,
            serving_trace_truncated=(
                bool(truncated_tasks) if serving_trace_enabled else None
            ),
            serving_trace_truncated_tasks=truncated_tasks or None,
        )
        metadata.write_json(run_dir / "run.json")
        (run_dir / "summary.md").write_text(render_summary(results), errors="replace", encoding="utf-8")
        return metadata

    def _annotate_e2e_verification(self, result: TaskResult) -> TaskResult:
        """record vs replay 的可比性断言 + 降级事实（D6/Q6/Q7）。

        只有 ``dynamic-replay`` 有对照面（它有一份 record 可比）。缺 ``--workflow-record``
        或记录不可读时记「未执行 + 原因」，**不静默当已验证**（Q7）。

        优先级刻意如此：**先**判定「真实 LLM 侧这次回放到底跑没跑成」，再谈记录可读性
        ——LLM 不可用会让回放本身失败，那是比「记录文件缺失」更根本的降级事实。
        """
        if result.workflow_mode != "dynamic-replay":
            return result
        if not self.workflow_record_dir:
            return replace(
                result,
                e2e_llm_verified=False,
                e2e_verification_mode=MODE_NOT_EXECUTED,
                e2e_skip_reason=(
                    "no record run directory was configured (--workflow-record); "
                    "there is nothing to compare the replay against"
                ),
            )
        if result.workflow_collection_status != "ok":
            return replace(
                result,
                e2e_llm_verified=False,
                e2e_verification_mode=MODE_NOT_EXECUTED,
                e2e_skip_reason=(
                    "no readable workflow record for this task under "
                    f"{self.workflow_record_dir} "
                    f"(collection_status={result.workflow_collection_status}); "
                    "replay was skipped and nothing was compared"
                ),
            )
        fake_llm = self._is_fake_agent()
        # 真实 LLM 侧没有跑完的回放不算已验证（Q6「无异常完成」/Q7 降级）：
        # 这是「真实 LLM 不可用」在这次 run 里唯一的可观测形态——replay 会照常为
        # 每个节点发起真实调用，拿不到 provider 就地标 error/未完成。
        if not fake_llm and not _replay_completed_cleanly(result):
            return replace(
                result,
                **e2e_fields(
                    llm_available=False,
                    skip_reason=(
                        "the replay run did not complete cleanly against the real "
                        f"LLM (workflow status "
                        f"{(result.workflow_envelope or {}).get('status')!r}); only "
                        "spec_hash equality was checked, cost/run_count were not"
                    ),
                ),
            )
        record = read_workflow_record(
            Path(self.workflow_record_dir) / "tasks" / result.task_id
        )
        entries = (record or {}).get("workflows") or []
        if not entries:
            return replace(
                result,
                **e2e_fields(
                    llm_available=True,
                    skip_reason="record file not readable for comparison",
                ),
            )
        assertions = compare_record_and_replay(
            entries[0],
            {
                "node_count": result.workflow_node_count,
                "run_count": result.workflow_run_count,
                # 图级状态（不是 benchmark 的 ``replayed`` 专值）：Q6 的 status 断言
                # 比的是「回放有没有复现 record 的完成/异常形态」。
                "workflow_status": (result.workflow_envelope or {}).get("status"),
                "workflow_spec_hash": result.workflow_spec_hash,
                "peak_active": result.workflow_peak_active,
                "critical_path_s": result.workflow_critical_path_s,
                "cost_usd": result.workflow_cost_usd,
            },
            fake_llm=fake_llm,
        )
        return replace(
            result,
            **e2e_fields(
                llm_available=True, assertions=assertions, fake_llm=fake_llm
            ),
        )

    def _is_fake_agent(self) -> bool:
        """Whether the LLM behind this run is scripted/fake (Q6).

        A fake round-trip can assert full equality; a real LLM can only assert
        ``spec_hash`` — so the record must say which mode actually ran.
        """
        return self.agent_name == "fake"

    async def run_task(
        self,
        task_dir: str | Path,
        run_dir: str | Path | None = None,
        seed: int | None = None,
    ) -> TaskResult:
        loaded = load_task(task_dir)
        run_dir = Path(run_dir).resolve() if run_dir else self.runs_dir / _new_run_id()
        task_output = run_dir / "tasks" / loaded.task.id
        task_output.mkdir(parents=True, exist_ok=True)
        artifacts = TaskArtifacts(
            result_json=task_output / "result.json",
            trace_json=task_output / "trace.json",
            final_diff=task_output / "final.diff",
            test_output=task_output / "test_output.txt",
            runner_log=task_output / "runner.log",
        )

        log_lines: list[str] = []
        agent_run_id = new_agent_run_id()
        trace = TraceRecorder(
            task_id=loaded.task.id,
            mode=self.run_config.mode.value,
            run_id=agent_run_id,
            # D11 (change tool-result-lifecycle): benchmark traces are the sole
            # full-text consumer (`trace.write_to_file` → trace.json for offline
            # analysis). Opt in explicitly — the default is bounded so the runtime
            # never carries verbatim observations.
            full_trace=True,
        )
        start = time.time()
        workspace: Path | None = None
        hidden_backup: Path | None = None

        def log(message: str) -> None:
            log_lines.append(f"[{_now()}] {message}")

        result = TaskResult(
            task_id=loaded.task.id,
            agent=self.agent_name,
            model=self.model,
            mode=self.run_config.mode.value,
            agent_run_id=agent_run_id,
            task_family=loaded.task.task_family,
            category=loaded.task.category,
        temperature=self.temperature,
        seed=seed,
        )
        is_docker_task = loaded.task.execution_environment == "docker"

        # Serving trace sink (agentic-serving-bench): installed in this task's
        # context so nested subagent loops inherit it without constructor
        # changes. Default off keeps the run byte-identical.
        serving_sink = None
        serving_token = None
        if self.serving_config is not None and self.serving_config.trace_enabled:
            serving_sink = JsonlTraceSink(
                task_output / "serving_trace.jsonl",
                max_bytes=self.serving_config.trace_max_bytes,
            )
            serving_token = install_trace_sink(serving_sink)

        try:
            log(f"Starting task {loaded.task.id}")
            if is_docker_task:
                preflight = self._get_docker_preflight_result()
                trace.record(
                    "benchmark_preflight",
                    environment="docker",
                    status="ok" if preflight.available else "unsupported",
                    reason=preflight.reason,
                    detail=preflight.detail,
                )
                if not preflight.available:
                    result.status = "unsupported"
                    result.reason = preflight.reason
                    trace.record_completion("unsupported", preflight.detail)
                    log(f"Docker preflight unavailable: {preflight.detail or preflight.reason}")
                    return result
            if loaded.task.external_repo:
                workspace = await asyncio.to_thread(
                    self._clone_external_repo, loaded, task_output, log
                )
                log(f"Cloned external repo to: {workspace}")
                if not is_docker_task:
                    await asyncio.to_thread(self._install_repo_deps, workspace, log, loaded)
            else:
                workspace = await asyncio.to_thread(
                    self._create_worktree, loaded, task_output
                )
                log(f"Created worktree: {workspace}")
                hidden_backup = await asyncio.to_thread(
                    self._hide_agent_invisible_task_files, workspace, task_output
                )
                if hidden_backup:
                    log("Temporarily hid benchmarks/tasks from agent workspace")

            agent_result = await self._run_agent(
                loaded, workspace, task_output, trace, seed
            )
            log(f"Agent finished with status={agent_result.status}")
            # Carry the agent-side fields (tokens, iterations, workflow_*) onto
            # the result **once**, then mutate incrementally below. The three
            # rebuild points used to reconstruct a TaskResult wholesale and
            # silently dropped every field they did not list (grill Confirmed
            # Decision 3) — ``dataclasses.replace`` cannot regress that way.
            result.apply_agent_run(agent_result)

            if agent_result.status == REPLAY_STATUS:
                # dynamic-replay 只验证编排协议、不判分（grill Q10 读法 A）：
                # **不走** verifier，也不跑 test_command。否则同一任务的 record 与
                # replay 会被双重计数，污染完成率与 $/resolved-task。
                result = replace(
                    result,
                    status=REPLAY_STATUS,
                    duration_seconds=round(time.time() - start, 1),
                )
                result = self._annotate_e2e_verification(result)
                trace.record_completion(REPLAY_STATUS)
                log(f"Task result: {REPLAY_STATUS} (orchestration-only, not scored)")
                return result

            if hidden_backup:
                await asyncio.to_thread(
                    self._restore_agent_invisible_task_files, workspace, hidden_backup
                )
                log("Restored hidden benchmark task files before diff capture")

            await asyncio.to_thread(
                self._write_final_diff, workspace, artifacts.final_diff
            )
            trace.record_diff(
                str(artifacts.final_diff),
                self._git_diff_stat(workspace),
            )
            log(f"Captured final diff: {artifacts.final_diff}")

            if is_docker_task:
                patch_text = self._git_patch(workspace)
                if not patch_text.strip():
                    result = replace(
                        result,
                        status="failed",
                        duration_seconds=round(time.time() - start, 1),
                        test_runs=0,
                        reason=BenchmarkReason.NO_CHANGE.value,
                    )
                    trace.record_completion("failed", BenchmarkReason.NO_CHANGE.value)
                    log("Task result: failed (no_change)")
                    return result

                verifier = get_verifier(
                    loaded.task.task_family,
                    agent_name=self.agent_name,
                    model=self.model,
                )
                if verifier is None:
                    verifier_status = "unsupported"
                    reason = "task_family_unsupported"
                    detail = (
                        f"docker task family '{loaded.task.task_family}' "
                        "is not supported yet"
                    )
                    partial = None
                else:
                    verdict = await asyncio.to_thread(
                        verifier.verify,
                        loaded,
                        task_output,
                        patch_text,
                        log,
                    )
                    verifier_status = verdict.status
                    reason = verdict.reason
                    detail = verdict.detail
                    partial = verdict.partial
                artifacts.test_output.write_text(
                    detail or "(no framework harness output)\n",
                    errors="replace", encoding="utf-8",
                )
                log(f"Framework verification status={verifier_status}")
                if detail:
                    log("Framework verification detail saved to test_output.txt")

                if verifier_status == "passed":
                    if agent_result.status != "completed" or agent_result.reason:
                        status = "passed_with_warnings"
                        reason = agent_result.reason or BenchmarkReason.MODEL_FAILURE.value
                    else:
                        status = "passed"
                        reason = None
                else:
                    status = verifier_status

                result = replace(
                    result,
                    status=status,
                    duration_seconds=round(time.time() - start, 1),
                    test_runs=1 if verifier_status in {"passed", "failed"} else 0,
                    reason=reason,
                    partial=partial,
                )
                trace.record_completion(status, reason or "")
                log(f"Task result: {status}")
                return result

            if loaded.test_patch_path:
                await asyncio.to_thread(
                    self._apply_test_patch, workspace, loaded.test_patch_path, task_output
                )
                log(f"Applied test.patch: {loaded.test_patch_path}")

            # For requests tasks, start a local httpbin server to avoid
            # hitting httpbin.org (which may return 503).
            httpbin_proc = None
            extra_env: dict[str, str] = {}
            if loaded.task.repo == "psf/requests" and loaded.task.external_repo:
                httpbin_proc, httpbin_url = await asyncio.to_thread(
                    self._start_local_httpbin, workspace
                )
                if httpbin_url:
                    extra_env["HTTPBIN_URL"] = httpbin_url
                    log(f"Started local httpbin at {httpbin_url}")

            test_exit_code, test_output, test_duration_ms = await asyncio.to_thread(
                self._run_test_command,
                loaded.task.test_command,
                workspace,
                loaded.task.timeout_seconds,
                bool(loaded.task.external_repo),
                extra_env,
            )

            if httpbin_proc:
                await asyncio.to_thread(self._stop_local_httpbin, httpbin_proc)
                log("Stopped local httpbin")
            artifacts.test_output.write_text(test_output, errors="replace", encoding="utf-8")
            trace.record_test(
                loaded.task.test_command,
                test_exit_code,
                test_duration_ms,
                test_output,
            )
            log(f"Test command exit code: {test_exit_code}")

            reason = None
            if test_exit_code == 0:
                if agent_result.status != "completed" or agent_result.reason:
                    status = "passed_with_warnings"
                    reason = (
                        agent_result.reason
                        or BenchmarkReason.MODEL_FAILURE.value
                    )
                else:
                    status = "passed"
            else:
                status = "failed"
                reason = (
                    BenchmarkReason.TEST_TIMEOUT.value
                    if test_exit_code == -1 and "Timeout" in test_output
                    else BenchmarkReason.TEST_FAILURE.value
                )

            result = replace(
                result,
                status=status,
                test_exit_code=test_exit_code,
                duration_seconds=round(time.time() - start, 1),
                test_runs=1,
                reason=reason or agent_result.reason,
            )
            trace.record_completion(status)
            log(f"Task result: {status}")
        except Exception as exc:
            result.status = "error"
            result.duration_seconds = round(time.time() - start, 1)
            result.reason = BenchmarkReason.SETUP_ERROR.value
            log(f"Error: {type(exc).__name__}: {exc}")
            trace.record_completion("error", f"{type(exc).__name__}: {exc}")
        finally:
            if serving_token is not None:
                try:
                    reset_trace_sink(serving_token)
                except ValueError:
                    pass
            if serving_sink is not None:
                result.serving_trace_truncated = serving_sink.truncated
                serving_sink.close()
            if workspace and hidden_backup and hidden_backup.exists():
                await asyncio.to_thread(
                    self._restore_agent_invisible_task_files, workspace, hidden_backup
                )
            if workspace and not self.keep_worktrees:
                if loaded.task.external_repo:
                    await asyncio.to_thread(self._cleanup_external_repo, workspace)
                else:
                    await asyncio.to_thread(self._cleanup_worktree, workspace)
                log("Cleaned up workspace")

            result.planning_summary = result.planning_summary or trace.latest_planning_summary()
            result.write_json(artifacts.result_json)
            trace.write_to_file(artifacts.trace_json)
            artifacts.runner_log.write_text("\n".join(log_lines) + "\n", errors="replace", encoding="utf-8")

        return result

    def _create_worktree(self, loaded: LoadedTask, task_output: Path) -> Path:
        worktree = task_output / ".worktree"
        subprocess.run(
            ["git", "worktree", "add", "--detach", str(worktree), loaded.task.base_commit],
            cwd=self.source_repo,
            capture_output=True,
            text=True,
            timeout=30,
            check=True, errors="replace",
        )
        return worktree

    def _clone_external_repo(self, loaded: LoadedTask, task_output: Path, log=None) -> Path:
        """Clone an external repo at the task's base_commit into a temp workspace."""
        repo_dir = task_output / ".external_repo"
        repo_url = loaded.task.external_repo
        commit = loaded.task.base_commit
        repo_key = repo_url.rstrip("/").split("/")[-1].replace(".git", "")

        if self.clone_cache_dir:
            cache_dir = self.clone_cache_dir / f"{repo_key}_bare"
            if not cache_dir.exists():
                cache_dir.mkdir(parents=True, exist_ok=True)
                self._git_clone_with_retry(
                    repo_url, str(cache_dir), bare=True, log=log,
                )
            subprocess.run(
                ["git", "clone", "--shared", str(cache_dir), str(repo_dir)],
                capture_output=True, text=True, timeout=60, check=True, errors="replace",
            )
        else:
            self._git_clone_with_retry(
                repo_url, str(repo_dir), bare=False, log=log,
            )

        subprocess.run(
            ["git", "checkout", commit],
            cwd=repo_dir, capture_output=True, text=True, timeout=30, check=True, errors="replace",
        )
        return repo_dir

    def _git_clone_with_retry(
        self, url: str, dest: str, *, bare: bool = False,
        log=None,
    ) -> None:
        """Git clone with 3 retries and exponential backoff (1m, 2m, 4m)."""
        delays = [60, 120, 240]  # 1 min, 2 min, 4 min
        args = ["git", "clone"]
        if bare:
            args.append("--bare")
        args.extend([url, dest])

        last_exc = None
        for attempt in range(len(delays) + 1):
            try:
                subprocess.run(
                    args,
                    capture_output=True, text=True, timeout=300, check=True, errors="replace",
                )
                return
            except subprocess.CalledProcessError as exc:
                last_exc = exc
                if attempt < len(delays):
                    delay = delays[attempt]
                    if log:
                        log(f"Git clone failed (attempt {attempt + 1}/4), retrying in {delay}s: {exc.stderr[:200]}")
                    time.sleep(delay)
        raise last_exc  # type: ignore[misc]

    def _install_repo_deps(self, workspace: Path, log, loaded: LoadedTask) -> None:
        """Install repo deps using SWE-bench MAP_REPO_VERSION_TO_SPECS config."""
        from swebench.harness.constants import MAP_REPO_VERSION_TO_SPECS

        repo = loaded.task.repo
        version = loaded.task.version

        python_ver = "3.9"
        pip_packages: list[str] = []

        if version and repo in MAP_REPO_VERSION_TO_SPECS:
            specs = MAP_REPO_VERSION_TO_SPECS[repo]
            spec = specs.get(version, specs.get(list(specs.keys())[-1], {}))
            python_ver = spec.get("python", "3.9")
            pip_packages = list(spec.get("pip_packages", []))
            # SWE-bench's `packages` field: if it's a simple package name
            # (not a file path), it's a conda package to add to pip_packages.
            # e.g. "pytest" for requests, but "requirements.txt" for flask.
            pkg_src = spec.get("packages", "")
            if pkg_src and not any(pkg_src.endswith(ext) for ext in
                                   (".txt", ".yml", ".yaml", ".in", ".cfg", ".toml")):
                pip_packages.append(pkg_src)
            if spec.get("pre_install"):
                for pre_cmd in spec["pre_install"]:
                    subprocess.run(
                        pre_cmd, shell=True, cwd=workspace,
                        capture_output=True, text=True, timeout=60, errors="replace",
                    )
        else:
            pip_packages = ["pytest", "setuptools<70"]

        # Always pin setuptools<70 for pkg_resources
        has_setuptools = any(p.startswith("setuptools") for p in pip_packages)
        if not has_setuptools:
            pip_packages.append("setuptools<70")
        # Ensure pytest is present (may be conda-only in SWE-bench)
        if not any(p.startswith("pytest") for p in pip_packages):
            pip_packages.append("pytest<8")

        # requests tests need local httpbin
        if repo == "psf/requests":
            pip_packages.append("pytest-httpbin")
            pip_packages.append("werkzeug<3.0")

        log(f"Creating Python {python_ver} venv and installing deps (repo={repo}, version={loaded.task.version})...")
        subprocess.run(
            ["uv", "venv", "--python", python_ver],
            cwd=workspace, capture_output=True, text=True, timeout=120, errors="replace",
        )
        venv_python = str(workspace / ".venv" / "bin" / "python")

        install_args = ["uv", "pip", "install", "--python", venv_python] + pip_packages + ["-e", "."]
        proc = subprocess.run(
            install_args,
            cwd=workspace, capture_output=True, text=True, timeout=300, errors="replace",
        )
        if proc.returncode == 0:
            log(f"Dependencies installed successfully ({len(pip_packages)} packages)")
        else:
            log(f"Install failed: {proc.stderr[:300]}")
            install_args2 = ["uv", "pip", "install", "--python", venv_python] + pip_packages
            subprocess.run(
                install_args2,
                cwd=workspace, capture_output=True, text=True, timeout=300, errors="replace",
            )
            subprocess.run(
                ["uv", "pip", "install", "--python", venv_python, "-e", "."],
                cwd=workspace, capture_output=True, text=True, timeout=300, errors="replace",
            )

    def _cleanup_external_repo(self, workspace: Path) -> None:
        """Remove the cloned external repo."""
        if workspace.exists():
            shutil.rmtree(workspace, ignore_errors=True)

    async def _run_agent(
        self,
        loaded: LoadedTask,
        workspace: Path,
        task_output: Path,
        trace: TraceRecorder,
        seed: int | None = None,
    ):
        # 本轮 seed 交给 agent runner（若有该接口）：D2 的 workflow_record 要记
        # seed，而 ``AgentRunner.run`` 的五参签名按 Q8 不动——只能走这个 setter。
        # 同一轮里所有任务共享同一个 seed 值，并发写是幂等的。
        set_seed = getattr(self.agent_runner, "set_run_seed", None)
        if callable(set_seed):
            set_seed(seed)
        return await self.agent_runner.run(
            loaded.task,
            loaded.problem_statement,
            workspace,
            task_output,
            trace,
        )

    def _hide_agent_invisible_task_files(self, worktree: Path, task_output: Path) -> Path | None:
        task_inputs = worktree / "benchmarks" / "tasks"
        if not task_inputs.exists():
            return None
        hidden_parent = task_output / ".hidden"
        hidden_parent.mkdir(exist_ok=True)
        backup = hidden_parent / "benchmarks_tasks"
        if backup.exists():
            shutil.rmtree(backup)
        shutil.move(str(task_inputs), str(backup))
        return backup

    def _restore_agent_invisible_task_files(self, worktree: Path, backup: Path) -> None:
        target = worktree / "benchmarks" / "tasks"
        if target.exists() or not backup.exists():
            return
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(backup), str(target))

    def _write_final_diff(self, workspace: Path, output_path: Path) -> None:
        diff = self._git_patch(workspace)
        output_path.write_text((diff or "(no changes)") + "\n", errors="replace", encoding="utf-8")

    def _git_diff_stat(self, workspace: Path) -> str:
        return _run_git(["diff", "--stat"], workspace) or "(no changes)"

    def _git_patch(self, workspace: Path) -> str:
        return _run_git(["diff"], workspace)

    def _existing_test_roots(self, workspace: Path) -> list[str]:
        roots: list[str] = []
        for candidate in ("tests", "testing"):
            if (workspace / candidate).exists():
                roots.append(candidate)
                continue
            result = subprocess.run(
                ["git", "ls-tree", "-d", "--name-only", "HEAD", candidate],
                cwd=workspace,
                capture_output=True,
                text=True,
                timeout=10, errors="replace",
            )
            if result.returncode == 0 and result.stdout.strip() == candidate:
                roots.append(candidate)
        return roots

    def _apply_test_patch(self, workspace: Path, patch_path: Path, task_output: Path) -> None:
        # SWE-bench pattern: isolate test files from agent modifications.
        # Write the source patch OUTSIDE the workspace so git clean doesn't remove it.
        source_patch = task_output / ".agent_source.patch"
        test_roots = self._existing_test_roots(workspace)
        subprocess.run(
            ["git", "add", "-A"],
            cwd=workspace, timeout=10,
        )
        source_result = subprocess.run(
            ["git", "diff", "--cached", "--", ":!tests/", ":!testing/"],
            cwd=workspace,
            capture_output=True,
            text=True,
            timeout=10, errors="replace",
        )
        if source_result.stdout.strip():
            source_patch.write_text(source_result.stdout, encoding="utf-8")
            subprocess.run(
                ["git", "reset", "--hard", "HEAD"],
                cwd=workspace, timeout=10,
            )
            subprocess.run(
                ["git", "clean", "-fd"],
                cwd=workspace, timeout=10,
            )
            apply_result = subprocess.run(
                ["git", "apply", str(source_patch)],
                cwd=workspace,
                capture_output=True,
                text=True,
                timeout=10, errors="replace",
            )
            if apply_result.returncode != 0:
                raise RuntimeError(
                    f"Failed to re-apply agent source patch: "
                    f"{apply_result.stderr.strip() or apply_result.stdout.strip()}"
                )
        else:
            if test_roots:
                subprocess.run(
                    ["git", "checkout", "HEAD", "--", *test_roots],
                    cwd=workspace, timeout=10,
                )
                subprocess.run(
                    ["git", "clean", "-fd", "--", *test_roots],
                    cwd=workspace, timeout=10,
                )

        try:
            source_patch.unlink(missing_ok=True)
        except Exception:
            pass

        patch = subprocess.run(
            ["git", "apply", str(patch_path)],
            cwd=workspace,
            capture_output=True,
            text=True,
            timeout=10, errors="replace",
        )
        if patch.returncode != 0:
            raise RuntimeError(
                f"Failed to apply test patch {patch_path}: "
                f"{patch.stderr.strip() or patch.stdout.strip()}"
            )

    def _start_local_httpbin(self, workspace: Path) -> tuple:
        """Start a local httpbin server for requests tests. Returns (proc, url)."""
        import socket
        venv_python = str(workspace / ".venv" / "bin" / "python")
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        server_code = f"""
import sys
from httpbin import app as application
from werkzeug.serving import run_simple
run_simple('127.0.0.1', {port}, application, use_reloader=False)
"""
        try:
            proc = subprocess.Popen(
                [venv_python, "-c", server_code],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            time.sleep(2)
            if proc.poll() is not None:
                return None, None
            return proc, f"http://127.0.0.1:{port}"
        except Exception:
            return None, None

    def _stop_local_httpbin(self, proc) -> None:
        """Stop the local httpbin server."""
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    def _run_test_command(
        self,
        command: str,
        workspace: Path,
        timeout_seconds: int,
        is_external: bool = False,
        extra_env: dict[str, str] | None = None,
    ) -> tuple[int, str, float]:
        if is_external:
            venv_python = workspace / ".venv" / "bin" / "python"
            if venv_python.exists():
                command = command.replace(
                    "python -m pytest", f"{venv_python} -m pytest"
                )
        env = os.environ.copy()
        if extra_env:
            env.update(extra_env)
        start = time.time()
        try:
            proc = subprocess.run(
                command,
                cwd=workspace,
                shell=True,
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
                env=env, errors="replace",
            )
            output = f"$ {command}\n\n{proc.stdout}{proc.stderr}\n[Exit code: {proc.returncode}]"
            return proc.returncode, output, (time.time() - start) * 1000
        except subprocess.TimeoutExpired as exc:
            output = f"$ {command}\n\n{exc.stdout or ''}{exc.stderr or ''}\n[Timeout after {timeout_seconds}s]"
            return -1, output, (time.time() - start) * 1000

    def _cleanup_worktree(self, worktree: Path) -> None:
        subprocess.run(
            ["git", "worktree", "remove", "--force", str(worktree)],
            cwd=self.source_repo,
            capture_output=True,
            timeout=30,
        )
        if worktree.exists():
            shutil.rmtree(worktree, ignore_errors=True)


def _run_git(args: list[str], cwd: Path) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=10,
        check=True, errors="replace",
    )
    return proc.stdout.strip()


#: Replay 的 workflow 状态里算「异常完成」的那些（Q6 的硬断言前提）。
#:
#: **唯一源在 ``benchmarks.workflow_e2e.UNHEALTHY_WORKFLOW_STATUSES``**——本处只做
#: 别名，不再各自维护一份字面表。此前两处同名谓词各写一份集合，``stalled``
#: （change ``workflow-terminal-honesty`` #217：零节点成功 = 回放没验证到任何东西）
#: 只加进了一份，导致「record 干净 + replay 啥也没跑」被判「两侧一致、通过」。
_REPLAY_UNHEALTHY_STATUSES = UNHEALTHY_WORKFLOW_STATUSES


def _replay_completed_cleanly(result: TaskResult) -> bool:
    """回放是否无异常完成（Q6）。

    ``workflow_envelope`` 缺 status（采集本身失败）时保守判 False——宁可标
    「未验证」也不要静默当已验证（Q7）。
    """
    status = (result.workflow_envelope or {}).get("status")
    if not status:
        return False
    return status not in _REPLAY_UNHEALTHY_STATUSES


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _new_run_id() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H-%M-%S")
