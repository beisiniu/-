import { useMemo, useState, type ReactNode } from 'react';
import { useApp, useDirty } from '../state/AppContext';
import {
  EmptyState,
  KV,
  Notice,
  NumberField,
  Panel,
  SegTabs,
  SelectField,
  Stat,
  StatGrid,
  StatusPill,
  SubSection,
  TableWrap,
  CheckField,
} from '../components/Common';
import {
  IconAlert,
  IconArrowRight,
  IconChart,
  IconCpu,
  IconInfo,
  IconSliders,
  IconTarget,
  IconZap,
} from '../components/Icons';
import { AIRCRAFT_TEMPLATES, GOODS_TEMPLATES } from '../state/draft';
import { USE_MOCK } from '../config';
import {
  ALGORITHM_LABEL,
  aliasOf,
  fmtNum,
  fmtPct,
  fmtTrim,
  proofOf,
  siteAliasMap,
} from '../state/format';
import { polygonsOf, ringsBBox } from '../geo/geometry';
import type { Route, ServiceEdge, UncoveredCell } from '../types/contract';
import type { MapCoverage, WorkbenchPanels } from './types';

const MAX_K = 12;

const UNCOVERED_REASON_LABELS: Record<string, string> = {
  CAPACITY_LIMIT: '容量已满 / 容量下未分配',
  CAPACITY_EXCEEDS_SITE_CAPACITY: '单格需求超过单站容量（不可拆分）',
  SITE_BUDGET: '站点预算不足（K 限制）',
  NO_PATH: '无可用路径',
  SLA_LIMIT: '超过服务时间窗',
  ENDURANCE_LIMIT: '超过续航',
  WEATHER_LIMIT: '超过风速上限',
  PAYLOAD_LIMIT: '超过载重',
  NO_RECEIVER: '无接收屋顶',
  NO_ELIGIBLE_EDGE: '无可用服务边',
  UNKNOWN_POPULATION: '未知人口格',
  UNKNOWN: '未分类',
};

function reasonLabel(code: string): string {
  for (const [k, v] of Object.entries(UNCOVERED_REASON_LABELS)) {
    if (code === k) return v;
  }
  // 组合原因码：EDGE_REJECTED:NO_PATH+UNKNOWN_POPULATION
  const parts = code.replace(/^EDGE_REJECTED:/, '').split('+');
  if (parts.length > 1) {
    const labels = parts.map((p) => UNCOVERED_REASON_LABELS[p] ?? p);
    return `${[...new Set(labels)].join(' + ')}`;
  }
  return UNCOVERED_REASON_LABELS[code] ?? code;
}

function fmtHours(windowS: number | null): string {
  if (windowS === null || !Number.isFinite(windowS)) return '—';
  const h = windowS / 3600;
  return Number.isInteger(h) ? String(h) : h.toFixed(2).replace(/\.?0+$/, '');
}

