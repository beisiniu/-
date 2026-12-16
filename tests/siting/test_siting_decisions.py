"""三个决策动作：输入不可变、带父方案 ID、同一网络条件、实算差异。"""

from __future__ import annotations

import pytest
import siting_bruteforce as bf
import siting_synthetic_networks as fx
from lowair.decisions.diff import diff_solutions
from lowair.hashing import stable_hash
from lowair.schemas import (
    DecisionKind,
    ErrorCode,
    LowairError,
    SitingAlgorithm,
    SitingConfig,
    SolverStatus,
)
from lowair.siting.service import SitingService


def _parent(service, network, config, algorithm=SitingAlgorithm.MILP, k=2, budget=None):
    return service.solve(network, algorithm, k, config, budget, 3)


def test_add_one_extends_parent_and_reports_replan_separately():
    service = SitingService()
    network = fx.random_instance(7, n_candidates=6, n_cells=10, density=0.5)
    config = fx.siting_config()
    parent = _parent(service, network, config)

    decision = service.decide_add_one(network, parent, config)

    assert decision.kind == DecisionKind.ADD_ONE
    assert decision.parent_solution_id == parent.solution_id
    assert decision.fixed_conditions["parent_solution_id"] == parent.solution_id
    assert decision.fixed_conditions["network_input_hash"] == network.input_hash

    added = decision.fixed_conditions["added_site"]
    assert added is not None
    assert added not in parent.selected_sites
    assert set(decision.solution.selected_sites) == set(parent.selected_sites) | {added}

    # 增量方案必须在 S∪{c} 上重算分配，而不是只取集合并
    coverage, weighted_time = bf.evaluate_sites(
        network, tuple(sorted(decision.solution.selected_sites))
    )
    assert abs(decision.solution.coverage_metrics.covered_weight - coverage) < 1e-9
    assert (
        abs(decision.solution.objective["weighted_service_time_s"] - weighted_time)
        < 1e-6
    )

    # 增量与从头重解分开报告
    assert "coverage_ratio_delta" in decision.deltas
    assert "replan_coverage_ratio" in decision.deltas
    assert decision.deltas["replan_k"] == 3.0
    assert decision.fixed_conditions["replan_k"] == 3
    assert decision.fixed_conditions["replan_selected_sites"]
    assert any("规划重设计" in note for note in decision.notes)
    assert decision.deltas["covered_weight_delta"] >= -1e-9


def test_add_one_respects_budget():
    service = SitingService()
    network = fx.budget_network()
    config = fx.siting_config(budget=100.0)
    parent = service.solve(network, SitingAlgorithm.MILP, 1, config, 100.0, 0)
    assert parent.selected_sites == ["A"]

    decision = service.decide_add_one(network, parent, config)
    assert decision.fixed_conditions["added_site"] is None
    assert decision.solution.selected_sites == ["A"]
    assert decision.deltas["candidates_evaluated"] == 0.0
    assert any("没有可在预算" in note for note in decision.notes)


def test_add_one_keeps_parent_algorithm_for_replan():
    service = SitingService()
    network = fx.random_instance(9, n_candidates=6, n_cells=8, density=0.5)
    config = fx.siting_config()
    parent = _parent(service, network, config, algorithm=SitingAlgorithm.GREEDY, k=1)

    decision = service.decide_add_one(network, parent, config)
    assert decision.fixed_conditions["replan_algorithm"] == "greedy"
    assert decision.solution.algorithm == SitingAlgorithm.GREEDY


def test_force_site_reports_real_differences():
    service = SitingService()
    network = fx.random_instance(13, n_candidates=6, n_cells=10, density=0.5)
    config = fx.siting_config()
    parent = _parent(service, network, config, k=2)

    forced_site = next(
        site for site in network.candidates if site.site_id not in parent.selected_sites
    ).site_id
    decision = service.decide_force_site(network, parent, forced_site, config)

    assert decision.kind == DecisionKind.FORCE_SITE
    assert decision.parent_solution_id == parent.solution_id
    assert forced_site in decision.solution.selected_sites
    assert len(decision.solution.selected_sites) <= 2
    assert decision.fixed_conditions["forced_site"] == forced_site
    assert decision.fixed_conditions["k"] == 2

    diff = diff_solutions(parent, decision.solution)
    assert decision.deltas["benefited_cell_count"] == float(
        len(diff.newly_covered) + len(diff.improved)
    )
    assert decision.deltas["harmed_cell_count"] == float(
        len(diff.lost) + len(diff.worsened)
    )
    assert decision.deltas["coverage_ratio_delta"] == pytest.approx(
        decision.solution.coverage_metrics.coverage_ratio
        - parent.coverage_metrics.coverage_ratio
    )
    assert not any("贡献低" in note for note in decision.notes)


def test_force_site_rejects_disabled_and_unknown():
    service = SitingService()
    network = fx.truth_example()
    config = fx.siting_config(disabled=["C"])
    parent = service.solve(network, SitingAlgorithm.MILP, 2, config, None, 0)

    with pytest.raises(LowairError) as excinfo:
        service.decide_force_site(network, parent, "C", config)
    assert excinfo.value.code == ErrorCode.VALIDATION_ERROR

    with pytest.raises(LowairError) as excinfo:
        service.decide_force_site(network, parent, "ZZ", config)
    assert excinfo.value.code == ErrorCode.STALE_INPUT


