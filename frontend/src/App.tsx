import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { AppProvider, useApp, useDirty } from './state/AppContext';
import {
  Drawer,
  EvidenceTag,
  MockBadge,
  SegTabs,
  StatusPill,
  type StatusTone,
} from './components/Common';
import { BrandMark, IconAlert, IconInfo, IconShield, IconX } from './components/Icons';
import { MapCanvas } from './components/MapCanvas';
import { useWorkbenchA } from './workbenches/WorkbenchA';
import { useWorkbenchB } from './workbenches/WorkbenchB';
import { useWorkbenchC } from './workbenches/WorkbenchC';
import { useWorkbenchD } from './workbenches/WorkbenchD';
import { APP_TITLE, ATTRIBUTIONS, DATA_IDENTITY, DATA_IDENTITY_NOTES, DATA_IDENTITY_SHORT, USE_MOCK } from './config';
import type { WorkbenchId } from './state/AppContext';

const TABS: Array<{ id: WorkbenchId; name: string }> = [
  { id: 'A', name: '城市与数据' },
  { id: 'B', name: '站点布局' },
  { id: 'C', name: '航线与任务' },
  { id: 'D', name: '压力测试与成果' },
];

type Tier = 'wide' | 'medium' | 'compact' | 'narrow';

function computeTier(): Tier {
  const w = typeof window === 'undefined' ? 1440 : window.innerWidth;
  if (w >= 1360) return 'wide';
  if (w >= 900) return 'medium';
  if (w >= 600) return 'compact';
  return 'narrow';
}

function useTier(): Tier {
  const [tier, setTier] = useState<Tier>(() => computeTier());
  useEffect(() => {
    const onResize = () => setTier(computeTier());
    window.addEventListener('resize', onResize);
    return () => window.removeEventListener('resize', onResize);
  }, []);
  return tier;
}

function subtitleFor(bbox: number[] | null | undefined, caseId: string | null): string {
  if (!bbox || bbox.length !== 4) return 'Delft 真实样区 · 规划工作台';
  const fmt = (v: number) => (v >= 1000 ? `${Math.round(v / 100) / 10} km` : `${Math.round(v)} m`);
  const area = ((bbox[2] - bbox[0]) * (bbox[3] - bbox[1])) / 1e6;
  return `Delft 真实样区 · ${fmt(bbox[2] - bbox[0])} × ${fmt(bbox[3] - bbox[1])}（${area} km²）${caseId ? ` · ${caseId}` : ''}`;
}

const EVIDENCE_ROWS: Array<{ item: string; status: string; note: string }> = [
  { item: '建筑轮廓、地面与屋面高程（NAP）', status: 'observed', note: '3DBAG CC BY 4.0；真实 LoD2.2 表面来自冻结 CityJSON 分页' },
  { item: '100 m 人口网格计数', status: 'observed', note: 'CBS vierkant100；缺失码保留原语义，不补 0' },
  { item: '源数据缺格 / 缺失码字段', status: 'unknown', note: '保留 null，面积与数量单独统计' },
  { item: '需求权重与订单', status: 'assumed', note: '合成需求：按人口代理 × 强度参数生成，不是真实订单' },
  { item: '航线长度、竖直段与飞行时间', status: 'derived', note: '由几何 + 机型参数计算（后端 routing 模块）' },
  { item: '人口暴露指标', status: 'derived', note: '人口代理（人/km²），不是事故率或放飞许可；unknown 走廊不评估完整暴露' },
  { item: '机型、物资、服务时间窗、风速档位', status: 'assumed', note: '教学参数，可调；不得改名为真实运营数据' },
  { item: '候选站点许可状态 permission_status', status: 'not_assessed', note: '始终 unknown；几何候选 ≠ 获准设施' },
  { item: '法定空域 / 真实净空 / 树木电线', status: 'not_assessed', note: '不在观测范围；不作自动放行判断' },
  { item: '事故率、死亡率、监管合格分', status: 'not_applicable', note: '本工具不输出' },
  { item: '三维表面光照与投影阴影', status: 'assumed', note: '固定示意光（按源面法线做克制明暗）+ 固定光向 footprint 投影阴影（落在统一参考面，非 DEM）；不是观测太阳/实时阴影' },
];

