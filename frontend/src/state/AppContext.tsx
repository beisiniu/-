import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from 'react';
import { getBackend } from '../api';
import { ApiError, newClientRequestId } from '../api/client';
import type { Backend, ExportArtifact, JobProgress, WithRun } from '../api/backend';
import { looksLikeRunId } from '../api/backend';
import type {
  BenchmarkResult,
  Building,
  CaseBundle,
  CaseManifest,
  CaseQualityLayer,
  CaseSummary,
  DecisionKind,
  DecisionResult,
  DemandCell,
  DisplayManifest,
  DisplayTile,
  ExperimentResult,
  ExperimentRunRequest,
  HealthResponse,
  LayerSummary,
  NetworkResult,
  Receiver,
  RoofFace,
  RoutePolicy,
  RunSummary,
  Scenario,
  ScreeningReport,
  SimulationConfig,
  SimulationResult,
  Site,
  SitingAlgorithm,
  Solution,
  TaskSet,
  WeatherLayer,
  WeatherSnapshot,
} from '../types/contract';
import {
  DEFAULT_DRAFT,
  aircraftOf,
  diffDraft,
  goodsOf,
  scenarioToDraft,
  type DraftDiffItem,
  type ScenarioDraft,
} from './draft';
import { USE_MOCK } from '../config';
import { lookupObjectRun, rememberObjectRun } from './runIndex';
import { friendlyError, type FriendlyError } from './format';
import { originFromBbox, type Origin } from '../geo/rd';

export type WorkbenchId = 'A' | 'B' | 'C' | 'D';

/** 实验矩阵的可选参数覆盖（D17 / service_target 服务达标建议网格）。 */
export interface ExperimentRunOptions {
  k_values?: number[];
  demand_multipliers?: number[];
  wind_levels_mps?: number[];
  fleet_values?: number[];
  target_completion_rate?: number | null;
  target_on_time_rate?: number | null;
  max_combos?: number;
}
export type CompactView = 'map' | 'params' | 'results';
export type FlowKey =
  | 'case'
  | 'network'
  | 'solutions'
  | 'tasks'
  | 'simulation'
  | 'outage'
  | 'experiments'
  | 'benchmark'
  | 'export'
  | 'restore';
export type FlowStatus = 'idle' | 'running' | 'done' | 'failed' | 'cancelled';

export interface FlowState {
  status: FlowStatus;
  message?: string | null;
}

export interface Selection {
  buildingId: string | null;
  roofId: string | null;
  cellId: string | null;
  siteId: string | null;
  edgeKey: string | null;
  taskId: string | null;
  droneId: string | null;
  /** 被拒屋面（screening.rejected_faces 的键）。 */
  rejectedKey: string | null;
}

export interface LayerState {
  buildings: boolean;
  sites: boolean;
  receivers: boolean;
  routes: boolean;
  drones: boolean;
  corridor: boolean;
  rejected: boolean;
}

export type CellMode = 'off' | 'population' | 'coverage';
export type BuildingColorMode = 'real' | 'height' | 'quality';

export interface ViewState {
  /** 'top' = 正俯视（正交）；'3d' = 倾斜透视（约 50°）。 */
  mode: 'top' | '3d';
  pitch: number;
  bearing: number;
}

export interface DisplayState {
  status: 'idle' | 'loading' | 'ready' | 'unavailable' | 'error';
  manifest: DisplayManifest | null;
  tiles: Record<string, DisplayTile>;
  tileOrder: string[];
  failedTiles: number;
  error: string | null;
  notice: string | null;
}

export interface ScreeningState {
  status: 'idle' | 'loading' | 'ready' | 'missing' | 'error';
  data: ScreeningReport | null;
  message: string | null;
}

export interface CompareMeta {
  baseScenarioId: string;
  mainPolicy: RoutePolicy;
  comparePolicy: RoutePolicy;
  lambda: number;
}

export interface FocusRequest {
  token: number;
  bbox: [number, number, number, number] | null;
  label?: string;
}

/** 单个算法求解失败（原样保留后端错误，不静默回退）。 */
export interface SolutionFailure {
  code: string;
  message: string;
  detail: FriendlyError['detail'];
}

export interface AppState {
  backend: Backend;
  health: HealthResponse | null;
  healthError: string | null;
  cases: CaseSummary[];
  /** 用户在 A 页选择（尚未加载）的案例。 */
  caseChoice: string;
  loadedCaseId: string | null;
  bundle: CaseBundle | null;
  layersInfo: LayerSummary[];
  manifest: CaseManifest | null;
  quality: CaseQualityLayer | null;
  weatherLayer: WeatherLayer | null;
  buildings: Building[];
  cells: DemandCell[];
  sites: Site[];
  receivers: Receiver[];
  roofFaces: RoofFace[];
  /** 坐标原点（RD + NAP），来自显示 manifest 或案例 bbox 中心。 */
  origin: Origin;
  display: DisplayState;
  screening: ScreeningState;

  draft: ScenarioDraft;
  /** 生成当前冻结场景时所应用的参数快照（draft vs appliedDraft 的差异 = 未应用修改）。 */
  appliedDraft: ScenarioDraft | null;
  scenario: Scenario | null;
  /** 当前场景来源：applied = 本次应用草稿创建；history = 从历史运行恢复的冻结场景。 */
  snapshotOrigin: 'applied' | 'history' | null;
  historyRunId: string | null;

  network: WithRun<NetworkResult> | null;
  compareNetwork: WithRun<NetworkResult> | null;
  compareMeta: CompareMeta | null;
  solutions: Partial<Record<SitingAlgorithm, WithRun<Solution>>>;
  solutionFailures: Partial<Record<SitingAlgorithm, SolutionFailure>>;
  activeAlgorithm: SitingAlgorithm;
  decision: WithRun<DecisionResult> | null;
  decisionKPlusOne: WithRun<Solution> | null;
  taskSet: WithRun<TaskSet> | null;
  simulation: WithRun<SimulationResult> | null;
  outageSimulation: WithRun<SimulationResult> | null;
  experiments: WithRun<ExperimentResult> | null;
  benchmark: WithRun<BenchmarkResult> | null;
  exportInfo: ExportArtifact | null;

  flow: Record<FlowKey, FlowState>;
  selection: Selection;
  layers: LayerState;
  cellMode: CellMode;
  buildingColorMode: BuildingColorMode;
  view: ViewState;
  evidenceMode: boolean;
  drawer: 'evidence' | 'right' | null;
  compactView: CompactView;
  focusRequest: FocusRequest | null;
  /** A 页本地筛选（模型降级/缺高度/有质量标记），只影响显示。 */
  aQualityFilter: 'all' | 'flagged' | 'missing_height' | 'degraded';

  busy: string | null;
  busyFlow: FlowKey | null;
  job: JobProgress | null;
  error: FriendlyError | null;
  notice: string | null;
  activeTab: WorkbenchId;

  runHistory: RunSummary[];
  runHistoryTotal: number;
}

export interface Actions {
  setTab: (t: WorkbenchId) => void;
  setCompactView: (v: CompactView) => void;
  setDraft: (patch: Partial<ScenarioDraft>) => void;
  resetDraft: () => void;
  setSelection: (patch: Partial<Selection>) => void;
  toggleLayer: (k: keyof LayerState) => void;
  setCellMode: (m: CellMode) => void;
  setBuildingColorMode: (m: BuildingColorMode) => void;
  setView: (patch: Partial<ViewState>) => void;
  setEvidenceMode: (v: boolean) => void;
  setDrawer: (d: 'evidence' | 'right' | null) => void;
  setActiveAlgorithm: (a: SitingAlgorithm) => void;
  setCaseChoice: (id: string) => void;
  setAQualityFilter: (f: AppState['aQualityFilter']) => void;
  dismissError: () => void;
  clearNotice: () => void;

  healthCheck: () => Promise<void>;
  loadCase: (caseId?: string) => Promise<void>;
  selectCase: (caseId: string) => void;
  reloadLayers: () => Promise<void>;
  readLocalCache: () => Promise<void>;
  loadDisplayTiles: (centerLocal: [number, number]) => void;
  loadScreening: (scenarioId: string) => Promise<void>;

  computeNetwork: () => Promise<void>;
  computeCompareNetwork: () => Promise<void>;
  solveAll: () => Promise<void>;
  decide: (kind: DecisionKind, siteId: string | null) => Promise<void>;
  buildTasksAndSimulate: () => Promise<void>;
  simulateOutage: (siteId: string) => Promise<void>;
  runExperiments: (experimentIds: string[], options?: ExperimentRunOptions) => Promise<void>;
  runBenchmark: () => Promise<void>;
  exportPackage: () => Promise<void>;
  cancelJob: () => Promise<void>;
  refreshRuns: () => Promise<void>;
  restoreRun: (runId: string) => Promise<void>;
  focusOnBBox: (bbox: [number, number, number, number], label?: string) => void;
  requestFit: () => void;
}

