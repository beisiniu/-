/**
 * 后端抽象：UI 只依赖这个接口，mock 与真实 /api/v1 实现可互换。
 * 切换开关：VITE_USE_MOCK（见 src/config.ts）。
 *
 * 真实后端的两点关键差异（已按 openapi.json 与实跑响应核对）：
 * 1. POST /…-runs 只返回作业；结果对象不在 GET /runs/{id} 里，而是作为**产物**
 *    登记在 RunDetail.artifacts 中，需再 GET /artifacts/{artifact_id} 取回。
 * 2. 案例图层只登记 manifest / quality / buildings / demand_cells / weather；
 *    候选站点与接收点只能来自网络运行结果。
 */
import type {
  BenchmarkResult,
  BenchmarkRunRequest,
  Building,
  CaseBundle,
  CaseSummary,
  DecisionResult,
  DecisionRunRequest,
  DemandCell,
  ExperimentResult,
  ExperimentRunRequest,
  ExportRequest,
  HealthResponse,
  JobResponse,
  JobStatus,
  LayerSummary,
  NetworkResult,
  NetworkRunRequest,
  PrepareRunRequest,
  Receiver,
  RoofFace,
  RunDetail,
  RunKind,
  RunListResponse,
  RunSummary,
  Scenario,
  ScenarioDetail,
  ScreeningReport,
  DisplayManifest,
  DisplayTile,
  SimulationResult,
  SimulationRunRequest,
  Site,
  SitingRunRequest,
  Solution,
  TaskSet,
  TaskSetRequest,
} from '../types/contract';
import type { MockEvidence } from '../mocks/evidence';

/** 前端扩展字段：把“服务时间窗”映射到后端的 sla_s（ScenarioCreateRequest 无该字段）。 */
export interface ScenarioCreateRequestExt {
  client_request_id: string;
  case_id: string;
  route_config: Scenario['route_config'];
  aircraft_config: Scenario['aircraft_config'];
  goods_config: Scenario['goods_config'];
  weather_snapshot: Scenario['weather_snapshot'];
  siting_config: Scenario['siting_config'];
  simulation_config: Scenario['simulation_config'];
  seed: number;
  /** 服务时间窗（秒）→ POST /scenarios 的 sla_s。 */
  service_window_s?: number;
}

/** 每个运行结果都带上产生它的 run_id / job_id（导出与历史恢复需要 run_id，而不是对象 id）。 */
export interface RunRef {
  runId?: string;
  jobId?: string;
}

export type WithRun<T> = T & RunRef;

/** 作业轮询进度（stage / message 来自 GET /runs/{run_id}，不在 JobResponse 中）。 */
export interface JobProgress {
  jobId: string;
  runId: string;
  kind: RunKind;
  status: JobStatus;
  progress: number;
  stage: string | null;
  message: string | null;
}

export type ProgressFn = (p: JobProgress) => void;

export interface ExportArtifact {
  filename: string;
  bytes: number;
  mime: string;
  /** mock 模式下由前端本地组装；真实模式下由后端 /artifacts/{id} 提供下载。 */
  blob: Blob | null;
  artifact_id: string | null;
  sha256: string | null;
  mock: boolean;
  warnings: string[];
  run_ids?: string[];
  file_count?: number;
  manifest_version?: string | null;
  package_type?: string | null;
  recompute_capable?: boolean | null;
  missing_for_recompute?: string[];
  report_only_runs?: string[];
}

/** 从历史运行恢复出来的单个运行结果。 */
export interface RestoredRun {
  runId: string;
  kind: RunKind;
  scenarioId: string | null;
  detail: RunDetail;
  /** parent_runs 中看起来像 run_id 的条目（前缀 network-/siting-/…）。 */
  parentRunIds: string[];
  network?: WithRun<NetworkResult>;
  solution?: WithRun<Solution>;
  decision?: WithRun<DecisionResult>;
  taskSet?: WithRun<TaskSet>;
  simulation?: WithRun<SimulationResult>;
  benchmark?: WithRun<BenchmarkResult>;
  experiment?: WithRun<ExperimentResult>;
}

export interface ListRunsQuery {
  kind?: RunKind;
  status?: JobStatus;
  scenarioId?: string;
  caseId?: string;
  limit?: number;
  offset?: number;
}

