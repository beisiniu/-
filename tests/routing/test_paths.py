"""路径规划真值测试：无路、禁止穿角、平滑、端点连接、竖直段与源建筑障碍。"""

from __future__ import annotations

import numpy as np
from shapely.geometry import LineString
from shapely.ops import unary_union

from lowair.routing.graph import build_graph
from lowair.routing.grid import build_spatial_model
from lowair.routing.planner import (
    ISSUE_NO_FREE_NODE,
    ISSUE_NO_PATH,
    ISSUE_ROOF_BELOW_BUILDING,
    ISSUE_TAKEOFF_ABOVE_CRUISE,
    ISSUE_UNKNOWN_POPULATION,
    ISSUE_VERTICAL_CONFLICT,
    Endpoint,
    plan_route,
)
from lowair.schemas import RoutePolicy

from .fixtures.synthetic_world import (
    World,
    base_world,
    building,
    demand_cell,
    pinch_world,
    receiver,
    route_config,
    site,
    tower_world,
    unknown_world,
    walled_world,
)


def _model_and_graph(world: World, config=None):
    config = config or route_config()
    model = build_spatial_model(world.buildings, world.cells, world.bbox, config)
    graph = build_graph(model, config.policy, float(config.risk_lambda))
    return model, graph


def _endpoint_from_site(item) -> Endpoint:
    return Endpoint(item.site_id, item.position_rd[0], item.position_rd[1], item.roof_nap_m, item.building_id, "site")


def _endpoint_from_receiver(item, model) -> Endpoint:
    support = model.geometry.supporting_building(
        item.position_rd[0], item.position_rd[1], item.roof_nap_m, 0.5
    )
    return Endpoint(
        item.receiver_id, item.position_rd[0], item.position_rd[1], item.roof_nap_m, support, "receiver"
    )


def _blocking_union(world: World, config):
    from shapely.geometry import shape

    parts = []
    for item in world.buildings:
        if item.roof_max_nap_m is None or (
            float(item.roof_max_nap_m) + float(config.vertical_clearance_m) >= float(config.cruise_nap_m)
        ):
            footprint = shape({"type": item.footprint_rd.type, "coordinates": item.footprint_rd.coordinates})
            parts.append(footprint.buffer(float(config.buffer_m)))
    return unary_union(parts) if parts else None


def test_no_path_returns_explicit_result():
    world = walled_world()
    model, graph = _model_and_graph(world)
    source = _endpoint_from_site(world.candidates[0])
    target = _endpoint_from_receiver(world.receivers[1], model)
    path = plan_route(model, graph, source, target)
    assert not path.ok
    assert path.issue == ISSUE_NO_PATH
    assert path.endpoint_connected is True
    assert path.vertical_segment_ok is True
    assert path.cruise_points == []
    assert path.polyline_xyz == []


def test_diagonal_corner_cutting_is_forbidden():
    """两个对角相邻的不可通行细网格之间不允许斜穿。"""
    world = pinch_world()
    config = route_config(buffer_m=0.0)
    model, graph = _model_and_graph(world, config)
    spec = model.spec
    source = _endpoint_from_site(world.candidates[0])
    target = _endpoint_from_receiver(world.receivers[0], model)
    path = plan_route(model, graph, source, target)
    assert path.ok
    assert path.corner_cut is False

    direct = float(np.hypot(target.x - source.x, target.y - source.y))
    assert path.horizontal_m > direct + 1.0  # 必须绕行，不能走 5*sqrt(2) 的斜边

    rows_cols = [spec.cell_row_col(cell) for cell in path.cell_path]
    for (row_a, col_a), (row_b, col_b) in zip(rows_cols[:-1], rows_cols[1:]):
        if row_a != row_b and col_a != col_b:
            side_a = row_a * spec.nx + col_b
            side_b = row_b * spec.nx + col_a
            assert model.passable()[side_a] and model.passable()[side_b]

    # 平滑后的折线也不允许穿过两个不可通行格的公共角点。
    line = LineString(path.cruise_points)
    for cell in (20 * spec.nx + 20, 21 * spec.nx + 21):
        from shapely.geometry import box

        assert not line.intersects(box(*spec.cell_box(cell)))


