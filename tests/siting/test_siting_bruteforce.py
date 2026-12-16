"""小实例与穷举对照：MILP 必须与字典序最优完全一致，基线不得优于最优。"""

from __future__ import annotations

import pytest
import siting_bruteforce as bf
import siting_synthetic_networks as fx
from lowair.schemas import SitingAlgorithm, SolverStatus
from lowair.siting.service import SitingService

SEEDS = list(range(12))
KS = (0, 1, 2, 3)


def _assert_assignments_consistent(network, solution):
    weights = {cell.cell_id: cell.demand_weight for cell in network.cells}
    edges = {
        (edge.candidate_id, edge.cell_id): edge
        for edge in network.edges
        if edge.eligible and edge.delivery_s_without_queue is not None
    }
    assigned = {a.cell_id for a in solution.assignments}
    assert len(assigned) == len(solution.assignments)
    for assignment in solution.assignments:
        assert assignment.site_id in solution.selected_sites
        assert assignment.weight == weights[assignment.cell_id]
        edge = edges[(assignment.site_id, assignment.cell_id)]
        assert assignment.delivery_s_without_queue == edge.delivery_s_without_queue
        assert assignment.service_mode == edge.service_mode
    covered_weight = sum(weights[cid] for cid in assigned)
    assert abs(covered_weight - solution.coverage_metrics.covered_weight) < 1e-9


@pytest.mark.parametrize("seed", SEEDS)
@pytest.mark.parametrize("k", KS)
def test_milp_matches_bruteforce(seed, k):
    service = SitingService()
    network = fx.random_instance(seed, n_candidates=5, n_cells=6, density=0.5)
    config = fx.siting_config()

    reference = bf.brute_force(network, config, k)
    solution = service.solve(network, SitingAlgorithm.MILP, k, config)

    assert solution.status == SolverStatus.OPTIMAL
    assert solution.stage_status["optimality"] == "lexicographic_optimal"
    assert (
        solution.objective["stage1_objective_scaled"]
        == reference.best_scaled_coverage
    )
    assert abs(
        solution.objective["weighted_service_time_s"]
        - reference.best_weighted_time_s
    ) < 1e-6
    _assert_assignments_consistent(network, solution)


@pytest.mark.parametrize("seed", SEEDS)
@pytest.mark.parametrize("k", KS)
def test_baselines_never_beat_optimum(seed, k):
    service = SitingService()
    network = fx.random_instance(seed, n_candidates=5, n_cells=6, density=0.5)
    config = fx.siting_config()
    reference = bf.brute_force(network, config, k)

    for algorithm in (SitingAlgorithm.GREEDY, SitingAlgorithm.RANDOM):
        solution = service.solve(network, algorithm, k, config, None, 7)
        assert (
            solution.objective["stage1_objective_scaled"]
            <= reference.best_scaled_coverage
        )
        assert len(solution.selected_sites) <= k
        assert solution.status != SolverStatus.OPTIMAL
        _assert_assignments_consistent(network, solution)


@pytest.mark.parametrize("seed", SEEDS)
def test_milp_matches_bruteforce_with_budget_and_disabled(seed):
    service = SitingService()
    network = fx.random_instance(
        seed, n_candidates=5, n_cells=6, density=0.6, with_costs=True
    )
    disabled = [f"S{seed % 5}"]
    config = fx.siting_config(budget=400.0, disabled=disabled)

    for k in (1, 2, 3):
        reference = bf.brute_force(network, config, k, 400.0)
        solution = service.solve(network, SitingAlgorithm.MILP, k, config, 400.0)
        assert (
            solution.objective["stage1_objective_scaled"]
            == reference.best_scaled_coverage
        )
        assert abs(
            solution.objective["weighted_service_time_s"]
            - reference.best_weighted_time_s
        ) < 1e-6
        assert not set(solution.selected_sites) & set(disabled)
        if solution.objective.get("selected_cost_assumed") is not None:
            assert solution.objective["selected_cost_assumed"] <= 400.0 + 1e-9


@pytest.mark.parametrize("seed", SEEDS)
def test_forced_sites_are_respected(seed):
    service = SitingService()
    network = fx.random_instance(seed, n_candidates=5, n_cells=6, density=0.6)
    forced = ["S1"]
    config = fx.siting_config(forced=forced)

    reference = bf.brute_force(network, config, 2)
    for algorithm in (
        SitingAlgorithm.MILP,
        SitingAlgorithm.GREEDY,
        SitingAlgorithm.RANDOM,
    ):
        solution = service.solve(network, algorithm, 2, config, None, 3)
        assert "S1" in solution.selected_sites
        assert (
            solution.objective["stage1_objective_scaled"]
            <= reference.best_scaled_coverage
        )
