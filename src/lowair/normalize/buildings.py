"""建筑标准化：3DBAG 分页 CityJSON → ``list[Building]``。

对应 02 规范第2节与 03 契约第2节，要点：

- **栋数只按 Building CityObject 计**，BuildingPart 永不单独计栋，也永不与父对象重复计数。
- 每页的 scale/translate 由冻结读取器 ``sources.cityjson`` 逐页应用；本模块只消费还原后的真实坐标。
- 按 Building 稳定 ID 跨页去重；重复 ID 记录数量，不静默覆盖。
- 轮廓取 LoD0 几何（MultiSurface 的每个面按外环＋内环构造）。
- 缺高度（``b3_h_dak_max`` 为空）的建筑**保留**，标记 ``MISSING_HEIGHT``，不得当作 0 m，也不得丢弃。
- 保留 bbox 外扩 ``margin_m``（默认 30 m）内所有与外扩框相交的建筑，并单独统计落在 bbox 内的栋数。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import numpy as np
from shapely import make_valid
from shapely.geometry import Polygon, box, mapping
from shapely.geometry.base import BaseGeometry
from shapely.ops import unary_union

from ..schemas.common import ErrorCode, LowairError
from ..schemas.objects import Building, RdGeometry
from ..sources.cityjson import CityJsonPage, iter_features

FOOTPRINT_LOD = "0"
BUILDING_TYPE = "Building"
BUILDING_PART_TYPE = "BuildingPart"

FLAG_MISSING_HEIGHT = "MISSING_HEIGHT"
FLAG_MISSING_GROUND = "MISSING_GROUND"
FLAG_QUALITY_FALSE = "QUALITY_INDICATOR_FALSE"
FLAG_QUALITY_MISSING = "QUALITY_INDICATOR_MISSING"
FLAG_PW_INSUFFICIENT = "PW_ONVOLDOENDE"
FLAG_NO_SOURCE_YEAR = "NO_SOURCE_YEAR"
NODATA_PREFIX = "NODATA_FRACTIE_"


@dataclass(frozen=True)
class BuildingSourceInfo:
    """标准化后仍需保留的来源信息（写进 normalized/buildings.geojson）。"""

    building_id: str
    source_feature_id: str
    page_id: str
    child_ids: tuple[str, ...]
    attributes: dict[str, Any]


@dataclass(frozen=True)
class BuildingNormalization:
    buildings: list[Building]
    sources: dict[str, BuildingSourceInfo]
    page_count: int
    feature_count: int
    city_object_count: int
    building_object_count: int
    building_part_object_count: int
    other_object_count: int
    unique_building_id_count: int
    duplicate_building_count: int
    rejected: list[dict[str, Any]] = field(default_factory=list)
    inside_bbox_count: int = 0
    margin_count: int = 0
    outside_count: int = 0
    missing_height_count: int = 0
    warnings: list[str] = field(default_factory=list)

    @property
    def rejected_count(self) -> int:
        return len(self.rejected)


def _page_id(page: CityJsonPage, index: int) -> str:
    if page.path is not None:
        return page.path.name
    if page.url:
        return page.url
    return f"page_{index:02d}"


def _polygonal(geometry: BaseGeometry) -> BaseGeometry:
    """只保留面状部分；空几何返回空 Polygon。"""

    if geometry is None or geometry.is_empty:
        return Polygon()
    if geometry.geom_type in ("Polygon", "MultiPolygon"):
        return geometry
    parts = [part for part in getattr(geometry, "geoms", []) if part.geom_type in ("Polygon", "MultiPolygon")]
    if not parts:
        return Polygon()
    return unary_union(parts)


def footprint_from_lod0(geometry: dict[str, Any], vertices: np.ndarray) -> BaseGeometry:
    """LoD0 MultiSurface → RD 平面轮廓（Polygon/MultiPolygon）。"""

    parts: list[BaseGeometry] = []
    for surface in geometry.get("boundaries", []) or []:
        rings: list[list[tuple[float, float]]] = []
        for ring in surface:
            if len(ring) < 3:
                continue
            rings.append([(float(x), float(y)) for x, y in vertices[list(ring), :2].tolist()])
        if not rings:
            continue
        try:
            polygon = Polygon(rings[0], rings[1:])
        except (ValueError, TypeError):
            continue
        if polygon.is_empty:
            continue
        parts.append(_polygonal(make_valid(polygon)))
    if not parts:
        return Polygon()
    return _polygonal(make_valid(unary_union(parts)))


def _quality_flags(attributes: dict[str, Any]) -> list[str]:
    flags: list[str] = []
    if attributes.get("b3_h_dak_max") is None:
        flags.append(FLAG_MISSING_HEIGHT)
    if attributes.get("b3_h_maaiveld") is None:
        flags.append(FLAG_MISSING_GROUND)
    quality = attributes.get("b3_kwaliteitsindicator")
    if quality is None:
        flags.append(FLAG_QUALITY_MISSING)
    elif quality is False:
        flags.append(FLAG_QUALITY_FALSE)
    if attributes.get("b3_pw_onvoldoende") is True:
        flags.append(FLAG_PW_INSUFFICIENT)
    if attributes.get("b3_pw_datum") is None:
        flags.append(FLAG_NO_SOURCE_YEAR)
    for key in sorted(attributes):
        if not key.startswith("b3_nodata_fractie"):
            continue
        value = attributes[key]
        if isinstance(value, (int, float)) and not isinstance(value, bool) and float(value) > 0.0:
            flags.append(NODATA_PREFIX + key.removeprefix("b3_nodata_fractie_").upper())
    return flags


def _finite_or_none(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not np.isfinite(number):
        return None
    return number


def normalize_buildings_detailed(
    pages: list[CityJsonPage],
    bbox_rd: list[float] | tuple[float, ...],
    *,
    margin_m: float = 30.0,
) -> BuildingNormalization:
    if not pages:
        raise LowairError(ErrorCode.PARTIAL_DATA, "no CityJSON pages supplied", {})
    if len(bbox_rd) != 4:
        raise LowairError(ErrorCode.VALIDATION_ERROR, "bbox_rd must be [minx, miny, maxx, maxy]", {"bbox_rd": list(bbox_rd)})

    minx, miny, maxx, maxy = (float(v) for v in bbox_rd)
    area = box(minx, miny, maxx, maxy)
    expanded = box(minx - margin_m, miny - margin_m, maxx + margin_m, maxy + margin_m)

    feature_count = 0
    city_object_count = 0
    building_object_count = 0
    part_object_count = 0
    other_object_count = 0
    duplicate_ids: list[str] = []
    seen: dict[str, str] = {}
    rejected: list[dict[str, Any]] = []
    warnings: list[str] = []

    buildings: list[Building] = []
    sources: dict[str, BuildingSourceInfo] = {}
    inside = 0
    margin = 0
    outside = 0
    missing_height = 0

    for index, page in enumerate(pages):
        page_id = _page_id(page, index)
        for feature in iter_features(page):
            feature_count += 1
            objects = feature.city_objects or {}
            city_object_count += len(objects)
            for object_id, city_object in objects.items():
                object_type = city_object.get("type")
                if object_type == BUILDING_TYPE:
                    building_object_count += 1
                elif object_type == BUILDING_PART_TYPE:
                    part_object_count += 1
                    for parent in city_object.get("parents", []) or []:
                        if parent not in objects:
                            warnings.append(f"{page_id}: BuildingPart {object_id} 的 parent {parent} 不在本 Feature 内")
                    continue
                else:
                    other_object_count += 1
                    continue

                building_id = str(object_id)
                if building_id in seen:
                    duplicate_ids.append(building_id)
                    continue
                seen[building_id] = page_id

                attributes = city_object.get("attributes") or {}
                geometries = city_object.get("geometry") or []
                lod0 = next((g for g in geometries if str(g.get("lod")) == FOOTPRINT_LOD), None)
                if lod0 is None:
                    rejected.append({"building_id": building_id, "reason": "missing_lod0_footprint", "page": page_id})
                    continue
                footprint = footprint_from_lod0(lod0, feature.vertices)
                if footprint.is_empty or footprint.area <= 0.0:
                    rejected.append({"building_id": building_id, "reason": "degenerate_footprint", "page": page_id})
                    continue

                if footprint.intersects(area):
                    inside += 1
                elif footprint.intersects(expanded):
                    margin += 1
                else:
                    outside += 1
                    continue

                roof_max = _finite_or_none(attributes.get("b3_h_dak_max"))
                ground = _finite_or_none(attributes.get("b3_h_maaiveld"))
                if roof_max is None:
                    missing_height += 1
                source_year = attributes.get("b3_pw_datum")
                if not isinstance(source_year, int) or isinstance(source_year, bool):
                    source_year = None
                flags = _quality_flags(attributes)
                building = Building(
                    building_id=building_id,
                    footprint_rd=RdGeometry(**_geometry_payload(footprint)),
                    ground_nap_m=ground,
                    roof_max_nap_m=roof_max,
                    source_year=source_year,
                    quality_flags=flags,
                    source_feature_id=feature.feature_id or building_id,
                )
                buildings.append(building)
                sources[building_id] = BuildingSourceInfo(
                    building_id=building_id,
                    source_feature_id=feature.feature_id or building_id,
                    page_id=page_id,
                    child_ids=tuple(str(child) for child in (city_object.get("children") or [])),
                    attributes=dict(attributes),
                )

    if duplicate_ids:
        warnings.append(f"跨页重复 Building ID {len(duplicate_ids)} 个，已按首次出现保留")
    if other_object_count:
        warnings.append(f"非 Building/BuildingPart 的 CityObject {other_object_count} 个，未计入栋数")

    buildings.sort(key=lambda item: item.building_id)
    return BuildingNormalization(
        buildings=buildings,
        sources=sources,
        page_count=len(pages),
        feature_count=feature_count,
        city_object_count=city_object_count,
        building_object_count=building_object_count,
        building_part_object_count=part_object_count,
        other_object_count=other_object_count,
        unique_building_id_count=len(seen),
        duplicate_building_count=len(duplicate_ids),
        rejected=rejected,
        inside_bbox_count=inside,
        margin_count=margin,
        outside_count=outside,
        missing_height_count=missing_height,
        warnings=warnings,
    )


def _geometry_payload(geometry: BaseGeometry) -> dict[str, Any]:
    payload = mapping(geometry)
    geometry_type = payload["type"]
    if geometry_type not in ("Polygon", "MultiPolygon"):
        raise LowairError(
            ErrorCode.VALIDATION_ERROR,
            f"footprint geometry type not supported: {geometry_type}",
            {"type": geometry_type},
        )
    return {"type": geometry_type, "coordinates": _plain(payload["coordinates"])}


def _plain(value: Any) -> Any:
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    if isinstance(value, (np.floating, float)):
        return float(value)
    if isinstance(value, (np.integer, int)) and not isinstance(value, bool):
        return int(value)
    return value


def normalize_buildings(
    pages: list[CityJsonPage],
    bbox_rd: list[float] | tuple[float, ...],
    *,
    margin_m: float = 30.0,
) -> list[Building]:
    """冻结契约入口：返回 ``list[Building]``（含缺高度建筑）。"""

    return normalize_buildings_detailed(pages, bbox_rd, margin_m=margin_m).buildings
