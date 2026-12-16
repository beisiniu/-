"""独立 worker 进程使用的假处理器（仅测试用，通过 LOWAIR_EXTRA_HANDLER_MODULES 加载）。"""

from __future__ import annotations

from typing import Any

from lowair.jobs.registry import register
from lowair.schemas import RunKind


def _handle_prepare(ctx: Any) -> dict[str, Any]:
    ctx.progress(0.5, "fake", "fake handler in worker process")
    ctx.write_json("fake_result.json", {"ok": True, "worker": ctx.worker_id})
    ctx.progress(1.0, "done", "done")
    return {"fake": True, "worker_id": ctx.worker_id}


register(RunKind.PREPARE, _handle_prepare)
