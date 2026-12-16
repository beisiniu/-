"""屋面提取：语义面读取、退化/重复面处理、逐页 transform、逐 Feature 索引。"""

from __future__ import annotations

import math
from pathlib import Path

import pytest

from conftest import (
    PartBuilder,
    building_object,
    make_building,
    make_feature,
    merge_parts,
    part_object,
    rect_ring,
    slope_ring,
    write_page,
)
from lowair.roofs.geometry import inset_polygon, polygon_from_rd
from lowair.roofs.service import (
    TARGET_LOD,
    extract_roof_faces,
    extract_roof_faces_with_report,
    reset_roof_area_hints,
)


@pytest.fixture(autouse=True)
def _clean_hints():
    reset_roof_area_hints()
    yield
    reset_roof_area_hints()


def _flat_page(tmp_path: Path, *, semantic_style: str = "solid", name: str = "page.json") -> Path:
    builder = PartBuilder()
    builder.add_surface([rect_ring(0, 0, 10, 10, 10.0)], "RoofSurface")
    builder.add_surface([rect_ring(0, 0, 10, 10, 0.0)], "GroundSurface")
    builder.add_surface([rect_ring(0, 0, 10, 0, 5.0), rect_ring(0, 0, 10, 0, 5.0)], "WallSurface")
    feature = make_feature(
        "f1",
        {
            "b1": building_object("b1", ["b1-0"], {"b3_h_dak_max": 10.0}),
            "b1-0": part_object("b1-0", "b1", [builder.geometry(style=semantic_style)]),
        },
        builder.vertices,
    )
    return write_page(tmp_path / name, [feature])


def test_extracts_roof_surface_from_solid_semantics(tmp_path: Path):
    page = _flat_page(tmp_path)
    faces, report = extract_roof_faces_with_report([page], [make_building("b1", 10.0)])
    assert len(faces) == 1
    face = faces[0]
    assert face.building_id == "b1"
    assert face.source_geometry_lod == TARGET_LOD
    assert face.tilt_deg == pytest.approx(0.0, abs=1e-9)
    assert face.normal[2] > 0.99
    assert face.roof_id.startswith("b1-0-g0-")
    # 10x10 屋面退界 1 m 后为 8x8。
    assert face.usable_area_m2 == pytest.approx(64.0)
    assert max(vertex[2] for vertex in face.vertices_xyz_nap) == pytest.approx(10.0)
    assert report["roof_surfaces"] == 1
    assert report["surfaces_total"] == 3
    assert report["duplicate_faces"] == 0


def test_only_roof_surfaces_are_extracted(tmp_path: Path):
    page = _flat_page(tmp_path)
    faces, report = extract_roof_faces_with_report([page], [make_building("b1", 10.0)])
    assert len(faces) == 1
    assert report["surfaces_without_semantics"] == 0


def test_multisurface_geometry_is_supported(tmp_path: Path):
    page = _flat_page(tmp_path, semantic_style="multisurface")
    faces, _ = extract_roof_faces_with_report([page], [make_building("b1", 10.0)])
    assert len(faces) == 1
    assert faces[0].usable_area_m2 == pytest.approx(64.0)


def test_per_ring_semantics_are_supported(tmp_path: Path):
    for style in ("solid_per_ring", "multisurface_per_ring"):
        page = _flat_page(tmp_path, semantic_style=style, name=f"{style}.json")
        faces, _ = extract_roof_faces_with_report([page], [make_building("b1", 10.0)])
        assert len(faces) == 1, style


def test_surface_without_semantics_is_skipped_and_counted(tmp_path: Path):
    builder = PartBuilder()
    builder.add_surface([rect_ring(0, 0, 10, 10, 10.0)], "RoofSurface")
    builder.add_surface([rect_ring(20, 0, 30, 10, 10.0)], None)
    feature = make_feature(
        "f1",
        {
            "b1": building_object("b1", ["b1-0"], {"b3_h_dak_max": 10.0}),
            "b1-0": part_object("b1-0", "b1", [builder.geometry()]),
        },
        builder.vertices,
    )
    page = write_page(tmp_path / "page.json", [feature])
    faces, report = extract_roof_faces_with_report([page], [make_building("b1", 10.0)])
    assert len(faces) == 1
    assert report["surfaces_without_semantics"] == 1


