"""运行、作业、场景、产物、图层、幂等键的统一仓储。

所有方法返回普通 dict（JSON 列已反序列化），由 API 层再映射为冻结契约模型。
"""

from __future__ import annotations

import sqlite3
from typing import Any, Iterable, Sequence

from . import jsonio
from .db import Database, transaction
from .ids import utc_now

_JSON_COLUMNS = {
    "parent_runs",
    "result_paths",
    "error",
    "params",
    "metrics",
    "snapshot",
    "extras",
    "bundle",
    "capabilities",
    "meta",
    "response",
}


def _row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    data = dict(row)
    for key in list(data):
        if key in _JSON_COLUMNS and isinstance(data[key], str):
            try:
                data[key] = jsonio.loads_strict(data[key])
            except Exception:  # noqa: BLE001 - 历史脏数据不应阻断读取
                data[key] = None
    return data


def _dump(value: Any) -> str:
    return jsonio.dumps(value if value is not None else None)


class Repository:
    def __init__(self, connection: sqlite3.Connection | Database) -> None:
        self._database: Database | None = None
        self._conn: sqlite3.Connection | None = None
        if isinstance(connection, Database):
            self._database = connection
        else:
            self._conn = connection

    @property
    def conn(self) -> sqlite3.Connection:
        if self._database is not None:
            return self._database.conn
        assert self._conn is not None
        return self._conn

    def close(self) -> None:
        if self._database is not None:
            self._database.close_all()
        elif self._conn is not None:
            try:
                self._conn.close()
            except Exception:  # noqa: BLE001
                pass

    # ------------------------------------------------------------------ 事务
    def transaction(self):
        return transaction(self.conn)

    # ------------------------------------------------------------------ runs
    def create_run(
        self,
        *,
        run_id: str,
        kind: str,
        status: str,
        input_hash: str,
        created_at: str,
        scenario_id: str | None = None,
        case_id: str | None = None,
        parent_runs: Sequence[str] = (),
        params: Any = None,
        metrics: Any = None,
        decision_kind: str | None = None,
    ) -> dict[str, Any]:
        self.conn.execute(
            """
            INSERT INTO runs(run_id, kind, status, scenario_id, case_id, input_hash,
                            parent_runs, params, metrics, decision_kind, created_at, updated_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                run_id,
                kind,
                status,
                scenario_id,
                case_id,
                input_hash,
                _dump(list(parent_runs)),
                _dump(params if params is not None else {}),
                _dump(metrics if metrics is not None else {}),
                decision_kind,
                created_at,
                created_at,
            ),
        )
        return self.get_run(run_id)  # type: ignore[return-value]

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
        return _row_to_dict(row)

    def list_runs(
        self,
        *,
        kind: str | None = None,
        status: str | None = None,
        scenario_id: str | None = None,
        case_id: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        args: list[Any] = []
        if kind:
            clauses.append("kind=?")
            args.append(kind)
        if status:
            clauses.append("status=?")
            args.append(status)
        if scenario_id:
            clauses.append("scenario_id=?")
            args.append(scenario_id)
        if case_id:
            clauses.append("case_id=?")
            args.append(case_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self.conn.execute(
            f"SELECT * FROM runs {where} ORDER BY created_at DESC, run_id DESC LIMIT ? OFFSET ?",
            (*args, int(limit), int(offset)),
        ).fetchall()
        return [d for d in (_row_to_dict(row) for row in rows) if d is not None]

    def count_runs(
        self,
        *,
        kind: str | None = None,
        status: str | None = None,
        scenario_id: str | None = None,
        case_id: str | None = None,
    ) -> int:
        clauses: list[str] = []
        args: list[Any] = []
        if kind:
            clauses.append("kind=?")
            args.append(kind)
        if status:
            clauses.append("status=?")
            args.append(status)
        if scenario_id:
            clauses.append("scenario_id=?")
            args.append(scenario_id)
        if case_id:
            clauses.append("case_id=?")
            args.append(case_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        row = self.conn.execute(f"SELECT COUNT(*) AS n FROM runs {where}", tuple(args)).fetchone()
        return int(row["n"])

    def update_run(self, run_id: str, **fields: Any) -> None:
        if not fields:
            return
        assignments: list[str] = []
        args: list[Any] = []
        for key, value in fields.items():
            assignments.append(f"{key}=?")
            args.append(_dump(value) if key in _JSON_COLUMNS else value)
        assignments.append("updated_at=?")
        args.append(utc_now())
        args.append(run_id)
        self.conn.execute(f"UPDATE runs SET {', '.join(assignments)} WHERE run_id=?", tuple(args))

    # ------------------------------------------------------------------ jobs
    def create_job(
        self,
        *,
        job_id: str,
        run_id: str,
        kind: str,
        status: str,
        created_at: str,
        progress: float = 0.0,
    ) -> dict[str, Any]:
        self.conn.execute(
            """
            INSERT INTO jobs(job_id, run_id, kind, status, progress, created_at, updated_at)
            VALUES(?,?,?,?,?,?,?)
            """,
            (job_id, run_id, kind, status, float(progress), created_at, created_at),
        )
        return self.get_job(job_id)  # type: ignore[return-value]

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        return _row_to_dict(row)

    def get_job_for_run(self, run_id: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM jobs WHERE run_id=? ORDER BY created_at DESC LIMIT 1", (run_id,)
        ).fetchone()
        return _row_to_dict(row)

    def list_jobs(self, *, status: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        if status:
            rows = self.conn.execute(
                "SELECT * FROM jobs WHERE status=? ORDER BY created_at DESC LIMIT ?",
                (status, int(limit)),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM jobs ORDER BY created_at DESC LIMIT ?", (int(limit),)
            ).fetchall()
        return [d for d in (_row_to_dict(row) for row in rows) if d is not None]

    def claim_job(self, job_id: str, worker_id: str) -> dict[str, Any] | None:
        """定向认领指定作业（仅当仍为 queued 且未请求取消）；不触碰其他排队作业。"""

        with self.transaction():
            row = self.conn.execute(
                "SELECT * FROM jobs WHERE job_id=? AND status='queued' AND cancel_requested=0",
                (job_id,),
            ).fetchone()
            if row is None:
                return None
            now = utc_now()
            self.conn.execute(
                """
                UPDATE jobs SET status='running', claimed_by=?, started_at=?, updated_at=?
                WHERE job_id=? AND status='queued'
                """,
                (worker_id, now, now, job_id),
            )
            self.conn.execute(
                "UPDATE runs SET status='running', updated_at=? WHERE run_id=?",
                (now, row["run_id"]),
            )
            return self.get_job(job_id)

    def claim_next_queued(self, worker_id: str) -> dict[str, Any] | None:
        """单 worker 串行认领：取最早 queued 且未请求取消的作业。"""
        with self.transaction():
            row = self.conn.execute(
                """
                SELECT * FROM jobs
                WHERE status='queued' AND cancel_requested=0
                ORDER BY created_at ASC, job_id ASC LIMIT 1
                """
            ).fetchone()
            if row is None:
                return None
            now = utc_now()
            self.conn.execute(
                """
                UPDATE jobs SET status='running', claimed_by=?, started_at=?, updated_at=?
                WHERE job_id=? AND status='queued'
                """,
                (worker_id, now, now, row["job_id"]),
            )
            self.conn.execute(
                "UPDATE runs SET status='running', updated_at=? WHERE run_id=?",
                (now, row["run_id"]),
            )
            return self.get_job(row["job_id"])

    def cancel_queued_jobs(self) -> list[str]:
        """把已请求取消但仍排队中的作业直接置为 cancelled。"""
        cancelled: list[str] = []
        with self.transaction():
            rows = self.conn.execute(
                "SELECT job_id, run_id FROM jobs WHERE status='queued' AND cancel_requested=1"
            ).fetchall()
            now = utc_now()
            for row in rows:
                self.conn.execute(
                    """
                    UPDATE jobs SET status='cancelled', finished_at=?, updated_at=?,
                                    message='cancelled before start'
                    WHERE job_id=?
                    """,
                    (now, now, row["job_id"]),
                )
                self.conn.execute(
                    "UPDATE runs SET status='cancelled', finished_at=?, updated_at=? WHERE run_id=?",
                    (now, now, row["run_id"]),
                )
                cancelled.append(row["job_id"])
        return cancelled

    def update_job_progress(
        self,
        job_id: str,
        *,
        progress: float | None = None,
        stage: str | None = None,
        message: str | None = None,
        worker_id: str | None = None,
    ) -> bool:
        assignments = ["updated_at=?"]
        args: list[Any] = [utc_now()]
        if progress is not None:
            assignments.append("progress=?")
            args.append(float(progress))
        if stage is not None:
            assignments.append("stage=?")
            args.append(stage)
        if message is not None:
            assignments.append("message=?")
            args.append(message)
        args.append(job_id)
        where = "job_id=?"
        if worker_id is not None:
            where += " AND claimed_by=?"
            args.append(str(worker_id))
        cursor = self.conn.execute(f"UPDATE jobs SET {', '.join(assignments)} WHERE {where}", tuple(args))
        return cursor.rowcount > 0

    def finish_job(
        self,
        job_id: str,
        *,
        status: str,
        error: dict[str, Any] | None = None,
        message: str | None = None,
        result_paths: list[str] | None = None,
        metrics: dict[str, Any] | None = None,
        worker_id: str | None = None,
    ) -> bool:
        """终态写回；给出 ``worker_id`` 时必须匹配当前认领者且作业仍 running，避免旧 worker 覆盖。"""

        now = utc_now()
        with self.transaction():
            job = self.get_job(job_id)
            if job is None:
                return False
            if worker_id is not None:
                if str(job.get("claimed_by") or "") != str(worker_id):
                    return False
                if str(job.get("status")) != "running":
                    return False
            self.conn.execute(
                """
                UPDATE jobs SET status=?, error=?, message=COALESCE(?, message),
                                finished_at=?, updated_at=?
                WHERE job_id=?
                """,
                (status, _dump(error) if error else None, message, now, now, job_id),
            )
            run_fields: dict[str, Any] = {"status": status, "finished_at": now}
            if error is not None:
                run_fields["error"] = error
            if result_paths is not None:
                run_fields["result_paths"] = result_paths
            if metrics is not None:
                run_fields["metrics"] = metrics
            self.update_run(job["run_id"], **run_fields)
        return True

    def request_cancel(self, job_id: str) -> dict[str, Any] | None:
        with self.transaction():
            job = self.get_job(job_id)
            if job is None:
                return None
            if job["status"] in ("queued", "running"):
                self.conn.execute(
                    "UPDATE jobs SET cancel_requested=1, updated_at=? WHERE job_id=?",
                    (utc_now(), job_id),
                )
                if job["status"] == "queued":
                    now = utc_now()
                    self.conn.execute(
                        """
                        UPDATE jobs SET status='cancelled', finished_at=?, message='cancelled before start',
                                        updated_at=? WHERE job_id=?
                        """,
                        (now, now, job_id),
                    )
                    self.conn.execute(
                        "UPDATE runs SET status='cancelled', finished_at=?, updated_at=? WHERE run_id=?",
                        (now, now, job["run_id"]),
                    )
            return self.get_job(job_id)

    def mark_running_interrupted(
        self, reason: str, *, keep_claimed_by: Iterable[str] = ()
    ) -> list[str]:
        """启动恢复：遗留 running 作业标记 interrupted，允许该阶段重跑。

        ``keep_claimed_by`` 指定仍有有效执行者（存活且租约新鲜）的 worker_id；
        其认领的 running 作业保持不动，避免把仍在执行的任务一律中断。
        """

        keep = {str(item) for item in keep_claimed_by}
        interrupted: list[str] = []
        with self.transaction():
            rows = self.conn.execute(
                "SELECT job_id, run_id, claimed_by FROM jobs WHERE status='running'"
            ).fetchall()
            now = utc_now()
            error = {
                "code": "JOB_INTERRUPTED",
                "message": reason,
                "details": {"recovery": "resubmit with a new client_request_id to re-run this stage"},
                "retryable": True,
            }
            for row in rows:
                if str(row["claimed_by"] or "") in keep:
                    continue
                self.conn.execute(
                    """
                    UPDATE jobs SET status='interrupted', error=?, finished_at=?, updated_at=?,
                                    message='interrupted by restart'
                    WHERE job_id=?
                    """,
                    (_dump(error), now, now, row["job_id"]),
                )
                self.conn.execute(
                    """
                    UPDATE runs SET status='interrupted', error=?, finished_at=?, updated_at=?
                    WHERE run_id=?
                    """,
                    (_dump(error), now, now, row["run_id"]),
                )
                interrupted.append(row["job_id"])
        return interrupted

    # ------------------------------------------------------------- scenarios
    def create_scenario(
        self,
        *,
        scenario_id: str,
        case_id: str,
        config_hash: str,
        snapshot: Any,
        extras: Any,
        created_at: str,
    ) -> dict[str, Any]:
        self.conn.execute(
            """
            INSERT INTO scenarios(scenario_id, case_id, config_hash, snapshot, extras, created_at)
            VALUES(?,?,?,?,?,?)
            """,
            (scenario_id, case_id, config_hash, _dump(snapshot), _dump(extras), created_at),
        )
        return self.get_scenario(scenario_id)  # type: ignore[return-value]

    def get_scenario(self, scenario_id: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM scenarios WHERE scenario_id=?", (scenario_id,)
        ).fetchone()
        return _row_to_dict(row)

    def list_scenarios(self, *, case_id: str | None = None, limit: int = 50, offset: int = 0) -> list[dict[str, Any]]:
        if case_id:
            rows = self.conn.execute(
                "SELECT * FROM scenarios WHERE case_id=? ORDER BY created_at DESC LIMIT ? OFFSET ?",
                (case_id, int(limit), int(offset)),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM scenarios ORDER BY created_at DESC LIMIT ? OFFSET ?",
                (int(limit), int(offset)),
            ).fetchall()
        return [d for d in (_row_to_dict(row) for row in rows) if d is not None]

    def count_scenarios(self, *, case_id: str | None = None) -> int:
        if case_id:
            row = self.conn.execute(
                "SELECT COUNT(*) AS n FROM scenarios WHERE case_id=?", (case_id,)
            ).fetchone()
        else:
            row = self.conn.execute("SELECT COUNT(*) AS n FROM scenarios").fetchone()
        return int(row["n"])

    # ----------------------------------------------------------------- cases
    def upsert_case(
        self,
        *,
        case_id: str,
        case_type: str,
        bundle_hash: str,
        capabilities: Sequence[str],
        bundle: Any,
        case_dir: str | None,
    ) -> None:
        now = utc_now()
        self.conn.execute(
            """
            INSERT INTO cases(case_id, case_type, bundle_hash, capabilities, bundle, case_dir,
                              created_at, updated_at)
            VALUES(?,?,?,?,?,?,?,?)
            ON CONFLICT(case_id) DO UPDATE SET
                case_type=excluded.case_type,
                bundle_hash=excluded.bundle_hash,
                capabilities=excluded.capabilities,
                bundle=excluded.bundle,
                case_dir=excluded.case_dir,
                updated_at=excluded.updated_at
            """,
            (
                case_id,
                case_type,
                bundle_hash,
                _dump(list(capabilities)),
                _dump(bundle),
                case_dir,
                now,
                now,
            ),
        )

    def get_case(self, case_id: str) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM cases WHERE case_id=?", (case_id,)).fetchone()
        return _row_to_dict(row)

    def list_cases(self) -> list[dict[str, Any]]:
        rows = self.conn.execute("SELECT * FROM cases ORDER BY case_id ASC").fetchall()
        return [d for d in (_row_to_dict(row) for row in rows) if d is not None]

    # ---------------------------------------------------------------- layers
    def upsert_layer(
        self,
        *,
        case_id: str,
        layer: str,
        rel_path: str,
        bytes_: int,
        sha256: str,
        media_type: str,
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO layers(case_id, layer, rel_path, bytes, sha256, media_type, created_at)
            VALUES(?,?,?,?,?,?,?)
            ON CONFLICT(case_id, layer) DO UPDATE SET
                rel_path=excluded.rel_path,
                bytes=excluded.bytes,
                sha256=excluded.sha256,
                media_type=excluded.media_type,
                created_at=excluded.created_at
            """,
            (case_id, layer, rel_path, int(bytes_), sha256, media_type, utc_now()),
        )

    def get_layer(self, case_id: str, layer: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM layers WHERE case_id=? AND layer=?", (case_id, layer)
        ).fetchone()
        return _row_to_dict(row)

    def list_layers(self, case_id: str) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM layers WHERE case_id=? ORDER BY layer ASC", (case_id,)
        ).fetchall()
        return [d for d in (_row_to_dict(row) for row in rows) if d is not None]

    # ------------------------------------------------------------- artifacts
    def register_artifact(
        self,
        *,
        artifact_id: str,
        filename: str,
        rel_path: str,
        bytes_: int,
        sha256: str,
        media_type: str,
        run_id: str | None = None,
        export_id: str | None = None,
    ) -> dict[str, Any]:
        self.conn.execute(
            """
            INSERT INTO artifacts(artifact_id, run_id, export_id, filename, rel_path, bytes,
                                  sha256, media_type, created_at)
            VALUES(?,?,?,?,?,?,?,?,?)
            """,
            (
                artifact_id,
                run_id,
                export_id,
                filename,
                rel_path,
                int(bytes_),
                sha256,
                media_type,
                utc_now(),
            ),
        )
        return self.get_artifact(artifact_id)  # type: ignore[return-value]

    def get_artifact(self, artifact_id: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM artifacts WHERE artifact_id=?", (artifact_id,)
        ).fetchone()
        return _row_to_dict(row)

    def list_artifacts(self, *, run_id: str | None = None, export_id: str | None = None) -> list[dict[str, Any]]:
        if run_id:
            rows = self.conn.execute(
                "SELECT * FROM artifacts WHERE run_id=? ORDER BY filename ASC", (run_id,)
            ).fetchall()
        elif export_id:
            rows = self.conn.execute(
                "SELECT * FROM artifacts WHERE export_id=? ORDER BY filename ASC", (export_id,)
            ).fetchall()
        else:
            rows = self.conn.execute("SELECT * FROM artifacts ORDER BY created_at DESC LIMIT 200").fetchall()
        return [d for d in (_row_to_dict(row) for row in rows) if d is not None]

    # -------------------------------------------------------------- entities
    def put_entity(
        self,
        *,
        object_type: str,
        object_id: str,
        run_id: str,
        rel_path: str,
        meta: Any = None,
        scenario_id: str | None = None,
    ) -> None:
        """登记对象指针并记录使用关系（D8）。

        - ``entities`` 是不可变的首次指针：同对象后续登记不再静默改指到新运行；
          内容 hash 相同（同一 object_id）复用旧指针，不同 hash 同 ID 属异常数据，
          同样保留原值，只在 ``entity_usages`` 记录本次使用。
        - 每次登记（含首次）都写一条 ``entity_usages``；未显式给出 ``scenario_id``
          时从 run 行补全，供跨场景复用/一致性检查。
        """
        meta_payload = meta or {}
        now = utc_now()
        resolved_scenario = scenario_id
        if resolved_scenario is None:
            run_row = self.conn.execute(
                "SELECT scenario_id FROM runs WHERE run_id=?", (run_id,)
            ).fetchone()
            if run_row is not None:
                resolved_scenario = run_row["scenario_id"]

        def _apply() -> None:
            self.conn.execute(
                """
                INSERT INTO entities(object_type, object_id, run_id, rel_path, meta, created_at)
                VALUES(?,?,?,?,?,?)
                ON CONFLICT(object_type, object_id) DO NOTHING
                """,
                (object_type, object_id, run_id, rel_path, _dump(meta_payload), now),
            )
            self.conn.execute(
                """
                INSERT INTO entity_usages(object_type, object_id, run_id, scenario_id, created_at, meta)
                VALUES(?,?,?,?,?,?)
                ON CONFLICT(object_type, object_id, run_id) DO UPDATE SET
                    scenario_id=excluded.scenario_id,
                    meta=excluded.meta
                """,
                (
                    object_type,
                    object_id,
                    run_id,
                    resolved_scenario,
                    now,
                    _dump(meta_payload),
                ),
            )

        if self.conn.in_transaction:
            _apply()
        else:
            with self.transaction():
                _apply()

    def get_entity(self, object_type: str, object_id: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM entities WHERE object_type=? AND object_id=?", (object_type, object_id)
        ).fetchone()
        return _row_to_dict(row)

    def list_entity_usages(self, object_type: str, object_id: str) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            """
            SELECT * FROM entity_usages
            WHERE object_type=? AND object_id=?
            ORDER BY created_at ASC, run_id ASC
            """,
            (object_type, object_id),
        ).fetchall()
        return [d for d in (_row_to_dict(row) for row in rows) if d is not None]

    # ------------------------------------------------------------ idempotency
    def idempotency_get(self, scope: str, client_request_id: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM idempotency WHERE scope=? AND client_request_id=?",
            (scope, client_request_id),
        ).fetchone()
        return _row_to_dict(row)

    def idempotency_put(
        self,
        *,
        scope: str,
        client_request_id: str,
        digest: str,
        status_code: int,
        response: Any,
        job_id: str | None = None,
        run_id: str | None = None,
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO idempotency(scope, client_request_id, digest, status_code, response,
                                    job_id, run_id, created_at)
            VALUES(?,?,?,?,?,?,?,?)
            """,
            (
                scope,
                client_request_id,
                digest,
                int(status_code),
                _dump(response),
                job_id,
                run_id,
                utc_now(),
            ),
        )

    def idempotency_update(
        self,
        scope: str,
        client_request_id: str,
        *,
        status_code: int,
        response: Any,
        job_id: str | None = None,
        run_id: str | None = None,
    ) -> None:
        self.conn.execute(
            """
            UPDATE idempotency SET status_code=?, response=?, job_id=COALESCE(?, job_id),
                                   run_id=COALESCE(?, run_id)
            WHERE scope=? AND client_request_id=?
            """,
            (
                int(status_code),
                _dump(response),
                job_id,
                run_id,
                scope,
                client_request_id,
            ),
        )

    def idempotency_delete(self, scope: str, client_request_id: str) -> None:
        self.conn.execute(
            "DELETE FROM idempotency WHERE scope=? AND client_request_id=?",
            (scope, client_request_id),
        )

    # --------------------------------------------------------------- runtime
    def runtime_set(self, key: str, value: Any) -> None:
        self.conn.execute(
            """
            INSERT INTO runtime(key, value, updated_at) VALUES(?,?,?)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
            """,
            (key, _dump(value), utc_now()),
        )

    def runtime_get(self, key: str) -> Any:
        row = self.conn.execute("SELECT value FROM runtime WHERE key=?", (key,)).fetchone()
        if row is None:
            return None
        return jsonio.loads_strict(row["value"])

    def runtime_delete(self, key: str) -> None:
        self.conn.execute("DELETE FROM runtime WHERE key=?", (key,))

    # ------------------------------------------------------------- utilities
    def table_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for table in ("runs", "jobs", "scenarios", "artifacts", "cases", "layers", "entities", "entity_usages"):
            row = self.conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()
            counts[table] = int(row["n"])
        return counts

    def iter_run_ids(self) -> Iterable[str]:
        for row in self.conn.execute("SELECT run_id FROM runs ORDER BY created_at ASC"):
            yield row["run_id"]


__all__ = ["Repository"]
