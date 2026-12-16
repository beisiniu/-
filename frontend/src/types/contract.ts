/**
 * 冻结共享契约的 TypeScript 镜像。
 * 来源：src/lowair/schemas/{common,objects,results,api}.py
 * 字段名、单位、枚举取值必须与 Python 侧严格一致；本文件由前端角色 E 维护，只读契约。
 *
 * 单位约定：长度 m、高程 *_nap_m（NAP）、时间 s（UTC 存储 / 仿真相对秒）、质量 kg、体积 cm³。
 * 缺失一律 null + 原因，禁止用 0 冒充 unknown。
 */

export const SCHEMA_VERSION = '1.0.0';

// ---------------------------------------------------------------- 枚举（common.py）

export type CaseType = 'delft_urban' | 'amazon_validation';

export type Capability = 'urban_routing' | 'siting' | 'simulation' | 'business_validation';

export type ServiceMode = 'local' | 'flight';

export type RoutePolicy = 'shortest' | 'low_exposure';

export type EvidenceStatus =
  | 'observed'
  | 'derived'
  | 'assumed'
  | 'unknown'
  | 'not_assessed'
  | 'not_applicable';

export type GeometryScreenStatus = 'passed' | 'rejected';

export type PermissionStatus = 'unknown';

export type ModelStatus = 'feasible' | 'infeasible' | 'not_evaluated';

export type SitingAlgorithm = 'random' | 'greedy' | 'milp';

export enum SolverStatus {
  OPTIMAL = 0,
  LIMIT_REACHED = 1,
  INFEASIBLE = 2,
  UNBOUNDED = 3,
  ERROR = 4,
}

export type DecisionKind = 'add_one' | 'force_site' | 'outage';

export type TaskStatus =
  | 'released'
  | 'assigned'
  | 'queued'
  | 'loading'
  | 'outbound'
  | 'handover'
  | 'delivered'
  | 'returning'
  | 'turnaround_complete'
  | 'rejected'
  | 'overdue'
  | 'unfinished';

export type EventType =
  | 'released'
  | 'assigned'
  | 'queued'
  | 'loading'
  | 'takeoff'
  | 'outbound'
  | 'handover'
  | 'local_handover'
  | 'delivered'
  | 'returning'
  | 'landed'
  | 'turnaround_complete'
  | 'rejected'
  | 'overdue'
  | 'unfinished';

export type RunKind =
  | 'prepare'
  | 'network'
  | 'siting'
  | 'decision'
  | 'task_set'
  | 'benchmark'
  | 'simulation'
  | 'experiment';

export type JobStatus =
  | 'queued'
  | 'running'
  | 'succeeded'
  | 'failed'
  | 'cancelled'
  | 'interrupted';

export type ErrorCode =
  | 'SOURCE_UNAVAILABLE'
  | 'PARTIAL_DATA'
  | 'CRS_MISMATCH'
  | 'MISSING_HEIGHT'
  | 'UNKNOWN_POPULATION'
  | 'NO_RECEIVER'
  | 'NO_PATH'
  | 'WEATHER_LIMIT'
  | 'PAYLOAD_LIMIT'
  | 'ENDURANCE_LIMIT'
  | 'SLA_LIMIT'
  | 'STALE_INPUT'
  | 'SOLVER_LIMIT'
  | 'JOB_INTERRUPTED'
  | 'UNSUPPORTED_CAPABILITY'
  | 'VALIDATION_ERROR'
  | 'NOT_FOUND'
  | 'CONFLICT';

export const RETRYABLE_CODES: readonly ErrorCode[] = [
  'SOURCE_UNAVAILABLE',
  'JOB_INTERRUPTED',
  'SOLVER_LIMIT',
];

export type FiniteFloat = number;
export type OptFiniteFloat = number | null;

// ---------------------------------------------------------------- 对象（objects.py）

export interface RdGeometry {
  type: 'Point' | 'LineString' | 'Polygon' | 'MultiPolygon';
  /** RD 米制坐标；显式非 RFC7946。 */
  coordinates: unknown[];
}

export type RdPoint = [number, number];
export type RdNapPoint = [number, number, number];

export interface SourceManifest {
  source_id: string;
  url: string;
  license_id: string;
  license_url: string;
  attribution: string;
  retrieved_utc: string;
  product_year: number | null;
  crs: string;
  vertical_datum: string | null;
  sha256: string;
  bytes: number;
  notes: string | null;
}

export interface QualitySummary {
  building_count: number;
  rejected_building_count: number;
  roof_face_count: number;
  site_candidate_count: number;
  demand_cell_count: number;
  unknown_population_cell_count: number;
  no_receiver_cell_count: number;
  missing_height_count: number;
  duplicate_feature_count: number;
  partial: boolean;
  warnings: string[];
}

export interface CaseBundle {
  case_id: string;
  schema_version: string;
  case_type: CaseType;
  bbox_rd: number[] | null;
  source_manifests: SourceManifest[];
  quality_summary: QualitySummary;
  capabilities: Capability[];
  bundle_hash: string;
}

export interface Building {
  building_id: string;
  footprint_rd: RdGeometry;
  ground_nap_m: OptFiniteFloat;
  roof_max_nap_m: OptFiniteFloat;
  source_year: number | null;
  quality_flags: string[];
  source_feature_id: string;
}

