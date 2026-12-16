"""验收：与协调者冻结的教学预设（lowair.presets）联调。

确认默认教学机型与参考物资下，合成任务集不会因为件数假设触发载重拒单，
并且仿真配置默认值与预设一致。
"""

from __future__ import annotations

import lowair_sim_fixtures as fx
from lowair import presets
from lowair.simulation import SimulationService

SERVICE = SimulationService()


def test_default_teaching_pipeline_has_no_payload_rejections():
    network, solution, cells = fx.scale_case(site_count=5, cell_count=20)
    goods = presets.GOODS_TEMPLATES["parcel_small"]
    aircraft = presets.AIRCRAFT_TEMPLATES["teaching_quad_2kg"]
    config = presets.DEFAULT_SIMULATION_CONFIG

    task_set = SERVICE.generate_task_set(
        fx.SCENARIO_ID,
        fx.CASE_ID,
        cells,
        presets.ORDERS_PER_100_RESIDENTS_PER_DAY,
        20240601,
        goods.mass_kg_assumed,
        goods.volume_cm3_assumed,
        config.release_window_s,
        presets.SLA_S,
    )
    assert task_set.tasks
    assert max(task.mass_kg_assumed for task in task_set.tasks) <= aircraft.max_payload_kg

    result = SERVICE.simulate(
        fx.SCENARIO_ID,
        solution,
        network,
        task_set,
        config,
        aircraft,
    )
    metrics = result.metrics
    assert metrics.rejected == 0
    assert metrics.released == len(task_set.tasks)
    assert metrics.released == metrics.delivered + metrics.rejected + metrics.unfinished
    assert metrics.total_drones == config.fleet_per_site * len(solution.selected_sites)
    assert fx.all_events_sorted(result)


def test_default_simulation_config_matches_spec_defaults():
    config = presets.DEFAULT_SIMULATION_CONFIG
    assert config.release_window_s == 28800.0
    assert config.horizon_s == 43200.0
    assert config.drain_queue is True
    assert config.fleet_per_site == 2
