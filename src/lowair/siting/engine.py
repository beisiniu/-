"""选址编排：条件校验、三种策略、Solution 组装与诚实状态报告。

本模块是 ``siting.service.SitingService.solve`` 与 ``decisions`` 共享的实现层，
不依赖 decisions 包，避免循环导入。
"""

from __future__ import annotations

import time
from typing import Any, Iterable, Optional

import numpy as np

from ..hashing import stable_hash
from ..schemas import (
    Assignment,
    CoverageMetrics,
    ErrorCode,
    LowairError,
    ServiceMode,
    SitingAlgorithm,
    SitingConfig,
    Solution,
    SolverStatus,
)
from ..schemas.results import NetworkResult
from .assignment import (
    SiteSetEvaluation,
    assignments_from_evaluation,
    evaluate_site_set,
)
from .baselines import greedy_sites, greedy_sites_capacity, random_sites
from .capacity_assignment import (
    CAPACITY_ASSIGNMENT_RULE,
    CAPACITY_ASSIGNMENT_SOURCE,
    evaluate_site_set_capacity,
)
from .matrix import (
    DEMAND_WINDOW_MODEL,
    ServiceMatrix,
    build_service_matrix,
    capacity_parameters,
    is_unknown_population_cell,
)
from .milp import (
    VERIFICATION_TOLERANCE,
    SitingConditions,
    StageReport,
    TwoStageResult,
    solution_proof,
    solve_two_stage,
)
from .reasons import aggregate_reasons, classify_uncovered

ALGORITHM_VERSION = "siting_v1"
#: 容量模型在 stage_status["capacity"] 中的标识（P1 静态容量，窗口任务数）
CAPACITY_MODEL_TOKEN = "capacity_constrained_tasks_window"
#: 容量版固定集合启发式分配的说明（基线/决策，不来自求解器 y_ij）
CAPACITY_HEURISTIC_NOTE = (
    "容量约束下的固定站点分配为确定性启发式（按权重/任务密度贪心 + 局部改进），"
    "不声称最优；逐站满足 Σ q_j ≤ C_i，网格整组不可拆分，每格至多分配一次，"
    "不做事后就近/最短时效重分配。"
)
COST_TOLERANCE = 1e-9


# ---------------------------------------------------------------------------
# 输入校验
# ---------------------------------------------------------------------------
def _validate_inputs(
    algorithm: SitingAlgorithm, k: int, seed: int, siting_config: SitingConfig
) -> None:
    if not isinstance(algorithm, SitingAlgorithm):
        raise LowairError(
            ErrorCode.VALIDATION_ERROR, f"未知选址算法：{algorithm!r}"
        )
    if not isinstance(k, int) or isinstance(k, bool) or k < 0:
        raise LowairError(
            ErrorCode.VALIDATION_ERROR, f"K 必须为非负整数，收到 {k!r}"
        )
    if not isinstance(seed, int) or isinstance(seed, bool):
        raise LowairError(
            ErrorCode.VALIDATION_ERROR, f"seed 必须为整数，收到 {seed!r}"
        )
    if siting_config.capacity_enabled:
        # 容量版参数必须显式且为正，否则 VALIDATION_ERROR（绝不静默忽略容量）。
        # MILP 的分配来自求解器 y_ij；RANDOM/GREEDY 基线在容量版下使用固定站点
        # 集合上的容量感知启发式分配（见 capacity_assignment），不再拒绝基线。
        capacity_parameters(siting_config)
    if siting_config.time_limit_s < 0:
        raise LowairError(
            ErrorCode.VALIDATION_ERROR,
            f"time_limit_s 不能为负，收到 {siting_config.time_limit_s}",
        )
    if siting_config.mip_rel_gap < 0:
        raise LowairError(
            ErrorCode.VALIDATION_ERROR,
            f"mip_rel_gap 不能为负，收到 {siting_config.mip_rel_gap}",
        )


def resolve_budget(
    siting_config: SitingConfig, budget_assumed: Optional[float]
) -> Optional[float]:
    """显式入参优先；否则回落到场景配置中的假设预算。"""

    if budget_assumed is not None:
        return float(budget_assumed)
    if siting_config.budget_assumed is not None:
        return float(siting_config.budget_assumed)
    return None


def require_costs_if_budget(matrix: ServiceMatrix, budget: Optional[float]) -> None:
    if budget is not None and matrix.costs is None:
        raise LowairError(
            ErrorCode.VALIDATION_ERROR,
            "启用了假设成本预算，但候选缺少 cost_assumed，无法核验预算约束",
        )


def precondition_failures(
    matrix: ServiceMatrix, k: int, budget: Optional[float]
) -> list[str]:
    """基线用的精确可行性预检（强制点与预算）。"""

    failures: list[str] = []
    forced_count = int(matrix.forced.sum())
    if forced_count > k:
        failures.append(f"强制站点数量 {forced_count} 超过 K={k}")
    if budget is not None and matrix.costs is not None and forced_count:
        forced_cost = float(matrix.costs[matrix.forced].sum())
        if forced_cost > float(budget) + COST_TOLERANCE:
            failures.append(
                f"强制站点假设成本 {forced_cost} 超过预算 {budget}"
            )
    return failures


