from collections.abc import Callable
from typing import Any

from fastapi.testclient import TestClient
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.runnables import RunnableLambda
from pytest import MonkeyPatch

from api.config import Settings
from api.main import create_app
from providers.llm import get_chat_model
from schemas.chat import GeneralTurnMetadata


class ApiFakeChatModel(BaseChatModel):
    """Minimal fake chat model for FastAPI /chat route testing."""

    responder: Callable[[list[BaseMessage]], AIMessage]

    @property
    def _llm_type(self) -> str:
        return "api-fake-chat-model"

    def bind_tools(self, tools: Any, **kwargs: Any) -> "ApiFakeChatModel":
        _ = (tools, kwargs)
        return self

    def with_structured_output(self, schema: Any, **kwargs: Any) -> Any:
        _ = (schema, kwargs)
        return RunnableLambda(
            lambda _messages: GeneralTurnMetadata(
                ui_blocks=[],
                next_prompts=["Ask about available tools", "Check current UTC time"],
            )
        )

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        _ = (stop, run_manager, kwargs)
        return ChatResult(generations=[ChatGeneration(message=self.responder(messages))])


def test_chat_status_unconfigured(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_API_KEY", "")
    client = TestClient(create_app())

    response = client.get("/chat/status")
    assert response.status_code == 200
    payload = response.json()
    assert payload["llm_configured"] is False
    assert payload["workflow"] == "general"
    assert "get_current_utc_time" in payload["tools"]


def test_chat_status_configured_hides_credentials(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_API_KEY", "sk-super-secret-value")
    monkeypatch.setenv("LLM_BASE_URL", "https://user:pass@api.example.com/v1")
    monkeypatch.setenv("LLM_MODEL", "test-model")
    client = TestClient(create_app())

    response = client.get("/chat/status")
    assert response.status_code == 200
    payload = response.json()
    assert payload["llm_configured"] is True
    assert payload["model"] == "test-model"
    assert payload["base_url_host"] == "api.example.com"
    assert "sk-super-secret-value" not in response.text
    assert "user:pass" not in response.text


def test_chat_status_sanitizes_schemeless_and_invalid_base_urls(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_API_KEY", "sk-super-secret-value")
    monkeypatch.setenv("LLM_BASE_URL", "user:secret@api.example.com/v1?api_key=leak")
    schemeless_client = TestClient(create_app())
    schemeless_res = schemeless_client.get("/chat/status")
    assert schemeless_res.status_code == 200
    assert schemeless_res.json()["base_url_host"] == "api.example.com"
    assert "secret" not in schemeless_res.text
    assert "leak" not in schemeless_res.text

    monkeypatch.setenv("LLM_BASE_URL", ":///secret-path?key=123")
    invalid_client = TestClient(create_app())
    invalid_res = invalid_client.get("/chat/status")
    assert invalid_res.status_code == 200
    assert invalid_res.json()["base_url_host"] == "invalid-url"
    assert "secret-path" not in invalid_res.text
    assert "123" not in invalid_res.text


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
            return AIMessage(content="Fetched live server UTC time.")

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
    assert body1["tools_used"] == ["get_current_utc_time"]
    assert len(body1["next_prompts"]) >= 2
    assert body1["thread_id"]

    turn2 = client.post(
        "/chat",
        json={"message": "Follow up", "thread_id": body1["thread_id"]},
    )
    assert turn2.status_code == 200
    body2 = turn2.json()
    assert body2["thread_id"] == body1["thread_id"]
    assert body2["message"] == "Remembered turn 1: What time is it?"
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
