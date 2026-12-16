"""天气标准化：Open-Meteo 历史样本 → ``WeatherSnapshot``。

对应 02 规范第4节，要点：

- 主仿真使用固定时段气象快照；不伪造精细楼宇风场。
- 保留返回网格位置（ERA5 网格点，不是请求点）、模型、单位、时间窗和原始文件 SHA256。
- 单位必须是 m/s；序列含 null 时报 PARTIAL_DATA，不做插值、不静默补值。
- 快照聚合口径（写进 manifest）：风速取时间窗内小时最大值（保守），降水取合计，温度取均值。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

from ..schemas.common import ErrorCode, EvidenceStatus, LowairError
from ..schemas.objects import WeatherSnapshot
from ..sources.weather import (
    PRECIPITATION_FIELD,
    TEMPERATURE_FIELD,
    WIND_FIELD,
    WeatherRaw,
)

SOURCE_NAME = "open-meteo archive-api"
WIND_AGGREGATION = "max"
PRECIPITATION_AGGREGATION = "sum"
TEMPERATURE_AGGREGATION = "mean"


@dataclass(frozen=True)
class WeatherNormalization:
    snapshot: WeatherSnapshot
    record: dict[str, Any]
    hour_count: int
    warnings: list[str] = field(default_factory=list)


def _iso_utc(value: str) -> str:
    text = str(value).strip()
    if text.endswith("Z"):
        return text
    if len(text) == 16:  # 2024-06-01T00:00
        return text + ":00Z"
    if len(text) == 19:
        return text + "Z"
    return text


def _series(raw: WeatherRaw, field_name: str) -> list[float]:
    values = raw.hourly.get(field_name)
    if values is None:
        raise LowairError(ErrorCode.PARTIAL_DATA, f"weather series missing: {field_name}", {})
    numbers: list[float] = []
    for index, value in enumerate(values):
        if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
            raise LowairError(
                ErrorCode.PARTIAL_DATA,
                f"weather series {field_name} has a non-numeric value",
                {"field": field_name, "index": index, "value": value},
            )
        number = float(value)
        if not math.isfinite(number):
            raise LowairError(
                ErrorCode.PARTIAL_DATA,
                f"weather series {field_name} has a non-finite value",
                {"field": field_name, "index": index},
            )
        numbers.append(number)
    return numbers


def normalize_weather(raw: WeatherRaw) -> WeatherNormalization:
    times = raw.times
    if not times:
        raise LowairError(ErrorCode.PARTIAL_DATA, "weather time axis is empty", {})
    wind = _series(raw, WIND_FIELD)
    precipitation = _series(raw, PRECIPITATION_FIELD)
    temperature = _series(raw, TEMPERATURE_FIELD)

    start_utc = _iso_utc(times[0])
    end_utc = _iso_utc(times[-1])
    wind_value = max(wind)
    precipitation_value = float(sum(precipitation))
    temperature_value = float(sum(temperature) / len(temperature))

    snapshot = WeatherSnapshot(
        source=SOURCE_NAME,
        model=raw.model,
        grid_lat=raw.grid_lat,
        grid_lon=raw.grid_lon,
        start_utc=start_utc,
        end_utc=end_utc,
        wind_speed_mps=float(wind_value),
        precipitation_mm=precipitation_value,
        temperature_c=temperature_value,
        sha256=raw.sha256,
        evidence_status=EvidenceStatus.OBSERVED,
    )

    warnings: list[str] = []
    if raw.utc_offset_seconds not in (0, None):
        warnings.append(f"响应 utc_offset_seconds={raw.utc_offset_seconds}，时间已按返回序列原样标注为 UTC")

    record = {
        "snapshot": snapshot.model_dump(mode="json"),
        "grid": {
            "latitude": raw.grid_lat,
            "longitude": raw.grid_lon,
            "elevation_m": raw.elevation_m,
            "note": "返回的网格点位置（ERA5 约 0.25° 网格），不是请求点；10 m 是变量高度，不是空间分辨率",
        },
        "model": raw.model,
        "model_source": "请求参数 models（响应体不含模型字段）",
        "units": dict(raw.units),
        "timezone": raw.timezone,
        "utc_offset_seconds": raw.utc_offset_seconds,
        "time_window": {"start_utc": start_utc, "end_utc": end_utc, "hours": len(times)},
        "aggregation": {
            "wind_speed_mps": WIND_AGGREGATION,
            "precipitation_mm": PRECIPITATION_AGGREGATION,
            "temperature_c": TEMPERATURE_AGGREGATION,
            "note": "风速取时间窗内小时最大值（保守），降水取合计，温度取均值；小时序列完整保留在 hourly",
        },
        "hourly": {str(key): list(value) for key, value in raw.hourly.items()},
        "request_url": raw.request_url,
        "raw_sha256": raw.sha256,
        "evidence_status": EvidenceStatus.OBSERVED.value,
    }
    return WeatherNormalization(
        snapshot=snapshot,
        record=record,
        hour_count=len(times),
        warnings=warnings,
    )
