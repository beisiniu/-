"""仿真模块的合成测试夹具。

全部为**合成**数据，只用于验证仿真引擎，不来自真实城市数据层。
规模：2 个候选站、3 个需求格、3 个接收点、2 条飞行服务边 + 1 条同址地面交接边。
"""

from __future__ import annotations

from typing import Any, Iterable, Sequence

from lowair.hashing import stable_hash
from lowair.schemas import (
    AircraftConfig,
    Assignment,
    CoverageMetrics,
    DemandCell,
    ExposureMetrics,
    NetworkResult,
    Receiver,
    RdGeometry,
    Route,
    RouteChecks,
    ServiceEdge,
    SimulationConfig,
    SitingAlgorithm,
    Site,
    Solution,
    SolverStatus,
    Task,
    TaskSet,
    TaskStatus,
)
from lowair.schemas.common import (
    ErrorCode,
    EvidenceStatus,
    GeometryScreenStatus,
    ModelStatus,
    PermissionStatus,
    RoutePolicy,
    ServiceMode,
)
from lowair.simulation.tasks import compute_task_set_hash

SCENARIO_ID = "SCN-FIXTURE-01"
CASE_ID = "delft_fixture"
NETWORK_ID = "NET-FIXTURE-01"
SOLUTION_ID = "SOL-FIXTURE-01"

FIXTURE_NOTE = "synthetic test fixture; not real city data and not real demand"


def aircraft(**overrides: Any) -> AircraftConfig:
    values: dict[str, Any] = {
        "template_id": "FIXTURE-QUAD",
        "cruise_speed_mps": 15.0,
        "climb_rate_mps": 2.5,
        "descent_rate_mps": 2.0,
        "takeoff_s": 30.0,
        "landing_s": 30.0,
        "turnaround_s": 120.0,
        "loading_s": 60.0,
        "handover_s": 45.0,
        "endurance_s": 1800.0,
        "reserve_ratio": 0.2,
        "max_payload_kg": 5.0,
        "max_wind_mps": 12.0,
        "fleet_per_site": 2,
    }
    values.update(overrides)
    return AircraftConfig(**values)


def make_site(site_id: str, x: float = 84200.0, y: float = 447000.0) -> Site:
    return Site(
        site_id=site_id,
        roof_id=f"ROOF-{site_id}",
        building_id=f"BLD-{site_id}",
        position_rd=[x, y],
        roof_nap_m=18.0,
        geometry_screen_status=GeometryScreenStatus.PASSED,
        rejection_reasons=[],
        permission_status=PermissionStatus.UNKNOWN,
        capacity_assumed=None,
        cost_assumed=None,
    )


def make_cell(
    cell_id: str,
    *,
    population: float | None = 120.0,
    housing: float | None = 60.0,
    receiver_id: str | None = None,
    clip_fraction: float = 1.0,
    unknown_fields: Sequence[str] = (),
) -> DemandCell:
    return DemandCell(
        cell_id=cell_id,
        polygon_rd=RdGeometry(
            type="Polygon",
            coordinates=[[[84200.0, 447000.0], [84300.0, 447000.0], [84300.0, 447100.0], [84200.0, 447100.0], [84200.0, 447000.0]]],
        ),
        year=2024,
        population_count=population,
        housing_count=housing,
        unknown_fields=list(unknown_fields),
        clip_fraction=clip_fraction,
        demand_weight=float(population if population is not None else 0.0),
        receiver_id=receiver_id,
    )


def make_receiver(receiver_id: str, cell_ids: Sequence[str], x: float = 84250.0, y: float = 447050.0) -> Receiver:
    return Receiver(
        receiver_id=receiver_id,
        roof_id=f"ROOF-{receiver_id}",
        position_rd=[x, y],
        roof_nap_m=17.0,
        matched_cells=list(cell_ids),
        last_leg_distance_m_proxy=60.0,
        evidence_status=EvidenceStatus.ASSUMED,
    )


