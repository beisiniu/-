"""tests/api 的共享测试工具（不放进 conftest，避免与其他角色目录的 conftest 同名冲突）。"""

from __future__ import annotations

import time
from typing import Any, Callable

from fastapi.testclient import TestClient

from lowair.storage.repository import Repository


class FakeModule:
    """最小模块替身：属性即模块级函数。"""

    def __init__(self, **attributes: Any) -> None:
        self.__dict__.update(attributes)


def wait_for(predicate: Callable[[], bool], timeout: float = 10.0, interval: float = 0.05) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


def wait_for_job(
    client: TestClient, job_id: str, statuses: tuple[str, ...], timeout: float = 20.0
) -> dict[str, Any]:
    deadline = time.time() + timeout
    payload: dict[str, Any] = {}
    while time.time() < deadline:
        response = client.get(f"/api/v1/jobs/{job_id}")
        assert response.status_code == 200, response.text
        payload = response.json()
        if payload["status"] in statuses:
            return payload
        time.sleep(0.05)
    raise AssertionError(f"job {job_id} did not reach {statuses}; last={payload}")


def make_case_bundle(case_id: str = "delft_urban", **overrides: Any) -> Any:
    from lowair.schemas import Capability, CaseBundle, CaseType, QualitySummary, SourceManifest

    manifest = SourceManifest(
        source_id="3dbag",
        url="https://api.3dbag.nl/collections/pand/items",
        license_id="CC BY 4.0",
        license_url="https://docs.3dbag.nl/en/copyright/",
        attribution="© 3DBAG by tudelft3d and 3DGI",
        retrieved_utc="2026-12-14T00:00:00Z",
        product_year=2024,
        crs="EPSG:7415",
        vertical_datum="NAP",
        sha256="0" * 64,
        bytes=1234,
    )
    payload: dict[str, Any] = {
        "case_id": case_id,
        "case_type": CaseType.DELFT_URBAN,
        "bbox_rd": [84000.0, 446750.0, 84500.0, 447250.0],
        "source_manifests": [manifest],
        "quality_summary": QualitySummary(
            building_count=812,
            rejected_building_count=0,
            roof_face_count=157,
            site_candidate_count=16,
            demand_cell_count=24,
            unknown_population_cell_count=0,
            no_receiver_cell_count=0,
            missing_height_count=0,
            duplicate_feature_count=0,
            partial=False,
            warnings=[],
        ),
        "capabilities": [Capability.URBAN_ROUTING, Capability.SITING, Capability.SIMULATION],
        "bundle_hash": "a" * 64,
    }
    payload.update(overrides)
    return CaseBundle(**payload)


def make_case_summary(case_id: str = "delft_urban") -> Any:
    """与 /cases 返回同构的 CaseSummary，供 patch_services 注入已知案例。"""
    from lowair.schemas.api import CaseSummary

    bundle = make_case_bundle(case_id)
    return CaseSummary(
        case_id=bundle.case_id,
        case_type=str(bundle.case_type),
        schema_version=bundle.schema_version,
        capabilities=[str(item) for item in bundle.capabilities],
        quality_summary=bundle.quality_summary,
        bundle_hash=bundle.bundle_hash,
        data_identity="3DBAG 2024 + CBS 2024 + ERA5",
    )


def make_amazon_bundle(case_id: str = "amazon_validation") -> Any:
    from lowair.schemas import Capability, CaseType, SourceManifest

    amazon_manifest = SourceManifest(
        source_id="amazon_almrrc2021",
        url="https://amazon-last-mile-challenges.s3.us-west-2.amazonaws.com/almrrc2021/",
        license_id="CC BY-NC 4.0",
        license_url="https://creativecommons.org/licenses/by-nc/4.0/",
        attribution="Amazon Last Mile Routing Research Challenge",
        retrieved_utc="2026-12-14T00:00:00Z",
        product_year=2021,
        crs="WGS84",
        sha256="1" * 64,
        bytes=5229222,
    )
    return make_case_bundle(
        case_id,
        case_type=CaseType.AMAZON_VALIDATION,
        bbox_rd=None,
        source_manifests=[amazon_manifest],
        capabilities=[Capability.BUSINESS_VALIDATION],
    )


