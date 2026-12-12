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


def test_cors_origins_parses_comma_separated_list(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv("CORS_ORIGINS", "http://a.test, http://b.test")
    cors_client = TestClient(create_app())

    response = cors_client.get("/health", headers={"Origin": "http://b.test"})
    assert response.status_code == 200
    assert response.headers.get("access-control-allow-origin") == "http://b.test"
    assert "access-control-allow-credentials" not in response.headers


def test_docs_respects_asgi_root_path() -> None:
    subpath_client = TestClient(app, root_path="/api")

    health_response = subpath_client.get("/health")
    assert health_response.status_code == 200

    docs_response = subpath_client.get("/docs")
    assert docs_response.status_code == 200
    assert "/api/openapi.json" in docs_response.text
