/**
 * 真实后端客户端（/api/v1，同源；后端同时提供 frontend/dist）。
 *
 * 关键事实（已按 http://127.0.0.1:8765/openapi.json 与实跑响应核对）：
 * - POST /…-runs 返回 202 + JobResponse；用 GET /jobs/{id} 轮询，
 *   stage / message 只在 GET /runs/{run_id} 里，因此轮询时顺带取一次运行详情。
 * - GET /runs/{id} **不返回结果对象**，只返回 params / metrics / artifacts / files；
 *   结果对象是登记在 artifacts 里的文件（network.json / solution.json / decision.json /
 *   task_set.json / simulation.json / events.jsonl / task_states.jsonl / benchmark.json /
 *   experiment.json），用 GET /artifacts/{artifact_id} 取回。
 * - 仿真事件同时可用 GET /runs/{id}/events?offset&limit（limit ≤ 1000）分页取回。
 * - 案例图层只登记 manifest / quality / buildings / demand_cells / weather；
 *   候选站点、接收点、屋顶面没有图层，只能来自网络运行结果或为空。
 * - 统一错误对象：{code, message, details, retryable}。
 */
import { API_BASE } from '../config';
import type {
  ArtifactResponse,
  BenchmarkResult,
  BenchmarkRunRequest,
  Building,
  CaseBundle,
  CaseManifest,
  CaseQualityLayer,
  CaseSummary,
  DecisionResult,
  DecisionRunRequest,
  DemandCell,
  ErrorResponse,
  ExperimentResult,
  ExperimentRunRequest,
  ExperimentStability,
  ExportRequest,
  ExportResponse,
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
  RunListResponse,
  Scenario,
  ScenarioCreateResponse,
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
  WeatherLayer,
  Event,
  Task,
} from '../types/contract';
import type {
  Backend,
  ExportArtifact,
  ListRunsQuery,
  ProgressFn,
  RestoredRun,
  ScenarioCreateRequestExt,
  WithRun,
} from './backend';
import { looksLikeRunId } from './backend';

export class ApiError extends Error {
  readonly code: string;
  readonly details: Record<string, unknown>;
  readonly retryable: boolean;
  readonly status: number;

  constructor(status: number, body: ErrorResponse) {
    super(body.message || `HTTP ${status}`);
    this.name = 'ApiError';
    this.status = status;
    this.code = body.code;
    this.details = body.details ?? {};
    this.retryable = body.retryable ?? false;
  }

  /** 界面用的一行摘要：code + message（+ details 里的字段级错误）。 */
  describe(): string {
    const errors = this.details?.errors;
    let extra = '';
    if (Array.isArray(errors) && errors.length > 0) {
      extra = ` · ${errors
        .slice(0, 3)
        .map((e: Record<string, unknown>) => {
          const loc = Array.isArray(e.loc) ? (e.loc as unknown[]).join('.') : '';
          return `${loc}: ${String(e.msg ?? '')}`;
        })
        .join('; ')}`;
    }
    return `${this.code}: ${this.message}${extra}${this.retryable ? '（可重试）' : ''}`;
  }
}

const TERMINAL: JobStatus[] = ['succeeded', 'failed', 'cancelled', 'interrupted'];
const POLL_INTERVAL_MS = 500;
const POLL_TIMEOUT_MS = 30 * 60 * 1000;

async function rawRequest(path: string, init?: RequestInit): Promise<Response> {
  const res = await fetch(`${API_BASE}${path}`, {
    ...init,
    headers: {
      Accept: 'application/json',
      ...(init?.body ? { 'Content-Type': 'application/json' } : {}),
      ...(init?.headers ?? {}),
    },
  });
  if (!res.ok) {
    let body: ErrorResponse = {
      code: 'VALIDATION_ERROR',
      message: `HTTP ${res.status}`,
      details: {},
      retryable: false,
    };
    try {
      body = (await res.json()) as ErrorResponse;
    } catch {
      /* 非 JSON 错误体，保留默认 */
    }
    throw new ApiError(res.status, body);
  }
  return res;
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await rawRequest(path, init);
  if (res.status === 204) return undefined as T;
  return (await res.json()) as T;
}