# ---------------------------------------------------------------------------
# 报告拼装
# ---------------------------------------------------------------------------
def _fmt(value: Optional[float]) -> str:
    if value is None:
        return "none"
    return repr(float(value))


def _stage_status_from_report(prefix: str, report: StageReport) -> dict[str, str]:
    return {
        f"{prefix}.status": report.status.name.lower(),
        f"{prefix}.status_code": str(int(report.status)),
        f"{prefix}.message": report.message,
        f"{prefix}.has_solution": str(report.has_solution).lower(),
        f"{prefix}.verified": str(report.verified).lower(),
        f"{prefix}.max_violation": _fmt(report.max_violation),
        f"{prefix}.worst_constraint": report.worst_constraint or "none",
        f"{prefix}.mip_gap": _fmt(report.mip_gap),
        f"{prefix}.dual_bound": _fmt(report.dual_bound),
        f"{prefix}.node_count": "none" if report.node_count is None else str(report.node_count),
        f"{prefix}.objective": _fmt(report.objective),
        f"{prefix}.time_limit_s": _fmt(report.time_limit_s),
        f"{prefix}.mip_rel_gap": _fmt(report.mip_rel_gap),
        f"{prefix}.runtime_ms": _fmt(report.runtime_ms),
    }


def _base_stage_status(
    matrix: ServiceMatrix,
    siting_config: SitingConfig,
    network: NetworkResult,
    *,
    strategy: str,
    k: int,
    budget: Optional[float],
    seed: int,
) -> dict[str, str]:
    status = {
        "strategy": strategy,
        "algorithm_version": ALGORITHM_VERSION,
        "network_input_hash": network.input_hash,
        "siting_config_hash": stable_hash(siting_config),
        "k": str(k),
        "budget_assumed": "none" if budget is None else repr(float(budget)),
        "seed": str(seed),
        "forced_sites": ",".join(siting_config.forced_sites) or "none",
        "disabled_sites": ",".join(siting_config.disabled_sites) or "none",
        "weight_scale": str(matrix.weight_scale),
        "weight_scale_rounding_error": _fmt(matrix.weight_rounding_error),
        "verification_tolerance": _fmt(VERIFICATION_TOLERANCE),
        "time_limit_s": _fmt(siting_config.time_limit_s),
        "mip_rel_gap": _fmt(siting_config.mip_rel_gap),
        "capacity_enabled": "true" if matrix.capacity_enabled else "false",
        "capacity": CAPACITY_MODEL_TOKEN if matrix.capacity_enabled else "disabled",
        "demand_window_model": DEMAND_WINDOW_MODEL,
        "scaled_objective_note": (
            "stage*.dual_bound / stage*.objective / stage*.mip_gap 均为整数化权重"
            f"（scaled，×weight_scale={matrix.weight_scale}）目标；"
            "换算为原始权重目标界时须同时给出 ± 舍入误差边距："
            "每格权重整数化最大误差 weight_scale_rounding_error="
            f"{matrix.weight_rounding_error}（原始权重单位），"
            f"n_cells={matrix.n} 格合计最多 n_cells × weight_scale_rounding_error；"
            "不得把 scaled 界当作未加舍入误差的原始权重上界。"
        ),
    }
    if matrix.capacity_enabled:
        status["capacity_per_site_tasks"] = _fmt(matrix.site_capacity_tasks)
        status["capacity_orders_per_100_residents_per_day"] = _fmt(
            matrix.capacity_orders_per_100_residents_per_day
        )
        status["capacity_window_s"] = _fmt(matrix.capacity_window_s)
        status["capacity_window_s_role"] = "declaration_only_not_used_for_scaling"
        status["capacity_cell_tasks_formula"] = (
            "q_j = expected_orders_for_basis(demand_weight_j, "
            "capacity_orders_per_100_residents_per_day) = demand_weight_j / 100 * "
            "capacity_orders_per_100_residents_per_day (full-day orders released in "
            "release window; capacity_window_s is declaration only, not a scaling factor)"
        )
        status["capacity_site_rule"] = (
            "C_i = capacity_per_site_tasks (same for every candidate; assumed tasks in the window)"
        )
        status["capacity_assignment_rule"] = (
            "assignments come from solver y_ij only; no post-hoc reassignment"
        )
    return status


