"""端点解析、路径提取、平滑与独立几何复核。

起终段规则（03 §4）：

- 竖直段从屋面真值高程（NAP）爬升到巡航平面；巡航平面必须高于两端有效起飞平面
  （屋面高程 + ``vertical_clearance_m``）。
- 只有所属有效起降屋面下方的**支撑建筑**可以按出入站规则豁免；源/目标建筑绝不会从全路径障碍集中删除。
- 起终竖直段核验屋顶边界（点位必须落在支撑建筑轮廓内）、相邻建筑（竖直段不得穿过邻楼棱柱）
  与数据质量（缺高度建筑不能当 0 m）。
- 即使全部通过，结果也只是“建筑模型内路径可行”，不证明现实净空或全程 AGL 限制。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Sequence

import numpy as np
import shapely
from shapely.geometry import LineString, Point

from ..roofs.geometry import NEAR_MAX_TOLERANCE_M
from .geometry import GeometryIndex
from .graph import GridGraph, SourceSearch, search_from
from .grid import SpatialModel

#: 端点到最近可通行细网格的最大连接距离（米）。连接线必须在巡航平面内独立复核。
ENDPOINT_CONNECT_RADIUS_M = 50.0

#: 屋面点位允许偏离支撑建筑轮廓的距离（米）。LoD0 轮廓与 LoD2.2 屋面可能存在细微出入，
#: 但支撑建筑判定必须保守：超过该距离即视为数据不一致，端点不能连接。
ROOF_BOUNDARY_TOLERANCE_M = 1.0

#: 屋面高程允许高出支撑建筑 roof_max 的容差（米）；与 D2 的 NEAR_MAX_TOLERANCE_M 统一。
ROOF_MAX_TOLERANCE_M = NEAR_MAX_TOLERANCE_M

#: D4：端点支撑建筑屋面必须位于父楼最高屋面顶部该容差内（与 NEAR_MAX_TOLERANCE_M 一致）。
ROOF_TOP_TOLERANCE_M = NEAR_MAX_TOLERANCE_M

#: 平滑时每次从锚点向前看的最大节点数。
SMOOTH_LOOKAHEAD = 24

#: 捷径代价比较容差（D5）。
SHORTCUT_COST_TOLERANCE = 1e-9

#: 端点候选细网格数量上限。
MAX_ENDPOINT_CANDIDATES = 512

# 端点/路径失败原因（内部枚举，映射到冻结 ErrorCode）。
ISSUE_OK = "ok"
ISSUE_MISSING_HEIGHT = "missing_height"
ISSUE_NO_SUPPORT = "no_supporting_building"
ISSUE_OUTSIDE_SUPPORT = "outside_supporting_footprint"
ISSUE_ROOF_ABOVE_BUILDING = "roof_above_building_max"
ISSUE_ROOF_BELOW_BUILDING = "roof_below_building_max"
ISSUE_SUPPORT_BLOCKS_CRUISE = "support_building_blocks_cruise"
ISSUE_TAKEOFF_ABOVE_CRUISE = "cruise_not_above_takeoff_plane"
ISSUE_VERTICAL_CONFLICT = "vertical_segment_through_neighbour"
ISSUE_UNKNOWN_POPULATION = "endpoint_in_unknown_population"
ISSUE_NO_FREE_NODE = "no_free_cell_within_connect_radius"
ISSUE_NO_PATH = "no_path"
ISSUE_CONFLICT = "geometric_conflict_after_recheck"


@dataclass(frozen=True)
class Endpoint:
    """起降端点（候选站点或接收屋顶）。高程一律为 NAP。"""

    endpoint_id: str
    x: float
    y: float
    roof_nap_m: float
    supporting_building_id: str | None
    kind: str = "site"


@dataclass(frozen=True)
class EndpointResolution:
    endpoint_id: str
    ok: bool
    issue: str
    node: int = -1
    node_xy: tuple[float, float] | None = None
    connection_m: float = 0.0
    conflicts: tuple[str, ...] = ()
    detail: str = ""
    vertical_ok: bool = False


@dataclass
class PlannedPath:
    """plan_route 的结果。失败时也返回明确原因，不返回静默的空路径。"""

    ok: bool
    issue: str
    detail: str
    source: EndpointResolution
    target: EndpointResolution
    cell_path: list[int] = field(default_factory=list)
    cruise_points: list[tuple[float, float]] = field(default_factory=list)
    polyline_xyz: list[list[float]] = field(default_factory=list)
    horizontal_m: float = 0.0
    vertical_m: float = 0.0
    climb_m: float = 0.0
    descent_m: float = 0.0
    obstacle_conflicts: int = 0
    conflict_building_ids: list[str] = field(default_factory=list)
    corner_cut: bool = False
    vertical_segment_ok: bool = False
    endpoint_connected: bool = False
    smoothed: bool = False
    smoothed_revalidated: bool = False


def _fail(
    endpoint: Endpoint,
    issue: str,
    detail: str = "",
    conflicts: Sequence[str] = (),
    vertical_ok: bool = False,
) -> EndpointResolution:
    return EndpointResolution(
        endpoint_id=endpoint.endpoint_id,
        ok=False,
        issue=issue,
        conflicts=tuple(conflicts),
        detail=detail,
        vertical_ok=vertical_ok,
    )


def candidate_cells(
    spec,
    x: float,
    y: float,
    radius_m: float,
    limit: int = MAX_ENDPOINT_CANDIDATES,
) -> list[tuple[float, int]]:
    """按 (距离, 细网格索引) 确定性排序的候选细网格。"""
    r0, r1, c0, c1 = spec.index_range((x - radius_m, y - radius_m, x + radius_m, y + radius_m))
    indices = spec.flat_indices(r0, r1, c0, c1)
    if indices.size == 0:
        return []
    cols = indices % spec.nx
    rows = indices // spec.nx
    centre_x = spec.minx + (cols + 0.5) * spec.step
    centre_y = spec.miny + (rows + 0.5) * spec.step
    distance = np.hypot(centre_x - float(x), centre_y - float(y))
    keep = distance <= float(radius_m)
    if not keep.any():
        return []
    kept_distance = distance[keep]
    kept_index = indices[keep]
    order = np.lexsort((kept_index, kept_distance))
    return [(float(kept_distance[i]), int(kept_index[i])) for i in order[:limit]]


def resolve_endpoint(
    model: SpatialModel,
    graph: GridGraph,
    endpoint: Endpoint,
    *,
    connect_radius_m: float = ENDPOINT_CONNECT_RADIUS_M,
    max_candidates: int = MAX_ENDPOINT_CANDIDATES,
    vertical_use_buffer: bool = True,
) -> EndpointResolution:
    """核验端点数据质量、竖直段与连接线，并解析到最近的可通行细网格。"""
    geometry: GeometryIndex = model.geometry
    spec = model.spec
    x = float(endpoint.x)
    y = float(endpoint.y)
    roof_nap = float(endpoint.roof_nap_m)

    support_id = endpoint.supporting_building_id
    if not support_id:
        return _fail(endpoint, ISSUE_NO_SUPPORT, "端点没有可识别的支撑建筑")
    support = geometry.obstacle(support_id)
    if support is None:
        return _fail(endpoint, ISSUE_NO_SUPPORT, f"支撑建筑 {support_id} 不在障碍集中")
    if support.missing_height:
        return _fail(endpoint, ISSUE_MISSING_HEIGHT, f"支撑建筑 {support_id} 缺高度，按全高度障碍处理")

    if support.footprint.distance(Point(x, y)) > ROOF_BOUNDARY_TOLERANCE_M:
        return _fail(endpoint, ISSUE_OUTSIDE_SUPPORT, f"点位不在支撑建筑 {support_id} 轮廓内")
    if roof_nap > float(support.roof_max_nap_m) + ROOF_MAX_TOLERANCE_M:
        return _fail(
            endpoint,
            ISSUE_ROOF_ABOVE_BUILDING,
            f"屋面高程 {roof_nap} 高于支撑建筑 roof_max {support.roof_max_nap_m}",
        )
    # D4：支撑建筑例外只适用于“同一有效屋面（顶部 1 m 内且不阻挡巡航平面）”的出入站。
    if roof_nap < float(support.roof_max_nap_m) - ROOF_TOP_TOLERANCE_M:
        return _fail(
            endpoint,
            ISSUE_ROOF_BELOW_BUILDING,
            f"屋面高程 {roof_nap} 低于支撑建筑 {support_id} 最高屋面 "
            f"{support.roof_max_nap_m} 超过 {ROOF_TOP_TOLERANCE_M} m 容差",
        )
    if not float(model.cruise_nap_m) > float(support.roof_max_nap_m) + float(
        model.vertical_clearance_m
    ):
        return _fail(
            endpoint,
            ISSUE_SUPPORT_BLOCKS_CRUISE,
            f"支撑建筑 {support_id} 的棱柱顶 {float(support.roof_max_nap_m) + float(model.vertical_clearance_m)}"
            f" 不低于巡航平面 {model.cruise_nap_m}",
        )

    takeoff_plane = roof_nap + model.vertical_clearance_m
    if not model.cruise_nap_m > takeoff_plane:
        return _fail(
            endpoint,
            ISSUE_TAKEOFF_ABOVE_CRUISE,
            f"巡航平面 {model.cruise_nap_m} 不高于起飞平面 {takeoff_plane}",
        )

    vertical_conflicts = geometry.vertical_hits(
        x, y, roof_nap, exclude={support_id}, use_buffer=vertical_use_buffer
    )
    if vertical_conflicts:
        return _fail(
            endpoint,
            ISSUE_VERTICAL_CONFLICT,
            "竖直段穿过相邻建筑棱柱",
            conflicts=vertical_conflicts,
        )
    vertical_ok = True

    passable = model.passable()
    support_cells = model.cells_of_geometry(support.buffered)
    unknown_rejections = 0
    obstacle_rejections = 0
    first_detail = ""
    for distance, cell in candidate_cells(spec, x, y, connect_radius_m, max_candidates):
        if not passable[cell]:
            if model.grid.unknown[cell] and not model.grid.blocked[cell]:
                unknown_rejections += 1
                first_detail = first_detail or "端点附近细网格人口未知"
            else:
                obstacle_rejections += 1
                first_detail = first_detail or "端点附近细网格被缓冲障碍占据"
            continue
        node = int(graph.node_index[cell])
        if node < 0:
            obstacle_rejections += 1
            continue
        centre = spec.cell_center(cell)
        if distance <= 1e-9:
            # D4：水平连接线不再豁免支撑建筑；合法支撑建筑（顶部 1 m 内且不阻挡巡航）本身
            # 不在巡航平面障碍集中，因此无需也不得整栋免责。
            line_conflicts = geometry.segment_hits(Point(x, y))
            touches_unknown = (
                not model.allow_unknown_passage and geometry.point_in_unknown(x, y)
            )
            crossed_cells = model.cells_touched(Point(x, y))
        else:
            line = LineString([(x, y), centre])
            line_conflicts = geometry.segment_hits(line)
            touches_unknown = (
                not model.allow_unknown_passage and geometry.segment_hits_unknown(line)
            )
            crossed_cells = model.cells_touched(line)
        if line_conflicts:
            obstacle_rejections += 1
            first_detail = first_detail or f"连接线与缓冲障碍相交: {','.join(line_conflicts)}"
            continue
        if touches_unknown:
            unknown_rejections += 1
            first_detail = first_detail or "连接线接触 unknown 人口区"
            continue
        foreign_cells = [int(item) for item in crossed_cells if not support_cells[int(item)]]
        if foreign_cells:
            obstacle_rejections += 1
            first_detail = first_detail or "连接线穿过非支撑建筑的不可通行细网格"
            continue
        return EndpointResolution(
            endpoint_id=endpoint.endpoint_id,
            ok=True,
            issue=ISSUE_OK,
            node=node,
            node_xy=centre,
            connection_m=float(distance),
            detail=f"connection_m={distance:.3f}",
            vertical_ok=vertical_ok,
        )

    if unknown_rejections > 0 and obstacle_rejections == 0:
        return _fail(
            endpoint, ISSUE_UNKNOWN_POPULATION, first_detail or "端点附近人口未知", vertical_ok=vertical_ok
        )
    return _fail(
        endpoint,
        ISSUE_NO_FREE_NODE,
        first_detail or "连接半径内没有可通行细网格",
        vertical_ok=vertical_ok,
    )


def _has_corner_cut(model: SpatialModel, cell_path: Sequence[int]) -> bool:
    """独立复核：斜向步进是否穿过两个不可通行的正交邻格。"""
    spec = model.spec
    passable = model.passable()
    for first, second in zip(cell_path[:-1], cell_path[1:]):
        row_a, col_a = divmod(int(first), spec.nx)
        row_b, col_b = divmod(int(second), spec.nx)
        if row_a != row_b and col_a != col_b:
            side_a = row_a * spec.nx + col_b
            side_b = row_b * spec.nx + col_a
            if not (passable[side_a] and passable[side_b]):
                return True
    return False


def _dedupe(points: Sequence[tuple[float, float]]) -> list[tuple[float, float]]:
    result: list[tuple[float, float]] = []
    for point in points:
        if not result or (abs(result[-1][0] - point[0]) > 1e-9 or abs(result[-1][1] - point[1]) > 1e-9):
            result.append((float(point[0]), float(point[1])))
    return result


def _polyline_length(points: Sequence[tuple[float, float]]) -> float:
    total = 0.0
    for (x0, y0), (x1, y1) in zip(points[:-1], points[1:]):
        total += math.hypot(x1 - x0, y1 - y0)
    return float(total)


def _resolve_weights(model: SpatialModel, cost_model=None, policy=None, risk_lambda: float = 0.0):
    """取得与搜索一致的细网格节点权重（与 ``build_cost_model`` 同口径）。"""
    if cost_model is not None:
        return np.asarray(cost_model.weights, dtype=float)
    if policy is None:
        return np.ones(model.spec.size, dtype=float)
    from ..risk.policy import build_cost_model

    return np.asarray(
        build_cost_model(
            model.grid.density_cost,
            model.population_reference,
            policy,
            float(risk_lambda),
        ).weights,
        dtype=float,
    )


def _segment_generalized_cost(
    p0: tuple[float, float],
    p1: tuple[float, float],
    spec,
    weights: np.ndarray,
) -> float:
    """单条线段在细网格权重场上的广义代价（与图搜索边权同口径）。

    图搜索的边代价为 ``L × (w_a + w_b) / 2``；对任意直线段，按线段与细网格边界
    的交点切成若干区间，每个区间取其中点所在细网格的权重，得到同一分段常值密度场
    上的线积分。相邻格心之间的栅格边会被切成两个半段，退化为完全相同的
    ``L × (w_a + w_b) / 2``；捷径则按实际穿过的各细网格长度加权。
    """
    x0, y0 = float(p0[0]), float(p0[1])
    x1, y1 = float(p1[0]), float(p1[1])
    dx = x1 - x0
    dy = y1 - y0
    length = math.hypot(dx, dy)
    if length <= 0.0:
        return 0.0
    eps = 1e-12
    cuts: list[float] = [0.0, 1.0]
    if abs(dx) > eps:
        lo, hi = (x0, x1) if x0 < x1 else (x1, x0)
        k0 = int(math.floor((lo - spec.minx) / spec.step)) + 1
        k1 = int(math.ceil((hi - spec.minx) / spec.step)) - 1
        for k in range(k0, k1 + 1):
            t = (spec.minx + k * spec.step - x0) / dx
            if eps < t < 1.0 - eps:
                cuts.append(t)
    if abs(dy) > eps:
        lo, hi = (y0, y1) if y0 < y1 else (y1, y0)
        k0 = int(math.floor((lo - spec.miny) / spec.step)) + 1
        k1 = int(math.ceil((hi - spec.miny) / spec.step)) - 1
        for k in range(k0, k1 + 1):
            t = (spec.miny + k * spec.step - y0) / dy
            if eps < t < 1.0 - eps:
                cuts.append(t)
    cuts.sort()
    # 去重（同一点同时穿过竖/横网格线时只保留一个切割点）。
    unique = [cuts[0]]
    for value in cuts[1:]:
        if value - unique[-1] > 1e-12:
            unique.append(value)
        elif value > unique[-1]:
            unique[-1] = value
    ts = np.asarray(unique, dtype=float)
    intervals = np.diff(ts)
    mids = (ts[:-1] + ts[1:]) / 2.0
    xs = x0 + dx * mids
    ys = y0 + dy * mids
    cols = np.floor((xs - spec.minx) / spec.step).astype(np.int64)
    rows = np.floor((ys - spec.miny) / spec.step).astype(np.int64)
    inside = (cols >= 0) & (cols < spec.nx) & (rows >= 0) & (rows < spec.ny)
    local = np.ones(mids.shape, dtype=float)
    if inside.any():
        local[inside] = weights[rows[inside] * spec.nx + cols[inside]]
    return float(np.dot(intervals, local) * length)


def generalized_polyline_cost(
    points: Sequence[tuple[float, float]],
    model: SpatialModel,
    *,
    cost_model=None,
    policy=None,
    risk_lambda: float = 0.0,
) -> float:
    """折线的广义代价（D5 平滑准则与图搜索同口径）。

    ``cost_model`` 优先（plan_route 直接传 ``graph.cost_model``）；
    否则按 ``policy`` 与 ``risk_lambda`` 复用模型密度场与参考密度构造同样权重；
    两者都缺省时退化为最短策略（权重恒 1，即欧氏长度）。
    """
    if len(points) < 2:
        return 0.0
    weights = _resolve_weights(model, cost_model, policy, risk_lambda)
    total = 0.0
    for first, second in zip(points[:-1], points[1:]):
        total += _segment_generalized_cost(first, second, model.spec, weights)
    return float(total)


def smooth_polyline(
    points: Sequence[tuple[float, float]],
    model: SpatialModel,
    lookahead: int = SMOOTH_LOOKAHEAD,
    *,
    cost_model=None,
    policy=None,
    risk_lambda: float = 0.0,
) -> list[tuple[float, float]]:
    """贪心视线平滑：只接受同时通过几何复核与广义代价不增的捷径（D5）。

    1. 与“路径禁入几何”（缓冲障碍 ∪ unknown）不相交——独立几何复核的标准；
    2. 不接触任何不可通行细网格——与 8 邻域禁止对角穿角保持一致；
    3. 同一参考密度/密度场下广义代价不增（容差 ``SHORTCUT_COST_TOLERANCE``）：
       shortest 为长度不增，low_exposure 为 ``Σ L×(1+λρ_norm)`` 不增，
       评估权重与图搜索完全同口径（见 ``generalized_polyline_cost``）。

    这里只做候选筛选；平滑结果必须在 plan_route 里再做一次独立几何复核，
    复核失败就退回未平滑的栅格路径。
    """
    if len(points) < 3:
        return list(points)
    spec = model.spec
    weights = _resolve_weights(model, cost_model, policy, risk_lambda)
    unit_weights = bool(np.all(weights == 1.0))
    geometry = model.geometry
    prefix = [0.0]
    for first, second in zip(points[:-1], points[1:]):
        if unit_weights:
            step_cost = math.hypot(second[0] - first[0], second[1] - first[1])
        else:
            step_cost = _segment_generalized_cost(first, second, spec, weights)
        prefix.append(prefix[-1] + step_cost)
    kept = [0]
    anchor = 0
    count = len(points)
    while anchor < count - 1:
        last = min(count - 1, anchor + int(lookahead))
        if last <= anchor + 1:
            kept.append(anchor + 1)
            anchor += 1
            continue
        targets = np.arange(anchor + 2, last + 1, dtype=np.int64)
        coords = np.empty((targets.size, 2, 2), dtype=float)
        coords[:, 0, 0] = points[anchor][0]
        coords[:, 0, 1] = points[anchor][1]
        for position, target in enumerate(targets):
            coords[position, 1, 0] = points[int(target)][0]
            coords[position, 1, 1] = points[int(target)][1]
        lines = shapely.linestrings(coords)
        clear = geometry.lines_clear(lines) & model.lines_clear_of_cells(lines)
        if not clear.any():
            kept.append(anchor + 1)
            anchor += 1
            continue
        chosen: int | None = None
        # 从最远可见目标向前尝试：只接受广义代价不增的捷径。
        for position in np.flatnonzero(clear)[::-1]:
            target = int(targets[int(position)])
            if unit_weights:
                new_cost = math.hypot(
                    points[target][0] - points[anchor][0],
                    points[target][1] - points[anchor][1],
                )
            else:
                new_cost = _segment_generalized_cost(
                    points[anchor], points[target], spec, weights
                )
            old_cost = prefix[target] - prefix[anchor]
            if new_cost <= old_cost + SHORTCUT_COST_TOLERANCE:
                chosen = target
                break
        if chosen is None:
            kept.append(anchor + 1)
            anchor += 1
        else:
            kept.append(chosen)
            anchor = chosen
    return [points[index] for index in kept]


def _failure(
    issue: str,
    detail: str,
    source: EndpointResolution,
    target: EndpointResolution,
    *,
    vertical_segment_ok: bool,
    endpoint_connected: bool,
    conflicts: int = 0,
    conflict_ids: Sequence[str] = (),
    cell_path: Sequence[int] = (),
    corner_cut: bool = False,
) -> PlannedPath:
    return PlannedPath(
        ok=False,
        issue=issue,
        detail=detail,
        source=source,
        target=target,
        cell_path=list(cell_path),
        obstacle_conflicts=int(conflicts),
        conflict_building_ids=list(conflict_ids),
        corner_cut=bool(corner_cut),
        vertical_segment_ok=bool(vertical_segment_ok),
        endpoint_connected=bool(endpoint_connected),
        smoothed=False,
        smoothed_revalidated=False,
    )


def plan_route(
    model: SpatialModel,
    graph: GridGraph,
    source: Endpoint,
    target: Endpoint,
    *,
    search: SourceSearch | None = None,
    source_resolution: EndpointResolution | None = None,
    target_resolution: EndpointResolution | None = None,
    connect_radius_m: float = ENDPOINT_CONNECT_RADIUS_M,
    smooth: bool = True,
    lookahead: int = SMOOTH_LOOKAHEAD,
    vertical_use_buffer: bool = True,
) -> PlannedPath:
    """在固定巡航平面上规划一条 site→receiver 路径并做独立几何复核。

    结果只表示“建筑模型内路径可行”，不表示现实净空、真实空域或运行许可。
    """
    if source_resolution is None:
        source_resolution = resolve_endpoint(
            model, graph, source, connect_radius_m=connect_radius_m, vertical_use_buffer=vertical_use_buffer
        )
    if target_resolution is None:
        target_resolution = resolve_endpoint(
            model, graph, target, connect_radius_m=connect_radius_m, vertical_use_buffer=vertical_use_buffer
        )

    both_vertical_ok = bool(source_resolution.vertical_ok and target_resolution.vertical_ok)

    if not source_resolution.ok:
        return _failure(
            source_resolution.issue,
            f"source {source.endpoint_id}: {source_resolution.detail}",
            source_resolution,
            target_resolution,
            vertical_segment_ok=both_vertical_ok,
            endpoint_connected=False,
            conflicts=len(source_resolution.conflicts),
            conflict_ids=source_resolution.conflicts,
        )
    if not target_resolution.ok:
        return _failure(
            target_resolution.issue,
            f"target {target.endpoint_id}: {target_resolution.detail}",
            source_resolution,
            target_resolution,
            vertical_segment_ok=both_vertical_ok,
            endpoint_connected=False,
            conflicts=len(target_resolution.conflicts),
            conflict_ids=target_resolution.conflicts,
        )

    geometry = model.geometry
    source_support = source.supporting_building_id or ""
    target_support = target.supporting_building_id or ""

    if search is None:
        search = search_from(graph, source_resolution.node)
    node_path = search.path(target_resolution.node)
    if node_path is None:
        return _failure(
            ISSUE_NO_PATH,
            "源与目标在可通行图上不连通",
            source_resolution,
            target_resolution,
            vertical_segment_ok=True,
            endpoint_connected=True,
        )

    cell_path = [graph.node_cell(node) for node in node_path]
    corner_cut = _has_corner_cut(model, cell_path)

    source_xy = (float(source.x), float(source.y))
    target_xy = (float(target.x), float(target.y))
    raw_points = _dedupe(
        [source_xy] + [graph.node_xy(node) for node in node_path] + [target_xy]
    )

    final_points = raw_points
    smoothed = False

    if len(node_path) == 1 and source_xy != target_xy:
        direct = LineString([source_xy, target_xy])
        direct_hits = geometry.segment_hits(direct)
        direct_unknown = (
            not model.allow_unknown_passage and geometry.segment_hits_unknown(direct)
        )
        direct_cells = model.cells_touched(direct)
        source_cells = model.cells_of_geometry(
            geometry.obstacle(source_support).buffered if geometry.obstacle(source_support) else None
        )
        target_cells = model.cells_of_geometry(
            geometry.obstacle(target_support).buffered if geometry.obstacle(target_support) else None
        )
        foreign = [
            int(item)
            for item in direct_cells
            if not source_cells[int(item)] and not target_cells[int(item)]
        ]
        direct_cost = generalized_polyline_cost(
            [source_xy, target_xy], model, cost_model=graph.cost_model
        )
        raw_cost = generalized_polyline_cost(
            raw_points, model, cost_model=graph.cost_model
        )
        if (
            not direct_hits
            and not direct_unknown
            and not foreign
            and direct_cost <= raw_cost + SHORTCUT_COST_TOLERANCE
        ):
            final_points = [source_xy, target_xy]
            smoothed = True

    if smooth and final_points is raw_points and len(raw_points) >= 4:
        interior = raw_points[1:-1]
        smoothed_interior = smooth_polyline(
            interior, model, lookahead=lookahead, cost_model=graph.cost_model
        )
        if len(smoothed_interior) < len(interior):
            candidate = _dedupe([raw_points[0]] + smoothed_interior + [raw_points[-1]])
            final_points = candidate
            smoothed = True

    conflicts, conflict_ids = geometry.conflict_report(final_points)
    if conflicts and smoothed and final_points is not raw_points:
        # 平滑结果未通过独立复核：退回未平滑的栅格路径并重新复核。
        final_points = raw_points
        smoothed = False
        conflicts, conflict_ids = geometry.conflict_report(final_points)

    if conflicts:
        return _failure(
            ISSUE_CONFLICT,
            "独立几何复核发现线段与缓冲障碍相交",
            source_resolution,
            target_resolution,
            vertical_segment_ok=True,
            endpoint_connected=True,
            conflicts=conflicts,
            conflict_ids=conflict_ids,
            cell_path=cell_path,
            corner_cut=corner_cut,
        )

    horizontal_m = _polyline_length(final_points)
    climb_m = float(model.cruise_nap_m) - float(source.roof_nap_m)
    descent_m = float(model.cruise_nap_m) - float(target.roof_nap_m)
    polyline: list[list[float]] = [
        [source_xy[0], source_xy[1], float(source.roof_nap_m)],
        [source_xy[0], source_xy[1], float(model.cruise_nap_m)],
    ]
    for point in final_points[1:-1]:
        polyline.append([point[0], point[1], float(model.cruise_nap_m)])
    polyline.append([target_xy[0], target_xy[1], float(model.cruise_nap_m)])
    polyline.append([target_xy[0], target_xy[1], float(target.roof_nap_m)])

    return PlannedPath(
        ok=True,
        issue=ISSUE_OK,
        detail="",
        source=source_resolution,
        target=target_resolution,
        cell_path=cell_path,
        cruise_points=final_points,
        polyline_xyz=polyline,
        horizontal_m=horizontal_m,
        vertical_m=climb_m + descent_m,
        climb_m=climb_m,
        descent_m=descent_m,
        obstacle_conflicts=0,
        conflict_building_ids=[],
        corner_cut=corner_cut,
        vertical_segment_ok=True,
        endpoint_connected=True,
        smoothed=smoothed,
        smoothed_revalidated=True,
    )
