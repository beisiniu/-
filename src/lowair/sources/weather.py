"""Open-Meteo 历史天气（archive-api）样本读取与结构校验。

对应 02 规范第4节，要点：

- 时间统一 UTC；界面显示 Europe/Amsterdam 时由前端/接口层处理夏令时。
- ERA5 约 0.25° 网格，返回的 latitude/longitude 是网格点位置，不是请求点；必须原样保留。
- 10 m 是变量高度，不是空间分辨率。
- 必须保存返回网格位置、变量单位、模型和时间窗；单位不是 m/s 时拒绝，绝不静默换算。
- 响应体不含模型字段，模型取自请求参数 ``models``。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from ..hashing import file_sha256
from ..schemas.common import ErrorCode, LowairError

ALLOWED_HOSTS = frozenset({"archive-api.open-meteo.com"})
WIND_FIELD = "wind_speed_10m"
PRECIPITATION_FIELD = "precipitation"
TEMPERATURE_FIELD = "temperature_2m"
REQUIRED_FIELDS = (WIND_FIELD, PRECIPITATION_FIELD, TEMPERATURE_FIELD)
EXPECTED_WIND_UNIT = "m/s"


def assert_allowed_host(url: str) -> None:
    host = urlsplit(url).hostname
    if host not in ALLOWED_HOSTS:
        raise LowairError(
            ErrorCode.VALIDATION_ERROR,
            f"weather host not allowed: {host}",
            {"url": url, "allowed_hosts": sorted(ALLOWED_HOSTS)},
        )


@dataclass(frozen=True)
class WeatherRaw:
    """原始响应及其可验证的元数据。"""

    path: Path | None
    data: dict[str, Any]
    sha256: str | None
    request_url: str | None
    model: str
    grid_lat: float
    grid_lon: float
    elevation_m: float | None
    timezone: str | None
    utc_offset_seconds: int | None
    units: dict[str, str]
    hourly: dict[str, list[Any]]

    @property
    def times(self) -> list[str]:
        return list(self.hourly.get("time", []))


def model_from_request(url: str | None, default: str = "era5") -> str:
    if not url:
        return default
    query = parse_qs(urlsplit(url).query)
    values = query.get("models") or query.get("model")
    if not values:
        return default
    return str(values[0])


def sample_from_data(
    data: dict[str, Any],
    *,
    path: Path | None = None,
    sha256: str | None = None,
    request_url: str | None = None,
    model: str | None = None,
) -> WeatherRaw:
    if not isinstance(data, dict):
        raise LowairError(ErrorCode.PARTIAL_DATA, "weather response is not an object", {"path": str(path)})
    hourly = data.get("hourly")
    if not isinstance(hourly, dict):
        raise LowairError(ErrorCode.PARTIAL_DATA, "weather response has no hourly block", {"path": str(path)})
    times = hourly.get("time")
    if not isinstance(times, list) or not times:
        raise LowairError(ErrorCode.PARTIAL_DATA, "weather hourly.time is empty", {"path": str(path)})
    units = data.get("hourly_units")
    if not isinstance(units, dict):
        raise LowairError(ErrorCode.PARTIAL_DATA, "weather response has no hourly_units", {"path": str(path)})
    missing = [field for field in REQUIRED_FIELDS if field not in hourly]
    if missing:
        raise LowairError(
            ErrorCode.PARTIAL_DATA,
            "weather response misses required hourly variables",
            {"missing": missing, "path": str(path)},
        )
    wind_unit = units.get(WIND_FIELD)
    if wind_unit != EXPECTED_WIND_UNIT:
        raise LowairError(
            ErrorCode.VALIDATION_ERROR,
            f"unexpected wind unit: {wind_unit!r}",
            {"expected": EXPECTED_WIND_UNIT, "path": str(path)},
        )
    for field in REQUIRED_FIELDS:
        series = hourly.get(field)
        if not isinstance(series, list) or len(series) != len(times):
            raise LowairError(
                ErrorCode.PARTIAL_DATA,
                f"weather series {field} does not match time axis",
                {"field": field, "path": str(path)},
            )
    if "latitude" not in data or "longitude" not in data:
        raise LowairError(ErrorCode.PARTIAL_DATA, "weather response has no grid position", {"path": str(path)})
    return WeatherRaw(
        path=path,
        data=data,
        sha256=sha256,
        request_url=request_url,
        model=model or model_from_request(request_url),
        grid_lat=float(data["latitude"]),
        grid_lon=float(data["longitude"]),
        elevation_m=float(data["elevation"]) if data.get("elevation") is not None else None,
        timezone=data.get("timezone"),
        utc_offset_seconds=int(data["utc_offset_seconds"]) if data.get("utc_offset_seconds") is not None else None,
        units={str(k): str(v) for k, v in units.items()},
        hourly={str(k): list(v) for k, v in hourly.items()},
    )


def read_sample(path: Path, *, request_url: str | None = None, model: str | None = None) -> WeatherRaw:
    path = Path(path)
    data = json.loads(path.read_bytes())
    return sample_from_data(data, path=path, sha256=file_sha256(path), request_url=request_url, model=model)
