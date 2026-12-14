import asyncio
import json
import time
from types import SimpleNamespace
from typing import Any

from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from pytest import MonkeyPatch

from api.main import create_app
from api.routes.chat import (
    PUBLIC_SERVICE_UNAVAILABLE,
    PUBLIC_TIMEOUT,
    PUBLIC_UPSTREAM_ERROR,
)
from tests.conftest import ChunkedFakeChatModel, FakeChatModel
from workflows.general import build_general_graph
from workflows.router import run_chat_stream


def parse_sse_frames(body: str) -> list[tuple[str, Any]]:
    """Split an SSE body into (event, data) tuples."""
    frames: list[tuple[str, Any]] = []
    for raw in body.split("\n\n"):
        if not raw.strip():
            continue
        name = "message"
        data: Any = None
        for line in raw.splitlines():
            if line.startswith("event:"):
                name = line[len("event:") :].strip()
            elif line.startswith("data:"):
                data = json.loads(line[len("data:") :].strip())
        frames.append((name, data))
    return frames


def test_chat_stream_emits_started_and_complete(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_API_KEY", "test-key")
    app = create_app()

    def responder(messages: list[BaseMessage], tools_bound: bool) -> AIMessage:
        _ = tools_bound
        turn_tools = [msg for msg in messages if isinstance(msg, ToolMessage)]
        if not turn_tools:
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "convert_salary_period",
                        "args": {"amount": 65, "from_period": "hourly", "to_period": "annual"},
                        "id": "call_1",
                        "type": "tool_call",
                    }
                ],
            )
        return AIMessage(
            content=(
                "Converted $65/hour to $135,200/year.\n\n```next_prompts\n- Ask about available tools\n```"
            )
        )

    app.state.llm_factory = lambda _settings: FakeChatModel(responder=responder)
    client = TestClient(app)

    response = client.post("/chat/stream", json={"message": "Convert $65/hour"})

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    frames = parse_sse_frames(response.text)
    assert frames[0][0] == "started"
    assert frames[0][1]["thread_id"]
    assert frames[0][1]["workflow"] == "general"

    assert frames[-1][0] == "complete"
    body = frames[-1][1]
    assert body["thread_id"] == frames[0][1]["thread_id"]
    assert body["workflow"] == "general"
    assert body["status"] == "completed"
    assert body["message"] == "Converted $65/hour to $135,200/year."
    assert body["tools_used"] == ["convert_salary_period"]
    assert body["next_prompts"][0] == "Ask about available tools"


