"""``StorageService.create_app()``：/api/v1 精简接口（03 契约第8节）。

要点：
- 其他模块的服务一律惰性解析；缺失时返回 UNSUPPORTED_CAPABILITY（501），绝不 500。
- 所有 POST 用 ``client_request_id`` + 输入摘要做幂等键；同 id 不同参数 409。
- 运行目录不可覆盖；启动时把遗留 running 作业标记 interrupted。
- 图层与产物只能按登记 id 下载；不接受任意 URL 或绝对路径。
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit

from fastapi import FastAPI, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from lowair import __version__
from lowair.jobs import registry, services
from lowair.jobs.handlers import (
    DECISION_SERVICES,
    EXPERIMENTS,
    REQUIRED_SERVICES,
    require_capability,
    require_services,
    resolve_case,
    resolve_network_run,
    resolve_scenario,
    resolve_solution,
    resolve_task_set,
)
from lowair.jobs.supervisor import WorkerSupervisor
from lowair.jobs.worker import LEASE_KEY, lease_is_live
from lowair.schemas import (
    SCHEMA_VERSION,
    Capability,
    CaseBundle,
    DecisionKind,
    ErrorCode,
    Event,
    JobStatus,
    LowairError,
    Run,
    RunKind,
    Scenario,
    SourceManifest,
)
from lowair.schemas.api import (
    ArtifactResponse,
    BenchmarkRunRequest,
    CaseSummary,
    DecisionRunRequest,
    ErrorResponse,
    ExportRequest,
    ExperimentRunRequest,
    HealthResponse,
    JobResponse,
    LayerSummary,
    NetworkRunRequest,
    PrepareRunRequest,
    RunSummary,
    ScenarioCreateRequest,
    SimulationRunRequest,
    SitingRunRequest,
    TaskSetRequest,
)
from lowair.storage import jsonio
from lowair.storage.hashing_bridge import file_sha256, stable_hash
from lowair.storage.ids import new_id, new_opaque_id, utc_now
from lowair.display import (
    RENDER_VERSION as DISPLAY_RENDER_VERSION,
    is_safe_tile_id as is_safe_display_tile_id,
    load_manifest as load_display_manifest,
    tile_path as display_tile_path,
)
from lowair.storage.layers import resolve_layer
from lowair.storage.paths import PathViolation, is_safe_id, is_safe_name
from lowair.storage.repository import Repository
from lowair.storage.settings import Settings

from .errors import error_body, error_response, install_error_handlers
from .models import (
    EventPage,
    ExportResponse,
    RunDetail,
    RunListResponse,
    ScenarioCreateResponse,
    ScenarioDetail,
    ScenarioListResponse,
    ScenarioSummary,
)
from .scenarios import create_scenario
from .security import CSP, MAX_BODY_BYTES, SECURITY_HEADERS, install_security

API_PREFIX = "/api/v1"
ERROR_RESPONSES: dict[int | str, dict[str, Any]] = {
    403: {"model": ErrorResponse},
    404: {"model": ErrorResponse},
    409: {"model": ErrorResponse},
    422: {"model": ErrorResponse},
    501: {"model": ErrorResponse},
}

FRONTEND_MISSING_HTML = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>前端产物缺失</title>
<style>body{font-family:system-ui,Segoe UI,Microsoft YaHei,sans-serif;margin:40px;line-height:1.6}
code{background:#f3f4f6;padding:2px 6px}</style></head><body>
<h1>前端产物缺失</h1>
<p>后端已启动，但未找到 <code>frontend/dist/index.html</code>，因此无法提供界面。</p>
<p>接口仍可用：<code>/api/v1/health</code>、<code>/api/v1/docs</code>。</p>
<p>构建方式：在 <code>frontend/</code> 目录执行 <code>npm run build</code> 后刷新本页；
或设置环境变量 <code>LOWAIR_FRONTEND_DIST</code> 指向已构建目录。</p>
</body></html>
"""


@dataclass
class AppState:
    settings: Settings
    paths: Any
    conn: Any
    repo: Repository
    supervisor: WorkerSupervisor


# --------------------------------------------------------------------- 工具
def _state(request: Request) -> AppState:
    return request.app.state.lowair


def _require_id(value: str, what: str) -> str:
    if not is_safe_id(value):
        raise LowairError(
            ErrorCode.NOT_FOUND, f"{what} not found", {what: str(value)[:64]}, retryable=False
        )
    return value


def _job_response(job: dict[str, Any]) -> JobResponse:
    return JobResponse(
        job_id=str(job["job_id"]),
        run_id=str(job["run_id"]),
        kind=RunKind(str(job["kind"])),
        status=JobStatus(str(job["status"])),
        progress=float(job.get("progress") or 0.0),
        error=job.get("error"),
        created_at=str(job["created_at"]),
        finished_at=job.get("finished_at"),
    )


def _run_summary(row: dict[str, Any]) -> RunSummary:
    decision_kind = row.get("decision_kind")
    return RunSummary(
        run_id=str(row["run_id"]),
        kind=RunKind(str(row["kind"])),
        status=JobStatus(str(row["status"])),
        scenario_id=row.get("scenario_id"),
        case_id=row.get("case_id"),
        decision_kind=DecisionKind(str(decision_kind)) if decision_kind else None,
        parent_runs=[str(item) for item in (row.get("parent_runs") or [])],
        created_at=str(row["created_at"]),
        finished_at=row.get("finished_at"),
    )


def _run_model(row: dict[str, Any]) -> Run:
    decision_kind = row.get("decision_kind")
    return Run(
        run_id=str(row["run_id"]),
        kind=RunKind(str(row["kind"])),
        scenario_id=row.get("scenario_id"),
        input_hash=str(row["input_hash"]),
        parent_runs=[str(item) for item in (row.get("parent_runs") or [])],
        status=JobStatus(str(row["status"])),
        result_paths=[str(item) for item in (row.get("result_paths") or [])],
        error=row.get("error"),
        created_at=str(row["created_at"]),
        finished_at=row.get("finished_at"),
        decision_kind=DecisionKind(str(decision_kind)) if decision_kind else None,
    )


def _artifact_response(row: dict[str, Any]) -> ArtifactResponse:
    return ArtifactResponse(
        artifact_id=str(row["artifact_id"]),
        filename=str(row["filename"]),
        bytes=int(row["bytes"]),
        sha256=str(row["sha256"]),
    )


def _case_summary_from_bundle(bundle: CaseBundle, data_identity: str) -> CaseSummary:
    return CaseSummary(
        case_id=bundle.case_id,
        case_type=str(bundle.case_type),
        schema_version=bundle.schema_version,
        capabilities=[str(item) for item in bundle.capabilities],
        quality_summary=bundle.quality_summary,
        bundle_hash=bundle.bundle_hash,
        data_identity=data_identity,
    )


