"""tests/data 共享夹具：缓存样片、合成 CityJSON 页与合成 CBS 响应。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import numpy as np
import pytest
import shapely
from pyproj import Transformer
from shapely.geometry import Polygon, box, mapping

from lowair.case_bundles import service
from lowair.schemas.api import PrepareRunRequest
from lowair.sources import cbs as cbs_source
from lowair.sources import cityjson

PROJECT_ROOT = Path(__file__).resolve().parents[2]
EVIDENCE_DIR = PROJECT_ROOT / "evidence"
BBOX_RD = [84000.0, 446750.0, 84500.0, 447250.0]
CITYJSON_FILES = ["delft_500m_buildings.json", *(f"delft_500m_page_{index:02d}.json" for index in range(1, 17))]


@pytest.fixture(scope="session")
def evidence_dir() -> Path:
    assert EVIDENCE_DIR.is_dir(), f"缓存样片缺失: {EVIDENCE_DIR}"
    return EVIDENCE_DIR


@pytest.fixture(scope="session")
def cached_pages(evidence_dir: Path) -> list[cityjson.CityJsonPage]:
    return [cityjson.read_page(evidence_dir / name) for name in CITYJSON_FILES]


@pytest.fixture(scope="session")
def cached_collection(evidence_dir: Path) -> cbs_source.CbsCollection:
    return cbs_source.read_collection(evidence_dir / "delft_500m_population.json")


@pytest.fixture(scope="session")
def cached_weather_raw(evidence_dir: Path):
    from lowair.sources import weather as weather_source

    probe = json.loads((evidence_dir / "supplementary_source_probe.json").read_bytes())
    url = next(item["url"] for item in probe if item["file"] == "delft_weather_sample.json")
    return weather_source.read_sample(evidence_dir / "delft_weather_sample.json", request_url=url)


@pytest.fixture(scope="session")
def built_bundle(tmp_path_factory, evidence_dir: Path) -> tuple[Path, str]:
    """从缓存构建一次案例包（会话内复用）。"""

    root = tmp_path_factory.mktemp("bundles")
    bundle = service.prepare_case(
        PrepareRunRequest(client_request_id="fixture", case_id="delft_500m"),
        root=root,
        cache_dir=evidence_dir,
    )
    return root, bundle.case_id


# --- 合成 CityJSON ---------------------------------------------------------

def make_feature(
    feature_id: str,
    *,
    vertices: list[list[float]],
    buildings: dict[str, dict[str, Any]],
    parts: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    city_objects: dict[str, Any] = {}
    for building_id, payload in buildings.items():
        city_objects[building_id] = {"type": "Building", **payload}
    for part_id, payload in (parts or {}).items():
        city_objects[part_id] = {"type": "BuildingPart", **payload}
    return {"id": feature_id, "type": "Feature", "vertices": vertices, "CityObjects": city_objects}


def square_building(
    *,
    attributes: dict[str, Any] | None = None,
    children: list[str] | None = None,
    vertex_ids: list[int] | None = None,
) -> dict[str, Any]:
    """一个 4 顶点 LoD0 方形轮廓的建筑对象。"""

    ring = vertex_ids or [0, 1, 2, 3]
    payload: dict[str, Any] = {
        "attributes": attributes if attributes is not None else {"b3_h_dak_max": 12.5, "b3_h_maaiveld": 1.0, "b3_pw_datum": 2023},
        "geometry": [{"lod": "0", "type": "MultiSurface", "boundaries": [[ring]]}],
    }
    if children is not None:
        payload["children"] = children
    return payload


def make_page_data(
    *,
    scale: list[float],
    translate: list[float],
    features: list[dict[str, Any]],
    links: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "type": "FeatureCollection",
        "metadata": {"transform": {"scale": scale, "translate": translate}},
        "features": features,
        "links": links or [],
        "numberMatched": None,
        "numberReturned": len(features),
    }


def write_page(path: Path, data: dict[str, Any]) -> Path:
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path


# --- 合成 CBS --------------------------------------------------------------

_RD_TO_LONLAT = Transformer.from_crs("EPSG:28992", "EPSG:4326", always_xy=True)


def rd_cell_lonlat(x0: float, y0: float, size: float = 100.0, densify: int = 5) -> dict[str, Any]:
    """RD 网格 → 加密边界后的 CRS84 几何（保证往返投影后仍是规整方格）。"""

    cell = box(x0, y0, x0 + size, y0 + size)
    boundary = list(cell.exterior.coords)
    dense: list[tuple[float, float]] = []
    for index in range(len(boundary) - 1):
        start = boundary[index]
        end = boundary[index + 1]
        for step in range(densify):
            ratio = step / densify
            dense.append((start[0] + (end[0] - start[0]) * ratio, start[1] + (end[1] - start[1]) * ratio))
    dense.append(boundary[0])
    polygon = Polygon(dense)

    def _to_lonlat(coords: np.ndarray) -> np.ndarray:
        lon, lat = _RD_TO_LONLAT.transform(coords[:, 0], coords[:, 1])
        return np.column_stack([lon, lat])

    projected = shapely.transform(polygon, _to_lonlat)
    return mapping(projected)


def make_cbs_feature(
    cell_id: str,
    *,
    population: Any = 100,
    housing: Any = 50,
    year: Any = 2024,
    extra: dict[str, Any] | None = None,
    geometry: dict[str, Any] | None = None,
    origin: tuple[float, float] | None = None,
) -> dict[str, Any]:
    x0, y0 = origin if origin is not None else cbs_source.parse_cell_id(cell_id)
    properties = {
        "crs28992res100m": cell_id,
        "jaarcode": year,
        "aantal_inwoners": population,
        "aantal_woningen": housing,
    }
    properties.update(extra or {})
    return {
        "type": "Feature",
        "id": f"feature-{cell_id}",
        "properties": properties,
        "geometry": geometry if geometry is not None else rd_cell_lonlat(x0, y0),
    }


def make_cbs_collection(features: list[dict[str, Any]], *, timestamp: str = "2026-12-14T08:23:39Z") -> cbs_source.CbsCollection:
    data = {"type": "FeatureCollection", "timeStamp": timestamp, "features": features, "numberReturned": len(features)}
    return cbs_source.collection_from_data(data)
