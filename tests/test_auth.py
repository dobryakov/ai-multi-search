AUTH = {"Authorization": "Bearer test-key"}


def test_health_requires_auth(client):
    assert client.get("/health").status_code == 401


def test_health_with_auth(client):
    resp = client.get("/health", headers=AUTH)
    assert resp.status_code == 200
    assert resp.json()["status"] == "ok"


def test_docs_require_auth(client):
    assert client.get("/docs").status_code == 401
    assert client.get("/redoc").status_code == 401
    assert client.get("/openapi.json").status_code == 401


def test_docs_with_auth(client):
    assert client.get("/docs", headers=AUTH).status_code == 200
    assert client.get("/openapi.json", headers=AUTH).status_code == 200


def test_ready_requires_auth(client):
    resp = client.get("/ready")
    assert resp.status_code == 401


def test_ready_with_auth(client):
    resp = client.get("/ready", headers=AUTH)
    assert resp.status_code in (200, 503)
    assert "status" in resp.json()


def test_capabilities_requires_auth(client):
    resp = client.get("/v1/capabilities")
    assert resp.status_code == 401


def test_capabilities_with_auth(client):
    resp = client.get("/v1/capabilities", headers=AUTH)
    assert resp.status_code == 200
    body = resp.json()
    assert "capabilities" in body
    names = {c["name"] for c in body["capabilities"]}
    assert "web_search" in names
    assert "scrape" in names


def test_empty_api_keys_fail_closed(monkeypatch):
    from fastapi.testclient import TestClient

    from app.config import get_settings

    get_settings.cache_clear()
    monkeypatch.setenv("API_KEYS", "")
    get_settings.cache_clear()

    from app.main import create_app

    app = create_app()
    with TestClient(app) as client:
        assert client.get("/health", headers={"Authorization": "Bearer anything"}).status_code == 503
        assert client.get("/docs", headers={"Authorization": "Bearer anything"}).status_code == 503
        r = client.get("/v1/capabilities", headers={"Authorization": "Bearer anything"})
        assert r.status_code == 503
        assert "API_KEYS" in r.json()["detail"]
        r2 = client.get("/ready", headers={"Authorization": "Bearer anything"})
        assert r2.status_code == 503
        r3 = client.post("/mcp/", headers={"Authorization": "Bearer anything"})
        assert r3.status_code == 503


def test_mcp_requires_auth(client):
    resp = client.post("/mcp/")
    assert resp.status_code == 401


def test_mcp_rejects_bad_key(client):
    resp = client.post("/mcp/", headers={"Authorization": "Bearer wrong-key"})
    assert resp.status_code == 401