def _list_case_summaries(state: AppState) -> list[CaseSummary]:
    try:
        items = services.invoke("list_cases")
    except LowairError:
        registered: list[CaseSummary] = []
        for record in state.repo.list_cases():
            try:
                bundle = CaseBundle.model_validate(record["bundle"])
            except Exception:  # noqa: BLE001
                continue
            registered.append(
                _case_summary_from_bundle(bundle, f"registered_snapshot:{bundle.bundle_hash[:12]}")
            )
        if not registered:
            raise
        return registered
    summaries: list[CaseSummary] = []
    for item in items or []:
        if isinstance(item, CaseSummary):
            summaries.append(item)
        else:
            summaries.append(CaseSummary.model_validate(item))
    return summaries


def _validate_prepare(request: PrepareRunRequest) -> None:
    if not is_safe_id(request.case_id):
        raise LowairError(
            ErrorCode.VALIDATION_ERROR, "invalid case_id", {"case_id": str(request.case_id)[:64]}
        )
    if not 1 <= request.max_pages <= 10000:
        raise LowairError(
            ErrorCode.VALIDATION_ERROR, "max_pages must be between 1 and 10000", {"max_pages": request.max_pages}
        )
    if not 1 <= request.max_bytes <= 2 * 1024 * 1024 * 1024:
        raise LowairError(
            ErrorCode.VALIDATION_ERROR, "max_bytes out of range", {"max_bytes": request.max_bytes}
        )
    if request.proxy is not None:
        parsed = urlsplit(request.proxy)
        if parsed.scheme not in {"http", "https", "socks5", "socks5h"} or not parsed.hostname:
            raise LowairError(
                ErrorCode.VALIDATION_ERROR,
                "proxy must be an explicit http(s)/socks proxy URL",
                {"scheme": parsed.scheme},
            )


def _precheck_services(kind: RunKind, methods: tuple[str, ...] | None = None) -> None:
    """提交前确认计算模块可用；模块缺失直接返回 UNSUPPORTED_CAPABILITY。

    只对默认处理器生效：测试或扩展注册的替身处理器不做此检查。
    """
    if not registry.is_default(kind):
        return
    require_services(list(methods or REQUIRED_SERVICES.get(kind.value, ())))


#: 本进程内仍在执行的慢操作占位：{(scope, client_request_id): owner_token}
_ACTIVE_CLAIMS: dict[tuple[str, str], str] = {}
CLAIM_LEASE_S = 900.0


def _claim_owner_info(token: Any) -> tuple[int | None, int | None, str | None]:
    """解析占位所有者令牌。

    - 新格式：``claim:<pid>:<creation_time|0>:<uuid>``；
    - 旧格式（R05 首版）：``claim:<pid>:<uuid>``，无创建时间（仅能按 pid 存活 + 租约判断）。
    """

    if not isinstance(token, str) or not token.startswith("claim:"):
        return None, None, None
    parts = token.split(":")
    if len(parts) < 3:
        return None, None, None
    try:
        pid = int(parts[1])
    except ValueError:
        return None, None, None
    creation: int | None = None
    if len(parts) >= 4:
        try:
            parsed = int(parts[2])
        except ValueError:
            parsed = None
        if parsed is not None and parsed > 0:
            creation = parsed
    return pid, creation, parts[-1]


def _claim_owner_pid(token: Any) -> int | None:
    return _claim_owner_info(token)[0]


def _claim_owner_alive(token: Any) -> bool:
    """占位所有者（其他进程）是否仍存活；同进程由 _ACTIVE_CLAIMS 判定。"""

    pid, creation, _ = _claim_owner_info(token)
    if pid is None:
        return False
    if pid == os.getpid():
        return False
    try:
        from lowair.jobs import processes

        return bool(processes.is_alive(pid, creation))
    except Exception:  # noqa: BLE001 - 无法确认时保守视为仍占用
        return True


def _claim_token() -> str:
    pid = os.getpid()
    try:
        from lowair.jobs import processes

        creation = processes.process_creation_time(pid)
    except Exception:  # noqa: BLE001
        creation = None
    return f"claim:{pid}:{creation if creation is not None else 0}:{new_opaque_id('c')}"


def _claim_lease_expired(placeholder: dict[str, Any], *, now: float | None = None) -> bool:
    claimed_at = placeholder.get("claimed_at")
    lease_s = placeholder.get("lease_s", CLAIM_LEASE_S)
    if not isinstance(claimed_at, (int, float)) or isinstance(claimed_at, bool):
        return False
    if not isinstance(lease_s, (int, float)) or isinstance(lease_s, bool) or lease_s <= 0:
        return False
    current = time.time() if now is None else float(now)
    return (current - float(claimed_at)) > float(lease_s)


def _completion_valid(state: AppState, scope: str, existing: dict[str, Any]) -> bool:
    """完成对象核对：只有结果对象真实存在且与幂等响应一致时才复用，避免返回半成品。"""

    response = existing.get("response")
    if not isinstance(response, dict) or int(existing.get("status_code") or 0) == 0:
        return False
    if scope == "scenarios":
        scenario_id = response.get("scenario_id")
        if not isinstance(scenario_id, str) or not is_safe_id(scenario_id):
            return False
        row = state.repo.get_scenario(scenario_id)
        if row is None:
            return False
        if response.get("case_id") is not None and str(row.get("case_id")) != str(response.get("case_id")):
            return False
        if response.get("config_hash") is not None and str(row.get("config_hash")) != str(
            response.get("config_hash")
        ):
            return False
        try:
            directory = state.paths.scenario_dir(scenario_id)
        except PathViolation:
            return False
        for name in ("scenario.json", "candidates.json", "receivers.json", "cells.json"):
            if not (directory / name).is_file():
                return False
        try:
            snapshot = jsonio.read_json(directory / "scenario.json")
        except Exception:  # noqa: BLE001
            return False
        if not isinstance(snapshot, dict):
            return False
        if str(snapshot.get("scenario_id")) != scenario_id:
            return False
        if response.get("config_hash") is not None and str(snapshot.get("config_hash")) != str(
            response.get("config_hash")
        ):
            return False
        return True
    if scope == "exports":
        export_id = response.get("export_id")
        filename = response.get("filename")
        if not isinstance(export_id, str) or not is_safe_id(export_id):
            return False
        if not isinstance(filename, str) or not filename or not is_safe_id(filename):
            return False
        try:
            directory = state.paths.export_dir(export_id)
        except PathViolation:
            return False
        zip_path = directory / filename
        export_json = directory / "export.json"
        if not zip_path.is_file() or not export_json.is_file():
            return False
        try:
            stored = jsonio.read_json(export_json)
        except Exception:  # noqa: BLE001
            return False
        if not isinstance(stored, dict) or str(stored.get("export_id")) != export_id:
            return False
        expected_sha = response.get("sha256")
        if expected_sha is not None:
            if str(stored.get("sha256")) != str(expected_sha):
                return False
            try:
                if file_sha256(zip_path) != str(expected_sha):
                    return False
            except OSError:
                return False
        artifact_id = response.get("artifact_id")
        if isinstance(artifact_id, str):
            record = state.repo.get_artifact(artifact_id)
            if record is None:
                return False
            if expected_sha is not None and str(record.get("sha256")) != str(expected_sha):
                return False
            if isinstance(response.get("bytes"), int) and int(record.get("bytes") or -1) != int(
                response["bytes"]
            ):
                return False
        return True
    return True


