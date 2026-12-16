"""站点几何筛选：边界条件、逐面拒绝原因、同楼唯一候选、建筑级原因。"""

from __future__ import annotations

import pytest
from shapely.geometry import Point

from conftest import make_building, make_roof_face, rect_ring
from lowair.roofs.geometry import inset_polygon, polygon_from_rd
from lowair.roofs.service import (
    REASON_AREA_TOO_SMALL,
    REASON_CRUISE_CLEARANCE,
    REASON_MISSING_HEIGHT,
    REASON_NOT_NEAR_ROOF_MAX,
    REASON_NO_ROOF_FACE,
    REASON_SUPERSEDED,
    REASON_TILT_TOO_STEEP,
    REASON_UNKNOWN_BUILDING,
    reset_roof_area_hints,
    screen_sites,
    screen_sites_with_report,
)
from lowair.schemas import GeometryScreenStatus, PermissionStatus, RouteConfig


@pytest.fixture(autouse=True)
def _clean_hints():
    reset_roof_area_hints()
    yield
    reset_roof_area_hints()


def _flat(roof_id: str, building_id: str, x0: float, y0: float, x1: float, y1: float, z: float = 10.0, tilt: float | None = None):
    return make_roof_face(roof_id, building_id, rect_ring(x0, y0, x1, y1, z), tilt_override=tilt)


def _status(sites, roof_id):
    return next(site for site in sites if site.roof_id == roof_id)


def test_tilt_boundary_is_inclusive(tmp_path):
    building = make_building("b1", 10.0)
    faces = [
        _flat("r-ok", "b1", 0, 0, 20, 20, tilt=5.0),
        _flat("r-bad", "b1", 40, 0, 60, 20, tilt=5.0001),
    ]
    sites = screen_sites(faces, [building], RouteConfig())
    assert _status(sites, "r-ok").geometry_screen_status == GeometryScreenStatus.PASSED
    bad = _status(sites, "r-bad")
    assert bad.geometry_screen_status == GeometryScreenStatus.REJECTED
    assert REASON_TILT_TOO_STEEP in bad.rejection_reasons


def test_inset_area_boundary_is_inclusive():
    """7 m × 7 m 屋面退界 1 m 后恰为 25 m²，边界值通过。"""
    building = make_building("b1", 10.0)
    faces = [
        _flat("r-25", "b1", 0, 0, 7, 7),
        _flat("r-small", "b1", 40, 0, 46.98, 6.98),
    ]
    sites = screen_sites(faces, [building], RouteConfig())
    assert faces[0].usable_area_m2 == pytest.approx(25.0, abs=1e-9)
    assert _status(sites, "r-25").geometry_screen_status == GeometryScreenStatus.PASSED
    assert REASON_AREA_TOO_SMALL in _status(sites, "r-small").rejection_reasons


def test_near_roof_max_rule_keeps_only_top_faces():
    building = make_building("b1", 20.0)
    faces = [
        _flat("r-top", "b1", 0, 0, 20, 20, z=19.0),
        _flat("r-low", "b1", 40, 0, 60, 20, z=18.99),
    ]
    sites = screen_sites(faces, [building], RouteConfig())
    assert _status(sites, "r-top").geometry_screen_status == GeometryScreenStatus.PASSED
    assert REASON_NOT_NEAR_ROOF_MAX in _status(sites, "r-low").rejection_reasons


def test_missing_building_height_rejects_face_and_building():
    faces = [_flat("r1", "b1", 0, 0, 20, 20)]
    sites, reports = screen_sites_with_report(faces, [make_building("b1", None)], RouteConfig())
    assert sites[0].geometry_screen_status == GeometryScreenStatus.REJECTED
    assert REASON_MISSING_HEIGHT in sites[0].rejection_reasons
    assert reports[0]["reason"] == REASON_MISSING_HEIGHT


def test_face_of_unknown_building_is_rejected():
    faces = [_flat("r1", "ghost", 0, 0, 20, 20)]
    sites, reports = screen_sites_with_report(faces, [make_building("b1", 10.0)], RouteConfig())
    assert REASON_UNKNOWN_BUILDING in sites[0].rejection_reasons
    assert {report["building_id"] for report in reports} == {"b1", "ghost"}


def test_cruise_clearance_boundary_rejects_departure_point():
    building = make_building("b1", 35.0)
    faces = [
        _flat("r-high", "b1", 0, 0, 20, 20, z=35.0),
        _flat("r-low", "b1", 40, 0, 60, 20, z=34.99),
    ]
    sites = screen_sites(faces, [building], RouteConfig())
    assert REASON_CRUISE_CLEARANCE in _status(sites, "r-high").rejection_reasons
    assert _status(sites, "r-low").geometry_screen_status == GeometryScreenStatus.PASSED


def test_route_config_is_honoured_for_clearance():
    building = make_building("b1", 36.0)
    faces = [_flat("r1", "b1", 0, 0, 20, 20, z=35.0)]
    relaxed = RouteConfig(cruise_nap_m=60.0, vertical_clearance_m=5.0)
    assert screen_sites(faces, [building], relaxed)[0].geometry_screen_status == GeometryScreenStatus.PASSED
    strict = RouteConfig(cruise_nap_m=40.0, vertical_clearance_m=5.0)
    assert REASON_CRUISE_CLEARANCE in screen_sites(faces, [building], strict)[0].rejection_reasons


