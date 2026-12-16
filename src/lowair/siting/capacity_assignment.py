"""固定站点集合上的容量感知分配（P1 静态容量，03 契约 §5.2/§5.3/§5.5）。

与无容量 ``assignment.evaluate_site_set``（固定集合上“每格取最短时间站点”即第二
阶段最优）不同，容量约束下逐格取最快站点可能超出单站窗口容量。本模块给出固定
站点集合上的**确定性启发式**分配，供容量版随机/贪心基线与决策动作（增一站增量
枚举、停站恢复）共享：

- 约束：每站 ``Σ_j q_j y_ij ≤ C_i``（q_j、C_i 为同一释放窗口内的假设任务数）；
  网格整组日需求不可拆分（一格整体分配给一个站点，或保持未分配）；每格至多分配
  一次；只能使用传入集合中未停用的站点，且只能走 eligible 边；
- 目标：在已分配格上降低 ``Σ w_j t_ij`` 并尽量提高覆盖：
  1) 对 ``q_j > C`` 的格直接判为不可服务（由 reasons 归为
     ``CAPACITY_EXCEEDS_SITE_CAPACITY``）；
  2) 按 ``w_j / q_j``（权重/任务密度）降序、权重降序、索引升序依次为每格选择
     交付时间最短且剩余容量足够的已选站点（并列取候选索引小者）；
  3) 局部改进：已分配格在容量允许下迁移到交付时间严格更短的站点；容量释放后
     再尝试接入此前未分配的格（不拆分、不超容量），有界轮数后停止；
- 诚实性：本模块是启发式，**不声称最优**；分配只由本模块产生，不存在求解后的
  事后就近/最短时效重分配；
- 显式复核：``verify_capacity_assignment`` 独立核对逐站容量与分配合法性（不只是
  信任贪心过程），复核失败直接抛错，绝不返回违反容量的分配。
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from ..schemas import ErrorCode, LowairError
from .matrix import ServiceMatrix

#: 容量判定的相对容差：仅吸收浮点求和误差，不放大容量
CAPACITY_FIT_TOLERANCE = 1e-12
#: 局部改进（迁移 + 补插）的最大轮数，保证确定性终止
MAX_IMPROVEMENT_ROUNDS = 8
#: 交付时间比较容差（秒）：只有严格更短才迁移
TIME_TOLERANCE = 1e-12

#: 容量版固定集合启发式分配的来源标识（stage_status["assignment_source"]）
CAPACITY_ASSIGNMENT_SOURCE = "capacity_heuristic_fixed_sites"
#: 容量版固定集合分配的规则说明（写入 stage_status / fixed_conditions）
CAPACITY_ASSIGNMENT_RULE = (
    "capacity-aware deterministic heuristic on fixed sites: greedy by w_j/q_j density, "
    "shortest feasible delivery time per cell, local relocation and leftover-capacity insertion; "
    "site capacity sum_j q_j <= C_i enforced, cells indivisible, no post-hoc reassignment; "
    "heuristic, not proven optimal"
)


def _capacity_tolerance(capacity: float) -> float:
    return CAPACITY_FIT_TOLERANCE * max(1.0, float(capacity))


@dataclass(frozen=True)
class CapacityVerificationResult:
    """容量分配的显式复核结果。"""

    ok: bool
    max_violation: float
    worst_constraint: str
    violations: dict[str, float]
    site_loads: np.ndarray  # (m,) float，逐站窗口任务负载 Σ_j q_j y_ij


@dataclass(frozen=True)
class CapacityAssignment:
    """固定站点集合上的容量感知启发式分配结果。"""

    mask: np.ndarray  # (m,) bool 传入的固定站点集合（原样保存）
    covered: np.ndarray  # (n,) bool 已分配格
    assigned_site: np.ndarray  # (n,) int，未分配为 -1
    assigned_time: np.ndarray  # (n,) float，未分配为 +inf
    covered_weight: float  # 原始权重
    scaled_coverage: float  # 整数化权重
    weighted_time_s: float  # Σ w_j t_ij（原始权重）
    scaled_cost: float  # Σ W_j t_ij（整数化权重）
    total_cost: float  # Σ c_i（无成本数据时为 0.0）
    site_loads: np.ndarray  # (m,) float，逐站窗口任务负载
    feasible: bool  # 显式复核是否通过
    max_capacity_violation: float  # 复核报告的最大违反量（通过时为 0）


def verify_capacity_assignment(
    matrix: ServiceMatrix,
    mask: np.ndarray,
    assigned_site: np.ndarray,
    *,
    tolerance: float = CAPACITY_FIT_TOLERANCE,
) -> CapacityVerificationResult:
    """显式复核固定集合分配：逐站 ``Σ_j q_j y_ij ≤ C_i``、只能用已选可用站点与可用边。

    ``assigned_site`` 是 (n,) 整型数组（每格一个站点索引或 -1），单值数组天然保证
    同一格不会被分配给多个站点（整格不可拆分）。
    """

    if not matrix.capacity_enabled:
        raise LowairError(
            ErrorCode.VALIDATION_ERROR,
            "容量复核需要 capacity_enabled=True 的服务矩阵",
        )
    mask = np.asarray(mask, dtype=bool)
    assigned_site = np.asarray(assigned_site, dtype=int)
    if mask.shape != (matrix.m,):
        raise ValueError("站点掩码长度与候选数不一致")
    if assigned_site.shape != (matrix.n,):
        raise ValueError("分配数组长度与需求格数不一致")
    assert matrix.cell_tasks is not None and matrix.site_capacity_tasks is not None
    q = np.asarray(matrix.cell_tasks, dtype=float)
    capacity = float(matrix.site_capacity_tasks)
    tol = float(tolerance) * max(1.0, capacity)

    loads = np.zeros(matrix.m, dtype=float)
    violations: dict[str, float] = {}
    worst = 0.0
    worst_name = "none"

    def note(value: float, name: str) -> None:
        nonlocal worst, worst_name
        value = float(value)
        if value > violations.get(name, 0.0):
            violations[name] = value
        if value > worst:
            worst = value
            worst_name = name

    for j in range(matrix.n):
        i = int(assigned_site[j])
        if i < 0:
            continue
        if i >= matrix.m or not bool(mask[i]):
            note(1.0, "assignment_site_not_selected")
            continue
        if not bool(matrix.selectable[i]):
            note(1.0, "assignment_site_disabled")
            continue
        if not bool(matrix.eligible[i, j]) or not np.isfinite(
            float(matrix.time_s[i, j])
        ):
            note(1.0, "assignment_ineligible_edge")
            continue
        loads[i] += float(q[j])

    if matrix.m:
        over = np.maximum(0.0, loads - capacity)
        max_over = float(over.max())
        if max_over > tol:
            note(max_over, "site_capacity")

    ok = worst <= tol
    return CapacityVerificationResult(
        ok=ok,
        max_violation=float(worst),
        worst_constraint=worst_name,
        violations=violations,
        site_loads=loads,
    )


def evaluate_site_set_capacity(
    matrix: ServiceMatrix, mask: np.ndarray
) -> CapacityAssignment:
    """在固定站点集合上做确定性容量感知启发式分配（不声称最优）。"""

    mask = np.asarray(mask, dtype=bool)
    if mask.shape != (matrix.m,):
        raise ValueError("站点掩码长度与候选数不一致")
    if not matrix.capacity_enabled:
        raise LowairError(
            ErrorCode.VALIDATION_ERROR,
            "容量感知分配需要 capacity_enabled=True 的服务矩阵",
        )
    assert matrix.cell_tasks is not None and matrix.site_capacity_tasks is not None

    m, n = matrix.m, matrix.n
    q = np.asarray(matrix.cell_tasks, dtype=float)
    capacity = float(matrix.site_capacity_tasks)
    tol = _capacity_tolerance(capacity)
    weights = np.asarray(matrix.weights, dtype=float)
    scaled = np.asarray(matrix.scaled_weights, dtype=float)
    active = mask & matrix.selectable
    assigned_site = np.full(n, -1, dtype=int)

    if m > 0 and n > 0 and bool(np.any(active)):
        times = np.where(
            matrix.eligible & active[:, None], matrix.time_s, np.inf
        )  # (m, n)
        # q_j > C 的格任何单站都无法接入（整组日需求不可拆分）
        serveable = np.isfinite(times).any(axis=0) & (q <= capacity + tol)
        q_safe = np.where(q > 0.0, q, 1.0)
        density = np.where(q > 0.0, weights / q_safe, 0.0)
        order = [
            int(j)
            for j in sorted(
                (j for j in range(n) if bool(serveable[j])),
                key=lambda j: (-float(density[j]), -float(weights[j]), j),
            )
        ]
        loads = np.zeros(m, dtype=float)

        def best_site(j: int, current_loads: np.ndarray) -> int:
            feasible = np.isfinite(times[:, j]) & (
                current_loads + float(q[j]) <= capacity + tol
            )
            if not bool(feasible.any()):
                return -1
            row = np.where(feasible, times[:, j], np.inf)
            return int(np.argmin(row))

        # 1) 贪心：按权重密度降序，每格取交付时间最短且容量允许的已选站点
        for j in order:
            i = best_site(j, loads)
            if i < 0:
                continue
            assigned_site[j] = i
            loads[i] += float(q[j])

        # 2) 局部改进：单格迁移到更快站点（严格更短），释放容量后补插未分配格
        for _ in range(MAX_IMPROVEMENT_ROUNDS):
            changed = False
            for j in order:
                i = int(assigned_site[j])
                if i < 0:
                    continue
                reduced = loads.copy()
                reduced[i] -= float(q[j])
                feasible = np.isfinite(times[:, j]) & (
                    reduced + float(q[j]) <= capacity + tol
                )
                if not bool(feasible.any()):
                    continue
                row = np.where(feasible, times[:, j], np.inf)
                best = int(np.argmin(row))
                if float(row[best]) < float(times[i, j]) - TIME_TOLERANCE:
                    assigned_site[j] = best
                    loads = reduced
                    loads[best] += float(q[j])
                    changed = True
            for j in order:
                if int(assigned_site[j]) >= 0:
                    continue
                i = best_site(j, loads)
                if i >= 0:
                    assigned_site[j] = i
                    loads[i] += float(q[j])
                    changed = True
            if not changed:
                break

    verification = verify_capacity_assignment(matrix, mask, assigned_site)
    if not verification.ok:
        raise LowairError(
            ErrorCode.VALIDATION_ERROR,
            "容量感知分配未通过逐站容量复核，拒绝返回可能违反容量的分配："
            f"最大违反={verification.max_violation}（{verification.worst_constraint}）",
            {
                "worst_constraint": verification.worst_constraint,
                "max_violation": float(verification.max_violation),
            },
        )

    covered = assigned_site >= 0
    assigned_time = np.full(n, np.inf, dtype=float)
    if bool(covered.any()):
        idx = np.flatnonzero(covered)
        assigned_time[idx] = matrix.time_s[assigned_site[idx], idx]
    covered_weight = float(weights[covered].sum())
    scaled_coverage = float(scaled[covered].sum())
    weighted_time = float((weights[covered] * assigned_time[covered]).sum())
    scaled_cost = float((scaled[covered] * assigned_time[covered]).sum())
    total_cost = float(matrix.costs[mask].sum()) if matrix.costs is not None else 0.0
    return CapacityAssignment(
        mask=mask.copy(),
        covered=covered,
        assigned_site=assigned_site,
        assigned_time=assigned_time,
        covered_weight=covered_weight,
        scaled_coverage=scaled_coverage,
        weighted_time_s=weighted_time,
        scaled_cost=scaled_cost,
        total_cost=total_cost,
        site_loads=verification.site_loads,
        feasible=verification.ok,
        max_capacity_violation=verification.max_violation,
    )
