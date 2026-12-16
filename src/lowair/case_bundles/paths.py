"""案例包目录与缓存目录解析。

默认位置由项目布局推导，可用关键字参数覆盖（测试用临时目录），不读取环境变量。
"""

from __future__ import annotations

import re
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_BUNDLE_ROOT = PROJECT_ROOT / "data" / "case_bundles"
DEFAULT_CACHE_DIR = PROJECT_ROOT / "evidence"

_VERSION_RE = re.compile(r"^(?P<family>.+)_v(?P<version>\d+)$")


def bundle_root(root: Path | str | None = None) -> Path:
    return Path(root) if root is not None else DEFAULT_BUNDLE_ROOT


def cache_dir(path: Path | str | None = None) -> Path:
    return Path(path) if path is not None else DEFAULT_CACHE_DIR


def case_dir(case_id: str, root: Path | str | None = None) -> Path:
    return bundle_root(root) / case_id


def split_case_id(case_id: str) -> tuple[str, int | None]:
    """``delft_500m_v2`` → ``("delft_500m", 2)``；``delft_500m`` → ``("delft_500m", None)``。"""

    match = _VERSION_RE.match(str(case_id))
    if match is None:
        return str(case_id), None
    return match.group("family"), int(match.group("version"))


def list_case_dirs(root: Path | str | None = None) -> list[Path]:
    """扫描 ``root/*/manifest.json``，返回含 manifest 的目录（按名称排序）。"""

    base = bundle_root(root)
    if not base.is_dir():
        return []
    found = [entry for entry in base.iterdir() if entry.is_dir() and (entry / "manifest.json").is_file()]
    return sorted(found, key=lambda item: item.name)


def existing_versions(family: str, root: Path | str | None = None) -> list[int]:
    versions: list[int] = []
    for directory in list_case_dirs(root):
        name_family, version = split_case_id(directory.name)
        if name_family == family and version is not None:
            versions.append(version)
    return sorted(versions)


def next_version(family: str, root: Path | str | None = None) -> int:
    versions = existing_versions(family, root)
    return (max(versions) + 1) if versions else 1