def scenario_hashes(
    scenario: Any,
    *,
    candidate_rows: Any = (),
    receiver_rows: Any = (),
    cell_rows: Any = (),
) -> tuple[str, str, str]:
    """按 create_scenario 的同一口径重算 (candidate_set_hash, receiver_map_hash, config_hash)。"""
    from lowair.hashing import stable_hash

    candidate_list = list(candidate_rows)
    receiver_list = list(receiver_rows)
    cell_list = list(cell_rows)
    candidate_set_hash = stable_hash(candidate_list)
    receiver_map_hash = stable_hash(
        receiver_list, [row.get("cell_id") for row in cell_list]
    )
    config_hash = stable_hash(
        scenario.case_hash,
        candidate_set_hash,
        receiver_map_hash,
        scenario.route_config,
        scenario.aircraft_config,
        scenario.goods_config,
        scenario.weather_snapshot,
        scenario.siting_config,
        scenario.simulation_config,
        scenario.seed,
        scenario.planning_sla_s,
    )
    return candidate_set_hash, receiver_map_hash, config_hash


def seed_scenario(
    repo: Repository,
    paths: Any,
    *,
    scenario_id: str = "scn-test-1",
    case_id: str = "delft_urban",
) -> str:
    """直接写一个通过 D9 摘要校验的冻结场景（跳过需要其他模块的场景创建流程）。"""
    from lowair.schemas import (
        AircraftConfig,
        EvidenceStatus,
        GoodsConfig,
        RouteConfig,
        Scenario,
        SimulationConfig,
        SitingConfig,
        WeatherSnapshot,
    )
    from lowair.storage import jsonio
    from lowair.storage.ids import utc_now

    scenario = Scenario(
        scenario_id=scenario_id,
        case_hash="a" * 64,
        candidate_set_hash="",
        receiver_map_hash="",
        route_config=RouteConfig(),
        aircraft_config=AircraftConfig(
            template_id="demo",
            cruise_speed_mps=15.0,
            climb_rate_mps=3.0,
            descent_rate_mps=3.0,
            takeoff_s=30.0,
            landing_s=30.0,
            turnaround_s=120.0,
            loading_s=60.0,
            handover_s=60.0,
            endurance_s=1800.0,
            reserve_ratio=0.2,
            max_payload_kg=2.0,
            max_wind_mps=12.0,
            fleet_per_site=2,
        ),
        goods_config=GoodsConfig(
            reference_goods_id="parcel-small",
            mass_kg_assumed=0.8,
            volume_cm3_assumed=2000.0,
        ),
        weather_snapshot=WeatherSnapshot(
            source="open-meteo",
            model="era5",
            grid_lat=52.01,
            grid_lon=4.36,
            start_utc="2024-06-01T00:00:00Z",
            end_utc="2024-06-01T23:00:00Z",
            wind_speed_mps=5.0,
            evidence_status=EvidenceStatus.OBSERVED,
        ),
        siting_config=SitingConfig(k_max=5),
        simulation_config=SimulationConfig(start_utc="2024-06-01T08:00:00Z"),
        seed=0,
        config_hash="",
    )
    candidate_set_hash, receiver_map_hash, config_hash = scenario_hashes(scenario)
    scenario = scenario.model_copy(
        update={
            "candidate_set_hash": candidate_set_hash,
            "receiver_map_hash": receiver_map_hash,
            "config_hash": config_hash,
        }
    )
    directory = paths.scenario_dir(scenario_id, create=True)
    jsonio.write_json_exclusive(directory / "scenario.json", scenario)
    jsonio.write_json_exclusive(directory / "candidates.json", [])
    jsonio.write_json_exclusive(directory / "receivers.json", [])
    jsonio.write_json_exclusive(directory / "cells.json", [])
    repo.create_scenario(
        scenario_id=scenario_id,
        case_id=case_id,
        config_hash=scenario.config_hash,
        snapshot=scenario,
        extras={
            "case_id": case_id,
            "candidate_count": 0,
            "receiver_count": 0,
            "matched_cell_count": 0,
        },
        created_at=utc_now(),
    )
    return scenario_id


