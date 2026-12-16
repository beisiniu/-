"""受控数据根目录与路径安全。

规则（对应 03 契约第9节）：
- 接口永远不接受任意 URL 或绝对路径；所有 id 与图层名先过白名单正则。
- 相对路径拼接必须落在受控根目录内，拒绝 ``..``、盘符、UNC、控制字符与符号链接逃逸。
- 结果目录不可覆盖：run/scenario/export 目录一律 ``exist_ok=False``。
"""

from __future__ import annotations

import os
import re
from pathlib import Path, PurePosixPath

SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]{0,127}$")
SAFE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_\-]{0,63}$")


class PathViolation(ValueError):
    """路径不满足受控约束（绝对路径、穿越、盘符、符号链接逃逸等）。"""


def project_root() -> Path:
    env = os.environ.get("LOWAIR_PROJECT_ROOT")
    if env:
        return Path(env).resolve()
    # src/lowair/storage/paths.py -> 项目根
    return Path(__file__).resolve().parents[3]


def default_data_root() -> Path:
    env = os.environ.get("LOWAIR_DATA_DIR")
    if env:
        return Path(env).resolve()
    return project_root() / "data"


def is_safe_id(value: object) -> bool:
    return isinstance(value, str) and bool(SAFE_ID_RE.match(value)) and ".." not in value


def is_safe_name(value: object) -> bool:
    return isinstance(value, str) and bool(SAFE_NAME_RE.match(value)) and ".." not in value


def safe_join(base: Path, relative: str) -> Path:
    """把受控相对路径拼到 base 下，并保证结果仍在 base 之内。"""
    if not isinstance(relative, str) or not relative:
        raise PathViolation("empty relative path")
    if "\x00" in relative or any(ord(ch) < 32 for ch in relative):
        raise PathViolation("control character in path")
    if relative.startswith(("/", "\\")) or ":" in relative:
        raise PathViolation(f"absolute or drive path not allowed: {relative!r}")
    parts = PurePosixPath(relative.replace("\\", "/")).parts
    if not parts or any(part == ".." for part in parts):
        raise PathViolation(f"path traversal not allowed: {relative!r}")
    base_resolved = Path(base).resolve()
    candidate = base_resolved.joinpath(*parts)
    resolved = candidate.resolve()
    if resolved != base_resolved and base_resolved not in resolved.parents:
        raise PathViolation(f"path escapes base directory: {relative!r}")
    return resolved


def relative_to(base: Path, target: Path) -> str:
    """返回 target 相对 base 的 posix 相对路径；越界则抛 PathViolation。"""
    base_resolved = Path(base).resolve()
    resolved = Path(target).resolve()
    if resolved != base_resolved and base_resolved not in resolved.parents:
        raise PathViolation(f"path escapes base directory: {target!r}")
    return resolved.relative_to(base_resolved).as_posix()


class DataPaths:
    """``data/`` 下的固定布局。"""

    def __init__(self, root: Path | str) -> None:
        self.root = Path(root).resolve()
        self.db_path = self.root / "lowair.sqlite3"
        self.runs_dir = self.root / "runs"
        self.scenarios_dir = self.root / "scenarios"
        self.exports_dir = self.root / "exports"
        self.cases_dir = self.root / "cases"
        self.runtime_dir = self.root / "runtime"

    def ensure(self) -> "DataPaths":
        for directory in (
            self.root,
            self.runs_dir,
            self.scenarios_dir,
            self.exports_dir,
            self.cases_dir,
            self.runtime_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True)
        return self

    # ---- 受控目录 -------------------------------------------------------
    def run_dir(self, run_id: str, *, create: bool = False) -> Path:
        if not is_safe_id(run_id):
            raise PathViolation(f"unsafe run id: {run_id!r}")
        path = self.runs_dir / run_id
        if create:
            path.mkdir(parents=False, exist_ok=False)
        return path

    def scenario_dir(self, scenario_id: str, *, create: bool = False) -> Path:
        if not is_safe_id(scenario_id):
            raise PathViolation(f"unsafe scenario id: {scenario_id!r}")
        path = self.scenarios_dir / scenario_id
        if create:
            path.mkdir(parents=False, exist_ok=False)
        return path

    def export_dir(self, export_id: str, *, create: bool = False) -> Path:
        if not is_safe_id(export_id):
            raise PathViolation(f"unsafe export id: {export_id!r}")
        path = self.exports_dir / export_id
        if create:
            path.mkdir(parents=False, exist_ok=False)
        return path

    def case_dir(self, case_id: str) -> Path:
        if not is_safe_id(case_id):
            raise PathViolation(f"unsafe case id: {case_id!r}")
        return self.cases_dir / case_id

    def relative(self, target: Path) -> str:
        return relative_to(self.root, target)

    def resolve(self, relative_path: str) -> Path:
        return safe_join(self.root, relative_path)


__all__ = [
    "DataPaths",
    "PathViolation",
    "SAFE_ID_RE",
    "SAFE_NAME_RE",
    "default_data_root",
    "is_safe_id",
    "is_safe_name",
    "project_root",
    "relative_to",
    "safe_join",
]
