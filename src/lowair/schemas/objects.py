"""核心数据对象。字段名、单位与枚举严格对应 03_架构算法与接口实施契约.md 第2节。

坐标与单位约定：
- 计算平面 EPSG:28992（RD New，米）；三维源 EPSG:7415，垂直基准 NAP。
- 所有高程字段以 nap_m 结尾；AGL 只能在有地面参考时派生。
- 对外 GeoJSON 为 WGS84；此处 *_rd 几何是 RD 中间数据，不是 RFC7946 交换文件。
- 时间：UTC 存储，仿真用起点后的相对秒；长度米、质量 kg、体积 cm³。
"""

from __future__ import annotations

from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .common import (
    SCHEMA_VERSION,
    Capability,
    CaseType,
    DecisionKind,
    ErrorCode,
    EvidenceStatus,
    EventType,
    FiniteFloat,
    GeometryScreenStatus,
    JobStatus,
    ModelStatus,
    OptFiniteFloat,
    PermissionStatus,
    RoutePolicy,
    RunKind,
    ServiceMode,
    SitingAlgorithm,
    SolverStatus,
    TaskStatus,
    ensure_finite,
)


class FrozenModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class RdGeometry(FrozenModel):
    """RD 米制几何（GeoJSON 形状，坐标为 [x, y]），显式非 RFC7946。"""

    type: Literal["Point", "LineString", "Polygon", "MultiPolygon"]
    coordinates: list[Any]

    @field_validator("coordinates")
    @classmethod
    def _finite(cls, value: list[Any]) -> list[Any]:
        return ensure_finite(value, "coordinates")


RdPoint = list[FiniteFloat]
RdNapPoint = list[FiniteFloat]


class SourceManifest(FrozenModel):
    source_id: str
    url: str
    license_id: str
    license_url: str
    attribution: str
    retrieved_utc: str
    product_year: Optional[int] = None
    crs: str
    vertical_datum: Optional[str] = None
    sha256: str
    bytes: int
    local_path: Optional[str] = None
    notes: Optional[str] = None


class QualitySummary(FrozenModel):
    building_count: int
    rejected_building_count: int
    roof_face_count: int
    site_candidate_count: int
    demand_cell_count: int
    unknown_population_cell_count: int
    no_receiver_cell_count: int
    missing_height_count: int
    duplicate_feature_count: int
    partial: bool
    warnings: list[str] = Field(default_factory=list)


class CaseBundle(FrozenModel):
    case_id: str
    schema_version: str = SCHEMA_VERSION
    case_type: CaseType
    bbox_rd: Optional[list[FiniteFloat]] = None
    source_manifests: list[SourceManifest]
    quality_summary: QualitySummary
    capabilities: list[Capability]
    bundle_hash: str
    content_hash: Optional[str] = None
    data_identity: Optional[str] = None
    licenses: list[dict[str, Any]] = Field(default_factory=list)
    raw_files: list[dict[str, Any]] = Field(default_factory=list)
    processing: dict[str, Any] = Field(default_factory=dict)
    derived_dependencies: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)

    @field_validator("bbox_rd")
    @classmethod
    def _bbox(cls, value: Optional[list[float]]) -> Optional[list[float]]:
        if value is not None and len(value) != 4:
            raise ValueError("bbox_rd must be [minx, miny, maxx, maxy]")
        return value


class Building(FrozenModel):
    building_id: str
    footprint_rd: RdGeometry
    ground_nap_m: OptFiniteFloat = None
    roof_max_nap_m: OptFiniteFloat = None
    source_year: Optional[int] = None
    quality_flags: list[str] = Field(default_factory=list)
    source_feature_id: str


class RoofFace(FrozenModel):
    roof_id: str
    building_id: str
    polygon_xy_rd: RdGeometry
    vertices_xyz_nap: list[RdNapPoint]
    normal: list[FiniteFloat]
    tilt_deg: FiniteFloat
    usable_area_m2: FiniteFloat
    source_geometry_lod: str


class Site(FrozenModel):
    site_id: str
    roof_id: str
    building_id: str
    position_rd: RdPoint
    roof_nap_m: FiniteFloat
    usable_area_m2: OptFiniteFloat = None
    geometry_screen_status: GeometryScreenStatus
    rejection_reasons: list[str] = Field(default_factory=list)
    permission_status: PermissionStatus = PermissionStatus.UNKNOWN
    capacity_assumed: OptFiniteFloat = None
    cost_assumed: OptFiniteFloat = None

    @field_validator("position_rd")
    @classmethod
    def _xy(cls, value: list[float]) -> list[float]:
        if len(value) != 2:
            raise ValueError("position_rd must be [x, y]")
        return value