def test_hole_is_preserved_and_reduces_usable_area(tmp_path: Path):
    builder = PartBuilder()
    builder.add_surface(
        [
            rect_ring(0, 0, 20, 20, 10.0),
            rect_ring(8, 8, 12, 12, 10.0),
        ],
        "RoofSurface",
    )
    feature = make_feature(
        "f1",
        {
            "b1": building_object("b1", ["b1-0"], {"b3_h_dak_max": 10.0}),
            "b1-0": part_object("b1-0", "b1", [builder.geometry()]),
        },
        builder.vertices,
    )
    page = write_page(tmp_path / "page.json", [feature])
    faces, _ = extract_roof_faces_with_report([page], [make_building("b1", 10.0)])
    assert len(faces) == 1
    face = faces[0]
    polygon = polygon_from_rd(face.polygon_xy_rd)
    assert len(polygon.interiors) == 1
    assert polygon.area == pytest.approx(400.0 - 16.0)
    # 退界后外环 18x18、内洞扩到 6x6；Shapely 缓冲对拐角做圆角近似，留 1.5 m² 容差。
    assert face.usable_area_m2 == pytest.approx(324.0 - 36.0, abs=1.5)
    assert inset_polygon(polygon).area == pytest.approx(face.usable_area_m2)


def test_degenerate_faces_are_skipped(tmp_path: Path):
    builder = PartBuilder()
    builder.add_surface([[[0, 0, 10], [5, 0, 10], [10, 0, 10]]], "RoofSurface")  # 共线
    builder.add_surface([[[0, 0, 10], [0, 0, 10], [0, 0, 10]]], "RoofSurface")  # 重合点
    builder.add_surface([[[0, 0, 10], [1, 0, 10]]], "RoofSurface")  # 只有两个顶点
    builder.add_surface([rect_ring(0, 0, 10, 10, 10.0)], "RoofSurface")  # 正常面
    feature = make_feature(
        "f1",
        {
            "b1": building_object("b1", ["b1-0"], {"b3_h_dak_max": 10.0}),
            "b1-0": part_object("b1-0", "b1", [builder.geometry()]),
        },
        builder.vertices,
    )
    page = write_page(tmp_path / "page.json", [feature])
    faces, report = extract_roof_faces_with_report([page], [make_building("b1", 10.0)])
    assert len(faces) == 1
    assert report["roof_surfaces"] == 4
    assert report["skipped"] == {"degenerate_normal": 2, "too_few_vertices": 1}


def test_out_of_range_vertex_index_is_skipped(tmp_path: Path):
    builder = PartBuilder()
    builder.add_surface([rect_ring(0, 0, 10, 10, 10.0)], "RoofSurface")
    geometry = builder.geometry()
    geometry["boundaries"][0][0][0] = [0, 1, 2, 999]
    feature = make_feature(
        "f1",
        {
            "b1": building_object("b1", ["b1-0"], {"b3_h_dak_max": 10.0}),
            "b1-0": part_object("b1-0", "b1", [geometry]),
        },
        builder.vertices,
    )
    page = write_page(tmp_path / "page.json", [feature])
    faces, report = extract_roof_faces_with_report([page], [make_building("b1", 10.0)])
    assert faces == []
    assert report["skipped"]["invalid_vertex_index"] == 1


def test_duplicate_faces_are_collapsed(tmp_path: Path):
    builder = PartBuilder()
    ring = rect_ring(0, 0, 10, 10, 10.0)
    builder.add_surface([ring], "RoofSurface")
    builder.add_surface([ring], "RoofSurface")  # 完全重复
    feature = make_feature(
        "f1",
        {
            "b1": building_object("b1", ["b1-0"], {"b3_h_dak_max": 10.0}),
            "b1-0": part_object("b1-0", "b1", [builder.geometry()]),
        },
        builder.vertices,
    )
    page = write_page(tmp_path / "page.json", [feature])
    faces, report = extract_roof_faces_with_report([page], [make_building("b1", 10.0)])
    assert len(faces) == 1
    assert report["duplicate_faces"] == 1