def test_smoothing_never_passes_an_obstacle():
    world = base_world()
    world.buildings.append(building("b_mid", 90, 80, 110, 120, roof_max=60.0))
    config = route_config()
    model, graph = _model_and_graph(world, config)
    source = _endpoint_from_site(world.candidates[0])
    target = _endpoint_from_receiver(world.receivers[1], model)
    path = plan_route(model, graph, source, target)
    assert path.ok
    assert path.smoothed is True
    assert path.smoothed_revalidated is True
    assert path.obstacle_conflicts == 0

    union = _blocking_union(world, config)
    assert union is not None
    line = LineString(path.cruise_points)
    assert not line.intersects(union)


def test_endpoint_cruise_must_be_above_takeoff_plane():
    world = base_world()
    # 支撑屋面在父楼最高屋面 1 m 容差内且不阻挡巡航平面（34.5 + 5 < 40），
    # 但屋面 35 + 净空 5 不低于巡航 40 → 起飞平面检查拒绝。
    world.buildings.append(building("b_high", 20, 20, 40, 40, roof_max=34.5))
    world.candidates.append(site("S_H", "roof_h", "b_high", 30.0, 30.0, 35.0))
    model, graph = _model_and_graph(world)
    source = _endpoint_from_site(world.candidates[-1])
    target = _endpoint_from_receiver(world.receivers[0], model)
    path = plan_route(model, graph, source, target)
    assert not path.ok
    assert path.issue == ISSUE_TAKEOFF_ABOVE_CRUISE
    assert path.endpoint_connected is False
    assert path.vertical_segment_ok is False


def test_endpoint_without_free_cell_is_explicit():
    world = base_world()
    config = route_config()
    model = build_spatial_model(world.buildings, world.cells, world.bbox, config)
    graph = build_graph(model, config.policy, float(config.risk_lambda))
    source = _endpoint_from_site(world.candidates[0])
    target = _endpoint_from_receiver(world.receivers[0], model)
    # 连接半径 0：端点不在任何细网格中心，没有可连接的细网格。
    path = plan_route(model, graph, source, target, connect_radius_m=0.0)
    assert not path.ok
    assert path.issue == ISSUE_NO_FREE_NODE
    assert path.endpoint_connected is False


def test_vertical_segment_must_not_pass_through_neighbour():
    """相邻高楼的缓冲棱柱盖住站点正上方时，竖直段必须被拒绝。"""
    world = base_world()
    world.buildings.append(building("b_site_n", 100, 20, 120, 40, roof_max=15.0))
    world.buildings.append(building("b_neighbour", 120, 20, 150, 40, roof_max=60.0))
    world.candidates.append(site("S_N", "roof_n", "b_site_n", 118.0, 30.0, 15.0))
    model, graph = _model_and_graph(world)
    source = _endpoint_from_site(world.candidates[-1])
    target = _endpoint_from_receiver(world.receivers[1], model)
    path = plan_route(model, graph, source, target)
    assert not path.ok
    assert path.issue == ISSUE_VERTICAL_CONFLICT
    assert path.vertical_segment_ok is False
    assert "b_neighbour" in path.conflict_building_ids


def test_low_neighbour_does_not_block_vertical_segment():
    world = base_world()
    world.buildings.append(building("b_site_n", 100, 20, 120, 40, roof_max=15.0))
    world.buildings.append(building("b_neighbour_low", 120, 20, 150, 40, roof_max=5.0))
    world.candidates.append(site("S_N", "roof_n", "b_site_n", 118.0, 30.0, 15.0))
    model, graph = _model_and_graph(world)
    source = _endpoint_from_site(world.candidates[-1])
    target = _endpoint_from_receiver(world.receivers[1], model)
    path = plan_route(model, graph, source, target)
    assert path.ok
    assert path.vertical_segment_ok is True


def test_source_building_is_never_removed_from_obstacles():
    """D4 反例：同楼低屋面 20 m、高塔 60 m 的支撑建筑不能再凭整栋免责假可行。"""
    world = tower_world()
    config = route_config()
    model, graph = _model_and_graph(world, config)
    tower = model.geometry.obstacle("b_tower")
    assert tower is not None and tower.blocks_cruise

    site_tower = next(item for item in world.candidates if item.site_id == "S_T")
    own = plan_route(
        model,
        graph,
        _endpoint_from_site(site_tower),
        _endpoint_from_receiver(world.receivers[1], model),
    )
    assert not own.ok  # 低屋面 20 m 低于父楼最高屋面 60 m 超过 1 m 容差
    assert own.issue == ISSUE_ROOF_BELOW_BUILDING
    assert own.polyline_xyz == []

    other = plan_route(
        model,
        graph,
        _endpoint_from_site(world.candidates[0]),
        _endpoint_from_receiver(world.receivers[1], model),
    )
    assert other.ok
    assert not LineString(other.cruise_points).intersects(tower.buffered)

    # 支撑建筑仍保留在障碍集中：高塔在巡航平面不可穿越。
    blocked = model.grid.blocked
    assert blocked[model.spec.cell_index(100.0, 100.0)]