export interface Backend {
  readonly kind: 'mock' | 'http';
  /** 仅 mock 后端提供：研究探针实测证据。真实后端下为 undefined，界面不显示。 */
  readonly mockEvidence: MockEvidence | undefined;

  health(): Promise<HealthResponse>;
  listCases(): Promise<CaseSummary[]>;
  getCaseBundle(caseId: string): Promise<CaseBundle>;
  /** 已登记图层（真实后端：manifest/quality/buildings/demand_cells/weather）。 */
  listLayers(caseId: string): Promise<LayerSummary[]>;
  /** 取一个已登记图层的原始文本（JSON / GeoJSON / JSONL）。 */
  getLayerText(caseId: string, layer: string): Promise<string>;
  /** 准备或刷新一个受支持案例（POST /prepare-runs）。mock 下不联网，返回说明性作业状态。 */
  prepareCase(req: PrepareRunRequest): Promise<JobResponse>;
  getBuildings(caseId: string): Promise<Building[]>;
  getRoofFaces(caseId: string): Promise<RoofFace[]>;
  getSites(caseId: string): Promise<Site[]>;
  getCells(caseId: string): Promise<DemandCell[]>;
  getReceivers(caseId: string): Promise<Receiver[]>;

  createScenario(req: ScenarioCreateRequestExt): Promise<Scenario>;
  runNetwork(req: NetworkRunRequest, onProgress?: ProgressFn): Promise<WithRun<NetworkResult>>;
  runSiting(req: SitingRunRequest, onProgress?: ProgressFn): Promise<WithRun<Solution>>;
  runDecision(req: DecisionRunRequest, onProgress?: ProgressFn): Promise<WithRun<DecisionResult>>;
  createTaskSet(req: TaskSetRequest, onProgress?: ProgressFn): Promise<WithRun<TaskSet>>;
  runSimulation(req: SimulationRunRequest, onProgress?: ProgressFn): Promise<WithRun<SimulationResult>>;
  runExperiments(req: ExperimentRunRequest, onProgress?: ProgressFn): Promise<WithRun<ExperimentResult>>;
  runBenchmark(req: BenchmarkRunRequest, onProgress?: ProgressFn): Promise<WithRun<BenchmarkResult>>;
  exportRuns(req: ExportRequest): Promise<ExportArtifact>;

  /** POST /jobs/{id}/cancel。 */
  cancelJob(jobId: string): Promise<JobResponse>;
  /** GET /runs（历史运行记录）。 */
  listRuns(query?: ListRunsQuery): Promise<RunListResponse>;
  /** GET /runs/{id}（含 artifacts，用于取回结果）。 */
  getRun(runId: string): Promise<RunDetail>;
  /** 按 run_id 重新取回一个历史运行的结果对象。 */
  restoreRun(runId: string): Promise<RestoredRun>;

  // ---- 评审修复新增的只读接口（HTTP 后端实现；mock 可缺省 → 界面明确降级说明） ----
  /** GET /scenarios/{id}：读取冻结场景（历史场景恢复用，不依赖浏览器本地索引）。 */
  getScenario?(scenarioId: string): Promise<ScenarioDetail>;
  /** GET /scenarios/{id}/screening（D2）：筛选漏斗与逐点拒绝原因。 */
  getScreening?(scenarioId: string): Promise<ScreeningReport>;
  /** GET /cases/{id}/display/manifest（D14）：真实 LoD2.2 显示资产清单。 */
  getDisplayManifest?(caseId: string): Promise<DisplayManifest>;
  /** GET /cases/{id}/display/tiles/{tile_id}（D14）。 */
  getDisplayTile?(caseId: string, tileId: string): Promise<DisplayTile>;
}

export type LayerPayload = Building[] | RoofFace[] | Site[] | DemandCell[] | Receiver[];

/** run_id 前缀（后端 new_opaque_id 的命名规则），用于把 parent_runs 里的 run_id 与对象 id 区分开。 */
const RUN_ID_PREFIXES = ['network-', 'siting-', 'decision-', 'task_set-', 'simulation-', 'benchmark-', 'experiment-', 'prepare-'];

export function looksLikeRunId(value: string): boolean {
  return RUN_ID_PREFIXES.some((p) => value.startsWith(p));
}

export type { RunSummary };
