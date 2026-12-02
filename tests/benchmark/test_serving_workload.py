# tests/benchmark/test_serving_workload.py
import json
from pathlib import Path

import pytest

from benchmarks.serving_workload import (
    MAX_MESSAGE_BYTES,
    MAX_REQUESTS,
    MAX_REQUESTS_LARGE,
    SERVING_WORKLOAD_SCHEMA,
    WorkloadError,
    export_workloads_from_trace,
    load_serving_workload,
    parse_serving_workload,
)


def _workload(**overrides) -> dict:
    data = {
        "schema_version": SERVING_WORKLOAD_SCHEMA,
        "name": "tiny",
        "seed": 7,
        "generated_from_trace": False,
        "source_trace_schema": None,
        "metadata": {"note": "x"},
        "defaults": {
            "model": "tiny",
            "stream": True,
            "temperature": 0.0,
            "max_tokens": 8,
            "max_in_flight": 2,
            "include_usage": True,
        },
        "slo": {"ttft_ms": 500, "tpot_ms": 50, "e2el_ms": 5000},
        "requests": [
            {
                "id": "r2",
                "arrival_ms": 10,
                "session_id": "s1",
                "prefix_group": "sha256:" + "a" * 64,
                "prefix_epoch": 0,
                "workflow_id": "w1",
                "node_id": "n1",
                "priority": 0,
                "deadline_ms": 0,
                "messages": [
                    {"role": "system", "content": "be nice"},
                    {"role": "user", "content": "hi"},
                ],
                "max_tokens": 4,
                "seed": 0,
                "length_truncated": False,
                "metadata": {"original_prompt_tokens": 3},
            },
            {
                "id": "r1",
                "arrival_ms": 0,
                "messages": [{"role": "user", "content": "first"}],
            },
        ],
    }
    data.update(overrides)
    return data


def test_loads_valid_chat_workload_with_extension_fields():
    workload = parse_serving_workload(_workload())
    assert workload.name == "tiny"
    assert [request.id for request in workload.requests] == ["r1", "r2"]
    assert workload.requests[1].prefix_epoch == 0
    assert workload.requests[1].priority == 0
    assert workload.requests[1].deadline_ms == 0
    assert workload.slo.ttft_ms == 500
    assert workload.generated_from_trace is False


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d.update({"tools": []}),
        lambda d: d["defaults"].update({"tools": []}),
        lambda d: d["requests"][0].update({"tools": []}),
        lambda d: d["requests"][0].update({"tool_calls": []}),
        lambda d: d["requests"][0].update({"tool_choice": "auto"}),
        lambda d: d["requests"][0]["messages"][0].update({"tool_calls": []}),
        lambda d: d["requests"][0]["messages"][0].update({"role": "tool"}),
        lambda d: d["requests"][0]["messages"][0].update({"content": [{"type": "text"}]}),
        lambda d: d["defaults"].update({"stream": False}),
    ],
)
def test_rejects_tool_workloads_and_non_streaming(mutate):
    data = _workload()
    mutate(data)
    with pytest.raises(WorkloadError):
        parse_serving_workload(data)


def test_rejects_empty_requests_and_resource_caps():
    with pytest.raises(WorkloadError):
        parse_serving_workload(_workload(requests=[]))

    requests = [
        {"id": f"r{i}", "arrival_ms": i, "messages": [{"role": "user", "content": "x"}]}
        for i in range(MAX_REQUESTS + 1)
    ]
    with pytest.raises(WorkloadError):
        parse_serving_workload(_workload(requests=requests))
    # allow_large raises the request-count cap to 64, not beyond it.
    workload = parse_serving_workload(_workload(requests=requests), allow_large=True)
    assert len(workload.requests) == MAX_REQUESTS + 1
    with pytest.raises(WorkloadError):
        parse_serving_workload(_workload(requests=requests * 2), allow_large=True)

    big_prompt = {
        "id": "big",
        "arrival_ms": 0,
        "messages": [{"role": "user", "content": "x" * (MAX_MESSAGE_BYTES + 1)}],
    }
    with pytest.raises(WorkloadError):
        parse_serving_workload(_workload(requests=[big_prompt]))

    with pytest.raises(WorkloadError):
        parse_serving_workload(_workload(defaults={**_workload()["defaults"], "max_tokens": 65}))
    with pytest.raises(WorkloadError):
        parse_serving_workload(_workload(defaults={**_workload()["defaults"], "max_in_flight": 17}))


@pytest.mark.parametrize(
    "field,value",
    [
        ("session_id", "bad\nid"),
        ("workflow_id", "wf " * 100),
        ("node_id", "节点"),
    ],
)
def test_rejects_invalid_metadata_text(field, value):
    data = _workload()
    data["requests"][0][field] = value
    with pytest.raises(WorkloadError) as exc:
        parse_serving_workload(data)
    assert field in str(exc.value)


