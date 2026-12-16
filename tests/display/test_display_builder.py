"""合成 CityJSON 夹具上的显示包派生测试（D14 / 任务书 11.5）。

覆盖：两页不同 transform、Solid 含孔洞坡屋面、MultiSolid、MultiPart、MultiSurface、
缺 LoD2.2 降级 1.3/1.2、轮廓挤出（MultiPolygon+孔洞）、缺高度、解码失败、退化/非共面面、
无语义面、页面 hash 不符、幂等/旧缓存重建、tile 归属与 bounds、roof_id 与正式提取一致。
"""

from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from shapely.geometry import shape

from lowair.case_bundles import service as case_service
from lowair.display import (
    CRS,
    RENDER_VERSION,
    build_display_package,
    manifest_path,
    package_dir,
    tile_path,
    tiles_dir,
)
from lowair.roofs.service import extract_roof_faces_with_report, reset_roof_area_hints
from lowair.schemas import ErrorCode, LowairError
from lowair.sources.cityjson import iter_features, read_page
from synthetic_case import (
    BUILDING_IDS,
    CASE_ID,
    ORIGIN_RD_NAP,
    PAGE1_BUILDINGS,
    PAGE2_BUILDINGS,
    tamper_page,
    write_synthetic_case,
)

EXPECTED_TILES: dict[str, set[str]] = {
    "x100_y200": {"b-missing-height", "b-multipart"},
    "x100_y201": {"b-gable", "b-lower13"},
    "x101_y200": {"b-box", "b-extruded", "b-lower12-multi"},
    "x101_y201": {"b-decode-failed", "b-failed-faces", "b-multisolid", "b-unknown-sem"},
}


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------


def _load_tiles(manifest: dict[str, Any], data_root: Path) -> dict[str, dict[str, Any]]:
    tiles: dict[str, dict[str, Any]] = {}
    for entry in manifest["tiles"]:
        path = tiles_dir(manifest["case_id"], data_root) / f"{entry['tile_id']}.json"
        tiles[entry["tile_id"]] = json.loads(path.read_bytes())
    return tiles


def _iter_faces(tiles: dict[str, dict[str, Any]]):
    for tile_id, payload in tiles.items():
        for face in payload["faces"]:
            yield tile_id, payload, face


def _find_building(
    tiles: dict[str, dict[str, Any]], building_id: str
) -> tuple[str, dict[str, Any], dict[str, Any]]:
    for tile_id, payload in tiles.items():
        for building in payload["buildings"]:
            if building["building_id"] == building_id:
                return tile_id, payload, building
    raise AssertionError(f"building {building_id} not found in any tile")


def _faces_of_building(payload: dict[str, Any], building_id: str) -> list[dict[str, Any]]:
    index = next(
        idx for idx, building in enumerate(payload["buildings"]) if building["building_id"] == building_id
    )
    return [face for face in payload["faces"] if face["building"] == index]


def _source_vertices(bundle_dir: Path) -> np.ndarray:
    chunks: list[np.ndarray] = []
    for name in ("synth_page_01.json", "synth_page_02.json"):
        page = read_page(bundle_dir / "raw" / name)
        for feature in iter_features(page):
            if feature.vertices.size:
                chunks.append(feature.vertices)
    return np.vstack(chunks)


def _display_roof_ids(manifest: dict[str, Any], tiles: dict[str, dict[str, Any]]) -> set[str]:
    ids = {face["roof_id"] for _t, _p, face in _iter_faces(tiles) if face.get("roof_id")}
    building_ids = {
        roof_id
        for payload in tiles.values()
        for building in payload["buildings"]
        for roof_id in building["roof_ids"]
    }
    assert ids == building_ids
    return ids


def _abs_ring(ring: list[list[float]], origin: list[float]) -> np.ndarray:
    return np.asarray(ring, dtype=float) + np.asarray(origin, dtype=float)


# ---------------------------------------------------------------------------
# manifest 与 tile 结构
# ---------------------------------------------------------------------------