async function requestText(path: string): Promise<string> {
  const res = await rawRequest(path);
  return await res.text();
}

/** 幂等键：每次提交都必须唯一；复用且参数不同会 409。 */
export function newClientRequestId(prefix: string): string {
  const rand =
    typeof crypto !== 'undefined' && 'randomUUID' in crypto
      ? crypto.randomUUID().slice(0, 8)
      : Math.random().toString(36).slice(2, 10);
  return `ui-${prefix}-${Date.now()}-${rand}`;
}

interface JobHandle {
  job: JobResponse;
  detail: RunDetail;
}

/** POST 触发作业 → 轮询 → 成功。失败时抛 ApiError（保留后端统一错误对象）。 */
async function runJob(
  path: string,
  body: Record<string, unknown>,
  onProgress?: ProgressFn,
): Promise<JobHandle> {
  const job = await request<JobResponse>(path, {
    method: 'POST',
    body: JSON.stringify(body),
  });
  let current = job;
  let polled: RunDetail | null = null;
  const started = Date.now();
  let tick = 0;
  const emit = () =>
    onProgress?.({
      jobId: current.job_id,
      runId: current.run_id,
      kind: current.kind,
      status: current.status,
      progress: current.progress ?? 0,
      stage: polled?.stage ?? null,
      message: polled?.message ?? null,
    });
  emit();
  while (!TERMINAL.includes(current.status)) {
    if (Date.now() - started > POLL_TIMEOUT_MS) {
      throw new ApiError(408, {
        code: 'JOB_INTERRUPTED',
        message: '作业轮询超时（前端放弃等待，后端作业可能仍在运行）',
        details: { job_id: current.job_id, run_id: current.run_id },
        retryable: true,
      });
    }
    await new Promise((r) => setTimeout(r, POLL_INTERVAL_MS));
    current = await request<JobResponse>(`/jobs/${current.job_id}`);
    // stage / message 只在运行详情里；每 4 次轮询取一次，避免多余请求。
    if (tick % 4 === 0) {
      try {
        polled = await request<RunDetail>(`/runs/${current.run_id}`);
      } catch {
        /* 运行详情暂时不可读不影响轮询 */
      }
    }
    tick++;
    emit();
  }
  if (current.status !== 'succeeded') {
    const err = (current.error ?? {}) as Record<string, unknown>;
    throw new ApiError(current.status === 'failed' ? 500 : 409, {
      code:
        current.status === 'cancelled'
          ? 'CLIENT_CANCELLED'
          : (err.code as string) ?? 'JOB_INTERRUPTED',
      message:
        current.status === 'cancelled'
          ? '作业已取消（后端已停止；已落盘的子结果保留）'
          : (err.message as string) ?? `作业未成功：${current.status}`,
      details: { job_id: current.job_id, run_id: current.run_id, status: current.status, error: err },
      retryable: current.status === 'interrupted',
    });
  }
  return { job: current, detail: await request<RunDetail>(`/runs/${current.run_id}`) };
}

function artifactOf(detail: RunDetail, filename: string): ArtifactResponse {
  const found = detail.artifacts.find((a) => a.filename === filename);
  if (!found) {
    throw new ApiError(404, {
      code: 'NOT_FOUND',
      message: `运行 ${detail.run.run_id} 没有产物 ${filename}`,
      details: {
        run_id: detail.run.run_id,
        available: detail.artifacts.map((a) => a.filename),
      },
      retryable: false,
    });
  }
  return found;
}

async function artifactText(detail: RunDetail, filename: string): Promise<string> {
  const art = artifactOf(detail, filename);
  return await requestText(`/artifacts/${art.artifact_id}`);
}

