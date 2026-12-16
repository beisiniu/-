"""接收屋顶匹配：完整合格池、确定性选择、无接收点保留、与选中站点无关。

D2：接收池与候选池共用同一资格函数，必须传入 buildings 与 route_config；
缺失时接收池为空并在报告中说明原因（不静默跳过资格）。
"""

from __future__ import annotations

import pytest

from conftest import make_building, make_roof_face, rect_ring
from lowair.receivers.service import (
    RECEIVER_EVIDENCE_STATUS,
    match_receivers,
    match_receivers_with_report,
)
from lowair.roofs.service import reset_roof_area_hints, screen_sites, stratify_candidates
from lowair.schemas import DemandCell, ErrorCode, LowairError, RouteConfig


@pytest.fixture(autouse=True)
def _clean_hints():
    reset_roof_area_hints()
    yield
    reset_roof_area_hints()


def _roof(roof_id, building_id, x0, y0, size=20.0, z=10.0, tilt=None):
    return make_roof_face(roof_id, building_id, rect_ring(x0, y0, x0 + size, y0 + size, z), tilt_override=tilt)


def _cell(cell_id, x0, y0, size=100.0, population=100.0):
    return DemandCell(
        cell_id=cell_id,
        polygon_rd={
            "type": "Polygon",
            "coordinates": [[[x0, y0], [x0 + size, y0], [x0 + size, y0 + size], [x0, y0 + size]]],
        },
        year=2024,
        population_count=population,
        demand_weight=population,
    )


def _buildings_for(roofs):
    """由屋面构造满足“接近最高屋面”的父楼（roof_max = 屋面最高点）。"""
    heights = {}
    for face in roofs:
        z = max(float(point[2]) for point in face.vertices_xyz_nap)
        heights[face.building_id] = max(heights.get(face.building_id, z), z)
    return [make_building(building_id, z) for building_id, z in sorted(heights.items())]


def _match(cells, roofs, distance, route_config=None):
    return match_receivers(
        cells,
        roofs,
        distance,
        buildings=_buildings_for(roofs),
        route_config=route_config or RouteConfig(),
    )


def _match_report(cells, roofs, distance, route_config=None):
    return match_receivers_with_report(
        cells,
        roofs,
        distance,
        buildings=_buildings_for(roofs),
        route_config=route_config or RouteConfig(),
    )


def test_roof_inside_the_cell_wins_over_a_closer_outside_roof():
    inside = _roof("r-inside", "b1", 40, 40, size=20)
    outside = _roof("r-outside", "b2", 105, 40, size=20)  # 距离格代表点更近，但不在格内
    receivers, cells = _match([_cell("c1", 0, 0)], [outside, inside], 100.0)
    assert len(receivers) == 1
    assert receivers[0].roof_id == "r-inside"
    assert cells[0].receiver_id == receivers[0].receiver_id


def test_nearest_roof_within_distance_is_chosen():
    near = _roof("r-near", "b1", 130, 40, size=20)
    far = _roof("r-far", "b2", 190, 40, size=20)
    receivers, _ = _match([_cell("c1", 0, 0)], [far, near], 100.0)
    assert [receiver.roof_id for receiver in receivers] == ["r-near"]


def test_distance_boundary_is_inclusive():
    roof = _roof("r1", "b1", 100, 0, size=10)
    cell = _cell("c1", 0, 0, size=50)
    # 格代表点 (25,25)；屋面退界代表点约 (105,5)，距离需实测。
    receivers, cells, report = _match_report([cell], [roof], 1000.0)
    distance = report["cells"][0]["distance_m"]
    assert distance is not None
    exact = _match([cell], [roof], distance)
    assert exact[1][0].receiver_id is not None
    assert _match([cell], [roof], distance - 0.001)[1][0].receiver_id is None


def test_ties_are_broken_by_area_then_id():
    """格代表点 (50,50)；两个屋面关于它对称摆放，距离相同。"""
    large = make_roof_face("r-a", "b1", rect_ring(240, 40, 280, 60, 10.0))  # 面积大
    small = make_roof_face("r-b", "b2", rect_ring(-170, 45, -150, 55, 10.0))  # 面积小
    receivers, _, report = _match_report([_cell("c1", 0, 0)], [small, large], 300.0)
    distances = [item["distance_m"] for item in report["cells"]]
    assert distances[0] == pytest.approx(210.0)
    assert [receiver.roof_id for receiver in receivers] == ["r-a"]

    # 面积也相同则按 roof_id 决胜（确定性）。
    left = make_roof_face("r-z", "b1", rect_ring(240, 40, 260, 60, 10.0))
    right = make_roof_face("r-y", "b2", rect_ring(-160, 40, -140, 60, 10.0))
    receivers, _ = _match([_cell("c1", 0, 0)], [left, right], 300.0)
    assert [receiver.roof_id for receiver in receivers] == ["r-y"]


