"""障碍几何索引与独立几何复核。

保守棱柱模型（03 §4）：

- 建筑 footprint 外扩 ``buffer_m`` 后构成水平范围，竖直方向取
  ``[地面, roof_max_nap_m + vertical_clearance_m]``。
- ``roof_max_nap_m + vertical_clearance_m >= cruise_nap_m`` 时该棱柱在巡航平面不可穿越。
- 缺高度建筑（``roof_max_nap_m is None``）不能当 0 m：保守作为所有研究高度下的障碍，并标记数据不足。

这里的复核与栅格化完全独立：栅格用于搜索，复核用原始缓冲几何逐段重算，
任何一条线段或竖直段与缓冲障碍相交都会被记录为冲突。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Iterable, Sequence

import numpy as np
import shapely
from shapely import STRtree
from shapely.geometry import LineString, Point, Polygon
from shapely.geometry.base import BaseGeometry
from shapely.ops import unary_union

from ..risk.population import polygonal_part, rd_geometry_to_shapely
from ..schemas import Building


@dataclass(frozen=True)
class Obstacle:
    """单栋建筑的保守棱柱。"""

    building_id: str
    footprint: BaseGeometry
    buffered: BaseGeometry
    roof_max_nap_m: float | None
    ground_nap_m: float | None
    missing_height: bool
    blocks_cruise: bool
    blocks_all_altitudes: bool

    def top_nap_m(self, vertical_clearance_m: float) -> float:
        """棱柱顶面（保守包络）NAP 高程；缺高度时为 +inf。"""
        if self.roof_max_nap_m is None:
            return math.inf
        return float(self.roof_max_nap_m) + float(vertical_clearance_m)


def build_obstacles(
    buildings: Iterable[Building],
    *,
    cruise_nap_m: float,
    vertical_clearance_m: float,
    buffer_m: float,
) -> tuple[list[Obstacle], list[str]]:
    """构造障碍列表，返回 (障碍, 跳过原因)。"""
    obstacles: list[Obstacle] = []
    skipped: list[str] = []
    for building in buildings:
        try:
            footprint = polygonal_part(rd_geometry_to_shapely(building.footprint_rd))
        except Exception as error:  # noqa: BLE001 - 数据问题必须显式记录，不能静默修补
            skipped.append(f"{building.building_id}:footprint_invalid:{error}")
            continue
        if footprint.is_empty or float(footprint.area) <= 0.0:
            skipped.append(f"{building.building_id}:footprint_empty")
            continue
        buffered = footprint.buffer(float(buffer_m)) if buffer_m > 0 else footprint
        if not buffered.is_valid:
            buffered = shapely.make_valid(buffered)
        roof_max = building.roof_max_nap_m
        missing_height = roof_max is None
        blocks_cruise = bool(missing_height or (float(roof_max) + float(vertical_clearance_m) >= float(cruise_nap_m)))
        obstacles.append(
            Obstacle(
                building_id=building.building_id,
                footprint=footprint,
                buffered=buffered,
                roof_max_nap_m=None if roof_max is None else float(roof_max),
                ground_nap_m=None if building.ground_nap_m is None else float(building.ground_nap_m),
                missing_height=missing_height,
                blocks_cruise=blocks_cruise,
                blocks_all_altitudes=missing_height,
            )
        )
    return obstacles, skipped


class GeometryIndex:
    """缓冲障碍与 unknown 区域的空间索引。"""

    def __init__(
        self,
        obstacles: Sequence[Obstacle],
        *,
        vertical_clearance_m: float,
        unknown_region: BaseGeometry | None = None,
        unknown_blocks_paths: bool = True,
    ) -> None:
        self.obstacles: list[Obstacle] = list(obstacles)
        self.vertical_clearance_m = float(vertical_clearance_m)
        self._by_id = {obstacle.building_id: obstacle for obstacle in self.obstacles}
        self._geoms = [obstacle.buffered for obstacle in self.obstacles]
        self._tree = STRtree(self._geoms) if self._geoms else None
        self._footprints = [obstacle.footprint for obstacle in self.obstacles]
        self._footprint_tree = STRtree(self._footprints) if self._footprints else None

        blocking = [obstacle.buffered for obstacle in self.obstacles if obstacle.blocks_cruise]
        self.cruise_union: BaseGeometry = unary_union(blocking) if blocking else Polygon()
        self.cruise_union_prepared = self.cruise_union
        shapely.prepare(self.cruise_union_prepared)

        self.unknown_region: BaseGeometry = unknown_region if unknown_region is not None else Polygon()
        self.unknown_region_prepared = self.unknown_region
        if not self.unknown_region.is_empty:
            shapely.prepare(self.unknown_region_prepared)

        path_forbidden = [self.cruise_union]
        if unknown_blocks_paths and not self.unknown_region.is_empty:
            path_forbidden.append(self.unknown_region)
        self.path_forbidden: BaseGeometry = (
            unary_union([part for part in path_forbidden if not part.is_empty])
            if any(not part.is_empty for part in path_forbidden)
            else Polygon()
        )
        self.path_forbidden_prepared = self.path_forbidden
        if not self.path_forbidden.is_empty:
            shapely.prepare(self.path_forbidden_prepared)

    # ------------------------------------------------------------------ 查询

    def obstacle(self, building_id: str) -> Obstacle | None:
        return self._by_id.get(building_id)

    def supporting_building(
        self,
        x: float,
        y: float,
        roof_nap_m: float,
        tolerance_m: float = 0.5,
    ) -> str | None:
        """按点位落在哪栋建筑轮廓内确定支撑建筑；多栋时取 roof_max 最接近屋面高程者。"""
        if self._footprint_tree is None:
            return None
        probe = Point(float(x), float(y)).buffer(float(tolerance_m))
        indices = np.asarray(self._footprint_tree.query(probe, predicate="intersects")).ravel()
        candidates = [self.obstacles[int(index)] for index in indices]
        if not candidates:
            return None
        best: tuple[float, str] | None = None
        for obstacle in candidates:
            if obstacle.roof_max_nap_m is None:
                gap = math.inf
            else:
                gap = abs(float(obstacle.roof_max_nap_m) - float(roof_nap_m))
            key = (gap, obstacle.building_id)
            if best is None or key < best:
                best = key
        return None if best is None else best[1]

    def segment_hits(self, line: BaseGeometry) -> list[str]:
        """巡航层线段命中的缓冲障碍（仅统计在巡航平面不可穿越的棱柱）。

        D4：不再提供任何建筑免责；合法支撑建筑（顶部 1 m 内且不阻挡巡航平面）
        本身不在巡航平面障碍集中。
        """
        if self._tree is None or line.is_empty:
            return []
        indices = self._tree.query(line, predicate="intersects")
        hits = {
            self.obstacles[int(index)].building_id
            for index in np.asarray(indices).ravel()
            if self.obstacles[int(index)].blocks_cruise
        }
        return sorted(hits)

    def segment_hits_unknown(self, line: BaseGeometry) -> bool:
        """线段是否接触 unknown 空间区。"""
        if line.is_empty or self.unknown_region.is_empty:
            return False
        return bool(shapely.intersects(line, self.unknown_region_prepared))

    def vertical_hits(
        self,
        x: float,
        y: float,
        z_low_nap_m: float,
        exclude: Iterable[str] = (),
        use_buffer: bool = True,
    ) -> list[str]:
        """竖直段 [z_low, 巡航平面] 穿过的相邻建筑棱柱。

        棱柱覆盖 z <= roof_max + vertical_clearance；竖直段自 z_low 起，
        因此只要包络顶 >= z_low 且平面位置落在轮廓内即为冲突。

        ``use_buffer=True``（默认，保守）时使用与巡航平面相同的水平缓冲轮廓，
        即“相邻建筑的保守包络”也不得被竖直段穿过；``use_buffer=False`` 时只检查
        建筑真实轮廓（严格意义的“不穿邻楼”）。规范未明确竖直段是否套用巡航平面缓冲，
        因此该选择被显式暴露而不是隐藏。
        """
        tree = self._tree if use_buffer else self._footprint_tree
        if tree is None:
            return []
        excluded = set(exclude)
        point = Point(float(x), float(y))
        indices = tree.query(point, predicate="intersects")
        hits: set[str] = set()
        for index in np.asarray(indices).ravel():
            obstacle = self.obstacles[int(index)]
            if obstacle.building_id in excluded:
                continue
            if obstacle.blocks_all_altitudes or obstacle.top_nap_m(self.vertical_clearance_m) >= float(z_low_nap_m):
                hits.add(obstacle.building_id)
        return sorted(hits)

    def point_in_unknown(self, x: float, y: float) -> bool:
        if self.unknown_region.is_empty:
            return False
        return bool(shapely.intersects(Point(float(x), float(y)), self.unknown_region_prepared))

    # -------------------------------------------------------------- 批量复核

    def lines_clear(self, lines: np.ndarray) -> np.ndarray:
        """批量判断线段是否不与“路径禁入几何”（缓冲障碍 ∪ unknown）相交。"""
        if lines.size == 0:
            return np.zeros(0, dtype=bool)
        if self.path_forbidden.is_empty:
            return np.ones(len(lines), dtype=bool)
        return ~np.asarray(shapely.intersects(lines, self.path_forbidden_prepared), dtype=bool)

    def conflict_report(
        self,
        points: Sequence[tuple[float, float]],
    ) -> tuple[int, list[str]]:
        """对折线逐段做独立几何复核，返回 (冲突段数, 冲突建筑ID)。

        D4：水平连接线不再豁免起终点支撑建筑；支撑建筑例外仅限同一有效屋面
        （顶部 1 m 内且不阻挡巡航平面）的竖直出入站段，在 ``vertical_hits`` 中处理。
        """
        if len(points) < 2:
            return 0, []
        if self._tree is None:
            return 0, []
        coords = np.asarray(points, dtype=float)
        starts = coords[:-1]
        ends = coords[1:]
        lengths = np.hypot(ends[:, 0] - starts[:, 0], ends[:, 1] - starts[:, 1])
        keep = lengths > 0.0
        if not keep.any():
            return 0, []
        segment_index = np.flatnonzero(keep)
        lines = shapely.linestrings(np.stack([starts[keep], ends[keep]], axis=1))
        hits = self._tree.query(lines, predicate="intersects")
        if not hits.size:
            return 0, []
        conflicting: set[int] = set()
        buildings: set[str] = set()
        for input_index, tree_index in zip(hits[0], hits[1]):
            segment = int(segment_index[int(input_index)])
            obstacle = self.obstacles[int(tree_index)]
            if not obstacle.blocks_cruise:
                continue
            conflicting.add(segment)
            buildings.add(obstacle.building_id)
        return len(conflicting), sorted(buildings)
