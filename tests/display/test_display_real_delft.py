"""真实 delft_500m_v1 显示包集成测试（复用已有缓存；不存在时构建一次到 data/display）。"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from lowair.case_bundles import service as case_service
from lowair.display import RENDER_VERSION, build_display_package, tiles_dir
from lowair.presets import DEFAULT_ROUTE_CONFIG
from lowair.roofs.service import (
    extract_roof_faces_with_report,
    reset_roof_area_hints,
    screen_sites_with_report,
    stratify_candidates_with_report,
)
from lowair.sources.cityjson import iter_features, read_page

ROOT = Path(__file__).resolve().parents[2]
DATA_ROOT = ROOT / "data"
CASE_ID = "delft_500m_v1"
BUNDLE_DIR = DATA_ROOT / "case_bundles" / CASE_ID
RAW_PAGES = BUNDLE_DIR / "raw"

pytestmark = pytest.mark.skipif(
    not (BUNDLE_DIR / "manifest.json").is_file(),
    reason="delft_500m_v1 case bundle not prepared",
)


@pytest.fixture(scope="module")
def real_manifest() -> dict[str, Any]:
    # 幂等：data/display 下已有同 case_hash+render_version 包时直接复用（毫秒级）
    return build_display_package(CASE_ID, data_root=DATA_ROOT)


@pytest.fixture(scope="module")
def real_tiles(real_manifest: dict[str, Any]) -> dict[str, dict[str, Any]]:
    tiles: dict[str, dict[str, Any]] = {}
    for entry in real_manifest["tiles"]:
        path = tiles_dir(CASE_ID, DATA_ROOT) / f"{entry['tile_id']}.json"
        tiles[entry["tile_id"]] = json.loads(path.read_bytes())
    return tiles


def _display_roof_ids(tiles: dict[str, dict[str, Any]]) -> set[str]:
    return {
        face["roof_id"]
        for payload in tiles.values()
        for face in payload["faces"]
        if face.get("roof_id")
    }


def test_real_manifest_counts_tiles_and_geometry(
    real_manifest: dict[str, Any], real_tiles: dict[str, dict[str, Any]]
) -> None:
    manifest = real_manifest
    buildings = case_service.load_buildings(CASE_ID, root=DATA_ROOT / "case_bundles")
    assert len(buildings) == 812  # 与 normalized/buildings.geojson 实际栋数一致

    assert manifest["case_id"] == CASE_ID
    assert manifest["render_version"] == RENDER_VERSION
    assert manifest["crs"] == "EPSG:28992+NAP"
    bundle_manifest = json.loads((BUNDLE_DIR / "manifest.json").read_bytes())
    assert manifest["case_hash"] == bundle_manifest["bundle_hash"]
    bbox = bundle_manifest["bbox_rd"]
    assert manifest["origin_rd_nap"] == [
        (bbox[0] + bbox[2]) / 2.0,
        (bbox[1] + bbox[3]) / 2.0,
        0.0,
    ]
    assert manifest["tile_size_m"] == 100

    counts = manifest["counts"]
    modes = manifest["render_modes"]
    assert counts["buildings"] == len(buildings) == 812
    assert sum(modes.values()) == 812
    assert modes["source_lod22"] == 812  # 真实数据每个 BuildingPart 都有 LoD2.2 Solid
    assert counts["lod22_buildings"] == 812
    assert counts["degraded_buildings"] == 0
    assert counts["missing_height_buildings"] == 0
    assert counts["decode_failed_buildings"] == 0
    assert counts["failed_faces"] == sum(manifest["quality"]["failure_reasons"].values())
    assert counts["roof_faces"] == counts["unique_roof_ids"] > 0
    semantic = counts["semantic_faces"]
    assert semantic["roof"] > 0 and semantic["wall"] > 0 and semantic["ground"] > 0
    assert semantic["roof"] == counts["roof_faces"]

    quality = manifest["quality"]
    assert quality["max_coordinate_error_m"] <= 0.01
    assert quality["coordinate_vertices_checked"] == counts["vertices"]
    assert quality["max_area_error_m2"] <= quality["area_tolerance_m2"]
    assert all(entry["verified"] is True for entry in manifest["source_hashes"])
    assert len(manifest["source_hashes"]) == manifest["source_pages"]["pages_used"] == 17

    # 全部瓦片文件字节与 sha256 与 manifest 索引一致
    total_buildings = total_faces = total_triangles = 0
    sloped_roof_seen = False
    wall_seen = ground_seen = False
    for entry in manifest["tiles"]:
        tile_id = entry["tile_id"]
        data = (tiles_dir(CASE_ID, DATA_ROOT) / f"{tile_id}.json").read_bytes()
        assert entry["bytes"] == len(data)
        assert entry["sha256"] == hashlib.sha256(data).hexdigest()
        assert entry["url"] == f"/api/v1/cases/{CASE_ID}/display/tiles/{tile_id}"
        payload = real_tiles[tile_id]
        assert payload["tile_id"] == tile_id
        assert payload["origin_rd_nap"] == manifest["origin_rd_nap"]
        assert payload["bounds_rd_nap"] == entry["bounds_rd_nap"]
        assert entry["buildings"] == len(payload["buildings"]) == payload["stats"]["buildings"]
        assert entry["faces"] == len(payload["faces"]) == payload["stats"]["faces"]
        total_buildings += entry["buildings"]
        total_faces += entry["faces"]
        total_triangles += entry["triangles"]
        for face in payload["faces"]:
            if not sloped_roof_seen and face["semantic"] == "roof" and face["lod"] == "2.2":
                zs = {round(point[2], 3) for ring in face["rings"] for point in ring}
                if len(zs) >= 2 and abs(face["normal"][2]) < 0.99:
                    sloped_roof_seen = True
            normal_z = face["normal"][2]
            if face["semantic"] == "wall" and abs(normal_z) < 1e-6:
                wall_seen = True
            if face["semantic"] == "ground" and normal_z < 0:
                ground_seen = True
    assert total_buildings == 812
    assert total_faces == counts["faces"] == sum(semantic.values())
    assert total_triangles == counts["triangles"] > 0
    # 至少存在真实坡屋面（多 z 顶点、法线非水平/非纯竖直）、竖墙与朝下底面
    assert sloped_roof_seen
    assert wall_seen and ground_seen


def test_real_sample_face_backcompute_against_source(
    real_manifest: dict[str, Any], real_tiles: dict[str, dict[str, Any]]
) -> None:
    """抽查一个坡屋面：显示坐标 + origin 回算 RD/NAP 与源分页解码顶点差 ≤ 1 cm。"""
    origin = np.asarray(real_manifest["origin_rd_nap"], dtype=float)
    target: dict[str, Any] | None = None
    for payload in real_tiles.values():
        for face in payload["faces"]:
            if face["semantic"] != "roof" or face["lod"] != "2.2":
                continue
            zs = {round(point[2], 3) for ring in face["rings"] for point in ring}
            if len(zs) >= 2 and abs(face["normal"][2]) < 0.99:
                target = face
                break
        if target is not None:
            break
    assert target is not None and target["roof_id"]
    part_id = target["part"]
    matched_vertices: np.ndarray | None = None
    for entry in real_manifest["source_hashes"]:
        page = read_page(BUNDLE_DIR / entry["raw_path"])
        for feature in iter_features(page):
            if part_id in feature.city_objects:
                matched_vertices = feature.vertices
                break
        if matched_vertices is not None:
            break
    assert matched_vertices is not None and matched_vertices.size > 0
    for ring in target["rings"]:
        absolute = np.asarray(ring, dtype=float) + origin
        distances = np.min(
            np.linalg.norm(matched_vertices - absolute[:, None, :], axis=2), axis=1
        )
        assert float(distances.max()) <= 0.01


def test_real_candidate_and_extracted_roof_ids_in_display(
    real_manifest: dict[str, Any], real_tiles: dict[str, dict[str, Any]]
) -> None:
    buildings = case_service.load_buildings(CASE_ID, root=DATA_ROOT / "case_bundles")
    raw_paths = case_service.raw_cityjson_paths(CASE_ID, root=DATA_ROOT / "case_bundles")
    reset_roof_area_hints()
    faces, report = extract_roof_faces_with_report(raw_paths, buildings)
    sites, _ = screen_sites_with_report(faces, buildings, DEFAULT_ROUTE_CONFIG)
    passed = [site for site in sites if site.geometry_screen_status.value == "passed"]
    candidates, _ = stratify_candidates_with_report(passed, 60, [])
    assert report["faces_extracted"] == len(faces)
    assert candidates, "expected non-empty candidates for delft_500m_v1"

    display_ids = _display_roof_ids(real_tiles)
    extracted_ids = {face.roof_id for face in faces}
    candidate_ids = {candidate.roof_id for candidate in candidates}
    assert candidate_ids <= display_ids  # 候选 roof_id 必须全部能在显示包中找到
    assert extracted_ids <= display_ids  # 全部正式提取屋面也在显示包中
    assert len(display_ids) == real_manifest["counts"]["unique_roof_ids"]

    # 候选屋面在 tile 中确为语义 roof、lod 2.2 的真实面
    face_index = {
        face["roof_id"]: face
        for payload in real_tiles.values()
        for face in payload["faces"]
        if face.get("roof_id")
    }
    for candidate in candidates:
        face = face_index[candidate.roof_id]
        assert face["semantic"] == "roof" and face["lod"] == "2.2"
        assert face["rings"] and len(face["rings"][0]) >= 3
