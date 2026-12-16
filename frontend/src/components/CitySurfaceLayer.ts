/**
 * CitySurfaceLayer（FE-2）：真实 LoD2.2 显示资产（D14）的纯数据解码与 deck.gl 图层编排。
 *
 * - 真实渲染：SolidPolygonLayer 的 `_full3d`（extruded=false，每个语义面一条记录，保留孔洞 rings）。
 *   该实验属性只在 **本文件** 内使用（锁定 @deck.gl/layers 9.4.2），不塞进 PolygonLayer。
 *   非挤出模式 deck.gl 不做光照：按源面法线 + 固定示意光预计算克制的明暗（不宣称观测太阳）。
 * - 边线：仅屋面/墙面边界（真实特征棱线），不画三角剖分线；按量化坐标去重。
 * - 降级：显示资产不可用时由 buildFallbackModel/buildFallbackLayers 生成“简化挤出”（保留孔洞与全部分块），
 *   并明确标注“简化挤出（未构建显示资产）”。
 * - 显示与计算严格隔离：本文件只读显示数据，不参与任何可行性/安全判断。
 */
import { LineLayer, PolygonLayer, SolidPolygonLayer } from '@deck.gl/layers';
import type { PickingInfo } from '@deck.gl/core';
import type { Building, DisplayBuildingMeta, DisplayTile } from '../types/contract';
import type { Origin } from '../geo/rd';
import { toLocal } from '../geo/rd';
import {
  clampByte,
  isClosedRing,
  parseRgb,
  polygonsOf,
  ringNormal3,
  shadeRgb,
  SHADOW_DIRECTION,
  SHADOW_OFFSET_PER_M,
  type Vec3,
} from '../geo/geometry';

export type Rgba = [number, number, number, number];

export interface SurfaceFace {
  rings: number[][][];
  semantic: string;
  building_id: string;
  roof_id: string | null;
  render_mode: string | null;
  source_lod: string | null;
  normal: Vec3;
  color: Rgba;
  tile_id: string;
  area_m2: number | null;
  part: string | number | null;
  surface: string | null;
}

export interface Segment3 {
  source: Vec3;
  target: Vec3;
}

export interface DecodedSurfaceModel {
  faces: SurfaceFace[];
  buildingsById: Record<string, DisplayBuildingMeta>;
  facesByBuilding: Record<string, SurfaceFace[]>;
  roofFaceIndex: Record<string, number[]>;
  buildingIds: string[];
}

/** 底图棱线按需生成：远景（1km/2km 默认）不构建/不上传 552k 条边，近景或交互高亮时再计算。 */
interface SurfaceEdgeSet {
  major: Segment3[];
  minor: Segment3[];
  all: Segment3[];
}
const surfaceEdgeCache = new WeakMap<DecodedSurfaceModel, SurfaceEdgeSet>();
const buildingEdgeCache = new WeakMap<DecodedSurfaceModel, Map<string, Segment3[]>>();

/** 11.2 色板：屋面 #F5F7FA、墙面 #C6D0DA、地面更冷。 */
const BASE_RGB: Record<string, [number, number, number]> = {
  roof: [245, 247, 250],
  wall: [198, 208, 218],
  ground: [190, 203, 217],
};

function faceColorOf(semantic: string, tint: unknown, normal: Vec3): Rgba {
  // 兼容未来直接给颜色数组/十六进制基色；当前显示包 tint 为数值漫反射系数。
  const direct = Array.isArray(tint) || typeof tint === 'string' ? parseRgb(tint) : null;
  const base = direct ?? BASE_RGB[semantic] ?? BASE_RGB.roof;
  const len = normal ? Math.hypot(normal[0], normal[1], normal[2]) : 0;
  if (len > 1e-9) {
    // 视觉以源面法线为准：双光源 + 半球环境光（固定示意光，不是观测太阳/实时阴影）。
    const s = shadeRgb(normal);
    return [clampByte(base[0] * s[0]), clampByte(base[1] * s[1]), clampByte(base[2] * s[2]), 255];
  }
  // 法线退化时才退回后端 tint 倍率（fallback/校验）。
  const k = typeof tint === 'number' && Number.isFinite(tint) ? Math.max(0.5, Math.min(1, 0.5 + 0.55 * tint)) : 0.86;
  return [clampByte(base[0] * k), clampByte(base[1] * k), clampByte(base[2] * k), 255];
}