def test_manifest_fields_counts_and_tile_index(synthetic_root: Path, synthetic_manifest: dict[str, Any]) -> None:
    manifest = synthetic_manifest
    bundle_manifest = json.loads(
        (synthetic_root / "case_bundles" / CASE_ID / "manifest.json").read_bytes()
    )
    assert manifest["case_id"] == CASE_ID
    assert manifest["case_hash"] == bundle_manifest["bundle_hash"]
    assert manifest["render_version"] == RENDER_VERSION == "lod22-v1"
    assert manifest["crs"] == CRS == "EPSG:28992+NAP"
    assert manifest["origin_rd_nap"] == ORIGIN_RD_NAP
    assert manifest["bbox_rd"] == [10000.0, 20000.0, 10200.0, 20200.0]
    assert manifest["tile_size_m"] == 100
    assert manifest["elevation_scale"] == 1.0
    assert manifest["vertical_datum"] == "NAP"

    counts = manifest["counts"]
    assert counts["buildings"] == len(BUILDING_IDS) == 11
    assert counts["lod22_buildings"] == 6
    assert counts["lower_lod_buildings"] == 2
    assert counts["extruded_buildings"] == 1
    assert counts["missing_height_buildings"] == 1
    assert counts["decode_failed_buildings"] == 1
    assert counts["degraded_buildings"] == 5
    assert counts["tiles"] == 4
    assert counts["roof_faces"] == 8
    assert counts["unique_roof_ids"] == 8
    assert counts["unknown_semantic_faces"] == 7
    assert counts["failed_faces"] == 2
    assert counts["faces_with_issues"] == 1
    assert manifest["render_modes"] == {
        "source_lod22": 6,
        "source_lower_lod": 2,
        "extruded_footprint": 1,
        "missing_height": 1,
        "decode_failed": 1,
    }
    semantic = counts["semantic_faces"]
    assert semantic == {"roof": 12, "wall": 47, "ground": 11, "unknown": 7}
    assert sum(semantic.values()) == counts["faces"]

    quality = manifest["quality"]
    assert quality["max_coordinate_error_m"] <= quality["coordinate_tolerance_m"] == 0.01
    assert quality["max_area_error_m2"] <= quality["area_tolerance_m2"]
    assert quality["max_planarity_deviation_m"] > quality["planarity_tolerance_m"] == 0.02
    assert quality["failure_reasons"] == {"degenerate_normal": 1, "vertex_index_out_of_range": 1}
    assert quality["issue_reasons"] == {"non_coplanar": 1}
    assert quality["faces_with_issues"] == 1

    assert manifest["warnings"] == []
    assert len(manifest["source_hashes"]) == 2
    for entry in manifest["source_hashes"]:
        assert entry["verified"] is True
        raw_bytes = (synthetic_root / "case_bundles" / CASE_ID / entry["raw_path"]).read_bytes()
        assert entry["sha256"] == hashlib.sha256(raw_bytes).hexdigest()
        assert entry["bytes"] == len(raw_bytes)
    assert manifest["source_pages"]["pages_used"] == 2
    assert manifest["source_pages"]["pages_failed"] == 0
    assert manifest["source_pages"]["features"] == 11

    # 未登记页面（unlisted_page_99.json）与 summary 页不进入 source_hashes
    raw_paths = {entry["raw_path"] for entry in manifest["source_hashes"]}
    assert raw_paths == {"raw/synth_page_01.json", "raw/synth_page_02.json"}

    legend = manifest["legend"]
    assert {item["key"] for item in legend["semantic_classes"]} == {"roof", "wall", "ground", "unknown"}
    assert legend["lighting"]["type"] == "fixed_diffuse"
    assert any("非观测太阳" in note or "不是观测太阳" in note for note in manifest["notes"])
    assert any("SIMPLIFIED_EXTRUSION" in note for note in manifest["notes"])

    # bbox_rd_nap：绝对 RD/NAP，覆盖全部面顶点（含非共面墙的 x+0.5）
    bbox = manifest["bbox_rd_nap"]
    assert bbox[0] == pytest.approx(10070.0, abs=1e-6)
    assert bbox[1] == pytest.approx(20060.0, abs=1e-6)
    assert bbox[2] == pytest.approx(1.0, abs=1e-6)
    assert bbox[3] == pytest.approx(10170.5, abs=1e-3)
    assert bbox[4] == pytest.approx(20140.0, abs=1e-6)
    assert bbox[5] == pytest.approx(12.0, abs=1e-6)

    # tile 索引条目：sha256/bytes/bounds 与磁盘文件一致，url 受控
    tiles = _load_tiles(manifest, synthetic_root)
    assert set(tiles) == set(EXPECTED_TILES)
    total_faces = total_vertices = total_triangles = 0
    for entry in manifest["tiles"]:
        tile_id = entry["tile_id"]
        assert entry["url"] == f"/api/v1/cases/{CASE_ID}/display/tiles/{tile_id}"
        file_path = tile_path(CASE_ID, tile_id, synthetic_root)
        data = file_path.read_bytes()
        assert entry["bytes"] == len(data)
        assert entry["sha256"] == hashlib.sha256(data).hexdigest()
        payload = tiles[tile_id]
        assert payload["tile_id"] == tile_id
        assert payload["origin_rd_nap"] == ORIGIN_RD_NAP
        assert payload["crs"] == CRS
        assert payload["case_hash"] == manifest["case_hash"]
        assert payload["bounds_rd_nap"] == entry["bounds_rd_nap"]
        stats = payload["stats"]
        assert entry["buildings"] == stats["buildings"] == len(payload["buildings"])
        assert entry["faces"] == stats["faces"] == len(payload["faces"])
        assert entry["vertices"] == stats["vertices"]
        assert entry["triangles"] == stats["triangles"] == stats["triangles"]
        assert sum(stats["by_semantic"].values()) == stats["faces"]
        assert sum(stats["render_modes"].values()) == stats["buildings"]
        total_faces += entry["faces"]
        total_vertices += entry["vertices"]
        total_triangles += entry["triangles"]
    assert total_faces == counts["faces"]
    assert total_vertices == counts["vertices"]
    assert total_triangles == counts["triangles"]
    assert total_triangles > 0


