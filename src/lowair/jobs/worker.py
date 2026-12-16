"""串行计算 worker：一次只跑一个作业，状态与进度写回 SQLite。

- 生产模式是独立进程（``python -m lowair.jobs``），API 主进程只负责 HTTP 与入库；
  测试可用线程模式（``Settings.worker_mode="thread"``），两者共用同一段逻辑。
- 取消：排队中直接 cancelled；运行中在检查点抛 JobCancelled，已落盘子结果保留。
- 单实例：同一数据根同时只允许一个 worker 执行作业（``runtime/worker.lock`` OS 文件锁）。
- 租约：执行期间把 worker_id/pid/creation_time/心跳写入 ``runtime`` 表（``worker_lease``），
  重启恢复只中断没有有效租约的 running 作业；终态写回检查认领身份（claimed_by）。
"""

from __future__ import annotations

import argparse
import os
import signal
import threading
import time
import traceback
import uuid
from typing import Any

from lowair.schemas import LowairError
from lowair.storage import Database
from lowair.storage.repository import Repository
from lowair.storage.settings import Settings

from . import processes, registry
from .context import JobCancelled, JobContext

WORKER_LOCK_NAME = "worker.lock"
LEASE_KEY = "worker_lease"


def lease_ttl_s(settings: Any) -> float:
    heartbeat = float(getattr(settings, "worker_heartbeat_s", 2.0) or 2.0)
    return max(15.0, 5.0 * heartbeat)


def build_worker_lease(settings: Any, worker_id: str, job_id: str, *, now: float | None = None) -> dict[str, Any]:
    pid = os.getpid()
    return {
        "worker_id": worker_id,
        "pid": pid,
        "creation_time": processes.process_creation_time(pid),
        "job_id": job_id,
        "heartbeat_ts": time.time() if now is None else float(now),
        "lease_ttl_s": lease_ttl_s(settings),
    }


def lease_is_live(record: Any, *, now: float | None = None) -> bool:
    """租约是否仍有效：worker 进程存活（含创建时间比对）且心跳未过期。"""

    if not isinstance(record, dict):
        return False
    worker_id = record.get("worker_id")
    pid = record.get("pid")
    heartbeat = record.get("heartbeat_ts")
    ttl = record.get("lease_ttl_s")
    if not isinstance(worker_id, str) or not worker_id:
        return False
    if not isinstance(pid, int) or isinstance(pid, bool):
        return False
    if not isinstance(heartbeat, (int, float)) or isinstance(heartbeat, bool):
        return False
    if not isinstance(ttl, (int, float)) or isinstance(ttl, bool) or ttl <= 0:
        return False
    current = time.time() if now is None else float(now)
    if current - float(heartbeat) > float(ttl):
        return False
    creation = record.get("creation_time")
    return processes.is_alive(pid, creation if isinstance(creation, int) else None)


def live_lease_worker_ids(repo: Repository, *, now: float | None = None) -> set[str]:
    try:
        record = repo.runtime_get(LEASE_KEY)
    except Exception:  # noqa: BLE001 - 恢复检查不应因读库失败阻塞
        return set()
    if lease_is_live(record, now=now):
        return {str(record["worker_id"])}
    return set()


