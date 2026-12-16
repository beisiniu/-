import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import DeckGL from '@deck.gl/react';
import { OrbitView, type OrbitViewState, type PickingInfo } from '@deck.gl/core';
import { LineLayer, PathLayer, PolygonLayer, ScatterplotLayer, TextLayer } from '@deck.gl/layers';
import { MAP_ATTRIBUTION_SHORT, USE_MOCK } from '../config';
import { fitOrbit, pixelsPerMeter, polylineToLocal, ringToLocal, toLocal, type Origin } from '../geo/rd';
import {
  dashPolyline,
  pointInRing,
  polygonsOf,
  ringsBBox,
} from '../geo/geometry';
import { useApp } from '../state/AppContext';
import type { DisplayTile, Route, Site } from '../types/contract';
import { aliasOf, screeningPolygonsLocal, siteAliasMap } from '../state/format';
import type { DroneState } from '../state/replay';
import { IconLayers, IconRefresh, IconTarget } from './Icons';
import {
  buildCastShadowLayer,
  buildCastShadowPolygons,
  buildFallbackLayers,
  buildFallbackModel,
  buildSurfaceLayers,
  decodeSurfaceModel,
  fallbackBuildingsMatching,
  SURFACE_HEIGHT_NAP_MAX,
  type Segment3,
  type SurfaceFace,
} from './CitySurfaceLayer';

export interface MapRouteSpec {
  route: Route;
  role: 'selected' | 'compare' | 'return' | 'muted' | 'primary';
}

/** 三层三角/方向符号用的无人机标记（位置为原始 RD+NAP，由本组件统一转局部坐标）。 */
export interface MapDrone {
  id: string;
  state: DroneState;
}

interface MapCanvasProps {
  routes?: MapRouteSpec[];
  drones?: MapDrone[];
  coverage?: Map<string, { covered: boolean; reason: string | null }> | null;
  bottomOverlay?: ReactNode;
  replayWarning?: string | null;
  /** 地图下方是否有额外面板（用于 fit 预留边距）。 */
  bottomReserve?: number;
}

type PickedDatum =
  | SurfaceFace
  | Site
  | { building_id?: string; receiver_id?: string }
  | { cell_id?: string }
  | { route_id?: string }
  | { key: string }
  | { droneId?: string };

const Z_REF_OFFSET = 0.35;

function prefersReducedMotion(): boolean {
  try {
    return window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  } catch {
    return false;
  }
}

function webglAvailable(): boolean {
  try {
    const c = document.createElement('canvas');
    return Boolean(c.getContext('webgl2') || c.getContext('webgl'));
  } catch {
    return false;
  }
}

function hatchForPolygon(poly: number[][][], z: number, spacing = 7): Segment3[] {
  const segs: Segment3[] = [];
  const outer = poly[0];
  if (!outer) return segs;
  const holes = poly.slice(1);
  const [minx, miny, maxx, maxy] = ringsBBox([outer]);
  const inside = (x: number, y: number) => pointInRing(x, y, outer) && !holes.some((h) => pointInRing(x, y, h));
  const step = 1.6;
  const cStart = minx - maxy;
  const cEnd = maxx - miny;
  for (let c = cStart; c <= cEnd; c += spacing) {
    const xa = Math.max(minx, c + miny);
    const xb = Math.min(maxx, c + maxy);
    if (xb - xa < 1) continue;
    let x = xa;
    let openX: number | null = null;
    for (let guard = 0; guard < 400; guard++) {
      const ok = inside(x, x - c);
      if (ok && openX === null) openX = x;
      if (!ok && openX !== null) {
        const end = Math.max(openX, x - step);
        if (end - openX > 0.6) segs.push({ source: [openX, openX - c, z], target: [end, end - c, z] });
        openX = null;
      }
      if (x >= xb) break;
      x = Math.min(x + step, xb);
    }
    if (openX !== null && xb - openX > 0.6) {
      segs.push({ source: [openX, openX - c, z], target: [xb, xb - c, z] });
    }
  }
  return segs;
}

function bufferPolyline(path: Array<[number, number, number]>, halfWidth: number, z: number): Array<[number, number, number]> {
  if (path.length < 2) return [];
  const left: Array<[number, number, number]> = [];
  const right: Array<[number, number, number]> = [];
  // 仅取近水平折线（起点/终点竖直段不参与走廊展示）
  const horizontal = path.filter((p, i) => {
    if (i === 0 || i === path.length - 1) return false;
    const prev = path[i - 1];
    return Math.hypot(p[0] - prev[0], p[1] - prev[1]) > 0.05;
  });
  const pts = horizontal.length >= 2 ? horizontal : path;
  for (let i = 0; i < pts.length; i++) {
    const pa = pts[Math.max(0, i - 1)];
    const pb = pts[Math.min(pts.length - 1, i + 1)];
    let dx = pb[0] - pa[0];
    let dy = pb[1] - pa[1];
    const len = Math.hypot(dx, dy) || 1;
    dx /= len;
    dy /= len;
    const nx = -dy;
    const ny = dx;
    left.push([pts[i][0] + nx * halfWidth, pts[i][1] + ny * halfWidth, z]);
    right.push([pts[i][0] - nx * halfWidth, pts[i][1] - ny * halfWidth, z]);
  }
  return [...left, ...right.reverse(), left[0]];
}

/** 覆盖/人口专题：未知格灰色斜纹、已覆盖淡青、未覆盖淡红。 */
function cellZ(origin: Origin): number {
  return -origin[2] + 0.12;
}

