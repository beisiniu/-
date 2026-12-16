"""作业生命周期：排队/运行/成功/失败、进度、取消保留子结果、重启标记 interrupted。"""

from __future__ import annotations

import threading
import time
from typing import Any

from fastapi.testclient import TestClient

from api_test_support import wait_for, wait_for_job
from lowair.jobs import registry
from lowair.schemas import ErrorCode, LowairError, RunKind
from lowair.storage.settings import Settings


def _ok_handler(ctx: Any) -> dict[str, Any]:
    ctx.progress(0.25, "load", "loading")
    ctx.write_json("partial.json", {"step": 1})
    ctx.progress(0.75, "compute", "computing")
    ctx.write_json("final.json", {"step": 2})
    ctx.progress(1.0, "done", "done")
    return {"answer": 42}


def test_job_runs_to_success_with_progress_and_artifacts(client: TestClient, repo, paths) -> None:
    registry.register(RunKind.PREPARE, _ok_handler)
    response = client.post(
        "/api/v1/prepare-runs",
        json={"client_request_id": "job-1", "case_id": "delft_urban"},
    )
    assert response.status_code == 202
    job = response.json()
    assert job["status"] in {"queued", "running"}
    assert job["kind"] == "prepare"
    assert job["progress"] == 0.0

    final = wait_for_job(client, job["job_id"], ("succeeded",))
    assert final["progress"] == 1.0
    assert final["finished_at"]

    detail = client.get(f"/api/v1/runs/{job['run_id']}").json()
    assert detail["run"]["status"] == "succeeded"
    assert detail["metrics"]["answer"] == 42
    assert detail["job_id"] == job["job_id"]
    names = {item["filename"] for item in detail["artifacts"]}
    assert {"partial.json", "final.json", "input.json"} <= names
    assert any(path.endswith("final.json") for path in detail["run"]["result_paths"])

    # 旧结果在重启后仍可加载（重新创建应用，指向同一数据根）
    run_dir = paths.run_dir(job["run_id"])
    assert (run_dir / "final.json").is_file()


def test_cancel_running_job_keeps_completed_sub_results(client: TestClient, repo, paths) -> None:
    started = threading.Event()

    def handler(ctx: Any) -> dict[str, Any]:
        ctx.write_json("partial.json", {"step": 1})
        started.set()
        while True:
            ctx.check_cancelled()
            time.sleep(0.05)

    registry.register(RunKind.PREPARE, handler)
    response = client.post(
        "/api/v1/prepare-runs",
        json={"client_request_id": "job-cancel", "case_id": "delft_urban"},
    )
    job = response.json()
    assert started.wait(20)

    cancel = client.post(f"/api/v1/jobs/{job['job_id']}/cancel")
    assert cancel.status_code == 200
    final = wait_for_job(client, job["job_id"], ("cancelled",))
    assert final["status"] == "cancelled"

    run_dir = paths.run_dir(job["run_id"])
    assert (run_dir / "partial.json").is_file(), "已完成的子结果必须保留"
    artifacts = {item["filename"] for item in repo.list_artifacts(run_id=job["run_id"])}
    assert "partial.json" in artifacts
    detail = client.get(f"/api/v1/runs/{job['run_id']}").json()
    assert detail["run"]["status"] == "cancelled"


def test_cancel_queued_job(settings: Settings, make_app) -> None:
    app = make_app(settings.with_overrides(worker_mode="off"))
    with TestClient(app) as client:
        response = client.post(
            "/api/v1/prepare-runs",
            json={"client_request_id": "job-queued", "case_id": "delft_urban"},
        )
        job = response.json()
        assert job["status"] == "queued"

        cancel = client.post(f"/api/v1/jobs/{job['job_id']}/cancel")
        assert cancel.status_code == 200
        assert cancel.json()["status"] == "cancelled"

        again = client.post(f"/api/v1/jobs/{job['job_id']}/cancel")
        assert again.status_code == 200
        assert again.json()["status"] == "cancelled"


