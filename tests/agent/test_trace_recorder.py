import json

from agent.trace_recorder import TraceRecorder


def test_trace_recorder_records_required_step_types(tmp_path):
    recorder = TraceRecorder(task_id="task-1")
    recorder.record_tool_call("Edit", {"path": "app.py"})
    recorder.record_edit("app.py", "ok", "1 replacement")
    recorder.record_diff(str(tmp_path / "final.diff"), "1 file changed")
    recorder.record_test("pytest -q", 0, 12.2, "1 passed")

    data = recorder.to_dict()
    assert [step["type"] for step in data["steps"]] == [
        "tool_call",
        "edit",
        "diff",
        "test",
    ]


def test_trace_recorder_preserves_full_observation():
    recorder = TraceRecorder(task_id="task-1")
    long_output = "x" * 1000
    recorder.record_tool_result("Bash", "ok", 1, long_output)

    output = recorder.to_dict()["steps"][0]["data"]["observation"]
    assert len(output) == 1000
    assert output == long_output


def test_trace_recorder_writes_json(tmp_path):
    recorder = TraceRecorder(task_id="task-1")
    recorder.record_completion("passed")
    path = tmp_path / "trace.json"

    recorder.write_to_file(path)

    assert json.loads(path.read_text(encoding="utf-8"))["task_id"] == "task-1"


def test_trace_recorder_records_mode_metadata_and_run_started():
    recorder = TraceRecorder(
        task_id="task-1",
        mode="read_only",
        session_id="session-1",
        run_id="run-1",
    )
    recorder.record_run_started()

    data = recorder.to_dict()

    assert data["session_id"] == "session-1"
    assert data["run_id"] == "run-1"
    assert data["mode"] == "read_only"
    assert data["steps"][0]["type"] == "run_started"
    assert data["steps"][0]["data"]["mode"] == "read_only"
    assert data["steps"][0]["data"]["session_id"] == "session-1"
    assert data["steps"][0]["data"]["run_id"] == "run-1"


def test_trace_recorder_records_planning_state():
    recorder = TraceRecorder(task_id="task-1")
    snapshot = {
        "items": [
            {
                "id": "item-1",
                "content": "Run tests",
                "status": "in_progress",
                "note": None,
            }
        ],
        "summary": {
            "total": 1,
            "pending": 0,
            "in_progress": 1,
            "completed": 0,
            "failed": 0,
            "skipped": 0,
            "current_item": {
                "id": "item-1",
                "content": "Run tests",
                "status": "in_progress",
                "note": None,
            },
        },
    }

    recorder.record_planning_state(snapshot)

    step = recorder.to_dict()["steps"][0]
    assert step["type"] == "planning_state_updated"
    assert step["data"] == snapshot
    assert recorder.latest_planning_summary() == snapshot["summary"]


def test_trace_recorder_records_plan_document():
    recorder = TraceRecorder(task_id="task-1")
    document = {
        "title": "Add plan mode",
        "markdown": "# Add plan mode",
        "steps": ["Read docs", "Implement"],
        "planning_state": {"items": [], "summary": {"total": 0}},
    }

    recorder.record_plan_document("plan_document_submitted", document)

    step = recorder.to_dict()["steps"][0]
    assert step["type"] == "plan_document_submitted"
    assert step["data"] == document


def test_trace_recorder_records_draft_plan_document():
    recorder = TraceRecorder(task_id="task-1")
    document = {
        "title": "Draft",
        "markdown": "# Draft",
        "steps": ["Read docs"],
        "status": "draft",
    }

    recorder.record_plan_document("plan_document_updated", document)

    step = recorder.to_dict()["steps"][0]
    assert step["type"] == "plan_document_updated"
    assert step["data"] == document


def test_trace_recorder_sanitizes_image_blocks():
    """trace 中 ImageBlock 的 base64 被替换为 [image: file_path]"""
    from agent.message import TextBlock, ImageBlock, ImageUrl

    recorder = TraceRecorder(task_id="task-1")
    # record_tool_result 接收 ContentBlock list
    result_blocks = [
        TextBlock(text="[image: /tmp/img.png, 100x100]"),
        ImageBlock(
            image_url=ImageUrl(url="data:image/png;base64,VERYLONGBASE64STRING"),
            file_path="/tmp/img.png",
        ),
    ]
    recorder.record_tool_result("Read", "ok", 1, result_blocks)

    step = recorder.to_dict()["steps"][0]
    observation = step["data"]["observation"]
    assert isinstance(observation, str)
    assert "[image: /tmp/img.png]" in observation
    assert "VERYLONGBASE64STRING" not in observation


def test_trace_recorder_records_user_message_bounded():
    recorder = TraceRecorder(task_id="task-1")
    recorder.record_user_message("hello", 2)
    data = recorder.to_dict()
    assert data["schema_version"] == "1.1"
    step = data["steps"][0]
    assert step["type"] == "user_message"
    assert step["data"]["content"] == "hello"
    assert step["data"]["image_count"] == 2


def test_trace_recorder_user_message_bounds_unless_full_trace():
    long_text = "x" * 5000
    bounded = TraceRecorder(task_id="task-1")
    bounded.record_user_message(long_text)
    content = bounded.to_dict()["steps"][0]["data"]["content"]
    assert content.endswith("…[truncated]")
    assert len(content) < 5000

    full = TraceRecorder(task_id="task-1", full_trace=True)
    full.record_user_message(long_text)
    assert full.to_dict()["steps"][0]["data"]["content"] == long_text
