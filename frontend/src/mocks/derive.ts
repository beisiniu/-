/**
 * MOCK 派生引擎（仅在 VITE_USE_MOCK=true 时使用）。
 *
 * 这里的全部计算都是为了让四个工作台在没有后端时能真实联动而写的**示意性派生**，
 * 不是后端结果，也不构成任何模型内可行性结论：
 *  - 障碍栅格使用 src/mocks/fixtures 的显示用简化建筑轮廓（DP 0.30 m），
 *    因此所有 mock Route 的 model_status 一律为 not_evaluated；
 *  - 接收点只在探针的 16 个候选中匹配（正式规则应从完整合格屋顶池匹配，且与选中站点无关）；
 *  - 选址用穷举代替 HiGHS MILP（K ≤ 6），solver_message 明确写出；
 *  - 仿真是一个确定性的最小离散事件实现，用于演示事件回放。
 *
 * 正式结果必须来自 /api/v1；切换见 src/config.ts 的 USE_MOCK。
 */
import type {
  AircraftConfig,
  Assignment,
  CoverageMetrics,
  DecisionResult,
  ErrorCode,
  Event,
  EventType,
  ExposureMetrics,
  GoodsConfig,
  ModelStatus,
  NetworkResult,
  Receiver,
  Route,
  RouteChecks,
  RouteConfig,
  RoutePolicy,
  ServiceEdge,
  ServiceMode,
  SimulationConfig,
  SimulationMetrics,
  SimulationResult,
  Site,
  SitingAlgorithm,
  SitingConfig,
  Solution,
  Task,
  TaskSet,
  WeatherSnapshot,
} from '../types/contract';
import { SolverStatus } from '../types/contract';
import { pointInRing, distancePointToRing, polygonBBox, fnv1a, mulberry32 } from '../geo/geometry';
import {
  BBOX_RD,
  BUILDINGS,
  BUILDING_RINGS,
  CASE_BUNDLE,
  CELLS,
  PROBE,
  PROBE_CANDIDATES,
  WEATHER,
} from './fixtures';

// ------------------------------------------------------------------ 参数

export interface MockParams {
  route: RouteConfig;
  aircraft: AircraftConfig;
  goods: GoodsConfig;
  weather: WeatherSnapshot;
  siting: SitingConfig;
  simulation: SimulationConfig;
  /** 服务时间窗（秒）。冻结契约的 Scenario 中没有该字段，属前端扩展参数，见最终报告的接口假设。 */
  serviceWindowS: number;
  ordersPer100ResidentsPerDay: number;
  seed: number;
}

export const DEFAULT_PARAMS: MockParams = {
  route: {
    grid_step_m: 5,
    cruise_nap_m: 40,
    vertical_clearance_m: 5,
    buffer_m: 3,
    policy: 'shortest',
    risk_lambda: 3,
    corridor_half_width_m: 25,
    allow_unknown_passage: false,
    unknown_upper_bound_proxy: null,
  },
  aircraft: {
    template_id: 'mock-quad-2kg',
    cruise_speed_mps: 15,
    climb_rate_mps: 3,
    descent_rate_mps: 2.5,
    takeoff_s: 20,
    landing_s: 25,
    turnaround_s: 120,
    loading_s: 90,
    handover_s: 60,
    endurance_s: 1800,
    reserve_ratio: 0.2,
    max_payload_kg: 2,
    max_wind_mps: 12,
    fleet_per_site: 2,
  },
  goods: {
    reference_goods_id: 'mock-parcel-small',
    mass_kg_assumed: 0.8,
    volume_cm3_assumed: 4000,
    evidence_status: 'assumed',
  },
  weather: (() => {
    const wind = WEATHER.hourly.wind_speed_10m;
    const mean = wind.reduce((a, b) => a + b, 0) / Math.max(1, wind.length);
    const precip = WEATHER.hourly.precipitation;
    const temp = WEATHER.hourly.temperature_2m;
    return {
      source: 'open-meteo-archive',
      model: 'ERA5 reanalysis (grid point)',
      grid_lat: WEATHER.latitude,
      grid_lon: WEATHER.longitude,
      start_utc: `${WEATHER.hourly.time[0]}:00Z`,
      end_utc: `${WEATHER.hourly.time[WEATHER.hourly.time.length - 1]}:00Z`,
      wind_speed_mps: Number(mean.toFixed(2)),
      precipitation_mm: Number((precip.reduce((a, b) => a + b, 0) / Math.max(1, precip.length)).toFixed(3)),
      temperature_c: Number((temp.reduce((a, b) => a + b, 0) / Math.max(1, temp.length)).toFixed(2)),
      sha256: null,
      evidence_status: 'observed' as const,
    };
  })(),
  siting: {
    k_max: 2,
    budget_assumed: null,
    forced_sites: [],
    disabled_sites: [],
    candidate_cap: 60,
    weight_scale: 1000,
    time_limit_s: 20,
    mip_rel_gap: 0,
    capacity_enabled: false,
    capacity_per_site_tasks: null,
    capacity_orders_per_100_residents_per_day: null,
    capacity_window_s: 28800,
  },
  simulation: {
    start_utc: '2024-06-01T08:00:00Z',
    release_window_s: 28800,
    horizon_s: 43200,
    drain_queue: true,
    fleet_per_site: 2,
    queue_policy: 'priority' as const,
    late_policy: 'deliver_late' as const,
    task_set_hash: null,
    seed: 0,
  },
  serviceWindowS: 1800,
  ordersPer100ResidentsPerDay: 2,
  seed: 0,
};

export function cloneParams(p: MockParams): MockParams {
  return JSON.parse(JSON.stringify(p)) as MockParams;
}

// ------------------------------------------------------------------ 栅格

export interface Grid {
  step: number;
  minx: number;
  miny: number;
  nx: number;
  ny: number;
  /** 1 = 巡航平面不可通行 */
  blocked: Uint8Array;
  /** 1 = 人口 unknown */
  unknown: Uint8Array;
  /** 人/公顷（100 m 格 = 1 ha），unknown 格为 0 */
  density: Float32Array;
  /** 节点所属需求格下标，-1 = 不在任何格内 */
  cellIndex: Int32Array;
  rhoReference: number;
}

function nodeIndex(g: Grid, ix: number, iy: number): number {
  return iy * g.nx + ix;
}

export function buildGrid(params: MockParams): Grid {
  const step = params.route.grid_step_m;
  const pad = 50;
  const minx = Math.floor((BBOX_RD[0] - pad) / step) * step;
  const miny = Math.floor((BBOX_RD[1] - pad) / step) * step;
  const maxx = Math.ceil((BBOX_RD[2] + pad) / step) * step;
  const maxy = Math.ceil((BBOX_RD[3] + pad) / step) * step;
  const nx = Math.round((maxx - minx) / step) + 1;
  const ny = Math.round((maxy - miny) / step) + 1;
  const g: Grid = {
    step,
    minx,
    miny,
    nx,
    ny,
    blocked: new Uint8Array(nx * ny),
    unknown: new Uint8Array(nx * ny),
    density: new Float32Array(nx * ny),
    cellIndex: new Int32Array(nx * ny).fill(-1),
    rhoReference: 0,
  };

  // 需求格：密度与 unknown 掩膜
  CELLS.forEach((cell, ci) => {
    const ring = (cell.polygon_rd.coordinates as number[][][])[0];
    const [bx0, by0, bx1, by1] = polygonBBox(ring);
    const i0 = Math.max(0, Math.floor((bx0 - minx) / step));
    const i1 = Math.min(nx - 1, Math.ceil((bx1 - minx) / step));
    const j0 = Math.max(0, Math.floor((by0 - miny) / step));
    const j1 = Math.min(ny - 1, Math.ceil((by1 - miny) / step));
    for (let j = j0; j <= j1; j++) {
      for (let i = i0; i <= i1; i++) {
        const x = minx + i * step;
        const y = miny + j * step;
        if (!pointInRing(x, y, ring)) continue;
        const idx = nodeIndex(g, i, j);
        g.cellIndex[idx] = ci;
        if (cell.population_count === null) {
          g.unknown[idx] = 1;
        } else {
          g.density[idx] = cell.population_count; // 人/公顷
        }
      }
    }
  });

  // ρ_reference = 有效密度 P95（规范 03 §4）
  const valid = CELLS.map((c) => c.population_count).filter((v): v is number => v !== null);
  if (valid.length > 0) {
    const sorted = [...valid].sort((a, b) => a - b);
    const p95 = sorted[Math.min(sorted.length - 1, Math.floor(sorted.length * 0.95))];
    if (p95 > 0) g.rhoReference = p95;
    else {
      const positives = sorted.filter((v) => v > 0);
      g.rhoReference = positives.length > 0 ? positives[positives.length - 1] : 0;
    }
  }

  // 建筑棱柱障碍：roof_max + clearance >= cruise 时，其水平缓冲不可穿越；缺高度按全高度保守障碍
  const cruise = params.route.cruise_nap_m;
  const clearance = params.route.vertical_clearance_m;
  const buffer = params.route.buffer_m;
  BUILDINGS.forEach((b, bi) => {
    const roof = b.roof_max_nap_m;
    const blocks = roof === null ? true : roof + clearance >= cruise;
    if (!blocks) return;
    const ring = BUILDING_RINGS[bi];
    const [bx0, by0, bx1, by1] = polygonBBox(ring);
    const i0 = Math.max(0, Math.floor((bx0 - buffer - minx) / step));
    const i1 = Math.min(nx - 1, Math.ceil((bx1 + buffer - minx) / step));
    const j0 = Math.max(0, Math.floor((by0 - buffer - miny) / step));
    const j1 = Math.min(ny - 1, Math.ceil((by1 + buffer - miny) / step));
    for (let j = j0; j <= j1; j++) {
      for (let i = i0; i <= i1; i++) {
        const x = minx + i * step;
        const y = miny + j * step;
        if (pointInRing(x, y, ring) || distancePointToRing(x, y, ring) <= buffer) {
          g.blocked[nodeIndex(g, i, j)] = 1;
        }
      }
    }
  });

  // unknown 人口掩膜：P0 两种策略共用同一掩膜，不可通行
  if (!params.route.allow_unknown_passage) {
    for (let idx = 0; idx < g.unknown.length; idx++) {
      if (g.unknown[idx] === 1) g.blocked[idx] = 1;
    }
  }
  return g;
}