export interface RoofFace {
  roof_id: string;
  building_id: string;
  polygon_xy_rd: RdGeometry;
  vertices_xyz_nap: RdNapPoint[];
  normal: number[];
  tilt_deg: number;
  usable_area_m2: number;
  source_geometry_lod: string;
}

export interface Site {
  site_id: string;
  roof_id: string;
  building_id: string;
  position_rd: RdPoint;
  roof_nap_m: number;
  geometry_screen_status: GeometryScreenStatus;
  rejection_reasons: string[];
  permission_status: PermissionStatus;
  capacity_assumed: OptFiniteFloat;
  cost_assumed: OptFiniteFloat;
  /** 后端 roof 几何筛选给出的可用面积（m²）；只表示几何，不表示承载力。 */
  usable_area_m2?: OptFiniteFloat;
}

export interface DemandCell {
  cell_id: string;
  polygon_rd: RdGeometry;
  year: number;
  population_count: OptFiniteFloat;
  housing_count: OptFiniteFloat;
  unknown_fields: string[];
  clip_fraction: number;
  demand_weight: number;
  receiver_id: string | null;
}

export interface Receiver {
  receiver_id: string;
  roof_id: string;
  position_rd: RdPoint;
  roof_nap_m: number;
  matched_cells: string[];
  last_leg_distance_m_proxy: OptFiniteFloat;
  evidence_status: EvidenceStatus;
  /** 接收屋顶所属建筑（后端返回；前端只用于显示）。 */
  building_id?: string;
}

export interface RouteConfig {
  grid_step_m: number;
  cruise_nap_m: number;
  vertical_clearance_m: number;
  buffer_m: number;
  policy: RoutePolicy;
  risk_lambda: number;
  corridor_half_width_m: number;
  allow_unknown_passage: boolean;
  unknown_upper_bound_proxy: OptFiniteFloat;
}

export interface AircraftConfig {
  template_id: string;
  cruise_speed_mps: number;
  climb_rate_mps: number;
  descent_rate_mps: number;
  takeoff_s: number;
  landing_s: number;
  turnaround_s: number;
  loading_s: number;
  handover_s: number;
  endurance_s: number;
  reserve_ratio: number;
  max_payload_kg: number;
  max_wind_mps: number;
  fleet_per_site: number;
  /** D11：逐站机队映射（站点 site_id → 机数）；存在时覆盖 fleet_per_site。 */
  fleet_by_site?: Record<string, number> | null;
}

export interface GoodsConfig {
  reference_goods_id: string;
  mass_kg_assumed: number;
  volume_cm3_assumed: number;
  evidence_status: EvidenceStatus;
}

export interface WeatherSnapshot {
  source: string;
  model: string;
  grid_lat: number;
  grid_lon: number;
  start_utc: string;
  end_utc: string;
  wind_speed_mps: number;
  precipitation_mm: OptFiniteFloat;
  temperature_c: OptFiniteFloat;
  sha256: string | null;
  evidence_status: EvidenceStatus;
}

export interface SitingConfig {
  k_max: number;
  budget_assumed: OptFiniteFloat;
  forced_sites: string[];
  disabled_sites: string[];
  candidate_cap: number;
  weight_scale: number;
  time_limit_s: number;
  mip_rel_gap: number;
  /**
   * P1 静态容量版开关：MILP 是唯一可证明最优的方法；random/greedy 返回容量可行的启发式方案
   * （optimality=heuristic_not_proven，assignment_source=capacity_heuristic_fixed_sites），
   * 三个决策动作（add_one / force_site / outage）也支持容量口径。
   */
  capacity_enabled: boolean;
  /** 单站同一释放窗口内假设任务容量 C_i（capacity_enabled=true 时必须为正）。 */
  capacity_per_site_tasks: OptFiniteFloat;
  /** 每百居民每日假设订单数（capacity_enabled=true 时必须为正）。 */
  capacity_orders_per_100_residents_per_day: OptFiniteFloat;
  /** 容量窗口秒数（q_j 与 C_i 都在该窗口内的假设任务数口径）。 */
  capacity_window_s: number;
}

export interface SimulationConfig {
  start_utc: string;
  release_window_s: number;
  horizon_s: number;
  drain_queue: boolean;
  fleet_per_site: number;
  /** D11：逐站机队映射；存在时覆盖 fleet_per_site（total_drones = sum(fleet_by_site)）。 */
  fleet_by_site?: Record<string, number> | null;
  queue_policy: 'fifo' | 'priority';
  late_policy: 'deliver_late' | 'reject';
  task_set_hash: string | null;
  seed: number;
}

export interface Scenario {
  scenario_id: string;
  case_hash: string;
  candidate_set_hash: string;
  receiver_map_hash: string;
  route_config: RouteConfig;
  aircraft_config: AircraftConfig;
  goods_config: GoodsConfig;
  weather_snapshot: WeatherSnapshot;
  siting_config: SitingConfig;
  simulation_config: SimulationConfig;
  seed: number;
  config_hash: string;
  /** 规划 SLA（秒）。由 POST /scenarios 的 sla_s 冻结；null 时后端用默认 3600 s。 */
  planning_sla_s?: OptFiniteFloat;
  /** 后端写入的接收设施假设说明（P0 模型假设，不是事实）。 */
  receiver_facility_assumption?: string | null;
}