const Ctx = createContext<{ state: AppState; actions: Actions } | null>(null);

const DELFT_CAPABILITY = 'urban_routing';
const DEFAULT_CASE = 'delft_500m_v1';
/** 显示瓦片受控加载：并发 6、首批 8 个瓦片先出图、之后按批刷新（减少重复解码与 deck 重建）。 */
const TILE_CONCURRENCY = 6;
const TILE_FLUSH_FIRST = 8;
const TILE_FLUSH_BATCH = 24;
const TILE_FLUSH_DELAY_FIRST_MS = 120;
const TILE_FLUSH_DELAY_MS = 260;
/** 常驻瓦片预算：500m/1km 全量（37/124）；2km 377 瓦片按视域中心取最近 160 块，平移时按距离淘汰/重载
 * （第二轮验收实测 2km 全量 377 块堆峰约 1.26 GB、GC 后 555 MB，故收敛到 160；见 06 文档）。 */
const TILE_LOAD_BUDGET = 160;

export function displayTileBudget(total: number): number {
  return Math.max(1, Math.min(total, TILE_LOAD_BUDGET));
}

interface TileLoader {
  caseId: string;
  manifest: DisplayManifest;
  budget: number;
  queue: string[];
  inflight: Set<string>;
  buffer: Map<string, DisplayTile>;
  bufferFailures: number;
  lastError: string | null;
  flushTimer: number | null;
  active: number;
  center: [number, number];
  tileCenters: Record<string, [number, number]>;
  knownLoaded: Set<string>;
  targetIds: Set<string> | null;
  failedIds: Set<string>;
  firstFlushDone: boolean;
}

const EMPTY_FLOW: Record<FlowKey, FlowState> = {
  case: { status: 'idle' },
  network: { status: 'idle' },
  solutions: { status: 'idle' },
  tasks: { status: 'idle' },
  simulation: { status: 'idle' },
  outage: { status: 'idle' },
  experiments: { status: 'idle' },
  benchmark: { status: 'idle' },
  export: { status: 'idle' },
  restore: { status: 'idle' },
};

const EMPTY_SELECTION: Selection = {
  buildingId: null,
  roofId: null,
  cellId: null,
  siteId: null,
  edgeKey: null,
  taskId: null,
  droneId: null,
  rejectedKey: null,
};

function restPath(rest: WithRun<Record<string, unknown>> | null | undefined): string | null {
  return rest && typeof rest.runId === 'string' ? rest.runId : null;
}