def _assemble(
    *,
    network: NetworkResult,
    matrix: ServiceMatrix,
    algorithm: SitingAlgorithm,
    selected_mask: np.ndarray,
    covered_mask: np.ndarray,
    assignment: dict[int, int],
    status: SolverStatus,
    message: str,
    stage_status: dict[str, str],
    input_hash: str,
    k: int,
    budget: Optional[float],
    seed: int,
    mip_gap: Optional[float],
    dual_bound: Optional[float],
    runtime_ms: float,
    extra_objective: Optional[dict[str, float]] = None,
) -> Solution:
    selected_mask = np.asarray(selected_mask, dtype=bool)
    covered_mask = np.asarray(covered_mask, dtype=bool)
    selected_sites = [
        matrix.candidate_ids[i] for i in np.flatnonzero(selected_mask)
    ]

    assignments: list[Assignment] = []
    weighted_time = 0.0
    for j in np.flatnonzero(covered_mask):
        i = assignment.get(int(j))
        if i is None:  # pragma: no cover - 由调用方保证一致
            raise LowairError(
                ErrorCode.VALIDATION_ERROR,
                f"覆盖格 {matrix.cell_ids[int(j)]} 缺少分配来源",
            )
        mode: Optional[ServiceMode] = matrix.modes.get((int(i), int(j)))
        if mode is None:  # pragma: no cover - 矩阵构造保证存在
            raise LowairError(
                ErrorCode.VALIDATION_ERROR, "服务矩阵缺少 service_mode"
            )
        t_value = float(matrix.time_s[int(i), int(j)])
        weight = float(matrix.weights[int(j)])
        weighted_time += weight * t_value
        assignments.append(
            Assignment(
                cell_id=matrix.cell_ids[int(j)],
                site_id=matrix.candidate_ids[int(i)],
                service_mode=mode,
                delivery_s_without_queue=t_value,
                weight=weight,
            )
        )

    covered_weight = float(matrix.weights[covered_mask].sum())
    total_weight = matrix.total_weight
    coverage_ratio = covered_weight / total_weight if total_weight > 0.0 else 0.0
    mean_delivery = weighted_time / covered_weight if covered_weight > 0.0 else 0.0

    uncovered = classify_uncovered(matrix, selected_mask, covered_mask, budget)
    unknown_cells = sum(1 for cell in network.cells if is_unknown_population_cell(cell))
    no_receiver_cells = sum(1 for cell in network.cells if cell.receiver_id is None)

    coverage_metrics = CoverageMetrics(
        total_weight=total_weight,
        covered_weight=covered_weight,
        coverage_ratio=coverage_ratio,
        uncovered_by_reason=aggregate_reasons(uncovered),
        unknown_cell_count=unknown_cells,
        no_receiver_cell_count=no_receiver_cells,
        served_cell_count=len(assignments),
    )

    objective: dict[str, float] = {
        "k": float(k),
        "total_weight": total_weight,
        "covered_weight": covered_weight,
        "coverage_ratio": coverage_ratio,
        "weighted_service_time_s": weighted_time,
        "weighted_mean_delivery_s": mean_delivery,
        "selected_site_count": float(len(selected_sites)),
        "assignment_count": float(len(assignments)),
        "stage1_objective_scaled": float(
            matrix.scaled_weights[covered_mask].sum()
        ),
        "weight_scale": float(matrix.weight_scale),
        "weight_scale_rounding_error": float(matrix.weight_rounding_error),
        "capacity_enabled": 1.0 if matrix.capacity_enabled else 0.0,
        "seed": float(seed),
    }
    if matrix.capacity_enabled:
        assert (
            matrix.cell_tasks is not None
            and matrix.site_capacity_tasks is not None
            and matrix.capacity_orders_per_100_residents_per_day is not None
            and matrix.capacity_window_s is not None
        )
        q = np.asarray(matrix.cell_tasks, dtype=float)
        loads = np.zeros(matrix.m, dtype=float)
        assigned_idx: list[int] = []
        for j in np.flatnonzero(covered_mask):
            i = assignment.get(int(j))
            if i is None:  # pragma: no cover - 上面循环已保证一致
                continue
            assigned_idx.append(int(j))
            loads[int(i)] += float(q[int(j)])
        objective["capacity_per_site_tasks"] = float(matrix.site_capacity_tasks)
        objective["capacity_orders_per_100_residents_per_day"] = float(
            matrix.capacity_orders_per_100_residents_per_day
        )
        objective["capacity_window_s"] = float(matrix.capacity_window_s)
        objective["assigned_tasks_assumed"] = (
            float(q[assigned_idx].sum()) if assigned_idx else 0.0
        )
        objective["max_site_load_tasks"] = float(loads.max()) if matrix.m else 0.0
    if budget is not None:
        objective["budget_assumed"] = float(budget)
    if matrix.costs is not None:
        objective["selected_cost_assumed"] = float(
            matrix.costs[selected_mask].sum() if matrix.m else 0.0
        )
    if extra_objective:
        objective.update({key: float(value) for key, value in extra_objective.items()})

    solution_id = "sol_" + stable_hash(
        input_hash,
        algorithm.value,
        int(status),
        selected_sites,
        [(a.cell_id, a.site_id, a.delivery_s_without_queue) for a in assignments],
    )[:16]

    if total_weight > 0.0 and covered_weight <= 0.0:
        message = (
            message
            + " 注意：没有任何需求被覆盖（covered_weight=0），该方案不能视为成功结果。"
        )
    if k == 0:
        message = message + " K=0：不允许选择任何站点。"

    solution = Solution(
        solution_id=solution_id,
        algorithm=algorithm,
        selected_sites=selected_sites,
        assignments=assignments,
        objective=objective,
        coverage_metrics=coverage_metrics,
        status=status,
        solver_message=message,
        mip_gap=mip_gap,
        dual_bound=dual_bound,
        runtime_ms=runtime_ms,
        stage_status=stage_status,
        input_hash=input_hash,
        k=k,
        budget_assumed=budget,
        seed=seed,
        uncovered_cells=[cell.model_dump(mode="json") for cell in uncovered],
    )
    # D6：统一证明状态也写入 stage_status，供 API/导出/前端直接复用。
    proof = solution_proof(solution)
    return solution.model_copy(
        update={
            "stage_status": {
                **solution.stage_status,
                "proven_optimal": "true" if proof["proven_optimal"] else "false",
            }
        }
    )