function nearestNode(g: Grid, x: number, y: number): { ix: number; iy: number } {
  const ix = Math.max(0, Math.min(g.nx - 1, Math.round((x - g.minx) / g.step)));
  const iy = Math.max(0, Math.min(g.ny - 1, Math.round((y - g.miny) / g.step)));
  return { ix, iy };
}

// ------------------------------------------------------------------ Dijkstra（两种策略共用同一掩膜）

interface DijkstraResult {
  dist: Float64Array;
  prev: Int32Array;
}

const NEIGHBOURS: Array<[number, number, number]> = [
  [1, 0, 1],
  [-1, 0, 1],
  [0, 1, 1],
  [0, -1, 1],
  [1, 1, Math.SQRT2],
  [1, -1, Math.SQRT2],
  [-1, 1, Math.SQRT2],
  [-1, -1, Math.SQRT2],
];

function runDijkstra(g: Grid, source: number, policy: RoutePolicy, lambda: number): DijkstraResult {
  const n = g.nx * g.ny;
  const dist = new Float64Array(n).fill(Infinity);
  const prev = new Int32Array(n).fill(-1);
  const done = new Uint8Array(n);
  // 二叉堆（存 node 与 dist）
  const heapNode: number[] = [];
  const heapDist: number[] = [];
  const push = (node: number, d: number) => {
    let i = heapNode.length;
    heapNode.push(node);
    heapDist.push(d);
    while (i > 0) {
      const p = (i - 1) >> 1;
      if (heapDist[p] <= heapDist[i]) break;
      [heapNode[p], heapNode[i]] = [heapNode[i], heapNode[p]];
      [heapDist[p], heapDist[i]] = [heapDist[i], heapDist[p]];
      i = p;
    }
  };
  const pop = (): { node: number; d: number } | null => {
    if (heapNode.length === 0) return null;
    const node = heapNode[0];
    const d = heapDist[0];
    const lastNode = heapNode.pop() as number;
    const lastDist = heapDist.pop() as number;
    if (heapNode.length > 0) {
      heapNode[0] = lastNode;
      heapDist[0] = lastDist;
      let i = 0;
      for (;;) {
        const l = 2 * i + 1;
        const r = l + 1;
        let m = i;
        if (l < heapNode.length && heapDist[l] < heapDist[m]) m = l;
        if (r < heapNode.length && heapDist[r] < heapDist[m]) m = r;
        if (m === i) break;
        [heapNode[m], heapNode[i]] = [heapNode[i], heapNode[m]];
        [heapDist[m], heapDist[i]] = [heapDist[i], heapDist[m]];
        i = m;
      }
    }
    return { node, d };
  };

  dist[source] = 0;
  push(source, 0);
  const useRisk = policy === 'low_exposure' && lambda > 0 && g.rhoReference > 0;
  while (heapNode.length > 0) {
    const cur = pop();
    if (!cur) break;
    if (done[cur.node] === 1) continue;
    done[cur.node] = 1;
    const ix = cur.node % g.nx;
    const iy = Math.floor(cur.node / g.nx);
    for (const [dx, dy, w] of NEIGHBOURS) {
      const jx = ix + dx;
      const jy = iy + dy;
      if (jx < 0 || jy < 0 || jx >= g.nx || jy >= g.ny) continue;
      const nb = jy * g.nx + jx;
      if (g.blocked[nb] === 1) continue;
      // 8 邻域禁止对角穿角：两个正交邻格都必须可通行
      if (dx !== 0 && dy !== 0) {
        if (g.blocked[iy * g.nx + jx] === 1 || g.blocked[jy * g.nx + ix] === 1) continue;
      }
      let cost = w * g.step;
      if (useRisk) {
        const mid = nb; // 以目标节点密度近似中点密度
        cost = cost * (1 + (lambda * g.density[mid]) / g.rhoReference);
      }
      const nd = cur.d + cost;
      if (nd < dist[nb]) {
        dist[nb] = nd;
        prev[nb] = cur.node;
        push(nb, nd);
      }
    }
  }
  return { dist, prev };
}

function reconstruct(prev: Int32Array, source: number, target: number): number[] | null {
  if (target === source) return [source];
  const path: number[] = [];
  let cur = target;
  let guard = 0;
  while (cur !== -1 && guard < 100000) {
    path.push(cur);
    if (cur === source) break;
    cur = prev[cur];
    guard++;
  }
  if (path[path.length - 1] !== source) return null;
  return path.reverse();
}

// ------------------------------------------------------------------ 站点与接收点

export function mockSites(): Site[] {
  return PROBE_CANDIDATES.map((c) => ({
    site_id: c.id,
    roof_id: c.id,
    building_id: c.building_id,
    position_rd: [c.x, c.y] as [number, number],
    roof_nap_m: c.roof_nap_m,
    geometry_screen_status: 'passed' as const,
    rejection_reasons: [],
    permission_status: 'unknown' as const,
    capacity_assumed: null,
    cost_assumed: null,
  }));
}

export interface ReceiverDerivation {
  receivers: Receiver[];
  cellReceiver: Map<string, Receiver | null>;
  noReceiverCellIds: string[];
}

/**
 * MOCK 接收点匹配：在 16 个探针候选（合格屋顶池的**子集**）中，
 * 先找格内合格屋顶，再找距格中心 ≤100 m 的最近合格屋顶；无候选记 NO_RECEIVER。
 * 正式规则由后端 T04 从完整合格屋顶池生成，且与选中站点无关。
 */
export function deriveReceivers(sites: Site[]): ReceiverDerivation {
  const byRoof = new Map<string, Receiver>();
  const cellReceiver = new Map<string, Receiver | null>();
  const noReceiverCellIds: string[] = [];
  const MATCH_RADIUS_M = 100;

  for (const cell of CELLS) {
    const ring = (cell.polygon_rd.coordinates as number[][][])[0];
    const [x0, y0, x1, y1] = polygonBBox(ring);
    const cx = (x0 + x1) / 2;
    const cy = (y0 + y1) / 2;
    let best: { site: Site; dist: number; inside: boolean } | null = null;
    for (const s of sites) {
      const inside = pointInRing(s.position_rd[0], s.position_rd[1], ring);
      const dist = Math.hypot(s.position_rd[0] - cx, s.position_rd[1] - cy);
      if (!inside && dist > MATCH_RADIUS_M) continue;
      if (
        best === null ||
        (inside && !best.inside) ||
        (inside === best.inside && dist < best.dist)
      ) {
        best = { site: s, dist, inside };
      }
    }
    if (!best) {
      cellReceiver.set(cell.cell_id, null);
      noReceiverCellIds.push(cell.cell_id);
      continue;
    }
    const receiverId = `rcv-${best.site.site_id}`;
    let rcv = byRoof.get(receiverId);
    if (!rcv) {
      rcv = {
        receiver_id: receiverId,
        roof_id: best.site.roof_id,
        position_rd: [best.site.position_rd[0], best.site.position_rd[1]],
        roof_nap_m: best.site.roof_nap_m,
        matched_cells: [],
        last_leg_distance_m_proxy: null,
        evidence_status: 'assumed',
      };
      byRoof.set(receiverId, rcv);
    }
    rcv.matched_cells.push(cell.cell_id);
    rcv.last_leg_distance_m_proxy = Number(best.dist.toFixed(2));
    cellReceiver.set(cell.cell_id, rcv);
  }
  return { receivers: [...byRoof.values()], cellReceiver, noReceiverCellIds };
}

