"""P1 容量约束下的三个决策动作（增一站 / 强制某站 / 停站即时恢复）。

覆盖：
- 父方案不可变、结果带 parent_solution_id 与容量口径的 fixed_conditions；
- add_one：在 S∪{c} 上用容量感知分配重算（不是覆盖并集）；构造“容量改变最优
  新增候选”的实例（无容量选 B，容量下选 C）；增量（启发式）与 K+1 重设计分列；
- force_site：容量 MILP 追加 x_i=1 两阶段重解，证明性标注与差异实算；
- outage：只在其余已建站上重分配，不新增站点、不迁移机队，容量受约束，
  恢复/不可恢复计数与权重实算，receiver_unavailable 语义不变；
- 父方案/网络指纹检查（STALE_INPUT）在容量下保持生效。
"""

from __future__ import annotations

import numpy as np
import pytest
import siting_synthetic_networks as fx
from lowair.decisions.diff import diff_solutions
from lowair.hashing import stable_hash
from lowair.schemas import (
    DecisionKind,
    ErrorCode,
    LowairError,
    SitingAlgorithm,
    SolverStatus,
)
from lowair.siting.matrix import build_service_matrix, cell_tasks_in_window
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
    loads = np.zeros(matrix.m, dtype=float)
    seen: set[str] = set()
    for assignment in solution.assignments:
        assert assignment.cell_id not in seen, "同一格不得分配到多个站点"
        seen.add(assignment.cell_id)
        assert assignment.site_id in selected
        i = site_index[assignment.site_id]
        j = cell_index[assignment.cell_id]
        assert matrix.eligible[i, j]
        loads[i] += float(q[j])
        assert float(q[j]) <= capacity + 1e-9
    for i, cid in enumerate(matrix.candidate_ids):
        cap = capacity if cid in selected else 0.0
        assert loads[i] <= cap + 1e-9, (cid, loads[i], cap)
    assert solution.objective["max_site_load_tasks"] == pytest.approx(
        float(loads.max()) if matrix.m else 0.0
    )
    return loads


def _add_one_network():
    """构造“容量改变 add_one 最优候选”的实例（C=10）。

    - 父集合 {A}：无容量覆盖 c1+c2+c3=15；容量下 A 最多接入 c1(6)+c2(4)=10；
    - 加 B：无容量增益 5 且总时效 101 更优（c1、c4 由 B 服务）；
    - 加 C：无容量增益同为 5 但总时效 110 更差；
    - 容量下 {A,B} 只能覆盖 15（B 无剩余容量接 c4），{A,C} 可覆盖全部 20：
      容量改变了增一站的最优候选（B → C）。
    """

    cover = {
        "A": {"c1": 10.0, "c2": 10.0, "c3": 10.0},
        "B": {"c1": 1.0, "c4": 1.0},
        "C": {"c3": 1.0, "c4": 1.0},
    }
    weights = {"c1": 6.0, "c2": 4.0, "c3": 5.0, "c4": 5.0}
    return fx._network_from_spec(cover, weights)