def _input_hash(
    network: NetworkResult,
    algorithm: SitingAlgorithm,
    k: int,
    budget: Optional[float],
    siting_config: SitingConfig,
    seed: int,
    mode: str,
    extra: Any,
) -> str:
    return stable_hash(
        ALGORITHM_VERSION,
        network.input_hash,
        algorithm.value,
        k,
        budget,
        siting_config,
        seed,
        mode,
        extra,
    )


def _degenerate(matrix: ServiceMatrix) -> bool:
    """覆盖目标恒为 0：没有任何可选候选能服务任何格，或全部权重为 0。"""

    return matrix.coverable_scaled_weight <= 0.0


def _gaps_from_reports(
    stage1: StageReport, stage2: Optional[StageReport]
) -> Optional[float]:
    gaps = [report.mip_gap for report in (stage1, stage2) if report is not None]
    gaps = [gap for gap in gaps if gap is not None]
    if not gaps:
        return None
    return float(max(gaps))


def _coverage_dual_bound(matrix: ServiceMatrix, stage1: StageReport) -> Optional[float]:
    """阶段 1 的对偶界换算成原始权重单位的覆盖上界。"""

    if stage1.dual_bound is None:
        return None
    return float(-stage1.dual_bound) / float(matrix.weight_scale)


def _forced_only_assignment(
    matrix: ServiceMatrix,
    *,
    budget: Optional[float],
    time_limit_s: float,
    mip_rel_gap: float,
    forced_mask: np.ndarray,
) -> tuple[np.ndarray, dict[int, int]]:
    """退化（覆盖目标恒为 0）时只报告强制点上的分配。

    无容量版：强制站点集合上的确定性最短时效分配；
    容量版：禁止事后重分配，分配必须直接来自求解器在强制站点集合上的 y_ij。
    """

    if not matrix.capacity_enabled:
        evaluation = evaluate_site_set(matrix, forced_mask)
        return evaluation.covered, {
            int(j): int(evaluation.best_site[j])
            for j in np.flatnonzero(evaluation.covered)
        }
    fixed = solve_two_stage(
        matrix,
        SitingConditions(
            k=int(forced_mask.sum()),
            budget=budget,
            time_limit_s=time_limit_s,
            mip_rel_gap=mip_rel_gap,
            fixed_mask=forced_mask,
        ),
    )
    usable = fixed.stage1.verified and fixed.assignment_source in {
        "milp_stage2_y",
        "milp_stage1_y_fallback",
    }
    if not usable:
        return np.zeros(matrix.n, dtype=bool), {}
    return fixed.covered_mask, dict(fixed.assignment)


def _run_capacity_baseline(
    *,
    network: NetworkResult,
    matrix: ServiceMatrix,
    algorithm: SitingAlgorithm,
    k: int,
    budget: Optional[float],
    seed: int,
    input_hash: str,
    stage_status: dict[str, str],
    degenerate: bool,
    started: float,
) -> Solution:
    """容量版随机/贪心基线：站点集合由基线决定，分配用容量感知固定集合启发式。

    - RANDOM：站点抽取与无容量路径完全相同的 RNG 行为（同一 seed/预算/停用规则），
      再在其固定集合上做容量感知分配；
    - GREEDY：每一步在 S∪{c} 上重算容量感知分配，新增覆盖优先、时间改善并列判据；
    - 诚实性：optimality=heuristic_not_proven；分配不来自求解器，不称最优；
      逐站满足 Σ q_j ≤ C_i（evaluate_site_set_capacity 内部显式复核）。
    """

    if algorithm == SitingAlgorithm.RANDOM:
        mask, notes = random_sites(matrix, k, budget, seed)
        strategy_note = f"容量约束随机基线（seed={seed}）"
    else:
        mask, notes = greedy_sites_capacity(matrix, k, budget)
        strategy_note = (
            "容量约束贪心基线（每步在 S∪{c} 上重算容量分配，"
            "新增覆盖优先、服务时间改善并列判据）"
        )
    notes = list(notes)
    notes.append(CAPACITY_HEURISTIC_NOTE)

    evaluation = evaluate_site_set_capacity(matrix, mask)
    stage_status["stage1.status"] = "not_run"
    stage_status["stage2.status"] = "not_run"
    stage_status["assignment_source"] = CAPACITY_ASSIGNMENT_SOURCE
    stage_status["optimality"] = "heuristic_not_proven"
    stage_status["capacity_assignment_rule"] = CAPACITY_ASSIGNMENT_RULE
    stage_status["capacity_assignment_feasible"] = (
        "true" if evaluation.feasible else "false"
    )

    if degenerate:
        stage_status["selection_source"] = "degenerate_empty_plus_forced"
        stage_status["optimality"] = "degenerate_objective"
        mask = matrix.forced.copy()
        evaluation = evaluate_site_set_capacity(matrix, mask)
        stage_status["capacity_assignment_feasible"] = (
            "true" if evaluation.feasible else "false"
        )
        message = (
            f"{strategy_note}：覆盖目标恒为 0（没有可选候选能服务任何需求，或全部需求"
            "权重为 0），不报告任何并列站点，覆盖率 0。"
        )
    else:
        message = (
            f"{strategy_note}：非优化证明，未报告 gap 与对偶界；容量约束下在固定站点"
            "集合上做容量感知启发式分配（逐站 Σ q_j ≤ C_i，网格不可拆分，"
            "不做事后重分配），覆盖与时效不称最优。"
            + ("；" + "；".join(notes) if notes else "")
        )
    for index, note in enumerate(notes):
        stage_status[f"baseline_note_{index}"] = note
    return _assemble(
        network=network,
        matrix=matrix,
        algorithm=algorithm,
        selected_mask=mask,
        covered_mask=evaluation.covered,
        assignment={
            int(j): int(evaluation.assigned_site[j])
            for j in np.flatnonzero(evaluation.covered)
        },
        status=SolverStatus.LIMIT_REACHED,
        message=message,
        stage_status=stage_status,
        input_hash=input_hash,
        k=k,
        budget=budget,
        seed=seed,
        mip_gap=None,
        dual_bound=None,
        runtime_ms=(time.perf_counter() - started) * 1000.0,
    )


