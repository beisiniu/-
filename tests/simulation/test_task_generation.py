"""验收：合成任务集生成——确定性、强度参数、冻结哈希与合成标注。"""

from __future__ import annotations

import math

import lowair_sim_fixtures as fx
import pytest
from lowair.schemas.common import ErrorCode, LowairError
from lowair.simulation import SimulationService
from lowair.simulation.tasks import compute_task_set_hash

SERVICE = SimulationService()
WINDOW = 28800.0
SLA = 3600.0


def _generate(cells=None, intensity=4.0, seed=20240601, **overrides):
    params = {
        "scenario_id": fx.SCENARIO_ID,
        "case_id": fx.CASE_ID,
        "cells": cells if cells is not None else fx.default_cells(),
        "orders_per_100_residents_per_day": intensity,
        "seed": seed,
        "goods_mass_kg": 1.5,
        "goods_volume_cm3": 2000.0,
        "release_window_s": WINDOW,
        "sla_s": SLA,
    }
    params.update(overrides)
    return SERVICE.generate_task_set(**params)


def test_orders_follow_population_and_intensity():
    cells = fx.default_cells()
    result = _generate(cells, intensity=10.0)
    # 人口 120/80/60，强度 10 单/百人/日 → 期望 12/8/6 单。
    expected = {"C1": 12, "C2": 8, "C3": 6}
    for cell_id, count in expected.items():
        actual = sum(1 for task in result.tasks if task.cell_id == cell_id)
        assert abs(actual - count) <= 1, f"{cell_id}: {actual} vs {count}"
    assert result.params["expected_orders_total"] == pytest.approx(26.0)
    assert result.params["orders_total"] == len(result.tasks)


def test_intensity_scales_the_task_volume():
    half = _generate(intensity=2.0)
    full = _generate(intensity=4.0)
    double = _generate(intensity=8.0)
    assert half.params["orders_total"] <= full.params["orders_total"] <= double.params["orders_total"]
    assert abs(double.params["orders_total"] - 2 * full.params["orders_total"]) <= len(fx.default_cells())


def test_clip_fraction_reduces_expected_orders():
    full = _generate([fx.make_cell("C1", population=100.0)], intensity=10.0)
    clipped = _generate([fx.make_cell("C1", population=100.0, clip_fraction=0.5)], intensity=10.0)
    assert full.params["expected_orders_total"] == pytest.approx(10.0)
    assert clipped.params["expected_orders_total"] == pytest.approx(5.0)


def test_tasks_carry_quantity_mass_volume_release_and_due():
    result = _generate(intensity=6.0)
    assert result.tasks
    for task in result.tasks:
        assert task.quantity >= 1
        assert task.mass_kg_assumed == pytest.approx(1.5 * task.quantity)
        assert task.volume_cm3 == pytest.approx(2000.0 * task.quantity)
        assert 0.0 <= task.release_s < WINDOW
        assert task.due_s == pytest.approx(task.release_s + SLA)
        assert task.status == "released"
        assert task.assigned_site is None
        assert task.drone_id is None
        assert task.reason is None


def test_release_times_stay_inside_the_window():
    result = _generate(intensity=20.0)
    assert all(0.0 <= task.release_s < WINDOW for task in result.tasks)
    assert all(task.release_s == math.floor(task.release_s) for task in result.tasks)


def test_unknown_population_cells_generate_nothing_and_are_reported():
    cells = [
        fx.make_cell("C1", population=100.0),
        fx.make_cell("C2", population=None, unknown_fields=["population_count"]),
        fx.make_cell("C3", population=-99997.0),
    ]
    result = _generate(cells, intensity=10.0)
    assert result.params["unknown_population_cell_count"] == 2
    assert result.params["unknown_population_cell_ids"] == ["C2", "C3"]
    assert {task.cell_id for task in result.tasks} == {"C1"}


def test_task_file_hash_covers_tasks_only():
    result = _generate(intensity=6.0)
    assert result.hash == compute_task_set_hash(result.tasks)
    assert result.task_set_id == f"TS-{result.hash[:16]}"


def test_same_tasks_are_reused_across_scenarios():
    cells = fx.default_cells()
    first = _generate(cells, intensity=5.0, scenario_id="SCN-A")
    second = _generate(cells, intensity=5.0, scenario_id="SCN-B")
    assert first.hash == second.hash
    assert first.task_set_id == second.task_set_id
    assert first.tasks == second.tasks
    assert first.scenario_id == "SCN-A"
    assert second.scenario_id == "SCN-B"


def test_generation_is_independent_of_cell_order():
    cells = fx.default_cells()
    forward = _generate(cells, intensity=7.0)
    backward = _generate(list(reversed(cells)), intensity=7.0)
    assert forward.hash == backward.hash
    assert forward.tasks == backward.tasks


def test_task_set_is_labelled_synthetic():
    result = _generate()
    assert result.params["synthetic"] is True
    assert result.params["evidence_status"] == "assumed"
    assert result.params["orders_per_100_residents_per_day_assumed"] is True
    assert result.params["demand_model"] == "population_times_intensity_no_ml"
    assert any("合成" in note for note in result.params["notes"])


def test_zero_intensity_gives_empty_but_valid_task_set():
    result = _generate(intensity=0.0)
    assert result.tasks == []
    assert result.params["orders_total"] == 0
    assert result.hash == compute_task_set_hash([])


def test_invalid_parameters_are_rejected():
    with pytest.raises(LowairError) as excinfo:
        _generate(intensity=-1.0)
    assert excinfo.value.code == ErrorCode.VALIDATION_ERROR

    with pytest.raises(LowairError):
        _generate(release_window_s=0.0)

    with pytest.raises(LowairError):
        _generate(sla_s=-1.0)

    with pytest.raises(LowairError):
        _generate(goods_mass_kg=float("nan"))

    with pytest.raises(LowairError):
        _generate(cells=[fx.make_cell("C1"), fx.make_cell("C1")])
