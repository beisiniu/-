"""真实 LoD2.2 显示资产派生包（D14 / 任务书 11.5–11.6 后端部分）。

- 输入：冻结案例包原始分页 CityJSON（只读）；
- 输出：``<data_root>/display/<case_id>/lod22-v1/``（manifest.json + tiles/<tile_id>.json）；
- API：``GET /api/v1/cases/{case_id}/display/manifest`` 与
  ``GET /api/v1/cases/{case_id}/display/tiles/{tile_id}``（受控只读，拒绝任意路径）。

本模块顶层只导入轻量路径工具（供 API 启动时快速导入）；重量级几何/解码在
``build_display_package`` 调用时惰性导入 ``lowair.display.builder``。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .paths import (
    CRS,
    RENDER_VERSION,
    TILE_ID_RE,
    TILE_SIZE_M,
    VERTICAL_DATUM,
    display_root,
    is_safe_tile_id,
    load_manifest,
    manifest_path,
    package_dir,
    tile_path,
    tile_url,
    tiles_dir,
)


def build_display_package(
    case_id: str,
    data_root: Path | str | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """构建（或复用）显示派生包并返回 manifest dict；等价于 ``lowair.display.builder`` 中同名函数。"""
    from .builder import build_display_package as _build

    return _build(case_id, data_root=data_root, force=force)


__all__ = [
    "CRS",
    "RENDER_VERSION",
    "TILE_ID_RE",
    "TILE_SIZE_M",
    "VERTICAL_DATUM",
    "build_display_package",
    "display_root",
    "is_safe_tile_id",
    "load_manifest",
    "manifest_path",
    "package_dir",
    "tile_path",
    "tile_url",
    "tiles_dir",
]
