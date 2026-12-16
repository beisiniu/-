import { useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { useApp, useDirty } from '../state/AppContext';
import { Chart, type ChartOption } from '../components/Chart';
import { CHART, CHART_AXIS, CHART_LEGEND, CHART_TOOLTIP } from '../components/chartTheme';
import {
  EmptyState,
  KV,
  Notice,
  NumberField,
  Panel,
  SegTabs,
  Stat,
  StatGrid,
  StatusPill,
  SubSection,
} from '../components/Common';
import {
  IconActivity,
  IconArrowRight,
  IconClock,
  IconList,
  IconPause,
  IconPlay,
  IconRewind,
  IconRoute,
} from '../components/Icons';
import { altitudeProfile } from '../geo/geometry';
import { buildReplay, droneStatesAt, type DroneState, type ReplayContext } from '../state/replay';
import {
  aliasOf,
  fmtNum,
  fmtPct,
  fmtTrim,
  siteAliasMap,
} from '../state/format';
import type { Event, Route, RouteChecks, ServiceEdge, Task } from '../types/contract';
import type { MapDrone, MapRouteSpec } from '../components/MapCanvas';
import type { MapCoverage, WorkbenchPanels } from './types';

type SubTab = 'compare' | 'replay';
type TaskFilter = 'all' | 'rejected' | 'overdue' | 'unfinished' | 'local' | 'flight';

const POLICY_LABEL: Record<string, string> = { shortest: '最短', low_exposure: '低暴露' };

function checkLabel(v: boolean | null | undefined): string {
  if (v === null || v === undefined) return '未评估';
  return v ? '通过' : '未通过';
}

function CheckRow({ label, value, tone }: { label: string; value: boolean | null | undefined; tone?: 'ok' | 'bad' | 'warn' }) {
  const t = tone ?? (value === null || value === undefined ? 'warn' : value ? 'ok' : 'bad');
  return (
    <span className={`check-chip ${t}`}>
      {label} {checkLabel(value)}
    </span>
  );
}

function Checks({ checks }: { checks: RouteChecks }) {
  return (
    <div className="checks">
      <span className={`check-chip ${checks.obstacle_conflicts > 0 ? 'bad' : 'ok'}`}>障碍冲突 {checks.obstacle_conflicts}</span>
      <CheckRow label="竖直段" value={checks.vertical_segment_ok} />
      <CheckRow label="端点连通" value={checks.endpoint_connected} />
      <CheckRow label="平滑复核" value={checks.smoothed_revalidated} />
      <CheckRow label="拐角切角" value={!checks.corner_cut} />
      <CheckRow label="天气" value={checks.weather_ok} />
      <CheckRow label="载重" value={checks.payload_ok} />
      <CheckRow label="续航" value={checks.endurance_ok} />
      <CheckRow label="SLA" value={checks.sla_ok} />
    </div>
  );
}

function exposureNullReason(r: Route): string {
  const e = r.exposure_metrics;
  if (!e.evaluated) {
    if ((e.unknown_corridor_area_fraction ?? 0) > 1e-9 || (e.unknown_length_fraction ?? 0) > 1e-9) return '走廊接触 unknown 人口区，完整暴露未评估';
    return '暴露未评估（后端 evaluated=false）';
  }
  if (e.corridor_population_est === null) return '后端未给出走廊人口估计';
  return '未评估';
}

function densityText(r: Route | null): string {
  if (!r) return '未评估';
  const v = r.exposure_metrics.length_weighted_density;
  return v === null || v === undefined || !Number.isFinite(v) ? '未评估' : `${fmtNum(v, 1)} 人/km²`;
}

export function useWorkbenchC(): WorkbenchPanels {
  const { state, actions } = useApp();
  const dirty = useDirty();
  const [subTab, setSubTab] = useState<SubTab>('compare');
  const [odQuery, setOdQuery] = useState('');
  const [taskFilter, setTaskFilter] = useState<TaskFilter>('all');
  const [taskLimit, setTaskLimit] = useState(50);
  const [playing, setPlaying] = useState(false);
  const [speed, setSpeed] = useState(60);
  const [time, setTime] = useState(0);
  const rafRef = useRef<number | null>(null);
  const lastRef = useRef<number | null>(null);

  const network = state.network;
  const scenario = state.scenario;
  const active = state.solutions[state.activeAlgorithm] ?? null;
  const aliases = useMemo(() => siteAliasMap(active?.selected_sites ?? []), [active]);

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
  const cmpRouteById = useMemo(() => {
    const m = new Map<string, Route>();
    for (const r of state.compareNetwork?.routes ?? []) m.set(r.route_id, r);
    return m;
  }, [state.compareNetwork]);
  const cmpEdgeByKey = useMemo(() => {
    const m = new Map<string, ServiceEdge>();
    for (const e of state.compareNetwork?.edges ?? []) m.set(`${e.candidate_id}|${e.cell_id}`, e);
    return m;
  }, [state.compareNetwork]);

  const assignmentRows = useMemo(() => {
    if (!active) return [];
    return active.assignments.map((a) => {
      const edge = edgeIndex.get(`${a.site_id}|${a.cell_id}`) ?? null;
      return {
        assignment: a,
        edge,
        key: `${a.site_id}|${a.cell_id}`,
        alias: aliasOf(aliases, a.site_id),
        cell: state.cells.find((c) => c.cell_id === a.cell_id) ?? null,
      };
    });
  }, [active, aliases, edgeIndex, state.cells]);

  const filteredRows = useMemo(() => {
    const q = odQuery.trim().toLowerCase();
    if (!q) return assignmentRows;
    return assignmentRows.filter(
      (r) =>
        r.key.toLowerCase().includes(q) ||
        r.alias.toLowerCase().includes(q) ||
        r.assignment.cell_id.toLowerCase().includes(q) ||
        r.assignment.site_id.toLowerCase().includes(q) ||
        r.assignment.service_mode.includes(q),
    );
  }, [assignmentRows, odQuery]);

  // 默认选中第一条分配边
  useEffect(() => {
    if (subTab !== 'compare') return;
    if (state.selection.edgeKey && assignmentRows.some((r) => r.key === state.selection.edgeKey)) return;
    if (assignmentRows.length > 0) actions.setSelection({ edgeKey: assignmentRows[0].key });
  }, [actions, assignmentRows, state.selection.edgeKey, subTab]);

  const selectedEdge = useMemo(() => (state.selection.edgeKey ? edgeIndex.get(state.selection.edgeKey) ?? null : null), [edgeIndex, state.selection.edgeKey]);

  const mainPolicy = scenario?.route_config.policy ?? state.draft.policy;
  const comparePolicy = mainPolicy === 'low_exposure' ? 'shortest' : 'low_exposure';
  const compareReady = Boolean(
    state.compareNetwork && state.compareMeta && scenario && state.compareMeta.baseScenarioId === scenario.scenario_id,
  );

  const comparison = useMemo(() => {
    if (!selectedEdge) return null;
    const out = routeById.get(selectedEdge.outbound_id ?? '') ?? null;
    const ret = routeById.get(selectedEdge.return_id ?? '') ?? null;
    const cmpEdge = cmpEdgeByKey.get(`${selectedEdge.candidate_id}|${selectedEdge.cell_id}`) ?? null;
    const cmpOut = cmpEdge?.outbound_id ? cmpRouteById.get(cmpEdge.outbound_id) ?? null : null;
    const cmpRet = cmpEdge?.return_id ? cmpRouteById.get(cmpEdge.return_id) ?? null : null;
    return { out, ret, cmpOut, cmpRet, cmpEdge };
  }, [cmpEdgeByKey, cmpRouteById, routeById, selectedEdge]);

  // 地图航线（路径比较：主策略去返程 + 对照策略；回放：分配航线低透明背景）
  const compareRouteSpecs = useMemo<MapRouteSpec[]>(() => {
    const list: MapRouteSpec[] = [];
    if (comparison?.out) list.push({ route: comparison.out, role: 'selected' });
    if (comparison?.ret) list.push({ route: comparison.ret, role: 'return' });
    if (comparison?.cmpOut) list.push({ route: comparison.cmpOut, role: 'compare' });
    return list;
  }, [comparison]);

  const replayRoutes = useMemo<MapRouteSpec[]>(() => {
    if (!active) return [];
    const out: MapRouteSpec[] = [];
    const seen = new Set<string>();
    for (const a of active.assignments) {
      const e = edgeIndex.get(`${a.site_id}|${a.cell_id}`);
      if (!e?.outbound_id || seen.has(e.outbound_id)) continue;
      seen.add(e.outbound_id);
      const r = routeById.get(e.outbound_id);
      if (r) out.push({ route: r, role: 'muted' });
    }
    return out;
  }, [active, edgeIndex, routeById]);

  const conflictRoutes = useMemo(() => {
    const rs = subTab === 'compare' ? [comparison?.out, comparison?.ret, comparison?.cmpOut] : [];
    return rs.filter((r): r is Route => Boolean(r) && (r as Route).checks.obstacle_conflicts > 0);
  }, [comparison, subTab]);

  // ------------------------------------------------------------ 高度剖面
  const profileOption = useMemo<ChartOption | null>(() => {
    const series: Array<Record<string, unknown>> = [];
    const add = (r: Route | null, name: string, color: string, dashed: boolean) => {
      if (!r) return;
      const prof = altitudeProfile(r.polyline_rd_nap as number[][]);
      series.push({
        name,
        type: 'line',
        showSymbol: false,
        smooth: false,
        step: false,
        data: prof.map((p) => [Number(p.d.toFixed(1)), Number(p.z.toFixed(2))]),
        itemStyle: { color },
        lineStyle: { width: 2.2, color, type: dashed ? 'dashed' : 'solid' },
      });
    };
    add(comparison?.out ?? null, `主策略：${POLICY_LABEL[comparison?.out?.policy ?? mainPolicy] ?? mainPolicy}（去程）`, comparison?.out?.policy === 'low_exposure' ? CHART.primary : CHART.orange, comparison?.out?.policy === 'low_exposure');
    add(comparison?.ret ?? null, '返程', CHART.slate, true);
    if (comparison?.cmpOut) {
      add(comparison.cmpOut, `对照：${POLICY_LABEL[comparison.cmpOut.policy] ?? comparison.cmpOut.policy}`, comparison.cmpOut.policy === 'low_exposure' ? CHART.primary : CHART.orange, comparison.cmpOut.policy === 'low_exposure');
    }
    if (series.length === 0) return null;
    return {
      tooltip: { trigger: 'axis', ...CHART_TOOLTIP },
      legend: { ...CHART_LEGEND, data: series.map((s) => s.name as string) },
      grid: { left: 56, right: 18, top: 34, bottom: 34 },
      xAxis: {
        type: 'value',
        name: '沿程距离 (m)',
        nameLocation: 'middle',
        nameGap: 22,
        ...CHART_AXIS,
        splitLine: { show: false },
      },
      yAxis: {
        type: 'value',
        name: '高程 (m NAP)',
        scale: true,
        ...CHART_AXIS,
      },
      series,
    };
  }, [comparison, mainPolicy]);

  // ------------------------------------------------------------ 时间构成（规划视图，不含排队）
  const aircraft = scenario?.aircraft_config ?? null;
  const timeComposition = useMemo(() => {
    if (!aircraft || !comparison?.out) return null;
    const loading = aircraft.loading_s;
    const outF = comparison.out.flight_s;
    const handover = aircraft.handover_s;
    const retF = comparison.ret?.flight_s ?? null;
    const turnaround = aircraft.turnaround_s;
    const total = loading + outF + handover + (retF ?? 0) + turnaround;
    if (total <= 0) return null;
    return {
      loading,
      outF,
      handover,
      retF,
      turnaround,
      total,
      delivery: selectedEdge?.delivery_s_without_queue ?? null,
      slaLimit: scenario?.planning_sla_s ?? null,
    };
  }, [aircraft, comparison, scenario, selectedEdge]);

  // ------------------------------------------------------------ 回放
  const simRaw = state.simulation;
  const sim = simRaw && active && simRaw.solution_id === active.solution_id ? simRaw : null;
  const staleSim = simRaw && !sim ? simRaw : null;
  const horizon = scenario?.simulation_config.horizon_s ?? 43200;

  useEffect(() => {
    setTime(0);
    setPlaying(false);
  }, [sim?.runId]);

  const replayCtx = useMemo<ReplayContext>(
    () => ({
      sites: network?.candidates ?? state.sites,
      receivers: network?.receivers ?? state.receivers,
      routes: routeById,
      edges: edgeIndex,
      horizon,
    }),
    [edgeIndex, horizon, network, routeById, state.receivers, state.sites],
  );
  const replay = useMemo(() => (sim ? buildReplay(sim.events, replayCtx) : null), [replayCtx, sim]);
  const droneStates: DroneState[] = useMemo(() => (replay && sim ? droneStatesAt(replay.tracks, time) : []), [replay, sim, time]);
  const dronesForMap: MapDrone[] = useMemo(
    () => (subTab === 'replay' && sim ? droneStates.map((d) => ({ id: d.droneId, state: d })) : []),
    [droneStates, sim, subTab],
  );
  const missingActive = useMemo(
    () => (replay ? replay.missing.filter((m) => time >= m.t0 && time <= m.t1) : []),
    [replay, time],
  );
  const replayWarning = useMemo(() => {
    if (subTab !== 'replay' || !sim) return null;
    if (!network) return '缺少网络路径数据：无法派生无人机位置（已停止空间动画，不画直线）';
    if (replay && replay.missing.length > 0) {
      return missingActive.length > 0
        ? `当前航段缺路线，已停止空间动画：${missingActive[0].reason}`
        : `本仿真有 ${replay.missing.length} 段缺路线：已停止这些航段的空间动画（不画直线）`;
    }
    return null;
  }, [missingActive, network, replay, sim, subTab]);

  useEffect(() => {
    if (!playing || subTab !== 'replay' || !sim) {
      lastRef.current = null;
      if (rafRef.current !== null) cancelAnimationFrame(rafRef.current);
      return;
    }
    const step = (ts: number) => {
      if (lastRef.current !== null) {
        const dt = (ts - lastRef.current) / 1000;
        setTime((t) => {
          const next = t + dt * speed;
          if (next >= horizon) {
            setPlaying(false);
            return horizon;
          }
          return next;
        });
      }
      lastRef.current = ts;
      rafRef.current = requestAnimationFrame(step);
    };
    rafRef.current = requestAnimationFrame(step);
    return () => {
      if (rafRef.current !== null) cancelAnimationFrame(rafRef.current);
    };
  }, [horizon, playing, sim, speed, subTab]);

  // 任务 → 服务模式 / 事件索引
  const taskMode = useMemo(() => {
    const m = new Map<string, 'local' | 'flight'>();
    for (const e of sim?.events ?? []) {
      if (!e.task_id) continue;
      if (e.type === 'local_handover') m.set(e.task_id, 'local');
      if (e.type === 'takeoff' || e.type === 'assigned') {
        const sm = e.payload?.service_mode;
        if (sm === 'local' || sm === 'flight') m.set(e.task_id, sm);
      }
    }
    return m;
  }, [sim]);

  const taskEventsById = useMemo(() => {
    const m = new Map<string, Event[]>();
    for (const e of sim?.events ?? []) {
      if (!e.task_id) continue;
      const list = m.get(e.task_id) ?? [];
      list.push(e);
      m.set(e.task_id, list);
    }
    return m;
  }, [sim]);

  const filteredTasks = useMemo(() => {
    const list = sim?.task_states ?? [];
    return list.filter((t) => {
      if (taskFilter === 'all') return true;
      if (taskFilter === 'rejected') return t.status === 'rejected';
      if (taskFilter === 'overdue') return t.status === 'overdue';
      if (taskFilter === 'unfinished') return t.status === 'unfinished';
      if (taskFilter === 'local') return taskMode.get(t.task_id) === 'local';
      if (taskFilter === 'flight') return taskMode.get(t.task_id) === 'flight';
      return true;
    });
  }, [sim, taskFilter, taskMode]);

  useEffect(() => {
    setTaskLimit(50);
  }, [taskFilter, sim?.runId]);

  const selectedTask: Task | null = useMemo(
    () => sim?.task_states.find((t) => t.task_id === state.selection.taskId) ?? null,
    [sim, state.selection.taskId],
  );
  const selectedTaskEvents = useMemo(
    () => (state.selection.taskId ? taskEventsById.get(state.selection.taskId) ?? [] : []),
    [state.selection.taskId, taskEventsById],
  );

  const jumpToTask = (t: Task) => {
    actions.setSelection({ taskId: t.task_id, droneId: t.drone_id });
    const evs = taskEventsById.get(t.task_id) ?? [];
    const failEv = evs.find((e) => e.type === 'rejected' || e.type === 'overdue' || e.type === 'unfinished');
    const firstEv = failEv ?? evs[0];
    if (firstEv) setTime(firstEv.time_s);
    setPlaying(false);
  };

  // ------------------------------------------------------------ 左栏
  const left = (
    <>
      <Panel title="航线与任务" icon={<IconRoute size={15} />} right={<StatusPill tone={active ? 'done' : 'idle'}>{active ? '当前方案' : '未求解'}</StatusPill>}>
        <SegTabs
          ariaLabel="航线与任务视图"
          value={subTab}
          onChange={(v) => setSubTab(v)}
          items={[
            { value: 'compare', label: '路径比较' },
            { value: 'replay', label: '任务回放' },
          ]}
        />
        {!active ? (
          <EmptyState icon={<IconRoute size={15} />}>先在“站点布局”计算网络并同条件求解三方案。</EmptyState>
        ) : (
          <div className="form-grid">
            <NumberField
              label="需求强度"
              value={state.draft.ordersPer100ResidentsPerDay}
              min={0}
              max={50}
              step={1}
              unit="单/百人/日"
              hint="只影响下一次“生成任务集并仿真”的订单数量；不改变已冻结的场景/网络（不触发重算网络）"
              onChange={(v) => actions.setDraft({ ordersPer100ResidentsPerDay: Math.max(0, Math.min(50, v)) })}
            />
          </div>
        )}
      </Panel>

      {subTab === 'compare' ? (
        <Panel title="分配边 / OD 列表" icon={<IconRoute size={15} />} right={<span className="muted small">{filteredRows.length}/{assignmentRows.length}</span>}>
          <input
            type="search"
            className="search-input"
            placeholder="搜索站点 S01 / cell_id / local / flight"
            aria-label="搜索分配边"
            value={odQuery}
            onChange={(e) => setOdQuery(e.target.value)}
          />
          {assignmentRows.length === 0 ? (
            <EmptyState icon={<IconRoute size={15} />}>当前方案没有分配边。</EmptyState>
          ) : (
            <div className="od-list" role="listbox" aria-label="分配边列表">
              {filteredRows.slice(0, 120).map((row) => {
                const sel = state.selection.edgeKey === row.key;
                return (
                  <button
                    key={row.key}
                    type="button"
                    role="option"
                    aria-selected={sel}
                    className={`od-row${sel ? ' selected' : ''}`}
                    title={row.key}
                    onClick={() => actions.setSelection({ edgeKey: row.key })}
                  >
                    <span className="od-main">
                      <strong>{row.alias}</strong>
                      <span className={`tag ${row.assignment.service_mode === 'local' ? 'tag-info' : 'tag-neutral'}`}>
                        {row.assignment.service_mode === 'local' ? '同屋面 local' : '飞行 flight'}
                      </span>
                      <span className="mono small">{row.assignment.cell_id}</span>
                    </span>
                    <span className="od-sub small muted">
                      规划交付（不含排队）{fmtNum(row.assignment.delivery_s_without_queue, 0)} s · 权重 {fmtNum(row.assignment.weight, 1)}
                    </span>
                  </button>
                );
              })}
              {filteredRows.length === 0 ? <div className="hint">没有匹配的分配边。</div> : null}
            </div>
          )}
          <div className="hint">分配边 = 当前方案里“站点 → 需求格”的实际服务关系；规划交付不含排队。</div>
        </Panel>
      ) : (
        <Panel title="任务列表（筛选）" icon={<IconList size={15} />} right={<span className="muted small">{sim ? `${filteredTasks.length} 条` : '未仿真'}</span>}>
          <div className="filter-chips" role="group" aria-label="任务筛选">
            {(
              [
                ['all', '全部'],
                ['rejected', '拒单'],
                ['overdue', '逾期'],
                ['unfinished', '未完成'],
                ['local', 'local'],
                ['flight', 'flight'],
              ] as const
            ).map(([k, label]) => (
              <button key={k} type="button" className={`chip-toggle${taskFilter === k ? ' on' : ''}`} aria-pressed={taskFilter === k} onClick={() => setTaskFilter(k)}>
                {label}
              </button>
            ))}
          </div>
          {!sim ? (
            <EmptyState icon={<IconList size={15} />}>{staleSim ? '已有仿真属于其他方案（已隔离）：请对当前方案重新生成任务集并仿真。' : '尚未仿真：点击底部“生成任务集并仿真”。'}</EmptyState>
          ) : (
            <>
              <div className="task-list" role="listbox" aria-label="任务列表">
                {filteredTasks.slice(0, taskLimit).map((t) => {
                  const mode = taskMode.get(t.task_id);
                  const sel = state.selection.taskId === t.task_id;
                  return (
                    <button
                      key={t.task_id}
                      type="button"
                      role="option"
                      aria-selected={sel}
                      className={`task-row${sel ? ' selected' : ''}`}
                      onClick={() => jumpToTask(t)}
                    >
                      <span className="task-id mono small">{t.task_id}</span>
                      <span className="task-tags">
                        <span
                          className={`tag ${
                            t.status === 'rejected' || t.status === 'unfinished'
                              ? 'tag-bad'
                              : t.status === 'overdue'
                                ? 'tag-warn'
                                : 'tag-neutral'
                          }`}
                        >
                          {t.status}
                        </span>
                        {mode ? <span className={`tag ${mode === 'local' ? 'tag-info' : 'tag-neutral'}`}>{mode}</span> : null}
                        {t.reason ? <span className="tag tag-bad">{t.reason}</span> : null}
                      </span>
                      <span className="task-sub small muted">
                        释放 {fmtNum(t.release_s, 0)} s · 截止 {fmtNum(t.due_s, 0)} s{t.drone_id ? ` · ${t.drone_id}` : ''}
                      </span>
                    </button>
                  );
                })}
              </div>
              {filteredTasks.length > taskLimit ? (
                <button type="button" className="btn-secondary sm" onClick={() => setTaskLimit((n) => n + 80)}>
                  显示更多（已渲染 {Math.min(taskLimit, filteredTasks.length)} / {filteredTasks.length}）
                </button>
              ) : null}
              <div className="hint">只渲染可见部分（当前 {Math.min(taskLimit, filteredTasks.length)} 行）。点击任务自动定位关联站点并跳到对应事件时刻；local 任务只显示地面交接，不生成飞行器。</div>
            </>
          )}
        </Panel>
      )}
    </>
  );

  // ------------------------------------------------------------ 右栏：路径比较
  const metricBlock = (
    label: string,
    mainText: ReactNode,
    cmpText: ReactNode,
    diffText: ReactNode,
    hint?: string,
    tone?: 'warn',
  ) => (
    <div className={`metric-block${tone === 'warn' ? ' warn' : ''}`} key={label}>
      <div className="metric-name">
        <strong>{label}</strong>
        {hint ? <span className="small muted">{hint}</span> : null}
      </div>
      <div className="metric-cols">
        <div className="metric-col">
          <span className="small muted">主 {POLICY_LABEL[mainPolicy] ?? mainPolicy}</span>
          <span className="metric-val">{mainText}</span>
        </div>
        <div className="metric-col">
          <span className="small muted">对照 {POLICY_LABEL[comparePolicy] ?? comparePolicy}</span>
          <span className="metric-val">{cmpText}</span>
        </div>
        <div className="metric-col metric-diff">
          <span className="small muted">差值（对照−主）</span>
          <span className="metric-val">{diffText}</span>
        </div>
      </div>
    </div>
  );

  const buildCompareRight = (): ReactNode => {
    if (!selectedEdge) {
      return (
        <Panel title="同 OD 策略对照" icon={<IconRoute size={15} />}>
          <EmptyState icon={<IconRoute size={16} />}>在左侧选择一条分配边（或先求解三方案）。</EmptyState>
        </Panel>
      );
    }
    const out = comparison?.out ?? null;
    const cmpOut = comparison?.cmpOut ?? null;
    const outExp = out?.exposure_metrics ?? null;
    const cmpExp = cmpOut?.exposure_metrics ?? null;
    const bothEval = Boolean(outExp?.evaluated && cmpExp?.evaluated);
    const distDiffPct =
      out && cmpOut && out.horizontal_m > 0 ? ((cmpOut.horizontal_m - out.horizontal_m) / out.horizontal_m) * 100 : null;
    const timeDiffPct = out && cmpOut && out.flight_s > 0 ? ((cmpOut.flight_s - out.flight_s) / out.flight_s) * 100 : null;
    const popDiffPct =
      bothEval && outExp && cmpExp && typeof outExp.corridor_population_est === 'number' && typeof cmpExp.corridor_population_est === 'number' && outExp.corridor_population_est > 0
        ? ((cmpExp.corridor_population_est - outExp.corridor_population_est) / outExp.corridor_population_est) * 100
        : null;
    const signed = (v: number | null, suffix = '%') => (v === null ? '未评估' : `${v > 0 ? '+' : ''}${v.toFixed(1)}${suffix}`);
    const conclusion: string[] = [];
    if (out && cmpOut) {
      if (distDiffPct !== null) conclusion.push(`距离 ${signed(distDiffPct)}`);
      if (popDiffPct !== null) conclusion.push(`已知走廊人口估计 ${signed(popDiffPct)}`);
    }
    return (
      <>
        <Panel
          title="同 OD 策略对照（最短 vs 低暴露）"
          icon={<IconRoute size={15} />}
          right={compareReady ? <StatusPill tone="info">同冻结参数</StatusPill> : <StatusPill tone="idle">未计算对照</StatusPill>}
        >
          <KV
            items={[
              ['OD（站点 → 需求格）', <span key="od" className="mono small">{aliasOf(aliases, selectedEdge.candidate_id)}（{selectedEdge.candidate_id.slice(-10)}）→ {selectedEdge.cell_id}</span>],
              ['服务模式', selectedEdge.service_mode === 'local' ? '同屋面 local（不生成飞行器）' : '飞行 flight'],
              ['主策略（冻结场景）', `${POLICY_LABEL[mainPolicy] ?? mainPolicy}（${mainPolicy}）`],
              ['对照策略', `${POLICY_LABEL[comparePolicy] ?? comparePolicy}（${comparePolicy}）· λ=${fmtTrim(scenario?.route_config.risk_lambda ?? state.draft.riskLambda)}`],
            ]}
          />
          {!compareReady ? (
            <>
              <button type="button" className="btn-secondary" disabled={!scenario || Boolean(state.busy) || dirty.length > 0} onClick={() => void actions.computeCompareNetwork()}>
                计算对照网络（复制冻结场景，仅替换策略）
              </button>
              <div className="hint">
                {dirty.length > 0
                  ? '草稿有未应用修改：对照网络必须从冻结场景复制，先到 B 应用参数并重建网络。'
                  : `将从当前冻结场景 ${scenario?.scenario_id ?? '—'} 复制全部参数，仅把路径策略设为 ${comparePolicy}（${POLICY_LABEL[comparePolicy]}）；不会读取草稿。`}
              </div>
            </>
          ) : (
            <>
              <div className="small">
                对照场景 <span className="mono">{state.compareMeta?.baseScenarioId}</span> 的复制：仅 policy {mainPolicy}→{comparePolicy} · 对照网络 <span className="mono">{state.compareNetwork?.network_id}</span>（{state.compareNetwork?.routes.length ?? 0} 条路径）
              </div>
              <button type="button" className="btn-secondary sm" disabled={Boolean(state.busy) || dirty.length > 0} onClick={() => void actions.computeCompareNetwork()}>
                重算对照网络
              </button>
            </>
          )}
          {scenario && scenario.route_config.risk_lambda === 0 ? (
            <Notice tone="warn">当前风险权重 λ=0：低暴露代价与最短代价相同，两条路径可能完全一致；这不是错误，如实显示。</Notice>
          ) : null}
          {!out ? <Notice tone="warn">该 OD 没有飞行路径（local 或 NO_PATH）：不显示策略对照数值。</Notice> : null}
        </Panel>

        {out ? (
          <Panel title="策略指标对照（同条件）" icon={<IconActivity size={15} />} right={<StatusPill tone="info">仅模型内可行</StatusPill>}>
            {conclusion.length > 0 ? (
              <div className="conclusion" role="status">
                {conclusion.join('，')}
                {!bothEval ? '（含 unknown 走廊：完整暴露未评估，不作“更安全”结论）' : ''}
              </div>
            ) : null}
            <div className="metric-list" role="table" aria-label="策略指标对照">

                  {metricBlock('水平距离', `${fmtNum(out.horizontal_m, 1)} m`, cmpOut ? `${fmtNum(cmpOut.horizontal_m, 1)} m` : '未评估', cmpOut ? signed(distDiffPct) : '未评估', '仅水平段；竖直段单列')}
                  {metricBlock('竖直段', `${fmtNum(out.vertical_m, 1)} m`, cmpOut ? `${fmtNum(cmpOut.vertical_m, 1)} m` : '未评估', cmpOut ? `${fmtNum(cmpOut.vertical_m - out.vertical_m, 1)} m` : '未评估', '起终竖直爬升/下降')}
                  {metricBlock('飞行时间', `${fmtNum(out.flight_s, 1)} s`, cmpOut ? `${fmtNum(cmpOut.flight_s, 1)} s` : '未评估', cmpOut ? signed(timeDiffPct) : '未评估', '不含装载/交接/排队')}
                  {metricBlock(
                    '长度加权人口密度',
                    densityText(out),
                    densityText(cmpOut),
                    bothEval && outExp && cmpExp && typeof outExp.length_weighted_density === 'number' && typeof cmpExp.length_weighted_density === 'number'
                      ? `${fmtNum(cmpExp.length_weighted_density - outExp.length_weighted_density, 1)} 人/km²`
                      : '未评估',
                    '单位：人/km²；null 表示未评估',
                    outExp && outExp.length_weighted_density === null ? 'warn' : undefined,
                  )}
                  {metricBlock(
                    '走廊人口估计',
                    outExp?.corridor_population_est === null || outExp?.corridor_population_est === undefined ? `未评估（${exposureNullReason(out)}）` : `${fmtNum(outExp.corridor_population_est, 1)} 人`,
                    cmpOut ? (cmpExp?.corridor_population_est === null || cmpExp?.corridor_population_est === undefined ? `未评估（${exposureNullReason(cmpOut)}）` : `${fmtNum(cmpExp.corridor_population_est, 1)} 人`) : '未评估',
                    popDiffPct !== null ? signed(popDiffPct) : '未评估',
                    '暴露是人口代理指标，不是事故概率',
                    outExp && outExp.corridor_population_est === null ? 'warn' : undefined,
                  )}
                  {metricBlock(
                    'known_exposure（已知暴露）',
                    fmtNum(outExp?.known_exposure ?? null),
                    cmpOut ? fmtNum(cmpExp?.known_exposure ?? null) : '未评估',
                    bothEval && outExp && cmpExp && outExp.known_exposure !== null && cmpExp.known_exposure !== null
                      ? fmtNum(cmpExp.known_exposure - outExp.known_exposure, 2)
                      : '未评估',
                    '始终保留的已知部分',
                  )}
                  {metricBlock(
                    'unknown 走廊面积占比',
                    outExp ? fmtPct(outExp.unknown_corridor_area_fraction) : '—',
                    cmpOut ? fmtPct(cmpExp?.unknown_corridor_area_fraction) : '未评估',
                    bothEval && outExp && cmpExp ? `${fmtSignedRatio((cmpExp.unknown_corridor_area_fraction ?? 0) - (outExp.unknown_corridor_area_fraction ?? 0))} pp` : '未评估',
                    'unknown_corridor_area_fraction（D5：按完整走廊面积）',
                  )}
                  {metricBlock('unknown 长度占比', outExp ? fmtPct(outExp.unknown_length_fraction) : '—', cmpOut ? fmtPct(cmpExp?.unknown_length_fraction) : '未评估', bothEval && outExp && cmpExp ? `${fmtSignedRatio((cmpExp.unknown_length_fraction ?? 0) - (outExp.unknown_length_fraction ?? 0))} pp` : '未评估')}
                  {metricBlock('绕行率 detour_ratio', fmtNum(outExp?.detour_ratio, 3), cmpOut ? fmtNum(cmpExp?.detour_ratio, 3) : '未评估', '/')}
                  {metricBlock(
                    '暴露完整性 evaluated',
                    outExp?.evaluated ? '已评估' : '未评估',
                    cmpOut ? (cmpExp?.evaluated ? '已评估' : '未评估') : '未评估',
                    '/',
                    'evaluated=false 时完整暴露为 null，不显示 0',
                  )}
                  {metricBlock(
                    '模型状态',
                    <ModelStatusTag key="m" status={out.model_status} />,
                    cmpOut ? <ModelStatusTag key="c" status={cmpOut.model_status} /> : '未评估',
                    '/',
                  )}
                            </div>
            <details className="adv-details">
              <summary>高级检查（模型内 checks）</summary>
              <div className="checks-grid">
                <div>
                  <div className="small muted">主策略 {mainPolicy}</div>
                  <Checks checks={out.checks} />
                </div>
                {cmpOut ? (
                  <div>
                    <div className="small muted">对照 {comparePolicy}</div>
                    <Checks checks={cmpOut.checks} />
                  </div>
                ) : null}
              </div>
              <div className="hint">模型状态为 not_evaluated 时不把检查布尔值当作通过；仅模型内可行，不代表获准或实际适航。</div>
            </details>
            {conflictRoutes.length > 0 ? (
              <Notice tone="warn" title="障碍冲突告警（仅计数）">
                {conflictRoutes.map((r) => `${r.policy} 路径 ${r.checks.obstacle_conflicts} 处`).join('；')}。后端仅给出冲突计数、不提供冲突坐标，因此地图不标注位置（不把第一个路径点伪装成撞点）。
              </Notice>
            ) : null}
          </Panel>
        ) : null}

        {timeComposition ? (
          <Panel title="规划交付时间构成（不含排队）" icon={<IconClock size={15} />}>
            <div className="segbar" role="img" aria-label="规划交付时间构成：装载、去程、交接、返程、周转（不含排队）">
              {(
                [
                  ['装载', timeComposition.loading, 'seg-loading'],
                  ['去程', timeComposition.outF, 'seg-out'],
                  ['交接', timeComposition.handover, 'seg-handover'],
                  ['返程', timeComposition.retF ?? 0, 'seg-ret'],
                  ['周转', timeComposition.turnaround, 'seg-turn'],
                ] as const
              ).map(([label, v, cls]) => {
                if (v <= 0) return null;
                const pct = (v / timeComposition.total) * 100;
                return (
                  <span
                    key={label}
                    className={`segbar-seg ${cls}`}
                    style={{ width: `${pct}%` }}
                    title={`${label} ${fmtNum(v, 1)} s（${pct.toFixed(1)}%）`}
                  >
                    {pct > 12 ? `${label} ${fmtNum(v, 0)}s` : ''}
                  </span>
                );
              })}
            </div>
            <div className="segbar-legend small muted">
              <span><i className="dot seg-loading" />装载 {fmtNum(timeComposition.loading, 0)} s</span>
              <span><i className="dot seg-out" />去程 {fmtNum(timeComposition.outF, 0)} s</span>
              <span><i className="dot seg-handover" />交接 {fmtNum(timeComposition.handover, 0)} s</span>
              <span><i className="dot seg-ret" />返程 {timeComposition.retF === null ? '—' : `${fmtNum(timeComposition.retF, 0)} s`}</span>
              <span><i className="dot seg-turn" />周转 {fmtNum(timeComposition.turnaround, 0)} s</span>
            </div>
            <KV
              items={[
                ['规划交付（不含排队）', `${fmtNum(timeComposition.delivery, 1)} s`],
                ['单架次合计（装载+去+交接+返+周转）', `${fmtNum(timeComposition.total, 0)} s`],
                ['服务时间窗', timeComposition.slaLimit !== null ? `${fmtNum(timeComposition.slaLimit, 0)} s（冻结值）` : '后端默认 3600 s'],
                ['排队', '规划视图不含队列；排队/等待只在“任务回放”的仿真事件中产生'],
              ]}
            />
          </Panel>
        ) : null}
      </>
    );
  };

  // ------------------------------------------------------------ 右栏：任务回放
  const buildReplayRight = (): ReactNode => {
    const metrics = sim?.metrics ?? null;
    const notReleased = metrics?.not_released;
    return (
      <>
        <Panel
          title="仿真结果（任务集 + 当前方案）"
          icon={<IconActivity size={15} />}
          right={sim ? <StatusPill tone="done">同一任务集</StatusPill> : <StatusPill tone="idle">未仿真</StatusPill>}
        >
          {staleSim ? (
            <Notice tone="warn" title="已有仿真属于其他方案（已隔离）">
              该仿真绑定方案 {staleSim.solution_id.slice(0, 14)}…，与当前方案（{active?.solution_id.slice(0, 14) ?? '—'}…）不一致；不作为当前结果显示、不参与回放。请对当前方案重新“生成任务集并仿真”。
            </Notice>
          ) : null}
          {!sim ? (
            <EmptyState icon={<IconActivity size={16} />} hint="任务集与仿真基于当前冻结场景与当前方案；点击底部“生成任务集并仿真”。">
              尚未对当前方案仿真。
            </EmptyState>
          ) : (
            <>
              <StatGrid cols={2}>
                <Stat label="任务完成率" value={fmtPct(metrics?.completion_rate)} tone="primary" sub={`送达 ${metrics?.delivered} / 释放 ${metrics?.released}${notReleased !== undefined ? ` · 未释放 ${notReleased}` : ''}`} />
                <Stat label="准时率" value={fmtPct(metrics?.on_time_rate)} sub={`准时 ${metrics?.on_time} / 释放 ${metrics?.released} · 逾期 ${metrics?.overdue}`} />
                <Stat label="平均交付" value={fmtNum(metrics?.mean_delivery_s, 1)} unit="s" sub={`P90 ${fmtNum(metrics?.p90_delivery_s, 1)} s · 样本 ${metrics?.delivered_sample}`} />
                <Stat label="机队 / 队列" value={metrics?.total_drones} unit="架" sub={`峰值队列 ${metrics?.peak_queue} · 拒绝 ${metrics?.rejected} · 未完成 ${metrics?.unfinished}`} />
              </StatGrid>
              <KV
                items={[
                  ['local / flight 送达', `${metrics?.local_delivered} / ${metrics?.flight_delivered}`],
                  ['已释放 / 未释放', `${metrics?.released} / ${notReleased ?? '—（后端未提供）'}`],
                  ['同一任务集', <span key="ts" className="mono small">{state.taskSet?.task_set_id ?? sim.task_set_id} · hash {String(state.taskSet?.hash ?? '').slice(0, 12)}</span>],
                  ['仿真 run', <span key="r" className="mono small">{sim.runId ?? sim.result_id}</span>],
                ]}
              />
              {sim.warnings && sim.warnings.length > 0 ? (
                <Notice tone="warn" title="运行告警">
                  <ul className="tight">
                    {sim.warnings.map((w) => (
                      <li key={w}>{w}</li>
                    ))}
                  </ul>
                </Notice>
              ) : null}
            </>
          )}
        </Panel>

        <Panel title="事件回放说明" icon={<IconPlay size={15} />}>
          <div className="hint">
            回放完全由后端事件（{sim?.events.length ?? 0} 条）与后端三维路线派生：起飞/返程按已知航段时长在真实折线上插值（<strong>事件间位置插值，非实测遥测</strong>）。
            缺路线的航段停止空间动画并提示，不会退化为直线飞过建筑；local 任务只在屋面旁显示地面交接状态，不生成飞行器；拒单只显示失败事件，不参与送达时长平均。
          </div>
          {replay ? (
            <div className="small">
              无人机轨迹 {replay.tracks.length} 架 · 缺路线航段 {replay.missing.length} 段
              {missingActive.length > 0 ? <span className="tag tag-bad">当前 {missingActive[0].reason}</span> : null}
            </div>
          ) : null}
          <div className="small muted">倍速与暂停只改变回放时钟推进，不改变任何计算结果。</div>
        </Panel>

        {selectedTask ? (
          <Panel title={`任务详情：${selectedTask.task_id}`} icon={<IconList size={15} />} right={<button type="button" className="link-btn" onClick={() => actions.setSelection({ taskId: null, droneId: null })}>取消选择</button>}>
            <KV
              items={[
                ['状态 / 原因', <span key="s"><span className={`tag ${selectedTask.status === 'rejected' || selectedTask.status === 'unfinished' ? 'tag-bad' : selectedTask.status === 'overdue' ? 'tag-warn' : 'tag-neutral'}`}>{selectedTask.status}</span> {selectedTask.reason ?? '—'}</span>],
                ['服务模式', taskMode.get(selectedTask.task_id) ?? '未派生（无 assigned/takeoff/local_handover 事件）'],
                ['需求格', <span key="c" className="mono small">{selectedTask.cell_id}</span>],
                ['分配站点', selectedTask.assigned_site ? `${aliasOf(aliases, selectedTask.assigned_site)}（${selectedTask.assigned_site.slice(-10)}）` : '未分配'],
                ['无人机', selectedTask.drone_id ? <span key="d" className="mono small">{selectedTask.drone_id}</span> : '无（local/拒单不生成飞行器）'],
                ['释放 / 截止', `${fmtNum(selectedTask.release_s, 1)} s / ${fmtNum(selectedTask.due_s, 1)} s`],
              ]}
            />
            <SubSection title={`关联事件（${selectedTaskEvents.length}）`}>
              <ul className="event-list small mono">
                {selectedTaskEvents.map((e) => (
                  <li key={e.event_id}>
                    <button type="button" className="link-btn mono" onClick={() => { setTime(e.time_s); setPlaying(false); }}>
                      t={e.time_s.toFixed(1)}s
                    </button>{' '}
                    {e.type}
                    {e.drone_id ? ` · ${e.drone_id}` : ''}
                    {e.payload?.reason ? ` · reason=${String(e.payload.reason)}` : ''}
                    {e.payload?.service_mode ? ` · mode=${String(e.payload.service_mode)}` : ''}
                    {e.payload?.on_time !== undefined ? ` · on_time=${String(e.payload.on_time)}` : ''}
                  </li>
                ))}
              </ul>
            </SubSection>
            {scenario ? (
              <div className="hint">
                条件快照（冻结场景）：风速 {fmtTrim(scenario.weather_snapshot.wind_speed_mps)} m/s（机型上限 {scenario.aircraft_config.max_wind_mps}）、载重 {scenario.goods_config.mass_kg_assumed} kg（上限 {scenario.aircraft_config.max_payload_kg}）、服务时间窗 {scenario.planning_sla_s ?? 3600} s。
              </div>
            ) : null}
          </Panel>
        ) : (
          <Panel title="任务详情" icon={<IconList size={15} />}>
            <EmptyState icon={<IconList size={16} />} hint="点击左侧任务列表中的任意任务，会跳到对应事件时刻并高亮关联无人机（如有）。">
              未选择任务。
            </EmptyState>
          </Panel>
        )}
      </>
    );
  };

  const right = subTab === 'compare' ? buildCompareRight() : buildReplayRight();

  // 地图下方：路径比较时显示高度剖面（宽/中屏在地图下方；紧凑屏在“结果”视图内）
  const mapBottom =
    subTab === 'compare' && profileOption ? (
      <div className="profile-panel" aria-label="高度剖面">
        <div className="profile-head">
          <strong>高度剖面（真实起终竖直段）</strong>
          <span className="small muted">横轴：沿程距离 (m) · 纵轴：高程 (m NAP)；直接取后端 polyline_rd_nap 真实 z 值，不平滑</span>
        </div>
        <Chart option={profileOption} height={168} ariaLabel="选中 OD 的高度剖面图" />
      </div>
    ) : null;

  // 回放控制条（固定在地图底边）
  const replayBar =
    subTab === 'replay' && sim ? (
      <div className="replay-bar" role="group" aria-label="回放控制">
        <button type="button" className="btn-secondary sm" onClick={() => setPlaying((p) => !p)} aria-label={playing ? '暂停回放' : '播放回放'}>
          {playing ? <IconPause size={14} /> : <IconPlay size={14} />}
          {playing ? '暂停' : '播放'}
        </button>
        <button type="button" className="btn-secondary sm" onClick={() => { setTime(0); setPlaying(false); }}>
          <IconRewind size={14} />
          到起点
        </button>
        <select className="speed-select" value={speed} aria-label="回放倍速" onChange={(e) => setSpeed(Number(e.target.value))}>
          {[1, 10, 60, 240, 600].map((s) => (
            <option key={s} value={s}>
              ×{s}
            </option>
          ))}
        </select>
        <input
          type="range"
          className="time-slider"
          min={0}
          max={horizon}
          step={1}
          value={Math.min(time, horizon)}
          aria-label="回放时间轴"
          onChange={(e) => setTime(Number(e.target.value))}
        />
        <span className="time-readout mono small">
          t={time.toFixed(0)} s / {horizon} s
        </span>
      </div>
    ) : null;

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
  if (dirty.length > 0) {
    primary = (
      <div className="dock-actions">
        <button type="button" className="btn-primary" disabled title="草稿有未应用修改：先到站点布局应用参数并重建网络">
          生成任务集并仿真
        </button>
        <button type="button" className="btn-secondary" onClick={() => actions.setTab('B')}>
          去站点布局应用修改
          <IconArrowRight size={13} />
        </button>
        <span className="dock-hint">有 {dirty.length} 项未应用修改：任务与仿真必须基于冻结场景参数（先应用参数并重建网络）。</span>
      </div>
    );
  } else if (!active || !scenario) {
    primary = (
      <div className="dock-actions">
        <button type="button" className="btn-primary" disabled>
          <IconPlay size={15} />
          生成任务集并仿真
        </button>
        <span className="dock-hint">需要先在“站点布局”计算网络并求解三方案。</span>
      </div>
    );
  } else {
    primary = (
      <div className="dock-actions">
        <button type="button" className="btn-primary" disabled={Boolean(state.busy)} onClick={() => void actions.buildTasksAndSimulate()}>
          <IconPlay size={15} />
          生成任务集并仿真
        </button>
        <span className="dock-hint">
          基于冻结场景 {scenario.scenario_id} 与当前方案（{active.algorithm}）生成合成任务集，并仿真；{state.simulation ? '重新生成会替换现有任务集与仿真（停一站结果也过期）。' : '任务集规则与仿真参数来自冻结场景。'}
        </span>
        {busyCancel}
      </div>
    );
  }

  return {
    left,
    right,
    primary,
    rightLabel: '结果',
    mapRoutes: subTab === 'compare' ? compareRouteSpecs : replayRoutes,
    mapDrones: dronesForMap,
    mapCoverage: null as MapCoverage | null,
    mapOverlay: replayBar,
    mapBottom,
    mapReplayWarning: replayWarning,
    mapBottomReserve: mapBottom ? 190 : 0,
  };
}

function ModelStatusTag({ status }: { status: string }) {
  const label = status === 'feasible' ? '模型内可行（feasible）' : status === 'infeasible' ? '不可行（infeasible）' : '未评估（not_evaluated）';
  const tone = status === 'feasible' ? 'tag-primary' : status === 'infeasible' ? 'tag-bad' : 'tag-warn';
  return <span className={`tag ${tone}`}>{label}</span>;
}

function fmtSignedRatio(v: number): string {
  const pp = v * 100;
  return `${pp > 0 ? '+' : ''}${pp.toFixed(1)}`;
}