def _release_claim(scope: str, client_request_id: str) -> None:
    _ACTIVE_CLAIMS.pop((scope, client_request_id), None)


def _claim(state: AppState, scope: str, client_request_id: str, digest: str) -> JSONResponse | None:
    """慢操作（场景冻结、导出）的幂等：先占位再执行，避免长时间持有写事务。

    返回 None 表示本次请求获得执行权；否则返回重放响应或抛 409。
    占位记录携带所有者令牌（``response.owner = claim:<pid>:<creation_time>:<uuid>``）、
    ``claimed_at`` 与 ``lease_s``：只有仍在执行的活跃所有者、存活且创建时间吻合的其他进程
    持有者（或未过期旧格式租约）才返回 409；进程异常退出 / 无所有者 / 过期残留占位会被
    安全接管并重试。完成后的响应必须通过结果对象核对（存在且摘要一致）才复用。
    """

    key = (scope, client_request_id)
    token = _claim_token()
    placeholder = {
        "status": "in_progress",
        "owner": token,
        "claimed_at": time.time(),
        "lease_s": CLAIM_LEASE_S,
    }
    with state.repo.transaction():
        existing = state.repo.idempotency_get(scope, client_request_id)
        if existing is None:
            state.repo.idempotency_put(
                scope=scope,
                client_request_id=client_request_id,
                digest=digest,
                status_code=0,
                response=placeholder,
            )
            _ACTIVE_CLAIMS[key] = token
            return None
        if existing["digest"] != digest:
            raise LowairError(
                ErrorCode.CONFLICT,
                "client_request_id already used with different parameters",
                {"scope": scope, "client_request_id": client_request_id},
                retryable=False,
            )
        if int(existing["status_code"]) != 0:
            if _completion_valid(state, scope, existing):
                _ACTIVE_CLAIMS.pop(key, None)
                return JSONResponse(status_code=int(existing["status_code"]), content=existing["response"])
            # 结果对象缺失/不一致（半成品或已损坏）：不返回旧响应，清理后重新执行。
            state.repo.idempotency_delete(scope, client_request_id)
            state.repo.idempotency_put(
                scope=scope,
                client_request_id=client_request_id,
                digest=digest,
                status_code=0,
                response=placeholder,
            )
            _ACTIVE_CLAIMS[key] = token
            return None
        placeholder_response = existing.get("response") if isinstance(existing.get("response"), dict) else {}
        owner = placeholder_response.get("owner") if isinstance(placeholder_response, dict) else None
        if isinstance(owner, str) and _ACTIVE_CLAIMS.get(key) == owner:
            raise LowairError(
                ErrorCode.CONFLICT,
                "a request with the same client_request_id is still running",
                {"scope": scope, "client_request_id": client_request_id, "reason": "in_progress"},
                retryable=True,
            )
        if _claim_owner_alive(owner):
            _, creation, _ = _claim_owner_info(owner)
            legacy_without_creation = creation is None
            if not (legacy_without_creation and _claim_lease_expired(placeholder_response)):
                raise LowairError(
                    ErrorCode.CONFLICT,
                    "a request with the same client_request_id is still running",
                    {
                        "scope": scope,
                        "client_request_id": client_request_id,
                        "reason": "in_progress",
                        "owner_pid": _claim_owner_pid(owner),
                    },
                    retryable=True,
                )
        # 残留占位（所有者进程已退出、租约过期、同进程已无活跃记录或旧版本无所有者）：接管执行权
        state.repo.idempotency_update(
            scope,
            client_request_id,
            status_code=0,
            response={
                **placeholder,
                "recovered_from": owner,
            },
        )
        _ACTIVE_CLAIMS[key] = token
        return None


def _submit(
    state: AppState,
    *,
    scope: str,
    kind: RunKind,
    request_model: Any,
    parent_runs: tuple[str, ...] = (),
    scenario_id: str | None = None,
    case_id: str | None = None,
    decision_kind: str | None = None,
) -> JSONResponse:
    payload = request_model.model_dump(mode="json")
    client_request_id = str(payload["client_request_id"])
    # 幂等摘要不含 client_request_id 本身；落库参数保留完整请求（处理器会重新校验）
    digest_payload = {key: value for key, value in payload.items() if key != "client_request_id"}
    digest = stable_hash(scope, digest_payload)
    input_hash = stable_hash(kind.value, digest_payload, list(parent_runs), scenario_id, case_id)

    run_id = new_id(kind.value)
    job_id = new_opaque_id("job")
    created_at = utc_now()
    try:
        with state.repo.transaction():
            existing = state.repo.idempotency_get(scope, client_request_id)
            if existing is not None:
                if existing["digest"] != digest:
                    raise LowairError(
                        ErrorCode.CONFLICT,
                        "client_request_id already used with different parameters",
                        {"scope": scope, "client_request_id": client_request_id},
                        retryable=False,
                    )
                if existing.get("job_id"):
                    job = state.repo.get_job(str(existing["job_id"]))
                    if job is not None:
                        return JSONResponse(
                            status_code=int(existing["status_code"]),
                            content=_job_response(job).model_dump(mode="json"),
                        )
                return JSONResponse(
                    status_code=int(existing["status_code"]), content=existing["response"]
                )

            run_dir = state.paths.run_dir(run_id, create=True)
            input_path = run_dir / "input.json"
            jsonio.write_json_exclusive(
                input_path,
                {
                    "run_id": run_id,
                    "job_id": job_id,
                    "kind": kind.value,
                    "input_hash": input_hash,
                    "created_at": created_at,
                    "scenario_id": scenario_id,
                    "case_id": case_id,
                    "parent_runs": list(parent_runs),
                    "decision_kind": decision_kind,
                    "params": payload,
                },
            )
            state.repo.register_artifact(
                artifact_id=new_opaque_id("art"),
                filename=input_path.name,
                rel_path=state.paths.relative(input_path),
                bytes_=input_path.stat().st_size,
                sha256=file_sha256(input_path),
                media_type="application/json",
                run_id=run_id,
            )
            state.repo.create_run(
                run_id=run_id,
                kind=kind.value,
                status=JobStatus.QUEUED.value,
                input_hash=input_hash,
                created_at=created_at,
                scenario_id=scenario_id,
                case_id=case_id,
                parent_runs=parent_runs,
                params=payload,
                decision_kind=decision_kind,
            )
            job = state.repo.create_job(
                job_id=job_id,
                run_id=run_id,
                kind=kind.value,
                status=JobStatus.QUEUED.value,
                created_at=created_at,
            )
            response = _job_response(job)
            state.repo.idempotency_put(
                scope=scope,
                client_request_id=client_request_id,
                digest=digest,
                status_code=202,
                response=response.model_dump(mode="json"),
                job_id=job_id,
                run_id=run_id,
            )
    except sqlite3.IntegrityError as exc:  # pragma: no cover - 并发同 id 的兜底
        raise LowairError(
            ErrorCode.CONFLICT,
            "concurrent submit with the same client_request_id",
            {"scope": scope, "client_request_id": client_request_id},
            retryable=True,
        ) from exc

    state.supervisor.ensure_started()
    return JSONResponse(status_code=202, content=response.model_dump(mode="json"))


