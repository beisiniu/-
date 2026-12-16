"""屋顶面提取、站点几何筛选与候选空间分层（角色 B，T04）。

实现 ``lowair.interfaces.RoofService`` 的三个屋顶侧函数：

- ``extract_roof_faces``：从 3DBAG BuildingPart 的 LoD2.2 ``Solid``/``MultiSurface``
  语义面中提取 ``RoofSurface``；
- ``screen_sites``：教学模型筛选（倾角、退界面积、高程质量、接近父建筑最高屋面、
  出站净空），每栋建筑至多一个候选；
- ``stratify_candidates``：固定原点空间格网分层与名额上限。

硬约束（docs/规划规范/03 §3.1、01 §2）：
- 零人工采集：全部坐标来自冻结读取器还原的原始顶点，不手工补任何坐标或高度；
- 通过筛选的点 ``permission_status`` 永远是 ``unknown``，只叫“几何候选”；
- 被拒绝的面必须带明确原因，不静默丢弃。
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any, Iterator, Sequence

import numpy as np
from shapely import make_valid
from shapely.geometry import Polygon

from ..schemas import (
    Building,
    ErrorCode,
    GeometryScreenStatus,
    LowairError,
    PermissionStatus,
    RoofFace,
    RouteConfig,
    Site,
)
from ..sources.cityjson import CityJsonPage, iter_features, read_page
from .geometry import (
    INSET_M,
    MAX_TILT_DEG,
    MIN_USABLE_AREA_M2,
    NEAR_MAX_TOLERANCE_M,
    inset_polygon,
    max_nap_m,
    polygon_from_rd,
    polygonal,
    rd_geometry_from_shapely,
    tilt_degrees,
    unit_normal,
    usable_position_xy,
)

# 只读取 LoD2.2 语义面（03 §3.1.1）。其他 LoD 保留在原始数据里，不混用。
TARGET_LOD = "2.2"

# CityJSON 面类型（不含顶点索引层）。Solid/MultiSolid 按 shell→surface 展开，
# MultiSurface/CompositeSurface 直接按 surface 展开。
_SURFACE_TYPES = frozenset({"MultiSurface", "CompositeSurface"})

# ---- 拒绝原因码（普通字符串；ErrorCode 枚举里没有几何原因，扩展需协调者同意） ----
REASON_UNKNOWN_BUILDING = "UNKNOWN_BUILDING"
REASON_MISSING_HEIGHT = "MISSING_HEIGHT"
REASON_DEGENERATE_GEOMETRY = "DEGENERATE_GEOMETRY"
REASON_TILT_TOO_STEEP = "TILT_TOO_STEEP"
REASON_AREA_TOO_SMALL = "AREA_TOO_SMALL"
REASON_NOT_NEAR_ROOF_MAX = "NOT_NEAR_BUILDING_ROOF_MAX"
REASON_CRUISE_CLEARANCE = "CRUISE_CLEARANCE_EXCEEDED"
REASON_SUPERSEDED = "SUPERSEDED_BY_LARGER_FACE"
REASON_NO_ROOF_FACE = "NO_ROOF_FACE"

# ---- D2 质量资格规则：硬拒绝与软警告 ----
# 硬拒绝：3DBAG b3_kwaliteitsindicator=false 表示重建可能不正确（候选池与接收池共用）。
REASON_QUALITY_FLAG_FALSE = "QUALITY_INDICATOR_FALSE"
# 软警告：不拒绝资格，但须随筛选报告/候选/接收点披露。
SOFT_QUALITY_INDICATOR_MISSING = "QUALITY_INDICATOR_MISSING"
SOFT_NODATA_PREFIX = "NODATA_FRACTIE_"
SOFT_PW_ONVOLDOENDE = "PW_ONVOLDOENDE"
SOFT_NO_SOURCE_YEAR = "NO_SOURCE_YEAR"
SOFT_MISSING_GROUND = "MISSING_GROUND"
_SOFT_EXACT = frozenset(
    {
        SOFT_QUALITY_INDICATOR_MISSING,
        SOFT_PW_ONVOLDOENDE,
        SOFT_NO_SOURCE_YEAR,
        SOFT_MISSING_GROUND,
    }
)
# 仅由几何/屋面自身判定的硬原因（漏斗的 geometric_passed 阶段）。
GEOMETRIC_REASONS = frozenset(
    {REASON_DEGENERATE_GEOMETRY, REASON_TILT_TOO_STEEP, REASON_AREA_TOO_SMALL}
)

# 建筑级主原因优先级（固定顺序，保证质量报告可复现）。
_BUILDING_REASON_PRIORITY = (
    REASON_MISSING_HEIGHT,
    REASON_QUALITY_FLAG_FALSE,
    REASON_NO_ROOF_FACE,
    REASON_DEGENERATE_GEOMETRY,
    REASON_TILT_TOO_STEEP,
    REASON_AREA_TOO_SMALL,
    REASON_NOT_NEAR_ROOF_MAX,
    REASON_CRUISE_CLEARANCE,
    REASON_UNKNOWN_BUILDING,
)

# ---- 空间分层参数（03 §3.2） ----
STRATIFY_ORIGIN_RD = (0.0, 0.0)
STRATIFY_INITIAL_EDGE_M = 100.0
STRATIFY_MAX_EDGE_M = 1.0e7

# ---- 同进程面积提示 ----
# Site 冻结字段里没有可用面积，而分层规则要求“每组取面积最大的合格建筑”。
# extract_roof_faces / screen_sites 在同进程内登记 roof_id → (面积, 代表点x, 代表点y, 屋面高程)，
# stratify_candidates 在没有显式 roof_faces 时使用它；使用前核对代表点与高程，
# 不一致就视为未知面积并退回确定性次序（按 site_id）。这是契约缺口，见交接报告。
_AREA_HINTS: dict[str, tuple[float, float, float, float]] = {}


def reset_roof_area_hints() -> None:
    """清空同进程面积提示（测试与长时间进程使用）。"""
    _AREA_HINTS.clear()


def _register_area_hint(roof_id: str, area: float, x: float, y: float, nap: float) -> None:
    _AREA_HINTS[roof_id] = (float(area), float(x), float(y), float(nap))


# ---------------------------------------------------------------------------
# 提取
# ---------------------------------------------------------------------------


def _values_at(values: Any, index: int) -> Any:
    if isinstance(values, list) and 0 <= index < len(values):
        return values[index]
    return None


def _semantic_leaf(value: Any) -> Any:
    """取语义索引叶子；逐环给出索引时以外环（第一个环）为准。"""
    while isinstance(value, list):
        if not value:
            return None
        value = value[0]
    return value


def _iter_surfaces(geometry: dict[str, Any]) -> Iterator[tuple[tuple[str, ...], Any, Any]]:
    """产出 (路径标签, 环索引列表, 语义索引)。

    不假设单一嵌套结构：Solid 按 shell→surface→ring，MultiSolid 再多一层 solid，
    MultiSurface/CompositeSurface 直接 surface→ring；语义 ``values`` 逐面或逐环都接受。
    """
    gtype = geometry.get("type")
    boundaries = geometry.get("boundaries")
    if not isinstance(boundaries, list):
        return
    semantics = geometry.get("semantics")
    values = semantics.get("values") if isinstance(semantics, dict) else None

    if gtype == "Solid":
        for shell_i, shell in enumerate(boundaries):
            if not isinstance(shell, list):
                continue
            shell_values = _values_at(values, shell_i)
            for face_i, surface in enumerate(shell):
                yield (f"s{shell_i}", f"f{face_i}"), surface, _semantic_leaf(_values_at(shell_values, face_i))
    elif gtype == "MultiSolid":
        for solid_i, solid in enumerate(boundaries):
            if not isinstance(solid, list):
                continue
            solid_values = _values_at(values, solid_i)
            for shell_i, shell in enumerate(solid):
                if not isinstance(shell, list):
                    continue
                shell_values = _values_at(solid_values, shell_i)
                for face_i, surface in enumerate(shell):
                    yield (
                        (f"b{solid_i}", f"s{shell_i}", f"f{face_i}"),
                        surface,
                        _semantic_leaf(_values_at(shell_values, face_i)),
                    )
    elif gtype in _SURFACE_TYPES:
        for face_i, surface in enumerate(boundaries):
            yield (f"f{face_i}",), surface, _semantic_leaf(_values_at(values, face_i))


def _semantic_type(geometry: dict[str, Any], index: Any) -> str | None:
    semantics = geometry.get("semantics")
    if not isinstance(semantics, dict) or not isinstance(index, int) or isinstance(index, bool):
        return None
    surfaces = semantics.get("surfaces")
    if not isinstance(surfaces, list) or not (0 <= index < len(surfaces)):
        return None
    entry = surfaces[index]
    if not isinstance(entry, dict):
        return None
    value = entry.get("type")
    return value if isinstance(value, str) else None


def _building_lookup(buildings: Sequence[Building]) -> dict[str, Building]:
    lookup: dict[str, Building] = {}
    for building in buildings:
        lookup.setdefault(building.building_id, building)
        if building.source_feature_id:
            lookup.setdefault(building.source_feature_id, building)
    return lookup


def _resolve_building(
    lookup: dict[str, Building],
    object_id: str,
    city_object: dict[str, Any],
    feature_id: str,
    feature_objects: dict[str, Any],
) -> Building | None:
    """把 CityObject 解析到案例包里的 Building 记录。

    依次尝试：CityObject id、属性 ``identificatie``、所在 Feature id；
    BuildingPart 先用 parents，再用同一 Feature 内的 Building 父子关系。
    """
    candidates: list[str] = []
    if city_object.get("type") == "BuildingPart":
        parents = city_object.get("parents")
        if isinstance(parents, list):
            candidates.extend(str(parent) for parent in parents)
        for other_id, other in feature_objects.items():
            children = other.get("children")
            if isinstance(children, list) and object_id in children:
                candidates.append(str(other_id))
        if not candidates:
            buildings_here = [
                str(other_id)
                for other_id, other in feature_objects.items()
                if other.get("type") == "Building"
            ]
            if len(buildings_here) == 1:
                candidates.append(buildings_here[0])
    candidates.append(object_id)
    attributes = city_object.get("attributes")
    if isinstance(attributes, dict) and attributes.get("identificatie"):
        candidates.append(str(attributes["identificatie"]))
    if feature_id:
        candidates.append(feature_id)
    for key in candidates:
        record = lookup.get(key)
        if record is not None:
            return record
    return None


def _page_with_valid_features(page: CityJsonPage, report: dict[str, Any]) -> CityJsonPage:
    """剔除没有 vertices 的 Feature（冻结读取器会直接抛错），并记入报告。"""
    features = page.features
    kept = [feature for feature in features if feature.get("vertices") is not None]
    dropped = len(features) - len(kept)
    if dropped:
        report["features_without_vertices"] = report.get("features_without_vertices", 0) + dropped
        return CityJsonPage(
            data={**page.data, "features": kept},
            scale=page.scale,
            translate=page.translate,
            path=page.path,
            url=page.url,
        )
    return page


def _duplicate_key(building_id: str, rings_xyz: list[np.ndarray]) -> tuple[Any, ...]:
    points: list[tuple[float, float, float]] = []
    for ring in rings_xyz:
        for x, y, z in ring:
            points.append((round(float(x), 3), round(float(y), 3), round(float(z), 3)))
    return (building_id, tuple(sorted(points)))


def _build_face(
    rings_xyz: list[np.ndarray],
    building_id: str,
    roof_id: str,
    lod: str,
) -> tuple[RoofFace | None, str | None]:
    """把一个语义面转成 RoofFace；失败返回 (None, 原因)。"""
    if not rings_xyz:
        return None, "no_rings"
    exterior = rings_xyz[0]
    if exterior.shape[0] < 3:
        return None, "too_few_vertices"
    normal = unit_normal(exterior)
    if normal is None:
        return None, "degenerate_normal"
    try:
        tilt = tilt_degrees(normal)
    except ValueError:
        return None, "degenerate_normal"
    roof_nap = max_nap_m(np.vstack(rings_xyz))
    if roof_nap is None:
        return None, "non_finite_vertices"

    try:
        polygon = Polygon(
            [(float(x), float(y)) for x, y, _ in exterior],
            [[(float(x), float(y)) for x, y, _ in ring] for ring in rings_xyz[1:]],
        )
    except (ValueError, TypeError):
        return None, "invalid_ring"
    if not polygon.is_valid:
        polygon = make_valid(polygon)
    polygon = polygonal(polygon)
    if polygon.is_empty or polygon.area <= 0.0:
        return None, "degenerate_polygon"

    inset = inset_polygon(polygon)
    usable = float(inset.area) if not inset.is_empty else 0.0
    position = usable_position_xy(polygon, inset)
    if position is None:
        return None, "degenerate_polygon"
    _register_area_hint(roof_id, usable, position[0], position[1], roof_nap)

    vertices = [
        [float(x), float(y), float(z)] for ring in rings_xyz for x, y, z in ring
    ]
    face = RoofFace(
        roof_id=roof_id,
        building_id=building_id,
        polygon_xy_rd=rd_geometry_from_shapely(polygon),
        vertices_xyz_nap=vertices,
        normal=[float(component) for component in normal],
        tilt_deg=float(tilt),
        usable_area_m2=usable,
        source_geometry_lod=lod,
    )
    return face, None


def extract_roof_faces_with_report(
    cityjson_paths: Sequence[Path], buildings: Sequence[Building]
) -> tuple[list[RoofFace], dict[str, Any]]:
    """提取屋面并返回诊断计数（纯 dict，供质量报告使用）。"""
    lookup = _building_lookup(buildings)
    report: dict[str, Any] = {
        "pages": 0,
        "features": 0,
        "city_objects": 0,
        "building_objects": 0,
        "building_part_objects": 0,
        "parts_with_target_lod": 0,
        "parts_without_target_lod": 0,
        "surfaces_total": 0,
        "roof_surfaces": 0,
        "surfaces_without_semantics": 0,
        "faces_extracted": 0,
        "skipped": {},
        "duplicate_faces": 0,
        "unresolved_buildings": [],
        "features_without_vertices": 0,
    }
    skipped: dict[str, int] = {}
    unresolved: list[str] = []
    faces: list[RoofFace] = []
    seen: set[tuple[Any, ...]] = set()

    for path in cityjson_paths:
        page = read_page(Path(path))
        report["pages"] += 1
        page = _page_with_valid_features(page, report)
        for feature in iter_features(page):
            report["features"] += 1
            objects = feature.city_objects
            report["city_objects"] += len(objects)
            for object_id, city_object in objects.items():
                if not isinstance(city_object, dict):
                    continue
                object_type = city_object.get("type")
                if object_type == "Building":
                    report["building_objects"] += 1
                elif object_type == "BuildingPart":
                    report["building_part_objects"] += 1
                else:
                    continue
                building = _resolve_building(
                    lookup, str(object_id), city_object, feature.feature_id, objects
                )
                if building is None:
                    unresolved.append(str(object_id))
                    continue
                geometries = city_object.get("geometry")
                if not isinstance(geometries, list):
                    continue
                has_target = False
                for geometry_index, geometry in enumerate(geometries):
                    if not isinstance(geometry, dict):
                        continue
                    if str(geometry.get("lod")) != TARGET_LOD:
                        continue
                    has_target = True
                    lod_text = str(geometry.get("lod"))
                    for path_tags, surface, semantic_index in _iter_surfaces(geometry):
                        report["surfaces_total"] += 1
                        semantic_type = _semantic_type(geometry, semantic_index)
                        if semantic_type is None:
                            report["surfaces_without_semantics"] += 1
                            continue
                        if semantic_type != "RoofSurface":
                            continue
                        report["roof_surfaces"] += 1
                        if not isinstance(surface, list) or not surface:
                            skipped["empty_surface"] = skipped.get("empty_surface", 0) + 1
                            continue
                        rings_xyz: list[np.ndarray] = []
                        index_error = False
                        for ring in surface:
                            if not isinstance(ring, list) or not ring:
                                index_error = True
                                break
                            # 顶点索引必须是整数；小数或字符串一律按数据错误处理，不做静默截断。
                            if any(
                                not isinstance(value, int) or isinstance(value, bool)
                                for value in ring
                            ):
                                index_error = True
                                break
                            if any(index < 0 or index >= feature.vertices.shape[0] for index in ring):
                                index_error = True
                                break
                            rings_xyz.append(feature.vertices[ring])
                        if index_error:
                            skipped["invalid_vertex_index"] = skipped.get("invalid_vertex_index", 0) + 1
                            continue
                        key = _duplicate_key(building.building_id, rings_xyz)
                        if key in seen:
                            report["duplicate_faces"] += 1
                            continue
                        roof_id = "-".join([str(object_id), f"g{geometry_index}", *path_tags])
                        face, reason = _build_face(rings_xyz, building.building_id, roof_id, lod_text)
                        if face is None:
                            skipped[reason or "unknown"] = skipped.get(reason or "unknown", 0) + 1
                            continue
                        seen.add(key)
                        faces.append(face)
                if object_type == "BuildingPart":
                    if has_target:
                        report["parts_with_target_lod"] += 1
                    else:
                        report["parts_without_target_lod"] += 1

    faces.sort(key=lambda face: (face.building_id, face.roof_id))
    report["faces_extracted"] = len(faces)
    report["skipped"] = dict(sorted(skipped.items()))
    report["unresolved_buildings"] = sorted(set(unresolved))
    return faces, report


def extract_roof_faces(cityjson_paths: list[Path], buildings: list[Building]) -> list[RoofFace]:
    """实现 ``RoofService.extract_roof_faces``。"""
    faces, _ = extract_roof_faces_with_report(cityjson_paths, buildings)
    return faces


# ---------------------------------------------------------------------------
# 筛选
# ---------------------------------------------------------------------------


def _face_position_and_area(face: RoofFace) -> tuple[Any, Any, float, tuple[float, float] | None, float | None]:
    polygon = polygon_from_rd(face.polygon_xy_rd)
    inset = inset_polygon(polygon)
    area = float(inset.area) if not inset.is_empty else 0.0
    position = usable_position_xy(polygon, inset)
    roof_nap = max_nap_m(face.vertices_xyz_nap)
    return polygon, inset, area, position, roof_nap


def _face_geometry_check(face: RoofFace) -> dict[str, Any]:
    """仅由屋面自身判定的几何检查（漏斗的 geometric_passed 阶段）。"""
    polygon, inset, area, position, roof_nap = _face_position_and_area(face)
    geometric: list[str] = []
    if polygon.is_empty or position is None:
        geometric.append(REASON_DEGENERATE_GEOMETRY)
    if float(face.tilt_deg) > MAX_TILT_DEG:
        geometric.append(REASON_TILT_TOO_STEEP)
    if area < MIN_USABLE_AREA_M2:
        geometric.append(REASON_AREA_TOO_SMALL)
    return {
        "polygon": polygon,
        "inset": inset,
        "area": area,
        "position": position,
        "roof_nap_raw": roof_nap,
        "geometric_reasons": geometric,
    }


def face_geometry_reasons(face: RoofFace) -> list[str]:
    """返回屋面自身的几何硬拒绝原因（不含父楼/高度/质量/净空）。"""
    return list(_face_geometry_check(face)["geometric_reasons"])


def _soft_warnings_for_building(building: Building | None) -> list[str]:
    if building is None:
        return []
    warnings: list[str] = []
    for flag in building.quality_flags or []:
        if not isinstance(flag, str) or flag == REASON_QUALITY_FLAG_FALSE:
            continue
        if flag in _SOFT_EXACT or flag.startswith(SOFT_NODATA_PREFIX):
            if flag not in warnings:
                warnings.append(flag)
    return warnings


def _hard_reasons_from_geometry(
    geometry: dict[str, Any],
    building: Building | None,
    route_config: RouteConfig,
) -> list[str]:
    roof_nap = geometry["roof_nap_raw"]
    reasons: list[str] = []
    if building is None:
        reasons.append(REASON_UNKNOWN_BUILDING)
    elif building.roof_max_nap_m is None:
        reasons.append(REASON_MISSING_HEIGHT)
    if roof_nap is None and REASON_MISSING_HEIGHT not in reasons:
        reasons.append(REASON_MISSING_HEIGHT)
    if building is not None and REASON_QUALITY_FLAG_FALSE in (building.quality_flags or []):
        reasons.append(REASON_QUALITY_FLAG_FALSE)
    reasons.extend(geometry["geometric_reasons"])
    if building is not None and building.roof_max_nap_m is not None and roof_nap is not None:
        if roof_nap < float(building.roof_max_nap_m) - NEAR_MAX_TOLERANCE_M:
            reasons.append(REASON_NOT_NEAR_ROOF_MAX)
    if roof_nap is not None:
        if roof_nap + float(route_config.vertical_clearance_m) >= float(route_config.cruise_nap_m):
            reasons.append(REASON_CRUISE_CLEARANCE)
    return reasons


def face_qualification_reasons(
    face: RoofFace,
    building: Building | None,
    route_config: RouteConfig,
) -> tuple[list[str], list[str]]:
    """公共资格函数（D2）：返回 ``(hard_reasons, soft_warnings)``。

    - 硬拒绝（候选池与完整接收池共用）：父楼存在且高度有效、非质量硬拒绝、
      几何（倾角≤5°、退界面积≥25 m²、多边形有效）、接近父楼最高屋面
      （容差 ``NEAR_MAX_TOLERANCE_M = 1.0``）、出站净空（``roof_nap + clearance < cruise``）。
    - 软警告：``QUALITY_INDICATOR_MISSING``、``NODATA_FRACTIE_*``、``PW_ONVOLDOENDE``、
      ``NO_SOURCE_YEAR``、``MISSING_GROUND``；不拒绝，仅披露。
    """
    geometry = _face_geometry_check(face)
    return (
        _hard_reasons_from_geometry(geometry, building, route_config),
        _soft_warnings_for_building(building),
    )


def _evaluate_face(
    face: RoofFace,
    building: Building | None,
    route_config: RouteConfig,
) -> dict[str, Any]:
    """完整单面评估：资格原因直接调用公共函数 ``face_qualification_reasons``。"""
    geometry = _face_geometry_check(face)
    reasons, soft_warnings = face_qualification_reasons(face, building, route_config)
    return {
        "face": face,
        "building": building,
        "polygon": geometry["polygon"],
        "area": float(geometry["area"]),
        "position": geometry["position"],
        "roof_nap_raw": geometry["roof_nap_raw"],
        "geometric_reasons": list(geometry["geometric_reasons"]),
        "reasons": reasons,
        "soft_warnings": soft_warnings,
    }


def _building_reports(
    evaluated: Sequence[dict[str, Any]],
    lookup: dict[str, Building],
) -> list[dict[str, Any]]:
    """建筑级拒绝清单：只列没有任何合格面的建筑。"""
    faces_by_building: dict[str, list[dict[str, Any]]] = {}
    for item in evaluated:
        faces_by_building.setdefault(item["face"].building_id, []).append(item)
    building_reports: list[dict[str, Any]] = []
    building_ids = sorted(set(lookup) | set(faces_by_building))
    for building_id in building_ids:
        items = faces_by_building.get(building_id, [])
        passed = [item for item in items if not item["reasons"]]
        if passed:
            continue
        building = lookup.get(building_id)
        reasons: set[str] = set()
        soft: set[str] = set()
        for item in items:
            reasons.update(item["reasons"])
            soft.update(item.get("soft_warnings", ()))
        soft.update(_soft_warnings_for_building(building))
        if building is None:
            reasons.add(REASON_UNKNOWN_BUILDING)
        elif building.roof_max_nap_m is None:
            reasons.add(REASON_MISSING_HEIGHT)
        if not items:
            reasons.add(REASON_NO_ROOF_FACE)
        primary = next(
            (code for code in _BUILDING_REASON_PRIORITY if code in reasons),
            REASON_NO_ROOF_FACE,
        )
        building_reports.append(
            {
                "building_id": building_id,
                "reason": primary,
                "reasons": sorted(reasons),
                "roof_face_count": len(items),
                "best_usable_area_m2": max((item["area"] for item in items), default=0.0),
                "source_feature_id": building.source_feature_id if building is not None else None,
                "soft_warnings": sorted(soft),
            }
        )
    return building_reports


def _screen(
    roof_faces: Sequence[RoofFace],
    buildings: Sequence[Building],
    route_config: RouteConfig,
) -> tuple[list[Site], list[dict[str, Any]]]:
    lookup = {building.building_id: building for building in buildings}
    evaluated: list[dict[str, Any]] = []
    for face in roof_faces:
        item = _evaluate_face(face, lookup.get(face.building_id), route_config)
        position = item["position"]
        if position is None:
            # 退化面没有可用多边形：退回原始顶点，仍然不手工编造坐标。
            position = (
                (float(face.vertices_xyz_nap[0][0]), float(face.vertices_xyz_nap[0][1]))
                if face.vertices_xyz_nap
                else (0.0, 0.0)
            )
            if REASON_DEGENERATE_GEOMETRY not in item["reasons"]:
                item["reasons"].append(REASON_DEGENERATE_GEOMETRY)
            item["geometric_reasons"].append(REASON_DEGENERATE_GEOMETRY)
        roof_nap_site = item["roof_nap_raw"]
        if roof_nap_site is None:
            roof_nap_site = 0.0
        item["position"] = position
        item["roof_nap"] = float(roof_nap_site)
        _register_area_hint(
            face.roof_id, float(item["area"]), float(position[0]), float(position[1]), float(roof_nap_site)
        )
        evaluated.append(item)

    # 每栋建筑只保留一个最大合格屋面（并列按 roof_id）。
    best_by_building: dict[str, dict[str, Any]] = {}
    for item in evaluated:
        if item["reasons"]:
            continue
        current = best_by_building.get(item["face"].building_id)
        if current is None or (
            -item["area"],
            item["face"].roof_id,
        ) < (-current["area"], current["face"].roof_id):
            best_by_building[item["face"].building_id] = item
    for item in evaluated:
        if item["reasons"]:
            continue
        best = best_by_building.get(item["face"].building_id)
        if best is not item:
            item["reasons"] = [REASON_SUPERSEDED]

    sites: list[Site] = []
    for item in evaluated:
        face = item["face"]
        sites.append(
            Site(
                site_id=f"S-{face.roof_id}",
                roof_id=face.roof_id,
                building_id=face.building_id,
                position_rd=[float(item["position"][0]), float(item["position"][1])],
                roof_nap_m=float(item["roof_nap"]),
                usable_area_m2=float(item["area"]),
                geometry_screen_status=(
                    GeometryScreenStatus.REJECTED if item["reasons"] else GeometryScreenStatus.PASSED
                ),
                rejection_reasons=list(item["reasons"]),
                permission_status=PermissionStatus.UNKNOWN,
            )
        )

    building_reports = _building_reports(evaluated, lookup)
    return sites, building_reports


def screen_sites_with_report(
    roof_faces: list[RoofFace], buildings: list[Building], route_config: RouteConfig
) -> tuple[list[Site], list[dict[str, Any]]]:
    """筛选并返回建筑级拒绝清单（纯 dict，供质量报告使用）。"""
    return _screen(roof_faces, buildings, route_config)


def screen_sites(
    roof_faces: list[RoofFace], buildings: list[Building], route_config: RouteConfig
) -> list[Site]:
    """实现 ``RoofService.screen_sites``。

    返回**全部**屋面对应的 Site：通过的每栋建筑一个（``passed``），
    其余面带 ``rejection_reasons``（``rejected``）。``permission_status`` 恒为 ``unknown``。
    """
    sites, _ = _screen(roof_faces, buildings, route_config)
    return sites


def build_screening_report(
    roof_faces: Sequence[RoofFace],
    buildings: Sequence[Building],
    route_config: RouteConfig,
    *,
    sites: Sequence[Site] | None = None,
    candidates: Sequence[Site] | None = None,
) -> dict[str, Any]:
    """生成场景目录 ``screening.json`` 的筛选报告（D2）。

    漏斗阶段（顺序固定、计数单调不增）：
    ``semantic_roof_faces -> geometric_passed -> qualified -> one_per_building -> stratified_candidates``。
    逐面/逐楼拒绝原因和软警告计数均可由本报告直接解释。
    """
    lookup = {building.building_id: building for building in buildings}
    site_by_roof: dict[str, Site] | None = None
    if sites is not None:
        site_by_roof = {site.roof_id: site for site in sites}
    else:
        computed_sites, _ = _screen(roof_faces, buildings, route_config)
        site_by_roof = {site.roof_id: site for site in computed_sites}

    evaluated: list[dict[str, Any]] = []
    for face in roof_faces:
        item = _evaluate_face(face, lookup.get(face.building_id), route_config)
        if item["position"] is None:
            position = (
                (float(face.vertices_xyz_nap[0][0]), float(face.vertices_xyz_nap[0][1]))
                if face.vertices_xyz_nap
                else (0.0, 0.0)
            )
            if REASON_DEGENERATE_GEOMETRY not in item["reasons"]:
                item["reasons"].append(REASON_DEGENERATE_GEOMETRY)
            item["geometric_reasons"].append(REASON_DEGENERATE_GEOMETRY)
            item["position"] = position
        evaluated.append(item)

    geometric_passed = sum(
        1
        for item in evaluated
        if not any(reason in GEOMETRIC_REASONS for reason in item["geometric_reasons"])
    )
    qualified = sum(1 for item in evaluated if not item["reasons"])
    one_per_building = sum(
        1
        for site in (site_by_roof or {}).values()
        if site.geometry_screen_status == GeometryScreenStatus.PASSED
    )

    rejected_faces: list[dict[str, Any]] = []
    reason_counts: dict[str, int] = {}
    soft_warning_counts: dict[str, int] = {}
    for item in evaluated:
        face = item["face"]
        for warning in item["soft_warnings"]:
            soft_warning_counts[warning] = soft_warning_counts.get(warning, 0) + 1
        site = (site_by_roof or {}).get(face.roof_id)
        reasons = list(site.rejection_reasons) if site is not None else list(item["reasons"])
        if not reasons:
            if site is not None and site.geometry_screen_status == GeometryScreenStatus.PASSED:
                continue
        if not reasons:
            continue
        for reason in reasons:
            reason_counts[reason] = reason_counts.get(reason, 0) + 1
        roof_nap = item["roof_nap_raw"]
        rejected_faces.append(
            {
                "roof_id": face.roof_id,
                "building_id": face.building_id,
                "reasons": reasons,
                "area_m2": float(item["area"]),
                "roof_nap_m": None if roof_nap is None else float(roof_nap),
                "tilt_deg": float(face.tilt_deg),
                "polygon_xy_rd": face.polygon_xy_rd.model_dump(mode="json"),
                "soft_warnings": list(item["soft_warnings"]),
            }
        )

    candidate_soft_warnings: dict[str, list[str]] = {}
    if candidates is not None:
        soft_by_roof = {
            item["face"].roof_id: list(item["soft_warnings"]) for item in evaluated
        }
        for site in candidates:
            warnings = soft_by_roof.get(site.roof_id) or []
            if warnings:
                candidate_soft_warnings[site.roof_id] = warnings

    return {
        "funnel": {
            "semantic_roof_faces": len(roof_faces),
            "geometric_passed": int(geometric_passed),
            "qualified": int(qualified),
            "one_per_building": int(one_per_building),
            "stratified_candidates": len(candidates) if candidates is not None else 0,
        },
        "rejected_buildings": _building_reports(evaluated, lookup),
        "rejected_faces": rejected_faces,
        "reason_counts": dict(sorted(reason_counts.items())),
        "soft_warning_counts": dict(sorted(soft_warning_counts.items())),
        "candidate_soft_warnings": candidate_soft_warnings,
    }


# ---------------------------------------------------------------------------
# 空间分层
# ---------------------------------------------------------------------------


def _area_for_site(site: Site, area_by_roof: dict[str, float] | None) -> float | None:
    if area_by_roof is not None:
        area = area_by_roof.get(site.roof_id)
        return float(area) if area is not None else None
    if site.usable_area_m2 is not None:
        return float(site.usable_area_m2)
    hint = _AREA_HINTS.get(site.roof_id)
    if hint is None:
        return None
    area, x, y, nap = hint
    if (
        abs(x - float(site.position_rd[0])) > 1e-6
        or abs(y - float(site.position_rd[1])) > 1e-6
        or abs(nap - float(site.roof_nap_m)) > 1e-6
    ):
        return None
    return float(area)


def _group_key(x: float, y: float, edge_m: float) -> tuple[int, int]:
    origin_x, origin_y = STRATIFY_ORIGIN_RD
    return (
        int(math.floor((x - origin_x) / edge_m)),
        int(math.floor((y - origin_y) / edge_m)),
    )


def stratify_candidates_with_report(
    sites: list[Site],
    cap: int,
    forced_sites: list[str],
    *,
    roof_faces: Sequence[RoofFace] | None = None,
) -> tuple[list[Site], dict[str, Any]]:
    """分层并返回诊断（组数、边长、面积来源、是否补位）。"""
    if not isinstance(cap, int) or isinstance(cap, bool) or cap < 0:
        raise LowairError(
            ErrorCode.VALIDATION_ERROR, "cap must be a non-negative integer", {"cap": cap}
        )
    eligible = [
        site for site in sites if site.geometry_screen_status == GeometryScreenStatus.PASSED
    ]
    by_id = {site.site_id: site for site in eligible}
    forced_ids: list[str] = []
    for site_id in forced_sites:
        if site_id in forced_ids:
            continue
        if site_id not in by_id:
            raise LowairError(
                ErrorCode.VALIDATION_ERROR,
                "forced site is not an eligible candidate",
                {"site_id": site_id, "eligible_count": len(eligible)},
            )
        forced_ids.append(site_id)
    if len(forced_ids) > cap:
        raise LowairError(
            ErrorCode.VALIDATION_ERROR,
            "forced sites exceed the candidate cap",
            {"forced": len(forced_ids), "cap": cap},
        )

    area_by_roof: dict[str, float] | None = None
    if roof_faces is not None:
        area_by_roof = {face.roof_id: float(face.usable_area_m2) for face in roof_faces}
    areas: dict[str, float | None] = {
        site.site_id: _area_for_site(site, area_by_roof) for site in eligible
    }
    area_source = (
        "roof_faces"
        if area_by_roof is not None
        else ("process_hints" if any(value is not None for value in areas.values()) else "unknown")
    )

    def sort_key(site: Site) -> tuple[float, str]:
        area = areas[site.site_id]
        # 面积未知时按 0 处理并以 site_id 决胜，仍然确定性，但会记入诊断。
        return (-(area if area is not None else 0.0), site.site_id)

    remaining = cap - len(forced_ids)
    selected: list[Site] = [by_id[site_id] for site_id in forced_ids]
    forced_set = set(forced_ids)
    edge = STRATIFY_INITIAL_EDGE_M
    group_count = 0
    filled = 0
    if remaining > 0 and len(eligible) > len(forced_ids):
        while True:
            groups: dict[tuple[int, int], list[Site]] = {}
            for site in eligible:
                groups.setdefault(
                    _group_key(float(site.position_rd[0]), float(site.position_rd[1]), edge), []
                ).append(site)
            for members in groups.values():
                members.sort(key=sort_key)
            unsatisfied = [
                key for key, members in groups.items() if not any(m.site_id in forced_set for m in members)
            ]
            group_count = len(unsatisfied)
            if group_count <= remaining or edge >= STRATIFY_MAX_EDGE_M:
                break
            edge *= 2.0
        winners: list[Site] = []
        for key in sorted(unsatisfied):
            candidates = [site for site in groups[key] if site.site_id not in forced_set]
            if candidates:
                winners.append(candidates[0])
        winners = winners[:remaining]
        selected.extend(winners)
        slots = remaining - len(winners)
        if slots > 0:
            # 只排除实际已选 ID（固定点 + 已入选 winners），不能统一跳过每组首个剩余点：
            # 含固定点的组、或 winners 因名额截断未入选的组，其最佳剩余点都应进入轮转补位。
            selected_ids = {site.site_id for site in selected}
            queues = [
                [site for site in groups[key] if site.site_id not in selected_ids]
                for key in sorted(groups)
            ]
            index = 0
            while slots > 0 and any(queues):
                queue = queues[index % len(queues)]
                if queue:
                    selected.append(queue.pop(0))
                    slots -= 1
                    filled += 1
                index += 1

    selected.sort(key=lambda site: site.site_id)
    report = {
        "cap": cap,
        "eligible_count": len(eligible),
        "forced_count": len(forced_ids),
        "selected_count": len(selected),
        "edge_m": edge,
        "group_count": group_count,
        "filled_by_rotation": filled,
        "area_source": area_source,
        "unknown_area_sites": sorted(
            site_id for site_id, value in areas.items() if value is None
        ),
        "origin_rd": list(STRATIFY_ORIGIN_RD),
    }
    return selected, report


def stratify_candidates(sites: list[Site], cap: int, forced_sites: list[str]) -> list[Site]:
    """实现 ``RoofService.stratify_candidates``。

    固定原点 (0,0) RD、初始 100 m 边长分组；每组取可用面积最大的合格建筑
    （并列按 site_id）；组数超过名额时边长加倍重分组；余位按组序固定轮转补入。
    固定点先占名额，超上限或固定点不在合格池时报 ``VALIDATION_ERROR``。
    """
    selected, _ = stratify_candidates_with_report(sites, cap, forced_sites)
    return selected


__all__ = [
    "GEOMETRIC_REASONS",
    "MAX_TILT_DEG",
    "INSET_M",
    "MIN_USABLE_AREA_M2",
    "NEAR_MAX_TOLERANCE_M",
    "REASON_AREA_TOO_SMALL",
    "REASON_CRUISE_CLEARANCE",
    "REASON_DEGENERATE_GEOMETRY",
    "REASON_MISSING_HEIGHT",
    "REASON_NOT_NEAR_ROOF_MAX",
    "REASON_NO_ROOF_FACE",
    "REASON_QUALITY_FLAG_FALSE",
    "REASON_SUPERSEDED",
    "REASON_TILT_TOO_STEEP",
    "REASON_UNKNOWN_BUILDING",
    "SOFT_MISSING_GROUND",
    "SOFT_NODATA_PREFIX",
    "SOFT_NO_SOURCE_YEAR",
    "SOFT_PW_ONVOLDOENDE",
    "SOFT_QUALITY_INDICATOR_MISSING",
    "STRATIFY_INITIAL_EDGE_M",
    "STRATIFY_MAX_EDGE_M",
    "STRATIFY_ORIGIN_RD",
    "TARGET_LOD",
    "build_screening_report",
    "extract_roof_faces",
    "extract_roof_faces_with_report",
    "face_geometry_reasons",
    "face_qualification_reasons",
    "reset_roof_area_hints",
    "screen_sites",
    "screen_sites_with_report",
    "stratify_candidates",
    "stratify_candidates_with_report",
]
