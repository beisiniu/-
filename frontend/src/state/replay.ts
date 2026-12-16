/**
 * 事件回放：完全由后端事件驱动；位置由真实事件 + 后端三维路线派生。
 * 倍速与暂停只改变“时钟推进速度”，不改变任何计算结果（回放不重新计算）。
 *
 * 真实后端事件语义（已按 simulation 运行实跑核对）：
 *   released(t, payload.cell_id) → assigned(site_id, payload.service_mode/outbound_s/return_s)
 *   → queued → loading → takeoff(t, payload.outbound_s)
 *   → outbound(t, payload.remaining_s)  // 飞行中标记，不改变位置
 *   → handover(t, payload.handover_s/last_leg_s)   // 到达接收屋顶
 *   → delivered(t) → returning(t, payload.return_s) → landed(t) → turnaround_complete(t)
 *   local 任务：released → assigned(service_mode=local) → local_handover → delivered（无无人机、不生成飞行器）
 *   拒绝任务：released → rejected(payload.reason)（无无人机）
 *
 * R06/FE-3 修正：缺少路线时 **不再退化为直线**（旧实现会画一条直线飞过建筑）。
 * 缺路线的航段标记为 kind='missing'，该航段不生成空间位置（无人机在此时段不可见）并输出缺失说明。
 */
import type { Event, Receiver, Route, ServiceEdge, Site } from '../types/contract';
import { pointAlongPolyline } from '../geo/geometry';

export type Xyz = [number, number, number];

export interface TrackSegment {
  kind: 'move' | 'hold' | 'missing';
  t0: number;
  t1: number;
  taskId: string | null;
  routeId: string | null;
  leg: 'outbound' | 'return' | 'ground';
  /** hold 时为固定位置；move 时为首点；missing 时为 null（不可定位）。 */
  position: Xyz | null;
  /** move 时为后端真实三维折线；hold 为 [pos,pos]；missing 为 null。 */
  path: Xyz[] | null;
  missingReason?: string;
}

export interface ReplayContext {
  sites: Site[];
  receivers: Receiver[];
  routes: Map<string, Route>;
  /** `${candidate_id}|${cell_id}` → 服务边（去程/返程路径 id）。 */
  edges: Map<string, ServiceEdge>;
  horizon: number;
}

export interface DroneTrack {
  droneId: string;
  siteId: string;
  segments: TrackSegment[];
}

export interface MissingLeg {
  droneId: string;
  taskId: string | null;
  leg: 'outbound' | 'return';
  siteId: string | null;
  cellId: string | null;
  t0: number;
  t1: number;
  reason: string;
}

export interface ReplayModel {
  tracks: DroneTrack[];
  missing: MissingLeg[];
}

function sitePosition(ctx: ReplayContext, siteId: string | null): Xyz {
  const s = ctx.sites.find((x) => x.site_id === siteId);
  return s ? [s.position_rd[0], s.position_rd[1], s.roof_nap_m] : [0, 0, 0];
}

function pathOf(route: Route | undefined): Xyz[] | null {
  if (!route || !Array.isArray(route.polyline_rd_nap) || route.polyline_rd_nap.length < 2) return null;
  return route.polyline_rd_nap.map((p) => [p[0], p[1], p[2] ?? 0] as Xyz);
}

function num(v: unknown): number | null {
  return typeof v === 'number' && Number.isFinite(v) ? v : null;
}

/**
 * 按（站点, 需求格）解析去程/返程路径。
 * 找不到路线时返回 path=null（绝不返回两点直线兜底）。
 */
function resolveLegPath(
  ctx: ReplayContext,
  siteId: string | null,
  cellId: string | null,
  leg: 'outbound' | 'return',
  explicitRouteId: string | null,
): { path: Xyz[] | null; routeId: string | null } {
  const edge = siteId && cellId ? ctx.edges.get(`${siteId}|${cellId}`) : undefined;
  const routeId = explicitRouteId ?? (leg === 'outbound' ? edge?.outbound_id ?? null : edge?.return_id ?? null);
  const route = routeId ? ctx.routes.get(routeId) : undefined;
  const path = pathOf(route);
  if (path) return { path, routeId };
  return { path: null, routeId };
}