def test_duplicate_across_parts_of_same_building_is_collapsed(tmp_path: Path):
    ring = rect_ring(0, 0, 10, 10, 10.0)
    first = PartBuilder().add_surface([ring], "RoofSurface")
    second = PartBuilder().add_surface([ring], "RoofSurface")
    vertices, geometries = merge_parts([first, second])
    feature = make_feature(
        "f1",
        {
            "b1": building_object("b1", ["b1-0", "b1-1"], {"b3_h_dak_max": 10.0}),
            "b1-0": part_object("b1-0", "b1", [geometries[0]]),
            "b1-1": part_object("b1-1", "b1", [geometries[1]]),
        },
        vertices,
    )
    page = write_page(tmp_path / "page.json", [feature])
    faces, report = extract_roof_faces_with_report([page], [make_building("b1", 10.0)])
    assert len(faces) == 1
    assert report["duplicate_faces"] == 1


def test_sloped_roof_tilt_is_computed_from_3d_vertices(tmp_path: Path):
    builder = PartBuilder()
    builder.add_surface([slope_ring(0, 0, 10, 10, 10.0, 11.0)], "RoofSurface")
    feature = make_feature(
        "f1",
        {
            "b1": building_object("b1", ["b1-0"], {"b3_h_dak_max": 11.0}),
            "b1-0": part_object("b1-0", "b1", [builder.geometry()]),
        },
        builder.vertices,
    )
    page = write_page(tmp_path / "page.json", [feature])
    faces, _ = extract_roof_faces_with_report([page], [make_building("b1", 11.0)])
    assert len(faces) == 1
    expected = math.degrees(math.atan2(1.0, 10.0))
    assert faces[0].tilt_deg == pytest.approx(expected, rel=1e-9)
    assert faces[0].normal[2] == pytest.approx(math.cos(math.radians(expected)), rel=1e-9)


def test_multi_part_building_keeps_parent_building_id(tmp_path: Path):
    low = PartBuilder().add_surface([rect_ring(0, 0, 10, 10, 6.0)], "RoofSurface")
    high = PartBuilder().add_surface([rect_ring(0, 0, 10, 10, 12.0)], "RoofSurface")
    vertices, geometries = merge_parts([low, high])
    feature = make_feature(
        "f1",
        {
            "b1": building_object("b1", ["b1-0", "b1-1"], {"b3_h_dak_max": 12.0}),
            "b1-0": part_object("b1-0", "b1", [geometries[0]]),
            "b1-1": part_object("b1-1", "b1", [geometries[1]]),
        },
        vertices,
    )
    page = write_page(tmp_path / "page.json", [feature])
    faces, report = extract_roof_faces_with_report([page], [make_building("b1", 12.0)])
    assert {face.building_id for face in faces} == {"b1"}
    assert sorted(round(max(v[2] for v in face.vertices_xyz_nap), 6) for face in faces) == [6.0, 12.0]
    assert report["building_part_objects"] == 2


def test_each_page_applies_its_own_transform(tmp_path: Path):
    """两页 scale/translate 不同；原始顶点是整数，期望坐标按各页 transform 还原。"""
    first = PartBuilder().add_surface([rect_ring(0, 0, 10000, 10000, 10000)], "RoofSurface")
    second = PartBuilder().add_surface([rect_ring(0, 0, 1000, 1000, 1000)], "RoofSurface")
    page_a = write_page(
        tmp_path / "a.json",
        [make_feature("fa", {"b1": building_object("b1", ["b1-0"]), "b1-0": part_object("b1-0", "b1", [first.geometry()])}, first.vertices)],
        scale=(0.001, 0.001, 0.001),
        translate=(1000.0, 2000.0, 5.0),
    )
    page_b = write_page(
        tmp_path / "b.json",
        [make_feature("fb", {"b2": building_object("b2", ["b2-0"]), "b2-0": part_object("b2-0", "b2", [second.geometry()])}, second.vertices)],
        scale=(0.01, 0.01, 0.01),
        translate=(10.0, 20.0, 1.0),
    )
    faces = extract_roof_faces(
        [page_a, page_b], [make_building("b1", 15.0), make_building("b2", 11.0)]
    )
    by_building = {face.building_id: face for face in faces}
    assert len(by_building) == 2
    polygon_a = polygon_from_rd(by_building["b1"].polygon_xy_rd)
    polygon_b = polygon_from_rd(by_building["b2"].polygon_xy_rd)
    assert polygon_a.bounds == pytest.approx((1000.0, 2000.0, 1010.0, 2010.0))
    assert polygon_b.bounds == pytest.approx((10.0, 20.0, 20.0, 30.0))
    assert max(v[2] for v in by_building["b1"].vertices_xyz_nap) == pytest.approx(15.0)
    assert max(v[2] for v in by_building["b2"].vertices_xyz_nap) == pytest.approx(11.0)