def seed_network_run(
    repo: Repository,
    paths: Any,
    *,
    run_id: str = "network-test-1",
    scenario_id: str = "scn-test-1",
    case_id: str = "delft_urban",
    status: str = "succeeded",
) -> str:
    """写一个网络运行结果（用于 siting/decision/simulation 的输入）。"""
    from lowair.schemas import (
        DemandCell,
        EvidenceStatus,
        ModelStatus,
        NetworkResult,
        Receiver,
        RouteConfig,
        RoutePolicy,
        ServiceEdge,
        ServiceMode,
        Site,
        GeometryScreenStatus,
    )
    from lowair.storage import jsonio
    from lowair.storage.ids import utc_now

    site = Site(
        site_id="site-1",
        roof_id="roof-1",
        building_id="b-1",
        position_rd=[84100.0, 446800.0],
        roof_nap_m=18.0,
        geometry_screen_status=GeometryScreenStatus.PASSED,
    )
    receiver = Receiver(
        receiver_id="rcv-1",
        roof_id="roof-2",
        position_rd=[84200.0, 446900.0],
        roof_nap_m=12.0,
        matched_cells=["cell-1"],
        last_leg_distance_m_proxy=35.0,
        evidence_status=EvidenceStatus.DERIVED,
    )
    cell = DemandCell(
        cell_id="cell-1",
        polygon_rd={"type": "Polygon", "coordinates": [[[84100.0, 446800.0], [84200.0, 446800.0], [84200.0, 446900.0], [84100.0, 446900.0], [84100.0, 446800.0]]]},
        year=2024,
        population_count=120.0,
        demand_weight=120.0,
        receiver_id="rcv-1",
    )
    edge = ServiceEdge(
        candidate_id="site-1",
        cell_id="cell-1",
        receiver_id="rcv-1",
        service_mode=ServiceMode.FLIGHT,
        outbound_id="route-1",
        return_id="route-2",
        delivery_s_without_queue=300.0,
        sortie_flight_s=240.0,
        eligible=True,
        reason_codes=[],
        input_hash="e" * 64,
    )
    network = NetworkResult(
        network_id=f"net-{run_id}",
        scenario_id=scenario_id,
        case_id=case_id,
        candidates=[site],
        receivers=[receiver],
        cells=[cell],
        routes=[],
        edges=[edge],
        grid_meta={"grid_step_m": 5.0},
        warnings=[],
        input_hash="f" * 64,
        runtime_ms=12.0,
    )
    run_dir = paths.run_dir(run_id, create=True)
    jsonio.write_json_exclusive(run_dir / "network.json", network)
    now = utc_now()
    repo.create_run(
        run_id=run_id,
        kind="network",
        status=status,
        input_hash="f" * 64,
        created_at=now,
        scenario_id=scenario_id,
        case_id=case_id,
        params={"scenario_id": scenario_id},
    )
    if status == "succeeded":
        repo.update_run(run_id, result_paths=[paths.relative(run_dir / "network.json")])
    repo.put_entity(
        object_type="network",
        object_id=network.network_id,
        run_id=run_id,
        rel_path=paths.relative(run_dir / "network.json"),
        meta={"scenario_id": scenario_id, "case_id": case_id, "input_hash": network.input_hash},
    )
    return run_id


