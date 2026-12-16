"""5—10 m 栅格：按相交栅格化、保守障碍掩膜、unknown 掩膜与密度场。

栅格化规则（03 §4）：

- 细网格与缓冲障碍**相交**即判为不可穿越，不看格中心。
- 细网格与 unknown 空间区的交叠面积占比超过容差即判为 unknown（人口未知 ≠ 无人区）。
- unknown 掩膜对最短与低暴露两条策略完全相同，保证同条件比较；
  只有显式声明的上界情景（``allow_unknown_passage`` + 冻结 ``unknown_upper_bound_proxy``）才允许通过。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Iterable, Sequence

import numpy as np
import shapely
from shapely import STRtree
from shapely.geometry import Polygon, box
from shapely.geometry.base import BaseGeometry

from ..risk.population import (
    UNKNOWN_AREA_TOLERANCE,
    PopulationReference,
    SourceCell,
    build_source_cells,
    population_reference,
    unknown_region_geometry,
)
from ..schemas import Building, DemandCell, RouteConfig
from .geometry import GeometryIndex, Obstacle, build_obstacles

#: 栅格在 bbox 外的外扩边距（米）。外扩区通常没有人口源网格覆盖，属于 unknown。
GRID_MARGIN_M = 10.0

#: 栅格步长允许范围（米）。规范要求 5—10 m。
GRID_STEP_MIN_M = 1.0
GRID_STEP_MAX_M = 50.0

#: 单次计算的细网格数量上限。超过时显式报错，而不是耗尽内存。
MAX_GRID_CELLS = 2_000_000


@dataclass(frozen=True)
class GridSpec:
    """栅格几何定义（RD 米制）。"""

    minx: float
    miny: float
    maxx: float
    maxy: float
    step: float
    nx: int
    ny: int

    @property
    def size(self) -> int:
        return self.nx * self.ny

    @property
    def cell_area_m2(self) -> float:
        return self.step * self.step

    def cell_index(self, x: float, y: float) -> int:
        col = int(math.floor((float(x) - self.minx) / self.step))
        row = int(math.floor((float(y) - self.miny) / self.step))
        if not (0 <= row < self.ny and 0 <= col < self.nx):
            return -1
        return row * self.nx + col

    def cell_row_col(self, index: int) -> tuple[int, int]:
        return divmod(int(index), self.nx)

    def cell_center(self, index: int) -> tuple[float, float]:
        row, col = self.cell_row_col(index)
        return (
            self.minx + (col + 0.5) * self.step,
            self.miny + (row + 0.5) * self.step,
        )

    def cell_box(self, index: int) -> tuple[float, float, float, float]:
        row, col = self.cell_row_col(index)
        x0 = self.minx + col * self.step
        y0 = self.miny + row * self.step
        return (x0, y0, x0 + self.step, y0 + self.step)

    def index_range(self, bounds: tuple[float, float, float, float]) -> tuple[int, int, int, int]:
        """几何包围盒覆盖的行列范围 [r0, r1) × [c0, c1)，已裁剪到栅格内。"""
        minx, miny, maxx, maxy = bounds
        c0 = max(0, int(math.floor((minx - self.minx) / self.step)))
        c1 = min(self.nx, int(math.floor((maxx - self.minx) / self.step)) + 1)
        r0 = max(0, int(math.floor((miny - self.miny) / self.step)))
        r1 = min(self.ny, int(math.floor((maxy - self.miny) / self.step)) + 1)
        return r0, r1, c0, c1

    def flat_indices(self, r0: int, r1: int, c0: int, c1: int) -> np.ndarray:
        if r1 <= r0 or c1 <= c0:
            return np.zeros(0, dtype=np.int64)
        rows = np.arange(r0, r1, dtype=np.int64)[:, None]
        cols = np.arange(c0, c1, dtype=np.int64)[None, :]
        return (rows * self.nx + cols).ravel()


class Grid:
    """可复用的栅格：障碍掩膜、unknown 掩膜与密度场（行主序展平）。"""

    def __init__(
        self,
        spec: GridSpec,
        *,
        blocked: np.ndarray,
        unknown: np.ndarray,
        unknown_share: np.ndarray,
        density_known: np.ndarray,
        density_cost: np.ndarray,
    ) -> None:
        self.spec = spec
        self.blocked = np.asarray(blocked, dtype=bool)
        self.unknown = np.asarray(unknown, dtype=bool)
        self.unknown_share = np.asarray(unknown_share, dtype=float)
        self.density_known = np.asarray(density_known, dtype=float)
        self.density_cost = np.asarray(density_cost, dtype=float)
        for array in (self.blocked, self.unknown, self.unknown_share, self.density_known, self.density_cost):
            if array.shape != (spec.size,):
                raise ValueError("grid array shape mismatch")

    # ------------------------------------------------------------------ 视图

    @property
    def blocked_2d(self) -> np.ndarray:
        return self.blocked.reshape(self.spec.ny, self.spec.nx)

    @property
    def unknown_2d(self) -> np.ndarray:
        return self.unknown.reshape(self.spec.ny, self.spec.nx)

    def passable(self, allow_unknown_passage: bool) -> np.ndarray:
        """可通行掩膜。默认策略下 unknown 与障碍同样不可通行。"""
        if allow_unknown_passage:
            return ~self.blocked
        return (~self.blocked) & (~self.unknown)

    # ------------------------------------------------------------------ 采样

    def _indices(self, xs: np.ndarray, ys: np.ndarray) -> np.ndarray:
        xs = np.asarray(xs, dtype=float)
        ys = np.asarray(ys, dtype=float)
        cols = np.floor((xs - self.spec.minx) / self.spec.step).astype(np.int64)
        rows = np.floor((ys - self.spec.miny) / self.spec.step).astype(np.int64)
        inside = (rows >= 0) & (rows < self.spec.ny) & (cols >= 0) & (cols < self.spec.nx)
        indices = np.where(inside, rows * self.spec.nx + cols, -1)
        return indices

    def density_at(self, xs: np.ndarray, ys: np.ndarray) -> np.ndarray:
        """采样点所在细网格的**观测**密度（人/km²）；unknown 或无覆盖时为 NaN。"""
        indices = self._indices(xs, ys)
        out = np.full(indices.shape, np.nan, dtype=float)
        valid = indices >= 0
        if not valid.any():
            return out
        picked = indices[valid]
        known = (~self.unknown[picked]) & np.isfinite(self.density_known[picked])
        values = np.where(known, self.density_known[picked], np.nan)
        out[valid] = values
        return out

    def unknown_at(self, xs: np.ndarray, ys: np.ndarray) -> np.ndarray:
        indices = self._indices(xs, ys)
        out = np.ones(indices.shape, dtype=bool)
        valid = indices >= 0
        if valid.any():
            out[valid] = self.unknown[indices[valid]]
        return out

    def blocked_at(self, xs: np.ndarray, ys: np.ndarray) -> np.ndarray:
        indices = self._indices(xs, ys)
        out = np.ones(indices.shape, dtype=bool)
        valid = indices >= 0
        if valid.any():
            out[valid] = self.blocked[indices[valid]]
        return out


@dataclass
class SpatialModel:
    """一次网络计算使用的空间模型：栅格 + 几何索引 + 源网格 + 参考密度。"""

    spec: GridSpec
    grid: Grid
    geometry: GeometryIndex
    source_cells: list[SourceCell]
    obstacles: list[Obstacle]
    population_reference: PopulationReference
    cruise_nap_m: float
    vertical_clearance_m: float
    buffer_m: float
    allow_unknown_passage: bool
    unknown_upper_bound_proxy: float | None
    stats: dict = field(default_factory=dict)
    non_passable_cells: np.ndarray = field(default_factory=lambda: np.zeros(0, dtype=np.int64))
    known_source_cells: list = field(default_factory=list)
    _cell_boxes: np.ndarray | None = None
    _non_passable_tree: object | None = None
    _known_source_tree: object | None = None

    def passable(self) -> np.ndarray:
        return self.grid.passable(self.allow_unknown_passage)

    def lines_clear_of_cells(self, lines: np.ndarray) -> np.ndarray:
        """批量判断线段是否完全不接触任何不可通行细网格（含缓冲障碍与 unknown）。

        栅格按相交栅格化，因此“只穿过可通行细网格”蕴含“不与缓冲障碍和 unknown 相交”；
        与 8 邻域禁止对角穿角完全一致（斜穿两个不可通行格之间的公共角点会被判为接触）。
        """
        if lines.size == 0:
            return np.zeros(0, dtype=bool)
        if self._non_passable_tree is None:
            return np.ones(len(lines), dtype=bool)
        hits = self._non_passable_tree.query(lines, predicate="intersects")
        blocked = np.zeros(len(lines), dtype=bool)
        if hits.size:
            blocked[np.asarray(hits[0], dtype=np.int64)] = True
        return ~blocked

    def cells_touched(self, line: BaseGeometry) -> np.ndarray:
        """单条线段接触到的不可通行细网格索引。"""
        if self._non_passable_tree is None or line.is_empty:
            return np.zeros(0, dtype=np.int64)
        hits = np.asarray(self._non_passable_tree.query(line, predicate="intersects"))
        if hits.size == 0:
            return np.zeros(0, dtype=np.int64)
        if hits.ndim == 2:  # 数组输入时返回 (输入索引, 树索引)
            hits = hits[1]
        return self.non_passable_cells[hits.astype(np.int64)]

    def cells_of_geometry(self, geometry: BaseGeometry) -> np.ndarray:
        """与给定几何相交的细网格掩膜（用于出入站规则豁免支撑建筑自身的格子）。"""
        if geometry is None or geometry.is_empty:
            return np.zeros(self.spec.size, dtype=bool)
        if self._cell_boxes is None:
            return np.zeros(self.spec.size, dtype=bool)
        return rasterize_intersection([geometry], self.spec, self._cell_boxes)


def _cell_boxes(spec: GridSpec) -> np.ndarray:
    xs = spec.minx + np.arange(spec.nx, dtype=float) * spec.step
    ys = spec.miny + np.arange(spec.ny, dtype=float) * spec.step
    grid_x, grid_y = np.meshgrid(xs, ys)
    flat_x = grid_x.ravel()
    flat_y = grid_y.ravel()
    return shapely.box(flat_x, flat_y, flat_x + spec.step, flat_y + spec.step)


def rasterize_intersection(
    geometries: Sequence[BaseGeometry], spec: GridSpec, cell_boxes: np.ndarray
) -> np.ndarray:
    """按相交栅格化：细网格与任一几何相交即置 True。"""
    mask = np.zeros(spec.size, dtype=bool)
    for geometry in geometries:
        if geometry is None or geometry.is_empty:
            continue
        r0, r1, c0, c1 = spec.index_range(geometry.bounds)
        indices = spec.flat_indices(r0, r1, c0, c1)
        if indices.size == 0:
            continue
        hits = np.asarray(shapely.intersects(cell_boxes[indices], geometry), dtype=bool)
        if hits.any():
            mask[indices[hits]] = True
    return mask


def accumulate_source_density(
    source_cells: Sequence[SourceCell], spec: GridSpec, cell_boxes: np.ndarray
) -> tuple[np.ndarray, np.ndarray]:
    """按源网格交叠面积累计细网格的已知面积与 Σ(面积×密度)。"""
    known_area = np.zeros(spec.size, dtype=float)
    weighted = np.zeros(spec.size, dtype=float)
    for cell in source_cells:
        if cell.unknown or cell.geometry.is_empty or cell.area_m2 <= 0.0:
            continue
        r0, r1, c0, c1 = spec.index_range(cell.geometry.bounds)
        indices = spec.flat_indices(r0, r1, c0, c1)
        if indices.size == 0:
            continue
        areas = np.asarray(shapely.area(shapely.intersection(cell_boxes[indices], cell.geometry)), dtype=float)
        np.add.at(known_area, indices, areas)
        np.add.at(weighted, indices, areas * float(cell.density_per_km2 or 0.0))
    return known_area, weighted


def validate_bbox(bbox_rd: Sequence[float]) -> tuple[float, float, float, float]:
    if bbox_rd is None or len(bbox_rd) != 4:
        raise ValueError("bbox_rd must be [minx, miny, maxx, maxy]")
    values = [float(value) for value in bbox_rd]
    if not all(math.isfinite(value) for value in values):
        raise ValueError("bbox_rd must be finite")
    minx, miny, maxx, maxy = values
    if maxx <= minx or maxy <= miny:
        raise ValueError("bbox_rd must have positive extent")
    return minx, miny, maxx, maxy


def build_spatial_model(
    buildings: Iterable[Building],
    cells: Iterable[DemandCell],
    bbox_rd: Sequence[float],
    route_config: RouteConfig,
    *,
    margin_m: float = GRID_MARGIN_M,
) -> SpatialModel:
    """构造栅格、几何索引与人口参考值。"""
    minx, miny, maxx, maxy = validate_bbox(bbox_rd)
    step = float(route_config.grid_step_m)
    if not (GRID_STEP_MIN_M <= step <= GRID_STEP_MAX_M):
        raise ValueError(f"grid_step_m must be within [{GRID_STEP_MIN_M}, {GRID_STEP_MAX_M}]")
    margin = float(margin_m)
    if margin < 0.0:
        raise ValueError("margin_m must be non-negative")

    origin_x = minx - margin
    origin_y = miny - margin
    nx = max(1, int(math.ceil((maxx + margin - origin_x) / step - 1e-9)))
    ny = max(1, int(math.ceil((maxy + margin - origin_y) / step - 1e-9)))
    if nx * ny > MAX_GRID_CELLS:
        raise ValueError(
            f"grid would contain {nx * ny} cells, above the {MAX_GRID_CELLS} cell limit; "
            "reduce the bbox or increase grid_step_m"
        )
    spec = GridSpec(
        minx=origin_x,
        miny=origin_y,
        maxx=origin_x + nx * step,
        maxy=origin_y + ny * step,
        step=step,
        nx=nx,
        ny=ny,
    )

    obstacles, skipped = build_obstacles(
        buildings,
        cruise_nap_m=float(route_config.cruise_nap_m),
        vertical_clearance_m=float(route_config.vertical_clearance_m),
        buffer_m=float(route_config.buffer_m),
    )
    source_cells = build_source_cells(list(cells))

    cell_boxes = _cell_boxes(spec)
    blocking_geometries = [obstacle.buffered for obstacle in obstacles if obstacle.blocks_cruise]
    blocked = rasterize_intersection(blocking_geometries, spec, cell_boxes)

    known_area, weighted = accumulate_source_density(source_cells, spec, cell_boxes)
    cell_area = spec.cell_area_m2
    unknown_share = np.clip(1.0 - known_area / cell_area, 0.0, 1.0)
    unknown = unknown_share > UNKNOWN_AREA_TOLERANCE

    density_known = np.full(spec.size, np.nan, dtype=float)
    has_known = known_area > 0.0
    density_known[has_known] = weighted[has_known] / known_area[has_known]

    allow_unknown = bool(route_config.allow_unknown_passage)
    proxy = route_config.unknown_upper_bound_proxy
    if allow_unknown and proxy is None:
        raise ValueError("allow_unknown_passage requires a frozen unknown_upper_bound_proxy")
    density_cost = np.where(has_known, density_known, 0.0)
    if allow_unknown and proxy is not None:
        density_cost = (1.0 - unknown_share) * np.nan_to_num(density_known, nan=0.0) + unknown_share * float(proxy)

    domain = box(spec.minx, spec.miny, spec.maxx, spec.maxy)
    unknown_region = unknown_region_geometry(source_cells, domain)
    geometry_index = GeometryIndex(
        obstacles,
        vertical_clearance_m=float(route_config.vertical_clearance_m),
        unknown_region=unknown_region,
        unknown_blocks_paths=not allow_unknown,
    )

    valid_density = density_known[~unknown & np.isfinite(density_known)]
    reference = population_reference(valid_density)

    passable = (~blocked) & (~unknown)
    covered_area = float(known_area.sum())
    stats = {
        "grid_cells": int(spec.size),
        "grid_nx": int(spec.nx),
        "grid_ny": int(spec.ny),
        "grid_step_m": step,
        "grid_margin_m": margin,
        "bbox_rd": [minx, miny, maxx, maxy],
        "building_count": len(obstacles) + len(skipped),
        "obstacle_count": len(obstacles),
        "cruise_blocking_building_count": sum(1 for obstacle in obstacles if obstacle.blocks_cruise),
        "missing_height_building_count": sum(1 for obstacle in obstacles if obstacle.missing_height),
        "missing_height_building_ids": [o.building_id for o in obstacles if o.missing_height][:20],
        "skipped_building_reasons": skipped[:20],
        "source_cell_count": len(source_cells),
        "unknown_source_cell_count": sum(1 for cell in source_cells if cell.unknown),
        "clipped_source_cell_count": sum(1 for cell in source_cells if cell.clip_fraction < 1.0),
        "blocked_cell_count": int(blocked.sum()),
        "unknown_cell_count": int(unknown.sum()),
        "passable_cell_count": int(passable.sum()),
        "blocked_cell_fraction": float(blocked.mean()),
        "unknown_cell_fraction": float(unknown.mean()),
        "known_coverage_area_m2": covered_area,
        "population_reference_per_km2": reference.value,
        "population_reference_mode": reference.mode,
        "population_term_enabled": bool(reference.enabled),
        "valid_density_cell_count": int(valid_density.size),
        "unknown_upper_bound_proxy_per_km2": None if proxy is None else float(proxy),
        "allow_unknown_passage": allow_unknown,
    }

    grid = Grid(
        spec,
        blocked=blocked,
        unknown=unknown,
        unknown_share=unknown_share,
        density_known=density_known,
        density_cost=density_cost,
    )
    non_passable = np.flatnonzero(~grid.passable(allow_unknown))
    tree = STRtree(cell_boxes[non_passable]) if non_passable.size else None
    known_source_cells = [
        cell for cell in source_cells if not cell.unknown and cell.area_m2 > 0.0
    ]
    known_tree = (
        STRtree([cell.geometry for cell in known_source_cells]) if known_source_cells else None
    )
    return SpatialModel(
        spec=spec,
        grid=grid,
        geometry=geometry_index,
        source_cells=source_cells,
        obstacles=obstacles,
        population_reference=reference,
        cruise_nap_m=float(route_config.cruise_nap_m),
        vertical_clearance_m=float(route_config.vertical_clearance_m),
        buffer_m=float(route_config.buffer_m),
        allow_unknown_passage=allow_unknown,
        unknown_upper_bound_proxy=None if proxy is None else float(proxy),
        stats=stats,
        non_passable_cells=non_passable,
        known_source_cells=known_source_cells,
        _cell_boxes=cell_boxes,
        _non_passable_tree=tree,
        _known_source_tree=known_tree,
    )
