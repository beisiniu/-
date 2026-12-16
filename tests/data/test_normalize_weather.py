"""天气标准化与来源读取测试。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from lowair.normalize.weather import normalize_weather
from lowair.schemas.common import ErrorCode, EvidenceStatus, LowairError
from lowair.sources import weather as weather_source


def test_cached_sample_snapshot(cached_weather_raw):
    result = normalize_weather(cached_weather_raw)
    snapshot = result.snapshot

    assert snapshot.evidence_status == EvidenceStatus.OBSERVED
    assert snapshot.model == "era5"
    # 返回的是 ERA5 网格点，不是请求的 52.01/4.36
    assert snapshot.grid_lat == 52.0
    assert snapshot.grid_lon == 4.25
    assert snapshot.start_utc == "2024-06-01T00:00:00Z"
    assert snapshot.end_utc == "2024-06-01T23:00:00Z"
    assert snapshot.wind_speed_mps == pytest.approx(8.63)
    assert snapshot.precipitation_mm == pytest.approx(0.7)
    assert snapshot.temperature_c == pytest.approx(14.125)
    assert snapshot.sha256 == cached_weather_raw.sha256
    assert result.hour_count == 24


def test_record_keeps_units_model_and_hourly_series(cached_weather_raw):
    record = normalize_weather(cached_weather_raw).record

    assert record["units"]["wind_speed_10m"] == "m/s"
    assert record["model"] == "era5"
    assert record["grid"]["elevation_m"] == 6.0
    assert record["aggregation"]["wind_speed_mps"] == "max"
    assert record["aggregation"]["precipitation_mm"] == "sum"
    assert record["aggregation"]["temperature_c"] == "mean"
    assert len(record["hourly"]["time"]) == 24


def test_wrong_wind_unit_is_rejected():
    data = {
        "latitude": 52.0,
        "longitude": 4.25,
        "hourly_units": {"time": "iso8601", "wind_speed_10m": "km/h", "precipitation": "mm", "temperature_2m": "°C"},
        "hourly": {
            "time": ["2024-06-01T00:00"],
            "wind_speed_10m": [10.0],
            "precipitation": [0.0],
            "temperature_2m": [15.0],
        },
    }
    with pytest.raises(LowairError) as error:
        weather_source.sample_from_data(data)
    assert error.value.code == ErrorCode.VALIDATION_ERROR


def test_null_in_series_is_partial_data():
    data = {
        "latitude": 52.0,
        "longitude": 4.25,
        "hourly_units": {"time": "iso8601", "wind_speed_10m": "m/s", "precipitation": "mm", "temperature_2m": "°C"},
        "hourly": {
            "time": ["2024-06-01T00:00", "2024-06-01T01:00"],
            "wind_speed_10m": [8.0, None],
            "precipitation": [0.0, 0.0],
            "temperature_2m": [15.0, 15.0],
        },
    }
    raw = weather_source.sample_from_data(data)
    with pytest.raises(LowairError) as error:
        normalize_weather(raw)
    assert error.value.code == ErrorCode.PARTIAL_DATA


def test_missing_variable_is_partial_data():
    data = {
        "latitude": 52.0,
        "longitude": 4.25,
        "hourly_units": {"time": "iso8601", "wind_speed_10m": "m/s"},
        "hourly": {"time": ["2024-06-01T00:00"], "wind_speed_10m": [8.0]},
    }
    with pytest.raises(LowairError) as error:
        weather_source.sample_from_data(data)
    assert error.value.code == ErrorCode.PARTIAL_DATA


def test_model_is_taken_from_the_request_url():
    url = "https://archive-api.open-meteo.com/v1/archive?latitude=52.01&models=era5&wind_speed_unit=ms"
    assert weather_source.model_from_request(url) == "era5"
    assert weather_source.model_from_request(None) == "era5"
    assert weather_source.model_from_request("https://archive-api.open-meteo.com/v1/archive") == "era5"


def test_foreign_host_is_rejected():
    with pytest.raises(LowairError) as error:
        weather_source.assert_allowed_host("https://evil.example.com/v1/archive")
    assert error.value.code == ErrorCode.VALIDATION_ERROR


def test_read_sample_computes_sha256(tmp_path: Path, evidence_dir: Path):
    target = tmp_path / "weather.json"
    target.write_bytes((evidence_dir / "delft_weather_sample.json").read_bytes())
    raw = weather_source.read_sample(target)
    assert raw.sha256 is not None and len(raw.sha256) == 64
    assert json.loads(target.read_text(encoding="utf-8"))["latitude"] == 52.0
