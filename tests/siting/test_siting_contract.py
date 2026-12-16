"""冻结契约一致性：签名、返回对象类型、输入摘要与可复现性。"""

from __future__ import annotations

import inspect

import siting_synthetic_networks as fx
from lowair import interfaces
from lowair.schemas import (
    DecisionResult,
    SitingAlgorithm,
    Solution,
)
from lowair.siting.service import SitingService

METHODS = ("solve", "decide_add_one", "decide_force_site", "decide_outage")


def _params(func, drop_self: bool):
    params = list(inspect.signature(func).parameters.values())
    if drop_self:
        params = params[1:]
    return [(p.name, p.kind, p.default) for p in params]


def test_public_signatures_match_frozen_protocol():
    service = SitingService()
    for name in METHODS:
        protocol = getattr(interfaces.SitingService, name)
        implementation = getattr(service, name)
        assert _params(protocol, drop_self=True) == _params(
            implementation, drop_self=False
        ), name


def test_returns_frozen_contract_objects():
    service = SitingService()
    network = fx.truth_example()
    config = fx.siting_config()

    solution = service.solve(network, SitingAlgorithm.MILP, 2, config)
    assert isinstance(solution, Solution)

    decision = service.decide_add_one(network, solution, config)
    assert isinstance(decision, DecisionResult)
    assert isinstance(decision.solution, Solution)


def test_input_hash_tracks_conditions():
    service = SitingService()
    network = fx.truth_example()
    config = fx.siting_config()

    base = service.solve(network, SitingAlgorithm.MILP, 2, config)
    other_k = service.solve(network, SitingAlgorithm.MILP, 1, config)
    other_alg = service.solve(network, SitingAlgorithm.GREEDY, 2, config)
    other_seed = service.solve(network, SitingAlgorithm.RANDOM, 2, config, None, 1)

    assert base.input_hash != other_k.input_hash
    assert base.input_hash != other_alg.input_hash
    assert base.input_hash != other_seed.input_hash
    assert base.stage_status["network_input_hash"] == network.input_hash


def test_identical_inputs_are_reproducible():
    service = SitingService()
    network = fx.random_instance(31, n_candidates=8, n_cells=12, density=0.5)
    config = fx.siting_config()

    first = service.solve(network, SitingAlgorithm.MILP, 3, config)
    second = service.solve(network, SitingAlgorithm.MILP, 3, config)
    assert first.solution_id == second.solution_id
    assert first.selected_sites == second.selected_sites
    assert first.objective == second.objective


def test_weight_scale_is_recorded():
    service = SitingService()
    network = fx.truth_example()
    config = fx.siting_config(weight_scale=100)

    solution = service.solve(network, SitingAlgorithm.MILP, 2, config)
    assert solution.stage_status["weight_scale"] == "100"
    assert solution.objective["weight_scale"] == 100.0
    assert solution.objective["stage1_objective_scaled"] == 600.0
