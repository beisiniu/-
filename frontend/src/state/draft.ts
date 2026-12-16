/**
 * 场景参数草稿（前端表单模型）。
 * 全部为教学/模型参数，界面上一律标 assumed；不是观测事实。
 *
 * 机型与物资默认值取自后端 src/lowair/presets.py（teaching_quad_2kg / parcel_small）；
 * 其余模板是前端显式标注的假设档位——后端不登记模板表，template_id 只是自由标签。
 */
import type { AircraftConfig, GoodsConfig, RoutePolicy, Scenario } from '../types/contract';

export interface ScenarioDraft {
  k: number;
  aircraftTemplateId: string;
  referenceGoodsId: string;
  /** 服务时间窗（秒）→ POST /scenarios 的 sla_s → Scenario.planning_sla_s。 */
  serviceWindowS: number;
  cruiseNapM: number;
  riskLambda: number;
  policy: RoutePolicy;
  ordersPer100ResidentsPerDay: number;
  /** 候选分层上限（后端 siting_config.candidate_cap）。60 = 教学默认；108 = 全部几何候选。 */
  candidateCap: number;
  // 进阶（同样 assumed）
  gridStepM: number;
  verticalClearanceM: number;
  bufferM: number;
  corridorHalfWidthM: number;
  allowUnknownPassage: boolean;
  unknownUpperBoundProxy: number | null;
  windSpeedMps: number;
  seed: number;
  // 容量约束（P1 静态容量版；全部为同一窗口内的假设任务数口径；MILP 为唯一可证明最优方法，基线/固定集合为容量可行启发式）
  /** 是否启用容量约束（→ siting_config.capacity_enabled）。 */
  capacityEnabled: boolean;
  /** 单站同一释放窗口内假设任务容量 C_i（→ siting_config.capacity_per_site_tasks）。 */
  capacityPerSiteTasks: number;
  /** 每百居民每日假设订单数（→ siting_config.capacity_orders_per_100_residents_per_day）。 */
  capacityOrdersPer100ResidentsPerDay: number;
  /** 容量窗口秒数（→ siting_config.capacity_window_s）。 */
  capacityWindowS: number;
  /** 历史场景使用了非内置机型/物资时的冻结配置（只读展示；场景模板仍在模板表内时为空）。 */
  customAircraft?: AircraftConfig;
  customGoods?: GoodsConfig;
}

export const AIRCRAFT_TEMPLATES: AircraftConfig[] = [
  {
    template_id: 'teaching_quad_2kg',
    cruise_speed_mps: 15,
    climb_rate_mps: 3,
    descent_rate_mps: 3,
    takeoff_s: 20,
    landing_s: 20,
    turnaround_s: 120,
    loading_s: 90,
    handover_s: 60,
    endurance_s: 1800,
    reserve_ratio: 0.2,
    max_payload_kg: 2,
    max_wind_mps: 10,
    fleet_per_site: 2,
  },
  {
    template_id: 'assumed_quad_5kg',
    cruise_speed_mps: 13,
    climb_rate_mps: 2,
    descent_rate_mps: 2.5,
    takeoff_s: 30,
    landing_s: 35,
    turnaround_s: 180,
    loading_s: 150,
    handover_s: 90,
    endurance_s: 2400,
    reserve_ratio: 0.25,
    max_payload_kg: 5,
    max_wind_mps: 10,
    fleet_per_site: 2,
  },
  {
    template_id: 'assumed_hex_1.5kg',
    cruise_speed_mps: 18,
    climb_rate_mps: 4,
    descent_rate_mps: 3,
    takeoff_s: 15,
    landing_s: 20,
    turnaround_s: 90,
    loading_s: 60,
    handover_s: 45,
    endurance_s: 1500,
    reserve_ratio: 0.2,
    max_payload_kg: 1.5,
    max_wind_mps: 12,
    fleet_per_site: 2,
  },
];

