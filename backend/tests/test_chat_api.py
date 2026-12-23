import asyncio
import inspect
from typing import Any

import pytest
from fastapi import HTTPException, Request
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from pytest import MonkeyPatch

from api.config import Settings
from api.main import create_app
from api.routes.chat import (
    PUBLIC_SERVICE_UNAVAILABLE,
    PUBLIC_TIMEOUT,
    PUBLIC_UPSTREAM_ERROR,
    chat_turn,
)
from db.chat import RESERVE_THREAD_SQL
from db.lifespan import Database
from providers.llm import get_chat_model
from schemas.chat import ChatRequest
from tests.conftest import ChunkedFakeChatModel, FakeChatModel
from tests.test_db_chat import FakePool
from workflows.router import run_chat_stream, run_chat_turn


def test_chat_returns_503_when_llm_unconfigured(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_API_KEY", "")
    client = TestClient(create_app())

    response = client.post("/chat", json={"message": "Hello"})
    assert response.status_code == 503
    detail = response.json()["detail"]
    assert detail == PUBLIC_SERVICE_UNAVAILABLE
    # Config internals stay in server logs, never in the response.
    assert "LLM_API_KEY" not in detail
    assert ".env" not in detail


def test_chat_returns_200_and_maintains_thread_continuity(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_API_KEY", "sk-test-key")
    app = create_app()

    def responder(messages: list[BaseMessage], tools_bound: bool) -> AIMessage:
        _ = tools_bound
        human_messages = [msg for msg in messages if isinstance(msg, HumanMessage)]
        if len(human_messages) == 1:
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
                    "Converted $65/hour to $135,200/year.\n\n"
                    "```openui\n"
                    "root = Stack([hdr])\n"
                    'hdr = InlineHeader("Salary Conversion", "USD")\n'
                    "```\n\n"
                    "```next_prompts\n"
                    "- Ask about available tools\n"
                    "- Convert $65/hour to annual salary\n"
                    "```"
                )
            )

        assert len(human_messages) == 2
        return AIMessage(content=f"Remembered turn 1: {human_messages[0].content}")

    app.state.llm_factory = lambda _settings: FakeChatModel(responder=responder)
    client = TestClient(app)

    turn1 = client.post("/chat", json={"message": "Convert $65/hour"})
    assert turn1.status_code == 200
    body1 = turn1.json()
    assert body1["workflow"] == "general"
    assert body1["status"] == "completed"
    assert body1["message"] == "Converted $65/hour to $135,200/year."
    assert body1["blocks"] == [
        {"type": "markdown", "content": "Converted $65/hour to $135,200/year."},
        {
            "type": "openui",
            "content": 'root = Stack([hdr])\nhdr = InlineHeader("Salary Conversion", "USD")',
        },
    ]
    assert body1["tools_used"] == ["convert_salary_period"]
    assert body1["next_prompts"][:2] == [
        "Ask about available tools",
        "Convert $65/hour to annual salary",
    ]
    assert body1["thread_id"]

    turn2 = client.post(
        "/chat",
        json={"message": "Follow up", "thread_id": body1["thread_id"]},
    )
    assert turn2.status_code == 200
    body2 = turn2.json()
    assert body2["thread_id"] == body1["thread_id"]
    assert body2["message"] == "Remembered turn 1: Convert $65/hour"
    assert body2["blocks"] == [
        {"type": "markdown", "content": "Remembered turn 1: Convert $65/hour"}
    ]
    assert body2["tools_used"] == []