function quantKey(p: number[]): string {
  return `${Math.round(p[0] * 10)},${Math.round(p[1] * 10)},${Math.round(p[2] * 10)}`;
}

interface DecodedTilePart {
  faces: SurfaceFace[];
  buildings: DisplayBuildingMeta[];
  buildingIds: string[];
  facesByBuilding: Record<string, SurfaceFace[]>;
  roofFaceLocal: Record<string, number[]>;
}

/** 按瓦片对象缓存解码结果：瓦片分批到达时只解码新瓦片，避免重复解析/三角化前处理。 */
const tileDecodeCache = new WeakMap<DisplayTile, DecodedTilePart>();

function decodeTilePart(tileId: string, tile: DisplayTile): DecodedTilePart {
  const faces: SurfaceFace[] = [];
  const metas = Array.isArray(tile.buildings) ? tile.buildings : [];
  const buildings: DisplayBuildingMeta[] = [];
  const buildingIds: string[] = [];
  const seenBuild = new Set<string>();
  for (const m of metas) {
    if (m && typeof m.building_id === 'string' && !seenBuild.has(m.building_id)) {
      seenBuild.add(m.building_id);
      buildings.push(m);
      buildingIds.push(m.building_id);
    }
  }
  const facesByBuilding: Record<string, SurfaceFace[]> = {};
  const roofFaceLocal: Record<string, number[]> = {};
  const tileFaces = Array.isArray(tile.faces) ? tile.faces : [];
  for (let fi = 0; fi < tileFaces.length; fi++) {
    const f = tileFaces[fi];
    if (!f || !Array.isArray(f.rings) || f.rings.length === 0) continue;
    const rings = f.rings.filter((r) => Array.isArray(r) && r.length >= 3);
    if (rings.length === 0) continue;
    const meta = typeof f.building === 'number' ? metas[f.building] : undefined;
    const buildingId = meta?.building_id ?? `tile:${tileId}:${String(f.building ?? fi)}`;
    const semantic = String(f.semantic ?? 'roof');
    const hasSourceNormal =
      Array.isArray(f.normal) &&
      f.normal.length >= 3 &&
      f.normal.slice(0, 3).every((v) => typeof v === 'number' && Number.isFinite(v)) &&
      Math.hypot(f.normal[0] as number, f.normal[1] as number, f.normal[2] as number) > 1e-9;
    const normal: Vec3 = hasSourceNormal
      ? [f.normal![0] as number, f.normal![1] as number, f.normal![2] as number]
      : ringNormal3(rings[0]);
    const face: SurfaceFace = {
      rings,
      semantic,
      building_id: buildingId,
      roof_id: typeof f.roof_id === 'string' ? f.roof_id : null,
      render_mode: meta?.render_mode ?? null,
      source_lod: meta?.source_lod ?? f.lod ?? null,
      normal,
      color: faceColorOf(semantic, hasSourceNormal ? null : f.tint, normal),
      tile_id: tileId,
      area_m2: typeof f.area_m2 === 'number' ? f.area_m2 : null,
      part: f.part ?? null,
      surface: f.surface ?? null,
    };
    const idx = faces.length;
    faces.push(face);
    (facesByBuilding[buildingId] ??= []).push(face);
    if (face.roof_id) (roofFaceLocal[face.roof_id] ??= []).push(idx);
  }
  return { faces, buildings, buildingIds, facesByBuilding, roofFaceLocal };
}

