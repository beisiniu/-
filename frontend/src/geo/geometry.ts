/** 纯几何工具（2D 米制）。前端只用于渲染与 MOCK 派生，不用于任何安全判断。 */

export type Pt = [number, number];

export function polygonBBox(ring: number[][]): [number, number, number, number] {
  let minx = Infinity;
  let miny = Infinity;
  let maxx = -Infinity;
  let maxy = -Infinity;
  for (const p of ring) {
    if (p[0] < minx) minx = p[0];
    if (p[1] < miny) miny = p[1];
    if (p[0] > maxx) maxx = p[0];
    if (p[1] > maxy) maxy = p[1];
  }
  return [minx, miny, maxx, maxy];
}

export function pointInRing(x: number, y: number, ring: number[][]): boolean {
  let inside = false;
  for (let i = 0, j = ring.length - 1; i < ring.length; j = i++) {
    const xi = ring[i][0];
    const yi = ring[i][1];
    const xj = ring[j][0];
    const yj = ring[j][1];
    const intersect =
      yi > y !== yj > y && x < ((xj - xi) * (y - yi)) / (yj - yi === 0 ? 1e-12 : yj - yi) + xi;
    if (intersect) inside = !inside;
  }
  return inside;
}

export function distancePointToSegment(
  px: number,
  py: number,
  ax: number,
  ay: number,
  bx: number,
  by: number,
): number {
  const dx = bx - ax;
  const dy = by - ay;
  const len2 = dx * dx + dy * dy;
  let t = len2 === 0 ? 0 : ((px - ax) * dx + (py - ay) * dy) / len2;
  t = Math.max(0, Math.min(1, t));
  const cx = ax + t * dx;
  const cy = ay + t * dy;
  return Math.hypot(px - cx, py - cy);
}

export function distancePointToRing(x: number, y: number, ring: number[][]): number {
  let best = Infinity;
  for (let i = 0; i < ring.length - 1; i++) {
    const d = distancePointToSegment(x, y, ring[i][0], ring[i][1], ring[i + 1][0], ring[i + 1][1]);
    if (d < best) best = d;
  }
  return best;
}

/** 3D 折线长度（米）。 */
export function polylineLength3(points: number[][]): number {
  let total = 0;
  for (let i = 1; i < points.length; i++) {
    const a = points[i - 1];
    const b = points[i];
    total += Math.hypot(b[0] - a[0], b[1] - a[1], (b[2] ?? 0) - (a[2] ?? 0));
  }
  return total;
}

export function horizontalLength3(points: number[][]): number {
  let total = 0;
  for (let i = 1; i < points.length; i++) {
    total += Math.hypot(points[i][0] - points[i - 1][0], points[i][1] - points[i - 1][1]);
  }
  return total;
}

export function verticalLength3(points: number[][]): number {
  let total = 0;
  for (let i = 1; i < points.length; i++) {
    total += Math.abs((points[i][2] ?? 0) - (points[i - 1][2] ?? 0));
  }
  return total;
}

/** 沿 3D 折线按 0..1 进度取点（按 3D 弧长）。 */
export function pointAlongPolyline(points: number[][], progress: number): [number, number, number] {
  if (points.length === 0) return [0, 0, 0];
  if (points.length === 1) return [points[0][0], points[0][1], points[0][2] ?? 0];
  const total = polylineLength3(points);
  if (total <= 0) return [points[0][0], points[0][1], points[0][2] ?? 0];
  const target = Math.max(0, Math.min(1, progress)) * total;
  let acc = 0;
  for (let i = 1; i < points.length; i++) {
    const a = points[i - 1];
    const b = points[i];
    const seg = Math.hypot(b[0] - a[0], b[1] - a[1], (b[2] ?? 0) - (a[2] ?? 0));
    if (acc + seg >= target && seg > 0) {
      const t = (target - acc) / seg;
      return [
        a[0] + (b[0] - a[0]) * t,
        a[1] + (b[1] - a[1]) * t,
        (a[2] ?? 0) + ((b[2] ?? 0) - (a[2] ?? 0)) * t,
      ];
    }
    acc += seg;
  }
  const last = points[points.length - 1];
  return [last[0], last[1], last[2] ?? 0];
}