// ------------------------------------------------------------------ 路径与暴露

export interface RoutePairResult {
  outbound: Route | null;
  returnRoute: Route | null;
  reason: ErrorCode | null;
}

function verticalConflict(x: number, y: number, ownBuildingId: string, roofZ: number): boolean {
  for (let i = 0; i < BUILDINGS.length; i++) {
    const b = BUILDINGS[i];
    if (b.building_id === ownBuildingId) continue;
    const roof = b.roof_max_nap_m;
    if (roof === null || roof <= roofZ) continue;
    if (pointInRing(x, y, BUILDING_RINGS[i])) return true;
  }
  return false;
}

function exposureFor(
  g: Grid,
  params: MockParams,
  horizontalPath: number[][],
): ExposureMetrics {
  const step = g.step;
  const sampleStep = step / 2;
  let totalLen = 0;
  let knownLen = 0;
  let unknownLen = 0;
  let weightedDensity = 0;

  const corridor = new Uint8Array(g.nx * g.ny);
  const halfWidth = params.route.corridor_half_width_m;
  const discR = Math.ceil(halfWidth / step);

  const markCorridor = (x: number, y: number) => {
    const { ix, iy } = nearestNode(g, x, y);
    for (let j = Math.max(0, iy - discR); j <= Math.min(g.ny - 1, iy + discR); j++) {
      for (let i = Math.max(0, ix - discR); i <= Math.min(g.nx - 1, ix + discR); i++) {
        const nx = g.minx + i * step;
        const ny = g.miny + j * step;
        if (Math.hypot(nx - x, ny - y) <= halfWidth) corridor[j * g.nx + i] = 1;
      }
    }
  };

  for (let s = 1; s < horizontalPath.length; s++) {
    const a = horizontalPath[s - 1];
    const b = horizontalPath[s];
    const segLen = Math.hypot(b[0] - a[0], b[1] - a[1]);
    const n = Math.max(1, Math.ceil(segLen / sampleStep));
    for (let k = 0; k < n; k++) {
      const t = (k + 0.5) / n;
      const x = a[0] + (b[0] - a[0]) * t;
      const y = a[1] + (b[1] - a[1]) * t;
      const { ix, iy } = nearestNode(g, x, y);
      const idx = iy * g.nx + ix;
      const dl = segLen / n;
      totalLen += dl;
      if (g.unknown[idx] === 1) {
        unknownLen += dl;
      } else {
        knownLen += dl;
        weightedDensity += dl * g.density[idx];
      }
      markCorridor(x, y);
    }
  }

  let corridorNodes = 0;
  let unknownCorridorNodes = 0;
  const perCellArea = new Float64Array(CELLS.length);
  for (let idx = 0; idx < corridor.length; idx++) {
    if (corridor[idx] === 0) continue;
    corridorNodes++;
    if (g.unknown[idx] === 1) unknownCorridorNodes++;
    const ci = g.cellIndex[idx];
    if (ci >= 0) perCellArea[ci] += step * step;
  }

  let knownExposure = 0;
  for (let ci = 0; ci < CELLS.length; ci++) {
    const pop = CELLS[ci].population_count;
    if (pop === null) continue;
    knownExposure += (perCellArea[ci] / 10000) * pop;
  }

  const unknownLengthFraction = totalLen > 0 ? unknownLen / totalLen : 0;
  const unknownCorridorFraction = corridorNodes > 0 ? unknownCorridorNodes / corridorNodes : 0;
  const hasUnknown = unknownLengthFraction > 0 || unknownCorridorFraction > 0;

  const first = horizontalPath[0];
  const last = horizontalPath[horizontalPath.length - 1];
  const straight = Math.hypot(last[0] - first[0], last[1] - first[1]);
  const detour = straight > 0 ? totalLen / straight : null;

  return {
    evaluated: !hasUnknown,
    length_weighted_density: hasUnknown || knownLen <= 0 ? null : Number((weightedDensity / knownLen).toFixed(2)),
    corridor_population_est: hasUnknown ? null : Number(knownExposure.toFixed(1)),
    detour_ratio: detour === null ? null : Number(detour.toFixed(4)),
    known_exposure: Number(knownExposure.toFixed(1)),
    unknown_length_fraction: Number(unknownLengthFraction.toFixed(4)),
    unknown_corridor_area_fraction: Number(unknownCorridorFraction.toFixed(4)),
    assumed_exposure:
      params.route.allow_unknown_passage && params.route.unknown_upper_bound_proxy !== null && hasUnknown
        ? Number(
            (
              knownExposure +
              ((unknownCorridorNodes * step * step) / 10000) * params.route.unknown_upper_bound_proxy
            ).toFixed(1),
          )
        : null,
  };
}

function flightSeconds(
  params: MockParams,
  horizontalM: number,
  fromRoofZ: number,
  toRoofZ: number,
): { ok: boolean; seconds: number; groundSpeed: number } {
  const groundSpeed = params.aircraft.cruise_speed_mps - params.weather.wind_speed_mps;
  if (groundSpeed <= 0) return { ok: false, seconds: Infinity, groundSpeed };
  const cruise = params.route.cruise_nap_m;
  const climb = Math.max(0, cruise - fromRoofZ) / params.aircraft.climb_rate_mps;
  const descent = Math.max(0, cruise - toRoofZ) / params.aircraft.descent_rate_mps;
  const seconds =
    horizontalM / groundSpeed +
    climb +
    descent +
    params.aircraft.takeoff_s +
    params.aircraft.landing_s;
  return { ok: true, seconds, groundSpeed };
}

interface BuiltRoute {
  route: Route;
  horizontalPath: number[][];
}

function buildRoute(
  g: Grid,
  params: MockParams,
  from: { id: string; x: number; y: number; roofZ: number; buildingId: string },
  to: { id: string; x: number; y: number; roofZ: number; buildingId: string },
  policy: RoutePolicy,
  path: number[],
  inputHash: string,
  reverseGeometry = false,
): BuiltRoute {
  const cruise = params.route.cruise_nap_m;
  const nodes = path.map((idx) => [
    g.minx + (idx % g.nx) * g.step,
    g.miny + Math.floor(idx / g.nx) * g.step,
  ]);
  const horizontalPath: number[][] = [[from.x, from.y], ...nodes, [to.x, to.y]];
  if (reverseGeometry) horizontalPath.reverse();

  const polyline: number[][] = [];
  const startZ = reverseGeometry ? to.roofZ : from.roofZ;
  const endZ = reverseGeometry ? from.roofZ : to.roofZ;
  const startXY = reverseGeometry ? [to.x, to.y] : [from.x, from.y];
  const endXY = reverseGeometry ? [from.x, from.y] : [to.x, to.y];
  polyline.push([startXY[0], startXY[1], startZ]);
  polyline.push([startXY[0], startXY[1], cruise]);
  for (let i = 1; i < horizontalPath.length - 1; i++) {
    polyline.push([horizontalPath[i][0], horizontalPath[i][1], cruise]);
  }
  polyline.push([endXY[0], endXY[1], cruise]);
  polyline.push([endXY[0], endXY[1], endZ]);

  let horizontal = 0;
  for (let i = 1; i < polyline.length; i++) {
    horizontal += Math.hypot(polyline[i][0] - polyline[i - 1][0], polyline[i][1] - polyline[i - 1][1]);
  }
  const vertical = Math.abs(cruise - startZ) + Math.abs(cruise - endZ);
  const fl = flightSeconds(params, horizontal, startZ, endZ);

  const conflicts =
    (verticalConflict(startXY[0], startXY[1], reverseGeometry ? to.buildingId : from.buildingId, startZ)
      ? 1
      : 0) +
    (verticalConflict(endXY[0], endXY[1], reverseGeometry ? from.buildingId : to.buildingId, endZ) ? 1 : 0);

  const checks: RouteChecks = {
    obstacle_conflicts: conflicts,
    corner_cut: false,
    vertical_segment_ok: conflicts === 0,
    endpoint_connected: true,
    smoothed_revalidated: true,
    weather_ok: fl.ok && params.weather.wind_speed_mps <= params.aircraft.max_wind_mps ? true : false,
    payload_ok: params.goods.mass_kg_assumed <= params.aircraft.max_payload_kg ? true : false,
    endurance_ok: null,
    sla_ok: null,
  };

  const route: Route = {
    route_id: `rt-${policy}-${reverseGeometry ? 'ret' : 'out'}-${fnv1a(`${from.id}|${to.id}|${policy}|${params.route.cruise_nap_m}|${params.route.risk_lambda}`)}`,
    from_id: reverseGeometry ? to.id : from.id,
    to_id: reverseGeometry ? from.id : to.id,
    polyline_rd_nap: polyline as Array<[number, number, number]>,
    policy,
    cruise_nap_m: cruise,
    horizontal_m: Number(horizontal.toFixed(2)),
    vertical_m: Number(vertical.toFixed(2)),
    flight_s: fl.ok ? Number(fl.seconds.toFixed(2)) : 0,
    exposure_metrics: exposureFor(g, params, horizontalPath),
    checks,
    model_status: 'not_evaluated' as ModelStatus,
    evidence_status: 'unknown',
    input_hash: inputHash,
  };
  return { route, horizontalPath };
}

