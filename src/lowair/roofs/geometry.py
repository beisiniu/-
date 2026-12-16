"""屋顶几何工具（角色 B 空间工程所有）。

本模块只做纯几何计算，不含业务判定：
- RD 几何（``RdGeometry``）与 Shapely 几何之间的互转；
- 教学参数常量（倾角上限、向内退界距离、最小可用面积、接近父建筑最高屋面的容差）；
- 三维面法向量（Newell 方法，对凹多边形也稳定）与倾角；
- 退界多边形及其代表点（representative_point，不会落到面外）。

所有常量都是**教学模型参数**，不是行业场地认证标准，见 docs/规划规范/03 第3.1节。
"""

from __future__ import annotations

import math
from typing import Any, Sequence

import numpy as np
from shapely import make_valid
from shapely.geometry import MultiPolygon, Polygon, shape
from shapely.geometry.base import BaseGeometry

from ..schemas import RdGeometry

# ---- 教学模型参数（03 §3.1）。改动这些值等于改模型版本，必须同步质量报告。 ----
MAX_TILT_DEG = 5.0
INSET_M = 1.0
MIN_USABLE_AREA_M2 = 25.0
NEAR_MAX_TOLERANCE_M = 1.0

# 法向量模长低于该值视为退化面（面积≈0 或共线）。
_DEGENERATE_NORMAL_EPS = 1e-9


def polygonal(geometry: BaseGeometry) -> BaseGeometry:
    """只保留面状部分；非面状或空几何统一返回空 Polygon。"""
    if geometry is None or geometry.is_empty:
        return Polygon()
    if isinstance(geometry, (Polygon, MultiPolygon)):
        return geometry
    geoms = getattr(geometry, "geoms", None)
    if geoms is None:
        return Polygon()
    parts: list[Polygon] = []
    for part in geoms:
        if part.is_empty:
            continue
        if isinstance(part, Polygon):
            parts.append(part)
        elif isinstance(part, MultiPolygon):
            parts.extend(p for p in part.geoms if not p.is_empty)
    if not parts:
        return Polygon()
    if len(parts) == 1:
        return parts[0]
    return MultiPolygon(parts)


def polygon_from_rd(geometry: RdGeometry | dict[str, Any]) -> BaseGeometry:
    """RdGeometry → Shapely 几何；非法环用 make_valid 修复，只保留面状部分。"""
    payload = geometry.model_dump() if isinstance(geometry, RdGeometry) else geometry
    try:
        parsed = shape(payload)
    except Exception:  # 坐标结构异常：按退化面处理，由调用方记录原因
        return Polygon()
    if not parsed.is_valid:
        parsed = make_valid(parsed)
    return polygonal(parsed)


def _ring_coordinates(ring: Any) -> list[list[float]]:
    return [[float(x), float(y)] for x, y in ring.coords]


def rd_geometry_from_shapely(geometry: BaseGeometry) -> RdGeometry:
    """Shapely 面 → RdGeometry（RD 米制中间数据，显式不是 RFC7946 交换文件）。"""
    geometry = polygonal(geometry)
    if isinstance(geometry, MultiPolygon):
        coordinates = [
            [_ring_coordinates(part.exterior)] + [_ring_coordinates(hole) for hole in part.interiors]
            for part in geometry.geoms
        ]
        return RdGeometry(type="MultiPolygon", coordinates=coordinates)
    coordinates = [_ring_coordinates(geometry.exterior)] + [
        _ring_coordinates(hole) for hole in geometry.interiors
    ]
    return RdGeometry(type="Polygon", coordinates=coordinates)


def inset_polygon(geometry: BaseGeometry) -> BaseGeometry:
    """向内退界 INSET_M 后的可用面；可能为空或多块。"""
    geometry = polygonal(geometry)
    if geometry.is_empty:
        return Polygon()
    return polygonal(geometry.buffer(-INSET_M))


def representative_xy(geometry: BaseGeometry) -> tuple[float, float] | None:
    """代表点：保证落在面内（不用可能落到面外的质心）。空几何返回 None。"""
    geometry = polygonal(geometry)
    if geometry.is_empty:
        return None
    point = geometry.representative_point()
    return (float(point.x), float(point.y))


def usable_position_xy(polygon: BaseGeometry, inset: BaseGeometry | None = None) -> tuple[float, float] | None:
    """退界多边形内的代表点；退界为空时退回原面代表点。"""
    inset = inset_polygon(polygon) if inset is None else inset
    position = representative_xy(inset)
    if position is not None:
        return position
    return representative_xy(polygon)


def newell_normal(points: Sequence[Sequence[float]] | np.ndarray) -> np.ndarray | None:
    """Newell 法向量（未归一化）。对凹多边形与非共面环同样稳定。"""
    array = np.asarray(points, dtype=float)
    if array.ndim != 2 or array.shape[0] < 3 or array.shape[1] != 3:
        return None
    if not np.isfinite(array).all():
        return None
    following = np.roll(array, -1, axis=0)
    normal = np.array(
        [
            float(np.sum((array[:, 1] - following[:, 1]) * (array[:, 2] + following[:, 2]))),
            float(np.sum((array[:, 2] - following[:, 2]) * (array[:, 0] + following[:, 0]))),
            float(np.sum((array[:, 0] - following[:, 0]) * (array[:, 1] + following[:, 1]))),
        ],
        dtype=float,
    )
    if not np.isfinite(normal).all() or float(np.linalg.norm(normal)) <= _DEGENERATE_NORMAL_EPS:
        return None
    return normal


def unit_normal(points: Sequence[Sequence[float]] | np.ndarray) -> np.ndarray | None:
    """单位法向量；统一朝向 z≥0（屋面朝上），tilt 只依赖 |nz|，朝向不影响倾角。"""
    normal = newell_normal(points)
    if normal is None:
        return None
    length = float(np.linalg.norm(normal))
    unit = normal / length
    if unit[2] < 0:
        unit = -unit
    return unit


def tilt_degrees(normal: Sequence[float] | np.ndarray) -> float:
    """与水平面的夹角（度）。使用 |nz|，与法向量朝向无关。"""
    array = np.asarray(normal, dtype=float)
    length = float(np.linalg.norm(array))
    if length <= _DEGENERATE_NORMAL_EPS:
        raise ValueError("degenerate normal")
    cosine = min(1.0, max(0.0, abs(float(array[2])) / length))
    return float(math.degrees(math.acos(cosine)))


def max_nap_m(vertices: Sequence[Sequence[float]] | np.ndarray) -> float | None:
    """面顶点最大 NAP 高程；无有效顶点返回 None。"""
    array = np.asarray(vertices, dtype=float)
    if array.size == 0 or array.ndim != 2 or array.shape[1] != 3:
        return None
    if not np.isfinite(array).all():
        return None
    return float(array[:, 2].max())
