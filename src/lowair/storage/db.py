"""SQLite 持久层：建表、事务、一致性备份。

- 单机单用户；API 进程与计算 worker 都会写库，因此启用 WAL + busy_timeout。
- 迁移只做向后兼容的新增，不改已有列语义；schema 版本写在 meta 表。
- 备份使用 SQLite 官方 ``backup()`` 一致性接口，不直接复制文件。
"""

from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

SCHEMA_VERSION = 1

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS runs (
    run_id        TEXT PRIMARY KEY,
    kind          TEXT NOT NULL,
    status        TEXT NOT NULL,
    scenario_id   TEXT,
    case_id       TEXT,
    input_hash    TEXT NOT NULL,
    parent_runs   TEXT NOT NULL DEFAULT '[]',
    result_paths  TEXT NOT NULL DEFAULT '[]',
    error         TEXT,
    params        TEXT NOT NULL DEFAULT '{}',
    metrics       TEXT NOT NULL DEFAULT '{}',
    decision_kind TEXT,
    created_at    TEXT NOT NULL,
    finished_at   TEXT,
    updated_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_runs_kind ON runs(kind, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_runs_status ON runs(status, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_runs_scenario ON runs(scenario_id);

CREATE TABLE IF NOT EXISTS jobs (
    job_id           TEXT PRIMARY KEY,
    run_id           TEXT NOT NULL REFERENCES runs(run_id),
    kind             TEXT NOT NULL,
    status           TEXT NOT NULL,
    progress         REAL NOT NULL DEFAULT 0.0,
    stage            TEXT,
    message          TEXT,
    error            TEXT,
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    claimed_by       TEXT,
    created_at       TEXT NOT NULL,
    started_at       TEXT,
    finished_at      TEXT,
    updated_at       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status, created_at);
CREATE INDEX IF NOT EXISTS idx_jobs_run ON jobs(run_id);

CREATE TABLE IF NOT EXISTS scenarios (
    scenario_id TEXT PRIMARY KEY,
    case_id     TEXT NOT NULL,
    config_hash TEXT NOT NULL,
    snapshot    TEXT NOT NULL,
    extras      TEXT NOT NULL DEFAULT '{}',
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_scenarios_case ON scenarios(case_id, created_at DESC);

CREATE TABLE IF NOT EXISTS cases (
    case_id         TEXT PRIMARY KEY,
    case_type       TEXT NOT NULL,
    bundle_hash     TEXT NOT NULL,
    capabilities    TEXT NOT NULL DEFAULT '[]',
    bundle          TEXT NOT NULL,
    case_dir        TEXT,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS layers (
    case_id    TEXT NOT NULL,
    layer      TEXT NOT NULL,
    rel_path   TEXT NOT NULL,
    bytes      INTEGER NOT NULL,
    sha256     TEXT NOT NULL,
    media_type TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (case_id, layer)
);

CREATE TABLE IF NOT EXISTS artifacts (
    artifact_id TEXT PRIMARY KEY,
    run_id      TEXT,
    export_id   TEXT,
    filename    TEXT NOT NULL,
    rel_path    TEXT NOT NULL,
    bytes       INTEGER NOT NULL,
    sha256      TEXT NOT NULL,
    media_type  TEXT NOT NULL,
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_artifacts_run ON artifacts(run_id);
CREATE INDEX IF NOT EXISTS idx_artifacts_export ON artifacts(export_id);

CREATE TABLE IF NOT EXISTS entities (
    object_type TEXT NOT NULL,
    object_id   TEXT NOT NULL,
    run_id      TEXT NOT NULL,
    rel_path    TEXT NOT NULL,
    meta        TEXT NOT NULL DEFAULT '{}',
    created_at  TEXT NOT NULL,
    PRIMARY KEY (object_type, object_id)
);
CREATE INDEX IF NOT EXISTS idx_entities_run ON entities(run_id);

-- D8：内容 hash 与使用关系分开保存。entities 只保留不可变的首个指针；
-- 每次登记（同一对象可在多个运行/场景复用）都记录一条 usage。
CREATE TABLE IF NOT EXISTS entity_usages (
    object_type TEXT NOT NULL,
    object_id   TEXT NOT NULL,
    run_id      TEXT NOT NULL,
    scenario_id TEXT,
    created_at  TEXT NOT NULL,
    meta        TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (object_type, object_id, run_id)
);
CREATE INDEX IF NOT EXISTS idx_entity_usages_object ON entity_usages(object_type, object_id);
CREATE INDEX IF NOT EXISTS idx_entity_usages_run ON entity_usages(run_id);
CREATE INDEX IF NOT EXISTS idx_entity_usages_scenario ON entity_usages(scenario_id);

CREATE TABLE IF NOT EXISTS idempotency (
    scope            TEXT NOT NULL,
    client_request_id TEXT NOT NULL,
    digest           TEXT NOT NULL,
    status_code      INTEGER NOT NULL,
    response         TEXT NOT NULL,
    job_id           TEXT,
    run_id           TEXT,
    created_at       TEXT NOT NULL,
    PRIMARY KEY (scope, client_request_id)
);

CREATE TABLE IF NOT EXISTS runtime (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


def connect(db_path: Path | str) -> sqlite3.Connection:
    conn = sqlite3.connect(
        str(db_path), timeout=30.0, isolation_level=None, check_same_thread=False
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def init_db(db_path: Path | str) -> sqlite3.Connection:
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = connect(path)
    conn.executescript(SCHEMA_SQL)
    row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
    if row is None:
        conn.execute(
            "INSERT INTO meta(key, value) VALUES('schema_version', ?)",
            (str(SCHEMA_VERSION),),
        )
    elif int(row["value"]) > SCHEMA_VERSION:
        conn.close()
        raise RuntimeError(
            f"database schema {row['value']} is newer than supported {SCHEMA_VERSION}"
        )
    return conn


class Database:
    """线程安全的连接提供者：每个线程一条连接（API 请求线程与 worker 互不干扰）。

    单条 sqlite3 连接不能被多个线程并发使用事务，因此这里按线程隔离；
    WAL + busy_timeout 保证跨连接写冲突会等待而不是报错。
    """

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self._local = threading.local()
        self._connections: list[sqlite3.Connection] = []
        self._lock = threading.Lock()
        # 首次建库时执行迁移
        first = init_db(self.db_path)
        with self._lock:
            self._connections.append(first)
        self._local.conn = first

    @property
    def conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = connect(self.db_path)
            with self._lock:
                self._connections.append(conn)
            self._local.conn = conn
        return conn

    def close_all(self) -> None:
        with self._lock:
            connections = list(self._connections)
            self._connections.clear()
        for conn in connections:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
        self._local = threading.local()


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """立即事务：幂等提交、作业认领等并发敏感操作必须用它。"""
    if conn.in_transaction:
        raise RuntimeError("nested transaction is not supported")
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def backup_database(db_path: Path | str, dest_path: Path | str) -> Path:
    """用 SQLite 一致性备份接口导出数据库（不阻塞读写，不复制 WAL 脏页）。"""
    dest = Path(dest_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        raise FileExistsError(f"backup target already exists: {dest}")
    source = sqlite3.connect(str(db_path))
    try:
        target = sqlite3.connect(str(dest))
        try:
            source.backup(target)
        finally:
            target.close()
    finally:
        source.close()
    return dest


__all__ = [
    "SCHEMA_SQL",
    "SCHEMA_VERSION",
    "Database",
    "backup_database",
    "connect",
    "init_db",
    "transaction",
]
