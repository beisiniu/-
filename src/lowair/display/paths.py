"""显示派生包路径与常量（受控只读；不依赖 numpy/shapely，供 API 轻量导入）。

布局：``<data_root>/display/<case_id>/<render_version>/``
- ``manifest.json``：索引（case_hash + render_version 寻址，可重建）；
- ``tiles/<tile_id>.json``：100 m 网格分块的真实 LoD2.2 显示几何。
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from ..storage.paths import default_data_root, is_safe_id

RENDER_VERSION = "lod22-v1"
CRS = "EPSG:28992+NAP"
VERTICAL_DATUM = "NAP"
TILE_SIZE_M = 100.0

# 瓦片 id 白名单：只允许字母/数字/下划线/连字符，禁止点、斜杠与路径穿越。
TILE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def is_safe_tile_id(value: object) -> bool:
    return isinstance(value, str) and bool(TILE_ID_RE.match(value))


def _data_root(data_root: Path | str | None) -> Path:
    return Path(data_root).resolve() if data_root is not None else default_data_root()


def display_root(data_root: Path | str | None = None) -> Path:
    return _data_root(data_root) / "display"


def package_dir(
    case_id: str,
    data_root: Path | str | None = None,
    render_version: str = RENDER_VERSION,
) -> Path:
    if not is_safe_id(case_id):
        raise ValueError(f"unsafe case_id for display package: {case_id!r}")
    if not is_safe_id(render_version):
        raise ValueError(f"unsafe render_version: {render_version!r}")
    return display_root(data_root) / case_id / render_version


def manifest_path(
    case_id: str,
    data_root: Path | str | None = None,
    render_version: str = RENDER_VERSION,
) -> Path:
    return package_dir(case_id, data_root, render_version) / "manifest.json"


def tiles_dir(
    case_id: str,
    data_root: Path | str | None = None,
    render_version: str = RENDER_VERSION,
) -> Path:
    return package_dir(case_id, data_root, render_version) / "tiles"


def tile_path(
    case_id: str,
    tile_id: str,
    data_root: Path | str | None = None,
    render_version: str = RENDER_VERSION,
) -> Path:
    if not is_safe_tile_id(tile_id):
        raise ValueError(f"unsafe tile_id: {tile_id!r}")
    return tiles_dir(case_id, data_root, render_version) / f"{tile_id}.json"


def tile_url(case_id: str, tile_id: str) -> str:
    return f"/api/v1/cases/{case_id}/display/tiles/{tile_id}"


def load_manifest(
    case_id: str,
    data_root: Path | str | None = None,
    render_version: str = RENDER_VERSION,
) -> dict[str, Any] | None:
    """读取已构建的 manifest；不存在或损坏返回 None（绝不抛 500）。"""
    if not is_safe_id(case_id):
        return None
    path = manifest_path(case_id, data_root, render_version)
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_bytes())
    except (OSError, json.JSONDecodeError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


__all__ = [
    "CRS",
    "RENDER_VERSION",
    "TILE_ID_RE",
    "TILE_SIZE_M",
    "VERTICAL_DATUM",
    "display_root",
    "is_safe_tile_id",
    "load_manifest",
    "manifest_path",
    "package_dir",
    "tile_path",
    "tile_url",
    "tiles_dir",
]