def make_route(route_id: str, from_id: str, to_id: str, flight_s: float) -> Route:
    return Route(
        route_id=route_id,
        from_id=from_id,
        to_id=to_id,
        polyline_rd_nap=[[84200.0, 447000.0, 18.0], [84200.0, 447000.0, 40.0], [84250.0, 447050.0, 40.0], [84250.0, 447050.0, 17.0]],
        policy=RoutePolicy.SHORTEST,
        cruise_nap_m=40.0,
        horizontal_m=70.7,
        vertical_m=23.0,
        flight_s=flight_s,
        exposure_metrics=ExposureMetrics(evaluated=False),
        checks=RouteChecks(),
        model_status=ModelStatus.FEASIBLE,
        evidence_status=EvidenceStatus.DERIVED,
        input_hash=stable_hash("fixture-route", route_id, flight_s),
    )


def make_edge(
    candidate_id: str,
    cell_id: str,
    receiver_id: str | None,
    service_mode: ServiceMode,
    *,
    outbound_id: str | None = None,
    return_id: str | None = None,
    delivery_s_without_queue: float | None = None,
    sortie_flight_s: float | None = None,
    eligible: bool = True,
    reason_codes: Sequence[ErrorCode] = (),
) -> ServiceEdge:
    return ServiceEdge(
        candidate_id=candidate_id,
        cell_id=cell_id,
        receiver_id=receiver_id,
        service_mode=service_mode,
        outbound_id=outbound_id,
        return_id=return_id,
        delivery_s_without_queue=delivery_s_without_queue,
        sortie_flight_s=sortie_flight_s,
        eligible=eligible,
        reason_codes=list(reason_codes),
        input_hash=stable_hash("fixture-edge", candidate_id, cell_id),
    )


def make_assignment(
    cell_id: str,
    site_id: str,
    service_mode: ServiceMode,
    delivery_s_without_queue: float,
    weight: float = 100.0,
) -> Assignment:
    return Assignment(
        cell_id=cell_id,
        site_id=site_id,
        service_mode=service_mode,
        delivery_s_without_queue=delivery_s_without_queue,
        weight=weight,
    )


def make_network(
    *,
    candidates: Sequence[Site],
    receivers: Sequence[Receiver],
    cells: Sequence[DemandCell],
    routes: Sequence[Route],
    edges: Sequence[ServiceEdge],
    scenario_id: str = SCENARIO_ID,
) -> NetworkResult:
    return NetworkResult(
        network_id=NETWORK_ID,
        scenario_id=scenario_id,
        case_id=CASE_ID,
        candidates=list(candidates),
        receivers=list(receivers),
        cells=list(cells),
        routes=list(routes),
        edges=list(edges),
        grid_meta={"note": FIXTURE_NOTE},
        warnings=[],
        input_hash=stable_hash("fixture-network", [edge.input_hash for edge in edges]),
        runtime_ms=1.0,
    )


def make_solution(
    selected_sites: Sequence[str],
    assignments: Sequence[Assignment],
    *,
    solution_id: str = SOLUTION_ID,
    total_weight: float = 260.0,
    covered_weight: float = 260.0,
) -> Solution:
    return Solution(
        solution_id=solution_id,
        algorithm=SitingAlgorithm.GREEDY,
        selected_sites=list(selected_sites),
        assignments=list(assignments),
        objective={"coverage": covered_weight},
        coverage_metrics=CoverageMetrics(
            total_weight=total_weight,
            covered_weight=covered_weight,
            coverage_ratio=covered_weight / total_weight if total_weight else 0.0,
            uncovered_by_reason={},
            unknown_cell_count=0,
            no_receiver_cell_count=0,
            served_cell_count=len(assignments),
        ),
        status=SolverStatus.OPTIMAL,
        solver_message="fixture",
        mip_gap=0.0,
        dual_bound=covered_weight,
        runtime_ms=1.0,
        stage_status={"stage1": "optimal", "stage2": "optimal"},
        input_hash=stable_hash("fixture-solution", solution_id, list(selected_sites)),
    )


