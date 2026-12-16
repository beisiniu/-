/**
 * 坐标统一（FE-2）：RD New (EPSG:28992, 米) + NAP (米) → 局部笛卡尔米制。
 *
 *   x = x_rd − origin[0]；y = y_rd − origin[1]；z = z_nap − origin[2]
 *
 * 全图所有图层（显示瓦片、建筑轮廓、人口格、站点、接收点、航线、无人机、比例尺、选择、相机 fit）
 * 共用同一 origin（显示 manifest.origin_rd_nap；未构建显示资产时退回案例 bbox 中心 + 0 m NAP）。
 * 本文件不提供任何伪经纬度或 WGS84 转换；对外地理导出由后端使用正式投影。
 * 高程比例恒为 1（不做夸张）。
 */
import type { OrbitViewState } from '@deck.gl/core';

export type Origin = readonly [number, number, number];
export type Vec3 = [number, number, number];

/** RD + NAP → 局部笛卡尔 [x, y, z]（米；z 为相对 origin 的 NAP 高程）。 */
export function toLocal(origin: Origin, xRd: number, yRd: number, zNap = 0): Vec3 {
  return [xRd - origin[0], yRd - origin[1], zNap - origin[2]];
}

export function ringToLocal(origin: Origin, ring: number[][], zNap = 0): Vec3[] {
  return ring.map((p) => toLocal(origin, p[0], p[1], p[2] ?? zNap));
}

export function ringToLocalXyz(origin: Origin, ring: number[][]): Vec3[] {
  return ring.map((p) => toLocal(origin, p[0], p[1], p[2] ?? 0));
}

export function polylineToLocal(origin: Origin, pts: number[][]): Vec3[] {
  return pts.map((p) => toLocal(origin, p[0], p[1], p[2] ?? 0));
}

/** bbox（RD 米或局部米）中心原点。 */
export function originFromBbox(bbox: number[] | null | undefined): Origin {
  if (!bbox || bbox.length < 4) return [0, 0, 0];
  return [(bbox[0] + bbox[2]) / 2, (bbox[1] + bbox[3]) / 2, 0];
}

export interface FitOptions {
  /** 目标占画布最短边的比例（俯视 0.78；三维 0.70）。 */
  fill?: number;
  /** 仰角/倾角：俯视 0，三维约 50（自竖直向下计）。 */
  pitchDeg?: number;
  bearingDeg?: number;
  /** 预留边距（像素）：例如地图下方高度剖面或顶部工具条。 */
  padding?: { top?: number; right?: number; bottom?: number; left?: number };
}

/**
 * 计算 OrbitView 相机状态（局部米制，orbitAxis='Z'）。
 * deck.gl OrbitView：rotationX = 90 − pitch（90 = 正俯视；40 = 倾角 50°）；rotationOrbit = −bearing。
 * 像素/米 = 2^zoom（与画布高度无关，因为 OrbitViewport 以 height 归一化 common space）。
 */
export function fitOrbit(
  bboxLocal: [number, number, number, number],
  width: number,
  height: number,
  opts: FitOptions = {},
): OrbitViewState {
  const [minx, miny, maxx, maxy] = bboxLocal;
  const cx = (minx + maxx) / 2;
  const cy = (miny + maxy) / 2;
  const extentX = Math.max(1, maxx - minx);
  const extentY = Math.max(1, maxy - miny);
  const pitch = Math.max(0, Math.min(80, opts.pitchDeg ?? 0));
  const rad = (pitch * Math.PI) / 180;
  const pad = { top: 0, right: 0, bottom: 0, left: 0, ...(opts.padding ?? {}) };
  const availW = Math.max(60, width - pad.left - pad.right);
  const availH = Math.max(60, height - pad.top - pad.bottom);
  const fill = opts.fill ?? (pitch > 5 ? 0.7 : 0.78);
  // 倾斜时 y 方向被压缩 cos(pitch)，高度贡献 sin(pitch)（高程 span 约 40 m 量级，保守预留）
  const effY = extentY * Math.cos(rad) + 30 * Math.sin(rad);
  const pxPerMeter = Math.max(1e-3, Math.min(availW / extentX, availH / Math.max(1, effY)) * fill);
  const zoom = Math.log2(pxPerMeter);
  return {
    target: [cx, cy, 12],
    zoom,
    rotationX: 90 - pitch,
    rotationOrbit: -(opts.bearingDeg ?? 0),
  };
}

/** 当前视图 像素/米（OrbitViewport：zoom 0 时 1 米 = 1 像素，2^zoom 缩放）。 */
export function pixelsPerMeter(zoom: number): number {
  return Math.pow(2, zoom);
}
