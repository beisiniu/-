"""tests/roofs 共用的合成构造器（不混入真实城市数据层）。

所有合成页都走冻结读取器 ``lowair.sources.cityjson``，因此同时验证了
“逐页 transform”“逐 Feature 顶点索引”这两条读取约定。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Sequence

import pytest

from lowair.roofs.geometry import (
    inset_polygon,
    rd_geometry_from_shapely,
    tilt_degrees,
    unit_normal,
)
from lowair.schemas import Building, RoofFace


# ---------------------------------------------------------------------------
# CityJSON 页构造
# ---------------------------------------------------------------------------


def write_page(
    path: Path,
    features: Sequence[dict[str, Any]],
    scale: Sequence[float] = (1.0, 1.0, 1.0),
    translate: Sequence[float] = (0.0, 0.0, 0.0),
) -> Path:
    data = {
        "type": "CityJSON",
        "version": "2.0",
        "metadata": {
            "referenceSystem": "https://www.opengis.net/def/crs/EPSG/0/7415",
            "transform": {"scale": list(scale), "translate": list(translate)},
        },
        "features": list(features),
    }
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def make_feature(feature_id: str, city_objects: dict[str, Any], vertices: Sequence[Sequence[float]]) -> dict[str, Any]:
    return {
        "id": feature_id,
        "type": "Feature",
        "CityObjects": city_objects,
        "vertices": [list(map(float, vertex)) for vertex in vertices],
    }


class PartBuilder:
    """累积顶点与语义面，生成 BuildingPart 几何。"""

    def __init__(self) -> None:
        self.vertices: list[list[float]] = []
        self.surfaces: list[tuple[list[list[int]], str | None]] = []

    def add_surface(
        self, rings_xyz: Sequence[Sequence[Sequence[float]]], semantic: str | None = "RoofSurface"
    ) -> "PartBuilder":
        ring_indices: list[list[int]] = []
        for ring in rings_xyz:
            start = len(self.vertices)
            for point in ring:
                self.vertices.append([float(point[0]), float(point[1]), float(point[2])])
            ring_indices.append(list(range(start, start + len(ring))))
        self.surfaces.append((ring_indices, semantic))
        return self

    def geometry(self, lod: str = "2.2", style: str = "solid") -> dict[str, Any]:
        """style: solid / multisurface；语义 values 默认逐面，可切到逐环。"""
        surfaces = [
            {"type": semantic} if semantic is not None else {"type": "Unspecified"}
            for _, semantic in self.surfaces
        ]
        indices = [
            position if semantic is not None else None
            for position, (_, semantic) in enumerate(self.surfaces)
        ]
        if style == "solid":
            boundaries = [[rings for rings, _ in self.surfaces]]
            values: Any = [indices]
        elif style == "solid_per_ring":
            boundaries = [[rings for rings, _ in self.surfaces]]
            values = [[[index] * len(rings) for (rings, _), index in zip(self.surfaces, indices)]]
        elif style == "multisurface":
            boundaries = [rings for rings, _ in self.surfaces]
            values = indices
        elif style == "multisurface_per_ring":
            boundaries = [rings for rings, _ in self.surfaces]
            values = [[[index] * len(rings)] for (rings, _), index in zip(self.surfaces, indices)]
        else:  # pragma: no cover - 构造器误用
            raise ValueError(style)
        return {
            "type": "Solid" if style.startswith("solid") else "MultiSurface",
            "lod": lod,
            "boundaries": boundaries,
            "semantics": {"surfaces": surfaces, "values": values},
        }


def merge_parts(builders: Sequence[PartBuilder]) -> tuple[list[list[float]], list[dict[str, Any]]]:
    """把多个 Part 合并到同一个 Feature 的顶点数组里（索引按 Feature 局部偏移）。

    CityJSON 的顶点索引在 Feature 内共享，跨 Part 必须重编号；这也是
    “索引不能跨 Feature 使用”约定的反向验证。
    """
    vertices: list[list[float]] = []
    geometries: list[dict[str, Any]] = []
    for builder in builders:
        offset = len(vertices)
        vertices.extend(builder.vertices)
        shifted = PartBuilder()
        shifted.vertices = list(builder.vertices)
        shifted.surfaces = [
            ([[index + offset for index in ring] for ring in rings], semantic)
            for rings, semantic in builder.surfaces
        ]
        geometries.append(shifted.geometry())
    return vertices, geometries


def building_object(
    building_id: str,
    part_ids: Sequence[str],
    attributes: dict[str, Any] | None = None,
    footprint: Sequence[Sequence[Sequence[float]]] | None = None,
) -> dict[str, Any]:
    obj: dict[str, Any] = {
        "type": "Building",
        "attributes": dict(attributes or {}),
        "children": list(part_ids),
    }
    if footprint is not None:
        obj["geometry"] = [{"type": "MultiSurface", "lod": "0", "boundaries": [list(footprint)]}]
    return obj


def part_object(part_id: str, parent_id: str, geometries: Sequence[dict[str, Any]]) -> dict[str, Any]:
    return {"type": "BuildingPart", "parents": [parent_id], "geometry": list(geometries)}


def rect_ring(x0: float, y0: float, x1: float, y1: float, z: float) -> list[list[float]]:
    return [[x0, y0, z], [x1, y0, z], [x1, y1, z], [x0, y1, z]]


def slope_ring(x0: float, y0: float, x1: float, y1: float, z0: float, z1: float) -> list[list[float]]:
    """沿 x 方向倾斜的矩形屋面：x0 处高 z0，x1 处高 z1。"""
    return [[x0, y0, z0], [x1, y0, z1], [x1, y1, z1], [x0, y1, z0]]


# ---------------------------------------------------------------------------
# 模型对象构造
# ---------------------------------------------------------------------------


def make_building(
    building_id: str,
    roof_max_nap_m: float | None,
    ground_nap_m: float | None = 0.0,
    footprint: Sequence[Sequence[float]] | None = None,
    source_feature_id: str | None = None,
) -> Building:
    ring = footprint or [(0.0, 0.0), (20.0, 0.0), (20.0, 20.0), (0.0, 20.0)]
    return Building(
        building_id=building_id,
        footprint_rd={"type": "Polygon", "coordinates": [[list(point) for point in ring]]},
        ground_nap_m=ground_nap_m,
        roof_max_nap_m=roof_max_nap_m,
        source_feature_id=source_feature_id or building_id,
    )


def make_roof_face(
    roof_id: str,
    building_id: str,
    ring_xyz: Sequence[Sequence[float]],
    holes_xyz: Sequence[Sequence[Sequence[float]]] = (),
    tilt_override: float | None = None,
) -> RoofFace:
    """直接构造 RoofFace（用于筛选/分层/接收测试，不经过 CityJSON）。"""
    from shapely.geometry import Polygon

    rings = [list(ring_xyz)] + [list(hole) for hole in holes_xyz]
    polygon = Polygon(
        [(float(point[0]), float(point[1])) for point in rings[0]],
        [[(float(point[0]), float(point[1])) for point in hole] for hole in rings[1:]],
    )
    normal = unit_normal(rings[0])
    assert normal is not None
    inset = inset_polygon(polygon)
    return RoofFace(
        roof_id=roof_id,
        building_id=building_id,
        polygon_xy_rd=rd_geometry_from_shapely(polygon),
        vertices_xyz_nap=[[float(p[0]), float(p[1]), float(p[2])] for ring in rings for p in ring],
        normal=[float(value) for value in normal],
        tilt_deg=float(tilt_degrees(normal) if tilt_override is None else tilt_override),
        usable_area_m2=float(inset.area) if not inset.is_empty else 0.0,
        source_geometry_lod="2.2",
    )


@pytest.fixture
def tmp_page(tmp_path: Path):
    def _write(features, name="page.json", scale=(1.0, 1.0, 1.0), translate=(0.0, 0.0, 0.0)):
        return write_page(tmp_path / name, features, scale=scale, translate=translate)

    return _write