export function useWorkbenchB(): WorkbenchPanels {
  const { state, actions } = useApp();
  const dirty = useDirty();
  const [showWeather, setShowWeather] = useState(false);
  const [showAdvanced, setShowAdvanced] = useState(false);
  const [candFilter, setCandFilter] = useState<'all' | 'selected' | 'unselected'>('all');
  const [candQuery, setCandQuery] = useState('');
  const [showAllCands, setShowAllCands] = useState(false);
  const [openReasons, setOpenReasons] = useState<Record<string, boolean>>({});
  const [showEvidence, setShowEvidence] = useState(false);

  const d = state.draft;
  const network = state.network;
  const scenario = state.scenario;
  const active = state.solutions[state.activeAlgorithm] ?? null;
  const failures = state.solutionFailures ?? {};
  const candidates = network?.candidates ?? state.sites;

  const aliases = useMemo(() => siteAliasMap(active?.selected_sites ?? []), [active]);
  const selectedSet = useMemo(() => new Set(active?.selected_sites ?? []), [active]);

  const edgeIndex = useMemo(() => {
    const m = new Map<string, ServiceEdge>();
    for (const e of network?.edges ?? []) m.set(`${e.candidate_id}|${e.cell_id}`, e);
    return m;
  }, [network]);

  const routeById = useMemo(() => {
    const m = new Map<string, Route>();
    for (const r of network?.routes ?? []) m.set(r.route_id, r);
    return m;
  }, [network]);

  const uncoveredFromBackend: UncoveredCell[] = useMemo(() => active?.uncovered_cells ?? [], [active]);

  const uncoveredCells = useMemo(() => {
    if (!active) return [];
    const covered = new Set(active.assignments.map((a) => a.cell_id));
    if (uncoveredFromBackend.length > 0) {
      return uncoveredFromBackend.map((u) => ({
        cell_id: u.cell_id,
        population: state.cells.find((c) => c.cell_id === u.cell_id)?.population_count ?? null,
        reason: String(u.reason),
        detail: u.detail,
        edgeCodes: u.edge_reason_codes ?? [],
        tasksAssumed: typeof u.tasks_assumed === 'number' ? u.tasks_assumed : null,
        siteCapacityTasks: typeof u.site_capacity_tasks === 'number' ? u.site_capacity_tasks : null,
      }));
    }
    return state.cells
      .filter((c) => !covered.has(c.cell_id))
      .map((c) => {
        const edges = (network?.edges ?? []).filter((e) => e.cell_id === c.cell_id);
        const selectedEdges = edges.filter((e) => active.selected_sites.includes(e.candidate_id));
        let reason = 'SITE_BUDGET';
        if (c.population_count === null) reason = 'UNKNOWN_POPULATION';
        else if (edges.every((e) => e.receiver_id === null)) reason = 'NO_RECEIVER';
        else if (!edges.some((e) => e.eligible)) {
          const codes = new Set<string>();
          for (const e of edges) for (const code of e.reason_codes) codes.add(code);
          reason = codes.has('NO_PATH')
            ? 'NO_PATH'
            : codes.has('SLA_LIMIT')
              ? 'SLA_LIMIT'
              : codes.has('ENDURANCE_LIMIT')
                ? 'ENDURANCE_LIMIT'
                : codes.has('WEATHER_LIMIT')
                  ? 'WEATHER_LIMIT'
                  : codes.has('PAYLOAD_LIMIT')
                    ? 'PAYLOAD_LIMIT'
                    : 'NO_ELIGIBLE_EDGE';
        } else if (selectedEdges.some((e) => e.eligible)) {
          reason = 'SITE_BUDGET';
        }
        return {
          cell_id: c.cell_id,
          population: c.population_count,
          reason,
          detail: null as string | null,
          edgeCodes: [] as string[],
          tasksAssumed: null as number | null,
          siteCapacityTasks: null as number | null,
        };
      });
  }, [active, network, state.cells, uncoveredFromBackend]);

  const uncoveredGroups = useMemo(() => {
    const m = new Map<string, { reason: string; cells: typeof uncoveredCells; weight: number }>();
    const weightByReason = active?.coverage_metrics.uncovered_by_reason ?? {};
    for (const u of uncoveredCells) {
      const g = m.get(u.reason) ?? { reason: u.reason, cells: [], weight: 0 };
      g.cells.push(u);
      m.set(u.reason, g);
    }
    for (const [reason, g] of m) {
      const fromMetric = weightByReason[reason];
      g.weight = typeof fromMetric === 'number' ? fromMetric : g.cells.reduce((a, c) => a + (c.population ?? 0), 0);
    }
    // 若后端分类表有而逐格清单没有的原因，也显示数量 0 口径
    for (const [reason, w] of Object.entries(weightByReason)) {
      if (!m.has(reason)) m.set(reason, { reason, cells: [], weight: w });
    }
    return [...m.values()].sort((a, b) => b.weight - a.weight);
  }, [active, uncoveredCells]);

  const coverage = useMemo<MapCoverage | null>(() => {
    if (!active) return null;
    const covered = new Set(active.assignments.map((a) => a.cell_id));
    const reasonByCell = new Map(uncoveredCells.map((u) => [u.cell_id, u.reason]));
    const m: MapCoverage = new Map();
    for (const cell of state.cells) {
      const isCovered = covered.has(cell.cell_id);
      m.set(cell.cell_id, {
        covered: isCovered,
        reason: isCovered ? null : reasonByCell.get(cell.cell_id) ?? 'UNKNOWN',
      });
    }
    return m;
  }, [active, state.cells, uncoveredCells]);

  const assignmentRoutes = useMemo(() => {
    if (!active) return [];
    const out: Route[] = [];
    const seen = new Set<string>();
    for (const a of active.assignments) {
      const e = edgeIndex.get(`${a.site_id}|${a.cell_id}`);
      if (!e?.outbound_id) continue;
      if (seen.has(e.outbound_id)) continue;
      seen.add(e.outbound_id);
      const r = routeById.get(e.outbound_id);
      if (r) out.push(r);
    }
    return out;
  }, [active, edgeIndex, routeById]);

  const mapRoutes = useMemo(
    () => assignmentRoutes.map((r) => ({ route: r, role: 'muted' as const })),
    [assignmentRoutes],
  );

  const selectedCandidate = useMemo(
    () => candidates.find((s) => s.site_id === state.selection.siteId) ?? null,
    [candidates, state.selection.siteId],
  );
  const candidateBySelection = useMemo(() => {
    if (selectedCandidate) return selectedCandidate;
    if (state.selection.roofId) return candidates.find((s) => s.roof_id === state.selection.roofId) ?? null;
    if (state.selection.buildingId) return candidates.find((s) => s.building_id === state.selection.buildingId) ?? null;
    return null;
  }, [candidates, selectedCandidate, state.selection.buildingId, state.selection.roofId]);
  const hasSelection = Boolean(state.selection.siteId || state.selection.buildingId || state.selection.roofId);

  const decision = useMemo(
    () => (state.decision && active && state.decision.parent_solution_id === active.solution_id ? state.decision : null),
    [active, state.decision],
  );
  const decisionKPlusOne = decision?.kind === 'add_one' ? state.decisionKPlusOne : null;

  const capFacts = useMemo(() => {
    if (!active) return null;
    if (active.stage_status?.capacity_enabled !== 'true') return null;
    const o = active.objective ?? {};
    const n = (key: string) => (typeof o[key] === 'number' ? (o[key] as number) : null);
    return {
      perSite: n('capacity_per_site_tasks'),
      orders: n('capacity_orders_per_100_residents_per_day'),
      windowS: n('capacity_window_s'),
      assigned: n('assigned_tasks_assumed'),
      maxLoad: n('max_site_load_tasks'),
      model: active.stage_status?.capacity ?? null,
      assignmentSource: active.stage_status?.assignment_source ?? null,
      optimalityField: active.stage_status?.optimality ?? null,
      feasible: active.stage_status?.capacity_assignment_feasible ?? null,
    };
  }, [active]);

  // 候选表过滤
  const filteredCandidates = useMemo(() => {
    const q = candQuery.trim().toLowerCase();
    return candidates.filter((s) => {
      const isSel = selectedSet.has(s.site_id);
      if (candFilter === 'selected' && !isSel) return false;
      if (candFilter === 'unselected' && isSel) return false;
      if (q) {
        const alias = (aliases[s.site_id] ?? '').toLowerCase();
        if (!s.site_id.toLowerCase().includes(q) && !alias.includes(q) && !s.building_id.toLowerCase().includes(q)) return false;
      }
      return true;
    });
  }, [aliases, candFilter, candQuery, candidates, selectedSet]);

  const focusCell = (cellId: string) => {
    const c = state.cells.find((x) => x.cell_id === cellId);
    if (!c) return;
    let bb: [number, number, number, number] | null = null;
    for (const poly of polygonsOf(c.polygon_rd)) {
      const [a, b, cc, dd] = ringsBBox(poly);
      if (!Number.isFinite(a)) continue;
      const loc: [number, number, number, number] = [a - state.origin[0], b - state.origin[1], cc - state.origin[0], dd - state.origin[1]];
      bb = bb ? [Math.min(bb[0], loc[0]), Math.min(bb[1], loc[1]), Math.max(bb[2], loc[2]), Math.max(bb[3], loc[3])] : loc;
    }
    if (bb) actions.focusOnBBox(bb, cellId);
  };
  const kFrozen = scenario?.siting_config.k_max ?? d.k;
  const observedWind = state.weatherLayer?.snapshot.wind_speed_mps ?? null;
  const windIsObserved = observedWind !== null && Math.abs(observedWind - d.windSpeedMps) < 1e-9;

  // ------------------------------------------------------------ 左栏：参数
  const left = (
    <>
      <Panel
        title="场景参数（模型假设 assumed）"
        icon={<IconSliders size={15} />}
        right={scenario ? <StatusPill tone={state.snapshotOrigin === 'history' ? 'history' : dirty.length > 0 ? 'stale' : 'done'}>{state.snapshotOrigin === 'history' ? '历史场景' : dirty.length > 0 ? '有未应用修改' : '已应用'}</StatusPill> : <StatusPill tone="idle">未开始</StatusPill>}
      >
        {dirty.length > 0 ? (
          <div className="dirty-banner" role="status">
            <div className="dirty-title">
              <IconAlert size={14} />
              有未应用修改（{dirty.length} 项）
            </div>
            <ul className="dirty-list">
              {dirty.map((x) => (
                <li key={String(x.key)}>
                  {x.label}：<span className="from">{x.from}</span> → <span className="to">{x.to}</span>
                </li>
              ))}
            </ul>
            <div className="dirty-hint">应用后将使当前方案、任务集、仿真与决策过期；求解/对照/任务生成在应用前会被阻止。</div>
          </div>
        ) : null}

        <div className="form-grid">
          <NumberField label="站数 K" value={d.k} min={0} max={MAX_K} step={1} unit="个" hint="发运站预算上限；MILP 按此两阶段求解" onChange={(v) => actions.setDraft({ k: Math.round(v) })} />
          <NumberField
            label="巡航高程"
            value={d.cruiseNapM}
            min={10}
            max={120}
            step={5}
            unit="m NAP"
            hint="固定 NAP 平面（非 AGL、非许可线）"
            onChange={(v) => actions.setDraft({ cruiseNapM: v })}
          />
          <div className="span-2">
            <SelectField
              label="机型模板"
              value={d.aircraftTemplateId}
              onChange={(v) => actions.setDraft({ aircraftTemplateId: v })}
              options={[
                ...AIRCRAFT_TEMPLATES.map((t) => ({ value: t.template_id, label: `${t.template_id}（${t.max_payload_kg} kg · ${t.cruise_speed_mps} m/s）` })),
                ...(d.customAircraft && !AIRCRAFT_TEMPLATES.some((t) => t.template_id === d.customAircraft!.template_id)
                  ? [{ value: d.customAircraft.template_id, label: `${d.customAircraft.template_id}（历史冻结）` }]
                  : []),
              ]}
              hint="教学默认 teaching_quad_2kg；assumed 参数"
            />
          </div>
          <div className="span-2">
            <SelectField
              label="参考物资"
              value={d.referenceGoodsId}
              onChange={(v) => actions.setDraft({ referenceGoodsId: v })}
              options={[
                ...GOODS_TEMPLATES.map((g) => ({ value: g.reference_goods_id, label: `${g.reference_goods_id}（${g.mass_kg_assumed} kg）` })),
                ...(d.customGoods && !GOODS_TEMPLATES.some((g) => g.reference_goods_id === d.customGoods!.reference_goods_id)
                  ? [{ value: d.customGoods.reference_goods_id, label: `${d.customGoods.reference_goods_id}（历史冻结）` }]
                  : []),
              ]}
              hint="单件质量/体积均为假设值"
            />
          </div>
          <div className="span-2">
            <SelectField
              label="路径策略"
              value={d.policy}
              onChange={(v) => actions.setDraft({ policy: v as 'shortest' | 'low_exposure' })}
              options={[
                { value: 'shortest', label: '最短（ΣL）' },
                { value: 'low_exposure', label: '低暴露（ΣL(1+λρ)）' },
              ]}
              hint="一次网络只按一个策略建图；对照 C 页自动用另一策略"
            />
          </div>
        </div>

        <div className="summary-row">
          <div>
            <span className="muted small">天气 / 服务时限摘要：</span>
            <strong>服务时间窗 {d.serviceWindowS} s</strong> · <strong>风速 {d.windSpeedMps} m/s</strong>{' '}
            <span className={`tag ${windIsObserved ? 'tag-info' : 'tag-warn'}`}>{windIsObserved ? 'observed 历史天气' : 'assumed 档位'}</span>
          </div>
          <button type="button" className="link-btn" aria-expanded={showWeather} onClick={() => setShowWeather((v) => !v)}>
            {showWeather ? '收起' : '展开调整'}
          </button>
        </div>
        {showWeather ? (
          <div className="form-grid inset">
            <NumberField
              label="服务时间窗"
              value={d.serviceWindowS}
              min={300}
              max={14400}
              step={60}
              unit="s"
              hint="规划 SLA（冻结为 planning_sla_s）；超窗不可服务"
              onChange={(v) => actions.setDraft({ serviceWindowS: v })}
            />
            <NumberField
              label="风速"
              value={d.windSpeedMps}
              min={0}
              max={20}
              step={0.5}
              unit="m/s"
              hint={observedWind !== null ? `观测值 ${observedWind} m/s（Open-Meteo ERA5 日最大）；改值后证据状态为 assumed` : 'assumed 档位'}
              onChange={(v) => actions.setDraft({ windSpeedMps: v })}
            />
          </div>
        ) : null}

        <details className="adv-details" open={showAdvanced} onToggle={(e) => setShowAdvanced((e.target as HTMLDetailsElement).open)}>
          <summary>高级参数（网格 / 净空 / buffer / 种子 / 候选上限 / unknown / 容量）</summary>
          <div className="form-grid">
            <NumberField label="风险权重 λ" value={d.riskLambda} min={0} max={10} step={0.5} hint="低暴露代价 ΣL(1+λρ)；λ=0 时两策略同价" onChange={(v) => actions.setDraft({ riskLambda: v })} />
            <NumberField label="候选上限 candidate_cap" value={d.candidateCap} min={1} max={200} step={1} unit="个" hint="分层抽样上限；调高结果更大" onChange={(v) => actions.setDraft({ candidateCap: Math.round(v) })} />
            <NumberField label="栅格步长" value={d.gridStepM} min={5} max={10} step={1} unit="m" hint="路径搜索栅格分辨率" onChange={(v) => actions.setDraft({ gridStepM: v })} />
            <NumberField label="竖直净空" value={d.verticalClearanceM} min={0} max={30} step={1} unit="m" hint="巡航平面距障碍/屋面的最小净空" onChange={(v) => actions.setDraft({ verticalClearanceM: v })} />
            <NumberField label="水平缓冲" value={d.bufferM} min={0} max={20} step={1} unit="m" hint="障碍栅格外扩缓冲" onChange={(v) => actions.setDraft({ bufferM: v })} />
            <NumberField label="走廊半宽" value={d.corridorHalfWidthM} min={5} max={100} step={5} unit="m" hint="人口暴露统计走廊（非合法空域）" onChange={(v) => actions.setDraft({ corridorHalfWidthM: v })} />
            <NumberField label="随机种子" value={d.seed} min={0} max={9999} step={1} hint="任务生成与随机基线可复现" onChange={(v) => actions.setDraft({ seed: Math.round(v) })} />
          </div>
          <CheckField
            label="允许通过 unknown 人口区（仅上界情景）"
            checked={d.allowUnknownPassage}
            onChange={(v) => actions.setDraft({ allowUnknownPassage: v, unknownUpperBoundProxy: v ? d.unknownUpperBoundProxy ?? 300 : null })}
            hint="unknown 不当作 0 人口；通过时只给上界代理暴露，并与观测指标分列"
          />
          {d.allowUnknownPassage ? (
            <div className="form-grid">
              <NumberField
                label="unknown 上界代理"
                value={d.unknownUpperBoundProxy ?? 300}
                min={0}
                step={50}
                unit="人/km²"
                hint="assumed 上界密度（D5：单位 人/km²）"
                onChange={(v) => actions.setDraft({ unknownUpperBoundProxy: v })}
              />
            </div>
          ) : null}
          <CheckField
            label="启用容量约束（Σ q_j·y_ij ≤ C_i·x_i）"
            checked={d.capacityEnabled}
            onChange={(v) => actions.setDraft({ capacityEnabled: v })}
            hint="q_j 与 C_i 均为同一释放窗口内假设任务数；MILP 唯一可证明最优，随机/贪心退为容量可行启发式（不称最优）"
          />
          {d.capacityEnabled ? (
            <>
              <div className="form-grid">
                <NumberField label="单站容量 C_i" value={d.capacityPerSiteTasks} min={1} step={1} unit="任务/窗口" hint="assumed" onChange={(v) => actions.setDraft({ capacityPerSiteTasks: v })} />
                <NumberField label="容量口径强度" value={d.capacityOrdersPer100ResidentsPerDay} min={0.5} step={0.5} unit="单/百人/日" hint="assumed" onChange={(v) => actions.setDraft({ capacityOrdersPer100ResidentsPerDay: v })} />
                <NumberField label="容量窗口" value={d.capacityWindowS} min={3600} step={1800} unit="s" hint={`= ${fmtHours(d.capacityWindowS)} h（口径声明，不缩放）`} onChange={(v) => actions.setDraft({ capacityWindowS: v })} />
              </div>
              {d.capacityPerSiteTasks <= 0 || d.capacityOrdersPer100ResidentsPerDay <= 0 || d.capacityWindowS <= 0 ? (
                <Notice tone="warn">启用容量约束时单站容量、容量口径强度与容量窗口都必须为正数。</Notice>
              ) : null}
            </>
          ) : null}
        </details>

        {scenario ? (
          <div className="snapshot-box">
            <div className="snapshot-title">
              当前结果快照（冻结参数） {dirty.length > 0 ? <span className="tag tag-warn">旧冻结参数</span> : null}
            </div>
            <div className="small">
              场景 <span className="mono">{scenario.scenario_id}</span> · K={scenario.siting_config.k_max} · 巡航 {fmtTrim(scenario.route_config.cruise_nap_m)} m NAP · 风速{' '}
              {fmtTrim(scenario.weather_snapshot.wind_speed_mps)} m/s · 策略 {scenario.route_config.policy}
              {network?.runId ? <span> · 网络 run <span className="mono">{network.runId}</span></span> : null}
            </div>
            {state.snapshotOrigin === 'history' ? (
              <div className="hint">历史场景：已加载其冻结参数，不强制重算；修改草稿后点击“应用参数并重建网络”会创建新场景（复制为新场景编辑），不会改动历史运行。</div>
            ) : null}
          </div>
        ) : null}
        <div className="hint">全部为教学/模型参数（assumed）；巡航高程是 NAP 基准面，不是 AGL，也不是许可线。</div>
      </Panel>

      <Panel title="明确未实现 / 未评估" icon={<IconInfo size={15} />}>
        <KV
          items={[
            ['建设预算约束 Σc_i·x_i ≤ B', '未实现：候选 cost_assumed 未评估，无成本来源前不显示预算约束结果。'],
            ['多高程换层 / 任意升降', '未实现：每条完整路径只采用一个固定巡航平面（多高程比较见 D 实验）。'],
            ['许可 / 产权 / 承载力', '未评估：permission_status 始终 unknown，几何候选 ≠ 获准设施。'],
          ]}
        />
      </Panel>
    </>
  );

  // ------------------------------------------------------------ 三方案卡（紧凑比较卡，适配 320px 右栏）
  const solutionCards = (
    <div className="sol-cards" role="listbox" aria-label="三方案同条件对照">
      {(['random', 'greedy', 'milp'] as const).map((alg) => {
        const s = state.solutions[alg];
        const fail = failures[alg];
        if (!s && !fail) {
          return (
            <div key={alg} className="sol-card pending" role="option" aria-selected={false}>
              <div className="sol-card-head">
                <strong>{ALGORITHM_LABEL[alg]}</strong>
                <span className="mono small muted">{alg}</span>
                <span className="flex-1" />
                <StatusPill tone="idle">未开始</StatusPill>
              </div>
              <div className="small muted">点击底部“同条件求解三方案”后显示覆盖率、规划交付、站数与证明状态。</div>
            </div>
          );
        }
        if (!s && fail) {
          return (
            <div key={alg} className="sol-card failed" role="option" aria-selected={false}>
              <div className="sol-card-head">
                <strong>{ALGORITHM_LABEL[alg]}</strong>
                <span className="mono small muted">{alg}</span>
                <span className="flex-1" />
                <StatusPill tone="failed">失败 {fail.code}</StatusPill>
              </div>
              <div className="small">{fail.message}</div>
            </div>
          );
        }
        if (!s) return null;
        const proof = proofOf(s);
        const isActive = state.activeAlgorithm === alg;
        return (
          <div
            key={alg}
            role="option"
            aria-selected={isActive}
            tabIndex={0}
            className={`sol-card clickable${isActive ? ' active' : ''}`}
            title="点击设为当前方案（换方案会清空不匹配的决策与回放）"
            onClick={() => actions.setActiveAlgorithm(alg)}
            onKeyDown={(e) => {
              if (e.key === 'Enter' || e.key === ' ') {
                e.preventDefault();
                actions.setActiveAlgorithm(alg);
              }
            }}
          >
            <div className="sol-card-head">
              <strong>{ALGORITHM_LABEL[alg]}</strong>
              <span className="mono small muted">{alg}</span>
              {isActive ? <span className="tag tag-primary">当前</span> : null}
              {alg === 'milp' && !isActive ? <span className="tag">默认聚焦</span> : null}
              <span className="flex-1" />
              <StatusPill tone={proof.proven ? 'done' : proof.tone === 'bad' ? 'failed' : 'warn'} title={proof.raw}>
                {proof.label}
              </StatusPill>
            </div>
            <div className="sol-card-metrics">
              <div className="sol-metric">
                <span className="small muted">覆盖率</span>
                <strong>{fmtPct(s.coverage_metrics.coverage_ratio)}</strong>
                <span className="small muted">
                  {fmtNum(s.coverage_metrics.covered_weight, 1)}/{fmtNum(s.coverage_metrics.total_weight, 1)}
                </span>
              </div>
              <div className="sol-metric">
                <span className="small muted">规划交付</span>
                <strong>{fmtNum(s.objective?.weighted_mean_delivery_s, 1)} s</strong>
                <span className="small muted">不含排队</span>
              </div>
              <div className="sol-metric">
                <span className="small muted">站数</span>
                <strong>{s.selected_sites.length}</strong>
                <span className="small muted">K={s.k ?? kFrozen}</span>
              </div>
            </div>
            <div className="sol-card-foot small">
              <span className="muted">站点：</span>
              <span>{(s.selected_sites ?? []).map((id) => aliases[id] ?? id.slice(-6)).join('、') || '—'}</span>
              <span className="mono muted sol-proof-raw">{proof.raw}</span>
            </div>
          </div>
        );
      })}
    </div>
  );

  const hasAnySolution = Object.keys(state.solutions).length > 0 || Object.keys(failures).length > 0;

  // ------------------------------------------------------------ 右栏：结果
  const right = (
    <>
      <Panel
        title="三方案同条件对照"
        icon={<IconChart size={15} />}
        right={active ? <StatusPill tone="done">当前 {active.algorithm}</StatusPill> : undefined}
      >
        {!network ? (
          <EmptyState icon={<IconChart size={16} />} hint="先“计算网络”，再“同条件求解三方案”。">
            尚未计算网络。
          </EmptyState>
        ) : !hasAnySolution ? (
          <>
            <KV
              items={[
                ['候选站点', `${network.candidates.length} 个（受 candidate_cap=${scenario?.siting_config.candidate_cap ?? d.candidateCap} 限制）`],
                ['接收屋顶', `${network.receivers.length} 个`],
                ['服务边可用 / 总数', `${network.edges.filter((e) => e.eligible).length} / ${network.edges.length}`],
                ['路径数', `${network.routes.length} 条`],
              ]}
            />
            <Notice tone="info" title="下一步：同条件求解三方案">
              使用同一服务矩阵、同一 K={kFrozen} 与停用条件求解随机基线 / 贪心基线 / 整数优化 MILP；覆盖为人口权重口径，规划交付不含排队。
            </Notice>
          </>
        ) : (
          <>
            {solutionCards}
            {active ? (
              <div className="solution-brief">
                <div className="small muted">
                  当前方案：<strong>{ALGORITHM_LABEL[active.algorithm] ?? active.algorithm}</strong> · 默认聚焦 MILP（两阶段字典序），但不代表它是对所有业务目标的绝对最好。
                </div>
              </div>
            ) : null}
            {Object.keys(failures).length > 0 ? (
              <Notice tone="warn" title="部分算法失败（未静默回退）">
                {Object.entries(failures)
                  .map(([a, f]) => `${ALGORITHM_LABEL[a] ?? a} → ${f?.code ?? 'ERROR'}`)
                  .join('；')}
                。错误原文见顶部错误栏，未用其他算法结果替代。
              </Notice>
            ) : null}
          </>
        )}
      </Panel>

      {hasSelection ? (
        <Panel
          title="所选对象（地图拾取 / 候选）"
          icon={<IconTarget size={15} />}
          right={
            <button
              type="button"
              className="link-btn"
              onClick={() => actions.setSelection({ siteId: null, buildingId: null, roofId: null })}
            >
              清除选择
            </button>
          }
        >
          {candidateBySelection ? (
            <>
              <KV
                items={[
                  ['候选短别名', aliases[candidateBySelection.site_id] ?? '未入选（求解后仅入选站有 S 别名）'],
                  ['site_id', <span key="s" className="mono small break">{candidateBySelection.site_id}</span>],
                  ['roof_id', <span key="r" className="mono small break">{candidateBySelection.roof_id}</span>],
                  ['建筑 building_id', <span key="b" className="mono small break">{candidateBySelection.building_id}</span>],
                  ['屋面高程 / 可用面积', `${candidateBySelection.roof_nap_m.toFixed(2)} m NAP · ${typeof candidateBySelection.usable_area_m2 === 'number' ? `${candidateBySelection.usable_area_m2.toFixed(1)} m²（几何）` : '面积未评估'}`],
                  ['许可', '未评估（permission_status = unknown；几何候选 ≠ 获准设施）'],
                ]}
              />
              {state.selection.siteId !== candidateBySelection.site_id ? (
                <button
                  type="button"
                  className="btn-secondary sm"
                  onClick={() => actions.setSelection({ siteId: candidateBySelection.site_id, cellId: null, edgeKey: null })}
                >
                  设为当前所选候选（用于“强制所选点 / 停所选站”）
                </button>
              ) : null}
              <div className="hint">地图上按该候选的 roof_id 高亮真实坡屋面（未构建显示资产时为简化挤出）。</div>
            </>
          ) : (
            <>
              <KV
                items={[
                  ...(state.selection.buildingId
                    ? ([['building_id', <span key="b" className="mono small break">{state.selection.buildingId}</span>]] as Array<[ReactNode, ReactNode]>)
                    : []),
                  ...(state.selection.roofId
                    ? ([['roof_id', <span key="r" className="mono small break">{state.selection.roofId}</span>]] as Array<[ReactNode, ReactNode]>)
                    : []),
                ]}
              />
              <div className="hint">
                {network
                  ? '该建筑/屋面不在当前候选池（可能被资格规则拒绝、受 candidate_cap 分层上限影响或非候选屋面）。完整原因见 A 工作台筛选漏斗与被拒列表。'
                  : '尚未计算网络：候选资格在网络运行后确定。'}
              </div>
              <button type="button" className="btn-secondary sm" onClick={() => actions.setTab('A')}>
                到“城市与数据”查看建筑与被拒原因
              </button>
            </>
          )}
        </Panel>
      ) : null}

      {active ? (
        <>
          <Panel title="当前方案关键指标" icon={<IconTarget size={15} />} right={<StatusPill tone="info">{aliasOf(aliases, active.selected_sites[0] ?? null)}{active.selected_sites.length > 1 ? ` 等 ${active.selected_sites.length} 站` : ''}</StatusPill>}>
            <StatGrid cols={2}>
              <Stat
                label="人口权重覆盖"
                value={fmtPct(active.coverage_metrics.coverage_ratio)}
                tone="primary"
                sub={`${fmtNum(active.coverage_metrics.covered_weight, 1)} / ${fmtNum(active.coverage_metrics.total_weight, 1)} 权重（unknown 不计入分母）`}
              />
              <Stat
                label="平均规划交付"
                value={fmtNum(active.objective?.weighted_mean_delivery_s, 1)}
                unit="s"
                sub={`权重口径 · 不含排队 · 已服务 ${active.assignments.length} 格`}
              />
              <Stat
                label="已建站数"
                value={active.selected_sites.length}
                unit={`/ ${active.k ?? kFrozen} 站`}
                sub={`选中 ${active.selected_sites.map((id) => aliases[id] ?? id.slice(-6)).join('、') || '—'}`}
              />
              <Stat
                label="未覆盖需求格"
                value={uncoveredCells.length}
                unit={`/ ${state.cells.length} 格`}
                tone={uncoveredCells.length > 0 ? 'warn' : 'default'}
                sub={`unknown 格 ${active.coverage_metrics.unknown_cell_count} · 无接收点格 ${active.coverage_metrics.no_receiver_cell_count}`}
              />
            </StatGrid>
            {capFacts ? (
              <Notice tone="info" title="容量约束口径（当前方案）">
                每站 {fmtTrim(capFacts.perSite)} 任务/{fmtHours(capFacts.windowS)} h（{fmtTrim(capFacts.orders)} 单/百居民/日）· 已分配 {fmtTrim(capFacts.assigned)} · 最大站负荷 {fmtTrim(capFacts.maxLoad)}
                <div className="small muted">
                  q_j 与 C_i 均为同一窗口内假设任务数；分配来源 {capFacts.assignmentSource ?? '—'}
                  {capFacts.optimalityField ? ` · optimality=${capFacts.optimalityField}` : ''}；启发式分配不称最优、不做事后重分配。
                </div>
              </Notice>
            ) : null}

            <SubSection title="决策动作（父方案与变化项）">
              <div className="btn-row">
                <button type="button" className="btn-secondary" disabled={Boolean(state.busy)} onClick={() => void actions.decide('add_one', null)} title="固定原站点集合，只枚举新增 1 个合格候选（增量建设）">
                  <IconZap size={13} />
                  增一站
                </button>
                <button
                  type="button"
                  className="btn-secondary"
                  disabled={Boolean(state.busy) || !state.selection.siteId || selectedSet.has(state.selection.siteId)}
                  onClick={() => void actions.decide('force_site', state.selection.siteId)}
                  title="先在地图或候选表选择一个未入选候选；同一模型强制 x_i=1 后重解（反事实）"
                >
                  强制所选点
                </button>
                <button
                  type="button"
                  className="btn-secondary"
                  disabled={Boolean(state.busy) || !state.selection.siteId || !selectedSet.has(state.selection.siteId)}
                  onClick={() => void actions.decide('outage', state.selection.siteId)}
                  title="先选择一个已入选站；仅用剩余已建站重新分配（不重新选址）"
                >
                  停所选站
                </button>
              </div>
              <div className="hint">
                当前所选：{state.selection.siteId ? `${aliasOf(aliases, state.selection.siteId)}（${selectedSet.has(state.selection.siteId) ? '已入选' : '未入选'}）` : '无（在候选表或地图点选）'}。父方案 <span className="mono">{active.solution_id}</span>；「增一站」= 增量建设，与 K+1 从头重解（重新规划口径）分开显示。
              </div>
              {decision ? (
                <div className="decision-box">
                  <div className="decision-head">
                    <strong>
                      {decision.kind === 'add_one' ? '增一站（增量口径）' : decision.kind === 'force_site' ? '强制所选点（反事实重解）' : '停所选站（仅剩余站重新分配）'}
                    </strong>
                    <span className="mono small muted">父方案 {decision.parent_solution_id.slice(0, 18)}…</span>
                  </div>
                  <KV
                    items={[
                      ['变化项（覆盖权重 Δ / 百分点 Δ）', `${fmtNum(decision.deltas.covered_weight_delta)} / ${fmtNum((decision.deltas.coverage_ratio_delta ?? 0) * 100, 2)} pp`],
                      ['受益 / 受损格', `${decision.deltas.benefited_cell_count ?? '—'} 格 / ${decision.deltas.harmed_cell_count ?? '—'} 格`],
                      ['平均规划交付 Δ', `${fmtNum(decision.deltas.weighted_mean_delivery_s_delta)} s`],
                      ...(decision.kind === 'add_one'
                        ? ([['增量新增站', String(decision.fixed_conditions.added_site ?? '—')]] as Array<[ReactNode, ReactNode]>)
                        : []),
                      ...(decision.kind === 'force_site'
                        ? ([
                            ['强制站点', String(decision.fixed_conditions.forced_site ?? '—')],
                            ['是否已在原方案', decision.deltas.forced_site_already_selected ? '是' : '否'],
                          ] as Array<[ReactNode, ReactNode]>)
                        : []),
                      ...(decision.kind === 'outage'
                        ? ([
                            ['剩余已建站', (decision.fixed_conditions.remaining_sites as string[] | undefined)?.map((s) => aliasOf(aliases, s)).join('、') ?? '—'],
                            ['重分配 / 不可恢复', `${decision.deltas.reassigned_cell_count ?? '—'} / ${decision.deltas.unrecoverable_cell_count ?? '—'} 格`],
                          ] as Array<[ReactNode, ReactNode]>)
                        : []),
                    ]}
                  />
                  {decision.notes.length > 0 ? (
                    <ul className="small decision-notes">
                      {decision.notes.map((n) => (
                        <li key={n}>{n}</li>
                      ))}
                    </ul>
                  ) : null}
                  {decision.kind === 'outage' ? (
                    <button type="button" className="btn-secondary sm" onClick={() => actions.setTab('D')}>
                      到“压力测试与成果 → 故障恢复”做同任务集仿真
                      <IconArrowRight size={13} />
                    </button>
                  ) : null}
                  {decisionKPlusOne ? (
                    <Notice tone="neutral" title="分开显示：K+1 从头重解（重新规划口径）">
                      站点 {(decisionKPlusOne.selected_sites ?? []).map((id) => aliases[id] ?? id.slice(-6)).join('、')} · 覆盖 {fmtPct(decisionKPlusOne.coverage_metrics.coverage_ratio)} · 平均规划交付{' '}
                      {fmtNum(decisionKPlusOne.objective?.weighted_mean_delivery_s, 1)} s。增量建设 ≠ 重新规划，两者不可混为一个数字。
                    </Notice>
                  ) : null}
                </div>
              ) : null}
            </SubSection>
          </Panel>

          <Panel title="未覆盖需求格（按原因分组）" icon={<IconAlert size={15} />} right={<span className="muted small">{uncoveredCells.length} 格</span>}>
            {uncoveredGroups.length === 0 ? (
              <EmptyState icon={<IconAlert size={15} />}>全部有效权重已覆盖。</EmptyState>
            ) : (
              <>
                <div className="reason-groups">
                  {uncoveredGroups.map((g) => {
                    const open = Boolean(openReasons[g.reason]);
                    return (
                      <div key={g.reason} className="reason-group">
                        <button
                          type="button"
                          className="reason-head"
                          aria-expanded={open}
                          onClick={() => setOpenReasons((prev) => ({ ...prev, [g.reason]: !open }))}
                        >
                          <span className="tag tag-bad">{g.reason}</span>
                          <span className="reason-label">{reasonLabel(g.reason)}</span>
                          <span className="reason-count">{g.cells.length} 格</span>
                          <span className="reason-weight">权重 {fmtNum(g.weight, 1)}</span>
                          <span className="reason-caret" aria-hidden="true">{open ? '▾' : '▸'}</span>
                        </button>
                        {open ? (
                          g.cells.length > 0 ? (
                            <TableWrap maxHeight={240}>
                              <table className="data dense">
                                <thead>
                                  <tr>
                                    <th>cell_id</th>
                                    <th className="num">人口</th>
                                    <th>说明</th>
                                    <th>定位</th>
                                  </tr>
                                </thead>
                                <tbody>
                                  {g.cells.map((u) => (
                                    <tr key={u.cell_id} className={state.selection.cellId === u.cell_id ? 'selected' : ''}>
                                      <td className="mono small">{u.cell_id}</td>
                                      <td className="num">{u.population ?? 'unknown'}</td>
                                      <td className="small">
                                        {u.detail ?? '—'}
                                        {u.edgeCodes.length > 0 ? <div className="mono small muted">{u.edgeCodes.join(', ')}</div> : null}
                                        {u.tasksAssumed !== null || u.siteCapacityTasks !== null ? (
                                          <div className="mono small muted">q_j={fmtTrim(u.tasksAssumed, 3)} · C_i={fmtTrim(u.siteCapacityTasks, 3)} 任务/窗口</div>
                                        ) : null}
                                      </td>
                                      <td>
                                        <button
                                          type="button"
                                          className="btn-secondary sm"
                                          onClick={() => {
                                            actions.setSelection({ cellId: u.cell_id, buildingId: null, roofId: null, siteId: null, edgeKey: null, rejectedKey: null });
                                            focusCell(u.cell_id);
                                          }}
                                        >
                                          定位
                                        </button>
                                      </td>
                                    </tr>
                                  ))}
                                </tbody>
                              </table>
                            </TableWrap>
                          ) : (
                            <div className="hint">该分类来自后端汇总，无逐格清单。</div>
                          )
                        ) : null}
                      </div>
                    );
                  })}
                </div>
                <div className="hint">
                  {uncoveredFromBackend.length > 0
                    ? '逐格分类来自后端 Solution.uncovered_cells；unknown 人口格不计入权重分母、单独统计。'
                    : '后端未返回 Solution.uncovered_cells：逐格分类由前端按服务边 reason_codes 归类（仅显示用）。'}
                </div>
              </>
            )}
          </Panel>

          <Panel title="候选站点" icon={<IconTarget size={15} />} right={<span className="muted small">{candidates.length} 个</span>}>
            <div className="table-tools">
              <SegTabs
                ariaLabel="候选状态筛选"
                value={candFilter}
                onChange={(v) => {
                  setCandFilter(v);
                  setShowAllCands(false);
                }}
                items={[
                  { value: 'all', label: `全部 ${candidates.length}` },
                  { value: 'selected', label: `已入选 ${active.selected_sites.length}` },
                  { value: 'unselected', label: `未入选 ${Math.max(0, candidates.length - active.selected_sites.length)}` },
                ]}
              />
              <input
                type="search"
                className="search-input"
                placeholder="搜索 site_id / S01 / building"
                aria-label="搜索候选站点"
                value={candQuery}
                onChange={(e) => setCandQuery(e.target.value)}
              />
            </div>
            <TableWrap maxHeight={280}>
              <table className="data dense">
                <thead>
                  <tr>
                    <th>候选</th>
                    <th className="num">屋面 NAP</th>
                    <th className="num">可用面积</th>
                    <th>状态</th>
                  </tr>
                </thead>
                <tbody>
                  {(showAllCands || candQuery.trim() ? filteredCandidates : filteredCandidates.slice(0, 40)).map((s) => {
                    const isSel = selectedSet.has(s.site_id);
                    const picked = state.selection.siteId === s.site_id;
                    return (
                      <tr
                        key={s.site_id}
                        tabIndex={0}
                        className={`clickable${picked ? ' selected' : ''}`}
                        title={s.site_id}
                        onClick={() => actions.setSelection({ siteId: s.site_id, cellId: null, edgeKey: null, rejectedKey: null })}
                        onKeyDown={(e) => {
                          if (e.key === 'Enter' || e.key === ' ') {
                            e.preventDefault();
                            actions.setSelection({ siteId: s.site_id, cellId: null, edgeKey: null, rejectedKey: null });
                          }
                        }}
                      >
                        <td>
                          <span className="mono small">{aliases[s.site_id] ? `${aliases[s.site_id]} · ` : ''}{s.site_id.slice(-10)}</span>
                        </td>
                        <td className="num">{s.roof_nap_m.toFixed(2)} m</td>
                        <td className="num">{typeof s.usable_area_m2 === 'number' ? `${s.usable_area_m2.toFixed(0)} m²` : '—'}</td>
                        <td>{isSel ? <span className="tag tag-primary">已入选</span> : <span className="tag">未入选</span>}</td>
                      </tr>
                    );
                  })}
                  {filteredCandidates.length === 0 ? (
                    <tr>
                      <td colSpan={4} className="muted small">没有匹配的候选。</td>
                    </tr>
                  ) : null}
                </tbody>
              </table>
            </TableWrap>
            {filteredCandidates.length > 40 && !(showAllCands || candQuery.trim()) ? (
              <button type="button" className="btn-secondary sm" onClick={() => setShowAllCands(true)}>
                显示全部 {filteredCandidates.length} 个候选
              </button>
            ) : null}
            <div className="hint">点选候选会在真实模型上按 roof_id 高亮对应坡屋面（未构建显示资产时为简化挤出）。几何候选 ≠ 获准设施（permission_status=unknown）。</div>
          </Panel>

          <Panel title="查看依据（技术证据）" icon={<IconInfo size={15} />} right={<button type="button" className="link-btn" aria-expanded={showEvidence} onClick={() => setShowEvidence((v) => !v)}>{showEvidence ? '收起' : '展开'}</button>}>
            {showEvidence ? (
              <>
                <KV
                  items={[
                    ['当前方案 run', <span key="r" className="mono small">{active.runId ?? '—'}</span>],
                    ['solution_id', <span key="s" className="mono small">{active.solution_id}</span>],
                    ['network run / 场景', <span key="n" className="mono small">{network?.runId ?? '—'} · {scenario?.scenario_id ?? '—'}</span>],
                    ['solver_message', active.solver_message],
                    ['mip_gap / dual_bound', `${active.mip_gap ?? 'null'} / ${active.dual_bound ?? 'null'}（scaled 目标按后端 weight_scale 口径）`],
                    ['runtime', `${fmtNum(active.runtime_ms, 1)} ms`],
                    ['input_hash', <span key="h" className="mono small break">{active.input_hash}</span>],
                  ]}
                />
                <div className="mono small break stage-status">
                  {Object.entries(active.stage_status ?? {})
                    .map(([k, v]) => `${k}=${v}`)
                    .join(' · ')}
                </div>
                {USE_MOCK ? <Notice tone="warn">MOCK 数据：结论不代表真实后端结果。</Notice> : null}
              </>
            ) : (
              <div className="hint">求解器状态码、mip_gap、两阶段 status、run id 与 input_hash 收在证据层；证明状态标签只认后端 optimality / solution_proof 字段。</div>
            )}
          </Panel>
        </>
      ) : null}
    </>
  );

  // ------------------------------------------------------------ 主动作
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

  let primary: ReactNode;
  if (!state.loadedCaseId) {
    primary = (
      <div className="dock-actions">
        <button type="button" className="btn-primary" disabled title="请先在 A 工作台加载内置案例">
          <IconCpu size={15} />
          计算网络
        </button>
        <span className="dock-hint">尚未加载案例：先到“城市与数据”加载内置案例。</span>
      </div>
    );
  } else if (dirty.length > 0) {
    primary = (
      <div className="dock-actions">
        <button type="button" className="btn-primary" disabled={Boolean(state.busy)} onClick={() => void actions.computeNetwork()}>
          <IconCpu size={15} />
          应用参数并重建网络
        </button>
        <button type="button" className="btn-secondary" disabled={Boolean(state.busy)} onClick={() => actions.resetDraft()}>
          撤销修改
        </button>
        <span className="dock-hint">有 {dirty.length} 项未应用修改；应用后当前方案/任务集/仿真/决策过期。</span>
        {busyCancel}
      </div>
    );
  } else if (!network) {
    primary = (
      <div className="dock-actions">
        <button type="button" className="btn-primary" disabled={Boolean(state.busy)} onClick={() => void actions.computeNetwork()}>
          <IconCpu size={15} />
          计算网络
        </button>
        <span className="dock-hint">创建冻结场景并计算候选/接收点/路径/服务矩阵（同一参数口径）。</span>
        {busyCancel}
      </div>
    );
  } else {
    primary = (
      <div className="dock-actions">
        <button type="button" className="btn-primary" disabled={Boolean(state.busy)} onClick={() => void actions.solveAll()}>
          <IconZap size={15} />
          同条件求解三方案
        </button>
        <button type="button" className="btn-secondary" disabled={Boolean(state.busy)} onClick={() => void actions.computeNetwork()} title="按当前已应用参数重新计算网络（将使方案与下游过期）">
          <IconCpu size={14} />
          重算网络
        </button>
        <span className="dock-hint">同一冻结场景 {scenario?.scenario_id ?? '—'} 上的随机 / 贪心 / MILP 对照。</span>
        {busyCancel}
      </div>
    );
  }

  return {
    left,
    right,
    primary,
    rightLabel: '结果',
    mapRoutes,
    mapCoverage: coverage,
  };
}

