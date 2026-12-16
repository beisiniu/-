"""P1 容量约束下的随机/贪心基线（不再 UNSUPPORTED，诚实启发式）。

覆盖：
- capacity_example 手算期望：greedy k=1 选 A 覆盖 {c1,c3}（权重 8，时间 260），
  k=2 选 {A,B} 覆盖 {c1,c2,c3}（权重 12，时间 150），与容量 MILP 最优一致；
- 容量可行：逐站 Σ q_j ≤ C_i（用测试常量独立重算 q_j）、单格不重复、只用已选站点；
- 诚实标注：optimality=heuristic_not_proven、assignment_source=capacity_heuristic_fixed_sites、
  capacity_enabled=1，不冒充最优（status != OPTIMAL）；
- 与容量 MILP 对照：基线覆盖 ≤ MILP 最优（随机/贪心均如此）；
- 小实例穷举所有合法容量分配：基线分配本身必须是合法分配（不要求 greedy ≥ random）；
- RANDOM 站点抽取与无容量路径同一 RNG 行为；同 seed 可复现；
- 容量贪心停止/继续规则与无容量一致（全覆盖仍因时效改善继续加点，无改善提前停止）；
- 未覆盖原因：q_j > C → CAPACITY_EXCEEDS_SITE_CAPACITY，容量耗尽 → CAPACITY_LIMIT；
- run_fixed_site_set 容量版：固定站点集合启发式分配与显式容量复核。
"""

from __future__ import annotations

import itertools

import numpy as np
import pytest
import siting_synthetic_networks as fx
from lowair.schemas import SitingAlgorithm, SolverStatus
from lowair.siting.capacity_assignment import verify_capacity_assignment
from lowair.siting.engine import run_fixed_site_set
from lowair.siting.matrix import build_service_matrix, cell_tasks_in_window
from lowair.siting.reasons import (
    REASON_CAPACITY_EXCEEDS_SITE_CAPACITY,
    REASON_CAPACITY_LIMIT,
)
from lowair.siting.service import SitingService

ORDERS = 100.0
WINDOW = 86400.0
CAPACITY = 8.0


def _cap_config(**overrides):
    defaults = dict(
        capacity_enabled=True,
        capacity_per_site_tasks=CAPACITY,
        capacity_orders_per_100_residents_per_day=ORDERS,
        capacity_window_s=WINDOW,
    )
    defaults.update(overrides)
    return fx.siting_config(**defaults)


def _assert_capacity_feasible(network, config, solution):
    """独立重算逐站窗口任务负载并核对分配合法性，返回逐站负载。"""

    matrix = build_service_matrix(network, config)
    q = cell_tasks_in_window(matrix.weights, ORDERS, WINDOW)
    capacity = float(config.capacity_per_site_tasks)
    site_index = {cid: i for i, cid in enumerate(matrix.candidate_ids)}
    cell_index = {cid: j for j, cid in enumerate(matrix.cell_ids)}
    selected = set(solution.selected_sites)
    assert selected <= set(matrix.candidate_ids)
    loads = np.zeros(matrix.m, dtype=float)
    seen: set[str] = set()
    for assignment in solution.assignments:
        assert assignment.cell_id not in seen, "同一格不得分配到多个站点（整格不可拆分）"
        seen.add(assignment.cell_id)
        assert assignment.site_id in selected
        i = site_index[assignment.site_id]
        j = cell_index[assignment.cell_id]
        assert matrix.eligible[i, j]
        assert assignment.delivery_s_without_queue == pytest.approx(
            float(matrix.time_s[i, j])
        )
        assert assignment.weight == pytest.approx(float(matrix.weights[j]))
        loads[i] += float(q[j])
        assert float(q[j]) <= capacity + 1e-9, "q_j > C 的格永远不能被分配"
    for i, cid in enumerate(matrix.candidate_ids):
        cap = capacity if cid in selected else 0.0
        assert loads[i] <= cap + 1e-9, (cid, loads[i], cap)
    assert solution.objective["max_site_load_tasks"] == pytest.approx(
        float(loads.max()) if matrix.m else 0.0
    )
    return loads


def _bruteforce_feasible_assignments(matrix, mask, q, capacity):
    """穷举固定站点集合上的全部合法容量分配（每格分给已选站点之一或不分）。"""

    selected = [
        i for i in range(matrix.m) if bool(mask[i]) and bool(matrix.selectable[i])
    ]
    feasible: list[tuple[int, ...]] = []
    choices = [-1] + selected
    for choice in itertools.product(choices, repeat=matrix.n):
        loads = [0.0] * matrix.m
        ok = True
        for j, i in enumerate(choice):
            if i < 0:
                continue
            if not bool(matrix.eligible[i, j]) or float(q[j]) > capacity + 1e-9:
                ok = False
                break
            loads[i] += float(q[j])
            if loads[i] > capacity + 1e-9:
                ok = False
                break
        if ok:
            feasible.append(tuple(int(i) for i in choice))
    return feasible


