import asyncio
import inspect
from collections.abc import Callable
from typing import Any

import pytest
from fastapi import HTTPException, Request
from fastapi.testclient import TestClient
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pytest import MonkeyPatch

from api.config import Settings
from api.main import create_app
from api.routes.chat import chat_turn
from providers.llm import get_chat_model
from schemas.chat import ChatRequest
from workflows.router import run_chat_turn


class ApiFakeChatModel(BaseChatModel):
    """Minimal fake chat model for FastAPI /chat route testing."""

    responder: Callable[[list[BaseMessage]], AIMessage]

    @property
    def _llm_type(self) -> str:
        return "api-fake-chat-model"

    def bind_tools(self, tools: Any, **kwargs: Any) -> "ApiFakeChatModel":
        _ = (tools, kwargs)
        return self

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        _ = (stop, run_manager, kwargs)
        return ChatResult(generations=[ChatGeneration(message=self.responder(messages))])


def test_chat_returns_503_when_llm_unconfigured(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_API_KEY", "")
    client = TestClient(create_app())

    response = client.post("/chat", json={"message": "Hello"})
    assert response.status_code == 503
    assert "LLM_API_KEY" in response.json()["detail"]


def test_chat_returns_200_and_maintains_thread_continuity(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_API_KEY", "sk-test-key")
    app = create_app()

    def responder(messages: list[BaseMessage]) -> AIMessage:
        human_messages = [msg for msg in messages if isinstance(msg, HumanMessage)]
        if len(human_messages) == 1:
            turn_tools = [msg for msg in messages if isinstance(msg, ToolMessage)]
            if not turn_tools:
                return AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "get_current_utc_time",
                            "args": {},
                            "id": "call_1",
                            "type": "tool_call",
                        }
                    ],
                )
            return AIMessage(
                content=(
                    "Fetched live server UTC time.\n\n"
                    "```openui\n"
                    "root = Stack([hdr])\n"
                    'hdr = InlineHeader("Server Time", "UTC")\n'
                    "```\n\n"
                    "```next_prompts\n"
                    "- Ask about available tools\n"
                    "- Convert $65/hour to annual salary\n"
                    "```"
                )
            )

        assert len(human_messages) == 2
        return AIMessage(content=f"Remembered turn 1: {human_messages[0].content}")

    app.state.llm_factory = lambda _settings: ApiFakeChatModel(responder=responder)
    client = TestClient(app)

    turn1 = client.post("/chat", json={"message": "What time is it?"})
    assert turn1.status_code == 200
    body1 = turn1.json()
    assert body1["workflow"] == "general"
    assert body1["status"] == "completed"
    assert body1["message"] == "Fetched live server UTC time."
    assert body1["blocks"] == [
        {"type": "markdown", "content": "Fetched live server UTC time."},
        {
            "type": "openui",
            "content": 'root = Stack([hdr])\nhdr = InlineHeader("Server Time", "UTC")',
        },
    ]
    assert body1["tools_used"] == ["get_current_utc_time"]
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
    assert body2["message"] == "Remembered turn 1: What time is it?"
    assert body2["blocks"] == [
        {"type": "markdown", "content": "Remembered turn 1: What time is it?"}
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
    assert "[REDACTED]" in response.json()["detail"]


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


def test_default_budgets_stay_under_frontend_timeout(monkeypatch: MonkeyPatch) -> None:
    for var in ("LLM_TIMEOUT_SECONDS", "CHAT_TURN_TIMEOUT_SECONDS"):
        monkeypatch.delenv(var, raising=False)
    settings = Settings()
    assert settings.llm_timeout_seconds == 15.0
    assert settings.chat_turn_timeout_seconds == 55.0
    # Must stay under the frontend CHAT_TIMEOUT_MS (60s) so slow turns surface
    # the server's 504 instead of a client-side timeout.
    assert settings.chat_turn_timeout_seconds < 60.0

    signature = inspect.signature(run_chat_turn)
    assert signature.parameters["max_tool_steps"].default == 3
    assert signature.parameters["turn_timeout_seconds"].default == 55.0


def test_chat_times_out_slow_turn_with_504(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_API_KEY", "[REDACTED]")
    app = create_app()
    app.state.settings.chat_turn_timeout_seconds = 0.05
    slow = SlowGraph()
    app.state.general_graph = slow
    client = TestClient(app)

    response = client.post("/chat", json={"message": "Hello"})

    assert response.status_code == 504
    assert "timed out" in response.json()["detail"]
    assert slow.cancelled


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


def test_chat_maps_upstream_error_to_502_without_leaking_key(monkeypatch: MonkeyPatch) -> None:
    secret_key = "sk-secret-abc123"
    monkeypatch.setenv("LLM_API_KEY", secret_key)
    app = create_app()

    def failing_responder(messages: list[BaseMessage]) -> AIMessage:
        _ = messages
        raise RuntimeError(f"Connection rejected for key {secret_key}")

    app.state.llm_factory = lambda _settings: ApiFakeChatModel(responder=failing_responder)
    client = TestClient(app)

    response = client.post("/chat", json={"message": "Hello"})
    assert response.status_code == 502
    assert secret_key not in response.text
    assert "[REDACTED]" in response.json()["detail"]