def test_face_fields_and_coordinate_backcompute(
    synthetic_root: Path, synthetic_manifest: dict[str, Any]
) -> None:
    manifest = synthetic_manifest
    tiles = _load_tiles(manifest, synthetic_root)
    origin = manifest["origin_rd_nap"]
    source_points = _source_vertices(synthetic_root / "case_bundles" / CASE_ID)
    assert len(source_points) > 0

    matched_page_vertices = 0
    for _tile_id, payload, face in _iter_faces(tiles):
        for key in (
            "rings",
            "semantic",
            "building",
            "part",
            "surface",
            "lod",
            "roof_id",
            "normal",
            "area_m2",
            "tint",
        ):
            assert key in face, key
        assert face["semantic"] in {"roof", "wall", "ground", "unknown"}
        assert 0 <= face["building"] < len(payload["buildings"])
        assert 0.0 <= face["tint"] <= 1.0
        assert face["area_m2"] > 0.0
        normal = np.asarray(face["normal"], dtype=float)
        assert float(np.linalg.norm(normal)) == pytest.approx(1.0, abs=1e-4)
        assert len(face["rings"]) >= 1
        assert all(len(ring) >= 3 for ring in face["rings"])
        # 相对 origin 的坐标范围合理（数值已减去 origin，不应仍是 8 万米级 RD 坐标）
        for ring in face["rings"]:
            for point in ring:
                assert abs(point[0]) < 5000 and abs(point[1]) < 5000
        # 源 LoD 几何的顶点回算 RD/NAP 与源解码顶点差 ≤ 1 cm
        if face["lod"] in {"2.2", "1.3", "1.2"}:
            for ring in face["rings"]:
                absolute = _abs_ring(ring, origin)
                distances = np.min(
                    np.linalg.norm(source_points - absolute[:, None, :], axis=2), axis=1
                )
                assert float(distances.max()) <= 0.01
                matched_page_vertices += int(np.sum(distances <= 0.01))
    assert matched_page_vertices >= 100
    assert manifest["quality"]["coordinate_vertices_checked"] == manifest["counts"]["vertices"]


# ---------------------------------------------------------------------------
# 面几何：法线、孔洞、面积与三角化
# ---------------------------------------------------------------------------


