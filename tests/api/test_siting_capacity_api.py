"""T16 容量约束选址经真实 API 作业链路的端到端验证（TestClient + 临时数据根）。

用真实 siting 服务与真实 handle_siting / handle_experiment：
- 可行容量场景：/api/v1/siting-runs (milp) 成功，容量字段如实回传；
- q_j > C 场景：覆盖率为 0 且未覆盖原因显式为 CAPACITY_EXCEEDS_SITE_CAPACITY；
- 容量版下贪心基线使用容量感知启发式分配：作业成功且如实标注 heuristic_not_proven。
"""

from __future__ import annotations

from fastapi.testclient import TestClient

from api_test_support import (
    FakeModule,
    make_case_bundle,
    scenario_hashes,
    seed_network_run,
    wait_for_job,
)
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
from lowair.siting.reasons import REASON_CAPACITY_EXCEEDS_SITE_CAPACITY
from lowair.storage import jsonio
from lowair.storage.ids import utc_now


def _seed_capacity_scenario(
    repo,
    paths,
    *,
    capacity_per_site_tasks: float,
    orders_per_100: float = 10.0,
    window_s: float = 28800.0,
) -> str:
    scenario_id = "scn-test-1"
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
        siting_config=SitingConfig(
            k_max=2,
            capacity_enabled=True,
            capacity_per_site_tasks=capacity_per_site_tasks,
            capacity_orders_per_100_residents_per_day=orders_per_100,
            capacity_window_s=window_s,
        ),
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
        case_id="delft_urban",
        config_hash=scenario.config_hash,
        snapshot=scenario,
        extras={
            "case_id": "delft_urban",
            "candidate_count": 0,
            "receiver_count": 0,
            "matched_cell_count": 0,
        },
        created_at=utc_now(),
    )
    return scenario_id


def _patch_case(client_bundle: FakeModule):
    return {"lowair.case_bundles.service": client_bundle}


def test_capacity_siting_run_feasible_through_api(client: TestClient, repo, paths, patch_services) -> None:
    # D1 种子网络：cell-1 权重 120 → q_j = 120/100 × 10 = 12.0 任务（不再乘 window/86400）
    _seed_capacity_scenario(repo, paths, capacity_per_site_tasks=15.0)
    seed_network_run(repo, paths)
    patch_services(
        _patch_case(
            FakeModule(load_bundle=lambda case_id: make_case_bundle())
        )
    )

    response = client.post(
        "/api/v1/siting-runs",
        json={
            "client_request_id": "cap-sit-1",
            "network_run_id": "network-test-1",
            "algorithm": "milp",
            "k": 1,
        },
    )
    assert response.status_code == 202, response.text
    job = wait_for_job(client, response.json()["job_id"], ("succeeded", "failed"), timeout=60)
    assert job["status"] == "succeeded", job

    metrics = client.get(f"/api/v1/runs/{job['run_id']}").json()["metrics"]
    assert metrics["selected_sites"] == ["site-1"]
    assert metrics["coverage_metrics"]["coverage_ratio"] == 1.0
    assert metrics["objective"]["capacity_enabled"] == 1.0
    assert metrics["objective"]["capacity_per_site_tasks"] == 15.0
    assert metrics["objective"]["assigned_tasks_assumed"] == 12.0
    assert metrics["objective"]["max_site_load_tasks"] == 12.0
    assert metrics["objective"]["weighted_mean_delivery_s"] == 300.0
    assert metrics["stage_status"]["capacity_enabled"] == "true"
    assert metrics["stage_status"]["demand_window_model"] == "full_day_orders_released_in_window"
    assert metrics["stage_status"]["capacity_window_s"] == "28800.0"
    assert metrics["stage_status"]["capacity_window_s_role"] == "declaration_only_not_used_for_scaling"
    assert metrics["stage_status"]["assignment_source"] == "milp_stage2_y"
    assert metrics["stage_status"]["optimality"] == "lexicographic_optimal"

    solution = jsonio.read_json(paths.run_dir(job["run_id"]) / "solution.json")
    assert solution["uncovered_cells"] == []

    # 容量版下贪心基线使用容量感知启发式分配：成功返回但如实标注 heuristic_not_proven，
    # 分配来自 capacity_heuristic_fixed_sites（不来自求解器、不称最优）。
    greedy = client.post(
        "/api/v1/siting-runs",
        json={
            "client_request_id": "cap-sit-greedy",
            "network_run_id": "network-test-1",
            "algorithm": "greedy",
            "k": 1,
        },
    )
    assert greedy.status_code == 202, greedy.text
    greedy_job = wait_for_job(client, greedy.json()["job_id"], ("succeeded", "failed"), timeout=60)
    assert greedy_job["status"] == "succeeded", greedy_job
    greedy_metrics = client.get(f"/api/v1/runs/{greedy_job['run_id']}").json()["metrics"]
    assert greedy_metrics["objective"]["capacity_enabled"] == 1.0
    assert greedy_metrics["stage_status"]["optimality"] == "heuristic_not_proven"
    assert greedy_metrics["stage_status"]["assignment_source"] == "capacity_heuristic_fixed_sites"
    assert greedy_metrics["coverage_metrics"]["coverage_ratio"] <= 1.0
    assert greedy_metrics["objective"]["max_site_load_tasks"] <= 15.0


def test_capacity_exceeded_cell_reports_explicit_reason_through_api(
    client: TestClient, repo, paths, patch_services
) -> None:
    # D1：C=3 < q_j=12：整组日需求不可拆分，单站永远无法接入该格
    _seed_capacity_scenario(repo, paths, capacity_per_site_tasks=3.0)
    seed_network_run(repo, paths)
    patch_services(
        _patch_case(FakeModule(load_bundle=lambda case_id: make_case_bundle()))
    )

    response = client.post(
        "/api/v1/siting-runs",
        json={
            "client_request_id": "cap-sit-2",
            "network_run_id": "network-test-1",
            "algorithm": "milp",
            "k": 1,
        },
    )
    assert response.status_code == 202, response.text
    job = wait_for_job(client, response.json()["job_id"], ("succeeded", "failed"), timeout=60)
    assert job["status"] == "succeeded", job

    metrics = client.get(f"/api/v1/runs/{job['run_id']}").json()["metrics"]
    assert metrics["coverage_metrics"]["coverage_ratio"] == 0.0
    assert metrics["coverage_metrics"]["uncovered_by_reason"] == {
        REASON_CAPACITY_EXCEEDS_SITE_CAPACITY: 120.0
    }
    assert metrics["objective"]["capacity_enabled"] == 1.0
    assert metrics["objective"]["assigned_tasks_assumed"] == 0.0
    assert metrics["stage_status"]["stage1.verified"] == "true"
    assert metrics["stage_status"]["stage2.verified"] == "true"

    solution = jsonio.read_json(paths.run_dir(job["run_id"]) / "solution.json")
    assert len(solution["uncovered_cells"]) == 1
    cell = solution["uncovered_cells"][0]
    assert cell["cell_id"] == "cell-1"
    assert cell["reason"] == REASON_CAPACITY_EXCEEDS_SITE_CAPACITY
    assert cell["tasks_assumed"] == 12.0
    assert cell["site_capacity_tasks"] == 3.0
    assert "不可拆分" in cell["detail"]
