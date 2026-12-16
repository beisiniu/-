"""受控图层登记与解析。

只有登记过的 (case_id, layer) 才能下载；解析后的路径必须仍位于数据根目录内。
图层来源二选一：
1. 案例目录内存在 ``layers.json``（``{"layers": {"名称": "相对路径"}}``）时按其登记；
2. 否则按固定约定扫描 ``manifest.json`` / ``quality.json`` / ``normalized/*`` / ``computational/*``。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from . import jsonio
from .hashing_bridge import file_sha256
from .paths import DataPaths, PathViolation, is_safe_id, is_safe_name, relative_to, safe_join

BUNDLE_PREFIX = "bundle:"


def bundle_root() -> Path | None:
    """数据工程固定案例包根目录（代码定义，非用户输入）。"""
    try:
        from lowair.case_bundles import paths as bundle_paths  # noqa: PLC0415
    except Exception:  # noqa: BLE001 - 模块缺失时只使用数据根
        return None
    try:
        root = Path(bundle_paths.bundle_root()).resolve()
    except Exception:  # noqa: BLE001
        return None
    return root if root.is_dir() else None


def encode_path(paths: DataPaths, target: Path) -> str | None:
    """把受控路径编码为可入库的相对串；不在任何受控根内则返回 None。"""
    resolved = Path(target).resolve()
    try:
        return paths.relative(resolved)
    except PathViolation:
        pass
    root = bundle_root()
    if root is not None:
        try:
            return BUNDLE_PREFIX + relative_to(root, resolved)
        except PathViolation:
            return None
    return None


def decode_path(paths: DataPaths, encoded: str) -> Path:
    """按编码还原受控路径；越界一律抛 PathViolation。"""
    if encoded.startswith(BUNDLE_PREFIX):
        root = bundle_root()
        if root is None:
            raise PathViolation("case bundle root is not available")
        return safe_join(root, encoded[len(BUNDLE_PREFIX) :])
    return paths.resolve(encoded)

LAYER_SPECS: dict[str, tuple[str, ...]] = {
    "manifest": ("manifest.json",),
    "quality": ("quality.json",),
    "buildings": (
        "normalized/buildings.jsonl",
        "normalized/buildings.geojson",
        "normalized/buildings.json",
    ),
    "roof_candidates": (
        "normalized/roof_candidates.geojson",
        "normalized/roof_candidates.jsonl",
        "normalized/roof_candidates.json",
    ),
    "demand_cells": (
        "normalized/demand_cells.geojson",
        "normalized/demand_cells.jsonl",
        "normalized/demand_cells.json",
    ),
    "receivers": (
        "normalized/receivers.geojson",
        "normalized/receivers.jsonl",
        "normalized/receivers.json",
    ),
    "weather": ("normalized/weather.json",),
    "grid": ("computational/grid.npz",),
    "source_ids": ("computational/source_ids.json",),
}

MEDIA_TYPES: dict[str, str] = {
    ".json": "application/json",
    ".geojson": "application/geo+json",
    ".jsonl": "application/x-ndjson",
    ".npz": "application/octet-stream",
    ".csv": "text/csv; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
    ".md": "text/markdown; charset=utf-8",
    ".html": "text/html; charset=utf-8",
    ".zip": "application/zip",
}

MAX_LAYER_BYTES = 512 * 1024 * 1024


def media_type_for(path: Path) -> str:
    return MEDIA_TYPES.get(path.suffix.lower(), "application/octet-stream")


def discover_case_dir(paths: DataPaths, case_id: str, *, max_depth: int = 3) -> Path | None:
    """查找名为 case_id 且含 manifest.json 的目录。

    先看数据工程固定案例包根，再在数据根内做深度受限扫描（两者都是代码定义的受控根）。
    """
    if not is_safe_id(case_id):
        return None
    root = bundle_root()
    if root is not None:
        direct = root / case_id
        if (direct / "manifest.json").is_file():
            return direct
    direct = paths.case_dir(case_id)
    if (direct / "manifest.json").is_file():
        return direct
    for candidate in _iter_dirs(paths.root, max_depth):
        if candidate.name != case_id:
            continue
        if (candidate / "manifest.json").is_file():
            return candidate
    return None


def _iter_dirs(root: Path, max_depth: int):
    stack: list[tuple[Path, int]] = [(root, 0)]
    while stack:
        current, depth = stack.pop()
        try:
            children = sorted(current.iterdir())
        except OSError:
            continue
        for child in children:
            if child.is_dir():
                yield child
                if depth + 1 < max_depth:
                    stack.append((child, depth + 1))


def _entries_from_manifest(case_dir: Path) -> dict[str, str]:
    """优先使用案例包 manifest.json 的 layers 映射（数据工程产出的权威声明）。"""
    manifest_path = case_dir / "manifest.json"
    if not manifest_path.is_file():
        return {}
    try:
        manifest = jsonio.read_json(manifest_path)
    except Exception:  # noqa: BLE001 - 清单损坏时退回固定约定
        return {}
    layers = manifest.get("layers") if isinstance(manifest, dict) else None
    if not isinstance(layers, dict):
        return {}
    entries: dict[str, str] = {}
    for name, entry in layers.items():
        if isinstance(entry, dict) and entry.get("path"):
            entries[str(name)] = str(entry["path"])
        elif isinstance(entry, str):
            entries[str(name)] = entry
    return entries


def register_case_layers(repo: Any, paths: DataPaths, case_id: str, case_dir: Path) -> list[dict[str, Any]]:
    """把案例目录中已知的图层登记进数据库，返回登记结果。

    顺序：manifest.json 的 layers → layers.json → 固定约定扫描。
    """
    registered: list[dict[str, Any]] = []
    entries: dict[str, str] = _entries_from_manifest(case_dir)
    index_path = case_dir / "layers.json"
    if not entries and index_path.is_file():
        try:
            index = jsonio.read_json(index_path)
            raw = index.get("layers") if isinstance(index, dict) else None
            if isinstance(raw, dict):
                entries = {str(k): str(v) for k, v in raw.items()}
        except Exception:  # noqa: BLE001 - 索引损坏时退回固定约定
            entries = {}
    if not entries:
        for layer, candidates in LAYER_SPECS.items():
            for relative in candidates:
                if (case_dir / relative).is_file():
                    entries[layer] = relative
                    break
    for extra in ("manifest", "quality"):
        if extra not in entries and (case_dir / f"{extra}.json").is_file():
            entries[extra] = f"{extra}.json"

    for layer, relative in sorted(entries.items()):
        if not is_safe_name(layer):
            continue
        try:
            resolved = safe_join(case_dir, relative)
        except PathViolation:
            continue
        if not resolved.is_file():
            continue
        size = resolved.stat().st_size
        if size > MAX_LAYER_BYTES:
            continue
        encoded = encode_path(paths, resolved)
        if encoded is None:
            continue
        repo.upsert_layer(
            case_id=case_id,
            layer=layer,
            rel_path=encoded,
            bytes_=size,
            sha256=file_sha256(resolved),
            media_type=media_type_for(resolved),
        )
        registered.append({"layer": layer, "rel_path": encoded, "bytes": size})
    return registered


def resolve_layer(repo: Any, paths: DataPaths, case_id: str, layer: str) -> tuple[Path, dict[str, Any]]:
    """按登记解析图层文件；未登记或越界一律抛 PathViolation。"""
    if not is_safe_name(layer):
        raise PathViolation(f"unsafe layer name: {layer!r}")
    record = repo.get_layer(case_id, layer)
    if record is None:
        raise PathViolation(f"layer not registered: {case_id}/{layer}")
    resolved = decode_path(paths, str(record["rel_path"]))
    if not resolved.is_file():
        raise PathViolation(f"registered layer file missing: {record['rel_path']}")
    return resolved, record


__all__ = [
    "BUNDLE_PREFIX",
    "LAYER_SPECS",
    "MAX_LAYER_BYTES",
    "MEDIA_TYPES",
    "bundle_root",
    "decode_path",
    "discover_case_dir",
    "encode_path",
    "media_type_for",
    "register_case_layers",
    "resolve_layer",
]