function collectEdges(faces: SurfaceFace[]): SurfaceEdgeSet {
  const edgeMap = new Map<string, { seg: Segment3; major: boolean }>();
  for (const face of faces) {
    if (face.semantic === 'ground') continue;
    // 特征棱线（major）= 屋面边界（屋脊/檐口）或竖向墙角；其余水平墙线（minor）仅近景显示。
    for (const ring of face.rings) {
      const n = ring.length;
      for (let i = 0; i < n - 1; i++) {
        const a = ring[i];
        const b = ring[i + 1];
        const ka = quantKey(a);
        const kb = quantKey(b);
        if (ka === kb) continue;
        const key = ka < kb ? `${ka}|${kb}` : `${kb}|${ka}`;
        const az = a[2] ?? 0;
        const bz = b[2] ?? 0;
        const isMajor = face.semantic === 'roof' || Math.abs(az - bz) > 0.25;
        const existing = edgeMap.get(key);
        if (existing) {
          if (isMajor && !existing.major) existing.major = true;
          continue;
        }
        edgeMap.set(key, { seg: { source: [a[0], a[1], az], target: [b[0], b[1], bz] }, major: isMajor });
      }
    }
  }
  const all: Segment3[] = [];
  const major: Segment3[] = [];
  const minor: Segment3[] = [];
  for (const { seg, major: isMajor } of edgeMap.values()) {
    all.push(seg);
    if (isMajor) major.push(seg);
    else minor.push(seg);
  }
  return { all, major, minor };
}

/** 全局底图棱线（按需构建并缓存于模型；绝不画三角剖分线）。 */
export function getSurfaceEdges(model: DecodedSurfaceModel): SurfaceEdgeSet {
  let cached = surfaceEdgeCache.get(model);
  if (!cached) {
    cached = collectEdges(model.faces);
    surfaceEdgeCache.set(model, cached);
  }
  return cached;
}

/** 单栋建筑的边界线（筛选高亮/悬停/选中用；按建筑按需计算）。 */
export function getBuildingEdges(model: DecodedSurfaceModel, buildingId: string): Segment3[] {
  let map = buildingEdgeCache.get(model);
  if (!map) {
    map = new Map<string, Segment3[]>();
    buildingEdgeCache.set(model, map);
  }
  const cached = map.get(buildingId);
  if (cached) return cached;
  const segs = collectEdges(model.facesByBuilding[buildingId] ?? []).all;
  map.set(buildingId, segs);
  return segs;
}

/** 把已加载的显示瓦片解码/合并为面/索引（数据引用由调用方 memo 保持稳定；逐瓦片缓存）。 */
export function decodeSurfaceModel(
  tiles: Record<string, DisplayTile>,
  tileOrder: string[],
): DecodedSurfaceModel {
  const faces: SurfaceFace[] = [];
  const buildingsById: Record<string, DisplayBuildingMeta> = {};
  const facesByBuilding: Record<string, SurfaceFace[]> = {};
  const roofFaceIndex: Record<string, number[]> = {};
  const buildingSeen = new Set<string>();
  const buildingIds: string[] = [];

  for (const tileId of tileOrder) {
    const tile = tiles[tileId];
    if (!tile) continue;
    let part = tileDecodeCache.get(tile);
    if (!part) {
      part = decodeTilePart(tileId, tile);
      tileDecodeCache.set(tile, part);
    }
    const base = faces.length;
    for (const f of part.faces) faces.push(f);
    for (const m of part.buildings) {
      if (!buildingSeen.has(m.building_id)) {
        buildingSeen.add(m.building_id);
        buildingsById[m.building_id] = m;
        buildingIds.push(m.building_id);
      }
    }
    for (const [bid, list] of Object.entries(part.facesByBuilding)) {
      const target = (facesByBuilding[bid] ??= []);
      for (const f of list) target.push(f);
    }
    for (const [rid, idxs] of Object.entries(part.roofFaceLocal)) {
      const target = (roofFaceIndex[rid] ??= []);
      for (const i of idxs) target.push(base + i);
    }
  }
  return {
    faces,
    buildingsById,
    facesByBuilding,
    roofFaceIndex,
    buildingIds,
  };
}

