"""本地安全护栏：Host/Origin 白名单、请求体上限、拒绝绝对路径与任意 URL。"""

from __future__ import annotations

from typing import Any

from fastapi.testclient import TestClient

from lowair.jobs import registry
from lowair.schemas import RunKind


def test_foreign_host_header_is_rejected(client: TestClient) -> None:
    response = client.get("/api/v1/health", headers={"Host": "evil.example.com"})
    assert response.status_code == 403
    body = response.json()
    assert body["code"] == "VALIDATION_ERROR"
    assert body["details"]["reason"] == "host_not_allowed"


def test_loopback_hosts_are_allowed(client: TestClient) -> None:
    for host in ("127.0.0.1:8765", "localhost:8765", "[::1]:8765"):
        response = client.get("/api/v1/health", headers={"Host": host})
        assert response.status_code == 200, host


def test_cross_origin_post_is_rejected(client: TestClient) -> None:
    response = client.post(
        "/api/v1/prepare-runs",
        json={"client_request_id": "sec-1", "case_id": "delft_urban"},
        headers={"Origin": "http://evil.example.com"},
    )
    assert response.status_code == 403
    assert response.json()["details"]["reason"] == "origin_not_allowed"


def test_same_origin_post_is_allowed(client: TestClient) -> None:
    def handler(ctx: Any) -> dict[str, Any]:
        return {"ok": True}

    registry.register(RunKind.PREPARE, handler)
    response = client.post(
        "/api/v1/prepare-runs",
        json={"client_request_id": "sec-2", "case_id": "delft_urban"},
        headers={"Origin": "http://127.0.0.1:8765"},
    )
    assert response.status_code == 202


def test_oversized_body_is_rejected(client: TestClient) -> None:
    response = client.get(
        "/api/v1/health",
        headers={"content-length": str(64 * 1024 * 1024)},
    )
    assert response.status_code == 413
    assert response.json()["details"]["reason"] == "body_too_large"


def test_case_id_with_path_separators_is_rejected(client: TestClient) -> None:
    for case_id in ("../../etc/passwd", "C:\\Windows", "a/b", "..", "http://example.com/x"):
        response = client.post(
            "/api/v1/prepare-runs",
            json={"client_request_id": f"sec-{abs(hash(case_id))}", "case_id": case_id},
        )
        assert response.status_code == 422, f"{case_id} -> {response.status_code}"
        assert response.json()["code"] == "VALIDATION_ERROR"


def test_proxy_must_be_explicit_proxy_url(client: TestClient) -> None:
    for proxy in ("file:///etc/passwd", "not-a-url", "ftp://example.com", "http://"):
        response = client.post(
            "/api/v1/prepare-runs",
            json={
                "client_request_id": f"proxy-{abs(hash(proxy))}",
                "case_id": "delft_urban",
                "proxy": proxy,
            },
        )
        assert response.status_code == 422, proxy
        assert response.json()["code"] == "VALIDATION_ERROR"


def test_security_headers_are_present(client: TestClient) -> None:
    response = client.get("/api/v1/health")
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert response.headers["x-frame-options"] == "DENY"
    assert "default-src 'self'" in response.headers["content-security-policy"]
    assert response.headers["cache-control"] == "no-store"


def test_no_upload_endpoint_exists(client: TestClient) -> None:
    """不提供任何上传入口：PUT/PATCH/DELETE 与常见上传路径都必须不存在。"""
    for method, url in (
        ("PUT", "/api/v1/exports"),
        ("DELETE", "/api/v1/runs/any"),
        ("POST", "/api/v1/upload"),
        ("POST", "/api/v1/imports"),
    ):
        response = client.request(method, url)
        assert response.status_code in (404, 405), f"{method} {url} -> {response.status_code}"
