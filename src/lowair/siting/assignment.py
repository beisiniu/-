"""固定站点集合上的确定性最短时效分配。

用途（03 契约 §5.2）：
- 随机/贪心基线在其固定站点集合上做与 MILP 一致的最短时效分配；
- MILP 第二阶段无可用解时的回退（仅限无容量模型）；
- 增一站枚举与停站恢复的固定集合评估。

对固定站点集合而言，“覆盖全部可服务格 + 每格取最短时间站点”就是第二阶段
目标在该集合上的最优解，因此本模块的结果与求解器在固定 x 下的最优解一致。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

import numpy as np

from ..schemas import Assignment, ServiceMode
from .matrix import ServiceMatrix


@dataclass(frozen=True)
class SiteSetEvaluation:
    """固定站点集合的覆盖与时效评估。"""

    mask: np.ndarray  # (m,) bool
    covered: np.ndarray  # (n,) bool
    best_site: np.ndarray  # (n,) int，未覆盖为 -1
    best_time: np.ndarray  # (n,) float，未覆盖为 +inf
    covered_weight: float  # 原始权重
    scaled_coverage: float  # 整数化权重
    weighted_time_s: float  # Σ w_j t_ij（原始权重）
    scaled_cost: float  # Σ W_j t_ij（整数化权重）
    total_cost: float  # Σ c_i（无成本数据时为 0.0）


def evaluate_site_set(matrix: ServiceMatrix, mask: np.ndarray) -> SiteSetEvaluation:
    """在给定站点集合上做确定性最短时效分配。"""

    mask = np.asarray(mask, dtype=bool)
    if mask.shape != (matrix.m,):
        raise ValueError("站点掩码长度与候选数不一致")
    n = matrix.n
    if matrix.m == 0 or n == 0:
        empty_best = np.full(n, -1, dtype=int)
        empty_time = np.full(n, np.inf, dtype=float)
        return SiteSetEvaluation(
            mask=mask.copy(),
            covered=np.zeros(n, dtype=bool),
            best_site=empty_best,
            best_time=empty_time,
            covered_weight=0.0,
            scaled_coverage=0.0,
            weighted_time_s=0.0,
            scaled_cost=0.0,
            total_cost=0.0,
        )

    times = np.where(matrix.eligible & mask[:, None], matrix.time_s, np.inf)
    best_site = np.argmin(times, axis=0)
    best_time = times[best_site, np.arange(n)]
    covered = np.isfinite(best_time)
    best_site = np.where(covered, best_site, -1)

    safe_time = np.where(covered, best_time, 0.0)
    covered_weight = float(matrix.weights[covered].sum())
    scaled_coverage = float(matrix.scaled_weights[covered].sum())
    weighted_time = float((matrix.weights * safe_time).sum())
    scaled_cost = float((matrix.scaled_weights * safe_time).sum())
    total_cost = (
        float(matrix.costs[mask].sum()) if matrix.costs is not None else 0.0
    )
    return SiteSetEvaluation(
        mask=mask.copy(),
        covered=covered,
        best_site=best_site,
        best_time=best_time,
        covered_weight=covered_weight,
        scaled_coverage=scaled_coverage,
        weighted_time_s=weighted_time,
        scaled_cost=scaled_cost,
        total_cost=total_cost,
    )


def assignments_from_evaluation(
    matrix: ServiceMatrix, evaluation: SiteSetEvaluation
) -> list[Assignment]:
    """把评估结果转换成契约 Assignment 列表（按 cell_id 升序）。"""

    out: list[Assignment] = []
    for j in range(matrix.n):
        if not evaluation.covered[j]:
            continue
        i = int(evaluation.best_site[j])
        mode: Optional[ServiceMode] = matrix.modes.get((i, j))
        if mode is None:  # pragma: no cover - 矩阵构造保证存在
            raise ValueError("服务矩阵缺少 service_mode")
        out.append(
            Assignment(
                cell_id=matrix.cell_ids[j],
                site_id=matrix.candidate_ids[i],
                service_mode=mode,
                delivery_s_without_queue=float(evaluation.best_time[j]),
                weight=float(matrix.weights[j]),
            )
        )
    return out


def selected_site_ids(matrix: ServiceMatrix, mask: np.ndarray) -> list[str]:
    """按 ID 升序返回选中站点。"""

    return [matrix.candidate_ids[i] for i in np.flatnonzero(np.asarray(mask, dtype=bool))]


def coverage_gain(
    matrix: ServiceMatrix, base: SiteSetEvaluation, trial: SiteSetEvaluation
) -> tuple[float, float]:
    """返回 (新增覆盖的整数化权重, 已覆盖需求的服务时间改善)。

    时间改善只在基线已覆盖的格上计算，避免把新增覆盖带来的时间计入并列判据。
    """

    gain = trial.scaled_coverage - base.scaled_coverage
    both = base.covered & trial.covered
    if not np.any(both):
        return gain, 0.0
    delta = base.best_time[both] - trial.best_time[both]
    improvement = float((matrix.scaled_weights[both] * delta).sum())
    return gain, improvement