export type SurfaceColorMode = 'real' | 'height' | 'quality';

export interface SurfaceLayerArgs {
  model: DecodedSurfaceModel;
  hoverBuildingId: string | null;
  selectedBuildingId: string | null;
  /** 需要按 roof_id 精确高亮的屋面（候选站点 / 被拒屋面 / 选中屋面）。 */
  highlightRoofIds: string[];
  highlightTone?: 'teal' | 'blue' | 'amber' | 'bad';
  /** 质量筛选高亮的建筑（源数据质量问题 / 缺高度 / 降级渲染）。 */
  filterBuildingIds?: Set<string> | null;
  filterTone?: Rgba;
  showEdges?: boolean;
  /** 显示着色模式（仅分析显示）：中性 / 屋面 NAP 高程 / 数据质量（真实 quality_flags）。 */
  colorMode?: SurfaceColorMode;
  /** 当前视图像素/米：用于远近景棱线层次（远景隐藏多数棱线，近景恢复）。 */
  pixelsPerMeter?: number;
  onClickFace?: (info: PickingInfo<SurfaceFace>) => void;
  onHoverFace?: (info: PickingInfo<SurfaceFace>) => void;
}

const TONE_RGBA: Record<string, { fill: Rgba; line: Rgba }> = {
  blue: { fill: [37, 99, 235, 64], line: [37, 99, 235, 255] },
  teal: { fill: [15, 118, 110, 96], line: [15, 118, 110, 255] },
  amber: { fill: [180, 83, 9, 80], line: [180, 83, 9, 255] },
  bad: { fill: [185, 28, 28, 88], line: [185, 28, 28, 255] },
};

/** 屋面 NAP 高程色带上限（m）；三案例实测 max ≤ 55.5 m，统一色带避免随瓦片加载漂移。 */
export const SURFACE_HEIGHT_NAP_MAX = 60;
const HEIGHT_MISSING_BASE: [number, number, number] = [148, 163, 184];

type SurfaceQualityClass = 'ok' | 'flag' | 'qfalse' | 'missing';
const QUALITY_BASE: Record<SurfaceQualityClass, [number, number, number]> = {
  ok: [203, 213, 225],
  flag: [217, 119, 6],
  qfalse: [185, 28, 28],
  missing: [180, 83, 9],
};

function surfaceQualityClass(meta: DisplayBuildingMeta | undefined): SurfaceQualityClass {
  if (!meta) return 'ok';
  const flags = Array.isArray(meta.quality_flags) ? meta.quality_flags : [];
  const rm = meta.render_mode ?? 'source_lod22';
  const roof = meta.roof_max_nap_m;
  const missing = roof === null || roof === undefined || !Number.isFinite(roof) || flags.includes('MISSING_HEIGHT') || rm === 'missing_height';
  if (missing) return 'missing';
  if (flags.includes('QUALITY_INDICATOR_FALSE')) return 'qfalse';
  if (flags.length > 0 || rm !== 'source_lod22') return 'flag';
  return 'ok';
}

function heightRampBase(nap: number | null | undefined): [number, number, number] {
  if (typeof nap !== 'number' || !Number.isFinite(nap)) return HEIGHT_MISSING_BASE;
  const t = Math.max(0, Math.min(1, nap / SURFACE_HEIGHT_NAP_MAX));
  return [Math.round(120 + 110 * t), Math.round(156 - 32 * t), Math.round(196 - 130 * t)];
}

function shaded(base: [number, number, number], normal: Vec3): Rgba {
  const s = shadeRgb(normal);
  return [clampByte(base[0] * s[0]), clampByte(base[1] * s[1]), clampByte(base[2] * s[2]), 255];
}

function faceColorForMode(f: SurfaceFace, mode: SurfaceColorMode, model: DecodedSurfaceModel): Rgba {
  if (mode === 'real') return f.color;
  const meta = model.buildingsById[f.building_id];
  if (mode === 'height') return shaded(heightRampBase(meta?.roof_max_nap_m), f.normal);
  return shaded(QUALITY_BASE[surfaceQualityClass(meta)], f.normal);
}

