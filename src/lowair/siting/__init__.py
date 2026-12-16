"""siting 模块：服务矩阵派生、两阶段 MILP、随机/贪心基线与未覆盖原因。

``SitingService`` 通过模块级 ``__getattr__`` 延迟导出：它继承
``lowair.decisions.service.DecisionService``，而后者又依赖本包的矩阵与求解
实现，直接在包初始化时导入会形成循环。
"""

from typing import Any

from .assignment import (
    SiteSetEvaluation,
    assignments_from_evaluation,
    evaluate_site_set,
)
from .baselines import greedy_sites, greedy_sites_capacity, random_sites
from .capacity_assignment import (
    CapacityAssignment,
    CapacityVerificationResult,
    evaluate_site_set_capacity,
    verify_capacity_assignment,
)
from .engine import derive_outage_siting_config, run_fixed_site_set, run_siting
from .matrix import ServiceMatrix, build_service_matrix
from .milp import (
    SitingConditions,
    StageReport,
    solution_proof,
    solve_two_stage,
    verify_solution,
)
from .reasons import UncoveredCell, aggregate_reasons, classify_uncovered

__all__ = [
    "CapacityAssignment",
    "CapacityVerificationResult",
    "ServiceMatrix",
    "SitingConditions",
    "SitingService",
    "SiteSetEvaluation",
    "StageReport",
    "UncoveredCell",
    "aggregate_reasons",
    "assignments_from_evaluation",
    "build_service_matrix",
    "classify_uncovered",
    "derive_outage_siting_config",
    "evaluate_site_set",
    "evaluate_site_set_capacity",
    "greedy_sites",
    "greedy_sites_capacity",
    "random_sites",
    "run_fixed_site_set",
    "run_siting",
    "solution_proof",
    "solve_two_stage",
    "verify_capacity_assignment",
    "verify_solution",
]


def __getattr__(name: str) -> Any:
    if name == "SitingService":
        from .service import SitingService

        return SitingService
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