def test_gable_roof_hole_normals_and_area(
    synthetic_root: Path, synthetic_manifest: dict[str, Any]
) -> None:
    tiles = _load_tiles(synthetic_manifest, synthetic_root)
    tile_id, payload, _building = _find_building(tiles, "b-gable")
    assert tile_id == "x100_y201"
    faces = _faces_of_building(payload, "b-gable")
    assert len(faces) == 7
    by_surface = {face["surface"]: face for face in faces}

    west = by_surface["s0-f5"]
    assert west["semantic"] == "roof"
    assert west["lod"] == "2.2"
    assert west["part"] == "b-gable-0"
    assert west["roof_id"] == "b-gable-0-g0-s0-f5"
    assert len(west["rings"]) == 2  # 外环 + 1 个孔洞
    assert len(west["rings"][0]) == 4
    assert len(west["rings"][1]) == 4
    assert west["normal"][0] < 0 and west["normal"][2] > 0  # 西坡法线朝西上（保持绕序）
    zs = {round(point[2] + ORIGIN_RD_NAP[2], 3) for ring in west["rings"] for point in ring}
    assert min(zs) >= 7.0 - 1e-3 and max(zs) <= 10.0 + 1e-3
    assert len(zs) >= 3  # 坡屋面多 z 顶点（7、7.6/8.8、10）
    # 面积 = 5*10*sqrt(1+0.6^2) - 2*4*sqrt(1+0.6^2) ≈ 48.98
    assert west["area_m2"] == pytest.approx(48.98, abs=0.05)
    assert west["triangle_count"] >= 6  # 带孔洞的四边形需要多于 2 个三角形
    assert "issues" not in west

    east = by_surface["s0-f6"]
    assert east["semantic"] == "roof"
    assert east["roof_id"] == "b-gable-0-g0-s0-f6"
    assert east["normal"][0] > 0 and east["normal"][2] > 0
    assert east["area_m2"] == pytest.approx(58.31, abs=0.05)  # 5*10*sqrt(1+0.6^2)
    assert east["triangle_count"] == 2

    ground = by_surface["s0-f0"]
    assert ground["semantic"] == "ground"
    assert ground["normal"] == pytest.approx([0.0, 0.0, -1.0], abs=1e-6)  # 外壳绕序：底面朝下
    for name in ("s0-f1", "s0-f2", "s0-f3", "s0-f4"):
        face = by_surface[name]
        assert face["semantic"] == "wall"
        assert abs(face["normal"][2]) < 1e-6  # 竖墙法线水平
        assert face["roof_id"] is None
        assert face["area_m2"] == pytest.approx(60.0, abs=0.05)  # 10m x 6m
        assert face["triangle_count"] == 2

    # 每面 tint 与固定光向一致（非黑、非金属高光；朝上屋面比朝下底面亮）
    assert west["tint"] > ground["tint"]
    assert ground["tint"] == pytest.approx(0.25, abs=1e-6)


def test_multi_solid_multipart_and_semantics(
    synthetic_root: Path, synthetic_manifest: dict[str, Any]
) -> None:
    tiles = _load_tiles(synthetic_manifest, synthetic_root)

    # MultiSolid：两个实体各 6 面；MultiSolid 路径标签 b{solid}-s{shell}-f{face}
    _t, payload, _b = _find_building(tiles, "b-multisolid")
    faces = _faces_of_building(payload, "b-multisolid")
    assert len(faces) == 12
    assert {face["surface"] for face in faces if face["semantic"] == "roof"} == {"b0-s0-f5", "b1-s0-f5"}
    _t, _p, building = _find_building(tiles, "b-multisolid")
    assert building["roof_ids"] == [
        "b-multisolid-0-g0-b0-s0-f5",
        "b-multisolid-0-g0-b1-s0-f5",
    ]
    assert building["source_lod"] == "2.2" and building["render_mode"] == "source_lod22"

    # MultiPart：两个 BuildingPart 都归属同一父建筑
    _t, payload, building = _find_building(tiles, "b-multipart")
    faces = _faces_of_building(payload, "b-multipart")
    assert len(faces) == 12
    assert {face["part"] for face in faces} == {"b-multipart-0", "b-multipart-1"}
    assert set(building["roof_ids"]) == {
        "b-multipart-0-g0-s0-f5",
        "b-multipart-1-g0-s0-f5",
    }
    tops = sorted(face["area_m2"] for face in faces if face["semantic"] == "roof")
    assert tops == pytest.approx([24.0, 100.0], abs=1e-3)  # 6x4 与 10x10

    # MultiSurface 无语义：语义 unknown，仍按真实几何展示，roof_id 为 null
    _t, payload, building = _find_building(tiles, "b-unknown-sem")
    faces = _faces_of_building(payload, "b-unknown-sem")
    assert len(faces) == 6
    assert all(face["semantic"] == "unknown" for face in faces)
    assert all(face["roof_id"] is None for face in faces)
    assert building["roof_ids"] == []
    assert building["render_mode"] == "source_lod22"
    assert any(face["surface"] == "f5" for face in faces)  # MultiSurface: f{face}
    wall_faces = [face for face in faces if abs(face["normal"][2]) < 1e-6]
    assert len(wall_faces) == 4


