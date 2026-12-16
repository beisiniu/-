"""worker 监督器：按设置启动线程或独立进程，并保证只管理本程序启动的进程。"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from lowair.storage.settings import Settings

from . import processes
from .worker import JobWorker, LEASE_KEY, lease_is_live

WORKER_REGISTRY = "worker.json"
MAX_RESTARTS = 5


class WorkerSupervisor:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.paths = settings.paths.ensure()
        self._thread: threading.Thread | None = None
        self._worker: JobWorker | None = None
        self._process: subprocess.Popen[bytes] | None = None
        self._lock = threading.Lock()
        self._stop_event: threading.Event | None = None
        self._stopping = False
        self._restarts = 0
        self._watchdog: threading.Thread | None = None

    @property
    def registry_path(self) -> Path:
        return self.paths.runtime_dir / WORKER_REGISTRY

    # ------------------------------------------------------------------ 启动
    def start(self) -> None:
        mode = self.settings.worker_mode
        if mode == "off":
            return
        with self._lock:
            if self._stopping:
                return
            if mode == "thread":
                self._start_thread()
            else:
                self._start_process()
                self._start_watchdog()

    def ensure_started(self) -> None:
        if self.settings.worker_mode == "off":
            return
        if self.settings.worker_mode == "thread":
            if self._thread is None or not self._thread.is_alive():
                self.start()
            return
        if self._process is None or self._process.poll() is not None:
            self.start()

    def _start_thread(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        stop_event = threading.Event()
        self._stop_event = stop_event
        self._thread = threading.Thread(
            target=self._run_thread, args=(stop_event,), name="lowair-worker", daemon=True
        )
        self._thread.start()

    def _run_thread(self, stop_event: threading.Event) -> None:
        """在线程内创建 worker（SQLite 连接与线程绑定）。"""
        if stop_event.is_set():
            return
        worker = JobWorker(self.settings)
        self._worker = worker
        try:
            worker.run_forever(stop_event)
        finally:
            worker.close()

    def _start_process(self) -> None:
        if self._process is not None and self._process.poll() is None:
            return
        if self._restarts >= MAX_RESTARTS:
            return
        log_path = self.paths.runtime_dir / "worker.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        env = os.environ.copy()
        src_dir = str(self.settings.project_root / "src")
        root_dir = str(self.settings.project_root)
        existing = env.get("PYTHONPATH", "")
        parts = [src_dir, root_dir]
        if existing:
            parts.append(existing)
        env["PYTHONPATH"] = os.pathsep.join(parts)
        env["LOWAIR_DATA_DIR"] = str(self.paths.root)
        env["LOWAIR_WORKER"] = "process"
        if self.settings.extra_handler_modules:
            env["LOWAIR_EXTRA_HANDLER_MODULES"] = ",".join(self.settings.extra_handler_modules)
        cmd = [
            sys.executable,
            "-m",
            "lowair.jobs",
            "--data-root",
            str(self.paths.root),
            "--poll-interval",
            str(self.settings.worker_poll_interval_s),
        ]
        creationflags = 0
        if sys.platform == "win32":  # pragma: no cover - 平台相关
            creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        with log_path.open("ab") as log_handle:
            self._process = subprocess.Popen(  # noqa: S603 - 固定命令，无用户输入
                cmd,
                cwd=str(self.settings.project_root),
                env=env,
                stdout=log_handle,
                stderr=subprocess.STDOUT,
                creationflags=creationflags,
            )
        creation_time = processes.process_creation_time(self._process.pid)
        processes.write_registry(
            self.registry_path,
            {
                "pid": self._process.pid,
                "creation_time": creation_time,
                "command": cmd,
                "started_at": time.time(),
                "data_root": str(self.paths.root),
            },
        )

    def _start_watchdog(self) -> None:
        if self._watchdog is not None and self._watchdog.is_alive():
            return
        self._watchdog = threading.Thread(
            target=self._watch, name="lowair-worker-watchdog", daemon=True
        )
        self._watchdog.start()

    def _watch(self) -> None:
        while not self._stopping:
            time.sleep(2.0)
            if self._stopping:
                return
            process = self._process
            if process is None:
                continue
            if process.poll() is None:
                continue
            self._restarts += 1
            self._recover_after_crash()
            if self._restarts < MAX_RESTARTS:
                try:
                    self._start_process()
                except Exception:  # noqa: BLE001
                    return
            else:
                return

    def _recover_after_crash(self) -> None:
        try:
            from lowair.storage import Database
            from lowair.storage.repository import Repository

            database = Database(self.paths.db_path)
            try:
                repo = Repository(database)
                lease = repo.runtime_get(LEASE_KEY)
                keep = {str(lease["worker_id"])} if lease_is_live(lease) else set()
                repo.mark_running_interrupted(
                    "compute worker exited unexpectedly", keep_claimed_by=keep
                )
            finally:
                database.close_all()
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------------ 停止
    def stop(self, timeout: float = 10.0) -> None:
        self._stopping = True
        if self._stop_event is not None:
            self._stop_event.set()
        with self._lock:
            if self._worker is not None:
                self._worker.stop()
            if self._thread is not None:
                self._thread.join(timeout=timeout)
            self._worker = None
            self._thread = None
            process = self._process
            self._process = None
            if process is not None and process.poll() is None:
                try:
                    process.terminate()
                    process.wait(timeout=timeout)
                except Exception:  # noqa: BLE001
                    try:
                        process.kill()
                    except Exception:  # noqa: BLE001
                        pass
            try:
                if self.registry_path.exists():
                    self.registry_path.unlink()
            except OSError:
                pass

    # ------------------------------------------------------------------ 状态
    def status(self) -> dict[str, Any]:
        mode = self.settings.worker_mode
        if mode == "off":
            return {"mode": mode, "state": "disabled"}
        if mode == "thread":
            alive = self._thread is not None and self._thread.is_alive()
            return {"mode": mode, "state": "running" if alive else "stopped"}
        process = self._process
        if process is None:
            return {"mode": mode, "state": "stopped", "restarts": self._restarts}
        return {
            "mode": mode,
            "state": "running" if process.poll() is None else "exited",
            "pid": process.pid,
            "restarts": self._restarts,
        }


__all__ = ["MAX_RESTARTS", "WORKER_REGISTRY", "WorkerSupervisor"]