def test_capacity_greedy_matches_hand_calculation_on_example():
    service = SitingService()
    network = fx.capacity_example()
    config = _cap_config()

    one = service.solve(network, SitingAlgorithm.GREEDY, 1, config)
    assert one.selected_sites == ["A"]
    assert {a.cell_id: a.site_id for a in one.assignments} == {
        "c1": "A",
        "c3": "A",
    }
    assert one.coverage_metrics.covered_weight == 8.0
    assert one.objective["weighted_service_time_s"] == pytest.approx(
        6.0 * 10.0 + 2.0 * 100.0
    )
    assert one.status == SolverStatus.LIMIT_REACHED
    assert one.stage_status["optimality"] == "heuristic_not_proven"
    assert one.stage_status["assignment_source"] == "capacity_heuristic_fixed_sites"
    assert one.stage_status["capacity_assignment_feasible"] == "true"
    assert one.objective["capacity_enabled"] == 1.0
    assert one.objective["assigned_tasks_assumed"] == pytest.approx(8.0)
    assert one.objective["max_site_load_tasks"] == pytest.approx(8.0)
    assert one.stage_status["capacity_enabled"] == "true"
    assert one.stage_status["capacity"] == "capacity_constrained_tasks_window"
    assert one.stage_status["stage1.status"] == "not_run"
    assert one.stage_status["stage2.status"] == "not_run"
    assert one.mip_gap is None and one.dual_bound is None
    # 诚实性注记写入 baseline_note_*
    notes = [
        value
        for key, value in one.stage_status.items()
        if key.startswith("baseline_note")
    ]
    assert any("不声称最优" in note for note in notes)
    assert "不声称最优" in one.solver_message
    _assert_capacity_feasible(network, config, one)

    two = service.solve(network, SitingAlgorithm.GREEDY, 2, config)
    assert two.selected_sites == ["A", "B"]
    assert {a.cell_id: a.site_id for a in two.assignments} == {
        "c1": "A",
        "c2": "B",
        "c3": "B",
    }
    assert two.coverage_metrics.covered_weight == 12.0
    assert two.objective["weighted_service_time_s"] == pytest.approx(150.0)
    assert two.objective["max_site_load_tasks"] <= CAPACITY + 1e-9
    assert two.stage_status["optimality"] == "heuristic_not_proven"
    _assert_capacity_feasible(network, config, two)


@pytest.mark.parametrize("seed", (0, 1, 2))
@pytest.mark.parametrize("capacity", (4.0, 7.0))
@pytest.mark.parametrize("k", (1, 2))
def test_capacity_baselines_feasible_and_not_above_milp(seed, capacity, k):
    service = SitingService()
    network = fx.random_instance(seed, n_candidates=4, n_cells=5, density=0.6)
    config = _cap_config(capacity_per_site_tasks=capacity)

    milp = service.solve(network, SitingAlgorithm.MILP, k, config)
    assert milp.stage_status["optimality"] == "lexicographic_optimal"

    for algorithm in (SitingAlgorithm.GREEDY, SitingAlgorithm.RANDOM):
        solution = service.solve(network, algorithm, k, config, None, 5)
        assert solution.status == SolverStatus.LIMIT_REACHED
        assert solution.status != SolverStatus.OPTIMAL
        assert solution.stage_status["optimality"] == "heuristic_not_proven"
        assert (
            solution.stage_status["assignment_source"]
            == "capacity_heuristic_fixed_sites"
        )
        assert solution.stage_status["capacity_assignment_feasible"] == "true"
        assert solution.objective["capacity_enabled"] == 1.0
        assert len(solution.selected_sites) <= k
        _assert_capacity_feasible(network, config, solution)
        # 基线只是启发式：覆盖不得超过容量 MILP 最优
        assert (
            solution.objective["stage1_objective_scaled"]
            <= milp.objective["stage1_objective_scaled"] + 1e-9
        )
        # 每个未覆盖格都有原因，原因权重合计 = 未覆盖权重
        uncovered_weight = (
            solution.coverage_metrics.total_weight
            - solution.coverage_metrics.covered_weight
        )
        assert sum(solution.coverage_metrics.uncovered_by_reason.values()) == (
            pytest.approx(uncovered_weight)
        )


