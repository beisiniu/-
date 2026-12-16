"""验收：晚到、拒绝、未完成与停止时刻；各分母口径一致。"""

from __future__ import annotations

import lowair_sim_fixtures as fx
from lowair.schemas.common import ErrorCode, ServiceMode
from lowair.simulation import SimulationService

SERVICE = SimulationService()


def _run(tasks, *, solution=None, network=None, aircraft=None, **config_overrides):
    return SERVICE.simulate(
        fx.SCENARIO_ID,
        solution if solution is not None else fx.default_solution(),
        network if network is not None else fx.default_network(),
        fx.make_task_set(tasks),
        fx.make_config(**config_overrides),
        aircraft if aircraft is not None else fx.aircraft(),
    )


def test_deliver_late_marks_overdue_but_still_delivers():
    result = _run(
        [fx.make_task("T1", "C1", release_s=100.0, due_s=300.0)],
    )
    overdue = fx.event_index(result, "overdue", "T1")
    delivered = fx.event_index(result, "delivered", "T1")

    assert overdue.time_s == 300.0
    assert delivered.time_s == 595.0
    assert delivered.payload["on_time"] is False
    assert delivered.payload["late_s"] == 295.0

    metrics = result.metrics
    assert metrics.delivered == 1
    assert metrics.on_time == 0
    assert metrics.overdue == 1
    assert metrics.rejected == 0
    assert metrics.unfinished == 0
    assert metrics.on_time_rate == 0.0
    assert metrics.on_time_rate_of_delivered == 0.0
    assert metrics.mean_delivery_s == 495.0


def test_delivery_exactly_at_due_is_on_time():
    result = _run([fx.make_task("T1", "C1", release_s=100.0, due_s=595.0)])
    assert not fx.events_of(result, "overdue", "T1")
    assert fx.event_index(result, "delivered", "T1").payload["on_time"] is True
    assert result.metrics.on_time == 1
    assert result.metrics.overdue == 0


def test_reject_policy_rejects_impossible_task_at_release():
    result = _run(
        [fx.make_task("T1", "C1", release_s=100.0, due_s=300.0)],
        late_policy="reject",
    )
    rejected = fx.event_index(result, "rejected", "T1")
    assert rejected.time_s == 100.0
    assert rejected.payload["reason"] == str(ErrorCode.SLA_LIMIT)
    assert not fx.events_of(result, "loading", "T1")
    assert result.task_states[0].status == "rejected"
    assert result.task_states[0].reason == ErrorCode.SLA_LIMIT
    assert result.metrics.rejected == 1
    assert result.metrics.delivered == 0
    assert result.metrics.unfinished == 0


def test_reject_policy_rejects_waiting_task_at_latest_start():
    tasks = [
        fx.make_task("A", "C1", release_s=100.0, due_s=20000.0),
        fx.make_task("B", "C2", release_s=200.0, due_s=800.0),
    ]
    result = _run(tasks, fleet_per_site=1, late_policy="reject")

    # B 的最晚可行开始时刻 = 800 - 405 = 395；此时无人机仍被 A 占用。
    rejected = fx.event_index(result, "rejected", "B")
    assert rejected.time_s == 395.0
    assert rejected.payload["reason"] == str(ErrorCode.SLA_LIMIT)
    assert not fx.events_of(result, "loading", "B")
    assert fx.event_index(result, "delivered", "A").time_s == 595.0
    assert result.metrics.delivered == 1
    assert result.metrics.rejected == 1
    assert result.metrics.overdue == 0


def test_reject_policy_dispatches_when_drone_free_at_latest_start():
    tasks = [
        fx.make_task("A", "C1", release_s=100.0, due_s=20000.0),
        fx.make_task("B", "C2", release_s=200.0, due_s=1400.0),
    ]
    result = _run(tasks, fleet_per_site=1, late_policy="reject")
    # B 的最晚可行开始时刻 = 1400 - 405 = 995，恰好是 A 周转完成的时刻。
    assert fx.event_index(result, "loading", "B").time_s == 995.0
    assert fx.event_index(result, "delivered", "B").time_s == 1400.0
    assert result.metrics.delivered == 2
    assert result.metrics.rejected == 0
    assert result.metrics.on_time == 2


