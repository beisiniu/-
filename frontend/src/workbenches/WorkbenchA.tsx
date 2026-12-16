import { useEffect, useMemo, useState } from 'react';
import { useApp } from '../state/AppContext';
import {
  CopyButton,
  EmptyState,
  EvidenceTag,
  KV,
  Notice,
  Panel,
  SegTabs,
  Stat,
  StatGrid,
  StatusPill,
  SubSection,
  TableWrap,
} from '../components/Common';
import {
  IconAlert,
  IconArrowRight,
  IconBuilding,
  IconDatabase,
  IconFile,
  IconGrid,
  IconInfo,
  IconPlay,
  IconRefresh,
  IconShield,
  IconTarget,
  IconUsers,
} from '../components/Icons';
import { USE_MOCK } from '../config';
import { polygonsOf, ringsBBox } from '../geo/geometry';
import { fmtBytes, normalizeFunnel, screeningPolygonsLocal, totalFunnelCount } from '../state/format';
import type { CaseSummary, DisplayBuildingMeta, ScreeningRejectedFace } from '../types/contract';
import { rejectedKeyOf } from '../components/MapCanvas';
import type { MapCoverage, WorkbenchPanels } from './types';

const caseMetaCache = new Map<string, { bbox?: number[]; product_year?: number | null }>();

function caseTitle(c: CaseSummary): string {
  const id = c.case_id;
  if (id.includes('500m')) return 'Delft 500 m';
  if (id.includes('1km')) return 'Delft 1 km';
  if (id.includes('2km')) return 'Delft 2 km';
  return id;
}

function caseBadge(c: CaseSummary): string | null {
  if (c.case_id.includes('500m')) return '默认';
  if (c.case_id.includes('1km') || c.case_id.includes('2km')) return '扩大案例';
  return null;
}

function fmtEdge(m: number): string {
  return m >= 1000 ? `${(m / 1000).toFixed(m % 1000 === 0 ? 0 : 1)} km` : `${Math.round(m)} m`;
}

function groupOfSource(m: { attribution: string; source_id: string; url: string }): '3dbag' | 'cbs' | 'openmeteo' | 'other' {
  const t = `${m.attribution} ${m.source_id} ${m.url}`.toLowerCase();
  if (t.includes('3dbag') || t.includes('cityjson') || t.includes('tudelft3d')) return '3dbag';
  if (t.includes('cbs') || t.includes('vierkant') || t.includes('pdok')) return 'cbs';
  if (t.includes('open-meteo') || t.includes('openmeteo') || t.includes('weather') || t.includes('era5')) return 'openmeteo';
  return 'other';
}

const QUALITY_LABEL: Record<string, string> = {
  all: '全部',
  flagged: '有质量标记',
  missing_height: '缺高度',
  degraded: '模型降级',
};