# ---------------------------------------------------------------------------
# render_mode 降级与失败记录
# ---------------------------------------------------------------------------


def test_render_modes_fallbacks_and_failures(
    synthetic_root: Path, synthetic_manifest: dict[str, Any]
) -> None:
    manifest = synthetic_manifest
    tiles = _load_tiles(manifest, synthetic_root)

    # 1) 源低 LOD：优先 1.3（不是 1.2）
    _t, payload, building = _find_building(tiles, "b-lower13")
    assert building["render_mode"] == "source_lower_lod"
    assert building["source_lod"] == "1.3"
    assert building["roof_ids"] == []
    assert "LOWER_LOD_GEOMETRY" in building["quality_flags"]
    faces = _faces_of_building(payload, "b-lower13")
    assert len(faces) == 6
    assert all(face["lod"] == "1.3" and face["roof_id"] is None for face in faces)
    top_z = max(point[2] for face in faces for ring in face["rings"] for point in ring)
    assert top_z == pytest.approx(8.0, abs=0.01)  # 选 1.3，而非 1.2 的顶 z=7

    # 2) 源低 LOD：仅 LoD1.2 MultiSurface
    _t, payload, building = _find_building(tiles, "b-lower12-multi")
    assert building["render_mode"] == "source_lower_lod"
    assert building["source_lod"] == "1.2"
    faces = _faces_of_building(payload, "b-lower12-multi")
    assert len(faces) == 6
    assert all(face["lod"] == "1.2" and face["roof_id"] is None for face in faces)
    assert sorted(face["semantic"] for face in faces) == ["ground", "roof", "wall", "wall", "wall", "wall"]

    # 3) 缺 LoD2.2 但缺高度：占位轮廓，不补 3 m 假高度
    _t, payload, building = _find_building(tiles, "b-missing-height")
    assert building["render_mode"] == "missing_height"
    assert building["source_lod"] == "0"
    assert building["roof_max_nap_m"] is None
    assert building["roof_ids"] == []
    assert "PLACEHOLDER_OUTLINE" in building["quality_flags"]
    faces = _faces_of_building(payload, "b-missing-height")
    assert len(faces) == 1
    face = faces[0]
    assert face["semantic"] == "unknown" and face["lod"] == "0"
    assert face["area_m2"] == pytest.approx(100.0, abs=1e-3)
    zs = {round(point[2], 3) for ring in face["rings"] for point in ring}
    assert zs == {4.5}  # 仅地面高度平面，无任何挤出高度

    # 4) 轮廓挤出：保留 MultiPolygon 全部分块与孔洞
    _t, payload, building = _find_building(tiles, "b-extruded")
    assert building["render_mode"] == "extruded_footprint"
    assert building["source_lod"] == "0"
    assert building["roof_max_nap_m"] == 12.0
    assert building["roof_ids"] == []
    assert "SIMPLIFIED_EXTRUSION" in building["quality_flags"]
    faces = _faces_of_building(payload, "b-extruded")
    by_semantic: dict[str, list[dict[str, Any]]] = {"roof": [], "wall": [], "ground": []}
    for face in faces:
        by_semantic[face["semantic"]].append(face)
        assert face["roof_id"] is None and face["lod"] == "0"
        assert face["part"] == "b-extruded"
    assert len(faces) == 16
    assert len(by_semantic["roof"]) == 2
    assert len(by_semantic["ground"]) == 2
    assert len(by_semantic["wall"]) == 12  # 外环 4+4 边 + 孔洞 4 边
    roofs = sorted(by_semantic["roof"], key=lambda f: f["surface"])
    assert roofs[0]["surface"] == "extruded-top-p0"
    assert len(roofs[0]["rings"]) == 2  # 分块 p0 的屋顶保留孔洞
    assert roofs[0]["area_m2"] == pytest.approx(60.0, abs=1e-3)  # 8*8 - 2*2
    assert roofs[1]["area_m2"] == pytest.approx(16.0, abs=1e-3)  # 4*4
    assert roofs[0]["normal"] == pytest.approx([0.0, 0.0, 1.0], abs=1e-6)
    tops = {round(point[2], 3) for face in roofs for ring in face["rings"] for point in ring}
    assert tops == {12.0}
    bottoms = {
        round(point[2], 3) for face in by_semantic["ground"] for ring in face["rings"] for point in ring
    }
    assert bottoms == {2.0}
    for wall in by_semantic["wall"]:
        assert abs(wall["normal"][2]) < 1e-6
        assert len(wall["rings"]) == 1 and len(wall["rings"][0]) == 4
    # 底面法线朝下
    for ground in by_semantic["ground"]:
        assert ground["normal"] == pytest.approx([0.0, 0.0, -1.0], abs=1e-6)

    # 5) 退化面 + 非共面面：硬失败不进入瓦片并记录；软问题仍显示并记录
    _t, payload, building = _find_building(tiles, "b-failed-faces")
    assert building["render_mode"] == "source_lod22"
    assert building["roof_ids"] == ["b-failed-faces-0-g0-s0-f5"]
    faces = _faces_of_building(payload, "b-failed-faces")
    assert len(faces) == 5  # 6 面中退化南墙被剔除
    assert {face["surface"] for face in faces} == {"s0-f0", "s0-f2", "s0-f3", "s0-f4", "s0-f5"}
    non_coplanar = next(face for face in faces if face["surface"] == "s0-f2")
    assert non_coplanar["issues"] == ["non_coplanar"]
    assert non_coplanar["semantic"] == "wall"

    failed = manifest["failed_faces"]
    assert len(failed) == 2
    assert {
        (entry["building_id"], entry["part"], entry["surface"], tuple(entry["reasons"]))
        for entry in failed
    } == {
        ("b-failed-faces", "b-failed-faces-0", "s0-f1", ("degenerate_normal",)),
        ("b-decode-failed", "b-decode-failed-0", "s0-f0", ("vertex_index_out_of_range",)),
    }
    assert manifest["issue_faces"] == [
        {
            "building_id": "b-failed-faces",
            "part": "b-failed-faces-0",
            "surface": "s0-f2",
            "lod": "2.2",
            "issues": ["non_coplanar"],
            "detail": "max_deviation_m=0.1248",
        }
    ]

    # 6) 解码失败：索引越界且无有效面 → decode_failed，不静默降级或补造
    _t, payload, building = _find_building(tiles, "b-decode-failed")
    assert building["render_mode"] == "decode_failed"
    assert building["source_lod"] is None
    assert building["roof_ids"] == []
    assert "DECODE_FAILED" in building["quality_flags"]
    assert _faces_of_building(payload, "b-decode-failed") == []