def test_unfinished_task_at_horizon():
    tasks = [
        fx.make_task("A", "C1", release_s=100.0, due_s=20000.0),
        fx.make_task("B", "C2", release_s=200.0, due_s=20000.0),
    ]
    result = _run(tasks, fleet_per_site=1, horizon_s=700.0)

    unfinished = fx.event_index(result, "unfinished", "B")
    assert unfinished.time_s == 700.0
    assert unfinished.payload["state"] == "queued"
    assert result.task_states[1].status == "unfinished"
    assert result.metrics.released == 2
    assert result.metrics.delivered == 1
    assert result.metrics.unfinished == 1
    assert result.metrics.rejected == 0


def test_horizon_is_inclusive():
    delivered = _run([fx.make_task("T1", "C1", release_s=100.0, due_s=20000.0)], horizon_s=595.0)
    assert delivered.metrics.delivered == 1
    assert delivered.metrics.unfinished == 0

    cut = _run([fx.make_task("T1", "C1", release_s=100.0, due_s=20000.0)], horizon_s=594.0)
    assert cut.metrics.delivered == 0
    assert cut.metrics.unfinished == 1
    assert fx.event_index(cut, "unfinished", "T1").payload["state"] == "handover"


def test_drain_queue_false_stops_at_release_window():
    tasks = [
        fx.make_task("A", "C1", release_s=100.0, due_s=20000.0),
        fx.make_task("B", "C2", release_s=200.0, due_s=20000.0),
    ]
    result = _run(tasks, fleet_per_site=1, drain_queue=False, release_window_s=1000.0)
    assert max(event.time_s for event in result.events) == 1000.0
    assert result.metrics.delivered == 1
    assert result.metrics.unfinished == 1
    assert fx.event_index(result, "unfinished", "B").time_s == 1000.0


def test_task_released_after_stop_is_not_released_and_not_in_denominator():
    result = _run(
        [fx.make_task("T1", "C1", release_s=500.0, due_s=20000.0)],
        horizon_s=200.0,
    )
    assert [str(event.type) for event in result.events] == ["unfinished"]
    assert result.events[0].payload["state"] == "not_released"
    # D12：停止时刻（200s）前任务尚未释放（release_s=500s），不计入 released/unfinished 分母。
    assert result.metrics.released == 0
    assert result.metrics.not_released == 1
    assert result.metrics.unfinished == 0
    assert result.metrics.delivered == 0
    assert result.metrics.completion_rate == 0.0
    assert result.metrics.on_time_rate == 0.0
    assert any("released=0" in warning for warning in result.warnings)
    assert result.task_states[0].status == "unfinished"


def test_payload_limit_rejects_task():
    result = _run(
        [fx.make_task("T1", "C1", release_s=100.0, due_s=20000.0, mass_kg_assumed=6.0)]
    )
    rejected = fx.event_index(result, "rejected", "T1")
    assert rejected.time_s == 100.0
    assert rejected.payload["reason"] == str(ErrorCode.PAYLOAD_LIMIT)
    assert result.metrics.rejected == 1
    assert result.metrics.delivered == 0


def test_endurance_limit_rejects_task():
    result = _run(
        [fx.make_task("T1", "C1", release_s=100.0, due_s=20000.0)],
        aircraft=fx.aircraft(endurance_s=500.0, reserve_ratio=0.2),
    )
    assert fx.event_index(result, "rejected", "T1").payload["reason"] == str(ErrorCode.ENDURANCE_LIMIT)
    assert result.metrics.rejected == 1


def test_task_without_assignment_is_rejected_with_reason():
    solution = fx.make_solution(
        ["S1", "S2"],
        [fx.make_assignment("C1", "S1", ServiceMode.FLIGHT, fx.C1_DELIVERY_S, 120.0)],
        total_weight=260.0,
        covered_weight=120.0,
    )
    result = _run([fx.make_task("T2", "C2", release_s=100.0, due_s=20000.0)], solution=solution)
    rejected = fx.event_index(result, "rejected", "T2")
    assert rejected.payload["reason"] == str(ErrorCode.NO_PATH)
    assert result.metrics.rejected == 1
    assert result.metrics.unfinished == 0


