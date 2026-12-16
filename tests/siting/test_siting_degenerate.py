"""K=0、全部边不可用、全零权重、求解限时与不可行条件都不得报假成功。"""

from __future__ import annotations

import pytest
import siting_synthetic_networks as fx
from lowair.schemas import (
    ErrorCode,
    LowairError,
    SitingAlgorithm,
    SitingConfig,
    SolverStatus,
)
from lowair.siting.service import SitingService

ALGORITHMS = (
    SitingAlgorithm.MILP,
    SitingAlgorithm.GREEDY,
    SitingAlgorithm.RANDOM,
)


def _assert_no_fake_success(solution):
    assert solution.coverage_metrics.covered_weight == solution.coverage_metrics.covered_weight
    if not solution.selected_sites:
        assert solution.assignments == []
        assert solution.coverage_metrics.covered_weight == 0.0
    for assignment in solution.assignments:
        assert assignment.site_id in solution.selected_sites
    covered = {a.cell_id for a in solution.assignments}
    assert len(covered) == len(solution.assignments)


@pytest.mark.parametrize("algorithm", ALGORITHMS)
def test_k_zero_is_not_a_success(algorithm):
    service = SitingService()
    network = fx.truth_example()
    config = fx.siting_config()

    solution = service.solve(network, algorithm, 0, config)
    assert solution.selected_sites == []
    assert solution.assignments == []
    assert solution.coverage_metrics.covered_weight == 0.0
    assert solution.coverage_metrics.coverage_ratio == 0.0
    assert "K=0" in solution.solver_message
    assert "没有任何需求被覆盖" in solution.solver_message
    _assert_no_fake_success(solution)


@pytest.mark.parametrize("algorithm", ALGORITHMS)
def test_all_edges_ineligible(algorithm):
    service = SitingService()
    network = fx.no_eligible_edges()
    config = fx.siting_config()

    solution = service.solve(network, algorithm, 2, config)
    assert solution.selected_sites == []
    assert solution.assignments == []
    assert solution.coverage_metrics.covered_weight == 0.0
    assert solution.stage_status["optimality"] == "degenerate_objective"
    assert "恒为 0" in solution.solver_message
    _assert_no_fake_success(solution)


@pytest.mark.parametrize("algorithm", ALGORITHMS)
def test_all_zero_weights(algorithm):
    service = SitingService()
    network = fx.zero_weight_network()
    config = fx.siting_config()

    solution = service.solve(network, algorithm, 2, config)
    assert solution.selected_sites == []
    assert solution.assignments == []
    assert solution.coverage_metrics.total_weight == 0.0
    assert solution.coverage_metrics.coverage_ratio == 0.0
    assert solution.stage_status["optimality"] == "degenerate_objective"
    _assert_no_fake_success(solution)


def test_solver_time_limit_without_solution_never_reports_sites():
    service = SitingService()
    network = fx.random_instance(3, n_candidates=12, n_cells=20, density=0.6)
    config = fx.siting_config(time_limit_s=0.0)

    solution = service.solve(network, SitingAlgorithm.MILP, 4, config)
    assert solution.status != SolverStatus.OPTIMAL
    assert solution.stage_status["optimality"] != "lexicographic_optimal"
    if solution.stage_status["stage1.has_solution"] == "false":
        assert solution.selected_sites == []
        assert solution.assignments == []
        assert solution.coverage_metrics.covered_weight == 0.0
    else:
        assert solution.stage_status["stage1.verified"] == "true"
    _assert_no_fake_success(solution)


def test_solver_time_limit_with_incumbent_is_marked_not_proven():
    service = SitingService()
    network = fx.random_instance(5, n_candidates=40, n_cells=60, density=0.5)
    config = fx.siting_config(time_limit_s=0.02)

    solution = service.solve(network, SitingAlgorithm.MILP, 5, config)
    assert solution.stage_status["optimality"] != "lexicographic_optimal"
    if solution.status == SolverStatus.OPTIMAL:
        # 只有两阶段都被证明最优才允许出现 OPTIMAL
        assert solution.stage_status["stage1.status"] == "optimal"
        assert solution.stage_status["stage2.status"] == "optimal"
    else:
        assert solution.status in (
            SolverStatus.LIMIT_REACHED,
            SolverStatus.ERROR,
            SolverStatus.INFEASIBLE,
        )
    _assert_no_fake_success(solution)


