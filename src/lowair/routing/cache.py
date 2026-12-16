"""分层缓存：网格 / 图 / 路线对 / 网络结果。

输入 hash 一律用 ``lowair.hashing.stable_hash``；NaN/Infinity 不允许进入哈希输入。
磁盘缓存先写临时文件并回读校验，再原子替换，partial 不会被当作正常结果。
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from ..schemas import NetworkResult


class LayeredCache:
    """进程内分层缓存。"""

    def __init__(self) -> None:
        self._layers: dict[str, dict[str, Any]] = {}

    def get(self, layer: str, key: str) -> Any | None:
        return self._layers.get(layer, {}).get(key)

    def put(self, layer: str, key: str, value: Any) -> None:
        self._layers.setdefault(layer, {})[key] = value

    def __contains__(self, item: tuple[str, str]) -> bool:
        layer, key = item
        return key in self._layers.get(layer, {})

    def stats(self) -> dict[str, int]:
        return {layer: len(values) for layer, values in self._layers.items()}

    def clear(self) -> None:
        self._layers.clear()


class DiskNetworkStore:
    """可选的网络结果磁盘缓存（原子写入 + 回读校验）。"""

    def __init__(self, directory: Path) -> None:
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)

    def _path(self, key: str) -> Path:
        return self.directory / f"network_{key}.json"

    def load(self, key: str) -> NetworkResult | None:
        path = self._path(key)
        if not path.exists():
            return None
        try:
            return NetworkResult.model_validate_json(path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 - 损坏的缓存条目按未命中处理
            return None

    def save(self, key: str, result: NetworkResult) -> None:
        path = self._path(key)
        temporary = path.with_suffix(".json.tmp")
        payload = result.model_dump_json()
        temporary.write_text(payload, encoding="utf-8")
        # 回读校验后才原子替换，partial 不会成为正常结果。
        NetworkResult.model_validate_json(temporary.read_text(encoding="utf-8"))
        os.replace(temporary, path)


def cache_digest(payload: Any) -> str:
    """把任意可 JSON 化内容压成稳定摘要（用于 warnings/grid_meta 的调试输出）。"""
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