def test_at_most_one_candidate_per_building():
    building = make_building("b1", 10.0)
    faces = [
        _flat("r-small", "b1", 0, 0, 10, 10),
        _flat("r-large", "b1", 40, 0, 70, 20),
        _flat("r-medium", "b1", 90, 0, 110, 20),
    ]
    sites = screen_sites(faces, [building], RouteConfig())
    passed = [site for site in sites if site.geometry_screen_status == GeometryScreenStatus.PASSED]
    assert len(passed) == 1
    assert passed[0].roof_id == "r-large"
    assert REASON_SUPERSEDED in _status(sites, "r-small").rejection_reasons
    assert REASON_SUPERSEDED in _status(sites, "r-medium").rejection_reasons


def test_every_face_is_represented_with_reasons():
    building = make_building("b1", 10.0)
    faces = [
        _flat("r-ok", "b1", 0, 0, 20, 20),
        _flat("r-steep", "b1", 40, 0, 60, 20, tilt=30.0),
        _flat("r-tiny", "b1", 80, 0, 83, 3),
    ]
    sites = screen_sites(faces, [building], RouteConfig())
    assert len(sites) == len(faces)
    assert {site.roof_id for site in sites} == {"r-ok", "r-steep", "r-tiny"}
    for site in sites:
        if site.geometry_screen_status == GeometryScreenStatus.REJECTED:
            assert site.rejection_reasons


def test_permission_status_is_always_unknown():
    building = make_building("b1", 10.0)
    faces = [
        _flat("r-ok", "b1", 0, 0, 20, 20),
        _flat("r-steep", "b1", 40, 0, 60, 20, tilt=30.0),
    ]
    sites = screen_sites(faces, [building], RouteConfig())
    assert all(site.permission_status == PermissionStatus.UNKNOWN for site in sites)


def test_position_is_representative_point_of_inset_polygon():
    """凹屋面：质心会落到面外，必须用退界多边形的代表点。"""
    ring = [
        [0, 0, 10], [30, 0, 10], [30, 5, 10], [5, 5, 10], [5, 30, 10], [0, 30, 10],
    ]
    face = make_roof_face("r-concave", "b1", ring)
    sites = screen_sites([face], [make_building("b1", 10.0)], RouteConfig())
    site = sites[0]
    assert site.geometry_screen_status == GeometryScreenStatus.PASSED
    polygon = polygon_from_rd(face.polygon_xy_rd)
    inset = inset_polygon(polygon)
    assert not polygon.centroid.within(polygon)  # 质心在面外
    assert inset.covers(Point(*site.position_rd))


def test_position_never_falls_into_a_hole():
    face = make_roof_face(
        "r-hole",
        "b1",
        rect_ring(0, 0, 20, 20, 10.0),
        holes_xyz=[rect_ring(8, 8, 12, 12, 10.0)],
    )
    sites = screen_sites([face], [make_building("b1", 10.0)], RouteConfig())
    polygon = polygon_from_rd(face.polygon_xy_rd)
    inset = inset_polygon(polygon)
    assert inset.covers(Point(*sites[0].position_rd))


def test_building_without_faces_gets_building_level_reason():
    sites, reports = screen_sites_with_report([], [make_building("b1", 10.0)], RouteConfig())
    assert sites == []
    assert reports == [
        {
            "building_id": "b1",
            "reason": REASON_NO_ROOF_FACE,
            "reasons": [REASON_NO_ROOF_FACE],
            "roof_face_count": 0,
            "best_usable_area_m2": 0.0,
            "source_feature_id": "b1",
            "soft_warnings": [],
        }
    ]


def test_building_level_reason_for_steep_and_small_buildings():
    buildings = [make_building("b-steep", 10.0), make_building("b-small", 10.0), make_building("b-ok", 10.0)]
    faces = [
        _flat("r-steep", "b-steep", 0, 0, 20, 20, tilt=40.0),
        _flat("r-small", "b-small", 40, 0, 43, 3),
        _flat("r-ok", "b-ok", 80, 0, 100, 20),
    ]
    _, reports = screen_sites_with_report(faces, buildings, RouteConfig())
    by_building = {report["building_id"]: report for report in reports}
    assert set(by_building) == {"b-steep", "b-small"}
    assert by_building["b-steep"]["reason"] == REASON_TILT_TOO_STEEP
    assert by_building["b-small"]["reason"] == REASON_AREA_TOO_SMALL
    assert by_building["b-steep"]["roof_face_count"] == 1


def test_site_id_is_derived_from_roof_id():
    face = _flat("roof-123", "b1", 0, 0, 20, 20)
    site = screen_sites([face], [make_building("b1", 10.0)], RouteConfig())[0]
    assert site.site_id == "S-roof-123"
    assert site.roof_id == "roof-123"


def test_screening_is_deterministic():
    building = make_building("b1", 10.0)
    faces = [
        _flat("r1", "b1", 0, 0, 20, 20),
        _flat("r2", "b1", 40, 0, 60, 20),
        _flat("r3", "b1", 80, 0, 100, 20),
    ]
    first = screen_sites(faces, [building], RouteConfig())
    second = screen_sites(list(reversed(faces)), [building], RouteConfig())
    assert {site.site_id: site for site in first} == {site.site_id: site for site in second}