// ------------------------------------------------------------------ 网络

export interface MockNetworkBundle {
  network: NetworkResult;
  grid: Grid;
  params: MockParams;
  sites: Site[];
  receivers: Receiver[];
  cellReceiver: Map<string, Receiver | null>;
  /** key = `${siteId}|${receiverId}|${policy}` */
  routeIndex: Map<string, Route>;
  edgeIndex: Map<string, ServiceEdge>;
  notes: string[];
}

export function networkInputHash(params: MockParams): string {
  return `mock-${fnv1a(
    JSON.stringify({
      r: params.route,
      a: params.aircraft,
      g: params.goods,
      w: params.weather,
      sw: params.serviceWindowS,
      b: CASE_BUNDLE.bundle_hash,
    }),
  )}`;
}

export function deriveNetwork(params: MockParams): MockNetworkBundle {
  const started = performance.now();
  const grid = buildGrid(params);
  const sites = mockSites();
  const { receivers, cellReceiver, noReceiverCellIds } = deriveReceivers(sites);
  const inputHash = networkInputHash(params);
  const notes: string[] = [
    'MOCK 派生：障碍栅格使用显示用简化建筑轮廓，因此所有路径 model_status=not_evaluated，不构成模型内可行性结论。',
    'MOCK 派生：接收点仅在探针的 16 个候选中匹配（正式规则应使用完整合格屋顶池，且与选中站点无关）。',
    `MOCK 派生：ρ_reference = ${grid.rhoReference} 人/公顷（有效密度 P95）。`,
  ];

  // 每个站点跑一次 Dijkstra（两种策略各一次），覆盖全部接收点
  const dijkstra = new Map<string, DijkstraResult>();
  for (const site of sites) {
    const { ix, iy } = nearestNode(grid, site.position_rd[0], site.position_rd[1]);
    const src = nodeIndex(grid, ix, iy);
    dijkstra.set(`${site.site_id}|shortest`, runDijkstra(grid, src, 'shortest', 0));
    dijkstra.set(`${site.site_id}|low_exposure`, runDijkstra(grid, src, 'low_exposure', params.route.risk_lambda));
  }

  const routeIndex = new Map<string, Route>();
  const routes: Route[] = [];
  const buildingIdOfRoof = (roofId: string): string =>
    sites.find((s) => s.roof_id === roofId)?.building_id ?? roofId;
  const getRoute = (site: Site, rcv: Receiver, policy: RoutePolicy): Route | null => {
    const key = `${site.site_id}|${rcv.receiver_id}|${policy}`;
    const cached = routeIndex.get(key);
    if (cached) return cached;
    const dj = dijkstra.get(`${site.site_id}|${policy}`);
    if (!dj) return null;
    const { ix, iy } = nearestNode(grid, rcv.position_rd[0], rcv.position_rd[1]);
    const target = nodeIndex(grid, ix, iy);
    const src = nearestNode(grid, site.position_rd[0], site.position_rd[1]);
    const source = nodeIndex(grid, src.ix, src.iy);
    if (!Number.isFinite(dj.dist[target])) return null;
    const path = reconstruct(dj.prev, source, target);
    if (!path) return null;
    const built = buildRoute(
      grid,
      params,
      {
        id: site.site_id,
        x: site.position_rd[0],
        y: site.position_rd[1],
        roofZ: site.roof_nap_m,
        buildingId: site.building_id,
      },
      {
        id: rcv.receiver_id,
        x: rcv.position_rd[0],
        y: rcv.position_rd[1],
        roofZ: rcv.roof_nap_m,
        buildingId: buildingIdOfRoof(rcv.roof_id),
      },
      policy,
      path,
      inputHash,
    );
    routeIndex.set(key, built.route);
    routes.push(built.route);
    return built.route;
  };

  const getReturnRoute = (site: Site, rcv: Receiver, policy: RoutePolicy): Route | null => {
    const key = `${rcv.receiver_id}|${site.site_id}|${policy}`;
    const cached = routeIndex.get(key);
    if (cached) return cached;
    const out = getRoute(site, rcv, policy);
    if (!out) return null;
    // 静态对称模型允许共享反向几何；时间仍按各自方向计算
    const reversed = buildRoute(
      grid,
      params,
      {
        id: site.site_id,
        x: site.position_rd[0],
        y: site.position_rd[1],
        roofZ: site.roof_nap_m,
        buildingId: site.building_id,
      },
      {
        id: rcv.receiver_id,
        x: rcv.position_rd[0],
        y: rcv.position_rd[1],
        roofZ: rcv.roof_nap_m,
        buildingId: buildingIdOfRoof(rcv.roof_id),
      },
      policy,
      out.polyline_rd_nap
        .slice(2, out.polyline_rd_nap.length - 2)
        .map((p) => nearestNodeIndex(grid, p[0], p[1])),
      inputHash,
      true,
    );
    routeIndex.set(key, reversed.route);
    routes.push(reversed.route);
    return reversed.route;
  };

  const edges: ServiceEdge[] = [];
  const edgeIndex = new Map<string, ServiceEdge>();
  const cruise = params.route.cruise_nap_m;

  for (const site of sites) {
    for (const cell of CELLS) {
      const rcv = cellReceiver.get(cell.cell_id) ?? null;
      const reasons: ErrorCode[] = [];
      let mode: ServiceMode = 'flight';
      let outboundId: string | null = null;
      let returnId: string | null = null;
      let delivery: number | null = null;
      let sortie: number | null = null;

      if (!rcv) {
        reasons.push('NO_RECEIVER');
      } else if (rcv.roof_id === site.roof_id) {
        mode = 'local';
        const lastLeg = rcv.last_leg_distance_m_proxy ?? 0;
        delivery = params.aircraft.handover_s + lastLeg / LAST_LEG_SPEED_MPS;
      } else {
        const out = getRoute(site, rcv, params.route.policy);
        const ret = out ? getReturnRoute(site, rcv, params.route.policy) : null;
        if (!out || !ret) {
          reasons.push('NO_PATH');
        } else {
          outboundId = out.route_id;
          returnId = ret.route_id;
          sortie = Number((out.flight_s + ret.flight_s).toFixed(2));
          const lastLeg = rcv.last_leg_distance_m_proxy ?? 0;
          delivery =
            params.aircraft.loading_s + out.flight_s + params.aircraft.handover_s + lastLeg / LAST_LEG_SPEED_MPS;
          if (cruise <= site.roof_nap_m + params.route.vertical_clearance_m ||
              cruise <= rcv.roof_nap_m + params.route.vertical_clearance_m) {
            reasons.push('NO_PATH');
          }
          if (params.weather.wind_speed_mps > params.aircraft.max_wind_mps ||
              params.aircraft.cruise_speed_mps - params.weather.wind_speed_mps <= 0) {
            reasons.push('WEATHER_LIMIT');
          }
          if (params.goods.mass_kg_assumed > params.aircraft.max_payload_kg) reasons.push('PAYLOAD_LIMIT');
          if (sortie > params.aircraft.endurance_s * (1 - params.aircraft.reserve_ratio)) {
            reasons.push('ENDURANCE_LIMIT');
          }
          if (delivery > params.serviceWindowS) reasons.push('SLA_LIMIT');
        }
      }

      const edge: ServiceEdge = {
        candidate_id: site.site_id,
        cell_id: cell.cell_id,
        receiver_id: rcv ? rcv.receiver_id : null,
        service_mode: mode,
        outbound_id: outboundId,
        return_id: returnId,
        delivery_s_without_queue: delivery === null ? null : Number(delivery.toFixed(2)),
        sortie_flight_s: sortie,
        eligible: reasons.length === 0,
        reason_codes: reasons,
        input_hash: inputHash,
      };
      edges.push(edge);
      edgeIndex.set(`${site.site_id}|${cell.cell_id}`, edge);
    }
  }

  // 为 C 工作台的“同 OD 最短 vs 低暴露”对比补齐另一策略的去程路径
  // （接口假设：NetworkResult.routes 可能包含同一 OD 的两种策略，前端按 from_id/to_id/policy 分组）
  const otherPolicy: RoutePolicy = params.route.policy === 'shortest' ? 'low_exposure' : 'shortest';
  const pairs = new Set<string>();
  for (const e of edges) {
    if (e.outbound_id && e.receiver_id) pairs.add(`${e.candidate_id}|${e.receiver_id}`);
  }
  for (const key of pairs) {
    const [siteId, rcvId] = key.split('|');
    const site = sites.find((s) => s.site_id === siteId);
    const rcv = receivers.find((r) => r.receiver_id === rcvId);
    if (site && rcv) getRoute(site, rcv, otherPolicy);
  }

  const network: NetworkResult = {
    network_id: `net-mock-${inputHash}`,
    scenario_id: 'scenario-mock',
    case_id: CASE_BUNDLE.case_id,
    candidates: sites,
    receivers,
    cells: CELLS,
    routes,
    edges,
    grid_meta: {
      grid_step_m: grid.step,
      nx: grid.nx,
      ny: grid.ny,
      origin_rd: [grid.minx, grid.miny],
      rho_reference_per_ha: grid.rhoReference,
      unknown_impassable: !params.route.allow_unknown_passage,
      blocked_nodes: grid.blocked.reduce((a, b) => a + b, 0),
      mock: true,
    },
    warnings: [...notes, `无接收点需求格：${noReceiverCellIds.length} 个（NO_RECEIVER）。`],
    input_hash: inputHash,
    runtime_ms: Number((performance.now() - started).toFixed(1)),
  };

  return { network, grid, params, sites, receivers, cellReceiver, routeIndex, edgeIndex, notes };
}