class _RequestBodyLimitMiddleware:
    """实际接收字节有界校验（不只信 Content-Length）：先按上限读入请求体再回放给应用。

    超过上限立即返回 413 VALIDATION_ERROR(``body_too_large``)，阈值与 SecurityMiddleware 一致。
    只处理本地 JSON 小请求；不改变正常请求（含携带 weather 的 scenario 创建）的行为。
    """

    def __init__(self, app: Any, *, max_body_bytes: int = MAX_BODY_BYTES) -> None:
        self.app = app
        self.max_body_bytes = int(max_body_bytes)

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        chunks: list[bytes] = []
        total = 0
        while True:
            message = await receive()
            if message.get("type") != "http.request":
                return
            body = message.get("body") or b""
            total += len(body)
            if total > self.max_body_bytes:
                await self._reject(send, scope)
                return
            chunks.append(body)
            if not message.get("more_body", False):
                break
        payload = b"".join(chunks)
        delivered = False

        async def replay_receive() -> dict[str, Any]:
            nonlocal delivered
            if not delivered:
                delivered = True
                return {"type": "http.request", "body": payload, "more_body": False}
            return await receive()

        await self.app(scope, replay_receive, send)

    async def _reject(self, send: Any, scope: Any) -> None:
        body = json.dumps(
            error_body("VALIDATION_ERROR", "request body too large", {"reason": "body_too_large"}, False),
            ensure_ascii=False,
        ).encode("utf-8")
        headers: list[tuple[bytes, bytes]] = [
            (b"content-type", b"application/json; charset=utf-8"),
            (b"content-length", str(len(body)).encode("latin-1")),
            (b"cache-control", b"no-store"),
        ]
        for key, value in SECURITY_HEADERS.items():
            headers.append((key.encode("latin-1"), value.encode("latin-1")))
        headers.append((b"content-security-policy", CSP.encode("latin-1")))
        await send({"type": "http.response.start", "status": 413, "headers": headers})
        await send({"type": "http.response.body", "body": body})


