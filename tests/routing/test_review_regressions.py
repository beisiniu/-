"""评审反例回归（R01/R02）：支撑建筑高塔、local 身份、低暴露平滑、域外 unknown 走廊。"""

from __future__ import annotations

import numpy as np
import pytest
from shapely.geometry import LineString, Polygon, box

from lowair.risk.exposure import (
    build_exposure_metrics,
    corridor_geometry,
    corridor_population,
    sample_polyline,
)
from lowair.risk.population import build_source_cells
from lowair.routing.graph import build_graph
from lowair.routing.grid import build_spatial_model
from lowair.routing.planner import (
    ISSUE_ROOF_BELOW_BUILDING,
    ISSUE_SUPPORT_BLOCKS_CRUISE,
    Endpoint,
    generalized_polyline_cost,
    plan_route,
    resolve_endpoint,
)
from lowair.routing.service import RoutingService
from lowair.schemas import RoutePolicy, ServiceMode

from .fixtures.synthetic_world import (
    World,
    aircraft,
    base_world,
    building,
    demand_cell,
    receiver,
    route_config,
    site,
    tower_world,
    weather,
)

GOODS_MASS = 0.8
SLA_S = 3600.0


def _network(world: World, service: RoutingService, **overrides):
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


def test_high_tower_roof_below_building_max_is_rejected():
    """评审反例：同楼低屋面 20 m、高塔 60 m、巡航 40 m 不再返回假可行路径。"""
    config = route_config(buffer_m=0, cruise_nap_m=40)
    model = build_spatial_model(
        [
            building("source", 20, 90, 40, 110, roof_max=15),
            building("tower_parent", 80, 0, 160, 200, roof_max=60),
        ],
        [demand_cell("all", 0, 0, 200, 200, population=100)],
        [0, 0, 200, 200],
        config,
    )
    graph = build_graph(model, config.policy, config.risk_lambda)
    path = plan_route(
        model,
        graph,
        Endpoint("S", 30, 100, 15, "source"),
        Endpoint("R", 100, 100, 20, "tower_parent", "receiver"),
    )
    assert not path.ok
    assert path.issue == ISSUE_ROOF_BELOW_BUILDING
    assert path.polyline_xyz == []
    assert path.cruise_points == []
    line = LineString(path.cruise_points) if path.ok else LineString()
    assert line.intersection(box(80, 0, 94, 200)).length == 0.0


def test_support_building_blocking_cruise_is_rejected():
    config = route_config(buffer_m=0, cruise_nap_m=40)
    model = build_spatial_model(
        [
            building("source", 20, 90, 40, 110, roof_max=15),
            building("tall", 80, 0, 160, 200, roof_max=36),
        ],
        [demand_cell("all", 0, 0, 200, 200, population=100)],
        [0, 0, 200, 200],
        config,
    )
    graph = build_graph(model, config.policy, config.risk_lambda)
    source = Endpoint("S", 30, 100, 15, "source")
    target = Endpoint("R", 100, 100, 36, "tall", "receiver")
    resolution = resolve_endpoint(model, graph, target)
    assert not resolution.ok
    assert resolution.issue == ISSUE_SUPPORT_BLOCKS_CRUISE
    path = plan_route(model, graph, source, target)
    assert not path.ok
    assert path.issue == ISSUE_SUPPORT_BLOCKS_CRUISE
    assert path.polyline_xyz == []


def test_valid_top_roof_support_building_still_allows_takeoff():
    """合法候选（屋面在屋顶顶部 1 m 内且巡航高于屋顶+净空）不受 D4 破坏。"""
    config = route_config(buffer_m=0, cruise_nap_m=40)
    model = build_spatial_model(
        [
            building("source", 20, 90, 40, 110, roof_max=25),
            building("dest", 180, 90, 200, 110, roof_max=25),
        ],
        [demand_cell("all", 0, 0, 200, 200, population=100)],
        [0, 0, 200, 200],
        config,
    )
    graph = build_graph(model, config.policy, config.risk_lambda)
    path = plan_route(
        model,
        graph,
        Endpoint("S", 30, 100, 25, "source"),
        Endpoint("R", 190, 100, 25, "dest", "receiver"),
    )
    assert path.ok
    assert path.vertical_segment_ok is True
    assert path.obstacle_conflicts == 0


def test_same_xy_but_different_roof_is_not_local():
    """D3：仅凭 XY 接近不得判 local；必须 site.roof_id == receiver.roof_id。"""
    world = base_world()
    world.receivers[0] = receiver("R1", "roof_other", 50.0, 50.0, 15.0, matched_cells=["c1", "c3"])
    network = _network(world, RoutingService())
    edge = next(item for item in network.edges if item.candidate_id == "S_A" and item.cell_id == "c1")
    assert edge.service_mode == ServiceMode.FLIGHT
    assert edge.receiver_id == "R1"
    assert edge.outbound_id is not None
    assert network.grid_meta["local_rule"] == "same_roof_id"
    assert network.grid_meta["local_edge_count"] == 0
    assert any("支撑建筑例外" in line for line in network.grid_meta["assumptions"])


def test_same_roof_is_local_and_keeps_same_roof_id_rule():
    world = base_world()
    world.receivers[0] = receiver("R1", "roof_a", 50.0, 50.0, 15.0, matched_cells=["c1", "c3"])
    network = _network(world, RoutingService())
    edge = next(item for item in network.edges if item.candidate_id == "S_A" and item.cell_id == "c1")
    assert edge.service_mode == ServiceMode.LOCAL
    assert network.grid_meta["local_rule"] == "same_roof_id"
    assert "local_coincidence_m" not in network.grid_meta