export interface ExposureMetrics {
  evaluated: boolean;
  length_weighted_density: OptFiniteFloat;
  corridor_population_est: OptFiniteFloat;
  detour_ratio: OptFiniteFloat;
  known_exposure: OptFiniteFloat;
  unknown_length_fraction: OptFiniteFloat;
  unknown_corridor_area_fraction: OptFiniteFloat;
  assumed_exposure: OptFiniteFloat;
  /** 暴露密度单位（D5：一律 persons_per_km2）。旧运行可能缺省。 */
  density_unit?: string | null;
}

export interface RouteChecks {
  obstacle_conflicts: number;
  corner_cut: boolean;
  vertical_segment_ok: boolean;
  endpoint_connected: boolean;
  smoothed_revalidated: boolean;
  weather_ok: boolean | null;
  payload_ok: boolean | null;
  endurance_ok: boolean | null;
  sla_ok: boolean | null;
}

export interface Route {
  route_id: string;
  from_id: string;
  to_id: string;
  polyline_rd_nap: RdNapPoint[];
  policy: RoutePolicy;
  cruise_nap_m: number;
  horizontal_m: number;
  vertical_m: number;
  flight_s: number;
  exposure_metrics: ExposureMetrics;
  checks: RouteChecks;
  model_status: ModelStatus;
  evidence_status: EvidenceStatus;
  input_hash: string;
}

export interface ServiceEdge {
  candidate_id: string;
  cell_id: string;
  receiver_id: string | null;
  service_mode: ServiceMode;
  outbound_id: string | null;
  return_id: string | null;
  delivery_s_without_queue: OptFiniteFloat;
  sortie_flight_s: OptFiniteFloat;
  eligible: boolean;
  reason_codes: ErrorCode[];
  input_hash: string;
}

export interface CoverageMetrics {
  total_weight: number;
  covered_weight: number;
  coverage_ratio: number;
  uncovered_by_reason: Record<string, number>;
  unknown_cell_count: number;
  no_receiver_cell_count: number;
  served_cell_count: number;
}

export interface Assignment {
  cell_id: string;
  site_id: string;
  service_mode: ServiceMode;
  delivery_s_without_queue: number;
  weight: number;
}

/** 后端 Solution.uncovered_cells：逐格未覆盖原因（真实接口返回）。 */
export interface UncoveredCell {
  cell_id: string;
  weight: number;
  reason: ErrorCode | string;
  detail: string | null;
  receiver_id: string | null;
  edge_reason_codes: string[];
  eligible_candidate_ids: string[];
  disabled_candidate_ids: string[];
  /** 容量版：该格释放窗口内假设任务数 q_j（非容量版为 null / 缺省）。 */
  tasks_assumed?: OptFiniteFloat;
  /** 容量版：单站同一窗口内假设任务容量 C_i（非容量版为 null / 缺省）。 */
  site_capacity_tasks?: OptFiniteFloat;
}

export interface Solution {
  solution_id: string;
  algorithm: SitingAlgorithm;
  selected_sites: string[];
  assignments: Assignment[];
  objective: Record<string, number>;
  coverage_metrics: CoverageMetrics;
  status: SolverStatus;
  solver_message: string;
  mip_gap: OptFiniteFloat;
  dual_bound: OptFiniteFloat;
  runtime_ms: number;
  stage_status: Record<string, string>;
  input_hash: string;
  /** 以下为后端实际返回的附加字段（前端契约镜像原先未列）。 */
  k?: number;
  seed?: number;
  budget_assumed?: OptFiniteFloat;
  uncovered_cells?: UncoveredCell[];
  /** D6：求解证明状态（统一判定函数 solution_proof；旧运行可能缺省，只存于 stage_status.optimality）。 */
  optimality?: string | null;
  proven_optimal?: boolean | null;
  solution_proof?: SolutionProof | null;
}

/** D6：solution_proof(solution) 的返回结构。 */
export interface SolutionProof {
  optimality:
    | 'lexicographic_optimal'
    | 'tolerance_optimal'
    | 'time_limited_feasible'
    | 'not_proven'
    | 'heuristic_not_proven'
    | 'no_solution'
    | string;
  proven_optimal: boolean;
  stage_gaps?: { stage1: OptFiniteFloat; stage2: OptFiniteFloat } | null;
}

export interface Task {
  task_id: string;
  cell_id: string;
  quantity: number;
  volume_cm3: number;
  mass_kg_assumed: number;
  release_s: number;
  due_s: number;
  priority: number;
  assigned_site: string | null;
  drone_id: string | null;
  status: TaskStatus;
  reason: ErrorCode | null;
}

export interface Event {
  event_id: string;
  time_s: number;
  sequence: number;
  type: EventType;
  task_id: string | null;
  drone_id: string | null;
  site_id: string | null;
  payload: Record<string, unknown>;
}

export interface Run {
  run_id: string;
  kind: RunKind;
  scenario_id: string | null;
  input_hash: string;
  parent_runs: string[];
  status: JobStatus;
  result_paths: string[];
  error: Record<string, unknown> | null;
  created_at: string;
  finished_at: string | null;
  decision_kind: DecisionKind | null;
}

