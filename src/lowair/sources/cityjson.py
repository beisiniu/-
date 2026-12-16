"""CityJSON/3DBAG 分页读取器（冻结，由总协调者维护）。

要点：
- 每页的 scale/translate 必须分别应用，禁止把第一页 transform 套给其他页。
- 顶点索引在各自 Feature 内部引用，不能跨 Feature 使用。
- Building 与 BuildingPart 是不同 CityObject，栋数只能按 Building 计。
- 分页必须跟随 rel=next，不能用返回 Feature 数猜 offset。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import urlsplit

import numpy as np

ALLOWED_HOSTS = frozenset({"api.3dbag.nl"})


@dataclass(frozen=True)
class CityJsonPage:
    data: dict[str, Any]
    scale: np.ndarray
    translate: np.ndarray
    path: Path | None = None
    url: str | None = None

    @property
    def features(self) -> list[dict[str, Any]]:
        return list(self.data.get("features", []))

    @property
    def number_matched(self) -> int | None:
        value = self.data.get("numberMatched")
        return int(value) if value is not None else None

    @property
    def number_returned(self) -> int | None:
        value = self.data.get("numberReturned")
        return int(value) if value is not None else None


@dataclass(frozen=True)
class CityJsonFeature:
    feature_id: str
    city_objects: dict[str, Any]
    vertices: np.ndarray  # (N, 3) 真实坐标：RD New x/y + NAP z


def page_from_data(
    data: dict[str, Any], path: Path | None = None, url: str | None = None
) -> CityJsonPage:
    metadata = data.get("metadata")
    if not isinstance(metadata, dict) or "transform" not in metadata:
        raise ValueError("page metadata.transform missing; cannot apply per-page transform")
    transform = metadata["transform"]
    scale = np.asarray(transform["scale"], dtype=float)
    translate = np.asarray(transform["translate"], dtype=float)
    if scale.shape != (3,) or translate.shape != (3,):
        raise ValueError("transform scale/translate must have 3 components")
    return CityJsonPage(data=data, scale=scale, translate=translate, path=path, url=url)


def read_page(path: Path) -> CityJsonPage:
    return page_from_data(json.loads(Path(path).read_bytes()), path=Path(path))


def next_link(page: CityJsonPage) -> str | None:
    for link in page.data.get("links", []):
        if link.get("rel") == "next":
            return link.get("href")
    return None


def assert_allowed_host(url: str) -> None:
    host = urlsplit(url).hostname
    if host not in ALLOWED_HOSTS:
        raise ValueError(f"pagination host not allowed: {host}")


def iter_features(page: CityJsonPage) -> Iterator[CityJsonFeature]:
    for feature in page.features:
        raw_vertices = feature.get("vertices")
        if raw_vertices is None:
            raise ValueError("feature without vertices")
        vertices = np.asarray(raw_vertices, dtype=float) * page.scale + page.translate
        yield CityJsonFeature(
            feature_id=str(feature.get("id") or feature.get("properties", {}).get("identificatie") or ""),
            city_objects=feature.get("CityObjects", {}),
            vertices=vertices,
        )


def count_city_objects(pages: list[CityJsonPage]) -> int:
    return sum(len(page.features) and sum(len(f.get("CityObjects", {})) for f in page.features) for page in pages)
