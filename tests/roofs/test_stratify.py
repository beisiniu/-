"""候选空间分层：名额上限、确定性、固定点配额与超限报错。"""

from __future__ import annotations

import pytest

from conftest import make_building, make_roof_face, rect_ring
from lowair.roofs.service import (
    STRATIFY_INITIAL_EDGE_M,
    reset_roof_area_hints,
    screen_sites,
    stratify_candidates,
    stratify_candidates_with_report,
)
from lowair.schemas import ErrorCode, GeometryScreenStatus, LowairError, RouteConfig


@pytest.fixture(autouse=True)
def _clean_hints():
    reset_roof_area_hints()
    yield
    reset_roof_area_hints()


def _sites(roofs):
    """roofs: [(roof_id, building_id, x0, y0, size, z)] → 筛选后的 Site 列表。"""
    faces = []
    buildings = []
    for roof_id, building_id, x0, y0, size, z in roofs:
        faces.append(
            make_roof_face(roof_id, building_id, rect_ring(x0, y0, x0 + size, y0 + size, z))
        )
        buildings.append(make_building(building_id, z))
    return screen_sites(faces, buildings, RouteConfig())


def _passed(sites):
    return [site for site in sites if site.geometry_screen_status == GeometryScreenStatus.PASSED]


def test_cap_is_respected_and_largest_per_cell_wins():
    # 同一 100 m 格内两块屋面：大的胜出。
    sites = _sites(
        [
            ("r-small", "b-small", 0, 0, 8, 10),
            ("r-large", "b-large", 10, 10, 30, 10),
            ("r-far", "b-far", 400, 400, 12, 10),
        ]
    )
    selected, report = stratify_candidates_with_report(sites, 2, [])
    assert len(selected) == 2
    assert {site.roof_id for site in selected} == {"r-large", "r-far"}
    assert report["edge_m"] == STRATIFY_INITIAL_EDGE_M
    assert report["area_source"] == "process_hints"


def test_edge_length_grows_until_groups_fit_the_cap():
    roofs = [
        (f"r{i}", f"b{i}", (i % 5) * 200.0, (i // 5) * 200.0, 10, 10) for i in range(25)
    ]
    sites = _sites(roofs)
    selected, report = stratify_candidates_with_report(sites, 5, [])
    assert len(selected) == 5
    assert report["edge_m"] > STRATIFY_INITIAL_EDGE_M
    assert report["group_count"] <= 5


def test_remaining_slots_are_filled_by_fixed_rotation():
    roofs = [(f"r{i}", f"b{i}", (i % 5) * 200.0, (i // 5) * 200.0, 10, 10) for i in range(10)]
    sites = _sites(roofs)
    selected, report = stratify_candidates_with_report(sites, 8, [])
    assert len(selected) == 8
    assert report["filled_by_rotation"] > 0
    # 轮转结果确定：重复调用一致。
    again = stratify_candidates(sites, 8, [])
    assert [site.site_id for site in again] == [site.site_id for site in selected]


def test_stratification_is_deterministic_and_order_independent():
    roofs = [(f"r{i}", f"b{i}", (i % 4) * 150.0, (i // 4) * 150.0, 10 + i, 10) for i in range(12)]
    sites = _sites(roofs)
    first = stratify_candidates(sites, 6, [])
    second = stratify_candidates(list(reversed(sites)), 6, [])
    assert [site.site_id for site in first] == [site.site_id for site in second]


def test_cap_zero_returns_nothing():
    sites = _sites([("r1", "b1", 0, 0, 10, 10)])
    assert stratify_candidates(sites, 0, []) == []


def test_forced_sites_consume_quota():
    sites = _sites(
        [
            ("r1", "b1", 0, 0, 10, 10),
            ("r2", "b2", 300, 0, 10, 10),
            ("r3", "b3", 600, 0, 10, 10),
        ]
    )
    forced = _passed(sites)[2].site_id
    selected = stratify_candidates(sites, 2, [forced])
    assert len(selected) == 2
    assert forced in {site.site_id for site in selected}


def test_forced_sites_beyond_cap_raise_validation_error():
    sites = _sites([("r1", "b1", 0, 0, 10, 10), ("r2", "b2", 300, 0, 10, 10)])
    passed = _passed(sites)
    with pytest.raises(LowairError) as excinfo:
        stratify_candidates(sites, 1, [passed[0].site_id, passed[1].site_id])
    assert excinfo.value.code == ErrorCode.VALIDATION_ERROR
    assert excinfo.value.details["forced"] == 2


def test_unknown_or_rejected_forced_site_raises():
    sites = _sites([("r1", "b1", 0, 0, 10, 10)])
    with pytest.raises(LowairError) as excinfo:
        stratify_candidates(sites, 5, ["S-does-not-exist"])
    assert excinfo.value.code == ErrorCode.VALIDATION_ERROR
    rejected = [site for site in sites if site.geometry_screen_status == GeometryScreenStatus.REJECTED]
    assert rejected == []
    steep = screen_sites(
        [make_roof_face("r-steep", "b1", rect_ring(0, 0, 20, 20, 10.0), tilt_override=40.0)],
        [make_building("b1", 10.0)],
        RouteConfig(),
    )
    with pytest.raises(LowairError):
        stratify_candidates(steep, 5, ["S-r-steep"])


def test_rejected_sites_are_never_selected():
    faces = [
        make_roof_face("r-ok", "b1", rect_ring(0, 0, 20, 20, 10.0)),
        make_roof_face("r-steep", "b2", rect_ring(40, 0, 60, 20, 10.0), tilt_override=40.0),
    ]
    sites = screen_sites(faces, [make_building("b1", 10.0), make_building("b2", 10.0)], RouteConfig())
    selected = stratify_candidates(sites, 10, [])
    assert [site.roof_id for site in selected] == ["r-ok"]


def test_negative_cap_raises():
    sites = _sites([("r1", "b1", 0, 0, 10, 10)])
    with pytest.raises(LowairError) as excinfo:
        stratify_candidates(sites, -1, [])
    assert excinfo.value.code == ErrorCode.VALIDATION_ERROR


def test_explicit_roof_faces_override_process_hints():
    roofs = [("r1", "b1", 0, 0, 10, 10), ("r2", "b2", 10, 10, 20, 10)]
    sites = _sites(roofs)
    faces = [
        make_roof_face("r1", "b1", rect_ring(0, 0, 10, 10, 10.0)),
        make_roof_face("r2", "b2", rect_ring(10, 10, 30, 30, 10.0)),
    ]
    selected, report = stratify_candidates_with_report(sites, 1, [], roof_faces=faces)
    assert report["area_source"] == "roof_faces"
    assert [site.roof_id for site in selected] == ["r2"]


def test_selected_sites_are_returned_sorted_by_id():
    roofs = [(f"r{i}", f"b{i}", (i % 3) * 300.0, (i // 3) * 300.0, 12, 10) for i in range(9)]
    sites = _sites(roofs)
    selected = stratify_candidates(sites, 9, [])
    assert [site.site_id for site in selected] == sorted(site.site_id for site in selected)
