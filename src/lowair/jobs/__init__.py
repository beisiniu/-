"""jobs：单 worker 串行作业、惰性服务解析与处理器注册表。"""

from __future__ import annotations

from .context import JobCancelled, JobContext
from .registry import Handler, get_handler, known_kinds, register, unregister
from .services import available, dependency_status, invoke, resolve
from .supervisor import WorkerSupervisor
from .worker import JobWorker

__all__ = [
    "Handler",
    "JobCancelled",
    "JobContext",
    "JobWorker",
    "WorkerSupervisor",
    "available",
    "dependency_status",
    "get_handler",
    "invoke",
    "known_kinds",
    "register",
    "resolve",
    "unregister",
]