function tabTone(state: ReturnType<typeof useApp>['state'], id: WorkbenchId): { tone: StatusTone; text: string } | null {
  const busy = state.busyFlow;
  if (id === 'B') {
    if (busy === 'network' || busy === 'solutions') return { tone: 'running', text: '进行中' };
    if (state.flow.network.status === 'failed' || state.flow.solutions.status === 'failed') return { tone: 'failed', text: '失败' };
    if (state.network) return { tone: 'done', text: '已计算网络' };
    return null;
  }
  if (id === 'C') {
    if (busy === 'simulation') return { tone: 'running', text: '进行中' };
    if (state.flow.simulation.status === 'failed') return { tone: 'failed', text: '失败' };
    if (state.simulation) return { tone: 'done', text: '已仿真' };
    return null;
  }
  if (id === 'D') {
    if (busy === 'experiments' || busy === 'outage' || busy === 'benchmark' || busy === 'export') return { tone: 'running', text: '进行中' };
    if (state.experiments || state.benchmark) return { tone: 'done', text: '有结果' };
    return null;
  }
  return null;
}

function Shell() {
  const { state, actions } = useApp();
  const dirty = useDirty();
  const tier = useTier();
  const compact = tier === 'compact' || tier === 'narrow';
  const a = useWorkbenchA();
  const b = useWorkbenchB();
  const c = useWorkbenchC();
  const d = useWorkbenchD();
  const panels = state.activeTab === 'A' ? a : state.activeTab === 'B' ? b : state.activeTab === 'C' ? c : d;
  const mapPanels = state.activeTab === 'A' ? a : state.activeTab === 'B' ? b : state.activeTab === 'C' ? c : null;
  const rightScrollRef = useRef<HTMLDivElement | null>(null);
  const prevSolutionsStatus = useRef(state.flow.solutions.status);

  // 成功后聚焦结果标题（宽/中屏右栏；紧凑屏结果视图），不把用户留在表单末尾
  useEffect(() => {
    const prev = prevSolutionsStatus.current;
    prevSolutionsStatus.current = state.flow.solutions.status;
    if (prev === 'running' && state.flow.solutions.status === 'done') {
      window.setTimeout(() => {
        if (rightScrollRef.current) rightScrollRef.current.scrollTop = 0;
        const heading =
          document.querySelector<HTMLElement>('.slot-panel .panel-title') ??
          document.querySelector<HTMLElement>('.slot-right .panel-title') ??
          document.querySelector<HTMLElement>('.drawer .panel-title');
        heading?.focus?.();
      }, 60);
    }
  }, [state.flow.solutions.status]);

  const onTabKey = useCallback(
    (e: React.KeyboardEvent, idx: number) => {
      let next = -1;
      if (e.key === 'ArrowRight') next = (idx + 1) % TABS.length;
      else if (e.key === 'ArrowLeft') next = (idx - 1 + TABS.length) % TABS.length;
      else if (e.key === 'Home') next = 0;
      else if (e.key === 'End') next = TABS.length - 1;
      if (next >= 0) {
        e.preventDefault();
        actions.setTab(TABS[next].id);
        window.setTimeout(() => document.getElementById(`tab-${TABS[next].id}`)?.focus(), 0);
      }
    },
    [actions],
  );

  const busy = state.busy;
  const job = state.job;
  const progressPct = job && job.progress !== null && job.progress > 0 && job.progress < 1 ? Math.round(job.progress * 100) : null;
  const title = useMemo(
    () => subtitleFor(state.bundle?.bbox_rd, state.loadedCaseId),
    [state.bundle?.bbox_rd, state.loadedCaseId],
  );

  const mapEl = (
    <MapCanvas
      routes={mapPanels?.mapRoutes ?? []}
      drones={mapPanels?.mapDrones ?? []}
      coverage={mapPanels?.mapCoverage ?? null}
      bottomOverlay={mapPanels?.mapOverlay}
      replayWarning={mapPanels?.mapReplayWarning ?? null}
      bottomReserve={tier === 'wide' || tier === 'medium' ? mapPanels?.mapBottomReserve ?? 0 : 0}
    />
  );

  return (
    <div className={`app tier-${tier}`}>
      {/* 紧凑头部：品牌行 ≈52px + 四工作台行 40px + 数据身份条 28px */}
      <header className="app-header">
        <div className="brand-row">
          <div className="brand">
            <BrandMark size={28} />
            <div className="brand-text">
              <h1>{APP_TITLE}</h1>
              <span className="brand-sub">{title}</span>
            </div>
          </div>
          <span className="identity-chip" title={`数据身份：${DATA_IDENTITY}`}>
            <span className="identity-dot" aria-hidden="true" />
            数据身份：{DATA_IDENTITY}
          </span>
          <MockBadge />
          <span className="flex-1" />
          <span className="backend-chip" title={state.healthError ?? '本地后端连接与版本'}>
            <span className={`status-dot ${state.backend.kind === 'mock' ? 'warn' : state.health ? (state.health.database_ready ? 'ok' : 'warn') : 'warn'}`} aria-hidden="true" />
            {state.backend.kind === 'mock' ? 'MOCK' : '本地后端'}
            {state.health ? <span className="mono"> v{state.health.version}</span> : state.healthError ? ' · 不可用' : ' · 连接中'}
          </span>
          <button
            type="button"
            className="btn-secondary sm evidence-btn"
            onClick={() => actions.setDrawer('evidence')}
            aria-haspopup="dialog"
            title="打开证据与限制抽屉：数据身份、四点限制、来源许可、证据状态表"
          >
            <IconShield size={14} />
            <span className="evidence-btn-text">证据与限制</span>
          </button>
        </div>
        <nav className="tab-row" role="tablist" aria-label="工作台">
          {TABS.map((t, i) => {
            const st = tabTone(state, t.id);
            return (
              <button
                key={t.id}
                id={`tab-${t.id}`}
                type="button"
                role="tab"
                aria-selected={state.activeTab === t.id}
                aria-controls={`panel-${t.id}`}
                tabIndex={state.activeTab === t.id ? 0 : -1}
                className={`tab${state.activeTab === t.id ? ' active' : ''}`}
                onClick={() => actions.setTab(t.id)}
                onKeyDown={(e) => onTabKey(e, i)}
              >
                <span className="tab-key" aria-hidden="true">{t.id}</span>
                <span className="tab-name">{t.name}</span>
                {st ? <span className={`tab-state tone-${st.tone}`} aria-label={st.text} title={st.text} /> : null}
              </button>
            );
          })}
        </nav>
        <div className="identity-bar">
          <span className="identity-mini" title={DATA_IDENTITY_NOTES.join(' ')}>
            {DATA_IDENTITY_SHORT} · 不代表许可或适航
          </span>
          <span className="id-sep" aria-hidden="true" />
          <span className="snap-mini" title={state.scenario?.scenario_id}>
            场景：{state.scenario ? state.scenario.scenario_id : '未创建'}
            {state.snapshotOrigin === 'history' ? '（历史场景）' : ''}
          </span>
          {dirty.length > 0 ? (
            <span className="tag tag-warn dirty-mini" title={dirty.map((x) => `${x.label} ${x.from}→${x.to}`).join('；')}>
              有未应用修改 {dirty.length}
            </span>
          ) : null}
          <span className="flex-1" />
          {busy ? (
            <span className="busy-mini" role="status">
              <span className="spinner sm" aria-hidden="true" />
              <span className="busy-mini-text">
                {busy}
                {job?.stage ? ` · ${job.stage}` : ''}
                {progressPct !== null ? ` · ${progressPct}%` : ''}
              </span>
              <button type="button" className="link-btn" onClick={() => void actions.cancelJob()}>
                取消
              </button>
            </span>
          ) : state.notice ? (
            <span className="notice-mini" title={state.notice}>
              {state.notice}
            </span>
          ) : null}
        </div>
      </header>

      {state.error ? (
        <div className="error-banner" role="alert">
          <IconAlert size={16} />
          <div className="error-body">
            <div className="error-title">{state.error.title}</div>
            <div className="error-reason">{state.error.reason}</div>
            <div className="error-next">下一步：{state.error.next}</div>
            {state.error.detail ? (
              <details className="error-detail">
                <summary>展开原始错误（code={state.error.detail.code} · retryable={String(state.error.detail.retryable)}）</summary>
                <pre className="mono small">{JSON.stringify(state.error.detail, null, 2).slice(0, 3000)}</pre>
              </details>
            ) : null}
          </div>
          <button type="button" className="icon-btn" onClick={actions.dismissError} aria-label="关闭错误提示">
            <IconX size={16} />
          </button>
        </div>
      ) : null}

      <div className="app-body">
        {/* A/B/C 工作区：地图容器始终挂载（切工作台/切 D 不卸载 WebGL、不复位相机） */}
        <div className={`workspace tier-${tier} tab-${state.activeTab}${state.activeTab === 'D' ? ' is-hidden' : ''}`} id="panel-ABC">
          {compact ? (
            <>
              <div className="view-switch">
                <SegTabs
                  ariaLabel="紧凑视图切换"
                  value={state.compactView}
                  onChange={(v) => actions.setCompactView(v)}
                  items={[
                    { value: 'map', label: '地图' },
                    { value: 'params', label: '参数' },
                    { value: 'results', label: panels.rightLabel ?? '结果' },
                  ]}
                />
              </div>
              <div className="compact-body">
                <div className={`slot-center${state.compactView === 'map' ? '' : ' is-hidden'}`}>
                  <div className="map-card">{mapEl}</div>
                </div>
                {state.compactView === 'params' ? (
                  <div className="slot-panel" role="region" aria-label="参数">
                    <div className="slot-scroll">{panels.left}</div>
                  </div>
                ) : null}
                {state.compactView === 'results' ? (
                  <div className="slot-panel" role="region" aria-label="结果">
                    <div className="slot-scroll">
                      {panels.mapBottom}
                      {panels.right}
                    </div>
                  </div>
                ) : null}
              </div>
              <div className="bottom-bar">{panels.primary}</div>
            </>
          ) : (
            <>
              <aside className="slot-left" aria-label="参数与对象">
                <div className="slot-scroll">{panels.left}</div>
                <div className="action-dock">{panels.primary}</div>
              </aside>
              <section className="slot-center" aria-label="城市地图">
                <div className="map-card">{mapEl}</div>
                {panels.mapBottom}
              </section>
              {tier === 'wide' ? (
                <aside className="slot-right" aria-label="结果与详情">
                  <div className="slot-scroll" ref={rightScrollRef}>
                    {panels.right}
                  </div>
                </aside>
              ) : (
                <button
                  type="button"
                  className="fab-results"
                  onClick={() => actions.setDrawer('right')}
                  aria-haspopup="dialog"
                >
                  <IconInfo size={14} />
                  {panels.rightLabel ?? '结果'}
                </button>
              )}
            </>
          )}
        </div>

        {/* D 工作台：全宽面板（不占地图），但地图容器仍保持挂载 */}
        <div className={`d-host${state.activeTab === 'D' ? '' : ' is-hidden'}`} id="panel-D">
          <div className="d-layout">
            <aside className="d-nav" aria-label="压力测试与成果导航">
              {d.dNav}
            </aside>
            <section className="d-main" aria-label="压力测试与成果内容">
              <div className="d-scroll">{d.dMain}</div>
              <div className="d-dock">{d.dDock}</div>
            </section>
          </div>
        </div>
      </div>

      {/* 中屏右栏抽屉（900–1359） */}
      {tier === 'medium' && state.activeTab !== 'D' ? (
        <Drawer
          open={state.drawer === 'right'}
          title={panels.rightLabel ?? '结果'}
          onClose={() => actions.setDrawer(null)}
          width={400}
        >
          <div className="drawer-panels">{panels.right}</div>
        </Drawer>
      ) : null}

      {/* 证据与限制抽屉（全宽） */}
      <Drawer
        open={state.drawer === 'evidence'}
        title="证据与限制"
        onClose={() => actions.setDrawer(null)}
        width={560}
      >
        <section className="evidence-section">
          <h3>数据身份与四条限制</h3>
          <div className="notice notice-info">
            <div className="notice-title">数据身份：{DATA_IDENTITY}</div>
            <ul className="tight">
              {DATA_IDENTITY_NOTES.map((n) => (
                <li key={n}>{n}</li>
              ))}
            </ul>
          </div>
          <label className="check-line">
            <input type="checkbox" checked={state.evidenceMode} onChange={(e) => actions.setEvidenceMode(e.target.checked)} />
            <span>证据模式：在具体数值旁显示 observed / derived / assumed / unknown 标签（仅显示，不触发重算）</span>
          </label>
        </section>

        <section className="evidence-section">
          <h3>模型与求解器限制</h3>
          <ul className="tight small">
            <li>路径只在单一固定巡航平面（NAP 基准面，非 AGL、非许可线）内评估，不支持换层或任意升降。</li>
            <li>航线结论是“仅模型内可行”，不构成实际适航、空域许可、产权、承载力、消防或通行许可。</li>
            <li>候选与接收屋顶只满足所列几何与资格条件；permission_status 始终 unknown。</li>
            <li>unknown 人口区不当作 0 人口；含 unknown 走廊时完整暴露不评估（显示“未评估”与原因），上界代理单独列示。</li>
            <li>求解证明状态只认后端 solution_proof / optimality：启发式显示“启发式，未证最优”；限时可行、容差最优不称已证明最优。</li>
            <li>建设预算约束（成本）未实现：cost_assumed 未评估。</li>
            <li>三维显示为真实 LoD2.2 派生表面（或未构建显示资产时的“简化挤出”）；光照为固定示意光、落地投影为固定光向示意（非观测/实时阴影），落在统一参考面（非 DEM）；不补造窗户、道路、树木、停机坪。</li>
            <li>任务与订单为合成需求，不是真实订单；回放位置为事件间插值（非实测遥测），缺路线航段停止空间动画。</li>
          </ul>
        </section>

        <section className="evidence-section">
          <h3>来源与许可</h3>
          <ul className="tight small">
            {ATTRIBUTIONS.map((att) => (
              <li key={att.label}>
                <strong>{att.label}</strong>：{att.attribution}（
                <a href={att.url} target="_blank" rel="noreferrer">
                  {att.license}
                </a>
                ）{att.amazonOnly ? ' · 仅在 Amazon 验证模块显示' : ''}
              </li>
            ))}
          </ul>
          <div className="hint">地图底图：无在线瓦片。坐标为 RD New (EPSG:28992) + NAP 的局部米制（减去显示原点，高程比例 1）；对外地理导出由后端使用正式投影完成，前端不生成伪经纬度。</div>
        </section>

        <section className="evidence-section">
          <h3>证据状态对照表</h3>
          <div className="table-wrap">
            <table className="data dense">
              <thead>
                <tr>
                  <th>值 / 能力</th>
                  <th>证据状态</th>
                  <th>说明</th>
                </tr>
              </thead>
              <tbody>
                {EVIDENCE_ROWS.map((r) => (
                  <tr key={r.item}>
                    <td>{r.item}</td>
                    <td>
                      <EvidenceTag status={r.status} />
                    </td>
                    <td className="small muted">{r.note}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </section>

        <section className="evidence-section">
          <h3>当前运行状态</h3>
          <div className="evidence-status">
            <span>后端：{state.backend.kind === 'mock' ? 'MOCK' : 'HTTP /api/v1'}{state.health ? ` v${state.health.version}（${state.health.schema_version}）` : ''}</span>
            <span>显示资产：{state.display.status === 'ready' ? `真实 LoD2.2（${state.display.manifest?.render_version}）` : '简化挤出（未构建显示资产）'}</span>
            <span>筛选报告：{state.screening.status === 'ready' ? '已加载' : state.screening.status === 'missing' ? `不可用（${state.screening.message ?? '—'}）` : state.screening.status}</span>
            {USE_MOCK ? <StatusPill tone="warn">MOCK 数据 · 未接后端</StatusPill> : null}
          </div>
        </section>
      </Drawer>
    </div>
  );
}

export function App() {
  return (
    <AppProvider>
      <Shell />
    </AppProvider>
  );
}
