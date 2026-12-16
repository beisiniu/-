"""选址服务：冻结协议 ``SitingService`` 的实现。

``solve`` 的公开入口在本模块；两阶段 MILP、基线与分配细节在
``lowair.siting.engine`` / ``milp`` / ``baselines`` / ``assignment`` 中，
决策动作在 ``lowair.decisions.service.DecisionService``。
"""

from __future__ import annotations

from typing import Optional

import numpy as np

from ..decisions.service import DecisionService
from ..schemas import SitingAlgorithm, SitingConfig, Solution
from ..schemas.results import NetworkResult
from .engine import resolve_budget, run_siting
from .matrix import build_service_matrix
from .reasons import UncoveredCell, classify_uncovered


class SitingService(DecisionService):
    """三策略选址 + 三个决策动作；输入全部为冻结对象且只读。"""

    def solve(
        self,
        network: NetworkResult,
        algorithm: SitingAlgorithm,
        k: int,
        siting_config: SitingConfig,
        budget_assumed: Optional[float] = None,
        seed: int = 0,
    ) -> Solution:
        """在冻结服务矩阵上选址并给出分配。

        - ``budget_assumed`` 非空时优先于 ``siting_config.budget_assumed``；
        - MILP 为两阶段字典序：先最大覆盖，再在不降低覆盖水平下最小化服务代价；
        - ``capacity_enabled=True`` 时启用 P1 静态容量约束（两阶段都含分配变量 y_ij
          与 ``Σ_j q_j y_ij ≤ C_i x_i``），MILP 分配只来自求解器 y_ij，不做事后重分配；
          参数缺失/非正抛 VALIDATION_ERROR；RANDOM/GREEDY 基线在固定站点集合上使用
          容量感知启发式分配（逐站满足容量、网格不可拆分，标注 heuristic_not_proven）；
          决策动作同样在容量模型上执行（见 ``lowair.decisions.service``）；
        - 随机/贪心与 MILP 使用完全相同的矩阵、预算、停用条件与权重；
        - 任何未证明最优的结果都不会被称作最优。
        """

        return run_siting(
            network=network,
            algorithm=algorithm,
            k=k,
            siting_config=siting_config,
            budget_assumed=budget_assumed,
            seed=seed,
        )

    # ---- 非契约辅助接口 ------------------------------------------------
    def explain_uncovered(
        self,
        network: NetworkResult,
        solution: Solution,
        siting_config: SitingConfig,
        budget_assumed: Optional[float] = None,
    ) -> list[UncoveredCell]:
        """逐格给出未覆盖原因（Solution 契约无法承载逐格明细，故另开辅助接口）。"""

        matrix = build_service_matrix(network, siting_config)
        budget = resolve_budget(siting_config, budget_assumed)
        if budget is None and "budget_assumed" in solution.objective:
            budget = float(solution.objective["budget_assumed"])
        selected = set(solution.selected_sites)
        selected_mask = [cid in selected for cid in matrix.candidate_ids]
        covered = {a.cell_id for a in solution.assignments}
        covered_mask = [cid in covered for cid in matrix.cell_ids]

        return classify_uncovered(
            matrix,
            np.asarray(selected_mask, dtype=bool),
            np.asarray(covered_mask, dtype=bool),
            budget,
        )
