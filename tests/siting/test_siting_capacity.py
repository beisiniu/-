"""P1 静态容量约束选址（T16，03 契约 §5.2）。

覆盖：
(a) 无容量最优违反容量 → 容量 MILP 返回可行解，逐站满足 Σ q_j y_ij ≤ C_i x_i，且不重复分配；
(b) q_j > C_i 的格给出显式未覆盖原因 CAPACITY_EXCEEDS_SITE_CAPACITY，容量耗尽给 CAPACITY_LIMIT；
(c) 分配严格等于求解器 y_ij（无事后重分配），并与独立穷举在极小实例上逐项一致；
(d) capacity_enabled=True 但缺参数/参数非正 → VALIDATION_ERROR；
(e) 容量版下随机/贪心基线不再 UNSUPPORTED：返回容量可行的启发式解并如实标注
    heuristic_not_proven；固定站点集合重算（run_fixed_site_set）同样接入容量分配。
    基线/决策的完整容量覆盖见 test_siting_capacity_baselines.py 与
    test_siting_capacity_decisions.py。
"""

from __future__ import annotations

import itertools

import numpy as np
import pytest
import siting_synthetic_networks as fx
from lowair.schemas import ErrorCode, LowairError, SitingAlgorithm, SolverStatus
from lowair.siting.engine import run_fixed_site_set
from lowair.siting.matrix import (
    build_service_matrix,
    capacity_parameters,
    cell_tasks_in_window,
)
from lowair.siting.milp import SitingConditions, solve_two_stage, verify_solution
from lowair.siting.reasons import (
    REASON_CAPACITY_EXCEEDS_SITE_CAPACITY,
    REASON_CAPACITY_LIMIT,
)
from lowair.siting.service import SitingService

#: D1：q_j = demand_weight_j / 100 × orders（window 仅口径声明，不缩放）。
#: 取 orders=100/百人/日 时 q_j = demand_weight_j，便于手算核对。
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


def _capacity_bruteforce(network, config, k):
    """独立穷举：枚举站点子集（≤K）与每格的分配（至多一个站点、整格不可拆），
    在容量约束下取字典序最优（覆盖权重最大，其次 Σ w_j t_ij 最小）。"""

    candidates = sorted(site.site_id for site in network.candidates)
    cells = sorted(cell.cell_id for cell in network.cells)
    weights = {cell.cell_id: float(cell.demand_weight) for cell in network.cells}
    times: dict[tuple[str, str], float] = {}
    for edge in network.edges:
        if not edge.eligible or edge.delivery_s_without_queue is None:
            continue
        key = (edge.candidate_id, edge.cell_id)
        value = float(edge.delivery_s_without_queue)
        if key not in times or value < times[key]:
            times[key] = value
    capacity = float(config.capacity_per_site_tasks)
    q = {
        cid: weights[cid] / 100.0 * ORDERS * (WINDOW / 86400.0) for cid in cells
    }
    disabled = set(config.disabled_sites)
    forced = set(config.forced_sites)
    pool = [c for c in candidates if c not in disabled and c not in forced]
    scale = int(config.weight_scale)

    best: tuple[float, float] | None = None
    for extra_size in range(0, max(0, k - len(forced)) + 1):
        for extra in itertools.combinations(pool, extra_size):
            chosen = tuple(sorted(forced | set(extra)))
            if len(chosen) > k:
                continue
            remaining = [capacity] * len(chosen)

            def search(index: int, covered: float, cost: float) -> None:
                nonlocal best
                if best is not None:
                    upper = covered + sum(weights[c] for c in cells[index:])
                    if upper < best[0] - 1e-12:
                        return
                if index == len(cells):
                    candidate = (covered, -cost)
                    if best is None or candidate > best:
                        best = candidate
                    return
                cid = cells[index]
                search(index + 1, covered, cost)  # 不分配该格
                for pos, site in enumerate(chosen):
                    delivery = times.get((site, cid))
                    if delivery is None or q[cid] > remaining[pos] + 1e-9:
                        continue
                    remaining[pos] -= q[cid]
                    search(
                        index + 1,
                        covered + weights[cid],
                        cost + weights[cid] * delivery,
                    )
                    remaining[pos] += q[cid]

            search(0, 0.0, 0.0)
    assert best is not None
    return best[0], -best[1], scale