export interface DecisionResult {
  decision_id: string;
  kind: DecisionKind;
  parent_solution_id: string;
  fixed_conditions: Record<string, unknown>;
  solution: Solution;
  deltas: Record<string, number>;
  notes: string[];
}

// ---------------------------------------------------------------- 结果（results.py）

export interface NetworkResult {
  network_id: string;
  scenario_id: string;
  case_id: string;
  candidates: Site[];
  receivers: Receiver[];
  cells: DemandCell[];
  routes: Route[];
  edges: ServiceEdge[];
  grid_meta: Record<string, unknown>;
  warnings: string[];
  input_hash: string;
  runtime_ms: number;
}

export interface TaskSet {
  task_set_id: string;
  scenario_id: string;
  case_id: string;
  tasks: Task[];
  params: Record<string, unknown>;
  hash: string;
  generated_at: string;
}

export interface SimulationMetrics {
  released: number;
  /** D12：已排程但停止时尚未释放的任务数（旧运行可能缺省）。 */
  not_released?: number;
  delivered: number;
  on_time: number;
  rejected: number;
  overdue: number;
  unfinished: number;
  local_delivered: number;
  flight_delivered: number;
  completion_rate: number;
  on_time_rate: number;
  on_time_rate_of_delivered: OptFiniteFloat;
  mean_delivery_s: OptFiniteFloat;
  p90_delivery_s: OptFiniteFloat;
  delivered_sample: number;
  total_drones: number;
  peak_queue: number;
}

export interface SimulationResult {
  result_id: string;
  solution_id: string;
  task_set_id: string;
  scenario_id: string;
  events: Event[];
  task_states: Task[];
  metrics: SimulationMetrics;
  config: SimulationConfig;
  input_hash: string;
  runtime_ms: number;
  /** 后端 simulation.json 附带的运行告警（非有限数替换等）。 */
  warnings?: string[];
}

// ---------------------------------------------------------------- API（api.py）

export interface ClientRequest {
  client_request_id: string;
}

export interface HealthResponse {
  version: string;
  schema_version: string;
  case_bundles: string[];
  database_ready: boolean;
  dependencies: Record<string, string>;
}

export interface CaseSummary {
  case_id: string;
  case_type: string;
  schema_version: string;
  capabilities: string[];
  quality_summary: QualitySummary;
  bundle_hash: string;
  data_identity: string;
}

export interface PrepareRunRequest extends ClientRequest {
  case_id: string;
  refresh: boolean;
  proxy: string | null;
  max_pages: number;
  max_bytes: number;
}

export interface ScenarioCreateRequest extends ClientRequest {
  case_id: string;
  route_config: RouteConfig;
  aircraft_config: AircraftConfig;
  goods_config: GoodsConfig;
  weather_snapshot: WeatherSnapshot;
  siting_config: SitingConfig;
  simulation_config: SimulationConfig;
  seed: number;
  /** 规划 SLA（秒）→ 冻结为 Scenario.planning_sla_s。 */
  sla_s?: OptFiniteFloat;
}

export interface NetworkRunRequest extends ClientRequest {
  scenario_id: string;
}

export interface SitingRunRequest extends ClientRequest {
  network_run_id: string;
  algorithm: SitingAlgorithm;
  k: number;
  budget_assumed: number | null;
}

export interface DecisionRunRequest extends ClientRequest {
  kind: DecisionKind;
  parent_solution_id: string;
  site_id: string | null;
  receiver_unavailable: boolean;
}

export interface TaskSetRequest extends ClientRequest {
  scenario_id: string;
  orders_per_100_residents_per_day: number;
  seed: number;
}

export interface BenchmarkRunRequest extends ClientRequest {
  case_id: string;
}

export interface SimulationRunRequest extends ClientRequest {
  solution_id: string;
  task_set_id: string;
  simulation_config: SimulationConfig;
}

export interface ExperimentRunRequest extends ClientRequest {
  scenario_id: string;
  experiments: string[];
  k_values: number[];
  demand_multipliers: number[];
  wind_levels_mps: number[];
  /** D17.4 / R07（可选，向后兼容）：service_target 的总机队枚举、服务目标与组合预算。 */
  fleet_values?: number[];
  target_completion_rate?: number | null;
  target_on_time_rate?: number | null;
  max_combos?: number;
}

export interface ExportRequest extends ClientRequest {
  run_ids: string[];
}

export interface JobResponse {
  job_id: string;
  run_id: string;
  kind: RunKind;
  status: JobStatus;
  progress: number;
  error: Record<string, unknown> | null;
  created_at: string;
  finished_at: string | null;
}

export interface RunSummary {
  run_id: string;
  kind: RunKind;
  status: JobStatus;
  scenario_id: string | null;
  parent_runs: string[];
  created_at: string;
  finished_at: string | null;
  /** 后端可能提供的可读名/标签（可选）。 */
  label?: string | null;
  title?: string | null;
  decision_kind?: DecisionKind | null;
  case_id?: string | null;
}

export interface ErrorResponse {
  code: string;
  message: string;
  details: Record<string, unknown>;
  retryable: boolean;
}

export interface ArtifactResponse {
  artifact_id: string;
  filename: string;
  bytes: number;
  sha256: string;
}