def test_rejects_invalid_metadata_values():
    cases = [
        ("prefix_group", "sha256:xyz"),
        ("prefix_epoch", -1),
        ("priority", 2**31),
        ("deadline_ms", -1),
        ("arrival_ms", -1),
        ("id", ""),
    ]
    for field, value in cases:
        data = _workload()
        data["requests"][0][field] = value
        with pytest.raises(WorkloadError):
            parse_serving_workload(data)

    duplicate = _workload()
    duplicate["requests"][1]["id"] = "r2"
    with pytest.raises(WorkloadError):
        parse_serving_workload(duplicate)


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d.update({"unknown": 1}),
        lambda d: d["defaults"].update({"unknown": 1}),
        lambda d: d["requests"][0].update({"unknown": 1}),
        lambda d: d["requests"][0]["messages"][0].update({"unknown": 1}),
        lambda d: d.update({"slo": {"unknown": 1}}),
    ],
)
def test_rejects_unknown_fields(mutate):
    data = _workload()
    mutate(data)
    with pytest.raises(WorkloadError):
        parse_serving_workload(data)


def test_load_from_file_and_sha(tmp_path):
    path = tmp_path / "w.json"
    path.write_text(json.dumps(_workload()), encoding="utf-8")
    workload = load_serving_workload(path)
    assert workload.path == path
    assert len(workload.sha256) == 64


# ── trace -> shape export ───────────────────────────────────────────


def _synthetic_trace(path: Path, count: int = 200) -> None:
    records = []
    for i in range(count):
        records.append(
            {
                "schema": "serving-trace/1",
                "request_id": f"req-{i:03d}",
                # Run identity vs. actually-emitted serving session.
                "session_id": f"run-{i % 4}",
                "serving_session_id": f"s{i % 4}",
                "metadata_emitted": True,
                "workflow_id": None,
                "node_id": None,
                "prefix_group": "sha256:" + f"{i:064x}"[-64:],
                "prefix_epoch": 0 if i % 5 == 0 else None,
                "priority": None,
                "deadline_ms": None,
                "started_at_ms": 1_000_000 + i * 25,
                "prompt_tokens": 1000 if i == 3 else 100,
                "output_tokens": 300 if i == 3 else 10,
                "tool_call_count": 2 if i == 0 else 0,
                "tool_args_bytes": 42 if i == 0 else 0,
            }
        )
    path.write_text(
        "\n".join(json.dumps(record) for record in records) + "\n", encoding="utf-8"
    )


def test_export_shards_200_records_and_roundtrips(tmp_path):
    trace = tmp_path / "serving_trace.jsonl"
    _synthetic_trace(trace, 200)
    manifest = export_workloads_from_trace(trace, tmp_path / "out", name="shape")

    assert manifest["part_count"] == (200 + MAX_REQUESTS - 1) // MAX_REQUESTS
    assert manifest["total_request_count"] == 200
    assert len(manifest["parts"]) == manifest["part_count"]

    total = 0
    for part in manifest["parts"]:
        workload = load_serving_workload(tmp_path / "out" / part["file"])
        assert len(workload.requests) <= MAX_REQUESTS
        assert workload.generated_from_trace is True
        assert workload.source_trace_schema == "serving-trace/1"
        assert workload.metadata["part_index"] == part["part_index"]
        assert workload.metadata["part_count"] == manifest["part_count"]
        assert workload.metadata["original_request_count"] == 200
        assert workload.requests[0].arrival_ms == 0
        for request in workload.requests:
            assert request.metadata
            assert "tools" not in request.metadata
        total += len(workload.requests)
    assert total == 200

    # Second shard's part_start_offset_ms is preserved while arrival rebases.
    second = manifest["parts"][1]
    second_workload = load_serving_workload(tmp_path / "out" / second["file"])
    assert second_workload.metadata["part_start_offset_ms"] == second["part_start_offset_ms"]
    assert second_workload.requests[0].arrival_ms == 0
    assert second["part_start_offset_ms"] > 0


def test_export_clamps_lengths_and_marks_truncated(tmp_path):
    trace = tmp_path / "t.jsonl"
    _synthetic_trace(trace, 5)
    manifest = export_workloads_from_trace(trace, tmp_path / "out", name="clamp")
    workload = load_serving_workload(tmp_path / "out" / manifest["parts"][0]["file"])
    truncated = [request for request in workload.requests if request.length_truncated]
    assert len(truncated) == 1
    request = truncated[0]
    assert request.metadata["original_prompt_tokens"] == 1000
    assert request.metadata["original_output_tokens"] == 300
    assert request.prompt_bytes <= 1024
    assert request.max_tokens <= 64
    first = next(request for request in workload.requests if request.id == "req-000")
    assert first.metadata["tool_call_count"] == 2
    assert first.metadata["tool_args_bytes"] == 42