async function artifactJson<T>(detail: RunDetail, filename: string): Promise<T> {
  const text = await artifactText(detail, filename);
  return JSON.parse(text) as T;
}

function parseJsonl<T>(text: string): T[] {
  const out: T[] = [];
  for (const line of text.split('\n')) {
    const trimmed = line.trim();
    if (!trimmed) continue;
    out.push(JSON.parse(trimmed) as T);
  }
  return out;
}

/** GET /runs/{id}/events 分页取回全部事件（limit 上限 1000）。 */
async function fetchAllEvents(runId: string): Promise<Event[]> {
  const events: Event[] = [];
  const limit = 1000;
  let offset = 0;
  for (let page = 0; page < 200; page++) {
    const payload = await request<{
      run_id: string;
      items: Event[];
      offset: number;
      limit: number;
      has_more: boolean;
      total: number | null;
    }>(`/runs/${runId}/events?offset=${offset}&limit=${limit}`);
    events.push(...payload.items);
    if (!payload.has_more || payload.items.length === 0) break;
    offset += payload.items.length;
  }
  return events;
}

// ------------------------------------------------------------------ 图层缓存
// buildings 图层 3.4 MB：整个会话只取一次（同一 case 复用同一个 Promise）。

const layerCache = new Map<string, Promise<string>>();

// 显示瓦片请求缓存（仅同一 case+tile 的 Promise 复用；可见性/LRU 由 AppContext 管理）。
const TILE_CACHE_MAX = 160;
const tileCache = new Map<string, Promise<DisplayTile>>();

function cachedLayerText(caseId: string, layer: string): Promise<string> {
  const key = `${caseId}::${layer}`;
  const hit = layerCache.get(key);
  if (hit) return hit;
  const p = requestText(`/cases/${caseId}/layers/${layer}`).catch((e) => {
    layerCache.delete(key);
    throw e;
  });
  layerCache.set(key, p);
  return p;
}

interface GeoJsonFeature {
  type: 'Feature';
  id?: string;
  geometry: { type: string; coordinates: unknown };
  properties: Record<string, unknown>;
}

interface GeoJsonCollection {
  type: string;
  features?: GeoJsonFeature[];
}

function numOrNull(v: unknown): number | null {
  return typeof v === 'number' && Number.isFinite(v) ? v : null;
}

function strArray(v: unknown): string[] {
  return Array.isArray(v) ? v.map((x) => String(x)) : [];
}

function geometryOf(f: GeoJsonFeature): { type: Building['footprint_rd']['type']; coordinates: unknown[] } {
  const t = f.geometry?.type;
  const type: Building['footprint_rd']['type'] =
    t === 'Point' || t === 'LineString' || t === 'Polygon' || t === 'MultiPolygon' ? t : 'Polygon';
  return { type, coordinates: (f.geometry?.coordinates ?? []) as unknown[] };
}

function toBuilding(f: GeoJsonFeature): Building {
  const p = f.properties ?? {};
  const id = String(p.building_id ?? f.id ?? '');
  return {
    building_id: id,
    footprint_rd: geometryOf(f),
    ground_nap_m: numOrNull(p.ground_nap_m),
    roof_max_nap_m: numOrNull(p.roof_max_nap_m),
    source_year: numOrNull(p.source_year),
    quality_flags: strArray(p.quality_flags),
    source_feature_id: String(p.source_feature_id ?? f.id ?? id),
  };
}

function toCell(f: GeoJsonFeature): DemandCell {
  const p = f.properties ?? {};
  return {
    cell_id: String(p.cell_id ?? f.id ?? ''),
    polygon_rd: geometryOf(f),
    year: typeof p.year === 'number' ? p.year : 0,
    population_count: numOrNull(p.population_count),
    housing_count: numOrNull(p.housing_count),
    unknown_fields: strArray(p.unknown_fields),
    clip_fraction: typeof p.clip_fraction === 'number' ? p.clip_fraction : 1,
    demand_weight: typeof p.demand_weight === 'number' ? p.demand_weight : 0,
    receiver_id: typeof p.receiver_id === 'string' ? p.receiver_id : null,
  };
}

