/**
 * MOCK 后端实现：与 src/api/client.ts 的 HTTP 实现实现同一个 Backend 接口。
 * 全部返回值为 MOCK（界面必须显示 “MOCK 数据 · 未接后端” 徽标）。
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
  LayerSummary,
  NetworkResult,
  NetworkRunRequest,
  Receiver,
  RoofFace,
  RunDetail,
  RunListResponse,
  Scenario,
  SimulationResult,
  SimulationRunRequest,
  Site,
  SitingRunRequest,
  Solution,
  TaskSet,
  TaskSetRequest,
} from '../types/contract';
import type {
  Backend,
  ExportArtifact,
  ListRunsQuery,
  ProgressFn,
  RestoredRun,
  ScenarioCreateRequestExt,
} from '../api/backend';
import { AMAZON_BENCHMARK, BUILDINGS, CASE_BUNDLE, CELLS, SOURCE_MANIFESTS } from './fixtures';
import {
  DEFAULT_PARAMS,
  type MockNetworkBundle,
  type MockParams,
  cloneParams,
  deriveAddOne,
  deriveForceSite,
  deriveNetwork,
  deriveOutage,
  deriveSimulation,
  deriveTaskSet,
  mockSites,
  solveSiting,
} from './derive';
import { buildMockEvidence, type MockEvidence } from './evidence';
import { runMockExperiments } from './experiments';
import { fnv1a } from '../geo/geometry';

interface ScenarioRecord {
  scenario: Scenario;
  params: MockParams;
}

export function createMockBackend(): Backend {
  const scenarios = new Map<string, ScenarioRecord>();
  const networks = new Map<string, MockNetworkBundle>();
  const solutions = new Map<string, { solution: Solution; bundle: MockNetworkBundle }>();
  const taskSets = new Map<string, { taskSet: TaskSet; bundle: MockNetworkBundle }>();
  const simulations = new Map<string, SimulationResult>();
  const evidence: MockEvidence = buildMockEvidence();

  const paramsFromRequest = (req: ScenarioCreateRequestExt): MockParams => {
    const p = cloneParams(DEFAULT_PARAMS);
    p.route = { ...req.route_config };
    p.aircraft = { ...req.aircraft_config };
    p.goods = { ...req.goods_config };
    p.weather = { ...req.weather_snapshot };
    p.siting = { ...req.siting_config };
    p.simulation = { ...req.simulation_config };
    p.seed = req.seed;
    if (typeof req.service_window_s === 'number') p.serviceWindowS = req.service_window_s;
    return p;
  };

  return {
    kind: 'mock',
    mockEvidence: evidence,

    async health(): Promise<HealthResponse> {
      return {
        version: 'mock-0.1.0',
        schema_version: CASE_BUNDLE.schema_version,
        case_bundles: [CASE_BUNDLE.case_id, AMAZON_BENCHMARK.case_id],
        database_ready: false,
        dependencies: {
          backend: 'MOCK（未接后端）',
          deck_gl: 'local',
          echarts: 'local',
        },
      };
    },

    async listCases(): Promise<CaseSummary[]> {
      return [
        {
          case_id: CASE_BUNDLE.case_id,
          case_type: CASE_BUNDLE.case_type,
          schema_version: CASE_BUNDLE.schema_version,
          capabilities: CASE_BUNDLE.capabilities,
          quality_summary: CASE_BUNDLE.quality_summary,
          bundle_hash: CASE_BUNDLE.bundle_hash,
          data_identity: '真实城市数据 + 合成需求',
        },
        {
          case_id: AMAZON_BENCHMARK.case_id,
          case_type: 'amazon_validation',
          schema_version: CASE_BUNDLE.schema_version,
          capabilities: ['business_validation'],
          quality_summary: {
            building_count: 0,
            rejected_building_count: 0,
            roof_face_count: 0,
            site_candidate_count: 0,
            demand_cell_count: 0,
            unknown_population_cell_count: 0,
            no_receiver_cell_count: 0,
            missing_height_count: 0,
            duplicate_feature_count: 0,
            partial: false,
            warnings: ['Amazon 验证集不包含 RD 区界、DemandCell 或 Receiver。'],
          },
          bundle_hash: `mock-amazon-${AMAZON_BENCHMARK.route_count}`,
          data_identity: '真实业务数据（Amazon 13 条路线），不是 Delft 订单',
        },
      ];
    },

    async getCaseBundle(): Promise<CaseBundle> {
      return CASE_BUNDLE;
    },

    async listLayers(): Promise<LayerSummary[]> {
      return [
        { layer: 'manifest', bytes: 0, sha256: 'mock', media_type: 'application/json' },
        { layer: 'quality', bytes: 0, sha256: 'mock', media_type: 'application/json' },
        { layer: 'buildings', bytes: 0, sha256: 'mock', media_type: 'application/geo+json' },
        { layer: 'demand_cells', bytes: 0, sha256: 'mock', media_type: 'application/geo+json' },
        { layer: 'weather', bytes: 0, sha256: 'mock', media_type: 'application/json' },
      ];
    },

    async getLayerText(): Promise<string> {
      return JSON.stringify({ _mock: true, note: 'MOCK 后端不提供图层文件；真实图层由 GET /cases/{id}/layers/{layer} 提供。' });
    },

    async prepareCase(req): Promise<JobResponse> {
      return {
        job_id: `job-mock-prepare-${fnv1a(`${req.case_id}|${req.refresh}`)}`,
        run_id: `run-mock-prepare-${fnv1a(req.case_id)}`,
        kind: 'prepare',
        status: 'succeeded',
        progress: 1,
        error: null,
        created_at: '2026-12-14T00:00:00Z',
        finished_at: '2026-12-14T00:00:00Z',
      };
    },

    async getBuildings(): Promise<Building[]> {
      return BUILDINGS;
    },

    async getRoofFaces(): Promise<RoofFace[]> {
      // 夹具不含屋顶面多边形（evidence 只提供候选数值属性），如实返回空并由界面说明。
      return [];
    },

    async getSites(): Promise<Site[]> {
      return mockSites();
    },

    async getCells(): Promise<DemandCell[]> {
      return CELLS;
    },

    async getReceivers(): Promise<Receiver[]> {
      return deriveNetwork(cloneParams(DEFAULT_PARAMS)).receivers;
    },

    async createScenario(req: ScenarioCreateRequestExt): Promise<Scenario> {
      const params = paramsFromRequest(req);
      const configHash = `mock-cfg-${fnv1a(JSON.stringify(params))}`;
      const scenario: Scenario = {
        scenario_id: `scenario-mock-${configHash}`,
        case_hash: CASE_BUNDLE.bundle_hash,
        candidate_set_hash: `mock-cand-${CASE_BUNDLE.quality_summary.site_candidate_count}`,
        receiver_map_hash: `mock-rcv-${configHash}`,
        route_config: params.route,
        aircraft_config: params.aircraft,
        goods_config: params.goods,
        weather_snapshot: params.weather,
        siting_config: params.siting,
        simulation_config: params.simulation,
        seed: params.seed,
        config_hash: configHash,
        planning_sla_s: req.service_window_s ?? null,
        receiver_facility_assumption: null,
      };
      scenarios.set(scenario.scenario_id, { scenario, params });
      return scenario;
    },

    async runNetwork(req: NetworkRunRequest, _onProgress?: ProgressFn): Promise<NetworkResult> {
      const rec = scenarios.get(req.scenario_id);
      const params = rec ? rec.params : cloneParams(DEFAULT_PARAMS);
      const bundle = deriveNetwork(params);
      bundle.network.scenario_id = req.scenario_id;
      networks.set(bundle.network.network_id, bundle);
      return bundle.network;
    },

    async runSiting(req: SitingRunRequest, _onProgress?: ProgressFn): Promise<Solution> {
      const bundle = networks.get(req.network_run_id);
      if (!bundle) throw new Error(`未找到网络 ${req.network_run_id}（MOCK：先运行网络计算）`);
      if (bundle.params.siting.capacity_enabled) {
        // MOCK 不实现容量版（真实后端已支持容量版 MILP 与启发式基线/决策）：明确拒绝，由界面原样提示。
        throw new Error(
          'UNSUPPORTED_CAPABILITY: MOCK 后端未实现容量约束选址；请接真实后端（VITE_USE_MOCK=false）。',
        );
      }
      const solution = solveSiting(bundle, req.algorithm, req.k);
      solutions.set(solution.solution_id, { solution, bundle });
      return solution;
    },

    async runDecision(req: DecisionRunRequest, _onProgress?: ProgressFn): Promise<DecisionResult> {
      const parent = solutions.get(req.parent_solution_id);
      if (!parent) throw new Error(`未找到父方案 ${req.parent_solution_id}（MOCK）`);
      let result: DecisionResult;
      if (req.kind === 'add_one') {
        result = deriveAddOne(parent.bundle, parent.solution);
      } else if (req.kind === 'force_site') {
        if (!req.site_id) throw new Error('force_site 需要 site_id');
        result = deriveForceSite(parent.bundle, parent.solution, req.site_id);
      } else {
        if (!req.site_id) throw new Error('outage 需要 site_id');
        result = deriveOutage(parent.bundle, parent.solution, req.site_id);
      }
      solutions.set(result.solution.solution_id, { solution: result.solution, bundle: parent.bundle });
      return result;
    },

    async createTaskSet(req: TaskSetRequest, _onProgress?: ProgressFn): Promise<TaskSet> {
      const rec = scenarios.get(req.scenario_id);
      const params = rec ? rec.params : cloneParams(DEFAULT_PARAMS);
      const bundle = deriveNetwork(params);
      const taskSet = deriveTaskSet(bundle, req.orders_per_100_residents_per_day, req.seed);
      taskSet.scenario_id = req.scenario_id;
      taskSets.set(taskSet.task_set_id, { taskSet, bundle });
      return taskSet;
    },

    async runSimulation(req: SimulationRunRequest, _onProgress?: ProgressFn): Promise<SimulationResult> {
      const sol = solutions.get(req.solution_id);
      const ts = taskSets.get(req.task_set_id);
      if (!sol) throw new Error(`未找到方案 ${req.solution_id}（MOCK）`);
      if (!ts) throw new Error(`未找到任务集 ${req.task_set_id}（MOCK）`);
      const result = deriveSimulation(sol.bundle, sol.solution, ts.taskSet, req.simulation_config);
      simulations.set(result.result_id, result);
      return result;
    },

    async runExperiments(
      req: ExperimentRunRequest,
      onProgress?: ProgressFn,
    ): Promise<ExperimentResult> {
      const rec = scenarios.get(req.scenario_id);
      const params = rec ? rec.params : cloneParams(DEFAULT_PARAMS);
      return runMockExperiments(params, req, (done, total, label) =>
        onProgress?.({
          jobId: 'job-mock-experiment',
          runId: 'run-mock-experiment',
          kind: 'experiment',
          status: 'running',
          progress: total > 0 ? done / total : 0,
          stage: label,
          message: `${done}/${total}`,
        }),
      );
    },

    async runBenchmark(_req: BenchmarkRunRequest, _onProgress?: ProgressFn): Promise<BenchmarkResult> {
      return AMAZON_BENCHMARK;
    },

    async exportRuns(req: ExportRequest): Promise<ExportArtifact> {
      const payload = {
        _warning: 'MOCK 导出包：数据来自 src/mocks，未接后端，不得作为正式结果。',
        exported_at: '2026-12-14T00:00:00Z',
        run_ids: req.run_ids,
        case_bundle: CASE_BUNDLE,
        source_manifests: SOURCE_MANIFESTS,
        mock_note: '正式导出由后端 POST /exports 生成不可变运行包（含参数、hash、候选、航线、事件、指标、失败原因、许可与 HTML 摘要）。',
      };
      const text = JSON.stringify(payload, null, 2);
      const blob = new Blob([text], { type: 'application/json' });
      return {
        filename: `lowair-mock-export-${fnv1a(text)}.json`,
        bytes: blob.size,
        mime: 'application/json',
        blob,
        artifact_id: null,
        sha256: null,
        mock: true,
        warnings: ['MOCK 导出：内容来自前端夹具与派生数据，不是后端不可变运行包。'],
      };
    },

    async cancelJob(jobId: string): Promise<JobResponse> {
      return {
        job_id: jobId,
        run_id: 'run-mock',
        kind: 'network',
        status: 'cancelled',
        progress: 0,
        error: null,
        created_at: '2026-12-14T00:00:00Z',
        finished_at: '2026-12-14T00:00:00Z',
      };
    },

    async listRuns(_query?: ListRunsQuery): Promise<RunListResponse> {
      return { items: [], total: 0, limit: 50, offset: 0 };
    },

    async getRun(runId: string): Promise<RunDetail> {
      throw new Error(`MOCK 后端没有运行记录：${runId}（真实后端为 GET /runs/{id}）`);
    },

    async restoreRun(runId: string): Promise<RestoredRun> {
      throw new Error(`MOCK 后端不支持恢复历史运行：${runId}`);
    },
  };
}