// ---------------------------------------------------------------- 真实 API 响应（openapi.json 核对）
// 下列类型逐字段核对自 http://127.0.0.1:8765/openapi.json 与实跑响应，
// 不再使用“规范正文假定结构”。

export interface LayerSummary {
  layer: string;
  bytes: number;
  sha256: string;
  media_type: string;
}

export interface RunDetail {
  run: Run;
  case_id: string | null;
  params: Record<string, unknown>;
  metrics: Record<string, unknown>;
  sources: SourceManifest[];
  artifacts: ArtifactResponse[];
  files: string[];
  job_id: string | null;
  progress: number;
  stage: string | null;
  message: string | null;
}

export interface RunListResponse {
  items: RunSummary[];
  total: number;
  limit: number;
  offset: number;
}

export interface ScenarioCreateResponse {
  scenario_id: string;
  case_id: string;
  config_hash: string;
  created_at: string;
  candidate_count: number;
  receiver_count: number;
}

export interface ScenarioDetail {
  scenario: Scenario;
  case_id: string;
  created_at: string;
  candidate_count: number;
  receiver_count: number;
  extras: Record<string, unknown> & {
    screening_summary?: Record<string, unknown> | null;
    screening_file?: string | null;
  };
}

export interface ExportResponse {
  export_id: string;
  artifact_id: string;
  filename: string;
  bytes: number;
  sha256: string;
  run_ids: string[];
  created_at: string;
  file_count: number;
  /** D10（后端 R05 新增，旧响应可能缺省）：导出包类型与可复算性。 */
  manifest_version?: string | null;
  package_type?: 'recomputation_package' | 'report_package' | string | null;
  recompute_capable?: boolean | null;
  missing_for_recompute?: string[];
  /** 报告附件（decision/experiment/benchmark/prepare）：随包哈希校验，不参与离线复算，不使整包降级。 */
  report_only_runs?: string[];
  warnings?: string[];
}

/** GET /cases/{id}/layers/manifest 的实际内容（案例包清单）。 */
export interface CaseManifest {
  schema_version?: string;
  case_id?: string;
  case_family?: string;
  case_version?: number;
  case_type?: string;
  bbox_rd?: number[];
  data_identity?: string;
  capabilities?: string[];
  product_year?: number | null;
  sources?: Array<Record<string, unknown>>;
  layers?: Record<string, Record<string, unknown>>;
  counts?: Record<string, number>;
  licenses?: Array<Record<string, unknown>>;
  derived_dependencies?: string[];
  content_hash?: string;
  bundle_hash?: string;
  [key: string]: unknown;
}

/** GET /cases/{id}/layers/quality 的实际内容。 */
export interface CaseQualityLayer {
  summary: QualitySummary;
  counts: Record<string, number>;
  unknown_cells: Record<string, string[]>;
  rejected_buildings: unknown[];
  warnings: string[];
}

/** GET /cases/{id}/layers/weather 的实际内容。 */
export interface WeatherLayer {
  snapshot: WeatherSnapshot;
  grid: { latitude: number; longitude: number; elevation_m: number | null; note?: string };
  model: string;
  units: Record<string, string>;
  time_window: { start_utc: string; end_utc: string; hours: number };
  aggregation: Record<string, string>;
  hourly: Record<string, unknown>;
}

/** 后端 benchmark.json（Amazon 独立业务校验，run_kind=benchmark）。 */
export interface BenchmarkRoute {
  route_id: string;
  station_code: string;
  date: string;
  stop_count: number;
  package_count: number;
  dropoff_count: OptFiniteFloat;
  matrix_shape: [number, number] | null;
  matrix_complete: boolean;
  matrix_asymmetric_pairs: OptFiniteFloat;
  max_asymmetry_s: OptFiniteFloat;
  sequence_complete: boolean;
  sparse_time_window_count: OptFiniteFloat;
  nan_fields: string[];
  observations: string[];
  /** 真实重量未观测；不得据此宣称载重规则基于观测。 */
  mass_observed: false;
  errors: string[];
  source_hash: string;
}

export interface BenchmarkResult {
  case_id: string;
  run_kind: string;
  task: string;
  route_count: number;
  total_packages: number;
  total_stops: number;
  all_passed: boolean;
  routes: BenchmarkRoute[];
  license_id: string;
  notes: string[];
  input_hash: string;
  runtime_ms: number;
}

/** 后端 experiment.json 的行结构（experiment / variant_id / params / status / reason / metrics）。 */
export interface ExperimentSolutionSummary {
  solution_id: string;
  algorithm: string;
  selected_sites: string[];
  assignment_count: number;
  objective: Record<string, number>;
  coverage_metrics: CoverageMetrics;
  status: number;
  solver_message: string;
  mip_gap: OptFiniteFloat;
  dual_bound: OptFiniteFloat;
  runtime_ms: number;
  stage_status: Record<string, string>;
  input_hash: string;
  /** D6 / D17.1：_solution_summary 新增（旧运行可能缺省）。 */
  optimality?: string | null;
  proven_optimal?: boolean | null;
  solution_proof?: SolutionProof | null;
}

export interface ExperimentNetworkSummary {
  network_id: string;
  candidate_count: number;
  receiver_count: number;
  cell_count: number;
  route_count: number;
  edge_count: number;
  eligible_edge_count: number;
  ineligible_reason_counts: Record<string, number>;
  warnings: string[];
  input_hash: string;
  runtime_ms: number;
}

