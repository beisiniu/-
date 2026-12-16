"""需求网格标准化：CBS 100 m 网格 → ``list[DemandCell]``。

对应 02 规范第3节，要点：

- **面积裁剪规则**（不是研究脚本的中心点规则）：``clip_fraction`` = 源网格落在 bbox 内的面积比例，
  ``demand_weight = population_count * clip_fraction``；格内均匀分布假设必须写进 manifest。
- 负值（-99995、-99997 等）**不是 0**：``population_count=None``，原始代码记入 ``unknown_fields``。
- 没有返回数据的网格**不是无人口**：按 RD 100 m 网格枚举 bbox，缺格生成显式 unknown 网格
  （``unknown_fields=["no_data"]``，``demand_weight=0.0``）。
- 必须核验每条 ``jaarcode`` 等于目标产品年份。
- ``polygon_rd`` 保留源网格完整几何；bbox 内份额由 ``clip_fraction`` 表达，不做几何裁剪。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

from shapely.geometry import box, mapping

from ..schemas.common import ErrorCode, LowairError
from ..schemas.objects import DemandCell, RdGeometry
from ..sources.cbs import (
    CELL_SIZE_M,
    HOUSING_FIELD,
    POPULATION_FIELD,
    YEAR_FIELD,
    CbsCell,
    CbsCollection,
    grid_cell_id,
    is_special_code,
)

UNKNOWN_NO_DATA = "no_data"
UNIFORM_ASSUMPTION = "格内人口均匀分布：demand_weight = population_count × clip_fraction（合成配送需求权重，非真实订单）"


@dataclass(frozen=True)
class CellNormalization:
    cells: list[DemandCell]
    year: int
    grid_cell_count: int
    returned_cell_count: int
    used_cell_count: int
    no_data_cell_count: int
    unknown_population_count: int
    unknown_housing_count: int
    special_code_cell_count: int
    duplicate_cell_count: int
    clipped_cell_count: int
    outside_cell_count: int
    total_clip_area_m2: float
    bbox_area_m2: float
    total_demand_weight: float
    unknown_fields: dict[str, list[str]] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)

    @property
    def area_conservation_error_m2(self) -> float:
        return abs(self.total_clip_area_m2 - self.bbox_area_m2)


def _count_value(properties: dict[str, Any], key: str) -> tuple[float | None, str | None]:
    """返回 (值, unknown 记录)。负值/非数值/缺失一律进入 unknown，绝不返回 0。"""

    raw = properties.get(key)
    if raw is None:
        return None, f"{key}=missing"
    if isinstance(raw, bool):
        return None, f"{key}={raw!r}"
    if isinstance(raw, str):
        try:
            value = float(raw)
        except ValueError:
            return None, f"{key}={raw}"
    elif isinstance(raw, (int, float)):
        value = float(raw)
    else:
        return None, f"{key}={raw!r}"
    if not math.isfinite(value):
        return None, f"{key}={raw}"
    if is_special_code(value):
        return None, f"{key}={int(value) if float(value).is_integer() else value}"
    return value, None


def _geometry_payload(geometry: Any) -> dict[str, Any]:
    payload = mapping(geometry)
    geometry_type = payload["type"]
    if geometry_type not in ("Polygon", "MultiPolygon"):
        raise LowairError(
            ErrorCode.VALIDATION_ERROR,
            f"cell geometry type not supported: {geometry_type}",
            {"type": geometry_type},
        )
    return {"type": geometry_type, "coordinates": _plain(payload["coordinates"])}


def _plain(value: Any) -> Any:
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    if isinstance(value, bool):
        return value
    if isinstance(value, float):
        return float(value)
    if isinstance(value, int):
        return int(value)
    return value


def _verify_year(cell: CbsCell, expected_year: int) -> int:
    year = cell.properties.get(YEAR_FIELD)
    if year is None:
        raise LowairError(
            ErrorCode.PARTIAL_DATA,
            f"CBS cell {cell.cell_id} has no {YEAR_FIELD}",
            {"cell_id": cell.cell_id, "expected_year": expected_year},
        )
    if isinstance(year, str) and year.strip().isdigit():
        year = int(year)
    if not isinstance(year, int) or isinstance(year, bool):
        raise LowairError(
            ErrorCode.VALIDATION_ERROR,
            f"CBS cell {cell.cell_id} has a non-integer {YEAR_FIELD}",
            {"cell_id": cell.cell_id, "value": cell.properties.get(YEAR_FIELD)},
        )
    if year != expected_year:
        raise LowairError(
            ErrorCode.VALIDATION_ERROR,
            f"CBS cell {cell.cell_id} year {year} != expected {expected_year}",
            {"cell_id": cell.cell_id, "year": year, "expected_year": expected_year},
        )
    return year


def normalize_cells_detailed(
    collection: CbsCollection,
    bbox_rd: list[float] | tuple[float, ...],
    *,
    expected_year: int = 2024,
    cell_size_m: float = CELL_SIZE_M,
) -> CellNormalization:
    if len(bbox_rd) != 4:
        raise LowairError(ErrorCode.VALIDATION_ERROR, "bbox_rd must be [minx, miny, maxx, maxy]", {"bbox_rd": list(bbox_rd)})
    minx, miny, maxx, maxy = (float(v) for v in bbox_rd)
    if maxx <= minx or maxy <= miny:
        raise LowairError(ErrorCode.VALIDATION_ERROR, "bbox_rd is empty", {"bbox_rd": [minx, miny, maxx, maxy]})
    area = box(minx, miny, maxx, maxy)
    warnings: list[str] = []

    # 1) 所有返回要素都要核验年份（含最终未进入 bbox 的网格）。
    for cell in collection.cells:
        _verify_year(cell, expected_year)

    by_origin: dict[tuple[float, float], list[CbsCell]] = {}
    for cell in collection.cells:
        by_origin.setdefault(cell.grid_origin_rd, []).append(cell)

    # 2) 按 RD 100 m 网格枚举 bbox 覆盖的全部网格。
    first_x = math.floor(minx / cell_size_m)
    last_x = math.ceil(maxx / cell_size_m)
    first_y = math.floor(miny / cell_size_m)
    last_y = math.ceil(maxy / cell_size_m)

    cells: list[DemandCell] = []
    unknown_fields: dict[str, list[str]] = {}
    grid_count = 0
    no_data = 0
    unknown_population = 0
    unknown_housing = 0
    special_cells = 0
    duplicates = 0
    clipped = 0
    total_clip_area = 0.0
    total_weight = 0.0
    used_origins: set[tuple[float, float]] = set()

    for ix in range(first_x, last_x):
        for iy in range(first_y, last_y):
            origin = (ix * cell_size_m, iy * cell_size_m)
            grid_box = box(origin[0], origin[1], origin[0] + cell_size_m, origin[1] + cell_size_m)
            intersection = grid_box.intersection(area)
            if intersection.is_empty or intersection.area <= 0.0:
                continue
            grid_count += 1
            matches = sorted(by_origin.get(origin, []), key=lambda item: item.feature_id)
            if len(matches) > 1:
                duplicates += len(matches) - 1
                warnings.append(
                    f"网格 {grid_cell_id(*origin)} 返回 {len(matches)} 条要素，按 feature_id 排序保留首条"
                )
            if matches:
                source = matches[0]
                used_origins.add(origin)
                polygon = source.geometry_rd
                clip_area = polygon.intersection(area).area
                if polygon.area <= 0.0:
                    raise LowairError(
                        ErrorCode.PARTIAL_DATA,
                        f"CBS cell {source.cell_id} has zero area",
                        {"cell_id": source.cell_id},
                    )
                clip_fraction = float(clip_area / polygon.area)
                population, population_unknown = _count_value(source.properties, POPULATION_FIELD)
                housing, housing_unknown = _count_value(source.properties, HOUSING_FIELD)
                unknown: list[str] = []
                if population_unknown:
                    unknown.append(population_unknown)
                    unknown_population += 1
                if housing_unknown:
                    unknown.append(housing_unknown)
                    unknown_housing += 1
                if unknown:
                    special_cells += 1
                weight = float(population * clip_fraction) if population is not None else 0.0
                cell_id = source.cell_id
                cell_polygon = polygon
                year = int(source.properties[YEAR_FIELD])
            else:
                cell_id = grid_cell_id(*origin)
                cell_polygon = grid_box
                clip_area = intersection.area
                clip_fraction = float(clip_area / grid_box.area)
                population = None
                housing = None
                unknown = [UNKNOWN_NO_DATA]
                no_data += 1
                unknown_population += 1
                weight = 0.0
                year = expected_year
            if clip_fraction < 1.0 - 1e-12:
                clipped += 1
            total_clip_area += float(clip_area)
            total_weight += weight
            cell = DemandCell(
                cell_id=cell_id,
                polygon_rd=RdGeometry(**_geometry_payload(cell_polygon)),
                year=year,
                population_count=population,
                housing_count=housing,
                unknown_fields=unknown,
                clip_fraction=clip_fraction,
                demand_weight=weight,
                receiver_id=None,
            )
            cells.append(cell)
            if unknown:
                unknown_fields[cell_id] = unknown

    outside = [cell for cell in collection.cells if cell.grid_origin_rd not in used_origins]
    for cell in outside:
        overlap = cell.geometry_rd.intersection(area).area
        # 投影后的源网格与理想 100 m 网格有亚毫米级偏移，仅在出现实质交集时才告警。
        if overlap > 1.0:
            warnings.append(
                f"返回网格 {cell.cell_id} 与 bbox 有 {overlap:.3f} m² 交集但不在枚举网格上，已忽略"
                f"（网格原点 {cell.grid_origin_rd}）"
            )

    cells.sort(key=lambda item: item.cell_id)
    return CellNormalization(
        cells=cells,
        year=expected_year,
        grid_cell_count=grid_count,
        returned_cell_count=len(collection.cells),
        used_cell_count=len(used_origins),
        no_data_cell_count=no_data,
        unknown_population_count=unknown_population,
        unknown_housing_count=unknown_housing,
        special_code_cell_count=special_cells,
        duplicate_cell_count=duplicates,
        clipped_cell_count=clipped,
        outside_cell_count=len(outside),
        total_clip_area_m2=total_clip_area,
        bbox_area_m2=float(area.area),
        total_demand_weight=total_weight,
        unknown_fields=unknown_fields,
        warnings=warnings,
    )


def normalize_cells(
    collection: CbsCollection,
    bbox_rd: list[float] | tuple[float, ...],
    *,
    expected_year: int = 2024,
    cell_size_m: float = CELL_SIZE_M,
) -> list[DemandCell]:
    """冻结契约入口：返回 ``list[DemandCell]``（含显式 unknown 网格）。"""

    return normalize_cells_detailed(
        collection, bbox_rd, expected_year=expected_year, cell_size_m=cell_size_m
    ).cells