def test_task_for_cell_without_receiver_is_rejected():
    cells = [fx.make_cell("CX", population=10.0, receiver_id=None)]
    network = fx.make_network(
        candidates=[fx.make_site("S1")],
        receivers=[],
        cells=cells,
        routes=[],
        edges=[],
    )
    solution = fx.make_solution(["S1"], [], total_weight=10.0, covered_weight=0.0)
    result = _run(
        [fx.make_task("TX", "CX", release_s=0.0, due_s=3600.0)],
        solution=solution,
        network=network,
    )
    assert fx.event_index(result, "rejected", "TX").payload["reason"] == str(ErrorCode.NO_RECEIVER)


def test_ineligible_edge_reason_is_kept():
    edges = [
        fx.make_edge(
            "S1",
            "C1",
            "R1",
            ServiceMode.FLIGHT,
            outbound_id="S1-R1-OUT",
            return_id="S1-R1-RET",
            delivery_s_without_queue=fx.C1_DELIVERY_S,
            sortie_flight_s=580.0,
            eligible=False,
            reason_codes=[ErrorCode.WEATHER_LIMIT],
        )
    ]
    network = fx.make_network(
        candidates=fx.default_sites(),
        receivers=fx.default_receivers(),
        cells=fx.default_cells(),
        routes=fx.default_routes(),
        edges=edges,
    )
    solution = fx.make_solution(
        ["S1", "S2"],
        [fx.make_assignment("C1", "S1", ServiceMode.FLIGHT, fx.C1_DELIVERY_S, 120.0)],
        total_weight=260.0,
        covered_weight=120.0,
    )
    result = _run(
        [fx.make_task("T1", "C1", release_s=0.0, due_s=3600.0)],
        solution=solution,
        network=network,
    )
    assert fx.event_index(result, "rejected", "T1").payload["reason"] == str(ErrorCode.WEATHER_LIMIT)


def test_denominators_are_consistent_in_mixed_run():
    tasks = [
        fx.make_task("OK", "C1", release_s=0.0, due_s=20000.0),
        fx.make_task("LATE", "C1", release_s=10.0, due_s=400.0),
        fx.make_task("HEAVY", "C1", release_s=20.0, due_s=20000.0, mass_kg_assumed=9.0),
        fx.make_task("LOCAL", "C3", release_s=30.0, due_s=20000.0),
        fx.make_task("WAIT", "C2", release_s=40.0, due_s=20000.0),
    ]
    result = _run(tasks, fleet_per_site=1, horizon_s=2000.0)
    metrics = result.metrics

    assert metrics.released == len(tasks)
    assert metrics.not_released == 0
    assert metrics.released + metrics.not_released == len(tasks)
    assert metrics.released == metrics.delivered + metrics.rejected + metrics.unfinished
    assert metrics.delivered == metrics.on_time + metrics.overdue
    assert metrics.delivered == metrics.local_delivered + metrics.flight_delivered
    assert metrics.delivered_sample == metrics.delivered
    assert metrics.rejected == 1
    assert metrics.unfinished == 1
    assert metrics.local_delivered == 1
    assert metrics.flight_delivered == 2
    assert metrics.overdue == 1
    assert metrics.on_time == 2
    assert abs(metrics.completion_rate - metrics.delivered / metrics.released) < 1e-12
    assert abs(metrics.on_time_rate - metrics.on_time / metrics.released) < 1e-12
    assert abs(metrics.on_time_rate_of_delivered - metrics.on_time / metrics.delivered) < 1e-12

    # 停止时刻仍在执行中的任务记为 unfinished，并保留它当时所处的状态。
    unfinished = fx.event_index(result, "unfinished", "WAIT")
    assert unfinished.time_s == 2000.0
    assert unfinished.payload["state"] == "outbound"
    # 已逾时但最终没有交付的任务只进入 unfinished，不计入 overdue。
    assert result.metrics.overdue == 1