@pytest.mark.parametrize("seed", (0, 1, 2))
def test_capacity_baseline_assignments_are_bruteforce_feasible(seed):
    """小实例穷举全部合法分配：基线给出的分配必须逐格合法且不超过同集合最优覆盖。

    不要求 greedy 覆盖 ≥ random 覆盖（启发式无此保证），也不声称基线最优；
    只核对“分配本身是合法容量分配”这一硬约束。
    """

    service = SitingService()
    network = fx.random_instance(seed, n_candidates=3, n_cells=4, density=0.7)
    config = _cap_config(capacity_per_site_tasks=6.0)
    matrix = build_service_matrix(network, config)
    q = cell_tasks_in_window(matrix.weights, ORDERS, WINDOW)
    capacity = float(config.capacity_per_site_tasks)

    for algorithm in (SitingAlgorithm.GREEDY, SitingAlgorithm.RANDOM):
        solution = service.solve(network, algorithm, 2, config, None, seed)
        mask = np.array(
            [cid in set(solution.selected_sites) for cid in matrix.candidate_ids],
            dtype=bool,
        )
        feasible = _bruteforce_feasible_assignments(matrix, mask, q, capacity)
        assert feasible, "至少存在全不分配的合法方案"
        cell_index = {cid: j for j, cid in enumerate(matrix.cell_ids)}
        site_index = {cid: i for i, cid in enumerate(matrix.candidate_ids)}
        assigned = [-1] * matrix.n
        for assignment in solution.assignments:
            assigned[cell_index[assignment.cell_id]] = site_index[assignment.site_id]
        assert tuple(assigned) in feasible, (algorithm, solution.selected_sites, assigned)

        best_coverage = 0.0
        weights = matrix.weights
        for choice in feasible:
            coverage = sum(
                float(weights[j]) for j, i in enumerate(choice) if i >= 0
            )
            best_coverage = max(best_coverage, coverage)
        assert solution.coverage_metrics.covered_weight <= best_coverage + 1e-9


def test_capacity_random_baseline_uses_same_rng_as_no_capacity_and_is_reproducible():
    service = SitingService()
    network = fx.random_instance(4, n_candidates=10, n_cells=12, density=0.5)
    config = _cap_config(capacity_per_site_tasks=5.0)

    first = service.solve(network, SitingAlgorithm.RANDOM, 3, config, None, 42)
    second = service.solve(network, SitingAlgorithm.RANDOM, 3, config, None, 42)
    plain = service.solve(
        network, SitingAlgorithm.RANDOM, 3, fx.siting_config(), None, 42
    )
    # 站点抽取与无容量随机路径同一 RNG 行为（同一 seed → 同一站点集合）
    assert first.selected_sites == plain.selected_sites
    assert first.selected_sites == second.selected_sites
    assert first.solution_id == second.solution_id
    assert first.assignments == second.assignments
    assert first.stage_status["optimality"] == "heuristic_not_proven"
    _assert_capacity_feasible(network, config, first)


def test_capacity_greedy_keeps_adding_while_time_improves_and_stops_when_flat():
    service = SitingService()
    big = dict(capacity_per_site_tasks=1000.0)

    # 全覆盖小城区：容量足够大时与无容量贪心一致，覆盖满后仍因时效改善继续加点
    network = fx.full_coverage_city()
    config = _cap_config(**big)
    greedy = service.solve(network, SitingAlgorithm.GREEDY, 3, config)
    plain = service.solve(
        network, SitingAlgorithm.GREEDY, 3, fx.siting_config()
    )
    assert greedy.selected_sites == plain.selected_sites == ["S1", "S2", "S3"]
    assert greedy.coverage_metrics.coverage_ratio == 1.0
    single = service.solve(network, SitingAlgorithm.GREEDY, 1, config)
    assert (
        greedy.objective["weighted_mean_delivery_s"]
        < single.objective["weighted_mean_delivery_s"]
    )
    assert greedy.stage_status["optimality"] == "heuristic_not_proven"
    _assert_capacity_feasible(network, config, greedy)

    # 新增覆盖为 0 且时间不再改善：容量贪心提前停止
    flat_network = fx.no_improvement_network()
    flat_config = _cap_config(**big)
    flat = service.solve(flat_network, SitingAlgorithm.GREEDY, 3, flat_config)
    assert flat.selected_sites == ["S1"]
    assert flat.coverage_metrics.coverage_ratio == 1.0
    assert any(
        "贪心提前停止" in value
        for key, value in flat.stage_status.items()
        if key.startswith("baseline_note")
    )
    _assert_capacity_feasible(flat_network, flat_config, flat)


def test_capacity_baselines_respect_budget_and_disabled():
    service = SitingService()
    network = fx.random_instance(
        11, n_candidates=8, n_cells=12, density=0.45, with_costs=True
    )
    config = _cap_config(
        budget=400.0,
        disabled=["S5"],
        capacity_per_site_tasks=9.0,
    )

    for algorithm in (SitingAlgorithm.GREEDY, SitingAlgorithm.RANDOM):
        solution = service.solve(network, algorithm, 3, config, 400.0, 5)
        assert "S5" not in solution.selected_sites
        assert len(solution.selected_sites) <= 3
        assert solution.objective["budget_assumed"] == 400.0
        assert solution.objective["selected_cost_assumed"] <= 400.0 + 1e-9
        assert solution.objective["capacity_enabled"] == 1.0
        assert solution.stage_status["optimality"] == "heuristic_not_proven"
        assert solution.stage_status["disabled_sites"] == "S5"
        _assert_capacity_feasible(network, config, solution)


