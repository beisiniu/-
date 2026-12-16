"""用户入口的后端引导：启动 / 停止 / 准备数据。

- ``start``：在 127.0.0.1 启动服务并打开本地 URL；已有健康实例时不重复启动。
- ``stop``：只结束 ``data/runtime/*.json`` 中登记且创建时间吻合的本程序进程。
- ``prepare``：不依赖服务进程，直接用同一套作业机制执行准备阶段（普通路径不联网）。
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import uuid
import webbrowser
from pathlib import Path
from typing import Any

from lowair.jobs import processes, registry
from lowair.jobs.worker import JobWorker
from lowair.schemas import JobStatus, RunKind
from lowair.schemas.api import PrepareRunRequest
from lowair.storage import init_db, jsonio
from lowair.storage.ids import new_id, new_opaque_id, utc_now
from lowair.storage.paths import DataPaths
from lowair.storage.repository import Repository
from lowair.storage.settings import Settings

SERVER_REGISTRY = "server.json"
WORKER_REGISTRY = "worker.json"
DEFAULT_CASE_ID = "delft_500m"  # 案例族；refresh=False 时解析到已冻结的最新版本


def _settings(data_root: str | None) -> Settings:
    settings = Settings.from_env()
    if data_root:
        settings = settings.with_overrides(data_root=Path(data_root).resolve())
    return settings


def _health_ok(url: str) -> bool:
    """回环健康检查：显式忽略环境代理，绝不把本机请求发到外部代理。"""
    try:
        import httpx

        response = httpx.get(url, timeout=2.0, trust_env=False)
    except Exception:  # noqa: BLE001
        try:
            import urllib.request

            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(url, timeout=2.0) as handle:  # noqa: S310 - 本机回环
                return 200 <= handle.status < 300
        except Exception:  # noqa: BLE001
            return False
    return response.status_code == 200


def _base_url(host: str, port: int) -> str:
    return f"http://{host}:{port}"


def _tail(path: Path, lines: int = 25) -> str:
    try:
        content = Path(path).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    return "\n".join(content[-lines:])


# ------------------------------------------------------------------- start
def start(data_root: str | None, *, open_browser: bool = True, wait_s: float = 60.0) -> int:
    settings = _settings(data_root)
    paths = settings.paths.ensure()
    registry_path = paths.runtime_dir / SERVER_REGISTRY
    record = processes.read_registry(registry_path)
    if record and processes.is_alive(record.get("pid", -1), record.get("creation_time")):
        url = _base_url(str(record.get("host", settings.host)), int(record.get("port", settings.port)))
        if _health_ok(f"{url}/api/v1/health"):
            print(f"服务已在运行：{url}/")
            if open_browser:
                webbrowser.open(f"{url}/")
            return 0

    log_path = paths.runtime_dir / "server.log"
    env = os.environ.copy()
    src_dir = str(settings.project_root / "src")
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = os.pathsep.join([src_dir, existing]) if existing else src_dir
    env["LOWAIR_DATA_DIR"] = str(paths.root)
    cmd = [
        sys.executable,
        "-m",
        "lowair.api.server",
        "--host",
        settings.host,
        "--port",
        str(settings.port),
        "--data-root",
        str(paths.root),
    ]
    kwargs: dict[str, Any] = {}
    if sys.platform == "win32":  # pragma: no cover - 平台相关
        kwargs["creationflags"] = (
            getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        )
    else:  # pragma: no cover - 平台相关
        kwargs["start_new_session"] = True
    with log_path.open("ab") as log_handle:
        subprocess.Popen(  # noqa: S603 - 固定命令
            cmd,
            cwd=str(settings.project_root),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            **kwargs,
        )

    url = _base_url(settings.host, settings.port)
    deadline = time.time() + wait_s
    while time.time() < deadline:
        if _health_ok(f"{url}/api/v1/health"):
            print(f"服务已启动：{url}/")
            print(f"日志：{log_path}")
            print("停止：运行 scripts\\停止平台.cmd（或 python -m lowair.api.launcher stop）")
            if open_browser:
                webbrowser.open(f"{url}/")
            return 0
        time.sleep(0.5)

    print("服务未能在限定时间内就绪，最近日志：")
    print(_tail(log_path))
    return 1


# -------------------------------------------------------------------- stop
def stop(data_root: str | None) -> int:
    settings = _settings(data_root)
    paths = settings.paths.ensure()
    results = [
        processes.stop_registered(paths.runtime_dir / SERVER_REGISTRY),
        processes.stop_registered(paths.runtime_dir / WORKER_REGISTRY),
    ]
    for item in results:
        print(json.dumps(item, ensure_ascii=False))
    stopped = any(item.get("stopped") for item in results)
    if not stopped:
        print("没有正在运行的本程序进程。")
    return 0


# ----------------------------------------------------------------- prepare
def prepare(
    data_root: str | None,
    *,
    case_id: str = DEFAULT_CASE_ID,
    refresh: bool = False,
    proxy: str | None = None,
    max_pages: int = 200,
    max_bytes: int = 400_000_000,
    wait_s: float = 600.0,
) -> int:
    settings = _settings(data_root).with_overrides(worker_mode="thread")
    paths: DataPaths = settings.paths.ensure()
    conn = init_db(paths.db_path)
    repo = Repository(conn)
    registry.load_default_handlers()

    request = PrepareRunRequest(
        client_request_id=f"prepare-{uuid.uuid4().hex}",
        case_id=case_id,
        refresh=refresh,
        proxy=proxy,
        max_pages=max_pages,
        max_bytes=max_bytes,
    )
    payload = request.model_dump(mode="json")
    run_id = new_id(RunKind.PREPARE.value)
    job_id = new_opaque_id("job")
    created_at = utc_now()
    run_dir = paths.run_dir(run_id, create=True)
    jsonio.write_json_exclusive(
        run_dir / "input.json",
        {
            "run_id": run_id,
            "job_id": job_id,
            "kind": RunKind.PREPARE.value,
            "created_at": created_at,
            "case_id": case_id,
            "params": payload,
        },
    )
    repo.create_run(
        run_id=run_id,
        kind=RunKind.PREPARE.value,
        status=JobStatus.QUEUED.value,
        input_hash=run_id,
        created_at=created_at,
        case_id=case_id,
        params=payload,
    )
    repo.create_job(
        job_id=job_id,
        run_id=run_id,
        kind=RunKind.PREPARE.value,
        status=JobStatus.QUEUED.value,
        created_at=created_at,
    )

    # 只定向执行本次创建的 job：不调用通用 run_once（避免认领队列里更早的别的任务）。
    # 若同一数据根已有其他 worker 在执行（拿不到单实例锁），等待其释放或等待本次 job 被其完成。
    worker = JobWorker(settings)
    deadline = time.time() + max(0.0, float(wait_s))
    try:
        while True:
            current = repo.get_job(job_id) or {}
            status = str(current.get("status", ""))
            if status not in (JobStatus.QUEUED.value, JobStatus.RUNNING.value):
                break
            if worker.run_job(job_id):
                break
            if time.time() >= deadline:
                break
            time.sleep(0.1)
    finally:
        worker.close()
        conn.close()

    conn = init_db(paths.db_path)
    repo = Repository(conn)
    try:
        job = repo.get_job(job_id) or {}
        run = repo.get_run(run_id) or {}
    finally:
        conn.close()

    status = str(job.get("status", "unknown"))
    print(f"prepare run_id={run_id} status={status}")
    if status == JobStatus.SUCCEEDED.value:
        print(json.dumps(run.get("metrics") or {}, ensure_ascii=False, indent=2))
        return 0
    error = job.get("error") or {}
    print(json.dumps(error, ensure_ascii=False, indent=2))
    if error.get("code") == "UNSUPPORTED_CAPABILITY":
        print("数据准备模块（lowair.case_bundles）尚未实现；请等待角色 A 交付后重试。")
        return 2
    if error.get("code") == "SOURCE_UNAVAILABLE" and not refresh:
        print("冻结案例不可用；如需联网刷新，请加 --refresh（可选 --proxy http://127.0.0.1:7897）。")
        return 3
    return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="低空物流网络规划实验室 · 启动器")
    parser.add_argument("--data-root", default=None)
    sub = parser.add_subparsers(dest="command")

    start_parser = sub.add_parser("start", help="启动本地服务并打开浏览器")
    start_parser.add_argument("--no-browser", action="store_true")

    sub.add_parser("stop", help="停止本程序启动的进程")

    prepare_parser = sub.add_parser("prepare", help="准备或刷新案例数据")
    prepare_parser.add_argument("--case", default=DEFAULT_CASE_ID)
    prepare_parser.add_argument("--refresh", action="store_true", help="允许联网刷新（可选）")
    prepare_parser.add_argument("--proxy", default=None, help="仅准备进程使用的显式代理")
    prepare_parser.add_argument("--max-pages", type=int, default=200)
    prepare_parser.add_argument("--max-bytes", type=int, default=400_000_000)

    args = parser.parse_args(argv)
    if args.command == "stop":
        return stop(args.data_root)
    if args.command == "prepare":
        return prepare(
            args.data_root,
            case_id=args.case,
            refresh=args.refresh,
            proxy=args.proxy,
            max_pages=args.max_pages,
            max_bytes=args.max_bytes,
        )
    if args.command == "start":
        return start(args.data_root, open_browser=not args.no_browser)
    parser.print_help()
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
