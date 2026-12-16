"""建筑标准化测试：逐页 transform、Building/Part 计数、去重、缺高度、边界外扩。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from shapely.geometry import box

from lowair.normalize.buildings import (
    FLAG_MISSING_HEIGHT,
    normalize_buildings,
    normalize_buildings_detailed,
)
from lowair.schemas.common import ErrorCode, LowairError
from lowair.sources import cityjson

from .conftest import BBOX_RD, make_feature, make_page_data, square_building, write_page

SQUARE_VERTICES = [[0, 0, 0], [1000, 0, 0], [1000, 1000, 0], [0, 1000, 0]]


def test_cached_sample_counts_match_the_probe(cached_pages):
    result = normalize_buildings_detailed(cached_pages, BBOX_RD, margin_m=30.0)

    assert result.page_count == 17
    assert result.city_object_count == 1625
    assert result.building_object_count == 812
    assert result.building_part_object_count == 813
    assert result.unique_building_id_count == 812
    assert len(result.buildings) == 812
    assert result.inside_bbox_count == 812
    assert result.margin_count == 0
    assert result.duplicate_building_count == 0
    assert result.rejected_count == 0


def test_buildings_are_sorted_and_unique(cached_pages):
    buildings = normalize_buildings(cached_pages, BBOX_RD, margin_m=30.0)
    ids = [building.building_id for building in buildings]
    assert ids == sorted(ids)
    assert len(set(ids)) == len(ids)


def test_building_parts_are_never_counted_as_buildings():
    feature = make_feature(
        "F1",
        vertices=SQUARE_VERTICES,
        buildings={"B1": square_building(children=["B1-0", "B1-1"])},
        parts={
            "B1-0": {"geometry": [{"lod": "2.2", "type": "Solid", "boundaries": []}], "parents": ["B1"]},
            "B1-1": {"geometry": [{"lod": "2.2", "type": "Solid", "boundaries": []}], "parents": ["B1"]},
        },
    )
    page = cityjson.page_from_data(make_page_data(scale=[0.001] * 3, translate=[84000.0, 446800.0, 0.0], features=[feature]))
    result = normalize_buildings_detailed([page], BBOX_RD)

    assert result.city_object_count == 3
    assert result.building_object_count == 1
    assert result.building_part_object_count == 2
    assert len(result.buildings) == 1
    assert result.buildings[0].building_id == "B1"
    assert result.sources["B1"].child_ids == ("B1-0", "B1-1")


def test_each_page_transform_is_applied_to_its_own_vertices():
    page_a = cityjson.page_from_data(
        make_page_data(
            scale=[0.001, 0.001, 0.001],
            translate=[84000.0, 446800.0, 0.0],
            features=[make_feature("FA", vertices=SQUARE_VERTICES, buildings={"BA": square_building()})],
        )
    )
    page_b = cityjson.page_from_data(
        make_page_data(
            scale=[0.01, 0.01, 0.01],
            translate=[84100.0, 446900.0, 0.0],
            features=[make_feature("FB", vertices=SQUARE_VERTICES, buildings={"BB": square_building()})],
        )
    )
    result = normalize_buildings_detailed([page_a, page_b], BBOX_RD)
    footprints = {building.building_id: building.footprint_rd.coordinates[0] for building in result.buildings}

    # 页 A：1000 × 0.001 = 1 m 边长，起点 (84000, 446800)
    assert footprints["BA"][0] == pytest.approx([84000.0, 446800.0])
    assert footprints["BA"][2] == pytest.approx([84001.0, 446801.0])
    # 页 B：1000 × 0.01 = 10 m 边长，起点 (84100, 446900)；绝不能用页 A 的 transform
    assert footprints["BB"][0] == pytest.approx([84100.0, 446900.0])
    assert footprints["BB"][2] == pytest.approx([84110.0, 446910.0])


def test_duplicate_building_ids_across_pages_are_deduplicated():
    feature = make_feature("F1", vertices=SQUARE_VERTICES, buildings={"B1": square_building()})
    page_a = cityjson.page_from_data(make_page_data(scale=[0.001] * 3, translate=[84000.0, 446800.0, 0.0], features=[feature]))
    page_b = cityjson.page_from_data(make_page_data(scale=[0.001] * 3, translate=[84000.0, 446800.0, 0.0], features=[feature]))
    result = normalize_buildings_detailed([page_a, page_b], BBOX_RD)

    assert len(result.buildings) == 1
    assert result.duplicate_building_count == 1
    assert result.unique_building_id_count == 1


def test_missing_height_buildings_are_kept_and_flagged():
    feature = make_feature(
        "F1",
        vertices=SQUARE_VERTICES,
        buildings={"B1": square_building(attributes={"b3_h_dak_max": None, "b3_h_maaiveld": 0.5, "b3_pw_datum": 2020})},
    )
    page = cityjson.page_from_data(make_page_data(scale=[0.001] * 3, translate=[84000.0, 446800.0, 0.0], features=[feature]))
    result = normalize_buildings_detailed([page], BBOX_RD)

    assert len(result.buildings) == 1
    building = result.buildings[0]
    assert building.roof_max_nap_m is None
    assert FLAG_MISSING_HEIGHT in building.quality_flags
    assert result.missing_height_count == 1


def test_margin_buildings_are_included_and_reported_separately():
    inside = make_feature("F1", vertices=SQUARE_VERTICES, buildings={"BIN": square_building()})
    margin = make_feature("F2", vertices=SQUARE_VERTICES, buildings={"BMARGIN": square_building()})
    outside = make_feature("F3", vertices=SQUARE_VERTICES, buildings={"BOUT": square_building()})
    # bbox 最小角 (84000, 446750)；margin 建筑放在 x=83980（外扩 30 m 内），outside 放在 x=83800
    page = cityjson.page_from_data(
        make_page_data(
            scale=[0.001] * 3,
            translate=[84000.0, 446800.0, 0.0],
            features=[inside],
        )
    )
    page_margin = cityjson.page_from_data(
        make_page_data(scale=[0.001] * 3, translate=[83980.0, 446800.0, 0.0], features=[margin])
    )
    page_outside = cityjson.page_from_data(
        make_page_data(scale=[0.001] * 3, translate=[83800.0, 446800.0, 0.0], features=[outside])
    )
    result = normalize_buildings_detailed([page, page_margin, page_outside], BBOX_RD, margin_m=30.0)

    ids = {building.building_id for building in result.buildings}
    assert ids == {"BIN", "BMARGIN"}
    assert result.inside_bbox_count == 1
    assert result.margin_count == 1
    assert result.outside_count == 1


def test_building_without_lod0_is_rejected_with_reason():
    feature = make_feature(
        "F1",
        vertices=SQUARE_VERTICES,
        buildings={"B1": {"attributes": {"b3_h_dak_max": 10.0}, "geometry": [{"lod": "1.2", "type": "Solid", "boundaries": []}]}},
    )
    page = cityjson.page_from_data(make_page_data(scale=[0.001] * 3, translate=[84000.0, 446800.0, 0.0], features=[feature]))
    result = normalize_buildings_detailed([page], BBOX_RD)

    assert result.buildings == []
    assert result.rejected_count == 1
    assert result.rejected[0]["reason"] == "missing_lod0_footprint"


def test_footprint_with_hole_is_preserved():
    vertices = [[0, 0, 0], [4000, 0, 0], [4000, 4000, 0], [0, 4000, 0], [1000, 1000, 0], [3000, 1000, 0], [3000, 3000, 0], [1000, 3000, 0]]
    feature = make_feature(
        "F1",
        vertices=vertices,
        buildings={
            "B1": {
                "attributes": {"b3_h_dak_max": 10.0, "b3_h_maaiveld": 0.0, "b3_pw_datum": 2023},
                "geometry": [{"lod": "0", "type": "MultiSurface", "boundaries": [[[0, 1, 2, 3], [4, 5, 6, 7]]]}],
            }
        },
    )
    page = cityjson.page_from_data(make_page_data(scale=[0.001] * 3, translate=[84000.0, 446800.0, 0.0], features=[feature]))
    result = normalize_buildings_detailed([page], BBOX_RD)

    footprint = result.buildings[0].footprint_rd
    assert footprint.type == "Polygon"
    assert len(footprint.coordinates) == 2  # 外环 + 内环
    assert pytest.approx(16.0 - 4.0, abs=1e-9) == _area(footprint.coordinates)


def _area(rings) -> float:
    from shapely.geometry import Polygon

    return Polygon(rings[0], rings[1:]).area


def test_empty_page_list_raises_partial_data():
    with pytest.raises(LowairError) as error:
        normalize_buildings_detailed([], BBOX_RD)
    assert error.value.code == ErrorCode.PARTIAL_DATA


def test_pages_read_from_disk_use_their_own_transform(tmp_path: Path):
    data = make_page_data(
        scale=[0.001] * 3,
        translate=[84000.0, 446800.0, 0.0],
        features=[make_feature("F1", vertices=SQUARE_VERTICES, buildings={"B1": square_building()})],
    )
    path = write_page(tmp_path / "page.json", data)
    page = cityjson.read_page(path)
    result = normalize_buildings_detailed([page], BBOX_RD)
    assert result.buildings[0].footprint_rd.coordinates[0][0] == pytest.approx([84000.0, 446800.0])
    assert json.loads(path.read_text(encoding="utf-8"))["metadata"]["transform"]["translate"][0] == 84000.0


def test_bbox_must_have_four_values(cached_pages):
    with pytest.raises(LowairError) as error:
        normalize_buildings_detailed(cached_pages, [84000.0, 446750.0])
    assert error.value.code == ErrorCode.VALIDATION_ERROR


def test_margin_box_is_the_documented_expansion():
    expanded = box(BBOX_RD[0] - 30.0, BBOX_RD[1] - 30.0, BBOX_RD[2] + 30.0, BBOX_RD[3] + 30.0)
    assert expanded.bounds == (83970.0, 446720.0, 84530.0, 447280.0)
