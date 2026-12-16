"""未覆盖原因：每个未覆盖格都必须有来自数据的明确分类。"""

from __future__ import annotations

import siting_synthetic_networks as fx
from lowair.schemas import SitingAlgorithm
from lowair.siting.reasons import (
    REASON_BUDGET,
    REASON_DISABLED_SITE,
    REASON_EDGE_REJECTED_PREFIX,
    REASON_NO_RECEIVER,
    REASON_NO_SERVICE_EDGE,
    REASON_NOT_REACHABLE,
)
from lowair.siting.service import SitingService


def _reasons(solution):
    return {cell_id: reason for cell_id, reason in _reason_items(solution)}


def _reason_items(solution):
    return [
        (cell_id, reason)
        for cell_id, reason in solution.coverage_metrics.uncovered_by_reason.items()
    ]


def test_every_uncovered_cell_has_a_reason():
    service = SitingService()
    network = fx.mixed_reason_network()
    config = fx.siting_config()

    solution = service.solve(network, SitingAlgorithm.MILP, 1, config)
    covered = {a.cell_id for a in solution.assignments}
    explained = service.explain_uncovered(network, solution, config)

    explained_ids = {item.cell_id for item in explained}
    all_ids = {cell.cell_id for cell in network.cells}
    assert explained_ids == all_ids - covered
    for item in explained:
        assert item.reason
        assert item.detail
        assert item.weight >= 0.0

    weights = {cell.cell_id: cell.demand_weight for cell in network.cells}
    uncovered_weight = sum(weights[cid] for cid in explained_ids)
    assert abs(
        uncovered_weight
        - (
            solution.coverage_metrics.total_weight
            - solution.coverage_metrics.covered_weight
        )
    ) < 1e-9
    assert abs(
        sum(solution.coverage_metrics.uncovered_by_reason.values()) - uncovered_weight
    ) < 1e-9


def test_data_derived_reason_codes():
    service = SitingService()
    network = fx.mixed_reason_network()
    config = fx.siting_config()

    solution = service.solve(network, SitingAlgorithm.MILP, 1, config)
    by_cell = {
        item.cell_id: item
        for item in service.explain_uncovered(network, solution, config)
    }

    assert by_cell["n1"].reason == REASON_NO_RECEIVER
    assert by_cell["n2"].reason == REASON_NO_SERVICE_EDGE
    assert by_cell["n3"].reason.startswith(REASON_EDGE_REJECTED_PREFIX)
    assert "NO_PATH" in by_cell["n3"].reason
    assert "ENDURANCE_LIMIT" in by_cell["n3"].reason
    assert by_cell["n5"].reason in (REASON_NOT_REACHABLE, REASON_BUDGET)


def test_disabled_site_reason():
    service = SitingService()
    network = fx.mixed_reason_network()
    config = fx.siting_config(disabled=["C"])

    solution = service.solve(network, SitingAlgorithm.MILP, 1, config)
    by_cell = {
        item.cell_id: item
        for item in service.explain_uncovered(network, solution, config)
    }
    assert by_cell["n4"].reason == REASON_DISABLED_SITE
    assert "C" in by_cell["n4"].disabled_candidate_ids


def test_budget_reason():
    service = SitingService()
    network = fx.mixed_reason_network()
    config = fx.siting_config(budget=150.0)

    solution = service.solve(network, SitingAlgorithm.MILP, 2, config, 150.0)
    assert solution.selected_sites == ["A"]
    by_cell = {
        item.cell_id: item
        for item in service.explain_uncovered(network, solution, config, 150.0)
    }
    assert by_cell["n4"].reason == REASON_BUDGET


def test_no_receiver_cells_stay_in_denominator():
    service = SitingService()
    network = fx.mixed_reason_network()
    config = fx.siting_config()

    solution = service.solve(network, SitingAlgorithm.MILP, 3, config)
    total = sum(cell.demand_weight for cell in network.cells)
    assert solution.coverage_metrics.total_weight == total
    assert solution.coverage_metrics.no_receiver_cell_count == 1