function smoothstep(edge0: number, edge1: number, x: number): number {
  const t = Math.max(0, Math.min(1, (x - edge0) / (edge1 - edge0)));
  return t * t * (3 - 2 * t);
}

export function buildSurfaceLayers(args: SurfaceLayerArgs): unknown[] {
  const {
    model,
    hoverBuildingId,
    selectedBuildingId,
    highlightRoofIds,
    highlightTone = 'teal',
    filterBuildingIds,
    filterTone = [180, 83, 9, 230],
    showEdges = true,
    colorMode = 'real',
    pixelsPerMeter = 1,
    onClickFace,
    onHoverFace,
  } = args;
  const layers: unknown[] = [];

  // 1) 真实语义面（每面一条记录；_full3d 仅在此处使用）
  //    中性模式直接读取解码时按源面法线预计算的颜色；分析模式按建筑元数据重着色（仅显示）。
  const getFillColor =
    colorMode === 'real'
      ? (f: SurfaceFace) => f.color
      : (f: SurfaceFace) => faceColorForMode(f, colorMode, model);
  layers.push(
    new SolidPolygonLayer<SurfaceFace>({
      id: 'city-surface-faces',
      data: model.faces,
      pickable: true,
      filled: true,
      extruded: false,
      wireframe: false,
      _full3d: true,
      getPolygon: (f) => f.rings as never,
      getFillColor,
      opacity: 1,
      onClick: onClickFace,
      onHover: onHoverFace,
      updateTriggers: { getFillColor: [colorMode] },
    }),
  );

  // 2) 特征棱线层次：远景隐藏多数棱线（仅保留交互高亮），近景恢复屋面/墙角/水平墙线。
  //    绝不画三角剖分线；线色比墙略深，宽度 0.5–1px 随缩放轻微变化。
  const majorOpacity = smoothstep(0.55, 0.95, pixelsPerMeter);
  const minorOpacity = smoothstep(1.15, 1.8, pixelsPerMeter);
  const wantMajor = showEdges && majorOpacity > 0.04;
  const wantMinor = showEdges && minorOpacity > 0.04;
  if (wantMajor || wantMinor) {
    const edgeSet = getSurfaceEdges(model);
    if (wantMajor && edgeSet.major.length > 0) {
      layers.push(
        new LineLayer<Segment3>({
          id: 'city-surface-edges-major',
          data: edgeSet.major,
          pickable: false,
          getSourcePosition: (d) => d.source,
          getTargetPosition: (d) => d.target,
          getColor: [112, 132, 152, Math.round(160 * majorOpacity)],
          getWidth: 0.6 + 0.25 * majorOpacity,
          widthUnits: 'pixels',
          widthMinPixels: 0.5,
          opacity: 1,
        }),
      );
    }
    if (wantMinor && edgeSet.minor.length > 0) {
      layers.push(
        new LineLayer<Segment3>({
          id: 'city-surface-edges-minor',
          data: edgeSet.minor,
          pickable: false,
          getSourcePosition: (d) => d.source,
          getTargetPosition: (d) => d.target,
          getColor: [132, 150, 170, Math.round(82 * minorOpacity)],
          getWidth: 0.5 + 0.18 * minorOpacity,
          widthUnits: 'pixels',
          widthMinPixels: 0.5,
          opacity: 1,
        }),
      );
    }
  }

  // 3) 质量筛选高亮（建筑边线）
  if (filterBuildingIds && filterBuildingIds.size > 0) {
    const segs: Segment3[] = [];
    for (const id of filterBuildingIds) {
      for (const s of getBuildingEdges(model, id)) segs.push(s);
    }
    if (segs.length > 0) {
      layers.push(
        new LineLayer<Segment3>({
          id: 'city-filter-edges',
          data: segs,
          pickable: false,
          getSourcePosition: (d) => d.source,
          getTargetPosition: (d) => d.target,
          getColor: filterTone,
          getWidth: 2,
          widthUnits: 'pixels',
        }),
      );
    }
  }

  // 4) 悬停：仅细描边
  if (hoverBuildingId && hoverBuildingId !== selectedBuildingId) {
    const segs = getBuildingEdges(model, hoverBuildingId);
    if (segs.length > 0) {
      layers.push(
        new LineLayer<Segment3>({
          id: 'city-hover-edges',
          data: segs,
          pickable: false,
          getSourcePosition: (d) => d.source,
          getTargetPosition: (d) => d.target,
          getColor: [20, 37, 58, 220],
          getWidth: 1.6,
          widthUnits: 'pixels',
        }),
      );
    }
  }

  // 5) 选中建筑：蓝色边线 + 屋面浅蓝覆盖
  if (selectedBuildingId) {
    const bFaces = model.facesByBuilding[selectedBuildingId] ?? [];
    const roofFaces = bFaces.filter((f) => f.semantic === 'roof');
    if (roofFaces.length > 0) {
      layers.push(
        new SolidPolygonLayer<SurfaceFace>({
          id: 'city-selected-faces',
          data: roofFaces,
          pickable: false,
          filled: true,
          extruded: false,
          _full3d: true,
          getPolygon: (f) => f.rings as never,
          getFillColor: TONE_RGBA.blue.fill,
        }),
      );
    }
    const segs = getBuildingEdges(model, selectedBuildingId);
    if (segs.length > 0) {
      layers.push(
        new LineLayer<Segment3>({
          id: 'city-selected-edges',
          data: segs,
          pickable: false,
          getSourcePosition: (d) => d.source,
          getTargetPosition: (d) => d.target,
          getColor: TONE_RGBA.blue.line,
          getWidth: 2.2,
          widthUnits: 'pixels',
        }),
      );
    }
  }

  // 6) 按 roof_id 精确高亮真实屋面（候选高亮 / 被拒屋面 / 屋面详情）
  if (highlightRoofIds.length > 0) {
    const idxSet = new Set<number>();
    for (const rid of highlightRoofIds) {
      for (const idx of model.roofFaceIndex[rid] ?? []) idxSet.add(idx);
    }
    const hFaces = [...idxSet].map((i) => model.faces[i]).filter(Boolean);
    const tone = TONE_RGBA[highlightTone] ?? TONE_RGBA.teal;
    if (hFaces.length > 0) {
      layers.push(
        new SolidPolygonLayer<SurfaceFace>({
          id: 'city-roof-highlight-faces',
          data: hFaces,
          pickable: false,
          filled: true,
          extruded: false,
          _full3d: true,
          getPolygon: (f) => f.rings as never,
          getFillColor: tone.fill,
        }),
      );
      const segs: Segment3[] = [];
      const seen = new Set<string>();
      for (const f of hFaces) {
        for (const ring of f.rings) {
          for (let i = 0; i < ring.length - 1; i++) {
            const a = ring[i];
            const b = ring[i + 1];
            const ka = quantKey(a);
            const kb = quantKey(b);
            const key = ka < kb ? `${ka}|${kb}` : `${kb}|${ka}`;
            if (seen.has(key)) continue;
            seen.add(key);
            segs.push({ source: [a[0], a[1], a[2] ?? 0], target: [b[0], b[1], b[2] ?? 0] });
          }
        }
      }
      layers.push(
        new LineLayer<Segment3>({
          id: 'city-roof-highlight-edges',
          data: segs,
          pickable: false,
          getSourcePosition: (d) => d.source,
          getTargetPosition: (d) => d.target,
          getColor: tone.line,
          getWidth: 2.6,
          widthUnits: 'pixels',
        }),
      );
    }
  }

  return layers;
}