export interface ExperimentOutageEntry {
  site_id: string;
  decision_id: string;
  deltas: Record<string, number>;
  notes: string[];
}

/**
 * 实验行的 metrics：后端按实验种类给出不同形状。
 * - k_budget / siting_algorithms：metrics 本身就是 Solution 摘要（顶层字段）
 * - route_policies / weather_levels / goods_assumption：{ network, solution, … }
 * - demand_multiplier：{ orders_per_100_residents_per_day, task_set_id, task_count, metrics }
 * - site_outage：{ base_solution, outages[] }
 * - missing_data_sensitivity：{ route_config, network }
 * - altitude_levels：{ cruise_nap_m, altitude_datum, note, route_config, route_cruise_nap_levels_m,
 *   route_planes_match_variant, network, solution }
 * - fixed_fleet_sensitivity：{ k, fixed_total_fleet, fleet_per_site, selected_site_count, total_drones,
 *   within_fixed_total_fleet, note, orders_per_100_residents_per_day, task_set_id, task_count,
 *   simulation_config_fleet_per_site, aircraft_config_fleet_per_site, solution, simulation }
 * - selection_stability：{ cruise_nap_m, wind_speed_mps, selected_sites, coverage_ratio,
 *   eligible_edge_count, optimality, solver_status, mip_gap, network, solution }
 */
export interface ExperimentRowMetrics extends Partial<ExperimentSolutionSummary> {
  solution?: ExperimentSolutionSummary;
  network?: ExperimentNetworkSummary;
  /** demand_multiplier：同一任务集规则下的仿真指标 */
  metrics?: SimulationMetrics;
  orders_per_100_residents_per_day?: number;
  task_set_id?: string;
  task_count?: number;
  base_solution?: ExperimentSolutionSummary;
  outages?: ExperimentOutageEntry[];
  wind_speed_mps?: number;
  aircraft_max_wind_mps?: number;
  goods_mass_kg_assumed?: number;
  route_config?: RouteConfig;
  /** altitude_levels / selection_stability：该变体的固定巡航平面（NAP 基准面高程，不是 AGL）。 */
  cruise_nap_m?: number;
  altitude_datum?: string;
  note?: string;
  route_cruise_nap_levels_m?: number[];
  route_planes_match_variant?: boolean;
  /** fixed_fleet_sensitivity：固定总机队设置（总机队为教学常量，来自接口）。 */
  k?: number;
  fixed_total_fleet?: number;
  fleet_per_site?: number;
  selected_site_count?: number;
  total_drones?: number;
  within_fixed_total_fleet?: boolean;
  simulation_config_fleet_per_site?: number;
  aircraft_config_fleet_per_site?: number;
  /** fixed_fleet_sensitivity：同一任务集规则下的仿真摘要（不是完整 SimulationMetrics）。 */
  simulation?: ExperimentFixedFleetSimulation;
  /** selection_stability：该网格点重算后的入选站点与关键指标。 */
  selected_sites?: string[];
  coverage_ratio?: number;
  eligible_edge_count?: number;
  optimality?: string | null;
  proven_optimal?: boolean | null;
  solver_status?: number;
  /** D11：fixed_fleet / service_target 的逐站机队映射与总机数。 */
  fleet_allocation?: Record<string, number> | null;
  fleet_by_site?: Record<string, number> | null;
  total_fleet?: number | null;
  allocated_fleet?: number | null;
  /** site_outage（D17.3 动态）：基线行与停站行共用字段。 */
  site_id?: string;
  remaining_sites?: string[];
  remaining_site_count?: number;
  fleet?: ExperimentOutageFleet | null;
  baseline_solution_id?: string;
  baseline_metrics?: SimulationMetrics | null;
  simulation_metrics?: SimulationMetrics | null;
  simulation_result_id?: string | null;
  deltas?: Record<string, number | null>;
  static_deltas?: Record<string, number>;
  recovered_cell_count?: number | null;
  unrecoverable_cell_count?: number | null;
  affected_cells?: string[];
  affected_cells_count?: number;
  affected_tasks?: number;
  recovered_tasks?: number;
  recovered_ratio?: number | null;
  /** random_orders_pairing（D17.2）：逐 seed 两方案指标与配对差。 */
  seed?: number;
  base_k?: number;
  task_hash?: string;
  milp?: ExperimentPairingPolicy | null;
  greedy?: ExperimentPairingPolicy | null;
  paired_delta?: { direction?: string; metrics?: Record<string, number | null> } | null;
  milp_solution?: ExperimentSolutionSummary | null;
  greedy_solution?: ExperimentSolutionSummary | null;
  /** service_target（D17.4）：组合指标。 */
  completion_rate?: number | null;
  on_time_rate?: number | null;
  mean_delivery_s?: OptFiniteFloat;
  p90_delivery_s?: OptFiniteFloat;
  overdue?: number | null;
  rejected?: number | null;
  on_time?: number | null;
  delivered?: number | null;
  released?: number | null;
  not_released?: number | null;
  unfinished?: number | null;
  peak_queue?: number | null;
  meets_target?: boolean | null;
  target_completion_rate?: number | null;
  target_on_time_rate?: number | null;
  infeasible?: boolean;
  infeasible_reason?: string | null;
}