def _loads_by_site(network, config, solution):
    """从解对象独立重算逐站窗口任务负载（不信任求解器内部变量）。

    q_j 用测试常量 ORDERS/WINDOW 独立重算，因此同一函数也能检查“无容量解”的负载。
    """

    matrix = build_service_matrix(network, config)
    q = cell_tasks_in_window(matrix.weights, ORDERS, WINDOW)
    site_index = {cid: i for i, cid in enumerate(matrix.candidate_ids)}
    cell_index = {cid: j for j, cid in enumerate(matrix.cell_ids)}
    loads = np.zeros(matrix.m, dtype=float)
    for assignment in solution.assignments:
        loads[site_index[assignment.site_id]] += float(
            q[cell_index[assignment.cell_id]]
        )
    return loads


def test_capacity_formula_units_and_objective_truthfulness():
    network = fx.capacity_example()
    config = _cap_config()

    matrix = build_service_matrix(network, config)
    assert matrix.capacity_enabled
    # D1：q_j = demand_weight_j / 100 × orders（不再乘 window/86400；此处恰等于 weight）
    expected = cell_tasks_in_window(matrix.weights, ORDERS, WINDOW)
    assert np.allclose(matrix.cell_tasks, expected)
    assert np.allclose(matrix.cell_tasks, matrix.weights)
    assert matrix.demand_window_model == "full_day_orders_released_in_window"
    assert matrix.site_capacity_tasks == CAPACITY

    service = SitingService()
    solution = service.solve(network, SitingAlgorithm.MILP, 1, config)
    assert solution.objective["capacity_enabled"] == 1.0
    assert solution.objective["capacity_per_site_tasks"] == CAPACITY
    assert solution.objective["capacity_orders_per_100_residents_per_day"] == ORDERS
    assert solution.objective["capacity_window_s"] == WINDOW
    assert solution.objective["assigned_tasks_assumed"] == pytest.approx(8.0)
    assert solution.objective["max_site_load_tasks"] == pytest.approx(8.0)
    assert solution.stage_status["capacity_enabled"] == "true"
    assert solution.stage_status["capacity"] == "capacity_constrained_tasks_window"
    assert solution.stage_status["capacity_per_site_tasks"] == "8.0"
    assert solution.stage_status["demand_window_model"] == "full_day_orders_released_in_window"
    assert solution.stage_status["capacity_window_s_role"] == "declaration_only_not_used_for_scaling"
    assert "86400" not in solution.stage_status["capacity_cell_tasks_formula"]
    assert solution.stage_status["proven_optimal"] == "true"

    # 未启用容量时，objective / stage_status 如实标记为未启用
    plain = service.solve(network, SitingAlgorithm.MILP, 1, fx.siting_config())
    assert plain.objective["capacity_enabled"] == 0.0
    assert plain.stage_status["capacity_enabled"] == "false"
    assert plain.stage_status["capacity"] == "disabled"
    assert "capacity_per_site_tasks" not in plain.objective


def test_unconstrained_optimum_violates_capacity_but_capacity_milp_is_feasible():
    service = SitingService()
    network = fx.capacity_example()

    unconstrained = service.solve(
        network, SitingAlgorithm.MILP, 1, fx.siting_config()
    )
    # 无容量最优覆盖全部 4 格（权重 22），单站负载 22 > C=8 → 违反容量
    assert unconstrained.coverage_metrics.covered_weight == 22.0
    unconstrained_loads = _loads_by_site(network, fx.siting_config(), unconstrained)
    assert float(unconstrained_loads.max()) == pytest.approx(22.0)
    assert float(unconstrained_loads.max()) > CAPACITY

    config = _cap_config()
    solution = service.solve(network, SitingAlgorithm.MILP, 1, config)
    assert solution.status == SolverStatus.OPTIMAL
    assert solution.stage_status["optimality"] == "lexicographic_optimal"
    assert solution.stage_status["assignment_source"] == "milp_stage2_y"
    assert solution.stage_status["stage1.verified"] == "true"
    assert solution.stage_status["stage2.verified"] == "true"

    # 独立复核：逐站 Σ q_j y_ij ≤ C_i x_i，且每格至多分配一次
    selected = set(solution.selected_sites)
    cell_ids = [assignment.cell_id for assignment in solution.assignments]
    assert len(cell_ids) == len(set(cell_ids)), "同一格不得分配到多个站点"
    for assignment in solution.assignments:
        assert assignment.site_id in selected
    loads = _loads_by_site(network, config, solution)
    for pos, site_obj in enumerate(sorted(network.candidates, key=lambda c: c.site_id)):
        cap = CAPACITY if site_obj.site_id in selected else 0.0
        assert loads[pos] <= cap + 1e-9, (site_obj.site_id, loads[pos], cap)

    # 手算最优：容量 C=8 下覆盖 {c1(6), c3(2)}，权重 8，A 更快（260 < 310）
    assert solution.selected_sites == ["A"]
    assigned = {a.cell_id: a.site_id for a in solution.assignments}
    assert assigned == {"c1": "A", "c3": "A"}
    assert solution.coverage_metrics.covered_weight == 8.0
    assert solution.coverage_metrics.coverage_ratio == pytest.approx(8.0 / 22.0)
    assert solution.objective["weighted_service_time_s"] == pytest.approx(
        6.0 * 10.0 + 2.0 * 100.0
    )
    assert solution.objective["weighted_mean_delivery_s"] == pytest.approx(
        (6.0 * 10.0 + 2.0 * 100.0) / 8.0
    )