def make_task(
    task_id: str,
    cell_id: str,
    *,
    release_s: float,
    due_s: float,
    quantity: int = 1,
    mass_kg_assumed: float = 1.0,
    volume_cm3: float = 1000.0,
    priority: int = 1,
) -> Task:
    return Task(
        task_id=task_id,
        cell_id=cell_id,
        quantity=quantity,
        volume_cm3=volume_cm3,
        mass_kg_assumed=mass_kg_assumed,
        release_s=release_s,
        due_s=due_s,
        priority=priority,
        status=TaskStatus.RELEASED,
    )


def make_task_set(tasks: Sequence[Task], *, scenario_id: str = SCENARIO_ID) -> TaskSet:
    ordered = list(tasks)
    digest = compute_task_set_hash(ordered)
    return TaskSet(
        task_set_id=f"TS-{digest[:16]}",
        scenario_id=scenario_id,
        case_id=CASE_ID,
        tasks=ordered,
        params={"synthetic": True, "note": FIXTURE_NOTE},
        hash=digest,
        generated_at="2026-12-14T00:00:00+00:00",
    )


def make_config(**overrides: Any) -> SimulationConfig:
    values: dict[str, Any] = {
        "start_utc": "2024-06-01T08:00:00Z",
        "release_window_s": 28800.0,
        "horizon_s": 43200.0,
        "drain_queue": True,
        "fleet_per_site": 2,
        "queue_policy": "priority",
        "late_policy": "deliver_late",
        "task_set_hash": None,
        "seed": 0,
    }
    values.update(overrides)
    return SimulationConfig(**values)


# --------------------------------------------------------------------- 标准案例
#
# 时间构成（秒）：装载 60、去程 300/240、交接 45、末端代理 90/60、返程 280/220、周转 120。
# C1 → S1 飞行：规划交付时间 60+300+45+90 = 495
# C2 → S1 飞行：规划交付时间 60+240+45+60 = 405
# C3 → S2 同址地面交接：固定处理时长 180

C1_DELIVERY_S = 495.0
C2_DELIVERY_S = 405.0
C3_DELIVERY_S = 180.0


def default_cells() -> list[DemandCell]:
    return [
        make_cell("C1", population=120.0, receiver_id="R1"),
        make_cell("C2", population=80.0, receiver_id="R2"),
        make_cell("C3", population=60.0, receiver_id="R3"),
    ]


def default_sites() -> list[Site]:
    return [make_site("S1", 84200.0, 447000.0), make_site("S2", 84300.0, 447100.0)]


def default_receivers() -> list[Receiver]:
    return [
        make_receiver("R1", ["C1"], 84250.0, 447050.0),
        make_receiver("R2", ["C2"], 84260.0, 447060.0),
        make_receiver("R3", ["C3"], 84300.0, 447100.0),
    ]


def default_routes() -> list[Route]:
    return [
        make_route("S1-R1-OUT", "S1", "R1", 300.0),
        make_route("S1-R1-RET", "R1", "S1", 280.0),
        make_route("S1-R2-OUT", "S1", "R2", 240.0),
        make_route("S1-R2-RET", "R2", "S1", 220.0),
    ]


def default_edges() -> list[ServiceEdge]:
    return [
        make_edge(
            "S1",
            "C1",
            "R1",
            ServiceMode.FLIGHT,
            outbound_id="S1-R1-OUT",
            return_id="S1-R1-RET",
            delivery_s_without_queue=C1_DELIVERY_S,
            sortie_flight_s=580.0,
        ),
        make_edge(
            "S1",
            "C2",
            "R2",
            ServiceMode.FLIGHT,
            outbound_id="S1-R2-OUT",
            return_id="S1-R2-RET",
            delivery_s_without_queue=C2_DELIVERY_S,
            sortie_flight_s=460.0,
        ),
        make_edge(
            "S2",
            "C3",
            "R3",
            ServiceMode.LOCAL,
            delivery_s_without_queue=C3_DELIVERY_S,
        ),
    ]


