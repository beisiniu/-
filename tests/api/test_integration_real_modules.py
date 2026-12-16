"""与其他角色模块的真实联调（黄金路径）。

这些测试直接调用真实的 case_bundles / roofs / receivers / routing / siting /
simulation / benchmark 模块；任一模块缺失时整体跳过，不影响后端自身的单元测试。
只读真实冻结案例包，所有运行结果写入临时数据根。
"""

from __future__ import annotations

import zipfile
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from api_test_support import wait_for_job
from lowair.jobs import services

REQUIRED_METHODS = (
    "load_bundle",
    "load_buildings",
    "load_cells",
    "raw_cityjson_paths",
    "extract_roof_faces",
    "screen_sites",
    "stratify_candidates",
    "match_receivers",
    "build_network",
    "solve",
    "decide_add_one",
    "decide_outage",
    "generate_task_set",
    "simulate",
    "run_amazon_integrity",
)

MISSING = [method for method in REQUIRED_METHODS if not services.available(method)]
pytestmark = pytest.mark.skipif(bool(MISSING), reason=f"services not available: {MISSING}")


def _scenario_payload(case_id: str, client_request_id: str) -> dict[str, Any]:
    return {
        "client_request_id": client_request_id,
        "case_id": case_id,
        "route_config": {"grid_step_m": 10.0, "cruise_nap_m": 40.0},
        "aircraft_config": {
            "template_id": "demo",
            "cruise_speed_mps": 15.0,
            "climb_rate_mps": 3.0,
            "descent_rate_mps": 3.0,
            "takeoff_s": 30.0,
            "landing_s": 30.0,
            "turnaround_s": 120.0,
            "loading_s": 60.0,
            "handover_s": 60.0,
            "endurance_s": 1800.0,
            "reserve_ratio": 0.2,
            "max_payload_kg": 2.0,
            "max_wind_mps": 12.0,
            "fleet_per_site": 2,
        },
        "goods_config": {
            "reference_goods_id": "parcel-small",
            "mass_kg_assumed": 0.8,
            "volume_cm3_assumed": 2000.0,
        },
        "weather_snapshot": {
            "source": "open-meteo",
            "model": "era5",
            "grid_lat": 52.01,
            "grid_lon": 4.36,
            "start_utc": "2024-06-01T00:00:00Z",
            "end_utc": "2024-06-01T23:00:00Z",
            "wind_speed_mps": 5.0,
            "evidence_status": "observed",
        },
        "siting_config": {"k_max": 4, "candidate_cap": 12},
        "simulation_config": {"start_utc": "2024-06-01T08:00:00Z"},
        "seed": 0,
    }


def _delft_case(client: TestClient) -> str:
    cases = client.get("/api/v1/cases").json()
    delft = next(item for item in cases if item["case_type"] == "delft_urban")
    return str(delft["case_id"])


def test_golden_path_from_case_to_export(client: TestClient, paths) -> None:
    case_id = _delft_case(client)

    scenario = client.post("/api/v1/scenarios", json=_scenario_payload(case_id, "it-scn"))
    assert scenario.status_code == 201, scenario.text
    scenario_id = scenario.json()["scenario_id"]
    assert scenario.json()["candidate_count"] > 0
    assert scenario.json()["receiver_count"] > 0

    network = client.post(
        "/api/v1/network-runs",
        json={"client_request_id": "it-net", "scenario_id": scenario_id},
    )
    assert network.status_code == 202, network.text
    network_job = wait_for_job(client, network.json()["job_id"], ("succeeded", "failed"), timeout=600)
    assert network_job["status"] == "succeeded", network_job
    network_run = network_job["run_id"]

    siting = client.post(
        "/api/v1/siting-runs",
        json={
            "client_request_id": "it-sit",
            "network_run_id": network_run,
            "algorithm": "milp",
            "k": 2,
        },
    )
    assert siting.status_code == 202, siting.text
    siting_job = wait_for_job(client, siting.json()["job_id"], ("succeeded", "failed"), timeout=600)
    assert siting_job["status"] == "succeeded", siting_job
    siting_run = siting_job["run_id"]
    solution_id = client.get(f"/api/v1/runs/{siting_run}").json()["metrics"]["solution_id"]

    task_set = client.post(
        "/api/v1/task-sets",
        json={
            "client_request_id": "it-ts",
            "scenario_id": scenario_id,
            "orders_per_100_residents_per_day": 5.0,
            "seed": 1,
        },
    )
    assert task_set.status_code == 202, task_set.text
    task_job = wait_for_job(client, task_set.json()["job_id"], ("succeeded", "failed"), timeout=600)
    assert task_job["status"] == "succeeded", task_job
    task_run = task_job["run_id"]
    task_set_id = client.get(f"/api/v1/runs/{task_run}").json()["metrics"]["task_set_id"]

    simulation = client.post(
        "/api/v1/simulation-runs",
        json={
            "client_request_id": "it-sim",
            "solution_id": solution_id,
            "task_set_id": task_set_id,
            "simulation_config": {
                "start_utc": "2024-06-01T08:00:00Z",
                "release_window_s": 28800.0,
                "horizon_s": 43200.0,
                "drain_queue": True,
                "fleet_per_site": 2,
                "queue_policy": "priority",
                "late_policy": "deliver_late",
                "seed": 0,
            },
        },
    )
    assert simulation.status_code == 202, simulation.text
    sim_job = wait_for_job(client, simulation.json()["job_id"], ("succeeded", "failed"), timeout=600)
    assert sim_job["status"] == "succeeded", sim_job
    sim_run = sim_job["run_id"]

    events = client.get(f"/api/v1/runs/{sim_run}/events", params={"limit": 5}).json()
    assert events["items"], "仿真必须产生事件"
    assert events["total"] == client.get(f"/api/v1/runs/{sim_run}").json()["metrics"]["event_count"]

    export = client.post(
        "/api/v1/exports",
        json={
            "client_request_id": "it-exp",
            "run_ids": [network_run, siting_run, task_run, sim_run],
        },
    )
    assert export.status_code == 201, export.text
    body = export.json()
    zip_path: Path = paths.exports_dir / body["export_id"] / body["filename"]
    with zipfile.ZipFile(zip_path, "r") as archive:
        names = archive.namelist()
    assert "manifest.json" in names and "summary.html" in names
    assert any(name.startswith("routes/") for name in names)
    assert any(name.startswith("events/") for name in names)
    assert any(name.startswith("assignments/") for name in names)
    assert any(name.startswith("licenses/") for name in names)


