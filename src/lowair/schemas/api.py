"""API 请求/响应契约，对应 03 契约第8节的 /api/v1 精简接口表。"""

from __future__ import annotations

from typing import Any, Literal, Optional

from pydantic import Field, model_validator

from .common import DecisionKind, FiniteFloat, JobStatus, RunKind, SitingAlgorithm
from .objects import (
    AircraftConfig,
    FrozenModel,
    GoodsConfig,
    QualitySummary,
    RouteConfig,
    SimulationConfig,
    SitingConfig,
    WeatherSnapshot,
)


class ClientRequest(FrozenModel):
    client_request_id: str


class HealthResponse(FrozenModel):
    version: str
    schema_version: str
    case_bundles: list[str]
    database_ready: bool
    dependencies: dict[str, str]


class CaseSummary(FrozenModel):
    case_id: str
    case_type: str
    schema_version: str
    capabilities: list[str]
    quality_summary: QualitySummary
    bundle_hash: str
    data_identity: str


class PrepareRunRequest(ClientRequest):
    case_id: str
    refresh: bool = False
    online: bool = False
    proxy: Optional[str] = None
    max_pages: int = 200
    max_bytes: int = 400_000_000


class ScenarioCreateRequest(ClientRequest):
    case_id: str
    route_config: RouteConfig
    aircraft_config: AircraftConfig
    goods_config: GoodsConfig
    weather_snapshot: WeatherSnapshot
    siting_config: SitingConfig
    simulation_config: SimulationConfig
    seed: int = 0
    sla_s: Optional[FiniteFloat] = None


class NetworkRunRequest(ClientRequest):
    scenario_id: str


class SitingRunRequest(ClientRequest):
    network_run_id: str
    algorithm: SitingAlgorithm
    k: int
    budget_assumed: Optional[FiniteFloat] = None


class DecisionRunRequest(ClientRequest):
    kind: DecisionKind
    parent_solution_id: str
    site_id: Optional[str] = None
    receiver_unavailable: bool = False


class TaskSetRequest(ClientRequest):
    scenario_id: str
    # 审计加固：上限 50 单/百居民/日（默认 4），防止极大强度生成海量任务拖死 worker
    orders_per_100_residents_per_day: FiniteFloat = Field(ge=0, le=50)
    seed: int


class BenchmarkRunRequest(ClientRequest):
    case_id: str


class SimulationRunRequest(ClientRequest):
    solution_id: str
    task_set_id: str
    simulation_config: SimulationConfig


class ExperimentRunRequest(ClientRequest):
    scenario_id: str
    experiments: list[str]
    k_values: list[int] = Field(default_factory=list)
    demand_multipliers: list[FiniteFloat] = Field(default_factory=list)
    wind_levels_mps: list[FiniteFloat] = Field(default_factory=list)
    #: D17.4 / R07：service_target 实验的总机队架数枚举与达标目标、组合预算。
    fleet_values: list[int] = Field(default_factory=list)
    target_completion_rate: Optional[FiniteFloat] = None
    target_on_time_rate: Optional[FiniteFloat] = None
    max_combos: int = 16

    @model_validator(mode="after")
    def _validate_experiment_bounds(self) -> "ExperimentRunRequest":
        """请求阶段上下界校验（超限 → 422 VALIDATION_ERROR），防海量任务/机队拖死 worker。"""
        for multiplier in self.demand_multipliers:
            if isinstance(multiplier, bool) or not (0.0 <= float(multiplier) <= 10.0):
                raise ValueError(f"demand_multipliers must be within [0, 10], got {multiplier!r}")
        for wind in self.wind_levels_mps:
            if isinstance(wind, bool) or not (0.0 <= float(wind) <= 100.0):
                raise ValueError(f"wind_levels_mps must be within [0, 100], got {wind!r}")
        if "service_target" not in self.experiments:
            return self
        if isinstance(self.max_combos, bool) or self.max_combos < 1:
            raise ValueError("max_combos must be >= 1")
        k_values = list(self.k_values) if self.k_values else [1, 2, 3]
        fleet_values = list(self.fleet_values) if self.fleet_values else [2, 4, 8]
        for k in k_values:
            if isinstance(k, bool) or not isinstance(k, int) or k < 1 or k > 6:
                raise ValueError(f"service_target k_values must be integers in 1..6, got {k!r}")
        for fleet in fleet_values:
            if isinstance(fleet, bool) or not isinstance(fleet, int) or fleet < 1 or fleet > 200:
                raise ValueError(
                    f"service_target fleet_values must be integers in 1..200, got {fleet!r}"
                )
        combos = len(k_values) * len(fleet_values)
        if combos > int(self.max_combos):
            raise ValueError(
                f"service_target combinations {combos} exceed max_combos={self.max_combos}"
            )
        for name, value in (
            ("target_completion_rate", self.target_completion_rate),
            ("target_on_time_rate", self.target_on_time_rate),
        ):
            if value is not None and not (0.0 <= float(value) <= 1.0):
                raise ValueError(f"{name} must be within [0, 1], got {value!r}")
        return self


class ExportRequest(ClientRequest):
    run_ids: list[str]


class JobResponse(FrozenModel):
    job_id: str
    run_id: str
    kind: RunKind
    status: JobStatus
    progress: FiniteFloat = 0.0
    error: Optional[dict[str, Any]] = None
    created_at: str
    finished_at: Optional[str] = None


class RunSummary(FrozenModel):
    run_id: str
    kind: RunKind
    status: JobStatus
    scenario_id: Optional[str] = None
    case_id: Optional[str] = None
    decision_kind: Optional[DecisionKind] = None
    parent_runs: list[str] = Field(default_factory=list)
    created_at: str
    finished_at: Optional[str] = None


class ErrorResponse(FrozenModel):
    code: str
    message: str
    details: dict[str, Any] = Field(default_factory=dict)
    retryable: bool


class ArtifactResponse(FrozenModel):
    artifact_id: str
    filename: str
    bytes: int
    sha256: str


class LayerSummary(FrozenModel):
    layer: str
    bytes: int
    sha256: str
    media_type: str