# ---------------------------------------------------------------------------
# 主入口
# ---------------------------------------------------------------------------
def run_siting(
    network: NetworkResult,
    algorithm: SitingAlgorithm,
    k: int,
    siting_config: SitingConfig,
    budget_assumed: Optional[float] = None,
    seed: int = 0,
) -> Solution:
    """在冻结服务矩阵上按指定策略选点并给出分配。"""

    started = time.perf_counter()
    _validate_inputs(algorithm, k, seed, siting_config)
    budget = resolve_budget(siting_config, budget_assumed)
    matrix = build_service_matrix(network, siting_config)
    require_costs_if_budget(matrix, budget)

    input_hash = _input_hash(
        network, algorithm, k, budget, siting_config, seed, "solve", None
    )
    stage_status = _base_stage_status(
        matrix,
        siting_config,
        network,
        strategy=algorithm.value,
        k=k,
        budget=budget,
        seed=seed,
    )
    for index, warning in enumerate(matrix.warnings):
        stage_status[f"matrix_warning_{index}"] = warning

    degenerate = _degenerate(matrix)

    if algorithm == SitingAlgorithm.MILP:
        result = solve_two_stage(
            matrix,
            SitingConditions(
                k=k,
                budget=budget,
                time_limit_s=siting_config.time_limit_s,
                mip_rel_gap=siting_config.mip_rel_gap,
            ),
        )
        stage_status.update(_stage_status_from_report("stage1", result.stage1))
        if result.stage2 is not None:
            stage_status.update(_stage_status_from_report("stage2", result.stage2))
        stage_status["assignment_source"] = result.assignment_source
        stage_status["optimality"] = result.optimality

        if degenerate and result.overall_status != SolverStatus.INFEASIBLE:
            # 覆盖目标恒为 0：求解器的并列选择没有依据，只报告强制点。
            forced_mask = matrix.forced.copy()
            covered_mask, forced_assignment = _forced_only_assignment(
                matrix,
                budget=budget,
                time_limit_s=siting_config.time_limit_s,
                mip_rel_gap=siting_config.mip_rel_gap,
                forced_mask=forced_mask,
            )
            stage_status["selection_source"] = "degenerate_empty_plus_forced"
            stage_status["optimality"] = "degenerate_objective"
            message = (
                "覆盖目标恒为 0（没有可选候选能服务任何需求，或全部需求权重为 0）："
                "求解器给出的并列站点没有依据，报告为“仅强制点”，覆盖率 0。"
                f" 求解器状态={int(result.overall_status)}。"
            )
            return _assemble(
                network=network,
                matrix=matrix,
                algorithm=algorithm,
                selected_mask=forced_mask,
                covered_mask=covered_mask,
                assignment=forced_assignment,
                status=result.overall_status,
                message=message,
                stage_status=stage_status,
                input_hash=input_hash,
                k=k,
                budget=budget,
                seed=seed,
                mip_gap=_gaps_from_reports(result.stage1, result.stage2),
                dual_bound=_coverage_dual_bound(matrix, result.stage1),
                runtime_ms=(time.perf_counter() - started) * 1000.0,
            )

        extra: dict[str, float] = {
            "stage2_objective_scaled": float(result.cost_scaled),
        }
        coverage_bound = _coverage_dual_bound(matrix, result.stage1)
        if coverage_bound is not None:
            extra["coverage_upper_bound"] = coverage_bound
            if result.stage1.dual_bound is not None:
                extra["coverage_upper_bound_scaled"] = float(-result.stage1.dual_bound)
        extra["coverage_upper_bound_rounding_margin"] = (
            float(matrix.n) * float(matrix.weight_rounding_error)
        )
        return _assemble(
            network=network,
            matrix=matrix,
            algorithm=algorithm,
            selected_mask=result.selected_mask,
            covered_mask=result.covered_mask,
            assignment=result.assignment,
            status=result.overall_status,
            message=result.message,
            stage_status=stage_status,
            input_hash=input_hash,
            k=k,
            budget=budget,
            seed=seed,
            mip_gap=_gaps_from_reports(result.stage1, result.stage2),
            dual_bound=coverage_bound,
            runtime_ms=(time.perf_counter() - started) * 1000.0,
            extra_objective=extra,
        )

    # ---- 基线：随机 / 贪心 --------------------------------------------
    failures = precondition_failures(matrix, k, budget)
    if failures:
        stage_status["optimality"] = "infeasible"
        stage_status["assignment_source"] = "none"
        stage_status["stage1.status"] = "not_run"
        stage_status["stage2.status"] = "not_run"
        return _assemble(
            network=network,
            matrix=matrix,
            algorithm=algorithm,
            selected_mask=np.zeros(matrix.m, dtype=bool),
            covered_mask=np.zeros(matrix.n, dtype=bool),
            assignment={},
            status=SolverStatus.INFEASIBLE,
            message="条件不可行，未选择任何站点：" + "；".join(failures),
            stage_status=stage_status,
            input_hash=input_hash,
            k=k,
            budget=budget,
            seed=seed,
            mip_gap=None,
            dual_bound=None,
            runtime_ms=(time.perf_counter() - started) * 1000.0,
        )

    if matrix.capacity_enabled:
        # 容量版基线：固定站点集合上的容量感知启发式分配（不称最优）。
        return _run_capacity_baseline(
            network=network,
            matrix=matrix,
            algorithm=algorithm,
            k=k,
            budget=budget,
            seed=seed,
            input_hash=input_hash,
            stage_status=stage_status,
            degenerate=degenerate,
            started=started,
        )

    if algorithm == SitingAlgorithm.RANDOM:
        mask, notes = random_sites(matrix, k, budget, seed)
        strategy_note = f"随机基线（seed={seed}）"
    else:
        mask, notes = greedy_sites(matrix, k, budget)
        strategy_note = "贪心基线（新增覆盖优先，服务时间改善并列判据）"

    evaluation: SiteSetEvaluation = evaluate_site_set(matrix, mask)
    stage_status["stage1.status"] = "not_run"
    stage_status["stage2.status"] = "not_run"
    stage_status["assignment_source"] = "deterministic_min_time_on_fixed_sites"
    stage_status["optimality"] = "heuristic_not_proven"
    for index, note in enumerate(notes):
        stage_status[f"baseline_note_{index}"] = note

    if degenerate:
        stage_status["selection_source"] = "degenerate_empty_plus_forced"
        stage_status["optimality"] = "degenerate_objective"
        mask = matrix.forced.copy()
        evaluation = evaluate_site_set(matrix, mask)
        message = (
            f"{strategy_note}：覆盖目标恒为 0（没有可选候选能服务任何需求，或全部需求"
            "权重为 0），不报告任何并列站点，覆盖率 0。"
        )
    else:
        message = (
            f"{strategy_note}：非优化证明，未报告 gap 与对偶界；"
            "覆盖与时效由固定站点集合上的确定性最短时效分配给出。"
            + ("；" + "；".join(notes) if notes else "")
        )
    return _assemble(
        network=network,
        matrix=matrix,
        algorithm=algorithm,
        selected_mask=mask,
        covered_mask=evaluation.covered,
        assignment={
            int(j): int(evaluation.best_site[j])
            for j in np.flatnonzero(evaluation.covered)
        },
        status=SolverStatus.LIMIT_REACHED,
        message=message,
        stage_status=stage_status,
        input_hash=input_hash,
        k=k,
        budget=budget,
        seed=seed,
        mip_gap=None,
        dual_bound=None,
        runtime_ms=(time.perf_counter() - started) * 1000.0,
    )