def test_outage_uses_only_remaining_built_sites():
    service = SitingService()
    network = fx.outage_network()
    config = fx.siting_config()
    parent = service.solve(network, SitingAlgorithm.MILP, 2, config, None, 0)
    assert set(parent.selected_sites) == {"S1", "S2"}

    decision = service.decide_outage(network, parent, "S1", config)

    assert decision.kind == DecisionKind.OUTAGE
    assert decision.parent_solution_id == parent.solution_id
    assert decision.solution.selected_sites == ["S2"]
    assert decision.fixed_conditions["failed_site"] == "S1"
    assert decision.fixed_conditions["drones_migrated"] is False
    assert decision.fixed_conditions["resiting_allowed"] is False
    assert decision.deltas["drones_migrated"] == 0.0
    assert decision.deltas["recovered_cell_count"] == 2.0
    assert decision.deltas["unrecoverable_cell_count"] == 0.0
    assert decision.deltas["coverage_ratio_delta"] == 0.0
    assert decision.solution.coverage_metrics.coverage_ratio == 1.0


def test_outage_receiver_unavailable_is_a_different_scenario():
    service = SitingService()
    network = fx.outage_network()
    config = fx.siting_config()
    parent = service.solve(network, SitingAlgorithm.MILP, 2, config, None, 0)

    dispatch_only = service.decide_outage(network, parent, "S1", config, False)
    roof_down = service.decide_outage(network, parent, "S1", config, True)

    assert roof_down.fixed_conditions["receiver_unavailable"] is True
    assert roof_down.fixed_conditions["excluded_receivers"] == ["rcv_shared"]
    assert roof_down.deltas["unrecoverable_cell_count"] == 1.0
    assert roof_down.deltas["recovered_cell_count"] == 1.0
    assert roof_down.solution.coverage_metrics.covered_weight == 10.0
    assert dispatch_only.solution.coverage_metrics.covered_weight == 20.0
    assert any("接收屋顶整体不可用" in note for note in roof_down.notes)
    assert any("仅发运能力失效" in note for note in dispatch_only.notes)


def test_outage_without_remaining_sites_is_not_a_success():
    service = SitingService()
    network = fx.outage_network()
    config = fx.siting_config()
    parent = service.solve(network, SitingAlgorithm.MILP, 1, config, None, 0)
    assert parent.selected_sites == ["S1"]

    decision = service.decide_outage(network, parent, "S1", config)
    assert decision.solution.selected_sites == []
    assert decision.solution.assignments == []
    assert decision.solution.coverage_metrics.covered_weight == 0.0
    assert decision.deltas["unrecoverable_cell_count"] == 2.0
    assert "没有任何需求被覆盖" in decision.solution.solver_message


def test_outage_rejects_site_not_in_parent():
    service = SitingService()
    network = fx.outage_network()
    config = fx.siting_config()
    parent = service.solve(network, SitingAlgorithm.MILP, 1, config, None, 0)

    with pytest.raises(LowairError) as excinfo:
        service.decide_outage(network, parent, "S2", config)
    assert excinfo.value.code == ErrorCode.VALIDATION_ERROR


def test_decisions_keep_inputs_immutable():
    service = SitingService()
    network = fx.random_instance(21, n_candidates=6, n_cells=8, density=0.5)
    config = fx.siting_config()
    parent = _parent(service, network, config)

    before = (
        stable_hash(network),
        stable_hash(parent),
        stable_hash(config),
        list(network.candidates),
        list(network.edges),
        list(parent.selected_sites),
    )

    service.decide_add_one(network, parent, config)
    service.decide_force_site(network, parent, "S0", config)
    service.decide_outage(network, parent, parent.selected_sites[0], config)

    after = (
        stable_hash(network),
        stable_hash(parent),
        stable_hash(config),
        list(network.candidates),
        list(network.edges),
        list(parent.selected_sites),
    )
    assert before == after


def test_decisions_reject_stale_network():
    service = SitingService()
    network = fx.truth_example()
    config = fx.siting_config()
    parent = _parent(service, network, config)

    other = fx.truth_example().model_copy(update={"network_id": "other"})
    other = other.model_copy(
        update={"input_hash": stable_hash("other_network", other.network_id)}
    )
    with pytest.raises(LowairError) as excinfo:
        service.decide_add_one(other, parent, config)
    assert excinfo.value.code == ErrorCode.STALE_INPUT


def test_decisions_require_valid_capacity_parameters():
    """容量配置缺参数时三个决策动作都 VALIDATION_ERROR（绝不静默忽略容量）。

    容量启用且参数有效时三个决策动作可用，见 test_siting_capacity_decisions.py。
    """

    service = SitingService()
    network = fx.truth_example()
    config = fx.siting_config()
    parent = _parent(service, network, config)
    capacity_config = SitingConfig(k_max=5, capacity_enabled=True)

    for call in (
        lambda: service.decide_add_one(network, parent, capacity_config),
        lambda: service.decide_force_site(network, parent, "A", capacity_config),
        lambda: service.decide_outage(network, parent, "B", capacity_config),
    ):
        with pytest.raises(LowairError) as excinfo:
            call()
        assert excinfo.value.code == ErrorCode.VALIDATION_ERROR


def test_decision_solution_is_a_contract_object():
    service = SitingService()
    network = fx.random_instance(23, n_candidates=6, n_cells=8, density=0.5)
    config = fx.siting_config()
    parent = _parent(service, network, config)

    decision = service.decide_add_one(network, parent, config)
    assert decision.solution.input_hash
    assert decision.solution.runtime_ms >= 0.0
    assert decision.decision_id
    assert isinstance(decision.deltas, dict)
    assert all(isinstance(value, float) for value in decision.deltas.values())
    assert decision.solution.status in list(SolverStatus)