def test_chat_rejects_blank_message(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_API_KEY", "sk-test-key")
    client = TestClient(create_app())

    response = client.post("/chat", json={"message": "   \n  "})
    assert response.status_code == 422


def test_chat_rejects_oversized_message(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_API_KEY", "sk-test-key")
    client = TestClient(create_app())

    response = client.post("/chat", json={"message": "a" * 8001})
    assert response.status_code == 422


def test_chat_maps_factory_error_to_502_without_leaking_key(monkeypatch: MonkeyPatch) -> None:
    secret_key = "sk-factory-secret"
    monkeypatch.setenv("LLM_API_KEY", secret_key)
    app = create_app()

    def failing_factory(_settings: Settings) -> Any:
        raise ValueError(f"Invalid endpoint config using {secret_key}")

    app.state.llm_factory = failing_factory
    client = TestClient(app)

    response = client.post("/chat", json={"message": "Hello"})
    assert response.status_code == 502
    assert secret_key not in response.text
    assert response.json()["detail"] == PUBLIC_UPSTREAM_ERROR
    assert "Invalid endpoint config" not in response.text


def test_get_chat_model_constructs_openai_client() -> None:
    secret_key = "sk-test-secret"
    model = get_chat_model(
        Settings(
            llm_api_key=secret_key,
            llm_base_url="https://api.example.com/v1",
            llm_model="gpt-test",
        )
    )
    assert model.model_name == "gpt-test"
    assert model.openai_api_base == "https://api.example.com/v1"
    assert secret_key not in repr(model)


class SlowGraph:
    """Graph stub that sleeps until cancelled, recording the cancellation."""

    def __init__(self) -> None:
        self.cancelled = False

    async def ainvoke(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        _ = (args, kwargs)
        try:
            await asyncio.sleep(5)
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        raise AssertionError("SlowGraph should have been cancelled")


def test_default_budgets_match_streaming_design(monkeypatch: MonkeyPatch) -> None:
    for var in (
        "LLM_TTFT_TIMEOUT_SECONDS",
        "LLM_STREAM_IDLE_TIMEOUT_SECONDS",
        "CHAT_STREAM_TIMEOUT_SECONDS",
        "CHAT_STREAM_HEARTBEAT_SECONDS",
    ):
        monkeypatch.delenv(var, raising=False)
    settings = Settings()
    assert settings.llm_ttft_timeout_seconds == 30.0
    assert settings.llm_stream_idle_timeout_seconds == 15.0
    assert settings.chat_stream_timeout_seconds == 300.0
    assert settings.chat_stream_heartbeat_seconds == 10.0
    # Heartbeats must arrive several times per frontend idle window (30s) so
    # slow-but-alive turns never look stalled, while the stream safety cap
    # only bounds truly stuck work.
    assert settings.chat_stream_heartbeat_seconds * 3 <= 30.0
    assert 30.0 < settings.chat_stream_timeout_seconds
    # Provider budgets fail fast on their own; the unary turn carries no
    # separate total timeout.
    turn_signature = inspect.signature(run_chat_turn)
    assert turn_signature.parameters["max_tool_steps"].default == 3
    assert "turn_timeout_seconds" not in turn_signature.parameters

    stream_signature = inspect.signature(run_chat_stream)
    assert stream_signature.parameters["max_tool_steps"].default == 3
    assert stream_signature.parameters["stream_timeout_seconds"].default == 300.0
    assert stream_signature.parameters["heartbeat_seconds"].default == 10.0


def test_chat_maps_slow_first_token_to_504(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_API_KEY", "[REDACTED]")
    app = create_app()
    app.state.settings.llm_ttft_timeout_seconds = 0.05

    def responder(messages: list[BaseMessage], tools_bound: bool) -> AIMessage:
        _ = (messages, tools_bound)
        return AIMessage(content="Too slow to matter.")

    app.state.llm_factory = lambda _settings: ChunkedFakeChatModel(
        responder=responder, stream_delay_seconds=0.2
    )
    client = TestClient(app)

    response = client.post("/chat", json={"message": "Hello"})

    assert response.status_code == 504
    assert response.json()["detail"] == PUBLIC_TIMEOUT


def test_chat_cancels_turn_when_client_disconnects(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_API_KEY", "[REDACTED]")
    app = create_app()
    slow = SlowGraph()
    app.state.general_graph = slow

    async def disconnected_receive() -> dict[str, Any]:
        return {"type": "http.disconnect"}

    scope: dict[str, Any] = {
        "type": "http",
        "http_version": "1.1",
        "method": "POST",
        "path": "/chat",
        "headers": [],
        "app": app,
    }
    request = Request(scope, disconnected_receive)

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(chat_turn(ChatRequest(message="Hello"), request))

    assert exc_info.value.status_code == 499
    assert slow.cancelled


def test_chat_reserves_thread_even_when_turn_fails(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_API_KEY", "[REDACTED]")
    app = create_app()
    pool = FakePool()
    app.state.db = Database(pool=pool, checkpointer=app.state.checkpointer)  # type: ignore[arg-type]

    def failing_responder(messages: list[BaseMessage], tools_bound: bool) -> AIMessage:
        _ = (messages, tools_bound)
        raise RuntimeError("provider exploded")

    app.state.llm_factory = lambda _settings: FakeChatModel(responder=failing_responder)
    client = TestClient(app)

    response = client.post("/chat", json={"message": "Hello"})
    assert response.status_code == 502

    # The failed turn wrote checkpoints, so its thread row must exist for the
    # retention sweep even though no turn was ever persisted. The reserve runs
    # after the rate-budget check, so it is the last statement executed.
    sql, params = pool.cursor.executed[-1]
    assert sql == RESERVE_THREAD_SQL
    assert params is not None and params[1] == "Hello"


def test_chat_reserve_uses_response_thread_id(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_API_KEY", "[REDACTED]")
    app = create_app()
    pool = FakePool()
    app.state.db = Database(pool=pool, checkpointer=app.state.checkpointer)  # type: ignore[arg-type]

    def responder(messages: list[BaseMessage], tools_bound: bool) -> AIMessage:
        _ = (messages, tools_bound)
        return AIMessage(content="Hello there")

    app.state.llm_factory = lambda _settings: FakeChatModel(responder=responder)
    client = TestClient(app)

    response = client.post("/chat", json={"message": "Hello"})
    assert response.status_code == 200
    body = response.json()

    reserve = [(sql, params) for sql, params in pool.cursor.executed if sql == RESERVE_THREAD_SQL]
    assert len(reserve) == 1
    assert reserve[0][1] is not None and reserve[0][1][0] == body["thread_id"]


def test_chat_maps_upstream_error_to_502_without_leaking_key(monkeypatch: MonkeyPatch) -> None:
    secret_key = "sk-secret-abc123"
    monkeypatch.setenv("LLM_API_KEY", secret_key)
    app = create_app()

    def failing_responder(messages: list[BaseMessage], tools_bound: bool) -> AIMessage:
        _ = (messages, tools_bound)
        raise RuntimeError(f"Connection rejected for key {secret_key}")

    app.state.llm_factory = lambda _settings: FakeChatModel(responder=failing_responder)
    client = TestClient(app)

    response = client.post("/chat", json={"message": "Hello"})
    assert response.status_code == 502
    assert secret_key not in response.text
    assert response.json()["detail"] == PUBLIC_UPSTREAM_ERROR
    assert "Connection rejected" not in response.text