function nearestNodeIndex(g: Grid, x: number, y: number): number {
  const { ix, iy } = nearestNode(g, x, y);
  return nodeIndex(g, ix, iy);
}

/** 末端交接距离 → 时间代理（假设步行速度，assumed）。 */
export const LAST_LEG_SPEED_MPS = 1.2;

// ------------------------------------------------------------------ 选址

interface CellOption {
  siteId: string;
  deliveryS: number;
  mode: ServiceMode;
}

function buildOptions(bundle: MockNetworkBundle): Map<string, CellOption[]> {
  const options = new Map<string, CellOption[]>();
  for (const cell of CELLS) options.set(cell.cell_id, []);
  for (const edge of bundle.network.edges) {
    if (!edge.eligible || edge.delivery_s_without_queue === null) continue;
    options.get(edge.cell_id)?.push({
      siteId: edge.candidate_id,
      deliveryS: edge.delivery_s_without_queue,
      mode: edge.service_mode,
    });
  }
  return options;
}

function evaluateSubset(
  selected: string[],
  options: Map<string, CellOption[]>,
  weights: Map<string, number>,
): {
  coveredWeight: number;
  totalWeight: number;
  weightedTime: number;
  assignments: Assignment[];
  coveredCells: string[];
} {
  const sel = new Set(selected);
  let coveredWeight = 0;
  let totalWeight = 0;
  let weightedTime = 0;
  const assignments: Assignment[] = [];
  const coveredCells: string[] = [];
  for (const cell of CELLS) {
    const w = weights.get(cell.cell_id) ?? 0;
    totalWeight += w;
    const opts = (options.get(cell.cell_id) ?? []).filter((o) => sel.has(o.siteId));
    if (opts.length === 0) continue;
    opts.sort((a, b) => a.deliveryS - b.deliveryS || a.siteId.localeCompare(b.siteId));
    const best = opts[0];
    coveredWeight += w;
    weightedTime += w * best.deliveryS;
    coveredCells.push(cell.cell_id);
    assignments.push({
      cell_id: cell.cell_id,
      site_id: best.siteId,
      service_mode: best.mode,
      delivery_s_without_queue: best.deliveryS,
      weight: w,
    });
  }
  return { coveredWeight, totalWeight, weightedTime, assignments, coveredCells };
}

function coverageMetrics(
  bundle: MockNetworkBundle,
  selected: string[],
  evalResult: ReturnType<typeof evaluateSubset>,
): CoverageMetrics {
  const sel = new Set(selected);
  const uncoveredByReason: Record<string, number> = {};
  let unknownCellCount = 0;
  let noReceiverCellCount = 0;
  for (const cell of CELLS) {
    if (cell.population_count === null) {
      unknownCellCount++;
      continue;
    }
    if (evalResult.coveredCells.includes(cell.cell_id)) continue;
    const w = cell.demand_weight;
    let reason = 'SITE_BUDGET';
    if (!bundle.cellReceiver.get(cell.cell_id)) {
      reason = 'NO_RECEIVER';
      noReceiverCellCount++;
    } else {
      const all = bundle.network.edges.filter((e) => e.cell_id === cell.cell_id);
      const reachable = all.some((e) => sel.has(e.candidate_id) && e.eligible);
      if (!reachable) {
        const codes = new Set<ErrorCode>();
        for (const e of all) for (const c of e.reason_codes) codes.add(c);
        if (codes.has('NO_PATH')) reason = 'NO_PATH';
        else if (codes.has('SLA_LIMIT')) reason = 'SLA_LIMIT';
        else if (codes.has('ENDURANCE_LIMIT')) reason = 'ENDURANCE_LIMIT';
        else if (codes.has('WEATHER_LIMIT')) reason = 'WEATHER_LIMIT';
        else if (codes.has('PAYLOAD_LIMIT')) reason = 'PAYLOAD_LIMIT';
        else reason = 'NO_ELIGIBLE_EDGE';
      }
    }
    uncoveredByReason[reason] = (uncoveredByReason[reason] ?? 0) + w;
  }
  return {
    total_weight: evalResult.totalWeight,
    covered_weight: evalResult.coveredWeight,
    coverage_ratio: evalResult.totalWeight > 0 ? evalResult.coveredWeight / evalResult.totalWeight : 0,
    uncovered_by_reason: uncoveredByReason,
    unknown_cell_count: unknownCellCount,
    no_receiver_cell_count: noReceiverCellCount,
    served_cell_count: evalResult.coveredCells.length,
  };
}

function combinations<T>(items: T[], k: number): T[][] {
  const out: T[][] = [];
  const cur: T[] = [];
  const rec = (start: number) => {
    if (cur.length === k) {
      out.push([...cur]);
      return;
    }
    for (let i = start; i < items.length; i++) {
      cur.push(items[i]);
      rec(i + 1);
      cur.pop();
    }
  };
  rec(0);
  return out;
}

export const MOCK_MAX_K = 6;

