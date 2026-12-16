"""边界与健壮性：空输入、非法输入、磁盘缓存与失败路线开关。"""

from __future__ import annotations

import pytest
from shapely.geometry import LineString

from lowair.routing.service import RoutingService
from lowair.schemas import ErrorCode, ModelStatus
from lowair.schemas.common import LowairError

from .fixtures.synthetic_world import aircraft, base_world, route_config, walled_world, weather


def _build(service, world, **overrides):
    return service.build_network(
        scenario_id=overrides.pop("scenario_id", "test"),
        case_id="fixture",
        bbox_rd=overrides.pop("bbox_rd", world.bbox),
        buildings=world.buildings,
        cells=world.cells,
        candidates=overrides.pop("candidates", world.candidates),
        receivers=overrides.pop("receivers", world.receivers),
        route_config=overrides.pop("route_config", route_config()),
        aircraft_config=aircraft(),
        weather=weather(),
        goods_mass_kg=0.8,
        sla_s=overrides.pop("sla_s", 3600.0),
    )


def test_empty_candidates_and_cells_do_not_fake_success():
    service = RoutingService()
    world = base_world()
    network = _build(service, world, candidates=[], cells=[])
    assert network.routes == []
    assert network.edges == []
    assert network.grid_meta["eligible_edge_count"] == 0


def test_invalid_bbox_is_rejected():
    service = RoutingService()
    world = base_world()
    with pytest.raises(LowairError) as error:
        _build(service, world, bbox_rd=[0.0, 0.0, 0.0, 100.0])
    assert error.value.code == ErrorCode.VALIDATION_ERROR
    with pytest.raises(LowairError):
        _build(service, world, bbox_rd=[0.0, 0.0])


def test_invalid_sla_and_goods_are_rejected():
    service = RoutingService()
    world = base_world()
    with pytest.raises(LowairError):
        _build(service, world, sla_s=0.0)
    with pytest.raises(LowairError):
        service.build_network(
            scenario_id="test",
            case_id="fixture",
            bbox_rd=world.bbox,
            buildings=world.buildings,
            cells=world.cells,
            candidates=world.candidates,
            receivers=world.receivers,
            route_config=route_config(),
            aircraft_config=aircraft(),
            weather=weather(),
            goods_mass_kg=-1.0,
            sla_s=3600.0,
        )


def test_disk_cache_round_trip(tmp_path):
    world = base_world()
    first_service = RoutingService(cache_dir=tmp_path)
    first = _build(first_service, world)
    assert list(tmp_path.glob("network_*.json"))

    second_service = RoutingService(cache_dir=tmp_path)
    second = _build(second_service, world)
    assert second.input_hash == first.input_hash
    assert second.grid_meta == first.grid_meta
    assert [edge.model_dump() for edge in second.edges] == [edge.model_dump() for edge in first.edges]
    assert [route.model_dump() for route in second.routes] == [
        route.model_dump() for route in first.routes
    ]
    # 输入 hash 必须覆盖人口参考常数，所以冷启动命中磁盘缓存时仍需重建栅格才能算出 ρ_reference；
    # 路线与服务矩阵本身直接来自缓存，不再重算。
    assert second_service.cache.stats()["network"] == 1


def test_failed_routes_can_be_suppressed():
    world = walled_world()
    service = RoutingService(emit_failed_routes=False)
    network = _build(service, world)
    assert all(route.model_status == ModelStatus.FEASIBLE for route in network.routes)
    blocked = [edge for edge in network.edges if ErrorCode.NO_PATH in edge.reason_codes]
    assert blocked
    assert all(edge.outbound_id is None and edge.return_id is None for edge in blocked)


def test_smoothing_can_be_disabled_without_breaking_checks():
    world = base_world()
    smoothed = _build(RoutingService(), world)
    raw = _build(RoutingService(smooth=False), world)
    for route in smoothed.routes:
        assert route.checks.obstacle_conflicts == 0
        assert route.checks.smoothed_revalidated is True
    for route in raw.routes:
        assert route.checks.obstacle_conflicts == 0
    # 未平滑的路径只走细网格中心，折线点更多。
    assert len(raw.routes[0].polyline_rd_nap) >= len(smoothed.routes[0].polyline_rd_nap)


def test_return_route_is_the_reversed_geometry_with_its_own_time():
    world = base_world()
    network = _build(RoutingService(), world)
    outbound = next(route for route in network.routes if route.from_id == "S_A" and route.to_id == "R1")
    inbound = next(route for route in network.routes if route.from_id == "R1" and route.to_id == "S_A")
    assert inbound.polyline_rd_nap == list(reversed(outbound.polyline_rd_nap))
    assert inbound.horizontal_m == outbound.horizontal_m
    assert inbound.flight_s == outbound.flight_s  # 对称模型下去返时间相同，但分别计算
    assert inbound.route_id != outbound.route_id


def test_route_polylines_stay_inside_the_bbox_and_above_roofs():
    world = base_world()
    network = _build(RoutingService(), world)
    for route in network.routes:
        if route.model_status != ModelStatus.FEASIBLE:
            continue
        line = LineString([(point[0], point[1]) for point in route.polyline_rd_nap[1:-1]])
        minx, miny, maxx, maxy = world.bbox
        assert minx - 1e-6 <= line.bounds[0] and line.bounds[2] <= maxx + 1e-6
        assert miny - 1e-6 <= line.bounds[1] and line.bounds[3] <= maxy + 1e-6
        assert route.checks.corner_cut is False
        assert route.checks.vertical_segment_ok is True
        assert route.checks.endpoint_connected is True
