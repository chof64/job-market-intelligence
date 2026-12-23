"""Endpoint tests for thread history fetch, resolve, and turn persistence."""

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, BaseMessage
from pytest import MonkeyPatch

from api.main import create_app
from api.routes.chat import PUBLIC_SERVICE_UNAVAILABLE, PUBLIC_THREAD_NOT_FOUND
from tests.conftest import FakeChatModel
from tests.test_db_chat import FakeCursor, FakePool


def _responder(messages: list[BaseMessage], tools_bound: bool) -> AIMessage:
    _ = (messages, tools_bound)
    return AIMessage(
        content="Hello there.\n\n```next_prompts\n- Follow up\n```",
    )


def _app_with_fake_llm(monkeypatch: MonkeyPatch) -> Any:
    monkeypatch.setenv("LLM_API_KEY", "test-key")
    app = create_app()
    app.state.llm_factory = lambda _settings: FakeChatModel(responder=_responder)
    return app


def test_get_thread_returns_404_without_database() -> None:
    client = TestClient(create_app())

    response = client.get(f"/chat/{uuid4()}")

    assert response.status_code == 404
    assert response.json()["detail"] == PUBLIC_THREAD_NOT_FOUND


def test_get_thread_rejects_non_uuid_path() -> None:
    client = TestClient(create_app())

    response = client.get("/chat/not-a-uuid")

    assert response.status_code == 422


def test_resolve_returns_503_without_database() -> None:
    client = TestClient(create_app())

    response = client.post("/chat/threads/resolve", json={"thread_ids": [str(uuid4())]})

    assert response.status_code == 503
    assert response.json()["detail"] == PUBLIC_SERVICE_UNAVAILABLE


def test_chat_turn_persists_history_when_database_present(monkeypatch: MonkeyPatch) -> None:
    app = _app_with_fake_llm(monkeypatch)
    # Reads in order: rate-budget count, expiry probe, max seq.
    pool = FakePool(FakeCursor(fetchone_results=[(0,), None, (0,)]))
    app.state.db = SimpleNamespace(pool=pool)
    client = TestClient(app)

    response = client.post("/chat", json={"message": "Hello"})

    assert response.status_code == 200
    thread_id = response.json()["thread_id"]
    statements = [sql for sql, _ in pool.cursor.executed]
    assert any("INSERT INTO chat_threads" in sql for sql in statements)
    assert sum("INSERT INTO chat_messages" in sql for sql in statements) == 2
    assistant_params = pool.cursor.executed[-1][1]
    assert assistant_params[0] == thread_id
    assert assistant_params[1:3] == ("assistant", 2)
    assert "Follow up" in assistant_params[5]


def test_chat_stream_persists_turn_on_complete_frame(monkeypatch: MonkeyPatch) -> None:
    app = _app_with_fake_llm(monkeypatch)
    # Reads in order: rate-budget count, expiry probe, max seq.
    pool = FakePool(FakeCursor(fetchone_results=[(0,), None, (0,)]))
    app.state.db = SimpleNamespace(pool=pool)
    client = TestClient(app)

    response = client.post("/chat/stream", json={"message": "Hello"})

    assert response.status_code == 200
    frames = [chunk for chunk in response.text.split("\n\n") if chunk.strip()]
    assert frames[0].startswith("event: started")
    assert frames[-1].startswith("event: complete")
    complete = json.loads(frames[-1].split("data:", 1)[1])
    statements = [sql for sql, _ in pool.cursor.executed]
    assert any("INSERT INTO chat_threads" in sql for sql in statements)
    assert sum("INSERT INTO chat_messages" in sql for sql in statements) == 2
    assert pool.cursor.executed[-1][1][0] == complete["thread_id"]


def test_get_thread_returns_history_when_database_present(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_API_KEY", "test-key")
    thread_id = str(uuid4())
    now = datetime.now(UTC)
    pool = FakePool(
        FakeCursor(
            # Reads in order: rate-budget count, expiry probe, thread row.
            fetchone_results=[(0,), (now,), (thread_id, "Hello", now, now, 2)],
            fetchall_results=[
                [
                    (1, "user", "Hello", [], [], [], now),
                    (
                        2,
                        "assistant",
                        "Hello there.",
                        [{"type": "markdown", "content": "Hello there."}],
                        ["Follow up"],
                        [],
                        now,
                    ),
                ]
            ],
        )
    )
    app = create_app()
    app.state.db = SimpleNamespace(pool=pool)
    client = TestClient(app)

    response = client.get(f"/chat/{thread_id}")

    assert response.status_code == 200
    body = response.json()
    assert body["thread_id"] == thread_id
    assert body["title"] == "Hello"
    assert [message["seq"] for message in body["messages"]] == [1, 2]
    assert body["messages"][1]["next_prompts"] == ["Follow up"]


def test_resolve_returns_summaries_for_known_threads(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_API_KEY", "test-key")
    thread_id = str(uuid4())
    now = datetime.now(UTC)
    pool = FakePool(FakeCursor(fetchall_results=[[(thread_id, "Hello", now, 2)]]))
    app = create_app()
    app.state.db = SimpleNamespace(pool=pool)
    client = TestClient(app)

    response = client.post(
        "/chat/threads/resolve",
        json={"thread_ids": [thread_id, "not-a-uuid", thread_id]},
    )

    assert response.status_code == 200
    body = response.json()
    assert len(body["threads"]) == 1
    summary = body["threads"][0]
    assert summary["thread_id"] == thread_id
    assert summary["title"] == "Hello"
    assert summary["message_count"] == 2
    assert summary["last_active_at"] is not None
    # Invalid and duplicate ids never reach SQL. The resolve query runs
    # after the rate-budget check, so it is the last statement executed.
    _, params = pool.cursor.executed[-1]
    assert params == ([thread_id],)