# ------------------------------------------------------------------- 应用
def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    paths = settings.paths.ensure()
    from lowair.storage import Database

    database = Database(paths.db_path)
    repo = Repository(database)
    # 重启恢复：只有认领者的 worker 租约仍有效（进程存活+创建时间吻合+心跳未过期）时才保留 running；
    # 不能让 API 重启把仍在独立计算进程中执行的任务一律标记 interrupted。
    lease = repo.runtime_get(LEASE_KEY)
    keep_owners = {str(lease["worker_id"])} if lease_is_live(lease) else set()
    interrupted = repo.mark_running_interrupted(
        "backend restarted; re-submit to re-run this stage", keep_claimed_by=keep_owners
    )
    supervisor = WorkerSupervisor(settings)
    state = AppState(
        settings=settings, paths=paths, conn=database, repo=repo, supervisor=supervisor
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.lowair.supervisor.start()
        try:
            yield
        finally:
            app.state.lowair.supervisor.stop()
            try:
                app.state.lowair.repo.close()
            except Exception:  # noqa: BLE001
                pass

    app = FastAPI(
        title="低空物流网络规划实验室",
        version=__version__,
        description="Delft 真实三维屋顶选址、风险感知航线、一天任务仿真与韧性决策（本地单机）。",
        lifespan=lifespan,
    )
    app.state.lowair = state
    app.state.interrupted_jobs = interrupted
    install_error_handlers(app)
    # 先加实际字节上限（内层），再由 SecurityMiddleware（外层）做 Host/Origin/Content-Length 检查。
    app.add_middleware(_RequestBodyLimitMiddleware, max_body_bytes=MAX_BODY_BYTES)
    install_security(
        app,
        allowed_hosts=settings.allowed_hosts,
        allowed_origins=settings.allowed_origins,
    )

    _register_routes(app)
    _mount_frontend(app, settings)
    _validate_route_annotations(app)
    return app


def _validate_route_annotations(app: FastAPI) -> None:
    """启动即失败：路由注解必须可解析（``from __future__ import annotations`` 下漏导入会静默降级）。"""
    import typing

    for route in app.routes:
        endpoint = getattr(route, "endpoint", None)
        if endpoint is None:
            continue
        try:
            typing.get_type_hints(endpoint)
        except NameError as exc:  # pragma: no cover - 防御性检查
            raise RuntimeError(
                f"route {getattr(route, 'path', '?')} has an unresolvable annotation: {exc}"
            ) from exc


def _register_routes(app: FastAPI) -> None:
    # ------------------------------------------------------------- health
    @app.get(f"{API_PREFIX}/health", response_model=HealthResponse, tags=["system"])
    def health(request: Request) -> HealthResponse:
        state = _state(request)
        try:
            state.repo.table_counts()
            database_ready = True
        except Exception:  # noqa: BLE001
            database_ready = False
        try:
            case_ids = [item.case_id for item in _list_case_summaries(state)]
        except Exception:  # noqa: BLE001 - health 必须始终可用，异常只体现在依赖状态
            case_ids = []
        dependencies = services.dependency_status()
        dependencies["storage"] = "ready" if database_ready else "error"
        dependencies["worker"] = str(state.supervisor.status().get("state", "unknown"))
        return HealthResponse(
            version=__version__,
            schema_version=SCHEMA_VERSION,
            case_bundles=case_ids,
            database_ready=database_ready,
            dependencies=dependencies,
        )

    # -------------------------------------------------------------- cases
    @app.get(f"{API_PREFIX}/cases", response_model=list[CaseSummary], tags=["cases"])
    def list_cases(request: Request) -> list[CaseSummary]:
        return _list_case_summaries(_state(request))

    @app.get(
        f"{API_PREFIX}/cases/{{case_id}}/layers",
        response_model=list[LayerSummary],
        responses=ERROR_RESPONSES,
        tags=["cases"],
    )
    def list_case_layers(case_id: str, request: Request) -> list[LayerSummary]:
        state = _state(request)
        _require_id(case_id, "case_id")
        known_cases = {summary.case_id for summary in _list_case_summaries(state)}
        if case_id not in known_cases:
            raise LowairError(
                ErrorCode.NOT_FOUND,
                f"case not found: {case_id}",
                {"case_id": case_id},
                retryable=False,
            )
        rows = state.repo.list_layers(case_id)
        return [
            LayerSummary(
                layer=str(row["layer"]),
                bytes=int(row["bytes"]),
                sha256=str(row["sha256"]),
                media_type=str(row["media_type"]),
            )
            for row in rows
        ]

    @app.get(
        f"{API_PREFIX}/cases/{{case_id}}/layers/{{layer}}",
        responses=ERROR_RESPONSES,
        tags=["cases"],
    )
    def get_layer(case_id: str, layer: str, request: Request) -> FileResponse:
        state = _state(request)
        _require_id(case_id, "case_id")
        if not is_safe_name(layer):
            raise LowairError(
                ErrorCode.NOT_FOUND, "layer not found", {"layer": str(layer)[:64]}, retryable=False
            )
        try:
            path, record = resolve_layer(state.repo, state.paths, case_id, layer)
        except PathViolation as exc:
            raise LowairError(
                ErrorCode.NOT_FOUND,
                "layer not registered",
                {"case_id": case_id, "layer": layer, "reason": str(exc)[:200]},
                retryable=False,
            ) from exc
        return FileResponse(
            path,
            media_type=str(record["media_type"]),
            headers={"Cache-Control": "no-store"},
        )

    # ------------------------------------------------------------- display
    # 受控只读显示资产（D14）：只按 manifest 登记的 tile_id 读取派生包，不接受路径参数。
    @app.get(
        f"{API_PREFIX}/cases/{{case_id}}/display/manifest",
        responses=ERROR_RESPONSES,
        tags=["cases"],
    )
    def get_display_manifest(case_id: str, request: Request) -> JSONResponse:
        state = _state(request)
        _require_id(case_id, "case_id")
        known_cases = {summary.case_id for summary in _list_case_summaries(state)}
        if case_id not in known_cases:
            raise LowairError(
                ErrorCode.NOT_FOUND,
                f"case not found: {case_id}",
                {"case_id": case_id},
                retryable=False,
            )
        manifest = load_display_manifest(case_id, state.paths.root)
        if manifest is None:
            raise LowairError(
                ErrorCode.NOT_FOUND,
                f"display asset package not built for case {case_id}; "
                f"run scripts/build_display_assets.py --case {case_id}",
                {
                    "case_id": case_id,
                    "render_version": DISPLAY_RENDER_VERSION,
                    "reason": "DISPLAY_ASSET_NOT_BUILT",
                },
                retryable=False,
            )
        return JSONResponse(content=manifest, headers={"Cache-Control": "no-store"})

    @app.get(
        f"{API_PREFIX}/cases/{{case_id}}/display/tiles/{{tile_id}}",
        responses=ERROR_RESPONSES,
        tags=["cases"],
    )
    def get_display_tile(case_id: str, tile_id: str, request: Request) -> FileResponse:
        state = _state(request)
        _require_id(case_id, "case_id")
        known_cases = {summary.case_id for summary in _list_case_summaries(state)}
        if case_id not in known_cases:
            raise LowairError(
                ErrorCode.NOT_FOUND,
                f"case not found: {case_id}",
                {"case_id": case_id},
                retryable=False,
            )
        if not is_safe_display_tile_id(tile_id):
            raise LowairError(
                ErrorCode.NOT_FOUND,
                "display tile not found",
                {"case_id": case_id, "reason": "INVALID_TILE_ID"},
                retryable=False,
            )
        manifest = load_display_manifest(case_id, state.paths.root)
        if manifest is None:
            raise LowairError(
                ErrorCode.NOT_FOUND,
                f"display asset package not built for case {case_id}; "
                f"run scripts/build_display_assets.py --case {case_id}",
                {
                    "case_id": case_id,
                    "render_version": DISPLAY_RENDER_VERSION,
                    "reason": "DISPLAY_ASSET_NOT_BUILT",
                },
                retryable=False,
            )
        tiles = manifest.get("tiles")
        entry = None
        if isinstance(tiles, list):
            for item in tiles:
                if isinstance(item, dict) and item.get("tile_id") == tile_id:
                    entry = item
                    break
        if entry is None:
            raise LowairError(
                ErrorCode.NOT_FOUND,
                "display tile not found",
                {"case_id": case_id, "tile_id": tile_id, "reason": "TILE_NOT_FOUND"},
                retryable=False,
            )
        path = display_tile_path(case_id, tile_id, state.paths.root)
        if not path.is_file():
            raise LowairError(
                ErrorCode.NOT_FOUND,
                "display tile file missing; rebuild display assets",
                {"case_id": case_id, "tile_id": tile_id, "reason": "TILE_FILE_MISSING"},
                retryable=False,
            )
        return FileResponse(path, media_type="application/json", headers={"Cache-Control": "no-store"})

    # ------------------------------------------------------- prepare-runs
    @app.post(
        f"{API_PREFIX}/prepare-runs",
        response_model=JobResponse,
        status_code=202,
        responses=ERROR_RESPONSES,
        tags=["runs"],
    )
    def create_prepare_run(payload: PrepareRunRequest, request: Request) -> JSONResponse:
        state = _state(request)
        _validate_prepare(payload)
        _precheck_services(RunKind.PREPARE)
        return _submit(
            state,
            scope="prepare-runs",
            kind=RunKind.PREPARE,
            request_model=payload,
            case_id=payload.case_id,
        )

    # ---------------------------------------------------------- scenarios
    @app.post(
        f"{API_PREFIX}/scenarios",
        response_model=ScenarioCreateResponse,
        status_code=201,
        responses=ERROR_RESPONSES,
        tags=["scenarios"],
    )
    def create_scenario_endpoint(payload: ScenarioCreateRequest, request: Request) -> JSONResponse:
        state = _state(request)
        if not is_safe_id(payload.case_id):
            raise LowairError(
                ErrorCode.VALIDATION_ERROR,
                "invalid case_id",
                {"case_id": str(payload.case_id)[:64]},
                retryable=False,
            )
        body = payload.model_dump(mode="json")
        client_request_id = str(body.pop("client_request_id"))
        digest = stable_hash("scenarios", body)
        replay = _claim(state, "scenarios", client_request_id, digest)
        if replay is not None:
            return replay
        try:
            result = create_scenario(state.paths, state.repo, payload)
            state.repo.idempotency_update(
                "scenarios", client_request_id, status_code=201, response=result
            )
        except BaseException:
            state.repo.idempotency_delete("scenarios", client_request_id)
            raise
        finally:
            _release_claim("scenarios", client_request_id)
        return JSONResponse(status_code=201, content=result)

    @app.get(
        f"{API_PREFIX}/scenarios",
        response_model=ScenarioListResponse,
        responses=ERROR_RESPONSES,
        tags=["scenarios"],
    )
    def list_scenarios(
        request: Request,
        case_id: Optional[str] = Query(None),
        limit: int = Query(50, ge=1, le=1000),
        offset: int = Query(0, ge=0),
    ) -> ScenarioListResponse:
        state = _state(request)
        if case_id is not None:
            _require_id(case_id, "case_id")
        rows = state.repo.list_scenarios(case_id=case_id, limit=limit, offset=offset)
        items = [
            ScenarioSummary(
                scenario_id=str(row["scenario_id"]),
                case_id=str(row["case_id"]),
                config_hash=str(row["config_hash"]),
                created_at=str(row["created_at"]),
                candidate_count=int((row.get("extras") or {}).get("candidate_count", 0)),
                receiver_count=int((row.get("extras") or {}).get("receiver_count", 0)),
            )
            for row in rows
        ]
        return ScenarioListResponse(
            items=items,
            total=state.repo.count_scenarios(case_id=case_id),
            limit=limit,
            offset=offset,
        )

    @app.get(
        f"{API_PREFIX}/scenarios/{{scenario_id}}",
        response_model=ScenarioDetail,
        responses=ERROR_RESPONSES,
        tags=["scenarios"],
    )
    def get_scenario(scenario_id: str, request: Request) -> ScenarioDetail:
        state = _state(request)
        _require_id(scenario_id, "scenario_id")
        row = state.repo.get_scenario(scenario_id)
        if row is None:
            raise LowairError(
                ErrorCode.NOT_FOUND,
                f"scenario not found: {scenario_id}",
                {"scenario_id": scenario_id},
                retryable=False,
            )
        extras = row.get("extras") or {}
        return ScenarioDetail(
            scenario=Scenario.model_validate(row["snapshot"]),
            case_id=str(row["case_id"]),
            created_at=str(row["created_at"]),
            candidate_count=int(extras.get("candidate_count", 0)),
            receiver_count=int(extras.get("receiver_count", 0)),
            extras=extras if isinstance(extras, dict) else {},
        )

    @app.get(
        f"{API_PREFIX}/scenarios/{{scenario_id}}/screening",
        responses=ERROR_RESPONSES,
        tags=["scenarios"],
    )
    def get_scenario_screening(scenario_id: str, request: Request) -> JSONResponse:
        state = _state(request)
        _require_id(scenario_id, "scenario_id")
        row = state.repo.get_scenario(scenario_id)
        if row is None:
            raise LowairError(
                ErrorCode.NOT_FOUND,
                f"scenario not found: {scenario_id}",
                {"scenario_id": scenario_id},
                retryable=False,
            )
        directory = state.paths.scenario_dir(scenario_id)
        path = directory / "screening.json"
        if not path.is_file():
            raise LowairError(
                ErrorCode.NOT_FOUND,
                f"screening report missing for scenario {scenario_id}: "
                "this scenario predates screening.json (or was created without it); "
                "create a new scenario to generate the screening report",
                {"scenario_id": scenario_id, "file": "screening.json"},
                retryable=False,
            )
        try:
            payload = jsonio.read_json(path)
        except Exception as error:  # noqa: BLE001 - 损坏的筛选报告必须显式报错
            raise LowairError(
                ErrorCode.VALIDATION_ERROR,
                f"screening.json for scenario {scenario_id} is unreadable: {error}",
                {"scenario_id": scenario_id, "file": "screening.json"},
                retryable=False,
            ) from error
        return JSONResponse(content=payload)

    # ------------------------------------------------------- network-runs
    @app.post(
        f"{API_PREFIX}/network-runs",
        response_model=JobResponse,
        status_code=202,
        responses=ERROR_RESPONSES,
        tags=["runs"],
    )
    def create_network_run(payload: NetworkRunRequest, request: Request) -> JSONResponse:
        state = _state(request)
        _require_id(payload.scenario_id, "scenario_id")
        inputs = resolve_scenario(state.paths, state.repo, payload.scenario_id)
        bundle = resolve_case(inputs.case_id)
        require_capability(bundle, Capability.URBAN_ROUTING)
        _precheck_services(RunKind.NETWORK)
        return _submit(
            state,
            scope="network-runs",
            kind=RunKind.NETWORK,
            request_model=payload,
            scenario_id=payload.scenario_id,
            case_id=inputs.case_id,
        )

    # -------------------------------------------------------- siting-runs
    @app.post(
        f"{API_PREFIX}/siting-runs",
        response_model=JobResponse,
        status_code=202,
        responses=ERROR_RESPONSES,
        tags=["runs"],
    )
    def create_siting_run(payload: SitingRunRequest, request: Request) -> JSONResponse:
        state = _state(request)
        _require_id(payload.network_run_id, "network_run_id")
        if payload.k < 0 or payload.k > 1000:
            raise LowairError(ErrorCode.VALIDATION_ERROR, "k must be between 0 and 1000", {"k": payload.k})
        if payload.budget_assumed is not None and payload.budget_assumed < 0:
            raise LowairError(
                ErrorCode.VALIDATION_ERROR, "budget_assumed must be >= 0", {"budget_assumed": payload.budget_assumed}
            )
        run, _network = resolve_network_run(state.paths, state.repo, payload.network_run_id)
        bundle = resolve_case(str(run["case_id"]))
        require_capability(bundle, Capability.SITING)
        _precheck_services(RunKind.SITING)
        return _submit(
            state,
            scope="siting-runs",
            kind=RunKind.SITING,
            request_model=payload,
            parent_runs=(payload.network_run_id,),
            scenario_id=run.get("scenario_id"),
            case_id=run.get("case_id"),
        )

    # ------------------------------------------------------ decision-runs
    @app.post(
        f"{API_PREFIX}/decision-runs",
        response_model=JobResponse,
        status_code=202,
        responses=ERROR_RESPONSES,
        tags=["runs"],
    )
    def create_decision_run(payload: DecisionRunRequest, request: Request) -> JSONResponse:
        state = _state(request)
        _require_id(payload.parent_solution_id, "parent_solution_id")
        if payload.kind.value in {"force_site", "outage"} and not payload.site_id:
            raise LowairError(
                ErrorCode.VALIDATION_ERROR,
                f"site_id is required for decision kind {payload.kind.value}",
                {"kind": payload.kind.value},
            )
        run, _solution, meta = resolve_solution(state.paths, state.repo, payload.parent_solution_id)
        _precheck_services(RunKind.DECISION, DECISION_SERVICES.get(payload.kind.value, ()))
        parent_runs = [payload.parent_solution_id]
        network_run_id = meta.get("network_run_id")
        if network_run_id:
            parent_runs.append(str(network_run_id))
        return _submit(
            state,
            scope="decision-runs",
            kind=RunKind.DECISION,
            request_model=payload,
            parent_runs=tuple(parent_runs),
            scenario_id=run.get("scenario_id"),
            case_id=run.get("case_id"),
            decision_kind=payload.kind.value,
        )

    # ----------------------------------------------------------- task-sets
    @app.post(
        f"{API_PREFIX}/task-sets",
        response_model=JobResponse,
        status_code=202,
        responses=ERROR_RESPONSES,
        tags=["runs"],
    )
    def create_task_set(payload: TaskSetRequest, request: Request) -> JSONResponse:
        state = _state(request)
        _require_id(payload.scenario_id, "scenario_id")
        if payload.orders_per_100_residents_per_day < 0:
            raise LowairError(
                ErrorCode.VALIDATION_ERROR,
                "orders_per_100_residents_per_day must be >= 0",
                {"orders_per_100_residents_per_day": payload.orders_per_100_residents_per_day},
            )
        inputs = resolve_scenario(state.paths, state.repo, payload.scenario_id)
        bundle = resolve_case(inputs.case_id)
        require_capability(bundle, Capability.SIMULATION)
        _precheck_services(RunKind.TASK_SET)
        return _submit(
            state,
            scope="task-sets",
            kind=RunKind.TASK_SET,
            request_model=payload,
            scenario_id=payload.scenario_id,
            case_id=inputs.case_id,
        )

    # ------------------------------------------------------ benchmark-runs
    @app.post(
        f"{API_PREFIX}/benchmark-runs",
        response_model=JobResponse,
        status_code=202,
        responses=ERROR_RESPONSES,
        tags=["runs"],
    )
    def create_benchmark_run(payload: BenchmarkRunRequest, request: Request) -> JSONResponse:
        state = _state(request)
        _require_id(payload.case_id, "case_id")
        bundle = resolve_case(payload.case_id)
        require_capability(bundle, Capability.BUSINESS_VALIDATION)
        _precheck_services(RunKind.BENCHMARK)
        return _submit(
            state,
            scope="benchmark-runs",
            kind=RunKind.BENCHMARK,
            request_model=payload,
            case_id=payload.case_id,
        )

    # ----------------------------------------------------- simulation-runs
    @app.post(
        f"{API_PREFIX}/simulation-runs",
        response_model=JobResponse,
        status_code=202,
        responses=ERROR_RESPONSES,
        tags=["runs"],
    )
    def create_simulation_run(payload: SimulationRunRequest, request: Request) -> JSONResponse:
        state = _state(request)
        _require_id(payload.solution_id, "solution_id")
        _require_id(payload.task_set_id, "task_set_id")
        solution_run, _solution, meta = resolve_solution(state.paths, state.repo, payload.solution_id)
        _task_run, task_set, _task_usages = resolve_task_set(state.paths, state.repo, payload.task_set_id)
        _precheck_services(RunKind.SIMULATION)
        if payload.simulation_config.task_set_hash and payload.simulation_config.task_set_hash != task_set.hash:
            raise LowairError(
                ErrorCode.STALE_INPUT,
                "simulation_config.task_set_hash does not match the task set",
                {
                    "task_set_id": task_set.task_set_id,
                    "expected": task_set.hash,
                    "received": payload.simulation_config.task_set_hash,
                },
                retryable=False,
            )
        # 与 handle_simulation 一致：方案与任务集同为内容寻址；运行归属场景取 usage 场景交集
        # （最新使用优先），而不是只看方案首指针的旧场景。
        sol_scen: dict[str, str] = {}
        if solution_run.get("scenario_id"):
            sol_scen[str(solution_run["scenario_id"])] = str(solution_run.get("created_at") or "")
        for _usage in state.repo.list_entity_usages("solution", payload.solution_id):
            if _usage.get("scenario_id"):
                _sid = str(_usage["scenario_id"])
                sol_scen[_sid] = max(sol_scen.get(_sid, ""), str(_usage.get("created_at") or ""))
        task_scen: dict[str, str] = {}
        if _task_run.get("scenario_id"):
            task_scen[str(_task_run["scenario_id"])] = str(_task_run.get("created_at") or "")
        for _usage in _task_usages:
            if _usage.get("scenario_id"):
                _sid = str(_usage["scenario_id"])
                task_scen[_sid] = max(task_scen.get(_sid, ""), str(_usage.get("created_at") or ""))
        _common = sorted(
            set(sol_scen) & set(task_scen),
            key=lambda sid: (sol_scen.get(sid, ""), task_scen.get(sid, ""), sid),
            reverse=True,
        )
        chosen_scenario_id = _common[0] if _common else solution_run.get("scenario_id")
        parent_runs = [payload.solution_id, payload.task_set_id]
        network_run_id = meta.get("network_run_id")
        if network_run_id:
            parent_runs.append(str(network_run_id))
        return _submit(
            state,
            scope="simulation-runs",
            kind=RunKind.SIMULATION,
            request_model=payload,
            parent_runs=tuple(parent_runs),
            scenario_id=chosen_scenario_id,
            case_id=solution_run.get("case_id"),
        )

    # ----------------------------------------------------- experiment-runs
    @app.post(
        f"{API_PREFIX}/experiment-runs",
        response_model=JobResponse,
        status_code=202,
        responses=ERROR_RESPONSES,
        tags=["runs"],
    )
    def create_experiment_run(payload: ExperimentRunRequest, request: Request) -> JSONResponse:
        state = _state(request)
        _require_id(payload.scenario_id, "scenario_id")
        unknown = [name for name in payload.experiments if name not in EXPERIMENTS]
        if unknown:
            raise LowairError(
                ErrorCode.VALIDATION_ERROR,
                f"unsupported experiment names: {unknown}",
                {"unsupported": unknown, "supported": list(EXPERIMENTS)},
            )
        if not payload.experiments:
            raise LowairError(ErrorCode.VALIDATION_ERROR, "experiments must not be empty", {})
        inputs = resolve_scenario(state.paths, state.repo, payload.scenario_id)
        bundle = resolve_case(inputs.case_id)
        for capability in (Capability.URBAN_ROUTING, Capability.SITING, Capability.SIMULATION):
            require_capability(bundle, capability)
        _precheck_services(RunKind.EXPERIMENT)
        return _submit(
            state,
            scope="experiment-runs",
            kind=RunKind.EXPERIMENT,
            request_model=payload,
            scenario_id=payload.scenario_id,
            case_id=inputs.case_id,
        )

    # --------------------------------------------------------------- jobs
    @app.get(
        f"{API_PREFIX}/jobs/{{job_id}}",
        response_model=JobResponse,
        responses=ERROR_RESPONSES,
        tags=["jobs"],
    )
    def get_job(job_id: str, request: Request) -> JobResponse:
        state = _state(request)
        _require_id(job_id, "job_id")
        job = state.repo.get_job(job_id)
        if job is None:
            raise LowairError(
                ErrorCode.NOT_FOUND, f"job not found: {job_id}", {"job_id": job_id}, retryable=False
            )
        return _job_response(job)

    @app.post(
        f"{API_PREFIX}/jobs/{{job_id}}/cancel",
        response_model=JobResponse,
        responses=ERROR_RESPONSES,
        tags=["jobs"],
    )
    def cancel_job(job_id: str, request: Request) -> JobResponse:
        state = _state(request)
        _require_id(job_id, "job_id")
        job = state.repo.request_cancel(job_id)
        if job is None:
            raise LowairError(
                ErrorCode.NOT_FOUND, f"job not found: {job_id}", {"job_id": job_id}, retryable=False
            )
        return _job_response(job)

    # --------------------------------------------------------------- runs
    @app.get(
        f"{API_PREFIX}/runs",
        response_model=RunListResponse,
        responses=ERROR_RESPONSES,
        tags=["runs"],
    )
    def list_runs(
        request: Request,
        kind: Optional[RunKind] = Query(None),
        status: Optional[JobStatus] = Query(None),
        scenario_id: Optional[str] = Query(None),
        case_id: Optional[str] = Query(None),
        limit: int = Query(50, ge=1, le=1000),
        offset: int = Query(0, ge=0),
    ) -> RunListResponse:
        state = _state(request)
        if scenario_id is not None:
            _require_id(scenario_id, "scenario_id")
        if case_id is not None:
            _require_id(case_id, "case_id")
        rows = state.repo.list_runs(
            kind=kind.value if kind else None,
            status=status.value if status else None,
            scenario_id=scenario_id,
            case_id=case_id,
            limit=limit,
            offset=offset,
        )
        return RunListResponse(
            items=[_run_summary(row) for row in rows],
            total=state.repo.count_runs(
                kind=kind.value if kind else None,
                status=status.value if status else None,
                scenario_id=scenario_id,
                case_id=case_id,
            ),
            limit=limit,
            offset=offset,
        )

    @app.get(
        f"{API_PREFIX}/runs/{{run_id}}",
        response_model=RunDetail,
        responses=ERROR_RESPONSES,
        tags=["runs"],
    )
    def get_run(run_id: str, request: Request) -> RunDetail:
        state = _state(request)
        _require_id(run_id, "run_id")
        row = state.repo.get_run(run_id)
        if row is None:
            raise LowairError(
                ErrorCode.NOT_FOUND, f"run not found: {run_id}", {"run_id": run_id}, retryable=False
            )
        sources: list[SourceManifest] = []
        bundle_path = state.paths.run_dir(run_id) / "case_bundle.json"
        bundle_payload = None
        if bundle_path.is_file():
            try:
                bundle_payload = jsonio.read_json(bundle_path)
            except Exception:  # noqa: BLE001
                bundle_payload = None
        if bundle_payload is None and row.get("case_id"):
            record = state.repo.get_case(str(row["case_id"]))
            if record:
                bundle_payload = record.get("bundle")
        if isinstance(bundle_payload, dict):
            for item in bundle_payload.get("source_manifests", []) or []:
                try:
                    sources.append(SourceManifest.model_validate(item))
                except Exception:  # noqa: BLE001
                    continue
        job = state.repo.get_job_for_run(run_id)
        return RunDetail(
            run=_run_model(row),
            case_id=row.get("case_id"),
            params=row.get("params") or {},
            metrics=row.get("metrics") or {},
            sources=sources,
            artifacts=[_artifact_response(item) for item in state.repo.list_artifacts(run_id=run_id)],
            files=[str(item) for item in (row.get("result_paths") or [])],
            job_id=str(job["job_id"]) if job else None,
            progress=float(job.get("progress") or 0.0) if job else 0.0,
            stage=job.get("stage") if job else None,
            message=job.get("message") if job else None,
        )

    @app.get(
        f"{API_PREFIX}/runs/{{run_id}}/events",
        response_model=EventPage,
        responses=ERROR_RESPONSES,
        tags=["runs"],
    )
    def get_run_events(
        run_id: str,
        request: Request,
        offset: int = Query(0, ge=0),
        limit: int = Query(200, ge=1, le=1000),
    ) -> EventPage:
        state = _state(request)
        _require_id(run_id, "run_id")
        row = state.repo.get_run(run_id)
        if row is None:
            raise LowairError(
                ErrorCode.NOT_FOUND, f"run not found: {run_id}", {"run_id": run_id}, retryable=False
            )
        events_path = state.paths.run_dir(run_id) / "events.jsonl"
        items: list[Event] = []
        has_more = False
        if events_path.is_file():
            try:
                for index, payload in enumerate(jsonio.iter_jsonl(events_path)):
                    if index < offset:
                        continue
                    if len(items) >= limit:
                        has_more = True
                        break
                    items.append(Event.model_validate(payload))
            except Exception as exc:  # noqa: BLE001 - 事件文件损坏或含非有限数
                raise LowairError(
                    ErrorCode.STALE_INPUT,
                    "event stream could not be read",
                    {"run_id": run_id, "reason": str(exc)[:200]},
                    retryable=False,
                ) from exc
        metrics = row.get("metrics") or {}
        total = metrics.get("event_count") if isinstance(metrics, dict) else None
        return EventPage(
            run_id=run_id,
            items=items,
            offset=offset,
            limit=limit,
            has_more=has_more,
            total=int(total) if isinstance(total, int) else None,
        )

    # ------------------------------------------------------------ exports
    @app.post(
        f"{API_PREFIX}/exports",
        response_model=ExportResponse,
        status_code=201,
        responses=ERROR_RESPONSES,
        tags=["exports"],
    )
    def create_export(payload: ExportRequest, request: Request) -> JSONResponse:
        state = _state(request)
        from lowair.exports import build_export

        body = payload.model_dump(mode="json")
        client_request_id = str(body.pop("client_request_id"))
        digest = stable_hash("exports", body)
        for run_id in payload.run_ids:
            _require_id(run_id, "run_id")
        replay = _claim(state, "exports", client_request_id, digest)
        if replay is not None:
            return replay
        try:
            result = build_export(state.paths, state.repo, list(payload.run_ids))
            state.repo.idempotency_update(
                "exports", client_request_id, status_code=201, response=result
            )
        except BaseException:
            state.repo.idempotency_delete("exports", client_request_id)
            raise
        finally:
            _release_claim("exports", client_request_id)
        return JSONResponse(status_code=201, content=result)

    # ---------------------------------------------------------- artifacts
    @app.get(
        f"{API_PREFIX}/artifacts/{{artifact_id}}",
        responses=ERROR_RESPONSES,
        tags=["exports"],
    )
    def get_artifact(artifact_id: str, request: Request) -> FileResponse:
        state = _state(request)
        _require_id(artifact_id, "artifact_id")
        record = state.repo.get_artifact(artifact_id)
        if record is None:
            raise LowairError(
                ErrorCode.NOT_FOUND,
                f"artifact not found: {artifact_id}",
                {"artifact_id": artifact_id},
                retryable=False,
            )
        try:
            path = state.paths.resolve(str(record["rel_path"]))
        except PathViolation as exc:
            raise LowairError(
                ErrorCode.NOT_FOUND,
                "artifact path is not under the controlled data root",
                {"artifact_id": artifact_id},
                retryable=False,
            ) from exc
        if not path.is_file():
            raise LowairError(
                ErrorCode.NOT_FOUND,
                "artifact file missing",
                {"artifact_id": artifact_id},
                retryable=False,
            )
        digest = file_sha256(path)
        if digest != str(record["sha256"]):
            raise LowairError(
                ErrorCode.STALE_INPUT,
                "artifact checksum mismatch; file was modified",
                {"artifact_id": artifact_id, "expected": record["sha256"], "actual": digest},
                retryable=False,
            )
        return FileResponse(
            path,
            media_type=str(record["media_type"]),
            filename=str(record["filename"]),
            headers={"Cache-Control": "no-store"},
        )


def _mount_frontend(app: FastAPI, settings: Settings) -> None:
    dist = settings.frontend_dist or (settings.project_root / "frontend" / "dist")
    index = Path(dist) / "index.html"
    if index.is_file():
        app.mount("/", StaticFiles(directory=str(dist), html=True), name="frontend")
        return

    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    def frontend_missing_root() -> HTMLResponse:
        return HTMLResponse(status_code=503, content=FRONTEND_MISSING_HTML)

    @app.get("/{full_path:path}", response_class=HTMLResponse, include_in_schema=False)
    def frontend_missing(full_path: str) -> HTMLResponse:
        if full_path.startswith("api/"):
            raise LowairError(
                ErrorCode.NOT_FOUND, f"unknown endpoint: /{full_path}", {}, retryable=False
            )
        return HTMLResponse(status_code=503, content=FRONTEND_MISSING_HTML)


class StorageService:
    """``lowair.interfaces.StorageService`` 的实现。"""

    def __init__(self, settings: Settings | None = None) -> None:
        self._settings = settings

    def create_app(self) -> FastAPI:
        return create_app(self._settings)


__all__ = ["API_PREFIX", "AppState", "StorageService", "create_app"]
