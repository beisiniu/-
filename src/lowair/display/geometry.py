"""显示面几何工具：法线、局部平面基底、面内三角化校验、轮廓挤出与示意光照。

只用于派生显示资产，不修改计算用 Building/RoofFace/障碍/路径几何。
- 法线用 Newell 法（``roofs.geometry.newell_normal``），保持外壳绕序，不强制朝上；
- 每个面在自身平面内建立局部二维基底后三角化（含孔洞），绝不把竖墙投到 XY；
- 固定示意光照只产生 0..1 的 ``tint`` 系数，不宣称太阳/天气。
"""

from __future__ import annotations

from typing import Any, Sequence

import numpy as np
import shapely
from shapely.geometry import Polygon

from ..roofs.geometry import newell_normal

# 容差与常量（写入 manifest.quality，便于复核）
DEGENERATE_NORMAL_EPS = 1e-9
PLANARITY_TOL_M = 0.02
AREA_ABS_TOL_M2 = 1e-4
AREA_REL_TOL = 1e-4
COORD_DECIMALS = 4  # 0.1 mm；回算 RD/NAP 误差远小于 1 cm 目标
RING_DEDUPE_EPS = 1e-9
MIN_POLYGON_AREA_M2 = 1e-9

# 固定示意光照：direction_to_light 为指向光源的单位向量（西南上方），
# tint = ambient + (1 - ambient) * max(0, n·L)，不代表观测太阳/天气。
LIGHT_DIRECTION = np.array([-0.35, -0.45, 0.82], dtype=float)
LIGHT_DIRECTION = LIGHT_DIRECTION / float(np.linalg.norm(LIGHT_DIRECTION))
LIGHT_AMBIENT = 0.25


def clean_ring(points: np.ndarray, eps: float = RING_DEDUPE_EPS) -> np.ndarray:
    """去掉相邻重复点与闭合重复末点（不改变绕序）。"""
    arr = np.asarray(points, dtype=float).reshape(-1, 3)
    if arr.shape[0] == 0:
        return arr
    kept: list[np.ndarray] = [arr[0]]
    for point in arr[1:]:
        if float(np.linalg.norm(point - kept[-1])) > eps:
            kept.append(point)
    while len(kept) > 1 and float(np.linalg.norm(kept[-1] - kept[0])) <= eps:
        kept.pop()
    return np.asarray(kept, dtype=float)


def unit_normal_exterior(ring: np.ndarray) -> np.ndarray | None:
    """外环 Newell 单位法向量，保持源绕序（不翻转到朝上）；退化返回 None。"""
    normal = newell_normal(ring)
    if normal is None:
        return None
    length = float(np.linalg.norm(normal))
    if not np.isfinite(length) or length <= DEGENERATE_NORMAL_EPS:
        return None
    return normal / length