class DemandCell(FrozenModel):
    cell_id: str
    polygon_rd: RdGeometry
    year: int
    population_count: OptFiniteFloat = None
    housing_count: OptFiniteFloat = None
    unknown_fields: list[str] = Field(default_factory=list)
    clip_fraction: FiniteFloat = 1.0
    demand_weight: FiniteFloat
    receiver_id: Optional[str] = None


class Receiver(FrozenModel):
    receiver_id: str
    roof_id: str
    building_id: Optional[str] = None
    position_rd: RdPoint
    roof_nap_m: FiniteFloat
    matched_cells: list[str]
    last_leg_distance_m_proxy: OptFiniteFloat = None
    evidence_status: EvidenceStatus


class RouteConfig(FrozenModel):
    grid_step_m: FiniteFloat = 5.0
    cruise_nap_m: FiniteFloat = 40.0
    vertical_clearance_m: FiniteFloat = 5.0
    buffer_m: FiniteFloat = 3.0
    policy: RoutePolicy = RoutePolicy.SHORTEST
    risk_lambda: FiniteFloat = 0.0
    corridor_half_width_m: FiniteFloat = 25.0
    allow_unknown_passage: bool = False
    unknown_upper_bound_proxy: OptFiniteFloat = None


class AircraftConfig(FrozenModel):
    template_id: str
    cruise_speed_mps: FiniteFloat
    climb_rate_mps: FiniteFloat
    descent_rate_mps: FiniteFloat
    takeoff_s: FiniteFloat
    landing_s: FiniteFloat
    turnaround_s: FiniteFloat
    loading_s: FiniteFloat
    handover_s: FiniteFloat
    endurance_s: FiniteFloat
    reserve_ratio: FiniteFloat
    max_payload_kg: FiniteFloat
    max_wind_mps: FiniteFloat
    fleet_per_site: int = Field(ge=0, le=20)
    #: D11 逐站机队映射；非空时覆盖 fleet_per_site。键必须恰好等于被选站点集合。
    fleet_by_site: Optional[dict[str, int]] = None


class GoodsConfig(FrozenModel):
    reference_goods_id: str
    mass_kg_assumed: FiniteFloat
    volume_cm3_assumed: FiniteFloat
    evidence_status: EvidenceStatus = EvidenceStatus.ASSUMED


class WeatherSnapshot(FrozenModel):
    source: str
    model: str
    grid_lat: FiniteFloat
    grid_lon: FiniteFloat
    start_utc: str
    end_utc: str
    wind_speed_mps: FiniteFloat
    precipitation_mm: OptFiniteFloat = None
    temperature_c: OptFiniteFloat = None
    sha256: Optional[str] = None
    evidence_status: EvidenceStatus
    #: D17.1：实验变体修改天气（如风速）时，用 model_copy 派生为 assumed；
    #: derived_from_* 指向原观测来源与原始 sha256（原为 None 则 None）。
    derived_from_source: Optional[str] = None
    derived_from_sha256: Optional[str] = None


class SitingConfig(FrozenModel):
    k_max: int
    budget_assumed: OptFiniteFloat = None
    forced_sites: list[str] = Field(default_factory=list)
    disabled_sites: list[str] = Field(default_factory=list)
    candidate_cap: int = 60
    weight_scale: int = 1000
    time_limit_s: FiniteFloat = 20.0
    mip_rel_gap: FiniteFloat = 0.0
    capacity_enabled: bool = False
    capacity_per_site_tasks: OptFiniteFloat = None
    capacity_orders_per_100_residents_per_day: OptFiniteFloat = None
    capacity_window_s: FiniteFloat = 28800.0


class SimulationConfig(FrozenModel):
    start_utc: str
    release_window_s: FiniteFloat = 28800.0
    horizon_s: FiniteFloat = 43200.0
    drain_queue: bool = True
    fleet_per_site: int = Field(default=2, ge=0, le=20)
    #: D11 逐站机队映射；非空时覆盖 fleet_per_site。键必须恰好等于被选站点集合。
    fleet_by_site: Optional[dict[str, int]] = None
    queue_policy: Literal["fifo", "priority"] = "priority"
    late_policy: Literal["deliver_late", "reject"] = "deliver_late"
    task_set_hash: Optional[str] = None
    seed: int = 0


class Scenario(FrozenModel):
    scenario_id: str
    case_hash: str
    candidate_set_hash: str
    receiver_map_hash: str
    route_config: RouteConfig
    aircraft_config: AircraftConfig
    goods_config: GoodsConfig
    weather_snapshot: WeatherSnapshot
    siting_config: SitingConfig
    simulation_config: SimulationConfig
    seed: int
    config_hash: str
    planning_sla_s: OptFiniteFloat = None
    receiver_facility_assumption: Optional[str] = None


