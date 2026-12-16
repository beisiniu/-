"""独立计算进程：API 主进程只入库，计算在 ``python -m lowair.jobs`` 子进程串行执行。"""

from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from api_test_support import wait_for_job
from lowair.jobs import processes
from lowair.storage.settings import Settings


def test_process_worker_executes_job(settings: Settings, make_app) -> None:
    app = make_app(
        settings.with_overrides(
            worker_mode="process",
            extra_handler_modules=("tests.api.fake_handlers",),
        )
    )
    with TestClient(app) as client:
        response = client.post(
            "/api/v1/prepare-runs",
            json={"client_request_id": "proc-1", "case_id": "delft_urban"},
        )
        assert response.status_code == 202
        job_id = response.json()["job_id"]

        registry_path: Path = app.state.lowair.paths.runtime_dir / "worker.json"
        assert registry_path.is_file(), "worker 进程必须登记，供停止器只结束本程序进程"
        record = json.loads(registry_path.read_text(encoding="utf-8"))
        assert isinstance(record["pid"], int)
        assert processes.is_alive(record["pid"], record.get("creation_time"))

        job = wait_for_job(client, job_id, ("succeeded", "failed"), timeout=90)
        assert job["status"] == "succeeded", job

        detail = client.get(f"/api/v1/runs/{job['run_id']}").json()
        assert detail["metrics"]["fake"] is True
        assert any(item["filename"] == "fake_result.json" for item in detail["artifacts"])

    # 关闭后登记文件被清理，停止器不会再误杀
    assert not registry_path.exists()


def test_stop_registered_only_kills_our_process(tmp_path: Path) -> None:
    """停止器只结束登记文件里创建时间吻合的进程（用真实子进程验证，不杀测试自身）。"""
    import subprocess
    import sys

    child = subprocess.Popen(  # noqa: S603 - 测试用的无害子进程
        [sys.executable, "-c", "import time; time.sleep(120)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        registry = tmp_path / "worker.json"
        processes.write_registry(
            registry,
            {"pid": child.pid, "creation_time": processes.process_creation_time(child.pid)},
        )
        assert processes.is_alive(child.pid, processes.process_creation_time(child.pid))

        result = processes.stop_registered(registry)
        assert result["stopped"] is True
        assert not registry.exists()
        child.wait(timeout=30)
        assert child.poll() is not None
    finally:
        if child.poll() is None:  # pragma: no cover - 兜底清理
            child.kill()

    # 不存在的登记文件不应报错
    assert processes.stop_registered(tmp_path / "missing.json")["stopped"] is False

    # 创建时间不符（模拟 PID 复用）时不得误杀
    other = subprocess.Popen(  # noqa: S603
        [sys.executable, "-c", "import time; time.sleep(30)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        registry = tmp_path / "stale.json"
        processes.write_registry(registry, {"pid": other.pid, "creation_time": 1})
        result = processes.stop_registered(registry)
        assert result["stopped"] is False
        assert result["reason"] == "process not running"
        assert other.poll() is None
    finally:
        other.kill()
        other.wait(timeout=30)