def test_support_building_validation_issues_map_to_validation_error():
    from lowair.schemas import ErrorCode

    world = tower_world()
    network = _network(world, RoutingService())
    edge = next(item for item in network.edges if item.candidate_id == "S_T" and item.cell_id == "c1")
    assert edge.eligible is False
    assert ErrorCode.VALIDATION_ERROR in edge.reason_codes


def test_smoothing_never_increases_low_exposure_cost():
    """评审反例：原路径广义代价 241.66，平滑后必须 ≤ 241.66 且不穿高人口格。"""
    cells = [
        demand_cell(
            f"c{x}{y}",
            x * 100,
            y * 100,
            (x + 1) * 100,
            (y + 1) * 100,
            population=10000 if x == 1 and y == 1 else 1,
        )
        for x in range(3)
        for y in range(3)
    ]
    config = route_config(policy=RoutePolicy.LOW_EXPOSURE, risk_lambda=10, buffer_m=0, cruise_nap_m=40)
    model = build_spatial_model(
        [building("platform", 0, 0, 300, 300, roof_max=5)],
        cells,
        [0, 0, 300, 300],
        config,
    )
    graph = build_graph(model, config.policy, config.risk_lambda)
    source = Endpoint("S", 52.5, 152.5, 5, "platform")
    target = Endpoint("R", 252.5, 152.5, 5, "platform", "receiver")
    raw = plan_route(model, graph, source, target, smooth=False)
    smoothed = plan_route(model, graph, source, target, smooth=True)
    assert raw.ok and smoothed.ok

    def review_cost(path):
        line = LineString(path.cruise_points)
        risk = sum(
            line.intersection(cell.geometry).length * cell.density_per_km2
            for cell in model.source_cells
        )
        return line.length + 10.0 / model.population_reference.value * risk

    raw_cost = review_cost(raw)
    smooth_cost = review_cost(smoothed)
    assert raw_cost == pytest.approx(241.6628, abs=0.01)
    assert smooth_cost <= raw_cost + 1e-6
    assert smoothed.horizontal_m == pytest.approx(raw.horizontal_m, abs=1e-6)
    high = box(100, 100, 200, 200)
    assert LineString(smoothed.cruise_points).intersection(high).length == pytest.approx(0.0, abs=1e-9)
    # 与搜索同口径的代价也不增。
    assert generalized_polyline_cost(
        smoothed.cruise_points, model, cost_model=graph.cost_model
    ) <= generalized_polyline_cost(raw.cruise_points, model, cost_model=graph.cost_model) + 1e-9


def test_corridor_population_counts_area_outside_known_source_cells():
    """评审反例：走廊伸出人口覆盖域约 7.88%，必须记为 unknown 而非 0。"""
    cell = demand_cell("c1", 0, 0, 100, 200, population=100.0)
    source_cells = build_source_cells([cell])
    known_cells = [sc for sc in source_cells if not sc.unknown]
    corridor = corridor_geometry([(20.0, 50.0), (20.0, 100.0)], 25.0)
    population = corridor_population(corridor, known_cells, Polygon())
    fraction = population.unknown_corridor_area_m2 / population.corridor_area_m2
    assert fraction == pytest.approx(0.078814787, abs=5e-5)
    assert population.known_population > 0.0

    sample = sample_polyline([(20.0, 50.0), (20.0, 100.0)], 2.5)
    metrics = build_exposure_metrics(
        cruise_line=LineString([(20.0, 50.0), (20.0, 100.0)]),
        corridor=corridor,
        source_cells=source_cells,
        unknown_region=Polygon(),
        sample=sample,
        density_lookup=lambda xs, ys: np.full(xs.shape, 5000.0),
        horizontal_m=50.0,
        straight_m=50.0,
        population_evaluated=True,
        allow_unknown_passage=False,
        unknown_upper_bound_proxy=None,
        known_cells=known_cells,
    )
    assert metrics.unknown_length_fraction == 0.0
    assert metrics.unknown_corridor_area_fraction == pytest.approx(0.078814787, abs=5e-5)
    assert metrics.evaluated is False
    assert metrics.length_weighted_density is None
    assert metrics.corridor_population_est is None
    assert metrics.known_exposure > 0.0
    assert metrics.assumed_exposure is None


def test_route_corridor_reaching_outside_source_cells_is_not_evaluated():
    """集成路径：网格无外扩边距时走廊伸出源格覆盖，unknown 面积占比 > 0 且未评估。"""
    world = World(bbox=[0.0, 0.0, 100.0, 200.0])
    world.cells = [demand_cell("c1", 0, 0, 100, 200, population=100.0, receiver_id="R1")]
    world.buildings = [building("platform", 0, 0, 100, 200, roof_max=5.0)]
    world.candidates = [site("S", "roof_s", "platform", 20.0, 50.0, 5.0)]
    world.receivers = [receiver("R1", "roof_r", 20.0, 100.0, 5.0, matched_cells=["c1"])]
    network = _network(world, RoutingService(margin_m=0.0))
    route = next(item for item in network.routes if item.from_id == "S")
    metrics = route.exposure_metrics
    assert metrics.unknown_length_fraction == 0.0
    assert metrics.unknown_corridor_area_fraction > 0.0
    assert metrics.evaluated is False
    assert metrics.length_weighted_density is None
    assert metrics.corridor_population_est is None
    assert metrics.known_exposure is not None and metrics.known_exposure > 0.0
