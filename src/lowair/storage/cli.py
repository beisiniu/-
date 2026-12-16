"""storage 命令行：数据库一致性备份与状态查看（03 契约第9节）。"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from .db import Database, backup_database
from .repository import Repository
from .settings import Settings


def _repository(settings: Settings) -> Repository:
    return Repository(Database(settings.paths.ensure().db_path))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="lowair storage utilities")
    parser.add_argument("--data-root", default=None)
    sub = parser.add_subparsers(dest="command")

    backup = sub.add_parser("backup", help="consistent SQLite backup (never overwrites)")
    backup.add_argument("destination")

    sub.add_parser("status", help="print table counts and job states")

    args = parser.parse_args(argv)
    settings = Settings.from_env()
    if args.data_root:
        settings = settings.with_overrides(data_root=Path(args.data_root).resolve())

    if args.command == "backup":
        path = backup_database(settings.paths.db_path, Path(args.destination))
        print(f"backup written: {path}")
        return 0

    repo = _repository(settings)
    try:
        counts = repo.table_counts()
        jobs = repo.list_jobs(limit=1000)
        states: dict[str, int] = {}
        for job in jobs:
            states[str(job["status"])] = states.get(str(job["status"]), 0) + 1
        print(json.dumps({"counts": counts, "job_states": states}, ensure_ascii=False, indent=2))
    finally:
        repo.close()
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