export function MapCanvas({ routes = [], drones = [], coverage = null, bottomOverlay, replayWarning, bottomReserve = 0 }: MapCanvasProps) {
  const { state, actions } = useApp();
  const wrapRef = useRef<HTMLDivElement | null>(null);
  const [size, setSize] = useState<{ w: number; h: number }>({ w: 0, h: 0 });
  const [viewState, setViewState] = useState<OrbitViewState | null>(null);
  const viewRef = useRef<OrbitViewState | null>(null);
  viewRef.current = viewState;
  const [mode, setMode] = useState<'top' | '3d'>('3d');
  const modeRef = useRef(mode);
  modeRef.current = mode;
  const [hoverBuildingId, setHoverBuildingId] = useState<string | null>(null);
  const hoverRef = useRef<string | null>(null);
  const [layersOpen, setLayersOpen] = useState(false);
  const animRef = useRef<number | null>(null);
  const fitKeyRef = useRef<string>('');
  const focusTokenRef = useRef<number>(0);
  const webgl = useMemo(() => webglAvailable(), []);

  const origin = state.origin;
  const display = state.display;
  const displayReady = display.status === 'ready' && display.manifest !== null;

  // ------------------------------------------------------------ 尺寸观察
  useEffect(() => {
    const el = wrapRef.current;
    if (!el) return;
    const update = () => {
      const w = el.clientWidth;
      const h = el.clientHeight;
      setSize((prev) => (prev.w === w && prev.h === h ? prev : { w, h }));
    };
    update();
    const ro = new ResizeObserver(update);
    ro.observe(el);
    return () => ro.disconnect();
  }, []);

  // ------------------------------------------------------------ 样区 bbox（局部米）
  const bboxLocal = useMemo<[number, number, number, number]>(() => {
    const bb = state.manifest?.bbox_rd ?? state.bundle?.bbox_rd;
    if (Array.isArray(bb) && bb.length === 4) {
      return [bb[0] - origin[0], bb[1] - origin[1], bb[2] - origin[0], bb[3] - origin[1]];
    }
    return [-250, -250, 250, 250];
  }, [state.manifest, state.bundle, origin]);

  // ------------------------------------------------------------ 相机动画
  const animateTo = useCallback((next: OrbitViewState, duration = 420) => {
    if (animRef.current !== null) cancelAnimationFrame(animRef.current);
    const cur = viewRef.current;
    if (!cur || prefersReducedMotion() || duration <= 0) {
      setViewState(next);
      return;
    }
    const start = performance.now();
    const from = { ...cur };
    const fromRX = from.rotationX ?? 40;
    const fromRO = from.rotationOrbit ?? 0;
    const nextRX = next.rotationX ?? fromRX;
    const nextRO = next.rotationOrbit ?? fromRO;
    let dOrbit = nextRO - fromRO;
    while (dOrbit > 180) dOrbit -= 360;
    while (dOrbit < -180) dOrbit += 360;
    const step = (ts: number) => {
      const t = Math.min(1, (ts - start) / duration);
      const e = t < 0.5 ? 4 * t * t * t : 1 - Math.pow(-2 * t + 2, 3) / 2;
      setViewState({
        target: [
          from.target[0] + (next.target[0] - from.target[0]) * e,
          from.target[1] + (next.target[1] - from.target[1]) * e,
          from.target[2] + (next.target[2] - from.target[2]) * e,
        ],
        zoom: from.zoom + (next.zoom - from.zoom) * e,
        rotationX: fromRX + (nextRX - fromRX) * e,
        rotationOrbit: fromRO + dOrbit * e,
      });
      if (t < 1) {
        animRef.current = requestAnimationFrame(step);
      } else {
        animRef.current = null;
        setViewState(next);
      }
    };
    animRef.current = requestAnimationFrame(step);
  }, []);

  const fitBBox = useCallback(
    (bbox: [number, number, number, number] | null, opts?: { animate?: boolean; mode?: 'top' | '3d'; fill?: number }) => {
      const w = size.w;
      const h = size.h;
      if (w < 20 || h < 20) return;
      const useMode = opts?.mode ?? modeRef.current;
      const pitch = useMode === 'top' ? 0 : 50;
      const bearing = useMode === 'top' ? 0 : -20;
      const next = fitOrbit(bbox ?? bboxLocal, w, h, {
        pitchDeg: pitch,
        bearingDeg: bearing,
        fill: opts?.fill ?? (useMode === 'top' ? 0.78 : 0.72),
        padding: { top: 46, right: 14, bottom: 30 + bottomReserve, left: 14 },
      });
      if (opts?.animate) animateTo(next, 460);
      else setViewState(next);
    },
    [animateTo, bboxLocal, bottomReserve, size.h, size.w],
  );

  // 初始 / 案例切换适配
  useEffect(() => {
    if (size.w < 20 || size.h < 20) return;
    const key = `${state.loadedCaseId ?? 'none'}|${origin.join(',')}`;
    if (fitKeyRef.current === key && viewRef.current) return;
    fitKeyRef.current = key;
    fitBBox(null);
  }, [fitBBox, origin, size.h, size.w, state.loadedCaseId]);

  // 聚焦请求（列表定位 / 适配样区）
  useEffect(() => {
    const fr = state.focusRequest;
    if (!fr || fr.token === focusTokenRef.current) return;
    if (size.w < 20 || size.h < 20) return;
    focusTokenRef.current = fr.token;
    if (!fr.bbox) {
      fitBBox(null, { animate: true });
      return;
    }
    const [x0, y0, x1, y1] = fr.bbox;
    const cx = (x0 + x1) / 2;
    const cy = (y0 + y1) / 2;
    const half = Math.max(24, (x1 - x0) / 2, (y1 - y0) / 2) * 1.7;
    const cur = viewRef.current;
    const pitch = cur ? 90 - (cur.rotationX ?? 40) : 0;
    const next = fitOrbit([cx - half, cy - half, cx + half, cy + half], size.w, size.h, {
      pitchDeg: pitch,
      bearingDeg: cur ? -(cur.rotationOrbit ?? 0) : -20,
      fill: 0.62,
      padding: { top: 52, right: 20, bottom: 34 + bottomReserve, left: 20 },
    });
    animateTo({ ...next, target: [cx, cy, 8] }, 440);
  }, [animateTo, bottomReserve, fitBBox, size.h, size.w, state.focusRequest]);

  useEffect(
    () => () => {
      if (animRef.current !== null) cancelAnimationFrame(animRef.current);
    },
    [],
  );

  // ------------------------------------------------------------ 模型解码
  const surfaceModel = useMemo(
    () => (displayReady ? decodeSurfaceModel(display.tiles as Record<string, DisplayTile>, display.tileOrder) : null),
    [displayReady, display.tileOrder, display.tiles],
  );
  const modelKind: 'surface' | 'fallback' | 'loading' = useMemo(() => {
    if (!displayReady) return 'fallback';
    if (surfaceModel && surfaceModel.faces.length > 0) return 'surface';
    if (display.status === 'error') return 'fallback';
    return 'loading';
  }, [display.status, displayReady, surfaceModel]);

  const fallbackModel = useMemo(
    () => (modelKind === 'fallback' ? buildFallbackModel(state.buildings, origin) : null),
    [modelKind, state.buildings, origin],
  );

  // 瓦片加载：初始与相机目标变化时按距视域中心最近优先
  const tileTimer = useRef<number | null>(null);
  useEffect(() => {
    if (!displayReady || !state.loadedCaseId) return;
    const tx = viewState?.target[0] ?? 0;
    const ty = viewState?.target[1] ?? 0;
    if (tileTimer.current !== null) window.clearTimeout(tileTimer.current);
    const delay = Object.keys(display.tiles).length === 0 ? 0 : 200;
    tileTimer.current = window.setTimeout(() => actions.loadDisplayTiles([tx, ty]), delay);
    return () => {
      if (tileTimer.current !== null) window.clearTimeout(tileTimer.current);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [displayReady, state.loadedCaseId, display.manifest, viewState?.target[0], viewState?.target[1]]);

  // ------------------------------------------------------------ 选择与高亮
  const aliases = useMemo(
    () => siteAliasMap(state.solutions[state.activeAlgorithm]?.selected_sites ?? []),
    [state.activeAlgorithm, state.solutions],
  );
  const selectedSiteId = state.selection.siteId;
  const selectedBuildingId = state.selection.buildingId;
  const selectedRejected = useMemo(() => {
    const key = state.selection.rejectedKey;
    const faces = state.screening.data?.rejected_faces ?? [];
    if (!key) return null;
    return faces.find((f, i) => rejectedKeyOf(f.building_id, f.roof_id, i) === key) ?? null;
  }, [state.selection.rejectedKey, state.screening.data]);

  const highlightRoofIds = useMemo(() => {
    const ids: string[] = [];
    const cand = (state.network?.candidates ?? state.sites).find((s) => s.site_id === selectedSiteId);
    if (cand?.roof_id) ids.push(cand.roof_id);
    if (state.selection.roofId) ids.push(state.selection.roofId);
    if (selectedRejected?.roof_id) ids.push(selectedRejected.roof_id);
    return [...new Set(ids)];
  }, [selectedRejected, selectedSiteId, state.network, state.selection.roofId, state.sites]);

  const qualityFilter = state.aQualityFilter;
  const filterIds = useMemo<Set<string> | null>(() => {
    if (state.activeTab !== 'A' || qualityFilter === 'all') return null;
    if (modelKind === 'fallback' && fallbackModel) {
      return new Set(fallbackBuildingsMatching(fallbackModel, qualityFilter));
    }
    if (modelKind === 'surface' && surfaceModel) {
      const ids = new Set<string>();
      for (const id of surfaceModel.buildingIds) {
        const meta = surfaceModel.buildingsById[id];
        const rm = meta?.render_mode ?? 'source_lod22';
        const flags = meta?.quality_flags ?? [];
        const missing = meta?.roof_max_nap_m === null || meta?.roof_max_nap_m === undefined;
        if (qualityFilter === 'flagged' && flags.length === 0) continue;
        if (qualityFilter === 'missing_height' && !missing && rm !== 'missing_height') continue;
        if (qualityFilter === 'degraded' && rm === 'source_lod22' && !missing) continue;
        ids.add(id);
      }
      return ids;
    }
    return null;
  }, [fallbackModel, modelKind, qualityFilter, state.activeTab, surfaceModel]);

  // ------------------------------------------------------------ 地面 / 网格
  const groundZ = useMemo(() => {
    let minG = Infinity;
    for (const b of state.buildings) {
      if (typeof b.ground_nap_m === 'number' && Number.isFinite(b.ground_nap_m) && b.ground_nap_m < minG) minG = b.ground_nap_m;
    }
    const base = Number.isFinite(minG) ? minG : 0;
    return base - origin[2] - Z_REF_OFFSET;
  }, [origin, state.buildings]);

  const refGround = useMemo(() => {
    const [minx, miny, maxx, maxy] = bboxLocal;
    const pad = 80;
    const ring = [
      [minx - pad, miny - pad, groundZ],
      [maxx + pad, miny - pad, groundZ],
      [maxx + pad, maxy + pad, groundZ],
      [minx - pad, maxy + pad, groundZ],
    ];
    return [ring];
  }, [bboxLocal, groundZ]);

  const gridLines = useMemo(() => {
    const [minx, miny, maxx, maxy] = bboxLocal;
    const minor: Segment3[] = [];
    const major: Segment3[] = [];
    const startX = Math.floor(minx / 50) * 50;
    const startY = Math.floor(miny / 50) * 50;
    for (let x = startX; x <= maxx + 50; x += 50) {
      const seg: Segment3 = { source: [x, miny - 20, groundZ], target: [x, maxy + 20, groundZ] };
      if (Math.round(x) % 100 === 0) major.push(seg);
      else minor.push(seg);
    }
    for (let y = startY; y <= maxy + 50; y += 50) {
      const seg: Segment3 = { source: [minx - 20, y, groundZ], target: [maxx + 20, y, groundZ] };
      if (Math.round(y) % 100 === 0) major.push(seg);
      else minor.push(seg);
    }
    return { minor, major };
  }, [bboxLocal, groundZ]);

  // 当前视图像素/米（用于远近景棱线层次）与示意投影阴影（真实 footprint + 源高度，非实测阴影）
  const pxPerMeter = viewState ? pixelsPerMeter(viewState.zoom) : 1;
  const castShadows = useMemo(() => {
    if (modelKind !== 'surface' || !state.layers.buildings) return [];
    return buildCastShadowPolygons(state.buildings, origin, groundZ);
  }, [modelKind, state.layers.buildings, state.buildings, origin, groundZ]);

  // ------------------------------------------------------------ 人口 / 覆盖专题
  const cells = state.cells;
  const cellZv = cellZ(origin);
  const cellData = useMemo(
    () =>
      cells.map((c) => ({
        id: c.cell_id,
        population: c.population_count,
        unknown: c.population_count === null,
        polygons: polygonsOf(c.polygon_rd).map((poly) => poly.map((ring) => ringToLocal(origin, ring, cellZv + origin[2]))),
      })),
    [cells, origin, cellZv],
  );

  const populationRange = useMemo(() => {
    let max = 1;
    for (const c of cells) {
      if (typeof c.population_count === 'number' && c.population_count > max) max = c.population_count;
    }
    return max;
  }, [cells]);

  // 覆盖专题：优先使用页面传入的覆盖表；否则由当前方案（assignments / uncovered_cells）派生同一口径
  const activeSolution = state.solutions[state.activeAlgorithm] ?? null;
  const coverageEffective = useMemo<Map<string, { covered: boolean; reason: string | null }> | null>(() => {
    if (coverage) return coverage;
    if (state.cellMode !== 'coverage' || !activeSolution) return null;
    const covered = new Set(activeSolution.assignments.map((a) => a.cell_id));
    const reasonByCell = new Map<string, string>();
    for (const u of activeSolution.uncovered_cells ?? []) reasonByCell.set(u.cell_id, String(u.reason));
    const m = new Map<string, { covered: boolean; reason: string | null }>();
    for (const c of state.cells) {
      m.set(c.cell_id, covered.has(c.cell_id) ? { covered: true, reason: null } : { covered: false, reason: reasonByCell.get(c.cell_id) ?? 'UNKNOWN' });
    }
    return m;
  }, [activeSolution, coverage, state.cellMode, state.cells]);

  const showPopulation = state.cellMode === 'population';
  const showCoverage = state.cellMode === 'coverage' && coverageEffective !== null;
  const cellThematic = showPopulation || state.cellMode === 'coverage';

  const hatchSegments = useMemo(() => {
    if (!cellThematic) return [];
    const segs: Segment3[] = [];
    for (const c of cellData) {
      const isUnknown = c.unknown;
      if (!isUnknown) continue;
      for (const poly of c.polygons) {
        for (const s of hatchForPolygon(poly as number[][][], cellZv + 0.05, 6.5)) segs.push(s);
      }
    }
    return segs;
  }, [cellData, cellThematic, cellZv]);

  const coverageUnknownKeys = useMemo(() => {
    // 覆盖模式中的 unknown：以人口格 unknown 为主；若 coverage 值为 UNKNOWN 原因也计入。
    const keys = new Set<string>();
    for (const c of cells) {
      if (c.population_count === null) keys.add(c.cell_id);
    }
    return keys;
  }, [cells]);

  // ------------------------------------------------------------ 筛选拒绝面（多边形）
  const rejectedPolys = useMemo(() => {
    const faces = state.screening.data?.rejected_faces ?? [];
    if (faces.length === 0) return [];
    const showAll = state.layers.rejected;
    const out: Array<{ key: string; rings: number[][][][]; selected: boolean; roofNap: number | null; reasons: string[]; building_id: string; roof_id: string | null }> = [];
    faces.forEach((f, i) => {
      const key = rejectedKeyOf(f.building_id, f.roof_id, i);
      const selected = state.selection.rejectedKey === key;
      if (!selected && !showAll) return;
      const z = (typeof f.roof_nap_m === 'number' ? f.roof_nap_m : 0) - origin[2] + 0.08;
      const polys = screeningPolygonsLocal(f.polygon_xy_rd, z, origin[0], origin[1]);
      if (polys.length === 0) return;
      out.push({
        key,
        rings: polys,
        selected,
        roofNap: typeof f.roof_nap_m === 'number' ? f.roof_nap_m : null,
        reasons: f.reasons ?? [],
        building_id: f.building_id,
        roof_id: f.roof_id ?? null,
      });
    });
    return out;
  }, [origin, state.activeTab, state.layers.rejected, state.selection.rejectedKey, state.screening.data]);

  // ------------------------------------------------------------ 站点 / 接收点数据
  const candidates = state.network?.candidates ?? state.sites;
  const receivers = state.network?.receivers ?? state.receivers;
  const selectedSites = state.solutions[state.activeAlgorithm]?.selected_sites ?? [];
  const selectedSiteSet = useMemo(() => new Set(selectedSites), [selectedSites]);
  const hasSolution = Object.keys(state.solutions).length > 0;

  const siteData = useMemo(
    () =>
      candidates.map((s) => ({
        site: s,
        position: toLocal(origin, s.position_rd[0], s.position_rd[1], s.roof_nap_m + 0.4),
        selected: selectedSiteSet.has(s.site_id),
        alias: aliases[s.site_id] ?? null,
        picked: selectedSiteId === s.site_id,
      })),
    [aliases, candidates, origin, selectedSiteId, selectedSiteSet],
  );

  const receiverData = useMemo(
    () =>
      receivers.map((r) => ({
        receiver: r,
        position: toLocal(origin, r.position_rd[0], r.position_rd[1], r.roof_nap_m + 0.4),
      })),
    [origin, receivers],
  );

  // ------------------------------------------------------------ 航线
  const routeData = useMemo(
    () =>
      routes.map((spec) => {
        const r = spec.route;
        const path = polylineToLocal(origin, r.polyline_rd_nap as number[][]);
        return { ...spec, path };
      }),
    [origin, routes],
  );

  const routeLayers = useMemo(() => {
    const out: unknown[] = [];
    if (!state.layers.routes || routeData.length === 0) return out;
    const solidHalo: Array<{ path: Array<[number, number, number]>; width: number }> = [];
    const solid: Array<{ path: Array<[number, number, number]>; color: [number, number, number, number]; width: number }> = [];
    const dashed: Array<{ source: [number, number, number]; target: [number, number, number]; color: [number, number, number, number]; width: number }> = [];
    const isLow = (r: Route) => r.policy === 'low_exposure';
    for (const d of routeData) {
      if (d.path.length < 2) continue;
      const low = isLow(d.route);
      const selected = d.role === 'selected';
      const isReturn = d.role === 'return';
      const muted = d.role === 'muted';
      const alpha = muted ? 70 : selected ? 255 : isReturn ? 150 : 215;
      const color: [number, number, number, number] = low ? [15, 118, 110, alpha] : [217, 119, 6, alpha];
      const width = selected ? 3.6 : isReturn ? 1.8 : muted ? 1.6 : 2.4;
      if (!muted) solidHalo.push({ path: d.path, width: width + 2.2 });
      if (low) {
        const segs = dashPolyline(d.path, selected ? 3.4 : 2.8, selected ? 2.0 : 1.8);
        for (const [a, b] of segs) {
          dashed.push({
            source: [a[0], a[1], a[2] ?? 0],
            target: [b[0], b[1], b[2] ?? 0],
            color,
            width: Math.max(1.4, width - 0.2),
          });
        }
      } else {
        solid.push({ path: d.path, color, width });
      }
    }
    if (solidHalo.length > 0) {
      out.push(
        new PathLayer<{ path: Array<[number, number, number]>; width: number }>({
          id: 'routes-halo',
          data: solidHalo,
          pickable: false,
          getPath: (d) => d.path,
          getWidth: (d) => d.width,
          widthUnits: 'pixels',
          getColor: [255, 255, 255, 170],
          capRounded: true,
          jointRounded: true,
        }),
      );
    }
    if (solid.length > 0) {
      out.push(
        new PathLayer<{ path: Array<[number, number, number]>; color: [number, number, number, number]; width: number }>({
          id: 'routes-solid',
          data: solid,
          pickable: true,
          getPath: (d) => d.path,
          getColor: (d) => d.color,
          getWidth: (d) => d.width,
          widthUnits: 'pixels',
          capRounded: true,
          jointRounded: true,
        }),
      );
    }
    if (dashed.length > 0) {
      out.push(
        new LineLayer<{ source: [number, number, number]; target: [number, number, number]; color: [number, number, number, number]; width: number }>({
          id: 'routes-dashed',
          data: dashed,
          pickable: false,
          getSourcePosition: (d) => d.source,
          getTargetPosition: (d) => d.target,
          getColor: (d) => d.color,
          getWidth: (d) => d.width,
          widthUnits: 'pixels',
        }),
      );
    }
    return out;
  }, [routeData, state.layers.routes]);

  // 走廊半宽（可选分析层，仅当前选中航线）
  const corridorPoly = useMemo(() => {
    if (!state.layers.corridor) return null;
    const route = state.scenario?.route_config;
    const sel = routeData.find((d) => d.role === 'selected') ?? routeData[0];
    if (!sel || !route) return null;
    const planeZ = -origin[2] + 0.2;
    const ring = bufferPolyline(sel.path, route.corridor_half_width_m, planeZ);
    if (ring.length < 4) return null;
    return { ring, halfWidth: route.corridor_half_width_m };
  }, [origin, routeData, state.layers.corridor, state.scenario]);

  // ------------------------------------------------------------ 图层清单
  const layers = useMemo(() => {
    const list: unknown[] = [];
    if (!webgl) return list;

    // 参考地面 + 50/100 m 网格（显示参考面，非 DEM）
    list.push(
      new PolygonLayer<{ ring: number[][] }>({
        id: 'ref-ground',
        data: [{ ring: refGround as unknown as number[][] }],
        pickable: false,
        stroked: true,
        filled: true,
        getPolygon: (d) => d.ring as never,
        getFillColor: [227, 233, 241, 255],
        getLineColor: [186, 199, 213, 150],
        lineWidthMinPixels: 1,
      }),
      new LineLayer<Segment3>({
        id: 'ref-grid-minor',
        data: gridLines.minor,
        pickable: false,
        getSourcePosition: (d) => d.source,
        getTargetPosition: (d) => d.target,
        getColor: [188, 201, 215, 78],
        getWidth: 1,
        widthUnits: 'pixels',
      }),
      new LineLayer<Segment3>({
        id: 'ref-grid-major',
        data: gridLines.major,
        pickable: false,
        getSourcePosition: (d) => d.source,
        getTargetPosition: (d) => d.target,
        getColor: [168, 184, 201, 112],
        getWidth: 1,
        widthUnits: 'pixels',
      }),
    );

    // 示意投影阴影（pickable:false，位于参考面之上、建筑与专题/航线之下；不拦截拾取）
    if (castShadows.length > 0) list.push(buildCastShadowLayer(castShadows));

    // 建筑：真实表面 / 简化挤出（受“建筑表面”图层开关控制）
    if (state.layers.buildings) {
      if (modelKind === 'surface' && surfaceModel) {
        list.push(
          ...buildSurfaceLayers({
            model: surfaceModel,
            hoverBuildingId,
            selectedBuildingId,
            highlightRoofIds,
            highlightTone: state.selection.siteId ? 'teal' : 'blue',
            filterBuildingIds: filterIds,
            filterTone: qualityFilter === 'missing_height' ? [180, 83, 9, 240] : [180, 83, 9, 230],
            showEdges: true,
            colorMode: state.buildingColorMode,
            pixelsPerMeter: pxPerMeter,
            onClickFace: (info: PickingInfo<SurfaceFace>) => {
              const f = info.object;
              if (!f) return;
              actions.setSelection({
                buildingId: f.building_id,
                roofId: f.roof_id,
                cellId: null,
                siteId: null,
                edgeKey: null,
                taskId: null,
                droneId: null,
                rejectedKey: null,
              });
            },
            onHoverFace: (info: PickingInfo<SurfaceFace>) => {
              const id = info.object?.building_id ?? null;
              if (hoverRef.current !== id) {
                hoverRef.current = id;
                setHoverBuildingId(id);
              }
            },
          }),
        );
      } else if (modelKind === 'fallback' && fallbackModel) {
        list.push(
          ...buildFallbackLayers({
            model: fallbackModel,
            selectedBuildingId,
            hoverBuildingId,
            colorMode: state.buildingColorMode,
            filterBuildingIds: filterIds,
            onClickBuilding: (info: PickingInfo<{ building_id: string }>) => {
              const b = info.object;
              if (!b) return;
              actions.setSelection({
                buildingId: b.building_id,
                roofId: null,
                cellId: null,
                siteId: null,
                edgeKey: null,
                taskId: null,
                droneId: null,
                rejectedKey: null,
              });
            },
            onHoverBuilding: (info: PickingInfo<{ building_id: string }>) => {
              const id = info.object?.building_id ?? null;
              if (hoverRef.current !== id) {
                hoverRef.current = id;
                setHoverBuildingId(id);
              }
            },
          }),
        );
      }
    }

    // 被拒屋面（筛选报告 polyg22on_xy_rd → 局部 Cartesian；非显示资产）
    if (rejectedPolys.length > 0) {
      const data = rejectedPolys.flatMap((r) =>
        r.rings.map((rings, i) => ({
          key: `${r.key}#${i}`,
          rings,
          selected: r.selected,
          meta: r,
        })),
      );
      list.push(
        new PolygonLayer<{ key: string; rings: number[][][]; selected: boolean; meta: (typeof rejectedPolys)[number] }>({
          id: 'rejected-roofs',
          data,
          pickable: true,
          stroked: true,
          filled: true,
          getPolygon: (d) => d.rings as never,
          getFillColor: (d) => (d.selected ? [185, 28, 28, 110] : [185, 28, 28, 28]),
          getLineColor: (d) => (d.selected ? [185, 28, 28, 255] : [185, 28, 28, 150]),
          getLineWidth: (d) => (d.selected ? 2.5 : 1.2),
          lineWidthUnits: 'pixels',
          updateTriggers: { getFillColor: [state.selection.rejectedKey], getLineColor: [state.selection.rejectedKey] },
          onClick: (info: PickingInfo<{ meta: { key: string; building_id: string; roof_id: string | null } }>) => {
            const m = info.object?.meta;
            if (!m) return;
            actions.setSelection({
              rejectedKey: m.key,
              buildingId: m.building_id,
              roofId: m.roof_id,
              cellId: null,
              siteId: null,
              edgeKey: null,
              taskId: null,
              droneId: null,
            });
          },
        }),
      );
    }

    // 需求格专题（人口 / 覆盖）：最多一个主填色专题
    if (cellThematic) {
      // 每个 polygon 分块一条记录（deck.gl PolygonLayer 的 getPolygon 只接受单个多边形的 rings，含孔洞）
      const cellDatum = cellData.flatMap((c) => {
        const cov = coverageEffective?.get(c.id) ?? null;
        return c.polygons.map((rings, pi) => ({ ...c, rings, cov, chunk: pi }));
      });
      list.push(
        new PolygonLayer<(typeof cellDatum)[number]>({
          id: 'cells-thematic',
          data: cellDatum,
          pickable: true,
          stroked: true,
          filled: true,
          getPolygon: (d) => d.rings as never,
          getFillColor: (d) => {
            if (showCoverage) {
              if (coverageUnknownKeys.has(d.id)) return [148, 163, 184, 70];
              if (!d.cov) return [148, 163, 184, 40];
              if (d.cov.covered) return [15, 118, 110, 46]; // 淡青 ≈18%
              return [220, 38, 38, 30]; // 未覆盖淡红 ≈12%
            }
            if (state.cellMode === 'coverage') return [148, 163, 184, 22];
            if (d.unknown) return [148, 163, 184, 70];
            const t = Math.sqrt(Math.max(0, Math.min(1, (d.population ?? 0) / populationRange)));
            return [Math.round(147 - 88 * t), Math.round(197 - 113 * t), Math.round(253 - 78 * t), 150];
          },
          getLineColor: (d) => {
            if (showCoverage && !coverageUnknownKeys.has(d.id) && d.cov && !d.cov.covered) return [220, 38, 38, 220];
            if (showCoverage && d.cov && d.cov.covered) return [15, 118, 110, 140];
            return [148, 163, 184, 150];
          },
          getLineWidth: 1.2,
          lineWidthUnits: 'pixels',
          updateTriggers: { getFillColor: [state.cellMode, coverageEffective], getLineColor: [state.cellMode, coverageEffective] },
          onClick: (info: PickingInfo<{ id: string }>) => {
            if (!info.object) return;
            actions.setSelection({
              cellId: info.object.id,
              buildingId: null,
              roofId: null,
              siteId: null,
              rejectedKey: null,
            });
          },
        }),
      );
      if (hatchSegments.length > 0) {
        list.push(
          new LineLayer<Segment3>({
            id: 'cells-unknown-hatch',
            data: hatchSegments,
            pickable: false,
            getSourcePosition: (d) => d.source,
            getTargetPosition: (d) => d.target,
            getColor: [100, 116, 139, 190],
            getWidth: 1,
            widthUnits: 'pixels',
          }),
        );
      }
    }

    // 走廊半宽（可选分析层）
    if (corridorPoly) {
      list.push(
        new PolygonLayer<{ ring: number[][] }>({
          id: 'corridor-band',
          data: [{ ring: corridorPoly.ring as unknown as number[][] }],
          pickable: false,
          stroked: true,
          filled: true,
          getPolygon: (d) => d.ring as never,
          getFillColor: [15, 118, 110, 26],
          getLineColor: [15, 118, 110, 90],
          lineWidthMinPixels: 1,
        }),
      );
    }

    // 航线
    list.push(...routeLayers);

    // 接收点：菱形符号（TextLayer '◆'，屏幕固定像素大小）
    if (state.layers.receivers && receiverData.length > 0) {
      list.push(
        new TextLayer<(typeof receiverData)[number]>({
          id: 'receivers-symbol',
          data: receiverData,
          pickable: true,
          billboard: true,
          characterSet: 'auto',
          fontFamily: 'Segoe UI Symbol, Microsoft YaHei, sans-serif',
          getText: () => '◆',
          getPosition: (d) => d.position,
          getSize: 11,
          getColor: [51, 65, 85, 235],
          outlineWidth: 1,
          outlineColor: [255, 255, 255, 200],
          onClick: (info: PickingInfo<{ receiver: { receiver_id: string; matched_cells: string[] } }>) => {
            const r = info.object?.receiver;
            if (!r) return;
            actions.setSelection({
              cellId: r.matched_cells?.[0] ?? null,
              buildingId: null,
              roofId: null,
              siteId: null,
              rejectedKey: null,
            });
          },
        }),
      );
    }

    // 候选站点：求解前小蓝环；求解后只强调入选（其余约 30% 透明）
    if (state.layers.sites && siteData.length > 0) {
      list.push(
        new ScatterplotLayer<(typeof siteData)[number]>({
          id: 'sites-ring',
          data: siteData,
          pickable: true,
          radiusUnits: 'pixels',
          stroked: true,
          filled: true,
          getPosition: (d) => d.position,
          getRadius: (d) => (d.selected ? 7 : d.picked ? 6 : 4),
          getFillColor: (d) => {
            if (d.selected) return d.picked ? [15, 118, 110, 255] : [15, 118, 110, 235];
            if (hasSolution) return [37, 99, 235, 78]; // ≈30% 透明
            return d.picked ? [37, 99, 235, 235] : [37, 99, 235, 170];
          },
          getLineColor: (d) => {
            if (d.selected) return [255, 255, 255, 255];
            if (hasSolution) return [37, 99, 235, 110];
            return [37, 99, 235, 230];
          },
          getLineWidth: (d) => (d.selected || d.picked ? 2 : 1.4),
          lineWidthUnits: 'pixels',
          updateTriggers: {
            getRadius: [selectedSiteId, selectedSites.length, hasSolution],
            getFillColor: [selectedSiteId, selectedSites.length, hasSolution],
            getLineColor: [selectedSiteId, selectedSites.length, hasSolution],
          },
          onClick: (info: PickingInfo<{ site: { site_id: string } }>) => {
            const s = info.object?.site;
            if (!s) return;
            actions.setSelection({
              siteId: s.site_id,
              cellId: null,
              edgeKey: null,
              rejectedKey: null,
              taskId: null,
              droneId: null,
            });
          },
        }),
      );
      const labelled = siteData.filter((d) => d.selected || d.picked);
      if (labelled.length > 0) {
        list.push(
          new TextLayer<(typeof labelled)[number]>({
            id: 'sites-label',
            data: labelled,
            pickable: false,
            billboard: true,
            characterSet: 'auto',
            fontFamily: 'Segoe UI, Microsoft YaHei, sans-serif',
            fontWeight: 700,
            getText: (d) => d.alias ?? '候选',
            getPosition: (d) => d.position,
            getPixelOffset: [0, -14],
            getSize: 12,
            getColor: [20, 37, 58, 255],
            background: true,
            getBackgroundColor: [255, 255, 255, 235],
            getBorderColor: [15, 118, 110, 220],
            getBorderWidth: 1,
            backgroundPadding: [4, 2],
            backgroundBorderRadius: 4,
          }),
        );
      }
    }

    // 无人机：简洁方向符号（▲ + 航向旋转；选中才显示 ID/状态，HUD 在下方渲染）
    if (state.layers.drones && drones.length > 0) {
      const rot = viewState?.rotationOrbit ?? 0;
      const droneData = drones
        .filter((d) => d.state.position !== null)
        .map((d) => ({
          id: d.id,
          state: d.state,
          position: toLocal(origin, d.state.position![0], d.state.position![1], d.state.position![2] + 0.6),
          heading: d.state.headingDeg ?? 0,
          busy: d.state.busy,
          selected: state.selection.droneId === d.id,
        }));
      if (droneData.length > 0) {
        list.push(
          new TextLayer<(typeof droneData)[number]>({
            id: 'drones-symbol',
            data: droneData,
            pickable: true,
            billboard: true,
            characterSet: 'auto',
            fontFamily: 'Segoe UI Symbol, Microsoft YaHei, sans-serif',
            getText: () => '▲',
            getPosition: (d) => d.position,
            getSize: (d) => (d.selected ? 20 : 15),
            getAngle: (d) => d.heading - rot,
            getColor: (d) =>
              d.selected ? [20, 37, 58, 255] : d.busy ? [217, 119, 6, 255] : [86, 101, 122, 220],
            outlineWidth: 1,
            outlineColor: [255, 255, 255, 230],
            updateTriggers: { getAngle: [rot], getSize: [state.selection.droneId], getColor: [state.selection.droneId] },
            onClick: (info: PickingInfo<{ id: string; state: DroneState }>) => {
              if (info.object) actions.setSelection({ droneId: info.object.id, taskId: info.object.state.taskId });
            },
          }),
        );
      }
    }

    return list;
  }, [
    actions,
    aliases,
    castShadows,
    cellData,
    cellThematic,
    corridorPoly,
    coverageEffective,
    coverageUnknownKeys,
    droneRefKey(drones),
    filterIds,
    gridLines,
    hasSolution,
    hatchSegments,
    highlightRoofIds,
    hoverBuildingId,
    modelKind,
    origin,
    populationRange,
    pxPerMeter,
    qualityFilter,
    receiverData,
    refGround,
    rejectedPolys,
    routeLayers,
    selectedBuildingId,
    selectedSiteId,
    selectedSites.length,
    showCoverage,
    siteData,
    state.activeTab,
    state.buildingColorMode,
    state.cellMode,
    state.layers.buildings,
    state.layers.receivers,
    state.layers.routes,
    state.layers.sites,
    state.layers.drones,
    state.selection.droneId,
    state.selection.rejectedKey,
    state.selection.siteId,
    state.selection.roofId,
    state.selection.taskId,
    surfaceModel,
    fallbackModel,
    viewState?.rotationOrbit,
    webgl,
  ]);

  // ------------------------------------------------------------ 工具与相机
  const toggleMode = (nextMode: 'top' | '3d') => {
    if (nextMode === mode) return;
    setMode(nextMode);
    const cur = viewRef.current;
    const next: OrbitViewState = {
      target: cur?.target ?? [0, 0, 12],
      zoom: cur?.zoom ?? 2,
      rotationX: nextMode === 'top' ? 90 : 60,
      rotationOrbit: nextMode === 'top' ? 0 : 20,
    };
    animateTo(next, 420);
  };

  const focusSelection = () => {
    const sel = state.selection;
    let bbox: [number, number, number, number] | null = null;
    const grow = (x: number, y: number, pad = 30) => {
      if (!bbox) bbox = [x - pad, y - pad, x + pad, y + pad];
      else {
        bbox = [Math.min(bbox[0], x - pad), Math.min(bbox[1], y - pad), Math.max(bbox[2], x + pad), Math.max(bbox[3], y + pad)];
      }
    };
    if (sel.buildingId) {
      const b = state.buildings.find((x) => x.building_id === sel.buildingId);
      if (b) {
        for (const poly of polygonsOf(b.footprint_rd)) {
          for (const ring of poly) for (const p of ring) grow(p[0] - origin[0], p[1] - origin[1], 22);
        }
      }
    }
    if (sel.cellId) {
      const c = state.cells.find((x) => x.cell_id === sel.cellId);
      if (c) {
        for (const poly of polygonsOf(c.polygon_rd)) {
          for (const ring of poly) for (const p of ring) grow(p[0] - origin[0], p[1] - origin[1], 10);
        }
      }
    }
    const s = candidates.find((x) => x.site_id === sel.siteId);
    if (s) grow(s.position_rd[0] - origin[0], s.position_rd[1] - origin[1], 40);
    if (sel.edgeKey && routes.length > 0) {
      for (const spec of routes) {
        for (const p of spec.route.polyline_rd_nap) {
          if (Array.isArray(p)) grow((p as number[])[0] - origin[0], (p as number[])[1] - origin[1], 12);
        }
      }
    }
    if (bbox) actions.focusOnBBox(bbox, '聚焦所选');
    else actions.requestFit();
  };

  const rotationX = viewState?.rotationX ?? 60;
  const rotationOrbit = viewState?.rotationOrbit ?? 20;
  const pitchDeg = 90 - rotationX;
  const bearingDeg = -rotationOrbit;
  const scale = (() => {
    const nice = [1, 2, 5, 10, 20, 50, 100, 200, 500, 1000, 2000];
    const raw = 84 / pxPerMeter;
    let m = nice[0];
    for (const v of nice) if (v <= raw) m = v;
    return { meters: m, px: Math.max(18, m * pxPerMeter) };
  })();

  const tooltip = useCallback((info: PickingInfo) => {
    const o = info.object as PickedDatum | null | undefined;
    if (!o) return null;
    const anyO = o as unknown as Record<string, unknown>;
    if ('semantic' in anyO && 'rings' in anyO) {
      const f = o as SurfaceFace;
      const sem = f.semantic === 'roof' ? '屋面' : f.semantic === 'wall' ? '墙面' : '地面';
      return {
        className: 'map-tooltip',
        text: `建筑 ${f.building_id}\n${sem}${f.roof_id ? ` · roof_id ${f.roof_id}` : ''}${f.render_mode ? `\n渲染模式 ${f.render_mode}` : ''}`,
      };
    }
    if ('site' in anyO) {
      const d = o as { site: Site; alias?: string | null };
      const a = d.alias ? `${d.alias} · ` : '';
      return { className: 'map-tooltip', text: `候选站点 ${a}${d.site.site_id}\n屋面 ${d.site.roof_nap_m.toFixed(2)} m NAP · 许可未评估` };
    }
    if ('receiver' in anyO) {
      const d = o as { receiver: { receiver_id: string; roof_nap_m: number } };
      return { className: 'map-tooltip', text: `接收屋顶 ${d.receiver.receiver_id}\n屋面 ${d.receiver.roof_nap_m.toFixed(2)} m NAP` };
    }
    if ('roofNap' in anyO) {
      const d = o as { building_id: string; roofNap: number | null; groundNap: number | null; agl: number; missingHeight: boolean };
      return {
        className: 'map-tooltip',
        text: `建筑 ${d.building_id}（简化挤出）\n屋面 ${d.roofNap === null ? '缺失' : `${d.roofNap.toFixed(2)} m NAP`}\n地面 ${d.groundNap === null ? '缺失' : `${d.groundNap.toFixed(2)} m NAP`}\n离地 ${d.agl.toFixed(1)} m（派生）`,
      };
    }
    if ('population' in anyO) {
      const d = o as { id: string; population: number | null };
      return {
        className: 'map-tooltip',
        text: `需求格 ${d.id}\n人口 ${d.population === null ? 'unknown（源数据缺失）' : `${d.population} 人`}`,
      };
    }
    if ('meta' in anyO) {
      const m = (o as { meta: { building_id: string; roof_id: string | null; reasons: string[]; roofNap: number | null } }).meta;
      return {
        className: 'map-tooltip',
        text: `被拒屋面 ${m.roof_id ?? '—'}\n建筑 ${m.building_id}\n原因 ${m.reasons.join(', ') || '—'}${m.roofNap !== null ? `\n屋面 ${m.roofNap.toFixed(2)} m NAP` : ''}`,
      };
    }
    return null;
  }, []);

  const selectedAlias = aliasOf(aliases, selectedSiteId);
  const modeBadge = (() => {
    if (!displayReady) {
      return {
        text: '简化挤出（未构建显示资产）',
        title: display.notice ?? display.error ?? '显示资产不可用',
        tone: 'warn' as const,
      };
    }
    if (modelKind === 'surface' && display.manifest) {
      const loaded = display.tileOrder.length;
      const total = display.manifest.tiles.length;
      const degraded = (display.manifest.counts?.degraded_buildings ?? 0) + (display.manifest.counts?.missing_height_buildings ?? 0);
      const progressive = loaded < total;
      const tileText = progressive
        ? `已加载 ${loaded}/${total} 瓦片（按视域渐进）`
        : `瓦片 ${loaded}/${total}`;
      return {
        text: `真实 LoD2.2 · ${tileText}${degraded > 0 ? ` · 降级/缺高 ${degraded} 栋` : ''}${display.failedTiles > 0 ? ` · 失败 ${display.failedTiles}` : ''}`,
        title: `render_version=${display.manifest.render_version} · ${display.manifest.crs} · 原点 ${display.manifest.origin_rd_nap.join(', ')}${
          progressive ? ' · 按视域中心优先分批加载，平移/适配样区后自动补齐附近瓦片' : ''
        }`,
        tone: 'ok' as const,
      };
    }
    if (display.status === 'error') {
      return { text: '简化挤出（显示瓦片加载失败）', title: display.error ?? '', tone: 'warn' as const };
    }
    return { text: '真实 LoD2.2 加载中…', title: '正在按视域加载显示瓦片', tone: 'info' as const };
  })();

  // 图例（随可见图层；仅显示当前开启的图层与着色模式，不显示无关项）
  const legendItems: Array<{ swatch: ReactNode; label: string }> = [];
  if (state.layers.buildings) {
    const surfaceLabel =
      state.buildingColorMode === 'height'
        ? '真实 LoD2.2 表面（屋面高程）'
        : state.buildingColorMode === 'quality'
          ? '真实 LoD2.2 表面（数据质量）'
          : '真实 LoD2.2 表面（示意光）';
    legendItems.push({
      swatch: <i className="lg-swatch lg-surface" />,
      label: modelKind === 'surface' ? surfaceLabel : '简化挤出（未构建显示资产）',
    });
    if (castShadows.length > 0) {
      legendItems.push({ swatch: <i className="lg-swatch lg-shadow" />, label: '投影阴影（示意，非实测）' });
    }
    if (state.buildingColorMode === 'height') {
      if (modelKind === 'surface') {
        legendItems.push({
          swatch: <i className="lg-swatch lg-height" />,
          label: `屋面 NAP 高程 0→${SURFACE_HEIGHT_NAP_MAX} m（源 roof_max_nap，低→高）`,
        });
        legendItems.push({ swatch: <i className="lg-swatch lg-height-missing" />, label: '缺高程（灰）' });
      } else {
        legendItems.push({ swatch: <i className="lg-swatch lg-height" />, label: '离地高度 低→高（≤35 m）' });
      }
    }
    if (state.buildingColorMode === 'quality') {
      if (modelKind === 'surface') {
        legendItems.push({ swatch: <i className="lg-swatch lg-valid" />, label: '高度有效（无质量标记）' });
        legendItems.push({ swatch: <i className="lg-swatch lg-flag" />, label: '其他质量标记' });
        legendItems.push({ swatch: <i className="lg-swatch lg-qfalse" />, label: '质量 false（QUALITY_INDICATOR_FALSE）' });
        legendItems.push({ swatch: <i className="lg-swatch lg-missing" />, label: '缺高度' });
      } else {
        legendItems.push({ swatch: <i className="lg-swatch lg-missing" />, label: '缺高度（占位）' });
        legendItems.push({ swatch: <i className="lg-swatch lg-flag" />, label: '有质量标记' });
      }
    }
  }
  if (filterIds && filterIds.size > 0) legendItems.push({ swatch: <i className="lg-swatch lg-filter-hit" />, label: '质量筛选命中' });
  if (showPopulation) {
    legendItems.push({ swatch: <i className="lg-swatch lg-pop" />, label: '人口（人，100 m 格）' });
    legendItems.push({ swatch: <i className="lg-swatch lg-hatch" />, label: 'unknown 人口格（不补 0）' });
  }
  if (state.cellMode === 'coverage') {
    if (coverageEffective) {
      legendItems.push({ swatch: <i className="lg-swatch lg-covered" />, label: '已覆盖（淡青）' });
      legendItems.push({ swatch: <i className="lg-swatch lg-uncovered" />, label: '未覆盖（淡红/红框）' });
      legendItems.push({ swatch: <i className="lg-swatch lg-hatch" />, label: 'unknown（灰斜纹）' });
    } else {
      legendItems.push({ swatch: <i className="lg-swatch lg-hatch" />, label: '覆盖专题：求解方案后显示（当前仅格边界）' });
    }
  }
  if (rejectedPolys.length > 0 && (state.layers.rejected || state.selection.rejectedKey)) legendItems.push({ swatch: <i className="lg-swatch lg-rejected" />, label: '被拒屋面（筛选报告）' });
  if (state.layers.receivers && receiverData.length > 0) legendItems.push({ swatch: <span className="lg-glyph">◆</span>, label: '接收点' });
  if (state.layers.sites && siteData.length > 0) {
    legendItems.push({ swatch: <span className="lg-glyph lg-site-ring">○</span>, label: hasSolution ? '候选（未入选 30%）' : '候选站点' });
    if (hasSolution) legendItems.push({ swatch: <span className="lg-glyph lg-site-sel">●</span>, label: '入选站 S01…' });
  }
  if (state.layers.routes && routeData.length > 0) {
    legendItems.push({ swatch: <i className="lg-line lg-shortest" />, label: '最短（橙实线）' });
    legendItems.push({ swatch: <i className="lg-line lg-low" />, label: '低暴露（青绿虚线）' });
  }
  if (corridorPoly) legendItems.push({ swatch: <i className="lg-swatch lg-corridor" />, label: `走廊 ±${corridorPoly.halfWidth} m（统计走廊，非空域）` });
  if (state.layers.drones && drones.length > 0) legendItems.push({ swatch: <span className="lg-glyph">▲</span>, label: '无人机（方向示意）' });

  const selectedDrone = drones.find((d) => d.id === state.selection.droneId) ?? null;

  return (
    <div className="map-wrap" ref={wrapRef} data-map-kind={modelKind} data-display-status={display.status}>
      {!webgl ? (
        <div className="map-nowebgl" role="alert">
          <strong>三维地图不可用：当前环境未启用 WebGL。</strong>
          <div>数据表、参数与结果面板仍可正常使用；不会自动下载外部引擎或显示假截图。可在支持 WebGL 的浏览器中打开本页面。</div>
        </div>
      ) : null}

      {/* 顶部工具条：俯视/三维、适配样区、聚焦选择、图层 */}
      <div className="map-toolbar" role="toolbar" aria-label="地图视角与图层">
        <div className="map-tool-group">
          <button type="button" className={`map-tool${mode === 'top' ? ' on' : ''}`} aria-pressed={mode === 'top'} onClick={() => toggleMode('top')} title="正俯视（正交，北向上）">
            <IconTarget size={13} />
            俯视
          </button>
          <button type="button" className={`map-tool${mode === '3d' ? ' on' : ''}`} aria-pressed={mode === '3d'} onClick={() => toggleMode('3d')} title="倾斜三维（约 50° 倾角、−20° 方位）">
            <IconLayers size={13} />
            三维
          </button>
          <button type="button" className="map-tool" onClick={() => actions.requestFit()} title="适配样区（重新计算视野）">
            <IconRefresh size={13} />
            适配样区
          </button>
          <button type="button" className="map-tool" onClick={focusSelection} title="聚焦当前选择">
            <IconTarget size={13} />
            聚焦所选
          </button>
        </div>
        <div className="map-tool-group map-layer-anchor">
          <button
            type="button"
            className={`map-tool${layersOpen ? ' on' : ''}`}
            aria-expanded={layersOpen}
            aria-haspopup="true"
            onClick={() => setLayersOpen((v) => !v)}
          >
            <IconLayers size={13} />
            图层
          </button>
          {layersOpen ? (
            <div className="layer-pop" role="group" aria-label="图层与专题">
              <div className="layer-pop-title">图层</div>
              <div className="layer-pop-grid">
                {(
                  [
                    ['buildings', '建筑表面'],
                    ['sites', '候选站点'],
                    ['receivers', '接收点'],
                    ['routes', '航线'],
                    ['corridor', '走廊半宽'],
                    ['rejected', '被拒屋面'],
                    ['drones', '无人机'],
                  ] as const
                ).map(([k, label]) => (
                  <button
                    key={k}
                    type="button"
                    className={`chip-toggle${state.layers[k] ? ' on' : ''}`}
                    aria-pressed={state.layers[k]}
                    onClick={() => actions.toggleLayer(k)}
                  >
                    <span className="chip-dot" aria-hidden="true" />
                    {label}
                  </button>
                ))}
              </div>
              <div className="layer-pop-title">需求格专题（同时最多一个）</div>
              <div className="layer-pop-row">
                {(
                  [
                    ['off', '关闭'],
                    ['population', '人口'],
                    ['coverage', '覆盖'],
                  ] as const
                ).map(([m, label]) => (
                  <button
                    key={m}
                    type="button"
                    className={`chip-toggle${state.cellMode === m ? ' on' : ''}`}
                    aria-pressed={state.cellMode === m}
                    onClick={() => actions.setCellMode(m)}
                  >
                    {label}
                  </button>
                ))}
              </div>
              {modelKind === 'surface' || modelKind === 'fallback' ? (
                <>
                  <div className="layer-pop-title">
                    {modelKind === 'surface' ? '真实表面着色（分析，仅显示）' : '简化挤出着色（仅分析模式）'}
                  </div>
                  <div className="layer-pop-row">
                    {(
                      [
                        ['real', '中性'],
                        ['height', modelKind === 'surface' ? '屋面高程' : '离地高度'],
                        ['quality', '数据质量'],
                      ] as const
                    ).map(([m, label]) => (
                      <button
                        key={m}
                        type="button"
                        className={`chip-toggle${state.buildingColorMode === m ? ' on' : ''}`}
                        aria-pressed={state.buildingColorMode === m}
                        onClick={() => actions.setBuildingColorMode(m)}
                      >
                        {label}
                      </button>
                    ))}
                  </div>
                  {modelKind === 'surface' ? (
                    <div className="layer-pop-hint">
                      高程色带用源 roof_max_nap（NAP，非离地高度）；质量色用真实 quality_flags；仅改显示，不触发计算。
                    </div>
                  ) : null}
                </>
              ) : null}
              {USE_MOCK ? <div className="layer-pop-note">MOCK 数据 · 未接后端</div> : null}
            </div>
          ) : null}
        </div>
      </div>

      {/* 右上：模型状态徽标 + 朝向 */}
      <div className="map-topright">
        <span className={`map-mode-badge tone-${modeBadge.tone}`} title={modeBadge.title}>
          {modeBadge.text}
        </span>
        {replayWarning ? (
          <span className="map-warn-badge" role="status">
            {replayWarning}
          </span>
        ) : null}
      </div>
      <div className="map-compass" title={`俯视/三维倾角 ${pitchDeg.toFixed(0)}° · 方位 ${bearingDeg.toFixed(0)}°`}>
        <div className="compass-arrow" style={{ transform: `rotate(${-rotationOrbit}deg)` }} aria-hidden="true">
          <svg width="18" height="22" viewBox="0 0 18 22">
            <path d="M9 1 L15 19 L9 15 L3 19 Z" fill="#14253A" />
          </svg>
        </div>
        <span>北</span>
      </div>

      {/* 选中无人机 HUD（选中才显示 ID 与状态） */}
      {selectedDrone ? (
        <div className="map-hud">
          <strong>{selectedDrone.id}</strong>
          <span>
            {selectedDrone.state.missing
              ? '缺路线：位置未知'
              : selectedDrone.state.busy
                ? `${selectedDrone.state.leg === 'outbound' ? '去程' : '返程'} · ${selectedDrone.state.taskId ?? '—'}`
                : selectedDrone.state.taskId
                  ? `地面/等待 · ${selectedDrone.state.taskId}`
                  : '待命'}
          </span>
        </div>
      ) : null}
      {state.selection.siteId && state.network ? (
        <div className="map-hud">
          <strong>{selectedAlias}</strong>
          <span>候选站点（许可未评估）</span>
        </div>
      ) : null}

      {/* 加载提示 */}
      {displayReady && modelKind === 'loading' ? (
        <div className="map-loading" role="status">
          <span className="spinner" aria-hidden="true" />
          正在加载显示瓦片…
        </div>
      ) : null}

      {webgl && viewState ? (
        <DeckGL
          views={new OrbitView({ id: 'orbit', orbitAxis: 'Z', orthographic: mode === 'top', fovy: 40, near: 0.05, far: 200 })}
          viewState={viewState}
          onViewStateChange={({ viewState: vs }) => setViewState(vs as OrbitViewState)}
          controller={{ dragRotate: true, touchRotate: true, inertia: 160, scrollZoom: { speed: 0.012 } }}
          layers={layers as never}
          getTooltip={tooltip as never}
          style={{ position: 'absolute', inset: '0', width: '100%', height: '100%' }}
        />
      ) : null}

      {/* 比例尺 + 图例（底角一条） */}
      {webgl ? (
        <div className="map-bottomleft">
          <div className="map-scale" aria-hidden="true">
            <span className="scale-label">{scale.meters >= 1000 ? `${scale.meters / 1000} km` : `${scale.meters} m`}</span>
            <span className="scale-bar" style={{ width: `${Math.round(scale.px)}px` }} />
          </div>
          <div className="map-legend" aria-label="图例">
            {legendItems.map((it) => (
              <span key={it.label} className="legend-item">
                {it.swatch}
                {it.label}
              </span>
            ))}
          </div>
          <div className="map-note">参考面非 DEM · 固定示意光/投影阴影（非实测）</div>
        </div>
      ) : null}

      {/* 常驻紧凑署名（完整署名在“证据与限制”抽屉） */}
      <div className="map-attr">
        <span>{MAP_ATTRIBUTION_SHORT}</span>
        <button type="button" className="link-btn" onClick={() => actions.setDrawer('evidence')}>
          署名与限制
        </button>
      </div>

      {bottomOverlay ? <div className="map-bottom-overlay">{bottomOverlay}</div> : null}
    </div>
  );
}

/** 被拒屋面的稳定键（building_id + roof_id/索引）。 */
export function rejectedKeyOf(buildingId: string, roofId: string | null | undefined, index: number): string {
  return `${buildingId}|${roofId ?? `#${index}`}`;
}

/** 无人机数组的内容签名（用于 useMemo 依赖，避免每次渲染重建图层）。 */
function droneRefKey(drones: MapDrone[]): string {
  if (drones.length === 0) return '';
  return drones
    .map((d) => {
      const p = d.state.position;
      return `${d.id}:${p ? `${p[0].toFixed(1)},${p[1].toFixed(1)},${p[2].toFixed(1)}` : 'x'}:${d.state.headingDeg?.toFixed(0) ?? ''}:${d.state.busy ? 1 : 0}:${d.state.taskId ?? ''}`;
    })
    .join('|');
}
