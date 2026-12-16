"""真实 LoD2.2 显示资产派生构建器（只读派生；不修改计算用几何）。

输入：冻结案例包 ``<data_root>/case_bundles/<case_id>``（manifest.json + 原始分页 CityJSON + normalized/buildings.geojson）。
输出：``<data_root>/display/<case_id>/lod22-v1/``（manifest.json + tiles/<tile_id>.json）。

要点（D14 / 任务书 11.5）：
- 逐页校验 raw 分页 sha256；与 manifest 不符的页面记录 warning/failed，绝不静默使用；
- 严格使用 ``sources.cityjson.read_page/iter_features`` 的每页 transform（Float64 还原后减去统一 origin）；
- Building/BuildingPart 父子关系与 roof_id 规则复用 ``roofs.service``，保证 LoD2.2 RoofSurface 与正式提取一致；
- 逐面 Newell 法线（保持绕序）、自身平面二维基底三角化（含孔洞）、退化/非共面/越界/面积差均记录；
- render_mode 降级：source_lod22 → source_lower_lod(1.3→1.2) → extruded_footprint → missing_height；解码异常 decode_failed；
- 绝不生成无来源的窗户/道路/树木/停机坪/纹理，缺高度不补 3 m 假高度。
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import shutil
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

import numpy as np
from shapely import make_valid
from shapely.geometry import MultiPolygon, Polygon

from ..case_bundles import paths as bundle_paths
from ..case_bundles.service import load_buildings
from ..roofs.service import (
    TARGET_LOD,
    _building_lookup,
    _iter_surfaces,
    _resolve_building,
    _semantic_type,
)
from ..schemas import Building, ErrorCode, LowairError
from ..sources.cityjson import CityJsonPage, iter_features, read_page
from ..storage.paths import PathViolation, default_data_root, is_safe_id, safe_join
from .geometry import (
    AREA_ABS_TOL_M2,
    AREA_REL_TOL,
    COORD_DECIMALS,
    DEGENERATE_NORMAL_EPS,
    LIGHT_AMBIENT,
    LIGHT_DIRECTION,
    MIN_POLYGON_AREA_M2,
    PLANARITY_TOL_M,
    clean_ring,
    extrude_footprint_specs,
    face_tint,
    footprint_polygons,
    outline_specs,
    planarity_deviation,
    polygon_parts,
    project_rings_to_plane,
    triangulate_parts,
    triangulate_polygon_2d,
    unit_normal_exterior,
)
from .paths import (
    CRS,
    RENDER_VERSION,
    TILE_ID_RE,
    TILE_SIZE_M,
    VERTICAL_DATUM,
    manifest_path,
    package_dir,
    tile_url,
    tiles_dir,
)

FOOTPRINT_LOD = "0"
LOWER_LODS: tuple[str, ...] = ("1.3", "1.2")

SEMANTIC_BY_TYPE: dict[str, str] = {
    "RoofSurface": "roof",
    "WallSurface": "wall",
    "GroundSurface": "ground",
}
SEMANTIC_KEYS: tuple[str, ...] = ("roof", "wall", "ground", "unknown")

RENDER_MODES: tuple[str, ...] = (
    "source_lod22",
    "source_lower_lod",
    "extruded_footprint",
    "missing_height",
    "decode_failed",
)
RENDER_MODE_LABELS: dict[str, str] = {
    "source_lod22": "源 LoD2.2 真实几何",
    "source_lower_lod": "源低 LOD (LoD1.3/LoD1.2)",
    "extruded_footprint": "简化挤出（源 LoD0 轮廓 + roof_max）",
    "missing_height": "缺高度占位轮廓（不补假高度）",
    "decode_failed": "解码失败",
}

FAILED_FACE_RECORD_LIMIT = 1000

PAGE_ROLES = ("Building", "BuildingPart")


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class FaceRecord:
    rings: list[np.ndarray]  # 绝对 RD/NAP float64 坐标，rings[0]=外环，其余=内环
    semantic: str  # roof | wall | ground | unknown
    part: str
    surface: str
    lod: str
    roof_id: str | None
    normal: tuple[float, float, float]
    area_m2: float
    tint: float
    triangle_count: int
    issues: list[str] = field(default_factory=list)


@dataclass(slots=True)
class _GeometryBucket:
    """单栋建筑在原始分页中收集到的几何（按 LoD 汇总）。"""

    target_present: bool = False
    target_faces: list[FaceRecord] = field(default_factory=list)
    target_failed: int = 0
    target_surfaces_seen: int = 0
    lower_pending: list[tuple[str, int, str, dict[str, Any], np.ndarray]] = field(
        default_factory=list
    )  # (object_id, geometry_index, lod, geometry, vertices)
    lod0_min_z: float | None = None


@dataclass
class _Quality:
    max_coordinate_error_m: float = 0.0
    max_area_error_m2: float = 0.0
    max_planarity_deviation_m: float = 0.0
    vertices_checked: int = 0
    faces_checked: int = 0


class _FailureLog:
    """失败面记录：保留前 LIMIT 条明细，计数与原因始终完整。"""

    def __init__(self, limit: int = FAILED_FACE_RECORD_LIMIT) -> None:
        self.limit = limit
        self.entries: list[dict[str, Any]] = []
        self.count = 0
        self.reason_counts: dict[str, int] = {}

    def add(
        self,
        building_id: str,
        part: str,
        surface: str,
        lod: str,
        reasons: Sequence[str],
        detail: str | None = None,
    ) -> None:
        self.count += 1
        for reason in reasons:
            self.reason_counts[reason] = self.reason_counts.get(reason, 0) + 1
        if len(self.entries) < self.limit:
            entry: dict[str, Any] = {
                "building_id": building_id,
                "part": part,
                "surface": surface,
                "lod": lod,
                "reasons": list(reasons),
            }
            if detail:
                entry["detail"] = detail
            self.entries.append(entry)

    @property
    def truncated(self) -> bool:
        return self.count > len(self.entries)


class _IssueLog:
    """软质量问题面记录（面仍显示，但原因写入 manifest 与 face.issues，绝不静默）。"""

    def __init__(self, limit: int = FAILED_FACE_RECORD_LIMIT) -> None:
        self.limit = limit
        self.entries: list[dict[str, Any]] = []
        self.count = 0
        self.reason_counts: dict[str, int] = {}

    def add(
        self,
        building_id: str,
        part: str,
        surface: str,
        lod: str,
        issues: Sequence[str],
        detail: str | None = None,
    ) -> None:
        self.count += 1
        for issue in issues:
            self.reason_counts[issue] = self.reason_counts.get(issue, 0) + 1
        if len(self.entries) < self.limit:
            entry: dict[str, Any] = {
                "building_id": building_id,
                "part": part,
                "surface": surface,
                "lod": lod,
                "issues": list(issues),
            }
            if detail:
                entry["detail"] = detail
            self.entries.append(entry)

    @property
    def truncated(self) -> bool:
        return self.count > len(self.entries)


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _finite_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _cityjson_page_entries(bundle_dir: Path, case_manifest: dict[str, Any]) -> list[dict[str, Any]]:
    """manifest.raw_files 中 role=cityjson_page 的分页（优先）；否则回退 raw/*page*.json。"""
    raw_files = case_manifest.get("raw_files")
    entries: list[dict[str, Any]] = []
    if isinstance(raw_files, list):
        entries = [
            dict(entry)
            for entry in raw_files
            if isinstance(entry, dict) and entry.get("role") == "cityjson_page"
        ]
    if entries:
        entries.sort(
            key=lambda item: (
                item.get("page_index") is None,
                item.get("page_index") if isinstance(item.get("page_index"), int) else 0,
                str(item.get("raw_path")),
            )
        )
        return entries
    raw_dir = bundle_dir / "raw"
    if raw_dir.is_dir():
        for path in sorted(raw_dir.glob("*page*.json")):
            if path.name.endswith("_buildings.json"):
                continue  # 排除 *_buildings.json 汇总页
            entries.append(
                {
                    "raw_path": f"raw/{path.name}",
                    "page_index": None,
                    "role": "cityjson_page",
                    "sha256": None,
                    "bytes": None,
                }
            )
    return entries


def _building_polygons(building: Building) -> list[Polygon]:
    try:
        payload = building.footprint_rd.model_dump()
    except Exception:  # noqa: BLE001
        return []
    return footprint_polygons(payload)


def _building_centroid(
    polygons: Sequence[Polygon], fallback: tuple[float, float]
) -> tuple[float, float]:
    if not polygons:
        return fallback
    try:
        geometry: Any = polygons[0] if len(polygons) == 1 else MultiPolygon(list(polygons))
        if geometry.is_empty:
            return fallback
        point = geometry.centroid
        if math.isfinite(float(point.x)) and math.isfinite(float(point.y)):
            return float(point.x), float(point.y)
        minx, miny, maxx, maxy = geometry.bounds
        return (float(minx) + float(maxx)) / 2.0, (float(miny) + float(maxy)) / 2.0
    except Exception:  # noqa: BLE001
        return fallback


def _geometry_min_z(geometry: dict[str, Any], vertices: np.ndarray) -> float | None:
    boundaries = geometry.get("boundaries")
    count = int(vertices.shape[0])
    values: list[float] = []

    def walk(node: Any) -> None:
        if not isinstance(node, list):
            return
        if node and all(isinstance(v, int) and not isinstance(v, bool) for v in node):
            for index in node:
                if 0 <= index < count:
                    z = float(vertices[index, 2])
                    if math.isfinite(z):
                        values.append(z)
            return
        for child in node:
            walk(child)

    try:
        walk(boundaries)
    except Exception:  # noqa: BLE001
        return None
    return min(values) if values else None


def _surface_rings(surface: Any, vertices: np.ndarray) -> tuple[list[np.ndarray] | None, list[str]]:
    """CityJSON surface（[外环, 内环...]）→ 绝对坐标环数组；索引必须为本 Feature 内整数。"""
    if not isinstance(surface, list) or not surface:
        return None, ["empty_surface"]
    rings: list[np.ndarray] = []
    vertex_count = int(vertices.shape[0])
    for ring in surface:
        if not isinstance(ring, list) or not ring:
            return None, ["empty_ring"]
        if any(not isinstance(v, int) or isinstance(v, bool) for v in ring):
            return None, ["invalid_vertex_index"]
        if any(v < 0 or v >= vertex_count for v in ring):
            return None, ["vertex_index_out_of_range"]
        rings.append(np.asarray(vertices[ring], dtype=float))
    return rings, []


def _make_face(
    rings_raw: Sequence[np.ndarray],
    *,
    semantic: str,
    part: str,
    surface: str,
    lod: str,
    roof_id: str | None,
    quality: _Quality,
    failures: _FailureLog,
    issues: _IssueLog,
    building_id: str,
) -> FaceRecord | None:
    """逐面校验并生成显示面记录：Newell 法线（保持绕序）+ 平面内三角化（含孔洞）。

    - 硬失败（几何不可用，面不进入瓦片并记入 failed_faces）：空环/顶点不足、退化法线、
      非有限坐标、退化多边形、三角化失败、三角化面积差超容差；
    - 软问题（仍按源环显示，原因记入 issue_faces 与 face.issues）：非共面超容差
      （non_coplanar，按最佳拟合平面投影显示）、自相交/非法环（invalid_polygon，用
      make_valid 修复后统计三角形，显示仍保留源环）。
    """
    try:
        rings = [clean_ring(np.asarray(ring, dtype=float)) for ring in rings_raw]
    except Exception as exc:  # noqa: BLE001
        failures.add(building_id, part, surface, lod, ["invalid_ring"], detail=str(exc)[:120])
        return None
    if not rings or rings[0].shape[0] < 3:
        failures.add(building_id, part, surface, lod, ["ring_too_few_vertices"])
        return None
    if any(ring.shape[0] < 3 for ring in rings[1:]):
        failures.add(building_id, part, surface, lod, ["hole_ring_too_few_vertices"])
        return None
    if any(not np.isfinite(ring).all() for ring in rings):
        failures.add(building_id, part, surface, lod, ["non_finite_vertex"])
        return None

    exterior = rings[0]
    normal = unit_normal_exterior(exterior)
    if normal is None:
        failures.add(building_id, part, surface, lod, ["degenerate_normal"])
        return None
    face_issues: list[str] = []
    issue_details: list[str] = []
    try:
        center = exterior.mean(axis=0)
        deviation = planarity_deviation(rings, center, normal)
        if deviation > quality.max_planarity_deviation_m:
            quality.max_planarity_deviation_m = deviation
        if deviation > PLANARITY_TOL_M:
            face_issues.append("non_coplanar")
            issue_details.append(f"max_deviation_m={deviation:.4f}")
        rings_2d = project_rings_to_plane(rings, center, normal)
        polygon = Polygon(rings_2d[0], rings_2d[1:])
    except Exception as exc:  # noqa: BLE001
        failures.add(building_id, part, surface, lod, ["invalid_ring"], detail=str(exc)[:120])
        return None
    if polygon.is_empty:
        failures.add(building_id, part, surface, lod, ["degenerate_polygon"])
        return None

    if polygon.is_valid:
        area = float(polygon.area)
        try:
            triangle_count, triangle_area = triangulate_polygon_2d(polygon)
        except Exception as exc:  # noqa: BLE001
            failures.add(
                building_id,
                part,
                surface,
                lod,
                ["triangulation_error"],
                detail=f"{type(exc).__name__}: {exc}"[:120],
            )
            return None
    else:
        # 源环自相交/自接触：保留源环显示，用 make_valid 的合法面状部件做三角化统计。
        try:
            repaired_parts = polygon_parts(make_valid(polygon))
            area = float(sum(part.area for part in repaired_parts))
            triangle_count, triangle_area = triangulate_parts(repaired_parts)
        except Exception as exc:  # noqa: BLE001
            failures.add(
                building_id,
                part,
                surface,
                lod,
                ["invalid_polygon"],
                detail=f"{type(exc).__name__}: {exc}"[:120],
            )
            return None
        face_issues.append("invalid_polygon")
        issue_details.append(f"make_valid_parts={len(repaired_parts)}")
        if area <= MIN_POLYGON_AREA_M2:
            failures.add(building_id, part, surface, lod, ["degenerate_polygon"])
            return None

    error = abs(float(triangle_area) - area)
    if error > quality.max_area_error_m2:
        quality.max_area_error_m2 = error
    tolerance = max(AREA_ABS_TOL_M2, AREA_REL_TOL * area)
    if triangle_count <= 0:
        failures.add(building_id, part, surface, lod, ["triangulation_failed"])
        return None
    if error > tolerance:
        failures.add(
            building_id,
            part,
            surface,
            lod,
            ["triangulation_area_mismatch"],
            detail=f"area_error_m2={error:.6f}, tolerance_m2={tolerance:.6f}",
        )
        return None

    quality.faces_checked += 1
    if face_issues:
        issues.add(
            building_id,
            part,
            surface,
            lod,
            face_issues,
            detail="; ".join(issue_details) if issue_details else None,
        )
    return FaceRecord(
        rings=rings,
        semantic=semantic,
        part=str(part),
        surface=str(surface),
        lod=str(lod),
        roof_id=roof_id,
        normal=(round(float(normal[0]), 6), round(float(normal[1]), 6), round(float(normal[2]), 6)),
        area_m2=area,
        tint=face_tint(normal),
        triangle_count=int(triangle_count),
        issues=face_issues,
    )


def _decode_geometry(
    geometry: dict[str, Any],
    vertices: np.ndarray,
    *,
    building_id: str,
    object_id: str,
    geometry_index: int,
    lod: str,
    assign_roof_id: bool,
    quality: _Quality,
    failures: _FailureLog,
    issues: _IssueLog,
) -> tuple[list[FaceRecord], int, int]:
    """解码单个 CityJSON geometry（Solid/MultiSolid/MultiSurface/CompositeSurface）。

    返回 (有效面列表, 失败面数, 遍历到的 surface 数)；失败面逐个记入 failures。
    """
    faces: list[FaceRecord] = []
    failed = 0
    seen = 0
    try:
        surface_items = list(_iter_surfaces(geometry))
    except Exception as exc:  # noqa: BLE001
        failures.add(
            building_id,
            str(object_id),
            f"g{geometry_index}",
            lod,
            ["surface_iter_error"],
            detail=f"{type(exc).__name__}: {exc}"[:160],
        )
        return [], 1, 0
    for path_tags, surface, semantic_index in surface_items:
        seen += 1
        surface_tag = "-".join(path_tags)
        semantic_type = _semantic_type(geometry, semantic_index)
        semantic = SEMANTIC_BY_TYPE.get(semantic_type, "unknown") if isinstance(semantic_type, str) else "unknown"
        roof_id: str | None = None
        if assign_roof_id and lod == TARGET_LOD and semantic_type == "RoofSurface":
            roof_id = "-".join([str(object_id), f"g{geometry_index}", *path_tags])
        rings, reasons = _surface_rings(surface, vertices)
        if rings is None:
            failures.add(building_id, str(object_id), surface_tag, lod, reasons)
            failed += 1
            continue
        record = _make_face(
            rings,
            semantic=semantic,
            part=str(object_id),
            surface=surface_tag,
            lod=lod,
            roof_id=roof_id,
            quality=quality,
            failures=failures,
            issues=issues,
            building_id=building_id,
        )
        if record is None:
            failed += 1
            continue
        faces.append(record)
    return faces, failed, seen


def _mark_page_buildings_untrusted(
    path: Path, lookup: dict[str, Building], page_failures: dict[str, str], reason: str
) -> None:
    """校验失败的页面：只读取对象 ID 定位受影响建筑并标为 decode_failed（不使用其几何）。"""
    try:
        data = json.loads(path.read_bytes())
    except Exception:  # noqa: BLE001
        return
    features = data.get("features") if isinstance(data, dict) else None
    if not isinstance(features, list):
        return
    for feature in features:
        if not isinstance(feature, dict):
            continue
        objects = feature.get("CityObjects")
        if not isinstance(objects, dict):
            continue
        feature_id = str(feature.get("id") or "")
        for object_id, city_object in objects.items():
            if not isinstance(city_object, dict):
                continue
            if city_object.get("type") not in PAGE_ROLES:
                continue
            try:
                record = _resolve_building(lookup, str(object_id), city_object, feature_id, objects)
            except Exception:  # noqa: BLE001
                record = None
            if record is not None:
                page_failures.setdefault(record.building_id, reason)


def _collect_geometry(
    bundle_dir: Path,
    page_entries: Sequence[dict[str, Any]],
    lookup: dict[str, Building],
    *,
    quality: _Quality,
    failures: _FailureLog,
    issues: _IssueLog,
    warnings: list[str],
) -> tuple[dict[str, _GeometryBucket], list[dict[str, Any]], dict[str, str], dict[str, int]]:
    """校验并解码全部分页：返回 (每栋几何桶, source_hashes, 页面失败建筑, 页面统计)。"""
    buckets: dict[str, _GeometryBucket] = {}
    source_hashes: list[dict[str, Any]] = []
    page_failures: dict[str, str] = {}
    stats = {
        "pages_total": len(page_entries),
        "pages_used": 0,
        "pages_failed": 0,
        "features": 0,
        "features_without_vertices": 0,
        "city_objects": 0,
        "raw_objects_skipped": 0,
    }

    for entry in page_entries:
        raw_path = str(entry.get("raw_path") or "")
        expected_sha = str(entry.get("sha256") or "")
        record: dict[str, Any] = {
            "raw_path": raw_path,
            "page_index": entry.get("page_index"),
            "role": "cityjson_page",
            "sha256": expected_sha or None,
            "bytes": entry.get("bytes"),
        }
        try:
            path = safe_join(bundle_dir, raw_path)
        except PathViolation:
            warnings.append(f"unsafe raw page path skipped: {raw_path!r}")
            source_hashes.append({**record, "verified": False, "reason": "unsafe_path"})
            stats["pages_failed"] += 1
            continue
        if not path.is_file():
            warnings.append(f"raw page missing: {raw_path}")
            source_hashes.append({**record, "verified": False, "reason": "missing"})
            stats["pages_failed"] += 1
            continue
        actual_sha = _sha256_file(path)
        actual_bytes = path.stat().st_size
        if not expected_sha:
            warnings.append(f"raw page without manifest sha256: {raw_path} (read with warning)")
        elif actual_sha != expected_sha:
            warnings.append(
                f"raw page sha256 mismatch: {raw_path} "
                f"(expected {expected_sha[:16]}..., got {actual_sha[:16]}...)"
            )
            source_hashes.append(
                {
                    **record,
                    "actual_sha256": actual_sha,
                    "bytes": actual_bytes,
                    "verified": False,
                    "reason": "sha256_mismatch",
                }
            )
            _mark_page_buildings_untrusted(
                path, lookup, page_failures, f"source_page_sha256_mismatch:{raw_path}"
            )
            stats["pages_failed"] += 1
            continue
        try:
            page = read_page(path)
        except Exception as exc:  # noqa: BLE001
            warnings.append(f"raw page decode failed: {raw_path}: {type(exc).__name__}: {exc}")
            source_hashes.append(
                {
                    **record,
                    "actual_sha256": actual_sha,
                    "bytes": actual_bytes,
                    "verified": True,
                    "reason": "decode_error",
                }
            )
            _mark_page_buildings_untrusted(
                path, lookup, page_failures, f"source_page_decode_error:{raw_path}"
            )
            stats["pages_failed"] += 1
            continue
        source_hashes.append(
            {**record, "sha256": actual_sha, "bytes": actual_bytes, "verified": bool(expected_sha)}
        )

        features = [
            feature
            for feature in page.features
            if isinstance(feature, dict) and feature.get("vertices") is not None
        ]
        dropped = len(page.features) - len(features)
        if dropped:
            warnings.append(f"{raw_path}: {dropped} feature(s) without vertices skipped")
            stats["features_without_vertices"] += dropped
        if not features:
            stats["pages_used"] += 1
            continue
        filtered = CityJsonPage(
            data={**page.data, "features": features},
            scale=page.scale,
            translate=page.translate,
            path=page.path,
            url=page.url,
        )
        try:
            decoded_features = list(iter_features(filtered))
        except Exception as exc:  # noqa: BLE001
            warnings.append(f"{raw_path}: feature iteration failed: {type(exc).__name__}: {exc}")
            _mark_page_buildings_untrusted(
                path, lookup, page_failures, f"source_page_decode_error:{raw_path}"
            )
            source_hashes[-1]["reason"] = "decode_error"
            stats["pages_failed"] += 1
            continue
        stats["pages_used"] += 1

        for feature in decoded_features:
            stats["features"] += 1
            objects = feature.city_objects or {}
            stats["city_objects"] += len(objects)
            _process_feature(
                buckets=buckets,
                objects=objects,
                feature_id=feature.feature_id,
                vertices=feature.vertices,
                lookup=lookup,
                quality=quality,
                failures=failures,
                issues=issues,
                stats=stats,
            )
    return buckets, source_hashes, page_failures, stats


def _process_feature(
    *,
    buckets: dict[str, _GeometryBucket],
    objects: dict[str, Any],
    feature_id: str,
    vertices: np.ndarray,
    lookup: dict[str, Building],
    quality: _Quality,
    failures: _FailureLog,
    issues: _IssueLog,
    stats: dict[str, int],
) -> None:
    """把单个 Feature 的 Building/BuildingPart 几何归到父建筑；顶点索引只在本 Feature 内。"""
    items_by_building: dict[str, list[tuple[str, int, str, dict[str, Any]]]] = {}
    for object_id, city_object in objects.items():
        if not isinstance(city_object, dict):
            continue
        object_type = city_object.get("type")
        if object_type not in PAGE_ROLES:
            continue
        building = _resolve_building(lookup, str(object_id), city_object, feature_id, objects)
        if building is None:
            stats["raw_objects_skipped"] += 1
            continue
        geometries = city_object.get("geometry")
        if not isinstance(geometries, list):
            continue
        for geometry_index, geometry in enumerate(geometries):
            if not isinstance(geometry, dict):
                continue
            lod = str(geometry.get("lod"))
            items_by_building.setdefault(building.building_id, []).append(
                (str(object_id), geometry_index, lod, geometry)
            )

    for building_id, items in items_by_building.items():
        bucket = buckets.setdefault(building_id, _GeometryBucket())
        has_target = any(lod == TARGET_LOD for (_o, _g, lod, _geom) in items)
        if has_target:
            bucket.target_present = True
        for object_id, geometry_index, lod, geometry in items:
            if lod == TARGET_LOD:
                faces, failed, seen = _decode_geometry(
                    geometry,
                    vertices,
                    building_id=building_id,
                    object_id=object_id,
                    geometry_index=geometry_index,
                    lod=lod,
                    assign_roof_id=True,
                    quality=quality,
                    failures=failures,
                    issues=issues,
                )
                bucket.target_faces.extend(faces)
                bucket.target_failed += failed
                bucket.target_surfaces_seen += seen
            elif lod == FOOTPRINT_LOD:
                z = _geometry_min_z(geometry, vertices)
                if z is not None:
                    bucket.lod0_min_z = z if bucket.lod0_min_z is None else min(bucket.lod0_min_z, z)
            elif lod in LOWER_LODS and not has_target:
                bucket.lower_pending.append((object_id, geometry_index, lod, dict(geometry), vertices))


# ---------------------------------------------------------------------------
# 建筑级分类
# ---------------------------------------------------------------------------


@dataclass
class _ClassifiedBuilding:
    building: Building
    source_lod: str | None
    render_mode: str
    quality_flags: list[str]
    roof_max_nap_m: float | None
    roof_ids: list[str]
    faces: list[FaceRecord]


def _synthetic_faces(
    specs: Sequence[dict[str, Any]],
    *,
    building_id: str,
    lod: str,
    quality: _Quality,
    failures: _FailureLog,
    issues: _IssueLog,
) -> list[FaceRecord]:
    faces: list[FaceRecord] = []
    for spec in specs:
        record = _make_face(
            spec["rings"],
            semantic=str(spec["semantic"]),
            part=building_id,
            surface=str(spec["surface"]),
            lod=lod,
            roof_id=None,
            quality=quality,
            failures=failures,
            issues=issues,
            building_id=building_id,
        )
        if record is not None:
            faces.append(record)
    return faces


def _classify_building(
    building: Building,
    bucket: _GeometryBucket,
    page_failure: str | None,
    *,
    quality: _Quality,
    failures: _FailureLog,
    issues: _IssueLog,
    warnings: list[str],
) -> _ClassifiedBuilding:
    building_id = building.building_id
    roof_max = _finite_float(building.roof_max_nap_m)
    ground = _finite_float(building.ground_nap_m)
    extra_flags: list[str] = []
    faces: list[FaceRecord] = []
    source_lod: str | None = None
    render_mode: str = "decode_failed"

    if page_failure is not None:
        extra_flags.append("DECODE_FAILED")
        render_mode = "decode_failed"
    elif bucket.target_present:
        if bucket.target_faces:
            faces = bucket.target_faces
            render_mode = "source_lod22"
            source_lod = TARGET_LOD
        else:
            render_mode = "decode_failed"
            extra_flags.append("DECODE_FAILED")
    else:
        lower_faces: list[FaceRecord] = []
        lower_lod: str | None = None
        lower_failure: str | None = None
        if bucket.lower_pending:
            present_lods = {item[2] for item in bucket.lower_pending}
            for lod in LOWER_LODS:
                if lod not in present_lods:
                    continue
                lfaces: list[FaceRecord] = []
                lfailed = 0
                lseen = 0
                for object_id, geometry_index, item_lod, geometry, vertices in bucket.lower_pending:
                    if item_lod != lod:
                        continue
                    decoded, failed, seen = _decode_geometry(
                        geometry,
                        vertices,
                        building_id=building_id,
                        object_id=object_id,
                        geometry_index=geometry_index,
                        lod=lod,
                        assign_roof_id=False,
                        quality=quality,
                        failures=failures,
                        issues=issues,
                    )
                    lfaces.extend(decoded)
                    lfailed += failed
                    lseen += seen
                if lfaces:
                    lower_faces = lfaces
                    lower_lod = lod
                    break
                if lfailed > 0 or lseen == 0:
                    lower_failure = (
                        f"{lod} geometry undecodable ({lfailed} face(s) failed)"
                        if lfailed > 0
                        else f"{lod} geometry contains no decodable surfaces"
                    )
        if lower_faces:
            faces = lower_faces
            render_mode = "source_lower_lod"
            source_lod = lower_lod
            extra_flags.append("LOWER_LOD_GEOMETRY")
        elif lower_failure is not None:
            render_mode = "decode_failed"
            extra_flags.append("DECODE_FAILED")
        else:
            polygons = _building_polygons(building)
            base_z: float | None = ground if ground is not None else bucket.lod0_min_z
            if roof_max is not None and polygons:
                if base_z is None:
                    base_z = 0.0
                    extra_flags.append("BASE_Z_FROM_DATUM")
                    warnings.append(
                        f"building {building_id}: ground height missing; extrusion base set to 0 m NAP datum"
                    )
                specs = extrude_footprint_specs(polygons, base_z, roof_max)
                faces = _synthetic_faces(
                    specs,
                    building_id=building_id,
                    lod=FOOTPRINT_LOD,
                    quality=quality,
                    failures=failures,
                    issues=issues,
                )
                if faces:
                    render_mode = "extruded_footprint"
                    source_lod = FOOTPRINT_LOD
                    extra_flags.append("SIMPLIFIED_EXTRUSION")
                else:
                    render_mode = "decode_failed"
                    extra_flags.append("DECODE_FAILED")
            elif roof_max is None and polygons:
                if base_z is None:
                    base_z = 0.0
                    extra_flags.append("BASE_Z_FROM_DATUM")
                specs = outline_specs(polygons, base_z)
                faces = _synthetic_faces(
                    specs,
                    building_id=building_id,
                    lod=FOOTPRINT_LOD,
                    quality=quality,
                    failures=failures,
                    issues=issues,
                )
                if faces:
                    render_mode = "missing_height"
                    source_lod = FOOTPRINT_LOD
                    extra_flags.append("PLACEHOLDER_OUTLINE")
                else:
                    render_mode = "decode_failed"
                    extra_flags.append("DECODE_FAILED")
            else:
                render_mode = "decode_failed"
                extra_flags.append("DECODE_FAILED")
                if not polygons:
                    warnings.append(f"building {building_id}: footprint missing or invalid; cannot render")

    roof_ids = [face.roof_id for face in faces if face.roof_id]
    quality_flags = [str(flag) for flag in (building.quality_flags or [])] + extra_flags
    return _ClassifiedBuilding(
        building=building,
        source_lod=source_lod,
        render_mode=render_mode,
        quality_flags=quality_flags,
        roof_max_nap_m=roof_max,
        roof_ids=roof_ids,
        faces=faces,
    )


# ---------------------------------------------------------------------------
# 输出与幂等
# ---------------------------------------------------------------------------


def _reusable_manifest(
    case_id: str, data_root: Path, case_hash: str, render_version: str
) -> dict[str, Any] | None:
    """case_hash + render_version 匹配且 tile 文件齐全时复用现有 manifest。"""
    out_dir = package_dir(case_id, data_root, render_version)
    path = out_dir / "manifest.json"
    if not path.is_file():
        return None
    try:
        manifest = json.loads(path.read_bytes())
    except (OSError, json.JSONDecodeError, ValueError):
        return None
    if not isinstance(manifest, dict):
        return None
    if (
        manifest.get("case_id") != case_id
        or manifest.get("case_hash") != case_hash
        or manifest.get("render_version") != render_version
    ):
        return None
    tiles = manifest.get("tiles")
    if not isinstance(tiles, list):
        return None
    for entry in tiles:
        if not isinstance(entry, dict):
            return None
        tile_id = entry.get("tile_id")
        if not isinstance(tile_id, str) or not TILE_ID_RE.match(tile_id):
            return None
        tile_file = out_dir / "tiles" / f"{tile_id}.json"
        if not tile_file.is_file():
            return None
        try:
            if tile_file.stat().st_size != int(entry.get("bytes") or -1):
                return None
        except (OSError, TypeError, ValueError):
            return None
    return manifest


def _write_json_atomic(path: Path, payload: Any) -> None:
    data = json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False).encode("utf-8")
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


# ---------------------------------------------------------------------------
# 主入口
# ---------------------------------------------------------------------------


def build_display_package(
    case_id: str,
    data_root: Path | str | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """构建（或复用）真实 LoD2.2 显示派生包，返回 manifest dict。

    - 输入只读冻结案例包 ``<data_root>/case_bundles/<case_id>``；
    - 输出 ``<data_root>/display/<case_id>/lod22-v1/``；
    - 幂等：case_hash + render_version 匹配且瓦片齐全时直接返回已有 manifest；force=True 强制重建。
    """
    started = time.perf_counter()
    case_id = str(case_id)
    if not is_safe_id(case_id):
        raise LowairError(
            ErrorCode.VALIDATION_ERROR, "invalid case_id", {"case_id": case_id[:64]}
        )
    root = Path(data_root).resolve() if data_root is not None else default_data_root()
    bundle_root = bundle_paths.bundle_root(root / "case_bundles")
    bundle_dir = bundle_paths.case_dir(case_id, bundle_root)
    bundle_manifest_path = bundle_dir / "manifest.json"
    if not bundle_manifest_path.is_file():
        raise LowairError(
            ErrorCode.NOT_FOUND,
            f"case bundle not found: {case_id}",
            {"case_id": case_id, "bundle_dir": str(bundle_dir)},
            retryable=False,
        )
    try:
        case_manifest = json.loads(bundle_manifest_path.read_bytes())
    except (OSError, json.JSONDecodeError) as exc:
        raise LowairError(
            ErrorCode.VALIDATION_ERROR,
            f"case manifest is not valid JSON: {exc}",
            {"case_id": case_id},
        ) from exc
    if not isinstance(case_manifest, dict):
        raise LowairError(
            ErrorCode.VALIDATION_ERROR, "case manifest must be a JSON object", {"case_id": case_id}
        )
    case_hash = str(case_manifest.get("bundle_hash") or "")
    if not case_hash:
        raise LowairError(
            ErrorCode.VALIDATION_ERROR,
            f"case manifest without bundle_hash: {case_id}",
            {"case_id": case_id},
        )
    raw_bbox = case_manifest.get("bbox_rd")
    if not isinstance(raw_bbox, list) or len(raw_bbox) != 4:
        raise LowairError(
            ErrorCode.VALIDATION_ERROR,
            "case manifest bbox_rd must be [minx, miny, maxx, maxy]",
            {"case_id": case_id},
        )
    bbox = [float(value) for value in raw_bbox]
    if not all(math.isfinite(value) for value in bbox):
        raise LowairError(
            ErrorCode.VALIDATION_ERROR, "case manifest bbox_rd is not finite", {"case_id": case_id}
        )
    origin = [(bbox[0] + bbox[2]) / 2.0, (bbox[1] + bbox[3]) / 2.0, 0.0]

    reuse = None if force else _reusable_manifest(case_id, root, case_hash, RENDER_VERSION)
    if reuse is not None:
        return reuse

    out_dir = package_dir(case_id, root, RENDER_VERSION)
    tiles_dir_path = tiles_dir(case_id, root, RENDER_VERSION)
    # 旧缓存不匹配（或 force）：先清理本包目录内旧产物，manifest 最后写入保证原子可见。
    if out_dir.exists():
        if tiles_dir_path.exists():
            shutil.rmtree(tiles_dir_path)
        old_manifest = out_dir / "manifest.json"
        if old_manifest.exists():
            old_manifest.unlink()
    tiles_dir_path.mkdir(parents=True, exist_ok=True)

    buildings = load_buildings(case_id, root=bundle_root)
    lookup = _building_lookup(buildings)
    page_entries = _cityjson_page_entries(bundle_dir, case_manifest)

    quality = _Quality()
    failures = _FailureLog()
    issues = _IssueLog()
    warnings: list[str] = []
    buckets, source_hashes, page_failures, page_stats = _collect_geometry(
        bundle_dir,
        page_entries,
        lookup,
        quality=quality,
        failures=failures,
        issues=issues,
        warnings=warnings,
    )

    render_modes: dict[str, int] = {mode: 0 for mode in RENDER_MODES}
    semantic_totals: dict[str, int] = {key: 0 for key in SEMANTIC_KEYS}
    totals = {"faces": 0, "vertices": 0, "triangles": 0, "roof_faces": 0}
    roof_id_set: set[str] = set()
    max_coordinate_error = 0.0
    global_bounds = [math.inf, math.inf, math.inf, -math.inf, -math.inf, -math.inf]
    tile_accum: dict[str, dict[str, Any]] = {}
    building_count = 0

    for building in buildings:
        building_count += 1
        building_id = building.building_id
        bucket = buckets.pop(building_id, None) or _GeometryBucket()
        classified = _classify_building(
            building,
            bucket,
            page_failures.get(building_id),
            quality=quality,
            failures=failures,
            issues=issues,
            warnings=warnings,
        )
        render_modes[classified.render_mode] = render_modes.get(classified.render_mode, 0) + 1
        polygons = _building_polygons(building)
        cx, cy = _building_centroid(polygons, (origin[0], origin[1]))
        tile_ix = math.floor(cx / TILE_SIZE_M)
        tile_iy = math.floor(cy / TILE_SIZE_M)
        tile_id = f"x{tile_ix}_y{tile_iy}"
        tile = tile_accum.get(tile_id)
        if tile is None:
            tile = {
                "buildings": [],
                "faces": [],
                "bounds": [math.inf, math.inf, math.inf, -math.inf, -math.inf, -math.inf],
                "building_bounds": [math.inf, math.inf, math.inf, -math.inf, -math.inf, -math.inf],
                "vertices": 0,
                "triangles": 0,
                "by_semantic": {key: 0 for key in SEMANTIC_KEYS},
                "render_modes": {mode: 0 for mode in RENDER_MODES},
            }
            tile_accum[tile_id] = tile
        building_index = len(tile["buildings"])
        # 无面瓦片（例如整页校验失败）仍给出真实的轮廓 bounds 兜底
        if polygons:
            z_lo = classified.faces[0].rings[0][:, 2].min() if classified.faces else None
            if z_lo is None:
                ground_value = _finite_float(building.ground_nap_m)
                z_lo = ground_value if ground_value is not None else 0.0
            z_hi = classified.roof_max_nap_m if classified.roof_max_nap_m is not None else float(z_lo)
            for polygon in polygons:
                minx, miny, maxx, maxy = polygon.bounds
                fb = tile["building_bounds"]
                if float(minx) < fb[0]:
                    fb[0] = float(minx)
                if float(miny) < fb[1]:
                    fb[1] = float(miny)
                if float(z_lo) < fb[2]:
                    fb[2] = float(z_lo)
                if float(maxx) > fb[3]:
                    fb[3] = float(maxx)
                if float(maxy) > fb[4]:
                    fb[4] = float(maxy)
                if float(z_hi) > fb[5]:
                    fb[5] = float(z_hi)
        tile["buildings"].append(
            {
                "building_id": building_id,
                "source_lod": classified.source_lod,
                "render_mode": classified.render_mode,
                "quality_flags": classified.quality_flags,
                "roof_max_nap_m": classified.roof_max_nap_m,
                "roof_ids": classified.roof_ids,
            }
        )
        tile["render_modes"][classified.render_mode] = (
            tile["render_modes"].get(classified.render_mode, 0) + 1
        )
        bounds = tile["bounds"]

        for face in classified.faces:
            rings_out: list[list[list[float]]] = []
            vertex_count = 0
            for ring in face.rings:
                ring_out: list[list[float]] = []
                for point in ring:
                    x = float(point[0])
                    y = float(point[1])
                    z = float(point[2])
                    dx = round(x - origin[0], COORD_DECIMALS)
                    dy = round(y - origin[1], COORD_DECIMALS)
                    dz = round(z - origin[2], COORD_DECIMALS)
                    error = max(
                        abs(dx + origin[0] - x),
                        abs(dy + origin[1] - y),
                        abs(dz + origin[2] - z),
                    )
                    if error > max_coordinate_error:
                        max_coordinate_error = error
                    quality.vertices_checked += 1
                    ring_out.append([dx, dy, dz])
                    if x < bounds[0]:
                        bounds[0] = x
                    if y < bounds[1]:
                        bounds[1] = y
                    if z < bounds[2]:
                        bounds[2] = z
                    if x > bounds[3]:
                        bounds[3] = x
                    if y > bounds[4]:
                        bounds[4] = y
                    if z > bounds[5]:
                        bounds[5] = z
                    if x < global_bounds[0]:
                        global_bounds[0] = x
                    if y < global_bounds[1]:
                        global_bounds[1] = y
                    if z < global_bounds[2]:
                        global_bounds[2] = z
                    if x > global_bounds[3]:
                        global_bounds[3] = x
                    if y > global_bounds[4]:
                        global_bounds[4] = y
                    if z > global_bounds[5]:
                        global_bounds[5] = z
                rings_out.append(ring_out)
                vertex_count += len(ring_out)
            face_json = {
                "rings": rings_out,
                "semantic": face.semantic,
                "building": building_index,
                "part": face.part,
                "surface": face.surface,
                "lod": face.lod,
                "roof_id": face.roof_id,
                "normal": [float(face.normal[0]), float(face.normal[1]), float(face.normal[2])],
                "area_m2": round(float(face.area_m2), 4),
                "tint": float(face.tint),
                "triangle_count": int(face.triangle_count),
            }
            if face.issues:
                face_json["issues"] = list(face.issues)
            tile["faces"].append(face_json)
            tile["vertices"] += vertex_count
            tile["triangles"] += face.triangle_count
            tile["by_semantic"][face.semantic] = tile["by_semantic"].get(face.semantic, 0) + 1
            totals["faces"] += 1
            totals["vertices"] += vertex_count
            totals["triangles"] += face.triangle_count
            semantic_totals[face.semantic] = semantic_totals.get(face.semantic, 0) + 1
            if face.roof_id:
                totals["roof_faces"] += 1
                roof_id_set.add(face.roof_id)

    # ---- 写瓦片（几何坐标相对 origin_rd_nap；bounds_rd_nap 为绝对 RD/NAP）
    tile_entries: list[dict[str, Any]] = []
    for tile_id in sorted(tile_accum):
        tile = tile_accum[tile_id]
        if math.isfinite(tile["bounds"][0]):
            bounds_source = tile["bounds"]
        elif math.isfinite(tile["building_bounds"][0]):
            bounds_source = tile["building_bounds"]
            for index in range(3):
                global_bounds[index] = min(global_bounds[index], bounds_source[index])
                global_bounds[index + 3] = max(global_bounds[index + 3], bounds_source[index + 3])
        else:
            bounds_source = [origin[0], origin[1], 0.0, origin[0], origin[1], 0.0]
        bounds_out = [round(float(value), 4) for value in bounds_source]
        stats = {
            "buildings": len(tile["buildings"]),
            "faces": len(tile["faces"]),
            "vertices": tile["vertices"],
            "triangles": tile["triangles"],
            "by_semantic": tile["by_semantic"],
            "render_modes": tile["render_modes"],
        }
        payload = {
            "tile_id": tile_id,
            "case_id": case_id,
            "case_hash": case_hash,
            "render_version": RENDER_VERSION,
            "crs": CRS,
            "origin_rd_nap": [origin[0], origin[1], 0.0],
            "bounds_rd_nap": bounds_out,
            "buildings": tile["buildings"],
            "faces": tile["faces"],
            "stats": stats,
        }
        data_bytes = json.dumps(
            payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False
        ).encode("utf-8")
        tile_file = tiles_dir_path / f"{tile_id}.json"
        tile_file.write_bytes(data_bytes)
        tile_entries.append(
            {
                "tile_id": tile_id,
                "url": tile_url(case_id, tile_id),
                "sha256": hashlib.sha256(data_bytes).hexdigest(),
                "bytes": len(data_bytes),
                "bounds_rd_nap": bounds_out,
                "buildings": stats["buildings"],
                "faces": stats["faces"],
                "vertices": stats["vertices"],
                "triangles": stats["triangles"],
            }
        )

    if math.isfinite(global_bounds[0]):
        bbox_rd_nap = [round(float(value), 4) for value in global_bounds]
    else:
        bbox_rd_nap = [bbox[0], bbox[1], 0.0, bbox[2], bbox[3], 0.0]

    counts = {
        "buildings": building_count,
        "source_buildings": len(buildings),
        "lod22_buildings": render_modes["source_lod22"],
        "lower_lod_buildings": render_modes["source_lower_lod"],
        "extruded_buildings": render_modes["extruded_footprint"],
        "missing_height_buildings": render_modes["missing_height"],
        "decode_failed_buildings": render_modes["decode_failed"],
        "degraded_buildings": building_count - render_modes["source_lod22"],
        "tiles": len(tile_entries),
        "faces": totals["faces"],
        "vertices": totals["vertices"],
        "triangles": totals["triangles"],
        "roof_faces": totals["roof_faces"],
        "unique_roof_ids": len(roof_id_set),
        "semantic_faces": semantic_totals,
        "unknown_semantic_faces": semantic_totals["unknown"],
        "failed_faces": failures.count,
        "failed_faces_recorded": len(failures.entries),
        "failed_faces_truncated": failures.truncated,
        "faces_with_issues": issues.count,
    }
    quality_payload = {
        "max_coordinate_error_m": max_coordinate_error,
        "coordinate_tolerance_m": 0.01,
        "coordinate_vertices_checked": quality.vertices_checked,
        "max_area_error_m2": quality.max_area_error_m2,
        "area_tolerance_m2": AREA_ABS_TOL_M2,
        "area_relative_tolerance": AREA_REL_TOL,
        "max_planarity_deviation_m": quality.max_planarity_deviation_m,
        "planarity_tolerance_m": PLANARITY_TOL_M,
        "faces_checked": quality.faces_checked,
        "failed_faces": failures.count,
        "failure_reasons": dict(sorted(failures.reason_counts.items())),
        "failed_faces_truncated": failures.truncated,
        "issue_reasons": dict(sorted(issues.reason_counts.items())),
        "faces_with_issues": issues.count,
        "issue_faces_truncated": issues.truncated,
        "unknown_semantic_faces": semantic_totals["unknown"],
    }
    legend = {
        "crs": CRS,
        "units": "meters; display coords relative to origin_rd_nap (RD New x/y, NAP z); elevation_scale=1.0",
        "semantic_classes": [
            {"key": "roof", "source_types": ["RoofSurface"], "label_zh": "屋面"},
            {"key": "wall", "source_types": ["WallSurface"], "label_zh": "墙面"},
            {"key": "ground", "source_types": ["GroundSurface"], "label_zh": "地面/底面"},
            {
                "key": "unknown",
                "source_types": [],
                "label_zh": "未知语义（仍按源几何显示）",
            },
        ],
        "render_modes": dict(RENDER_MODE_LABELS),
        "lighting": {
            "type": "fixed_diffuse",
            "direction_to_light": [round(float(value), 4) for value in LIGHT_DIRECTION],
            "ambient": LIGHT_AMBIENT,
            "note": "tint 为固定示意光照的面法线漫反射系数（0..1），不是观测太阳高度/方位或天气。",
        },
    }
    notes = [
        "显示资产为只读派生包：不修改计算用 Building/RoofFace/障碍/路径几何，也不参与候选筛选、路由、选址或仿真。",
        "坐标：x=x_rd-origin_x, y=y_rd-origin_y, z=z_nap-origin_z（米）；origin_rd_nap 为案例 bbox 中心 XY 与 0 m NAP；高程比例恒为 1。",
        "面法线按源外壳绕序（Newell 法）计算，不强制朝上；tint 为固定示意光照漫反射系数，不是观测太阳或天气。",
        "仅展示源 CityJSON 真实几何；未生成任何无来源的窗户、道路、树木、停机坪或纹理；前端参考平面（若绘制）不是 DEM/真实地形。",
        "render_mode: source_lod22=源 LoD2.2；source_lower_lod=源低 LOD(1.3/1.2)；extruded_footprint=简化挤出（源 LoD0 轮廓+roof_max，保留孔洞/分块）；missing_height=缺高度占位轮廓（不补假高度）；decode_failed=解码失败。",
        "quality_flags 可能附带显示派生标记：LOWER_LOD_GEOMETRY / SIMPLIFIED_EXTRUSION / PLACEHOLDER_OUTLINE / DECODE_FAILED / BASE_Z_FROM_DATUM。",
        "failed_faces 为硬失败面（不进入瓦片）；issue_faces 与 face.issues 为软质量问题（non_coplanar 按最佳拟合平面投影显示、invalid_polygon 用 make_valid 修复统计三角形，仍按源环显示，不静默）。",
        "LoD2.2 RoofSurface 的 roof_id 与正式屋顶提取规则一致：'-'.join([object_id, 'g<geometry_index>', *path_tags])；其余面 roof_id 为 null。",
        "degraded_buildings = 所有 render_mode != source_lod22 的建筑数。",
        "瓦片按 100 m 全局 RD 网格（tile_id=x{ix}_y{iy}，ix=floor(cx/100)）归属；整栋建筑按 footprint 质心归属单一瓦片；bounds_rd_nap 为绝对 RD/NAP。",
    ]

    manifest = {
        "case_id": case_id,
        "case_hash": case_hash,
        "render_version": RENDER_VERSION,
        "crs": CRS,
        "vertical_datum": VERTICAL_DATUM,
        "elevation_scale": 1.0,
        "origin_rd_nap": [origin[0], origin[1], 0.0],
        "bbox_rd": bbox,
        "bbox_rd_nap": bbox_rd_nap,
        "tile_size_m": TILE_SIZE_M,
        "coord_decimals": COORD_DECIMALS,
        "tiles": tile_entries,
        "counts": counts,
        "render_modes": render_modes,
        "render_mode_labels": dict(RENDER_MODE_LABELS),
        "quality": quality_payload,
        "failed_faces": failures.entries,
        "issue_faces": issues.entries,
        "source_hashes": source_hashes,
        "source_pages": page_stats,
        "legend": legend,
        "warnings": warnings,
        "notes": notes,
        "built_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "build_seconds": round(time.perf_counter() - started, 3),
        "generator": {
            "module": "lowair.display.builder",
            "render_version": RENDER_VERSION,
        },
    }
    _write_json_atomic(manifest_path(case_id, root, RENDER_VERSION), manifest)
    return manifest


__all__ = [
    "FAILED_FACE_RECORD_LIMIT",
    "LOWER_LODS",
    "RENDER_MODES",
    "RENDER_MODE_LABELS",
    "SEMANTIC_BY_TYPE",
    "FaceRecord",
    "build_display_package",
]
