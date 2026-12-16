"""D2 资格规则与 §7 固定点补位回归。

覆盖：
- QUALITY_INDICATOR_FALSE 硬拒绝（合成 + 真实 delft_500m_v1）；
- 软警告不拒绝但随筛选/候选/接收报告披露；
- 接收池与候选池共用同一资格函数：父楼缺高 / 低于最高屋面 / 净空不足均被拒；
- buildings / route_config 缺失时接收池为空并说明原因（不静默跳过资格）；
- stratify 固定点分组补位队列只排除实际已选 ID，不再漏点。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from conftest import make_building, make_roof_face, rect_ring
from lowair.receivers.service import match_receivers, match_receivers_with_report
from lowair.roofs.service import (
    REASON_CRUISE_CLEARANCE,
    REASON_MISSING_HEIGHT,
    REASON_NOT_NEAR_ROOF_MAX,
    REASON_QUALITY_FLAG_FALSE,
    SOFT_MISSING_GROUND,
    SOFT_NO_SOURCE_YEAR,
    SOFT_NODATA_PREFIX,
    SOFT_PW_ONVOLDOENDE,
    SOFT_QUALITY_INDICATOR_MISSING,
    build_screening_report,
    face_qualification_reasons,
    reset_roof_area_hints,
    screen_sites,
    screen_sites_with_report,
    stratify_candidates_with_report,
)
from lowair.schemas import DemandCell, GeometryScreenStatus, RouteConfig

ROOT = Path(__file__).resolve().parents[2]
CASE_ID = "delft_500m_v1"


@pytest.fixture(autouse=True)
def _clean_hints():
    reset_roof_area_hints()
    yield
    reset_roof_area_hints()


def _building(building_id: str, roof_max: float | None, flags=()):
    base = make_building(building_id, roof_max)
    return base.model_copy(update={"quality_flags": list(flags)}) if flags else base


def _face(roof_id: str, building_id: str, x0: float = 0.0, y0: float = 0.0, z: float = 10.0):
    return make_roof_face(roof_id, building_id, rect_ring(x0, y0, x0 + 20.0, y0 + 20.0, z))


def _cell(cell_id: str = "c1", size: float = 100.0, population: float = 100.0):
    return DemandCell(
        cell_id=cell_id,
        polygon_rd={
            "type": "Polygon",
            "coordinates": [[[0.0, 0.0], [size, 0.0], [size, size], [0.0, size]]],
        },
        year=2024,
        population_count=population,
        demand_weight=population,
    )


def test_quality_indicator_false_is_hard_rejected_and_soft_warnings_are_disclosed():
    config = RouteConfig()
    false_building = _building(
        "b-false", 10.0, [REASON_QUALITY_FLAG_FALSE, "NODATA_FRACTIE_AHN3"]
    )
    face = _face("r-false", "b-false")
    hard, soft = face_qualification_reasons(face, false_building, config)
    assert REASON_QUALITY_FLAG_FALSE in hard
    assert soft == ["NODATA_FRACTIE_AHN3"]

    sites, building_reports = screen_sites_with_report([face], [false_building], config)
    assert sites[0].geometry_screen_status == GeometryScreenStatus.REJECTED
    assert REASON_QUALITY_FLAG_FALSE in sites[0].rejection_reasons
    assert building_reports[0]["reason"] == REASON_QUALITY_FLAG_FALSE
    assert building_reports[0]["soft_warnings"] == ["NODATA_FRACTIE_AHN3"]

    # 软警告（非 false）不拒绝，只随报告披露。
    soft_flags = [
        SOFT_QUALITY_INDICATOR_MISSING,
        SOFT_NODATA_PREFIX + "AHN4",
        SOFT_PW_ONVOLDOENDE,
        SOFT_NO_SOURCE_YEAR,
        SOFT_MISSING_GROUND,
    ]
    soft_building = _building("b-soft", 10.0, soft_flags)
    soft_face = _face("r-soft", "b-soft")
    hard_soft, warnings = face_qualification_reasons(soft_face, soft_building, config)
    assert hard_soft == []
    assert warnings == soft_flags
    sites = screen_sites([soft_face], [soft_building], config)
    assert sites[0].geometry_screen_status == GeometryScreenStatus.PASSED

    report = build_screening_report(
        [soft_face], [soft_building], config, sites=sites, candidates=sites
    )
    assert report["funnel"] == {
        "semantic_roof_faces": 1,
        "geometric_passed": 1,
        "qualified": 1,
        "one_per_building": 1,
        "stratified_candidates": 1,
    }
    assert report["soft_warning_counts"] == {flag: 1 for flag in soft_flags}
    assert report["candidate_soft_warnings"] == {"r-soft": soft_flags}


def test_receiver_pool_shares_qualification_rules_and_reports_rejections():
    config = RouteConfig()
    soft_flags = ["NODATA_FRACTIE_AHN3", SOFT_PW_ONVOLDOENDE]
    roofs = [
        _face("r-good", "b-good", 0, 0, z=10.0),
        _face("r-false", "b-false", 30, 0, z=10.0),
        _face("r-low", "b-low", 0, 30, z=5.0),
        _face("r-high", "b-high", 30, 30, z=36.0),
        _face("r-missing", "b-missing", 0, 60, z=5.0),
    ]
    buildings = [
        _building("b-good", 10.0, soft_flags),
        _building("b-false", 10.0, [REASON_QUALITY_FLAG_FALSE, "NODATA_FRACTIE_AHN4"]),
        _building("b-low", 20.0),
        _building("b-high", 36.0),
        _building("b-missing", None),
    ]
    cells = [_cell()]
    receivers, updated, report = match_receivers_with_report(
        cells, roofs, 100.0, buildings=buildings, route_config=config
    )
    assert [receiver.roof_id for receiver in receivers] == ["r-good"]
    assert updated[0].receiver_id == "R-r-good"
    assert report["eligible_roof_pool"] == 1
    assert report["funnel"] == {
        "semantic_roof_faces": 5,
        "geometric_passed": 5,
        "building_qualified": 1,
    }
    assert report["rejected_by_reason"] == {
        REASON_CRUISE_CLEARANCE: 1,
        REASON_MISSING_HEIGHT: 1,
        REASON_NOT_NEAR_ROOF_MAX: 1,
        REASON_QUALITY_FLAG_FALSE: 1,
    }
    assert report["soft_warning_counts"] == {"NODATA_FRACTIE_AHN3": 1, "NODATA_FRACTIE_AHN4": 1, SOFT_PW_ONVOLDOENDE: 1}
    assert report["eligible_roof_soft_warnings"] == {"r-good": soft_flags}
    assert report["qualification_checked"] is True
    assert report["qualification_missing"] == []
    assert report["pool_unavailable_reason"] is None
    # 2-arg 兼容签名同样生效。
    assert match_receivers(cells, roofs, 100.0, buildings=buildings, route_config=config)[0] == receivers


def test_missing_buildings_or_route_config_leaves_receiver_pool_empty_with_reason():
    roofs = [_face("r1", "b1")]
    cells = [_cell()]
    receivers, updated, report = match_receivers_with_report(cells, roofs, 100.0)
    assert receivers == []
    assert updated[0].receiver_id is None
    assert report["eligible_roof_pool"] == 0
    assert report["qualification_checked"] is False
    assert report["qualification_missing"] == ["buildings", "route_config"]
    assert report["pool_unavailable_reason"]
    assert report["funnel"]["semantic_roof_faces"] == 1
    assert report["funnel"]["geometric_passed"] == 1
    assert report["funnel"]["building_qualified"] == 0

    partial, _, partial_report = match_receivers_with_report(
        cells, roofs, 100.0, buildings=[_building("b1", 10.0)]
    )
    assert partial == []
    assert partial_report["qualification_missing"] == ["route_config"]
    assert partial_report["eligible_roof_pool"] == 0

    default_receivers, default_cells = match_receivers(cells, roofs, 100.0)
    assert default_receivers == []
    assert default_cells[0].receiver_id is None


def test_stratify_forced_group_keeps_first_remaining_site_for_rotation_fill():
    """§7：固定点所在组的最佳剩余点不能被 `[1:]` 统一跳过。"""
    faces = [
        _face("r-forced", "b-forced", 0, 0, z=10.0),      # 组 (0,0)，固定点
        _face("r-a", "b-a", 40, 0, z=10.0),               # 组 (0,0)，组内剩余最大
        _face("r-b", "b-b", 400, 400, z=10.0),            # 组 (4,4)，无固定点
    ]
    buildings = [
        _building("b-forced", 10.0),
        _building("b-a", 10.0),
        _building("b-b", 10.0),
    ]
    sites = screen_sites(faces, buildings, RouteConfig())
    passed = [site for site in sites if site.geometry_screen_status == GeometryScreenStatus.PASSED]
    assert len(passed) == 3
    selected, report = stratify_candidates_with_report(sites, 3, ["S-r-forced"])
    assert len(selected) == 3
    assert {site.roof_id for site in selected} == {"r-forced", "r-a", "r-b"}
    assert report["filled_by_rotation"] == 1


@pytest.mark.skipif(
    not (ROOT / "data" / "case_bundles" / CASE_ID / "manifest.json").is_file(),
    reason="delft_500m_v1 bundle not prepared",
)
def test_real_delft_quality_false_never_enters_candidates_or_receivers():
    from lowair.case_bundles.service import (
        load_buildings,
        load_cells,
        raw_cityjson_paths,
    )
    from lowair.presets import DEFAULT_ROUTE_CONFIG
    from lowair.roofs.service import (
        extract_roof_faces,
        screen_sites,
        stratify_candidates,
    )

    buildings = load_buildings(CASE_ID)
    lookup = {building.building_id: building for building in buildings}
    bad_buildings = {
        building.building_id
        for building in buildings
        if REASON_QUALITY_FLAG_FALSE in building.quality_flags
    }
    assert len(bad_buildings) == 20

    faces = extract_roof_faces(raw_cityjson_paths(CASE_ID), buildings)
    sites, building_reports = screen_sites_with_report(faces, buildings, DEFAULT_ROUTE_CONFIG)
    passed = [
        site for site in sites if site.geometry_screen_status == GeometryScreenStatus.PASSED
    ]
    assert len(passed) == 103
    assert not ({site.building_id for site in passed} & bad_buildings)
    assert all(
        REASON_QUALITY_FLAG_FALSE not in site.rejection_reasons
        for site in passed
    )
    # 每个质量 false 父楼的屋面都被硬拒绝，且不是静默丢弃。
    for face in faces:
        if face.building_id in bad_buildings:
            hard, _ = face_qualification_reasons(
                face, lookup[face.building_id], DEFAULT_ROUTE_CONFIG
            )
            assert REASON_QUALITY_FLAG_FALSE in hard
    quality_reports = [
        report for report in building_reports if report["reason"] == REASON_QUALITY_FLAG_FALSE
    ]
    assert len(quality_reports) == 20

    candidates = stratify_candidates(passed, 60, [])
    assert len(candidates) == 60
    assert not ({site.building_id for site in candidates} & bad_buildings)

    cells = load_cells(CASE_ID)
    receivers, updated, receiver_report = match_receivers_with_report(
        cells, faces, 100.0, buildings=buildings, route_config=DEFAULT_ROUTE_CONFIG
    )
    assert len(updated) == len(cells)
    assert len(receivers) == 29
    assert not ({receiver.building_id for receiver in receivers} & bad_buildings)
    assert receiver_report["eligible_roof_pool"] == 106
    assert receiver_report["funnel"] == {
        "semantic_roof_faces": 3760,
        "geometric_passed": 206,
        "building_qualified": 106,
    }
    assert receiver_report["rejected_by_reason"][REASON_QUALITY_FLAG_FALSE] > 0
    assert receiver_report["qualification_checked"] is True

    screening = build_screening_report(
        faces,
        buildings,
        DEFAULT_ROUTE_CONFIG,
        sites=sites,
        candidates=candidates,
    )
    assert screening["funnel"] == {
        "semantic_roof_faces": 3760,
        "geometric_passed": 206,
        "qualified": 106,
        "one_per_building": 103,
        "stratified_candidates": 60,
    }
    assert screening["reason_counts"][REASON_QUALITY_FLAG_FALSE] == 386
    assert len(screening["rejected_buildings"]) == 709
    assert screening["soft_warning_counts"].get("NODATA_FRACTIE_AHN3", 0) > 0
    assert screening["candidate_soft_warnings"]
    assert set(screening["candidate_soft_warnings"]) <= {site.roof_id for site in candidates}
