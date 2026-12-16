"""服务矩阵、本地交接、边界条件、暴露指标与缓存的真值测试。"""

from __future__ import annotations

import math

import pytest

from lowair.routing.service import ALGORITHM_VERSION, RoutingService
from lowair.routing.time_model import (
    payload_feasible,
    round_trip_feasible,
    sla_feasible,
    usable_endurance_s,
    weather_feasible,
)
from lowair.schemas import ErrorCode, ModelStatus, RoutePolicy, ServiceMode

from .fixtures.synthetic_world import (
    World,
    aircraft,
    base_world,
    building,
    demand_cell,
    missing_height_world,
    receiver,
    route_config,
    site,
    unknown_world,
    walled_world,
    weather,
)

GOODS_MASS = 0.8
SLA_S = 3600.0


def _build(world: World, service: RoutingService | None = None, **overrides):
    service = service or RoutingService()
    return service.build_network(
        scenario_id="test",
        case_id="fixture",
        bbox_rd=world.bbox,
        buildings=world.buildings,
        cells=world.cells,
        candidates=world.candidates,
        receivers=world.receivers,
        route_config=overrides.pop("route_config", route_config()),
        aircraft_config=overrides.pop("aircraft_config", aircraft()),
        weather=overrides.pop("weather", weather()),
        goods_mass_kg=overrides.pop("goods_mass_kg", GOODS_MASS),
        sla_s=overrides.pop("sla_s", SLA_S),
    )


def _edge(network, candidate_id: str, cell_id: str):
    for edge in network.edges:
        if edge.candidate_id == candidate_id and edge.cell_id == cell_id:
            return edge
    raise AssertionError("edge not found")


def test_one_edge_per_candidate_cell_pair():
    world = base_world()
    network = _build(world)
    expected = {(site.site_id, cell.cell_id) for site in world.candidates for cell in world.cells}
    actual = {(edge.candidate_id, edge.cell_id) for edge in network.edges}
    assert actual == expected
    assert len(network.edges) == len(expected)
    assert network.grid_meta["algorithm_version"] == ALGORITHM_VERSION
    assert network.grid_meta["operational_authorization"] == "not_assessed"


def test_local_handover_when_site_and_receiver_coincide():
    world = base_world()
    world.receivers[0] = receiver("R1", "roof_a", 50.0, 50.0, 15.0, matched_cells=["c1", "c3"])
    network = _build(world)
    edge = _edge(network, "S_A", "c1")
    assert edge.service_mode == ServiceMode.LOCAL
    assert edge.outbound_id is None
    assert edge.return_id is None
    assert edge.sortie_flight_s == 0.0
    assert edge.eligible is True
    assert edge.reason_codes == []
    plan = aircraft()
    expected = plan.loading_s + plan.handover_s + 30.0 / 1.2
    assert edge.delivery_s_without_queue == pytest.approx(expected, rel=1e-12)
    # 本地交接不产生任何飞行路线。
    assert not [route for route in network.routes if route.to_id == "R1" and route.from_id == "S_A"]
    assert network.grid_meta["local_edge_count"] >= 2


def test_local_handover_respects_site_operation_and_sla():
    world = base_world()
    world.receivers[0] = receiver("R1", "roof_a", 50.0, 50.0, 15.0, matched_cells=["c1", "c3"])
    world.candidates[0] = site(
        "S_A", "roof_a", "b_site_a", 50.0, 50.0, 15.0, passed=False, rejection_reasons=["slope"]
    )
    network = _build(world)
    edge = _edge(network, "S_A", "c1")
    assert edge.service_mode == ServiceMode.LOCAL
    assert edge.eligible is False
    assert ErrorCode.VALIDATION_ERROR in edge.reason_codes

    world.candidates[0] = site("S_A", "roof_a", "b_site_a", 50.0, 50.0, 15.0)
    tight = _build(world, sla_s=1.0)
    assert ErrorCode.SLA_LIMIT in _edge(tight, "S_A", "c1").reason_codes