def test_capacity_add_one_changes_best_candidate():
    service = SitingService()
    network = _add_one_network()

    # 无容量对照：加 B（新增覆盖 +5，总时效 101 < 110）
    plain_config = fx.siting_config(forced=["A"])
    plain_parent = service.solve(network, SitingAlgorithm.MILP, 1, plain_config)
    assert plain_parent.selected_sites == ["A"]
    assert plain_parent.coverage_metrics.covered_weight == 15.0
    plain_decision = service.decide_add_one(network, plain_parent, plain_config)
    assert plain_decision.fixed_conditions["added_site"] == "B"
    assert plain_decision.solution.coverage_metrics.covered_weight == 20.0

    # 容量版父方案：A 的容量 10 被 c1+c2 占满
    config = _cap_config(forced=["A"], capacity_per_site_tasks=10.0)
    parent = service.solve(network, SitingAlgorithm.MILP, 1, config)
    assert parent.selected_sites == ["A"]
    assert parent.stage_status["optimality"] == "lexicographic_optimal"
    assert {a.cell_id: a.site_id for a in parent.assignments} == {
        "c1": "A",
        "c2": "A",
    }
    assert parent.coverage_metrics.covered_weight == 10.0
    parent_hash = stable_hash(parent)

    decision = service.decide_add_one(network, parent, config)
    assert decision.kind == DecisionKind.ADD_ONE
    assert decision.parent_solution_id == parent.solution_id
    assert decision.fixed_conditions["parent_solution_id"] == parent.solution_id
    assert decision.fixed_conditions["network_input_hash"] == network.input_hash
    assert decision.fixed_conditions["added_site"] == "C"
    assert decision.fixed_conditions["added_site"] != plain_decision.fixed_conditions[
        "added_site"
    ]
    assert decision.fixed_conditions["capacity_enabled"] is True
    assert decision.fixed_conditions["capacity"] == "capacity_constrained_tasks_window"
    assert decision.fixed_conditions["capacity_per_site_tasks"] == 10.0
    assert (
        decision.fixed_conditions["incremental_assignment_source"]
        == "capacity_heuristic_fixed_sites"
    )

    solution = decision.solution
    assert set(solution.selected_sites) == {"A", "C"}
    assert {a.cell_id: a.site_id for a in solution.assignments} == {
        "c1": "A",
        "c2": "A",
        "c3": "C",
        "c4": "C",
    }
    assert solution.coverage_metrics.covered_weight == 20.0
    assert solution.objective["weighted_service_time_s"] == pytest.approx(110.0)
    assert solution.objective["capacity_enabled"] == 1.0
    assert solution.objective["max_site_load_tasks"] == pytest.approx(10.0)
    assert solution.status == SolverStatus.LIMIT_REACHED
    assert solution.stage_status["optimality"] == "heuristic_not_proven"
    assert solution.stage_status["assignment_source"] == "capacity_heuristic_fixed_sites"
    _assert_capacity_feasible(network, config, solution)

    assert decision.deltas["incremental_proven_optimal"] == 0.0
    assert decision.deltas["covered_weight_delta"] == pytest.approx(10.0)
    assert decision.deltas["candidates_evaluated"] == 2.0
    assert any("容量约束启用" in note for note in decision.notes)
    # 父方案保持不变
    assert stable_hash(parent) == parent_hash


def test_capacity_add_one_on_example_recomputes_assignment():
    service = SitingService()
    network = fx.capacity_example()
    config = _cap_config()
    parent = service.solve(network, SitingAlgorithm.MILP, 1, config)
    assert parent.selected_sites == ["A"]
    assert parent.coverage_metrics.covered_weight == 8.0
    parent_hash = stable_hash(parent)

    decision = service.decide_add_one(network, parent, config)
    solution = decision.solution
    assert decision.parent_solution_id == parent.solution_id
    assert decision.fixed_conditions["added_site"] == "B"
    assert solution.selected_sites == ["A", "B"]
    assert {a.cell_id: a.site_id for a in solution.assignments} == {
        "c1": "A",
        "c2": "B",
        "c3": "B",
    }
    assert solution.coverage_metrics.covered_weight == 12.0
    assert solution.objective["weighted_service_time_s"] == pytest.approx(150.0)
    assert solution.stage_status["optimality"] == "heuristic_not_proven"
    assert solution.stage_status["assignment_source"] == "capacity_heuristic_fixed_sites"
    assert solution.stage_status["capacity_assignment_feasible"] == "true"
    _assert_capacity_feasible(network, config, solution)

    # 增量（启发式）与 K+1 重设计（容量 MILP，已证最优）分开报告
    assert decision.fixed_conditions["replan_k"] == 2
    assert decision.deltas["replan_k"] == 2.0
    assert decision.deltas["replan_proven_optimal"] == 1.0
    assert decision.deltas["replan_covered_weight"] == pytest.approx(12.0)
    assert decision.deltas["replan_coverage_ratio_delta"] == pytest.approx(4.0 / 22.0)
    assert decision.deltas["incremental_proven_optimal"] == 0.0
    assert decision.deltas["covered_weight_delta"] == pytest.approx(4.0)
    assert stable_hash(parent) == parent_hash