function sourceManifestsFrom(manifest: CaseManifest): CaseBundle['source_manifests'] {
  const out: CaseBundle['source_manifests'] = [];
  for (const raw of manifest.sources ?? []) {
    const url = typeof raw.url === 'string' ? raw.url : '';
    if (!url) continue;
    out.push({
      source_id: String(raw.source_id ?? url),
      url,
      license_id: String(raw.license_id ?? 'unknown'),
      license_url: String(raw.license_url ?? ''),
      attribution: String(raw.attribution ?? ''),
      retrieved_utc: String(raw.retrieved_utc ?? ''),
      product_year: numOrNull(raw.product_year),
      crs: String(raw.crs ?? 'unknown'),
      vertical_datum: typeof raw.vertical_datum === 'string' ? raw.vertical_datum : null,
      sha256: String(raw.sha256 ?? ''),
      bytes: typeof raw.bytes === 'number' ? raw.bytes : 0,
      notes: typeof raw.notes === 'string' ? raw.notes : null,
    });
  }
  return out;
}

export function createHttpBackend(): Backend {
  return {
    kind: 'http',
    mockEvidence: undefined,

    health: () => request<HealthResponse>('/health'),
    listCases: () => request<CaseSummary[]>('/cases'),

    listLayers: (caseId: string) => request<LayerSummary[]>(`/cases/${caseId}/layers`),
    getLayerText: (caseId: string, layer: string) => cachedLayerText(caseId, layer),

    async getCaseBundle(caseId: string): Promise<CaseBundle> {
      // 后端没有 GET /cases/{id}；由 GET /cases + manifest + quality 图层拼出契约里的 CaseBundle。
      const cases = await request<CaseSummary[]>('/cases');
      const summary = cases.find((c) => c.case_id === caseId);
      if (!summary) {
        throw new ApiError(404, {
          code: 'NOT_FOUND',
          message: `案例不存在：${caseId}`,
          details: { case_id: caseId, available: cases.map((c) => c.case_id) },
          retryable: false,
        });
      }
      const [manifestText, qualityText] = await Promise.all([
        cachedLayerText(caseId, 'manifest'),
        cachedLayerText(caseId, 'quality'),
      ]);
      const manifest = JSON.parse(manifestText) as CaseManifest;
      const quality = JSON.parse(qualityText) as CaseQualityLayer;
      return {
        case_id: summary.case_id,
        schema_version: summary.schema_version,
        case_type: (manifest.case_type ?? summary.case_type) as CaseBundle['case_type'],
        bbox_rd: Array.isArray(manifest.bbox_rd) ? (manifest.bbox_rd as number[]) : null,
        source_manifests: sourceManifestsFrom(manifest),
        quality_summary: quality.summary ?? summary.quality_summary,
        capabilities: (manifest.capabilities ?? summary.capabilities) as CaseBundle['capabilities'],
        bundle_hash: String(manifest.bundle_hash ?? summary.bundle_hash),
      };
    },

    async prepareCase(req: PrepareRunRequest): Promise<JobResponse> {
      // 准备作业可能联网下载（refresh + proxy），前端只提交并返回作业，不等待完成。
      return await request<JobResponse>('/prepare-runs', {
        method: 'POST',
        body: JSON.stringify(req),
      });
    },

    async getBuildings(caseId: string): Promise<Building[]> {
      const text = await cachedLayerText(caseId, 'buildings');
      const fc = JSON.parse(text) as GeoJsonCollection;
      return (fc.features ?? []).map(toBuilding);
    },

    async getCells(caseId: string): Promise<DemandCell[]> {
      const text = await cachedLayerText(caseId, 'demand_cells');
      const fc = JSON.parse(text) as GeoJsonCollection;
      return (fc.features ?? []).map(toCell);
    },

    async getRoofFaces(): Promise<RoofFace[]> {
      // 后端未登记 roof_faces 图层（manifest 的 derived_dependencies 明确说明由 roofs 模块派生）。
      return [];
    },

    async getSites(): Promise<Site[]> {
      // 后端未登记 sites 图层；候选站点只能来自网络运行结果（受 candidate_cap 限制）。
      return [];
    },

    async getReceivers(): Promise<Receiver[]> {
      // 后端未登记 receivers 图层；接收点只能来自网络运行结果。
      return [];
    },

    async createScenario(req: ScenarioCreateRequestExt): Promise<Scenario> {
      const { service_window_s, ...rest } = req;
      const created = await request<ScenarioCreateResponse>('/scenarios', {
        method: 'POST',
        body: JSON.stringify({ ...rest, sla_s: service_window_s ?? null }),
      });
      const detail = await request<ScenarioDetail>(`/scenarios/${created.scenario_id}`);
      return detail.scenario;
    },

    async runNetwork(req: NetworkRunRequest, onProgress?: ProgressFn): Promise<WithRun<NetworkResult>> {
      const { job, detail } = await runJob('/network-runs', { ...req }, onProgress);
      const network = await artifactJson<NetworkResult>(detail, 'network.json');
      return { ...network, runId: job.run_id, jobId: job.job_id };
    },

    async runSiting(req: SitingRunRequest, onProgress?: ProgressFn): Promise<WithRun<Solution>> {
      const { job, detail } = await runJob('/siting-runs', { ...req }, onProgress);
      const solution = await artifactJson<Solution>(detail, 'solution.json');
      return { ...solution, runId: job.run_id, jobId: job.job_id };
    },

    async runDecision(req: DecisionRunRequest, onProgress?: ProgressFn): Promise<WithRun<DecisionResult>> {
      const { job, detail } = await runJob('/decision-runs', { ...req }, onProgress);
      const decision = await artifactJson<DecisionResult>(detail, 'decision.json');
      return { ...decision, runId: job.run_id, jobId: job.job_id };
    },

    async createTaskSet(req: TaskSetRequest, onProgress?: ProgressFn): Promise<WithRun<TaskSet>> {
      const { job, detail } = await runJob('/task-sets', { ...req }, onProgress);
      const taskSet = await artifactJson<TaskSet>(detail, 'task_set.json');
      return { ...taskSet, runId: job.run_id, jobId: job.job_id };
    },

    async runSimulation(req: SimulationRunRequest, onProgress?: ProgressFn): Promise<WithRun<SimulationResult>> {
      const { job, detail } = await runJob('/simulation-runs', { ...req }, onProgress);
      const summary = await artifactJson<SimulationResult>(detail, 'simulation.json');
      const [events, taskStatesText] = await Promise.all([
        fetchAllEvents(job.run_id),
        artifactText(detail, 'task_states.jsonl'),
      ]);
      const task_states = parseJsonl<Task>(taskStatesText);
      return {
        ...summary,
        events,
        task_states,
        runId: job.run_id,
        jobId: job.job_id,
      };
    },

    async runExperiments(req: ExperimentRunRequest, onProgress?: ProgressFn): Promise<WithRun<ExperimentResult>> {
      const { job, detail } = await runJob('/experiment-runs', { ...req }, onProgress);
      const result = await artifactJson<ExperimentResult>(detail, 'experiment.json');
      const metrics = (detail.metrics ?? {}) as Record<string, unknown>;
      // stability / paired_summary / service_target 同时出现在 experiment.json 与 run metrics 顶层；两处都取，任一存在即可。
      const stability = (result.stability ?? metrics.stability) as ExperimentStability | undefined;
      return {
        ...result,
        row_count: typeof metrics.row_count === 'number' ? metrics.row_count : result.rows.length,
        ok_count: typeof metrics.ok_count === 'number' ? metrics.ok_count : undefined,
        failed_count: typeof metrics.failed_count === 'number' ? metrics.failed_count : undefined,
        infeasible_count: typeof metrics.infeasible_count === 'number' ? metrics.infeasible_count : undefined,
        time_limited_count: typeof metrics.time_limited_count === 'number' ? metrics.time_limited_count : undefined,
        not_ok_count: typeof metrics.not_ok_count === 'number' ? metrics.not_ok_count : undefined,
        counts: (result.counts ?? metrics.status_counts ?? metrics.counts) as ExperimentResult['counts'],
        experiment_kinds: (result.experiment_kinds ?? metrics.experiment_kinds) as ExperimentResult['experiment_kinds'],
        evidence_kind_notes: (result.evidence_kind_notes ?? metrics.evidence_kind_notes) as ExperimentResult['evidence_kind_notes'],
        paired_summary: result.paired_summary ?? (metrics.paired_summary as ExperimentResult['paired_summary']),
        service_target: result.service_target ?? (metrics.service_target as ExperimentResult['service_target']),
        base_k: typeof metrics.base_k === 'number' ? metrics.base_k : undefined,
        base_network: metrics.base_network as ExperimentResult['base_network'],
        stability,
        runId: job.run_id,
        jobId: job.job_id,
      };
    },

    async runBenchmark(req: BenchmarkRunRequest, onProgress?: ProgressFn): Promise<WithRun<BenchmarkResult>> {
      const { job, detail } = await runJob('/benchmark-runs', { ...req }, onProgress);
      const result = await artifactJson<BenchmarkResult>(detail, 'benchmark.json');
      return { ...result, runId: job.run_id, jobId: job.job_id };
    },

    async exportRuns(req: ExportRequest): Promise<ExportArtifact> {
      const exported = await request<ExportResponse>('/exports', {
        method: 'POST',
        body: JSON.stringify(req),
      });
      const res = await rawRequest(`/artifacts/${exported.artifact_id}`);
      const blob = await res.blob();
      return {
        filename: exported.filename,
        bytes: exported.bytes,
        mime: blob.type || 'application/zip',
        blob,
        artifact_id: exported.artifact_id,
        sha256: exported.sha256,
        mock: false,
        warnings: Array.isArray(exported.warnings) ? exported.warnings : [],
        run_ids: exported.run_ids,
        file_count: exported.file_count,
        manifest_version: exported.manifest_version ?? null,
        package_type: exported.package_type ?? null,
        recompute_capable: typeof exported.recompute_capable === 'boolean' ? exported.recompute_capable : null,
        missing_for_recompute: Array.isArray(exported.missing_for_recompute) ? exported.missing_for_recompute : [],
        report_only_runs: Array.isArray(exported.report_only_runs) ? exported.report_only_runs : [],
      };
    },

    cancelJob: (jobId: string) =>
      request<JobResponse>(`/jobs/${jobId}/cancel`, { method: 'POST' }),

    listRuns: (query?: ListRunsQuery) => {
      const params = new URLSearchParams();
      if (query?.kind) params.set('kind', query.kind);
      if (query?.status) params.set('status', query.status);
      if (query?.scenarioId) params.set('scenario_id', query.scenarioId);
      if (query?.caseId) params.set('case_id', query.caseId);
      params.set('limit', String(query?.limit ?? 50));
      params.set('offset', String(query?.offset ?? 0));
      return request<RunListResponse>(`/runs?${params.toString()}`);
    },

    getRun: (runId: string) => request<RunDetail>(`/runs/${runId}`),

    async restoreRun(runId: string): Promise<RestoredRun> {
      const detail = await request<RunDetail>(`/runs/${runId}`);
      const kind = detail.run.kind;
      const base: RestoredRun = {
        runId,
        kind,
        scenarioId: detail.run.scenario_id,
        detail,
        parentRunIds: (detail.run.parent_runs ?? []).filter(looksLikeRunId),
      };
      const ref = { runId, jobId: detail.job_id ?? undefined };
      switch (kind) {
        case 'network':
          base.network = { ...(await artifactJson<NetworkResult>(detail, 'network.json')), ...ref };
          break;
        case 'siting':
          base.solution = { ...(await artifactJson<Solution>(detail, 'solution.json')), ...ref };
          break;
        case 'decision':
          base.decision = { ...(await artifactJson<DecisionResult>(detail, 'decision.json')), ...ref };
          break;
        case 'task_set':
          base.taskSet = { ...(await artifactJson<TaskSet>(detail, 'task_set.json')), ...ref };
          break;
        case 'simulation': {
          const summary = await artifactJson<SimulationResult>(detail, 'simulation.json');
          const [events, taskStatesText] = await Promise.all([
            fetchAllEvents(runId),
            artifactText(detail, 'task_states.jsonl'),
          ]);
          base.simulation = {
            ...summary,
            events,
            task_states: parseJsonl<Task>(taskStatesText),
            ...ref,
          };
          break;
        }
        case 'benchmark':
          base.benchmark = { ...(await artifactJson<BenchmarkResult>(detail, 'benchmark.json')), ...ref };
          break;
        case 'experiment': {
          const result = await artifactJson<ExperimentResult>(detail, 'experiment.json');
          const metrics = (detail.metrics ?? {}) as Record<string, unknown>;
          const stability = (result.stability ?? metrics.stability) as ExperimentStability | undefined;
          base.experiment = {
            ...result,
            row_count: typeof metrics.row_count === 'number' ? metrics.row_count : result.rows.length,
            ok_count: typeof metrics.ok_count === 'number' ? metrics.ok_count : undefined,
            failed_count: typeof metrics.failed_count === 'number' ? metrics.failed_count : undefined,
            base_k: typeof metrics.base_k === 'number' ? metrics.base_k : undefined,
            base_network: metrics.base_network as ExperimentResult['base_network'],
            stability,
            ...ref,
          };
          break;
        }
        default:
          break;
      }
      return base;
    },

    getScenario: (scenarioId: string) => request<ScenarioDetail>(`/scenarios/${encodeURIComponent(scenarioId)}`),

    getScreening: (scenarioId: string) =>
      request<ScreeningReport>(`/scenarios/${encodeURIComponent(scenarioId)}/screening`),

    async getDisplayManifest(caseId: string): Promise<DisplayManifest> {
      const manifest = await request<DisplayManifest>(`/cases/${encodeURIComponent(caseId)}/display/manifest`);
      if (!manifest || !Array.isArray(manifest.tiles)) {
        throw new ApiError(404, {
          code: 'DISPLAY_ASSET_NOT_BUILT',
          message: '显示资产 manifest 无效（缺少 tiles 列表）',
          details: { case_id: caseId },
          retryable: false,
        });
      }
      return manifest;
    },

    async getDisplayTile(caseId: string, tileId: string): Promise<DisplayTile> {
      if (!/^[A-Za-z0-9_-]+$/.test(tileId)) {
        throw new ApiError(400, {
          code: 'VALIDATION_ERROR',
          message: `非法 tile_id：${tileId}`,
          details: {},
          retryable: false,
        });
      }
      const key = `${caseId}::${tileId}`;
      const hit = tileCache.get(key);
      if (hit) {
        // LRU：命中后刷新顺序
        tileCache.delete(key);
        tileCache.set(key, hit);
        return hit;
      }
      const p = request<DisplayTile>(
        `/cases/${encodeURIComponent(caseId)}/display/tiles/${encodeURIComponent(tileId)}`,
      ).catch((e) => {
        tileCache.delete(key);
        throw e;
      });
      tileCache.set(key, p);
      if (tileCache.size > TILE_CACHE_MAX) {
        const oldest = tileCache.keys().next().value;
        if (oldest) tileCache.delete(oldest);
      }
      return p;
    },
  };
}

export type { WeatherLayer };
