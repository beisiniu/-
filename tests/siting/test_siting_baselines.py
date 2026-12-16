"""三种策略在同一矩阵、预算、停用条件与权重下的行为。"""

from __future__ import annotations

import siting_synthetic_networks as fx
from lowair.schemas import SitingAlgorithm, SolverStatus
from lowair.siting.service import SitingService


def test_three_strategies_share_conditions():
    service = SitingService()
    network = fx.random_instance(
        11, n_candidates=8, n_cells=12, density=0.45, with_costs=True
    )
    config = fx.siting_config(budget=400.0, disabled=["S0"])

    results = {
        algorithm: service.solve(network, algorithm, 3, config, 400.0, 5)
        for algorithm in (
            SitingAlgorithm.MILP,
            SitingAlgorithm.GREEDY,
            SitingAlgorithm.RANDOM,
        )
    }

    milp = results[SitingAlgorithm.MILP]
    assert milp.status == SolverStatus.OPTIMAL
    for algorithm, solution in results.items():
        assert "S0" not in solution.selected_sites
        assert len(solution.selected_sites) <= 3
        assert solution.objective["budget_assumed"] == 400.0
        assert solution.objective["selected_cost_assumed"] <= 400.0 + 1e-9
        assert solution.stage_status["weight_scale"] == "1000"
        assert solution.stage_status["disabled_sites"] == "S0"
        if algorithm != SitingAlgorithm.MILP:
            assert solution.status != SolverStatus.OPTIMAL
            assert (
                solution.objective["stage1_objective_scaled"]
                <= milp.objective["stage1_objective_scaled"]
            )


def test_greedy_keeps_adding_while_time_improves():
    service = SitingService()
    network = fx.full_coverage_city()
    config = fx.siting_config()

    greedy = service.solve(network, SitingAlgorithm.GREEDY, 3, config)
    assert greedy.coverage_metrics.coverage_ratio == 1.0
    # 覆盖已满后仍因时效改善继续加点，直到 K
    assert greedy.selected_sites == ["S1", "S2", "S3"]

    single = service.solve(network, SitingAlgorithm.GREEDY, 1, config)
    assert single.coverage_metrics.coverage_ratio == 1.0
    assert len(single.selected_sites) == 1
    assert (
        greedy.objective["weighted_mean_delivery_s"]
        < single.objective["weighted_mean_delivery_s"]
    )

    # 全覆盖时 MILP 的第二阶段必须真正改善时效
    milp_one = service.solve(network, SitingAlgorithm.MILP, 1, config)
    milp_two = service.solve(network, SitingAlgorithm.MILP, 2, config)
    assert milp_one.coverage_metrics.coverage_ratio == 1.0
    assert milp_two.coverage_metrics.coverage_ratio == 1.0
    assert (
        milp_two.objective["weighted_mean_delivery_s"]
        < milp_one.objective["weighted_mean_delivery_s"]
    )


def test_greedy_stops_when_nothing_improves():
    service = SitingService()
    network = fx.no_improvement_network()
    config = fx.siting_config()

    greedy = service.solve(network, SitingAlgorithm.GREEDY, 3, config)
    assert len(greedy.selected_sites) == 1
    assert greedy.coverage_metrics.coverage_ratio == 1.0
    assert any(
        "贪心提前停止" in value
        for key, value in greedy.stage_status.items()
        if key.startswith("baseline_note")
    )


def test_baselines_use_shortest_time_assignment_on_their_own_sites():
    service = SitingService()
    network = fx.random_instance(2, n_candidates=6, n_cells=10, density=0.5)
    config = fx.siting_config()

    edges = {
        (edge.candidate_id, edge.cell_id): edge.delivery_s_without_queue
        for edge in network.edges
        if edge.eligible
    }
    for algorithm in (SitingAlgorithm.GREEDY, SitingAlgorithm.RANDOM):
        solution = service.solve(network, algorithm, 3, config, None, 1)
        for assignment in solution.assignments:
            best = min(
                edges[(site, assignment.cell_id)]
                for site in solution.selected_sites
                if (site, assignment.cell_id) in edges
            )
            assert assignment.delivery_s_without_queue == best


def test_random_baseline_is_seeded_and_reproducible():
    service = SitingService()
    network = fx.random_instance(4, n_candidates=10, n_cells=12, density=0.5)
    config = fx.siting_config()

    first = service.solve(network, SitingAlgorithm.RANDOM, 3, config, None, 42)
    second = service.solve(network, SitingAlgorithm.RANDOM, 3, config, None, 42)
    other = service.solve(network, SitingAlgorithm.RANDOM, 3, config, None, 43)

    assert first.selected_sites == second.selected_sites
    assert first.solution_id == second.solution_id
    assert first.objective["seed"] == 42.0
    assert other.objective["seed"] == 43.0


def test_greedy_respects_budget_and_stops_when_blocked():
    service = SitingService()
    network = fx.budget_network()
    config = fx.siting_config(budget=120.0)

    greedy = service.solve(network, SitingAlgorithm.GREEDY, 2, config, 120.0)
    assert greedy.selected_sites == ["A"]
    assert greedy.coverage_metrics.covered_weight == 20.0
    assert any(
        key.startswith("baseline_note") for key in greedy.stage_status
    )