def test_export_allow_large_uses_64_per_shard(tmp_path):
    trace = tmp_path / "t.jsonl"
    _synthetic_trace(trace, 200)
    manifest = export_workloads_from_trace(
        trace, tmp_path / "out", name="large", allow_large=True
    )
    assert manifest["part_size_limit"] == MAX_REQUESTS_LARGE
    assert manifest["part_count"] == (200 + MAX_REQUESTS_LARGE - 1) // MAX_REQUESTS_LARGE
    for part in manifest["parts"]:
        workload = load_serving_workload(tmp_path / "out" / part["file"], allow_large=True)
        assert len(workload.requests) <= MAX_REQUESTS_LARGE


def test_export_preserves_null_sentinels(tmp_path):
    trace = tmp_path / "t.jsonl"
    _synthetic_trace(trace, 10)
    manifest = export_workloads_from_trace(trace, tmp_path / "out", name="nulls")
    workload = load_serving_workload(tmp_path / "out" / manifest["parts"][0]["file"])
    priorities = {request.priority for request in workload.requests}
    epochs = [request.prefix_epoch for request in workload.requests]
    assert priorities == {None}
    assert None in epochs
    assert 0 in epochs


# ── B: replay only actually-emitted serving identity ────────────────


def _write_trace_records(path: Path, records: list[dict]) -> None:
    payload = []
    for index, record in enumerate(records):
        base = {
            "schema": "serving-trace/1",
            "request_id": f"req-{index}",
            "started_at_ms": 1000 + index,
            "prompt_tokens": 10,
            "output_tokens": 2,
        }
        base.update(record)
        payload.append(base)
    path.write_text(
        "\n".join(json.dumps(item) for item in payload) + "\n", encoding="utf-8"
    )


def test_export_uses_serving_session_only_when_metadata_emitted(tmp_path):
    trace = tmp_path / "t.jsonl"
    _write_trace_records(
        trace,
        [
            {
                "session_id": "run-7",
                "serving_session_id": "S",
                "metadata_emitted": True,
                "prefix_group": "sha256:" + "a" * 64,
                "prefix_epoch": 4,
                "priority": 0,
                "workflow_id": "wf",
                "node_id": "nd",
            }
        ],
    )
    manifest = export_workloads_from_trace(trace, tmp_path / "out", name="emitted")
    workload = load_serving_workload(tmp_path / "out" / manifest["parts"][0]["file"])
    request = workload.requests[0]
    assert request.session_id == "S"  # not the trace run identity
    assert request.prefix_epoch == 4
    assert request.priority == 0
    assert request.prefix_group == "sha256:" + "a" * 64
    assert request.workflow_id == "wf"
    assert request.node_id == "nd"
    # Attribution only, not a replay header.
    assert request.metadata["trace_session_id"] == "run-7"


def test_export_old_trace_without_metadata_emitted_omits_serving_identity(tmp_path):
    trace = tmp_path / "t.jsonl"
    _write_trace_records(
        trace,
        [
            {
                # Old serving-trace/1 records have no metadata_emitted field.
                "session_id": "run-7",
                "serving_session_id": "S",
                "prefix_group": "sha256:" + "b" * 64,
                "prefix_epoch": 4,
                "priority": 2,
                "workflow_id": "wf",
                "node_id": "nd",
            }
        ],
    )
    manifest = export_workloads_from_trace(trace, tmp_path / "out", name="old")
    workload = load_serving_workload(tmp_path / "out" / manifest["parts"][0]["file"])
    request = workload.requests[0]
    assert request.session_id is None  # no fallback to run-7 / subagent id
    assert request.prefix_epoch is None
    assert request.priority is None
    # Non-identity routing fields still flow through.
    assert request.prefix_group == "sha256:" + "b" * 64
    assert request.workflow_id == "wf"
    assert request.node_id == "nd"
    assert request.metadata["trace_session_id"] == "run-7"  # attribution only


def test_export_four_siblings_without_serving_state_are_not_split(tmp_path):
    trace = tmp_path / "t.jsonl"
    _write_trace_records(
        trace,
        [
            {
                "session_id": f"run-{i}",
                "serving_session_id": None,
                "metadata_emitted": False,
                "prefix_group": "sha256:" + f"{i:064x}",
                "prefix_epoch": None,
            }
            for i in range(4)
        ],
    )
    manifest = export_workloads_from_trace(trace, tmp_path / "out", name="siblings")
    workload = load_serving_workload(tmp_path / "out" / manifest["parts"][0]["file"])
    assert len(workload.requests) == 4
    assert {request.session_id for request in workload.requests} == {None}
    assert {request.prefix_epoch for request in workload.requests} == {None}


def test_export_four_siblings_share_the_parent_serving_session(tmp_path):
    trace = tmp_path / "t.jsonl"
    _write_trace_records(
        trace,
        [
            {
                "session_id": f"run-{i}",
                "serving_session_id": "S",
                "metadata_emitted": True,
                "prefix_group": "sha256:" + "c" * 64,
                "prefix_epoch": 0,
            }
            for i in range(4)
        ],
    )
    manifest = export_workloads_from_trace(trace, tmp_path / "out", name="shared")
    workload = load_serving_workload(tmp_path / "out" / manifest["parts"][0]["file"])
    assert {request.session_id for request in workload.requests} == {"S"}
