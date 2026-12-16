"""服务矩阵：求解器的唯一输入来源，全部派生自冻结的 NetworkResult。

规则（03 契约 §5.1）：
- ``a_ij = 1`` 仅当 ``ServiceEdge.eligible`` 为真且 ``delivery_s_without_queue`` 可用；
- ``t_ij = delivery_s_without_queue``（不含队列的规划交付秒数）；
- ``w_j = DemandCell.demand_weight``；
- 求解器内**不重新生成路线**，也不修改任何输入对象（NetworkResult 为冻结模型，
  但其内部 list 仍可能被原地修改，因此本模块只做只读遍历并新建容器）。

索引约定：候选与需求都按 ID 升序排列，使并列判据“按 ID”天然确定。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Iterable, Mapping, Optional

import numpy as np

from ..schemas import ErrorCode, LowairError, ServiceMode, SitingConfig
from ..schemas.results import NetworkResult
from ..simulation.tasks import expected_orders_for_basis

#: eligible 边缺少交付时间，无法进入目标函数
CODE_MISSING_DELIVERY_TIME = "MISSING_DELIVERY_TIME"
#: eligible 边的交付时间为负或非有限
CODE_INVALID_DELIVERY_TIME = "INVALID_DELIVERY_TIME"
#: 停站决策：发运站失效导致该边被排除
CODE_OUTAGE_DISPATCH_SITE = "OUTAGE_DISPATCH_SITE"
#: 停站决策：接收屋顶整体不可用导致该边被排除
CODE_OUTAGE_RECEIVER_UNAVAILABLE = "OUTAGE_RECEIVER_UNAVAILABLE"

#: 浮点权重整数化后允许的最大绝对值（float64 可精确表示的整数范围）
MAX_SAFE_SCALED_WEIGHT = float(2**53)

#: 需求口径声明（D1）：当天全部订单集中在释放窗口内释放；窗口长度不是强度缩放系数。
DEMAND_WINDOW_MODEL = "full_day_orders_released_in_window"


def capacity_parameters(
    siting_config: SitingConfig,
) -> Optional[tuple[float, float, float]]:
    """校验并返回容量参数 ``(C_i 单站容量任务数, 每百居民每日假设订单数, 窗口秒数)``。

    03 契约 §5.2（P1 容量版）：``capacity_enabled=True`` 时两个参数必须显式给出且为正，
    否则一律 ``VALIDATION_ERROR``，绝不静默忽略容量约束；未启用时返回 ``None``。
    """

    if not siting_config.capacity_enabled:
        return None
    problems: list[str] = []
    cap = siting_config.capacity_per_site_tasks
    if cap is None or not math.isfinite(float(cap)) or float(cap) <= 0.0:
        problems.append(
            "capacity_per_site_tasks 必须为正数（同一释放窗口内单站假设任务容量 C_i）"
        )
    orders = siting_config.capacity_orders_per_100_residents_per_day
    if orders is None or not math.isfinite(float(orders)) or float(orders) <= 0.0:
        problems.append(
            "capacity_orders_per_100_residents_per_day 必须为正数（每百居民每日假设订单数）"
        )
    window = siting_config.capacity_window_s
    if window is None or not math.isfinite(float(window)) or float(window) <= 0.0:
        problems.append("capacity_window_s 必须为正数（释放窗口秒数）")
    if problems:
        raise LowairError(
            ErrorCode.VALIDATION_ERROR,
            "启用容量约束时必须提供正的容量参数：" + "；".join(problems),
            {"capacity_enabled": True},
        )
    return float(cap), float(orders), float(window)


def cell_tasks_in_window(
    weights: np.ndarray, orders_per_100_residents_per_day: float, window_s: float
) -> np.ndarray:
    """格级假设任务数 q_j（同一释放窗口内、按网格整组日需求不可拆分）。

    统一口径（D1）：``q_j = expected_orders_for_basis(demand_weight_j, orders)``
    ``= demand_weight_j / 100 × capacity_orders_per_100_residents_per_day``。
    当天全部订单集中在释放窗口内释放，``orders_per_100_residents_per_day`` 是每 100 居民
    整个释放窗口（当天）的假设订单数，``window_s`` **只作口径声明**（应与场景模拟释放
    窗口一致），不再参与缩放（旧公式乘 ``window_s/86400`` 是 bug）。

    ``demand_weight_j`` 是人口×clip_fraction（人）；q_j 与 C_i 都是假设任务数，
    不是人口权重 w_j，也不是观测订单。参数签名保持向后兼容。
    """

    _ = float(window_s)  # 只作口径声明，不参与缩放
    values = np.asarray(weights, dtype=float)
    return np.array(
        [
            expected_orders_for_basis(float(weight), orders_per_100_residents_per_day)
            for weight in values.ravel()
        ],
        dtype=float,
    ).reshape(values.shape)


@dataclass(frozen=True)
class ServiceMatrix:
    """只读服务矩阵及其派生索引。"""

    candidate_ids: tuple[str, ...]
    cell_ids: tuple[str, ...]
    eligible: np.ndarray  # (m, n) bool，a_ij
    time_s: np.ndarray  # (m, n) float64，不可用处为 +inf
    weights: np.ndarray  # (n,) 原始需求权重 w_j
    scaled_weights: np.ndarray  # (n,) weight_scale 整数化后的权重
    weight_scale: int
    weight_rounding_error: float  # 整数化引入的最大绝对误差（原始权重单位）
    costs: Optional[np.ndarray]  # (m,) 假设建设成本；任一候选缺失则为 None
    selectable: np.ndarray  # (m,) bool，未停用
    forced: np.ndarray  # (m,) bool，强制入选
    receiver_ids: tuple[Optional[str], ...]  # (n,)
    modes: Mapping[tuple[int, int], ServiceMode]  # (i, j) -> service_mode
    cell_edge_codes: Mapping[str, tuple[str, ...]]  # cell_id -> 该格被拒边的 reason_codes
    cells_with_edges: frozenset[str]  # 网络中至少有一条边记录的 cell_id
    excluded_candidate_ids: frozenset[str]
    excluded_receiver_ids: frozenset[str]
    cell_excluded_codes: Mapping[str, tuple[str, ...]]  # 因停站被排除的边所影响的 cell
    warnings: tuple[str, ...]
    # ---- 容量约束（P1，静态；仅 capacity_enabled=True 时非空） ----
    cell_tasks: Optional[np.ndarray] = None  # (n,) q_j：释放窗口内假设任务数
    site_capacity_tasks: Optional[float] = None  # C_i：单站同一窗口内假设容量（各站相同）
    capacity_orders_per_100_residents_per_day: Optional[float] = None
    capacity_window_s: Optional[float] = None
    #: D1 需求口径声明（capacity_window_s 只作声明，不参与缩放）
    demand_window_model: str = DEMAND_WINDOW_MODEL

    # ---- 维度与索引 -------------------------------------------------
    @property
    def m(self) -> int:
        return len(self.candidate_ids)

    @property
    def n(self) -> int:
        return len(self.cell_ids)

    @property
    def capacity_enabled(self) -> bool:
        return self.cell_tasks is not None and self.site_capacity_tasks is not None

    def candidate_index(self, site_id: str) -> int:
        try:
            return self.candidate_ids.index(site_id)
        except ValueError as exc:  # pragma: no cover - 调用方已校验
            raise LowairError(
                ErrorCode.STALE_INPUT, f"候选站点不在当前网络中：{site_id}"
            ) from exc

    def cell_index(self, cell_id: str) -> int:
        try:
            return self.cell_ids.index(cell_id)
        except ValueError as exc:  # pragma: no cover - 调用方已校验
            raise LowairError(
                ErrorCode.STALE_INPUT, f"需求网格不在当前网络中：{cell_id}"
            ) from exc

    # ---- 权重 -------------------------------------------------------
    @property
    def total_weight(self) -> float:
        return float(self.weights.sum())

    @property
    def total_scaled_weight(self) -> float:
        return float(self.scaled_weights.sum())

    @property
    def cost_available(self) -> bool:
        return self.costs is not None

    # ---- 可覆盖性 ---------------------------------------------------
    def eligible_selectable(self) -> np.ndarray:
        """(m, n) bool：仅保留未停用候选的可用边。"""
        return self.eligible & self.selectable[:, None]

    def coverable_mask(self) -> np.ndarray:
        """(n,) bool：至少存在一个未停用候选可服务该格。"""
        if self.m == 0:
            return np.zeros(self.n, dtype=bool)
        return self.eligible_selectable().any(axis=0)

    @property
    def coverable_scaled_weight(self) -> float:
        return float(self.scaled_weights[self.coverable_mask()].sum())

    @property
    def coverable_weight(self) -> float:
        return float(self.weights[self.coverable_mask()].sum())


def _check_unique(ids: Iterable[str], kind: str) -> None:
    seen: set[str] = set()
    for item in ids:
        if item in seen:
            raise LowairError(
                ErrorCode.VALIDATION_ERROR, f"{kind} 存在重复 ID：{item}"
            )
        seen.add(item)


def _resolve_site_flags(
    candidate_ids: tuple[str, ...],
    forced_sites: Iterable[str],
    disabled_sites: Iterable[str],
) -> tuple[np.ndarray, np.ndarray]:
    known = set(candidate_ids)
    forced = tuple(forced_sites)
    disabled = tuple(disabled_sites)
    unknown = sorted({s for s in (*forced, *disabled) if s not in known})
    if unknown:
        raise LowairError(
            ErrorCode.STALE_INPUT,
            "siting_config 引用了当前候选集中不存在的站点："
            + ",".join(unknown)
            + "；请使用与该网络一致的场景配置。",
            {"unknown_site_ids": unknown},
        )
    overlap = sorted(set(forced) & set(disabled))
    if overlap:
        raise LowairError(
            ErrorCode.VALIDATION_ERROR,
            "同一站点不能同时被强制与停用：" + ",".join(overlap),
            {"conflicting_site_ids": overlap},
        )
    forced_mask = np.array([cid in set(forced) for cid in candidate_ids], dtype=bool)
    disabled_mask = np.array(
        [cid in set(disabled) for cid in candidate_ids], dtype=bool
    )
    return forced_mask, ~disabled_mask


def build_service_matrix(
    network: NetworkResult,
    siting_config: SitingConfig,
    *,
    excluded_candidate_ids: Iterable[str] = (),
    excluded_receiver_ids: Iterable[str] = (),
) -> ServiceMatrix:
    """从冻结网络派生服务矩阵；不修改 ``network`` 的任何内容。

    ``excluded_candidate_ids`` / ``excluded_receiver_ids`` 仅供停站决策使用：
    它们在派生阶段排除边，而不是修改输入对象。
    """

    if siting_config.weight_scale <= 0:
        raise LowairError(
            ErrorCode.VALIDATION_ERROR,
            f"weight_scale 必须为正整数，收到 {siting_config.weight_scale}",
        )

    candidates = sorted(network.candidates, key=lambda site: site.site_id)
    cells = sorted(network.cells, key=lambda cell: cell.cell_id)
    candidate_ids = tuple(site.site_id for site in candidates)
    cell_ids = tuple(cell.cell_id for cell in cells)
    _check_unique(candidate_ids, "候选站点")
    _check_unique(cell_ids, "需求网格")

    forced_mask, selectable = _resolve_site_flags(
        candidate_ids, siting_config.forced_sites, siting_config.disabled_sites
    )

    m, n = len(candidate_ids), len(cell_ids)
    eligible = np.zeros((m, n), dtype=bool)
    time_s = np.full((m, n), np.inf, dtype=float)
    modes: dict[tuple[int, int], ServiceMode] = {}
    warnings: list[str] = []

    excluded_candidates = frozenset(excluded_candidate_ids)
    excluded_receivers = frozenset(excluded_receiver_ids)
    cand_index = {cid: i for i, cid in enumerate(candidate_ids)}
    cell_index = {cid: j for j, cid in enumerate(cell_ids)}

    cell_codes: dict[str, set[str]] = {}
    cell_excluded: dict[str, set[str]] = {}
    cells_with_edges: set[str] = set()
    best_time: dict[tuple[int, int], float] = {}

    for edge in network.edges:
        ci = cand_index.get(edge.candidate_id)
        ji = cell_index.get(edge.cell_id)
        if ci is None or ji is None:
            warnings.append(
                "忽略引用了未知候选或未知需求的边："
                f"candidate_id={edge.candidate_id}, cell_id={edge.cell_id}"
            )
            continue
        if edge.candidate_id in excluded_candidates:
            cell_excluded.setdefault(edge.cell_id, set()).add(CODE_OUTAGE_DISPATCH_SITE)
            continue
        if edge.receiver_id is not None and edge.receiver_id in excluded_receivers:
            cell_excluded.setdefault(edge.cell_id, set()).add(
                CODE_OUTAGE_RECEIVER_UNAVAILABLE
            )
            continue

        cells_with_edges.add(edge.cell_id)
        if not edge.eligible:
            bucket = cell_codes.setdefault(edge.cell_id, set())
            bucket.update(str(code) for code in edge.reason_codes)
            continue

        value = edge.delivery_s_without_queue
        if value is None:
            warnings.append(
                "eligible 边缺少 delivery_s_without_queue，按不可用处理："
                f"candidate_id={edge.candidate_id}, cell_id={edge.cell_id}"
            )
            cell_codes.setdefault(edge.cell_id, set()).add(CODE_MISSING_DELIVERY_TIME)
            continue
        if not math.isfinite(value) or value < 0.0:
            warnings.append(
                "eligible 边的 delivery_s_without_queue 非有限或为负，按不可用处理："
                f"candidate_id={edge.candidate_id}, cell_id={edge.cell_id}"
            )
            cell_codes.setdefault(edge.cell_id, set()).add(CODE_INVALID_DELIVERY_TIME)
            continue

        key = (ci, ji)
        previous = best_time.get(key)
        if previous is None:
            best_time[key] = value
            modes[key] = edge.service_mode
        elif value < previous - 1e-12:
            warnings.append(
                "同一候选-需求对存在多条 eligible 边，取最短交付时间："
                f"candidate_id={edge.candidate_id}, cell_id={edge.cell_id}"
            )
            best_time[key] = value
            modes[key] = edge.service_mode
        else:
            warnings.append(
                "同一候选-需求对存在多条 eligible 边，保留已有最短时间："
                f"candidate_id={edge.candidate_id}, cell_id={edge.cell_id}"
            )

    for (ci, ji), value in best_time.items():
        eligible[ci, ji] = True
        time_s[ci, ji] = value

    weights = np.array([float(cell.demand_weight) for cell in cells], dtype=float)
    if np.any(weights < 0.0):
        bad = [cell_ids[j] for j in np.flatnonzero(weights < 0.0)]
        raise LowairError(
            ErrorCode.VALIDATION_ERROR,
            "demand_weight 不能为负：" + ",".join(bad[:10]),
            {"cell_ids": bad},
        )
    if not np.all(np.isfinite(weights)):  # pragma: no cover - pydantic 已拦截
        raise LowairError(ErrorCode.VALIDATION_ERROR, "demand_weight 必须为有限值")

    scale = int(siting_config.weight_scale)
    raw_scaled = weights * scale
    scaled_weights = np.rint(raw_scaled)
    if float(np.max(np.abs(scaled_weights), initial=0.0)) > MAX_SAFE_SCALED_WEIGHT:
        raise LowairError(
            ErrorCode.VALIDATION_ERROR,
            "weight_scale 过大，整数化权重超出 float64 精确整数范围",
            {"weight_scale": scale, "max_weight": float(weights.max(initial=0.0))},
        )
    rounding_error = (
        float(np.max(np.abs(raw_scaled - scaled_weights), initial=0.0)) / scale
    )
    total_raw = float(weights.sum())
    total_scaled = float(scaled_weights.sum())
    if total_raw > 0.0 and total_scaled <= 0.0:
        raise LowairError(
            ErrorCode.VALIDATION_ERROR,
            "weight_scale 过小：非零需求权重整数化后全部为 0，覆盖目标将退化",
            {"weight_scale": scale, "total_weight": total_raw},
        )

    cost_values = [site.cost_assumed for site in candidates]
    if any(value is None for value in cost_values):
        costs = None
        if siting_config.budget_assumed is not None:
            warnings.append(
                "部分候选缺少 cost_assumed；一旦启用预算约束将无法核验成本"
            )
    else:
        costs = np.array([float(value) for value in cost_values], dtype=float)
        if np.any(costs < 0.0):
            raise LowairError(
                ErrorCode.VALIDATION_ERROR, "cost_assumed 不能为负"
            )

    capacity = capacity_parameters(siting_config)
    cell_tasks: Optional[np.ndarray] = None
    site_capacity_tasks: Optional[float] = None
    cap_orders: Optional[float] = None
    cap_window: Optional[float] = None
    if capacity is not None:
        site_capacity_tasks, cap_orders, cap_window = capacity
        cell_tasks = cell_tasks_in_window(weights, cap_orders, cap_window)

    return ServiceMatrix(
        candidate_ids=candidate_ids,
        cell_ids=cell_ids,
        eligible=eligible,
        time_s=time_s,
        weights=weights,
        scaled_weights=scaled_weights,
        weight_scale=scale,
        weight_rounding_error=rounding_error,
        costs=costs,
        selectable=selectable,
        forced=forced_mask,
        receiver_ids=tuple(cell.receiver_id for cell in cells),
        modes=modes,
        cell_edge_codes={k: tuple(sorted(v)) for k, v in cell_codes.items()},
        cells_with_edges=frozenset(cells_with_edges),
        excluded_candidate_ids=excluded_candidates,
        excluded_receiver_ids=excluded_receivers,
        cell_excluded_codes={k: tuple(sorted(v)) for k, v in cell_excluded.items()},
        warnings=tuple(warnings),
        cell_tasks=cell_tasks,
        site_capacity_tasks=site_capacity_tasks,
        capacity_orders_per_100_residents_per_day=cap_orders,
        capacity_window_s=cap_window,
        demand_window_model=DEMAND_WINDOW_MODEL,
    )


def is_unknown_population_cell(cell) -> bool:
    """unknown 人口判定：population_count 缺失或 unknown_fields 提到 population。"""
    if cell.population_count is None:
        return True
    return any("population" in str(field).lower() for field in cell.unknown_fields)
