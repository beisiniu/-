"""验收：同任务文件 + 同配置 + 同种子 ⇒ 完全相同的事件流。"""

from __future__ import annotations

import lowair_sim_fixtures as fx
from lowair.simulation import SimulationService

SERVICE = SimulationService()


def _fixture_tasks():
    return [
        fx.make_task("A", "C1", release_s=0.0, due_s=20000.0, priority=1),
        fx.make_task("B", "C2", release_s=120.0, due_s=20000.0, priority=2),
        fx.make_task("C", "C1", release_s=240.0, due_s=900.0, priority=3),
        fx.make_task("D", "C3", release_s=300.0, due_s=20000.0),
        fx.make_task("E", "C2", release_s=360.0, due_s=20000.0, priority=1),
        fx.make_task("F", "C1", release_s=420.0, due_s=20000.0, quantity=2, mass_kg_assumed=2.0),
    ]


def _run(task_set, **overrides):
    return SERVICE.simulate(
        fx.SCENARIO_ID,
        fx.default_solution(),
        fx.default_network(),
        task_set,
        fx.make_config(**overrides),
        fx.aircraft(),
    )


def _signature(result):
    return [
        (
            event.time_s,
            event.sequence,
            str(event.type),
            event.task_id,
            event.drone_id,
            event.site_id,
            event.payload,
        )
        for event in result.events
    ]


def test_same_inputs_give_identical_events():
    task_set = fx.make_task_set(_fixture_tasks())
    first = _run(task_set, fleet_per_site=1)
    second = _run(task_set, fleet_per_site=1)

    assert _signature(first) == _signature(second)
    assert first.events == second.events
    assert first.metrics == second.metrics
    assert first.task_states == second.task_states
    assert first.result_id == second.result_id
    assert first.input_hash == second.input_hash


def test_event_ids_are_stable_between_runs():
    task_set = fx.make_task_set(_fixture_tasks())
    first = _run(task_set)
    second = _run(task_set)
    assert [event.event_id for event in first.events] == [event.event_id for event in second.events]
    assert first.events[0].event_id.startswith(first.result_id)


def test_runtime_is_not_part_of_the_result_identity():
    task_set = fx.make_task_set(_fixture_tasks())
    first = _run(task_set)
    second = _run(task_set)
    assert first.runtime_ms >= 0.0
    assert second.runtime_ms >= 0.0
    assert first.input_hash == second.input_hash


def test_event_order_is_independent_of_task_file_order():
    tasks = _fixture_tasks()
    forward = _run(fx.make_task_set(tasks))
    backward = _run(fx.make_task_set(list(reversed(tasks))))
    assert _signature(forward) == _signature(backward)


def test_generated_task_set_is_reproducible_and_drives_identical_events():
    cells = fx.default_cells()
    first_set = SERVICE.generate_task_set(
        fx.SCENARIO_ID, fx.CASE_ID, cells, 4.0, 20240601, 1.5, 2000.0, 28800.0, 3600.0
    )
    second_set = SERVICE.generate_task_set(
        fx.SCENARIO_ID, fx.CASE_ID, cells, 4.0, 20240601, 1.5, 2000.0, 28800.0, 3600.0
    )
    assert first_set.hash == second_set.hash
    assert first_set.tasks == second_set.tasks
    assert first_set.task_set_id == second_set.task_set_id

    first = SERVICE.simulate(
        fx.SCENARIO_ID,
        fx.default_solution(),
        fx.default_network(),
        first_set,
        fx.make_config(task_set_hash=first_set.hash),
        fx.aircraft(),
    )
    second = SERVICE.simulate(
        fx.SCENARIO_ID,
        fx.default_solution(),
        fx.default_network(),
        second_set,
        fx.make_config(task_set_hash=second_set.hash),
        fx.aircraft(),
    )
    assert _signature(first) == _signature(second)
    assert first.metrics == second.metrics


def test_task_set_hash_ignores_generation_time():
    cells = fx.default_cells()
    first = SERVICE.generate_task_set(
        fx.SCENARIO_ID, fx.CASE_ID, cells, 4.0, 7, 1.5, 2000.0, 28800.0, 3600.0
    )
    second = SERVICE.generate_task_set(
        fx.SCENARIO_ID, fx.CASE_ID, cells, 4.0, 7, 1.5, 2000.0, 28800.0, 3600.0
    )
    assert first.hash == second.hash
    assert first.generated_at is not None


def test_different_seed_changes_the_task_file():
    cells = fx.default_cells()
    first = SERVICE.generate_task_set(
        fx.SCENARIO_ID, fx.CASE_ID, cells, 4.0, 1, 1.5, 2000.0, 28800.0, 3600.0
    )
    second = SERVICE.generate_task_set(
        fx.SCENARIO_ID, fx.CASE_ID, cells, 4.0, 2, 1.5, 2000.0, 28800.0, 3600.0
    )
    assert first.hash != second.hash