export function useWorkbenchA(): WorkbenchPanels {
  const { state, actions } = useApp();
  const [caseMeta, setCaseMeta] = useState<Record<string, { bbox?: number[]; product_year?: number | null }>>(() =>
    Object.fromEntries(caseMetaCache.entries()),
  );
  const [showAllSources, setShowAllSources] = useState(false);
  const [showAllRejected, setShowAllRejected] = useState(false);

  const urbanCases = useMemo(() => {
    const rank = (id: string) => (id.includes('500m') ? 0 : id.includes('1km') ? 1 : id.includes('2km') ? 2 : 9);
    return state.cases.filter((c) => c.capabilities.includes('urban_routing')).sort((a, b) => rank(a.case_id) - rank(b.case_id));
  }, [state.cases]);

  // 为未加载的案例读取 manifest 图层以取得真实 bbox / 年份（一次会话缓存）
  useEffect(() => {
    let cancelled = false;
    const pending = urbanCases.filter((c) => c.case_id !== state.loadedCaseId && !caseMetaCache.has(c.case_id));
    if (pending.length === 0) return;
    void (async () => {
      for (const c of pending) {
        try {
          const text = await state.backend.getLayerText(c.case_id, 'manifest');
          const m = JSON.parse(text) as { bbox_rd?: number[]; product_year?: number | null };
          caseMetaCache.set(c.case_id, { bbox: Array.isArray(m.bbox_rd) ? m.bbox_rd : undefined, product_year: m.product_year ?? null });
        } catch {
          caseMetaCache.set(c.case_id, {});
        }
      }
      if (!cancelled) setCaseMeta(Object.fromEntries(caseMetaCache.entries()));
    })();
    return () => {
      cancelled = true;
    };
  }, [state.backend, state.loadedCaseId, urbanCases]);

  const bundle = state.bundle;
  const manifest = state.manifest;
  const loaded = Boolean(bundle && state.loadedCaseId);

  const bbox = useMemo<number[] | null>(() => {
    const b = manifest?.bbox_rd ?? bundle?.bbox_rd;
    return Array.isArray(b) && b.length === 4 ? b : null;
  }, [bundle, manifest]);

  const extent = bbox ? { dx: bbox[2] - bbox[0], dy: bbox[3] - bbox[1], areaKm2: ((bbox[2] - bbox[0]) * (bbox[3] - bbox[1])) / 1e6 } : null;

  const q = bundle?.quality_summary ?? null;
  const unknownCells = useMemo(() => state.cells.filter((c) => c.population_count === null), [state.cells]);

  // 模型模式（来自显示 manifest 或降级说明）
  const modelSummary = useMemo(() => {
    const d = state.display;
    if (d.status === 'ready' && d.manifest) {
      const modes = d.manifest.render_modes ?? {};
      const parts = Object.entries(modes).map(([k, v]) => `${k} ${v}`);
      const c = d.manifest.counts ?? {};
      const degraded = (c.degraded_buildings ?? 0) + (c.missing_height_buildings ?? 0);
      return {
        label: `真实 LoD2.2（${d.manifest.render_version}）`,
        detail: `${parts.length > 0 ? parts.join(' · ') : 'render_modes 未提供'}${degraded > 0 ? ` · 降级/缺高 ${degraded} 栋` : ''}${c.failed_faces ? ` · 失败面 ${c.failed_faces}` : ''}`,
        tone: degraded > 0 ? ('warn' as const) : ('ok' as const),
      };
    }
    return {
      label: '简化挤出（未构建显示资产）',
      detail: d.notice ?? d.error ?? '显示资产不可用',
      tone: 'warn' as const,
    };
  }, [state.display]);

  const surfaceMetaByBuilding = useMemo(() => {
    const out: Record<string, { render_mode: string | null; source_lod: string | null; roof_ids: string[] }> = {};
    const tiles = state.display.tiles;
    for (const tileId of state.display.tileOrder) {
      const tile = tiles[tileId];
      if (!tile) continue;
      for (const m of (tile.buildings ?? []) as DisplayBuildingMeta[]) {
        if (!m?.building_id || out[m.building_id]) continue;
        out[m.building_id] = {
          render_mode: m.render_mode ?? null,
          source_lod: m.source_lod ?? null,
          roof_ids: Array.isArray(m.roof_ids) ? m.roof_ids : [],
        };
      }
    }
    return out;
  }, [state.display.tileOrder, state.display.tiles]);

  const selectedBuilding = useMemo(
    () => state.buildings.find((b) => b.building_id === state.selection.buildingId) ?? null,
    [state.buildings, state.selection.buildingId],
  );
  const selectedCell = useMemo(
    () => state.cells.find((c) => c.cell_id === state.selection.cellId) ?? null,
    [state.cells, state.selection.cellId],
  );
  const candidateForBuilding = useMemo(
    () => (state.network?.candidates ?? state.sites).find((s) => s.building_id === state.selection.buildingId) ?? null,
    [state.network, state.selection.buildingId, state.sites],
  );
  const rejectedFaces = state.screening.data?.rejected_faces ?? [];
  const selectedRejected = useMemo(() => {
    const key = state.selection.rejectedKey;
    if (!key) return null;
    return rejectedFaces.find((f, i) => rejectedKeyOf(f.building_id, f.roof_id, i) === key) ?? null;
  }, [rejectedFaces, state.selection.rejectedKey]);
  const rejectedForBuilding = useMemo(
    () =>
      state.selection.buildingId
        ? rejectedFaces
            .map((f, i) => ({ f, key: rejectedKeyOf(f.building_id, f.roof_id, i) }))
            .filter((x) => x.f.building_id === state.selection.buildingId)
        : [],
    [rejectedFaces, state.selection.buildingId],
  );

  const funnelSteps = useMemo(() => normalizeFunnel(state.screening.data?.funnel), [state.screening.data]);
  const reasonCounts = state.screening.data?.reason_counts ?? {};
  const softWarnings = state.screening.data?.soft_warning_counts ?? {};
  const rejectedBuildings = state.screening.data?.rejected_buildings ?? [];

  const locateRejected = (face: ScreeningRejectedFace, key: string, index: number) => {
    actions.setSelection({
      rejectedKey: key,
      buildingId: face.building_id,
      roofId: face.roof_id ?? null,
      cellId: null,
      siteId: null,
      edgeKey: null,
      taskId: null,
      droneId: null,
    });
    const ox = state.origin[0];
    const oy = state.origin[1];
    const polys = screeningPolygonsLocal(face.polygon_xy_rd, 0, ox, oy);
    let bb: [number, number, number, number] | null = null;
    for (const rings of polys) {
      const [a, b, c, d] = ringsBBox(rings);
      if (!Number.isFinite(a)) continue;
      bb = bb ? [Math.min(bb[0], a), Math.min(bb[1], b), Math.max(bb[2], c), Math.max(bb[3], d)] : [a, b, c, d];
    }
    if (bb) actions.focusOnBBox(bb, `被拒屋面 ${index + 1}`);
  };

  const focusBuilding = (buildingId: string) => {
    const b = state.buildings.find((x) => x.building_id === buildingId);
    if (!b) return;
    let bb: [number, number, number, number] | null = null;
    for (const poly of polygonsOf(b.footprint_rd)) {
      const [a, c, d, e] = ringsBBox(poly);
      if (!Number.isFinite(a)) continue;
      bb = bb ? [Math.min(bb[0], a - state.origin[0]), Math.min(bb[1], c - state.origin[1]), Math.max(bb[2], d - state.origin[0]), Math.max(bb[3], e - state.origin[1])] : [a - state.origin[0], c - state.origin[1], d - state.origin[0], e - state.origin[1]];
    }
    if (bb) actions.focusOnBBox(bb, buildingId);
  };

  // 来源分组
  const sourceGroups = useMemo(() => {
    const groups: Record<'3dbag' | 'cbs' | 'openmeteo' | 'other', typeof state.manifest extends null ? never[] : Array<{ source_id: string; attribution: string; license_id: string; license_url: string; product_year: number | null; sha256: string; bytes: number; url: string; notes: string | null }>> = {
      '3dbag': [],
      cbs: [],
      openmeteo: [],
      other: [],
    };
    for (const m of bundle?.source_manifests ?? []) {
      groups[groupOfSource(m)].push(m);
    }
    return groups;
  }, [bundle]);

  const allSources = bundle?.source_manifests ?? [];

  // ------------------------------------------------------------ 左栏
  const left = (
    <>
      <Panel title="案例选择" icon={<IconDatabase size={15} />} right={<span className="muted small">城市样区</span>}>
        <div className="case-list" role="radiogroup" aria-label="内置城市案例">
          {urbanCases.map((c) => {
            const active = state.loadedCaseId === c.case_id || (!state.loadedCaseId && state.caseChoice === c.case_id);
            const meta = c.case_id === state.loadedCaseId ? { bbox: bbox ?? undefined, product_year: manifest?.product_year ?? null } : caseMeta[c.case_id];
            const ext = meta?.bbox ? { dx: meta.bbox[2] - meta.bbox[0], dy: meta.bbox[3] - meta.bbox[1], areaKm2: ((meta.bbox[2] - meta.bbox[0]) * (meta.bbox[3] - meta.bbox[1])) / 1e6 } : null;
            return (
              <button
                key={c.case_id}
                type="button"
                role="radio"
                aria-checked={active}
                className={`case-card${active ? ' active' : ''}`}
                disabled={Boolean(state.busy)}
                onClick={() => actions.selectCase(c.case_id)}
              >
                <span className="case-card-top">
                  <strong>{caseTitle(c)}</strong>
                  {caseBadge(c) ? <span className={`tag ${caseBadge(c) === '默认' ? 'tag-primary' : 'tag-warn'}`}>{caseBadge(c)}</span> : null}
                </span>
                <span className="case-card-meta">
                  {ext ? `边长 ${fmtEdge(ext.dx)} × ${fmtEdge(ext.dy)} · ${ext.areaKm2} km²` : '边长/面积读取中…'}
                </span>
                <span className="case-card-meta">
                  建筑 {c.quality_summary.building_count} · 需求格 {c.quality_summary.demand_cell_count} · 年份 {meta?.product_year ?? '—'}
                </span>
              </button>
            );
          })}
          {urbanCases.length === 0 ? <EmptyState>后端未返回可用的 Delft 城市案例。请确认本地后端已启动。</EmptyState> : null}
        </div>
        <div className="hint">500 m 为默认样区；1 km / 2 km 为扩大案例（建筑与需求格更多，加载与显示瓦片更重）。Amazon 仅用于 D 工作台独立校验，不进入城市地图选择。</div>
        {state.healthError ? <Notice tone="bad" title="后端不可用">{state.healthError}</Notice> : null}
      </Panel>

      {loaded && bundle && q ? (
        <>
          <Panel title="数据摘要" icon={<IconGrid size={15} />} right={<StatusPill tone={state.snapshotOrigin === 'history' ? 'history' : 'done'}>{state.snapshotOrigin === 'history' ? '历史场景' : '已加载'}</StatusPill>}>
            <StatGrid cols={2}>
              <Stat label="有效建筑" value={state.buildings.length} unit="栋" sub="3DBAG LoD2.2 源" />
              <Stat label="需求格" value={state.cells.length} unit="格" sub={`CBS 100 m · ${state.cells[0]?.year ?? '—'}`} />
              <Stat
                label="unknown 人口格"
                value={unknownCells.length}
                unit="格"
                tone={unknownCells.length > 0 ? 'warn' : 'default'}
                sub={`占 ${state.cells.length > 0 ? ((unknownCells.length / state.cells.length) * 100).toFixed(1) : '—'}% · 保留 null 未补 0`}
              />
              <Stat
                label="缺高度建筑"
                value={q.missing_height_count}
                unit="栋"
                tone={q.missing_height_count > 0 ? 'warn' : 'default'}
                sub={`拒绝建筑 ${q.rejected_building_count} 栋`}
              />
            </StatGrid>
            <KV
              items={[
                ['真实边长 / 面积', extent ? `${fmtEdge(extent.dx)} × ${fmtEdge(extent.dy)} · ${extent.areaKm2} km²` : '—'],
                ['数据年份', `${manifest?.product_year ?? '—'}（建筑源）· ${state.cells[0]?.year ?? '—'}（人口网格）`],
                ['模型模式', <span key="m" className={`model-mode tone-${modelSummary.tone}`}>{modelSummary.label}</span>],
                ['案例 ID', <span key="id" className="mono">{bundle.case_id}</span>],
                ['schema / hash', <span key="h" className="mono small">{bundle.schema_version} · {String(bundle.bundle_hash).slice(0, 12)}…</span>],
              ]}
            />
          </Panel>

          <Panel title="质量筛选" icon={<IconShield size={15} />}>
            <SegTabs
              ariaLabel="质量筛选"
              value={state.aQualityFilter}
              onChange={(v) => actions.setAQualityFilter(v)}
              items={[
                { value: 'all', label: '全部' },
                { value: 'flagged', label: '质量标记' },
                { value: 'missing_height', label: '缺高度' },
                { value: 'degraded', label: '模型降级' },
              ]}
            />
            <div className="hint">
              {state.aQualityFilter === 'all'
                ? '不筛选：显示全部建筑。点击建筑查看屋面、源 LoD 与候选资格。'
                : `筛选“${QUALITY_LABEL[state.aQualityFilter]}”：地图上以琥珀色边线高亮命中建筑（仅显示操作，不触发重算）。未构建显示资产时“模型降级”= 缺高度或有质量标记。`}
            </div>
          </Panel>

          <Panel title="数据操作（名称与真实行为一致）" icon={<IconRefresh size={15} />}>
            <div className="btn-row">
              <button type="button" className="btn-secondary" disabled={Boolean(state.busy)} onClick={() => void actions.readLocalCache()}>
                读取本地缓存（不联网）
              </button>
              <button type="button" className="btn-secondary" disabled={Boolean(state.busy)} onClick={() => void actions.reloadLayers()}>
                重新登记图层
              </button>
              <button
                type="button"
                className="btn-secondary"
                disabled
                title="联网刷新需要后端显式代理；本前端不提供代理，也不下载远端数据。"
              >
                联网刷新（未启用：需后端显式代理）
              </button>
            </div>
            <div className="hint">
              “读取本地缓存”只提交 refresh=false 的准备作业（复用已冻结案例包 / 本地缓存，不联网）；“重新登记图层”重新读取 GET /cases/…/layers。后端只有在 refresh=true 且提供显式代理时才联网下载，前端不提供代理，因此这里不提供会联网的按钮。
            </div>
            {USE_MOCK ? <Notice tone="warn" title="MOCK 模式">当前使用 src/mocks，不接真实后端。</Notice> : null}
          </Panel>
        </>
      ) : (
        <Panel title="开始" icon={<IconInfo size={15} />}>
          <EmptyState icon={<IconDatabase size={16} />} hint="默认加载 Delft 500 m（0.25 km²）；1 km / 2 km 为扩大案例。">
            点击底部“加载内置案例”读取真实建筑、人口网格与天气。
          </EmptyState>
        </Panel>
      )}
    </>
  );

  // ------------------------------------------------------------ 右栏
  let right: React.ReactNode;
  if (selectedBuilding && !state.selection.rejectedKey) {
    const meta = surfaceMetaByBuilding[selectedBuilding.building_id] ?? null;
    const roof = selectedBuilding.roof_max_nap_m;
    const ground = selectedBuilding.ground_nap_m;
    const derived = roof !== null && ground !== null ? roof - ground : null;
    const renderMode = meta?.render_mode ?? null;
    const roofIds = meta?.roof_ids ?? [];
    const hasSurface = state.display.status === 'ready' && (renderMode !== null || roofIds.length > 0);
    right = (
      <Panel
        title="建筑详情"
        icon={<IconBuilding size={15} />}
        right={
          <button type="button" className="link-btn" onClick={() => actions.setSelection({ buildingId: null, roofId: null, rejectedKey: null })}>
            返回质量摘要
          </button>
        }
      >
        <div className="detail-title">
          <strong>建筑 {selectedBuilding.building_id.slice(-12)}</strong>
          <CopyButton text={selectedBuilding.building_id} label="复制完整 ID" />
        </div>
        <KV
          items={[
            ['完整 building_id', <span key="id" className="mono small break">{selectedBuilding.building_id}</span>],
            ['源要素 ID', <span key="fid" className="mono small break">{selectedBuilding.source_feature_id}</span>],
            ['源年份', selectedBuilding.source_year ?? '—'],
            ['源 LoD', hasSurface ? `${meta?.source_lod ?? '—'}（显示瓦片）` : state.display.status === 'ready' ? '加载中 / 未提供' : '未构建显示资产（简化挤出）'],
            ['渲染模式', renderMode ?? (state.display.status === 'ready' ? '—' : 'extruded_footprint（前端降级）')],
            [
              '屋面最高 NAP',
              roof === null ? '缺失（null，不能当 0）' : `${roof.toFixed(2)} m NAP`,
              state.evidenceMode ? <EvidenceTag key="e" status="observed" /> : null,
            ],
            [
              '地面 NAP',
              ground === null ? '缺失（null）' : `${ground.toFixed(2)} m NAP`,
              state.evidenceMode ? <EvidenceTag key="e" status="observed" /> : null,
            ],
            [
              '派生高度（屋面−地面）',
              derived === null ? '不可派生（缺地面或屋面）' : `${derived.toFixed(2)} m`,
              state.evidenceMode ? <EvidenceTag key="d" status="derived" note="仅当两端高程都有效" /> : null,
            ],
            ['质量标记', selectedBuilding.quality_flags.length === 0 ? '无（未见硬拒绝标记）' : selectedBuilding.quality_flags.join(', ')],
            ['许可状态', '未评估（permission_status = unknown；几何候选 ≠ 获准设施）'],
            [
              '对应表面',
              hasSurface ? (
                roofIds.length > 0 ? (
                  <span key="r" className="mono small">{roofIds.length} 个屋面 roof_id：{roofIds.slice(0, 3).map((x) => x.slice(-14)).join('、')}{roofIds.length > 3 ? '…' : ''}</span>
                ) : (
                  '该楼无正式 roof_id（可能未通过几何筛选）'
                )
              ) : (
                '简化挤出无真实屋面/墙面映射'
              ),
            ],
          ]}
        />
        <div className="btn-row">
          <button type="button" className="btn-secondary sm" onClick={() => focusBuilding(selectedBuilding.building_id)}>
            <IconTarget size={13} />
            定位此建筑
          </button>
          <button type="button" className="btn-secondary sm" onClick={() => actions.setDrawer('evidence')}>
            <IconInfo size={13} />
            证据与限制
          </button>
        </div>

        <SubSection title="候选资格">
          {candidateForBuilding ? (
            <>
              <Notice tone="info" title="几何候选（许可仍未评估）">
                该屋面通过所列几何条件，进入候选集合；permission_status 仍为 unknown，不代表产权、承载力、消防、通行或运营许可。
              </Notice>
              <KV
                items={[
                  ['site_id', <span key="s" className="mono small break">{candidateForBuilding.site_id}</span>],
                  ['屋面高程', `${candidateForBuilding.roof_nap_m.toFixed(2)} m NAP`],
                  ['可用几何面积', typeof candidateForBuilding.usable_area_m2 === 'number' ? `${candidateForBuilding.usable_area_m2.toFixed(1)} m²（几何，不是承载力）` : '未评估'],
                  ['筛选状态', candidateForBuilding.geometry_screen_status],
                ]}
              />
              <button
                type="button"
                className="btn-secondary sm"
                onClick={() => {
                  actions.setSelection({ siteId: candidateForBuilding.site_id });
                  actions.setTab('B');
                }}
              >
                在站点布局查看此候选
                <IconArrowRight size={13} />
              </button>
            </>
          ) : state.network ? (
            <div className="hint">该建筑不在当前网络结果的候选集合中（候选受 candidate_cap 分层上限或资格规则影响）。逐面拒绝原因见下方“被拒屋面”。</div>
          ) : (
            <div className="hint">尚未计算网络：候选资格在 B 工作台“计算网络”后确定（同一资格函数同时用于候选池与接收池）。</div>
          )}
        </SubSection>

        {rejectedForBuilding.length > 0 ? (
          <SubSection title={`被拒屋面（${rejectedForBuilding.length}）`}>
            <div className="reject-list">
              {rejectedForBuilding.map(({ f, key }, i) => (
                <button key={key} type="button" className={`reject-row${state.selection.rejectedKey === key ? ' selected' : ''}`} onClick={() => locateRejected(f, key, i)}>
                  <span className="mono small">{f.roof_id ? f.roof_id.slice(-16) : `屋面 #${i + 1}`}</span>
                  <span className="tag tag-bad">{f.reasons.join(', ') || '未列出原因'}</span>
                </button>
              ))}
            </div>
          </SubSection>
        ) : null}

        {state.evidenceMode ? (
          <div className="hint">
            证据模式：屋面/地面高程来自 3DBAG（observed）；派生高度为 derived；候选资格/拒绝原因来自后端筛选（derived）；许可能力为 not_assessed。
          </div>
        ) : null}
      </Panel>
    );
  } else if (selectedRejected && state.selection.rejectedKey) {
    const idx = rejectedFaces.findIndex((f, i) => rejectedKeyOf(f.building_id, f.roof_id, i) === state.selection.rejectedKey);
    const key = state.selection.rejectedKey ?? '';
    right = (
      <Panel
        title="被拒屋面"
        icon={<IconAlert size={15} />}
        right={
          <button type="button" className="link-btn" onClick={() => actions.setSelection({ rejectedKey: null, buildingId: null, roofId: null })}>
            返回质量摘要
          </button>
        }
      >
        <Notice tone="bad" title="未进入候选/接收池">
          原因来自场景筛选报告（screening.rejected_faces）；高亮多边形直接取自 polygon_xy_rd，不是视觉估计。
        </Notice>
        <KV
          items={[
            ['roof_id', <span key="r" className="mono small break">{selectedRejected.roof_id ?? '（无正式 roof_id）'}</span>],
            ['building_id', <span key="b" className="mono small break">{selectedRejected.building_id}</span>],
            ['拒绝原因', <span key="rs">{selectedRejected.reasons.join(', ') || '未列出'}</span>],
            ['屋面高程', typeof selectedRejected.roof_nap_m === 'number' ? `${selectedRejected.roof_nap_m.toFixed(2)} m NAP` : '—'],
            ['倾角', typeof selectedRejected.tilt_deg === 'number' ? `${selectedRejected.tilt_deg.toFixed(1)}°` : '—'],
            ['面积', typeof selectedRejected.area_m2 === 'number' ? `${selectedRejected.area_m2.toFixed(1)} m²` : '—'],
          ]}
        />
        <div className="btn-row">
          <button type="button" className="btn-secondary sm" onClick={() => locateRejected(selectedRejected, key, idx)}>
            <IconTarget size={13} />
            在地图上定位
          </button>
          <button
            type="button"
            className="btn-secondary sm"
            onClick={() => actions.setSelection({ buildingId: selectedRejected.building_id, roofId: null, rejectedKey: null })}
          >
            <IconBuilding size={13} />
            查看所属建筑
          </button>
        </div>
      </Panel>
    );
  } else if (selectedCell) {
    const uncovered = (state.solutions[state.activeAlgorithm]?.uncovered_cells ?? []).find((u) => u.cell_id === selectedCell.cell_id);
    right = (
      <Panel
        title="需求格详情（100 m 人口网格）"
        icon={<IconUsers size={15} />}
        right={
          <button type="button" className="link-btn" onClick={() => actions.setSelection({ cellId: null })}>
            返回质量摘要
          </button>
        }
      >
        <KV
          items={[
            ['cell_id', <span key="c" className="mono small">{selectedCell.cell_id}</span>],
            ['年份', selectedCell.year],
            [
              '人口计数',
              selectedCell.population_count === null ? 'unknown（null，未补 0）' : `${selectedCell.population_count} 人`,
              state.evidenceMode ? <EvidenceTag key="e" status="observed" /> : null,
            ],
            [
              '住宅计数',
              selectedCell.housing_count === null ? 'unknown（null）' : `${selectedCell.housing_count} 户`,
              state.evidenceMode ? <EvidenceTag key="e" status="observed" /> : null,
            ],
            ['unknown 字段', selectedCell.unknown_fields.length === 0 ? '无' : selectedCell.unknown_fields.join(', ')],
            ['clip_fraction（裁剪比例）', selectedCell.clip_fraction, state.evidenceMode ? <EvidenceTag key="d" status="derived" note="与样区 bbox 的交集面积比" /> : null],
            ['demand_weight（需求权重）', selectedCell.demand_weight, state.evidenceMode ? <EvidenceTag key="a" status="assumed" note="合成需求权重，不是订单" /> : null],
            ['接收屋顶', selectedCell.receiver_id ? <span key="r" className="mono small">{selectedCell.receiver_id}</span> : '未匹配（NO_RECEIVER）'],
            ...(uncovered
              ? ([
                  ['当前方案未覆盖原因', <span key="u"><span className="tag tag-bad">{String(uncovered.reason)}</span> {uncovered.detail ?? ''}</span>],
                ] as Array<[React.ReactNode, React.ReactNode]>)
              : []),
          ]}
        />
        {state.evidenceMode ? <div className="hint">人口是公开统计网格计数（observed），不是订单；需求由模型合成（assumed）。</div> : null}
      </Panel>
    );
  } else {
    // 默认：整体质量摘要 + 筛选漏斗 + 来源
    const funnelTotal = totalFunnelCount(funnelSteps);
    right = (
      <>
        <Panel title="整体质量摘要" icon={<IconShield size={15} />}>
          {loaded && q ? (
            <>
              <StatGrid cols={2}>
                <Stat label="有效建筑" value={state.buildings.length} unit="栋" />
                <Stat label="需求格" value={state.cells.length} unit="格" />
                <Stat label="unknown 人口格" value={unknownCells.length} unit="格" tone={unknownCells.length > 0 ? 'warn' : 'default'} sub="不计入权重分母" />
                <Stat label="缺高度建筑" value={q.missing_height_count} unit="栋" tone={q.missing_height_count > 0 ? 'warn' : 'default'} />
              </StatGrid>
              <KV
                items={[
                  ['模型模式', <span key="m" className={`model-mode tone-${modelSummary.tone}`}>{modelSummary.label}</span>],
                  ['模型明细', modelSummary.detail],
                  ['拒绝建筑 / 重复要素', `${q.rejected_building_count} / ${q.duplicate_feature_count}`],
                  ['数据身份', String(manifest?.data_identity ?? '真实城市数据 + 合成需求')],
                ]}
              />
              {state.display.notice && state.display.status !== 'ready' ? <Notice tone="warn" title="模型降级说明">{state.display.notice}</Notice> : null}
              <div className="hint">点击地图上的建筑或需求格查看详情；切换左侧“质量筛选”可高亮问题楼栋（仅显示操作）。</div>
            </>
          ) : (
            <EmptyState icon={<IconBuilding size={16} />} hint="加载后显示真实建筑数、需求格、unknown 比例与模型模式。">
              尚未加载案例。
            </EmptyState>
          )}
        </Panel>

        <Panel title="屋面筛选漏斗" icon={<IconGrid size={15} />} right={<StatusPill tone={state.screening.status === 'ready' ? 'done' : state.screening.status === 'loading' ? 'running' : state.screening.status === 'error' ? 'failed' : 'idle'}>{state.screening.status === 'ready' ? '真实数量' : state.screening.status === 'missing' ? '无报告' : state.screening.status === 'loading' ? '读取中' : state.screening.status === 'error' ? '读取失败' : '未开始'}</StatusPill>}>
          {state.screening.status === 'ready' ? (
            <>
              <ol className="funnel">
                {funnelSteps.map((st, i) => {
                  const prev = i > 0 ? funnelSteps[i - 1].count : null;
                  const excluded = prev !== null && st.count !== null ? prev - st.count : null;
                  return (
                    <li key={st.stage} className="funnel-step">
                      <span className="funnel-idx">{i + 1}</span>
                      <span className="funnel-label">
                        {st.label}
                        <span className="mono small muted"> {st.stage}</span>
                      </span>
                      <span className="funnel-count">{st.count ?? '—'}</span>
                      <span className="funnel-excl">{excluded !== null ? (excluded > 0 ? `−${excluded}` : '0') : ''}</span>
                    </li>
                  );
                })}
                {funnelSteps.length === 0 ? <li className="muted small">筛选报告未提供可识别的 funnel 步骤（原始字段见下方原因计数）。</li> : null}
              </ol>
              {funnelTotal !== null ? <div className="hint">漏斗每一步计数来自 GET /scenarios/{"{id}"}/screening（D2：semantic_roof_faces → geometric_passed → qualified → one_per_building → stratified_candidates）；右侧“−N”为相对上一步的排除数量。</div> : null}
              {Object.keys(reasonCounts).length > 0 ? (
                <div className="tag-row">
                  <span className="muted small">原因计数：</span>
                  {Object.entries(reasonCounts).map(([k, v]) => (
                    <span key={k} className="tag tag-bad">{k}：{v}</span>
                  ))}
                </div>
              ) : null}
              {Object.keys(softWarnings).length > 0 ? (
                <div className="tag-row">
                  <span className="muted small">软警告（不拒绝）：</span>
                  {Object.entries(softWarnings).map(([k, v]) => (
                    <span key={k} className="tag tag-warn">{k}：{v}</span>
                  ))}
                </div>
              ) : null}
              {state.scenario ? <div className="hint">场景 <span className="mono">{state.scenario.scenario_id}</span></div> : null}
            </>
          ) : state.screening.status === 'loading' ? (
            <div className="hint">正在读取筛选报告…</div>
          ) : state.screening.status === 'missing' || state.screening.status === 'error' ? (
            <Notice tone="warn" title="筛选报告不可用">
              {state.screening.message ?? '未取得筛选报告'}
              <div className="hint">漏斗与逐点拒绝原因来自后端筛选报告；在此状态下不显示任何推算数字。可在 B 工作台重新“计算网络”生成新场景后重试。</div>
            </Notice>
          ) : (
            <div className="hint">
              筛选报告随场景创建生成（screening.json + API /scenarios/{"{id}"}/screening）。{state.scenario ? '点击 B 工作台“计算网络”生成场景后在此显示。' : '先在 B 工作台“计算网络”创建场景，再回到这里查看漏斗与逐点拒绝原因。'}
            </div>
          )}
        </Panel>

        {state.screening.status === 'ready' && (rejectedFaces.length > 0 || rejectedBuildings.length > 0) ? (
          <Panel title={`被拒列表（屋面 ${rejectedFaces.length} · 建筑 ${rejectedBuildings.length}）`} icon={<IconAlert size={15} />}>
            {rejectedFaces.length > 0 ? (
              <>
                <div className="reject-list">
                  {(showAllRejected ? rejectedFaces : rejectedFaces.slice(0, 30)).map((f, i) => {
                    const key = rejectedKeyOf(f.building_id, f.roof_id, i);
                    return (
                      <div key={key} className={`reject-row${state.selection.rejectedKey === key ? ' selected' : ''}`}>
                        <button type="button" className="reject-main" onClick={() => locateRejected(f, key, i)} title="在地图上高亮并定位此被拒屋面">
                          <span className="mono small">{f.roof_id ? f.roof_id.slice(-14) : `屋面#${i + 1}`}</span>
                          <span className="mono small muted">{f.building_id.slice(-10)}</span>
                          <span className="tag tag-bad">{f.reasons.join(', ') || '未列出原因'}</span>
                          <span className="small muted">
                            {typeof f.roof_nap_m === 'number' ? `${f.roof_nap_m.toFixed(1)} m NAP` : '—'}
                            {typeof f.tilt_deg === 'number' ? ` · ${f.tilt_deg.toFixed(0)}°` : ''}
                            {typeof f.area_m2 === 'number' ? ` · ${f.area_m2.toFixed(0)} m²` : ''}
                          </span>
                        </button>
                      </div>
                    );
                  })}
                </div>
                {rejectedFaces.length > 30 ? (
                  <button type="button" className="btn-secondary sm" onClick={() => setShowAllRejected((v) => !v)}>
                    {showAllRejected ? '收起' : `显示全部 ${rejectedFaces.length} 条`}
                  </button>
                ) : null}
              </>
            ) : null}
            {rejectedBuildings.length > 0 ? (
              <SubSection title={`被拒建筑（${rejectedBuildings.length}）`}>
                <div className="reject-list">
                  {rejectedBuildings.slice(0, 20).map((b, i) => (
                    <button
                      key={`${b.building_id}-${i}`}
                      type="button"
                      className="reject-row"
                      onClick={() => {
                        actions.setSelection({ buildingId: b.building_id, roofId: null, rejectedKey: null });
                        focusBuilding(b.building_id);
                      }}
                    >
                      <span className="mono small">{b.building_id.slice(-16)}</span>
                      <span className="tag tag-bad">{(b.reasons ?? []).join(', ') || '见报告'}</span>
                    </button>
                  ))}
                </div>
              </SubSection>
            ) : null}
          </Panel>
        ) : null}

        {loaded && bundle ? (
          <Panel title="数据来源与许可" icon={<IconFile size={15} />}>
            <div className="source-cards">
              {(
                [
                  ['3dbag', '3DBAG 三维建筑', IconBuilding],
                  ['cbs', 'CBS 100 m 人口网格', IconUsers],
                  ['openmeteo', 'Open-Meteo 历史天气', IconRefresh],
                ] as const
              ).map(([key, title, Ico]) => {
                const list = sourceGroups[key];
                const lic = list[0]?.license_id ?? '—';
                const licUrl = list[0]?.license_url ?? '#';
                return (
                  <div key={key} className="source-card">
                    <div className="source-card-head">
                      <Ico size={14} />
                      <strong>{title}</strong>
                      <span className="tag">{lic}</span>
                    </div>
                    <div className="small muted">
                      {list.length === 0
                        ? '未读取到该来源条目'
                        : `${list[0].attribution} · 年份 ${list[0].product_year ?? '—'} · ${list.length} 项 · ${fmtBytes(list.reduce((a, m) => a + (m.bytes || 0), 0))}`}
                    </div>
                    {list.length > 0 ? (
                      <a href={licUrl} target="_blank" rel="noreferrer" className="small">
                        许可 {lic}
                      </a>
                    ) : null}
                  </div>
                );
              })}
            </div>
            <div className="btn-row">
              <button type="button" className="btn-secondary sm" onClick={() => setShowAllSources((v) => !v)} aria-expanded={showAllSources}>
                {showAllSources ? '收起原始来源' : `查看原始来源（${allSources.length} 项 SHA-256）`}
              </button>
            </div>
            {showAllSources ? (
              <TableWrap maxHeight={260}>
                <table className="data">
                  <thead>
                    <tr>
                      <th>来源</th>
                      <th className="num">年份</th>
                      <th className="num">大小</th>
                      <th>sha256</th>
                    </tr>
                  </thead>
                  <tbody>
                    {allSources.map((m) => (
                      <tr key={m.source_id}>
                        <td>
                          <div className="small">{m.attribution}</div>
                          <div className="mono small muted break">{m.source_id}</div>
                          {m.notes ? <div className="small muted">{m.notes}</div> : null}
                        </td>
                        <td className="num">{m.product_year ?? '—'}</td>
                        <td className="num small">{fmtBytes(m.bytes)}</td>
                        <td className="mono small break">{m.sha256}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </TableWrap>
            ) : null}
            <div className="hint">Amazon 验证集（CC BY-NC 4.0）只用于 D 工作台的独立业务校验，不进入 Delft 城市地图或本页来源分组。</div>
          </Panel>
        ) : null}
      </>
    );
  }

  // ------------------------------------------------------------ 主动作（底部固定）
  const primary = loaded ? (
    <div className="dock-actions">
      <button
        type="button"
        className="btn-primary"
        onClick={() => actions.setTab('B')}
      >
        进入站点布局
        <IconArrowRight size={15} />
      </button>
      <span className="dock-hint">案例已加载；切换或重载案例请在左栏“案例选择”卡片操作（会重置当前会话结果）。</span>
    </div>
  ) : (
    <div className="dock-actions">
      <button type="button" className="btn-primary" disabled={Boolean(state.busy)} onClick={() => void actions.loadCase(state.caseChoice)}>
        <IconPlay size={15} />
        加载内置案例
      </button>
      <span className="dock-hint">读取 Delft 真实建筑、人口网格与历史天气（本地后端，无外部请求）</span>
    </div>
  );

  return {
    left,
    right,
    primary,
    rightLabel: '详情',
    mapCoverage: null as MapCoverage | null,
    mapRoutes: [],
  };
}