export function buildReplay(events: Event[], ctx: ReplayContext): ReplayModel {
  const taskCell = new Map<string, string>();
  for (const e of events) {
    if (e.task_id && typeof e.payload.cell_id === 'string') taskCell.set(e.task_id, e.payload.cell_id);
  }

  const byDrone = new Map<string, Event[]>();
  for (const e of events) {
    // local 任务与拒单没有 drone_id：不会生成飞行器。
    if (!e.drone_id) continue;
    const list = byDrone.get(e.drone_id) ?? [];
    list.push(e);
    byDrone.set(e.drone_id, list);
  }

  const tracks: DroneTrack[] = [];
  const missing: MissingLeg[] = [];
  for (const [droneId, evs] of byDrone) {
    evs.sort((a, b) => a.time_s - b.time_s || a.sequence - b.sequence);
    const siteId = evs.find((e) => e.site_id)?.site_id ?? droneId.replace(/[-#]D?\d+$/, '');
    const sitePos = sitePosition(ctx, siteId);
    const segments: TrackSegment[] = [];
    let cursor = 0;
    /** 当前可定位位置；null 表示处于缺路线航段，位置未知。 */
    let pos: Xyz | null = sitePos;

    const hold = (until: number, at: Xyz | null, taskId: string | null) => {
      if (until > cursor) {
        segments.push({
          kind: 'hold',
          t0: cursor,
          t1: until,
          taskId,
          routeId: null,
          leg: 'ground',
          position: at,
          path: at ? [at, at] : null,
        });
        cursor = until;
      }
    };

    const nextTime = (from: number, types: string[]): number | null => {
      for (let i = from + 1; i < evs.length; i++) {
        if (types.includes(evs[i].type)) return evs[i].time_s;
      }
      return null;
    };

    for (let i = 0; i < evs.length; i++) {
      const e = evs[i];
      const cellId = e.task_id ? taskCell.get(e.task_id) ?? null : null;
      if (e.type === 'takeoff' || e.type === 'returning') {
        const leg: 'outbound' | 'return' = e.type === 'takeoff' ? 'outbound' : 'return';
        const explicit = typeof e.payload.route_id === 'string' ? e.payload.route_id : null;
        const { path, routeId } = resolveLegPath(ctx, e.site_id ?? siteId, cellId, leg, explicit);
        const duration =
          leg === 'outbound'
            ? num(e.payload.outbound_s) ?? (nextTime(i, ['handover', 'delivered']) ?? e.time_s) - e.time_s
            : num(e.payload.return_s) ?? (nextTime(i, ['landed', 'delivered']) ?? e.time_s) - e.time_s;
        const t1 = Math.max(e.time_s + Math.max(duration, 0), e.time_s + 1e-6);
        hold(e.time_s, pos, e.task_id);
        if (!path) {
          const reason =
            leg === 'outbound'
              ? `缺去程路线（站点 ${e.site_id ?? siteId ?? '—'} → 需求格 ${cellId ?? '—'}）`
              : `缺返程路线（需求格 ${cellId ?? '—'} → 站点 ${e.site_id ?? siteId ?? '—'}）`;
          segments.push({
            kind: 'missing',
            t0: e.time_s,
            t1,
            taskId: e.task_id,
            routeId,
            leg,
            position: null,
            path: null,
            missingReason: reason,
          });
          missing.push({
            droneId,
            taskId: e.task_id,
            leg,
            siteId: e.site_id ?? siteId,
            cellId,
            t0: e.time_s,
            t1,
            reason,
          });
          cursor = t1;
          // 缺路线：该航段不推导位置；之后保持“未知”直到有 landed 等明确落回站点的后续事件。
          pos = null;
        } else {
          segments.push({
            kind: 'move',
            t0: e.time_s,
            t1,
            taskId: e.task_id,
            routeId,
            leg,
            position: pos ?? path[0],
            path,
          });
          cursor = t1;
          pos = leg === 'outbound' ? path[path.length - 1] : sitePos;
        }
      } else if (e.type === 'landed') {
        hold(e.time_s, pos, e.task_id);
        pos = sitePos;
      } else if (e.type === 'turnaround_complete' || e.type === 'assigned') {
        // assigned 可能在站等待（有明确站点）；若位置未知且事件带站点，则回到站点。
        if (pos === null && e.site_id) pos = sitePosition(ctx, e.site_id);
        hold(e.time_s, pos, e.task_id);
      } else {
        hold(e.time_s, pos, e.task_id);
      }
    }
    if (cursor < ctx.horizon) {
      segments.push({
        kind: 'hold',
        t0: cursor,
        t1: ctx.horizon,
        taskId: null,
        routeId: null,
        leg: 'ground',
        position: pos,
        path: pos ? [pos, pos] : null,
      });
    }
    tracks.push({ droneId, siteId, segments });
  }
  return { tracks, missing };
}

/** 兼容旧调用：只要 tracks。 */
export function buildTracks(events: Event[], ctx: ReplayContext): DroneTrack[] {
  return buildReplay(events, ctx).tracks;
}

export interface DroneState {
  droneId: string;
  siteId: string;
  /** null = 当前处于缺路线航段（位置未知，不显示飞行器）。 */
  position: Xyz | null;
  busy: boolean;
  taskId: string | null;
  leg: 'outbound' | 'return' | 'ground';
  /** 当前航段移动方向（度，0=正北，顺时针）用于方向性符号。 */
  headingDeg: number | null;
  missing: boolean;
  /** 事件间位置插值（非实测遥测）。 */
  interpolated: boolean;
}

function headingOf(path: Xyz[] | null): number | null {
  if (!path || path.length < 2) return null;
  // 取首段水平方向（0=北，顺时针）
  for (let i = 1; i < path.length; i++) {
    const dx = path[i][0] - path[i - 1][0];
    const dy = path[i][1] - path[i - 1][1];
    if (Math.hypot(dx, dy) > 0.3) return (Math.atan2(dx, dy) * 180) / Math.PI;
  }
  return null;
}

export function droneStatesAt(tracks: DroneTrack[], t: number): DroneState[] {
  return tracks.map((tr) => {
    const seg =
      tr.segments.find((s) => t >= s.t0 && t < s.t1) ??
      (t < (tr.segments[0]?.t0 ?? 0) ? tr.segments[0] : tr.segments[tr.segments.length - 1]);
    if (!seg) {
      return {
        droneId: tr.droneId,
        siteId: tr.siteId,
        position: null,
        busy: false,
        taskId: null,
        leg: 'ground' as const,
        headingDeg: null,
        missing: true,
        interpolated: false,
      };
    }
    if (seg.kind === 'missing' || !seg.path) {
      return {
        droneId: tr.droneId,
        siteId: tr.siteId,
        position: null,
        busy: seg.kind === 'missing',
        taskId: seg.taskId,
        leg: seg.leg,
        headingDeg: null,
        missing: seg.kind === 'missing',
        interpolated: false,
      };
    }
    if (seg.kind === 'hold') {
      return {
        droneId: tr.droneId,
        siteId: tr.siteId,
        position: seg.position,
        busy: false,
        taskId: seg.taskId,
        leg: 'ground' as const,
        headingDeg: null,
        missing: false,
        interpolated: false,
      };
    }
    const p = seg.t1 > seg.t0 ? (t - seg.t0) / (seg.t1 - seg.t0) : 1;
    const pos = pointAlongPolyline(seg.path, p) as Xyz;
    return {
      droneId: tr.droneId,
      siteId: tr.siteId,
      position: pos,
      busy: true,
      taskId: seg.taskId,
      leg: seg.leg,
      headingDeg: headingOf(seg.path),
      missing: false,
      interpolated: true,
    };
  });
}
