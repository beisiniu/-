"""CSV 导出：防公式注入（03 契约第9节）。

规则：
- 文本单元格若以 ``= + - @`` 或制表/回车/换行开头（或去空白后以此开头），
  前置单引号 ``'``，使其在 Excel/LibreOffice 中只作为文本。
- 数值保持数值形式（负数不转义），缺失写空字符串，不把 unknown 填 0。
"""

from __future__ import annotations

import csv
import io
import math
from pathlib import Path
from typing import Any, Iterable, Sequence

DANGEROUS_PREFIXES = ("=", "+", "-", "@", "\t", "\r", "\n")


def is_dangerous(text: str) -> bool:
    if not text:
        return False
    if text[0] in DANGEROUS_PREFIXES:
        return True
    stripped = text.lstrip()
    return bool(stripped) and stripped[0] in DANGEROUS_PREFIXES


def escape_cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            return ""
        return repr(value)
    if isinstance(value, (list, tuple, set, frozenset)):
        text = ";".join(escape_cell(item) for item in value)
    elif isinstance(value, dict):
        import json

        text = json.dumps(value, ensure_ascii=False, sort_keys=True)
    else:
        text = str(value)
    if is_dangerous(text):
        return "'" + text
    return text


def write_csv(path: Path, header: Sequence[str], rows: Iterable[Sequence[Any]]) -> int:
    """独占写入 CSV，返回数据行数。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    count = 0
    with path.open("x", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, lineterminator="\n", quoting=csv.QUOTE_MINIMAL)
        writer.writerow([escape_cell(item) for item in header])
        for row in rows:
            writer.writerow([escape_cell(item) for item in row])
            count += 1
    return count


def to_csv_text(header: Sequence[str], rows: Iterable[Sequence[Any]]) -> str:
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, lineterminator="\n", quoting=csv.QUOTE_MINIMAL)
    writer.writerow([escape_cell(item) for item in header])
    for row in rows:
        writer.writerow([escape_cell(item) for item in row])
    return buffer.getvalue()


__all__ = ["DANGEROUS_PREFIXES", "escape_cell", "is_dangerous", "to_csv_text", "write_csv"]
