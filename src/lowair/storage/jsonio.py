"""JSON 读写：统一拒绝 NaN/Infinity 进入持久层与 API。

规则（03 契约 2.2 / 第9节）：
- 写出使用 ``allow_nan=False``；出现非有限数时替换为 null，并把路径记入 issues，
  由调用方写入运行告警（缺失用 null＋原因，不把 unknown 填 0）。
- 读入时再次校验，非有限数一律报错，避免污染 API。
"""

from __future__ import annotations

import json
import math
from enum import Enum
from pathlib import Path
from typing import Any

from pydantic import BaseModel


class NonFiniteError(ValueError):
    """读入的 JSON 含 NaN/Infinity。"""


def _is_non_finite(value: Any) -> bool:
    return isinstance(value, float) and not math.isfinite(value)


def to_jsonable(value: Any, *, path: str = "value", issues: list[str] | None = None) -> Any:
    """把任意结果对象转成严格 JSON 可写结构。"""
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            if issues is not None:
                issues.append(path)
            return None
        return value
    if isinstance(value, BaseModel):
        return to_jsonable(value.model_dump(mode="json"), path=path, issues=issues)
    if isinstance(value, Enum):
        return to_jsonable(value.value, path=path, issues=issues)
    if isinstance(value, Path):
        return value.as_posix()
    if isinstance(value, dict):
        return {
            str(key): to_jsonable(item, path=f"{path}.{key}", issues=issues)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [
            to_jsonable(item, path=f"{path}[{index}]", issues=issues)
            for index, item in enumerate(value)
        ]
    if isinstance(value, (set, frozenset)):
        return [
            to_jsonable(item, path=f"{path}[{index}]", issues=issues)
            for index, item in enumerate(sorted(value, key=repr))
        ]
    if isinstance(value, bytes):
        raise TypeError(f"bytes are not allowed in JSON results at {path}")
    # numpy 等第三方标量：延迟导入，避免 API 启动变慢
    type_name = type(value).__module__
    if type_name.startswith("numpy"):
        import numpy as np  # noqa: PLC0415

        if isinstance(value, np.ndarray):
            return to_jsonable(value.tolist(), path=path, issues=issues)
        if isinstance(value, np.generic):
            return to_jsonable(value.item(), path=path, issues=issues)
    if hasattr(value, "isoformat"):
        return value.isoformat()
    raise TypeError(f"unsupported type for JSON at {path}: {type(value)!r}")


def dumps(value: Any, *, issues: list[str] | None = None) -> str:
    payload = to_jsonable(value, issues=issues)
    return json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def dumps_pretty(value: Any, *, issues: list[str] | None = None) -> str:
    payload = to_jsonable(value, issues=issues)
    return json.dumps(payload, ensure_ascii=False, allow_nan=False, indent=2, sort_keys=True)


def loads(text: str | bytes) -> Any:
    return json.loads(text)


def _reject_non_finite(constant: str) -> Any:
    raise NonFiniteError(f"non-finite constant in JSON: {constant}")


def loads_strict(text: str | bytes) -> Any:
    """读入并拒绝 NaN/Infinity（Python 默认会接受）。"""
    return json.loads(text, parse_constant=_reject_non_finite)


def read_json(path: Path) -> Any:
    return loads_strict(Path(path).read_text(encoding="utf-8"))


def write_json_exclusive(path: Path, value: Any, *, issues: list[str] | None = None) -> str:
    """独占写入，绝不覆盖已有结果文件。返回写入的文本。"""
    text = dumps_pretty(value, issues=issues)
    with Path(path).open("x", encoding="utf-8", newline="\n") as handle:
        handle.write(text)
        handle.write("\n")
    return text


def append_jsonl(path: Path, rows: list[Any], *, issues: list[str] | None = None) -> int:
    """追加 JSONL（事件流），返回写入行数。"""
    count = 0
    with Path(path).open("a", encoding="utf-8", newline="\n") as handle:
        for row in rows:
            handle.write(dumps(row, issues=issues))
            handle.write("\n")
            count += 1
    return count


def iter_jsonl(path: Path):
    with Path(path).open("r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if line:
                yield loads_strict(line)


__all__ = [
    "NonFiniteError",
    "append_jsonl",
    "dumps",
    "dumps_pretty",
    "iter_jsonl",
    "loads",
    "loads_strict",
    "read_json",
    "to_jsonable",
    "write_json_exclusive",
]