export function solveSiting(
  bundle: MockNetworkBundle,
  algorithm: SitingAlgorithm,
  k: number,
  opts: { forced?: string[]; disabled?: string[]; solutionId?: string } = {},
): Solution {
  const started = performance.now();
  const options = buildOptions(bundle);
  const weights = new Map(CELLS.map((c) => [c.cell_id, c.demand_weight]));
  const forced = opts.forced ?? bundle.params.siting.forced_sites;
  const disabled = new Set(opts.disabled ?? bundle.params.siting.disabled_sites);
  const allowed = bundle.sites.map((s) => s.site_id).filter((id) => !disabled.has(id) && !forced.includes(id));
  const kk = Math.max(0, Math.min(k, allowed.length + forced.length));

  let selected: string[] = [];
  let status: SolverStatus = SolverStatus.OPTIMAL;
  let message = '';

  if (algorithm === 'random') {
    const rnd = mulberry32(bundle.params.seed + 1000);
    const pool = [...allowed];
    const picked: string[] = [...forced];
    while (picked.length < kk && pool.length > 0) {
      const i = Math.floor(rnd() * pool.length);
      picked.push(pool.splice(i, 1)[0]);
    }
    selected = picked;
    status = SolverStatus.OPTIMAL;
    message = `MOCK 随机基线（seed=${bundle.params.seed}）：同一服务矩阵、同一 K 与停用条件下的随机子集。`;
  } else if (algorithm === 'greedy') {
    const picked = [...forced];
    let stoppedEarly = false;
    while (picked.length < kk) {
      let bestId: string | null = null;
      let bestGain = -1;
      let bestTime = Infinity;
      const base = evaluateSubset(picked, options, weights);
      for (const id of allowed) {
        if (picked.includes(id)) continue;
        const ev = evaluateSubset([...picked, id], options, weights);
        const gain = ev.coveredWeight - base.coveredWeight;
        const time = ev.weightedTime;
        if (gain > bestGain || (gain === bestGain && time < bestTime)) {
          bestGain = gain;
          bestTime = time;
          bestId = id;
        }
      }
      if (bestId === null) break;
      // 新增覆盖为 0 且不能改善时间时停止（规范 03 §5.2）
      if (bestGain === 0 && bestTime >= base.weightedTime) {
        stoppedEarly = true;
        break;
      }
      picked.push(bestId);
    }
    selected = picked;
    status = SolverStatus.OPTIMAL;
    message = stoppedEarly
      ? 'MOCK 贪心：新增覆盖为 0 且不能改善服务时间，提前停止。'
      : 'MOCK 贪心：先比较新增覆盖，再以服务时间改善作并列判据。';
  } else {
    if (kk > MOCK_MAX_K) {
      status = SolverStatus.LIMIT_REACHED;
      message = `MOCK 穷举上限 K≤${MOCK_MAX_K}；正式 MILP 由后端 HiGHS 求解。`;
      selected = [...forced];
    } else {
      let best: { subset: string[]; covered: number; time: number } | null = null;
      const need = kk - forced.length;
      const subsets = need <= 0 ? [[]] : combinations(allowed, need);
      for (const sub of subsets) {
        const candidate = [...forced, ...sub];
        const ev = evaluateSubset(candidate, options, weights);
        if (
          best === null ||
          ev.coveredWeight > best.covered ||
          (ev.coveredWeight === best.covered && ev.weightedTime < best.time)
        ) {
          best = { subset: candidate, covered: ev.coveredWeight, time: ev.weightedTime };
        }
      }
      selected = best ? best.subset : [...forced];
      message = `MOCK 穷举（${subsets.length} 个子集）代替两阶段 MILP：第一阶段最大覆盖，第二阶段在不损失覆盖下最小化加权交付时间；非 HiGHS 结果。`;
    }
  }

  const ev = evaluateSubset(selected, options, weights);
  const cov = coverageMetrics(bundle, selected, ev);
  const meanDelivery = ev.coveredWeight > 0 ? ev.weightedTime / ev.coveredWeight : 0;

  return {
    solution_id: opts.solutionId ?? `sol-mock-${algorithm}-k${kk}-${fnv1a(`${selected.join(',')}|${bundle.network.input_hash}`)}`,
    algorithm,
    selected_sites: selected,
    assignments: ev.assignments,
    objective: {
      covered_weight: ev.coveredWeight,
      total_weight: ev.totalWeight,
      coverage_ratio: cov.coverage_ratio,
      weighted_mean_delivery_s: Number(meanDelivery.toFixed(2)),
      weighted_total_delivery_s: Number(ev.weightedTime.toFixed(2)),
    },
    coverage_metrics: cov,
    status,
    solver_message: message,
    mip_gap: algorithm === 'milp' && status === SolverStatus.OPTIMAL ? 0 : null,
    dual_bound: null,
    runtime_ms: Number((performance.now() - started).toFixed(1)),
    stage_status: {
      stage1_coverage: algorithm === 'milp' ? 'mock_exhaustive_optimal' : 'baseline',
      stage2_service_cost: algorithm === 'milp' ? 'mock_exhaustive_optimal' : 'min_time_assignment',
      post_check: 'assignments_recomputed_from_same_matrix',
    },
    input_hash: bundle.network.input_hash,
  };
}

// ------------------------------------------------------------------ 决策

export function deriveAddOne(bundle: MockNetworkBundle, parent: Solution): DecisionResult {
  const options = buildOptions(bundle);
  const weights = new Map(CELLS.map((c) => [c.cell_id, c.demand_weight]));
  const base = evaluateSubset(parent.selected_sites, options, weights);
  let best: { id: string; gain: number; time: number; solution: Solution } | null = null;
  for (const site of bundle.sites) {
    if (parent.selected_sites.includes(site.site_id)) continue;
    const subset = [...parent.selected_sites, site.site_id];
    const ev = evaluateSubset(subset, options, weights);
    const gain = ev.coveredWeight - base.coveredWeight;
    if (
      best === null ||
      gain > best.gain ||
      (gain === best.gain && ev.weightedTime < best.time) ||
      (gain === best.gain && ev.weightedTime === best.time && site.site_id < best.id)
    ) {
      best = { id: site.site_id, gain, time: ev.weightedTime, solution: solveSiting(bundle, 'milp', subset.length, { forced: subset, solutionId: `sol-mock-addone-${site.site_id}` }) };
    }
  }
  const chosen = best ?? null;
  const solution = chosen
    ? chosen.solution
    : solveSiting(bundle, 'milp', parent.selected_sites.length, { forced: parent.selected_sites });
  const baseMean = base.coveredWeight > 0 ? base.weightedTime / base.coveredWeight : 0;
  const newMean = solution.objective.weighted_mean_delivery_s;
  return {
    decision_id: `dec-mock-addone-${fnv1a(parent.solution_id)}`,
    kind: 'add_one',
    parent_solution_id: parent.solution_id,
    fixed_conditions: {
      parent_selected_sites: parent.selected_sites,
      method: '固定原站点集合，只枚举新增 1 个合格候选',
      network_input_hash: bundle.network.input_hash,
    },
    solution,
    deltas: {
      covered_weight_delta: solution.coverage_metrics.covered_weight - parent.coverage_metrics.covered_weight,
      coverage_ratio_delta: solution.coverage_metrics.coverage_ratio - parent.coverage_metrics.coverage_ratio,
      weighted_mean_delivery_s_delta: Number((newMean - baseMean).toFixed(2)),
      served_cell_count_delta: solution.coverage_metrics.served_cell_count - parent.coverage_metrics.served_cell_count,
    },
    notes: [
      '这是增量建设口径（固定原集合），与“全部重选 K+1”的重新规划口径分开显示。',
      chosen ? `边际收益最高的候选：${chosen.id}。` : '没有可新增的候选。',
    ],
  };
}

export function deriveForceSite(bundle: MockNetworkBundle, parent: Solution, siteId: string): DecisionResult {
  const solution = solveSiting(bundle, 'milp', parent.selected_sites.length, {
    forced: [siteId],
    solutionId: `sol-mock-force-${fnv1a(siteId)}`,
  });
  return {
    decision_id: `dec-mock-force-${fnv1a(`${parent.solution_id}|${siteId}`)}`,
    kind: 'force_site',
    parent_solution_id: parent.solution_id,
    fixed_conditions: {
      forced_site: siteId,
      k: parent.selected_sites.length,
      network_input_hash: bundle.network.input_hash,
    },
    solution,
    deltas: {
      covered_weight_delta: solution.coverage_metrics.covered_weight - parent.coverage_metrics.covered_weight,
      coverage_ratio_delta: solution.coverage_metrics.coverage_ratio - parent.coverage_metrics.coverage_ratio,
      weighted_mean_delivery_s_delta: Number(
        (solution.objective.weighted_mean_delivery_s - parent.objective.weighted_mean_delivery_s).toFixed(2),
      ),
    },
    notes: [
      '同一场景添加 x_i=1 后重解同一模型；差值为实算结果，不是模板解释。',
      'MOCK 用穷举代替 MILP；正式结果由后端给出，超时只能报告可行差异。',
    ],
  };
}