def test_unknown_population_blocks_both_policies():
    world = unknown_world()
    for policy in (RoutePolicy.SHORTEST, RoutePolicy.LOW_EXPOSURE):
        config = route_config(policy=policy, risk_lambda=3.0)
        model, graph = _model_and_graph(world, config)
        source = _endpoint_from_site(world.candidates[1])  # 位于 unknown 源网格内
        target = _endpoint_from_receiver(world.receivers[0], model)
        path = plan_route(model, graph, source, target)
        assert not path.ok
        assert path.issue == ISSUE_UNKNOWN_POPULATION


def test_nap_is_never_reported_as_agl():
    world = base_world()
    config = route_config()
    model, graph = _model_and_graph(world, config)
    source = _endpoint_from_site(world.candidates[0])
    target = _endpoint_from_receiver(world.receivers[0], model)
    path = plan_route(model, graph, source, target)
    assert path.ok
    assert path.polyline_xyz[0] == [source.x, source.y, source.roof_nap_m]
    assert path.polyline_xyz[1] == [source.x, source.y, config.cruise_nap_m]
    assert path.polyline_xyz[-1] == [target.x, target.y, target.roof_nap_m]
    for point in path.polyline_xyz[1:-1]:
        assert point[2] == config.cruise_nap_m
    # 爬升/下降高度是相对 NAP 屋面高程，不是离地高度。
    assert path.climb_m == config.cruise_nap_m - source.roof_nap_m
    assert path.descent_m == config.cruise_nap_m - target.roof_nap_m


def test_vertical_check_can_use_raw_footprint():
    """竖直段是否套用巡航平面缓冲是显式选项，默认保守（套用）。

    邻楼高于站点屋面但不阻塞巡航平面：保守规则拒绝竖直段，原始轮廓规则放行。
    """
    world = base_world()
    world.buildings.append(building("b_site_n", 100, 20, 120, 40, roof_max=15.0))
    world.buildings.append(building("b_neighbour_mid", 120, 20, 150, 40, roof_max=30.0))
    world.candidates.append(site("S_N", "roof_n", "b_site_n", 118.0, 30.0, 15.0))
    model, graph = _model_and_graph(world)
    assert not model.geometry.obstacle("b_neighbour_mid").blocks_cruise
    source = _endpoint_from_site(world.candidates[-1])
    target = _endpoint_from_receiver(world.receivers[1], model)

    conservative = plan_route(model, graph, source, target, vertical_use_buffer=True)
    assert not conservative.ok
    assert conservative.issue == ISSUE_VERTICAL_CONFLICT

    raw = plan_route(model, graph, source, target, vertical_use_buffer=False)
    assert raw.ok
    assert raw.vertical_segment_ok is True


def test_connection_line_is_revalidated_against_buffered_obstacles():
    """连接线穿过邻楼缓冲障碍时端点不能连接。"""
    world = World()
    world.cells = [demand_cell("c1", 0, 0, 200, 200, population=100.0, receiver_id="R1")]
    world.buildings = [
        building("b_platform", 0, 0, 200, 200, roof_max=5.0),
        building("b_ring", 60, 60, 140, 140, roof_max=60.0),
    ]
    world.candidates = [site("S_R", "roof_p", "b_platform", 100.0, 100.0, 5.0)]
    world.receivers = [receiver("R1", "roof_p2", 20.0, 20.0, 5.0, matched_cells=["c1"])]
    model, graph = _model_and_graph(world, route_config())
    path = plan_route(
        model,
        graph,
        _endpoint_from_site(world.candidates[0]),
        _endpoint_from_receiver(world.receivers[0], model),
    )
    assert not path.ok
    assert path.issue in (ISSUE_NO_FREE_NODE, ISSUE_VERTICAL_CONFLICT)