/** 沿折线按累计 3D 弧长采样 (distance, z) 剖面。 */
export function altitudeProfile(points: number[][]): Array<{ d: number; z: number }> {
  const out: Array<{ d: number; z: number }> = [];
  let acc = 0;
  if (points.length > 0) out.push({ d: 0, z: points[0][2] ?? 0 });
  for (let i = 1; i < points.length; i++) {
    const a = points[i - 1];
    const b = points[i];
    acc += Math.hypot(b[0] - a[0], b[1] - a[1], (b[2] ?? 0) - (a[2] ?? 0));
    out.push({ d: acc, z: b[2] ?? 0 });
  }
  return out;
}

/** 简单确定性哈希（FNV-1a），用于 mock 的 input_hash 标识。 */
export function fnv1a(input: string): string {
  let h = 0x811c9dc5;
  for (let i = 0; i < input.length; i++) {
    h ^= input.charCodeAt(i);
    h = Math.imul(h, 0x01000193);
  }
  return (h >>> 0).toString(16).padStart(8, '0');
}

/**
 * 取几何的第一个外环（Polygon → coordinates[0]；MultiPolygon → coordinates[0][0]）。
 * 只用于显示；不改动原始几何。
 */
export function outerRing(geometry: { type: string; coordinates: unknown }): number[][] {
  const c = geometry?.coordinates as unknown;
  if (!Array.isArray(c) || c.length === 0) return [];
  const first = c[0];
  if (!Array.isArray(first) || first.length === 0) return [];
  const a = first[0];
  if (Array.isArray(a) && Array.isArray(a[0]) && typeof (a[0] as unknown[])[0] === 'number') {
    // MultiPolygon：coordinates[0] 是 polygon，polygon[0] 是 ring
    return a as number[][];
  }
  return first as number[][];
}

/**
 * 显示用顶点抽稀（Douglas-Peucker，闭合环保持闭合）。
 * ⚠ 只用于渲染：任何安全/可行/暴露判断都不得使用抽稀后的几何。
 */
export function simplifyRing(ring: number[][], tolerance = 0.3, maxPoints = 160): number[][] {
  if (ring.length <= 5) return ring;
  const closed =
    ring[0][0] === ring[ring.length - 1][0] && ring[0][1] === ring[ring.length - 1][1];
  const pts = closed ? ring.slice(0, -1) : ring.slice();
  const keep = new Uint8Array(pts.length);
  keep[0] = 1;
  keep[pts.length - 1] = 1;
  const stack: Array<[number, number]> = [[0, pts.length - 1]];
  while (stack.length > 0) {
    const [a, b] = stack.pop() as [number, number];
    if (b <= a + 1) continue;
    let worst = -1;
    let worstD = tolerance;
    for (let i = a + 1; i < b; i++) {
      const d = distancePointToSegment(pts[i][0], pts[i][1], pts[a][0], pts[a][1], pts[b][0], pts[b][1]);
      if (d > worstD) {
        worstD = d;
        worst = i;
      }
    }
    if (worst >= 0) {
      keep[worst] = 1;
      stack.push([a, worst], [worst, b]);
    }
  }
  let out = pts.filter((_, i) => keep[i] === 1);
  if (out.length > maxPoints) {
    const step = Math.ceil(out.length / maxPoints);
    out = out.filter((_, i) => i % step === 0);
  }
  if (out.length < 3) out = pts.slice(0, 3);
  return closed ? [...out, out[0]] : out;
}

