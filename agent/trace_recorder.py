from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, TYPE_CHECKING

if TYPE_CHECKING:
    from agent.message import ContentBlock


@dataclass
class TraceStep:
    step: int
    type: str
    data: dict[str, Any] = field(default_factory=dict)
    timestamp: float = 0.0


#: trace/tool_calls_made 的 bounded 预览字符数（D2：无消费者按 ref 回读，只需预览）。
#: 值取子 agent transcript 的单条内容上限，三者同义——都是「模型/人类读取侧的界」。
TRACE_PREVIEW_CHARS = 4000

#: 有界 observation 的诚实标记（无 ref——trace/tcm 不落 ref，D2/D8）。
TRACE_BOUNDED_MARKER = "…[truncated]"


def bound_text(text: str, limit: int = TRACE_PREVIEW_CHARS) -> str:
    """把一段文本裁成有界预览 + 诚实标记；短文本 no-op（纯收益，D2）。"""
    if len(text) <= limit:
        return text
    return text[:limit] + TRACE_BOUNDED_MARKER


def bound_value(value: Any, limit: int = TRACE_PREVIEW_CHARS) -> Any:
    """对 ``arguments`` 这类嵌套结构做有界化：递归截断其中的超长字符串。

    保结构形状（dict/list 键不变），只把超长叶字符串换成有界预览——上层消费者
    （``.get("path")`` 等）仍能取值，大正文（一次 ``Write`` 的 300KB）不再常驻。
    """
    if isinstance(value, str):
        return bound_text(value, limit)
    if isinstance(value, dict):
        return {key: bound_value(item, limit) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [bound_value(item, limit) for item in value]
    return value


class TraceRecorder:
    def __init__(
        self,
        task_id: str = "",
        full_trace: bool = False,
        mode: str = "build",
        session_id: str | None = None,
        run_id: str | None = None,
    ):
        self.task_id = task_id
        #: ``full_trace=True`` 时保留完整 observation / arguments（benchmark 事后分析，
        #: D11）。默认 False ⇒ 有界预览——全文无模型面消费者，见 D2 核对表。
        self.full_trace = full_trace
        self.mode = mode
        self.session_id = session_id
        self.run_id = run_id
        self.steps: list[TraceStep] = []
        self.started_at = time.time()

    def set_run_identity(
        self,
        *,
        session_id: str | None = None,
        run_id: str | None = None,
    ) -> None:
        if session_id is not None:
            self.session_id = session_id
        if run_id is not None:
            self.run_id = run_id

    def record(self, step_type: str, **data: Any) -> None:
        # Attach a wall-clock timestamp to the step (not the data payload) so
        # event data stays clean and backward compatible.
        self.steps.append(
            TraceStep(
                step=len(self.steps) + 1,
                type=step_type,
                data=data,
                timestamp=time.time(),
            )
        )

    def record_run_started(self, mode: str | None = None) -> None:
        if mode is not None:
            self.mode = mode
        data: dict[str, Any] = {"mode": self.mode}
        if self.session_id is not None:
            data["session_id"] = self.session_id
        if self.run_id is not None:
            data["run_id"] = self.run_id
        self.record("run_started", **data)

    def record_user_message(self, content: str, image_count: int = 0) -> None:
        """Record the user input that started a run (change supervisor-s0-seams).

        Bounded like the other recorder text fields unless ``full_trace`` is on.
        """
        if not self.full_trace:
            content = bound_text(content) if content else ""
        self.record("user_message", content=content, image_count=int(image_count))

    def record_mode_changed(self, transition: dict[str, Any]) -> None:
        new_mode = transition.get("new_mode")
        if isinstance(new_mode, str):
            self.mode = new_mode
        self.record("mode_changed", **transition)

    def record_iteration(
        self,
        iteration: int,
        assistant_preview: str = "",
        tool_calls: list[dict[str, Any]] | None = None,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        model: str | None = None,
        finish_reason: str | None = None,
    ) -> None:
        # ``assistant_preview`` 名义是 preview、实为 ``response.content`` 全文
        # （D6b）：不有界它就是一条无界通道。``tool_calls`` 的 arguments 同理。
        if not self.full_trace:
            assistant_preview = bound_text(assistant_preview) if assistant_preview else ""
            if tool_calls:
                tool_calls = bound_value(tool_calls)
        self.record(
            "llm_iteration",
            iteration=iteration,
            assistant_preview=assistant_preview,
            tool_calls=tool_calls or [],
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            model=model,
            finish_reason=finish_reason,
        )

    def record_tool_call(self, tool_name: str, arguments: dict[str, Any]) -> None:
        if not self.full_trace:
            arguments = bound_value(arguments)
        self.record("tool_call", tool_name=tool_name, arguments=arguments)

    def record_tool_result(
        self,
        tool_name: str,
        status: str,
        duration_ms: float,
        observation: str | list["ContentBlock"],
        *,
        error_type: str | None = None,
        approval_required: bool | None = None,
        approval_granted: bool | None = None,
    ) -> None:
        if isinstance(observation, list):
            observation = self._sanitize_observation(observation)
        # D2/D8：trace 的 observation 无消费者按 ref 回读 ⇒ 只需 bounded 预览 +
        # 诚实标记（不落 ref）。分析字段（状态/错误类型/工具名/时长）不变。
        if not self.full_trace:
            observation = bound_text(observation)
        data: dict[str, Any] = {
            "tool_name": tool_name,
            "status": status,
            "duration_ms": round(duration_ms, 1),
            "observation": observation,
            "error_type": error_type,
        }
        # Quality event schema (batch-2 Q10): approval context is optional and
        # backward-compatible, consumed by tool-governance quality and #78.
        if approval_required is not None:
            data["approval_required"] = bool(approval_required)
        if approval_granted is not None:
            data["approval_granted"] = bool(approval_granted)
        self.record("tool_result", **data)

    @staticmethod
    def _sanitize_observation(blocks: list["ContentBlock"]) -> str:
        """将 content blocks 转为 trace-safe 文本（图片替换为路径引用）"""
        from agent.message import ImageBlock, TextBlock

        parts: list[str] = []
        for block in blocks:
            if isinstance(block, TextBlock):
                parts.append(block.text)
            elif isinstance(block, ImageBlock):
                ref = block.file_path or "pasted image"
                parts.append(f"[image: {ref}]")
        return "\n".join(parts)

    def record_sandbox_event(self, event: str, **data: Any) -> None:
        """Record a structured sandbox event (denied/kill/oom/degraded).

        Additive and backward-compatible: a new ``sandbox`` step type whose
        data payload stays clean (timestamp is a TraceStep field). New step
        types are open-ended and do not bump ``schema_version`` — only
        structural changes to existing step payloads do.
        """
        self.record("sandbox", event=event, **data)

    def record_approval_request(self, request: dict[str, Any]) -> None:
        self.record("approval_request", **request)

    def record_approval_response(self, response: dict[str, Any]) -> None:
        self.record("approval_response", **response)

    def record_edit(self, path: str, status: str, summary: str) -> None:
        # ``summary`` 实为 Edit 工具结果全文（loop.py:1008）——同上，需 bounded。
        if not self.full_trace:
            summary = bound_text(summary)
        self.record("edit", tool_name="Edit", path=path, status=status, summary=summary)

    def record_compaction(
        self,
        before_messages: int,
        after_messages: int,
        before_tokens: int,
        after_tokens: int,
        tiers: list[dict] | None = None,
    ) -> None:
        """Record a memory compaction with before/after stats and tier trail."""
        self.record(
            "memory_compaction",
            before_messages=before_messages,
            after_messages=after_messages,
            before_tokens=before_tokens,
            after_tokens=after_tokens,
            tiers=tiers or [],
        )

    def record_parallel_execution(self, group: list[str]) -> None:
        self.record("parallel_execution_start", tools=group)

    def record_tool_result_spill(
        self,
        *,
        spilled_messages: int,
        bounded_ledger: int,
        released_bytes: int,
    ) -> None:
        """Record a tool-result spill/bounded pass (D9, aligns ``record_compaction``).

        ``spilled_messages`` counts lossless ``messages`` spills (which carry a ref).
        ``bounded_ledger`` counts **`tool_calls_made` entries** bounded (lossy, no
        ref), across both the error and normal result paths (L3). The trace's own
        observation/arguments bounding happens inside ``record_tool_result`` /
        ``record_tool_call`` and is **not** part of this count — this field's
        semantics are deliberately "ledger (tcm) only"; the trace side is
        independently bounded and visible in the trace itself. Never silent.
        """
        self.record(
            "tool_result_spill",
            spilled_messages=spilled_messages,
            bounded_ledger=bounded_ledger,
            released_bytes=released_bytes,
        )

    def record_diff(self, diff_path: str, summary: str) -> None:
        self.record("diff", diff_path=diff_path, summary=summary)

    def record_test(
        self,
        command: str,
        exit_code: int,
        duration_ms: float,
        output: str,
    ) -> None:
        self.record(
            "test",
            command=command,
            exit_code=exit_code,
            duration_ms=round(duration_ms, 1),
            output=output,
        )

    def record_planning_state(self, snapshot: dict[str, Any]) -> None:
        self.record("planning_state_updated", **snapshot)

    def record_plan_document(
        self,
        event_type: str,
        document: dict[str, Any],
    ) -> None:
        self.record(event_type, **document)

    def latest_planning_summary(self) -> dict[str, Any] | None:
        for step in reversed(self.steps):
            if step.type == "planning_state_updated":
                summary = step.data.get("summary")
                return summary if isinstance(summary, dict) else None
        return None

    def record_llm_error(
        self, error_type: str, message: str = "", detail: str = "",
    ) -> None:
        """Record a structured LLM call failure (additive step type ``llm_error``).

        Called at the failure source before re-raising, so the exception path
        keeps its control flow while the trace gains a structured signal.
        ``detail`` is an optional bounded provider HTTP body (issue #304);
        omitted entirely when empty so existing trace shapes stay unchanged.
        """
        data: dict[str, Any] = {"error_type": error_type, "message": message}
        if detail:
            data["detail"] = bound_text(detail)
        self.record("llm_error", **data)

    def record_completion(self, status: str, content: str = "") -> None:
        self.record(
            "completion",
            status=status,
            content=content,
            duration_seconds=round(time.time() - self.started_at, 1),
        )

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "task_id": self.task_id,
            "mode": self.mode,
            "full_trace": self.full_trace,
            "duration_seconds": round(time.time() - self.started_at, 1),
            "schema_version": "1.1",
        }
        if self.session_id is not None:
            data["session_id"] = self.session_id
        if self.run_id is not None:
            data["run_id"] = self.run_id
        data["steps"] = [asdict(step) for step in self.steps]
        return data

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2, ensure_ascii=False)

    def write_to_file(self, path: str | Path) -> None:
        Path(path).write_text(self.to_json() + "\n", errors="replace", encoding="utf-8")