def test_q_exceeding_site_capacity_and_capacity_limit_reasons():
    service = SitingService()
    network = fx.capacity_example()
    config = _cap_config()

    solution = service.solve(network, SitingAlgorithm.MILP, 1, config)
    assert {a.cell_id for a in solution.assignments} == {"c1", "c3"}

    # 契约 Solution.uncovered_cells 必须携带逐格原因
    by_cell = {item["cell_id"]: item for item in solution.uncovered_cells}
    assert set(by_cell) == {"c2", "c4"}
    assert by_cell["c4"]["reason"] == REASON_CAPACITY_EXCEEDS_SITE_CAPACITY
    assert "不可拆分" in by_cell["c4"]["detail"]
    assert by_cell["c4"]["tasks_assumed"] == pytest.approx(10.0)
    assert by_cell["c4"]["site_capacity_tasks"] == pytest.approx(CAPACITY)
    assert by_cell["c2"]["reason"] == REASON_CAPACITY_LIMIT
    assert "不做事后就近重分配" in by_cell["c2"]["detail"]
    assert by_cell["c2"]["tasks_assumed"] == pytest.approx(4.0)

    reasons = solution.coverage_metrics.uncovered_by_reason
    assert reasons[REASON_CAPACITY_EXCEEDS_SITE_CAPACITY] == pytest.approx(10.0)
    assert reasons[REASON_CAPACITY_LIMIT] == pytest.approx(4.0)
    uncovered_weight = (
        solution.coverage_metrics.total_weight
        - solution.coverage_metrics.covered_weight
    )
    assert sum(reasons.values()) == pytest.approx(uncovered_weight)

    # explain_uncovered 辅助接口给出一致原因
    explained = {item.cell_id: item for item in service.explain_uncovered(network, solution, config)}
    assert explained["c4"].reason == REASON_CAPACITY_EXCEEDS_SITE_CAPACITY
    assert explained["c2"].reason == REASON_CAPACITY_LIMIT
    assert explained["c4"].weight == pytest.approx(10.0)


def test_assignments_equal_solver_y_and_no_posthoc_reassignment():
    network = fx.capacity_example()
    config = _cap_config()
    matrix = build_service_matrix(network, config)
    conditions = SitingConditions(
        k=1, budget=None, time_limit_s=20.0, mip_rel_gap=0.0
    )
    result = solve_two_stage(matrix, conditions)
    assert result.stage1.has_solution and result.stage1.verified
    assert result.stage1.y is not None, "容量版阶段 1 也必须带 y_ij"
    assert result.stage2 is not None and result.stage2.verified
    assert result.stage2.y is not None
    assert result.assignment_source == "milp_stage2_y"

    from_y = {
        (int(j), int(i)): value
        for (i, j), value in result.stage2.y.items()
        if value > 0.5
    }
    assert from_y, "容量版分配不得为空"
    expected = {
        (matrix.cell_ids[j], matrix.candidate_ids[i]) for (j, i) in from_y
    }
    assert result.assignment == {
        int(j): int(i) for (i, j), value in result.stage2.y.items() if value > 0.5
    }

    service = SitingService()
    solution = service.solve(network, SitingAlgorithm.MILP, 1, config)
    actual = {(a.cell_id, a.site_id) for a in solution.assignments}
    assert actual == expected, "Solution.assignments 必须逐项等于求解器 y_ij"
    assert solution.stage_status["assignment_source"] == "milp_stage2_y"

    # 事后最短时效重分配会把 c2 分给已选 A（超出容量 12>8）；验证器必须拒绝
    assert "c2" not in {a.cell_id for a in solution.assignments}
    x = np.zeros(matrix.m)
    x[0] = 1.0  # A
    z = np.zeros(matrix.n)
    y = {}
    for j, cid in enumerate(matrix.cell_ids):
        if cid in {"c1", "c2", "c3"}:
            z[j] = 1.0
            y[(0, j)] = 1.0
    broken = verify_solution(matrix, conditions, x=x, z=z, y=y)
    assert not broken.ok
    assert broken.worst_constraint == "site_capacity"
    assert broken.violations["site_capacity"] == pytest.approx(4.0)  # 12 - 8