# ---------------------------------------------------------------------------
# 瓦片归属、bounds 与 roof_id 一致性
# ---------------------------------------------------------------------------


def test_tile_assignment_and_bounds(
    synthetic_root: Path, synthetic_manifest: dict[str, Any]
) -> None:
    manifest = synthetic_manifest
    tiles = _load_tiles(manifest, synthetic_root)
    buildings = case_service.load_buildings(
        CASE_ID, root=synthetic_root / "case_bundles"
    )
    assert len(buildings) == len(BUILDING_IDS)
    expected_tile_by_id: dict[str, str] = {}
    for building in buildings:
        centroid = shape(building.footprint_rd.model_dump()).centroid
        expected = f"x{math.floor(centroid.x / 100)}_y{math.floor(centroid.y / 100)}"
        expected_tile_by_id[building.building_id] = expected
    assert {
        tile_id: {bid for bid, tid in expected_tile_by_id.items() if tid == tile_id}
        for tile_id in set(expected_tile_by_id.values())
    } == EXPECTED_TILES

    seen: dict[str, str] = {}
    for entry in manifest["tiles"]:
        tile_id = entry["tile_id"]
        payload = tiles[tile_id]
        for building in payload["buildings"]:
            bid = building["building_id"]
            assert bid not in seen, f"building {bid} appears in multiple tiles"
            assert expected_tile_by_id[bid] == tile_id
            seen[bid] = tile_id
        # bounds_rd_nap 必须等于该瓦片全部面顶点的绝对坐标 min/max
        pts = np.vstack(
            [
                _abs_ring(ring, manifest["origin_rd_nap"])
                for face in payload["faces"]
                for ring in face["rings"]
            ]
        )
        observed = [
            float(pts[:, 0].min()),
            float(pts[:, 1].min()),
            float(pts[:, 2].min()),
            float(pts[:, 0].max()),
            float(pts[:, 1].max()),
            float(pts[:, 2].max()),
        ]
        assert entry["bounds_rd_nap"] == pytest.approx(observed, abs=1e-3)
        assert payload["bounds_rd_nap"] == entry["bounds_rd_nap"]
        # 瓦片内坐标范围与 ids 合法
        assert tile_id == f"x{int(tile_id.split('_')[0][1:])}_y{int(tile_id.split('_')[1][1:])}"
    assert set(seen) == set(BUILDING_IDS)
    assert seen["b-gable"] == "x100_y201"
    assert seen["b-box"] == "x101_y200"