// ---------------------------------------------------------------- 示意投影阴影（基于真实 footprint，非真实阴影）

export interface CastShadowPolygon {
  rings: number[][][];
  height_m: number;
}

/**
 * 低成本示意“落地阴影”：只用真实建筑 footprint_rd（保留孔洞/分块）+ 源 roof_max/ground 高度，
 * 沿固定光向水平偏移 height/tan(45°)=height 后落在统一参考地面 groundZ 上。
 * - 不补造几何；缺高度/缺地面高度的建筑跳过（不假设 0 或 3 m）。
 * - 这是固定光向的示意投影，不是观测太阳或实时阴影；参考面非 DEM。
 */
export function buildCastShadowPolygons(
  buildings: Building[],
  origin: Origin,
  groundZ: number,
): CastShadowPolygon[] {
  const out: CastShadowPolygon[] = [];
  const [dx, dy] = SHADOW_DIRECTION;
  for (const b of buildings) {
    const roof = b.roof_max_nap_m;
    const ground = b.ground_nap_m;
    if (typeof roof !== 'number' || !Number.isFinite(roof) || typeof ground !== 'number' || !Number.isFinite(ground)) continue;
    const height = roof - ground;
    if (!(height > 0.3)) continue;
    const offset = height * SHADOW_OFFSET_PER_M;
    const sx = dx * offset;
    const sy = dy * offset;
    const polys = polygonsOf(b.footprint_rd);
    for (const poly of polys) {
      const rings = poly.map((ring) =>
        ring.map((p) => [p[0] - origin[0] + sx, p[1] - origin[1] + sy, groundZ + 0.16]),
      );
      if (rings.length > 0 && rings[0].length >= 3) out.push({ rings, height_m: height });
    }
  }
  return out;
}

