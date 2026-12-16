"""人口栅格化、unknown 判定与参考密度常数。

规则来源（03 §4、02 §3）：

- 人口未知不等于 0：``population_count`` 缺失、出现在 ``unknown_fields``、或为负值（数据字典未确认的
  抑制码）一律视为 unknown，绝不当作 0 人。
- 没有返回网格不代表人口 0：未被任何源网格覆盖的细网格面积同样是 unknown 空间区。
- 参考密度 ρ_reference 取有效密度 P95；P95=0 但存在正值时取正值 P95；全部有效值为 0 时关闭人口项；
  没有任何有效值时该指标“未评估”。
- 密度单位固定为人/平方公里（persons/km²），与源网格计数单位（人/源网格）显式区分。

本模块不依赖 routing 包，可被 routing 复用。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Iterable, Sequence

import numpy as np
import shapely
from shapely.geometry import Polygon, shape
from shapely.geometry.base import BaseGeometry
from shapely.ops import unary_union

from ..schemas import DemandCell

POPULATION_FIELD = "population_count"

#: 细网格 unknown 面积占比容差（相对值）。仅用于避免“与 unknown 区域共边但内部完全已知”的细网格被误判。
UNKNOWN_AREA_TOLERANCE = 1e-6

#: 参考密度取值模式。
REF_MODE_P95 = "p95"
REF_MODE_P95_POSITIVE = "p95_positive"
REF_MODE_DISABLED_ALL_ZERO = "disabled_all_zero"
REF_MODE_NOT_EVALUATED = "not_evaluated"


def rd_geometry_to_shapely(geometry) -> BaseGeometry:
    """把冻结的 RdGeometry（GeoJSON 形状、RD 米制）转换为 shapely 几何。"""
    raw = {"type": geometry.type, "coordinates": geometry.coordinates}
    geom = shape(raw)
    if not geom.is_valid:
        geom = shapely.make_valid(geom)
    return geom


def polygonal_part(geom: BaseGeometry) -> BaseGeometry:
    """只保留面状部分；退化或混合几何不静默丢弃。"""
    if geom is None or geom.is_empty:
        return Polygon()
    if geom.geom_type in ("Polygon", "MultiPolygon"):
        return geom
    parts = [part for part in getattr(geom, "geoms", []) if part.geom_type in ("Polygon", "MultiPolygon")]
    if not parts:
        return Polygon()
    return unary_union(parts)


def is_population_unknown(cell: DemandCell) -> bool:
    """人口是否未知。未知永远不等于 0。"""
    if cell.population_count is None:
        return True
    if POPULATION_FIELD in (cell.unknown_fields or []):
        return True
    if float(cell.population_count) < 0.0:
        # 负值是 CBS 的抑制/缺失特殊码，不是负人口；在取得数据字典前按 unknown 处理。
        return True
    return False


@dataclass(frozen=True)
class SourceCell:
    """参与暴露计算的源人口网格。"""

    cell_id: str
    geometry: BaseGeometry
    area_m2: float
    population: float | None
    density_per_km2: float | None
    unknown: bool
    clip_fraction: float
    demand_weight: float
    receiver_id: str | None


def build_source_cells(cells: Iterable[DemandCell]) -> list[SourceCell]:
    """把 DemandCell 转换为带几何与密度的源网格记录。"""
    records: list[SourceCell] = []
    for cell in cells:
        geometry = polygonal_part(rd_geometry_to_shapely(cell.polygon_rd))
        area = float(geometry.area)
        unknown = is_population_unknown(cell)
        population = None if unknown else float(cell.population_count or 0.0)
        density = None
        if not unknown and area > 0.0:
            density = population / area * 1.0e6  # 人/平方公里
        records.append(
            SourceCell(
                cell_id=cell.cell_id,
                geometry=geometry,
                area_m2=area,
                population=population,
                density_per_km2=density,
                unknown=unknown,
                clip_fraction=float(cell.clip_fraction),
                demand_weight=float(cell.demand_weight),
                receiver_id=cell.receiver_id,
            )
        )
    return records


@dataclass(frozen=True)
class PopulationReference:
    """统一的人口密度参考值 ρ_reference。"""

    value: float | None
    mode: str
    valid_count: int
    positive_count: int

    @property
    def enabled(self) -> bool:
        """人口项是否可用（参考值存在且非零）。"""
        return self.value is not None and self.value > 0.0

    @property
    def evaluated(self) -> bool:
        """是否存在任何有效密度值。"""
        return self.mode != REF_MODE_NOT_EVALUATED


def population_reference(densities: Sequence[float] | np.ndarray) -> PopulationReference:
    """按 03 §4 计算参考密度。

    - 有效密度 P95；P95=0 但存在正值 → 正值 P95；全为 0 → 关闭人口项；无有效值 → 未评估。
    """
    values = np.asarray(densities, dtype=float)
    values = values[np.isfinite(values)]
    if values.size == 0:
        return PopulationReference(None, REF_MODE_NOT_EVALUATED, 0, 0)
    positive = values[values > 0.0]
    p95 = float(np.percentile(values, 95))
    if p95 > 0.0:
        return PopulationReference(p95, REF_MODE_P95, int(values.size), int(positive.size))
    if positive.size:
        return PopulationReference(
            float(np.percentile(positive, 95)), REF_MODE_P95_POSITIVE, int(values.size), int(positive.size)
        )
    return PopulationReference(None, REF_MODE_DISABLED_ALL_ZERO, int(values.size), 0)


def normalized_density(density: np.ndarray, reference: PopulationReference) -> np.ndarray:
    """ρ_norm = ρ / ρ_reference；参考值不可用时返回全 0（人口项关闭）。"""
    density = np.asarray(density, dtype=float)
    if not reference.enabled:
        return np.zeros_like(density)
    return np.nan_to_num(density, nan=0.0, posinf=0.0, neginf=0.0) / float(reference.value)


def overlap_area(cell_geometry: BaseGeometry, source_geometry: BaseGeometry) -> float:
    """细网格与源网格的交叠面积（米²）。"""
    if cell_geometry.is_empty or source_geometry.is_empty:
        return 0.0
    return float(cell_geometry.intersection(source_geometry).area)


def unknown_region_geometry(
    source_cells: Sequence[SourceCell], domain: BaseGeometry
) -> BaseGeometry:
    """显式 unknown 空间区：unknown 源网格 ∪ 未被任何源网格覆盖的区域（裁剪到计算域）。"""
    parts: list[BaseGeometry] = [sc.geometry for sc in source_cells if sc.unknown and not sc.geometry.is_empty]
    if source_cells:
        covered = unary_union([sc.geometry for sc in source_cells if not sc.geometry.is_empty])
    else:
        covered = Polygon()
    uncovered = domain.difference(covered) if not covered.is_empty else domain
    if not uncovered.is_empty:
        parts.append(uncovered)
    if not parts:
        return Polygon()
    region = unary_union(parts)
    if not region.is_valid:
        region = shapely.make_valid(region)
    return region


def area_fraction(part: BaseGeometry, whole: BaseGeometry) -> float:
    """part 在 whole 内的面积占比；whole 为空时返回 0。"""
    if part.is_empty or whole.is_empty:
        return 0.0
    whole_area = float(whole.area)
    if whole_area <= 0.0:
        return 0.0
    return float(part.intersection(whole).area) / whole_area


def length_fraction(part: BaseGeometry, whole: BaseGeometry) -> float:
    """part 在 whole（线）内的长度占比。"""
    if part.is_empty or whole.is_empty:
        return 0.0
    whole_length = float(whole.length)
    if whole_length <= 0.0:
        return 0.0
    return float(part.intersection(whole).length) / whole_length


def assert_finite(value: float, path: str) -> float:
    """NaN/Infinity 不允许进入对象、缓存或 API。"""
    if not math.isfinite(value):
        raise ValueError(f"non-finite number at {path}")
    return value
