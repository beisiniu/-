"""本地服务入口：``python -m lowair.api.server``。

只监听回环地址；进程登记到 ``data/runtime/server.json``，停止器据此只结束本程序进程。
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

from lowair.jobs import processes
from lowair.storage.settings import LOOPBACK_HOSTS, Settings


def _write_registry(settings: Settings, port: int) -> None:
    registry_path = settings.paths.runtime_dir / "server.json"
    processes.write_registry(
        registry_path,
        {
            "pid": os.getpid(),
            "creation_time": processes.process_creation_time(os.getpid()),
            "host": settings.host,
            "port": port,
            "started_at": time.time(),
            "data_root": str(settings.paths.root),
            "command": [sys.executable, "-m", "lowair.api.server"],
        },
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="低空物流网络规划实验室 · 本地后端")
    parser.add_argument("--host", default=None)
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--data-root", default=None)
    parser.add_argument("--worker", default=None, choices=["process", "thread", "off"])
    parser.add_argument("--log-level", default="info")
    args = parser.parse_args(argv)

    settings = Settings.from_env()
    if args.host:
        if args.host not in LOOPBACK_HOSTS:
            raise SystemExit(f"refusing to bind non-loopback host: {args.host!r}")
        settings = settings.with_overrides(host=args.host)
    if args.port:
        settings = settings.with_overrides(port=int(args.port))
    if args.data_root:
        settings = settings.with_overrides(data_root=Path(args.data_root).resolve())
    if args.worker:
        settings = settings.with_overrides(worker_mode=args.worker)

    settings.paths.ensure()
    _write_registry(settings, settings.port)

    import uvicorn

    from .app import create_app

    app = create_app(settings)
    try:
        uvicorn.run(
            app,
            host=settings.host,
            port=settings.port,
            log_level=args.log_level,
            access_log=True,
            workers=1,
        )
    finally:
        registry = settings.paths.runtime_dir / "server.json"
        try:
            registry.unlink()
        except OSError:
            pass
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