def test_local_handover_without_last_leg_proxy_is_not_evaluated():
    world = base_world()
    world.receivers[0] = receiver(
        "R1", "roof_a", 50.0, 50.0, 15.0, matched_cells=["c1", "c3"], last_leg_distance_m_proxy=None
    )
    network = _build(world)
    edge = _edge(network, "S_A", "c1")
    assert edge.service_mode == ServiceMode.LOCAL
    assert edge.delivery_s_without_queue is None
    assert edge.eligible is False
    assert ErrorCode.PARTIAL_DATA in edge.reason_codes


def test_payload_boundary_is_exact():
    world = base_world()
    plan = aircraft()
    exact = _build(world, goods_mass_kg=plan.max_payload_kg)
    assert _edge(exact, "S_A", "c1").eligible is True

    over = _build(world, goods_mass_kg=plan.max_payload_kg + 1e-9)
    edge = _edge(over, "S_A", "c1")
    assert edge.eligible is False
    assert ErrorCode.PAYLOAD_LIMIT in edge.reason_codes
    assert payload_feasible(plan.max_payload_kg, plan) is True
    assert payload_feasible(plan.max_payload_kg + 1e-9, plan) is False


def test_sla_boundary_is_exact():
    world = base_world()
    reference = _build(world)
    delivery = _edge(reference, "S_A", "c1").delivery_s_without_queue
    assert delivery is not None

    exact = _build(world, sla_s=delivery)
    assert _edge(exact, "S_A", "c1").eligible is True

    tight = _build(world, sla_s=delivery - 1e-6)
    edge = _edge(tight, "S_A", "c1")
    assert edge.eligible is False
    assert ErrorCode.SLA_LIMIT in edge.reason_codes
    assert sla_feasible(delivery, delivery) is True
    assert sla_feasible(delivery + 1e-9, delivery) is False


def test_one_way_feasible_but_round_trip_rejected():
    """单程够、往返不够必须拒绝。"""
    world = base_world()
    reference = _build(world)
    edge = _edge(reference, "S_A", "c1")
    sortie = edge.sortie_flight_s
    outbound = next(
        route.flight_s for route in reference.routes if route.route_id == edge.outbound_id
    )
    assert sortie == pytest.approx(2 * outbound, rel=1e-12)

    plan = aircraft()
    half = sortie / 2.0
    # 可用续航落在 (单程, 往返) 之间：单程能飞，往返不能。
    tuned = plan.model_copy(update={"endurance_s": half * 1.5 / (1.0 - plan.reserve_ratio)})
    network = _build(world, aircraft_config=tuned)
    rejected = _edge(network, "S_A", "c1")
    assert rejected.eligible is False
    assert ErrorCode.ENDURANCE_LIMIT in rejected.reason_codes
    assert usable_endurance_s(tuned) > outbound  # 单程确实可行
    assert usable_endurance_s(tuned) < sortie  # 往返不可行

    comfortable = plan.model_copy(update={"endurance_s": sortie / (1.0 - plan.reserve_ratio)})
    assert _edge(_build(world, aircraft_config=comfortable), "S_A", "c1").eligible is True


def test_endurance_predicate_boundary_is_exact():
    plan = aircraft(endurance_s=1800.0, reserve_ratio=0.2)
    assert usable_endurance_s(plan) == 1440.0
    assert round_trip_feasible(720.0, 720.0, plan) is True
    assert round_trip_feasible(720.0, 720.0 + 1e-9, plan) is False


def test_weather_limit_wind_above_aircraft_limit():
    world = base_world()
    plan = aircraft()
    network = _build(world, weather=weather(plan.max_wind_mps + 2.0))
    edge = _edge(network, "S_A", "c1")
    assert edge.eligible is False
    assert ErrorCode.WEATHER_LIMIT in edge.reason_codes
    # 地速仍为正，所以几何仍然给出，但检查明确失败。
    assert network.routes
    assert all(route.checks.weather_ok is False for route in network.routes)
    assert weather_feasible(plan, weather(plan.max_wind_mps)) is True
    assert weather_feasible(plan, weather(plan.max_wind_mps + 0.1)) is False


def test_ground_speed_not_positive_produces_no_geometry():
    world = base_world()
    plan = aircraft()
    network = _build(world, weather=weather(plan.cruise_speed_mps + 1.0))
    assert network.routes == []
    edge = _edge(network, "S_A", "c1")
    assert edge.eligible is False
    assert ErrorCode.WEATHER_LIMIT in edge.reason_codes
    assert edge.outbound_id is None
    assert edge.delivery_s_without_queue is None


