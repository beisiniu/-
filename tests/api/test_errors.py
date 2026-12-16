"""错误映射：422 / 404 / 409 与统一错误对象；业务结果不是 500。"""

from __future__ import annotations

from fastapi.testclient import TestClient

from api_test_support import seed_network_run, seed_scenario, seed_solution, seed_task_set
from lowair.jobs import registry
from lowair.schemas import ErrorCode, LowairError, RunKind


def _assert_error_object(body: dict) -> None:
    assert set(body) == {"code", "message", "details", "retryable"}
    assert isinstance(body["code"], str) and body["code"]
    assert isinstance(body["message"], str)
    assert isinstance(body["details"], dict)
    assert isinstance(body["retryable"], bool)


def test_missing_client_request_id_is_422(client: TestClient) -> None:
    response = client.post("/api/v1/prepare-runs", json={"case_id": "delft_urban"})
    assert response.status_code == 422
    body = response.json()
    _assert_error_object(body)
    assert body["code"] == "VALIDATION_ERROR"
    assert body["details"]["errors"]


def test_non_finite_number_is_rejected(client: TestClient) -> None:
    response = client.post(
        "/api/v1/task-sets",
        content=b'{"client_request_id":"nan-1","scenario_id":"scn-test-1","orders_per_100_residents_per_day":NaN,"seed":0}',
        headers={"content-type": "application/json"},
    )
    assert response.status_code == 422
    assert response.json()["code"] == "VALIDATION_ERROR"


def test_unknown_resources_are_404(client: TestClient) -> None:
    for url in (
        "/api/v1/jobs/job-does-not-exist",
        "/api/v1/runs/run-does-not-exist",
        "/api/v1/runs/run-does-not-exist/events",
        "/api/v1/scenarios/scn-does-not-exist",
        "/api/v1/artifacts/art-does-not-exist",
        "/api/v1/cases/case-does-not-exist/layers",
        "/api/v1/cases/delft_urban/layers/buildings",
    ):
        response = client.get(url)
        assert response.status_code == 404, url
        _assert_error_object(response.json())
        assert response.json()["code"] == "NOT_FOUND"


def test_unknown_endpoint_returns_error_object(client: TestClient) -> None:
    response = client.get("/api/v1/not-a-real-endpoint")
    assert response.status_code == 404
    _assert_error_object(response.json())


def test_siting_on_unfinished_network_run_is_409(client: TestClient, repo, paths) -> None:
    seed_scenario(repo, paths)
    seed_network_run(repo, paths, run_id="network-running", status="running")

    response = client.post(
        "/api/v1/siting-runs",
        json={
            "client_request_id": "stale-1",
            "network_run_id": "network-running",
            "algorithm": "milp",
            "k": 1,
        },
    )
    assert response.status_code == 409, response.text
    body = response.json()
    _assert_error_object(body)
    assert body["code"] == "STALE_INPUT"


def test_simulation_with_mismatched_task_set_hash_is_409(client: TestClient, repo, paths) -> None:
    seed_scenario(repo, paths)
    seed_network_run(repo, paths)
    seed_solution(repo, paths)
    seed_task_set(repo, paths)

    response = client.post(
        "/api/v1/simulation-runs",
        json={
            "client_request_id": "stale-2",
            "solution_id": "sol-1",
            "task_set_id": "ts-1",
            "simulation_config": {
                "start_utc": "2024-06-01T08:00:00Z",
                "task_set_hash": "0" * 64,
            },
        },
    )
    assert response.status_code == 409, response.text
    assert response.json()["code"] == "STALE_INPUT"


def test_decision_without_site_id_is_422(client: TestClient, repo, paths) -> None:
    seed_scenario(repo, paths)
    seed_network_run(repo, paths)
    seed_solution(repo, paths)

    response = client.post(
        "/api/v1/decision-runs",
        json={
            "client_request_id": "dec-422",
            "kind": "outage",
            "parent_solution_id": "sol-1",
        },
    )
    assert response.status_code == 422
    assert response.json()["code"] == "VALIDATION_ERROR"


def test_business_outcome_is_a_job_result_not_500(client: TestClient) -> None:
    """NO_PATH 等业务结果是作业状态，不是 HTTP 500。"""

    def handler(ctx):
        raise LowairError(
            ErrorCode.NO_PATH,
            "no path between candidate and receiver",
            {"route_id": "route-1"},
            retryable=False,
        )

    registry.register(RunKind.PREPARE, handler)
    response = client.post(
        "/api/v1/prepare-runs",
        json={"client_request_id": "biz-1", "case_id": "delft_urban"},
    )
    assert response.status_code == 202
    job_id = response.json()["job_id"]

    from api_test_support import wait_for_job

    job = wait_for_job(client, job_id, ("failed",))
    assert job["status"] == "failed"
    assert job["error"]["code"] == "NO_PATH"
    assert job["error"]["retryable"] is False

    run = client.get(f"/api/v1/runs/{job['run_id']}")
    assert run.status_code == 200
    assert run.json()["run"]["status"] == "failed"
    assert run.json()["run"]["error"]["code"] == "NO_PATH"


def test_invalid_query_parameters_are_422(client: TestClient) -> None:
    response = client.get("/api/v1/runs", params={"limit": 0})
    assert response.status_code == 422
    assert response.json()["code"] == "VALIDATION_ERROR"

    response = client.get("/api/v1/runs", params={"kind": "not-a-kind"})
    assert response.status_code == 422
    assert response.json()["code"] == "VALIDATION_ERROR"