def test_capacity_add_one_with_baseline_parent_keeps_algorithm_and_honesty():
    service = SitingService()
    network = fx.capacity_example()
    config = _cap_config()
    parent = service.solve(network, SitingAlgorithm.GREEDY, 1, config)
    assert parent.selected_sites == ["A"]
    assert parent.stage_status["optimality"] == "heuristic_not_proven"

    decision = service.decide_add_one(network, parent, config)
    assert decision.fixed_conditions["replan_algorithm"] == "greedy"
    assert decision.solution.algorithm == SitingAlgorithm.GREEDY
    assert decision.solution.selected_sites == ["A", "B"]
    assert decision.solution.stage_status["optimality"] == "heuristic_not_proven"
    assert decision.deltas["incremental_proven_optimal"] == 0.0
    assert decision.deltas["replan_proven_optimal"] == 0.0
    _assert_capacity_feasible(network, config, decision.solution)


def test_capacity_force_site_solves_capacity_milp_with_forced_site():
    service = SitingService()
    network = fx.capacity_example()
    config = _cap_config()
    parent = service.solve(network, SitingAlgorithm.MILP, 1, config)
    assert parent.selected_sites == ["A"]
    parent_hash = stable_hash(parent)

    decision = service.decide_force_site(network, parent, "B", config)
    solution = decision.solution
    assert decision.kind == DecisionKind.FORCE_SITE
    assert decision.parent_solution_id == parent.solution_id
    assert decision.fixed_conditions["forced_site"] == "B"
    assert decision.fixed_conditions["forced_sites_after"] == ["B"]
    assert decision.fixed_conditions["k"] == 1
    assert decision.fixed_conditions["capacity_enabled"] is True
    assert decision.fixed_conditions["capacity"] == "capacity_constrained_tasks_window"
    assert (
        decision.fixed_conditions["counterfactual_assignment_source"]
        == "milp_stage2_y"
    )
    assert solution.selected_sites == ["B"]
    assert {a.cell_id: a.site_id for a in solution.assignments} == {
        "c1": "B",
        "c3": "B",
    }
    assert solution.coverage_metrics.covered_weight == 8.0
    assert solution.objective["weighted_service_time_s"] == pytest.approx(
        6.0 * 50.0 + 2.0 * 5.0
    )
    assert solution.status == SolverStatus.OPTIMAL
    assert solution.stage_status["optimality"] == "lexicographic_optimal"
    assert solution.stage_status["assignment_source"] == "milp_stage2_y"
    assert solution.stage_status["stage1.verified"] == "true"
    assert solution.stage_status["stage2.verified"] == "true"
    assert decision.deltas["proven_optimal"] == 1.0
    assert decision.deltas["forced_site_already_selected"] == 0.0
    _assert_capacity_feasible(network, config, solution)

    diff = diff_solutions(parent, solution)
    assert decision.deltas["benefited_cell_count"] == float(
        len(diff.newly_covered) + len(diff.improved)
    )
    assert decision.deltas["harmed_cell_count"] == float(
        len(diff.lost) + len(diff.worsened)
    )
    assert decision.deltas["reassigned_cell_count"] == float(len(diff.reassigned))
    assert decision.deltas["coverage_ratio_delta"] == pytest.approx(0.0)
    assert decision.deltas["weighted_service_time_s_delta"] == pytest.approx(
        310.0 - 260.0
    )
    assert any("容量约束保持启用" in note for note in decision.notes)
    assert stable_hash(parent) == parent_hash


def test_capacity_force_site_from_baseline_parent_is_labelled_heuristic():
    service = SitingService()
    network = fx.capacity_example()
    config = _cap_config()
    parent = service.solve(network, SitingAlgorithm.GREEDY, 1, config)
    assert parent.selected_sites == ["A"]

    decision = service.decide_force_site(network, parent, "B", config)
    solution = decision.solution
    assert solution.selected_sites == ["B"]
    assert solution.status == SolverStatus.LIMIT_REACHED
    assert solution.stage_status["optimality"] == "heuristic_not_proven"
    assert solution.stage_status["assignment_source"] == "capacity_heuristic_fixed_sites"
    assert decision.deltas["proven_optimal"] == 0.0
    assert (
        decision.fixed_conditions["counterfactual_assignment_source"]
        == "capacity_heuristic_fixed_sites"
    )
    assert any("启发式" in note for note in decision.notes)
    _assert_capacity_feasible(network, config, solution)