@pytest.mark.parametrize("k", (1, 2))
def test_capacity_milp_matches_bruteforce(k):
    service = SitingService()
    network = fx.capacity_example()
    config = _cap_config()

    best_covered, best_time, scale = _capacity_bruteforce(network, config, k)
    solution = service.solve(network, SitingAlgorithm.MILP, k, config)

    assert solution.status == SolverStatus.OPTIMAL
    assert solution.stage_status["optimality"] == "lexicographic_optimal"
    assert solution.objective["stage1_objective_scaled"] == pytest.approx(
        best_covered * scale
    )
    assert solution.objective["weighted_service_time_s"] == pytest.approx(
        best_time, abs=1e-6
    )
    if k == 1:
        assert best_covered == 8.0
        assert solution.selected_sites == ["A"]
    else:
        # K=2：A 取 c1（q=6），B 取 c2+c3（q=6）→ 覆盖 12，时间 60+80+10=150
        assert best_covered == 12.0
        assert best_time == pytest.approx(150.0)
        assert set(solution.selected_sites) == {"A", "B"}
        assigned = {a.cell_id: a.site_id for a in solution.assignments}
        assert assigned == {"c1": "A", "c2": "B", "c3": "B"}
        loads = _loads_by_site(network, config, solution)
        assert float(loads.max()) <= CAPACITY + 1e-9


def test_capacity_milp_matches_bruteforce_on_random_instances():
    service = SitingService()
    for seed in (0, 1, 2):
        network = fx.random_instance(
            seed, n_candidates=4, n_cells=5, density=0.6
        )
        for capacity in (4.0, 7.0):
            config = _cap_config(capacity_per_site_tasks=capacity)
            for k in (1, 2):
                best_covered, best_time, scale = _capacity_bruteforce(network, config, k)
                solution = service.solve(network, SitingAlgorithm.MILP, k, config)
                assert solution.objective["stage1_objective_scaled"] == pytest.approx(
                    best_covered * scale
                ), (seed, capacity, k)
                assert solution.objective["weighted_service_time_s"] == pytest.approx(
                    best_time, abs=1e-6
                ), (seed, capacity, k)
                loads = _loads_by_site(network, config, solution)
                selected = set(solution.selected_sites)
                for pos, cid in enumerate(sorted(s.site_id for s in network.candidates)):
                    cap = capacity if cid in selected else 0.0
                    assert loads[pos] <= cap + 1e-9
                cell_ids = [a.cell_id for a in solution.assignments]
                assert len(cell_ids) == len(set(cell_ids))


def test_forced_and_disabled_sites_still_respected_under_capacity():
    service = SitingService()
    network = fx.capacity_example()

    forced = service.solve(
        network, SitingAlgorithm.MILP, 1, _cap_config(forced=["B"])
    )
    assert forced.selected_sites == ["B"]
    assigned = {a.cell_id: a.site_id for a in forced.assignments}
    assert assigned == {"c1": "B", "c3": "B"}
    assert forced.objective["weighted_service_time_s"] == pytest.approx(
        6.0 * 50.0 + 2.0 * 5.0
    )

    disabled = service.solve(
        network, SitingAlgorithm.MILP, 2, _cap_config(disabled=["A"])
    )
    assert disabled.selected_sites == ["B"]
    loads = _loads_by_site(network, _cap_config(disabled=["A"]), disabled)
    assert float(loads.max()) <= CAPACITY + 1e-9


