"""03 契约 §10.1 真值例：A={1,2,3,4}、B={1,2,5}、C={3,4,6}，K=2，贪心 5、最优 6。"""

from __future__ import annotations

import siting_bruteforce as bf
import siting_synthetic_networks as fx
from lowair.schemas import SitingAlgorithm, SolverStatus
from lowair.siting.service import SitingService


def test_greedy_five_optimal_six():
    service = SitingService()
    network = fx.truth_example()
    config = fx.siting_config()

    greedy = service.solve(network, SitingAlgorithm.GREEDY, 2, config)
    milp = service.solve(network, SitingAlgorithm.MILP, 2, config)

    assert greedy.coverage_metrics.covered_weight == 5.0
    assert greedy.coverage_metrics.total_weight == 6.0
    assert milp.coverage_metrics.covered_weight == 6.0
    assert milp.coverage_metrics.coverage_ratio == 1.0
    assert set(milp.selected_sites) == {"B", "C"}

    # 只有两阶段都被证明最优时才称字典序最优
    assert milp.status == SolverStatus.OPTIMAL
    assert milp.stage_status["optimality"] == "lexicographic_optimal"
    assert milp.stage_status["stage1.status"] == "optimal"
    assert milp.stage_status["stage2.status"] == "optimal"
    assert milp.stage_status["stage1.verified"] == "true"
    assert milp.stage_status["stage2.verified"] == "true"

    # 贪心是启发式，不得冒充优化输出
    assert greedy.status != SolverStatus.OPTIMAL
    assert greedy.stage_status["optimality"] == "heuristic_not_proven"
    assert greedy.mip_gap is None
    assert greedy.dual_bound is None


def test_truth_example_matches_bruteforce():
    service = SitingService()
    network = fx.truth_example()
    config = fx.siting_config()

    reference = bf.brute_force(network, config, 2)
    milp = service.solve(network, SitingAlgorithm.MILP, 2, config)

    assert milp.objective["stage1_objective_scaled"] == reference.best_scaled_coverage
    assert abs(
        milp.objective["weighted_service_time_s"] - reference.best_weighted_time_s
    ) < 1e-6


def test_truth_example_assignments_are_shortest_time():
    service = SitingService()
    network = fx.truth_example()
    config = fx.siting_config()
    milp = service.solve(network, SitingAlgorithm.MILP, 2, config)

    edges = {
        (edge.candidate_id, edge.cell_id): edge.delivery_s_without_queue
        for edge in network.edges
        if edge.eligible
    }
    assert len(milp.assignments) == 6
    for assignment in milp.assignments:
        assert assignment.site_id in milp.selected_sites
        best = min(
            edges[(site, assignment.cell_id)]
            for site in milp.selected_sites
            if (site, assignment.cell_id) in edges
        )
        assert assignment.delivery_s_without_queue == best
