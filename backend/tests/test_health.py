from pathlib import Path

from fastapi.testclient import TestClient
from pytest import MonkeyPatch

from api.main import app, create_app

client = TestClient(app)


def test_root_returns_hello_world() -> None:
    response = client.get("/")
    assert response.status_code == 200
    assert response.json() == {
        "message": "Job Market Intelligence API",
        "status": "ok",
    }


def test_health_returns_ok() -> None:
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {
        "status": "ok",
        "service": "job-market-intelligence-api",
        "message": "OK",
    }


def test_cors_is_disabled_by_default(monkeypatch: MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CORS_ORIGINS", raising=False)
    app_without_cors = create_app()

    assert app_without_cors.state.settings.cors_origins == ""
    assert app_without_cors.state.settings.cors_origin_list == []

    cors_client = TestClient(app_without_cors)

    response = cors_client.get("/health", headers={"Origin": "http://localhost:5173"})
    assert response.status_code == 200
    assert "access-control-allow-origin" not in response.headers

    preflight = cors_client.options(
        "/chat",
        headers={
            "Origin": "http://localhost:5173",
            "Access-Control-Request-Method": "POST",
        },
    )
    assert "access-control-allow-origin" not in preflight.headers
    assert "access-control-allow-methods" not in preflight.headers


def test_cors_origins_parses_comma_separated_list(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv("CORS_ORIGINS", "http://a.test, http://b.test")
    cors_client = TestClient(create_app())

    response_a = cors_client.get("/health", headers={"Origin": "http://a.test"})
    assert response_a.status_code == 200
    assert response_a.headers.get("access-control-allow-origin") == "http://a.test"

    response_b = cors_client.get("/health", headers={"Origin": "http://b.test"})
    assert response_b.status_code == 200
    assert response_b.headers.get("access-control-allow-origin") == "http://b.test"
    assert "access-control-allow-credentials" not in response_b.headers

    disallowed_response = cors_client.get("/health", headers={"Origin": "http://localhost:5173"})
    assert disallowed_response.status_code == 200
    assert "access-control-allow-origin" not in disallowed_response.headers

    allowed_preflight = cors_client.options(
        "/chat",
        headers={
            "Origin": "http://b.test",
            "Access-Control-Request-Method": "POST",
        },
    )
    assert allowed_preflight.status_code == 200
    assert allowed_preflight.headers.get("access-control-allow-origin") == "http://b.test"

    disallowed_preflight = cors_client.options(
        "/chat",
        headers={
            "Origin": "http://localhost:5173",
            "Access-Control-Request-Method": "POST",
        },
    )
    assert disallowed_preflight.status_code == 400
    assert "access-control-allow-origin" not in disallowed_preflight.headers


def test_docs_respects_asgi_root_path() -> None:
    subpath_client = TestClient(app, root_path="/api")

    health_response = subpath_client.get("/health")
    assert health_response.status_code == 200

    docs_response = subpath_client.get("/docs")
    assert docs_response.status_code == 200
    assert "/api/openapi.json" in docs_response.text