@pytest.mark.parametrize("algorithm", ALGORITHMS)
def test_forced_sites_exceeding_k_is_infeasible(algorithm):
    service = SitingService()
    network = fx.truth_example()
    config = fx.siting_config(forced=["A", "B", "C"])

    solution = service.solve(network, algorithm, 2, config)
    assert solution.status == SolverStatus.INFEASIBLE
    assert solution.selected_sites == []
    assert solution.coverage_metrics.covered_weight == 0.0


@pytest.mark.parametrize("algorithm", ALGORITHMS)
def test_forced_sites_exceeding_budget_is_infeasible(algorithm):
    service = SitingService()
    network = fx.budget_network()
    config = fx.siting_config(forced=["B"], budget=100.0)

    solution = service.solve(network, algorithm, 2, config, 100.0)
    assert solution.status == SolverStatus.INFEASIBLE
    assert solution.selected_sites == []


def test_budget_without_costs_is_rejected():
    service = SitingService()
    network = fx.truth_example()
    config = fx.siting_config()

    with pytest.raises(LowairError) as excinfo:
        service.solve(network, SitingAlgorithm.MILP, 2, config, 500.0)
    assert excinfo.value.code == ErrorCode.VALIDATION_ERROR


def test_conflicting_and_unknown_site_configuration():
    service = SitingService()
    network = fx.truth_example()

    with pytest.raises(LowairError) as excinfo:
        service.solve(
            network,
            SitingAlgorithm.MILP,
            2,
            fx.siting_config(forced=["A"], disabled=["A"]),
        )
    assert excinfo.value.code == ErrorCode.VALIDATION_ERROR

    with pytest.raises(LowairError) as excinfo:
        service.solve(
            network, SitingAlgorithm.MILP, 2, fx.siting_config(forced=["ZZ"])
        )
    assert excinfo.value.code == ErrorCode.STALE_INPUT


def test_invalid_arguments_are_rejected():
    service = SitingService()
    network = fx.truth_example()
    config = fx.siting_config()

    with pytest.raises(LowairError) as excinfo:
        service.solve(network, SitingAlgorithm.MILP, -1, config)
    assert excinfo.value.code == ErrorCode.VALIDATION_ERROR

    with pytest.raises(LowairError) as excinfo:
        service.solve(network, "milp", 2, config)  # type: ignore[arg-type]
    assert excinfo.value.code == ErrorCode.VALIDATION_ERROR


def test_capacity_enabled_requires_parameters():
    """T16：capacity_enabled=True 但缺参数/参数非正 → VALIDATION_ERROR，绝不静默忽略容量。"""

    service = SitingService()
    network = fx.truth_example()

    missing = SitingConfig(k_max=5, capacity_enabled=True)
    with pytest.raises(LowairError) as excinfo:
        service.solve(network, SitingAlgorithm.MILP, 2, missing)
    assert excinfo.value.code == ErrorCode.VALIDATION_ERROR

    only_capacity = SitingConfig(
        k_max=5, capacity_enabled=True, capacity_per_site_tasks=2.0
    )
    with pytest.raises(LowairError) as excinfo:
        service.solve(network, SitingAlgorithm.MILP, 2, only_capacity)
    assert excinfo.value.code == ErrorCode.VALIDATION_ERROR

    non_positive = SitingConfig(
        k_max=5,
        capacity_enabled=True,
        capacity_per_site_tasks=0.0,
        capacity_orders_per_100_residents_per_day=5.0,
    )
    with pytest.raises(LowairError) as excinfo:
        service.solve(network, SitingAlgorithm.MILP, 2, non_positive)
    assert excinfo.value.code == ErrorCode.VALIDATION_ERROR

    for algorithm in (SitingAlgorithm.GREEDY, SitingAlgorithm.RANDOM):
        with pytest.raises(LowairError) as excinfo:
            service.solve(network, algorithm, 2, only_capacity)
        assert excinfo.value.code == ErrorCode.VALIDATION_ERROR