class ExposureMetrics(FrozenModel):
    evaluated: bool
    length_weighted_density: OptFiniteFloat = None
    corridor_population_est: OptFiniteFloat = None
    detour_ratio: OptFiniteFloat = None
    known_exposure: OptFiniteFloat = None
    unknown_length_fraction: OptFiniteFloat = None
    unknown_corridor_area_fraction: OptFiniteFloat = None
    assumed_exposure: OptFiniteFloat = None


class RouteChecks(FrozenModel):
    obstacle_conflicts: int = 0
    corner_cut: bool = False
    vertical_segment_ok: bool = True
    endpoint_connected: bool = True
    smoothed_revalidated: bool = True
    weather_ok: Optional[bool] = None
    payload_ok: Optional[bool] = None
    endurance_ok: Optional[bool] = None
    sla_ok: Optional[bool] = None


class Route(FrozenModel):
    route_id: str
    from_id: str
    to_id: str
    polyline_rd_nap: list[RdNapPoint]
    policy: RoutePolicy
    cruise_nap_m: FiniteFloat
    horizontal_m: FiniteFloat
    vertical_m: FiniteFloat
    flight_s: FiniteFloat
    exposure_metrics: ExposureMetrics
    checks: RouteChecks
    model_status: ModelStatus
    evidence_status: EvidenceStatus
    input_hash: str

    @field_validator("polyline_rd_nap")
    @classmethod
    def _xyz(cls, value: list[list[float]]) -> list[list[float]]:
        for point in value:
            if len(point) != 3:
                raise ValueError("polyline_rd_nap points must be [x, y, nap_m]")
        return value


class ServiceEdge(FrozenModel):
    candidate_id: str
    cell_id: str
    receiver_id: Optional[str] = None
    service_mode: ServiceMode
    outbound_id: Optional[str] = None
    return_id: Optional[str] = None
    delivery_s_without_queue: OptFiniteFloat = None
    sortie_flight_s: OptFiniteFloat = None
    eligible: bool
    reason_codes: list[ErrorCode] = Field(default_factory=list)
    input_hash: str


class CoverageMetrics(FrozenModel):
    total_weight: FiniteFloat
    covered_weight: FiniteFloat
    coverage_ratio: FiniteFloat
    uncovered_by_reason: dict[str, FiniteFloat] = Field(default_factory=dict)
    unknown_cell_count: int = 0
    no_receiver_cell_count: int = 0
    served_cell_count: int = 0


class Assignment(FrozenModel):
    cell_id: str
    site_id: str
    service_mode: ServiceMode
    delivery_s_without_queue: FiniteFloat
    weight: FiniteFloat


class Solution(FrozenModel):
    solution_id: str
    algorithm: SitingAlgorithm
    selected_sites: list[str]
    assignments: list[Assignment]
    objective: dict[str, FiniteFloat]
    coverage_metrics: CoverageMetrics
    status: SolverStatus
    solver_message: str
    mip_gap: OptFiniteFloat = None
    dual_bound: OptFiniteFloat = None
    runtime_ms: FiniteFloat
    stage_status: dict[str, str] = Field(default_factory=dict)
    input_hash: str
    k: Optional[int] = None
    budget_assumed: OptFiniteFloat = None
    seed: Optional[int] = None
    uncovered_cells: list[dict[str, Any]] = Field(default_factory=list)


class Task(FrozenModel):
    task_id: str
    cell_id: str
    quantity: int
    volume_cm3: FiniteFloat
    mass_kg_assumed: FiniteFloat
    release_s: FiniteFloat
    due_s: FiniteFloat
    priority: int
    assigned_site: Optional[str] = None
    drone_id: Optional[str] = None
    status: TaskStatus = TaskStatus.RELEASED
    reason: Optional[ErrorCode] = None


class Event(FrozenModel):
    event_id: str
    time_s: FiniteFloat
    sequence: int
    type: EventType
    task_id: Optional[str] = None
    drone_id: Optional[str] = None
    site_id: Optional[str] = None
    payload: dict[str, Any] = Field(default_factory=dict)


class Run(FrozenModel):
    run_id: str
    kind: RunKind
    scenario_id: Optional[str] = None
    input_hash: str
    parent_runs: list[str] = Field(default_factory=list)
    status: JobStatus
    result_paths: list[str] = Field(default_factory=list)
    error: Optional[dict[str, Any]] = None
    created_at: str
    finished_at: Optional[str] = None
    decision_kind: Optional[DecisionKind] = None


class DecisionResult(FrozenModel):
    decision_id: str
    kind: DecisionKind
    parent_solution_id: str
    fixed_conditions: dict[str, Any]
    solution: Solution
    deltas: dict[str, FiniteFloat]
    notes: list[str] = Field(default_factory=list)