export function deriveOutage(bundle: MockNetworkBundle, parent: Solution, siteId: string): DecisionResult {
  const remaining = parent.selected_sites.filter((s) => s !== siteId);
  const others = bundle.sites.map((s) => s.site_id).filter((s) => !remaining.includes(s));
  const solution = solveSiting(bundle, 'milp', remaining.length, {
    forced: remaining,
    disabled: others,
    solutionId: `sol-mock-outage-${fnv1a(siteId)}`,
  });
  return {
    decision_id: `dec-mock-outage-${fnv1a(`${parent.solution_id}|${siteId}`)}`,
    kind: 'outage',
    parent_solution_id: parent.solution_id,
    fixed_conditions: {
      failed_site: siteId,
      remaining_built_sites: remaining,
      new_sites_allowed: false,
      fleet_moves_with_failed_site: true,
      receiver_unavailable: false,
      network_input_hash: bundle.network.input_hash,
    },
    solution,
    deltas: {
      covered_weight_delta: solution.coverage_metrics.covered_weight - parent.coverage_metrics.covered_weight,
      coverage_ratio_delta: solution.coverage_metrics.coverage_ratio - parent.coverage_metrics.coverage_ratio,
      weighted_mean_delivery_s_delta: Number(
        (solution.objective.weighted_mean_delivery_s - parent.objective.weighted_mean_delivery_s).toFixed(2),
      ),
    },
    notes: [
      '只允许其余已建站重新分配；不新增站点、不迁移无人机。',
      '接收屋顶仍开放（发运能力失效 ≠ 屋顶整体不可用）。',
      '长期重新选址是另一个方案，不混入即时恢复指标。',
    ],
  };
}

// ------------------------------------------------------------------ 任务集

export function deriveTaskSet(bundle: MockNetworkBundle, ordersPer100: number, seed: number): TaskSet {
  const tasks: Task[] = [];
  const window = bundle.params.simulation.release_window_s;
  let globalIndex = 0;
  for (const cell of CELLS) {
    if (cell.population_count === null) continue; // unknown 人口不生成需求，也不补 0
    const orders = Math.round((cell.population_count * ordersPer100) / 100);
    for (let i = 0; i < orders; i++) {
      const release = Number((((i + 0.5) / Math.max(1, orders)) * window).toFixed(1));
      tasks.push({
        task_id: `task-${cell.cell_id}-${String(i + 1).padStart(3, '0')}`,
        cell_id: cell.cell_id,
        quantity: 1,
        volume_cm3: bundle.params.goods.volume_cm3_assumed,
        mass_kg_assumed: bundle.params.goods.mass_kg_assumed,
        release_s: release,
        due_s: Number((release + bundle.params.serviceWindowS).toFixed(1)),
        priority: 1 + (globalIndex % 3),
        assigned_site: null,
        drone_id: null,
        status: 'released',
        reason: null,
      });
      globalIndex++;
    }
  }
  tasks.sort((a, b) => a.release_s - b.release_s || a.task_id.localeCompare(b.task_id));
  const hash = `mock-tasks-${fnv1a(JSON.stringify({ t: tasks.map((t) => [t.task_id, t.release_s]), o: ordersPer100, s: seed }))}`;
  return {
    task_set_id: `ts-mock-${hash}`,
    scenario_id: bundle.network.scenario_id,
    case_id: bundle.network.case_id,
    tasks,
    params: {
      orders_per_100_residents_per_day: ordersPer100,
      seed,
      service_window_s: bundle.params.serviceWindowS,
      unknown_population_cells_excluded: CELLS.filter((c) => c.population_count === null).map((c) => c.cell_id),
      note: '合成需求：按人口代理与强度参数生成，不是真实订单。',
    },
    hash,
    generated_at: '2026-12-14T00:00:00Z',
  };
}

// ------------------------------------------------------------------ 仿真（最小确定性离散事件）

interface DroneState {
  droneId: string;
  siteId: string;
  freeAt: number;
}

/** 未覆盖网格的拒绝原因：优先用已选站点的边原因，其次用全部候选的原因。 */
function rejectReasonForCell(
  bundle: MockNetworkBundle,
  cellId: string,
  selectedSites: string[],
): ErrorCode {
  if (!bundle.cellReceiver.get(cellId)) return 'NO_RECEIVER';
  const selected = new Set(selectedSites);
  const edges = bundle.network.edges.filter((e) => e.cell_id === cellId);
  const fromSelected = edges.filter((e) => selected.has(e.candidate_id));
  for (const group of [fromSelected, edges]) {
    for (const e of group) {
      if (e.reason_codes.length > 0) return e.reason_codes[0];
    }
  }
  return 'NO_PATH';
}