def test_roof_id_matches_extract_roof_faces(
    synthetic_root: Path, synthetic_manifest: dict[str, Any]
) -> None:
    bundle_dir = synthetic_root / "case_bundles" / CASE_ID
    reset_roof_area_hints()
    buildings = case_service.load_buildings(CASE_ID, root=synthetic_root / "case_bundles")
    raw_paths = [
        bundle_dir / "raw" / "synth_page_01.json",
        bundle_dir / "raw" / "synth_page_02.json",
    ]
    faces, report = extract_roof_faces_with_report(raw_paths, buildings)
    extracted = {face.roof_id for face in faces}
    tiles = _load_tiles(synthetic_manifest, synthetic_root)
    display = _display_roof_ids(synthetic_manifest, tiles)
    assert report["pages"] == 2
    assert len(extracted) == len(faces) == 8
    assert extracted == display
    assert extracted == {
        "b-gable-0-g0-s0-f5",
        "b-gable-0-g0-s0-f6",
        "b-multisolid-0-g0-b0-s0-f5",
        "b-multisolid-0-g0-b1-s0-f5",
        "b-box-0-g0-s0-f5",
        "b-multipart-0-g0-s0-f5",
        "b-multipart-1-g0-s0-f5",
        "b-failed-faces-0-g0-s0-f5",
    }
    # 屋面所在建筑与 roof_id 中的 part 前缀一致；非 RoofSurface 面 roof_id 全为 null
    for _tile_id, payload, face in _iter_faces(tiles):
        if face["roof_id"] is not None:
            assert face["semantic"] == "roof" and face["lod"] == "2.2"
            assert face["roof_id"].startswith(face["part"] + "-g")
            building = payload["buildings"][face["building"]]
            assert face["roof_id"] in building["roof_ids"]


def test_page_hash_mismatch_is_recorded_not_silent(tmp_path: Path) -> None:
    data_root = tmp_path / "data"
    bundle_dir = write_synthetic_case(data_root, CASE_ID)
    tamper_page(bundle_dir, "synth_page_02.json")

    manifest = build_display_package(CASE_ID, data_root=data_root)
    assert any("sha256 mismatch" in warning and "synth_page_02.json" in warning for warning in manifest["warnings"])
    by_path = {entry["raw_path"]: entry for entry in manifest["source_hashes"]}
    assert by_path["raw/synth_page_01.json"]["verified"] is True
    assert by_path["raw/synth_page_02.json"]["verified"] is False
    assert by_path["raw/synth_page_02.json"]["reason"] == "sha256_mismatch"
    assert manifest["source_pages"]["pages_used"] == 1
    assert manifest["source_pages"]["pages_failed"] == 1

    assert manifest["render_modes"]["source_lod22"] == len(PAGE1_BUILDINGS) - 1  # 除去 b-decode-failed
    assert manifest["render_modes"]["decode_failed"] == 1 + len(PAGE2_BUILDINGS) == 7
    assert manifest["render_modes"]["source_lower_lod"] == 0
    assert manifest["render_modes"]["extruded_footprint"] == 0
    assert manifest["render_modes"]["missing_height"] == 0
    assert manifest["counts"]["buildings"] == len(BUILDING_IDS)

    tiles = _load_tiles(manifest, data_root)
    for bid in PAGE2_BUILDINGS:
        _t, payload, building = _find_building(tiles, bid)
        assert building["render_mode"] == "decode_failed"
        assert "DECODE_FAILED" in building["quality_flags"]
        assert building["roof_ids"] == []
        assert _faces_of_building(payload, bid) == []
    # 被篡改页的屋面绝不进入显示包
    display_ids = _display_roof_ids(manifest, tiles)
    assert all(not roof_id.startswith(("b-box", "b-multipart", "b-lower13", "b-lower12-multi")) for roof_id in display_ids)
    # 仅有 page 1 的面级失败明细（b-failed-faces 退化墙 + b-decode-failed 越界）；被篡改页不产出面级明细
    assert {entry["building_id"] for entry in manifest["failed_faces"]} == {
        "b-decode-failed",
        "b-failed-faces",
    }


