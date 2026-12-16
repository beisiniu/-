"""对冻结 ``lowair.hashing`` 的薄封装，避免 storage 内部到处直接 import。"""

from __future__ import annotations

from pathlib import Path

from lowair.hashing import file_sha256 as _file_sha256
from lowair.hashing import stable_hash as _stable_hash


def stable_hash(*parts: object) -> str:
    return _stable_hash(*parts)


def file_sha256(path: Path) -> str:
    return _file_sha256(Path(path))


__all__ = ["file_sha256", "stable_hash"]
