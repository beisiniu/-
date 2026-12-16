import { useEffect, useMemo, useState, type ReactNode } from 'react';
import { useApp, useDirty, type ExperimentRunOptions } from '../state/AppContext';
import { Chart, type ChartOption } from '../components/Chart';
import { CHART, CHART_AXIS, CHART_LEGEND, CHART_TOOLTIP } from '../components/chartTheme';
import {
  EmptyState,
  KV,
  Notice,
  NumberField,
  Panel,
  Stat,
  StatGrid,
  StatusPill,
  SubSection,
  TableWrap,
  type StatusTone,
} from '../components/Common';
import {
  IconAlert,
  IconArrowRight,
  IconChart,
  IconDownload,
  IconFile,
  IconFlask,
  IconHistory,
  IconPlay,
  IconShield,
  IconTarget,
  IconZap,
} from '../components/Icons';
import { USE_MOCK } from '../config';
import {
  ALGORITHM_LABEL,
  aliasOf,
  fmtBytes,
  fmtDateTime,
  fmtNum,
  fmtPct,
  fmtTrim,
  proofOf,
  siteAliasMap,
  type ProofInfo,
} from '../state/format';
import type {
  CoverageMetrics,
  ExperimentNetworkSummary,
  ExperimentOutageFleet,
  ExperimentPairingMetricStats,
  ExperimentPairingPolicy,
  ExperimentPairingSummary,
  ExperimentRow,
  ExperimentServiceTargetCombo,
  ExperimentServiceTargetSummary,
  ExperimentSolutionSummary,
  ExperimentStability,
  RunSummary,
  Solution,
} from '../types/contract';
import type { WorkbenchPanels } from './types';

type DTab = 'experiments' | 'outage' | 'archive' | 'amazon';

const D_TABS: Array<{ value: DTab; label: string }> = [
  { value: 'experiments', label: '实验比较' },
  { value: 'outage', label: '故障恢复' },
  { value: 'archive', label: '运行档案' },
];

interface ExpItem {
  id: string;
  label: string;
  question: string;
  variants: number | ((ctx: { selectedSites: number; serviceCombos: number }) => number);
  burden: string;
}

interface ExpGroup {
  id: string;
  title: string;
  question: string;
  items: ExpItem[];
}

const EXP_GROUPS: ExpGroup[] = [
  {
    id: 'network',
    title: '网络参数',
    question: '换路径策略、巡航高程、风速档位或缺失数据代理，网络与暴露如何变化？',
    items: [
      { id: 'route_policies', label: '路径策略对照', question: '同一冻结条件下最短 vs 低暴露的距离与暴露差多少？', variants: 2, burden: '轻' },
      { id: 'altitude_levels', label: '巡航高程（NAP）', question: '不同单一巡航平面（NAP，非 AGL）各自可行性与覆盖如何？', variants: 3, burden: '中' },
      { id: 'weather_levels', label: '风速档位', question: '5 / 12 m/s 风速档位下网络与可行边如何变化？', variants: 2, burden: '轻' },
      { id: 'missing_data_sensitivity', label: '缺失数据敏感性', question: 'unknown 人口区在不同网格/代理规则（grid 5/10 m × allow_unknown）下覆盖如何变化？', variants: 4, burden: '轻' },
    ],
  },
  {
    id: 'resource',
    title: '资源与需求',
    question: '站点预算、需求强度、机队与物资假设变化时，静态覆盖与动态交付如何变化？',
    items: [
      { id: 'k_budget', label: 'K 预算曲线', question: '增加站点预算 K 的边际收益（覆盖率与规划时间）是多少？', variants: 3, burden: '中' },
      { id: 'siting_algorithms', label: '选址算法对照', question: '随机/贪心/MILP 在同一网络与 K 下的覆盖与规划交付差多少？', variants: 3, burden: '中' },
      { id: 'demand_multiplier', label: '需求强度', question: '需求 ×0.5/×1/×2 时仿真排队与完成率如何变化？', variants: 3, burden: '重' },
      { id: 'goods_assumption', label: '物资假设', question: '不同假设载重/体积下可行服务边如何变化？', variants: 3, burden: '轻' },
      { id: 'fixed_fleet_sensitivity', label: '固定总机队（4 架）', question: '总机队固定为 4 架时，不同 K 的逐站分配 fleet_allocation 与完成率如何？', variants: 3, burden: '重' },
    ],
  },
  {
    id: 'robust',
    title: '故障与稳健性',
    question: '站点故障、随机订单与声明参数网格扰动下，方案会被如何影响、是否稳定？',
    items: [
      { id: 'site_outage', label: '自动停站（动态仿真）', question: '逐个关闭已建站，在同一任务集上重仿真：完成率/准时率/受影响任务恢复率如何变化？', variants: ({ selectedSites }) => 1 + Math.max(0, selectedSites), burden: '中' },
      { id: 'selection_stability', label: '稳定入选频率', question: '在声明参数网格（3 NAP 高程 × 3 风速 = 9）上哪些候选稳定入选？', variants: 9, burden: '重' },
      { id: 'random_orders_pairing', label: '随机订单配对（10 seed）', question: '10 份固定随机任务集上，MILP 与贪心基线的配对差分布如何？', variants: 10, burden: '重' },
    ],
  },
  {
    id: 'recommend',
    title: '服务达标建议',
    question: '给定目标完成率/准时率时，枚举 (K, 总机队) 组合中哪些达标并位于 Pareto 前沿？',
    items: [
      { id: 'service_target', label: '服务达标建议（枚举 K×F）', question: 'MILP 选 K 站 → D11 商/余数分配 F 架 → 同一冻结任务集仿真；不宣称全局联合最优。', variants: ({ serviceCombos }) => serviceCombos, burden: '重' },
    ],
  },
];

const ALL_EXP_IDS = EXP_GROUPS.flatMap((g) => g.items.map((i) => i.id));
/** 默认推荐子集（不默认跑全部 13 类；用户可展开分组复选或点“全选”）。 */
const RECOMMENDED_EXP_IDS = ['route_policies', 'k_budget', 'siting_algorithms', 'fixed_fleet_sensitivity', 'site_outage', 'random_orders_pairing'];

const EXPERIMENT_LABELS: Record<string, string> = {
  k_budget: 'K 预算',
  siting_algorithms: '选址算法',
  route_policies: '路径策略',
  demand_multiplier: '需求强度',
  weather_levels: '风速档位',
  goods_assumption: '物资假设',
  site_outage: '自动停站',
  missing_data_sensitivity: '缺失数据敏感性',
  altitude_levels: '巡航高程（NAP）',
  fixed_fleet_sensitivity: '固定总机队',
  selection_stability: '稳定入选频率',
  random_orders_pairing: '随机订单配对',
  service_target: '服务达标建议',
};

const EVIDENCE_KIND_LABEL: Record<string, string> = {
  static_network: '静态建网',
  static_siting: '静态选址',
  dynamic_simulation: '动态仿真',
  structural_validation: '结构校验',
  recommendation: '推荐建议',
};

const EXPERIMENT_EVIDENCE_KIND: Record<string, string> = {
  k_budget: 'static_siting',
  siting_algorithms: 'static_siting',
  route_policies: 'static_network',
  site_outage: 'dynamic_simulation',
  demand_multiplier: 'dynamic_simulation',
  weather_levels: 'static_network',
  goods_assumption: 'static_network',
  missing_data_sensitivity: 'static_network',
  altitude_levels: 'static_network',
  fixed_fleet_sensitivity: 'dynamic_simulation',
  selection_stability: 'static_network',
  random_orders_pairing: 'dynamic_simulation',
  service_target: 'recommendation',
};

const STATUS_LABEL: Record<string, string> = {
  ok: '成功',
  infeasible: '不可行',
  time_limited: '限时',
  failed: '失败',
};

const PAIRING_METRIC_LABEL: Record<string, { label: string; unit: string; pct?: boolean }> = {
  delivered: { label: '送达数', unit: '任务' },
  released: { label: '已释放', unit: '任务' },
  completion_rate: { label: '完成率', unit: '', pct: true },
  on_time_rate: { label: '准时率', unit: '', pct: true },
  mean_delivery_s: { label: '平均交付', unit: 's' },
  p90_delivery_s: { label: 'P90 交付', unit: 's' },
  peak_queue: { label: '峰值队列', unit: '任务' },
  unfinished: { label: '未完成', unit: '任务' },
  rejected: { label: '拒绝', unit: '任务' },
  not_released: { label: '未释放', unit: '任务' },
};

const RUN_KIND_LABEL: Record<string, string> = {
  prepare: '数据准备',
  network: '网络计算',
  siting: '选址求解',
  decision: '决策',
  task_set: '任务集生成',
  simulation: '仿真',
  experiment: '实验矩阵',
  benchmark: 'Amazon 校验',
};

function numOrNull(v: unknown): number | null {
  return typeof v === 'number' && Number.isFinite(v) ? v : null;
}

function solutionOf(row: ExperimentRow): ExperimentSolutionSummary | null {
  const m = row.metrics ?? {};
  return m.solution ?? m.base_solution ?? (m.coverage_metrics ? (m as ExperimentSolutionSummary) : null);
}

function coverageOf(row: ExperimentRow): CoverageMetrics | null {
  return solutionOf(row)?.coverage_metrics ?? null;
}

interface SimRates {
  completionRate: number | null;
  onTimeRate: number | null;
  meanDeliveryS: number | null;
  peakQueue: number | null;
  released: number | null;
  delivered: number | null;
  notReleased: number | null;
  unfinished: number | null;
}

function simRatesOf(row: ExperimentRow): SimRates | null {
  const m = row.metrics ?? {};
  const full = (m.metrics ?? m.simulation_metrics ?? m.simulation ?? null) as unknown as Record<string, unknown> | null;
  if (full && typeof full.completion_rate === 'number') {
    return {
      completionRate: numOrNull(full.completion_rate),
      onTimeRate: numOrNull(full.on_time_rate),
      meanDeliveryS: numOrNull(full.mean_delivery_s),
      peakQueue: numOrNull(full.peak_queue),
      released: numOrNull(full.released),
      delivered: numOrNull(full.delivered),
      notReleased: numOrNull(full.not_released),
      unfinished: numOrNull(full.unfinished),
    };
  }
  // random_orders_pairing：默认展示配对中的 MILP 方案指标（贪心在配对面板逐 seed 并排）
  const milp = m.milp as ExperimentPairingPolicy | null | undefined;
  if (milp && typeof milp.completion_rate === 'number') {
    return {
      completionRate: numOrNull(milp.completion_rate),
      onTimeRate: numOrNull(milp.on_time_rate),
      meanDeliveryS: numOrNull(milp.mean_delivery_s),
      peakQueue: numOrNull(milp.peak_queue),
      released: numOrNull(milp.released),
      delivered: numOrNull(milp.delivered),
      notReleased: numOrNull(milp.not_released),
      unfinished: numOrNull(milp.unfinished),
    };
  }
  // service_target：行顶层指标
  if (row.experiment === 'service_target' && typeof m.completion_rate === 'number') {
    return {
      completionRate: numOrNull(m.completion_rate),
      onTimeRate: numOrNull(m.on_time_rate),
      meanDeliveryS: numOrNull(m.mean_delivery_s),
      peakQueue: numOrNull(m.peak_queue),
      released: numOrNull(m.released),
      delivered: numOrNull(m.delivered),
      notReleased: numOrNull(m.not_released),
      unfinished: numOrNull(m.unfinished),
    };
  }
  return null;
}

function networkOf(row: ExperimentRow): ExperimentNetworkSummary | null {
  return row.metrics?.network ?? null;
}

function fleetOfRow(row: ExperimentRow): {
  k: number | null;
  fixedTotal: number | null;
  totalDrones: number | null;
  fleetPerSite: number | null;
  allocation: Record<string, number> | null;
} | null {
  if (row.experiment !== 'fixed_fleet_sensitivity') return null;
  const m = row.metrics ?? {};
  const sol = solutionOf(row);
  const fleetPerSite = numOrNull(m.fleet_per_site);
  const siteCount = numOrNull(m.selected_site_count) ?? (sol ? sol.selected_sites.length : null);
  const allocation = (m.fleet_allocation ?? m.fleet_by_site ?? null) as Record<string, number> | null;
  const totalDrones =
    numOrNull(m.total_drones) ??
    numOrNull(m.simulation?.total_drones) ??
    (allocation ? Object.values(allocation).reduce((a, b) => a + b, 0) : null) ??
    (fleetPerSite !== null && siteCount !== null ? fleetPerSite * siteCount : null);
  return {
    k: numOrNull(m.k) ?? numOrNull(row.params?.k),
    fixedTotal: numOrNull(m.fixed_total_fleet) ?? numOrNull(row.params?.fixed_total_fleet),
    totalDrones,
    fleetPerSite,
    allocation,
  };
}

/** 固定总机队失败行原因：K>F 记 VALIDATION_ERROR + details.reason_code=K_EXCEEDS_FIXED_FLEET（D11）。 */
function fixedFleetFailureReason(row: ExperimentRow): string | null {
  if (row.experiment !== 'fixed_fleet_sensitivity') return null;
  const details = row.reason?.details ?? {};
  const k = numOrNull(row.params?.k);
  const code = String((details as Record<string, unknown>).reason_code ?? '');
  if (code === 'K_EXCEEDS_FIXED_FLEET' || String(row.reason?.message ?? '').includes('K_EXCEEDS_FIXED_FLEET')) {
    const fixed = numOrNull((details as Record<string, unknown>).fixed_total_fleet);
    return `K_EXCEEDS_FIXED_FLEET：K=${k ?? '—'} 超过固定总机队 ${fixed ?? '—'} 架，该组合不得运行（不静默增加机队）`;
  }
  return null;
}

