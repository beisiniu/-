"""能力缺失必须返回 UNSUPPORTED_CAPABILITY，而不是 500 或假成功。"""

from __future__ import annotations

from fastapi.testclient import TestClient

from api_test_support import (
    FakeModule,
    make_amazon_bundle,
    make_case_bundle,
    seed_network_run,
    seed_scenario,
    seed_solution,
    seed_task_set,
)


def test_network_run_without_data_module(client: TestClient, repo, paths, patch_services) -> None:
    seed_scenario(repo, paths)
    patch_services(missing=("lowair.case_bundles", "lowair.routing"))

    response = client.post(
        "/api/v1/network-runs",
        json={"client_request_id": "n-1", "scenario_id": "scn-test-1"},
    )
    assert response.status_code == 501, response.text
    body = response.json()
    assert body["code"] == "UNSUPPORTED_CAPABILITY"
    assert body["retryable"] is False
    assert "build_network" in body["details"]["method"] or "load_bundle" in body["details"].get(
        "method", ""
    )
    # 不得产生作业或运行
    assert repo.list_jobs(limit=10) == []


def test_network_run_without_routing_module_only(client: TestClient, repo, paths, patch_services) -> None:
    seed_scenario(repo, paths)
    bundle = make_case_bundle()
    patch_services(
        {"lowair.case_bundles.service": FakeModule(load_bundle=lambda case_id: bundle)},
        missing=("lowair.routing",),
    )

    response = client.post(
        "/api/v1/network-runs",
        json={"client_request_id": "n-2", "scenario_id": "scn-test-1"},
    )
    assert response.status_code == 501, response.text
    assert response.json()["code"] == "UNSUPPORTED_CAPABILITY"
    assert response.json()["details"]["method"] == "build_network"


def test_every_run_endpoint_reports_unsupported_capability(
    client: TestClient, repo, paths, patch_services
) -> None:
    seed_scenario(repo, paths)
    seed_network_run(repo, paths)
    seed_solution(repo, paths)
    seed_task_set(repo, paths)
    patch_services(missing=("lowair.case_bundles", "lowair.siting", "lowair.decisions", "lowair.simulation", "lowair.benchmark"))

    payloads = {
        "/api/v1/prepare-runs": {"client_request_id": "p-1", "case_id": "delft_urban"},
        "/api/v1/network-runs": {"client_request_id": "n-3", "scenario_id": "scn-test-1"},
        "/api/v1/siting-runs": {
            "client_request_id": "s-1",
            "network_run_id": "network-test-1",
            "algorithm": "milp",
            "k": 2,
        },
        "/api/v1/decision-runs": {
            "client_request_id": "d-1",
            "kind": "add_one",
            "parent_solution_id": "sol-1",
        },
        "/api/v1/task-sets": {
            "client_request_id": "t-1",
            "scenario_id": "scn-test-1",
            "orders_per_100_residents_per_day": 5.0,
            "seed": 1,
        },
        "/api/v1/benchmark-runs": {"client_request_id": "b-1", "case_id": "amazon_validation"},
        "/api/v1/simulation-runs": {
            "client_request_id": "sim-1",
            "solution_id": "sol-1",
            "task_set_id": "ts-1",
            "simulation_config": {
                "start_utc": "2024-06-01T08:00:00Z",
                "release_window_s": 28800.0,
                "horizon_s": 43200.0,
                "drain_queue": True,
                "fleet_per_site": 2,
                "queue_policy": "priority",
                "late_policy": "deliver_late",
                "task_set_hash": None,
                "seed": 0,
            },
        },
        "/api/v1/experiment-runs": {
            "client_request_id": "e-1",
            "scenario_id": "scn-test-1",
            "experiments": ["k_budget"],
            "k_values": [1, 2],
        },
    }

    for url, payload in payloads.items():
        response = client.post(url, json=payload)
        assert response.status_code == 501, f"{url} -> {response.status_code} {response.text}"
        body = response.json()
        assert body["code"] == "UNSUPPORTED_CAPABILITY", url
        assert body["retryable"] is False


def test_amazon_case_rejects_city_endpoints(client: TestClient, repo, paths, patch_services) -> None:
    """amazon_validation 只能走业务验证入口；城市链路必须 UNSUPPORTED_CAPABILITY。"""
    bundle = make_amazon_bundle()
    seed_scenario(repo, paths, scenario_id="scn-amazon", case_id="amazon_validation")
    patch_services(
        {
            "lowair.case_bundles.service": FakeModule(
                load_bundle=lambda case_id: bundle,
                list_cases=lambda: [],
            )
        }
    )

    for url, payload in (
        ("/api/v1/network-runs", {"client_request_id": "an-1", "scenario_id": "scn-amazon"}),
        (
            "/api/v1/task-sets",
            {
                "client_request_id": "at-1",
                "scenario_id": "scn-amazon",
                "orders_per_100_residents_per_day": 1.0,
                "seed": 0,
            },
        ),
    ):
        response = client.post(url, json=payload)
        assert response.status_code == 501, response.text
        assert response.json()["code"] == "UNSUPPORTED_CAPABILITY"
        assert response.json()["details"]["required"] in {"urban_routing", "simulation"}


def test_scenario_creation_without_roof_modules(client: TestClient, patch_services) -> None:
    bundle = make_case_bundle()
    patch_services(
        {
            "lowair.case_bundles.service": FakeModule(
                load_bundle=lambda case_id: bundle,
                load_buildings=lambda case_id: [],
                load_cells=lambda case_id: [],
                raw_cityjson_paths=lambda case_id: [],
            )
        },
        missing=("lowair.roofs", "lowair.receivers"),
    )

    payload = {
        "client_request_id": "sc-1",
        "case_id": "delft_urban",
        "route_config": {},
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
        "siting_config": {"k_max": 3},
        "simulation_config": {"start_utc": "2024-06-01T08:00:00Z"},
        "seed": 0,
    }
    response = client.post("/api/v1/scenarios", json=payload)
    assert response.status_code == 501, response.text
    assert response.json()["code"] == "UNSUPPORTED_CAPABILITY"