def test_capacity_outage_reassigns_on_remaining_sites_only():
    service = SitingService()
    network = fx.capacity_example()
    config = _cap_config()
    parent = service.solve(network, SitingAlgorithm.MILP, 2, config)
    assert set(parent.selected_sites) == {"A", "B"}
    assert {a.cell_id: a.site_id for a in parent.assignments} == {
        "c1": "A",
        "c2": "B",
        "c3": "B",
    }
    parent_hash = stable_hash(parent)

    decision = service.decide_outage(network, parent, "B", config)
    solution = decision.solution
    assert decision.kind == DecisionKind.OUTAGE
    assert decision.parent_solution_id == parent.solution_id
    # 不新增站点：结果站点集合恰为父集合去掉故障站
    assert solution.selected_sites == ["A"]
    assert set(solution.selected_sites) <= set(parent.selected_sites) - {"B"}
    assert {a.cell_id: a.site_id for a in solution.assignments} == {
        "c1": "A",
        "c3": "A",
    }
    assert solution.status == SolverStatus.LIMIT_REACHED
    assert solution.stage_status["optimality"] == "heuristic_not_proven"
    assert solution.stage_status["assignment_source"] == "capacity_heuristic_fixed_sites"
    assert solution.objective["max_site_load_tasks"] == pytest.approx(8.0)
    _assert_capacity_feasible(network, config, solution)

    assert decision.fixed_conditions["failed_site"] == "B"
    assert decision.fixed_conditions["remaining_sites"] == ["A"]
    assert decision.fixed_conditions["drones_migrated"] is False
    assert decision.fixed_conditions["resiting_allowed"] is False
    assert decision.fixed_conditions["capacity_enabled"] is True
    assert (
        decision.fixed_conditions["recovery_assignment_source"]
        == "capacity_heuristic_fixed_sites"
    )
    deltas = decision.deltas
    assert deltas["drones_migrated"] == 0.0
    assert deltas["remaining_site_count"] == 1.0
    assert deltas["failed_site_assigned_cell_count"] == 2.0  # c2, c3
    assert deltas["recovered_cell_count"] == 1.0  # c3 由 A 承接
    assert deltas["unrecoverable_cell_count"] == 1.0  # c2 因 A 容量不足不可恢复
    assert deltas["recovered_weight"] == pytest.approx(2.0)
    assert deltas["unrecoverable_weight"] == pytest.approx(4.0)
    assert deltas["proven_optimal"] == 0.0
    assert deltas["coverage_ratio_delta"] == pytest.approx(
        8.0 / 22.0 - 12.0 / 22.0
    )
    assert any("不新增站点" in note for note in decision.notes)
    assert any("容量约束启用" in note for note in decision.notes)
    assert stable_hash(parent) == parent_hash