function runTitle(r: RunSummary): string {
  const base = RUN_KIND_LABEL[r.kind] ?? r.kind;
  if (r.label) return r.label;
  if (r.title) return r.title;
  if (r.kind === 'decision' && r.decision_kind) {
    return `${base} · ${r.decision_kind === 'add_one' ? '增一站' : r.decision_kind === 'force_site' ? '强制所选点' : '停一站'}`;
  }
  return base;
}

function runStatusTone(status: string): StatusTone {
  if (status === 'succeeded') return 'done';
  if (status === 'failed' || status === 'interrupted') return 'failed';
  if (status === 'cancelled') return 'cancelled';
  if (status === 'running') return 'running';
  return 'idle';
}

function runStatusText(status: string): string {
  const map: Record<string, string> = {
    succeeded: '已完成',
    failed: '失败',
    cancelled: '已取消',
    interrupted: '被中断',
    running: '运行中',
    queued: '排队中',
  };
  return map[status] ?? status;
}

function rowStatusTone(status: string): StatusTone {
  if (status === 'ok') return 'done';
  if (status === 'time_limited') return 'warn';
  if (status === 'infeasible' || status === 'failed') return 'failed';
  return 'idle';
}

function rowStatusLabel(status: string): string {
  return STATUS_LABEL[status] ?? status;
}

/** 证据层证明标签：只认后端 optimality / proven_optimal / solution_proof（D6，不把 status==0 当精确最优）。 */
function proofFromSummary(sol: ExperimentSolutionSummary | null | undefined): ProofInfo | null {
  if (!sol) return null;
  return proofOf({
    status: sol.status as Solution['status'],
    stage_status: sol.stage_status ?? {},
    optimality: sol.optimality ?? null,
    proven_optimal: sol.proven_optimal ?? null,
    solution_proof: sol.solution_proof ?? null,
  });
}

function proofFromFields(optimality: string | null | undefined, proven: boolean | null | undefined): ProofInfo | null {
  if (!optimality && (proven === null || proven === undefined)) return null;
  return proofOf({
    status: 0 as Solution['status'],
    stage_status: {},
    optimality: optimality ?? null,
    proven_optimal: proven ?? null,
    solution_proof: optimality ? { optimality, proven_optimal: Boolean(proven) } : null,
  });
}

function allocationText(allocation: Record<string, number> | null | undefined, aliases: Record<string, string> = {}): string {
  if (!allocation || Object.keys(allocation).length === 0) return '—';
  return Object.entries(allocation)
    .map(([site, n]) => `${aliases[site] ?? site.slice(-6)}×${n}`)
    .join(' · ');
}

function fmtMetricByKey(key: string, v: number | null | undefined): string {
  if (v === null || v === undefined || !Number.isFinite(v)) return '—';
  if (key === 'completion_rate' || key === 'on_time_rate') return fmtPct(v, 1);
  if (key === 'mean_delivery_s' || key === 'p90_delivery_s') return `${fmtNum(v, 1)} s`;
  if (key === 'delivered' || key === 'released' || key === 'unfinished' || key === 'rejected' || key === 'not_released' || key === 'peak_queue') return fmtTrim(v, 2);
  return fmtNum(v, 2);
}

function fmtDeltaByKey(key: string, v: number | null | undefined): string {
  if (v === null || v === undefined || !Number.isFinite(v)) return '—';
  const sign = v > 0 ? '+' : '';
  if (key === 'completion_rate' || key === 'on_time_rate') return `${sign}${(v * 100).toFixed(1)} pp`;
  if (key === 'mean_delivery_s' || key === 'p90_delivery_s') return `${sign}${v.toFixed(1)} s`;
  return `${sign}${Number.isInteger(v) ? v : v.toFixed(2)}`;
}

function StabilityPanel({ stability }: { stability: ExperimentStability }) {
  const grid = stability.grid ?? { cruise_nap_m: [], wind_speed_mps: [] };
  const altitudes = Array.isArray(grid.cruise_nap_m) ? grid.cruise_nap_m : [];
  const winds = Array.isArray(grid.wind_speed_mps) ? grid.wind_speed_mps : [];
  const items = Array.isArray(stability.selection_frequency) ? stability.selection_frequency : [];
  const stableList = Array.isArray(stability.stable_candidates) ? stability.stable_candidates : [];
  const stable = new Set(stableList);
  const success = stability.scenario_count ?? 0;
  const failed = stability.failed_variant_count ?? 0;
  const declared = stability.declared_variant_count ?? success + failed;
  const completeness = stability.completeness ?? (declared > 0 ? success / declared : 0);
  const infeasible = stability.infeasible_count ?? 0;
  const timeLimited = stability.time_limited_count ?? 0;
  return (
    <SubSection title="稳定入选频率" right={<span className="tag tag-warn">声明参数网格上的频率，非统计置信概率</span>}>
      <div className="notice notice-info">
        <div className="notice-title">口径：声明参数网格上的入选频率，非统计置信概率</div>
        <div className="notice-body small">
          {stability.definition}
          {stability.note ? ` ${stability.note}` : ''}
        </div>
      </div>
      <StatGrid cols={4}>
        <Stat label="声明总变体" value={declared} unit="个" sub={`网格 ${altitudes.length} 高程 × ${winds.length} 风速 = ${altitudes.length * winds.length}`} />
        <Stat label="成功变体（分母）" value={success} unit="个" tone="primary" sub={stability.denominator ? `denominator=${stability.denominator}` : undefined} />
        <Stat label="未成功变体" value={failed} unit="个" tone={failed > 0 ? 'warn' : 'default'} sub={`不可行 ${infeasible} · 限时 ${timeLimited} · 其他 ${Math.max(0, failed - infeasible - timeLimited)}；逐行保留，不计入分母`} />
        <Stat label="网格完成度" value={fmtPct(completeness, 1)} tone={completeness < 1 ? 'warn' : 'default'} sub={`成功 ${success} / 声明 ${declared}`} />
      </StatGrid>
      {completeness < 1 ? (
        <Notice tone="warn" title="声明网格不完整，不能作全网格稳健性结论">
          成功 {success} / 声明 {declared}（completeness={(completeness * 100).toFixed(1)}%）。失败/不可行/限时变体逐行保留在实验明细表，但 stable_candidates 仅表示成功场景内的入选频率。
        </Notice>
      ) : null}
      <div className="small muted">稳定入选候选：{stableList.length} 个（在全部成功场景中入选，frequency=1.0）</div>
      <TableWrap maxHeight={260}>
        <table className="data dense">
          <thead>
            <tr>
              <th>候选 candidate_id</th>
              <th className="num">入选次数 / 成功场景数</th>
              <th>入选频率（网格内）</th>
              <th>判定</th>
            </tr>
          </thead>
          <tbody>
            {items.map((it) => {
              const freq = Number.isFinite(it.frequency) ? Math.max(0, Math.min(1, it.frequency)) : 0;
              return (
                <tr key={it.candidate_id}>
                  <td className="mono small" title={it.candidate_id}>{it.candidate_id}</td>
                  <td className="num">{it.count} / {success}</td>
                  <td>
                    <div className="freq-cell">
                      <div className="meter" aria-hidden="true"><span style={{ width: `${(freq * 100).toFixed(1)}%` }} /></div>
                      <span className="mono small">{(freq * 100).toFixed(1)}%</span>
                    </div>
                  </td>
                  <td>{stable.has(it.candidate_id) ? <span className="tag tag-primary">稳定入选</span> : <span className="tag">部分入选</span>}</td>
                </tr>
              );
            })}
            {items.length === 0 ? (
              <tr>
                <td colSpan={4} className="muted small">
                  {success > 0 ? '没有候选在成功场景中入选。' : `没有成功的 selection_stability 变体（scenario_count=${success}），无法汇总入选频率；失败变体逐行保留在实验表。`}
                </td>
              </tr>
            ) : null}
          </tbody>
        </table>
      </TableWrap>
      <div className="hint">
        网格（来自接口）：NAP 高程 [{altitudes.map((x) => fmtTrim(x)).join(', ')}] m × 风速 [{winds.map((x) => fmtTrim(x)).join(', ')}] m/s；频率 = 入选的成功场景数 / {success}（成功场景数）。不画置信度仪表盘，也不做超出声明网格的稳健性结论。
      </div>
    </SubSection>
  );
}

function PairingPanel({ summary, rows, aliases }: { summary: ExperimentPairingSummary; rows: ExperimentRow[]; aliases: Record<string, string> }) {
  const metricKeys = Object.keys(summary.metrics ?? {});
  const seedRows = rows
    .filter((r) => r.experiment === 'random_orders_pairing')
    .slice()
    .sort((a, b) => (numOrNull(a.metrics?.seed) ?? numOrNull(a.params?.seed) ?? 0) - (numOrNull(b.metrics?.seed) ?? numOrNull(b.params?.seed) ?? 0));
  const hashes = summary.task_hashes ?? {};
  return (
    <SubSection
      title="随机订单配对（10 份固定任务文件，seed = 0..9）"
      right={<span className="tag tag-neutral">配对差 = milp − greedy</span>}
    >
      <div className="notice notice-info">
        <div className="notice-title">配对口径</div>
        <div className="notice-body small">
          {summary.definition}
          {summary.note ? ` ${summary.note}` : ''}
          （std 定义：{summary.std_definition ?? 'population_std'}；方向 {summary.paired_delta_direction}）
        </div>
      </div>
      <StatGrid cols={4}>
        <Stat label="声明 seed 数" value={summary.declared_seed_count} unit="份" />
        <Stat label="实际覆盖 seed" value={summary.seed_count} unit="份" tone="primary" sub={summary.seeds?.length ? `seeds: ${summary.seeds.join(', ')}` : undefined} />
        <Stat label="成功行" value={summary.ok_count} unit={`/ ${summary.row_count} 行`} />
        <Stat label="未成功行" value={summary.not_ok_count} unit="行" tone={summary.not_ok_count > 0 ? 'bad' : 'default'} sub="逐行保留，不省略任何 seed" />
      </StatGrid>
      <TableWrap maxHeight={300}>
        <table className="data dense pairing-dist-table">
          <thead>
            <tr>
              <th>指标（同一 seed 同一冻结任务集）</th>
              <th className="num">MILP 均值 ± 标准差</th>
              <th className="num">贪心均值 ± 标准差</th>
              <th className="num">配对差均值（milp − greedy）</th>
              <th className="num">配对差 [min, max]</th>
            </tr>
          </thead>
          <tbody>
            {metricKeys.map((key) => {
              const st: ExperimentPairingMetricStats | undefined = summary.metrics[key];
              if (!st) return null;
              const meta = PAIRING_METRIC_LABEL[key] ?? { label: key, unit: '' };
              return (
                <tr key={key}>
                  <td>
                    <strong>{meta.label}</strong> <span className="mono small muted">{key}</span>
                  </td>
                  <td className="num">{fmtMetricByKey(key, st.milp.mean)} ± {fmtMetricByKey(key, st.milp.std)} <div className="row-sub small muted">n={st.milp.count} · [{fmtMetricByKey(key, st.milp.min)}, {fmtMetricByKey(key, st.milp.max)}]</div></td>
                  <td className="num">{fmtMetricByKey(key, st.greedy.mean)} ± {fmtMetricByKey(key, st.greedy.std)} <div className="row-sub small muted">n={st.greedy.count} · [{fmtMetricByKey(key, st.greedy.min)}, {fmtMetricByKey(key, st.greedy.max)}]</div></td>
                  <td className="num">{fmtDeltaByKey(key, st.paired_delta.mean)} ± {fmtDeltaByKey(key, st.paired_delta.std)}</td>
                  <td className="num">[{fmtDeltaByKey(key, st.paired_delta.min)}, {fmtDeltaByKey(key, st.paired_delta.max)}]</td>
                </tr>
              );
            })}
            {metricKeys.length === 0 ? <tr><td colSpan={5} className="muted small">后端未返回配对指标分布。</td></tr> : null}
          </tbody>
        </table>
      </TableWrap>
      <TableWrap maxHeight={300}>
        <table className="data dense pairing-seed-table">
          <thead>
            <tr>
              <th>seed</th>
              <th>状态</th>
              <th>task_hash</th>
              <th className="num">MILP 完成率</th>
              <th className="num">贪心完成率</th>
              <th className="num">Δ完成率</th>
              <th className="num">Δ准时率</th>
              <th className="num">Δ平均 / P90 (s)</th>
              <th className="num">Δ未完成 / 拒绝 / 未释放</th>
              <th className="num">MILP 站点</th>
            </tr>
          </thead>
          <tbody>
            {seedRows.map((r) => {
              const m = r.metrics ?? {};
              const seed = numOrNull(m.seed) ?? numOrNull(r.params?.seed) ?? '—';
              const milp = m.milp ?? null;
              const greedy = m.greedy ?? null;
              const d = m.deltas ?? {};
              const th = String(m.task_hash ?? hashes[String(seed)] ?? '');
              return (
                <tr key={r.variant_id}>
                  <td className="mono">{String(seed)}</td>
                  <td><StatusPill tone={rowStatusTone(r.status)}>{rowStatusLabel(r.status)}</StatusPill></td>
                  <td className="mono small" title={th}>{th ? th.slice(0, 12) + '…' : '—'}</td>
                  <td className="num">{fmtPct(milp?.completion_rate)}</td>
                  <td className="num">{fmtPct(greedy?.completion_rate)}</td>
                  <td className="num">{fmtDeltaByKey('completion_rate', d.completion_rate)}</td>
                  <td className="num">{fmtDeltaByKey('on_time_rate', d.on_time_rate)}</td>
                  <td className="num">{fmtDeltaByKey('mean_delivery_s', d.mean_delivery_s)} / {fmtDeltaByKey('p90_delivery_s', d.p90_delivery_s)}</td>
                  <td className="num">{fmtDeltaByKey('unfinished', d.unfinished)} / {fmtDeltaByKey('rejected', d.rejected)} / {fmtDeltaByKey('not_released', d.not_released)}</td>
                  <td className="small">{(milp?.selected_sites ?? []).map((sid) => aliases[sid] ?? sid.slice(-5)).join('、') || '—'}</td>
                </tr>
              );
            })}
            {seedRows.length === 0 ? <tr><td colSpan={10} className="muted small">无逐 seed 行。</td></tr> : null}
          </tbody>
        </table>
      </TableWrap>
      <div className="hint">
        共 {Object.keys(hashes).length} 份任务 hash 保留在 paired_summary.task_hashes 与各行 subruns/ 产物中；失败/不可行/限时行单独保留在实验明细表，不删除、不凑样本。
      </div>
    </SubSection>
  );
}

