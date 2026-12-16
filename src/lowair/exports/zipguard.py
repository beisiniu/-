"""ZIP 安全：写出与读入都防路径穿越、绝对路径、盘符、符号链接与压缩炸弹。

- 导出：只写我们生成的成员名，全部经过 ``safe_member_name``。
- 导入（重新加载导出包）：逐条校验成员名，未通过即整体拒绝，不解压任何字节。
"""

from __future__ import annotations

import os
import stat
import zipfile
from pathlib import Path, PurePosixPath
from typing import Iterable, Sequence

MAX_MEMBERS = 20000
MAX_MEMBER_BYTES = 256 * 1024 * 1024
MAX_TOTAL_BYTES = 1024 * 1024 * 1024


class ZipGuardError(ValueError):
    """ZIP 成员不安全或超出上限。"""


def safe_member_name(name: str) -> str:
    if not isinstance(name, str) or not name:
        raise ZipGuardError("empty zip member name")
    if "\x00" in name or any(ord(ch) < 32 for ch in name):
        raise ZipGuardError(f"control character in zip member: {name!r}")
    if "\\" in name:
        raise ZipGuardError(f"backslash not allowed in zip member: {name!r}")
    if name.startswith("/") or ":" in name:
        raise ZipGuardError(f"absolute or drive path in zip member: {name!r}")
    parts = PurePosixPath(name).parts
    if not parts or any(part in ("..", ".") for part in parts):
        raise ZipGuardError(f"path traversal in zip member: {name!r}")
    if parts[-1] in ("",):
        raise ZipGuardError(f"invalid zip member: {name!r}")
    return "/".join(parts)


def write_zip(path: Path, members: Sequence[tuple[str, bytes]], *, compress: bool = True) -> Path:
    """写出一个只含受控成员名的 ZIP；目标已存在则拒绝覆盖。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    method = zipfile.ZIP_DEFLATED if compress else zipfile.ZIP_STORED
    with zipfile.ZipFile(path, "x", compression=method) as archive:
        for name, payload in members:
            archive.writestr(safe_member_name(name), payload)
    return path


def inspect_zip(path: Path) -> list[str]:
    """校验全部成员；任何不安全成员都抛 ZipGuardError，不解压内容。"""
    with zipfile.ZipFile(path, "r") as archive:
        infos = archive.infolist()
        if len(infos) > MAX_MEMBERS:
            raise ZipGuardError(f"too many zip members: {len(infos)}")
        total = 0
        names: list[str] = []
        for info in infos:
            safe_member_name(info.filename)
            if info.flag_bits & 0x1:
                raise ZipGuardError(f"encrypted zip member: {info.filename!r}")
            mode = (info.external_attr >> 16) & 0xFFFF
            if mode and stat.S_ISLNK(mode):
                raise ZipGuardError(f"symlink zip member: {info.filename!r}")
            if info.file_size > MAX_MEMBER_BYTES:
                raise ZipGuardError(f"zip member too large: {info.filename!r}")
            total += info.file_size
            if total > MAX_TOTAL_BYTES:
                raise ZipGuardError("zip archive expands beyond the allowed size")
            names.append(info.filename)
        return names


def extract_zip(path: Path, dest_dir: Path, *, allow: Iterable[str] | None = None) -> list[Path]:
    """安全解压到 dest_dir；只接受通过校验的成员，且不覆盖已有文件。"""
    names = inspect_zip(path)
    allowed = set(allow) if allow is not None else None
    dest = Path(dest_dir).resolve()
    dest.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    with zipfile.ZipFile(path, "r") as archive:
        for name in names:
            if allowed is not None and name not in allowed:
                raise ZipGuardError(f"zip member not in allow-list: {name!r}")
            target = (dest / name).resolve()
            if dest != target and dest not in target.parents:
                raise ZipGuardError(f"zip member escapes destination: {name!r}")
            if target.exists():
                raise ZipGuardError(f"refusing to overwrite existing file: {name!r}")
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(name, "r") as source, target.open("xb") as handle:
                while True:
                    chunk = source.read(1 << 20)
                    if not chunk:
                        break
                    handle.write(chunk)
            written.append(target)
    return written


def read_member(path: Path, name: str) -> bytes:
    safe_member_name(name)
    with zipfile.ZipFile(path, "r") as archive:
        if name not in archive.namelist():
            raise ZipGuardError(f"zip member not found: {name!r}")
        return archive.read(name)


def file_size(path: Path) -> int:
    return os.path.getsize(path)


__all__ = [
    "MAX_MEMBERS",
    "MAX_MEMBER_BYTES",
    "MAX_TOTAL_BYTES",
    "ZipGuardError",
    "extract_zip",
    "file_size",
    "inspect_zip",
    "read_member",
    "safe_member_name",
    "write_zip",
]