export function AppProvider({ children }: { children: ReactNode }) {
  const backend = useMemo(() => getBackend(), []);
  const [state, setState] = useState<AppState>(() => ({
    backend,
    health: null,
    healthError: null,
    cases: [],
    caseChoice: DEFAULT_CASE,
    loadedCaseId: null,
    bundle: null,
    layersInfo: [],
    manifest: null,
    quality: null,
    weatherLayer: null,
    buildings: [],
    cells: [],
    sites: [],
    receivers: [],
    roofFaces: [],
    origin: [0, 0, 0],
    display: { status: 'idle', manifest: null, tiles: {}, tileOrder: [], failedTiles: 0, error: null, notice: null },
    screening: { status: 'idle', data: null, message: null },
    draft: DEFAULT_DRAFT,
    appliedDraft: null,
    scenario: null,
    snapshotOrigin: null,
    historyRunId: null,
    network: null,
    compareNetwork: null,
    compareMeta: null,
    solutions: {},
    solutionFailures: {},
    activeAlgorithm: 'milp',
    decision: null,
    decisionKPlusOne: null,
    taskSet: null,
    simulation: null,
    outageSimulation: null,
    experiments: null,
    benchmark: null,
    exportInfo: null,
    flow: EMPTY_FLOW,
    selection: EMPTY_SELECTION,
    layers: { buildings: true, sites: true, receivers: true, routes: true, drones: true, corridor: false, rejected: false },
    cellMode: 'off',
    buildingColorMode: 'real',
    view: { mode: '3d', pitch: 50, bearing: -20 },
    evidenceMode: false,
    drawer: null,
    compactView: 'map',
    focusRequest: null,
    aQualityFilter: 'all',
    busy: null,
    busyFlow: null,
    job: null,
    error: null,
    notice: null,
    activeTab: 'A',
    runHistory: [],
    runHistoryTotal: 0,
  }));

  const stateRef = useRef(state);
  stateRef.current = state;

  const patch = useCallback((p: Partial<AppState>) => setState((s) => ({ ...s, ...p })), []);
  /** 统一异步动作包装：真实阶段 + 失败中文原因 + 不吞错。 */
  const runFlow = useCallback(
    async (key: FlowKey, label: string, fn: () => Promise<void>, failTitle?: string) => {
      setState((s) => ({
        ...s,
        busy: label,
        busyFlow: key,
        error: null,
        flow: { ...s.flow, [key]: { status: 'running', message: label } },
      }));
      try {
        await fn();
        setState((s) => ({
          ...s,
          flow: {
            ...s.flow,
            [key]: { status: 'done', message: s.flow[key]?.message ?? null },
          },
        }));
      } catch (e) {
        const fe = friendlyError(e, failTitle ?? '操作失败');
        const cancelled = fe.detail?.code === 'CLIENT_CANCELLED';
        setState((s) => ({
          ...s,
          error: fe,
          flow: { ...s.flow, [key]: { status: cancelled ? 'cancelled' : 'failed', message: fe.reason } },
        }));
      } finally {
        setState((s) => ({ ...s, busy: null, busyFlow: null, job: null }));
      }
    },
    [],
  );

  /** 作业尚未创建时用户已点取消：作业 id 一到就调用取消（不丢失取消意图）。 */
  const cancelPending = useRef(false);
  const progress = useCallback(
    (job: JobProgress) => {
      setState((s) => ({ ...s, job }));
      if (cancelPending.current && job.jobId) {
        cancelPending.current = false;
        void backend.cancelJob(job.jobId).catch(() => {
          /* 取消失败由轮询结果体现 */
        });
      }
    },
    [backend],
  );

  // ------------------------------------------------------------ 健康检查与案例列表
  const healthCheck = useCallback(async () => {
    try {
      const [health, cases] = await Promise.all([backend.health(), backend.listCases()]);
      setState((s) => ({ ...s, health, healthError: null, cases }));
    } catch (e) {
      const fe = friendlyError(e, '无法连接本地后端');
      setState((s) => ({
        ...s,
        healthError: `${fe.title}：${fe.reason}`,
        error: s.error ?? fe,
      }));
    }
  }, [backend]);

  useEffect(() => {
    void healthCheck();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // ------------------------------------------------------------ 显示瓦片（受控并发 + 视域中心优先 + 分批刷新）
  const tileLoaderRef = useRef<TileLoader | null>(null);

  const loadDisplayTiles = useCallback(
    (centerLocal: [number, number]) => {
      const s = stateRef.current;
      const manifest = s.display.manifest;
      const caseId = s.loadedCaseId;
      if (!manifest || !caseId || !backend.getDisplayTile) return;
      if (s.display.status !== 'ready') return;
      const total = manifest.tiles.length;
      if (total === 0) return;
      const [ox, oy] = s.origin;
      const budget = displayTileBudget(total);

      // 预计算各瓦片中心（局部米）；优先距视域中心最近，平移到新区域时重排队列。
      const tileCenters: Record<string, [number, number]> = {};
      for (const t of manifest.tiles) {
        const b = t.bounds_rd_nap;
        let cx = 0;
        let cy = 0;
        if (Array.isArray(b) && b.length >= 4) {
          if (b.length >= 6) {
            cx = (b[0] + b[3]) / 2 - ox;
            cy = (b[1] + b[4]) / 2 - oy;
          } else {
            cx = (b[0] + b[2]) / 2 - ox;
            cy = (b[1] + b[3]) / 2 - oy;
          }
        }
        tileCenters[t.tile_id] = [cx, cy];
      }
      const distOf = (id: string, center: [number, number]) => {
        const c = tileCenters[id];
        return c ? Math.hypot(c[0] - center[0], c[1] - center[1]) : 0;
      };

      let loader = tileLoaderRef.current;
      if (!loader || loader.caseId !== caseId || loader.manifest !== manifest) {
        if (loader?.flushTimer !== null && loader?.flushTimer !== undefined) window.clearTimeout(loader.flushTimer);
        loader = {
          caseId,
          manifest,
          budget,
          queue: [],
          inflight: new Set<string>(),
          buffer: new Map<string, DisplayTile>(),
          bufferFailures: 0,
          lastError: null,
          flushTimer: null,
          active: 0,
          center: centerLocal,
          tileCenters,
          knownLoaded: new Set<string>(Object.keys(s.display.tiles)),
          targetIds: null,
          failedIds: new Set<string>(),
          firstFlushDone: false,
        };
        tileLoaderRef.current = loader;
      }
      const L: TileLoader = loader;
      L.center = centerLocal;
      L.budget = budget;
      L.tileCenters = tileCenters;

      const sortedIds = manifest.tiles.map((t) => t.tile_id).sort((a, b) => distOf(a, L.center) - distOf(b, L.center));
      const targetIds = sortedIds.slice(0, budget);
      L.targetIds = targetIds.length < total ? new Set(targetIds) : null;

      // 只保留目标集合内尚未加载/请求/缓冲的瓦片；已有 inflight 请求若已不在目标集合，返回时会丢弃。
      L.queue = targetIds.filter(
        (id) => !L.knownLoaded.has(id) && !L.inflight.has(id) && !L.buffer.has(id) && !L.failedIds.has(id),
      );

      const flush = () => {
        if (tileLoaderRef.current !== L) return;
        if (L.flushTimer !== null) {
          window.clearTimeout(L.flushTimer);
          L.flushTimer = null;
        }
        if (L.buffer.size === 0 && L.bufferFailures === 0) return;
        const batch = new Map(L.buffer);
        const failures = L.bufferFailures;
        const lastError = L.lastError;
        L.buffer.clear();
        L.bufferFailures = 0;
        L.lastError = null;
        const batchIds = [...batch.keys()];
        for (const id of batchIds) L.knownLoaded.add(id);

        setState((prev) => {
          if (prev.loadedCaseId !== caseId || prev.display.manifest !== manifest) return prev;
          const tiles = { ...prev.display.tiles };
          let order = prev.display.tileOrder.filter((id) => !batch.has(id));
          for (const id of batchIds) {
            const tile = batch.get(id);
            if (tile) {
              tiles[id] = tile;
              order.push(id);
            }
          }
          // 超过预算时优先淘汰远离当前视域中心的瓦片（小案例预算=全量，不触发淘汰）。
          if (order.length > L.budget) {
            const evict = new Set<string>();
            const outside = order
              .filter((id) => !L.targetIds || !L.targetIds.has(id))
              .sort((a, b) => distOf(b, L.center) - distOf(a, L.center));
            for (const id of outside) {
              if (order.length - evict.size <= L.budget) break;
              evict.add(id);
            }
            if (order.length - evict.size > L.budget) {
              const rest = order
                .filter((id) => !evict.has(id))
                .sort((a, b) => distOf(b, L.center) - distOf(a, L.center));
              for (const id of rest) {
                if (order.length - evict.size <= L.budget) break;
                evict.add(id);
              }
            }
            if (evict.size > 0) {
              for (const id of evict) {
                delete tiles[id];
                L.knownLoaded.delete(id);
              }
              order = order.filter((id) => !evict.has(id));
            }
          }
          const nextDisplay: DisplayState = { ...prev.display, tiles, tileOrder: order };
          if (failures > 0) {
            nextDisplay.failedTiles = nextDisplay.failedTiles + failures;
            const exhausted =
              order.length === 0 && nextDisplay.failedTiles >= Math.min(3, Math.max(1, manifest.tiles.length));
            if (exhausted) {
              nextDisplay.status = 'error';
              nextDisplay.error = `显示瓦片加载失败：${lastError ?? '未知错误'}`;
              nextDisplay.notice = '显示瓦片加载失败，已退回简化挤出（非真实表面）';
            }
          }
          return { ...prev, display: nextDisplay };
        });
        L.firstFlushDone = true;
      };

      const pump = () => {
        if (tileLoaderRef.current !== L) return;
        while (L.active < TILE_CONCURRENCY && L.queue.length > 0) {
          const tileId = L.queue.shift() as string;
          if (L.knownLoaded.has(tileId) || L.inflight.has(tileId) || L.buffer.has(tileId)) continue;
          L.inflight.add(tileId);
          L.active++;
          backend
            .getDisplayTile!(caseId, tileId)
            .then((tile) => {
              if (tileLoaderRef.current !== L) return;
              L.inflight.delete(tileId);
              L.active--;
              if (L.targetIds && !L.targetIds.has(tileId)) {
                // 用户已平移到新视域，旧视域请求结果直接丢弃（不占预算）。
                pump();
                return;
              }
              L.buffer.set(tileId, tile);
              const threshold = L.firstFlushDone ? TILE_FLUSH_BATCH : TILE_FLUSH_FIRST;
              if (L.buffer.size >= threshold || (L.active === 0 && L.queue.length === 0)) {
                flush();
              } else if (L.flushTimer === null) {
                const delay = L.firstFlushDone ? TILE_FLUSH_DELAY_MS : TILE_FLUSH_DELAY_FIRST_MS;
                L.flushTimer = window.setTimeout(() => {
                  L.flushTimer = null;
                  flush();
                }, delay);
              }
              pump();
            })
            .catch((e) => {
              if (tileLoaderRef.current !== L) return;
              L.inflight.delete(tileId);
              L.active--;
              L.failedIds.add(tileId);
              L.bufferFailures += 1;
              L.lastError = e instanceof Error ? e.message : String(e);
              if (L.active === 0 && L.queue.length === 0) {
                flush();
              } else if (L.flushTimer === null) {
                L.flushTimer = window.setTimeout(() => {
                  L.flushTimer = null;
                  flush();
                }, 120);
              }
              pump();
            });
        }
      };

      pump();
    },
    [backend],
  );

  // ------------------------------------------------------------ 筛选报告
  const loadScreening = useCallback(
    async (scenarioId: string) => {
      setState((s) => ({ ...s, screening: { status: 'loading', data: null, message: null } }));
      if (!backend.getScreening) {
        setState((s) => ({
          ...s,
          screening: {
            status: 'missing',
            data: null,
            message: '当前后端实现未提供 GET /scenarios/{id}/screening 接口（筛选报告不可用）；需按冻结 D2 接入后查看漏斗与逐点拒绝原因。',
          },
        }));
        return;
      }
      try {
        const data = await backend.getScreening(scenarioId);
        setState((s) => ({ ...s, screening: { status: 'ready', data, message: null } }));
      } catch (e) {
        const msg =
          e instanceof ApiError
            ? `${e.code}: ${e.message}`
            : e instanceof Error
              ? e.message
              : String(e);
        const is404 = e instanceof ApiError && e.status === 404;
        setState((s) => ({
          ...s,
          screening: {
            status: is404 ? 'missing' : 'error',
            data: null,
            message: is404
              ? `该场景没有筛选报告（旧场景或未写入 screening.json，需重建场景）：${msg}`
              : `筛选报告读取失败：${msg}`,
          },
        }));
      }
    },
    [backend],
  );

  // ------------------------------------------------------------ 案例加载
  const loadCase = useCallback(
    async (caseIdArg?: string) => {
      const caseId = caseIdArg ?? stateRef.current.caseChoice ?? DEFAULT_CASE;
      // 切换/重新加载案例前停止旧瓦片队列与定时刷新，避免旧案例结果写入新会话。
      const oldLoader = tileLoaderRef.current;
      if (oldLoader?.flushTimer !== null && oldLoader?.flushTimer !== undefined) window.clearTimeout(oldLoader.flushTimer);
      tileLoaderRef.current = null;
      await runFlow(
        'case',
        '加载内置案例…',
        async () => {
          const [health, cases] = await Promise.all([backend.health(), backend.listCases()]);
          const urbanCases = cases.filter((c) => c.capabilities.includes(DELFT_CAPABILITY));
          const target =
            urbanCases.find((c) => c.case_id === caseId) ?? urbanCases.find((c) => c.case_id === DEFAULT_CASE) ?? urbanCases[0] ?? null;
          if (!target) {
            throw new ApiError(404, {
              code: 'NOT_FOUND',
              message: '后端没有可用的 Delft 城市案例包（GET /cases 无 urban_routing 案例）',
              details: {},
              retryable: false,
            });
          }
          const cid = target.case_id;
          const [bundle, layersInfo, buildings, cells, sites, receivers, roofFaces] = await Promise.all([
            backend.getCaseBundle(cid),
            backend.listLayers(cid),
            backend.getBuildings(cid),
            backend.getCells(cid),
            backend.getSites(cid),
            backend.getReceivers(cid),
            backend.getRoofFaces(cid),
          ]);
          const layerNames = layersInfo.map((l) => l.layer);
          const [manifestText, qualityText, weatherText] = await Promise.all([
            layerNames.includes('manifest') ? backend.getLayerText(cid, 'manifest') : Promise.resolve(null),
            layerNames.includes('quality') ? backend.getLayerText(cid, 'quality') : Promise.resolve(null),
            layerNames.includes('weather') ? backend.getLayerText(cid, 'weather') : Promise.resolve(null),
          ]);
          const manifest = manifestText ? (JSON.parse(manifestText) as CaseManifest) : null;
          const quality = qualityText ? (JSON.parse(qualityText) as CaseQualityLayer) : null;
          const weatherLayer = weatherText ? (JSON.parse(weatherText) as WeatherLayer) : null;

          // D14 显示资产 manifest（可缺省 → 明确降级为简化挤出）
          let display: DisplayState = {
            status: 'unavailable',
            manifest: null,
            tiles: {},
            tileOrder: [],
            failedTiles: 0,
            error: null,
            notice: null,
          };
          let origin: Origin = originFromBbox(bundle.bbox_rd);
          if (backend.getDisplayManifest) {
            try {
              const dm = await backend.getDisplayManifest(cid);
              if (Array.isArray(dm.origin_rd_nap) && dm.origin_rd_nap.length === 3) {
                origin = [dm.origin_rd_nap[0], dm.origin_rd_nap[1], dm.origin_rd_nap[2]];
              }
              display = {
                status: 'ready',
                manifest: dm,
                tiles: {},
                tileOrder: [],
                failedTiles: 0,
                error: null,
                notice: null,
              };
            } catch (e) {
              const code = e instanceof ApiError ? e.code : '';
              const msg = e instanceof Error ? e.message : String(e);
              display = {
                status: 'unavailable',
                manifest: null,
                tiles: {},
                tileOrder: [],
                failedTiles: 0,
                error: msg,
                notice:
                  code === 'DISPLAY_ASSET_NOT_BUILT'
                    ? '显示资产未构建（DISPLAY_ASSET_NOT_BUILT）：真实 LoD2.2 表面不可用，当前使用“简化挤出（未构建显示资产）”'
                    : `显示资产接口不可用（${code || msg}）：当前使用“简化挤出（未构建显示资产）”`,
              };
            }
          } else {
            display.notice = '当前数据源未提供显示资产接口：使用“简化挤出（未构建显示资产）”';
          }

          const prev = stateRef.current;
          const observedWind = weatherLayer?.snapshot.wind_speed_mps ?? null;
          const baseDraft: ScenarioDraft = {
            ...DEFAULT_DRAFT,
            aircraftTemplateId: prev.draft.aircraftTemplateId,
            referenceGoodsId: prev.draft.referenceGoodsId,
          };
          const nextDraft: ScenarioDraft = {
            ...baseDraft,
            windSpeedMps: observedWind !== null ? observedWind : baseDraft.windSpeedMps,
          };
          setState((s) => ({
            ...s,
            health,
            healthError: null,
            cases,
            caseChoice: cid,
            loadedCaseId: cid,
            bundle,
            layersInfo,
            manifest,
            quality,
            weatherLayer,
            buildings,
            cells,
            sites,
            receivers,
            roofFaces,
            origin,
            display,
            screening: { status: 'idle', data: null, message: null },
            draft: nextDraft,
            appliedDraft: null,
            scenario: null,
            snapshotOrigin: null,
            historyRunId: null,
            network: null,
            compareNetwork: null,
            compareMeta: null,
            solutions: {},
            solutionFailures: {},
            activeAlgorithm: 'milp',
            decision: null,
            decisionKPlusOne: null,
            taskSet: null,
            simulation: null,
            outageSimulation: null,
            experiments: null,
            exportInfo: null,
            selection: EMPTY_SELECTION,
            layers: { ...s.layers, rejected: false },
            cellMode: 'off',
            buildingColorMode: 'real',
            aQualityFilter: 'all',
            compactView: s.activeTab === 'D' ? s.compactView : 'map',
            flow: { ...s.flow, case: { status: 'done' } },
            notice: `已加载案例 ${bundle.case_id}（${buildings.length} 栋建筑，${cells.length} 个需求格，${layersInfo.length} 个已登记图层）。${
              display.status === 'ready' ? '真实 LoD2.2 显示资产可用。' : '显示资产未构建：使用简化挤出。'
            }`,
          }));
        },
        '加载案例失败',
      );
    },
    [backend, runFlow],
  );

  const selectCase = useCallback(
    (caseId: string) => {
      const s = stateRef.current;
      if (s.loadedCaseId) {
        if (caseId !== s.loadedCaseId) void loadCase(caseId);
      } else {
        patch({ caseChoice: caseId });
      }
    },
    [loadCase, patch],
  );

  const reloadLayers = useCallback(async () => {
    const cid = stateRef.current.loadedCaseId;
    if (!cid) return;
    await runFlow('case', '重新登记图层…', async () => {
      const layersInfo = await backend.listLayers(cid);
      patch({ layersInfo, notice: `已重新读取图层登记：${layersInfo.length} 个图层。` });
    });
  }, [backend, patch, runFlow]);

  const readLocalCache = useCallback(async () => {
    const s = stateRef.current;
    const cid = s.loadedCaseId ?? s.caseChoice ?? DEFAULT_CASE;
    await runFlow('case', '读取本地缓存并登记（不联网）…', async () => {
      const job = await backend.prepareCase({
        client_request_id: newClientRequestId('prep'),
        case_id: cid,
        refresh: false,
        proxy: null,
        max_pages: 200,
        max_bytes: 400000000,
      });
      patch({
        notice: `本地缓存登记作业 ${job.job_id} 已提交（状态 ${job.status}）。该操作只从本地缓存/已冻结案例包登记，不联网下载。`,
      });
    });
  }, [backend, patch, runFlow]);

  // ------------------------------------------------------------ 场景构建
  const weatherSnapshotOf = useCallback((draft: ScenarioDraft): WeatherSnapshot => {
    const observed = stateRef.current.weatherLayer?.snapshot ?? null;
    if (observed && Math.abs(observed.wind_speed_mps - draft.windSpeedMps) < 1e-9) {
      return { ...observed };
    }
    return {
      source: observed?.source ?? 'open-meteo archive-api',
      model: observed?.model ?? 'era5',
      grid_lat: observed?.grid_lat ?? 52.0,
      grid_lon: observed?.grid_lon ?? 4.25,
      start_utc: observed?.start_utc ?? '2024-06-01T00:00:00Z',
      end_utc: observed?.end_utc ?? '2024-06-01T23:00:00Z',
      wind_speed_mps: draft.windSpeedMps,
      precipitation_mm: observed?.precipitation_mm ?? null,
      temperature_c: observed?.temperature_c ?? null,
      sha256: null,
      evidence_status: 'assumed',
    };
  }, []);

  const simulationConfigOf = useCallback(
    (draft: ScenarioDraft): SimulationConfig => ({
      start_utc: '2024-06-01T08:00:00Z',
      release_window_s: 28800,
      horizon_s: 43200,
      drain_queue: true,
      fleet_per_site: aircraftOf(draft).fleet_per_site,
      queue_policy: 'priority',
      late_policy: 'deliver_late',
      task_set_hash: null,
      seed: draft.seed,
    }),
    [],
  );

  const createScenarioFromDraft = useCallback(
    async (draft: ScenarioDraft) => {
      const s = stateRef.current;
      if (!s.loadedCaseId) throw new Error('尚未加载案例：请先在 A 工作台加载内置案例');
      return await backend.createScenario({
        client_request_id: newClientRequestId('scn'),
        case_id: s.loadedCaseId,
        route_config: {
          grid_step_m: draft.gridStepM,
          cruise_nap_m: draft.cruiseNapM,
          vertical_clearance_m: draft.verticalClearanceM,
          buffer_m: draft.bufferM,
          policy: draft.policy,
          risk_lambda: draft.riskLambda,
          corridor_half_width_m: draft.corridorHalfWidthM,
          allow_unknown_passage: draft.allowUnknownPassage,
          unknown_upper_bound_proxy: draft.unknownUpperBoundProxy,
        },
        aircraft_config: aircraftOf(draft),
        goods_config: goodsOf(draft),
        weather_snapshot: weatherSnapshotOf(draft),
        siting_config: {
          k_max: draft.k,
          budget_assumed: null,
          forced_sites: [],
          disabled_sites: [],
          candidate_cap: draft.candidateCap,
          weight_scale: 1000,
          time_limit_s: 20,
          mip_rel_gap: 0,
          capacity_enabled: draft.capacityEnabled,
          capacity_per_site_tasks: draft.capacityPerSiteTasks,
          capacity_orders_per_100_residents_per_day: draft.capacityOrdersPer100ResidentsPerDay,
          capacity_window_s: draft.capacityWindowS,
        },
        simulation_config: simulationConfigOf(draft),
        seed: draft.seed,
        service_window_s: draft.serviceWindowS,
      });
    },
    [backend, simulationConfigOf, weatherSnapshotOf],
  );

  /** R06：对照场景从“当前冻结场景”复制，仅替换 policy（不读草稿、不改其他参数）。 */
  const createCompareScenario = useCallback(
    async (base: Scenario, policy: RoutePolicy) => {
      const s = stateRef.current;
      if (!s.loadedCaseId) throw new Error('尚未加载案例');
      return await backend.createScenario({
        client_request_id: newClientRequestId('scn-cmp'),
        case_id: s.loadedCaseId,
        route_config: { ...base.route_config, policy },
        aircraft_config: { ...base.aircraft_config },
        goods_config: { ...base.goods_config },
        weather_snapshot: { ...base.weather_snapshot },
        siting_config: { ...base.siting_config },
        simulation_config: { ...base.simulation_config },
        seed: base.seed,
        service_window_s: base.planning_sla_s ?? undefined,
      });
    },
    [backend],
  );

  // ------------------------------------------------------------ 脏状态守卫
  const dirtyDiffs = useMemo(() => diffDraft(state.draft, state.appliedDraft), [state.draft, state.appliedDraft]);
  const dirtyRef = useRef(dirtyDiffs);
  dirtyRef.current = dirtyDiffs;

  const guardDirty = useCallback((): boolean => {
    const diffs = dirtyRef.current;
    if (diffs.length === 0) return true;
    const desc = diffs.map((d) => `${d.label} ${d.from}→${d.to}`).join('、');
    setState((s) => ({
      ...s,
      error: {
        title: '有未应用修改，已阻止当前操作',
        reason: `参数草稿与冻结场景不一致（${desc}）。求解/对照/任务生成必须基于同一冻结参数，不能用旧冻结结果冒充新参数结果。`,
        next: '点击“应用参数并重建网络”应用修改并重建网络，或点击“撤销修改”恢复为冻结参数。',
        detail: null,
      },
    }));
    return false;
  }, []);

  // ------------------------------------------------------------ 主页动作
  const computeNetwork = useCallback(async () => {
    const draft = stateRef.current.draft;
    await runFlow(
      'network',
      '计算网络（候选/接收点/路径/服务矩阵）…',
      async () => {
        const scenario = await createScenarioFromDraft(draft);
        const network = await backend.runNetwork(
          { client_request_id: newClientRequestId('net'), scenario_id: scenario.scenario_id },
          progress,
        );
        rememberObjectRun(network.network_id, network.runId);
        setState((s) => ({
          ...s,
          scenario,
          appliedDraft: draft,
          snapshotOrigin: 'applied',
          historyRunId: null,
          network,
          compareNetwork: null,
          compareMeta: null,
          solutions: {},
          solutionFailures: {},
          activeAlgorithm: 'milp',
          decision: null,
          decisionKPlusOne: null,
          taskSet: null,
          simulation: null,
          outageSimulation: null,
          experiments: null,
          selection: { ...EMPTY_SELECTION },
          cellMode: 'off',
          compactView: s.compactView === 'params' ? 'map' : s.compactView,
          flow: { ...s.flow, network: { status: 'done' } },
          notice: `网络已计算：${network.candidates.length} 候选 / ${network.receivers.length} 接收点 / ${network.routes.length} 路径 / ${network.edges.filter((e) => e.eligible).length} 条可用服务边（run ${network.runId ?? '—'}）。`,
        }));
        await loadScreening(scenario.scenario_id);
      },
      '计算网络失败',
    );
  }, [backend, createScenarioFromDraft, loadScreening, progress, runFlow]);

  const computeCompareNetwork = useCallback(async () => {
    const s = stateRef.current;
    if (!s.scenario) return;
    if (!guardDirty()) return;
    const base = s.scenario;
    const mainPolicy = base.route_config.policy;
    const comparePolicy: RoutePolicy = mainPolicy === 'low_exposure' ? 'shortest' : 'low_exposure';
    await runFlow(
      'network',
      `计算对照网络（复制冻结场景 ${base.scenario_id}，仅策略 ${mainPolicy}→${comparePolicy}）…`,
      async () => {
        const scenario = await createCompareScenario(base, comparePolicy);
        const network = await backend.runNetwork(
          { client_request_id: newClientRequestId('net-cmp'), scenario_id: scenario.scenario_id },
          progress,
        );
        rememberObjectRun(network.network_id, network.runId);
        setState((prev) => ({
          ...prev,
          compareNetwork: network,
          compareMeta: {
            baseScenarioId: base.scenario_id,
            mainPolicy,
            comparePolicy,
            lambda: base.route_config.risk_lambda,
          },
          flow: { ...prev.flow, network: { status: 'done' } },
          notice: `对照网络已计算：对照场景 ${scenario.scenario_id}（从冻结场景 ${base.scenario_id} 复制，仅路径策略 ${mainPolicy}→${comparePolicy}，λ=${base.route_config.risk_lambda}）：${network.routes.length} 条路径。`,
        }));
      },
      '计算对照网络失败',
    );
  }, [backend, createCompareScenario, guardDirty, progress, runFlow]);

  const solveAll = useCallback(async () => {
    const s = stateRef.current;
    if (!s.network) return;
    if (!guardDirty()) return;
    const network = s.network;
    const k = s.scenario?.siting_config.k_max ?? s.draft.k;
    await runFlow(
      'solutions',
      '同条件求解随机/贪心/整数优化三方案…',
      async () => {
        const algorithms: SitingAlgorithm[] = ['random', 'greedy', 'milp'];
        const out: Partial<Record<SitingAlgorithm, WithRun<Solution>>> = {};
        const failures: Partial<Record<SitingAlgorithm, SolutionFailure>> = {};
        for (const a of algorithms) {
          try {
            const solution = await backend.runSiting(
              {
                client_request_id: newClientRequestId(`sit-${a}`),
                network_run_id: network.runId ?? network.network_id,
                algorithm: a,
                k,
                budget_assumed: null,
              },
              progress,
            );
            rememberObjectRun(solution.solution_id, solution.runId);
            out[a] = solution;
          } catch (e) {
            const fe = friendlyError(e, `${a} 求解失败`);
            failures[a] = { code: fe.detail?.code ?? 'ERROR', message: fe.reason, detail: fe.detail };
          }
        }
        const failed = Object.entries(failures) as Array<[SitingAlgorithm, SolutionFailure]>;
        const okCount = Object.keys(out).length;
        if (okCount === 0 && failed.length > 0) {
          const first = failed[0][1];
          throw new ApiError(first.detail?.code ? 500 : 500, {
            code: first.code,
            message: failed.map(([a, f]) => `[${a}] ${f.message}`).join(' ； '),
            details: first.detail?.details ?? {},
            retryable: false,
          });
        }
        setState((prev) => {
          const next: Partial<AppState> = {
            solutions: out,
            solutionFailures: failures,
            decision: null,
            decisionKPlusOne: null,
            taskSet: null,
            simulation: null,
            outageSimulation: null,
            flow: { ...prev.flow, solutions: { status: 'done' } },
            cellMode: 'coverage',
            notice:
              failed.length > 0
                ? `三方案已提交：成功 ${okCount} 个，失败 ${failed.length} 个（${failed.map(([a]) => a).join('/')} 被后端拒绝，原因见对照卡与错误栏）。`
                : '三方案已用同一服务矩阵、同一 K 与停用条件求解；覆盖为人口权重口径，规划交付不含排队。',
          };
          if (!out[prev.activeAlgorithm]) {
            const fallback = (['milp', 'greedy', 'random'] as const).find((a) => out[a]);
            if (fallback) next.activeAlgorithm = fallback;
          }
          if (failed.length > 0) {
            next.error = {
              title: '部分算法求解失败（未静默回退）',
              reason: failed.map(([a, f]) => `[${a}] ${f.message}`).join('；'),
              next: '查看三方案对照卡中的失败原因；其余算法结果照常可用。',
              detail: failed[0][1].detail,
            };
          }
          return { ...prev, ...next };
        });
        if (stateRef.current.compactView !== undefined && window.innerWidth < 900) {
          setState((prev) => ({ ...prev, compactView: 'results' }));
        }
      },
      '三方案求解失败',
    );
  }, [backend, guardDirty, progress, runFlow]);

  const decide = useCallback(
    async (kind: DecisionKind, siteId: string | null) => {
      const s = stateRef.current;
      const parent = s.solutions[s.activeAlgorithm];
      if (!parent) return;
      await runFlow(
        kind === 'outage' ? 'outage' : 'solutions',
        kind === 'add_one'
          ? '增量决策：固定原集合新增 1 站…'
          : kind === 'force_site'
            ? '反事实决策：强制入选所选候选并重解…'
            : '停一站决策：仅用剩余已建站重新分配…',
        async () => {
          const decision = await backend.runDecision(
            {
              client_request_id: newClientRequestId(`dec-${kind}`),
              kind,
              parent_solution_id: parent.solution_id,
              site_id: siteId,
              receiver_unavailable: false,
            },
            progress,
          );
          rememberObjectRun(decision.decision_id, decision.runId);
          rememberObjectRun(decision.solution?.solution_id, decision.runId);
          let kPlusOne: WithRun<Solution> | null = null;
          if (kind === 'add_one' && s.network) {
            // 与“增量建设”分开显示：K+1 从头重解（重新规划口径）
            const baseK = parent.k ?? s.scenario?.siting_config.k_max ?? s.draft.k;
            kPlusOne = await backend.runSiting(
              {
                client_request_id: newClientRequestId('sit-k1'),
                network_run_id: s.network.runId ?? s.network.network_id,
                algorithm: 'milp',
                k: baseK + 1,
                budget_assumed: null,
              },
              progress,
            );
            rememberObjectRun(kPlusOne.solution_id, kPlusOne.runId);
          }
          setState((prev) => ({
            ...prev,
            decision,
            decisionKPlusOne: kPlusOne,
            notice:
              kind === 'add_one'
                ? '增量决策完成：增量建设（固定原集合 +1 站）与 K+1 重新规划（从头重解）分开显示。'
                : kind === 'force_site'
                  ? '反事实决策完成：同一模型强制所选候选入选后重解。'
                  : '停一站决策完成：仅用剩余已建站重新分配。',
          }));
        },
        '决策动作失败',
      );
    },
    [backend, progress, runFlow],
  );

  const buildTasksAndSimulate = useCallback(async () => {
    const s = stateRef.current;
    const solution = s.solutions[s.activeAlgorithm];
    if (!s.scenario || !solution) return;
    if (!guardDirty()) return;
    const scenario = s.scenario;
    await runFlow(
      'simulation',
      '生成合成任务集并仿真…',
      async () => {
        const taskSet = await backend.createTaskSet(
          {
            client_request_id: newClientRequestId('ts'),
            scenario_id: scenario.scenario_id,
            orders_per_100_residents_per_day: s.draft.ordersPer100ResidentsPerDay,
            seed: s.draft.seed,
          },
          progress,
        );
        rememberObjectRun(taskSet.task_set_id, taskSet.runId);
        const simulation = await backend.runSimulation(
          {
            client_request_id: newClientRequestId('sim'),
            solution_id: solution.solution_id,
            task_set_id: taskSet.task_set_id,
            simulation_config: scenario.simulation_config,
          },
          progress,
        );
        rememberObjectRun(simulation.result_id, simulation.runId);
        setState((prev) => ({
          ...prev,
          taskSet,
          simulation,
          outageSimulation: null,
          decision: prev.decision?.kind === 'outage' ? null : prev.decision,
          flow: { ...prev.flow, tasks: { status: 'done' }, simulation: { status: 'done' } },
          compactView: window.innerWidth < 900 ? 'results' : prev.compactView,
          notice: `仿真完成：释放 ${simulation.metrics.released}（未释放 ${simulation.metrics.not_released ?? '—'}），送达 ${simulation.metrics.delivered}，事件 ${simulation.events.length} 条。`,
        }));
      },
      '生成任务集并仿真失败',
    );
  }, [backend, guardDirty, progress, runFlow]);

  const simulateOutage = useCallback(
    async (siteId: string) => {
      const s = stateRef.current;
      const parent = s.solutions[s.activeAlgorithm];
      if (!parent || !s.taskSet || !s.scenario || !siteId) return;
      const taskSet = s.taskSet;
      const scenario = s.scenario;
      await runFlow(
        'outage',
        '停一站后仅用剩余已建站重新分配并仿真…',
        async () => {
          const decision = await backend.runDecision(
            {
              client_request_id: newClientRequestId('outage'),
              kind: 'outage',
              parent_solution_id: parent.solution_id,
              site_id: siteId,
              receiver_unavailable: false,
            },
            progress,
          );
          rememberObjectRun(decision.solution?.solution_id, decision.runId);
          const sim = await backend.runSimulation(
            {
              client_request_id: newClientRequestId('sim-outage'),
              solution_id: decision.solution.solution_id,
              task_set_id: taskSet.task_set_id,
              simulation_config: scenario.simulation_config,
            },
            progress,
          );
          rememberObjectRun(sim.result_id, sim.runId);
          setState((prev) => ({
            ...prev,
            decision,
            outageSimulation: sim,
            flow: { ...prev.flow, outage: { status: 'done' } },
            notice: `停一站完成：故障站 ${siteId}；同一任务集 ${taskSet.task_set_id} 重新仿真完成率 ${(sim.metrics.completion_rate * 100).toFixed(1)}%。`,
          }));
        },
        '停一站并重新分配失败',
      );
    },
    [backend, progress, runFlow],
  );

  const runExperiments = useCallback(
    async (experimentIds: string[], options?: ExperimentRunOptions) => {
      const s = stateRef.current;
      if (!s.scenario) return;
      if (experimentIds.length === 0) {
        patch({
          error: {
            title: '未选择任何实验',
            reason: '实验矩阵需要至少勾选一类实验。',
            next: '在分组复选中勾选要回答的问题对应的实验后再运行。',
            detail: null,
          },
        });
        return;
      }
      const scenario = s.scenario;
      const k = scenario.siting_config.k_max ?? s.draft.k;
      const kValues = options?.k_values && options.k_values.length > 0 ? options.k_values : [k, k + 1, k + 2];
      const req: ExperimentRunRequest = {
        client_request_id: newClientRequestId('exp'),
        scenario_id: scenario.scenario_id,
        experiments: experimentIds,
        k_values: kValues,
        demand_multipliers: options?.demand_multipliers ?? [0.5, 1, 2],
        wind_levels_mps: options?.wind_levels_mps ?? [5, 12],
      };
      if (experimentIds.includes('service_target')) {
        req.fleet_values = options?.fleet_values && options.fleet_values.length > 0 ? options.fleet_values : [2, 4, 8];
        req.target_completion_rate = options?.target_completion_rate ?? null;
        req.target_on_time_rate = options?.target_on_time_rate ?? null;
        req.max_combos = options?.max_combos ?? 16;
      }
      await runFlow(
        'experiments',
        experimentIds.length === 1 && experimentIds[0] === 'service_target' ? '运行服务达标建议…' : '运行实验矩阵…',
        async () => {
          const experiments = await backend.runExperiments(
            { ...req, client_request_id: newClientRequestId('exp') },
            progress,
          );
          const counts = experiments.counts ?? experiments.status_counts ?? {};
          const okN = experiments.ok_count ?? counts.ok;
          const infeasibleN = experiments.infeasible_count ?? counts.infeasible;
          const timeLimitedN = experiments.time_limited_count ?? counts.time_limited;
          const failedN = experiments.failed_count ?? counts.failed;
          const stab = experiments.stability;
          const stabDeclared = stab ? stab.declared_variant_count ?? stab.scenario_count + stab.failed_variant_count : 0;
          const stabCompleteness = stab
            ? stab.completeness ?? (stabDeclared > 0 ? stab.scenario_count / stabDeclared : 0)
            : 0;
          const stabilityNote = stab
            ? ` 稳定入选频率：成功场景 ${stab.scenario_count} / 声明 ${stabDeclared} 个（完成度 ${(stabCompleteness * 100).toFixed(1)}%；失败/不可行/限时变体 ${stab.failed_variant_count} 个，不计入分母）；这是声明参数网格上的频率，非统计置信概率。`
            : '';
          const pairingNote = experiments.paired_summary
            ? ` 随机订单配对：${experiments.paired_summary.ok_count}/${experiments.paired_summary.row_count} 个 seed 成功（配对差 = milp − greedy）。`
            : '';
          const targetNote = experiments.service_target
            ? ` 服务达标建议：${experiments.service_target.combos.length} 个组合，达标 ${experiments.service_target.qualified.length} 个${experiments.service_target.all_failed_target ? '（全部未达标）' : ''}，Pareto 前沿 ${experiments.service_target.pareto_front.length} 个。`
            : '';
          patch({
            experiments,
            flow: { ...stateRef.current.flow, experiments: { status: 'done' } },
            notice: `实验完成：${experiments.rows.length} 行（成功 ${okN ?? '—'}，不可行 ${infeasibleN ?? '—'}，限时 ${timeLimitedN ?? '—'}，失败 ${failedN ?? '—'}）。${pairingNote}${targetNote}${stabilityNote}`,
          });
        },
        '运行实验矩阵失败',
      );
    },
    [backend, patch, progress, runFlow],
  );

  const runBenchmark = useCallback(async () => {
    await runFlow(
      'benchmark',
      '运行 Amazon 独立业务校验…',
      async () => {
        const caseId =
          stateRef.current.cases.find((c) => c.case_type === 'amazon_validation')?.case_id ?? 'amazon_almrrc13_v1';
        const benchmark = await backend.runBenchmark(
          { client_request_id: newClientRequestId('bench'), case_id: caseId },
          progress,
        );
        patch({ benchmark, flow: { ...stateRef.current.flow, benchmark: { status: 'done' } } });
      },
      'Amazon 校验失败',
    );
  }, [backend, patch, progress, runFlow]);

  const exportPackage = useCallback(async () => {
    const s = stateRef.current;
    const runIds = [
      s.network?.runId,
      s.compareNetwork?.runId,
      s.solutions.random?.runId,
      s.solutions.greedy?.runId,
      s.solutions.milp?.runId,
      s.decision?.runId,
      s.taskSet?.runId,
      s.simulation?.runId,
      s.outageSimulation?.runId,
      s.experiments?.runId,
      s.benchmark?.runId,
    ].filter((x): x is string => Boolean(x));
    const unique = [...new Set(runIds)];
    if (unique.length === 0) {
      patch({
        error: {
          title: '没有可导出的运行记录',
          reason: '当前会话还没有产生任何后端运行。',
          next: '先计算网络或求解方案，再导出结果包。',
          detail: null,
        },
      });
      return;
    }
    await runFlow(
      'export',
      '导出结果包…',
      async () => {
        const artifact = await backend.exportRuns({
          client_request_id: newClientRequestId('export'),
          run_ids: unique,
        });
        if (artifact.blob) {
          const url = URL.createObjectURL(artifact.blob);
          const a = document.createElement('a');
          a.href = url;
          a.download = artifact.filename;
          document.body.appendChild(a);
          a.click();
          a.remove();
          URL.revokeObjectURL(url);
        }
        patch({
          exportInfo: artifact,
          flow: { ...stateRef.current.flow, export: { status: 'done' } },
          notice: `已导出 ${artifact.filename}（${artifact.bytes} 字节，${artifact.file_count ?? '—'} 个文件，run ${unique.length} 个）${
            artifact.package_type ? ` · 类型 ${artifact.package_type}` : ''
          }${artifact.recompute_capable === true ? ' · 可离线复算' : artifact.recompute_capable === false ? ' · 不可复算（报告包）' : ''}`,
        });
      },
      '导出失败',
    );
  }, [backend, patch, runFlow]);

  const cancelJob = useCallback(async () => {
    const jobId = stateRef.current.job?.jobId;
    if (!jobId) {
      if (stateRef.current.busy) {
        cancelPending.current = true;
        patch({ notice: '已请求取消：作业创建后立即取消…' });
      }
      return;
    }
    try {
      const job = await backend.cancelJob(jobId);
      patch({
        notice:
          job.status === 'cancelled'
            ? `已取消作业 ${jobId}（run ${job.run_id}）。`
            : `作业 ${jobId} 已结束（状态 ${job.status}），取消未生效。`,
      });
    } catch (e) {
      patch({ error: friendlyError(e, '取消作业失败') });
    }
  }, [backend, patch]);

  // 分页取回全部运行记录（单页上限 500；上限 5000 条防御异常增长），避免固定 200 条后旧运行与父链定位失效。
  const fetchAllRunsPaged = useCallback(async () => {
    const all: RunSummary[] = [];
    let offset = 0;
    for (let page = 0; page < 10; page++) {
      const res = await backend.listRuns({ limit: 500, offset });
      const items = Array.isArray(res.items) ? res.items : [];
      all.push(...items);
      offset += items.length;
      if (items.length === 0 || offset >= res.total) break;
    }
    return all;
  }, [backend]);

  const refreshRuns = useCallback(async () => {
    await runFlow(
      'restore',
      '读取运行记录…',
      async () => {
        const items = await fetchAllRunsPaged();
        patch({ runHistory: items, runHistoryTotal: items.length });
      },
      '读取运行记录失败',
    );
  }, [fetchAllRunsPaged, patch, runFlow]);

  const resolveRunIdForRef = useCallback(
    async (ref: string): Promise<{ runId: string | null; via: string }> => {
      if (looksLikeRunId(ref)) return { runId: ref, via: 'run_id' };
      // 1) 后端解析：扫描全部运行的 metrics（siting→solution_id、task_set→task_set_id、network→network_id 等）
      try {
        const items = await fetchAllRunsPaged();
        for (const item of items) {
          const kindOk =
            (ref.startsWith('sol_') && (item.kind === 'siting' || item.kind === 'decision')) ||
            (ref.startsWith('TS-') && item.kind === 'task_set') ||
            (ref.startsWith('net_') && item.kind === 'network');
          if (!kindOk) continue;
          try {
            const detail = await backend.getRun(item.run_id);
            const text = JSON.stringify(detail.metrics ?? {});
            if (text.includes(ref)) return { runId: item.run_id, via: 'backend' };
          } catch {
            /* 尝试下一个候选运行 */
          }
        }
      } catch {
        /* 扫描失败时退回本地缓存 */
      }
      // 2) 本地缓存仅作兜底（不作为唯一依赖）
      const cached = lookupObjectRun(ref);
      if (cached) return { runId: cached, via: 'local-cache' };
      return { runId: null, via: 'none' };
    },
    [backend, fetchAllRunsPaged],
  );

  const restoreRun = useCallback(
    async (runId: string) => {
      await runFlow(
        'restore',
        `恢复历史运行 ${runId}…`,
        async () => {
          const target = await backend.restoreRun(runId);
          const notes: string[] = [`已恢复 ${target.kind} 运行 ${runId}`];
          const collected: {
            network: WithRun<NetworkResult> | null;
            solution: WithRun<Solution> | null;
            decision: WithRun<DecisionResult> | null;
            taskSet: WithRun<TaskSet> | null;
            simulation: WithRun<SimulationResult> | null;
            experiment: WithRun<ExperimentResult> | null;
            benchmark: WithRun<BenchmarkResult> | null;
          } = {
            network: target.network ?? null,
            solution: target.solution ?? null,
            decision: target.decision ?? null,
            taskSet: target.taskSet ?? null,
            simulation: target.simulation ?? null,
            experiment: target.experiment ?? null,
            benchmark: target.benchmark ?? null,
          };
          const seen = new Set<string>([runId]);
          const absorb = (pr: Awaited<ReturnType<Backend['restoreRun']>>, parentRunId: string) => {
            let any = false;
            if (pr.network && !collected.network) {
              collected.network = pr.network;
              notes.push(`已恢复父网络 ${parentRunId}`);
              any = true;
            }
            if (pr.solution && !collected.solution) {
              collected.solution = pr.solution;
              notes.push(`已恢复父方案 ${parentRunId}`);
              any = true;
            }
            if (pr.taskSet && !collected.taskSet) {
              collected.taskSet = pr.taskSet;
              notes.push(`已恢复父任务集 ${parentRunId}`);
              any = true;
            }
            if (pr.decision && !collected.decision) {
              collected.decision = pr.decision;
              notes.push(`已恢复父决策 ${parentRunId}`);
              any = true;
            }
            return any;
          };
          // 收集父引用：run.parent_runs + params 中的对象 id
          const refs = new Set<string>([...(target.detail.run.parent_runs ?? [])]);
          const params = (target.detail.params ?? {}) as Record<string, unknown>;
          for (const key of ['network_run_id', 'parent_solution_id', 'solution_id', 'task_set_id']) {
            const v = params[key];
            if (typeof v === 'string' && v) refs.add(v);
          }
          for (const ref of refs) {
            const resolved = await resolveRunIdForRef(ref);
            if (!resolved.runId) {
              notes.push(`父对象 ${ref} 无法在后端定位运行记录`);
              continue;
            }
            if (seen.has(resolved.runId)) continue;
            seen.add(resolved.runId);
            try {
              const pr = await backend.restoreRun(resolved.runId);
              absorb(pr, resolved.runId);
              // 父运行的父链（例如 solution → network）
              for (const ref2 of pr.detail.run.parent_runs ?? []) {
                const r2 = await resolveRunIdForRef(ref2);
                if (!r2.runId || seen.has(r2.runId)) continue;
                seen.add(r2.runId);
                try {
                  const pr2 = await backend.restoreRun(r2.runId);
                  absorb(pr2, r2.runId);
                } catch (e2) {
                  notes.push(`父运行 ${r2.runId} 恢复失败：${e2 instanceof Error ? e2.message : String(e2)}`);
                }
              }
            } catch (e) {
              notes.push(`父运行 ${resolved.runId} 恢复失败：${e instanceof Error ? e.message : String(e)}`);
            }
          }
          // 冻结场景
          const scenarioId =
            target.scenarioId ??
            collected.network?.scenario_id ??
            collected.taskSet?.scenario_id ??
            collected.simulation?.scenario_id ??
            collected.experiment?.scenario_id ??
            null;
          let scenario: Scenario | null = null;
          let scenarioLoaded = false;
          if (scenarioId && backend.getScenario) {
            try {
              const detail = await backend.getScenario(scenarioId);
              scenario = detail.scenario;
              scenarioLoaded = true;
              notes.push(`已加载冻结场景 ${scenarioId}（历史场景，不强制重算）`);
            } catch (e) {
              notes.push(`冻结场景 ${scenarioId} 读取失败：${e instanceof Error ? e.message : String(e)}`);
            }
          }
          const tsParams = (collected.taskSet?.params ?? {}) as Record<string, unknown>;
          const orders =
            typeof tsParams.orders_per_100_residents_per_day === 'number'
              ? (tsParams.orders_per_100_residents_per_day as number)
              : null;

          setState((prev) => {
            const replaceAll = scenarioLoaded && scenario && scenario.scenario_id !== prev.scenario?.scenario_id;
            const base = replaceAll
              ? {
                  ...prev,
                  network: null,
                  compareNetwork: null,
                  compareMeta: null,
                  solutions: {},
                  solutionFailures: {},
                  decision: null,
                  decisionKPlusOne: null,
                  taskSet: null,
                  simulation: null,
                  outageSimulation: null,
                  experiments: null,
                }
              : prev;
            const next: Partial<AppState> = { ...base };
            if (collected.network) {
              next.network = collected.network;
              next.compareNetwork = null;
              next.compareMeta = null;
              if (!collected.solution) {
                next.solutions = {};
                next.solutionFailures = {};
                next.decision = null;
                next.decisionKPlusOne = null;
                next.simulation = null;
                next.outageSimulation = null;
              }
            }
            if (collected.solution) {
              const alg = (collected.solution.algorithm ?? 'milp') as SitingAlgorithm;
              next.solutions = { [alg]: collected.solution };
              next.solutionFailures = {};
              next.activeAlgorithm = alg;
              next.decision = null;
              next.decisionKPlusOne = null;
              if (!collected.simulation) {
                next.simulation = null;
                next.outageSimulation = null;
              }
            }
            if (collected.taskSet) {
              next.taskSet = collected.taskSet;
              if (!collected.simulation) {
                next.simulation = null;
                next.outageSimulation = null;
              }
            }
            if (collected.simulation) {
              const outageLinked =
                collected.decision &&
                collected.decision.kind === 'outage' &&
                collected.simulation.solution_id === collected.decision.solution.solution_id;
              if (outageLinked) {
                // 停站派生方案驱动的仿真：归入 outageSimulation，保留当前基线仿真（如有），不判为“属于其他方案”。
                next.outageSimulation = collected.simulation;
              } else {
                next.simulation = collected.simulation;
                next.outageSimulation = null;
              }
            }
            if (collected.decision) next.decision = collected.decision;
            if (collected.experiment) next.experiments = collected.experiment;
            if (collected.benchmark) next.benchmark = collected.benchmark;
            if (scenario && scenarioLoaded) {
              const applied = scenarioToDraft(scenario, orders);
              next.scenario = scenario;
              next.appliedDraft = applied;
              next.draft = applied;
              next.snapshotOrigin = 'history';
              next.historyRunId = runId;
              next.screening = { status: 'idle', data: null, message: null };
            }
            const flow = { ...prev.flow };
            if (next.network) flow.network = { status: 'done' };
            if (next.solutions && Object.keys(next.solutions).length > 0) flow.solutions = { status: 'done' };
            if (next.taskSet) flow.tasks = { status: 'done' };
            if (next.simulation) flow.simulation = { status: 'done' };
            if (next.outageSimulation) flow.outage = { status: 'done' };
            if (next.experiments) flow.experiments = { status: 'done' };
            if (next.benchmark) flow.benchmark = { status: 'done' };
            flow.restore = { status: 'done' };
            next.flow = flow;
            next.notice = notes.join(' · ');
            const outageLinkedTab = Boolean(
              collected.decision &&
                collected.decision.kind === 'outage' &&
                collected.simulation &&
                collected.simulation.solution_id === collected.decision.solution.solution_id,
            );
            const tab: WorkbenchId =
              target.kind === 'experiment' || target.kind === 'benchmark'
                ? 'D'
                : target.kind === 'simulation' || target.kind === 'task_set'
                  ? outageLinkedTab
                    ? 'D'
                    : 'C'
                  : target.kind === 'decision' && (collected.decision?.kind === 'outage')
                    ? 'D'
                    : 'B';
            next.activeTab = tab;
            next.compactView = 'results';
            return { ...prev, ...next };
          });
          if (scenarioLoaded && scenarioId) {
            void loadScreening(scenarioId);
          }
          const nextTab: WorkbenchId =
            target.kind === 'experiment' || target.kind === 'benchmark'
              ? 'D'
              : target.kind === 'simulation' || target.kind === 'task_set'
                ? collected.decision &&
                  collected.decision.kind === 'outage' &&
                  collected.simulation &&
                  collected.simulation.solution_id === collected.decision.solution.solution_id
                  ? 'D'
                  : 'C'
                : target.kind === 'decision' && collected.decision?.kind === 'outage'
                  ? 'D'
                  : 'B';
          patch({ activeTab: nextTab });
        },
        '恢复历史运行失败',
      );
    },
    [backend, loadScreening, patch, resolveRunIdForRef, runFlow],
  );

  // ------------------------------------------------------------ 选择 / 显示（不影响计算结果）
  const setSelection = useCallback((p: Partial<Selection>) => {
    setState((s) => ({ ...s, selection: { ...s.selection, ...p } }));
  }, []);

  const focusOnBBox = useCallback((bbox: [number, number, number, number], label?: string) => {
    setState((s) => ({ ...s, focusRequest: { token: (s.focusRequest?.token ?? 0) + 1, bbox, label } }));
  }, []);

  const requestFit = useCallback(() => {
    setState((s) => ({ ...s, focusRequest: { token: (s.focusRequest?.token ?? 0) + 1, bbox: null, label: '适配样区' } }));
  }, []);

  const actions: Actions = useMemo(
    () => ({
      setTab: (t) =>
        setState((s) => ({
          ...s,
          activeTab: t,
          compactView: t === 'D' ? s.compactView : 'map',
          drawer: null,
        })),
      setCompactView: (v) => patch({ compactView: v }),
      setDraft: (p) => setState((s) => ({ ...s, draft: { ...s.draft, ...p } })),
      resetDraft: () =>
        setState((s) => ({ ...s, draft: s.appliedDraft ? { ...s.appliedDraft } : { ...s.draft } })),
      setSelection,
      toggleLayer: (k) => setState((s) => ({ ...s, layers: { ...s.layers, [k]: !s.layers[k] } })),
      setCellMode: (m) => setState((s) => ({ ...s, cellMode: m })),
      setBuildingColorMode: (m) => patch({ buildingColorMode: m }),
      setView: (p) => setState((s) => ({ ...s, view: { ...s.view, ...p } })),
      setEvidenceMode: (v) => patch({ evidenceMode: v }),
      setDrawer: (d) => patch({ drawer: d }),
      setActiveAlgorithm: (a) =>
        setState((s) => ({
          ...s,
          activeAlgorithm: a,
          // 换方案：清空不匹配的决策/回放（仿真绑定旧方案，不得继续当当前结果显示）
          decision: s.decision && s.decision.parent_solution_id === s.solutions[a]?.solution_id ? s.decision : null,
          decisionKPlusOne: null,
          outageSimulation: null,
          selection: { ...s.selection, edgeKey: null, taskId: null, droneId: null },
        })),
      setCaseChoice: (id) => patch({ caseChoice: id }),
      setAQualityFilter: (f) => patch({ aQualityFilter: f }),
      dismissError: () => patch({ error: null }),
      clearNotice: () => patch({ notice: null }),
      healthCheck,
      loadCase,
      selectCase,
      reloadLayers,
      readLocalCache,
      loadDisplayTiles,
      loadScreening,
      computeNetwork,
      computeCompareNetwork,
      solveAll,
      decide,
      buildTasksAndSimulate,
      simulateOutage,
      runExperiments,
      runBenchmark,
      exportPackage,
      cancelJob,
      refreshRuns,
      restoreRun,
      focusOnBBox,
      requestFit,
    }),
    [
      buildTasksAndSimulate,
      cancelJob,
      computeCompareNetwork,
      computeNetwork,
      decide,
      exportPackage,
      focusOnBBox,
      healthCheck,
      loadCase,
      loadDisplayTiles,
      loadScreening,
      patch,
      readLocalCache,
      refreshRuns,
      reloadLayers,
      requestFit,
      restoreRun,
      runBenchmark,
      runExperiments,
      runFlow,
      selectCase,
      setSelection,
      simulateOutage,
      solveAll,
    ],
  );

  return <Ctx.Provider value={{ state, actions }}>{children}</Ctx.Provider>;
}

export function useApp(): { state: AppState; actions: Actions } {
  const v = useContext(Ctx);
  if (!v) throw new Error('useApp 必须在 AppProvider 内使用');
  return v;
}

/** 当前草稿与冻结快照的差异（未应用修改）。 */
export function useDirty(): DraftDiffItem[] {
  const { state } = useApp();
  return useMemo(() => diffDraft(state.draft, state.appliedDraft), [state.draft, state.appliedDraft]);
}

export { restPath, USE_MOCK };