def test_decision_runs_against_real_network(client: TestClient) -> None:
    case_id = _delft_case(client)
    scenario = client.post("/api/v1/scenarios", json=_scenario_payload(case_id, "it-scn-2"))
    scenario_id = scenario.json()["scenario_id"]

    network = client.post(
        "/api/v1/network-runs",
        json={"client_request_id": "it-net-2", "scenario_id": scenario_id},
    )
    network_job = wait_for_job(client, network.json()["job_id"], ("succeeded", "failed"), timeout=600)
    assert network_job["status"] == "succeeded", network_job

    siting = client.post(
        "/api/v1/siting-runs",
        json={
            "client_request_id": "it-sit-2",
            "network_run_id": network_job["run_id"],
            "algorithm": "greedy",
            "k": 2,
        },
    )
    siting_job = wait_for_job(client, siting.json()["job_id"], ("succeeded", "failed"), timeout=600)
    assert siting_job["status"] == "succeeded", siting_job
    solution_id = client.get(f"/api/v1/runs/{siting_job['run_id']}").json()["metrics"]["solution_id"]
    selected = client.get(f"/api/v1/runs/{siting_job['run_id']}").json()["metrics"]["selected_sites"]

    add_one = client.post(
        "/api/v1/decision-runs",
        json={
            "client_request_id": "it-add",
            "kind": "add_one",
            "parent_solution_id": solution_id,
        },
    )
    assert add_one.status_code == 202, add_one.text
    add_job = wait_for_job(client, add_one.json()["job_id"], ("succeeded", "failed"), timeout=600)
    assert add_job["status"] == "succeeded", add_job

    outage = client.post(
        "/api/v1/decision-runs",
        json={
            "client_request_id": "it-outage",
            "kind": "outage",
            "parent_solution_id": solution_id,
            "site_id": selected[0],
        },
    )
    assert outage.status_code == 202, outage.text
    outage_job = wait_for_job(client, outage.json()["job_id"], ("succeeded", "failed"), timeout=600)
    assert outage_job["status"] == "succeeded", outage_job


def test_benchmark_run_on_amazon_case(client: TestClient) -> None:
    cases = client.get("/api/v1/cases").json()
    amazon = next(item for item in cases if item["case_type"] == "amazon_validation")

    response = client.post(
        "/api/v1/benchmark-runs",
        json={"client_request_id": "it-bench", "case_id": amazon["case_id"]},
    )
    assert response.status_code == 202, response.text
    job = wait_for_job(client, response.json()["job_id"], ("succeeded", "failed"), timeout=600)
    assert job["status"] == "succeeded", job

    metrics = client.get(f"/api/v1/runs/{job['run_id']}").json()["metrics"]
    assert metrics["case_id"] == amazon["case_id"]
    assert metrics["route_count"] > 0
    assert metrics["license_id"]


def test_experiment_grid_against_real_modules(client: TestClient) -> None:
    case_id = _delft_case(client)
    scenario = client.post("/api/v1/scenarios", json=_scenario_payload(case_id, "it-scn-3"))
    scenario_id = scenario.json()["scenario_id"]

    response = client.post(
        "/api/v1/experiment-runs",
        json={
            "client_request_id": "it-exp",
            "scenario_id": scenario_id,
            "experiments": ["k_budget", "siting_algorithms", "route_policies"],
            "k_values": [1, 2],
        },
    )
    assert response.status_code == 202, response.text
    job = wait_for_job(client, response.json()["job_id"], ("succeeded", "failed"), timeout=900)
    assert job["status"] == "succeeded", job

    metrics = client.get(f"/api/v1/runs/{job['run_id']}").json()["metrics"]
    assert metrics["row_count"] == 2 + 3 + 2
    assert metrics["failed_count"] == 0, metrics