def iter_failure_steps(steps: Any):
    """按时间序产出 trace 里的**失败步骤**。

    失败判据是**读取侧**的：``status`` 不为 ``"ok"`` 的 ``tool_result``（该字段由
    ``agent/loop.py`` 的生产者算出，见 ``record_tool_result``）+ 全部 ``llm_error``。
    本函数只读不改——本仓库的失败信号此前没有任何用户面出口（issue #215）。

    容忍残缺 step：非 dict、缺 ``data``、``data`` 不是 dict 一律跳过，不让一条
    脏记录把整段投影带崩。
    """
    for step in steps or ():
        if not isinstance(step, dict):
            continue
        data = step.get("data")
        if not isinstance(data, dict):
            continue
        step_type = step.get("type")
        if step_type == "llm_error":
            yield step
        elif step_type == "tool_result" and str(data.get("status") or "") != "ok":
            yield step


def count_failures(trace: dict | None) -> int | None:
    """trace 里的失败步骤数；``None`` 表示**没有可用的 trace**。

    ``None`` 与 ``0`` 是两件事，调用方不得折叠：前者的意思是「没有采集到」
    （无 trace，或 trace 存在但一步都没跑），后者的意思是「采集到了、零失败」。
    这正是 OTel ``Unset`` 重载踩过的坑（change fix-issue-215 的 D1/F2）。
    """
    if not isinstance(trace, dict):
        return None
    steps = trace.get("steps") or []
    if not steps:
        return None
    return sum(1 for _ in iter_failure_steps(steps))


class TraceRecorderSandboxSink:
    """SandboxEventSink adapter that records into a TraceRecorder.

    Non-blocking: appends a ``sandbox`` step, matching the rest of the
    recorder's synchronous event API.
    """

    def __init__(self, recorder: TraceRecorder) -> None:
        self._recorder = recorder

    def emit(self, event: str, **data: Any) -> None:
        self._recorder.record_sandbox_event(event, **data)
