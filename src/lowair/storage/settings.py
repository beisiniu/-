"""运行设置：数据根目录、监听地址、worker 模式、前端产物位置。

硬规则：只监听回环地址；不允许通过环境变量把服务暴露到公网。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field, replace
from pathlib import Path

from .paths import DataPaths, default_data_root, project_root

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
DEFAULT_PORT = 8765

try:  # 与其他角色共享的教学默认参数（缺失时退回本地常量）
    from lowair.presets import SLA_S as DEFAULT_PLANNING_SLA_S
except Exception:  # noqa: BLE001
    DEFAULT_PLANNING_SLA_S = 3600.0


def _env_flag(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    data_root: Path
    project_root: Path = field(default_factory=project_root)
    host: str = "127.0.0.1"
    port: int = DEFAULT_PORT
    worker_mode: str = "process"  # process | thread | off
    allow_test_host: bool = False
    extra_hosts: tuple[str, ...] = ()
    extra_origins: tuple[str, ...] = ()
    frontend_dist: Path | None = None
    extra_handler_modules: tuple[str, ...] = ()
    default_sla_s: float = DEFAULT_PLANNING_SLA_S
    max_page_size: int = 1000
    default_page_size: int = 50
    worker_poll_interval_s: float = 0.2
    worker_heartbeat_s: float = 2.0
    max_experiment_subruns: int = 64

    # ---------------------------------------------------------------- 派生
    @property
    def paths(self) -> DataPaths:
        return DataPaths(self.data_root)

    @property
    def allowed_hosts(self) -> tuple[str, ...]:
        hosts = ["127.0.0.1", "localhost", "::1", *self.extra_hosts]
        if self.allow_test_host:
            hosts.append("testserver")
        return tuple(dict.fromkeys(hosts))

    @property
    def allowed_origins(self) -> tuple[str, ...]:
        origins: list[str] = []
        for host in ("127.0.0.1", "localhost"):
            origins.append(f"http://{host}:{self.port}")
            origins.append(f"http://{host}")
        origins.extend(self.extra_origins)
        if self.allow_test_host:
            origins.append("http://testserver")
        return tuple(dict.fromkeys(origins))

    def with_overrides(self, **kwargs: object) -> "Settings":
        return replace(self, **kwargs)  # type: ignore[arg-type]

    # ---------------------------------------------------------------- 构造
    @classmethod
    def from_env(cls) -> "Settings":
        host = os.environ.get("LOWAIR_HOST", "127.0.0.1").strip() or "127.0.0.1"
        if host not in LOOPBACK_HOSTS:
            raise ValueError(f"refusing to bind non-loopback host: {host!r}")
        port = int(os.environ.get("LOWAIR_PORT", DEFAULT_PORT))
        worker_mode = os.environ.get("LOWAIR_WORKER", "process").strip().lower()
        if worker_mode not in {"process", "thread", "off"}:
            raise ValueError(f"invalid LOWAIR_WORKER: {worker_mode!r}")
        frontend = os.environ.get("LOWAIR_FRONTEND_DIST")
        extra_modules = tuple(
            item.strip()
            for item in os.environ.get("LOWAIR_EXTRA_HANDLER_MODULES", "").split(",")
            if item.strip()
        )
        return cls(
            data_root=default_data_root(),
            project_root=project_root(),
            host=host,
            port=port,
            worker_mode=worker_mode,
            allow_test_host=_env_flag("LOWAIR_ALLOW_TEST_HOST", False),
            frontend_dist=Path(frontend).resolve() if frontend else None,
            extra_handler_modules=extra_modules,
            default_sla_s=float(os.environ.get("LOWAIR_DEFAULT_SLA_S", DEFAULT_PLANNING_SLA_S)),
        )

    @classmethod
    def for_tests(cls, data_root: Path, **kwargs: object) -> "Settings":
        base = cls(
            data_root=Path(data_root).resolve(),
            worker_mode="thread",
            allow_test_host=True,
            frontend_dist=None,
        )
        return base.with_overrides(**kwargs) if kwargs else base


__all__ = ["DEFAULT_PLANNING_SLA_S", "DEFAULT_PORT", "LOOPBACK_HOSTS", "Settings"]
