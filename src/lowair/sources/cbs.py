"""CBS 100 m 网格（PDOK OGC API Features）读取、CRS84→EPSG:28992 投影与网格编号。

对应 02 规范第3节，要点：

- 存储 CRS 为 EPSG:28992，默认 GeoJSON 输出为 CRS84（经度、纬度顺序）；本模块统一投影回 RD New 米制。
- 计数是每格人数/住宅数，不是每平方米密度。
- 负值（-99995、-99997 等）是特殊代码，既不是负人口也不是 0；原值必须保留。
- 网格编号 ``crs28992res100m`` 形如 ``E0840N4467``，编码的是该格左下角 RD 坐标（单位 100 m）。
- 本模块只读取和投影，不做面积裁剪与需求权重；那属于 normalize/cells.py。
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import numpy as np
import shapely
from pyproj import Transformer
from shapely.geometry import shape

from ..schemas.common import ErrorCode, LowairError

ALLOWED_HOSTS = frozenset({"api.pdok.nl"})
SOURCE_CRS = "EPSG:4326"  # OGC CRS84，轴序为 (lon, lat)
TARGET_CRS = "EPSG:28992"  # RD New，米
CELL_SIZE_M = 100.0
CELL_ID_PATTERN = re.compile(r"^E(\d+)N(\d+)$")

POPULATION_FIELD = "aantal_inwoners"
HOUSING_FIELD = "aantal_woningen"
CELL_ID_FIELD = "crs28992res100m"
YEAR_FIELD = "jaarcode"


def assert_allowed_host(url: str) -> None:
    """只允许 PDOK 主机；分页链接不得跳到其他域名。"""

    host = urlsplit(url).hostname
    if host not in ALLOWED_HOSTS:
        raise LowairError(
            ErrorCode.VALIDATION_ERROR,
            f"CBS host not allowed: {host}",
            {"url": url, "allowed_hosts": sorted(ALLOWED_HOSTS)},
        )


@lru_cache(maxsize=4)
def _transformer(source_crs: str = SOURCE_CRS, target_crs: str = TARGET_CRS) -> Transformer:
    return Transformer.from_crs(source_crs, target_crs, always_xy=True)


def project_geometry(geometry: Any, source_crs: str = SOURCE_CRS) -> Any:
    """把 CRS84 几何投影到 EPSG:28992。

    先做经纬度范围检查，避免把已经是 RD 的坐标再投影一次而静默产生错误结果。
    """

    geom = shape(geometry) if isinstance(geometry, dict) else geometry
    if geom.is_empty:
        raise LowairError(ErrorCode.VALIDATION_ERROR, "empty CBS geometry", {"crs": source_crs})
    minx, miny, maxx, maxy = geom.bounds
    if not (-180.0 <= minx <= 180.0 and -90.0 <= miny <= 90.0 and -180.0 <= maxx <= 180.0 and -90.0 <= maxy <= 90.0):
        raise LowairError(
            ErrorCode.CRS_MISMATCH,
            "CBS geometry is not lon/lat (CRS84); refusing to project",
            {"bounds": [minx, miny, maxx, maxy], "expected_crs": source_crs},
        )
    transformer = _transformer(source_crs, TARGET_CRS)

    def _project(coords: np.ndarray) -> np.ndarray:
        x, y = transformer.transform(coords[:, 0], coords[:, 1])
        if coords.shape[1] >= 3:
            return np.column_stack([x, y, coords[:, 2]])
        return np.column_stack([x, y])

    projected = shapely.transform(geom, _project)
    if not projected.is_valid:
        projected = shapely.make_valid(projected)
    return projected


def parse_cell_id(cell_id: str) -> tuple[float, float]:
    """``E0840N4467`` → ``(84000.0, 446700.0)``（该格左下角 RD 坐标）。"""

    match = CELL_ID_PATTERN.match(str(cell_id).strip())
    if match is None:
        raise LowairError(
            ErrorCode.VALIDATION_ERROR,
            f"unrecognised CBS cell id: {cell_id!r}",
            {"cell_id": cell_id},
        )
    return float(match.group(1)) * CELL_SIZE_M, float(match.group(2)) * CELL_SIZE_M


def grid_cell_id(origin_x: float, origin_y: float) -> str:
    """RD 左下角坐标 → CBS 网格编号。"""

    return f"E{int(round(origin_x / CELL_SIZE_M)):04d}N{int(round(origin_y / CELL_SIZE_M)):04d}"


def is_special_code(value: Any) -> bool:
    """CBS 特殊代码判定：任何负值都是抑制/缺失代码，不是负数也不是 0。"""

    if value is None or isinstance(value, bool):
        return False
    if isinstance(value, str):
        try:
            value = float(value)
        except ValueError:
            return False
    if not isinstance(value, (int, float)):
        return False
    if not math.isfinite(float(value)):
        return False
    return float(value) < 0.0


@dataclass(frozen=True)
class CbsCell:
    """单个 100 m 网格：源属性 + 投影后的 RD 几何。"""

    cell_id: str
    feature_id: str
    properties: dict[str, Any]
    geometry_rd: Any
    grid_origin_rd: tuple[float, float]
    area_m2: float


@dataclass(frozen=True)
class CbsCollection:
    path: Path | None
    data: dict[str, Any]
    cells: list[CbsCell]
    timestamp_utc: str | None
    number_returned: int | None
    number_matched: int | None
    links: list[dict[str, Any]]

    def next_link(self) -> str | None:
        for link in self.links:
            if link.get("rel") == "next":
                return link.get("href")
        return None

    def self_link(self) -> str | None:
        for link in self.links:
            if link.get("rel") == "self":
                return link.get("href")
        return None


def collection_from_data(data: dict[str, Any], path: Path | None = None) -> CbsCollection:
    if not isinstance(data, dict) or "features" not in data:
        raise LowairError(ErrorCode.PARTIAL_DATA, "CBS response has no features array", {"path": str(path)})
    cells: list[CbsCell] = []
    for index, feature in enumerate(data.get("features", [])):
        properties = feature.get("properties") or {}
        geometry = feature.get("geometry")
        if geometry is None:
            raise LowairError(
                ErrorCode.PARTIAL_DATA,
                "CBS feature without geometry",
                {"index": index, "path": str(path)},
            )
        cell_id = properties.get(CELL_ID_FIELD)
        if not cell_id:
            raise LowairError(
                ErrorCode.PARTIAL_DATA,
                f"CBS feature without {CELL_ID_FIELD}",
                {"index": index, "path": str(path)},
            )
        projected = project_geometry(geometry)
        origin = parse_cell_id(str(cell_id))
        bounds = projected.bounds
        tolerance = 0.05
        if (
            abs(bounds[0] - origin[0]) > tolerance
            or abs(bounds[1] - origin[1]) > tolerance
            or abs(bounds[2] - (origin[0] + CELL_SIZE_M)) > tolerance
            or abs(bounds[3] - (origin[1] + CELL_SIZE_M)) > tolerance
        ):
            raise LowairError(
                ErrorCode.CRS_MISMATCH,
                "CBS cell id does not match its projected bounds",
                {
                    "cell_id": cell_id,
                    "expected_origin_rd": list(origin),
                    "projected_bounds_rd": [float(v) for v in bounds],
                },
            )
        cells.append(
            CbsCell(
                cell_id=str(cell_id),
                feature_id=str(feature.get("id") or cell_id),
                properties=dict(properties),
                geometry_rd=projected,
                grid_origin_rd=origin,
                area_m2=float(projected.area),
            )
        )
    return CbsCollection(
        path=path,
        data=data,
        cells=cells,
        timestamp_utc=data.get("timeStamp"),
        number_returned=data.get("numberReturned"),
        number_matched=data.get("numberMatched"),
        links=list(data.get("links", [])),
    )


def read_collection(path: Path) -> CbsCollection:
    path = Path(path)
    return collection_from_data(json.loads(path.read_bytes()), path=path)


def lonlat_bbox(bbox_rd: list[float] | tuple[float, ...], *, densify: int = 9) -> tuple[float, float, float, float]:
    """RD bbox → CRS84 包围盒。

    02 规范第3节要求：不要只用西南/东北两点（投影旋转会漏边角），
    这里对四条边加密后取极值。
    """

    if len(bbox_rd) != 4:
        raise LowairError(ErrorCode.VALIDATION_ERROR, "bbox_rd must be [minx, miny, maxx, maxy]", {"bbox_rd": list(bbox_rd)})
    minx, miny, maxx, maxy = (float(v) for v in bbox_rd)
    xs: list[float] = []
    ys: list[float] = []
    steps = max(2, int(densify))
    for index in range(steps + 1):
        ratio = index / steps
        x = minx + (maxx - minx) * ratio
        y = miny + (maxy - miny) * ratio
        xs.extend([x, x])
        ys.extend([miny, maxy])
        xs.extend([minx, maxx])
        ys.extend([y, y])
    transformer = Transformer.from_crs(TARGET_CRS, SOURCE_CRS, always_xy=True)
    lon, lat = transformer.transform(np.asarray(xs), np.asarray(ys))
    return float(min(lon)), float(min(lat)), float(max(lon)), float(max(lat))


def build_items_url(
    bbox_rd: list[float] | tuple[float, ...],
    *,
    year: int,
    limit: int = 1000,
    collection: str = "vierkant100",
    base: str = "https://api.pdok.nl/cbs/vierkantstatistieken100m/ogc/v1",
) -> str:
    """构造 CBS 100 m 网格 items 请求 URL（含 2024 全年时间区间）。"""

    min_lon, min_lat, max_lon, max_lat = lonlat_bbox(bbox_rd)
    interval = f"{year}-01-01T00:00:00Z/{year}-12-31T23:59:59Z"
    return (
        f"{base}/collections/{collection}/items?f=json"
        f"&bbox={min_lon:.5f},{min_lat:.5f},{max_lon:.5f},{max_lat:.5f}"
        f"&datetime={interval}&limit={limit}"
    )