def test_cell_without_receiver_keeps_reason():
    world = base_world()
    world.cells[0] = demand_cell("c1", 0, 0, 100, 100, population=100.0, receiver_id=None)
    world.receivers[0] = receiver("R1", "roof_r1", 50.0, 150.0, 12.0, matched_cells=["c3"])
    network = _build(world)
    edge = _edge(network, "S_A", "c1")
    assert edge.eligible is False
    assert edge.reason_codes == [ErrorCode.NO_RECEIVER]
    assert edge.receiver_id is None
    assert edge.outbound_id is None


def test_missing_height_endpoint_is_reported():
    world = base_world()
    world.buildings.append(building("b_noh_site", 100, 100, 120, 120, roof_max=None))
    world.candidates.append(site("S_M", "roof_m", "b_noh_site", 110.0, 110.0, 12.0))
    network = _build(world)
    edge = _edge(network, "S_M", "c1")
    assert edge.eligible is False
    assert ErrorCode.MISSING_HEIGHT in edge.reason_codes


def test_missing_height_building_blocks_routes():
    world = missing_height_world()
    network = _build(world)
    assert _edge(network, "S_A", "c2").reason_codes == [ErrorCode.NO_PATH]
    assert any("缺 roof_max_nap_m" in warning for warning in network.warnings)


def test_failed_routes_are_explicit():
    world = walled_world()
    network = _build(world)
    edge = _edge(network, "S_A", "c2")
    assert edge.eligible is False
    assert ErrorCode.NO_PATH in edge.reason_codes
    failed = [route for route in network.routes if route.route_id == edge.outbound_id]
    assert failed
    assert failed[0].model_status == ModelStatus.INFEASIBLE
    assert failed[0].polyline_rd_nap == []
    assert failed[0].checks.endpoint_connected is True


def test_corridor_population_uses_union_and_area_share():
    """走廊先 union，再按源网格交叠面积比例汇总，不把人口复制到细网格累加。"""
    world = World()
    world.cells = [demand_cell("c1", 0, 0, 200, 200, population=1000.0, receiver_id="R1")]
    world.buildings = [building("b_platform", 0, 0, 200, 200, roof_max=5.0)]
    world.candidates = [site("S_P", "roof_p", "b_platform", 52.5, 52.5, 5.0)]
    world.receivers = [receiver("R1", "roof_p2", 152.5, 52.5, 5.0, matched_cells=["c1"])]
    config = route_config()
    network = _build(world, route_config=config)
    route = next(item for item in network.routes if item.from_id == "S_P")

    assert route.horizontal_m == pytest.approx(100.0, rel=1e-9)
    assert route.exposure_metrics.detour_ratio == pytest.approx(1.0, rel=1e-9)
    half_width = float(config.corridor_half_width_m)
    # 走廊是整条折线一次 buffer（union，无自交重数）；圆头用多边形近似，误差远小于 0.5%。
    expected_area = 100.0 * 2 * half_width + math.pi * half_width**2
    expected_population = 1000.0 * expected_area / (200.0 * 200.0)
    assert route.exposure_metrics.evaluated is True
    assert route.exposure_metrics.corridor_population_est == pytest.approx(expected_population, rel=2e-3)
    assert route.exposure_metrics.length_weighted_density == pytest.approx(25000.0, rel=1e-9)
    assert route.exposure_metrics.unknown_length_fraction == 0.0
    assert route.exposure_metrics.unknown_corridor_area_fraction == 0.0
    assert route.exposure_metrics.assumed_exposure is None
    # 逐细网格复制人口再累加会得到完全不同的量级，必须不是这种做法。
    naive = 1000.0 * (100.0 * 2 * half_width) / (200.0 * 200.0)
    assert route.exposure_metrics.corridor_population_est > naive


def test_unknown_contact_nulls_exposure_but_reports_fractions():
    world = unknown_world()
    network = _build(world)
    route = next(
        item for item in network.routes if item.from_id == "S_A" and item.to_id == "R2"
    )
    metrics = route.exposure_metrics
    assert metrics.evaluated is False
    assert metrics.length_weighted_density is None
    assert metrics.corridor_population_est is None
    assert metrics.known_exposure is not None
    assert metrics.unknown_corridor_area_fraction > 0.0
    assert metrics.assumed_exposure is None
    assert route.evidence_status.value == "unknown"


