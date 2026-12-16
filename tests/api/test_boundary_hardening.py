"""二波边界项回归：幂等完成对象核对/租约、worker 单实例与定向作业、重启恢复、
认领身份写回、实际请求体字节上限、场景入口 case_id 校验。"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from api_test_support import make_case_bundle
from lowair.api import launcher
from lowair.api import app as app_module
from lowair.jobs import processes, registry
from lowair.jobs.worker import (
    LEASE_KEY,
    JobWorker,
    build_worker_lease,
    lease_is_live,
)
from lowair.schemas import RunKind
from lowair.storage import Database
from lowair.storage.ids import utc_now
from lowair.storage.repository import Repository

from test_idempotency import _patch_scenario_services, _scenario_payload_dict


def _fresh_repo(settings: Any) -> tuple[Database, Repository]:
    paths = settings.paths.ensure()
    database = Database(paths.db_path)
    return database, Repository(database)


def _seed_queued_job(repo: Repository, job_id: str, run_id: str, created_at: str) -> None:
    repo.create_run(
        run_id=run_id,
        kind=RunKind.PREPARE.value,
        status="queued",
        input_hash=run_id,
        created_at=created_at,
        params={"case_id": "delft_500m"},
    )
    repo.create_job(
        job_id=job_id,
        run_id=run_id,
        kind=RunKind.PREPARE.value,
        status="queued",
        created_at=created_at,
    )


def _seed_running_job(repo: Repository, job_id: str, run_id: str, claimed_by: str | None) -> None:
    now = utc_now()
    repo.create_run(
        run_id=run_id,
        kind=RunKind.PREPARE.value,
        status="running",
        input_hash=run_id,
        created_at=now,
        params={"case_id": "delft_500m"},
    )
    repo.create_job(
        job_id=job_id,
        run_id=run_id,
        kind=RunKind.PREPARE.value,
        status="running",
        created_at=now,
    )
    if claimed_by is not None:
        repo.conn.execute(
            "UPDATE jobs SET claimed_by=? WHERE job_id=?", (claimed_by, job_id)
        )


# ---------------------------------------------------------------- 幂等完成对象核对
def test_completed_scenario_replay_rechecks_result_object(
    client: TestClient, repo: Repository, paths: Any, patch_services: Any
) -> None:
    _patch_scenario_services(patch_services)
    payload = _scenario_payload_dict("boundary-scn-complete")
    first = client.post("/api/v1/scenarios", json=payload)
    assert first.status_code == 201, first.text
    scenario_id = first.json()["scenario_id"]
    scenario_dir = paths.scenario_dir(scenario_id)
    assert (scenario_dir / "scenario.json").is_file()

    replay = client.post("/api/v1/scenarios", json=payload)
    assert replay.status_code == 201
    assert replay.json()["scenario_id"] == scenario_id

    # 首次完成后结果对象缺失（半成品/被删）：不得返回旧响应，应重新执行并给出完整对象
    (scenario_dir / "cells.json").unlink()
    recovered = client.post("/api/v1/scenarios", json=payload)
    assert recovered.status_code == 201, recovered.text
    new_id = recovered.json()["scenario_id"]
    assert new_id != scenario_id
    assert repo.get_scenario(new_id) is not None
    for name in ("scenario.json", "candidates.json", "receivers.json", "cells.json"):
        assert (paths.scenario_dir(new_id) / name).is_file()
    assert client.post("/api/v1/scenarios", json=payload).json()["scenario_id"] == new_id


def test_stored_finished_response_pointing_to_missing_scenario_is_rebuilt(
    client: TestClient, repo: Repository, patch_services: Any
) -> None:
    from lowair.schemas.api import ScenarioCreateRequest
    from lowair.storage.hashing_bridge import stable_hash

    _patch_scenario_services(patch_services)
    payload = _scenario_payload_dict("boundary-scn-half")
    body = ScenarioCreateRequest.model_validate(payload).model_dump(mode="json")
    request_id = body.pop("client_request_id")
    repo.idempotency_put(
        scope="scenarios",
        client_request_id=request_id,
        digest=stable_hash("scenarios", body),
        status_code=201,
        response={
            "scenario_id": "scn-missing-half",
            "case_id": "delft_urban",
            "config_hash": "0" * 64,
            "candidate_count": 0,
            "receiver_count": 0,
        },
    )
    response = client.post("/api/v1/scenarios", json=payload)
    assert response.status_code == 201, response.text
    assert response.json()["scenario_id"] != "scn-missing-half"
    assert repo.get_scenario(response.json()["scenario_id"]) is not None


def test_legacy_owner_with_expired_lease_is_taken_over_but_fresh_lease_conflicts(
    client: TestClient, repo: Repository, patch_services: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from lowair.schemas.api import ScenarioCreateRequest
    from lowair.storage.hashing_bridge import stable_hash

    _patch_scenario_services(patch_services)
    monkeypatch.setattr(processes, "is_alive", lambda pid, creation=None: True)

    def _seed(request_id: str, claimed_at: float, lease_s: float) -> dict[str, Any]:
        payload = _scenario_payload_dict(request_id)
        body = ScenarioCreateRequest.model_validate(payload).model_dump(mode="json")
        rid = body.pop("client_request_id")
        repo.idempotency_put(
            scope="scenarios",
            client_request_id=rid,
            digest=stable_hash("scenarios", body),
            status_code=0,
            response={
                "status": "in_progress",
                "owner": "claim:123456:legacyowner",
                "claimed_at": claimed_at,
                "lease_s": lease_s,
            },
        )
        return payload

    fresh = _seed("boundary-lease-fresh", time.time(), 900.0)
    conflict = client.post("/api/v1/scenarios", json=fresh)
    assert conflict.status_code == 409
    assert conflict.json()["details"]["reason"] == "in_progress"

    expired = _seed("boundary-lease-expired", time.time() - 5000.0, 60.0)
    recovered = client.post("/api/v1/scenarios", json=expired)
    assert recovered.status_code == 201, recovered.text


def test_completed_export_replay_rechecks_zip_object(
    client: TestClient, repo: Repository, paths: Any
) -> None:
    from test_exports import _seed_run

    run_id = _seed_run(client, bundle=make_case_bundle(), client_request_id="boundary-exp-seed")
    payload = {"client_request_id": "boundary-exp-1", "run_ids": [run_id]}
    first = client.post("/api/v1/exports", json=payload)
    assert first.status_code == 201, first.text
    body = first.json()
    zip_path = paths.exports_dir / body["export_id"] / body["filename"]
    assert zip_path.is_file()

    replay = client.post("/api/v1/exports", json=payload)
    assert replay.status_code == 201
    assert replay.json()["export_id"] == body["export_id"]

    # 结果 ZIP 丢失后不得复用旧响应，应重新生成完整对象
    zip_path.unlink()
    rebuilt = client.post("/api/v1/exports", json=payload)
    assert rebuilt.status_code == 201, rebuilt.text
    new_body = rebuilt.json()
    assert new_body["export_id"] != body["export_id"]
    assert (paths.exports_dir / new_body["export_id"] / new_body["filename"]).is_file()
    assert repo.get_artifact(new_body["artifact_id"]) is not None


# --------------------------------------------------------- 请求体实际字节上限
def _run_body_limit(
    messages: list[dict[str, Any]], *, max_bytes: int
) -> tuple[list[dict[str, Any]], bytes | None]:
    sent: list[dict[str, Any]] = []
    inner_body: dict[str, bytes | None] = {"value": None}

    async def inner(scope: Any, receive: Any, send: Any) -> None:
        body = b""
        while True:
            message = await receive()
            if message.get("type") != "http.request":
                break
            body += message.get("body") or b""
            if not message.get("more_body", False):
                break
        inner_body["value"] = body
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    iterator = iter(messages)

    async def receive() -> dict[str, Any]:
        try:
            return next(iterator)
        except StopIteration:
            return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    scope = {"type": "http", "method": "POST", "path": "/api/v1/scenarios", "headers": []}
    asyncio.run(app_module._RequestBodyLimitMiddleware(inner, max_body_bytes=max_bytes)(scope, receive, send))
    return sent, inner_body["value"]


def _status_of(sent: list[dict[str, Any]]) -> int:
    start = next(message for message in sent if message["type"] == "http.response.start")
    return int(start["status"])


def _body_of(sent: list[dict[str, Any]]) -> dict[str, Any]:
    body = b"".join(
        message.get("body", b"") for message in sent if message["type"] == "http.response.body"
    )
    return json.loads(body.decode("utf-8"))


def test_request_body_actual_bytes_over_limit_is_rejected_even_with_small_content_length() -> None:
    # 伪造很小的 Content-Length（10），实际分块发送远超上限
    messages = [
        {"type": "http.request", "body": b"x" * 600, "more_body": True},
        {"type": "http.request", "body": b"y" * 600, "more_body": False},
    ]
    sent, inner_body = _run_body_limit(messages, max_bytes=1024)
    assert _status_of(sent) == 413
    payload = _body_of(sent)
    assert payload["code"] == "VALIDATION_ERROR"
    assert payload["details"]["reason"] == "body_too_large"
    assert inner_body is None, "超限时不应再执行内层应用"
    headers = dict(next(m for m in sent if m["type"] == "http.response.start")["headers"])
    assert headers[b"content-type"].startswith(b"application/json")


def test_request_body_chunked_without_content_length_is_bounded() -> None:
    messages = [
        {"type": "http.request", "body": b"a" * 400, "more_body": True},
        {"type": "http.request", "body": b"b" * 400, "more_body": True},
        {"type": "http.request", "body": b"c" * 400, "more_body": False},
    ]
    sent, inner_body = _run_body_limit(messages, max_bytes=1024)
    assert _status_of(sent) == 413
    assert _body_of(sent)["details"]["reason"] == "body_too_large"
    assert inner_body is None


def test_request_body_within_limit_reaches_inner_app() -> None:
    messages = [{"type": "http.request", "body": b'{"ok": true}', "more_body": False}]
    sent, inner_body = _run_body_limit(messages, max_bytes=1024)
    assert _status_of(sent) == 200
    assert inner_body == b'{"ok": true}'


# -------------------------------------------------- 场景入口 case_id 与归属校验
def test_scenario_entry_rejects_unsafe_case_id_without_path_leak(client: TestClient, repo: Repository) -> None:
    for index, case_id in enumerate(("../outside", "C:\\Windows", "/etc/passwd", "a/b", "..", "bad id")):
        payload = _scenario_payload_dict(f"boundary-bad-case-{index}")
        payload["case_id"] = case_id
        response = client.post("/api/v1/scenarios", json=payload)
        assert response.status_code == 422, f"{case_id} -> {response.status_code}"
        body = response.json()
        assert body["code"] == "VALIDATION_ERROR"
        assert "outside" not in body["message"]
        assert "etc" not in body["message"]
        assert repo.idempotency_get("scenarios", f"boundary-bad-case-{index}") is None


# ------------------------------------------------------- worker 单实例与定向 job
def test_worker_run_job_only_processes_target_job(settings: Any) -> None:
    database, repo = _fresh_repo(settings)
    _seed_queued_job(repo, "job-stale", "run-stale", "2026-01-01T00:00:00Z")
    _seed_queued_job(repo, "job-target", "run-target", "2026-01-01T00:01:00Z")
    processed: list[str] = []

    def handler(ctx: Any) -> dict[str, Any]:
        processed.append(ctx.job_id)
        return {"ok": True}

    registry.register(RunKind.PREPARE, handler)
    worker = JobWorker(settings, worker_id="worker-target")
    try:
        assert worker.run_job("job-target") is True
    finally:
        worker.close()
        database.close_all()

    database2, repo2 = _fresh_repo(settings)
    try:
        assert processed == ["job-target"]
        assert repo2.get_job("job-target")["status"] == "succeeded"
        assert repo2.get_job("job-stale")["status"] == "queued"
        assert repo2.runtime_get(LEASE_KEY) is None
    finally:
        database2.close_all()


def test_launcher_prepare_ignores_older_queued_job(settings: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    database, repo = _fresh_repo(settings)
    _seed_queued_job(repo, "job-stale-old", "run-stale-old", "2026-01-01T00:00:00Z")
    database.close_all()

    def handler(ctx: Any) -> dict[str, Any]:
        return {"prepared_by": "boundary-test", "job_id": ctx.job_id}

    registry.register(RunKind.PREPARE, handler)
    code = launcher.prepare(str(settings.data_root), case_id="delft_500m", wait_s=10.0)
    assert code == 0

    database2, repo2 = _fresh_repo(settings)
    try:
        stale = repo2.get_job("job-stale-old")
        assert stale is not None and stale["status"] == "queued"
        jobs = repo2.list_jobs(limit=50)
        new_jobs = [job for job in jobs if job["job_id"] != "job-stale-old"]
        assert len(new_jobs) == 1
        assert new_jobs[0]["status"] == "succeeded"
        run = repo2.get_run(str(new_jobs[0]["run_id"]))
        assert run is not None and run["metrics"]["prepared_by"] == "boundary-test"
    finally:
        database2.close_all()


def test_single_worker_lock_prevents_second_execution(settings: Any) -> None:
    paths = settings.paths.ensure()
    lock_path = paths.runtime_dir / "worker.lock"
    first = processes.WorkerInstanceLock(lock_path)
    second = processes.WorkerInstanceLock(lock_path)
    assert first.acquire() is True
    assert second.acquire() is False

    database, repo = _fresh_repo(settings)
    _seed_queued_job(repo, "job-locked", "run-locked", "2026-01-01T00:00:00Z")
    registry.register(RunKind.PREPARE, lambda ctx: {"ok": True})
    worker = JobWorker(settings, worker_id="worker-blocked")
    try:
        assert worker.run_job("job-locked") is False
        assert repo.get_job("job-locked")["status"] == "queued"
    finally:
        worker.close()
        first.release()
        database.close_all()

    database2, repo2 = _fresh_repo(settings)
    try:
        assert second.acquire() is True
        assert repo2.get_job("job-locked")["status"] == "queued"
    finally:
        second.release()
        database2.close_all()


def test_single_worker_lock_is_held_across_processes(settings: Any) -> None:
    paths = settings.paths.ensure()
    lock_path = paths.runtime_dir / "worker.lock"
    src_dir = str(settings.project_root / "src")
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join([src_dir, env.get("PYTHONPATH", "")])
    script = (
        "from pathlib import Path\n"
        "from lowair.jobs.processes import WorkerInstanceLock\n"
        "import time\n"
        f"lock = WorkerInstanceLock(Path({str(lock_path)!r}))\n"
        "assert lock.acquire(), 'child failed to acquire'\n"
        "print('LOCKED', flush=True)\n"
        "time.sleep(30)\n"
    )
    child = subprocess.Popen(  # noqa: S603 - 测试用固定脚本
        [sys.executable, "-c", script],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        text=True,
    )
    try:
        line = child.stdout.readline().strip() if child.stdout is not None else ""
        assert line == "LOCKED", child.stderr.read() if child.stderr is not None else ""
        contender = processes.WorkerInstanceLock(lock_path)
        assert contender.acquire() is False
    finally:
        child.terminate()
        try:
            child.wait(timeout=15)
        except subprocess.TimeoutExpired:  # pragma: no cover
            child.kill()
            child.wait(timeout=15)
    deadline = time.time() + 5.0
    after = processes.WorkerInstanceLock(lock_path)
    acquired = False
    while time.time() < deadline:
        if after.acquire():
            acquired = True
            break
        time.sleep(0.1)
    assert acquired is True
    after.release()


# --------------------------------------------------------------- 重启恢复与租约
def test_restart_keeps_running_job_with_live_lease_and_interrupts_stale(
    settings: Any, make_app: Any
) -> None:
    database, repo = _fresh_repo(settings)
    _seed_running_job(repo, "job-live", "run-live", "worker-live")
    _seed_running_job(repo, "job-dead", "run-dead", "worker-dead")
    lease = build_worker_lease(settings, "worker-live", "job-live")
    lease.update(
        {
            "pid": os.getpid(),
            "creation_time": processes.process_creation_time(os.getpid()),
            "heartbeat_ts": time.time(),
            "lease_ttl_s": 60.0,
        }
    )
    repo.runtime_set(LEASE_KEY, lease)
    database.close_all()

    app = make_app(settings.with_overrides(worker_mode="off"))
    try:
        assert "job-live" not in app.state.interrupted_jobs
        assert "job-dead" in app.state.interrupted_jobs
        assert app.state.lowair.repo.get_job("job-live")["status"] == "running"
    finally:
        app.state.lowair.repo.close()


def test_restart_interrupts_running_job_with_expired_or_dead_lease(settings: Any, make_app: Any) -> None:
    database, repo = _fresh_repo(settings)
    _seed_running_job(repo, "job-stale", "run-stale", "worker-stale")
    lease_record = {
        "worker_id": "worker-stale",
        "pid": 99999999,
        "creation_time": 1,
        "job_id": "job-stale",
        "heartbeat_ts": time.time() - 999.0,
        "lease_ttl_s": 30.0,
    }
    repo.runtime_set(LEASE_KEY, lease_record)
    database.close_all()
    assert lease_is_live(lease_record) is False

    app = make_app(settings.with_overrides(worker_mode="off"))
    try:
        assert "job-stale" in app.state.interrupted_jobs
        job = app.state.lowair.repo.get_job("job-stale")
        assert job["status"] == "interrupted"
        assert job["error"]["code"] == "JOB_INTERRUPTED"
    finally:
        app.state.lowair.repo.close()


def test_finish_job_checks_claim_identity(settings: Any) -> None:
    database, repo = _fresh_repo(settings)
    _seed_running_job(repo, "job-1", "run-1", "worker-old")
    assert repo.finish_job("job-1", status="succeeded", worker_id="worker-other") is False
    assert repo.get_job("job-1")["status"] == "running"
    assert repo.finish_job("job-1", status="succeeded", worker_id="worker-old") is True
    assert repo.get_job("job-1")["status"] == "succeeded"

    _seed_running_job(repo, "job-2", "run-2", "worker-old")
    assert repo.mark_running_interrupted("restart") == ["job-2"]
    # 已被中断/抢走的 job 不能被旧 worker 覆盖成终态
    assert repo.finish_job("job-2", status="succeeded", worker_id="worker-old") is False
    assert repo.get_job("job-2")["status"] == "interrupted"
    assert repo.get_run("run-2")["status"] == "interrupted"
    database.close_all()
