"""栅格化、unknown 掩膜与人口参考值的真值测试。"""

from __future__ import annotations

import numpy as np
from shapely.geometry import box

from lowair.risk.population import (
    REF_MODE_DISABLED_ALL_ZERO,
    REF_MODE_NOT_EVALUATED,
    REF_MODE_P95,
    REF_MODE_P95_POSITIVE,
    is_population_unknown,
    population_reference,
)
from lowair.routing.graph import build_graph
from lowair.routing.grid import build_spatial_model
from lowair.schemas import RoutePolicy

from .fixtures.synthetic_world import (
    base_world,
    building,
    demand_cell,
    missing_height_world,
    route_config,
    unknown_world,
)


def test_rasterize_by_intersection_not_centre():
    """只切到细网格一角、不含格中心的建筑也必须阻塞该格。"""
    world = base_world()
    world.buildings.append(building("b_sliver", 90.2, 90.2, 91.0, 91.0, roof_max=60.0))
    model = build_spatial_model(world.buildings, world.cells, world.bbox, route_config(buffer_m=0.0))
    spec = model.spec
    target = 20 * spec.nx + 20
    assert spec.cell_center(target) == (92.5, 92.5)
    # 格中心不在建筑内：按格中心栅格化会漏掉这个障碍。
    assert not box(90.2, 90.2, 91.0, 91.0).covers(box(*spec.cell_box(target)).centroid)
    assert model.grid.blocked[target]
    # 相邻细网格没有被波及。
    neighbour = 19 * spec.nx + 19
    assert not model.grid.blocked[neighbour]


def test_unknown_population_is_never_zero():
    """unknown 人口不等于 0：密度为 NaN、掩膜为 unknown、且不可通行。"""
    world = unknown_world()
    model = build_spatial_model(world.buildings, world.cells, world.bbox, route_config())
    spec = model.spec
    index = spec.cell_index(150.0, 50.0)
    assert index >= 0
    assert model.grid.unknown[index]
    assert np.isnan(model.grid.density_known[index])
    assert not model.grid.passable(False)[index]
    # 上界情景才允许通过，并且使用冻结代理而不是 0。
    upper = build_spatial_model(
        world.buildings,
        world.cells,
        world.bbox,
        route_config(allow_unknown_passage=True, unknown_upper_bound_proxy=40000.0),
    )
    assert upper.grid.passable(True)[index]
    assert upper.grid.density_cost[index] > 0.0


def test_unknown_fields_and_negative_counts_are_unknown():
    world = unknown_world()
    cell = world.cells[1]
    assert is_population_unknown(cell)
    negative = demand_cell("cx", 0, 0, 10, 10, population=-99995.0)
    assert is_population_unknown(negative)
    declared = demand_cell("cy", 0, 0, 10, 10, population=12.0, unknown_fields=["population_count"])
    assert is_population_unknown(declared)
    zero = demand_cell("cz", 0, 0, 10, 10, population=0.0)
    assert not is_population_unknown(zero)


def test_missing_height_is_conservative_at_every_altitude():
    world = missing_height_world()
    model = build_spatial_model(world.buildings, world.cells, world.bbox, route_config())
    obstacle = model.geometry.obstacle("b_noh")
    assert obstacle is not None
    assert obstacle.missing_height
    assert obstacle.blocks_cruise
    assert obstacle.blocks_all_altitudes
    assert model.stats["missing_height_building_count"] == 1

    high = build_spatial_model(
        world.buildings, world.cells, world.bbox, route_config(cruise_nap_m=120.0)
    )
    assert high.geometry.obstacle("b_noh").blocks_cruise


def test_population_reference_modes():
    """P95=0 且存在正值时用正值 P95；全 0 关闭人口项；无有效值未评估。"""
    values = np.zeros(100)
    values[96:] = np.array([10.0, 20.0, 30.0, 40.0])
    reference = population_reference(values)
    assert reference.mode == REF_MODE_P95_POSITIVE
    assert reference.value == float(np.percentile(np.array([10.0, 20.0, 30.0, 40.0]), 95))
    assert reference.enabled

    mixed = population_reference(np.array([0.0, 5.0, 10.0, 20.0]))
    assert mixed.mode == REF_MODE_P95
    assert mixed.value > 0.0

    disabled = population_reference(np.zeros(10))
    assert disabled.mode == REF_MODE_DISABLED_ALL_ZERO
    assert disabled.value is None
    assert not disabled.enabled
    assert disabled.evaluated

    empty = population_reference(np.array([]))
    assert empty.mode == REF_MODE_NOT_EVALUATED
    assert not empty.evaluated


def test_both_policies_share_the_same_unknown_mask():
    """最短与低暴露共用同一 unknown 不可通行掩膜，保证同条件比较。"""
    world = unknown_world()
    model = build_spatial_model(world.buildings, world.cells, world.bbox, route_config())
    shortest = build_graph(model, RoutePolicy.SHORTEST, 0.0)
    low_exposure = build_graph(model, RoutePolicy.LOW_EXPOSURE, 3.0)
    assert np.array_equal(shortest.node_cells, low_exposure.node_cells)
    assert np.array_equal(shortest.node_index, low_exposure.node_index)
    # 两条策略的节点集合都只包含非 unknown 细网格。
    assert not model.grid.unknown[shortest.node_cells].any()


def test_grid_cell_index_roundtrip():
    world = base_world()
    model = build_spatial_model(world.buildings, world.cells, world.bbox, route_config())
    spec = model.spec
    for index in (0, spec.nx - 1, spec.size - 1, 123):
        x, y = spec.cell_center(index)
        assert spec.cell_index(x, y) == index
    assert spec.cell_index(spec.minx - 1.0, spec.miny) == -1
    assert spec.cell_index(spec.maxx + 1.0, spec.maxy) == -1
