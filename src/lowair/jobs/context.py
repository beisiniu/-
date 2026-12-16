"""作业执行上下文：进度、取消检查、不可覆盖的结果写入与产物登记。

- ``write_*`` 一律独占创建（``"x"``），已存在的文件绝不覆盖。
- 所有写入经 ``storage.jsonio``，NaN/Infinity 会被替换为 null 并记入 issues，
  最终写入运行告警，保证非有限数不会进入 API。
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Iterable

from lowair.schemas import ErrorCode, LowairError
from lowair.storage import jsonio
from lowair.storage.hashing_bridge import file_sha256
from lowair.storage.ids import new_opaque_id, utc_now
from lowair.storage.layers import media_type_for
from lowair.storage.paths import DataPaths, PathViolation, safe_join
from lowair.storage.repository import Repository


class JobCancelled(Exception):
    """作业被请求取消；已完成并落盘的子结果保留。"""


class JobContext:
    def __init__(
        self,
        *,
        job_id: str,
        run_id: str,
        kind: str,
        run_dir: Path,
        params: dict[str, Any],
        repository: Repository,
        paths: DataPaths,
        worker_id: str,
        settings: Any = None,
    ) -> None:
        self.job_id = job_id
        self.run_id = run_id
        self.kind = kind
        self.run_dir = Path(run_dir)
        self.params = params
        self.repo = repository
        self.paths = paths
        self.worker_id = worker_id
        self.settings = settings
        self.issues: list[str] = []
        self.artifacts: list[str] = []
        self._last_progress = -1.0
        self._last_stage: str | None = None
        self._last_cancel_check = 0.0

    # ------------------------------------------------------------ 进度/取消
    def progress(self, fraction: float, stage: str | None = None, message: str | None = None) -> None:
        fraction = max(0.0, min(1.0, float(fraction)))
        if stage is None and message is None and abs(fraction - self._last_progress) < 0.01:
            return
        self._last_progress = fraction
        self._last_stage = stage or self._last_stage
        self.repo.update_job_progress(
            self.job_id, progress=fraction, stage=stage, message=message, worker_id=self.worker_id
        )
        self.log("progress", progress=fraction, stage=stage, message=message)

    def check_cancelled(self) -> None:
        """取消检查点；已请求取消则抛 JobCancelled。"""
        now = time.monotonic()
        if now - self._last_cancel_check < 0.2:
            return
        self._last_cancel_check = now
        job = self.repo.get_job(self.job_id)
        if job is not None and int(job.get("cancel_requested") or 0) == 1:
            raise JobCancelled(f"job {self.job_id} cancelled")

    # ------------------------------------------------------------------ 写入
    def _target(self, name: str) -> Path:
        try:
            return safe_join(self.run_dir, name)
        except PathViolation as exc:
            raise LowairError(
                ErrorCode.VALIDATION_ERROR, f"unsafe result file name: {name!r}", {"name": name}
            ) from exc

    def write_json(self, name: str, value: Any) -> Path:
        path = self._target(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        jsonio.write_json_exclusive(path, value, issues=self.issues)
        self.register_artifact(path)
        return path

    def write_jsonl(self, name: str, rows: Iterable[Any]) -> Path:
        path = self._target(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("x", encoding="utf-8", newline="\n") as handle:
            for row in rows:
                handle.write(jsonio.dumps(row, issues=self.issues))
                handle.write("\n")
        self.register_artifact(path)
        return path

    def write_text(self, name: str, text: str, *, media_type: str | None = None) -> Path:
        path = self._target(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("x", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        self.register_artifact(path, media_type=media_type)
        return path

    def write_bytes(self, name: str, payload: bytes, *, media_type: str | None = None) -> Path:
        path = self._target(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as handle:
            handle.write(payload)
        self.register_artifact(path, media_type=media_type)
        return path

    def register_artifact(self, path: Path, *, media_type: str | None = None) -> str:
        resolved = Path(path)
        artifact_id = new_opaque_id("art")
        self.repo.register_artifact(
            artifact_id=artifact_id,
            filename=resolved.name,
            rel_path=self.paths.relative(resolved),
            bytes_=resolved.stat().st_size,
            sha256=file_sha256(resolved),
            media_type=media_type or media_type_for(resolved),
            run_id=self.run_id,
        )
        self.artifacts.append(artifact_id)
        return artifact_id

    # ------------------------------------------------------------------ 日志
    def log(self, event: str, **fields: Any) -> None:
        record = {"ts": utc_now(), "job_id": self.job_id, "event": event, **fields}
        log_path = self.run_dir / "log.jsonl"
        try:
            with log_path.open("a", encoding="utf-8", newline="\n") as handle:
                handle.write(jsonio.dumps(record, issues=self.issues))
                handle.write("\n")
        except OSError:  # pragma: no cover - 日志失败不影响结果
            pass

    def result_files(self) -> list[str]:
        files: list[str] = []
        for path in sorted(self.run_dir.rglob("*")):
            if path.is_file():
                files.append(self.paths.relative(path))
        return files


__all__ = ["JobCancelled", "JobContext"]
