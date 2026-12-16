"""运行列表、详情与事件分页（不一次加载全部事件）。"""

from __future__ import annotations

from typing import Any

from fastapi.testclient import TestClient

from api_test_support import seed_network_run, seed_scenario
from lowair.jobs import registry
from lowair.schemas import Event, EventType, RunKind
from lowair.storage import jsonio
from lowair.storage.ids import utc_now


def _seed_events(repo: Any, paths: Any, run_id: str = "sim-events", count: int = 5) -> str:
    run_dir = paths.run_dir(run_id, create=True)
    events = [
        Event(
            event_id=f"evt-{index}",
            time_s=float(index),
            sequence=index,
            type=EventType.RELEASED,
            task_id=f"task-{index}",
            payload={"index": index},
        )
        for index in range(count)
    ]
    with (run_dir / "events.jsonl").open("x", encoding="utf-8", newline="\n") as handle:
        for event in events:
            handle.write(jsonio.dumps(event))
            handle.write("\n")
    repo.create_run(
        run_id=run_id,
        kind="simulation",
        status="succeeded",
        input_hash="c" * 64,
        created_at=utc_now(),
        params={},
        metrics={"event_count": count},
    )
    repo.update_run(run_id, result_paths=[paths.relative(run_dir / "events.jsonl")])
    return run_id


def test_run_list_filters_and_paginates(client: TestClient, repo, paths) -> None:
    seed_scenario(repo, paths)
    seed_network_run(repo, paths, run_id="network-a")
    seed_network_run(repo, paths, run_id="network-b")

    response = client.get("/api/v1/runs", params={"kind": "network"})
    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 2
    assert {item["run_id"] for item in body["items"]} == {"network-a", "network-b"}

    page = client.get("/api/v1/runs", params={"kind": "network", "limit": 1, "offset": 0})
    assert len(page.json()["items"]) == 1
    assert page.json()["limit"] == 1

    empty = client.get("/api/v1/runs", params={"kind": "siting"})
    assert empty.json()["total"] == 0
    assert empty.json()["items"] == []


def test_run_detail_exposes_params_metrics_sources_and_files(client: TestClient, repo, paths) -> None:
    seed_scenario(repo, paths)
    run_id = seed_network_run(repo, paths)

    response = client.get(f"/api/v1/runs/{run_id}")
    assert response.status_code == 200
    body = response.json()
    assert body["run"]["run_id"] == run_id
    assert body["run"]["kind"] == "network"
    assert body["case_id"] == "delft_urban"
    assert body["params"]["scenario_id"] == "scn-test-1"
    assert body["files"]
    assert body["run"]["input_hash"]


def test_events_are_paginated(client: TestClient, repo, paths) -> None:
    run_id = _seed_events(repo, paths, count=5)

    first = client.get(f"/api/v1/runs/{run_id}/events", params={"limit": 2})
    assert first.status_code == 200
    body = first.json()
    assert len(body["items"]) == 2
    assert body["items"][0]["event_id"] == "evt-0"
    assert body["has_more"] is True
    assert body["total"] == 5

    last = client.get(f"/api/v1/runs/{run_id}/events", params={"limit": 2, "offset": 4})
    assert len(last.json()["items"]) == 1
    assert last.json()["has_more"] is False

    beyond = client.get(f"/api/v1/runs/{run_id}/events", params={"offset": 99})
    assert beyond.json()["items"] == []


def test_run_without_events_returns_empty_page(client: TestClient, repo, paths) -> None:
    seed_scenario(repo, paths)
    run_id = seed_network_run(repo, paths)
    response = client.get(f"/api/v1/runs/{run_id}/events")
    assert response.status_code == 200
    assert response.json()["items"] == []
    assert response.json()["has_more"] is False


def test_events_reject_non_finite_values(client: TestClient, repo, paths) -> None:
    """写入阶段就拒绝 NaN，API 永远拿不到非有限数。"""
    run_dir = paths.run_dir("sim-nan", create=True)
    with (run_dir / "events.jsonl").open("x", encoding="utf-8", newline="\n") as handle:
        handle.write('{"event_id":"e","time_s":1.0,"sequence":0,"type":"released","payload":{"v":NaN}}\n')
    repo.create_run(
        run_id="sim-nan",
        kind="simulation",
        status="succeeded",
        input_hash="d" * 64,
        created_at=utc_now(),
        params={},
    )
    response = client.get("/api/v1/runs/sim-nan/events")
    assert response.status_code == 409
    assert response.json()["code"] == "STALE_INPUT"


def test_successful_run_writes_result_json(client: TestClient, paths) -> None:
    def handler(ctx: Any) -> dict[str, Any]:
        ctx.write_json("out.json", {"ok": True})
        return {"metric": 1.5}

    registry.register(RunKind.PREPARE, handler)
    response = client.post(
        "/api/v1/prepare-runs",
        json={"client_request_id": "result-1", "case_id": "delft_urban"},
    )
    job = response.json()

    from api_test_support import wait_for_job

    wait_for_job(client, job["job_id"], ("succeeded",))
    result_path = paths.run_dir(job["run_id"]) / "result.json"
    assert result_path.is_file()
    assert jsonio.read_json(result_path)["metric"] == 1.5
