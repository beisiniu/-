"""合成 CityJSON 案例包夹具（供 tests/display 与 tests/api/test_display_api.py 共用）。

覆盖：两页不同 transform、Solid 带孔洞坡屋面、MultiSolid、MultiPart、MultiSurface、
缺 LoD2.2（1.3/1.2）、仅 MultiSurface LoD1.2、轮廓挤出（MultiPolygon+孔洞）、缺高度、
解码失败（索引越界）、退化/非共面面、无语义面、页面 hash 被篡改。

只写入标准案例包结构：manifest.json + raw/*.json + normalized/buildings.geojson，
不使用 pytest，API 测试也可直接复用。
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Iterable, Sequence

CASE_ID = "synth_display_v1"
BBOX_RD = [10000.0, 20000.0, 10200.0, 20200.0]
ORIGIN_RD_NAP = [10100.0, 20100.0, 0.0]

PAGE1_SCALE = (0.001, 0.001, 0.001)
PAGE1_TRANSLATE = (9000.0, 19000.0, 0.0)
PAGE2_SCALE = (0.01, 0.01, 0.01)
PAGE2_TRANSLATE = (9500.5, 19500.25, 1.0)

BUILDING_IDS: tuple[str, ...] = (
    "b-box",
    "b-decode-failed",
    "b-extruded",
    "b-failed-faces",
    "b-gable",
    "b-lower12-multi",
    "b-lower13",
    "b-missing-height",
    "b-multipart",
    "b-multisolid",
    "b-unknown-sem",
)

PAGE1_BUILDINGS: tuple[str, ...] = (
    "b-gable",
    "b-multisolid",
    "b-unknown-sem",
    "b-failed-faces",
    "b-decode-failed",
)
PAGE2_BUILDINGS: tuple[str, ...] = (
    "b-box",
    "b-multipart",
    "b-lower13",
    "b-lower12-multi",
    "b-extruded",
    "b-missing-height",
)


class FeatureBuilder:
    """累积单个 Feature 的绝对坐标顶点，最后编码为该页 transform 下的整数顶点。"""

    def __init__(self) -> None:
        self.vertices: list[tuple[float, float, float]] = []

    def add(self, x: float, y: float, z: float) -> int:
        self.vertices.append((float(x), float(y), float(z)))
        return len(self.vertices) - 1

    def add_ring(self, points: Iterable[Sequence[float]]) -> list[int]:
        return [self.add(point[0], point[1], point[2]) for point in points]


def box_faces(
    fb: FeatureBuilder, x0: float, y0: float, x1: float, y1: float, z0: float, z1: float
) -> list[tuple[str, list[list[tuple[float, float, float]]]]]:
    """轴对齐盒体 6 面（外法线朝外）：[(semantic, [ring_pts, ...]), ...] 顺序 ground, 4 walls, roof。"""
    ground = [[(x0, y0, z0), (x0, y1, z0), (x1, y1, z0), (x1, y0, z0)]]
    south = [[(x0, y0, z0), (x1, y0, z0), (x1, y0, z1), (x0, y0, z1)]]
    east = [[(x1, y0, z0), (x1, y1, z0), (x1, y1, z1), (x1, y0, z1)]]
    north = [[(x1, y1, z0), (x0, y1, z0), (x0, y1, z1), (x1, y1, z1)]]
    west = [[(x0, y1, z0), (x0, y0, z0), (x0, y0, z1), (x0, y1, z1)]]
    roof = [[(x0, y0, z1), (x1, y0, z1), (x1, y1, z1), (x0, y1, z1)]]
    _ = fb  # 保留参数签名：语义上属于同一 FeatureBuilder
    return [
        ("GroundSurface", ground),
        ("WallSurface", south),
        ("WallSurface", east),
        ("WallSurface", north),
        ("WallSurface", west),
        ("RoofSurface", roof),
    ]


def make_solid(
    fb: FeatureBuilder,
    faces: Sequence[tuple[str, list[list[tuple[float, float, float]]]]],
    lod: str,
    include_semantics: bool = True,
) -> dict[str, Any]:
    shell_faces: list[list[list[int]]] = []
    surface_types: list[str] = []
    values: list[int] = []
    for semantic_name, rings in faces:
        shell_faces.append([fb.add_ring(ring) for ring in rings])
        if semantic_name not in surface_types:
            surface_types.append(semantic_name)
        values.append(surface_types.index(semantic_name))
    geometry: dict[str, Any] = {"type": "Solid", "lod": str(lod), "boundaries": [shell_faces]}
    if include_semantics:
        geometry["semantics"] = {
            "surfaces": [{"type": name} for name in surface_types],
            "values": [values],
        }
    return geometry


def make_multisolid(
    fb: FeatureBuilder,
    solids: Sequence[Sequence[tuple[str, list[list[tuple[float, float, float]]]]]],
    lod: str,
) -> dict[str, Any]:
    boundaries: list[list[list[list[list[int]]]]] = []
    surface_types: list[str] = []
    values: list[list[list[int]]] = []
    for faces in solids:
        shell_faces: list[list[list[int]]] = []
        shell_values: list[int] = []
        for semantic_name, rings in faces:
            shell_faces.append([fb.add_ring(ring) for ring in rings])
            if semantic_name not in surface_types:
                surface_types.append(semantic_name)
            shell_values.append(surface_types.index(semantic_name))
        boundaries.append([shell_faces])
        values.append([shell_values])
    return {
        "type": "MultiSolid",
        "lod": str(lod),
        "boundaries": boundaries,
        "semantics": {"surfaces": [{"type": name} for name in surface_types], "values": values},
    }


def make_multisurface(
    fb: FeatureBuilder,
    faces: Sequence[tuple[str, list[list[tuple[float, float, float]]]]],
    lod: str,
    include_semantics: bool = True,
) -> dict[str, Any]:
    boundaries: list[list[list[int]]] = []
    surface_types: list[str] = []
    values: list[int] = []
    for semantic_name, rings in faces:
        boundaries.append([fb.add_ring(ring) for ring in rings])
        if semantic_name not in surface_types:
            surface_types.append(semantic_name)
        values.append(surface_types.index(semantic_name))
    geometry: dict[str, Any] = {"type": "MultiSurface", "lod": str(lod), "boundaries": boundaries}
    if include_semantics:
        geometry["semantics"] = {
            "surfaces": [{"type": name} for name in surface_types],
            "values": values,
        }
    return geometry


def _feature(
    feature_id: str,
    objects: dict[str, Any],
    vertices_abs: Sequence[Sequence[float]],
    scale: Sequence[float],
    translate: Sequence[float],
) -> dict[str, Any]:
    raw_vertices = [
        [
            int(round((float(x) - translate[0]) / scale[0])),
            int(round((float(y) - translate[1]) / scale[1])),
            int(round((float(z) - translate[2]) / scale[2])),
        ]
        for x, y, z in vertices_abs
    ]
    return {
        "id": feature_id,
        "type": "Feature",
        "CityObjects": objects,
        "vertices": raw_vertices,
    }


def _gable_geometry(fb: FeatureBuilder) -> dict[str, Any]:
    x0, y0, x1, y1 = 10070.0, 20120.0, 10080.0, 20130.0
    z_ground, z_eave, z_ridge = 1.0, 7.0, 10.0
    xm = (x0 + x1) / 2.0

    def z_west(x: float) -> float:
        return z_eave + (z_ridge - z_eave) * (x - x0) / (xm - x0)

    g0 = fb.add(x0, y0, z_ground)
    g1 = fb.add(x1, y0, z_ground)
    g2 = fb.add(x1, y1, z_ground)
    g3 = fb.add(x0, y1, z_ground)
    e0 = fb.add(x0, y0, z_eave)
    e1 = fb.add(x1, y0, z_eave)
    e2 = fb.add(x1, y1, z_eave)
    e3 = fb.add(x0, y1, z_eave)
    r0 = fb.add(xm, y0, z_ridge)
    r1 = fb.add(xm, y1, z_ridge)
    hx0, hx1 = x0 + 1.0, x0 + 3.0
    hy0, hy1 = y0 + 3.0, y0 + 7.0
    h0 = fb.add(hx0, hy0, z_west(hx0))
    h1 = fb.add(hx0, hy1, z_west(hx0))
    h2 = fb.add(hx1, hy1, z_west(hx1))
    h3 = fb.add(hx1, hy0, z_west(hx1))
    shell_faces = [
        [[g0, g3, g2, g1]],  # ground (normal -z)
        [[g0, g1, e1, e0]],  # south wall
        [[g1, g2, e2, e1]],  # east wall
        [[g2, g3, e3, e2]],  # north wall
        [[g3, g0, e0, e3]],  # west wall
        [[e0, r0, r1, e3], [h0, h1, h2, h3]],  # west roof slope with skylight hole
        [[r0, e1, e2, r1]],  # east roof slope
    ]
    return {
        "type": "Solid",
        "lod": "2.2",
        "boundaries": [shell_faces],
        "semantics": {
            "surfaces": [
                {"type": "GroundSurface"},
                {"type": "WallSurface"},
                {"type": "RoofSurface"},
            ],
            "values": [[0, 1, 1, 1, 1, 2, 2]],
        },
    }


def _gable_lod0_vertices(fb: FeatureBuilder) -> dict[str, Any]:
    """LoD0 轮廓（复用 Feature 前 4 个地面角点索引）。"""
    return {"type": "MultiSurface", "lod": "0", "boundaries": [[[0, 1, 2, 3]]]}


def _building_object(part_ids: Sequence[str], geometry: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    obj: dict[str, Any] = {"type": "Building"}
    if part_ids:
        obj["children"] = list(part_ids)
    if geometry is not None:
        obj["geometry"] = geometry
    return obj


def _part_object(parent: str | None, geometry: list[dict[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {"type": "BuildingPart", "geometry": list(geometry)}
    if parent is not None:
        obj["parents"] = [parent]
    return obj


def _build_pages() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    page1: list[dict[str, Any]] = []
    page2: list[dict[str, Any]] = []

    # ---- page 1: b-gable (Solid 2.2, 坡屋面 + 孔洞, LoD0)
    fb = FeatureBuilder()
    gable = _gable_geometry(fb)
    objects = {
        "b-gable": _building_object(["b-gable-0"], [_gable_lod0_vertices(fb)]),
        "b-gable-0": _part_object("b-gable", [gable]),
    }
    page1.append(_feature("b-gable", objects, fb.vertices, PAGE1_SCALE, PAGE1_TRANSLATE))

    # ---- page 1: b-multisolid (MultiSolid 2.2, 两个实体)
    fb = FeatureBuilder()
    box1 = box_faces(fb, 10120.0, 20120.0, 10130.0, 20130.0, 1.0, 6.0)
    box2 = box_faces(fb, 10132.0, 20120.0, 10138.0, 20126.0, 1.0, 8.0)
    multisolid = make_multisolid(fb, [box1, box2], "2.2")
    objects = {
        "b-multisolid": _building_object(["b-multisolid-0"]),
        "b-multisolid-0": _part_object("b-multisolid", [multisolid]),
    }
    page1.append(_feature("b-multisolid", objects, fb.vertices, PAGE1_SCALE, PAGE1_TRANSLATE))

    # ---- page 1: b-unknown-sem (MultiSurface 2.2 无 semantics)
    fb = FeatureBuilder()
    faces = box_faces(fb, 10150.0, 20120.0, 10160.0, 20130.0, 1.0, 5.0)
    unknown_surface = make_multisurface(fb, faces, "2.2", include_semantics=False)
    objects = {
        "b-unknown-sem": _building_object(["b-unknown-sem-0"]),
        "b-unknown-sem-0": _part_object("b-unknown-sem", [unknown_surface]),
    }
    page1.append(_feature("b-unknown-sem", objects, fb.vertices, PAGE1_SCALE, PAGE1_TRANSLATE))

    # ---- page 1: b-failed-faces (退化墙 + 非共面墙 + 合法屋面)
    fb = FeatureBuilder()
    x0, y0, x1, y1, z0, z1 = 10160.0, 20120.0, 10170.0, 20130.0, 1.0, 6.0
    good = dict(
        ground=[("GroundSurface", [[(x0, y0, z0), (x0, y1, z0), (x1, y1, z0), (x1, y0, z0)]])],
        south_degenerate=[
            (
                "WallSurface",
                [[(x0, y0, z0), ((x0 + x1) / 2.0, y0, z0 + 2.0), (x1, y0, z0 + 4.0)]],
            )
        ],
        east_non_coplanar=[
            ("WallSurface", [[(x1, y0, z0), (x1, y1, z0), (x1 + 0.5, y1, z1), (x1, y0, z1)]])
        ],
        north=[("WallSurface", [[(x1, y1, z0), (x0, y1, z0), (x0, y1, z1), (x1, y1, z1)]])],
        west=[("WallSurface", [[(x0, y1, z0), (x0, y0, z0), (x0, y0, z1), (x0, y1, z1)]])],
        roof=[("RoofSurface", [[(x0, y0, z1), (x1, y0, z1), (x1, y1, z1), (x0, y1, z1)]])],
    )
    failed_faces = (
        good["ground"]
        + good["south_degenerate"]
        + good["east_non_coplanar"]
        + good["north"]
        + good["west"]
        + good["roof"]
    )
    solid = make_solid(fb, failed_faces, "2.2")
    objects = {
        "b-failed-faces": _building_object(["b-failed-faces-0"]),
        "b-failed-faces-0": _part_object("b-failed-faces", [solid]),
    }
    page1.append(_feature("b-failed-faces", objects, fb.vertices, PAGE1_SCALE, PAGE1_TRANSLATE))

    # ---- page 1: b-decode-failed (LoD2.2 全部索引越界)
    fb = FeatureBuilder()
    fb.add(10172.0, 20132.0, 1.0)
    fb.add(10178.0, 20132.0, 1.0)
    fb.add(10178.0, 20138.0, 1.0)
    broken = {
        "type": "Solid",
        "lod": "2.2",
        "boundaries": [[[[0, 1, 999]]]],
        "semantics": {"surfaces": [{"type": "RoofSurface"}], "values": [[0]]},
    }
    objects = {
        "b-decode-failed": _building_object(["b-decode-failed-0"]),
        "b-decode-failed-0": _part_object("b-decode-failed", [broken]),
    }
    page1.append(_feature("b-decode-failed", objects, fb.vertices, PAGE1_SCALE, PAGE1_TRANSLATE))

    # ---- page 2: b-box (Solid 2.2, part 无 parents，靠 Building.children 解析)
    fb = FeatureBuilder()
    box = box_faces(fb, 10120.0, 20060.0, 10130.0, 20070.0, 2.0, 8.0)
    solid = make_solid(fb, box, "2.2")
    objects = {
        "b-box": _building_object(["b-box-0"]),
        "b-box-0": _part_object(None, [solid]),
    }
    page2.append(_feature("b-box", objects, fb.vertices, PAGE2_SCALE, PAGE2_TRANSLATE))

    # ---- page 2: b-multipart (两个 BuildingPart，各一个 Solid 2.2)
    fb = FeatureBuilder()
    solid0 = make_solid(fb, box_faces(fb, 10080.0, 20070.0, 10090.0, 20080.0, 1.0, 5.0), "2.2")
    solid1 = make_solid(fb, box_faces(fb, 10090.0, 20070.0, 10096.0, 20074.0, 1.0, 7.0), "2.2")
    objects = {
        "b-multipart": _building_object(["b-multipart-0", "b-multipart-1"]),
        "b-multipart-0": _part_object("b-multipart", [solid0]),
        "b-multipart-1": _part_object("b-multipart", [solid1]),
    }
    page2.append(_feature("b-multipart", objects, fb.vertices, PAGE2_SCALE, PAGE2_TRANSLATE))

    # ---- page 2: b-lower13 (LoD1.2 顶 z=7 与 LoD1.3 顶 z=8；应选 1.3)
    fb = FeatureBuilder()
    geom12 = make_solid(fb, box_faces(fb, 10080.0, 20130.0, 10090.0, 20140.0, 1.0, 7.0), "1.2")
    geom13 = make_solid(fb, box_faces(fb, 10080.0, 20130.0, 10090.0, 20140.0, 1.0, 8.0), "1.3")
    objects = {
        "b-lower13": _building_object(["b-lower13-0"]),
        "b-lower13-0": _part_object("b-lower13", [geom12, geom13]),
    }
    page2.append(_feature("b-lower13", objects, fb.vertices, PAGE2_SCALE, PAGE2_TRANSLATE))

    # ---- page 2: b-lower12-multi (仅 LoD1.2 MultiSurface)
    fb = FeatureBuilder()
    faces = box_faces(fb, 10140.0, 20080.0, 10150.0, 20090.0, 2.0, 9.0)
    surface12 = make_multisurface(fb, faces, "1.2", include_semantics=True)
    objects = {
        "b-lower12-multi": _building_object(["b-lower12-multi-0"]),
        "b-lower12-multi-0": _part_object("b-lower12-multi", [surface12]),
    }
    page2.append(_feature("b-lower12-multi", objects, fb.vertices, PAGE2_SCALE, PAGE2_TRANSLATE))

    # ---- page 2: b-extruded / b-missing-height（仅 Building 对象，无 LoD 几何，轮廓在 normalized）
    # iter_features 要求 Feature 至少有 1 个顶点数组元素；给 1 个不参与任何几何的占位顶点。
    page2.append(
        _feature(
            "b-extruded",
            {"b-extruded": _building_object([])},
            [(10152.0, 20060.0, 2.0)],
            PAGE2_SCALE,
            PAGE2_TRANSLATE,
        )
    )
    page2.append(
        _feature(
            "b-missing-height",
            {"b-missing-height": _building_object([])},
            [(10070.0, 20060.0, 4.5)],
            PAGE2_SCALE,
            PAGE2_TRANSLATE,
        )
    )
    return page1, page2


def _normalized_features() -> list[dict[str, Any]]:
    def poly(coords: list[list[list[float]]]) -> dict[str, Any]:
        return {"type": "Polygon", "coordinates": coords}

    def rect(x0: float, y0: float, x1: float, y1: float) -> dict[str, Any]:
        return poly([[[x0, y0], [x1, y0], [x1, y1], [x0, y1], [x0, y0]]])

    items: list[dict[str, Any]] = []

    def add(
        building_id: str,
        geometry: dict[str, Any],
        *,
        ground: float | None,
        roof_max: float | None,
        flags: Sequence[str] = (),
        children: Sequence[str] = (),
    ) -> None:
        items.append(
            {
                "type": "Feature",
                "id": building_id,
                "properties": {
                    "building_id": building_id,
                    "source_feature_id": building_id,
                    "ground_nap_m": ground,
                    "roof_max_nap_m": roof_max,
                    "source_year": 2024,
                    "quality_flags": list(flags),
                    "child_ids": list(children),
                    "source_page": "synth",
                },
                "geometry": geometry,
            }
        )

    add("b-box", rect(10120.0, 20060.0, 10130.0, 20070.0), ground=2.0, roof_max=8.2, children=["b-box-0"])
    add(
        "b-decode-failed",
        rect(10172.0, 20132.0, 10178.0, 20138.0),
        ground=1.0,
        roof_max=9.0,
        children=["b-decode-failed-0"],
    )
    extruded = {
        "type": "MultiPolygon",
        "coordinates": [
            [
                [[10152.0, 20060.0], [10160.0, 20060.0], [10160.0, 20068.0], [10152.0, 20068.0], [10152.0, 20060.0]],
                [[10154.0, 20062.0], [10156.0, 20062.0], [10156.0, 20064.0], [10154.0, 20064.0], [10154.0, 20062.0]],
            ],
            [
                [[10162.0, 20060.0], [10166.0, 20060.0], [10166.0, 20064.0], [10162.0, 20064.0], [10162.0, 20060.0]],
            ],
        ],
    }
    add("b-extruded", extruded, ground=2.0, roof_max=12.0)
    add(
        "b-failed-faces",
        rect(10160.0, 20120.0, 10170.0, 20130.0),
        ground=1.0,
        roof_max=6.5,
        children=["b-failed-faces-0"],
    )
    add("b-gable", rect(10070.0, 20120.0, 10080.0, 20130.0), ground=1.0, roof_max=10.0, children=["b-gable-0"])
    add(
        "b-lower12-multi",
        rect(10140.0, 20080.0, 10150.0, 20090.0),
        ground=2.0,
        roof_max=9.5,
        children=["b-lower12-multi-0"],
    )
    add(
        "b-lower13",
        rect(10080.0, 20130.0, 10090.0, 20140.0),
        ground=1.0,
        roof_max=8.5,
        children=["b-lower13-0"],
    )
    add(
        "b-missing-height",
        rect(10070.0, 20060.0, 10080.0, 20070.0),
        ground=4.5,
        roof_max=None,
        flags=["MISSING_HEIGHT", "QUALITY_INDICATOR_MISSING"],
    )
    add(
        "b-multipart",
        rect(10080.0, 20070.0, 10096.0, 20080.0),
        ground=1.0,
        roof_max=7.0,
        children=["b-multipart-0", "b-multipart-1"],
    )
    add(
        "b-multisolid",
        rect(10120.0, 20120.0, 10138.0, 20130.0),
        ground=1.0,
        roof_max=8.0,
        children=["b-multisolid-0"],
    )
    add(
        "b-unknown-sem",
        rect(10150.0, 20120.0, 10160.0, 20130.0),
        ground=1.0,
        roof_max=5.0,
        children=["b-unknown-sem-0"],
    )
    items.sort(key=lambda feature: feature["properties"]["building_id"])
    return items


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def write_synthetic_case(data_root: Path | str, case_id: str = CASE_ID) -> Path:
    """在 ``data_root/case_bundles/<case_id>`` 写出合成案例包并返回包目录。"""
    root = Path(data_root)
    bundle_dir = root / "case_bundles" / case_id
    raw_dir = bundle_dir / "raw"
    normalized_dir = bundle_dir / "normalized"
    raw_dir.mkdir(parents=True, exist_ok=True)
    normalized_dir.mkdir(parents=True, exist_ok=True)

    page1, page2 = _build_pages()

    def page_payload(features: Sequence[dict[str, Any]], scale: Sequence[float], translate: Sequence[float]) -> bytes:
        payload = {
            "type": "FeatureCollection",
            "metadata": {
                "type": "CityJSON",
                "version": "2.0",
                "transform": {"scale": list(scale), "translate": list(translate)},
            },
            "features": list(features),
            "numberReturned": len(features),
            "numberMatched": len(features),
        }
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

    page1_bytes = page_payload(page1, PAGE1_SCALE, PAGE1_TRANSLATE)
    page2_bytes = page_payload(page2, PAGE2_SCALE, PAGE2_TRANSLATE)
    (raw_dir / "synth_page_01.json").write_bytes(page1_bytes)
    (raw_dir / "synth_page_02.json").write_bytes(page2_bytes)
    # 汇总页与未登记页：builder 只按 manifest.raw_files 的 cityjson_page 读取，二者都必须被忽略。
    (raw_dir / "synth_buildings.json").write_text('{"note": "summary page, must be ignored"}', encoding="utf-8")
    (raw_dir / "unlisted_page_99.json").write_text("not a cityjson page", encoding="utf-8")

    normalized_payload = {
        "type": "FeatureCollection",
        "features": _normalized_features(),
    }
    normalized_bytes = json.dumps(normalized_payload, ensure_ascii=False, separators=(",", ":")).encode(
        "utf-8"
    )
    (normalized_dir / "buildings.geojson").write_bytes(normalized_bytes)

    raw_files = [
        {
            "raw_path": "raw/synth_page_01.json",
            "role": "cityjson_page",
            "page_index": 0,
            "sha256": _sha256_bytes(page1_bytes),
            "bytes": len(page1_bytes),
        },
        {
            "raw_path": "raw/synth_page_02.json",
            "role": "cityjson_page",
            "page_index": 1,
            "sha256": _sha256_bytes(page2_bytes),
            "bytes": len(page2_bytes),
        },
        {
            "raw_path": "raw/synth_buildings.json",
            "role": "cityjson_summary",
            "page_index": None,
        },
    ]
    bundle_hash = _sha256_bytes(
        json.dumps(raw_files, sort_keys=True).encode("utf-8") + normalized_bytes
    )
    manifest = {
        "schema_version": "1.0.0",
        "case_id": case_id,
        "case_family": "synth_display",
        "case_version": 1,
        "case_type": "delft_urban",
        "bbox_rd": list(BBOX_RD),
        "data_identity": "synthetic test fixture (not real city data)",
        "capabilities": ["siting"],
        "sources": [],
        "raw_files": raw_files,
        "layers": {
            "buildings": {
                "path": "normalized/buildings.geojson",
                "format": "geojson",
                "crs": "EPSG:28992",
                "vertical_datum": "NAP",
                "feature_count": len(BUILDING_IDS),
            }
        },
        "bundle_hash": bundle_hash,
    }
    (bundle_dir / "manifest.json").write_bytes(
        json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")
    )
    return bundle_dir


def tamper_page(bundle_dir: Path, page_name: str = "synth_page_02.json") -> None:
    """在写出后篡改某页字节：追加空白保持 JSON 可解析但 sha256 改变（验证不静默使用）。"""
    path = bundle_dir / "raw" / page_name
    path.write_bytes(path.read_bytes() + b" \n")


__all__ = [
    "BBOX_RD",
    "BUILDING_IDS",
    "CASE_ID",
    "FeatureBuilder",
    "ORIGIN_RD_NAP",
    "PAGE1_BUILDINGS",
    "PAGE1_SCALE",
    "PAGE1_TRANSLATE",
    "PAGE2_BUILDINGS",
    "PAGE2_SCALE",
    "PAGE2_TRANSLATE",
    "box_faces",
    "make_multisolid",
    "make_multisurface",
    "make_solid",
    "tamper_page",
    "write_synthetic_case",
]
