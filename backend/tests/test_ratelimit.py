"""Tests for per-IP chat rate limiting (sliding window + middleware)."""

from typing import Any

from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, BaseMessage
from pytest import MonkeyPatch

from api.main import create_app
from api.ratelimit import PUBLIC_RATE_LIMITED, SlidingWindowLimiter
from tests.conftest import FakeChatModel


def test_sliding_window_allows_budget_then_blocks_until_window_passes() -> None:
    now = [1000.0]
    limiter = SlidingWindowLimiter(2, now_fn=lambda: now[0])

    assert limiter.check("ip") is None
    assert limiter.check("ip") is None
    blocked = limiter.check("ip")
    assert blocked is not None and blocked > 0

    # Other clients keep their own budget.
    assert limiter.check("other") is None

    # After the window passes, budget frees up.
    now[0] += 61.0
    assert limiter.check("ip") is None


def test_sliding_window_bounds_tracked_clients() -> None:
    limiter = SlidingWindowLimiter(100, max_clients=2, now_fn=lambda: 0.0)

    assert limiter.check("a") is None
    assert limiter.check("b") is None
    # Third client evicts the oldest instead of growing forever.
    assert limiter.check("c") is None
    assert len(limiter._hits) == 2


def _post_reply(messages: list[BaseMessage], tools_bound: bool) -> AIMessage:
    _ = (messages, tools_bound)
    return AIMessage(content="Hello there")


def _limited_client(monkeypatch: MonkeyPatch, **env: str) -> TestClient:
    monkeypatch.setenv("LLM_API_KEY", "[REDACTED]")
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    app = create_app()
    app.state.llm_factory = lambda _settings: FakeChatModel(responder=_post_reply)
    return TestClient(app)


def test_chat_returns_429_after_per_minute_budget_exhausted(
    monkeypatch: MonkeyPatch,
) -> None:
    client = _limited_client(monkeypatch, CHAT_RATE_LIMIT_PER_MINUTE="2")

    assert client.post("/chat", json={"message": "one"}).status_code == 200
    assert client.post("/chat", json={"message": "two"}).status_code == 200

    limited = client.post("/chat", json={"message": "three"})
    assert limited.status_code == 429
    assert limited.json()["detail"] == PUBLIC_RATE_LIMITED
    assert int(limited.headers["Retry-After"]) >= 1


def test_rate_limit_covers_all_chat_routes(monkeypatch: MonkeyPatch) -> None:
    client = _limited_client(monkeypatch, CHAT_RATE_LIMIT_PER_MINUTE="1")

    assert client.post("/chat", json={"message": "one"}).status_code == 200
    # Thread resolve shares the same per-IP budget.
    resolve = client.post("/chat/threads/resolve", json={"thread_ids": []})
    assert resolve.status_code == 429


def test_health_and_root_are_not_rate_limited(monkeypatch: MonkeyPatch) -> None:
    client = _limited_client(monkeypatch, CHAT_RATE_LIMIT_PER_MINUTE="1")

    assert client.post("/chat", json={"message": "one"}).status_code == 200
    assert client.post("/chat", json={"message": "two"}).status_code == 429
    assert client.get("/health").status_code == 200
    assert client.get("/").status_code == 200


def test_forwarded_for_is_honored_only_when_trusted(monkeypatch: MonkeyPatch) -> None:
    untrusted = _limited_client(monkeypatch, CHAT_RATE_LIMIT_PER_MINUTE="1")
    assert untrusted.post("/chat", json={"message": "one"}).status_code == 200
    # Spoofed header is ignored: same TestClient IP is still over budget.
    spoofed = untrusted.post(
        "/chat", json={"message": "two"}, headers={"X-Forwarded-For": "9.9.9.9"}
    )
    assert spoofed.status_code == 429


def test_forwarded_for_splits_budgets_behind_trusted_proxy(
    monkeypatch: MonkeyPatch,
) -> None:
    client = _limited_client(
        monkeypatch, CHAT_RATE_LIMIT_PER_MINUTE="1", TRUST_PROXY_HEADERS="true"
    )

    first = client.post("/chat", json={"message": "one"}, headers={"X-Forwarded-For": "1.1.1.1"})
    assert first.status_code == 200
    second = client.post("/chat", json={"message": "two"}, headers={"X-Forwarded-For": "2.2.2.2"})
    assert second.status_code == 200
    repeat = client.post("/chat", json={"message": "three"}, headers={"X-Forwarded-For": "1.1.1.1"})
    assert repeat.status_code == 429


def test_rate_limit_response_carries_no_internal_detail(
    monkeypatch: MonkeyPatch,
) -> None:
    client = _limited_client(monkeypatch, CHAT_RATE_LIMIT_PER_MINUTE="1")
    assert client.post("/chat", json={"message": "one"}).status_code == 200

    limited = client.post("/chat", json={"message": "two"})
    body: dict[str, Any] = limited.json()
    assert set(body) == {"detail"}
    assert "testclient" not in body["detail"]
