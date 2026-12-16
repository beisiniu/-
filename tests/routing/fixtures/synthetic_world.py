"""合成测试夹具（仅用于测试，不混入真实城市数据层）。

夹具规模很小：200 m × 200 m 区域、4 个 100 m 源网格、若干建筑、2 个候选站点、2 个接收点。
所有坐标为 RD 米制（EPSG:28992），高程一律为 NAP。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable, Sequence

from lowair.presets import AIRCRAFT_TEMPLATES, DEFAULT_ROUTE_CONFIG, weather_snapshot_from_sample
from lowair.schemas import (
    AircraftConfig,
    Building,
    DemandCell,
    EvidenceStatus,
    GeometryScreenStatus,
    PermissionStatus,
    RdGeometry,
    Receiver,
    RouteConfig,
    Site,
    WeatherSnapshot,
)

BBOX = [0.0, 0.0, 200.0, 200.0]


def rect(x0: float, y0: float, x1: float, y1: float) -> RdGeometry:
    return RdGeometry(
        type="Polygon",
        coordinates=[[[x0, y0], [x1, y0], [x1, y1], [x0, y1], [x0, y0]]],
    )


def building(
    building_id: str,
    x0: float,
    y0: float,
    x1: float,
    y1: float,
    *,
    roof_max: float | None = 15.0,
    ground: float | None = 0.0,
    quality_flags: Sequence[str] = (),
) -> Building:
    return Building(
        building_id=building_id,
        footprint_rd=rect(x0, y0, x1, y1),
        ground_nap_m=ground,
        roof_max_nap_m=roof_max,
        source_year=2024,
        quality_flags=list(quality_flags),
        source_feature_id=f"fixture-{building_id}",
    )


def demand_cell(
    cell_id: str,
    x0: float,
    y0: float,
    x1: float,
    y1: float,
    *,
    population: float | None,
    receiver_id: str | None = None,
    unknown_fields: Sequence[str] = (),
    clip_fraction: float = 1.0,
) -> DemandCell:
    return DemandCell(
        cell_id=cell_id,
        polygon_rd=rect(x0, y0, x1, y1),
        year=2024,
        population_count=population,
        housing_count=None,
        unknown_fields=list(unknown_fields),
        clip_fraction=clip_fraction,
        demand_weight=float(population or 0.0),
        receiver_id=receiver_id,
    )


def site(
    site_id: str,
    roof_id: str,
    building_id: str,
    x: float,
    y: float,
    roof_nap_m: float,
    *,
    passed: bool = True,
    rejection_reasons: Sequence[str] = (),
) -> Site:
    return Site(
        site_id=site_id,
        roof_id=roof_id,
        building_id=building_id,
        position_rd=[float(x), float(y)],
        roof_nap_m=float(roof_nap_m),
        geometry_screen_status=GeometryScreenStatus.PASSED if passed else GeometryScreenStatus.REJECTED,
        rejection_reasons=list(rejection_reasons),
        permission_status=PermissionStatus.UNKNOWN,
        capacity_assumed=2.0,
        cost_assumed=1000.0,
    )


def receiver(
    receiver_id: str,
    roof_id: str,
    x: float,
    y: float,
    roof_nap_m: float,
    *,
    matched_cells: Sequence[str] = (),
    last_leg_distance_m_proxy: float | None = 30.0,
) -> Receiver:
    return Receiver(
        receiver_id=receiver_id,
        roof_id=roof_id,
        position_rd=[float(x), float(y)],
        roof_nap_m=float(roof_nap_m),
        matched_cells=list(matched_cells),
        last_leg_distance_m_proxy=last_leg_distance_m_proxy,
        evidence_status=EvidenceStatus.ASSUMED,
    )


def aircraft(**overrides) -> AircraftConfig:
    base = AIRCRAFT_TEMPLATES["teaching_quad_2kg"]
    return base.model_copy(update=overrides) if overrides else base


def weather(wind_speed_mps: float = 2.0) -> WeatherSnapshot:
    return weather_snapshot_from_sample(wind_speed_mps=wind_speed_mps)


def route_config(**overrides) -> RouteConfig:
    return DEFAULT_ROUTE_CONFIG.model_copy(update=overrides) if overrides else DEFAULT_ROUTE_CONFIG


@dataclass
class World:
    bbox: list[float] = field(default_factory=lambda: list(BBOX))
    buildings: list[Building] = field(default_factory=list)
    cells: list[DemandCell] = field(default_factory=list)
    candidates: list[Site] = field(default_factory=list)
    receivers: list[Receiver] = field(default_factory=list)


def base_world() -> World:
    """开阔世界：4 个源网格全覆盖，两个候选站点与两个接收点。"""
    cells = [
        demand_cell("c1", 0, 0, 100, 100, population=100.0, receiver_id="R1"),
        demand_cell("c2", 100, 0, 200, 100, population=200.0, receiver_id="R2"),
        demand_cell("c3", 0, 100, 100, 200, population=50.0, receiver_id="R1"),
        demand_cell("c4", 100, 100, 200, 200, population=0.0, receiver_id="R2"),
    ]
    buildings = [
        building("b_site_a", 40, 40, 60, 60, roof_max=15.0),
        building("b_site_b", 140, 40, 160, 60, roof_max=18.0),
        building("b_recv_1", 40, 140, 60, 160, roof_max=12.0),
        building("b_recv_2", 140, 140, 160, 160, roof_max=20.0),
    ]
    candidates = [
        site("S_A", "roof_a", "b_site_a", 50.0, 50.0, 15.0),
        site("S_B", "roof_b", "b_site_b", 150.0, 50.0, 18.0),
    ]
    receivers = [
        receiver("R1", "roof_r1", 50.0, 150.0, 12.0, matched_cells=["c1", "c3"]),
        receiver("R2", "roof_r2", 150.0, 150.0, 20.0, matched_cells=["c2", "c4"]),
    ]
    return World(buildings=buildings, cells=cells, candidates=candidates, receivers=receivers)


def walled_world() -> World:
    """一堵高墙把区域完全隔开：任何巡航平面路径都不存在。"""
    world = base_world()
    world.buildings.append(building("b_wall", 95, 0, 105, 200, roof_max=60.0))
    return world


def tower_world() -> World:
    """源建筑是巡航平面障碍（裙楼＋高塔）：只有出入站规则可以豁免它。"""
    world = base_world()
    world.buildings.append(building("b_tower", 90, 90, 110, 110, roof_max=60.0))
    world.candidates.append(site("S_T", "roof_t", "b_tower", 100.0, 100.0, 20.0))
    return world


def unknown_world() -> World:
    """c2 人口未知：unknown 区域不可通行，也绝不等于 0 人。"""
    world = base_world()
    world.cells[1] = demand_cell("c2", 100, 0, 200, 100, population=None, receiver_id="R2")
    return world


def missing_height_world() -> World:
    """一栋缺高度建筑横在中间：按全高度障碍处理。"""
    world = base_world()
    world.buildings.append(building("b_noh", 95, 0, 105, 200, roof_max=None, quality_flags=["missing_height"]))
    return world


def pinch_world() -> World:
    """对角夹缝：两个相邻对角细网格被占，斜穿它们的公共角点必须被禁止。

    需要 ``buffer_m=0``，否则缓冲区会连带覆盖相邻细网格。
    栅格原点为 (-10, -10)、步长 5 m：
    - 被占细网格 A=(20,20) 覆盖 x∈[90,95]、y∈[90,95]
    - 被占细网格 B=(21,21) 覆盖 x∈[95,100]、y∈[95,100]
    - 起点细网格 (21,20) 中心 (92.5, 97.5)，终点细网格 (20,21) 中心 (97.5, 92.5)
    """
    world = World()
    world.cells = [
        demand_cell("c1", 0, 0, 200, 200, population=100.0, receiver_id="R1"),
    ]
    world.buildings = [
        building("b_platform", 0, 0, 200, 200, roof_max=5.0),
        building("b_block_a", 90.5, 90.5, 94.5, 94.5, roof_max=60.0),
        building("b_block_b", 95.5, 95.5, 99.5, 99.5, roof_max=60.0),
    ]
    world.candidates = [site("S_P", "roof_p", "b_platform", 92.5, 97.5, 5.0)]
    world.receivers = [receiver("R1", "roof_p2", 97.5, 92.5, 5.0, matched_cells=["c1"])]
    return world
