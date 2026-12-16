"""自审加固回归：运行列表摘要字段 + 请求参数上界。"""

from __future__ import annotations

from typing import Any

from fastapi.testclient import TestClient

from lowair.storage.ids import utc_now


def test_runs_summary_includes_case_id_and_decision_kind(client: TestClient, repo: Any) -> None:
    repo.create_run(
        run_id="decision-audit-1",
        kind="decision",
        status="succeeded",
        input_hash="a" * 64,
        created_at=utc_now(),
        scenario_id="scn-audit",
        case_id="delft_500m_v1",
        decision_kind="outage",
        params={},
    )
    response = client.get("/api/v1/runs", params={"kind": "decision"})
    assert response.status_code == 200, response.text
    items = response.json()["items"]
    assert any(
        item["run_id"] == "decision-audit-1"
        and item.get("case_id") == "delft_500m_v1"
        and item.get("decision_kind") == "outage"
        for item in items
    ), items


def test_task_set_request_orders_upper_bound(client: TestClient) -> None:
    response = client.post(
        "/api/v1/task-sets",
        json={
            "client_request_id": "audit-orders-high",
            "scenario_id": "scn-any",
            "orders_per_100_residents_per_day": 1000,
            "seed": 0,
        },
    )
    assert response.status_code == 422, response.text


def test_experiment_demand_multiplier_upper_bound(client: TestClient) -> None:
    response = client.post(
        "/api/v1/experiment-runs",
        json={
            "client_request_id": "audit-mult-high",
            "scenario_id": "scn-any",
            "experiments": ["demand_multiplier"],
            "demand_multipliers": [1000],
        },
    )
    assert response.status_code == 422, response.text


def test_experiment_wind_levels_upper_bound(client: TestClient) -> None:
    response = client.post(
        "/api/v1/experiment-runs",
        json={
            "client_request_id": "audit-wind-high",
            "scenario_id": "scn-any",
            "experiments": ["weather_levels"],
            "wind_levels_mps": [500],
        },
    )
    assert response.status_code == 422, response.text


def test_service_target_fleet_values_upper_bound(client: TestClient) -> None:
    response = client.post(
        "/api/v1/experiment-runs",
        json={
            "client_request_id": "audit-fleet-high",
            "scenario_id": "scn-any",
            "experiments": ["service_target"],
            "fleet_values": [999],
        },
    )
    assert response.status_code == 422, response.text


def test_simulation_config_fleet_per_site_upper_bound(client: TestClient) -> None:
    response = client.post(
        "/api/v1/simulation-runs",
        json={
            "client_request_id": "audit-fleet-per-site-high",
            "solution_id": "sol-any",
            "task_set_id": "TS-any",
            "simulation_config": {
                "start_utc": "2024-06-01T08:00:00Z",
                "fleet_per_site": 999,
            },
        },
    )
    assert response.status_code == 422, response.text
