"""health / cases 基础行为。"""

from __future__ import annotations

from fastapi.testclient import TestClient

from api_test_support import FakeModule, make_case_bundle, make_case_summary
from lowair.schemas.api import CaseSummary


def test_health_reports_versions_and_dependencies(client: TestClient) -> None:
    response = client.get("/api/v1/health")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["schema_version"] == "1.0.0"
    assert body["version"]
    assert body["database_ready"] is True
    assert isinstance(body["case_bundles"], list)
    dependencies = body["dependencies"]
    for name in ("case_bundles", "roofs", "receivers", "routing", "siting", "simulation", "benchmark"):
        assert name in dependencies
    # 其他模块尚未实现时必须是明确状态，而不是 500
    assert dependencies["case_bundles"] in {"missing", "ready", "error"}
    assert dependencies["storage"] == "ready"


def test_cases_returns_unsupported_capability_without_data_service(client: TestClient, patch_services) -> None:
    patch_services(missing=("lowair.case_bundles",))
    response = client.get("/api/v1/cases")
    assert response.status_code == 501, response.text
    body = response.json()
    assert body["code"] == "UNSUPPORTED_CAPABILITY"
    assert body["retryable"] is False
    assert "details" in body and "message" in body


def test_cases_lists_bundles_from_data_service(client: TestClient, patch_services) -> None:
    bundle = make_case_bundle()
    summary = CaseSummary(
        case_id=bundle.case_id,
        case_type=str(bundle.case_type),
        schema_version=bundle.schema_version,
        capabilities=[str(item) for item in bundle.capabilities],
        quality_summary=bundle.quality_summary,
        bundle_hash=bundle.bundle_hash,
        data_identity="3DBAG 2024 + CBS 2024 + ERA5",
    )
    patch_services({"lowair.case_bundles.service": FakeModule(list_cases=lambda: [summary])})

    response = client.get("/api/v1/cases")
    assert response.status_code == 200, response.text
    items = response.json()
    assert len(items) == 1
    assert items[0]["case_id"] == "delft_urban"
    assert "urban_routing" in items[0]["capabilities"]
    assert items[0]["quality_summary"]["building_count"] == 812

    health = client.get("/api/v1/health").json()
    assert health["case_bundles"] == ["delft_urban"]


def test_case_layers_unknown_case_is_404(client: TestClient, patch_services) -> None:
    """未知案例的图层列表返回 404 NOT_FOUND，与单个图层下载一致；已知案例即使无图层也返回 200 []。"""
    patch_services(
        {"lowair.case_bundles.service": FakeModule(list_cases=lambda: [make_case_summary("delft_urban")])}
    )

    missing = client.get("/api/v1/cases/case-does-not-exist/layers")
    assert missing.status_code == 404, missing.text
    body = missing.json()
    assert set(body) == {"code", "message", "details", "retryable"}
    assert body["code"] == "NOT_FOUND"
    assert body["retryable"] is False

    known = client.get("/api/v1/cases/delft_urban/layers")
    assert known.status_code == 200, known.text
    assert known.json() == []


def test_health_never_500_when_data_service_raises(client: TestClient, patch_services) -> None:
    def boom():
        raise RuntimeError("data service exploded")

    patch_services({"lowair.case_bundles.service": FakeModule(list_cases=boom)})
    response = client.get("/api/v1/health")
    assert response.status_code == 200
    assert response.json()["case_bundles"] == []
