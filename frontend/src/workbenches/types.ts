import type { ReactNode } from 'react';
import type { MapDrone, MapRouteSpec } from '../components/MapCanvas';

export type MapCoverage = Map<string, { covered: boolean; reason: string | null }>;

/** 每个工作台的 hook 返回的“插槽”：App Shell 负责把它们放进持续存在的地图容器与响应式面板。 */
export interface WorkbenchPanels {
  /** 左栏（参数/对象列表）；宽屏可独立滚动，主动作固定在其底部。 */
  left: ReactNode;
  /** 右栏（结果/详情）；宽屏常驻，中屏为抽屉，紧凑屏为“结果”视图。 */
  right: ReactNode;
  /** 当前主操作（窄屏底部常驻；宽/中屏固定在左栏底部）。 */
  primary: ReactNode;
  rightLabel?: string;
  mapRoutes?: MapRouteSpec[];
  mapDrones?: MapDrone[];
  mapCoverage?: MapCoverage | null;
  /** 地图内底部浮层（如 C 回放控制条）。 */
  mapOverlay?: ReactNode;
  /** 地图下方附加面板（如 C 高度剖面），宽/中屏显示。 */
  mapBottom?: ReactNode;
  mapReplayWarning?: string | null;
  mapBottomReserve?: number;
  /** D 工作台专用：二级导航 + 主内容 + 底部动作条。 */
  dNav?: ReactNode;
  dMain?: ReactNode;
  dDock?: ReactNode;
  dFull?: boolean;
}
