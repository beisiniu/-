"""验收：指标口径（分母、样本量、拒单不记 0）与规模化的不变量。"""

from __future__ import annotations

import lowair_sim_fixtures as fx
import pytest
from lowair.simulation import SimulationService
from lowair.simulation.metrics import percentile_linear

SERVICE = SimulationService()


def test_percentile_matches_linear_interpolation():
    values = [100.0, 200.0, 300.0, 400.0]
    assert percentile_linear(values, 90.0) == pytest.approx(370.0)
    assert percentile_linear(values, 0.0) == 100.0
    assert percentile_linear(values, 100.0) == 400.0
    assert percentile_linear([42.0], 90.0) == 42.0
    assert percentile_linear([300.0, 100.0, 200.0], 50.0) == 200.0


def test_rejected_task_is_not_counted_as_zero_delivery_time():
    tasks = [
        fx.make_task("A", "C1", release_s=0.0, due_s=20000.0),
        fx.make_task("B", "C2", release_s=0.0, due_s=20000.0),
        fx.make_task("C", "C1", release_s=0.0, due_s=20000.0),
        fx.make_task("D", "C2", release_s=0.0, due_s=20000.0),
        fx.make_task("HEAVY", "C1", release_s=0.0, due_s=20000.0, mass_kg_assumed=50.0),
    ]
    result = SERVICE.simulate(
        fx.SCENARIO_ID,
        fx.default_solution(),
        fx.default_network(),
        fx.make_task_set(tasks),
        fx.make_config(fleet_per_site=4),
        fx.aircraft(),
    )
    metrics = result.metrics
    assert metrics.released == 5
    assert metrics.delivered == 4
    assert metrics.rejected == 1
    assert metrics.delivered_sample == 4
    # 交付时间样本只有 495 与 405 两种；若把拒单记 0，均值会是 360 而不是 450。
    assert metrics.mean_delivery_s == pytest.approx(450.0)
    assert metrics.p90_delivery_s == pytest.approx(495.0)
    assert metrics.completion_rate == pytest.approx(4 / 5)
    assert metrics.on_time_rate == pytest.approx(4 / 5)
    assert metrics.on_time_rate_of_delivered == pytest.approx(1.0)


def test_metrics_are_none_when_nothing_is_delivered():
    task_set = fx.make_task_set(
        [fx.make_task("T1", "C1", release_s=0.0, due_s=3600.0, mass_kg_assumed=99.0)]
    )
    result = SERVICE.simulate(
        fx.SCENARIO_ID,
        fx.default_solution(),
        fx.default_network(),
        task_set,
        fx.make_config(),
        fx.aircraft(),
    )
    metrics = result.metrics
    assert metrics.delivered == 0
    assert metrics.mean_delivery_s is None
    assert metrics.p90_delivery_s is None
    assert metrics.on_time_rate_of_delivered is None
    assert metrics.delivered_sample == 0
    assert metrics.completion_rate == 0.0
    assert metrics.on_time_rate == 0.0


def test_empty_task_set_is_handled():
    result = SERVICE.simulate(
        fx.SCENARIO_ID,
        fx.default_solution(),
        fx.default_network(),
        fx.make_task_set([]),
        fx.make_config(),
        fx.aircraft(),
    )
    assert result.events == []
    assert result.metrics.released == 0
    assert result.metrics.not_released == 0
    assert result.metrics.completion_rate == 0.0
    assert result.metrics.total_drones == 4


def test_scale_run_keeps_all_invariants():
    network, solution, cells = fx.scale_case(site_count=10, cell_count=40)
    task_set = SERVICE.generate_task_set(
        fx.SCENARIO_ID, fx.CASE_ID, cells, 6.0, 20240601, 1.5, 2000.0, 28800.0, 3600.0
    )
    result = SERVICE.simulate(
        fx.SCENARIO_ID,
        solution,
        network,
        task_set,
        fx.make_config(fleet_per_site=2),
        fx.aircraft(),
    )

    metrics = result.metrics
    assert metrics.released == len(task_set.tasks)
    assert metrics.not_released == 0
    assert metrics.released + metrics.not_released == len(task_set.tasks)
    assert metrics.released == metrics.delivered + metrics.rejected + metrics.unfinished
    assert metrics.delivered == metrics.on_time + metrics.overdue
    assert metrics.delivered == metrics.local_delivered + metrics.flight_delivered
    assert fx.all_events_sorted(result)
    assert all(0.0 <= event.time_s <= result.config.horizon_s for event in result.events)
    assert len({event.event_id for event in result.events}) == len(result.events)
    assert [event.sequence for event in result.events] == list(range(1, len(result.events) + 1))

    # 同一架机不得同时执行两个任务。
    spans: dict[str, list[tuple[float, float]]] = {}
    for task in result.task_states:
        if task.drone_id is None:
            continue
        start = fx.event_index(result, "loading", task.task_id).time_s
        done = fx.events_of(result, "turnaround_complete", task.task_id)
        end = done[0].time_s if done else result.config.horizon_s
        spans.setdefault(task.drone_id, []).append((start, end))
    for drone_id, intervals in spans.items():
        ordered = sorted(intervals)
        for (_, end_a), (start_b, _) in zip(ordered, ordered[1:]):
            assert end_a <= start_b, f"drone {drone_id} double booked"