def _run_fixed_site_set_capacity(
    *,
    network: NetworkResult,
    matrix: ServiceMatrix,
    algorithm: SitingAlgorithm,
    fixed_mask: np.ndarray,
    k: int,
    budget: Optional[float],
    seed: int,
    input_hash: str,
    stage_status: dict[str, str],
    started: float,
) -> Solution:
    """容量版固定站点集合重算：站点集合不变，分配用容量感知启发式。

    供增一站增量（S∪{c}）与停站即时恢复（其余已建站）共享；不新增站点、
    不迁移机队（由调用方固定站点集合保证），不声称最优。
    """

    evaluation = evaluate_site_set_capacity(matrix, fixed_mask)
    stage_status["stage1.status"] = "not_run"
    stage_status["stage2.status"] = "not_run"
    stage_status["assignment_source"] = CAPACITY_ASSIGNMENT_SOURCE
    stage_status["optimality"] = "heuristic_not_proven"
    stage_status["selection_source"] = "fixed_site_set"
    stage_status["capacity_assignment_rule"] = CAPACITY_ASSIGNMENT_RULE
    stage_status["capacity_assignment_feasible"] = (
        "true" if evaluation.feasible else "false"
    )

    if _degenerate(matrix):
        stage_status["optimality"] = "degenerate_objective"
        return _assemble(
            network=network,
            matrix=matrix,
            algorithm=algorithm,
            selected_mask=fixed_mask,
            covered_mask=np.zeros(matrix.n, dtype=bool),
            assignment={},
            status=SolverStatus.LIMIT_REACHED,
            message=(
                "固定站点集合上覆盖目标恒为 0（没有可选候选能服务任何需求，或全部"
                "需求权重为 0）：保留站点集合但不报告任何分配，覆盖率 0"
                "（容量约束下同样不报告并列分配）。"
            ),
            stage_status=stage_status,
            input_hash=input_hash,
            k=k,
            budget=budget,
            seed=seed,
            mip_gap=None,
            dual_bound=None,
            runtime_ms=(time.perf_counter() - started) * 1000.0,
        )

    message = (
        "容量约束下固定站点集合上的确定性启发式分配：站点集合不变，逐站满足 "
        "Σ q_j ≤ C_i，网格整组不可拆分，每格至多分配一次，不做事后重分配；"
        "分配来自容量感知贪心与局部改进，不声称最优。"
    )
    return _assemble(
        network=network,
        matrix=matrix,
        algorithm=algorithm,
        selected_mask=fixed_mask,
        covered_mask=evaluation.covered,
        assignment={
            int(j): int(evaluation.assigned_site[j])
            for j in np.flatnonzero(evaluation.covered)
        },
        status=SolverStatus.LIMIT_REACHED,
        message=message,
        stage_status=stage_status,
        input_hash=input_hash,
        k=k,
        budget=budget,
        seed=seed,
        mip_gap=None,
        dual_bound=None,
        runtime_ms=(time.perf_counter() - started) * 1000.0,
    )


