"""Amazon 独立业务验证对象。case_type=amazon_validation 专用，不进入 Delft 城市链路。"""

from __future__ import annotations

from typing import Optional

from pydantic import Field

from .common import FiniteFloat, RunKind
from .objects import FrozenModel


class BenchmarkRoute(FrozenModel):
    route_id: str
    station_code: str
    date: Optional[str] = None
    stop_count: int
    package_count: int
    matrix_shape: list[int]
    matrix_complete: bool
    sequence_complete: bool
    nan_fields: list[str] = Field(default_factory=list)
    mass_observed: bool = False
    errors: list[str] = Field(default_factory=list)
    source_hash: str
    dropoff_count: Optional[int] = None
    sparse_time_window_count: Optional[int] = None
    matrix_asymmetric_pairs: Optional[int] = None
    max_asymmetry_s: Optional[FiniteFloat] = None
    observations: list[str] = Field(default_factory=list)


class BenchmarkResult(FrozenModel):
    case_id: str
    route_count: int
    routes: list[BenchmarkRoute]
    total_packages: int
    total_stops: int
    all_passed: bool
    notes: list[str] = Field(default_factory=list)
    license_id: str
    input_hash: str
    runtime_ms: FiniteFloat
    run_kind: RunKind = RunKind.BENCHMARK
    task: Optional[str] = None
