"""在冻结证据（evidence/delft_500m_*.json，17 页真实 3DBAG 数据）上跑完整屋顶链路。

说明：Building/DemandCell 由本测试按 02 规范**就地重建**（LoD0 轮廓 + b3_h_dak_max），
因为角色 A 的案例包服务在本任务期间尚未提供；重建只用于核对计数，
不代表正式案例包的字段实现。

研究探针（evidence/verify_delft_chain.py）在“倾角≤5°、退界面积≥25 m²、
退界多边形完全落在 500 m 研究框内”规则下得到 157 个屋面；
本实现用 Newell 法向量算倾角，结果是它的超集，原因见 test_tilt_matches_source_attribute。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from shapely import make_valid
from shapely.geometry import Polygon, box, shape
from shapely.ops import unary_union

from lowair.receivers.service import match_receivers_with_report
from lowair.roofs.geometry import inset_polygon, polygon_from_rd
from lowair.roofs.service import (
    extract_roof_faces_with_report,
    reset_roof_area_hints,
    screen_sites_with_report,
    stratify_candidates_with_report,
)
from lowair.schemas import DemandCell, GeometryScreenStatus, PermissionStatus, RouteConfig
from lowair.sources.cityjson import iter_features, read_page

EVIDENCE = Path(__file__).resolve().parents[2] / "evidence"
PAGES = [EVIDENCE / "delft_500m_buildings.json"] + [
    EVIDENCE / f"delft_500m_page_{index:02d}.json" for index in range(1, 17)
]
POPULATION = EVIDENCE / "delft_500m_population.json"
BBOX = (84000.0, 446750.0, 84500.0, 447250.0)

pytestmark = pytest.mark.skipif(
    not all(path.exists() for path in PAGES),
    reason="cached 3DBAG evidence not available",
)


def _buildings_from_raw():
    records = {}
    for path in PAGES:
        page = read_page(path)
        for feature in iter_features(page):
            for object_id, city_object in feature.city_objects.items():
                if city_object.get("type") != "Building":
                    continue
                attributes = city_object.get("attributes", {})
                geometry = next(
                    (item for item in city_object.get("geometry", []) if str(item.get("lod")) == "0"),
                    None,
                )
                if geometry is None or attributes.get("b3_h_dak_max") is None:
                    continue
                parts = []
                for surface in geometry["boundaries"]:
                    rings = [feature.vertices[ring, :2].tolist() for ring in surface]
                    parts.append(make_valid(Polygon(rings[0], rings[1:])))
                footprint = unary_union(parts)
                if footprint.geom_type != "Polygon":
                    footprint = max(footprint.geoms, key=lambda part: part.area)
                records[object_id] = {
                    "building_id": object_id,
                    "footprint_rd": {
                        "type": "Polygon",
                        "coordinates": [
                            [[float(x), float(y)] for x, y in footprint.exterior.coords]
                        ],
                    },
                    "ground_nap_m": attributes.get("b3_h_maaiveld"),
                    "roof_max_nap_m": attributes.get("b3_h_dak_max"),
                    "source_year": attributes.get("b3_pw_datum"),
                    "source_feature_id": feature.feature_id,
                }
    from lowair.schemas import Building

    return [Building(**payload) for payload in records.values()]


def _cells_from_population():
    import numpy as np
    from pyproj import Transformer
    from shapely import transform as shapely_transform

    if not POPULATION.exists():
        return []
    data = json.loads(POPULATION.read_bytes())
    projector = Transformer.from_crs(4326, 28992, always_xy=True)

    def _project(coordinates):
        x, y = projector.transform(coordinates[:, 0], coordinates[:, 1])
        return np.column_stack([x, y])

    cells = []
    for feature in data["features"]:
        properties = feature["properties"]
        polygon = shapely_transform(shape(feature["geometry"]), _project)
        if polygon.geom_type != "Polygon":
            polygon = max(polygon.geoms, key=lambda part: part.area)
        value = properties.get("aantal_inwoners")
        known = value is not None and value >= 0
        cells.append(
            DemandCell(
                cell_id=str(properties["crs28992res100m"]),
                polygon_rd={
                    "type": "Polygon",
                    "coordinates": [[[float(x), float(y)] for x, y in polygon.exterior.coords]],
                },
                year=2024,
                population_count=float(value) if known else None,
                demand_weight=float(value) if known else 0.0,
            )
        )
    return cells


@pytest.fixture(scope="module")
def buildings():
    return _buildings_from_raw()


@pytest.fixture(scope="module")
def faces_and_report(buildings):
    reset_roof_area_hints()
    return extract_roof_faces_with_report(PAGES, buildings)


def test_every_roof_surface_is_extracted(faces_and_report):
    faces, report = faces_and_report
    assert report["pages"] == 17
    assert report["building_objects"] == 812
    assert report["building_part_objects"] == 813
    assert report["parts_without_target_lod"] == 0
    assert report["unresolved_buildings"] == []
    assert report["skipped"] == {}
    assert report["duplicate_faces"] == 0
    assert len(faces) == report["roof_surfaces"] == 3760
    assert all(face.source_geometry_lod == "2.2" for face in faces)
    assert all(0.0 <= face.tilt_deg <= 90.0 for face in faces)


def test_extraction_is_deterministic_on_real_data(faces_and_report, buildings):
    faces, _ = faces_and_report
    again, _ = extract_roof_faces_with_report(PAGES, buildings)
    assert [face.roof_id for face in again] == [face.roof_id for face in faces]


def test_geometric_eligible_pool_covers_the_research_probe(faces_and_report):
    faces, _ = faces_and_report
    eligible = [
        face for face in faces if face.tilt_deg <= 5.0 and face.usable_area_m2 >= 25.0
    ]
    assert len(eligible) == 206
    area = box(*BBOX)
    inside_bbox = [
        face
        for face in eligible
        if area.covers(inset_polygon(polygon_from_rd(face.polygon_xy_rd)))
    ]
    # 研究探针的 157 个面全部落在本集合内；探针用“首个非退化三角形”估倾角，
    # 对环首存在近共线三角形的面会误判为陡坡，因此比本实现少。
    assert len(inside_bbox) == 172
    assert len(inside_bbox) > 157


def test_tilt_matches_source_attribute(faces_and_report, buildings):
    """Newell 倾角与 3DBAG 自带的 b3_hellingshoek 一致（抽样核对）。"""
    faces, _ = faces_and_report
    attributes = {}
    for path in PAGES:
        page = read_page(path)
        for feature in iter_features(page):
            for object_id, city_object in feature.city_objects.items():
                if city_object.get("type") != "BuildingPart":
                    continue
                for geometry in city_object.get("geometry", []):
                    if str(geometry.get("lod")) != "2.2":
                        continue
                    semantics = geometry.get("semantics", {})
                    for shell_i, shell in enumerate(geometry["boundaries"]):
                        for face_i, _ in enumerate(shell):
                            index = semantics["values"][shell_i][face_i]
                            surface = semantics["surfaces"][index]
                            if surface.get("type") == "RoofSurface" and "b3_hellingshoek" in surface:
                                attributes[f"{object_id}-g2-s{shell_i}-f{face_i}"] = float(
                                    surface["b3_hellingshoek"]
                                )
    checked = 0
    for face in faces:
        expected = attributes.get(face.roof_id)
        if expected is None:
            continue
        # b3_hellingshoek 是 3DBAG 自己的平面拟合倾角，与 Newell 法向量相互独立，
        # 实测 3760 个面最大偏差约 0.10°。
        assert face.tilt_deg == pytest.approx(expected, abs=0.15)
        checked += 1
    assert checked == 3760


def test_screening_counts_and_reasons(faces_and_report, buildings):
    faces, _ = faces_and_report
    sites, building_reports = screen_sites_with_report(faces, buildings, RouteConfig())
    assert len(sites) == len(faces)
    passed = [site for site in sites if site.geometry_screen_status == GeometryScreenStatus.PASSED]
    assert len(passed) == 108
    assert len({site.building_id for site in passed}) == len(passed)  # 每栋至多一个
    assert all(site.permission_status == PermissionStatus.UNKNOWN for site in sites)
    assert all(site.rejection_reasons for site in sites if site not in passed)
    assert len(building_reports) == 812 - 108
    reasons = {report["reason"] for report in building_reports}
    assert reasons <= {"TILT_TOO_STEEP", "AREA_TOO_SMALL", "MISSING_HEIGHT", "NO_ROOF_FACE"}


def test_stratification_on_real_data(faces_and_report, buildings):
    faces, _ = faces_and_report
    sites, _ = screen_sites_with_report(faces, buildings, RouteConfig())
    selected, report = stratify_candidates_with_report(sites, 60, [], roof_faces=faces)
    assert len(selected) == 60
    assert report["area_source"] == "roof_faces"
    assert report["edge_m"] >= 100.0
    assert all(site.geometry_screen_status == GeometryScreenStatus.PASSED for site in selected)
    hint_based = stratify_candidates_with_report(sites, 60, [])
    assert [site.site_id for site in hint_based[0]] == [site.site_id for site in selected]


def test_receivers_keep_every_demand_cell(faces_and_report, buildings):
    faces, _ = faces_and_report
    cells = _cells_from_population()
    if not cells:
        pytest.skip("cached population evidence not available")
    receivers, updated, report = match_receivers_with_report(
        cells, faces, 100.0, buildings=buildings, route_config=RouteConfig()
    )
    assert len(updated) == len(cells)
    assert [cell.cell_id for cell in updated] == [cell.cell_id for cell in cells]
    # 本测试重建的 Building 不带 quality_flags；206 个几何面中 113 个通过
    # 父楼高度/接近最高屋面/出站净空资格（真实案例包 106，差异来自 5 个质量硬拒绝父楼）。
    assert report["eligible_roof_pool"] == 113
    assert report["funnel"] == {
        "semantic_roof_faces": 3760,
        "geometric_passed": 206,
        "building_qualified": 113,
    }
    assert report["qualification_checked"] is True
    assert len(receivers) >= 1
    assert all(receiver.last_leg_distance_m_proxy is not None for receiver in receivers)
    matched = {cell.receiver_id for cell in updated if cell.receiver_id is not None}
    assert matched == {receiver.receiver_id for receiver in receivers}
