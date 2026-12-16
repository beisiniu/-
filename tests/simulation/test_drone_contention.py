"""验收：两任务争用同一架机；返程未结束不得复用；已交付与已返回是两件事。"""

from __future__ import annotations

import lowair_sim_fixtures as fx
from lowair.simulation import SimulationService

SERVICE = SimulationService()


def _run(tasks, **config_overrides):
    task_set = fx.make_task_set(tasks)
    return SERVICE.simulate(
        fx.SCENARIO_ID,
        fx.default_solution(),
        fx.default_network(),
        task_set,
        fx.make_config(fleet_per_site=1, **config_overrides),
        fx.aircraft(),
    )


def _occupancy(result):
    """按无人机汇总占用区间 [装载开始, 周转完成]（未完成周转的按最后事件时间截断）。"""
    spans: dict[str, list[tuple[float, float, str]]] = {}
    for task in result.task_states:
        if task.drone_id is None:
            continue
        loading = fx.event_index(result, "loading", task.task_id)
        done = [
            event
            for event in result.events
            if event.task_id == task.task_id and str(event.type) == "turnaround_complete"
        ]
        end = done[0].time_s if done else max(event.time_s for event in result.events)
        spans.setdefault(task.drone_id, []).append((loading.time_s, end, task.task_id))
    return spans


def _assert_no_double_booking(result):
    for drone_id, spans in _occupancy(result).items():
        ordered = sorted(spans)
        for (start_a, end_a, task_a), (start_b, end_b, task_b) in zip(ordered, ordered[1:]):
            assert end_a <= start_b, (
                f"drone {drone_id} double booked: {task_a}[{start_a},{end_a}] overlaps {task_b}[{start_b},{end_b}]"
            )


def test_two_tasks_one_drone_second_waits():
    tasks = [
        fx.make_task("A", "C1", release_s=100.0, due_s=3700.0),
        fx.make_task("B", "C2", release_s=200.0, due_s=3800.0),
    ]
    result = _run(tasks)

    a_done = fx.event_index(result, "turnaround_complete", "A")
    b_loading = fx.event_index(result, "loading", "B")

    assert a_done.time_s == 995.0
    assert b_loading.time_s == 995.0, "第二个任务必须等到第一架机周转完成"
    assert fx.event_index(result, "queued", "B").time_s == 200.0
    assert result.task_states[0].drone_id == result.task_states[1].drone_id == "S1-D00"
    assert result.metrics.peak_queue == 1
    assert result.metrics.delivered == 2
    _assert_no_double_booking(result)


def test_delivered_is_not_returned():
    tasks = [
        fx.make_task("A", "C1", release_s=100.0, due_s=3700.0),
        fx.make_task("B", "C2", release_s=200.0, due_s=3800.0),
        fx.make_task("C", "C1", release_s=300.0, due_s=3900.0),
    ]
    result = _run(tasks)

    a_delivered = fx.event_index(result, "delivered", "A")
    a_returned = fx.event_index(result, "turnaround_complete", "A")
    b_loading = fx.event_index(result, "loading", "B")

    assert a_delivered.time_s == 595.0
    assert a_returned.time_s == 995.0
    assert b_loading.time_s > a_delivered.time_s
    assert b_loading.time_s == a_returned.time_s

    # 三任务严格串行，任何时刻同一架机只有一个任务。
    _assert_no_double_booking(result)
    order = [
        (event.task_id, event.time_s)
        for event in result.events
        if str(event.type) == "loading"
    ]
    assert order == [("A", 100.0), ("B", 995.0), ("C", 1740.0)]


def test_priority_policy_serves_urgent_task_first():
    tasks = [
        fx.make_task("A", "C1", release_s=100.0, due_s=20000.0, priority=1),
        fx.make_task("B", "C2", release_s=200.0, due_s=20000.0, priority=1),
        fx.make_task("C", "C1", release_s=300.0, due_s=20000.0, priority=3),
    ]
    result = _run(tasks, queue_policy="priority")
    loading = [(event.task_id, event.time_s) for event in result.events if str(event.type) == "loading"]
    assert loading == [("A", 100.0), ("C", 995.0), ("B", 1890.0)]
    _assert_no_double_booking(result)


def test_fifo_policy_keeps_release_order():
    tasks = [
        fx.make_task("A", "C1", release_s=100.0, due_s=20000.0, priority=1),
        fx.make_task("B", "C2", release_s=200.0, due_s=20000.0, priority=1),
        fx.make_task("C", "C1", release_s=300.0, due_s=20000.0, priority=3),
    ]
    result = _run(tasks, queue_policy="fifo")
    loading = [(event.task_id, event.time_s) for event in result.events if str(event.type) == "loading"]
    assert loading == [("A", 100.0), ("B", 995.0), ("C", 1740.0)]
    _assert_no_double_booking(result)


def test_two_drones_run_two_tasks_in_parallel():
    tasks = [
        fx.make_task("A", "C1", release_s=100.0, due_s=20000.0),
        fx.make_task("B", "C2", release_s=100.0, due_s=20000.0),
    ]
    result = SERVICE.simulate(
        fx.SCENARIO_ID,
        fx.default_solution(),
        fx.default_network(),
        fx.make_task_set(tasks),
        fx.make_config(fleet_per_site=2),
        fx.aircraft(),
    )
    drones = {task.drone_id for task in result.task_states}
    assert drones == {"S1-D00", "S1-D01"}
    assert fx.event_index(result, "loading", "A").time_s == 100.0
    assert fx.event_index(result, "loading", "B").time_s == 100.0
    assert result.metrics.peak_queue == 0
    _assert_no_double_booking(result)


def test_return_cut_by_horizon_keeps_task_delivered():
    """交付完成但返程/周转未在停止时刻前结束：任务仍算 delivered，且不可复用该机。"""
    tasks = [fx.make_task("A", "C1", release_s=100.0, due_s=20000.0)]
    result = _run(tasks, horizon_s=700.0)

    assert fx.event_index(result, "delivered", "A").time_s == 595.0
    assert not fx.events_of(result, "turnaround_complete", "A")
    assert not fx.events_of(result, "landed", "A")
    assert result.task_states[0].status == "returning"
    assert result.metrics.delivered == 1
    assert result.metrics.unfinished == 0