export function buildCastShadowLayer(shadows: CastShadowPolygon[]): unknown {
  return new PolygonLayer<CastShadowPolygon>({
    id: 'city-cast-shadows',
    data: shadows,
    pickable: false,
    stroked: false,
    filled: true,
    getPolygon: (d) => d.rings as never,
    getFillColor: [42, 62, 90, 30],
    opacity: 1,
  });
}

// ---------------------------------------------------------------- 降级：简化挤出（保留孔洞与分块）

export interface FallbackPrism {
  key: string;
  building_id: string;
  rings: Vec3[][];
  groundZ: number;
  height: number;
  missingHeight: boolean;
  flags: string[];
  agl: number;
  roofNap: number | null;
  groundNap: number | null;
}

export interface FallbackModel {
  prisms: FallbackPrism[];
  byId: Record<string, FallbackPrism[]>;
  ids: string[];
}

/**
 * 降级模型：由案例包 buildings 图层的轮廓 + 地面/屋面 NAP 生成挤出体。
 * 这是明确标注的“简化挤出（未构建显示资产）”，不是真实 LoD2.2 屋顶/墙面。
 */
export function buildFallbackModel(buildings: Building[], origin: Origin): FallbackModel {
  const prisms: FallbackPrism[] = [];
  const byId: Record<string, FallbackPrism[]> = {};
  const groundBase = 0;
  for (const b of buildings) {
    const polygons = polygonsOf(b.footprint_rd);
    if (polygons.length === 0) continue;
    const ground = b.ground_nap_m ?? groundBase;
    const roof = b.roof_max_nap_m;
    const missingHeight = roof === null;
    const height = missingHeight ? 0.4 : Math.max(0.4, roof - ground);
    const groundZ = ground - origin[2];
    polygons.forEach((rings, pi) => {
      const localRings: Vec3[][] = rings.map((ring) =>
        ring.map((p) => toLocal(origin, p[0], p[1], groundZ + origin[2]) as Vec3),
      );
      const prism: FallbackPrism = {
        key: `${b.building_id}#${pi}`,
        building_id: b.building_id,
        rings: localRings,
        groundZ,
        height,
        missingHeight,
        flags: b.quality_flags ?? [],
        agl: missingHeight || b.ground_nap_m === null ? 0 : (roof as number) - b.ground_nap_m,
        roofNap: roof,
        groundNap: b.ground_nap_m,
      };
      prisms.push(prism);
      (byId[b.building_id] ??= []).push(prism);
    });
  }
  return { prisms, byId, ids: Object.keys(byId) };
}

