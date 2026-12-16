"""原始 JSON 的非有限值规范化。

Amazon 官方样本是 Python 风格 JSON，含 ``NaN`` 等非标准字面量。本模块只做两件事：

1. 把非有限浮点数（NaN / Infinity / -Infinity）替换为 ``None``（JSON null）；
2. 按“逻辑字段名”累计出现次数，供 ``BenchmarkRoute.nan_fields`` 与结果备注使用。

不重排键、不改写任何有限数值、不补值、不做单位换算。逻辑字段名把 route_id /
stop_id / package_id 这类标识符折叠成 ``*``，因此同一字段在一条路线内只出现一次，
结果可复现且不会因为 2919 个缺失时间窗而膨胀。
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# 官方字段文档中的结构键；不在此集合中的键视为标识符（route/stop/package id）。
SCHEMA_KEYS = frozenset(
    {
        "actual",
        "date_YYYY_MM_DD",
        "departure_time_utc",
        "depth_cm",
        "dimensions",
        "end_time_utc",
        "executor_capacity_cm3",
        "height_cm",
        "lat",
        "lng",
        "planned_service_time_seconds",
        "start_time_utc",
        "station_code",
        "stops",
        "time_window",
        "type",
        "width_cm",
        "zone_id",
        "[]",
    }
)

IDENTIFIER_TOKEN = "*"


def load_raw_json(path: Path) -> Any:
    """读取原始 JSON。

    这里**允许** ``NaN``/``Infinity`` 字面量（官方样本就是这样写的），
    随后必须经 :func:`normalise_value` 处理，不能把非有限数直接交给下游。
    """

    text = Path(path).read_text(encoding="utf-8")
    return json.loads(text)


def logical_field_name(prefix: str, keys: tuple[str, ...]) -> str:
    """把 (prefix, 键路径) 折叠成稳定的逻辑字段名。

    ``("stops", "AY", "zone_id")`` -> ``prefix.stops.*.zone_id``
    ``("AH", "PackageID_x", "time_window", "start_time_utc")`` -> ``prefix.*.time_window.start_time_utc``
    """

    parts = [prefix]
    pending_identifier = False
    for key in keys:
        if key in SCHEMA_KEYS:
            parts.append(key)
            pending_identifier = False
        elif not pending_identifier:
            parts.append(IDENTIFIER_TOKEN)
            pending_identifier = True
    return ".".join(parts)


@dataclass
class NonFiniteFieldLog:
    """记录一条路线内出现过非有限值的逻辑字段及其次数。"""

    prefix: str
    counts: dict[str, int] = field(default_factory=dict)

    def record(self, keys: tuple[str, ...]) -> None:
        name = logical_field_name(self.prefix, keys)
        self.counts[name] = self.counts.get(name, 0) + 1

    @property
    def field_names(self) -> list[str]:
        return sorted(self.counts)


def normalise_value(value: Any, log: NonFiniteFieldLog, keys: tuple[str, ...] = ()) -> Any:
    """递归把非有限浮点数换成 ``None``，其余原样返回。"""

    if isinstance(value, bool):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            log.record(keys)
            return None
        return value
    if isinstance(value, dict):
        return {str(k): normalise_value(v, log, keys + (str(k),)) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [normalise_value(v, log, keys + ("[]",)) for v in value]
    return value