export const GOODS_TEMPLATES: GoodsConfig[] = [
  { reference_goods_id: 'parcel_small', mass_kg_assumed: 0.8, volume_cm3_assumed: 8000, evidence_status: 'assumed' },
  { reference_goods_id: 'assumed_parcel_medium', mass_kg_assumed: 2.5, volume_cm3_assumed: 12000, evidence_status: 'assumed' },
  { reference_goods_id: 'assumed_parcel_large', mass_kg_assumed: 4.5, volume_cm3_assumed: 24000, evidence_status: 'assumed' },
];

/** 后端教学默认：sla_s=3600、orders_per_100_residents_per_day=4、cruise 40 m NAP、grid 5 m、K=2、cap 60。 */
export const DEFAULT_DRAFT: ScenarioDraft = {
  k: 2,
  aircraftTemplateId: 'teaching_quad_2kg',
  referenceGoodsId: 'parcel_small',
  serviceWindowS: 3600,
  cruiseNapM: 40,
  riskLambda: 3,
  policy: 'shortest',
  ordersPer100ResidentsPerDay: 4,
  candidateCap: 60,
  gridStepM: 5,
  verticalClearanceM: 5,
  bufferM: 3,
  corridorHalfWidthM: 25,
  allowUnknownPassage: false,
  unknownUpperBoundProxy: null,
  windSpeedMps: 8.63,
  seed: 0,
  capacityEnabled: false,
  capacityPerSiteTasks: 6,
  capacityOrdersPer100ResidentsPerDay: 4,
  capacityWindowS: 28800,
};

export function aircraftOf(draft: ScenarioDraft): AircraftConfig {
  return (
    AIRCRAFT_TEMPLATES.find((t) => t.template_id === draft.aircraftTemplateId) ??
    (draft.customAircraft && draft.customAircraft.template_id === draft.aircraftTemplateId
      ? draft.customAircraft
      : AIRCRAFT_TEMPLATES[0])
  );
}

export function goodsOf(draft: ScenarioDraft): GoodsConfig {
  return (
    GOODS_TEMPLATES.find((g) => g.reference_goods_id === draft.referenceGoodsId) ??
    (draft.customGoods && draft.customGoods.reference_goods_id === draft.referenceGoodsId
      ? draft.customGoods
      : GOODS_TEMPLATES[0])
  );
}

/** 由冻结场景还原草稿（历史场景恢复）：冻结参数原样填入，便于查看与“复制为新场景编辑”。 */
export function scenarioToDraft(scenario: Scenario, ordersPer100?: number | null): ScenarioDraft {
  const a = scenario.aircraft_config;
  const g = scenario.goods_config;
  const rc = scenario.route_config;
  const sc = scenario.siting_config;
  const templatesHasA = AIRCRAFT_TEMPLATES.some((t) => t.template_id === a.template_id);
  const templatesHasG = GOODS_TEMPLATES.some((t) => t.reference_goods_id === g.reference_goods_id);
  return {
    ...DEFAULT_DRAFT,
    k: sc.k_max,
    aircraftTemplateId: a.template_id,
    referenceGoodsId: g.reference_goods_id,
    customAircraft: templatesHasA ? undefined : { ...a },
    customGoods: templatesHasG ? undefined : { ...g },
    serviceWindowS: scenario.planning_sla_s ?? DEFAULT_DRAFT.serviceWindowS,
    cruiseNapM: rc.cruise_nap_m,
    riskLambda: rc.risk_lambda,
    policy: rc.policy,
    ordersPer100ResidentsPerDay:
      typeof ordersPer100 === 'number' && Number.isFinite(ordersPer100)
        ? ordersPer100
        : DEFAULT_DRAFT.ordersPer100ResidentsPerDay,
    candidateCap: sc.candidate_cap,
    gridStepM: rc.grid_step_m,
    verticalClearanceM: rc.vertical_clearance_m,
    bufferM: rc.buffer_m,
    corridorHalfWidthM: rc.corridor_half_width_m,
    allowUnknownPassage: rc.allow_unknown_passage,
    unknownUpperBoundProxy: rc.unknown_upper_bound_proxy,
    windSpeedMps: scenario.weather_snapshot.wind_speed_mps,
    seed: scenario.seed,
    capacityEnabled: sc.capacity_enabled,
    capacityPerSiteTasks: sc.capacity_per_site_tasks ?? DEFAULT_DRAFT.capacityPerSiteTasks,
    capacityOrdersPer100ResidentsPerDay:
      sc.capacity_orders_per_100_residents_per_day ?? DEFAULT_DRAFT.capacityOrdersPer100ResidentsPerDay,
    capacityWindowS: sc.capacity_window_s,
  };
}