def test_vertex_indices_are_local_to_each_feature(tmp_path: Path):
    """两个 Feature 顶点数组不同，索引只能在本 Feature 内解释。"""
    first = PartBuilder().add_surface([rect_ring(0, 0, 10, 10, 10.0)], "RoofSurface")
    second = PartBuilder().add_surface([rect_ring(100, 100, 110, 110, 20.0)], "RoofSurface")
    page = write_page(
        tmp_path / "page.json",
        [
            make_feature(
                "fa",
                {"b1": building_object("b1", ["b1-0"]), "b1-0": part_object("b1-0", "b1", [first.geometry()])},
                first.vertices,
            ),
            make_feature(
                "fb",
                {"b2": building_object("b2", ["b2-0"]), "b2-0": part_object("b2-0", "b2", [second.geometry()])},
                second.vertices,
            ),
        ],
    )
    faces = extract_roof_faces([page], [make_building("b1", 10.0), make_building("b2", 20.0)])
    bounds = {face.building_id: polygon_from_rd(face.polygon_xy_rd).bounds for face in faces}
    assert bounds["b1"] == pytest.approx((0.0, 0.0, 10.0, 10.0))
    assert bounds["b2"] == pytest.approx((100.0, 100.0, 110.0, 110.0))


def test_unknown_building_is_reported_not_extracted(tmp_path: Path):
    page = _flat_page(tmp_path)
    faces, report = extract_roof_faces_with_report([page], [make_building("other", 10.0)])
    assert faces == []
    assert report["unresolved_buildings"] == ["b1", "b1-0"]


def test_building_is_resolved_by_source_feature_id(tmp_path: Path):
    page = _flat_page(tmp_path)
    building = make_building("case-b1", 10.0, source_feature_id="f1")
    faces, report = extract_roof_faces_with_report([page], [building])
    assert len(faces) == 1
    assert faces[0].building_id == "case-b1"
    assert report["unresolved_buildings"] == []


def test_part_without_target_lod_is_reported(tmp_path: Path):
    builder = PartBuilder().add_surface([rect_ring(0, 0, 10, 10, 10.0)], "RoofSurface")
    feature = make_feature(
        "f1",
        {
            "b1": building_object("b1", ["b1-0"]),
            "b1-0": part_object("b1-0", "b1", [builder.geometry(lod="1.3")]),
        },
        builder.vertices,
    )
    page = write_page(tmp_path / "page.json", [feature])
    faces, report = extract_roof_faces_with_report([page], [make_building("b1", 10.0)])
    assert faces == []
    assert report["parts_without_target_lod"] == 1


def test_extraction_is_deterministic_and_page_order_independent(tmp_path: Path):
    first = PartBuilder().add_surface([rect_ring(0, 0, 10, 10, 10.0)], "RoofSurface")
    second = PartBuilder().add_surface([rect_ring(50, 50, 60, 60, 12.0)], "RoofSurface")
    page_a = write_page(
        tmp_path / "a.json",
        [make_feature("fa", {"b1": building_object("b1", ["b1-0"]), "b1-0": part_object("b1-0", "b1", [first.geometry()])}, first.vertices)],
    )
    page_b = write_page(
        tmp_path / "b.json",
        [make_feature("fb", {"b2": building_object("b2", ["b2-0"]), "b2-0": part_object("b2-0", "b2", [second.geometry()])}, second.vertices)],
    )
    buildings = [make_building("b1", 10.0), make_building("b2", 12.0)]
    forward = extract_roof_faces([page_a, page_b], buildings)
    backward = extract_roof_faces([page_b, page_a], buildings)
    assert [face.roof_id for face in forward] == [face.roof_id for face in backward]
    assert forward == backward