def test_upper_bound_scenario_reports_assumed_exposure_separately():
    world = unknown_world()
    config = route_config(allow_unknown_passage=True, unknown_upper_bound_proxy=40000.0)
    network = _build(world, route_config=config)
    route = next(
        item for item in network.routes if item.from_id == "S_B" and item.to_id == "R1"
    )
    metrics = route.exposure_metrics
    assert metrics.evaluated is False
    assert metrics.corridor_population_est is None
    assert metrics.assumed_exposure is not None
    assert metrics.assumed_exposure > metrics.known_exposure
    assert route.evidence_status.value == "assumed"
    assert any("上界情景" in warning for warning in network.warnings)


def test_unknown_passage_requires_frozen_proxy():
    world = unknown_world()
    with pytest.raises(Exception):
        _build(world, route_config=route_config(allow_unknown_passage=True))


def test_cache_reuse_and_invalidation():
    service = RoutingService()
    world = base_world()
    first = _build(world, service=service)
    second = _build(world, service=service)
    assert first.input_hash == second.input_hash
    assert service.cache.stats()["network"] == 1

    # 只改 SLA：网格与图可复用，但网络结果必须重算。
    third = _build(world, service=service, sla_s=SLA_S + 1.0)
    assert third.input_hash != first.input_hash
    assert service.cache.stats()["grid"] == 1
    assert service.cache.stats()["graph"] == 1

    variants = {
        "cruise": route_config(cruise_nap_m=60.0),
        "buffer": route_config(buffer_m=6.0),
        "clearance": route_config(vertical_clearance_m=8.0),
        "grid": route_config(grid_step_m=10.0),
        "lambda": route_config(policy=RoutePolicy.LOW_EXPOSURE, risk_lambda=3.0),
    }
    for name, config in variants.items():
        other = _build(world, service=service, route_config=config)
        assert other.input_hash != first.input_hash, name

    other_aircraft = _build(world, service=service, aircraft_config=aircraft(endurance_s=900.0))
    assert other_aircraft.input_hash != first.input_hash
    other_weather = _build(world, service=service, weather=weather(5.0))
    assert other_weather.input_hash != first.input_hash
    other_goods = _build(world, service=service, goods_mass_kg=1.5)
    assert other_goods.input_hash != first.input_hash

    other_cells = base_world()
    other_cells.cells[0] = demand_cell("c1", 0, 0, 100, 100, population=999.0, receiver_id="R1")
    assert _build(other_cells, service=service).input_hash != first.input_hash


def test_input_hash_is_order_independent_for_candidates():
    service = RoutingService()
    world = base_world()
    first = _build(world, service=service)
    world.candidates = list(reversed(world.candidates))
    second = _build(world, service=service)
    assert first.input_hash == second.input_hash


def test_low_exposure_policy_avoids_dense_cells():
    """低暴露策略在同一 unknown 掩膜下绕开高密度网格。"""
    world = World()
    world.cells = [
        demand_cell("c1", 0, 0, 100, 200, population=10.0, receiver_id="R1"),
        demand_cell("c2", 100, 0, 200, 200, population=100000.0, receiver_id="R1"),
    ]
    world.buildings = [building("b_platform", 0, 0, 200, 200, roof_max=5.0)]
    world.candidates = [site("S_P", "roof_p", "b_platform", 52.5, 52.5, 5.0)]
    world.receivers = [receiver("R1", "roof_p2", 152.5, 52.5, 5.0, matched_cells=["c1", "c2"])]

    shortest = _build(
        world, route_config=route_config(policy=RoutePolicy.SHORTEST)
    )
    low = _build(
        world,
        route_config=route_config(policy=RoutePolicy.LOW_EXPOSURE, risk_lambda=5.0),
    )
    short_route = next(item for item in shortest.routes if item.from_id == "S_P")
    low_route = next(item for item in low.routes if item.from_id == "S_P")
    assert low_route.horizontal_m >= short_route.horizontal_m
    assert low_route.exposure_metrics.length_weighted_density <= short_route.exposure_metrics.length_weighted_density