/** 确定性伪随机数（mulberry32）。 */
export function mulberry32(seed: number): () => number {
  let a = seed >>> 0;
  return () => {
    a |= 0;
    a = (a + 0x6d2b79f5) | 0;
    let t = Math.imul(a ^ (a >>> 15), 1 | a);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}


/** 3D 向量工具（显示着色用）。 */
export type Vec3 = [number, number, number];

/** Newell 法求多边形（可含重复闭合点）法线并归一化；退化返回 [0,0,1]。 */
export function ringNormal3(ring: number[][]): Vec3 {
  let nx = 0;
  let ny = 0;
  let nz = 0;
  const n = ring.length;
  for (let i = 0; i < n; i++) {
    const a = ring[i];
    const b = ring[(i + 1) % n];
    const ax = a[0];
    const ay = a[1];
    const az = a[2] ?? 0;
    const bx = b[0];
    const by = b[1];
    const bz = b[2] ?? 0;
    nx += (ay - by) * (az + bz);
    ny += (az - bz) * (ax + bx);
    nz += (ax - bx) * (ay + by);
  }
  const len = Math.hypot(nx, ny, nz);
  if (len < 1e-12) return [0, 0, 1];
  return [nx / len, ny / len, nz / len];
}

/**
 * 固定示意光（非观测太阳、非实时光追/阴影）：
 * - key light 来自西南上方（方位 SW、仰角 45°），与投影阴影共用同一方向；
 * - 半球环境光（sky / ground bounce）提供冷暖细微差；
 * - 补光来自东北上方（冷色），保证背光墙面仍可读、不出现纯黑背面。
 * 坐标约定：局部 Cartesian x=东、y=北、z=上；向量指向“光源”。
 */
function unit3(v: Vec3): Vec3 {
  const l = Math.hypot(v[0], v[1], v[2]) || 1;
  return [v[0] / l, v[1] / l, v[2] / l];
}

export const SHADE_ELEVATION_DEG = 45;
const SHADE_HORIZONTAL: Vec3 = unit3([-0.76, -0.65, 0]);
const SHADE_Z = Math.sin((SHADE_ELEVATION_DEG * Math.PI) / 180);
const SHADE_XY = Math.cos((SHADE_ELEVATION_DEG * Math.PI) / 180);
export const SHADE_LIGHT: Vec3 = [SHADE_HORIZONTAL[0] * SHADE_XY, SHADE_HORIZONTAL[1] * SHADE_XY, SHADE_Z];
export const SHADE_FILL: Vec3 = unit3([0.58, 0.46, 0.52]);
/** 光源水平方向的反向 = 阴影投射方向（东北向）；仰角 45° 时投影长度 = 高度。 */
export const SHADOW_DIRECTION: [number, number] = [-SHADE_HORIZONTAL[0], -SHADE_HORIZONTAL[1]];
export const SHADOW_OFFSET_PER_M = 1 / Math.tan((SHADE_ELEVATION_DEG * Math.PI) / 180);

export type RgbTriple = [number, number, number];

/**
 * 按源面法线返回 RGB 三通道光照倍率（0.5–1.0 附近；不产生 255 纯白过曝）。
 * 公式为示意性校准：hemisphere ambient + 冷补光 + 暖 key light，仅用于显示着色。
 */
export function shadeRgb(normal: Vec3 | null | undefined): RgbTriple {
  const n = normal ?? [0, 0, 1];
  const len = Math.hypot(n[0], n[1], n[2]);
  const nx = len > 1e-9 ? n[0] / len : 0;
  const ny = len > 1e-9 ? n[1] / len : 0;
  const nz = len > 1e-9 ? n[2] / len : 1;
  const sky = 0.5 + 0.5 * nz; // roof→1, wall→0.5, underside→0
  const amb = 0.67 + 0.08 * sky; // wall 0.71, roof 0.75
  const key = Math.max(0, nx * SHADE_LIGHT[0] + ny * SHADE_LIGHT[1] + nz * SHADE_LIGHT[2]);
  const fill = Math.max(0, nx * SHADE_FILL[0] + ny * SHADE_FILL[1] + nz * SHADE_FILL[2]);
  // 冷环境光 + 微暖主光 + 冷补光；背光面最低约 0.62，不会纯黑。
  const r = amb * 0.955 + key * 0.27 * 1.028 + fill * 0.1 * 0.94;
  const g = amb * 0.985 + key * 0.27 * 1.0 + fill * 0.1 * 0.98;
  const b = amb * 1.02 + key * 0.27 * 0.962 + fill * 0.1 * 1.04;
  const clamp = (v: number) => Math.max(0.55, Math.min(0.985, v));
  return [clamp(r), clamp(g), clamp(b)];
}

/** 兼容旧调用：亮度标量（新表面着色改用 shadeRgb 保留冷暖层次）。 */
export function shadeFactor(normal: Vec3 | null | undefined): number {
  const [r, g, b] = shadeRgb(normal);
  return (r + g + b) / 3;
}

/** 解析 '#rrggbb' 或 [r,g,b] 颜色 → [r,g,b]。 */
export function parseRgb(color: unknown): [number, number, number] | null {
  if (Array.isArray(color) && color.length >= 3 && color.slice(0, 3).every((v) => typeof v === 'number')) {
    return [color[0] as number, color[1] as number, color[2] as number];
  }
  if (typeof color === 'string') {
    const m = /^#?([0-9a-fA-F]{6})$/.exec(color.trim());
    if (m) {
      const v = parseInt(m[1], 16);
      return [(v >> 16) & 255, (v >> 8) & 255, v & 255];
    }
  }
  return null;
}

export function clampByte(v: number): number {
  return Math.max(0, Math.min(255, Math.round(v)));
}

/** 沿 3D 折线按弧长切分为虚线段（用于低暴露航线虚线；不改变折线几何，只影响线型）。 */
export function dashPolyline(points: number[][], dashM = 3.2, gapM = 2.2): Array<[number[], number[]]> {
  const segs: Array<[number[], number[]]> = [];
  if (points.length < 2) return segs;
  const period = dashM + gapM;
  const totalLen = polylineLength3(points);
  if (totalLen <= 0) return segs;
  const at = (target: number): number[] => pointAlongPolyline(points, target / totalLen);
  let t = 0;
  while (t < totalLen) {
    const a = t;
    const b = Math.min(totalLen, t + dashM);
    if (b - a > 1e-6) segs.push([at(a), at(b)]);
    t += period;
  }
  return segs;
}

/**
 * 完整提取多边形：返回 polygon 列表，每个 polygon 是 rings 列表（第一个外环，其余为孔洞）。
 * 支持 Polygon 与 MultiPolygon；不丢弃孔洞与后续分块（修正旧 outerRing 只取第一外环的问题）。
 */
export function polygonsOf(geometry: { type?: string; coordinates?: unknown } | null | undefined): number[][][][] {
  if (!geometry) return [];
  const { type, coordinates } = geometry;
  if (!Array.isArray(coordinates) || coordinates.length === 0) return [];
  const isRing = (r: unknown): r is number[][] =>
    Array.isArray(r) && r.length > 0 && Array.isArray(r[0]) && typeof r[0][0] === 'number';
  if (type === 'Polygon' || isRing(coordinates[0])) {
    const rings = (coordinates as unknown[]).filter(isRing);
    return rings.length > 0 ? [rings] : [];
  }
  if (type === 'MultiPolygon' || Array.isArray(coordinates[0])) {
    const out: number[][][][] = [];
    for (const poly of coordinates as unknown[]) {
      if (!Array.isArray(poly)) continue;
      const rings = poly.filter(isRing);
      if (rings.length > 0) out.push(rings);
    }
    return out;
  }
  return [];
}

/** 所有环（外环 + 孔洞 + 所有分块）的 bbox：[minx,miny,maxx,maxy]。 */
export function ringsBBox(rings: number[][][]): [number, number, number, number] {
  let minx = Infinity;
  let miny = Infinity;
  let maxx = -Infinity;
  let maxy = -Infinity;
  for (const ring of rings) {
    for (const p of ring) {
      if (p[0] < minx) minx = p[0];
      if (p[1] < miny) miny = p[1];
      if (p[0] > maxx) maxx = p[0];
      if (p[1] > maxy) maxy = p[1];
    }
  }
  return [minx, miny, maxx, maxy];
}

/** 判断线段集合是否闭合（首尾点相同）。 */
export function isClosedRing(ring: number[][]): boolean {
  if (ring.length < 2) return false;
  const a = ring[0];
  const b = ring[ring.length - 1];
  return Math.abs(a[0] - b[0]) < 1e-9 && Math.abs(a[1] - b[1]) < 1e-9;
}

/** 2D 环面积（m²，带符号）。 */
export function ringArea2(ring: number[][]): number {
  let s = 0;
  for (let i = 0, j = ring.length - 1; i < ring.length; j = i++) {
    s += (ring[j][0] - ring[i][0]) * (ring[j][1] + ring[i][1]);
  }
  return s / 2;
}

/** 简单 2D 点到折线最近距离与参数（用于剖面悬停定位/比例尺，不用于安全判断）。 */
export function nearestOnPolyline2D(
  points: Array<{ x: number; y: number }>,
  x: number,
  y: number,
): { index: number; t: number; dist: number } {
  let best = { index: 0, t: 0, dist: Infinity };
  for (let i = 1; i < points.length; i++) {
    const a = points[i - 1];
    const b = points[i];
    const dx = b.x - a.x;
    const dy = b.y - a.y;
    const len2 = dx * dx + dy * dy;
    let t = len2 === 0 ? 0 : ((x - a.x) * dx + (y - a.y) * dy) / len2;
    t = Math.max(0, Math.min(1, t));
    const d = Math.hypot(x - (a.x + t * dx), y - (a.y + t * dy));
    if (d < best.dist) best = { index: i, t, dist: d };
  }
  return best;
}
