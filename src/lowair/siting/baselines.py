"""随机与贪心基线（与 MILP 完全相同的矩阵、预算、停用条件与权重）。

两者都只决定站点集合；无容量时覆盖与时效由 ``assignment.evaluate_site_set`` 在
该固定集合上以确定性最短时效分配给出，与 MILP 的第二阶段口径一致。

容量版（``matrix.capacity_enabled``）：
- 随机基线的站点抽取与无容量路径完全相同（同一 RNG 顺序与预算/停用规则），
  之后在固定站点集合上使用 ``capacity_assignment.evaluate_site_set_capacity``；
- 容量贪心在每一步对每个候选 c 用容量感知分配评估 S∪{c}（不是覆盖并集），
  以新增覆盖最大为主判据、已覆盖需求的服务时间改善为并列判据，停止规则与
  无容量贪心一致；结果只是启发式，不称最优。
"""

from __future__ import annotations

from typing import Optional

import numpy as np

from .assignment import coverage_gain, evaluate_site_set
from .capacity_assignment import (
    CapacityAssignment,
    evaluate_site_set_capacity,
)
from .matrix import ServiceMatrix

COST_TOLERANCE = 1e-9


def _budget_allows(
    matrix: ServiceMatrix, mask: np.ndarray, candidate: int, budget: Optional[float]
) -> bool:
    if budget is None:
        return True
    if matrix.costs is None:  # pragma: no cover - 引擎在启用预算时已拦截
        return False
    current = float(matrix.costs[mask].sum())
    return current + float(matrix.costs[candidate]) <= float(budget) + COST_TOLERANCE


def random_sites(
    matrix: ServiceMatrix, k: int, budget: Optional[float], seed: int
) -> tuple[np.ndarray, list[str]]:
    """固定种子的随机基线：强制点先入选，其余在可选候选中随机取至多 K 个。"""

    mask = matrix.forced.copy()
    if matrix.m == 0:
        return mask, []
    rng = np.random.default_rng(int(seed))
    order = rng.permutation(matrix.m)
    notes: list[str] = []
    for candidate in order:
        if int(mask.sum()) >= k:
            break
        if mask[candidate] or not matrix.selectable[candidate]:
            continue
        if not _budget_allows(matrix, mask, int(candidate), budget):
            continue
        mask[candidate] = True
    if int(mask.sum()) < k and budget is not None:
        notes.append("预算或停用条件使随机基线未能取满 K 个站点")
    return mask, notes


def greedy_sites(
    matrix: ServiceMatrix, k: int, budget: Optional[float]
) -> tuple[np.ndarray, list[str]]:
    """确定性新增覆盖贪心。

    每轮选择新增覆盖最大的候选；并列时比较“已覆盖需求的服务时间改善”；
    若新增覆盖为 0 但时间仍能改善，则继续加点直到 K；否则停止。
    """

    mask = matrix.forced.copy()
    notes: list[str] = []
    while int(mask.sum()) < k:
        base = evaluate_site_set(matrix, mask)
        best_key: Optional[tuple[float, float, int]] = None
        best_candidate = -1
        for candidate in range(matrix.m):
            if mask[candidate] or not matrix.selectable[candidate]:
                continue
            if not _budget_allows(matrix, mask, candidate, budget):
                continue
            trial = mask.copy()
            trial[candidate] = True
            evaluation = evaluate_site_set(matrix, trial)
            gain, improvement = coverage_gain(matrix, base, evaluation)
            key = (-gain, -improvement, candidate)
            if best_key is None or key < best_key:
                best_key = key
                best_candidate = candidate
        if best_candidate < 0:
            notes.append("没有可在预算与停用条件下继续加入的候选")
            break
        gain = -best_key[0]
        improvement = -best_key[1]
        if gain <= 0.0 and improvement <= 0.0:
            notes.append("新增覆盖为 0 且服务时间不再改善，贪心提前停止")
            break
        mask[best_candidate] = True
    return mask, notes


def _capacity_coverage_gain(
    matrix: ServiceMatrix,
    base: CapacityAssignment,
    trial: CapacityAssignment,
) -> tuple[float, float]:
    """容量版 (新增覆盖的整数化权重, 已覆盖需求的服务时间改善)。

    与无容量 ``coverage_gain`` 同口径：时间改善只在基线已覆盖且试验仍覆盖的格上
    计算，避免把新增覆盖带来的时间计入并列判据。容量启发式下加入站点可能使
    分配改变，时间改善可为负，如实参与比较。
    """

    gain = trial.scaled_coverage - base.scaled_coverage
    both = base.covered & trial.covered
    if not bool(np.any(both)):
        return gain, 0.0
    delta = base.assigned_time[both] - trial.assigned_time[both]
    improvement = float((matrix.scaled_weights[both] * delta).sum())
    return gain, improvement


def greedy_sites_capacity(
    matrix: ServiceMatrix, k: int, budget: Optional[float]
) -> tuple[np.ndarray, list[str]]:
    """容量约束下的确定性新增覆盖贪心（固定集合分配改用容量感知启发式）。

    每轮对每个可加入候选 c 在 S∪{c} 上重算容量感知分配：选择新增覆盖最大的候选；
    并列时比较已覆盖需求的服务时间改善；新增覆盖为 0 且时间不再改善则停止；
    否则继续加点直到 K。结果只是启发式，不称最优。
    """

    mask = matrix.forced.copy()
    notes: list[str] = []
    while int(mask.sum()) < k:
        base = evaluate_site_set_capacity(matrix, mask)
        best_key: Optional[tuple[float, float, int]] = None
        best_candidate = -1
        for candidate in range(matrix.m):
            if mask[candidate] or not matrix.selectable[candidate]:
                continue
            if not _budget_allows(matrix, mask, candidate, budget):
                continue
            trial = mask.copy()
            trial[candidate] = True
            evaluation = evaluate_site_set_capacity(matrix, trial)
            gain, improvement = _capacity_coverage_gain(matrix, base, evaluation)
            key = (-gain, -improvement, candidate)
            if best_key is None or key < best_key:
                best_key = key
                best_candidate = candidate
        if best_candidate < 0:
            notes.append("没有可在预算与停用条件下继续加入的候选")
            break
        gain = -best_key[0]
        improvement = -best_key[1]
        if gain <= 0.0 and improvement <= 0.0:
            notes.append("新增覆盖为 0 且服务时间不再改善，容量贪心提前停止")
            break
        if gain < 0.0:
            notes.append(
                "容量启发式分配下加入该候选使覆盖整数化权重下降"
                f"（gain={gain:.6g}），但服务时间改善 {improvement:.6g}；"
                "按新增覆盖最大规则继续加点，结果如实报告"
            )
        mask[best_candidate] = True
    return mask, notes
