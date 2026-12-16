"""受控下载：产物与图层只能按登记 id；拒绝路径穿越、绝对路径与被篡改文件。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from api_test_support import FakeModule, make_case_summary, wait_for_job
from lowair.jobs import registry
from lowair.schemas import RunKind
from lowair.storage.hashing_bridge import file_sha256
from lowair.storage.ids import new_opaque_id


def _make_run_with_artifact(client: TestClient) -> dict[str, Any]:
    def handler(ctx: Any) -> dict[str, Any]:
        ctx.write_json("payload.json", {"hello": "world"})
        return {"ok": True}

    registry.register(RunKind.PREPARE, handler)
    response = client.post(
        "/api/v1/prepare-runs",
        json={"client_request_id": "art-1", "case_id": "delft_urban"},
    )
    job = response.json()
    wait_for_job(client, job["job_id"], ("succeeded",))
    detail = client.get(f"/api/v1/runs/{job['run_id']}").json()
    artifact = next(item for item in detail["artifacts"] if item["filename"] == "payload.json")
    return {"job": job, "artifact": artifact}


def test_artifact_download_by_registered_id(client: TestClient) -> None:
    context = _make_run_with_artifact(client)
    artifact_id = context["artifact"]["artifact_id"]

    response = client.get(f"/api/v1/artifacts/{artifact_id}")
    assert response.status_code == 200
    assert response.json() == {"hello": "world"}
    assert "attachment" in response.headers.get("content-disposition", "")


def test_artifact_path_traversal_is_rejected(client: TestClient) -> None:
    for candidate in (
        "..%2F..%2Fetc%2Fpasswd",
        "..",
        "%2E%2E%2F%2E%2E%2Fwindows%2Fwin.ini",
        "C:%5CWindows%5Cwin.ini",
        "art-../../secret",
        "%00",
    ):
        response = client.get(f"/api/v1/artifacts/{candidate}")
        assert response.status_code in (404, 405), f"{candidate} -> {response.status_code}"
        if response.status_code == 404:
            assert response.json()["code"] == "NOT_FOUND"


def test_artifact_checksum_mismatch_is_409(client: TestClient, paths) -> None:
    context = _make_run_with_artifact(client)
    artifact_id = context["artifact"]["artifact_id"]
    record = paths.resolve(
        f"runs/{context['job']['run_id']}/payload.json"
    )
    record.write_text('{"tampered": true}', encoding="utf-8")

    response = client.get(f"/api/v1/artifacts/{artifact_id}")
    assert response.status_code == 409
    assert response.json()["code"] == "STALE_INPUT"


def _patch_known_case(patch_services: Any, case_id: str = "delft_urban") -> None:
    patch_services(
        {"lowair.case_bundles.service": FakeModule(list_cases=lambda: [make_case_summary(case_id)])}
    )


def test_registered_layer_download(client: TestClient, repo, paths, patch_services) -> None:
    _patch_known_case(patch_services)
    case_dir = paths.cases_dir / "delft_urban"
    (case_dir / "normalized").mkdir(parents=True, exist_ok=True)
    layer_file = case_dir / "normalized" / "buildings.geojson"
    layer_file.write_text('{"type":"FeatureCollection","features":[]}', encoding="utf-8")
    repo.upsert_layer(
        case_id="delft_urban",
        layer="buildings",
        rel_path=paths.relative(layer_file),
        bytes_=layer_file.stat().st_size,
        sha256=file_sha256(layer_file),
        media_type="application/geo+json",
    )

    listed = client.get("/api/v1/cases/delft_urban/layers")
    assert listed.status_code == 200, listed.text
    assert [item["layer"] for item in listed.json()] == ["buildings"]

    response = client.get("/api/v1/cases/delft_urban/layers/buildings")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/geo+json")

    missing = client.get("/api/v1/cases/delft_urban/layers/roof_candidates")
    assert missing.status_code == 404
    assert missing.json()["code"] == "NOT_FOUND"


def test_layer_traversal_and_escaping_paths_are_rejected(
    client: TestClient, repo, paths, patch_services
) -> None:
    _patch_known_case(patch_services)
    # 1) 图层名本身不能带路径
    for layer in ("..%2F..%2Fetc", "normalized/buildings", "..", "BUILDINGS/../x"):
        response = client.get(f"/api/v1/cases/delft_urban/layers/{layer}")
        assert response.status_code in (404, 405), layer

    # 2) 即使数据库里登记了越界相对路径，解析时也必须拒绝
    outside = paths.root.parent / "outside.json"
    outside.write_text("{}", encoding="utf-8")
    repo.upsert_layer(
        case_id="delft_urban",
        layer="escape",
        rel_path="../outside.json",
        bytes_=2,
        sha256=file_sha256(outside),
        media_type="application/json",
    )
    response = client.get("/api/v1/cases/delft_urban/layers/escape")
    assert response.status_code == 404
    assert response.json()["code"] == "NOT_FOUND"


def test_bundle_prefixed_layer_paths_are_contained(client: TestClient, repo, paths) -> None:
    """外部案例包根的图层用 bundle: 前缀登记；解码时同样拒绝穿越。"""
    from lowair.storage.layers import decode_path
    from lowair.storage.paths import PathViolation

    for encoded in ("bundle:../../secret.json", "bundle:/etc/passwd", "bundle:C:/Windows/win.ini"):
        with pytest.raises(PathViolation):
            decode_path(paths, encoded)


def test_artifact_outside_data_root_is_rejected(client: TestClient, repo, paths) -> None:
    outside = paths.root.parent / "secret.txt"
    outside.write_text("secret", encoding="utf-8")
    artifact_id = new_opaque_id("art")
    repo.register_artifact(
        artifact_id=artifact_id,
        filename="secret.txt",
        rel_path="../secret.txt",
        bytes_=6,
        sha256=file_sha256(outside),
        media_type="text/plain",
    )
    response = client.get(f"/api/v1/artifacts/{artifact_id}")
    assert response.status_code == 404
    assert response.json()["code"] == "NOT_FOUND"