def test_capacity_parameters_validation_and_baselines_supported():
    network = fx.truth_example()
    service = SitingService()

    # (d) 缺参数 / 非正参数 → VALIDATION_ERROR（不静默忽略容量）
    for kwargs in (
        dict(capacity_enabled=True),
        dict(
            capacity_enabled=True,
            capacity_per_site_tasks=2.0,
        ),
        dict(
            capacity_enabled=True,
            capacity_orders_per_100_residents_per_day=5.0,
        ),
        dict(
            capacity_enabled=True,
            capacity_per_site_tasks=-1.0,
            capacity_orders_per_100_residents_per_day=5.0,
        ),
        dict(
            capacity_enabled=True,
            capacity_per_site_tasks=2.0,
            capacity_orders_per_100_residents_per_day=0.0,
        ),
    ):
        config = fx.siting_config(**kwargs)
        with pytest.raises(LowairError) as excinfo:
            service.solve(network, SitingAlgorithm.MILP, 2, config)
        assert excinfo.value.code == ErrorCode.VALIDATION_ERROR
        with pytest.raises(LowairError) as excinfo:
            capacity_parameters(config)
        assert excinfo.value.code == ErrorCode.VALIDATION_ERROR

    # (e) 容量版下随机/贪心基线返回容量可行的启发式解（不再 UNSUPPORTED），
    #     如实标注 heuristic_not_proven 与容量分配来源；固定站点集合重算同样支持。
    valid = _cap_config()
    for algorithm in (SitingAlgorithm.GREEDY, SitingAlgorithm.RANDOM):
        solution = service.solve(network, algorithm, 2, valid, None, 1)
        assert solution.objective["capacity_enabled"] == 1.0
        assert solution.stage_status["capacity_enabled"] == "true"
        assert solution.status == SolverStatus.LIMIT_REACHED
        assert solution.stage_status["optimality"] == "heuristic_not_proven"
        assert (
            solution.stage_status["assignment_source"]
            == "capacity_heuristic_fixed_sites"
        )
        assert solution.stage_status["capacity_assignment_feasible"] == "true"
        selected = set(solution.selected_sites)
        cell_ids = [a.cell_id for a in solution.assignments]
        assert len(cell_ids) == len(set(cell_ids)), "同一格不得分配到多个站点"
        assert all(a.site_id in selected for a in solution.assignments)
        loads = _loads_by_site(network, valid, solution)
        for pos, site_obj in enumerate(
            sorted(network.candidates, key=lambda c: c.site_id)
        ):
            cap = CAPACITY if site_obj.site_id in selected else 0.0
            assert loads[pos] <= cap + 1e-9, (site_obj.site_id, loads[pos], cap)

    fixed = run_fixed_site_set(
        network,
        ["A"],
        valid,
        algorithm=SitingAlgorithm.MILP,
        budget=None,
        seed=0,
        mode="test",
    )
    assert fixed.selected_sites == ["A"]
    assert fixed.objective["capacity_enabled"] == 1.0
    assert fixed.objective["assigned_tasks_assumed"] == pytest.approx(4.0)
    assert fixed.objective["max_site_load_tasks"] == pytest.approx(4.0)
    assert fixed.status == SolverStatus.LIMIT_REACHED
    assert fixed.stage_status["optimality"] == "heuristic_not_proven"
    assert (
        fixed.stage_status["assignment_source"]
        == "capacity_heuristic_fixed_sites"
    )
    assert fixed.stage_status["capacity_assignment_feasible"] == "true"
    assert {a.cell_id for a in fixed.assignments} == {"1", "2", "3", "4"}
    assert all(a.site_id == "A" for a in fixed.assignments)


def test_zero_weight_degenerate_with_capacity_stays_feasible():
    service = SitingService()
    network = fx.zero_weight_network()
    config = _cap_config(capacity_per_site_tasks=1.0)

    solution = service.solve(network, SitingAlgorithm.MILP, 2, config)
    assert solution.objective["capacity_enabled"] == 1.0
    assert solution.stage_status["optimality"] == "degenerate_objective"
    assert solution.assignments == []
    assert solution.coverage_metrics.covered_weight == 0.0
    assert solution.coverage_metrics.uncovered_by_reason  # 每个未覆盖格仍有原因