export function fallbackBuildingsMatching(
  model: FallbackModel,
  filter: 'all' | 'flagged' | 'missing_height' | 'degraded',
): string[] {
  if (filter === 'all') return [];
  const out: string[] = [];
  for (const id of model.ids) {
    const list = model.byId[id] ?? [];
    const first = list[0];
    if (!first) continue;
    if (filter === 'flagged' && first.flags.length === 0) continue;
    if (filter === 'missing_height' && !first.missingHeight) continue;
    if (filter === 'degraded' && !first.missingHeight && first.flags.length === 0) continue;
    out.push(id);
  }
  return out;
}

function heightColorRgba(agl: number): Rgba {
  // 低 → 高：冷蓝灰 → 橙（主动分析模式，带图例）
  const t = Math.max(0, Math.min(1, agl / 35));
  return [Math.round(120 + 110 * t), Math.round(156 - 32 * t), Math.round(196 - 130 * t), 235];
}

function qualityColorRgba(p: FallbackPrism): Rgba {
  if (p.missingHeight) return [180, 83, 9, 200];
  if (p.flags.length > 0) return [217, 119, 6, 200];
  return [203, 213, 225, 235];
}

export interface FallbackLayerArgs {
  model: FallbackModel;
  selectedBuildingId: string | null;
  hoverBuildingId: string | null;
  colorMode: 'real' | 'height' | 'quality';
  filterBuildingIds?: Set<string> | null;
  onClickBuilding?: (info: PickingInfo<FallbackPrism>) => void;
  onHoverBuilding?: (info: PickingInfo<FallbackPrism>) => void;
}

export function buildFallbackLayers(args: FallbackLayerArgs): unknown[] {
  const { model, selectedBuildingId, hoverBuildingId, colorMode, filterBuildingIds, onClickBuilding, onHoverBuilding } = args;
  const layers: unknown[] = [];
  layers.push(
    new PolygonLayer<FallbackPrism>({
      id: 'fallback-prisms',
      data: model.prisms,
      pickable: true,
      extruded: true,
      stroked: true,
      filled: true,
      wireframe: false,
      getPolygon: (d) => d.rings as never,
      getElevation: (d) => d.height,
      getFillColor: (d) => {
        if (colorMode === 'height') return heightColorRgba(d.agl);
        if (colorMode === 'quality') return qualityColorRgba(d);
        if (d.missingHeight) return [180, 83, 9, 160];
        return [237, 241, 245, 255];
      },
      getLineColor: (d) =>
        d.building_id === selectedBuildingId
          ? [37, 99, 235, 255]
          : d.building_id === hoverBuildingId
            ? [20, 37, 58, 230]
            : [124, 142, 162, 190],
      lineWidthMinPixels: 1,
      material: { ambient: 0.72, diffuse: 0.55, shininess: 0, specularColor: [0, 0, 0] },
      updateTriggers: {
        getFillColor: [colorMode],
        getLineColor: [selectedBuildingId, hoverBuildingId],
      },
      onClick: onClickBuilding,
      onHover: onHoverBuilding,
    }),
  );
  if (filterBuildingIds && filterBuildingIds.size > 0) {
    const segs: Segment3[] = [];
    for (const id of filterBuildingIds) {
      for (const p of model.byId[id] ?? []) {
        for (const ring of p.rings) {
          for (let i = 0; i < ring.length - 1; i++) {
            segs.push({ source: ring[i] as Vec3, target: ring[i + 1] as Vec3 });
          }
        }
      }
    }
    if (segs.length > 0) {
      layers.push(
        new LineLayer<Segment3>({
          id: 'fallback-filter-edges',
          data: segs,
          pickable: false,
          getSourcePosition: (d) => d.source,
          getTargetPosition: (d) => d.target,
          getColor: [180, 83, 9, 240],
          getWidth: 2,
          widthUnits: 'pixels',
        }),
      );
    }
  }
  return layers;
}

export { isClosedRing };
