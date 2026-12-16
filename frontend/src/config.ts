/**
 * 全局常量：数据源开关、署名与数据身份声明。
 * 坐标统一约定（FE-2）：全图使用 RD/NAP 局部米制（x = x_rd − ox, y = y_rd − oy, z = z_nap − oz），
 * 原点 ox/oy/oz 来自显示 manifest.origin_rd_nap；显示资产未构建时退回案例 bbox 中心 + 0 m NAP。
 * 本文件不再包含任何伪经纬度（WGS84）换算；对外地理导出由后端使用正式投影完成。
 */

const env = import.meta.env;

export const USE_MOCK = String(env.VITE_USE_MOCK ?? 'true').toLowerCase() !== 'false';
export const API_BASE = String(env.VITE_API_BASE ?? '/api/v1');

export const DATA_IDENTITY = '真实城市数据 + 合成需求';
export const DATA_IDENTITY_SHORT = '真实城市数据 · 合成订单 · 仅模型内评估';

/** 四条完整限制（收进“证据与限制”抽屉，常驻简版身份条）。 */
export const DATA_IDENTITY_NOTES: readonly string[] = [
  '建筑、人口网格与天气来自公开数据；配送需求是模型合成的，不是真实订单。',
  '自动提取的屋顶只满足所列几何条件，不证明产权、承载力、消防、通行或运营许可。',
  '人口暴露是代理指标，不是事故率、死亡率或放飞许可。',
  '本工具是规划仿真，不是航行服务；法定空域不作为自动放行判断。',
];

export interface AttributionItem {
  label: string;
  attribution: string;
  license: string;
  url: string;
  /** 是否仅用于 Amazon 验证模块（不在 Delft 地图常驻署名中出现）。 */
  amazonOnly?: boolean;
}

export const ATTRIBUTIONS: readonly AttributionItem[] = [
  {
    label: '三维建筑',
    attribution: '© 3DBAG by tudelft3d and 3DGI',
    license: 'CC BY 4.0',
    url: 'https://creativecommons.org/licenses/by/4.0/',
  },
  {
    label: '100 m 人口网格',
    attribution: '© CBS (Centraal Bureau voor de Statistiek) · vierkant100 · PDOK',
    license: 'CC BY 4.0',
    url: 'https://creativecommons.org/licenses/by/4.0/',
  },
  {
    label: '历史天气',
    attribution: 'Open-Meteo.com (historical weather API)',
    license: 'CC BY 4.0',
    url: 'https://creativecommons.org/licenses/by/4.0/',
  },
  {
    label: 'Amazon 验证集（仅验证模块）',
    attribution: 'Amazon Last Mile Routing Research Challenge',
    license: 'CC BY-NC 4.0',
    url: 'https://creativecommons.org/licenses/by-nc/4.0/',
    amazonOnly: true,
  },
];

/** 地图常驻紧凑署名（一行）。 */
export const MAP_ATTRIBUTION_SHORT = '© 3DBAG · © CBS · Open-Meteo（CC BY 4.0）· 无在线底图';

export const APP_TITLE = '低空物流网络规划实验室';
export const APP_SUBTITLE = 'Delft 真实样区 · 规划工作台';
