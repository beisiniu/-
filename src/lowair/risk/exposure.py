"""暴露指标：长度加权密度、走廊人口估计、绕行率、unknown 比例。

规则（03 §4）：

- 走廊先 union（对整条巡航折线做一次 buffer），避免自交重复计数。
- 走廊人口按“源网格交叠面积比例”汇总：Σ population_k × area(corridor ∩ cell_k) / area(cell_k)，
  绝不把一个源网格人口值复制到全部细网格后累加。
- 路线或其走廊接触 unknown 时，完整暴露指标设 null/未评估，同时输出 known_exposure、
  unknown_length_fraction、unknown_corridor_area_fraction。
- 上界情景的 assumed_exposure 单列，不与完整观测覆盖的暴露指标混排。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Sequence

import numpy as np
import shapely
from shapely import STRtree
from shapely.geometry import LineString
from shapely.geometry.base import BaseGeometry

from ..schemas import ExposureMetrics
from .population import SourceCell

#: 判断“接触 unknown”的容差（相对比例）。
UNKNOWN_TOUCH_TOLERANCE = 1e-9


@dataclass(frozen=True)
class CorridorSample:
    """沿折线的采样结果，用于长度加权密度。"""

    xs: np.ndarray
    ys: np.ndarray
    weights: np.ndarray


def sample_polyline(points: Sequence[tuple[float, float]], spacing_m: float) -> CorridorSample:
    """按固定间距在折线上取中点样本，权重为该样本代表的弧长。

    采样是确定性的：同一条折线总是得到同一组样本。
    """
    if len(points) < 2:
        empty = np.zeros(0, dtype=float)
        return CorridorSample(empty, empty, empty)
    spacing = max(float(spacing_m), 1e-6)
    coords = np.asarray(points, dtype=float)
    starts = coords[:-1]
    ends = coords[1:]
    lengths = np.hypot(ends[:, 0] - starts[:, 0], ends[:, 1] - starts[:, 1])
    keep = lengths > 0.0
    if not keep.any():
        empty = np.zeros(0, dtype=float)
        return CorridorSample(empty, empty, empty)
    starts = starts[keep]
    ends = ends[keep]
    lengths = lengths[keep]
    counts = np.maximum(1, np.ceil(lengths / spacing)).astype(np.int64)
    steps = lengths / counts
    total = int(counts.sum())
    segment_index = np.repeat(np.arange(counts.size), counts)
    offsets = np.arange(total) - np.repeat(np.cumsum(counts) - counts, counts)
    fractions = (offsets + 0.5) / counts[segment_index]
    xs = starts[segment_index, 0] + (ends[segment_index, 0] - starts[segment_index, 0]) * fractions
    ys = starts[segment_index, 1] + (ends[segment_index, 1] - starts[segment_index, 1]) * fractions
    weights = steps[segment_index]
    return CorridorSample(xs, ys, weights)


def length_weighted_density(
    sample: CorridorSample,
    density_lookup: Callable[[np.ndarray, np.ndarray], np.ndarray],
) -> float | None:
    """长度加权平均人口密度（人/平方公里）。样本无有效密度时返回 None。"""
    if sample.weights.size == 0:
        return None
    density = np.asarray(density_lookup(sample.xs, sample.ys), dtype=float)
    valid = np.isfinite(density)
    if not valid.all():
        return None
    total = float(sample.weights.sum())
    if total <= 0.0:
        return None
    return float((density * sample.weights).sum() / total)


@dataclass(frozen=True)
class CorridorPopulation:
    known_population: float
    corridor_area_m2: float
    unknown_corridor_area_m2: float


def corridor_population(
    corridor: BaseGeometry,
    known_cells: Sequence[SourceCell],
    unknown_region: BaseGeometry | None = None,
    known_tree: STRtree | None = None,
) -> CorridorPopulation:
    """走廊内人口估计（已知部分）与 unknown 走廊面积。

    ``known_cells`` 必须已经过滤掉 unknown 源网格（已知但 population=0 的格保留）；
    ``known_tree`` 若给出，其几何顺序必须与 ``known_cells`` 一致（用于避免每条路线重复建树）。

    D5：``unknown_corridor_area_m2 = corridor.area − area(corridor ∩ union(known source cells))``。
    不在任何已知源格覆盖内的走廊（包括伸出人口计算域的部分）一律算 unknown；
    ``unknown_region`` 参数保留仅为兼容旧调用，不再用于走廊面积判定。
    """
    del unknown_region  # 兼容旧签名；面积规则见 D5
    corridor_area = float(corridor.area)
    if corridor.is_empty or corridor_area <= 0.0:
        return CorridorPopulation(0.0, 0.0, 0.0)
    known = [sc for sc in known_cells if not sc.unknown and sc.area_m2 > 0.0]
    known_population = 0.0
    known_covered_area = 0.0
    if known:
        tree = known_tree if known_tree is not None else STRtree([sc.geometry for sc in known])
        candidates = np.asarray(tree.query(corridor), dtype=int)
        if candidates.size:
            indices = np.unique(candidates[candidates < len(known)])
            if indices.size:
                geoms = np.array([known[i].geometry for i in indices], dtype=object)
                clipped = shapely.intersection(corridor, geoms)
                areas = shapely.area(clipped)
                for position, index in enumerate(indices):
                    cell = known[int(index)]
                    share = float(areas[position]) / cell.area_m2
                    if share > 0.0:
                        known_population += float(cell.population or 0.0) * share
                non_empty = clipped[~shapely.is_empty(clipped)]
                if non_empty.size:
                    covered = shapely.union_all(non_empty)
                    known_covered_area = float(shapely.area(covered))
    unknown_area = max(0.0, corridor_area - known_covered_area)
    return CorridorPopulation(known_population, corridor_area, unknown_area)


def build_exposure_metrics(
    *,
    cruise_line: BaseGeometry,
    corridor: BaseGeometry,
    source_cells: Sequence[SourceCell],
    unknown_region: BaseGeometry,
    sample: CorridorSample,
    density_lookup: Callable[[np.ndarray, np.ndarray], np.ndarray],
    horizontal_m: float,
    straight_m: float | None,
    population_evaluated: bool,
    allow_unknown_passage: bool,
    unknown_upper_bound_proxy: float | None,
    known_cells: Sequence[SourceCell] | None = None,
    known_tree: STRtree | None = None,
) -> ExposureMetrics:
    """构造冻结的 ExposureMetrics。"""
    total_length = float(cruise_line.length) if not cruise_line.is_empty else 0.0
    unknown_length = 0.0
    if unknown_region is not None and not unknown_region.is_empty and total_length > 0.0:
        unknown_length = float(cruise_line.intersection(unknown_region).length)
    unknown_length_fraction = unknown_length / total_length if total_length > 0.0 else 0.0

    population = corridor_population(
        corridor,
        known_cells if known_cells is not None else source_cells,
        unknown_region,
        known_tree,
    )
    unknown_corridor_area_fraction = (
        population.unknown_corridor_area_m2 / population.corridor_area_m2
        if population.corridor_area_m2 > 0.0
        else 0.0
    )

    touches_unknown = (
        unknown_length_fraction > UNKNOWN_TOUCH_TOLERANCE
        or unknown_corridor_area_fraction > UNKNOWN_TOUCH_TOLERANCE
    )

    detour_ratio = None
    if straight_m is not None and straight_m > 0.0 and horizontal_m > 0.0:
        detour_ratio = float(horizontal_m) / float(straight_m)

    known_exposure = float(population.known_population)

    assumed_exposure = None
    if allow_unknown_passage and unknown_upper_bound_proxy is not None:
        assumed_exposure = known_exposure + float(unknown_upper_bound_proxy) * (
            population.unknown_corridor_area_m2 / 1.0e6
        )

    evaluated = bool(population_evaluated and not touches_unknown)
    if evaluated:
        length_density = length_weighted_density(sample, density_lookup)
        corridor_population_est = float(population.known_population)
        if length_density is None:
            evaluated = False
            corridor_population_est = None
    else:
        length_density = None
        corridor_population_est = None

    return ExposureMetrics(
        evaluated=evaluated,
        length_weighted_density=length_density,
        corridor_population_est=corridor_population_est,
        detour_ratio=detour_ratio,
        known_exposure=known_exposure,
        unknown_length_fraction=float(unknown_length_fraction),
        unknown_corridor_area_fraction=float(unknown_corridor_area_fraction),
        assumed_exposure=assumed_exposure,
    )


def corridor_geometry(cruise_points: Sequence[tuple[float, float]], half_width_m: float) -> BaseGeometry:
    """走廊 = 整条巡航折线一次 buffer（天然 union，无自交重数）。"""
    if len(cruise_points) < 2:
        return LineString([]).buffer(0.0)
    line = LineString([(float(x), float(y)) for x, y in cruise_points])
    corridor = line.buffer(float(half_width_m))
    if not corridor.is_valid:
        corridor = shapely.make_valid(corridor)
    return corridor