/** site_outage 行 metrics.fleet（D17.3）。 */
export interface ExperimentOutageFleet {
  fleet_per_site?: number;
  original_total_drones?: number | null;
  baseline_total_drones?: number | null;
  remaining_total_drones?: number | null;
  total_drones?: number | null;
  drones_migrated?: number;
  original_fleet_by_site?: Record<string, number>;
  remaining_fleet_by_site?: Record<string, number>;
  fleet_by_site?: Record<string, number>;
}

/** random_orders_pairing 行 metrics.milp / metrics.greedy（SimulationMetrics + 方案摘要）。 */
export interface ExperimentPairingPolicy extends Partial<SimulationMetrics> {
  solution_id?: string;
  selected_sites?: string[];
  optimality?: string | null;
  proven_optimal?: boolean | null;
  solver_status?: number | null;
  simulation_result_id?: string | null;
}

/** fixed_fleet_sensitivity 行 metrics.simulation 的实际形状（后端只返回这些字段）。 */
export interface ExperimentFixedFleetSimulation {
  result_id?: string;
  solution_id?: string;
  task_set_id?: string;
  released: number;
  delivered: number;
  completion_rate: number;
  on_time_rate: number;
  mean_delivery_s: OptFiniteFloat;
  p90_delivery_s: OptFiniteFloat;
  peak_queue: number;
  total_drones: number;
  unfinished?: number;
  overdue?: number;
  rejected?: number;
  not_released?: number;
  warnings?: string[];
}

/** selection_stability 汇总中单个候选的入选频率（frequency = count / scenario_count）。 */
export interface ExperimentStabilityFrequency {
  candidate_id: string;
  count: number;
  frequency: number;
}

/** selection_stability 的声明参数网格（NAP 巡航高程 × 风速）。 */
export interface ExperimentStabilityGrid {
  cruise_nap_m: number[];
  wind_speed_mps: number[];
}

/**
 * selection_stability 的 run 级汇总（experiment.json 的 stability，同时写入 GET /runs/{id}.metrics.stability）。
 * frequency 是声明参数网格上的入选频率，不是统计置信概率；失败变体保留但不进分母。
 */
export interface ExperimentStability {
  definition: string;
  note: string;
  denominator: string;
  scenario_count: number;
  /** D17.1：声明网格完成度（旧运行可能缺省）。 */
  declared_variant_count?: number;
  ok_count?: number;
  failed_variant_count: number;
  failed_count?: number;
  infeasible_count?: number;
  time_limited_count?: number;
  completeness?: number;
  grid: ExperimentStabilityGrid;
  selection_frequency: ExperimentStabilityFrequency[];
  stable_candidates: string[];
}

export interface ExperimentRow {
  experiment: string;
  variant_id: string;
  params: Record<string, unknown>;
  /** D17.1：逐行证据类型（static_network / static_siting / dynamic_simulation / structural_validation / recommendation）。 */
  evidence_kind?: string;
  /** D17.1：run 目录 subruns/ 下的相对产物路径。 */
  artifacts?: string[];
  status: string;
  reason: { code?: string; message?: string; details?: Record<string, unknown> } | null;
  metrics: ExperimentRowMetrics;
}

/** D17.2：随机订单配对的单个分布（mean/std 为总体标准差 ddof=0）。 */
export interface ExperimentDistributionStats {
  count: number;
  mean: number | null;
  std: number | null;
  min: number | null;
  max: number | null;
}

export interface ExperimentPairingMetricStats {
  milp: ExperimentDistributionStats;
  greedy: ExperimentDistributionStats;
  paired_delta: ExperimentDistributionStats;
}

/** D17.2：experiment.json / run.metrics 的 paired_summary。 */
export interface ExperimentPairingSummary {
  definition: string;
  paired_delta_direction: string;
  std_definition?: string;
  declared_seed_count: number;
  seed_count: number;
  seeds: number[];
  row_count: number;
  ok_count: number;
  not_ok_count: number;
  task_hashes?: Record<string, string>;
  metrics: Record<string, ExperimentPairingMetricStats>;
  note?: string;
}

/** D17.4：service_target 汇总里的单个 (K, F) 组合。 */
export interface ExperimentServiceTargetCombo {
  variant_id: string;
  status: string;
  k: number | null;
  fleet: number | null;
  selected_site_count: number | null;
  total_fleet: number | null;
  fleet_allocation: Record<string, number> | null;
  selected_sites: string[] | null;
  coverage_ratio: number | null;
  completion_rate: number | null;
  on_time_rate: number | null;
  p90_delivery_s: OptFiniteFloat;
  unfinished: number | null;
  not_released: number | null;
  peak_queue: number | null;
  optimality: string | null;
  proven_optimal: boolean | null;
  meets_target: boolean | null;
  solution_id?: string | null;
  simulation_result_id?: string | null;
  artifacts?: string[];
}

/** D17.4：experiment.json / run.metrics 的 service_target 汇总。 */
export interface ExperimentServiceTargetSummary {
  definition: string;
  pareto_definition: string;
  targets: { completion_rate: number | null; on_time_rate: number | null };
  combos: ExperimentServiceTargetCombo[];
  pareto_front: string[];
  qualified: string[];
  all_failed_target: boolean;
  note: string;
  task_set_id?: string;
  task_hash?: string;
  task_set_file?: string;
}