def seed_solution(
    repo: Repository,
    paths: Any,
    *,
    run_id: str = "siting-test-1",
    solution_id: str = "sol-1",
    network_run_id: str = "network-test-1",
    scenario_id: str = "scn-test-1",
    case_id: str = "delft_urban",
) -> str:
    from lowair.schemas import (
        Assignment,
        CoverageMetrics,
        ServiceMode,
        SitingAlgorithm,
        Solution,
        SolverStatus,
    )
    from lowair.storage import jsonio
    from lowair.storage.ids import utc_now

    solution = Solution(
        solution_id=solution_id,
        algorithm=SitingAlgorithm.MILP,
        selected_sites=["site-1"],
        assignments=[
            Assignment(
                cell_id="cell-1",
                site_id="site-1",
                service_mode=ServiceMode.FLIGHT,
                delivery_s_without_queue=300.0,
                weight=120.0,
            )
        ],
        objective={"coverage": 120.0},
        coverage_metrics=CoverageMetrics(
            total_weight=120.0,
            covered_weight=120.0,
            coverage_ratio=1.0,
            uncovered_by_reason={},
            unknown_cell_count=0,
            no_receiver_cell_count=0,
            served_cell_count=1,
        ),
        status=SolverStatus.OPTIMAL,
        solver_message="optimal",
        mip_gap=0.0,
        dual_bound=120.0,
        runtime_ms=15.0,
        stage_status={"stage1": "optimal", "stage2": "optimal"},
        input_hash="9" * 64,
    )
    run_dir = paths.run_dir(run_id, create=True)
    jsonio.write_json_exclusive(run_dir / "solution.json", solution)
    now = utc_now()
    repo.create_run(
        run_id=run_id,
        kind="siting",
        status="succeeded",
        input_hash="9" * 64,
        created_at=now,
        scenario_id=scenario_id,
        case_id=case_id,
        parent_runs=[network_run_id],
        params={"network_run_id": network_run_id, "algorithm": "milp", "k": 1},
    )
    repo.update_run(run_id, result_paths=[paths.relative(run_dir / "solution.json")])
    repo.put_entity(
        object_type="solution",
        object_id=solution_id,
        run_id=run_id,
        rel_path=paths.relative(run_dir / "solution.json"),
        meta={
            "network_run_id": network_run_id,
            "scenario_id": scenario_id,
            "case_id": case_id,
            "algorithm": "milp",
            "k": 1,
            "input_hash": solution.input_hash,
        },
    )
    return solution_id


def seed_task_set(
    repo: Repository,
    paths: Any,
    *,
    run_id: str = "taskset-test-1",
    task_set_id: str = "ts-1",
    scenario_id: str = "scn-test-1",
    case_id: str = "delft_urban",
) -> str:
    from lowair.schemas import Task, TaskSet, TaskStatus
    from lowair.storage import jsonio
    from lowair.storage.ids import utc_now

    task_set = TaskSet(
        task_set_id=task_set_id,
        scenario_id=scenario_id,
        case_id=case_id,
        tasks=[
            Task(
                task_id="task-1",
                cell_id="cell-1",
                quantity=1,
                volume_cm3=2000.0,
                mass_kg_assumed=0.8,
                release_s=0.0,
                due_s=3600.0,
                priority=1,
                status=TaskStatus.RELEASED,
            )
        ],
        params={"orders_per_100_residents_per_day": 5.0},
        hash="7" * 64,
        generated_at=utc_now(),
    )
    run_dir = paths.run_dir(run_id, create=True)
    jsonio.write_json_exclusive(run_dir / "task_set.json", task_set)
    now = utc_now()
    repo.create_run(
        run_id=run_id,
        kind="task_set",
        status="succeeded",
        input_hash="7" * 64,
        created_at=now,
        scenario_id=scenario_id,
        case_id=case_id,
        params={"scenario_id": scenario_id},
    )
    repo.update_run(run_id, result_paths=[paths.relative(run_dir / "task_set.json")])
    repo.put_entity(
        object_type="task_set",
        object_id=task_set_id,
        run_id=run_id,
        rel_path=paths.relative(run_dir / "task_set.json"),
        meta={"scenario_id": scenario_id, "case_id": case_id, "hash": task_set.hash},
    )
    return task_set_id