def derive_outage_siting_config(
    siting_config: SitingConfig, excluded_candidate_ids: Iterable[str]
) -> SitingConfig:
    """D7：停站派生配置必须从 forced_sites 移除故障站，并把故障站加入 disabled_sites。

    其余 forced_sites 保留；故障站同时由 ``excluded_candidate_ids`` 排除其发运边。
    """

    excluded = {str(site_id) for site_id in excluded_candidate_ids}
    if not excluded:
        return siting_config
    forced_after = [site for site in siting_config.forced_sites if site not in excluded]
    disabled_after = sorted(set(siting_config.disabled_sites) | excluded)
    if forced_after == list(siting_config.forced_sites) and disabled_after == list(
        siting_config.disabled_sites
    ):
        return siting_config
    return siting_config.model_copy(
        update={"forced_sites": forced_after, "disabled_sites": disabled_after}
    )


def run_fixed_site_set(
    network: NetworkResult,
    site_ids: Iterable[str],
    siting_config: SitingConfig,
    *,
    algorithm: SitingAlgorithm,
    budget: Optional[float],
    seed: int,
    mode: str,
    excluded_candidate_ids: Iterable[str] = (),
    excluded_receiver_ids: Iterable[str] = (),
) -> Solution:
    """在给定（已建）站点集合上重算最优分配，不改变站点集合。

    无容量版：固定站点集合上的两阶段 MILP（站点集合不变，最优性规则同 solve）；
    容量版：固定站点集合上的容量感知启发式分配（见 capacity_assignment），
    逐站满足 Σ q_j ≤ C_i、网格不可拆分，标注为 heuristic_not_proven。
    D7：``excluded_candidate_ids`` 中的站点（故障站）从派生 ``forced_sites`` 移除，
    并加入 ``disabled_sites`` 保持排除；其余强制站保留。
    """

    started = time.perf_counter()
    if not isinstance(algorithm, SitingAlgorithm):
        raise LowairError(
            ErrorCode.VALIDATION_ERROR, f"未知选址算法：{algorithm!r}"
        )

    excluded_ids = {str(site_id) for site_id in excluded_candidate_ids}
    excluded_candidate_ids = tuple(sorted(excluded_ids))
    excluded_receiver_ids = tuple(sorted({str(item) for item in excluded_receiver_ids}))
    if excluded_ids:
        known_candidates = {site.site_id for site in network.candidates}
        siting_config = derive_outage_siting_config(
            siting_config, excluded_ids & known_candidates
        )

    matrix = build_service_matrix(
        network,
        siting_config,
        excluded_candidate_ids=excluded_candidate_ids,
        excluded_receiver_ids=excluded_receiver_ids,
    )
    require_costs_if_budget(matrix, budget)

    wanted = sorted(set(site_ids))
    unknown = [site for site in wanted if site not in set(matrix.candidate_ids)]
    if unknown:
        raise LowairError(
            ErrorCode.STALE_INPUT,
            "决策引用的站点不在当前候选集中：" + ",".join(unknown),
            {"unknown_site_ids": unknown},
        )

    fixed_mask = np.array(
        [cid in set(wanted) for cid in matrix.candidate_ids], dtype=bool
    )
    k = int(fixed_mask.sum())
    input_hash = _input_hash(
        network,
        algorithm,
        k,
        budget,
        siting_config,
        seed,
        mode,
        {
            "fixed_sites": wanted,
            "excluded_candidates": sorted(set(excluded_candidate_ids)),
            "excluded_receivers": sorted(set(excluded_receiver_ids)),
        },
    )
    stage_status = _base_stage_status(
        matrix,
        siting_config,
        network,
        strategy=f"{algorithm.value}:{mode}",
        k=k,
        budget=budget,
        seed=seed,
    )
    stage_status["fixed_sites"] = ",".join(wanted) or "none"
    if excluded_candidate_ids:
        stage_status["excluded_candidates"] = ",".join(
            sorted(set(excluded_candidate_ids))
        )
    if excluded_receiver_ids:
        stage_status["excluded_receivers"] = ",".join(
            sorted(set(excluded_receiver_ids))
        )

    conflicts: list[str] = []
    disabled_fixed = [
        matrix.candidate_ids[i]
        for i in np.flatnonzero(fixed_mask & ~matrix.selectable)
    ]
    if disabled_fixed:
        conflicts.append("固定站点被停用：" + ",".join(disabled_fixed))
    if budget is not None and matrix.costs is not None and k:
        cost = float(matrix.costs[fixed_mask].sum())
        if cost > float(budget) + COST_TOLERANCE:
            conflicts.append(f"固定站点假设成本 {cost} 超过预算 {budget}")
    if conflicts:
        stage_status["optimality"] = "infeasible"
        stage_status["assignment_source"] = "none"
        stage_status["stage1.status"] = "not_run"
        stage_status["stage2.status"] = "not_run"
        return _assemble(
            network=network,
            matrix=matrix,
            algorithm=algorithm,
            selected_mask=np.zeros(matrix.m, dtype=bool),
            covered_mask=np.zeros(matrix.n, dtype=bool),
            assignment={},
            status=SolverStatus.INFEASIBLE,
            message="固定站点集合与场景条件冲突，未作任何分配：" + "；".join(conflicts),
            stage_status=stage_status,
            input_hash=input_hash,
            k=k,
            budget=budget,
            seed=seed,
            mip_gap=None,
            dual_bound=None,
            runtime_ms=(time.perf_counter() - started) * 1000.0,
        )

    if matrix.capacity_enabled:
        # 容量版：站点集合不变，用容量感知启发式分配（不来自求解器，不称最优）。
        return _run_fixed_site_set_capacity(
            network=network,
            matrix=matrix,
            algorithm=algorithm,
            fixed_mask=fixed_mask,
            k=k,
            budget=budget,
            seed=seed,
            input_hash=input_hash,
            stage_status=stage_status,
            started=started,
        )

    result: TwoStageResult = solve_two_stage(
        matrix,
        SitingConditions(
            k=max(k, 0),
            budget=budget,
            time_limit_s=siting_config.time_limit_s,
            mip_rel_gap=siting_config.mip_rel_gap,
            fixed_mask=fixed_mask,
        ),
    )
    stage_status.update(_stage_status_from_report("stage1", result.stage1))
    if result.stage2 is not None:
        stage_status.update(_stage_status_from_report("stage2", result.stage2))
    stage_status["assignment_source"] = result.assignment_source
    stage_status["optimality"] = result.optimality
    stage_status["selection_source"] = "fixed_site_set"

    if _degenerate(matrix) and result.overall_status != SolverStatus.INFEASIBLE:
        stage_status["optimality"] = "degenerate_objective"
        return _assemble(
            network=network,
            matrix=matrix,
            algorithm=algorithm,
            selected_mask=fixed_mask,
            covered_mask=np.zeros(matrix.n, dtype=bool),
            assignment={},
            status=result.overall_status,
            message=(
                "固定站点集合上覆盖目标恒为 0（没有可选候选能服务任何需求，或全部"
                "需求权重为 0）：保留站点集合但不报告任何分配，覆盖率 0。"
            ),
            stage_status=stage_status,
            input_hash=input_hash,
            k=k,
            budget=budget,
            seed=seed,
            mip_gap=_gaps_from_reports(result.stage1, result.stage2),
            dual_bound=_coverage_dual_bound(matrix, result.stage1),
            runtime_ms=(time.perf_counter() - started) * 1000.0,
        )

    message = (
        "固定站点集合上的两阶段最优：站点集合不变，覆盖取该集合的最大值，"
        "服务代价在该覆盖水平下最小。"
        if result.optimality == "lexicographic_optimal"
        else result.message
    )
    extra: dict[str, float] = {"stage2_objective_scaled": float(result.cost_scaled)}
    coverage_bound = _coverage_dual_bound(matrix, result.stage1)
    if coverage_bound is not None:
        extra["coverage_upper_bound"] = coverage_bound
        if result.stage1.dual_bound is not None:
            extra["coverage_upper_bound_scaled"] = float(-result.stage1.dual_bound)
    extra["coverage_upper_bound_rounding_margin"] = (
        float(matrix.n) * float(matrix.weight_rounding_error)
    )
    return _assemble(
        network=network,
        matrix=matrix,
        algorithm=algorithm,
        selected_mask=fixed_mask,
        covered_mask=result.covered_mask,
        assignment=result.assignment,
        status=result.overall_status,
        message=message,
        stage_status=stage_status,
        input_hash=input_hash,
        k=k,
        budget=budget,
        seed=seed,
        mip_gap=_gaps_from_reports(result.stage1, result.stage2),
        dual_bound=coverage_bound,
        runtime_ms=(time.perf_counter() - started) * 1000.0,
        extra_objective=extra,
    )