def test_chat_stream_heartbeats_during_slow_turn(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_API_KEY", "test-key")
    app = create_app()

    class SlowTurnGraph:
        """Graph stub whose turn result arrives after a delay."""

        async def astream(self, *args: Any, **kwargs: Any) -> Any:
            _ = (args, kwargs)
            await asyncio.sleep(0.2)
            yield (
                "updates",
                {
                    "finalize": {
                        "assistant_reply": "Slow reply",
                        "blocks": [],
                        "next_prompts": ["Follow up"],
                        "tools_used": [],
                    }
                },
            )

    app.state.general_graph = SlowTurnGraph()
    app.state.settings.chat_stream_heartbeat_seconds = 0.05
    client = TestClient(app)

    response = client.post("/chat/stream", json={"message": "Hello"})

    assert response.status_code == 200
    frames = parse_sse_frames(response.text)
    names = [name for name, _data in frames]
    assert names[0] == "started"
    assert "ping" in names
    assert names.index("ping") < names.index("complete")
    assert frames[-1][1]["message"] == "Slow reply"


def test_chat_stream_safety_cap_emits_error_event(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_API_KEY", "test-key")
    app = create_app()

    class HangingGraph:
        """Graph stub that never finishes, recording its cancellation."""

        def __init__(self) -> None:
            self.cancelled = False

        async def astream(self, *args: Any, **kwargs: Any) -> Any:
            _ = (args, kwargs)
            try:
                await asyncio.sleep(5)
            except asyncio.CancelledError:
                self.cancelled = True
                raise
            yield ("updates", {})
            raise AssertionError("HangingGraph should have been cancelled")

    hanging = HangingGraph()
    app.state.general_graph = hanging
    app.state.settings.chat_stream_timeout_seconds = 0.05
    app.state.settings.chat_stream_heartbeat_seconds = 60.0
    client = TestClient(app)

    response = client.post("/chat/stream", json={"message": "Hello"})

    assert response.status_code == 200
    frames = parse_sse_frames(response.text)
    assert frames[0][0] == "started"
    assert frames[-1][0] == "error"
    assert frames[-1][1]["status"] == 504
    assert frames[-1][1]["code"] == "stream_timeout"
    assert frames[-1][1]["detail"] == PUBLIC_TIMEOUT
    assert hanging.cancelled


def test_chat_stream_maps_upstream_error_to_502_event_without_leaking_key(
    monkeypatch: MonkeyPatch,
) -> None:
    secret_key = "test-key-stream-9f2c"
    monkeypatch.setenv("LLM_API_KEY", secret_key)
    app = create_app()

    def failing_responder(messages: list[BaseMessage], tools_bound: bool) -> AIMessage:
        _ = (messages, tools_bound)
        raise RuntimeError(f"Connection rejected for key {secret_key}")

    app.state.llm_factory = lambda _settings: FakeChatModel(responder=failing_responder)
    client = TestClient(app)

    response = client.post("/chat/stream", json={"message": "Hello"})

    assert response.status_code == 200
    assert secret_key not in response.text
    frames = parse_sse_frames(response.text)
    assert frames[-1][0] == "error"
    assert frames[-1][1]["status"] == 502
    assert frames[-1][1]["code"] == "upstream_error"
    assert frames[-1][1]["detail"] == PUBLIC_UPSTREAM_ERROR
    assert "Connection rejected" not in response.text


def test_chat_stream_returns_503_before_streaming_when_llm_unconfigured(
    monkeypatch: MonkeyPatch,
) -> None:
    monkeypatch.setenv("LLM_API_KEY", "")
    client = TestClient(create_app())

    response = client.post("/chat/stream", json={"message": "Hello"})

    assert response.status_code == 503
    assert response.json()["detail"] == PUBLIC_SERVICE_UNAVAILABLE


def test_chat_stream_rejects_blank_message(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_API_KEY", "test-key")
    client = TestClient(create_app())

    response = client.post("/chat/stream", json={"message": "   \n  "})

    assert response.status_code == 422


def test_chat_stream_emits_token_deltas_for_chunked_model(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_API_KEY", "test-key")
    app = create_app()

    def responder(messages: list[BaseMessage], tools_bound: bool) -> AIMessage:
        _ = (messages, tools_bound)
        return AIMessage(content="Hello streaming world")

    app.state.llm_factory = lambda _settings: ChunkedFakeChatModel(responder=responder)
    client = TestClient(app)

    response = client.post("/chat/stream", json={"message": "Hi"})

    assert response.status_code == 200
    frames = parse_sse_frames(response.text)
    assert frames[0][0] == "started"
    assert frames[-1][0] == "complete"

    tokens = [data for name, data in frames if name == "token"]
    assert len(tokens) > 1
    assert "".join(token["text"] for token in tokens) == "Hello streaming world"
    assert {token["msg"] for token in tokens} == {0}
    assert frames[-1][1]["message"] == "Hello streaming world"


def test_chat_stream_emits_status_and_new_message_index_across_tool_calls(
    monkeypatch: MonkeyPatch,
) -> None:
    monkeypatch.setenv("LLM_API_KEY", "test-key")
    app = create_app()

    def responder(messages: list[BaseMessage], tools_bound: bool) -> AIMessage:
        _ = tools_bound
        if not any(isinstance(msg, ToolMessage) for msg in messages):
            return AIMessage(
                content="Let me convert that.",
                tool_calls=[
                    {
                        "name": "convert_salary_period",
                        "args": {"amount": 65, "from_period": "hourly", "to_period": "annual"},
                        "id": "call_salary",
                        "type": "tool_call",
                    }
                ],
            )
        return AIMessage(content="Converted to $135,200/year.")

    app.state.llm_factory = lambda _settings: ChunkedFakeChatModel(responder=responder)
    client = TestClient(app)

    response = client.post("/chat/stream", json={"message": "Convert $65/hour"})

    assert response.status_code == 200
    frames = parse_sse_frames(response.text)
    names = [name for name, _data in frames]
    assert names[0] == "started"
    assert names[-1] == "complete"
    assert "status" in names
    assert "token" in names

    status = next(data for name, data in frames if name == "status")
    assert status["tools"] == ["convert_salary_period"]

    tokens = [data for name, data in frames if name == "token"]
    assert "".join(token["text"] for token in tokens if token["msg"] == 0) == "Let me convert that."
    assert (
        "".join(token["text"] for token in tokens if token["msg"] == 1)
        == "Converted to $135,200/year."
    )
    assert frames[-1][1]["message"] == "Converted to $135,200/year."
    assert frames[-1][1]["tools_used"] == ["convert_salary_period"]


def test_chat_stream_flushes_whole_message_for_non_streaming_model(
    monkeypatch: MonkeyPatch,
) -> None:
    monkeypatch.setenv("LLM_API_KEY", "test-key")
    app = create_app()

    def responder(messages: list[BaseMessage], tools_bound: bool) -> AIMessage:
        _ = (messages, tools_bound)
        return AIMessage(content="Whole reply at once.")

    app.state.llm_factory = lambda _settings: FakeChatModel(responder=responder)
    client = TestClient(app)

    response = client.post("/chat/stream", json={"message": "Hi"})

    assert response.status_code == 200
    frames = parse_sse_frames(response.text)
    tokens = [data for name, data in frames if name == "token"]
    assert tokens == [{"text": "Whole reply at once.", "msg": 0}]
    assert frames[-1][1]["message"] == "Whole reply at once."


def test_chat_stream_skips_tool_call_preamble_for_non_streaming_model(
    monkeypatch: MonkeyPatch,
) -> None:
    monkeypatch.setenv("LLM_API_KEY", "test-key")
    app = create_app()

    def responder(messages: list[BaseMessage], tools_bound: bool) -> AIMessage:
        _ = tools_bound
        if not any(isinstance(msg, ToolMessage) for msg in messages):
            return AIMessage(
                content="Let me convert that.",
                tool_calls=[
                    {
                        "name": "convert_salary_period",
                        "args": {"amount": 65, "from_period": "hourly", "to_period": "annual"},
                        "id": "call_salary",
                        "type": "tool_call",
                    }
                ],
            )
        return AIMessage(content="Converted $65/hour to $135,200/year.")

    app.state.llm_factory = lambda _settings: FakeChatModel(responder=responder)
    client = TestClient(app)

    response = client.post("/chat/stream", json={"message": "Convert $65/hour"})

    assert response.status_code == 200
    frames = parse_sse_frames(response.text)
    tokens = [data for name, data in frames if name == "token"]
    assert tokens == [{"text": "Converted $65/hour to $135,200/year.", "msg": 1}]
    assert frames[-1][1]["message"] == "Converted $65/hour to $135,200/year."


def test_chat_stream_maps_slow_first_token_to_error_event(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_API_KEY", "test-key")
    app = create_app()
    app.state.settings.llm_ttft_timeout_seconds = 0.05

    def responder(messages: list[BaseMessage], tools_bound: bool) -> AIMessage:
        _ = (messages, tools_bound)
        return AIMessage(content="Too slow to matter.")

    app.state.llm_factory = lambda _settings: ChunkedFakeChatModel(
        responder=responder, stream_delay_seconds=0.2
    )
    client = TestClient(app)

    response = client.post("/chat/stream", json={"message": "Hello"})

    assert response.status_code == 200
    frames = parse_sse_frames(response.text)
    assert frames[0][0] == "started"
    assert frames[-1][0] == "error"
    assert frames[-1][1]["status"] == 504
    assert frames[-1][1]["code"] == "provider_timeout"
    assert frames[-1][1]["detail"] == PUBLIC_TIMEOUT


def test_chat_stream_emits_tokens_before_provider_finishes() -> None:
    """Tokens reach the client while the provider is still streaming (no full buffering)."""

    def responder(messages: list[BaseMessage], tools_bound: bool) -> AIMessage:
        _ = (messages, tools_bound)
        return AIMessage(content="one two three four five six")

    llm = ChunkedFakeChatModel(responder=responder, stream_delay_seconds=0.1)
    graph = build_general_graph(llm)

    async def collect() -> list[tuple[str, float]]:
        events: list[tuple[str, float]] = []
        async for name, _data in run_chat_stream(graph, message="Hi"):
            events.append((name, time.monotonic()))
        return events

    events = asyncio.run(collect())
    first_token_at = next(stamp for name, stamp in events if name == "token")
    complete_at = next(stamp for name, stamp in events if name == "complete")
    assert complete_at - first_token_at >= 0.3


def test_chat_stream_builds_complete_from_checkpoint_when_finalize_missing() -> None:
    class NoFinalizeGraph:
        """Graph stub whose stream ends cleanly without a finalize update."""

        async def astream(self, *args: Any, **kwargs: Any) -> Any:
            _ = (args, kwargs)
            yield ("updates", {"agent": {"messages": []}})
            return

        def get_state(self, *args: Any, **kwargs: Any) -> Any:
            _ = (args, kwargs)
            return SimpleNamespace(
                values={
                    "assistant_reply": "Recovered from checkpoint.",
                    "blocks": [{"type": "markdown", "content": "Recovered from checkpoint."}],
                    "next_prompts": ["Follow up"],
                    "tools_used": ["convert_salary_period"],
                }
            )

    async def collect() -> list[tuple[str, Any]]:
        return [event async for event in run_chat_stream(NoFinalizeGraph(), message="Hi")]

    events = asyncio.run(collect())
    assert events[0][0] == "started"
    assert events[-1][0] == "complete"
    body = events[-1][1]
    assert body["message"] == "Recovered from checkpoint."
    assert body["tools_used"] == ["convert_salary_period"]
    assert body["next_prompts"] == ["Follow up"]


def test_chat_stream_completes_empty_when_checkpoint_unavailable() -> None:
    class NoStateGraph:
        """Graph stub with neither a finalize update nor readable state."""

        async def astream(self, *args: Any, **kwargs: Any) -> Any:
            _ = (args, kwargs)
            yield ("updates", {"agent": {"messages": []}})
            return

        def get_state(self, *args: Any, **kwargs: Any) -> Any:
            _ = (args, kwargs)
            raise RuntimeError("checkpointer unreachable")

    async def collect() -> list[tuple[str, Any]]:
        return [event async for event in run_chat_stream(NoStateGraph(), message="Hi")]

    events = asyncio.run(collect())
    assert events[-1][0] == "complete"
    body = events[-1][1]
    assert body["status"] == "completed"
    assert body["message"] == ""
    assert body["blocks"] == []


def test_chat_stream_maintains_thread_continuity(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_API_KEY", "test-key")
    app = create_app()

    def responder(messages: list[BaseMessage], tools_bound: bool) -> AIMessage:
        _ = tools_bound
        human_messages = [msg for msg in messages if isinstance(msg, HumanMessage)]
        return AIMessage(content=f"Turn {len(human_messages)}")

    app.state.llm_factory = lambda _settings: FakeChatModel(responder=responder)
    client = TestClient(app)

    turn1 = client.post("/chat/stream", json={"message": "First"})
    body1 = parse_sse_frames(turn1.text)[-1][1]
    assert body1["message"] == "Turn 1"

    turn2 = client.post("/chat/stream", json={"message": "Second", "thread_id": body1["thread_id"]})
    body2 = parse_sse_frames(turn2.text)[-1][1]
    assert body2["thread_id"] == body1["thread_id"]
    assert body2["message"] == "Turn 2"
