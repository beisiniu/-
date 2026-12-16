"""显示资产只读 API（D14）：manifest/tile 端点、404 语义与路径白名单。

使用 tests/api 的临时 data_root + 合成案例包；只读访问，不触碰真实 data/ 或历史数据库。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from api_test_support import FakeModule, make_case_summary
from lowair.display import build_display_package, package_dir

_DISPLAY_TESTS = Path(__file__).resolve().parents[1] / "display"
if str(_DISPLAY_TESTS) not in sys.path:
    sys.path.insert(0, str(_DISPLAY_TESTS))

from synthetic_case import CASE_ID, write_synthetic_case  # noqa: E402

MANIFEST_URL = f"/api/v1/cases/{CASE_ID}/display/manifest"
TILES_URL = f"/api/v1/cases/{CASE_ID}/display/tiles"


def _patch_known_case(patch_services: Any, case_id: str = CASE_ID) -> None:
    patch_services(
        {"lowair.case_bundles.service": FakeModule(list_cases=lambda: [make_case_summary(case_id)])}
    )


def test_display_manifest_unknown_case_is_404(client: TestClient, patch_services: Any) -> None:
    _patch_known_case(patch_services, "some_other_case")
    for url in (MANIFEST_URL, f"{TILES_URL}/x100_y201"):
        response = client.get(url)
        assert response.status_code == 404, response.text
        body = response.json()
        assert body["code"] == "NOT_FOUND"
        assert body["retryable"] is False


def test_display_not_built_is_404_with_reason(client: TestClient, patch_services: Any) -> None:
    _patch_known_case(patch_services)
    for url in (MANIFEST_URL, f"{TILES_URL}/x100_y201"):
        response = client.get(url)
        assert response.status_code == 404, response.text
        body = response.json()
        assert body["code"] == "NOT_FOUND"
        assert body["details"]["reason"] == "DISPLAY_ASSET_NOT_BUILT"
        assert "build_display_assets.py" in body["message"]
        assert body["retryable"] is False
    # 不合法 tile_id 对已知但未构建案例也返回 404（不泄露路径/不 500）
    bad = client.get(f"{TILES_URL}/bad.tile")
    assert bad.status_code == 404


def test_display_manifest_and_tile_served(
    client: TestClient, patch_services: Any, settings: Any
) -> None:
    _patch_known_case(patch_services)
    data_root = Path(settings.data_root)
    write_synthetic_case(data_root, CASE_ID)
    built = build_display_package(CASE_ID, data_root=data_root)
    assert built["tiles"], "synthetic package must contain tiles"

    manifest_response = client.get(MANIFEST_URL)
    assert manifest_response.status_code == 200, manifest_response.text
    assert manifest_response.headers["content-type"].startswith("application/json")
    manifest = manifest_response.json()
    assert manifest["case_id"] == CASE_ID
    assert manifest["render_version"] == "lod22-v1"
    assert manifest["crs"] == "EPSG:28992+NAP"
    assert manifest["origin_rd_nap"] == [10100.0, 20100.0, 0.0]
    assert manifest["tile_size_m"] == 100
    assert manifest["counts"]["buildings"] == 11
    assert manifest["render_modes"]["source_lod22"] == 6
    assert manifest["legend"]["semantic_classes"]
    assert len(manifest["tiles"]) == 4
    tile_entry = manifest["tiles"][0]
    tile_id = tile_entry["tile_id"]
    assert tile_entry["url"] == f"{TILES_URL}/{tile_id}"

    tile_response = client.get(tile_entry["url"])
    assert tile_response.status_code == 200, tile_response.text
    assert tile_response.headers["content-type"].startswith("application/json")
    tile = tile_response.json()
    assert tile["tile_id"] == tile_id
    assert tile["origin_rd_nap"] == manifest["origin_rd_nap"]
    assert len(tile["buildings"]) == tile_entry["buildings"]
    assert len(tile["faces"]) == tile_entry["faces"]
    face = tile["faces"][0]
    for key in ("rings", "semantic", "building", "part", "surface", "lod", "roof_id", "normal", "area_m2", "tint"):
        assert key in face


def test_display_tile_rejects_invalid_and_unknown_ids(
    client: TestClient, patch_services: Any, settings: Any
) -> None:
    _patch_known_case(patch_services)
    data_root = Path(settings.data_root)
    write_synthetic_case(data_root, CASE_ID)
    manifest = build_display_package(CASE_ID, data_root=data_root)
    valid_tile_id = manifest["tiles"][0]["tile_id"]

    # 合法格式但不在 manifest.tiles 列表 → 404 TILE_NOT_FOUND
    unknown = client.get(f"{TILES_URL}/x999_y999")
    assert unknown.status_code == 404, unknown.text
    body = unknown.json()
    assert body["code"] == "NOT_FOUND"
    assert body["details"]["reason"] == "TILE_NOT_FOUND"

    # 即便磁盘上存在同名文件，不在 manifest 列表也不得提供（必须按 manifest 精确匹配）
    rogue = package_dir(CASE_ID, data_root) / "tiles" / "x999_y999.json"
    rogue.write_text('{"rogue": true}', encoding="utf-8")
    assert client.get(f"{TILES_URL}/x999_y999").status_code == 404

    # 非法 tile_id（点、超长、路径穿越、斜杠）全部 404，且不退化成读磁盘路径
    invalid_ids = [
        "bad.tile",
        "a" * 65,
        "x100_y200.json",
        "%2e%2e",
        "..%2F..%2Fmanifest",
        "..%5Cmanifest",
    ]
    for raw in invalid_ids:
        response = client.get(f"{TILES_URL}/{raw}")
        assert response.status_code == 404, f"{raw}: {response.status_code} {response.text}"
        assert response.json()["code"] == "NOT_FOUND"

    # manifest 列出但文件缺失 → 404 TILE_FILE_MISSING（不 500）
    listed_tile = package_dir(CASE_ID, data_root) / "tiles" / f"{valid_tile_id}.json"
    listed_tile.unlink()
    missing = client.get(f"{TILES_URL}/{valid_tile_id}")
    assert missing.status_code == 404, missing.text
    assert missing.json()["details"]["reason"] in {"TILE_FILE_MISSING", "DISPLAY_ASSET_NOT_BUILT"}


def test_display_tile_missing_file_after_manifest(
    client: TestClient, patch_services: Any, settings: Any
) -> None:
    _patch_known_case(patch_services)
    data_root = Path(settings.data_root)
    write_synthetic_case(data_root, CASE_ID)
    manifest = build_display_package(CASE_ID, data_root=data_root)
    tile_id = manifest["tiles"][0]["tile_id"]
    tile_file = package_dir(CASE_ID, data_root) / "tiles" / f"{tile_id}.json"
    payload_before = json.loads(tile_file.read_bytes())
    tile_file.unlink()
    response = client.get(f"{TILES_URL}/{tile_id}")
    assert response.status_code == 404, response.text
    assert response.json()["details"]["reason"] == "TILE_FILE_MISSING"
    # 重建后恢复
    rebuilt = build_display_package(CASE_ID, data_root=data_root)
    assert tile_id in {entry["tile_id"] for entry in rebuilt["tiles"]}
    again = client.get(f"{TILES_URL}/{tile_id}")
    assert again.status_code == 200, again.text
    assert again.json()["tile_id"] == payload_before["tile_id"]


def test_layers_endpoint_behavior_unchanged(client: TestClient, patch_services: Any) -> None:
    _patch_known_case(patch_services)
    known = client.get(f"/api/v1/cases/{CASE_ID}/layers")
    assert known.status_code == 200, known.text
    assert known.json() == []
    unknown = client.get("/api/v1/cases/unknown_case/layers")
    assert unknown.status_code == 404