class JobWorker:
    def __init__(self, settings: Settings, *, worker_id: str | None = None) -> None:
        self.settings = settings
        self.paths = settings.paths.ensure()
        self.database = Database(self.paths.db_path)
        self.repo = Repository(self.database)
        self.worker_id = worker_id or f"worker-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        self._stop = threading.Event()
        self._last_heartbeat = 0.0
        self._lock = processes.WorkerInstanceLock(self.paths.runtime_dir / WORKER_LOCK_NAME)
        self._lease_stop: threading.Event | None = None
        self._lease_thread: threading.Thread | None = None
        self._leased_job_id: str | None = None

    # ------------------------------------------------------------------ 循环
    def stop(self) -> None:
        self._stop.set()

    def close(self) -> None:
        try:
            if self._lease_stop is not None:
                self._stop_lease(self._leased_job_id or "")
        except Exception:  # noqa: BLE001
            pass
        try:
            self._lock.release()
        except Exception:  # noqa: BLE001
            pass
        try:
            self.database.close_all()
        except Exception:  # noqa: BLE001
            pass

    def run_forever(self, stop_event: threading.Event | None = None) -> None:
        """循环执行作业；``stop_event`` 允许监督器在 worker 尚未就绪时就请求停止。"""

        def should_stop() -> bool:
            return self._stop.is_set() or (stop_event is not None and stop_event.is_set())

        registry.load_default_handlers()
        if self.settings.extra_handler_modules:
            registry.load_extra_modules(self.settings.extra_handler_modules)
        if self._lock.acquire():
            try:
                keep = live_lease_worker_ids(self.repo)
                interrupted = self.repo.mark_running_interrupted(
                    "compute worker restarted", keep_claimed_by=keep
                )
                if interrupted:
                    self.repo.runtime_set("worker_last_recovery", {"interrupted_jobs": interrupted})
            finally:
                self._lock.release()
        while not should_stop():
            processed = self.run_once()
            self._heartbeat()
            if not processed:
                self._stop.wait(self.settings.worker_poll_interval_s)

    def run_once(self) -> bool:
        """认领最早的 queued 作业并执行（通用循环入口）。"""

        if not self._lock.acquire():
            return False
        try:
            self.repo.cancel_queued_jobs()
            job = self.repo.claim_next_queued(self.worker_id)
            if job is None:
                return False
            self._execute(job)
            return True
        finally:
            self._lock.release()

    def run_job(self, job_id: str) -> bool:
        """只定向认领并执行指定 job（不认领其他更早的 queued 作业）。

        若另一个 worker 正在本数据根执行作业（拿不到单实例锁）或该 job 已被认领/取消，
        返回 False，由调用方等待或报告。
        """

        if not self._lock.acquire():
            return False
        try:
            job = self.repo.claim_job(job_id, self.worker_id)
            if job is None:
                return False
            self._execute(job)
            return True
        finally:
            self._lock.release()

    def _heartbeat(self) -> None:
        now = time.monotonic()
        if now - self._last_heartbeat < self.settings.worker_heartbeat_s:
            return
        self._last_heartbeat = now
        try:
            self.repo.runtime_set(
                "worker_heartbeat",
                {"worker_id": self.worker_id, "pid": os.getpid(), "ts": time.time()},
            )
        except Exception:  # noqa: BLE001 - 心跳失败不影响计算
            pass

    # ------------------------------------------------------------------ 租约
    def _publish_lease(self, job_id: str) -> None:
        try:
            self.repo.runtime_set(
                LEASE_KEY, build_worker_lease(self.settings, self.worker_id, job_id)
            )
        except Exception:  # noqa: BLE001 - 租约写入失败不影响计算
            pass

    def _start_lease(self, job_id: str) -> None:
        self._leased_job_id = job_id
        self._publish_lease(job_id)
        stop_event = threading.Event()
        self._lease_stop = stop_event
        interval = max(0.2, min(float(self.settings.worker_heartbeat_s or 2.0), lease_ttl_s(self.settings) / 3.0))

        def _loop() -> None:
            while not stop_event.wait(interval):
                try:
                    self._publish_lease(job_id)
                except Exception:  # noqa: BLE001
                    pass

        thread = threading.Thread(target=_loop, name="lowair-worker-lease", daemon=True)
        self._lease_thread = thread
        thread.start()

    def _stop_lease(self, job_id: str) -> None:
        stop_event = self._lease_stop
        self._lease_stop = None
        if stop_event is not None:
            stop_event.set()
        thread = self._lease_thread
        self._lease_thread = None
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        try:
            current = self.repo.runtime_get(LEASE_KEY)
            if (
                isinstance(current, dict)
                and str(current.get("worker_id")) == self.worker_id
                and str(current.get("job_id")) == str(job_id)
            ):
                self.repo.runtime_delete(LEASE_KEY)
        except Exception:  # noqa: BLE001
            pass
        self._leased_job_id = None

    # ------------------------------------------------------------------ 执行
    def _finish(self, ctx: JobContext, job_id: str, **fields: Any) -> bool:
        applied = self.repo.finish_job(job_id, worker_id=self.worker_id, **fields)
        if not applied:
            ctx.log("finish_ignored", reason="claim_identity_mismatch")
        return applied

    def _execute(self, job: dict[str, Any]) -> None:
        job_id = str(job["job_id"])
        run_id = str(job["run_id"])
        kind = str(job["kind"])
        run = self.repo.get_run(run_id) or {}
        params = run.get("params") or {}
        run_dir = self.paths.run_dir(run_id)
        run_dir.mkdir(parents=True, exist_ok=True)
        ctx = JobContext(
            job_id=job_id,
            run_id=run_id,
            kind=kind,
            run_dir=run_dir,
            params=dict(params),
            repository=self.repo,
            paths=self.paths,
            worker_id=self.worker_id,
            settings=self.settings,
        )
        self._start_lease(job_id)
        try:
            ctx.log("start", kind=kind)
            handler = registry.get_handler(kind)
            summary = handler(ctx) or {}
            if not isinstance(summary, dict):
                summary = {"result": summary}
            if ctx.issues:
                summary = {
                    **summary,
                    "sanitized_non_finite": sorted(set(ctx.issues))[:50],
                    "sanitized_non_finite_count": len(set(ctx.issues)),
                }
            if not (ctx.run_dir / "result.json").exists():
                ctx.write_json("result.json", summary)
            ctx.log("finished", kind=kind)
            self._finish(
                ctx,
                job_id,
                status="succeeded",
                result_paths=ctx.result_files(),
                metrics=summary,
                message="completed",
            )
        except JobCancelled:
            ctx.log("cancelled")
            self._finish(
                ctx,
                job_id,
                status="cancelled",
                message="cancelled; completed sub-results kept",
                result_paths=ctx.result_files(),
            )
        except LowairError as exc:
            ctx.log("failed", error=exc.to_dict())
            self._finish(
                ctx,
                job_id,
                status="failed",
                error=exc.to_dict(),
                result_paths=ctx.result_files(),
                message=exc.message[:200],
            )
        except Exception as exc:  # noqa: BLE001 - 未知异常也要落到作业状态，不能卡 running
            ctx.log("internal_error", traceback=traceback.format_exc()[-4000:])
            self._finish(
                ctx,
                job_id,
                status="failed",
                error={
                    "code": "INTERNAL_ERROR",
                    "message": f"{type(exc).__name__}: {exc}",
                    "details": {},
                    "retryable": False,
                },
                result_paths=ctx.result_files(),
                message="internal error",
            )
        finally:
            try:
                self.repo.update_job_progress(
                    job_id, stage=ctx._last_stage, worker_id=self.worker_id
                )
            except Exception:  # noqa: BLE001
                pass
            self._stop_lease(job_id)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="低空物流网络规划实验室 · 串行计算 worker")
    parser.add_argument("--data-root", default=None)
    parser.add_argument("--poll-interval", type=float, default=None)
    args = parser.parse_args(argv)

    settings = Settings.from_env()
    if args.data_root:
        settings = settings.with_overrides(data_root=os.path.abspath(args.data_root))
    if args.poll_interval:
        settings = settings.with_overrides(worker_poll_interval_s=float(args.poll_interval))

    worker = JobWorker(settings)

    def _handle_signal(signum: int, _frame: Any) -> None:  # pragma: no cover - 信号路径
        worker.stop()

    for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        handler = getattr(signal, name, None)
        if handler is not None:
            try:
                signal.signal(handler, _handle_signal)
            except (ValueError, OSError):
                pass

    try:
        worker.run_forever()
    except KeyboardInterrupt:  # pragma: no cover
        worker.stop()
    finally:
        worker.close()
    return 0


__all__ = [
    "JobWorker",
    "LEASE_KEY",
    "WORKER_LOCK_NAME",
    "build_worker_lease",
    "lease_is_live",
    "lease_ttl_s",
    "live_lease_worker_ids",
    "main",
]