def test_capacity_outage_receiver_unavailable_semantics_unchanged():
    service = SitingService()
    network = fx.outage_network()
    config = _cap_config(
        capacity_per_site_tasks=100.0, forced=["S1", "S2"]
    )
    parent = service.solve(network, SitingAlgorithm.MILP, 2, config)
    assert set(parent.selected_sites) == {"S1", "S2"}
    assert {a.cell_id: a.site_id for a in parent.assignments} == {
        "c1": "S1",
        "c2": "S1",
    }

    dispatch_only = service.decide_outage(network, parent, "S1", config, False)
    assert dispatch_only.fixed_conditions["receiver_unavailable"] is False
    assert dispatch_only.fixed_conditions["excluded_receivers"] == []
    assert dispatch_only.solution.selected_sites == ["S2"]
    assert dispatch_only.solution.coverage_metrics.covered_weight == 20.0
    assert dispatch_only.deltas["recovered_cell_count"] == 2.0
    assert dispatch_only.deltas["unrecoverable_cell_count"] == 0.0
    assert dispatch_only.deltas["receiver_unavailable"] == 0.0
    assert any("仅发运能力失效" in note for note in dispatch_only.notes)
    _assert_capacity_feasible(network, config, dispatch_only.solution)

    roof_down = service.decide_outage(network, parent, "S1", config, True)
    assert roof_down.fixed_conditions["receiver_unavailable"] is True
    assert roof_down.fixed_conditions["excluded_receivers"] == ["rcv_shared"]
    assert roof_down.solution.selected_sites == ["S2"]
    assert {a.cell_id: a.site_id for a in roof_down.solution.assignments} == {
        "c2": "S2"
    }
    assert roof_down.solution.coverage_metrics.covered_weight == 10.0
    assert roof_down.deltas["recovered_cell_count"] == 1.0
    assert roof_down.deltas["unrecoverable_cell_count"] == 1.0
    assert roof_down.deltas["recovered_weight"] == pytest.approx(10.0)
    assert roof_down.deltas["unrecoverable_weight"] == pytest.approx(10.0)
    assert roof_down.deltas["receiver_unavailable"] == 1.0
    assert any("接收屋顶整体不可用" in note for note in roof_down.notes)
    _assert_capacity_feasible(network, config, roof_down.solution)


def test_capacity_outage_without_remaining_sites_is_not_a_success():
    service = SitingService()
    network = fx.capacity_example()
    config = _cap_config()
    parent = service.solve(network, SitingAlgorithm.MILP, 1, config)
    assert parent.selected_sites == ["A"]

    decision = service.decide_outage(network, parent, "A", config)
    solution = decision.solution
    assert solution.selected_sites == []
    assert solution.assignments == []
    assert solution.coverage_metrics.covered_weight == 0.0
    assert solution.stage_status["optimality"] == "heuristic_not_proven"
    assert decision.deltas["recovered_cell_count"] == 0.0
    assert decision.deltas["unrecoverable_cell_count"] == 2.0
    assert decision.deltas["remaining_site_count"] == 0.0
    assert "没有任何需求被覆盖" in solution.solver_message
    # 未覆盖原因合计仍等于未覆盖权重（q_j > C 的格仍显式说明超容量）
    uncovered_weight = (
        solution.coverage_metrics.total_weight
        - solution.coverage_metrics.covered_weight
    )
    assert sum(solution.coverage_metrics.uncovered_by_reason.values()) == (
        pytest.approx(uncovered_weight)
    )


def test_capacity_decisions_reject_stale_network():
    service = SitingService()
    network = fx.capacity_example()
    config = _cap_config()
    parent = service.solve(network, SitingAlgorithm.MILP, 1, config)

    other = network.model_copy(update={"network_id": "other"})
    other = other.model_copy(
        update={"input_hash": stable_hash("other_network", other.network_id)}
    )
    for call in (
        lambda: service.decide_add_one(other, parent, config),
        lambda: service.decide_force_site(other, parent, "B", config),
        lambda: service.decide_outage(other, parent, "A", config),
    ):
        with pytest.raises(LowairError) as excinfo:
            call()
        assert excinfo.value.code == ErrorCode.STALE_INPUT


def test_capacity_decisions_keep_parent_and_network_immutable():
    service = SitingService()
    network = fx.capacity_example()
    config = _cap_config()
    parent = service.solve(network, SitingAlgorithm.MILP, 2, config)

    before = (
        stable_hash(network),
        stable_hash(parent),
        stable_hash(config),
        list(network.candidates),
        list(network.edges),
        list(parent.selected_sites),
        list(parent.assignments),
    )

    service.decide_add_one(network, parent, config)
    service.decide_force_site(network, parent, "A", config)
    service.decide_outage(network, parent, parent.selected_sites[0], config)

    after = (
        stable_hash(network),
        stable_hash(parent),
        stable_hash(config),
        list(network.candidates),
        list(network.edges),
        list(parent.selected_sites),
        list(parent.assignments),
    )
    assert before == after