def plane_basis(normal: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """面自身平面的正交二维基底 (u, v)，满足 u × v = normal（右手系）。"""
    unit = np.asarray(normal, dtype=float)
    helper = (
        np.array([1.0, 0.0, 0.0]) if abs(float(unit[0])) < 0.9 else np.array([0.0, 1.0, 0.0])
    )
    u = helper - float(np.dot(helper, unit)) * unit
    length = float(np.linalg.norm(u))
    if length <= 0.0 or not np.isfinite(length):
        raise ValueError("degenerate plane basis")
    u = u / length
    v = np.cross(unit, u)
    return u, v


def project_rings_to_plane(
    rings: Sequence[np.ndarray], center: np.ndarray, normal: np.ndarray
) -> list[np.ndarray]:
    u, v = plane_basis(normal)
    projected: list[np.ndarray] = []
    for ring in rings:
        rel = np.asarray(ring, dtype=float) - center
        projected.append(np.column_stack([rel @ u, rel @ v]))
    return projected


def planarity_deviation(
    rings: Sequence[np.ndarray], center: np.ndarray, normal: np.ndarray
) -> float:
    """所有环顶点到过 center、法向 normal 平面的最大距离（米）。"""
    worst = 0.0
    for ring in rings:
        if ring.size == 0:
            continue
        rel = np.asarray(ring, dtype=float) - center
        worst = max(worst, float(np.max(np.abs(rel @ normal))))
    return worst


def triangulate_polygon_2d(polygon: Polygon) -> tuple[int, float]:
    """在面自身局部二维基底内三角化（含孔洞）；返回 (三角形数, 三角形面积和)。

    凸多边形（无孔）用扇形三角化；其余用 GEOS constrained Delaunay（遵守边界与孔洞）。
    """
    if polygon.is_empty or polygon.area <= MIN_POLYGON_AREA_M2:
        return 0, 0.0
    if not polygon.interiors:
        shell = np.asarray(polygon.exterior.coords, dtype=float)[:-1]
        if shell.shape[0] >= 3:
            edges = np.roll(shell, -1, axis=0) - shell
            following = np.roll(edges, -1, axis=0)
            cross = edges[:, 0] * following[:, 1] - edges[:, 1] * following[:, 0]
            scale = max(1.0, float(np.max(np.abs(shell))))
            eps = 1e-12 * scale * scale
            if float(cross.min()) >= -eps or float(cross.max()) <= eps:
                return int(shell.shape[0] - 2), float(polygon.area)
    triangles = shapely.constrained_delaunay_triangles(polygon)
    geoms = list(getattr(triangles, "geoms", []))
    if not geoms and not triangles.is_empty:
        geoms = [triangles]
    count = 0
    area = 0.0
    for triangle in geoms:
        if triangle.is_empty:
            continue
        area += float(triangle.area)
        count += 1
    return count, float(area)


def polygon_parts(geometry: Any) -> list[Polygon]:
    """从 Polygon/MultiPolygon/GeometryCollection 中提取非空面状部件（供 make_valid 修复后使用）。"""
    if geometry is None or getattr(geometry, "is_empty", True):
        return []
    gtype = getattr(geometry, "geom_type", "")
    if gtype == "Polygon":
        return [geometry]
    if gtype == "MultiPolygon":
        return [part for part in geometry.geoms if not part.is_empty]
    parts: list[Polygon] = []
    for child in getattr(geometry, "geoms", []) or []:
        parts.extend(polygon_parts(child))
    return parts


def triangulate_parts(parts: Sequence[Polygon]) -> tuple[int, float]:
    count = 0
    area = 0.0
    for part in parts:
        c, a = triangulate_polygon_2d(part)
        count += c
        area += a
    return count, float(area)


def face_tint(normal: Sequence[float]) -> float:
    """固定光向漫反射系数（0..1，示意，不宣称太阳/天气）。"""
    array = np.asarray(normal, dtype=float)
    length = float(np.linalg.norm(array))
    if length <= 0.0 or not np.isfinite(length):
        return LIGHT_AMBIENT
    diffuse = max(0.0, float(np.dot(array / length, LIGHT_DIRECTION)))
    return round(LIGHT_AMBIENT + (1.0 - LIGHT_AMBIENT) * diffuse, 3)


# ---------------------------------------------------------------------------
# 轮廓（Footprint）解析、挤出与缺高度占位轮廓
# ---------------------------------------------------------------------------


def _signed_area_xy(ring_xy: np.ndarray) -> float:
    x = ring_xy[:, 0]
    y = ring_xy[:, 1]
    return 0.5 * float(np.dot(x, np.roll(y, -1)) - np.dot(y, np.roll(x, -1)))


def _ring_xy(coords: Sequence[Sequence[float]]) -> np.ndarray:
    arr = np.asarray(coords, dtype=float)
    if arr.ndim != 2 or arr.shape[1] < 2:
        raise ValueError("ring coordinates must be (N, 2+)")
    arr = arr[:, :2]
    if arr.shape[0] >= 2 and float(np.linalg.norm(arr[0] - arr[-1])) <= 1e-9:
        arr = arr[:-1]
    return arr


def _oriented_rings_xy(polygon: Polygon) -> list[np.ndarray]:
    """返回 [外环(CCW), 内环(CW), ...]，去掉闭合重复点；退化环跳过。"""
    rings: list[np.ndarray] = []
    exterior = _ring_xy(polygon.exterior.coords)
    if exterior.shape[0] < 3:
        return []
    if _signed_area_xy(exterior) < 0.0:
        exterior = exterior[::-1]
    rings.append(exterior)
    for interior in polygon.interiors:
        hole = _ring_xy(interior.coords)
        if hole.shape[0] < 3:
            continue
        if _signed_area_xy(hole) > 0.0:
            hole = hole[::-1]
        rings.append(hole)
    return rings


def footprint_polygons(payload: Any) -> list[Polygon]:
    """RdGeometry dict（Polygon/MultiPolygon）→ shapely Polygon 列表（保留孔洞/分块）。"""
    if not isinstance(payload, dict):
        return []
    gtype = payload.get("type")
    coordinates = payload.get("coordinates") or []
    try:
        if gtype == "Polygon":
            return [_polygon_from_rings(coordinates)]
        if gtype == "MultiPolygon":
            return [_polygon_from_rings(part) for part in coordinates if part]
    except Exception:  # noqa: BLE001 - 异常轮廓按缺失处理
        return []
    return []


def _polygon_from_rings(rings: Sequence[Any]) -> Polygon:
    if not rings:
        raise ValueError("empty polygon")
    exterior = _ring_xy(rings[0])
    holes = [_ring_xy(ring) for ring in rings[1:]]
    return Polygon(exterior, holes)


def _lift(rings_xy: Sequence[np.ndarray], z: float) -> list[np.ndarray]:
    return [
        np.column_stack([ring[:, 0], ring[:, 1], np.full(ring.shape[0], float(z), dtype=float)])
        for ring in rings_xy
    ]


def extrude_footprint_specs(
    polygons: Sequence[Polygon], base_z: float, top_z: float
) -> list[dict[str, Any]]:
    """简化挤出：保留孔洞与 MultiPolygon 全部分块，顶面 roof / 底面 ground / 侧面 wall。

    返回面规格 [{rings:[np.ndarray(N,3),...], semantic, surface}]（绝对 RD/NAP）。
    """
    specs: list[dict[str, Any]] = []
    for p_index, polygon in enumerate(polygons):
        if polygon is None or polygon.is_empty:
            continue
        rings_xy = _oriented_rings_xy(polygon)
        if not rings_xy:
            continue
        specs.append(
            {
                "rings": _lift(rings_xy, top_z),
                "semantic": "roof",
                "surface": f"extruded-top-p{p_index}",
            }
        )
        # 底面：外环反向 → 法线朝下（-z），绕序与外壳一致。
        bottom_rings = [ring[::-1] for ring in rings_xy]
        specs.append(
            {
                "rings": _lift(bottom_rings, base_z),
                "semantic": "ground",
                "surface": f"extruded-ground-p{p_index}",
            }
        )
        for r_index, ring in enumerate(rings_xy):
            count = ring.shape[0]
            for edge_index in range(count):
                p0 = ring[edge_index]
                p1 = ring[(edge_index + 1) % count]
                quad = np.array(
                    [
                        [p0[0], p0[1], float(base_z)],
                        [p1[0], p1[1], float(base_z)],
                        [p1[0], p1[1], float(top_z)],
                        [p0[0], p0[1], float(top_z)],
                    ],
                    dtype=float,
                )
                specs.append(
                    {
                        "rings": [quad],
                        "semantic": "wall",
                        "surface": f"extruded-wall-p{p_index}-r{r_index}-e{edge_index}",
                    }
                )
    return specs


def outline_specs(polygons: Sequence[Polygon], z: float) -> list[dict[str, Any]]:
    """缺高度占位轮廓：只画平面轮廓（保留孔洞/分块），不补任何假高度。"""
    specs: list[dict[str, Any]] = []
    for p_index, polygon in enumerate(polygons):
        if polygon is None or polygon.is_empty:
            continue
        rings_xy = _oriented_rings_xy(polygon)
        if not rings_xy:
            continue
        specs.append(
            {
                "rings": _lift(rings_xy, z),
                "semantic": "unknown",
                "surface": f"placeholder-outline-p{p_index}",
            }
        )
    return specs


__all__ = [
    "AREA_ABS_TOL_M2",
    "AREA_REL_TOL",
    "COORD_DECIMALS",
    "DEGENERATE_NORMAL_EPS",
    "LIGHT_AMBIENT",
    "LIGHT_DIRECTION",
    "MIN_POLYGON_AREA_M2",
    "PLANARITY_TOL_M",
    "RING_DEDUPE_EPS",
    "clean_ring",
    "extrude_footprint_specs",
    "face_tint",
    "footprint_polygons",
    "outline_specs",
    "planarity_deviation",
    "plane_basis",
    "polygon_parts",
    "project_rings_to_plane",
    "triangulate_parts",
    "triangulate_polygon_2d",
    "unit_normal_exterior",
]
