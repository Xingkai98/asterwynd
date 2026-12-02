# tests/agent/test_serving_metadata.py
from unittest.mock import patch

import pytest

from agent.config import AsterwyndConfig, ConfigError, ServingConfig, load_config
from agent.message import Message, TextBlock
from agent.openai_llm import OpenAILLM
from agent.request_trace import (
    RequestMetadata,
    build_stable_prefix_plan,
    set_request_metadata,
    reset_request_metadata,
)
from agent.tools.registry import ToolRegistry


def _write(tmp_path, data) -> "object":
    path = tmp_path / "asterwynd.yaml"
    path.write_text(data, encoding="utf-8")
    return path


def test_serving_config_defaults_off():
    config = load_config(config_path=None)
    assert config.serving == ServingConfig(
        trace_enabled=False,
        trace_max_bytes=10_000_000,
        emit_metadata_headers=False,
    )


def test_serving_config_parses_valid_block(tmp_path):
    path = _write(
        tmp_path,
        "serving:\n"
        "  trace_enabled: true\n"
        "  trace_max_bytes: 2048\n"
        "  emit_metadata_headers: true\n",
    )
    config = load_config(config_path=path)
    assert config.serving.trace_enabled is True
    assert config.serving.trace_max_bytes == 2048
    assert config.serving.emit_metadata_headers is True


@pytest.mark.parametrize(
    "snippet",
    [
        "serving:\n  trace_enabled: 'yes'\n",
        "serving:\n  emit_metadata_headers: 1\n",
        "serving:\n  trace_max_bytes: 100\n",
        "serving:\n  trace_max_bytes: true\n",
        "serving:\n  unknown_key: 1\n",
        "serving: []\n",
    ],
)
def test_serving_config_rejects_invalid_values(tmp_path, snippet):
    path = _write(tmp_path, snippet)
    with pytest.raises(ConfigError):
        load_config(config_path=path)


def test_build_llm_passes_emit_switch_only_when_enabled(monkeypatch):
    import agent.main as main_module

    monkeypatch.setenv("OPENAI_API_KEY", "k")
    config = AsterwyndConfig(serving=ServingConfig(emit_metadata_headers=True))
    with patch.object(main_module, "OpenAILLM") as cls:
        main_module.build_llm("openai", config=config)
    assert cls.call_args.kwargs["emit_metadata_headers"] is True

    default_config = AsterwyndConfig()
    with patch.object(main_module, "OpenAILLM") as cls:
        main_module.build_llm("openai", config=default_config)
    assert "emit_metadata_headers" not in cls.call_args.kwargs


@pytest.mark.asyncio
async def test_loop_emits_prefix_group_matching_plan():
    class _StreamCaptureLLM(OpenAILLM):
        pass

    llm = _StreamCaptureLLM(
        api_key="k", base_url="http://fake", emit_metadata_headers=True
    )
    llm.stream = True
    loop_holder = {}

    class _StreamResponse:
        status_code = 200

        def raise_for_status(self):
            pass

        async def aiter_lines(self):
            yield 'data: {"choices":[{"delta":{"content":"x"},"finish_reason":null}]}'
            yield 'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}'
            yield "data: [DONE]"

    class _Ctx:
        async def __aenter__(self):
            return _StreamResponse()

        async def __aexit__(self, *args):
            pass

    messages = [
        Message(role="system", content=[TextBlock(text="stable prefix", cache=True)]),
        Message(role="user", content="hi"),
    ]
    expected = build_stable_prefix_plan(
        messages, None, llm.model, selector_stable_names=None
    ).prefix_group
    with patch("httpx.AsyncClient.stream") as mock_stream:
        mock_stream.return_value = _Ctx()
        from agent.loop import AgentLoop

        loop = AgentLoop(llm=llm, tool_registry=ToolRegistry())
        await loop._call_llm(messages)
    headers = mock_stream.call_args.kwargs["headers"]
    assert headers["x-asterwynd-prefix-group"] == expected
    assert headers["x-request-id"].startswith("req-")


def test_metadata_diagnostic_does_not_raise_for_non_ascii():
    diag = []
    metadata = RequestMetadata(request_id="req-1", session_id="会话")
    headers = metadata.to_headers(diag)
    assert "x-asterwynd-session-id" not in headers
    assert diag