@pytest.mark.parametrize("algorithm", (SitingAlgorithm.GREEDY, SitingAlgorithm.RANDOM))
def test_capacity_baseline_uncovered_reasons_and_explain_consistency(algorithm):
    service = SitingService()
    network = fx.capacity_example()
    config = _cap_config()

    solution = service.solve(network, algorithm, 1, config, None, 0)
    by_reason = solution.coverage_metrics.uncovered_by_reason
    # c4（q=10 > C=8）永远无法接入；c2（q=4）因单站容量耗尽未分配
    assert by_reason[REASON_CAPACITY_EXCEEDS_SITE_CAPACITY] == pytest.approx(10.0)
    assert by_reason[REASON_CAPACITY_LIMIT] == pytest.approx(4.0)
    by_cell = {item["cell_id"]: item for item in solution.uncovered_cells}
    assert by_cell["c4"]["reason"] == REASON_CAPACITY_EXCEEDS_SITE_CAPACITY
    assert by_cell["c2"]["reason"] == REASON_CAPACITY_LIMIT
    assert "不做事后就近重分配" in by_cell["c2"]["detail"]

    explained = {
        item.cell_id: item
        for item in service.explain_uncovered(network, solution, config)
    }
    assert explained["c4"].reason == REASON_CAPACITY_EXCEEDS_SITE_CAPACITY
    assert explained["c2"].reason == REASON_CAPACITY_LIMIT


def test_run_fixed_site_set_capacity_is_heuristic_and_respects_capacity():
    network = fx.capacity_example()
    config = _cap_config()
    matrix = build_service_matrix(network, config)

    fixed = run_fixed_site_set(
        network,
        ["A"],
        config,
        algorithm=SitingAlgorithm.MILP,
        budget=None,
        seed=0,
        mode="test",
    )
    assert fixed.selected_sites == ["A"]
    assert fixed.status == SolverStatus.LIMIT_REACHED
    assert fixed.stage_status["optimality"] == "heuristic_not_proven"
    assert fixed.stage_status["assignment_source"] == "capacity_heuristic_fixed_sites"
    assert fixed.stage_status["selection_source"] == "fixed_site_set"
    assert fixed.stage_status["capacity_assignment_feasible"] == "true"
    assert fixed.stage_status["capacity_assignment_rule"]
    assert {a.cell_id: a.site_id for a in fixed.assignments} == {
        "c1": "A",
        "c3": "A",
    }
    assert "启发式" in fixed.solver_message
    assert "不声称最优" in fixed.solver_message
    _assert_capacity_feasible(network, config, fixed)

    fixed_b = run_fixed_site_set(
        network,
        ["B"],
        config,
        algorithm=SitingAlgorithm.MILP,
        budget=None,
        seed=0,
        mode="test",
    )
    assert {a.cell_id: a.site_id for a in fixed_b.assignments} == {
        "c1": "B",
        "c3": "B",
    }
    assert fixed_b.objective["weighted_service_time_s"] == pytest.approx(
        6.0 * 50.0 + 2.0 * 5.0
    )
    _assert_capacity_feasible(network, config, fixed_b)

    empty = run_fixed_site_set(
        network,
        [],
        config,
        algorithm=SitingAlgorithm.MILP,
        budget=None,
        seed=0,
        mode="test",
    )
    assert empty.selected_sites == []
    assert empty.assignments == []
    assert empty.coverage_metrics.covered_weight == 0.0
    assert empty.stage_status["optimality"] == "heuristic_not_proven"

    # 显式容量复核：超过 C 的分配必须被 verify_capacity_assignment 拒绝
    assigned = np.full(matrix.n, -1, dtype=int)
    for j, cid in enumerate(matrix.cell_ids):
        if cid in {"c1", "c2", "c3"}:
            assigned[j] = 0  # 全部分给 A：q=6+4+2=12 > 8
    broken = verify_capacity_assignment(matrix, np.array([True, False]), assigned)
    assert not broken.ok
    assert broken.worst_constraint == "site_capacity"
    assert broken.violations["site_capacity"] == pytest.approx(4.0)
    assert broken.site_loads[0] == pytest.approx(12.0)

    good = verify_capacity_assignment(
        matrix,
        np.array([True, False]),
        np.array([0 if cid in {"c1", "c3"} else -1 for cid in matrix.cell_ids]),
    )
    assert good.ok
    assert good.site_loads[0] == pytest.approx(8.0)
