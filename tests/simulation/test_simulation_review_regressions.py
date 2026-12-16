"""R03 评审反例回归：D12 released/not_released 口径与 D11 逐站机队映射。

旧实现上会失败：
- 旧引擎把尚未释放的任务也计入 released 分母与 unfinished（0/500s 释放、200s 停止 → released=2）；
- 旧引擎没有 fleet_by_site 逐站机队映射（无法表达 4 架/3 站 = 2,1,1），total_drones 只能按
  fleet_per_site × 站数计算。
"""

from __future__ import annotations

import lowair_sim_fixtures as fx
import pytest
from lowair.schemas import ErrorCode, LowairError
from lowair.simulation import SimulationService

SERVICE = SimulationService()


def _run(tasks, *, solution=None, config=None, aircraft=None):
    return SERVICE.simulate(
        fx.SCENARIO_ID,
        solution if solution is not None else fx.default_solution(),
        fx.default_network(),
        fx.make_task_set(tasks),
        config if config is not None else fx.make_config(),
        aircraft if aircraft is not None else fx.aircraft(),
    )


# --------------------------------------------------------------------- D12
def test_released_only_counts_tasks_actually_released_before_stop():
    # 任务 1 在 0s 释放（local，180s 交付），任务 2 在 500s 释放；200s 停止。
    tasks = [
        fx.make_task("L0", "C3", release_s=0.0, due_s=10000.0),
        fx.make_task("F500", "C1", release_s=500.0, due_s=10000.0),
    ]
    result = _run(tasks, config=fx.make_config(horizon_s=200.0))
    metrics = result.metrics
    assert metrics.released == 1
    assert metrics.not_released == 1
    assert metrics.released + metrics.not_released == len(tasks)
    assert metrics.delivered == 1
    assert metrics.unfinished == 0
    assert metrics.completion_rate == pytest.approx(1.0)
    assert metrics.on_time_rate == pytest.approx(1.0)
    # 未释放任务不进入 unfinished 事件口径，但终态事件仍说明 not_released。
    unfinished_events = [event for event in result.events if str(event.type) == "unfinished"]
    assert len(unfinished_events) == 1
    assert unfinished_events[0].task_id == "F500"
    assert unfinished_events[0].payload["state"] == "not_released"


def test_released_zero_gives_zero_rates_and_warning():
    tasks = [fx.make_task("F500", "C1", release_s=500.0, due_s=10000.0)]
    result = _run(tasks, config=fx.make_config(horizon_s=200.0))
    metrics = result.metrics
    assert metrics.released == 0
    assert metrics.not_released == 1
    assert metrics.unfinished == 0
    assert metrics.completion_rate == 0.0
    assert metrics.on_time_rate == 0.0
    assert any("released=0" in warning for warning in result.warnings)


def test_unreleased_tasks_do_not_lower_completion_rate():
    tasks = [
        fx.make_task("L0", "C3", release_s=0.0, due_s=10000.0),
        fx.make_task("F500", "C1", release_s=500.0, due_s=10000.0),
        fx.make_task("F900", "C2", release_s=900.0, due_s=10000.0),
    ]
    result = _run(tasks, config=fx.make_config(horizon_s=200.0))
    metrics = result.metrics
    assert metrics.released == 1
    assert metrics.not_released == 2
    assert metrics.released + metrics.not_released == len(tasks)
    assert metrics.released == metrics.delivered + metrics.rejected + metrics.unfinished
    assert metrics.completion_rate == pytest.approx(1.0)


# --------------------------------------------------------------------- D11
def test_fleet_by_site_overrides_fleet_per_site_and_builds_per_site_drones():
    tasks = [
        fx.make_task("F1", "C1", release_s=0.0, due_s=20000.0),
        fx.make_task("L1", "C3", release_s=0.0, due_s=20000.0),
    ]
    config = fx.make_config(
        fleet_per_site=5, fleet_by_site={"S1": 1, "S2": 0}
    )
    result = _run(tasks, config=config)
    metrics = result.metrics
    assert metrics.total_drones == 1  # sum(fleet_by_site)，覆盖 fleet_per_site=5
    assert metrics.delivered == 2
    states = {task.task_id: task for task in result.task_states}
    # 只有 S1 有 1 架机（S1-D00），S2 为 0 架但 local 任务不占机仍可交付。
    assert states["F1"].drone_id == "S1-D00"
    assert states["L1"].drone_id is None
    assert all("S1-D01" != (task.drone_id or "") for task in result.task_states)
    assert result.metrics.total_drones == sum(config.fleet_by_site.values())


def test_fleet_by_site_input_hash_covers_mapping():
    first = _run(
        [],
        config=fx.make_config(fleet_by_site={"S1": 2, "S2": 2}),
    )
    second = _run(
        [],
        config=fx.make_config(fleet_by_site={"S1": 3, "S2": 1}),
    )
    uniform = _run([], config=fx.make_config(fleet_per_site=2))
    assert first.metrics.total_drones == second.metrics.total_drones == uniform.metrics.total_drones == 4
    assert first.input_hash != second.input_hash
    assert first.input_hash != uniform.input_hash
    assert first.result_id != second.result_id


@pytest.mark.parametrize(
    "mapping",
    [
        {"S1": 1},  # 缺少被选站点 S2
        {"S1": 1, "S2": 0, "S3": 1},  # 多余站点
        {"S1": -1, "S2": 1},  # 负数
        {"S1": 1.5, "S2": 0},  # 非整数
        {"S1": True, "S2": 0},  # bool 不是机数
        {"S1": 1001, "S2": 0},  # 总和超上限
    ],
)
def test_invalid_fleet_by_site_mapping_is_rejected(mapping):
    task_set = fx.make_task_set(
        [fx.make_task("T1", "C1", release_s=0.0, due_s=3600.0)]
    )
    # model_copy 绕过 pydantic 字段校验，确保引擎自身抛出统一 VALIDATION_ERROR。
    config = fx.make_config().model_copy(update={"fleet_by_site": mapping})
    with pytest.raises(LowairError) as excinfo:
        SERVICE.simulate(
            fx.SCENARIO_ID,
            fx.default_solution(),
            fx.default_network(),
            task_set,
            config,
            fx.aircraft(),
        )
    assert excinfo.value.code == ErrorCode.VALIDATION_ERROR


def test_invalid_aircraft_fleet_by_site_mapping_is_rejected():
    task_set = fx.make_task_set(
        [fx.make_task("T1", "C1", release_s=0.0, due_s=3600.0)]
    )
    aircraft = fx.aircraft().model_copy(
        update={"fleet_by_site": {"S1": 1}}
    )
    with pytest.raises(LowairError) as excinfo:
        SERVICE.simulate(
            fx.SCENARIO_ID,
            fx.default_solution(),
            fx.default_network(),
            task_set,
            fx.make_config(),
            aircraft,
        )
    assert excinfo.value.code == ErrorCode.VALIDATION_ERROR


def test_aircraft_fleet_by_site_used_when_simulation_config_has_no_mapping():
    tasks = [fx.make_task("F1", "C1", release_s=0.0, due_s=20000.0)]
    aircraft = fx.aircraft(fleet_by_site={"S1": 2, "S2": 1})
    result = _run(tasks, config=fx.make_config(), aircraft=aircraft)
    assert result.metrics.total_drones == 3
    assert result.metrics.delivered == 1