export interface DraftDiffItem {
  key: keyof ScenarioDraft;
  label: string;
  from: string;
  to: string;
}

function fmtDiffVal(v: unknown, unit = ''): string {
  if (v === null || v === undefined) return '未设置';
  if (typeof v === 'boolean') return v ? '开启' : '关闭';
  if (typeof v === 'number') return `${Number.isInteger(v) ? v : Number(v.toFixed(2))}${unit}`;
  return `${String(v)}${unit}`;
}

/**
 * 草稿 vs 已应用参数快照 的差异摘要（R06）。
 * applied 为 null（尚未创建场景）时返回空：此时没有下游结果需要保护。
 */
export function diffDraft(draft: ScenarioDraft, applied: ScenarioDraft | null): DraftDiffItem[] {
  if (!applied) return [];
  const items: DraftDiffItem[] = [];
  const add = (key: keyof ScenarioDraft, label: string, a: unknown, b: unknown, unit = '') => {
    if (a !== b) items.push({ key, label, from: fmtDiffVal(a, unit), to: fmtDiffVal(b, unit) });
  };
  add('k', '站数 K', applied.k, draft.k, ' 个');
  add('aircraftTemplateId', '机型', applied.aircraftTemplateId, draft.aircraftTemplateId);
  add('referenceGoodsId', '物资', applied.referenceGoodsId, draft.referenceGoodsId);
  add('serviceWindowS', '服务时间窗', applied.serviceWindowS, draft.serviceWindowS, ' s');
  add('cruiseNapM', '巡航高程', applied.cruiseNapM, draft.cruiseNapM, ' m NAP');
  add('policy', '路径策略', applied.policy, draft.policy);
  add('riskLambda', '风险权重 λ', applied.riskLambda, draft.riskLambda);
  // 需求强度只作用于下一次任务集生成，不冻结进场景/网络，故不列入“未应用修改”守卫（见 C 页需求强度输入）。
  add('windSpeedMps', '风速', applied.windSpeedMps, draft.windSpeedMps, ' m/s');
  add('candidateCap', '候选上限', applied.candidateCap, draft.candidateCap);
  add('gridStepM', '栅格步长', applied.gridStepM, draft.gridStepM, ' m');
  add('verticalClearanceM', '竖直净空', applied.verticalClearanceM, draft.verticalClearanceM, ' m');
  add('bufferM', '水平缓冲', applied.bufferM, draft.bufferM, ' m');
  add('corridorHalfWidthM', '走廊半宽', applied.corridorHalfWidthM, draft.corridorHalfWidthM, ' m');
  add('allowUnknownPassage', '允许通过 unknown 人口区', applied.allowUnknownPassage, draft.allowUnknownPassage);
  add('unknownUpperBoundProxy', 'unknown 上界代理', applied.unknownUpperBoundProxy, draft.unknownUpperBoundProxy, ' 人/km²');
  add('seed', '随机种子', applied.seed, draft.seed);
  add('capacityEnabled', '容量约束', applied.capacityEnabled, draft.capacityEnabled);
  add('capacityPerSiteTasks', '单站容量', applied.capacityPerSiteTasks, draft.capacityPerSiteTasks, ' 任务/窗口');
  add('capacityOrdersPer100ResidentsPerDay', '容量口径强度', applied.capacityOrdersPer100ResidentsPerDay, draft.capacityOrdersPer100ResidentsPerDay);
  add('capacityWindowS', '容量窗口', applied.capacityWindowS, draft.capacityWindowS, ' s');
  return items;
}