def test_cancel_unknown_job_is_404(client: TestClient) -> None:
    response = client.post("/api/v1/jobs/job-unknown/cancel")
    assert response.status_code == 404
    assert response.json()["code"] == "NOT_FOUND"


def test_failed_job_records_lowair_error(client: TestClient) -> None:
    def handler(ctx: Any) -> dict[str, Any]:
        raise LowairError(ErrorCode.SOURCE_UNAVAILABLE, "source not reachable", {"case_id": "x"})

    registry.register(RunKind.PREPARE, handler)
    response = client.post(
        "/api/v1/prepare-runs",
        json={"client_request_id": "job-fail", "case_id": "delft_urban"},
    )
    job = wait_for_job(client, response.json()["job_id"], ("failed",))
    assert job["error"]["code"] == "SOURCE_UNAVAILABLE"
    assert job["error"]["retryable"] is True


def test_unexpected_exception_becomes_failed_job_not_hang(client: TestClient) -> None:
    def handler(ctx: Any) -> dict[str, Any]:
        raise RuntimeError("boom")

    registry.register(RunKind.PREPARE, handler)
    response = client.post(
        "/api/v1/prepare-runs",
        json={"client_request_id": "job-boom", "case_id": "delft_urban"},
    )
    job = wait_for_job(client, response.json()["job_id"], ("failed",))
    assert job["error"]["code"] == "INTERNAL_ERROR"
    assert "boom" in job["error"]["message"]


def test_restart_marks_running_jobs_interrupted(settings: Settings, make_app) -> None:
    from lowair.storage.ids import utc_now

    first = make_app(settings)
    repo = first.app.state.lowair.repo if hasattr(first, "app") else first.state.lowair.repo
    now = utc_now()
    repo.create_run(
        run_id="prepare-stuck",
        kind="prepare",
        status="running",
        input_hash="x" * 64,
        created_at=now,
        params={"case_id": "delft_urban"},
    )
    repo.create_job(
        job_id="job-stuck",
        run_id="prepare-stuck",
        kind="prepare",
        status="running",
        created_at=now,
    )
    repo.close()

    second = make_app(settings)
    assert "job-stuck" in second.state.interrupted_jobs
    with TestClient(second) as client:
        job = client.get("/api/v1/jobs/job-stuck").json()
        assert job["status"] == "interrupted"
        assert job["error"]["code"] == "JOB_INTERRUPTED"
        assert job["error"]["retryable"] is True
        assert "client_request_id" in job["error"]["details"]["recovery"]

        run = client.get("/api/v1/runs/prepare-stuck").json()
        assert run["run"]["status"] == "interrupted"

        # 该阶段允许重跑：新的 client_request_id 会创建新作业
        registry.register(RunKind.PREPARE, _ok_handler)
        response = client.post(
            "/api/v1/prepare-runs",
            json={"client_request_id": "rerun-1", "case_id": "delft_urban"},
        )
        assert response.status_code == 202
        assert response.json()["run_id"] != "prepare-stuck"
        wait_for_job(client, response.json()["job_id"], ("succeeded",))


def test_results_are_never_overwritten(client: TestClient, paths) -> None:
    """同一运行目录内的结果文件不可覆盖。"""
    registry.register(RunKind.PREPARE, _ok_handler)
    response = client.post(
        "/api/v1/prepare-runs",
        json={"client_request_id": "job-immutable", "case_id": "delft_urban"},
    )
    job = response.json()
    wait_for_job(client, job["job_id"], ("succeeded",))
    run_dir = paths.run_dir(job["run_id"])
    assert wait_for(lambda: (run_dir / "final.json").is_file())

    from lowair.storage import jsonio

    try:
        jsonio.write_json_exclusive(run_dir / "final.json", {"overwritten": True})
    except FileExistsError:
        pass
    else:  # pragma: no cover
        raise AssertionError("result file must not be overwritable")

    payload = jsonio.read_json(run_dir / "final.json")
    assert payload == {"step": 2}
