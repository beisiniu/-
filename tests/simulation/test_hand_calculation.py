"""验收：单任务手算与引擎时间逐项一致。"""

from __future__ import annotations

import lowair_sim_fixtures as fx
from lowair.simulation import SimulationService

SERVICE = SimulationService()

RELEASE = 100.0
LOADING = 60.0
TAKEOFF = 30.0
OUTBOUND = 300.0
HANDOVER = 45.0
LAST_LEG = 90.0
RETURN = 280.0
TURNAROUND = 120.0
SLA = 3600.0

T_LOADING = RELEASE
T_TAKEOFF = T_LOADING + LOADING
T_OUTBOUND = T_TAKEOFF + TAKEOFF
T_HANDOVER = T_TAKEOFF + OUTBOUND
T_DELIVERED = T_HANDOVER + HANDOVER + LAST_LEG
T_RETURNING = T_DELIVERED
T_LANDED = T_RETURNING + RETURN
T_TURNAROUND = T_LANDED + TURNAROUND


def _single_task_result(**config_overrides):
    task_set = fx.make_task_set(
        [fx.make_task("T1", "C1", release_s=RELEASE, due_s=RELEASE + SLA)]
    )
    return SERVICE.simulate(
        fx.SCENARIO_ID,
        fx.default_solution(),
        fx.default_network(),
        task_set,
        fx.make_config(**config_overrides),
        fx.aircraft(),
    )


def test_single_task_timeline_matches_hand_calculation():
    result = _single_task_result()

    assert fx.timeline(result, "T1") == [
        ("released", RELEASE),
        ("assigned", RELEASE),
        ("queued", RELEASE),
        ("loading", T_LOADING),
        ("takeoff", T_TAKEOFF),
        ("outbound", T_OUTBOUND),
        ("handover", T_HANDOVER),
        ("delivered", T_DELIVERED),
        ("returning", T_RETURNING),
        ("landed", T_LANDED),
        ("turnaround_complete", T_TURNAROUND),
    ]


def test_single_task_numbers_match_hand_calculation():
    result = _single_task_result()

    assert T_LOADING == 100.0
    assert T_TAKEOFF == 160.0
    assert T_OUTBOUND == 190.0
    assert T_HANDOVER == 460.0
    assert T_DELIVERED == 595.0
    assert T_LANDED == 875.0
    assert T_TURNAROUND == 995.0

    delivered = fx.event_index(result, "delivered", "T1")
    assert delivered.payload["delivery_s"] == 495.0
    assert delivered.payload["on_time"] is True
    assert delivered.payload["late_s"] == 0.0

    metrics = result.metrics
    assert metrics.released == 1
    assert metrics.delivered == 1
    assert metrics.on_time == 1
    assert metrics.overdue == 0
    assert metrics.rejected == 0
    assert metrics.unfinished == 0
    assert metrics.flight_delivered == 1
    assert metrics.local_delivered == 0
    assert metrics.mean_delivery_s == 495.0
    assert metrics.p90_delivery_s == 495.0
    assert metrics.delivered_sample == 1
    assert metrics.total_drones == 4
    # 单任务入队后立即被派工，没有真正等待，峰值等待为 0。
    assert metrics.peak_queue == 0


def test_single_task_final_state_is_turnaround_complete():
    result = _single_task_result()
    state = result.task_states[0]
    assert state.status == "turnaround_complete"
    assert state.assigned_site == "S1"
    assert state.drone_id == "S1-D00"
    assert state.reason is None


def test_events_sorted_and_within_horizon():
    result = _single_task_result()
    assert fx.all_events_sorted(result)
    assert all(event.time_s <= result.config.horizon_s for event in result.events)
    assert [event.sequence for event in result.events] == list(range(1, len(result.events) + 1))


def test_planning_time_equals_loading_outbound_handover_last_leg():
    """规划交付时间（不含队列）必须等于仿真的无排队服务时长。"""
    result = _single_task_result()
    assigned = fx.event_index(result, "assigned", "T1")
    assert assigned.payload["delivery_s_without_queue"] == fx.C1_DELIVERY_S
    assert (
        assigned.payload["loading_s"]
        + assigned.payload["outbound_s"]
        + assigned.payload["handover_s"]
        + assigned.payload["last_leg_s"]
        == fx.C1_DELIVERY_S
    )
