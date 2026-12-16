"""R03/R04 评审反例回归：D1 统一需求口径、D6 证明状态、D7 停站派生配置。

这些断言在修复前的旧实现上会失败：
- 旧容量侧 q_j 乘了 window/86400（100 人 × 4 单/百人/日 × 8h → 1.3333，而任务侧是 4.0）；
- 旧 decisions._proven 只看 status==0（tolerance_optimal + gap=0.1875 也返回 1.0）；
- 旧 verify_solution 不做 NaN/Inf 检查；
- 旧 decide_outage 未从 forced_sites 移除故障站（强制站停站返回 INFEASIBLE / 覆盖 0）。
"""

from __future__ import annotations

import numpy as np
import pytest
import siting_synthetic_networks as fx
from lowair.decisions.service import _proven
from lowair.schemas import (
    CoverageMetrics,
    DemandCell,
    RdGeometry,
    SitingAlgorithm,
    Solution,
    SolverStatus,
)
from lowair.simulation.tasks import (
    expected_orders_for_basis,
    generate_task_set,
)
from lowair.siting.matrix import build_service_matrix, cell_tasks_in_window
from lowair.siting.milp import (
    SitingConditions,
    solution_proof,
    solve_two_stage,
    verify_solution,
)
from lowair.siting.service import SitingService


def _cell(cell_id: str = "C100", population: float = 100.0) -> DemandCell:
    return DemandCell(
        cell_id=cell_id,
        polygon_rd=RdGeometry(
            type="Polygon",
            coordinates=[
                [[0.0, 0.0], [100.0, 0.0], [100.0, 100.0], [0.0, 100.0], [0.0, 0.0]]
            ],
        ),
        year=2024,
        population_count=population,
        housing_count=None,
        demand_weight=population,
        receiver_id="R1",
    )


# --------------------------------------------------------------------- D1
@pytest.mark.parametrize("window_s", (28800.0, 86400.0, 3600.0))
@pytest.mark.parametrize("orders", (2.0, 4.0, 8.0))
def test_capacity_and_task_expectation_share_the_same_formula(window_s, orders):
    expected = expected_orders_for_basis(100.0, orders)
    assert expected == pytest.approx(orders)  # 100 人 / 100 × orders

    q = cell_tasks_in_window(np.array([100.0]), orders, window_s)
    assert float(q[0]) == pytest.approx(expected)
    # D1：capacity_window_s 只作口径声明，8h/24h/1h 结果必须完全一致（不再乘 window/86400）。
    assert float(q[0]) == pytest.approx(orders)

    task_set = generate_task_set(
        "scn-review",
        "synthetic",
        [_cell()],
        orders,
        seed=0,
        goods_mass_kg=0.8,
        goods_volume_cm3=2000.0,
        release_window_s=window_s,
        sla_s=3600.0,
    )
    assert task_set.params["expected_orders_total"] == pytest.approx(expected)
    assert task_set.params["expected_orders_total"] == pytest.approx(float(q[0]))
    assert task_set.params["demand_window_model"] == "full_day_orders_released_in_window"
    assert len(task_set.tasks) == int(orders)  # 期望为整数时 Bernoulli 无随机取整


def test_capacity_unit_mismatch_counterexample_is_4_not_1_3333():
    # 评审反例：population=100, orders=4/百人/日, release_window=28800s（8h）。
    q = float(cell_tasks_in_window(np.array([100.0]), 4.0, 28800.0)[0])
    task_set = generate_task_set(
        "review",
        "synthetic",
        [_cell()],
        4,
        seed=0,
        goods_mass_kg=0.8,
        goods_volume_cm3=8000.0,
        release_window_s=28800.0,
        sla_s=3600.0,
    )
    assert q == pytest.approx(4.0)
    assert task_set.params["expected_orders_total"] == pytest.approx(4.0)
    assert len(task_set.tasks) == 4