function ServiceTargetResults({
  summary,
  rows,
  runId,
  taskInfo,
  aliases,
}: {
  summary: ExperimentServiceTargetSummary;
  rows: ExperimentRow[];
  runId?: string;
  taskInfo?: { task_set_id?: string; task_hash?: string; task_count?: number; task_set_file?: string } | null;
  aliases: Record<string, string>;
}) {
  const combos: ExperimentServiceTargetCombo[] = Array.isArray(summary.combos) ? summary.combos : [];
  const pareto = new Set(summary.pareto_front ?? []);
  const qualified = new Set(summary.qualified ?? []);
  const rowByVariant = new Map<string, ExperimentRow>();
  for (const r of rows) if (r.experiment === 'service_target') rowByVariant.set(r.variant_id, r);
  const tc = summary.targets?.completion_rate;
  const tt = summary.targets?.on_time_rate;
  const targetsGiven = (tc !== null && tc !== undefined) || (tt !== null && tt !== undefined);
  const taskSetId = summary.task_set_id ?? taskInfo?.task_set_id;
  const taskHash = summary.task_hash ?? taskInfo?.task_hash;
  return (
    <SubSection
      title="服务达标建议（枚举 K × 总机队）"
      right={<span className="tag tag-warn">有限枚举建议 · 不宣称全局联合最优</span>}
    >
      <Notice
        tone={summary.all_failed_target ? 'bad' : targetsGiven ? 'info' : 'neutral'}
        title={
          summary.all_failed_target
            ? '所有枚举组合均未达到设定的服务目标（诚实提示）'
            : targetsGiven
              ? `服务目标：完成率 ≥ ${fmtPct(tc)} · 准时率 ≥ ${fmtPct(tt)}`
              : '未设置服务目标（target_completion_rate / target_on_time_rate 均为空）'
        }
      >
        {summary.all_failed_target
          ? `在当前枚举的 ${combos.length} 个 (K, F) 组合中没有达标组合；qualified=[]。可调整 K/机队网格或目标后重跑，不要据此宣称“任何配置都无法达标”。`
          : targetsGiven
            ? `${combos.length} 个组合中 ${qualified.size} 个达标（meets_target=true）。`
            : 'meets_target 为 null、qualified 为空、all_failed_target=false；仅展示指标分布与 Pareto 前沿。'}
      </Notice>
      <StatGrid cols={4}>
        <Stat label="枚举组合数" value={combos.length} unit="个" />
        <Stat label="达标组合" value={qualified.size} unit="个" tone={qualified.size > 0 ? 'primary' : 'default'} sub={summary.all_failed_target ? '全部未达标' : targetsGiven ? undefined : '未设置目标'} />
        <Stat label="Pareto 前沿" value={pareto.size} unit="个" sub="completion↑ / on_time↑ / peak_queue↓ / fleet↓ / sites↓" />
        <Stat label="任务集" value={taskHash ? String(taskHash).slice(0, 10) + '…' : '—'} sub={taskSetId ?? '同一冻结任务集'} />
      </StatGrid>
      <div className="notice notice-neutral">
        <div className="notice-title">边界与口径（来自后端 service_target 汇总）</div>
        <div className="notice-body small">
          {summary.definition} {summary.pareto_definition} {summary.note}
        </div>
        <div className="notice-body small">
          不宣称全局联合最优；仅对枚举组合 (K, F)、MILP 选址方法与 D11 商/余数分配规则负责；无成本来源，不比较货币成本。
        </div>
      </div>
      <TableWrap maxHeight={380}>
        <table className="data dense service-target-table">
          <thead>
            <tr>
              <th>组合 (K, F)</th>
              <th>状态</th>
              <th className="num">选中站数</th>
              <th className="num">总机队</th>
              <th>分配 fleet_allocation</th>
              <th className="num">覆盖率</th>
              <th className="num">完成率</th>
              <th className="num">准时率</th>
              <th className="num">P90</th>
              <th className="num">峰值队列</th>
              <th className="num">未完成 / 未释放</th>
              <th>证明</th>
              <th>达标</th>
              <th>Pareto</th>
            </tr>
          </thead>
          <tbody>
            {combos.map((c) => {
              const proof = proofFromFields(c.optimality, c.proven_optimal);
              const meets = c.meets_target;
              return (
                <tr key={c.variant_id}>
                  <td className="mono small">K={c.k ?? '—'} · F={c.fleet ?? c.total_fleet ?? '—'}<div className="row-sub small muted">{c.variant_id}</div></td>
                  <td><StatusPill tone={rowStatusTone(c.status)}>{rowStatusLabel(c.status)}</StatusPill></td>
                  <td className="num">{c.selected_site_count ?? '—'}</td>
                  <td className="num">{c.total_fleet ?? '—'}</td>
                  <td className="small">{allocationText(c.fleet_allocation, aliases)}</td>
                  <td className="num">{fmtPct(c.coverage_ratio)}</td>
                  <td className="num">{fmtPct(c.completion_rate)}</td>
                  <td className="num">{fmtPct(c.on_time_rate)}</td>
                  <td className="num">{c.p90_delivery_s !== null && c.p90_delivery_s !== undefined ? `${fmtNum(c.p90_delivery_s, 1)} s` : '—'}</td>
                  <td className="num">{c.peak_queue ?? '—'}</td>
                  <td className="num">{c.unfinished ?? '—'} / {c.not_released ?? '—'}</td>
                  <td>
                    {proof ? (
                      <StatusPill tone={proof.proven ? 'done' : proof.tone === 'bad' ? 'failed' : 'warn'} title={proof.raw}>{proof.label}</StatusPill>
                    ) : '—'}
                    {c.optimality ? <div className="row-sub small muted mono">{c.optimality}{c.proven_optimal === false ? ' · proven_optimal=false' : ''}</div> : null}
                  </td>
                  <td>{meets === true ? <span className="tag tag-primary">达标</span> : meets === false ? <span className="tag tag-bad">未达标</span> : <span className="tag">未设目标</span>}</td>
                  <td>{pareto.has(c.variant_id) ? <span className="tag tag-primary">前沿</span> : <span className="tag">—</span>}</td>
                </tr>
              );
            })}
            {combos.length === 0 ? <tr><td colSpan={14} className="muted small">无组合结果。</td></tr> : null}
          </tbody>
        </table>
      </TableWrap>
      <details className="adv-details">
        <summary>展开到原参数 / 任务 hash / 运行（{combos.length} 个组合，运行 {runId ?? '—'}）</summary>
        <KV
          items={[
            ['实验运行 run_id', <span key="r" className="mono small">{runId ?? '—'}</span>],
            ['任务集 task_set_id', <span key="t" className="mono small">{taskSetId ?? '—'}</span>],
            ['任务 hash', <span key="h" className="mono small break">{taskHash ?? '—'}</span>],
            ['任务数 / 文件', `${taskInfo?.task_count ?? '—'} 个任务 · ${taskInfo?.task_set_file ?? summary.task_set_file ?? 'task_set.json'}`],
            ['目标完成率 / 准时率', `${fmtPct(tc)} / ${fmtPct(tt)}`],
            ['Pareto 前沿', summary.pareto_front?.join(', ') || '无'],
            ['达标组合', summary.qualified?.join(', ') || '无'],
          ]}
        />
        <TableWrap maxHeight={220}>
          <table className="data dense">
            <thead>
              <tr>
                <th>组合</th>
                <th>原参数 params</th>
                <th>solution_id</th>
                <th>simulation_result_id</th>
                <th>artifacts（subruns/）</th>
              </tr>
            </thead>
            <tbody>
              {combos.map((c) => {
                const r = rowByVariant.get(c.variant_id);
                const rawParams = r?.params ?? {};
                const paramText = Object.entries(rawParams)
                  .filter(([k]) => k !== 'note')
                  .map(([k, v]) => `${k}=${typeof v === 'object' ? JSON.stringify(v) : String(v)}`)
                  .join(' · ');
                return (
                  <tr key={c.variant_id}>
                    <td className="mono small">{c.variant_id}</td>
                    <td className="small break">{paramText || '—'}</td>
                    <td className="mono small break">{c.solution_id ?? '—'}</td>
                    <td className="mono small break">{c.simulation_result_id ?? '—'}</td>
                    <td className="small break">{(r?.artifacts ?? c.artifacts ?? []).join(' · ') || '—'}</td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </TableWrap>
      </details>
      <div className="small muted">选中站：{combos.map((c) => `${c.variant_id}: ${(c.selected_sites ?? []).map((sid) => aliases[sid] ?? sid.slice(-5)).join('/') || '—'}`).join('；')}</div>
    </SubSection>
  );
}

function OutageExperimentPanel({ rows, aliases }: { rows: ExperimentRow[]; aliases: Record<string, string> }) {
  const outageRows = rows.filter((r) => r.experiment === 'site_outage');
  if (outageRows.length === 0) return null;
  const baseRow = outageRows.find((r) => r.variant_id === 'base') ?? null;
  const siteRows = outageRows.filter((r) => r.variant_id !== 'base');
  const baseM = baseRow?.metrics ?? {};
  const baseSim = (baseM.simulation ?? baseM.simulation_metrics ?? null) as unknown as Record<string, unknown> | null;
  const baseSites: string[] = baseM.selected_sites ?? [];
  const baseTaskHash = String(baseM.task_hash ?? siteRows[0]?.metrics?.task_hash ?? '');
  const simKeys: Array<{ key: string; label: string }> = [
    { key: 'completion_rate', label: '完成率' },
    { key: 'on_time_rate', label: '准时率' },
    { key: 'mean_delivery_s', label: '平均交付' },
    { key: 'p90_delivery_s', label: 'P90 交付' },
    { key: 'peak_queue', label: '峰值队列' },
    { key: 'unfinished', label: '未完成' },
    { key: 'overdue', label: '逾期' },
    { key: 'rejected', label: '拒绝' },
    { key: 'not_released', label: '未释放' },
  ];
  return (
    <Panel
      title="实验矩阵内的自动停站（动态仿真：基线 vs 故障，同一冻结任务集）"
      icon={<IconFlask size={15} />}
      right={<span className="tag tag-neutral">同一任务 hash {baseTaskHash ? baseTaskHash.slice(0, 12) + '…' : '—'}</span>}
    >
      {baseRow ? (
        <>
          <div className="hint">
            基线行（variant_id=base）：MILP 方案 {baseSites.length} 站（{baseSites.map((sid) => aliases[sid] ?? sid.slice(-6)).join('、') || '—'}）· 机队{' '}
            {(baseM.fleet as ExperimentOutageFleet | null | undefined)?.fleet_by_site ? allocationText((baseM.fleet as ExperimentOutageFleet).fleet_by_site, aliases) : '—'} · 任务集{' '}
            <span className="mono small">{String(baseM.task_set_id ?? '—')}</span> · hash <span className="mono small">{baseTaskHash || '—'}</span> · {String(baseM.task_count ?? '—')} 任务
          </div>
          <StatGrid cols={4}>
            <Stat label="基线完成率" value={fmtPct(numOrNull(baseSim?.completion_rate))} tone="primary" sub={`送达 ${String(baseSim?.delivered ?? '—')} / 释放 ${String(baseSim?.released ?? '—')}`} />
            <Stat label="基线准时率" value={fmtPct(numOrNull(baseSim?.on_time_rate))} sub={`峰值队列 ${String(baseSim?.peak_queue ?? '—')}`} />
            <Stat label="基线未完成 / 未释放" value={`${String(baseSim?.unfinished ?? '—')} / ${String(baseSim?.not_released ?? '—')}`} sub="未释放不计入完成率分母" />
            <Stat label="基线机队" value={String(baseSim?.total_drones ?? '—')} unit="架" sub="total_drones" />
          </StatGrid>
        </>
      ) : null}
      <TableWrap maxHeight={420}>
        <table className="data dense outage-exp-table">
          <thead>
            <tr>
              <th>停站</th>
              <th>状态</th>
              <th>剩余站点（前 → 后）</th>
              <th className="num">机队（前 → 后）</th>
              {simKeys.map((k) => (
                <th key={k.key} className="num">{k.label}<div className="row-sub small muted">基线 → 故障（Δ）</div></th>
              ))}
              <th className="num">受影响任务恢复率</th>
              <th className="num">恢复 / 不可恢复格</th>
            </tr>
          </thead>
          <tbody>
            {siteRows.map((r) => {
              const m = r.metrics ?? {};
              const siteId = String(m.site_id ?? r.params?.failed_site ?? r.variant_id);
              const fleet = (m.fleet ?? null) as ExperimentOutageFleet | null;
              const baseline = (m.baseline_metrics ?? null) as unknown as Record<string, unknown> | null;
              const after = (m.simulation_metrics ?? m.simulation ?? null) as unknown as Record<string, unknown> | null;
              const deltas = m.deltas ?? {};
              const remaining: string[] = m.remaining_sites ?? [];
              const recovered = numOrNull(m.recovered_tasks);
              const affected = numOrNull(m.affected_tasks);
              const rowHash = String(m.task_hash ?? baseTaskHash);
              const reasonText = fixedFleetFailureReason(r) ?? r.reason?.message ?? (m.infeasible_reason as string | undefined) ?? null;
              return (
                <tr key={r.variant_id}>
                  <td>
                    <strong>{aliasOf(aliases, siteId)}</strong>
                    <div className="row-sub small muted mono" title={siteId}>{siteId.slice(-10)}</div>
                    <div className="row-sub small muted">task hash {rowHash ? rowHash.slice(0, 10) + '…' : '—'} {rowHash && baseTaskHash && rowHash === baseTaskHash ? '（同基线）' : ''}</div>
                  </td>
                  <td>
                    <StatusPill tone={rowStatusTone(r.status)}>{rowStatusLabel(r.status)}</StatusPill>
                    {r.status !== 'ok' && reasonText ? <div className="row-sub small">{reasonText}</div> : null}
                  </td>
                  <td className="small">
                    {baseSites.length > 0 ? baseSites.map((sid) => aliases[sid] ?? sid.slice(-5)).join('、') : '—'}
                    <div className="row-sub muted">→ {remaining.length > 0 ? remaining.map((sid) => aliases[sid] ?? sid.slice(-5)).join('、') : '无'}</div>
                  </td>
                  <td className="num">
                    {fleet?.original_total_drones ?? fleet?.baseline_total_drones ?? '—'} → {fleet?.remaining_total_drones ?? fleet?.total_drones ?? '—'}
                    <div className="row-sub small muted">迁移 {fleet?.drones_migrated ?? 0} 架</div>
                  </td>
                  {simKeys.map((k) => {
                    const before = numOrNull(baseline?.[k.key]);
                    const afterV = numOrNull(after?.[k.key]);
                    const dv = deltas[k.key] ?? (before !== null && afterV !== null ? afterV - before : null);
                    return (
                      <td key={k.key} className="num">
                        {fmtMetricByKey(k.key, before)} → {fmtMetricByKey(k.key, afterV)}
                        <div className="row-sub small muted">Δ {fmtDeltaByKey(k.key, dv)}</div>
                      </td>
                    );
                  })}
                  <td className="num">
                    {affected !== null && affected > 0 && recovered !== null ? `${fmtPct((m.recovered_ratio ?? recovered / affected), 1)}` : '—'}
                    <div className="row-sub small muted">{recovered ?? '—'} / {affected ?? '—'} 任务</div>
                  </td>
                  <td className="num">{m.recovered_cell_count ?? '—'} / {m.unrecoverable_cell_count ?? '—'}</td>
                </tr>
              );
            })}
            {siteRows.length === 0 ? (
              <tr><td colSpan={3 + simKeys.length + 4} className="muted small">{baseRow?.reason?.message ?? '无停站行（基线方案无可行站或变体失败）'}</td></tr>
            ) : null}
          </tbody>
        </table>
      </TableWrap>
      <div className="hint">
        动态停站：每站一行 = decide_outage 派生方案（不新增站、不迁移机队）+ 同一冻结任务集上的故障仿真；deltas = 故障仿真 − 基线仿真；受影响任务恢复率 = 原由故障站服务的任务在故障仿真中 delivered 的比例。失败/不可行行单独保留，不删除。
      </div>
    </Panel>
  );
}

export function useWorkbenchD(): WorkbenchPanels {
  const { state, actions } = useApp();
  const dirty = useDirty();
  const [tab, setTab] = useState<DTab>('experiments');
  const [selectedExps, setSelectedExps] = useState<Record<string, boolean>>(() =>
    Object.fromEntries(ALL_EXP_IDS.map((id) => [id, RECOMMENDED_EXP_IDS.includes(id)])),
  );
  const [expFilter, setExpFilter] = useState<'all' | 'ok' | 'not_ok'>('all');
  const [outageSiteId, setOutageSiteId] = useState<string | null>(null);
  const [runCase, setRunCase] = useState<string>('all');
  const [runScenario, setRunScenario] = useState<'all' | 'current'>('all');
  const [runKind, setRunKind] = useState<string>('all');
  const [runWindow, setRunWindow] = useState<'all' | '1h' | '24h' | '7d'>('all');
  // 服务达标建议（D17.4）网格与目标输入（默认 K=2,3,4（与场景 K 对齐）× 机队 2,4,8 = 9 组合）
  const [stTargetCr, setStTargetCr] = useState<string>('');
  const [stTargetOt, setStTargetOt] = useState<string>('');
  // 默认 K 列表与当前方案/场景 K 对齐：K, K+1, K+2（用户手动编辑后以输入为准）。
  const kForGrid = state.solutions[state.activeAlgorithm]?.k ?? state.draft.k ?? 2;
  const [stKText, setStKText] = useState<string>('');
  const stKEffective = stKText.trim() === '' ? `${kForGrid},${kForGrid + 1},${kForGrid + 2}` : stKText;
  const [stFleetText, setStFleetText] = useState<string>('2,4,8');
  const [stMaxCombos, setStMaxCombos] = useState<number>(16);

  const parseList = (text: string): number[] => {
    const out: number[] = [];
    for (const part of text.split(/[,，\s]+/)) {
      if (!part.trim()) continue;
      const n = Number(part);
      if (Number.isFinite(n) && !out.includes(n)) out.push(n);
    }
    return out;
  };
  const stKValues = useMemo(() => parseList(stKEffective).filter((n) => Number.isInteger(n) && n >= 1 && n <= 6), [stKEffective]);
  const stFleetValues = useMemo(() => parseList(stFleetText).filter((n) => Number.isInteger(n) && n >= 1), [stFleetText]);
  const stCombos = stKValues.length * stFleetValues.length;
  const parseRate = (text: string): number | null => {
    const t = text.trim();
    if (!t) return null;
    const v = Number(t);
    if (!Number.isFinite(v) || v < 0 || v > 100) return null;
    return v / 100;
  };
  const stTargetCrValue = parseRate(stTargetCr);
  const stTargetOtValue = parseRate(stTargetOt);
  const stTargetsInvalid = (stTargetCr.trim() !== '' && stTargetCrValue === null) || (stTargetOt.trim() !== '' && stTargetOtValue === null);
  const stGridError = stKValues.length === 0
    ? 'K 列表需为 1..6 的整数（如 1,2,3）'
    : stFleetValues.length === 0
      ? '总机队列表需为正整数（如 2,4,8）'
      : stCombos > stMaxCombos
        ? `组合数 ${stCombos} 超过组合预算 max_combos=${stMaxCombos}（后端会返回 VALIDATION_ERROR）`
        : null;
  const stOptions = useMemo<ExperimentRunOptions>(
    () => ({
      k_values: stKValues,
      fleet_values: stFleetValues,
      target_completion_rate: stTargetCrValue,
      target_on_time_rate: stTargetOtValue,
      max_combos: stMaxCombos,
    }),
    [stKValues, stFleetValues, stTargetCrValue, stTargetOtValue, stMaxCombos],
  );

  const active = state.solutions[state.activeAlgorithm] ?? null;
  const exp = state.experiments;
  const bench = state.benchmark;
  const rows: ExperimentRow[] = exp?.rows ?? [];
  const stability: ExperimentStability | null = exp?.stability ?? null;
  const pairedSummary: ExperimentPairingSummary | null = exp?.paired_summary ?? null;
  const serviceTarget: ExperimentServiceTargetSummary | null = exp?.service_target ?? null;
  const expCounts = exp?.counts ?? exp?.status_counts ?? {};
  const aliases = useMemo(() => siteAliasMap(active?.selected_sites ?? []), [active]);
  const selectedSites = active?.selected_sites ?? [];
  const outageSite = outageSiteId && selectedSites.includes(outageSiteId) ? outageSiteId : (selectedSites[0] ?? '');

  const simCurrent = state.simulation && active && state.simulation.solution_id === active.solution_id ? state.simulation : null;
  const outageDecision = state.decision && state.decision.kind === 'outage' && active && state.decision.parent_solution_id === active.solution_id ? state.decision : null;
  const outageSim = outageDecision && state.outageSimulation && state.outageSimulation.solution_id === outageDecision.solution.solution_id ? state.outageSimulation : null;

  useEffect(() => {
    if (tab === 'archive' && state.runHistory.length === 0 && !state.busy) void actions.refreshRuns();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [tab]);

  useEffect(() => {
    // 恢复历史运行时若带回停站决策 / 停站仿真上下文，直接落在“故障恢复”页，而不是停在运行档案。
    if (state.historyRunId && (outageSim || outageDecision)) setTab('outage');
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [state.historyRunId]);

  const selectedIds = ALL_EXP_IDS.filter((id) => selectedExps[id]);
  const estimate = (item: ExpItem) =>
    typeof item.variants === 'function' ? item.variants({ selectedSites: selectedSites.length, serviceCombos: stCombos }) : item.variants;
  const totalVariants = EXP_GROUPS.reduce((acc, g) => acc + g.items.filter((i) => selectedExps[i.id]).reduce((a, i) => a + estimate(i), 0), 0);
  const mainMatrixOptions = useMemo<ExperimentRunOptions>(() => {
    const k = state.scenario?.siting_config.k_max ?? state.draft.k;
    if (selectedIds.includes('service_target')) {
      // service_target 的 k_values 必须在 1..6 且与卡片网格一致；同一次运行内其他实验复用同一 k 网格。
      return {
        ...stOptions,
        k_values: stKValues.length > 0 ? stKValues : [k, k + 1, k + 2],
        demand_multipliers: [0.5, 1, 2],
        wind_levels_mps: [5, 12],
      };
    }
    return {
      k_values: [k, k + 1, k + 2],
      demand_multipliers: [0.5, 1, 2],
      wind_levels_mps: [5, 12],
    };
  }, [selectedIds, stOptions, stKValues, state.draft.k, state.scenario?.siting_config.k_max]);

  // ------------------------------------------------------------ 图表
  const kRows = useMemo(
    () =>
      rows
        .filter((r) => r.experiment === 'k_budget' && r.status === 'ok')
        .map((r) => ({ k: numOrNull(r.params?.k) ?? numOrNull(r.metrics?.k) ?? 0, sol: solutionOf(r), raw: r }))
        .sort((a, b) => a.k - b.k),
    [rows],
  );

  const kCoverageOption = useMemo<ChartOption | null>(() => {
    if (kRows.length === 0) return null;
    return {
      tooltip: { trigger: 'axis', ...CHART_TOOLTIP },
      legend: { ...CHART_LEGEND, top: 0, data: ['覆盖率'] },
      grid: { left: 48, right: 16, top: 46, bottom: 28 },
      xAxis: { type: 'category', data: kRows.map((p) => `K=${p.k}`), ...CHART_AXIS, splitLine: { show: false } },
      yAxis: { type: 'value', name: '覆盖率', min: 0, max: 1, ...CHART_AXIS },
      series: [
        {
          name: '覆盖率',
          type: 'line',
          symbolSize: 7,
          data: kRows.map((p) => Number((p.sol?.coverage_metrics?.coverage_ratio ?? 0).toFixed(4))),
          itemStyle: { color: CHART.primary },
          lineStyle: { width: 2.4, color: CHART.primary },
        },
      ],
    };
  }, [kRows]);

  const kRuntimeOption = useMemo<ChartOption | null>(() => {
    const pts = rows
      .filter((r) => r.experiment === 'k_budget' && r.status === 'ok')
      .map((r) => ({ k: numOrNull(r.params?.k) ?? numOrNull(r.metrics?.k) ?? 0, ms: numOrNull(solutionOf(r)?.runtime_ms) }))
      .filter((p) => p.ms !== null)
      .sort((a, b) => a.k - b.k);
    if (pts.length === 0) return null;
    return {
      tooltip: { trigger: 'axis', ...CHART_TOOLTIP },
      legend: { ...CHART_LEGEND, top: 0, data: ['规划时间（求解 runtime）'] },
      grid: { left: 56, right: 16, top: 46, bottom: 28 },
      xAxis: { type: 'category', data: pts.map((p) => `K=${p.k}`), ...CHART_AXIS, splitLine: { show: false } },
      yAxis: { type: 'value', name: 'ms', min: 0, ...CHART_AXIS },
      series: [
        {
          name: '规划时间（求解 runtime）',
          type: 'bar',
          barMaxWidth: 26,
          data: pts.map((p) => Number((p.ms ?? 0).toFixed(1))),
          itemStyle: { color: CHART.info, borderRadius: [4, 4, 0, 0] },
        },
      ],
    };
  }, [rows]);

  const fleetRows = useMemo(
    () =>
      rows
        .filter((r) => r.experiment === 'fixed_fleet_sensitivity' && r.status === 'ok')
        .map((r) => ({ k: fleetOfRow(r)?.k ?? 0, fleet: fleetOfRow(r), sim: simRatesOf(r), raw: r }))
        .sort((a, b) => a.k - b.k),
    [rows],
  );

  const fleetOption = useMemo<ChartOption | null>(() => {
    if (fleetRows.length === 0) return null;
    return {
      tooltip: { trigger: 'axis', ...CHART_TOOLTIP },
      legend: { ...CHART_LEGEND, top: 0, data: ['机队数（架）', '完成率（%）'] },
      grid: { left: 48, right: 56, top: 54, bottom: 28 },
      xAxis: { type: 'category', data: fleetRows.map((p) => `K=${p.k}`), ...CHART_AXIS, splitLine: { show: false } },
      yAxis: [
        { type: 'value', name: '机队数（架）', min: 0, ...CHART_AXIS, splitLine: { lineStyle: { color: CHART.split, type: 'dashed' as const } } },
        { type: 'value', name: '完成率（%）', min: 0, max: 100, ...CHART_AXIS, splitLine: { show: false } },
      ],
      series: [
        {
          name: '机队数（架）',
          type: 'bar',
          barMaxWidth: 26,
          data: fleetRows.map((p) => p.fleet?.totalDrones ?? 0),
          itemStyle: { color: CHART.info, borderRadius: [4, 4, 0, 0] },
        },
        {
          name: '完成率（%）',
          type: 'line',
          yAxisIndex: 1,
          symbolSize: 7,
          data: fleetRows.map((p) => Number(((p.sim?.completionRate ?? 0) * 100).toFixed(1))),
          itemStyle: { color: CHART.primary },
          lineStyle: { width: 2.2, color: CHART.primary, type: 'dashed' },
        },
      ],
    };
  }, [fleetRows]);

  // 实验表过滤
  const filteredRows = useMemo(
    () =>
      rows.filter((r) => {
        if (expFilter === 'ok' && r.status !== 'ok') return false;
        if (expFilter === 'not_ok' && r.status === 'ok') return false;
        return true;
      }),
    [expFilter, rows],
  );
  const failedRows = useMemo(() => rows.filter((r) => r.status !== 'ok'), [rows]);
  const countByStatus = useMemo(() => {
    const out: Record<string, number> = { ok: 0, infeasible: 0, time_limited: 0, failed: 0 };
    for (const r of rows) out[r.status] = (out[r.status] ?? 0) + 1;
    return out;
  }, [rows]);

  // ------------------------------------------------------------ 运行档案过滤
  const filteredRuns = useMemo(() => {
    const now = Date.now();
    const windowMs = runWindow === '1h' ? 3600e3 : runWindow === '24h' ? 86400e3 : runWindow === '7d' ? 7 * 86400e3 : null;
    return state.runHistory.filter((r) => {
      if (runKind !== 'all' && r.kind !== runKind) return false;
      if (runScenario === 'current' && (!state.scenario || r.scenario_id !== state.scenario.scenario_id)) return false;
      if (runCase !== 'all') {
        if (r.case_id) {
          if (r.case_id !== runCase) return false;
        } else if (runCase === 'amazon_almrrc13_v1') {
          if (r.kind !== 'benchmark') return false;
        } else if (runCase !== state.loadedCaseId) {
          return false;
        }
      }
      if (windowMs !== null) {
        const t = new Date(r.created_at).getTime();
        if (Number.isFinite(t) && now - t > windowMs) return false;
      }
      return true;
    });
  }, [runCase, runKind, runScenario, runWindow, state.loadedCaseId, state.runHistory, state.scenario]);

  const runKinds = useMemo(() => [...new Set(state.runHistory.map((r) => r.kind))].sort(), [state.runHistory]);

  // 导出清单（来自当前状态；package_type/recompute_capable 来自后端响应）
  const exportRuns = useMemo(() => {
    const items: Array<{ label: string; runId: string | null }> = [
      { label: '网络计算', runId: state.network?.runId ?? null },
      { label: '对照网络（仅换策略）', runId: state.compareNetwork?.runId ?? null },
      { label: '选址随机基线', runId: state.solutions.random?.runId ?? null },
      { label: '选址贪心基线', runId: state.solutions.greedy?.runId ?? null },
      { label: '选址 MILP', runId: state.solutions.milp?.runId ?? null },
      { label: '决策动作', runId: state.decision?.runId ?? null },
      { label: '任务集生成', runId: state.taskSet?.runId ?? null },
      { label: '基线仿真', runId: state.simulation?.runId ?? null },
      { label: '停一站仿真', runId: state.outageSimulation?.runId ?? null },
      { label: '实验矩阵', runId: state.experiments?.runId ?? null },
      { label: 'Amazon 校验', runId: state.benchmark?.runId ?? null },
    ];
    return items.filter((x) => x.runId);
  }, [state.benchmark, state.compareNetwork, state.decision, state.experiments, state.network, state.outageSimulation, state.simulation, state.solutions, state.taskSet]);

  const exportWarnings = useMemo(() => {
    const out: string[] = [];
    for (const w of state.simulation?.warnings ?? []) out.push(`仿真：${w}`);
    if (state.network?.warnings?.length) out.push(`网络告警 ${state.network.warnings.length} 条`);
    for (const alg of ['random', 'greedy', 'milp'] as const) {
      const sol = state.solutions[alg];
      if (!sol) continue;
      const proof = proofOf(sol);
      if (proof.optimality === 'heuristic_not_proven' && alg === 'milp') out.push('容量启发式方案不称最优');
      if (proof.optimality === 'heuristic_not_proven' && alg !== 'milp') out.push(`${ALGORITHM_LABEL[alg] ?? alg}为启发式（未证最优）`);
      if (!proof.proven && alg === 'milp' && proof.optimality !== 'heuristic_not_proven') out.push(`MILP 方案未证明最优：${proof.label}`);
    }
    if (state.experiments) {
      const nonOk = state.experiments.rows.filter((r) => r.status !== 'ok').length;
      if (nonOk > 0) out.push(`实验未成功行 ${nonOk} 个（infeasible/time_limited/failed 逐行保留）`);
    }
    return out;
  }, [state.network, state.simulation, state.solutions, state.experiments]);

  // 导出前可复算性估计（前端按当前会话状态与后端导出规则估计；最终以后端导出响应 manifest 为准）
  // 后端语义（7fa412d / 8aee2cf）：decision/experiment/benchmark/prepare 是报告附件，随包做成员哈希校验、
  // 不参与离线复算，也不使整包降级；只有缺场景快照/缺算法版本/无可复算计算链/缺父链时才是 report_package。
  const exportPrecheck = useMemo(() => {
    const hasNetwork = Boolean(state.network?.runId || state.compareNetwork?.runId);
    const hasSiting = Boolean(state.solutions.random?.runId || state.solutions.greedy?.runId || state.solutions.milp?.runId);
    const hasTaskSet = Boolean(state.taskSet?.runId);
    const hasSimulation = Boolean(state.simulation?.runId || state.outageSimulation?.runId);
    const computeKinds: string[] = [];
    if (hasNetwork) computeKinds.push('network');
    if (hasSiting) computeKinds.push('siting');
    if (hasTaskSet) computeKinds.push('task_set');
    if (hasSimulation) computeKinds.push('simulation');
    const reportOnly: string[] = [];
    if (state.decision?.runId) reportOnly.push('decision');
    if (state.experiments?.runId) reportOnly.push('experiment');
    if (state.benchmark?.runId) reportOnly.push('benchmark');
    const missing: string[] = [];
    if (exportRuns.length === 0) missing.push('尚无任何运行记录');
    if (!state.scenario) missing.push('尚未创建冻结场景（无场景快照）');
    if (computeKinds.length === 0 && exportRuns.length > 0) {
      missing.push('没有可复算运行（network / siting / task_set / simulation）；仅含报告型运行时后端 missing_for_recompute 写 “no replayable compute runs …”，整包为 report_package');
    }
    if (hasSiting && !hasNetwork) missing.push('siting 运行缺父网络（network）');
    if (hasTaskSet && !hasNetwork) missing.push('task_set 运行缺父网络/方案（network/siting）');
    if (hasSimulation && !hasTaskSet) missing.push('simulation 运行缺父任务集（task_set）');
    const cautions: string[] = [];
    if (state.compareNetwork && state.snapshotOrigin === 'history') cautions.push('对照网络来自其他会话的同参数复制场景（需后端保留其冻结场景快照）');
    const expected: 'recomputation_package' | 'report_package' =
      missing.length === 0 ? 'recomputation_package' : 'report_package';
    return { expected, missing, cautions, computeKinds: [...new Set(computeKinds)], reportOnly };
  }, [state.scenario, state.snapshotOrigin, state.taskSet, state.network, state.compareNetwork, state.solutions, state.simulation, state.outageSimulation, state.decision, state.experiments, state.benchmark, exportRuns.length]);

  // ------------------------------------------------------------ 视图：实验比较
  const serviceTargetCard = (
    <Panel title="服务达标建议：输入目标与枚举网格" icon={<IconTarget size={15} />} right={<span className="tag tag-warn">有限枚举建议 · 不宣称全局联合最优</span>}>
      <div className="hint">
        输入目标完成率/准时率（可选，百分比）与 K 列表、总机队列表；后端对每个 (K, F) 用 MILP 求解 K 站 → 按 D11 商/余数规则把 F 架分配到实际选中站（fleet_allocation）→ 同一冻结任务集仿真。组合数 = K 数 × 机队数，受组合预算 max_combos 限制。
      </div>
      <div className="form-grid">
        <div className="field">
          <label htmlFor="st-target-cr" className="field-label"><span>目标完成率</span><span className="field-unit">%</span><span className="field-range">0–100 · 可空</span></label>
          <input id="st-target-cr" type="number" inputMode="decimal" min={0} max={100} step={1} value={stTargetCr} placeholder="留空 = 不设目标" onChange={(e) => setStTargetCr(e.target.value)} />
          <div className="field-hint">如填 80 表示 completion_rate ≥ 0.80；留空则 meets_target=null。</div>
        </div>
        <div className="field">
          <label htmlFor="st-target-ot" className="field-label"><span>目标准时率</span><span className="field-unit">%</span><span className="field-range">0–100 · 可空</span></label>
          <input id="st-target-ot" type="number" inputMode="decimal" min={0} max={100} step={1} value={stTargetOt} placeholder="留空 = 不设目标" onChange={(e) => setStTargetOt(e.target.value)} />
          <div className="field-hint">如填 90 表示 on_time_rate ≥ 0.90；可只设其中一项。</div>
        </div>
        <div className="field">
          <label htmlFor="st-k-list" className="field-label"><span>K 列表</span><span className="field-unit">站</span><span className="field-range">1–6 整数</span></label>
          <input id="st-k-list" type="text" value={stKEffective} placeholder={`${kForGrid},${kForGrid + 1},${kForGrid + 2}`} onChange={(e) => setStKText(e.target.value)} />
          <div className="field-hint">逗号分隔（默认 2,3,4 与场景 K 对齐）；selected_site_count 可能小于 K（空站不计）。当前解析：[{stKValues.join(', ') || '—'}]</div>
        </div>
        <div className="field">
          <label htmlFor="st-fleet-list" className="field-label"><span>总机队列表</span><span className="field-unit">架</span><span className="field-range">正整数</span></label>
          <input id="st-fleet-list" type="text" value={stFleetText} placeholder="2,4,8" onChange={(e) => setStFleetText(e.target.value)} />
          <div className="field-hint">每组合的总机队 F；按 D11 规则分配（base=F//n，rem=F%n）。当前解析：[{stFleetValues.join(', ') || '—'}]</div>
        </div>
        <NumberField label="组合预算 max_combos" value={stMaxCombos} min={1} step={1} unit="组" hint="K 数 × 机队数超过此值时后端返回 VALIDATION_ERROR" onChange={setStMaxCombos} />
      </div>
      {stTargetsInvalid ? <Notice tone="warn">目标完成率/准时率需为 0–100 的百分数；留空表示不设该目标。</Notice> : null}
      {stGridError ? <Notice tone="warn">{stGridError}</Notice> : null}
      <div className="btn-row">
        <button
          type="button"
          className="btn-secondary"
          disabled={!state.scenario || Boolean(state.busy) || Boolean(stGridError) || stTargetsInvalid}
          onClick={() => void actions.runExperiments(['service_target'], stOptions)}
        >
          <IconPlay size={14} />
          运行服务达标建议（{stCombos} 组合）
        </button>
        <span className="small muted">只运行 service_target；{state.scenario ? `使用冻结场景 ${state.scenario.scenario_id}` : '需先在 B 计算网络创建冻结场景'}。</span>
      </div>
      <div className="small muted">
        边界：不宣称全局联合最优，仅对枚举组合 (K, F)、MILP 选址方法与 D11 机队分配规则负责；无成本来源，不比较货币成本。当前目标：完成率 {stTargetCrValue === null ? '未设' : `≥ ${fmtPct(stTargetCrValue)}`} · 准时率 {stTargetOtValue === null ? '未设' : `≥ ${fmtPct(stTargetOtValue)}`}。
      </div>
    </Panel>
  );

  const expSelectionPanel = (
    <>
      <Panel title="选择要回答的问题（分组复选）" icon={<IconFlask size={15} />} right={<span className="muted small">已选 {selectedIds.length}/{ALL_EXP_IDS.length} 项 · 预计约 {totalVariants} 个变体</span>}>
        <div className="hint">
          不必每次跑全部 13 类：默认勾选推荐子集（{RECOMMENDED_EXP_IDS.length} 类），可按问题勾选分组实验后明确提交。所有对比固定同一候选集、同一接收映射、同一任务集规则；差异只来自显式列出的 params。预计变体数为前端估算（k_values=[K,K+1,K+2]、demand=[0.5,1,2]、wind=[5,12]，service_target 取上方卡片网格），实际以返回行为准。后端单次实验上限约 64 个变体。
        </div>
        {totalVariants > 64 ? (
          <Notice tone="warn" title={`预计约 ${totalVariants} 个变体，超过后端单次实验上限（约 64）`}>
            请缩小 K/机队网格或减少勾选的实验，否则后端会以 VALIDATION_ERROR 拒绝。
          </Notice>
        ) : null}
        {EXP_GROUPS.map((g) => {
          const groupSelected = g.items.filter((i) => selectedExps[i.id]).length;
          const groupVariants = g.items.filter((i) => selectedExps[i.id]).reduce((a, i) => a + estimate(i), 0);
          return (
            <fieldset key={g.id} className="exp-group">
              <legend>
                <strong>{g.title}</strong>
                <span className="muted small">（已选 {groupSelected}/{g.items.length} · 约 {groupVariants} 个变体）</span>
              </legend>
              <div className="small muted exp-group-q">{g.question}</div>
              <div className="exp-items">
                {g.items.map((it) => (
                  <label key={it.id} className={`exp-item${selectedExps[it.id] ? ' on' : ''}`}>
                    <input
                      type="checkbox"
                      checked={Boolean(selectedExps[it.id])}
                      onChange={(e) => setSelectedExps((prev) => ({ ...prev, [it.id]: e.target.checked }))}
                    />
                    <span className="exp-item-main">
                      <span className="exp-item-title">
                        <strong>{it.label}</strong>
                        <span className="tag">约 {estimate(it)} 变体</span>
                        <span className={`tag ${it.burden === '重' ? 'tag-warn' : 'tag-neutral'}`}>负担{it.burden}</span>
                        <span className="tag tag-neutral" title={EXPERIMENT_EVIDENCE_KIND[it.id] ?? ''}>{EVIDENCE_KIND_LABEL[EXPERIMENT_EVIDENCE_KIND[it.id] ?? ''] ?? EXPERIMENT_EVIDENCE_KIND[it.id] ?? '—'}</span>
                      </span>
                      <span className="small muted">{it.question}</span>
                    </span>
                  </label>
                ))}
              </div>
            </fieldset>
          );
        })}
        <div className="btn-row">
          <button type="button" className="btn-secondary sm" onClick={() => setSelectedExps(Object.fromEntries(ALL_EXP_IDS.map((id) => [id, RECOMMENDED_EXP_IDS.includes(id)])))}>推荐子集</button>
          <button type="button" className="btn-secondary sm" onClick={() => setSelectedExps(Object.fromEntries(ALL_EXP_IDS.map((id) => [id, true])))}>全选</button>
          <button type="button" className="btn-secondary sm" onClick={() => setSelectedExps(Object.fromEntries(ALL_EXP_IDS.map((id) => [id, false])))}>清空</button>
        </div>
        {dirty.length > 0 ? (
          <Notice tone="warn" title="草稿有未应用修改">
            实验矩阵使用当前冻结场景 {state.scenario?.scenario_id ?? '—'} 的参数，不读取草稿。如需新参数，请先到“站点布局”应用参数并重建网络。
          </Notice>
        ) : null}
      </Panel>
    </>
  );

  const expResultsPanel = (
    <>
      <Panel title="实验结果" icon={<IconChart size={15} />} right={exp?.runId ? <span className="mono small muted">{exp.runId}</span> : undefined}>
        {rows.length === 0 ? (
          <EmptyState icon={<IconChart size={16} />} hint="先勾选上方实验问题，再点击底部“运行实验矩阵”。">
            尚无实验结果。
          </EmptyState>
        ) : (
          <>
            <StatGrid cols={4}>
              <Stat label="实验行数" value={exp?.row_count ?? rows.length} unit="行" sub={exp?.runId ? `run ${exp.runId.slice(0, 22)}…` : undefined} />
              <Stat label="成功（ok）" value={exp?.ok_count ?? countByStatus.ok} unit="行" tone="primary" />
              <Stat
                label="不可行 / 限时 / 失败"
                value={`${exp?.infeasible_count ?? expCounts.infeasible ?? countByStatus.infeasible} / ${exp?.time_limited_count ?? expCounts.time_limited ?? countByStatus.time_limited} / ${exp?.failed_count ?? expCounts.failed ?? countByStatus.failed}`}
                unit="行"
                tone={(failedRows.length > 0 || (exp?.failed_count ?? 0) > 0) ? 'bad' : 'default'}
                sub="行状态分离：infeasible/time_limited/failed 逐行保留，不记为 ok"
              />
              <Stat label="基线 K" value={exp?.base_k ?? '—'} sub={`证据类型 ${exp?.experiment_kinds ? Object.keys(exp.experiment_kinds).length : '—'} 类`} />
            </StatGrid>
            {failedRows.length > 0 ? (
              <Notice tone="bad" title={`未成功变体（${failedRows.length} 个：infeasible / time_limited / failed，单独列出，不删改）`}>
                <ul className="tight">
                  {failedRows.map((r) => {
                    const kinds = r.evidence_kind ?? EXPERIMENT_EVIDENCE_KIND[r.experiment] ?? '';
                    const ffReason = fixedFleetFailureReason(r);
                    return (
                      <li key={`${r.experiment}-${r.variant_id}`}>
                        <StatusPill tone={rowStatusTone(r.status)}>{rowStatusLabel(r.status)}</StatusPill>{' '}
                        {EXPERIMENT_LABELS[r.experiment] ?? r.experiment} / {r.variant_id}
                        {kinds ? <span className="tag tag-neutral"> {EVIDENCE_KIND_LABEL[kinds] ?? kinds}</span> : null}：
                        {ffReason ?? `${r.reason?.code ?? 'ERROR'} · ${r.reason?.message ?? (r.metrics?.infeasible_reason as string | undefined) ?? '未给出原因'}`}
                      </li>
                    );
                  })}
                </ul>
              </Notice>
            ) : null}

            {kCoverageOption || kRuntimeOption ? (
              <SubSection title="K 预算曲线（覆盖率与规划时间分开）">
                <div className="chart-duo">
                  {kCoverageOption ? (
                    <div className="chart-card">
                      <div className="chart-title">覆盖率（0–1，人口权重口径）</div>
                      <Chart option={kCoverageOption} height={196} ariaLabel="K 预算曲线：覆盖率" />
                    </div>
                  ) : null}
                  {kRuntimeOption ? (
                    <div className="chart-card">
                      <div className="chart-title">规划时间（求解 runtime，ms）</div>
                      <Chart option={kRuntimeOption} height={196} ariaLabel="K 预算曲线：规划时间" />
                    </div>
                  ) : null}
                </div>
                <div className="hint">K 曲线把覆盖率与规划时间分成两张图：覆盖率不是完成率，规划时间不是仿真交付时间。</div>
              </SubSection>
            ) : null}

            {fleetOption ? (
              <SubSection title="固定总机队资源曲线（机队数 + 仿真完成率）">
                <div className="chart-card">
                  <Chart option={fleetOption} height={210} ariaLabel="固定总机队：机队数与完成率" />
                </div>
                <div className="hint">资源曲线报告实际机队数 total_drones（架）与同一任务集规则下的仿真完成率（%），不把完成率与覆盖率画成同一含义。</div>
              </SubSection>
            ) : null}

            {serviceTarget ? (
              <ServiceTargetResults
                summary={serviceTarget}
                rows={rows}
                runId={exp?.runId}
                taskInfo={exp?.service_target_task_set}
                aliases={aliases}
              />
            ) : null}

            {pairedSummary ? <PairingPanel summary={pairedSummary} rows={rows} aliases={aliases} /> : null}

            {stability ? <StabilityPanel stability={stability} /> : null}

            <SubSection title="明细表" right={
              <div className="filter-chips">
                {(
                  [
                    ['all', `全部 ${rows.length}`],
                    ['ok', `成功 ${rows.filter((r) => r.status === 'ok').length}`],
                    ['not_ok', `未成功 ${failedRows.length}`],
                  ] as const
                ).map(([k, label]) => (
                  <button key={k} type="button" className={`chip-toggle${expFilter === k ? ' on' : ''}`} aria-pressed={expFilter === k} onClick={() => setExpFilter(k)}>
                    {label}
                  </button>
                ))}
              </div>
            }>
              <TableWrap maxHeight={420}>
                <table className="data dense exp-rows-table">
                  <thead>
                    <tr>
                      <th>实验 / 变体</th>
                      <th>证据类型</th>
                      <th className="num">规划覆盖率</th>
                      <th className="num">仿真完成率</th>
                      <th className="num">仿真准时率</th>
                      <th className="num">交付（规划 / 仿真）</th>
                      <th>证明状态</th>
                      <th>状态</th>
                    </tr>
                  </thead>
                  <tbody>
                    {filteredRows.map((r) => {
                      const cov = coverageOf(r);
                      const sim = simRatesOf(r);
                      const net = networkOf(r);
                      const fleet = fleetOfRow(r);
                      const sol = solutionOf(r);
                      const plannedMean = sol?.objective?.weighted_mean_delivery_s;
                      const proof = proofFromSummary(sol);
                      const params = r.params ?? {};
                      const paramText = Object.entries(params)
                        .filter(([, v]) => typeof v !== 'object')
                        .slice(0, 4)
                        .map(([k, v]) => `${k}=${typeof v === 'string' && v.length > 18 ? '…' : String(v)}`)
                        .join(' · ');
                      const stab = r.experiment === 'selection_stability' ? r.metrics : null;
                      const kind = r.evidence_kind ?? (exp?.experiment_kinds?.[r.experiment] ?? EXPERIMENT_EVIDENCE_KIND[r.experiment] ?? '');
                      const ffReason = fixedFleetFailureReason(r);
                      return (
                        <tr key={`${r.experiment}-${r.variant_id}`}>
                          <td>
                            <div><strong>{EXPERIMENT_LABELS[r.experiment] ?? r.experiment}</strong> <span className="mono small muted">{r.variant_id}</span></div>
                            {paramText ? <div className="small muted" title={JSON.stringify(params)}>{paramText}</div> : null}
                            {fleet ? (
                              <div className="small muted">
                                固定总机队 {fleet.fixedTotal ?? '—'} 架 · 总机数 {fleet.totalDrones ?? '—'} 架 · 分配 {allocationText(fleet.allocation, aliases)}
                              </div>
                            ) : null}
                            {r.experiment === 'service_target' && (r.metrics?.fleet_allocation != null) ? (
                              <div className="small muted">K={String(r.metrics?.k ?? params.k ?? '—')} · F={String(r.metrics?.total_fleet ?? params.fleet ?? '—')} · 分配 {allocationText(r.metrics.fleet_allocation, aliases)}</div>
                            ) : null}
                            {r.experiment === 'random_orders_pairing' && r.metrics ? (
                              <div className="small muted">seed {String(r.metrics.seed ?? params.seed ?? '—')} · paired Δ完成率 {fmtDeltaByKey('completion_rate', r.metrics.deltas?.completion_rate)}</div>
                            ) : null}
                            {r.experiment === 'site_outage' && r.variant_id !== 'base' && r.metrics?.site_id ? (
                              <div className="small muted">故障站 {aliasOf(aliases, String(r.metrics.site_id))} · 恢复 {String(r.metrics.recovered_tasks ?? '—')}/{String(r.metrics.affected_tasks ?? '—')}</div>
                            ) : null}
                            {stab && typeof stab.optimality === 'string' ? <div className="small muted mono">optimality: {stab.optimality}</div> : null}
                            {net ? <div className="small muted">可用边 {net.eligible_edge_count}/{net.edge_count}</div> : null}
                          </td>
                          <td>
                            <span className="tag tag-neutral" title={kind}>{EVIDENCE_KIND_LABEL[kind] ?? kind ?? '—'}</span>
                            {r.artifacts && r.artifacts.length > 0 ? <div className="row-sub small muted">{r.artifacts.length} 个产物</div> : null}
                          </td>
                          <td className="num">
                            {cov ? fmtPct(cov.coverage_ratio) : r.experiment === 'selection_stability' && typeof r.metrics?.coverage_ratio === 'number' ? fmtPct(r.metrics.coverage_ratio) : r.experiment === 'service_target' && typeof r.metrics?.coverage_ratio === 'number' ? fmtPct(r.metrics.coverage_ratio) : '—'}
                            {cov ? <div className="row-sub small muted">{fmtNum(cov.covered_weight, 1)}/{fmtNum(cov.total_weight, 1)}</div> : null}
                          </td>
                          <td className="num">
                            {sim?.completionRate != null ? fmtPct(sim.completionRate) : '—'}
                            {sim && (sim.released !== null || sim.notReleased !== null) ? (
                              <div className="row-sub small muted" title="released / not_released：未释放任务不计入完成率分母（D12）">
                                释放 {sim.released ?? '—'} · 未释放 {sim.notReleased ?? '—'} · 未完成 {sim.unfinished ?? '—'}
                              </div>
                            ) : null}
                          </td>
                          <td className="num">{sim?.onTimeRate != null ? fmtPct(sim.onTimeRate) : '—'}</td>
                          <td className="num">
                            {plannedMean !== undefined && plannedMean !== null && Number.isFinite(plannedMean) ? `${fmtNum(plannedMean, 1)} s` : '—'}
                            <div className="row-sub small muted">仿真 {sim?.meanDeliveryS != null ? `${fmtNum(sim.meanDeliveryS, 1)} s` : '—'}</div>
                          </td>
                          <td>
                            {proof ? (
                              <StatusPill tone={proof.proven ? 'done' : proof.tone === 'bad' ? 'failed' : 'warn'} title={proof.raw}>{proof.label}</StatusPill>
                            ) : r.experiment === 'service_target' && r.metrics?.optimality ? (
                              (() => {
                                const p2 = proofFromFields(r.metrics.optimality ?? null, r.metrics.proven_optimal ?? null);
                                return p2 ? <StatusPill tone={p2.proven ? 'done' : p2.tone === 'bad' ? 'failed' : 'warn'} title={p2.raw}>{p2.label}</StatusPill> : '—';
                              })()
                            ) : (
                              <span className="small muted">—</span>
                            )}
                          </td>
                          <td>
                            <StatusPill tone={rowStatusTone(r.status)}>{rowStatusLabel(r.status)}<span className="mono small"> {r.status}</span></StatusPill>
                            {r.status !== 'ok' ? <div className="row-sub small">{ffReason ?? r.reason?.message ?? (r.metrics?.infeasible_reason as string | undefined) ?? '见停站/配对面板'}</div> : null}
                          </td>
                        </tr>
                      );
                    })}
                    {filteredRows.length === 0 ? (
                      <tr><td colSpan={8} className="muted small">没有匹配当前过滤条件的行。</td></tr>
                    ) : null}
                  </tbody>
                </table>
              </TableWrap>
              <div className="hint">
                “规划覆盖率”来自静态选址解（不含排队）；“仿真完成率/准时率/交付”来自同一任务集规则下的动态仿真；两类指标不混用。规划时间/运行时间与仿真交付时间分开列出。行状态 ok/infeasible/time_limited/failed 由后端逐行判定（求解器 INFEASIBLE 不得记为 ok）；证明状态只认后端 optimality / proven_optimal。
              </div>
            </SubSection>
          </>
        )}
      </Panel>
    </>
  );

  const [expSelOpen, setExpSelOpen] = useState(false);
  const experimentsMain = rows.length > 0 ? (
    <>
      {expResultsPanel}
      {serviceTargetCard}
      <details className="adv-details" open={expSelOpen} onToggle={(e) => setExpSelOpen((e.target as HTMLDetailsElement).open)}>
        <summary>修改实验选择（已选 {selectedIds.length} / {ALL_EXP_IDS.length} 类，预计约 {totalVariants} 个变体）</summary>
        {expSelectionPanel}
      </details>
    </>
  ) : (
    <>
      {serviceTargetCard}
      {expSelectionPanel}
      {expResultsPanel}
    </>
  );

  // ------------------------------------------------------------ 视图：故障恢复
  const severity = state.simulation && simCurrent ? simCurrent : null;
  const outageReady = Boolean(active && state.taskSet && severity);
  const outageMain = (
    <>
      <Panel title="停一站并重新分配（同任务集前后对比）" icon={<IconAlert size={15} />}>
        {!active ? (
          <EmptyState icon={<IconAlert size={16} />} hint="先在“站点布局”求解三方案。">当前没有方案。</EmptyState>
        ) : (
          <>
            <div className="small muted">当前方案站点：{selectedSites.map((s) => `${aliasOf(aliases, s)}（${s.slice(-8)}）`).join('、')}</div>
            <div className="outage-picker" role="radiogroup" aria-label="选择要关闭的站点">
              {selectedSites.map((s) => (
                <label key={s} className={`site-option${s === outageSite ? ' active' : ''}`} title={s}>
                  <input type="radio" name="outage-site" value={s} checked={s === outageSite} onChange={() => setOutageSiteId(s)} />
                  <span className="mono">{aliasOf(aliases, s)}</span>
                  <span className="mono small muted">{s.slice(-12)}</span>
                </label>
              ))}
            </div>
            {!state.taskSet || !severity ? (
              <Notice tone="warn" title="需要基线任务集与仿真">
                停一站前后对比需要同一任务集 {state.taskSet ? `（已有 ${state.taskSet.task_set_id}）` : '（尚未生成）'} 与当前方案的基线仿真{severity ? '（已有）' : '（尚未仿真）'}。
                <div>
                  <button type="button" className="btn-secondary sm" onClick={() => actions.setTab('C')}>
                    去“航线与任务”生成任务集并仿真
                    <IconArrowRight size={13} />
                  </button>
                </div>
              </Notice>
            ) : (
              <div className="hint">
                将关闭 {aliasOf(aliases, outageSite)}，仅用剩余已建站重新分配（不新增站、不迁移机队），并在同一任务集 <span className="mono">{state.taskSet.task_set_id}</span>（hash {String(state.taskSet.hash).slice(0, 12)}）上重新仿真。
              </div>
            )}
            {outageDecision && outageSim && simCurrent ? (
              <>
                <SubSection title="故障前 / 故障后并排">
                  <TableWrap>
                    <table className="data compare-table outage-table">
                      <thead>
                        <tr>
                          <th>指标</th>
                          <th className="num">故障前（基线）</th>
                          <th className="num">故障后（剩余站）</th>
                          <th className="num">变化</th>
                        </tr>
                      </thead>
                      <tbody>
                        <tr>
                          <td>剩余站点</td>
                          <td className="num">{selectedSites.map((s) => aliasOf(aliases, s)).join(' ')}</td>
                          <td className="num">{(outageDecision.fixed_conditions.remaining_sites as string[] | undefined)?.map((s) => aliasOf(aliases, s)).join(' ') || (outageDecision.solution.selected_sites ?? []).map((s) => aliasOf(aliases, s)).join(' ') || '无'}</td>
                          <td className="num">−1 站（{aliasOf(aliases, String(outageDecision.fixed_conditions.failed_site ?? outageSite))}）</td>
                        </tr>
                        <tr>
                          <td>机队（架）</td>
                          <td className="num">{simCurrent.metrics.total_drones}</td>
                          <td className="num">{outageSim.metrics.total_drones}</td>
                          <td className="num">{outageSim.metrics.total_drones - simCurrent.metrics.total_drones}</td>
                        </tr>
                        <tr>
                          <td>完成率</td>
                          <td className="num">{fmtPct(simCurrent.metrics.completion_rate)}</td>
                          <td className="num">{fmtPct(outageSim.metrics.completion_rate)}</td>
                          <td className="num">{fmtSignedPp((outageSim.metrics.completion_rate - simCurrent.metrics.completion_rate) * 100)}</td>
                        </tr>
                        <tr>
                          <td>准时率</td>
                          <td className="num">{fmtPct(simCurrent.metrics.on_time_rate)}</td>
                          <td className="num">{fmtPct(outageSim.metrics.on_time_rate)}</td>
                          <td className="num">{fmtSignedPp((outageSim.metrics.on_time_rate - simCurrent.metrics.on_time_rate) * 100)}</td>
                        </tr>
                        <tr>
                          <td>峰值队列</td>
                          <td className="num">{simCurrent.metrics.peak_queue}</td>
                          <td className="num">{outageSim.metrics.peak_queue}</td>
                          <td className="num">{outageSim.metrics.peak_queue - simCurrent.metrics.peak_queue}</td>
                        </tr>
                        <tr>
                          <td>不可恢复任务 / 格</td>
                          <td className="num">0 格</td>
                          <td className="num">
                            {outageDecision.deltas.unrecoverable_cell_count ?? '—'} 格
                            <div className="row-sub small muted">权重 {fmtNum(outageDecision.deltas.unrecoverable_weight ?? 0, 1)}</div>
                          </td>
                          <td className="num">权重 {fmtNum(outageDecision.deltas.covered_weight_delta ?? 0, 1)}</td>
                        </tr>
                        <tr>
                          <td>未完成 / 拒绝 / 未释放</td>
                          <td className="num">{simCurrent.metrics.unfinished} / {simCurrent.metrics.rejected} / {simCurrent.metrics.not_released ?? '—'}</td>
                          <td className="num">{outageSim.metrics.unfinished} / {outageSim.metrics.rejected} / {outageSim.metrics.not_released ?? '—'}</td>
                          <td className="num">—</td>
                        </tr>
                        <tr>
                          <td>同一任务集</td>
                          <td className="num mono small" colSpan={2}>{state.taskSet?.task_set_id ?? '—'} · hash {String(state.taskSet?.hash ?? '').slice(0, 16)}…</td>
                          <td className="num small">相同</td>
                        </tr>
                      </tbody>
                    </table>
                  </TableWrap>
                </SubSection>
                <SubSection title="故障语义（来自后端决定）">
                  <KV
                    items={[
                      ['故障站', `${aliasOf(aliases, String(outageDecision.fixed_conditions.failed_site ?? outageSite))}（${String(outageDecision.fixed_conditions.failed_site ?? '—')}）`],
                      ['是否允许新增/重选址', outageDecision.fixed_conditions.resiting_allowed ? '是' : '否（禁止重选址）'],
                      ['机队是否迁移', outageDecision.fixed_conditions.drones_migrated ? '是' : '否（随机队随站失效）'],
                      ['恢复状态', String(outageDecision.fixed_conditions.recovery_status ?? '—')],
                      ['重分配格数', `${outageDecision.deltas.reassigned_cell_count ?? '—'} 格`],
                    ]}
                  />
                  {outageDecision.notes.length > 0 ? (
                    <ul className="tight small">
                      {outageDecision.notes.map((n) => (
                        <li key={n}>{n}</li>
                      ))}
                    </ul>
                  ) : null}
                </SubSection>
              </>
            ) : (
              <div className="hint">点击底部“停一站并重新分配”运行：仅用剩余已建站重新分配，并在同一任务集上重新仿真（故障前后使用同一任务 hash）。</div>
            )}
          </>
        )}
      </Panel>

      <OutageExperimentPanel rows={rows} aliases={aliases} />
    </>
  );

  // ------------------------------------------------------------ 视图：运行档案
  const archiveMain = (
    <>
      <Panel title="导出前内容清单" icon={<IconFile size={15} />} right={<StatusPill tone={exportRuns.length > 0 ? 'done' : 'idle'}>{exportRuns.length} 个运行待导出</StatusPill>}>
        <div className="export-grid">
          <div>
            <div className="list-title">运行记录</div>
            {exportRuns.length === 0 ? (
              <div className="hint">当前会话尚无运行记录：先计算网络或求解方案。</div>
            ) : (
              <ul className="tight small export-runs">
                {exportRuns.map((r) => (
                  <li key={r.label}>
                    <span>{r.label}</span>
                    <span className="mono small muted break">{r.runId}</span>
                  </li>
                ))}
              </ul>
            )}
          </div>
          <div>
            <div className="list-title">参数 / 任务 / 来源 / 警告</div>
            <KV
              items={[
                ['冻结场景', state.scenario ? `${state.scenario.scenario_id}（config_hash ${state.scenario.config_hash.slice(0, 10)}…）` : '—'],
                ['关键参数', state.scenario ? `K=${state.scenario.siting_config.k_max} · 巡航 ${fmtTrim(state.scenario.route_config.cruise_nap_m)} m NAP · 策略 ${state.scenario.route_config.policy} · 风速 ${fmtTrim(state.scenario.weather_snapshot.wind_speed_mps)} m/s` : '—'],
                ['任务集', state.taskSet ? `${state.taskSet.task_set_id}（${state.taskSet.tasks?.length ?? '—'} 任务 · hash ${String(state.taskSet.hash).slice(0, 12)}…）` : '未生成'],
                ['来源', `3DBAG / CBS / Open-Meteo 共 ${state.bundle?.source_manifests.length ?? 0} 条；Amazon 验证集（若运行）单独附 CC BY-NC 4.0`],
                ['警告', exportWarnings.length > 0 ? `${exportWarnings.length} 条（随包保留）` : '当前无额外告警'],
              ]}
            />
          </div>
        </div>
        <div className={`notice ${exportPrecheck.expected === 'report_package' ? 'notice-warn' : 'notice-info'}`}>
          <div className="notice-title">
            导出前判定（前端按当前会话与后端导出规则估计，最终以后端导出响应 manifest 为准）：{exportPrecheck.expected === 'recomputation_package' ? '预计 recomputation_package（可离线复算）' : '预计 report_package（结果报告包，不可复算）'}
          </div>
          <div className="notice-body small">
            复算规则（D10 后端实现）：冻结场景快照 + 算法版本 + 任务与输入参数 + 全部父链运行可解析；离线复算入口重放并核验 network / siting / task_set / simulation（含由 decision 派生的方案/停站仿真）。报告附件（decision / experiment / benchmark / prepare）随包保存并做成员哈希校验，不参与复算，也不使整包降级。当前：冻结场景 {state.scenario ? (state.snapshotOrigin === 'history' ? '历史场景' : '本次应用') : '未创建'} · 任务集 {state.taskSet ? '已生成' : '未生成'} · 可复算运行类型 [{exportPrecheck.computeKinds.join(', ') || '无'}] · 报告附件（随包哈希校验，不参与复算）[{exportPrecheck.reportOnly.join(', ') || '无'}] · 告警 {exportWarnings.length} 条
            {exportPrecheck.missing.length > 0 ? ` · 注意（判为 report_package）：${exportPrecheck.missing.join('；')}` : ''}
            {exportPrecheck.cautions.length > 0 ? ` · 提示：${exportPrecheck.cautions.join('；')}` : ''}。
            {state.exportInfo && state.exportInfo.recompute_capable === false ? ' 最近一次导出实际为结果报告包（recompute_capable=false）。' : ''}
          </div>
        </div>
        {state.exportInfo ? (
          <Notice tone={state.exportInfo.recompute_capable === false ? 'warn' : 'info'} title="导出响应（后端返回）">
            <KV
              items={[
                ['文件名 / 大小 / 文件数', `${state.exportInfo.filename} · ${fmtBytes(state.exportInfo.bytes)} · ${state.exportInfo.file_count ?? '—'} 个文件`],
                ['run 数', state.exportInfo.run_ids?.length ?? '—'],
                ['manifest_version', state.exportInfo.manifest_version ?? '后端响应未提供（由包内 manifest 判定）'],
                ['package_type', state.exportInfo.package_type === 'recomputation_package' ? 'recomputation_package（可离线复算）' : state.exportInfo.package_type === 'report_package' ? 'report_package（结果报告包）' : state.exportInfo.package_type ?? '后端响应未提供（由包内 manifest 判定）'],
                ['recompute_capable', state.exportInfo.recompute_capable === true ? 'true（可离线复算）' : state.exportInfo.recompute_capable === false ? 'false（结果报告包，不可复算）' : '后端响应未提供'],
                ['缺失项 missing_for_recompute', (state.exportInfo.missing_for_recompute ?? []).join(', ') || '无 / 未提供'],
                ['报告附件 report_only_runs（哈希校验，不参与复算）', (state.exportInfo.report_only_runs ?? []).join(', ') || '无 / 未提供'],
              ]}
            />
          </Notice>
        ) : (
          <div className="hint">
            package_type 与是否可复算由后端导出 manifest 判定（D10：recomputation_package / report_package；具备场景快照、算法版本、任务与输入参数且有可复算链才可离线复算；decision / experiment / benchmark 作为报告附件随包哈希校验，不使整包降级）。导出后在此显示后端响应字段；旧版导出包只能作为“结果报告包”。
          </div>
        )}
        {USE_MOCK ? <Notice tone="warn">MOCK：当前导出为前端本地组装的夹具包，不是后端不可变运行包。</Notice> : null}
      </Panel>

      <Panel
        title="历史运行（后端记录，不依赖 localStorage）"
        icon={<IconHistory size={15} />}
        right={<span className="muted small">共 {state.runHistoryTotal} 条 · 当前显示 {filteredRuns.length}</span>}
      >
        <div className="filter-row">
          <label className="mini-field">
            <span>案例</span>
            <select value={runCase} onChange={(e) => setRunCase(e.target.value)} aria-label="按案例筛选运行">
              <option value="all">全部</option>
              <option value="delft_500m_v1">delft_500m_v1</option>
              <option value="delft_1km_v1">delft_1km_v1</option>
              <option value="delft_2km_v1">delft_2km_v1</option>
              <option value="amazon_almrrc13_v1">amazon_almrrc13_v1</option>
            </select>
          </label>
          <label className="mini-field">
            <span>场景</span>
            <select value={runScenario} onChange={(e) => setRunScenario(e.target.value as 'all' | 'current')} aria-label="按场景筛选运行">
              <option value="all">全部</option>
              <option value="current">当前场景</option>
            </select>
          </label>
          <label className="mini-field">
            <span>类型</span>
            <select value={runKind} onChange={(e) => setRunKind(e.target.value)} aria-label="按类型筛选运行">
              <option value="all">全部</option>
              {runKinds.map((k) => (
                <option key={k} value={k}>{RUN_KIND_LABEL[k] ?? k}</option>
              ))}
            </select>
          </label>
          <label className="mini-field">
            <span>时间</span>
            <select value={runWindow} onChange={(e) => setRunWindow(e.target.value as 'all' | '1h' | '24h' | '7d')} aria-label="按时间筛选运行">
              <option value="all">全部</option>
              <option value="1h">最近 1 小时</option>
              <option value="24h">最近 24 小时</option>
              <option value="7d">最近 7 天</option>
            </select>
          </label>
        </div>
        <div className="hint">
          点击“恢复”按 run_id 取回结果对象，并通过后端运行记录与 metrics 解析父链（冻结场景 + 网络 + 方案 + 任务集 + 仿真），不依赖本浏览器 localStorage 临时索引；恢复后场景标为“历史场景”，不强制重算。
        </div>
        <TableWrap maxHeight={420}>
          <table className="data dense">
            <thead>
              <tr>
                <th>名称</th>
                <th>run_id</th>
                <th>状态</th>
                <th>场景</th>
                <th>创建时间</th>
                <th>操作</th>
              </tr>
            </thead>
            <tbody>
              {filteredRuns.map((r) => (
                <tr key={r.run_id} className={state.historyRunId === r.run_id ? 'selected' : ''}>
                  <td>
                    <strong>{runTitle(r)}</strong>
                  </td>
                  <td className="mono small" title={r.run_id}>{r.run_id.length > 26 ? `${r.run_id.slice(0, 26)}…` : r.run_id}</td>
                  <td>
                    <StatusPill tone={runStatusTone(r.status)}>{runStatusText(r.status)}</StatusPill>
                  </td>
                  <td className="mono small" title={r.scenario_id ?? ''}>{r.scenario_id ? r.scenario_id.slice(0, 22) : '—'}</td>
                  <td className="small">{fmtDateTime(r.created_at)}</td>
                  <td>
                    <button
                      type="button"
                      className="btn-secondary sm"
                      disabled={Boolean(state.busy) || r.status !== 'succeeded' || r.kind === 'prepare'}
                      title={
                        r.kind === 'prepare'
                          ? '准备运行只记录数据登记，没有可恢复的结果对象'
                          : r.status !== 'succeeded'
                            ? '失败/取消的运行仅作历史记录（保留失败证据），不能恢复为当前结果'
                            : '恢复该历史运行'
                      }
                      onClick={() => void actions.restoreRun(r.run_id)}
                    >
                      恢复
                    </button>
                  </td>
                </tr>
              ))}
              {filteredRuns.length === 0 ? (
                <tr>
                  <td colSpan={6} className="muted small">{state.runHistory.length === 0 ? '暂无记录或尚未读取：点击底部“读取运行记录”。' : '没有符合当前筛选条件的运行记录。'}</td>
                </tr>
              ) : null}
            </tbody>
          </table>
        </TableWrap>
      </Panel>
    </>
  );

  // ------------------------------------------------------------ 视图：Amazon 验证
  const amazonMain = (
    <>
      <Panel title="Amazon 真实配送路线 · 独立业务校验" icon={<IconShield size={15} />}>
        <Notice tone="warn" title="不属于 Delft 订单，不验证 Delft 飞行安全">
          本模块只检查 Amazon Last Mile Routing Research Challenge 数据的导入完整性（订单/包裹/时间矩阵/顺序/字段语义/缺重量），不移植坐标、不做第二套城市三维平台，也不宣称验证了 Delft 三维安全。
        </Notice>
        <div className="hint">
          许可 CC BY-NC 4.0（非商用，仅课程研究；导出时与代码许可、地理数据 CC BY 4.0 分开）。重点：结构/字段/时间矩阵/顺序完整性，以及“重量未观测”的诚实披露。
        </div>
        {!bench ? (
          <EmptyState icon={<IconShield size={16} />} hint="点击底部“运行 Amazon 校验”执行独立校验。">尚未运行校验。</EmptyState>
        ) : (
          <>
            <StatGrid cols={4}>
              <Stat label="路线数" value={bench.route_count} unit="条" />
              <Stat label="停靠点" value={bench.total_stops} unit="个" />
              <Stat label="包裹" value={bench.total_packages} unit="件" />
              <Stat label="全部通过" value={bench.all_passed ? '是' : '否'} tone={bench.all_passed ? 'primary' : 'bad'} sub={`许可 ${bench.license_id}`} />
            </StatGrid>
            <KV
              items={[
                ['案例 / 任务', <span key="c" className="mono small">{bench.case_id} · {bench.task}</span>],
                ['许可', `${bench.license_id}（NC：不得商用；导出时与代码许可分开）`],
                ['运行', <span key="r" className="mono small">{bench.runId ?? '—'}</span>],
              ]}
            />
            <TableWrap maxHeight={360}>
              <table className="data dense">
                <thead>
                  <tr>
                    <th>route_id</th>
                    <th>站点</th>
                    <th>日期</th>
                    <th className="num">停靠 / 包裹</th>
                    <th>矩阵 / 顺序</th>
                    <th className="num">NaN 字段</th>
                    <th>重量</th>
                  </tr>
                </thead>
                <tbody>
                  {bench.routes.map((r) => (
                    <tr key={r.route_id}>
                      <td className="mono small" title={r.route_id}>{r.route_id.replace('RouteID_', '').slice(0, 16)}</td>
                      <td>{r.station_code}</td>
                      <td className="small">{r.date}</td>
                      <td className="num">{r.stop_count} / {r.package_count}</td>
                      <td className="small">
                        {r.matrix_complete ? '矩阵完整' : '矩阵缺失'}{r.matrix_shape ? ` ${r.matrix_shape[0]}×${r.matrix_shape[1]}` : ''} · {r.sequence_complete ? '顺序完整' : '顺序缺失'}
                      </td>
                      <td className="num" title={(r.nan_fields ?? []).join(', ')}>{(r.nan_fields ?? []).length === 0 ? '无' : `${(r.nan_fields ?? []).length} 项`}</td>
                      <td><span className="tag tag-warn">未观测</span></td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </TableWrap>
            {bench.notes.length > 0 ? (
              <ul className="tight small">
                {bench.notes.map((n) => (
                  <li key={n}>{n}</li>
                ))}
              </ul>
            ) : null}
          </>
        )}
      </Panel>
    </>
  );

  // ------------------------------------------------------------ 二级导航与上下文
  const ctxSummary = (
    <div className="d-context">
      <div className="list-title">当前上下文</div>
      <div className="ctx-row"><span>场景</span><StatusPill tone={state.scenario ? (state.snapshotOrigin === 'history' ? 'history' : 'done') : 'idle'}>{state.scenario ? (state.snapshotOrigin === 'history' ? '历史场景' : state.scenario.scenario_id.slice(-8)) : '未创建'}</StatusPill></div>
      <div className="ctx-row"><span>方案</span><StatusPill tone={active ? 'done' : 'idle'}>{active ? `${active.algorithm} · ${selectedSites.length} 站` : '未求解'}</StatusPill></div>
      <div className="ctx-row"><span>任务集</span><StatusPill tone={state.taskSet ? 'done' : 'idle'}>{state.taskSet ? state.taskSet.task_set_id.slice(0, 14) : '未生成'}</StatusPill></div>
      <div className="ctx-row"><span>仿真</span><StatusPill tone={simCurrent ? 'done' : state.simulation ? 'stale' : 'idle'}>{simCurrent ? '已完成' : state.simulation ? '属于其他方案' : '未仿真'}</StatusPill></div>
      <div className="ctx-row"><span>实验</span><StatusPill tone={exp ? 'done' : 'idle'}>{exp ? `${rows.length} 行` : '未运行'}</StatusPill></div>
    </div>
  );

  const dNav = (
    <>
      <div className="d-nav-tabs" role="tablist" aria-label="压力测试与成果">
        {D_TABS.map((t) => (
          <button
            key={t.value}
            type="button"
            role="tab"
            aria-selected={tab === t.value}
            className={`d-nav-tab${tab === t.value ? ' active' : ''}`}
            onClick={() => setTab(t.value)}
          >
            {t.label}
          </button>
        ))}
      </div>
      <button
        type="button"
        role="tab"
        aria-selected={tab === 'amazon'}
        className={`d-nav-tab d-nav-amazon${tab === 'amazon' ? ' active' : ''}`}
        onClick={() => setTab('amazon')}
      >
        <IconShield size={14} />
        Amazon 验证
        <span className="tag tag-warn">独立</span>
      </button>
      {ctxSummary}
      <div className="d-nav-note small muted">
        证据与来源许可说明收在顶部“证据与限制”抽屉。所有对比固定同一候选集、同一接收映射、同一任务集规则。
      </div>
    </>
  );

  const dMain =
    tab === 'experiments' ? experimentsMain : tab === 'outage' ? outageMain : tab === 'archive' ? archiveMain : amazonMain;

  // ------------------------------------------------------------ D 底部动作条
  const busyCancel = state.busy ? (
    <div className="busy-inline" role="status">
      <span className="spinner sm" aria-hidden="true" />
      <span className="busy-text">
        进行中：{state.busy}
        {state.job?.stage ? ` · ${state.job.stage}` : ''}
        {state.job?.message ? ` · ${state.job.message}` : ''}
      </span>
      <button type="button" className="btn-secondary sm" onClick={() => void actions.cancelJob()} disabled={!state.job}>
        取消作业
      </button>
    </div>
  ) : null;

  let dDock: ReactNode;
  if (tab === 'experiments') {
    const overLimit = totalVariants > 64;
    dDock = (
      <div className="dock-actions">
        <button
          type="button"
          className="btn-primary"
          disabled={!state.scenario || Boolean(state.busy) || selectedIds.length === 0 || overLimit || (selectedIds.includes('service_target') && (Boolean(stGridError) || stTargetsInvalid))}
          onClick={() => void actions.runExperiments(selectedIds, mainMatrixOptions)}
        >
          <IconPlay size={15} />
          运行实验矩阵
        </button>
        <span className="dock-hint">
          {!state.scenario
            ? '需要先在 B 计算网络（创建冻结场景）。'
            : overLimit
              ? `预计约 ${totalVariants} 个变体，超过后端单次实验上限（约 64）：请缩小网格或减少实验。`
              : selectedIds.includes('service_target') && stGridError
                ? `service_target 网格无效：${stGridError}`
                : selectedIds.includes('service_target') && stTargetsInvalid
                  ? 'service_target 目标完成率/准时率需为 0–100 的百分数（或留空）。'
                  : `使用冻结场景 ${state.scenario.scenario_id} · 已选 ${selectedIds.length} 类 / 预计约 ${totalVariants} 个变体${selectedIds.includes('service_target') ? ` · service_target 网格 ${stKValues.join(',')} × ${stFleetValues.join(',')}（目标 完成率 ${stTargetCrValue === null ? '未设' : fmtPct(stTargetCrValue)} / 准时率 ${stTargetOtValue === null ? '未设' : fmtPct(stTargetOtValue)}）` : ''}`}
        </span>
        {busyCancel}
      </div>
    );
  } else if (tab === 'outage') {
    dDock = (
      <div className="dock-actions">
        <button type="button" className="btn-primary" disabled={!outageReady || !outageSite || Boolean(state.busy)} onClick={() => void actions.simulateOutage(outageSite)}>
          <IconZap size={15} />
          停一站并重新分配
        </button>
        <span className="dock-hint">
          {outageReady ? `将关闭 ${aliasOf(aliases, outageSite)}，仅用剩余已建站重新分配，并在同一任务集上重新仿真。` : '需要先在 C 生成任务集并仿真（基线）。'}
        </span>
        {busyCancel}
      </div>
    );
  } else if (tab === 'archive') {
    dDock = (
      <div className="dock-actions">
        <button type="button" className="btn-primary" disabled={Boolean(state.busy)} onClick={() => void actions.exportPackage()}>
          <IconDownload size={15} />
          下载结果包
        </button>
        <button type="button" className="btn-secondary" disabled={Boolean(state.busy)} onClick={() => void actions.refreshRuns()}>
          <IconHistory size={14} />
          读取运行记录
        </button>
        <span className="dock-hint">导出按当前已产生的 run_id 收集；历史运行恢复读取后端记录。</span>
        {busyCancel}
      </div>
    );
  } else {
    dDock = (
      <div className="dock-actions">
        <button type="button" className="btn-primary" disabled={Boolean(state.busy)} onClick={() => void actions.runBenchmark()}>
          <IconShield size={15} />
          运行 Amazon 校验
        </button>
        <span className="dock-hint">独立业务校验：不属于 Delft 订单，不验证 Delft 飞行安全。</span>
        {busyCancel}
      </div>
    );
  }

  return {
    left: null,
    right: null,
    primary: null,
    dNav,
    dMain,
    dDock,
  };
}

function fmtSignedPp(v: number): string {
  return `${v > 0 ? '+' : ''}${v.toFixed(1)} pp`;
}