export interface ExperimentResult {
  scenario_id: string;
  rows: ExperimentRow[];
  /** selection_stability 的汇总；只有实验列表含 selection_stability 时出现（experiment.json 与 run metrics 同字段）。 */
  stability?: ExperimentStability;
  /** D17.1：行状态计数（ok/infeasible/time_limited/failed）与逐实验证据类型。 */
  counts?: { ok?: number; infeasible?: number; time_limited?: number; failed?: number };
  status_counts?: { ok?: number; infeasible?: number; time_limited?: number; failed?: number };
  experiment_kinds?: Record<string, string>;
  evidence_kind_notes?: Record<string, string>;
  /** D17.2：随机订单配对汇总。 */
  paired_summary?: ExperimentPairingSummary;
  /** D17.4：服务达标建议汇总。 */
  service_target?: ExperimentServiceTargetSummary;
  task_set_id?: string;
  task_hash?: string;
  service_target_task_set?: { task_set_id?: string; task_hash?: string; task_count?: number; task_set_file?: string } | null;
  /** 以下来自 GET /runs/{id}.metrics（experiment.json 不含）。 */
  row_count?: number;
  ok_count?: number;
  failed_count?: number;
  infeasible_count?: number;
  time_limited_count?: number;
  not_ok_count?: number;
  base_k?: number;
  base_network?: ExperimentNetworkSummary;
}

// ---------------------------------------------------------------- 图层名（GET /cases/{id}/layers/{layer}）
// 后端只登记下列图层；roof_faces / sites / receivers 未登记，候选与接收点只能来自网络运行结果。

export type LayerName = 'manifest' | 'quality' | 'buildings' | 'demand_cells' | 'weather';

// ---------------------------------------------------------------- 评审修复新增（冻结契约 D2/D6/D10/D14）

/** D2：GET /api/v1/scenarios/{scenario_id}/screening 的筛选报告（字段以冻结文档为准，前端做容错归一）。 */
export interface ScreeningRejectedFace {
  roof_id?: string | null;
  building_id: string;
  reasons: string[];
  area_m2?: OptFiniteFloat;
  roof_nap_m?: OptFiniteFloat;
  tilt_deg?: OptFiniteFloat;
  /** 被拒屋面的平面多边形（RD 米）；可能是 GeoJSON Polygon/MultiPolygon 或 ring 数组。 */
  polygon_xy_rd?: { type?: string; coordinates?: unknown } | number[][] | null;
  [key: string]: unknown;
}

export interface ScreeningRejectedBuilding {
  building_id: string;
  reasons?: string[];
  [key: string]: unknown;
}

export interface ScreeningReport {
  /** 漏斗阶段：数组 [{stage,count,...}] 或对象映射 {stage: count}，前端归一化展示。 */
  funnel: unknown;
  rejected_buildings?: ScreeningRejectedBuilding[];
  rejected_faces?: ScreeningRejectedFace[];
  reason_counts?: Record<string, number>;
  soft_warning_counts?: Record<string, number>;
  [key: string]: unknown;
}

/** D14：显示资产 manifest（GET /api/v1/cases/{case_id}/display/manifest）。 */
export interface DisplayManifestTile {
  tile_id: string;
  url?: string;
  sha256?: string;
  bytes?: number;
  bounds_rd_nap?: number[];
  buildings?: number;
  faces?: number;
  vertices?: number;
  triangles?: number;
}

export interface DisplayManifestCounts {
  buildings?: number;
  lod22_buildings?: number;
  degraded_buildings?: number;
  missing_height_buildings?: number;
  failed_faces?: number;
  [key: string]: number | undefined;
}

export interface DisplayManifest {
  case_id: string;
  case_hash: string;
  render_version: string;
  crs: string;
  origin_rd_nap: [number, number, number];
  bbox_rd_nap?: number[] | null;
  tile_size_m?: number;
  tiles: DisplayManifestTile[];
  counts?: DisplayManifestCounts;
  render_modes?: Record<string, number>;
  legend?: Record<string, unknown>;
  source_hashes?: unknown[];
  notes?: string | string[] | null;
}

/** D14：显示瓦片中的建筑元数据。 */
export interface DisplayBuildingMeta {
  building_id: string;
  source_lod?: string | null;
  render_mode?: string | null;
  quality_flags?: string[];
  roof_max_nap_m?: OptFiniteFloat;
  roof_ids?: string[];
  [key: string]: unknown;
}

/** D14：显示瓦片中的单个语义面（坐标相对 origin_rd_nap，米，NAP 高程）。 */
export interface DisplayFace {
  rings: number[][][];
  semantic: 'roof' | 'wall' | 'ground' | string;
  building: number;
  part?: string | number | null;
  surface?: string | null;
  lod?: string | null;
  roof_id?: string | null;
  normal?: number[] | null;
  area_m2?: number | null;
  tint?: number[] | string | null;
  [key: string]: unknown;
}

export interface DisplayTile {
  tile_id?: string;
  buildings: DisplayBuildingMeta[];
  faces: DisplayFace[];
  [key: string]: unknown;
}