def test_ineligible_roofs_are_never_receivers():
    steep = _roof("r-steep", "b1", 40, 40, tilt=30.0)
    tiny = _roof("r-tiny", "b2", 45, 45, size=3)
    receivers, cells = _match([_cell("c1", 0, 0)], [steep, tiny], 100.0)
    assert receivers == []
    assert cells[0].receiver_id is None


def test_cells_without_receiver_are_retained():
    roof = _roof("r1", "b1", 0, 0)
    cells = [_cell("near", 0, 0), _cell("far", 5000, 5000, population=42.0)]
    receivers, updated = _match(cells, [roof], 100.0)
    assert len(updated) == 2
    assert [cell.cell_id for cell in updated] == ["near", "far"]
    assert updated[1].receiver_id is None
    assert updated[1].population_count == 42.0
    assert len(receivers) == 1


def test_several_cells_can_share_one_receiver():
    roof = _roof("r1", "b1", 0, 0, size=40)
    cells = [_cell("c1", 0, 0), _cell("c2", 30, 30)]
    receivers, updated = _match(cells, [roof], 100.0)
    assert len(receivers) == 1
    assert receivers[0].matched_cells == ["c1", "c2"]
    assert {cell.receiver_id for cell in updated} == {receivers[0].receiver_id}


def test_last_leg_proxy_is_the_maximum_over_shared_cells():
    roof = _roof("r1", "b1", 0, 0, size=20)
    cells = [_cell("c1", 0, 0), _cell("c2", 80, 80)]
    receivers, _, report = _match_report(cells, [roof], 200.0)
    distances = [item["distance_m"] for item in report["cells"]]
    assert receivers[0].last_leg_distance_m_proxy == pytest.approx(max(distances))
    assert all(value > 0 for value in distances)


def test_receiver_evidence_status_marks_assumed_facility():
    receivers, _ = _match([_cell("c1", 0, 0)], [_roof("r1", "b1", 0, 0)], 100.0)
    assert receivers[0].evidence_status == RECEIVER_EVIDENCE_STATUS
    assert receivers[0].receiver_id == "R-r1"


def test_matching_is_deterministic():
    roofs = [_roof(f"r{i}", f"b{i}", i * 60.0, 0, size=20) for i in range(6)]
    cells = [_cell(f"c{i}", i * 60.0, 0) for i in range(6)]
    first = _match(cells, roofs, 150.0)
    second = _match(cells, list(reversed(roofs)), 150.0)
    assert first == second


def test_receiver_mapping_does_not_depend_on_the_selected_site_set():
    """选中站点集合改变，接收映射不变（03 §3.3）。"""
    roofs = [
        _roof(f"r{i}", f"b{i}", (i % 4) * 120.0, (i // 4) * 120.0, size=20 + i)
        for i in range(8)
    ]
    buildings = _buildings_for(roofs)
    cells = [_cell(f"c{i}", (i % 4) * 120.0, (i // 4) * 120.0) for i in range(8)]

    receivers_pool, cells_pool = _match(cells, roofs, 100.0)

    sites = screen_sites(roofs, buildings, RouteConfig())
    small = stratify_candidates(sites, 2, [])
    large = stratify_candidates(sites, 8, [])
    forced = stratify_candidates(sites, 3, [large[-1].site_id])
    assert {site.site_id for site in small} != {site.site_id for site in large}
    assert {site.site_id for site in forced} != {site.site_id for site in large}

    # 匹配函数根本不接收站点集合：任何选中集合下结果都相同。
    assert _match(cells, roofs, 100.0) == (receivers_pool, cells_pool)

    # 反证：若从选中站点匹配，结果会随选中集合变化（说明本测试能抓住错误实现）。
    def naive_from_selected(selected):
        roofs_by_id = {face.roof_id: face for face in roofs}
        chosen = [roofs_by_id[site.roof_id] for site in selected]
        result = _match(cells, chosen, 100.0)
        return [cell.receiver_id for cell in result[1]]

    assert naive_from_selected(small) != [cell.receiver_id for cell in cells_pool]


def test_invalid_distance_raises():
    roof = _roof("r1", "b1", 0, 0)
    cell = _cell("c1", 0, 0)
    for value in (-1.0, float("nan"), float("inf")):
        with pytest.raises(LowairError) as excinfo:
            _match([cell], [roof], value)
        assert excinfo.value.code == ErrorCode.VALIDATION_ERROR


def test_unknown_population_cell_still_gets_a_receiver():
    cell = DemandCell(
        cell_id="c-unknown",
        polygon_rd={
            "type": "Polygon",
            "coordinates": [[[0, 0], [100, 0], [100, 100], [0, 100]]],
        },
        year=2024,
        population_count=None,
        unknown_fields=["population_count"],
        demand_weight=0.0,
    )
    receivers, updated = _match([cell], [_roof("r1", "b1", 10, 10)], 100.0)
    assert len(receivers) == 1
    assert updated[0].receiver_id == receivers[0].receiver_id
    assert updated[0].population_count is None
