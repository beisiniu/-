"""标识符与 UTC 时间戳。

- 所有主键使用稳定 ASCII id，不使用中文显示名（03 契约 2.1）。
- 时间统一 UTC 存储，格式 ``YYYY-MM-DDTHH:MM:SSZ``；界面按 Europe/Amsterdam 显示。
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def new_id(prefix: str) -> str:
    """生成 ``<prefix>-<UTC时间戳>-<随机8位>`` 形式的稳定 id。"""
    return f"{prefix}-{utc_stamp()}-{uuid.uuid4().hex[:8]}"


def new_opaque_id(prefix: str) -> str:
    """不可枚举的 id，用于受控下载（artifact/job）。"""
    return f"{prefix}-{uuid.uuid4().hex}"


__all__ = ["new_id", "new_opaque_id", "utc_now", "utc_stamp"]