export function deriveSimulation(
  bundle: MockNetworkBundle,
  solution: Solution,
  taskSet: TaskSet,
  config: SimulationConfig,
): SimulationResult {
  const started = performance.now();
  const assignmentByCell = new Map(solution.assignments.map((a) => [a.cell_id, a]));
  const edgeOf = (siteId: string, cellId: string) => bundle.edgeIndex.get(`${siteId}|${cellId}`);
  const routeOf = (routeId: string | null) =>
    routeId ? (bundle.network.routes.find((r) => r.route_id === routeId) ?? null) : null;

  const events: Event[] = [];
  let seq = 0;
  const push = (
    time: number,
    type: EventType,
    taskId: string | null,
    droneId: string | null,
    siteId: string | null,
    payload: Record<string, unknown>,
  ) => {
    events.push({
      event_id: `ev-${String(seq).padStart(5, '0')}`,
      time_s: Number(time.toFixed(2)),
      sequence: seq,
      type,
      task_id: taskId,
      drone_id: droneId,
      site_id: siteId,
      payload,
    });
    seq++;
  };

  const taskStates: Task[] = taskSet.tasks.map((t) => ({ ...t }));

  const drones: DroneState[] = [];
  for (const siteId of solution.selected_sites) {
    for (let i = 0; i < config.fleet_per_site; i++) {
      drones.push({ droneId: `${siteId}#${i + 1}`, siteId, freeAt: 0 });
    }
  }

  // 本地交接任务：不占无人机资源
  const flightTasks: Task[] = [];
  for (const task of taskStates) {
    const asg = assignmentByCell.get(task.cell_id);
    push(task.release_s, 'released', task.task_id, null, null, { cell_id: task.cell_id });
    if (!asg) {
      task.status = 'rejected';
      task.reason = rejectReasonForCell(bundle, task.cell_id, solution.selected_sites);
      push(task.release_s, 'rejected', task.task_id, null, null, { reason: task.reason });
      continue;
    }
    task.assigned_site = asg.site_id;
    push(task.release_s, 'assigned', task.task_id, null, asg.site_id, { site_id: asg.site_id });
    if (asg.service_mode === 'local') {
      const handoverAt = task.release_s + bundle.params.aircraft.handover_s;
      const deliveredAt = handoverAt + (asg.delivery_s_without_queue - bundle.params.aircraft.handover_s);
      push(handoverAt, 'local_handover', task.task_id, null, asg.site_id, { mode: 'local' });
      push(deliveredAt, 'delivered', task.task_id, null, asg.site_id, { mode: 'local' });
      task.status = deliveredAt > task.due_s ? 'overdue' : 'delivered';
      if (task.status === 'overdue') push(deliveredAt, 'overdue', task.task_id, null, asg.site_id, {});
      continue;
    }
    flightTasks.push(task);
  }

  // 飞行任务：按站点排队（事件驱动：无人机空闲且队列中有已释放任务时才取单）
  const queues = new Map<string, Task[]>();
  for (const t of flightTasks) {
    const siteId = t.assigned_site as string;
    if (!queues.has(siteId)) queues.set(siteId, []);
    (queues.get(siteId) as Task[]).push(t);
    push(t.release_s, 'queued', t.task_id, null, siteId, { site_id: siteId });
  }

  let peakQueue = 0;
  const horizon = config.horizon_s;
  const pickFrom = (waiting: Task[]): Task => {
    if (config.queue_policy === 'priority') {
      waiting.sort(
        (a, b) => b.priority - a.priority || a.release_s - b.release_s || a.task_id.localeCompare(b.task_id),
      );
    } else {
      waiting.sort((a, b) => a.release_s - b.release_s || a.task_id.localeCompare(b.task_id));
    }
    return waiting.shift() as Task;
  };

  for (const [siteId, queue] of queues) {
    const siteDrones = drones.filter((d) => d.siteId === siteId);
    if (siteDrones.length === 0) {
      for (const t of queue) {
        t.status = 'unfinished';
        t.reason = 'UNSUPPORTED_CAPABILITY';
        push(t.release_s, 'unfinished', t.task_id, null, siteId, { reason: 'no_drone_at_site' });
      }
      continue;
    }
    const pending = [...queue].sort((a, b) => a.release_s - b.release_s);
    const waiting: Task[] = [];
    let pi = 0;
    for (let guard = 0; guard < 100000; guard++) {
      const drone = siteDrones.reduce((a, b) => (a.freeAt <= b.freeAt ? a : b));
      let t = drone.freeAt;
      while (pi < pending.length && pending[pi].release_s <= t) waiting.push(pending[pi++]);
      if (waiting.length === 0) {
        if (pi >= pending.length) break;
        t = Math.max(t, pending[pi].release_s);
        while (pi < pending.length && pending[pi].release_s <= t) waiting.push(pending[pi++]);
      }
      peakQueue = Math.max(peakQueue, waiting.length);
      const next = pickFrom(waiting);
      // 任务不能早于自身释放时间开始（无人机空闲时间可能早于任务释放）
      const startAt = Math.max(t, next.release_s);
      const edge = edgeOf(siteId, next.cell_id);
      const outRoute = edge ? routeOf(edge.outbound_id) : null;
      const retRoute = edge ? routeOf(edge.return_id) : null;
      if (!edge || !edge.eligible || !outRoute || !retRoute) {
        next.status = 'rejected';
        next.reason = edge?.reason_codes[0] ?? 'NO_PATH';
        push(startAt, 'rejected', next.task_id, drone.droneId, siteId, { reason: next.reason });
        continue;
      }
      if (startAt > horizon) {
        next.status = 'unfinished';
        push(startAt, 'unfinished', next.task_id, drone.droneId, siteId, { reason: 'horizon' });
        continue;
      }
      next.drone_id = drone.droneId;
      const loadEnd = startAt + bundle.params.aircraft.loading_s;
      push(startAt, 'loading', next.task_id, drone.droneId, siteId, { leg: 'ground', site_id: siteId });
      const takeoffAt = loadEnd;
      push(takeoffAt, 'takeoff', next.task_id, drone.droneId, siteId, {
        leg: 'outbound',
        route_id: outRoute.route_id,
        progress: 0,
      });
      const arriveAt = takeoffAt + outRoute.flight_s;
      push(arriveAt, 'handover', next.task_id, drone.droneId, siteId, {
        leg: 'outbound',
        route_id: outRoute.route_id,
        progress: 1,
      });
      const lastLeg = bundle.cellReceiver.get(next.cell_id)?.last_leg_distance_m_proxy ?? 0;
      const deliveredAt = arriveAt + bundle.params.aircraft.handover_s + lastLeg / LAST_LEG_SPEED_MPS;
      push(deliveredAt, 'delivered', next.task_id, drone.droneId, siteId, {
        leg: 'ground',
        receiver_id: edge.receiver_id,
      });
      next.status = deliveredAt > next.due_s ? 'overdue' : 'delivered';
      if (next.status === 'overdue') push(deliveredAt, 'overdue', next.task_id, drone.droneId, siteId, {});
      // 保守默认：地面等待末端交付完成再返程
      const returnTakeoff = deliveredAt;
      push(returnTakeoff, 'returning', next.task_id, drone.droneId, siteId, {
        leg: 'return',
        route_id: retRoute.route_id,
        progress: 0,
      });
      const landedAt = returnTakeoff + retRoute.flight_s;
      push(landedAt, 'landed', next.task_id, drone.droneId, siteId, {
        leg: 'return',
        route_id: retRoute.route_id,
        progress: 1,
      });
      const turnaroundAt = landedAt + bundle.params.aircraft.turnaround_s;
      push(turnaroundAt, 'turnaround_complete', next.task_id, drone.droneId, siteId, { leg: 'ground' });
      drone.freeAt = turnaroundAt;
    }
  }

  events.sort((a, b) => a.time_s - b.time_s || a.sequence - b.sequence);
  events.forEach((e, i) => {
    e.sequence = i;
    e.event_id = `ev-${String(i).padStart(5, '0')}`;
  });

  const delivered = taskStates.filter((t) => t.status === 'delivered' || t.status === 'overdue');
  const deliveryTimes = delivered.map((t) => {
    const ev = events.filter((e) => e.task_id === t.task_id && e.type === 'delivered')[0];
    return ev ? ev.time_s - t.release_s : 0;
  });
  const sortedTimes = [...deliveryTimes].sort((a, b) => a - b);
  const p90 = sortedTimes.length > 0 ? sortedTimes[Math.min(sortedTimes.length - 1, Math.floor(sortedTimes.length * 0.9))] : null;
  const mean = sortedTimes.length > 0 ? sortedTimes.reduce((a, b) => a + b, 0) / sortedTimes.length : null;

  const metrics: SimulationMetrics = {
    released: taskStates.length,
    delivered: delivered.length,
    on_time: taskStates.filter((t) => t.status === 'delivered').length,
    rejected: taskStates.filter((t) => t.status === 'rejected').length,
    overdue: taskStates.filter((t) => t.status === 'overdue').length,
    unfinished: taskStates.filter((t) => t.status === 'unfinished').length,
    local_delivered: delivered.filter((t) => {
      const asg = assignmentByCell.get(t.cell_id);
      return asg?.service_mode === 'local';
    }).length,
    flight_delivered: delivered.filter((t) => {
      const asg = assignmentByCell.get(t.cell_id);
      return asg?.service_mode === 'flight';
    }).length,
    completion_rate: taskStates.length > 0 ? delivered.length / taskStates.length : 0,
    on_time_rate: taskStates.length > 0 ? taskStates.filter((t) => t.status === 'delivered').length / taskStates.length : 0,
    on_time_rate_of_delivered:
      delivered.length > 0 ? taskStates.filter((t) => t.status === 'delivered').length / delivered.length : null,
    mean_delivery_s: mean === null ? null : Number(mean.toFixed(1)),
    p90_delivery_s: p90 === null ? null : Number(p90.toFixed(1)),
    delivered_sample: delivered.length,
    total_drones: drones.length,
    peak_queue: peakQueue,
  };

  return {
    result_id: `sim-mock-${fnv1a(`${solution.solution_id}|${taskSet.hash}|${JSON.stringify(config)}`)}`,
    solution_id: solution.solution_id,
    task_set_id: taskSet.task_set_id,
    scenario_id: bundle.network.scenario_id,
    events,
    task_states: taskStates,
    metrics,
    config,
    input_hash: `${solution.input_hash}|${taskSet.hash}`,
    runtime_ms: Number((performance.now() - started).toFixed(1)),
  };
}

/** 探针实测路径（真实证据），仅用于 C 工作台的“研究探针实测”对照。 */
export function probeRouteEvidence(): {
  fromCandidateId: string;
  toCellId: string;
  polyline: number[][];
  shortestM: number;
  riskWeightedM: number;
  riskXY: number[][];
  shortestXY: number[][];
  cruiseNapM: number;
  riskWeight: number;
  notes: string[];
} {
  const rc = PROBE.algorithm_probe.route_comparison;
  const from = PROBE_CANDIDATES.find(
    (c) => Math.hypot(c.x - rc.shortest_xy[0][0], c.y - rc.shortest_xy[0][1]) < 10,
  );
  const polyline: number[][] = [];
  if (from) {
    polyline.push([from.x, from.y, from.roof_nap_m]);
    polyline.push([from.x, from.y, rc.cruise_nap_m]);
  }
  for (const p of rc.shortest_xy) polyline.push([p[0], p[1], rc.cruise_nap_m]);
  return {
    fromCandidateId: from?.id ?? 'unknown',
    toCellId: 'cell-rd-84300-447100',
    polyline,
    shortestM: rc.shortest_m,
    riskWeightedM: rc.risk_weighted_m,
    riskXY: rc.risk_xy,
    shortestXY: rc.shortest_xy,
    cruiseNapM: rc.cruise_nap_m,
    riskWeight: rc.risk_weight,
    notes: [
      '研究探针实测：起点为候选屋面，终点为需求格中心（250 m 距离阈值口径），与正式“站点→接收屋面”OD 不同。',
      '探针只验证水平栅格可行性，未验证竖直起终段；因此不能称为模型内路径可行。',
      'risk_weighted_m 为广义米代价（λ=3），探针中与最短长度数值相同。',
    ],
  };
}
