"""验收：公开签名与冻结契约一致；输入不匹配与非法输入按错误码失败。"""

from __future__ import annotations

import inspect

import lowair_sim_fixtures as fx
import pytest
from lowair.interfaces import SimulationService as SimulationServiceProtocol
from lowair.schemas import Event, SimulationResult, TaskSet
from lowair.schemas.common import ErrorCode, LowairError, ServiceMode
from lowair.simulation import SimulationService

SERVICE = SimulationService()


def _parameters(func):
    return [
        (name, parameter.kind, parameter.default)
        for name, parameter in inspect.signature(func).parameters.items()
        if name != "self"
    ]


def test_public_signatures_match_the_frozen_protocol():
    assert _parameters(SimulationService.generate_task_set) == _parameters(
        SimulationServiceProtocol.generate_task_set
    )
    assert _parameters(SimulationService.simulate) == _parameters(SimulationServiceProtocol.simulate)


def test_service_implements_the_protocol_structurally():
    for name in ("generate_task_set", "simulate"):
        assert callable(getattr(SERVICE, name))


def test_results_are_frozen_schema_objects():
    task_set = SERVICE.generate_task_set(
        fx.SCENARIO_ID, fx.CASE_ID, fx.default_cells(), 5.0, 11, 1.5, 2000.0, 28800.0, 3600.0
    )
    assert isinstance(task_set, TaskSet)

    result = SERVICE.simulate(
        fx.SCENARIO_ID,
        fx.default_solution(),
        fx.default_network(),
        task_set,
        fx.make_config(),
        fx.aircraft(),
    )
    assert isinstance(result, SimulationResult)
    assert all(isinstance(event, Event) for event in result.events)
    assert result.config == fx.make_config()


def test_stale_task_set_hash_is_rejected():
    task_set = fx.make_task_set([fx.make_task("T1", "C1", release_s=0.0, due_s=3600.0)])
    with pytest.raises(LowairError) as excinfo:
        SERVICE.simulate(
            fx.SCENARIO_ID,
            fx.default_solution(),
            fx.default_network(),
            task_set,
            fx.make_config(task_set_hash="0" * 64),
            fx.aircraft(),
        )
    assert excinfo.value.code == ErrorCode.STALE_INPUT


def test_network_from_another_scenario_is_rejected():
    network = fx.make_network(
        candidates=fx.default_sites(),
        receivers=fx.default_receivers(),
        cells=fx.default_cells(),
        routes=fx.default_routes(),
        edges=fx.default_edges(),
        scenario_id="SCN-OTHER",
    )
    task_set = fx.make_task_set([fx.make_task("T1", "C1", release_s=0.0, due_s=3600.0)])
    with pytest.raises(LowairError) as excinfo:
        SERVICE.simulate(
            fx.SCENARIO_ID, fx.default_solution(), network, task_set, fx.make_config(), fx.aircraft()
        )
    assert excinfo.value.code == ErrorCode.STALE_INPUT


def test_assignment_to_unselected_site_is_rejected():
    solution = fx.make_solution(
        ["S2"],
        [fx.make_assignment("C1", "S1", ServiceMode.FLIGHT, fx.C1_DELIVERY_S, 120.0)],
        total_weight=120.0,
        covered_weight=120.0,
    )
    task_set = fx.make_task_set([fx.make_task("T1", "C1", release_s=0.0, due_s=3600.0)])
    with pytest.raises(LowairError) as excinfo:
        SERVICE.simulate(
            fx.SCENARIO_ID, solution, fx.default_network(), task_set, fx.make_config(), fx.aircraft()
        )
    assert excinfo.value.code == ErrorCode.VALIDATION_ERROR


def test_task_for_unknown_cell_is_rejected():
    network = fx.make_network(
        candidates=fx.default_sites(),
        receivers=fx.default_receivers(),
        cells=[],
        routes=fx.default_routes(),
        edges=fx.default_edges(),
    )
    task_set = fx.make_task_set([fx.make_task("T1", "C1", release_s=0.0, due_s=3600.0)])
    with pytest.raises(LowairError) as excinfo:
        SERVICE.simulate(
            fx.SCENARIO_ID, fx.default_solution(), network, task_set, fx.make_config(), fx.aircraft()
        )
    assert excinfo.value.code == ErrorCode.VALIDATION_ERROR


def test_zero_fleet_leaves_tasks_unfinished_without_crashing():
    task_set = fx.make_task_set([fx.make_task("T1", "C1", release_s=0.0, due_s=3600.0)])
    result = SERVICE.simulate(
        fx.SCENARIO_ID,
        fx.default_solution(),
        fx.default_network(),
        task_set,
        fx.make_config(fleet_per_site=0),
        fx.aircraft(),
    )
    assert result.metrics.total_drones == 0
    assert result.metrics.unfinished == 1
    assert result.metrics.delivered == 0
    # 截止时刻已过仍未派工：任务被标记逾时后一直等到停止时刻。
    assert fx.event_index(result, "unfinished", "T1").payload["state"] == "overdue"
    assert fx.event_index(result, "overdue", "T1").time_s == 3600.0


def test_no_selected_sites_rejects_everything():
    solution = fx.make_solution([], [], total_weight=260.0, covered_weight=0.0)
    task_set = fx.make_task_set([fx.make_task("T1", "C1", release_s=0.0, due_s=3600.0)])
    result = SERVICE.simulate(
        fx.SCENARIO_ID, solution, fx.default_network(), task_set, fx.make_config(), fx.aircraft()
    )
    assert result.metrics.total_drones == 0
    assert result.metrics.rejected == 1
    assert result.metrics.released == 1