# ---------------------------------------------------------------------------
# 幂等与旧缓存重建
# ---------------------------------------------------------------------------


def test_idempotent_reuse_force_and_stale_rebuild(synthetic_root: Path) -> None:
    first = build_display_package(CASE_ID, data_root=synthetic_root)
    manifest_file = manifest_path(CASE_ID, synthetic_root)
    tiles_before = {
        entry["tile_id"]: tile_path(CASE_ID, entry["tile_id"], synthetic_root).stat().st_mtime_ns
        for entry in first["tiles"]
    }
    second = build_display_package(CASE_ID, data_root=synthetic_root)
    assert second == first  # case_hash + render_version 匹配：复用缓存，built_at 不变
    for tile_id, mtime in tiles_before.items():
        assert tile_path(CASE_ID, tile_id, synthetic_root).stat().st_mtime_ns == mtime

    # 瓦片文件缺失 → 自动重建
    missing_tile = tile_path(CASE_ID, "x100_y200", synthetic_root)
    missing_tile.unlink()
    third = build_display_package(CASE_ID, data_root=synthetic_root)
    assert missing_tile.is_file()
    assert third["case_hash"] == first["case_hash"]
    assert len(third["tiles"]) == 4

    # 案例 bundle_hash 变化 → 旧缓存不匹配则重建
    bundle_manifest_path = synthetic_root / "case_bundles" / CASE_ID / "manifest.json"
    bundle_manifest = json.loads(bundle_manifest_path.read_bytes())
    bundle_manifest["bundle_hash"] = "f" * 64
    bundle_manifest_path.write_bytes(json.dumps(bundle_manifest).encode("utf-8"))
    rebuilt = build_display_package(CASE_ID, data_root=synthetic_root)
    assert rebuilt["case_hash"] == "f" * 64
    assert json.loads(manifest_file.read_bytes())["case_hash"] == "f" * 64
    assert json.loads(tile_path(CASE_ID, "x100_y200", synthetic_root).read_bytes())["case_hash"] == "f" * 64

    # force=True 强制重建（即使 case_hash 未变）
    forced = build_display_package(CASE_ID, data_root=synthetic_root, force=True)
    assert forced["case_hash"] == "f" * 64
    assert forced["counts"] == rebuilt["counts"]

    # 未知案例 / 非法 case_id
    with pytest.raises(LowairError) as excinfo:
        build_display_package("no_such_case", data_root=synthetic_root)
    assert excinfo.value.code == ErrorCode.NOT_FOUND
    with pytest.raises(LowairError) as excinfo:
        build_display_package("../escape", data_root=synthetic_root)
    assert excinfo.value.code == ErrorCode.VALIDATION_ERROR


def test_package_dir_layout() -> None:
    base = package_dir("case_x", "/tmp/data")
    assert base.parts[-3:] == ("display", "case_x", RENDER_VERSION)
    assert tiles_dir("case_x", "/tmp/data") == base / "tiles"
    assert tile_path("case_x", "x1_y2", "/tmp/data") == base / "tiles" / "x1_y2.json"
    with pytest.raises(ValueError):
        tile_path("case_x", "../evil", "/tmp/data")
    with pytest.raises(ValueError):
        package_dir("../evil", "/tmp/data")