# --------------------------------------------------------------------- D6
def _solution_with_stage_status(
    *, optimality: str, stage1_gap: str = "0.0", stage2_gap: str = "0.0",
    stage2_verified: str = "true", status: SolverStatus = SolverStatus.OPTIMAL,
) -> Solution:
    return Solution(
        solution_id="sol-proof-regression",
        algorithm=SitingAlgorithm.MILP,
        selected_sites=["A"],
        assignments=[],
        objective={"coverage_ratio": 16.0 / 19.0},
        coverage_metrics=CoverageMetrics(
            total_weight=19.0,
            covered_weight=16.0,
            coverage_ratio=16.0 / 19.0,
            uncovered_by_reason={},
            served_cell_count=0,
        ),
        status=status,
        solver_message="synthetic proof-state regression",
        mip_gap=float(stage2_gap),
        dual_bound=19.0,
        runtime_ms=1.0,
        stage_status={
            "optimality": optimality,
            "stage1.status": "optimal",
            "stage1.status_code": "0",
            "stage1.mip_gap": stage1_gap,
            "stage1.verified": "true",
            "stage2.status": "optimal",
            "stage2.status_code": "0",
            "stage2.mip_gap": stage2_gap,
            "stage2.verified": stage2_verified,
        },
        input_hash="p" * 64,
    )


def test_tolerance_optimal_with_positive_gap_is_not_proven_optimal():
    # 评审反例：tolerance_optimal、gap=0.1875、覆盖 16（精确重算覆盖 19）。
    tolerance = _solution_with_stage_status(
        optimality="tolerance_optimal", stage2_gap="0.1875"
    )
    proof = solution_proof(tolerance)
    assert proof["optimality"] == "tolerance_optimal"
    assert proof["proven_optimal"] is False
    assert proof["stage_gaps"]["stage1"] == pytest.approx(0.0)
    assert proof["stage_gaps"]["stage2"] == pytest.approx(0.1875)
    # 旧实现只看 status==OPTIMAL，会错误返回 1.0；修复后必须为 0.0。
    assert _proven(tolerance) == 0.0


def test_lexicographic_optimal_proof_requires_stage_verification_and_finite_values():
    proven = _solution_with_stage_status(optimality="lexicographic_optimal")
    assert solution_proof(proven)["proven_optimal"] is True
    assert _proven(proven) == 1.0

    unverified = _solution_with_stage_status(
        optimality="lexicographic_optimal", stage2_verified="false"
    )
    assert solution_proof(unverified)["proven_optimal"] is False

    positive_gap = _solution_with_stage_status(
        optimality="lexicographic_optimal", stage2_gap="0.0001"
    )
    assert solution_proof(positive_gap)["proven_optimal"] is False

    non_finite = _solution_with_stage_status(
        optimality="lexicographic_optimal"
    ).model_copy(update={"objective": {"coverage_ratio": float("nan")}})
    assert solution_proof(non_finite)["proven_optimal"] is False


def test_real_tolerance_optimal_solve_is_not_proven_optimal():
    service = SitingService()
    network = fx.random_instance(0, n_candidates=7, n_cells=10, density=0.45)
    config = fx.siting_config(
        k_max=2,
        capacity_enabled=True,
        capacity_per_site_tasks=10.0,
        capacity_orders_per_100_residents_per_day=300.0,
        capacity_window_s=28800.0,
        mip_rel_gap=0.5,
    )
    solution = service.solve(network, SitingAlgorithm.MILP, 2, config, seed=0)
    assert solution.stage_status["optimality"] in {"tolerance_optimal", "lexicographic_optimal"}
    proof = solution_proof(solution)
    if solution.stage_status["optimality"] == "tolerance_optimal":
        assert proof["proven_optimal"] is False
        assert solution.stage_status["proven_optimal"] == "false"
        assert _proven(solution) == 0.0
    else:  # pragma: no cover - 若实例恰好被精确求解，至少证明判定与阶段报告一致
        assert proof["stage_gaps"]["stage1"] == 0.0
        assert proof["stage_gaps"]["stage2"] == 0.0


