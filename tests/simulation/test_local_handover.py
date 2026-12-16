"""验收：service_mode=local 分支不产生飞行事件、不占无人机、单独统计。"""

from __future__ import annotations

import lowair_sim_fixtures as fx
from lowair.schemas import ServiceEdge
from lowair.schemas.common import ServiceMode
from lowair.simulation import SimulationService

SERVICE = SimulationService()

FLIGHT_EVENTS = {
    "takeoff",
    "outbound",
    "returning",
    "landed",
    "turnaround_complete",
    "loading",
    "queued",
    "handover",
}


def _mixed_site_network():
    """S1 同时提供飞行边与同址地面交接边，用于验证 local 不消耗无人机。"""
    cells = [
        fx.make_cell("C1", population=120.0, receiver_id="R1"),
        fx.make_cell("C2", population=80.0, receiver_id="R2"),
    ]
    receivers = [fx.make_receiver("R1", ["C1"]), fx.make_receiver("R2", ["C2"], 84260.0, 447060.0)]
    routes = [fx.make_route("S1-R1-OUT", "S1", "R1", 300.0), fx.make_route("S1-R1-RET", "R1", "S1", 280.0)]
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
        ),
        fx.make_edge("S1", "C2", "R2", ServiceMode.LOCAL, delivery_s_without_queue=180.0),
    ]
    network = fx.make_network(
        candidates=[fx.make_site("S1")],
        receivers=receivers,
        cells=cells,
        routes=routes,
        edges=edges,
    )
    solution = fx.make_solution(
        ["S1"],
        [
            fx.make_assignment("C1", "S1", ServiceMode.FLIGHT, fx.C1_DELIVERY_S, 120.0),
            fx.make_assignment("C2", "S1", ServiceMode.LOCAL, 180.0, 80.0),
        ],
        total_weight=200.0,
        covered_weight=200.0,
    )
    return network, solution


def test_local_task_events_and_state():
    task_set = fx.make_task_set(
        [fx.make_task("L1", "C3", release_s=500.0, due_s=4100.0)]
    )
    result = SERVICE.simulate(
        fx.SCENARIO_ID,
        fx.default_solution(),
        fx.default_network(),
        task_set,
        fx.make_config(),
        fx.aircraft(),
    )

    assert fx.timeline(result, "L1") == [
        ("released", 500.0),
        ("assigned", 500.0),
        ("local_handover", 500.0),
        ("delivered", 680.0),
    ]
    assert not [event for event in result.events if str(event.type) in FLIGHT_EVENTS]

    state = result.task_states[0]
    assert state.drone_id is None
    assert state.status == "delivered"
    assert state.assigned_site == "S2"

    metrics = result.metrics
    assert metrics.local_delivered == 1
    assert metrics.flight_delivered == 0
    assert metrics.delivered == 1
    assert metrics.mean_delivery_s == 180.0


def test_local_task_declares_unlimited_ground_capacity():
    task_set = fx.make_task_set([fx.make_task("L1", "C3", release_s=0.0, due_s=3600.0)])
    result = SERVICE.simulate(
        fx.SCENARIO_ID,
        fx.default_solution(),
        fx.default_network(),
        task_set,
        fx.make_config(),
        fx.aircraft(),
    )
    assigned = fx.event_index(result, "assigned", "L1")
    assert assigned.payload["service_mode"] == "local"
    assert assigned.payload["ground_handover_capacity"] == "unlimited_assumed"
    handover = fx.event_index(result, "local_handover", "L1")
    assert handover.payload["drone_consumed"] is False
    assert handover.payload["handling_s"] == 180.0


def test_local_tasks_never_consume_a_drone():
    network, solution = _mixed_site_network()
    tasks = [
        fx.make_task("F1", "C1", release_s=0.0, due_s=20000.0),
        fx.make_task("L1", "C2", release_s=10.0, due_s=20000.0),
        fx.make_task("L2", "C2", release_s=20.0, due_s=20000.0),
        fx.make_task("L3", "C2", release_s=30.0, due_s=20000.0),
    ]
    result = SERVICE.simulate(
        fx.SCENARIO_ID,
        solution,
        network,
        fx.make_task_set(tasks),
        fx.make_config(fleet_per_site=1),
        fx.aircraft(),
    )

    # 站点只有 1 架机；三个 local 任务不排队、不占用它，飞行任务照常立即起飞。
    assert fx.event_index(result, "loading", "F1").time_s == 0.0
    assert fx.event_index(result, "delivered", "F1").time_s == 495.0
    for task_id in ("L1", "L2", "L3"):
        assert fx.event_index(result, "delivered", task_id).time_s == fx.event_index(
            result, "local_handover", task_id
        ).time_s + 180.0
        assert result.task_states[[t.task_id for t in result.task_states].index(task_id)].drone_id is None

    assert result.metrics.local_delivered == 3
    assert result.metrics.flight_delivered == 1
    assert result.metrics.total_drones == 1
    assert result.metrics.peak_queue == 0


def test_local_and_flight_counted_separately():
    task_set = fx.make_task_set(
        [
            fx.make_task("F1", "C1", release_s=0.0, due_s=20000.0),
            fx.make_task("L1", "C3", release_s=0.0, due_s=20000.0),
        ]
    )
    result = SERVICE.simulate(
        fx.SCENARIO_ID,
        fx.default_solution(),
        fx.default_network(),
        task_set,
        fx.make_config(),
        fx.aircraft(),
    )
    assert result.metrics.delivered == 2
    assert result.metrics.flight_delivered == 1
    assert result.metrics.local_delivered == 1
    assert result.metrics.local_delivered + result.metrics.flight_delivered == result.metrics.delivered
    # 本地交付不能被算成无人机配送成功。
    flight_events = [event for event in result.events if event.drone_id is not None]
    assert {event.task_id for event in flight_events} == {"F1"}


def test_local_branch_skips_flight_checks():
    """local 边即使没有航线、没有续航余量也不会被拒绝。"""
    cells = [fx.make_cell("C9", population=10.0, receiver_id="R9")]
    network = fx.make_network(
        candidates=[fx.make_site("S9")],
        receivers=[fx.make_receiver("R9", ["C9"])],
        cells=cells,
        routes=[],
        edges=[
            ServiceEdge(
                candidate_id="S9",
                cell_id="C9",
                receiver_id="R9",
                service_mode=ServiceMode.LOCAL,
                outbound_id=None,
                return_id=None,
                delivery_s_without_queue=120.0,
                sortie_flight_s=None,
                eligible=True,
                reason_codes=[],
                input_hash="fixture-local-only",
            )
        ],
    )
    solution = fx.make_solution(
        ["S9"],
        [fx.make_assignment("C9", "S9", ServiceMode.LOCAL, 120.0, 10.0)],
        total_weight=10.0,
        covered_weight=10.0,
    )
    task_set = fx.make_task_set(
        [fx.make_task("L9", "C9", release_s=0.0, due_s=3600.0, mass_kg_assumed=999.0)]
    )
    result = SERVICE.simulate(
        fx.SCENARIO_ID,
        solution,
        network,
        task_set,
        fx.make_config(),
        fx.aircraft(max_payload_kg=1.0, endurance_s=10.0),
    )
    assert result.metrics.local_delivered == 1
    assert result.metrics.rejected == 0
    assert fx.event_index(result, "delivered", "L9").time_s == 120.0
