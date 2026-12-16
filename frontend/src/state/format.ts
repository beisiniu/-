/**
 * 共享格式化与口径判定（前端只做显示，不重新计算后端结论）。
 */
import type { ErrorResponse, ScreeningReport, Solution } from '../types/contract';

export function fmtNum(n: number | null | undefined, digits = 2): string {
  return n === null || n === undefined || !Number.isFinite(n) ? '—' : n.toFixed(digits);
}

/** 去掉无意义的尾随 0（6.00 → 6，6.50 → 6.5）；只对含小数点的结果生效。 */
export function fmtTrim(n: number | null | undefined, digits = 2): string {
  const s = fmtNum(n, digits);
  return s.includes('.') ? s.replace(/0+$/, '').replace(/\.$/, '') : s;
}

export function fmtPct(ratio: number | null | undefined, digits = 1): string {
  if (ratio === null || ratio === undefined || !Number.isFinite(ratio)) return '—';
  return `${(ratio * 100).toFixed(digits)}%`;
}

export function fmtBytes(n: number): string {
  if (n >= 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(2)} MB`;
  if (n >= 1024) return `${(n / 1024).toFixed(1)} kB`;
  return `${n} B`;
}

export function fmtDateTime(iso: string | null | undefined): string {
  if (!iso) return '—';
  // 2026-12-15T01:02:03Z → 2026-12-15 01:02:03（本地时间显示）
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  const p = (v: number) => String(v).padStart(2, '0');
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
}

// ---------------------------------------------------------------- 求解证明状态（D6）

export type Tone = 'neutral' | 'info' | 'ok' | 'warn' | 'bad';

export interface ProofInfo {
  optimality: string;
  label: string;
  tone: Tone;
  proven: boolean;
  /** 证据层原始说明（可展开）。 */
  raw: string;
}

const OPTIMALITY_LABEL: Record<string, { label: string; tone: Tone; proven: boolean }> = {
  lexicographic_optimal: { label: '字典序最优（已证明）', tone: 'ok', proven: true },
  tolerance_optimal: { label: '容差内最优（未证明零间隙）', tone: 'warn', proven: false },
  time_limited_feasible: { label: '限时可行（未证明最优）', tone: 'warn', proven: false },
  not_proven: { label: '未证明最优', tone: 'warn', proven: false },
  heuristic_not_proven: { label: '启发式，未证最优', tone: 'warn', proven: false },
  no_solution: { label: '无可行解', tone: 'bad', proven: false },
  degenerate_objective: { label: '退化目标（未形成证明）', tone: 'warn', proven: false },
  infeasible: { label: '不可行', tone: 'bad', proven: false },
};

/**
 * 证明状态只认后端字段（solution_proof / optimality / stage_status.optimality）；
 * 前端绝不把 status==0 自行映射成“精确最优”（D6）。
 */
export function proofOf(sol: Pick<Solution, 'status' | 'stage_status' | 'optimality' | 'proven_optimal' | 'solution_proof'>): ProofInfo {
  const opt =
    sol.solution_proof?.optimality ??
    sol.optimality ??
    sol.stage_status?.optimality ??
    null;
  const stageProven = sol.stage_status?.['proven_optimal'];
  const provenFlag =
    sol.solution_proof?.proven_optimal ??
    sol.proven_optimal ??
    (stageProven === 'false' ? false : stageProven === 'true' ? true : null);
  const status = Number(sol.status);
  const rawParts = [
    opt ? `optimality=${opt}` : 'optimality=（后端未提供）',
    sol.stage_status?.stage1_status || sol.stage_status?.['stage1.status']
      ? `stage1=${sol.stage_status?.['stage1.status'] ?? '—'}`
      : null,
    sol.stage_status?.['stage2.status'] ? `stage2=${sol.stage_status['stage2.status']}` : null,
    `solver_status=${status}`,
  ].filter(Boolean);
  if (opt && OPTIMALITY_LABEL[opt]) {
    const meta = OPTIMALITY_LABEL[opt];
    // proven_optimal 字段明确为 false 时，即便 optimality 声称最优也按未证明展示并提示不一致。
    const proven = meta.proven && provenFlag !== false;
    return {
      optimality: opt,
      label: proven ? meta.label : provenFlag === false && meta.proven ? `${meta.label}（proven_optimal=false）` : meta.label,
      tone: meta.tone,
      proven,
      raw: rawParts.join(' · '),
    };
  }
  // 旧运行没有 optimality 字段：按求解器状态给出保守标签，不声称“精确最优”。
  if (status === 0) {
    return {
      optimality: 'unknown',
      label: '已求解（证明状态未提供）',
      tone: 'neutral',
      proven: false,
      raw: rawParts.join(' · '),
    };
  }
  if (status === 1) {
    return { optimality: 'limit_reached', label: '达到求解限制（未证明最优）', tone: 'warn', proven: false, raw: rawParts.join(' · ') };
  }
  if (status === 2) {
    return { optimality: 'infeasible', label: '不可行', tone: 'bad', proven: false, raw: rawParts.join(' · ') };
  }
  return { optimality: 'error', label: `求解异常（状态码 ${status}）`, tone: 'bad', proven: false, raw: rawParts.join(' · ') };
}

export const ALGORITHM_LABEL: Record<string, string> = {
  random: '随机基线',
  greedy: '贪心基线',
  milp: '整数优化 MILP',
};

// ---------------------------------------------------------------- 错误中文解释

export interface FriendlyError {
  title: string;
  reason: string;
  next: string;
  detail: ErrorResponse | null;
}

const CODE_HINT: Record<string, { title: string; reason: string; next: string }> = {
  STALE_INPUT: {
    title: '输入已过期或不一致',
    reason: '所引用的场景/任务/方案版本与当前不一致，后端拒绝继续（例如旧场景缺少冻结文件或案例包版本已变）。',
    next: '请重新计算网络并重新求解；若来自历史运行，请先恢复完整父链或在新场景中复现。',
  },
  VALIDATION_ERROR: {
    title: '输入参数未通过校验',
    reason: '提交的参数不满足后端校验规则。',
    next: '按下方详细信息修正输入后重试。',
  },
  NOT_FOUND: {
    title: '对象不存在',
    reason: '后端找不到所请求的场景、方案、任务集或运行记录。',
    next: '刷新运行档案或重新执行上一步（例如重新计算网络 / 重新求解）。',
  },
  SOLVER_LIMIT: {
    title: '求解器达到限制',
    reason: '求解在时间或迭代限制内未完成。',
    next: '可放宽时间限制、减少候选规模或改看当前可行解（未证明最优）。',
  },
  JOB_INTERRUPTED: {
    title: '作业被中断或超时',
    reason: '作业未正常结束（可能被取消、服务重启或前端等待超时）。',
    next: '在运行档案查看真实状态；如仍需要结果请重新提交。',
  },
  CLIENT_CANCELLED: {
    title: '作业已取消',
    reason: '你取消了正在运行的作业；已落盘的子结果保留。',
    next: '需要时可以重新提交。',
  },
  UNSUPPORTED_CAPABILITY: {
    title: '当前案例不支持该能力',
    reason: '所选案例包没有声明执行该操作所需的能力。',
    next: '请切换到 Delft 城市案例后再执行。',
  },
  CONFLICT: {
    title: '请求冲突',
    reason: '相同幂等键的请求参数不一致或对象状态冲突。',
    next: '刷新状态后重试。',
  },
  DISPLAY_ASSET_NOT_BUILT: {
    title: '显示资产尚未构建',
    reason: '该案例还没有 LoD2.2 显示派生包（不是计算错误）。',
    next: '当前以“简化挤出（未构建显示资产）”降级显示；运行后端显示资产构建后刷新页面即可。',
  },
};

export function friendlyError(e: unknown, fallbackTitle = '操作失败'): FriendlyError {
  const anyErr = e as { code?: string; message?: string; details?: Record<string, unknown>; retryable?: boolean; status?: number; describe?: () => string } | null;
  const code = anyErr?.code ?? '';
  const msg = anyErr?.message ?? (e instanceof Error ? e.message : String(e));
  const hint = CODE_HINT[code];
  const detail: ErrorResponse | null = anyErr?.code
    ? {
        code: anyErr.code,
        message: msg,
        details: anyErr.details ?? {},
        retryable: Boolean(anyErr.retryable),
      }
    : null;
  return {
    title: hint?.title ?? fallbackTitle,
    reason: hint ? `${hint.reason}（${msg}）` : msg,
    next: hint?.next ?? '查看展开的原始错误信息；修正后重试或重新执行上一步。',
    detail,
  };
}

// ---------------------------------------------------------------- 筛选漏斗（D2）

export interface FunnelStep {
  stage: string;
  label: string;
  count: number | null;
  raw: Record<string, unknown>;
}

const STAGE_LABEL: Record<string, string> = {
  semantic_roof_faces: '全部语义屋面',
  geometric_passed: '几何通过',
  qualified: '高度/质量/净空通过',
  one_per_building: '每楼唯一',
  stratified_candidates: '分层候选',
  candidates: '分层候选',
  receiver_pool: '接收屋顶池',
};

const STAGE_ORDER = ['semantic_roof_faces', 'geometric_passed', 'qualified', 'one_per_building', 'stratified_candidates'];

export function stageLabel(stage: string): string {
  return STAGE_LABEL[stage] ?? stage;
}

/** 把 screening.funnel 的多种可能形状归一化为有序步骤列表。 */
export function normalizeFunnel(funnel: ScreeningReport['funnel'] | unknown): FunnelStep[] {
  const out: FunnelStep[] = [];
  const push = (stage: string, count: unknown, raw: Record<string, unknown> = {}) => {
    const c = typeof count === 'number' && Number.isFinite(count) ? count : typeof (count as { count?: unknown })?.count === 'number' ? Number((count as { count: number }).count) : null;
    out.push({ stage, label: stageLabel(stage), count: c, raw });
  };
  if (Array.isArray(funnel)) {
    for (const item of funnel) {
      if (Array.isArray(item) && item.length >= 2) {
        push(String(item[0]), item[1]);
      } else if (item && typeof item === 'object') {
        const o = item as Record<string, unknown>;
        const stage = String(o.stage ?? o.name ?? o.key ?? o.label ?? `step_${out.length + 1}`);
        const count = o.count ?? o.n ?? o.value ?? o.remaining ?? null;
        push(stage, count, o);
      }
    }
  } else if (funnel && typeof funnel === 'object') {
    const o = funnel as Record<string, unknown>;
    const nested = Array.isArray(o.steps) ? o.steps : Array.isArray(o.stages) ? o.stages : null;
    if (nested) return normalizeFunnel(nested);
    const keys = Object.keys(o).filter((k) => typeof o[k] === 'number' || (o[k] && typeof o[k] === 'object'));
    keys.sort((a, b) => {
      const ia = STAGE_ORDER.indexOf(a);
      const ib = STAGE_ORDER.indexOf(b);
      return (ia < 0 ? 99 : ia) - (ib < 0 ? 99 : ib);
    });
    for (const k of keys) {
      if (typeof o[k] === 'number') push(k, o[k]);
      else if (o[k] && typeof o[k] === 'object') push(k, o[k], o[k] as Record<string, unknown>);
    }
  }
  return out;
}

export function totalFunnelCount(steps: FunnelStep[]): number | null {
  const first = steps.find((s) => s.count !== null);
  return first ? first.count : null;
}

/** 入选站点短别名（按 site_id 排序，S01/S02…；在候选版本内稳定）。 */
export function siteAliasMap(selectedSites: string[] | null | undefined): Record<string, string> {
  const sorted = [...new Set(selectedSites ?? [])].sort();
  const out: Record<string, string> = {};
  sorted.forEach((id, i) => {
    out[id] = `S${String(i + 1).padStart(2, '0')}`;
  });
  return out;
}

export function aliasOf(aliases: Record<string, string>, siteId: string | null | undefined): string {
  if (!siteId) return '—';
  return aliases[siteId] ?? `${siteId.slice(0, 8)}…`;
}

/** 按 origin 把 RD 坐标的筛选多边形（GeoJSON Polygon/MultiPolygon 或 ring 数组）转为局部多边形列表（每项为 rings，含孔洞）。 */
export function screeningPolygonsLocal(
  poly: unknown,
  zLocal: number,
  ox: number,
  oy: number,
): number[][][][] {
  const ringsToLocal = (rings: number[][][]): number[][][] =>
    rings.map((ring) => ring.map((p) => [p[0] - ox, p[1] - oy, zLocal]));
  const isRing = (r: unknown): r is number[][] =>
    Array.isArray(r) && r.length > 0 && Array.isArray(r[0]) && typeof (r[0] as unknown[])[0] === 'number';
  if (!poly) return [];
  if (Array.isArray(poly)) {
    if (isRing(poly)) return [[ringsToLocal([poly])[0]]];
    // Polygon（rings）或 MultiPolygon（polygons → rings）
    if (Array.isArray(poly[0]) && isRing(poly[0])) {
      const rings = (poly as unknown[]).filter(isRing);
      return rings.length > 0 ? [ringsToLocal(rings)] : [];
    }
    const out: number[][][][] = [];
    for (const p of poly as unknown[]) {
      if (Array.isArray(p)) {
        const rings = p.filter(isRing);
        if (rings.length > 0) out.push(ringsToLocal(rings));
      }
    }
    return out;
  }
  if (typeof poly === 'object') {
    const g = poly as { type?: string; coordinates?: unknown };
    if (g.type === 'Polygon' && Array.isArray(g.coordinates)) {
      const rings = (g.coordinates as unknown[]).filter(isRing);
      return rings.length > 0 ? [ringsToLocal(rings)] : [];
    }
    if (g.type === 'MultiPolygon' && Array.isArray(g.coordinates)) {
      const out: number[][][][] = [];
      for (const p of g.coordinates as unknown[]) {
        if (!Array.isArray(p)) continue;
        const rings = p.filter(isRing);
        if (rings.length > 0) out.push(ringsToLocal(rings));
      }
      return out;
    }
  }
  return [];
}