def default_network() -> NetworkResult:
    return make_network(
        candidates=default_sites(),
        receivers=default_receivers(),
        cells=default_cells(),
        routes=default_routes(),
        edges=default_edges(),
    )


def default_assignments() -> list[Assignment]:
    return [
        make_assignment("C1", "S1", ServiceMode.FLIGHT, C1_DELIVERY_S, 120.0),
        make_assignment("C2", "S1", ServiceMode.FLIGHT, C2_DELIVERY_S, 80.0),
        make_assignment("C3", "S2", ServiceMode.LOCAL, C3_DELIVERY_S, 60.0),
    ]


def default_solution() -> Solution:
    return make_solution(["S1", "S2"], default_assignments())


def events_of(result: Any, event_type: str, task_id: str | None = None) -> list[Any]:
    return [
        event
        for event in result.events
        if str(event.type) == event_type and (task_id is None or event.task_id == task_id)
    ]


def timeline(result: Any, task_id: str) -> list[tuple[str, float]]:
    return [(str(event.type), event.time_s) for event in result.events if event.task_id == task_id]


def event_index(result: Any, event_type: str, task_id: str) -> Any:
    matches = events_of(result, event_type, task_id)
    if len(matches) != 1:
        raise AssertionError(f"expected exactly one {event_type} for {task_id}, got {len(matches)}")
    return matches[0]


def all_events_sorted(result: Any) -> bool:
    keys = [(event.time_s, event.sequence) for event in result.events]
    return keys == sorted(keys)


# ------------------------------------------------------------------ 规模夹具


def scale_case(site_count: int = 10, cell_count: int = 40) -> tuple[NetworkResult, Solution, list[DemandCell]]:
    """生成规模化的合成网络：每个需求格由一个站点飞行服务，时间随序号递增。

    仅用于性能与不变量测试，不代表任何真实城市。
    """
    sites = [make_site(f"S{index:03d}", 84200.0 + index * 10.0, 447000.0) for index in range(site_count)]
    cells: list[DemandCell] = []
    receivers: list[Receiver] = []
    routes: list[Route] = []
    edges: list[ServiceEdge] = []
    assignments: list[Assignment] = []

    for index in range(cell_count):
        cell_id = f"C{index:03d}"
        site_id = f"S{index % site_count:03d}"
        receiver_id = f"R{index:03d}"
        outbound_s = 180.0 + 6.0 * index
        return_s = 170.0 + 5.0 * index
        delivery_s = 60.0 + outbound_s + 45.0 + 30.0
        cells.append(make_cell(cell_id, population=100.0, receiver_id=receiver_id))
        receivers.append(make_receiver(receiver_id, [cell_id], 84250.0 + index, 447050.0))
        routes.append(make_route(f"{site_id}-{receiver_id}-OUT", site_id, receiver_id, outbound_s))
        routes.append(make_route(f"{site_id}-{receiver_id}-RET", receiver_id, site_id, return_s))
        edges.append(
            make_edge(
                site_id,
                cell_id,
                receiver_id,
                ServiceMode.FLIGHT,
                outbound_id=f"{site_id}-{receiver_id}-OUT",
                return_id=f"{site_id}-{receiver_id}-RET",
                delivery_s_without_queue=delivery_s,
                sortie_flight_s=outbound_s + return_s,
            )
        )
        assignments.append(
            make_assignment(cell_id, site_id, ServiceMode.FLIGHT, delivery_s, 100.0)
        )

    network = make_network(
        candidates=sites,
        receivers=receivers,
        cells=cells,
        routes=routes,
        edges=edges,
    )
    solution = make_solution(
        [site.site_id for site in sites],
        assignments,
        total_weight=100.0 * cell_count,
        covered_weight=100.0 * cell_count,
    )
    return network, solution, cells