def test_verify_solution_rejects_non_finite_values():
    network = fx.truth_example()
    config = fx.siting_config()
    matrix = build_service_matrix(network, config)
    conditions = SitingConditions(k=2, budget=None, time_limit_s=5.0, mip_rel_gap=0.0)

    z = np.zeros(matrix.n)
    cases = [
        {"x": np.array([np.nan, 0.0, 0.0]), "z": z},
        {"x": np.zeros(matrix.m), "z": np.array([np.inf] + [0.0] * (matrix.n - 1))},
        {"x": np.zeros(matrix.m), "z": z, "y": {(0, 0): np.nan}},
        {"x": np.zeros(matrix.m), "z": z, "objective": float("nan")},
        {"x": np.zeros(matrix.m), "z": z, "objective": float("inf")},
    ]
    for case in cases:
        result = verify_solution(matrix, conditions, **case)
        assert not result.ok
        assert result.worst_constraint == "non_finite"
        assert "non_finite" in result.violations

    # 对照：有限且合法的零解可通过复核
    ok = verify_solution(matrix, conditions, x=np.zeros(matrix.m), z=z, objective=0.0)
    assert ok.ok


def test_solution_proof_reports_stage_gaps_from_milp_result():
    network = fx.truth_example()
    config = fx.siting_config()
    matrix = build_service_matrix(network, config)
    result = solve_two_stage(
        matrix, SitingConditions(k=2, budget=None, time_limit_s=10.0, mip_rel_gap=0.0)
    )
    assert result.optimality == "lexicographic_optimal"
    assert result.stage1.status == SolverStatus.OPTIMAL
    assert result.stage2 is not None and result.stage2.status == SolverStatus.OPTIMAL
    assert "weight_scale" in result.message  # 整数化目标说明包含权重缩放与舍入误差
    assert "weight_scale_rounding_error" in result.message
    proof = solution_proof(result)
    assert proof["optimality"] == "lexicographic_optimal"
    assert proof["proven_optimal"] is True
    assert proof["stage_gaps"] == {"stage1": 0.0, "stage2": 0.0}


# --------------------------------------------------------------------- D7
@pytest.mark.parametrize("capacity_enabled", (False, True))
def test_forced_site_outage_recovers_with_remaining_site(capacity_enabled):
    service = SitingService()
    network = fx._network_from_spec(
        {"S1": {"C1": 10.0, "C2": 20.0}, "S2": {"C1": 20.0, "C2": 10.0}},
        {"C1": 10.0, "C2": 10.0},
    )
    config = fx.siting_config(
        k_max=2,
        forced=["S1", "S2"],
        capacity_enabled=capacity_enabled,
        capacity_per_site_tasks=100.0 if capacity_enabled else None,
        capacity_orders_per_100_residents_per_day=100.0 if capacity_enabled else None,
        capacity_window_s=86400.0,
    )
    parent = service.solve(network, SitingAlgorithm.MILP, 2, config)
    assert set(parent.selected_sites) == {"S1", "S2"}

    decision = service.decide_outage(network, parent, "S1", config)
    solution = decision.solution
    # 修复前：强制 S1 仍在 forced_sites 中 → 两阶段复核 forced_site 失败 → INFEASIBLE / 覆盖 0。
    assert solution.status != SolverStatus.INFEASIBLE
    assert solution.selected_sites == ["S2"]
    assert solution.coverage_metrics.covered_weight == 20.0
    assert decision.deltas["unrecoverable_cell_count"] == 0.0
    assert decision.deltas["recovered_cell_count"] >= 1.0
    assert decision.deltas["remaining_site_count"] == 1.0

    # 派生配置：故障站从 forced_sites 移除，并保持 disabled / excluded 排除它。
    assert solution.stage_status["forced_sites"] == "S2"
    assert solution.stage_status["disabled_sites"] == "S1"
    assert solution.stage_status["excluded_candidates"] == "S1"
    assert decision.fixed_conditions["forced_sites"] == ["S2"]
    assert "S1" in decision.fixed_conditions["disabled_sites"]
    assert decision.fixed_conditions["failed_site_removed_from_forced"] is True

    if capacity_enabled:
        assert solution.status == SolverStatus.LIMIT_REACHED
        assert solution.stage_status["optimality"] == "heuristic_not_proven"
        assert decision.deltas["proven_optimal"] == 0.0
    else:
        assert solution.status == SolverStatus.OPTIMAL
        assert decision.deltas["proven_optimal"] == 1.0
