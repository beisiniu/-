"""不可变导出包：参数、案例hash、来源许可、候选与接收点、路线、分配、事件、
指标、失败原因与 HTML 摘要（03 契约第8节 / T14）。

- 只读取已落盘的运行目录，不重新计算，保证导出与页面同值。
- 数据许可按来源分别保留；代码许可单独声明，绝不把 Amazon 的 NC 许可改标。
- 所有 CSV 经 ``csvsafe`` 防公式注入；ZIP 成员名经 ``zipguard`` 校验。
"""

from __future__ import annotations

import hashlib
import zipfile
from collections import deque
from pathlib import Path
from typing import Any

from lowair.schemas import ErrorCode, LowairError, Scenario
from lowair.storage import jsonio
from lowair.storage.hashing_bridge import file_sha256
from lowair.storage.ids import new_id, utc_now
from lowair.storage.layers import decode_path, media_type_for
from lowair.storage.paths import DataPaths
from lowair.storage.repository import Repository

from .csvsafe import to_csv_text
from .html import render_summary
from .zipguard import safe_member_name

MAX_EXPORT_RUNS = 50

MANIFEST_VERSION = "2"

#: 离线复算必需的算法/生成器版本键（manifest.algorithm_versions）。
REQUIRED_ALGORITHM_KEYS = ("routing", "siting", "task_generator")

#: 离线复算入口直接验证的运行类型。
COMPUTE_RUN_KINDS = ("network", "siting", "task_set", "simulation")

#: 这些运行可在导出中保留为历史结果，但离线复算入口不重算它们 → 只能作为结果报告包。
UNSUPPORTED_RECOMPUTE_KINDS = ("decision", "experiment", "benchmark")

RUN_REQUIRED_ARTIFACTS: dict[str, tuple[str, ...]] = {
    "network": ("network.json",),
    "siting": ("solution.json",),
    "decision": ("decision.json", "solution.json"),
    "task_set": ("task_set.json",),
    "simulation": ("simulation.json", "events.jsonl"),
    "experiment": ("experiment.json",),
}

ROUTE_COLUMNS = [
    "route_id",
    "from_id",
    "to_id",
    "policy",
    "cruise_nap_m",
    "horizontal_m",
    "vertical_m",
    "flight_s",
    "model_status",
    "evidence_status",
    "obstacle_conflicts",
    "corner_cut",
    "vertical_segment_ok",
    "endpoint_connected",
    "smoothed_revalidated",
    "weather_ok",
    "payload_ok",
    "endurance_ok",
    "sla_ok",
    "exposure_evaluated",
    "length_weighted_density",
    "corridor_population_est",
    "detour_ratio",
    "known_exposure",
    "unknown_length_fraction",
    "unknown_corridor_area_fraction",
    "input_hash",
]

EDGE_COLUMNS = [
    "candidate_id",
    "cell_id",
    "receiver_id",
    "service_mode",
    "outbound_id",
    "return_id",
    "delivery_s_without_queue",
    "sortie_flight_s",
    "eligible",
    "reason_codes",
]

ASSIGNMENT_COLUMNS = ["cell_id", "site_id", "service_mode", "delivery_s_without_queue", "weight"]

EVENT_COLUMNS = ["event_id", "time_s", "sequence", "type", "task_id", "drone_id", "site_id", "payload"]

FAILURE_COLUMNS = ["source", "object_id", "reason_code", "detail"]


class _ZipBuilder:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._zip = zipfile.ZipFile(path, "x", compression=zipfile.ZIP_DEFLATED)
        self.members: list[dict[str, Any]] = []

    def add_bytes(self, name: str, payload: bytes) -> None:
        member = safe_member_name(name)
        self._zip.writestr(member, payload)
        self.members.append(
            {
                "name": member,
                "bytes": len(payload),
                "sha256": hashlib.sha256(payload).hexdigest(),
            }
        )

    def add_text(self, name: str, text: str) -> None:
        self.add_bytes(name, text.encode("utf-8"))

    def add_file(self, name: str, source: Path) -> None:
        member = safe_member_name(name)
        self._zip.write(source, arcname=member)
        self.members.append(
            {"name": member, "bytes": source.stat().st_size, "sha256": file_sha256(source)}
        )

    def close(self) -> None:
        self._zip.close()


def _read_json(path: Path) -> Any:
    try:
        return jsonio.read_json(path)
    except Exception:  # noqa: BLE001 - 导出不应因单个损坏文件整体失败
        return None


def _route_row(route: dict[str, Any]) -> list[Any]:
    checks = route.get("checks") or {}
    exposure = route.get("exposure_metrics") or {}
    return [
        route.get("route_id"),
        route.get("from_id"),
        route.get("to_id"),
        route.get("policy"),
        route.get("cruise_nap_m"),
        route.get("horizontal_m"),
        route.get("vertical_m"),
        route.get("flight_s"),
        route.get("model_status"),
        route.get("evidence_status"),
        checks.get("obstacle_conflicts"),
        checks.get("corner_cut"),
        checks.get("vertical_segment_ok"),
        checks.get("endpoint_connected"),
        checks.get("smoothed_revalidated"),
        checks.get("weather_ok"),
        checks.get("payload_ok"),
        checks.get("endurance_ok"),
        checks.get("sla_ok"),
        exposure.get("evaluated"),
        exposure.get("length_weighted_density"),
        exposure.get("corridor_population_est"),
        exposure.get("detour_ratio"),
        exposure.get("known_exposure"),
        exposure.get("unknown_length_fraction"),
        exposure.get("unknown_corridor_area_fraction"),
        route.get("input_hash"),
    ]


def _edge_row(edge: dict[str, Any]) -> list[Any]:
    return [
        edge.get("candidate_id"),
        edge.get("cell_id"),
        edge.get("receiver_id"),
        edge.get("service_mode"),
        edge.get("outbound_id"),
        edge.get("return_id"),
        edge.get("delivery_s_without_queue"),
        edge.get("sortie_flight_s"),
        edge.get("eligible"),
        edge.get("reason_codes"),
    ]


def _assignment_row(item: dict[str, Any]) -> list[Any]:
    return [
        item.get("cell_id"),
        item.get("site_id"),
        item.get("service_mode"),
        item.get("delivery_s_without_queue"),
        item.get("weight"),
    ]


def _event_row(event: dict[str, Any]) -> list[Any]:
    return [
        event.get("event_id"),
        event.get("time_s"),
        event.get("sequence"),
        event.get("type"),
        event.get("task_id"),
        event.get("drone_id"),
        event.get("site_id"),
        event.get("payload"),
    ]


def _collect_failures(run: dict[str, Any], artifacts: dict[str, Any]) -> list[dict[str, Any]]:
    failures: list[dict[str, Any]] = []
    if run.get("error"):
        error = run["error"]
        failures.append(
            {
                "source": "run",
                "object_id": run.get("run_id"),
                "reason_code": error.get("code"),
                "detail": error.get("message"),
            }
        )
    network = artifacts.get("network")
    if isinstance(network, dict):
        for site in network.get("candidates", []) or []:
            for reason in site.get("rejection_reasons", []) or []:
                failures.append(
                    {
                        "source": "site",
                        "object_id": site.get("site_id"),
                        "reason_code": reason,
                        "detail": "geometry screening",
                    }
                )
        for route in network.get("routes", []) or []:
            if str(route.get("model_status")) != "feasible":
                failures.append(
                    {
                        "source": "route",
                        "object_id": route.get("route_id"),
                        "reason_code": ErrorCode.NO_PATH.value,
                        "detail": f"model_status={route.get('model_status')}",
                    }
                )
        for edge in network.get("edges", []) or []:
            if not edge.get("eligible"):
                for code in edge.get("reason_codes", []) or []:
                    failures.append(
                        {
                            "source": "edge",
                            "object_id": f"{edge.get('candidate_id')}->{edge.get('cell_id')}",
                            "reason_code": code,
                            "detail": edge.get("service_mode"),
                        }
                    )
    for key in ("task_states", "tasks"):
        rows = artifacts.get(key)
        if isinstance(rows, list):
            for task in rows:
                status = str(task.get("status"))
                if status in {"rejected", "overdue", "unfinished"}:
                    failures.append(
                        {
                            "source": "task",
                            "object_id": task.get("task_id"),
                            "reason_code": task.get("reason") or status,
                            "detail": status,
                        }
                    )
    return failures


def _metric_rows(run_id: str, metrics: dict[str, Any]) -> list[tuple[str, str, Any]]:
    rows: list[tuple[str, str, Any]] = []
    for key, value in metrics.items():
        if isinstance(value, (int, float, str, bool)) or value is None:
            rows.append((run_id, key, value))
    coverage = metrics.get("coverage_metrics")
    if isinstance(coverage, dict):
        for key in ("coverage_ratio", "covered_weight", "total_weight", "served_cell_count"):
            if key in coverage:
                rows.append((run_id, f"coverage.{key}", coverage[key]))
    # 证明状态统一来自 solution_proof（optimality / proven_optimal 由 _solution_summary 提供）。
    solution = metrics.get("solution")
    if isinstance(solution, dict):
        for key in ("optimality", "proven_optimal"):
            if key in solution:
                rows.append((run_id, f"solution.{key}", solution[key]))
    simulation = metrics.get("metrics")
    if isinstance(simulation, dict):
        for key in (
            "completion_rate",
            "on_time_rate",
            "delivered",
            "released",
            "not_released",
            "unfinished",
        ):
            if key in simulation:
                rows.append((run_id, f"simulation.{key}", simulation[key]))
    return rows


def _licenses_from_bundle(bundle: dict[str, Any]) -> list[dict[str, Any]]:
    manifests = bundle.get("source_manifests") or []
    return [
        {
            "source_id": item.get("source_id"),
            "license_id": item.get("license_id"),
            "license_url": item.get("license_url"),
            "attribution": item.get("attribution"),
            "url": item.get("url"),
            "retrieved_utc": item.get("retrieved_utc"),
            "product_year": item.get("product_year"),
            "crs": item.get("crs"),
            "sha256": item.get("sha256"),
        }
        for item in manifests
        if isinstance(item, dict)
    ]


def _data_license_markdown(licenses: list[dict[str, Any]]) -> str:
    lines = [
        "# 数据许可（按来源分别保留）",
        "",
        "本导出包内的数据许可逐来源保留，未做任何统一改标。",
        "代码许可与数据许可相互独立，见 `CODE_LICENSE.txt`。",
        "",
        "| source_id | license_id | attribution | license_url |",
        "|---|---|---|---|",
    ]
    for item in licenses:
        lines.append(
            f"| {item.get('source_id')} | {item.get('license_id')} | "
            f"{item.get('attribution')} | {item.get('license_url')} |"
        )
    lines.append("")
    lines.append("Amazon 样本（若包含）为 CC BY-NC 4.0，仅限非商业研究使用，不得改标为 MIT 或 CC BY。")
    return "\n".join(lines) + "\n"


CODE_LICENSE_TEXT = """代码许可说明

本项目的代码许可未在 pyproject.toml 中声明；本导出包不主张任何代码许可。
数据来源的许可逐条保留在同目录 DATA_LICENSES.md，不得套用到代码上，
也不得把本包内任何数据的许可统一改标为其他许可。
"""


def _algorithm_versions() -> dict[str, Any]:
    """从模块常量读取算法/生成器版本，不写死过期值；读取失败记为 None。"""
    versions: dict[str, Any] = {}
    try:
        from lowair.routing import ALGORITHM_VERSION as routing_version

        versions["routing"] = str(routing_version)
    except Exception:  # noqa: BLE001
        versions["routing"] = None
    try:
        from lowair.siting.engine import ALGORITHM_VERSION as siting_version

        versions["siting"] = str(siting_version)
    except Exception:  # noqa: BLE001
        versions["siting"] = None
    try:
        from lowair.simulation.tasks import GENERATOR_ID

        versions["task_generator"] = str(GENERATOR_ID)
    except Exception:  # noqa: BLE001
        versions["task_generator"] = None
    try:
        from lowair.simulation.engine import ENGINE_ID

        versions["simulation_engine"] = str(ENGINE_ID)
    except Exception:  # noqa: BLE001
        versions["simulation_engine"] = None
    return versions


def _resolve_parent_run_id(repo: Repository, ref: str) -> str | None:
    """parent_runs 里既有 run_id 也有实体ID（solution_id/task_set_id 等），统一解析为 run_id。"""
    if repo.get_run(ref) is not None:
        return ref
    for object_type in ("solution", "task_set", "decision", "network", "simulation", "benchmark"):
        entity = repo.get_entity(object_type, ref)
        if entity is None:
            continue
        run_id = str(entity.get("run_id") or "")
        if run_id and repo.get_run(run_id) is not None:
            return run_id
    return None


def _collect_run_closure(
    repo: Repository, requested: list[str]
) -> tuple[list[str], list[dict[str, Any]]]:
    """请求运行 + 递归 parent_runs 闭包，去重并保持发现顺序；超过上限明确报错。"""
    seen: set[str] = set()
    ordered: list[str] = []
    missing_refs: list[dict[str, Any]] = []
    queue: deque[str] = deque()
    for run_id in requested:
        if run_id not in seen:
            queue.append(run_id)
    while queue:
        run_id = queue.popleft()
        if run_id in seen:
            continue
        if len(ordered) >= MAX_EXPORT_RUNS:
            raise LowairError(
                ErrorCode.VALIDATION_ERROR,
                f"export run closure exceeds MAX_EXPORT_RUNS={MAX_EXPORT_RUNS}",
                {"limit": MAX_EXPORT_RUNS, "requested": list(requested)},
            )
        seen.add(run_id)
        ordered.append(run_id)
        run = repo.get_run(run_id)
        if run is None:
            missing_refs.append(
                {"run_id": run_id, "parent_ref": None, "reason": "run not found"}
            )
            continue
        for ref in run.get("parent_runs") or []:
            parent_run_id = _resolve_parent_run_id(repo, str(ref))
            if parent_run_id is None:
                missing_refs.append(
                    {
                        "run_id": run_id,
                        "parent_ref": str(ref),
                        "reason": "parent reference not found",
                    }
                )
            elif parent_run_id not in seen:
                queue.append(parent_run_id)
    return ordered, missing_refs


def _collect_scenario_snapshots(
    repo: Repository, runs: list[dict[str, Any]], missing: list[str]
) -> dict[str, Any]:
    snapshots: dict[str, Any] = {}
    for run in runs:
        scenario_id = run.get("scenario_id")
        if not scenario_id:
            continue
        scenario_id = str(scenario_id)
        if scenario_id in snapshots:
            continue
        row = repo.get_scenario(scenario_id)
        if row is None:
            reason = f"scenario snapshot missing for scenario_id={scenario_id}"
            if reason not in missing:
                missing.append(reason)
            continue
        try:
            scenario = Scenario.model_validate(row["snapshot"])
        except Exception as exc:  # noqa: BLE001
            reason = f"scenario snapshot invalid for scenario_id={scenario_id}: {type(exc).__name__}"
            if reason not in missing:
                missing.append(reason)
            continue
        snapshots[scenario_id] = scenario.model_dump(mode="json")
    return snapshots


def _collect_recompute_gaps(
    paths: DataPaths,
    repo: Repository,
    runs: list[dict[str, Any]],
    ordered_ids: list[str],
    snapshots: dict[str, Any],
    missing_refs: list[dict[str, Any]],
    algorithm_versions: dict[str, Any],
    missing: list[str],
) -> None:
    for ref in missing_refs:
        missing.append(
            f"parent reference unresolved: run {ref.get('run_id')} -> {ref.get('parent_ref')}"
        )
    for key in REQUIRED_ALGORITHM_KEYS:
        if not algorithm_versions.get(key):
            missing.append(f"algorithm version unavailable: {key}")
    included = set(ordered_ids)
    for run in runs:
        run_id = str(run["run_id"])
        kind = str(run["kind"])
        status = str(run["status"])
        if kind == "prepare":
            continue
        if kind in UNSUPPORTED_RECOMPUTE_KINDS:
            # 报告型运行（decision/experiment/benchmark）随包做成员哈希校验并列入
            # report_only_runs；它们不参与离线复算，也不因此把整包降级为报告包。
            # 例外：decision 派生出的方案可被其下游 simulation 复算（由 replay 解析）。
            continue
        if kind not in COMPUTE_RUN_KINDS:
            missing.append(f"run {run_id} ({kind}): unsupported run kind for offline replay")
            continue
        if status != "succeeded":
            missing.append(f"run {run_id} ({kind}): status={status}")
        scenario_id = run.get("scenario_id")
        if not scenario_id:
            missing.append(f"run {run_id} ({kind}): missing scenario_id")
        elif str(scenario_id) not in snapshots:
            missing.append(f"run {run_id} ({kind}): scenario snapshot missing for {scenario_id}")
        run_dir = paths.run_dir(run_id)
        for name in RUN_REQUIRED_ARTIFACTS.get(kind, ()):
            if not (run_dir / name).is_file():
                missing.append(f"run {run_id} ({kind}): missing artifact {name}")
        params = run.get("params") or {}
        if not isinstance(params, dict):
            params = {}
        if kind == "siting":
            network_run_id = params.get("network_run_id")
            if network_run_id:
                resolved = _resolve_parent_run_id(repo, str(network_run_id))
                if resolved is None or resolved not in included:
                    missing.append(
                        f"run {run_id} (siting): parent network run {network_run_id} not included"
                    )
        elif kind == "simulation":
            for label, key in (("solution", "solution_id"), ("task_set", "task_set_id")):
                ref = params.get(key)
                if not ref:
                    continue
                resolved = _resolve_parent_run_id(repo, str(ref))
                if resolved is None or resolved not in included:
                    missing.append(
                        f"run {run_id} (simulation): referenced {label} {ref} not included"
                    )
    if not snapshots:
        missing.append("no frozen scenario snapshot included")


def build_export(
    paths: DataPaths,
    repo: Repository,
    run_ids: list[str],
    *,
    export_id: str | None = None,
) -> dict[str, Any]:
    if not run_ids:
        raise LowairError(ErrorCode.VALIDATION_ERROR, "run_ids must not be empty", {})
    if len(run_ids) > MAX_EXPORT_RUNS:
        raise LowairError(
            ErrorCode.VALIDATION_ERROR,
            f"too many runs in one export: {len(run_ids)} > {MAX_EXPORT_RUNS}",
            {"limit": MAX_EXPORT_RUNS},
        )

    requested_ids: list[str] = []
    for raw_run_id in run_ids:
        run_id = str(raw_run_id)
        run = repo.get_run(run_id)
        if run is None:
            raise LowairError(
                ErrorCode.NOT_FOUND, f"run not found: {run_id}", {"run_id": run_id}, retryable=False
            )
        if run_id not in requested_ids:
            requested_ids.append(run_id)

    ordered_ids, missing_refs = _collect_run_closure(repo, requested_ids)
    runs = [repo.get_run(run_id) for run_id in ordered_ids]
    runs = [run for run in runs if run is not None]
    algorithm_versions = _algorithm_versions()
    missing_for_recompute: list[str] = []
    scenario_snapshots = _collect_scenario_snapshots(repo, runs, missing_for_recompute)
    _collect_recompute_gaps(
        paths,
        repo,
        runs,
        ordered_ids,
        scenario_snapshots,
        missing_refs,
        algorithm_versions,
        missing_for_recompute,
    )
    report_only_runs = [
        str(run["run_id"])
        for run in runs
        if str(run["kind"]) in UNSUPPORTED_RECOMPUTE_KINDS or str(run["kind"]) == "prepare"
    ]
    replayable_present = any(
        str(run["kind"]) in COMPUTE_RUN_KINDS and str(run["status"]) == "succeeded" for run in runs
    )
    if not replayable_present and not missing_for_recompute:
        missing_for_recompute.append(
            "no replayable compute runs (network/siting/task_set/simulation) in export"
        )
    recompute_capable = bool(scenario_snapshots) and not missing_for_recompute
    package_type = "recomputation_package" if recompute_capable else "report_package"

    export_id = export_id or new_id("exp")
    directory = paths.export_dir(export_id, create=True)
    zip_path = directory / f"lowair-export-{export_id}.zip"
    created_at = utc_now()

    licenses: dict[str, dict[str, Any]] = {}
    summary_runs: list[dict[str, Any]] = []
    metric_rows: list[tuple[str, str, Any]] = []
    all_failures: list[dict[str, Any]] = []

    builder = _ZipBuilder(zip_path)
    try:
        for run in runs:
            run_id = str(run["run_id"])
            run_dir = paths.run_dir(run_id)
            artifacts: dict[str, Any] = {}
            for name in ("network", "solution", "decision", "task_set", "simulation", "benchmark", "experiment"):
                path = run_dir / f"{name}.json"
                if path.is_file():
                    artifacts[name] = _read_json(path)
            for name in ("events.jsonl", "task_states.jsonl", "result.json", "input.json", "case_bundle.json"):
                path = run_dir / name
                if path.is_file():
                    artifacts[name] = path

            parameters = {
                "run_id": run_id,
                "kind": run.get("kind"),
                "status": run.get("status"),
                "scenario_id": run.get("scenario_id"),
                "case_id": run.get("case_id"),
                "input_hash": run.get("input_hash"),
                "parent_runs": run.get("parent_runs"),
                "decision_kind": run.get("decision_kind"),
                "created_at": run.get("created_at"),
                "finished_at": run.get("finished_at"),
                "params": run.get("params"),
                "error": run.get("error"),
            }
            builder.add_text(
                f"parameters/{run_id}.json", jsonio.dumps_pretty(parameters) + "\n"
            )

            input_path = artifacts.get("input.json")
            if isinstance(input_path, Path):
                builder.add_file(f"parameters/{run_id}_input.json", input_path)

            bundle = _read_json(run_dir / "case_bundle.json") if (run_dir / "case_bundle.json").is_file() else None
            if isinstance(bundle, dict):
                case_id = str(bundle.get("case_id") or run.get("case_id") or "unknown")
                if case_id not in licenses:
                    licenses[case_id] = {"bundle": bundle, "items": _licenses_from_bundle(bundle)}
                    builder.add_text(f"case/{case_id}.json", jsonio.dumps_pretty(bundle) + "\n")

            network = artifacts.get("network")
            if isinstance(network, dict):
                builder.add_text(
                    f"candidates/{run_id}_sites.json",
                    jsonio.dumps_pretty(network.get("candidates", [])) + "\n",
                )
                builder.add_text(
                    f"candidates/{run_id}_receivers.json",
                    jsonio.dumps_pretty(network.get("receivers", [])) + "\n",
                )
                routes = network.get("routes", []) or []
                edges = network.get("edges", []) or []
                builder.add_text(
                    f"routes/{run_id}_routes.jsonl",
                    "".join(jsonio.dumps(route) + "\n" for route in routes),
                )
                builder.add_text(
                    f"routes/{run_id}_routes.csv",
                    to_csv_text(ROUTE_COLUMNS, (_route_row(route) for route in routes)),
                )
                builder.add_text(
                    f"routes/{run_id}_edges.jsonl",
                    "".join(jsonio.dumps(edge) + "\n" for edge in edges),
                )
                builder.add_text(
                    f"routes/{run_id}_edges.csv",
                    to_csv_text(EDGE_COLUMNS, (_edge_row(edge) for edge in edges)),
                )

            for key in ("solution", "decision"):
                payload = artifacts.get(key)
                if isinstance(payload, dict):
                    solution = payload.get("solution") if key == "decision" else payload
                    assignments = (solution or {}).get("assignments", []) or []
                    builder.add_text(
                        f"assignments/{run_id}_{key}.json", jsonio.dumps_pretty(assignments) + "\n"
                    )
                    builder.add_text(
                        f"assignments/{run_id}_{key}.csv",
                        to_csv_text(ASSIGNMENT_COLUMNS, (_assignment_row(item) for item in assignments)),
                    )
                    builder.add_text(f"results/{run_id}_{key}.json", jsonio.dumps_pretty(payload) + "\n")

            for key in ("task_set", "simulation", "benchmark", "experiment", "result"):
                payload = artifacts.get(key)
                if isinstance(payload, dict):
                    builder.add_text(f"results/{run_id}_{key}.json", jsonio.dumps_pretty(payload) + "\n")
                elif isinstance(payload, Path):
                    builder.add_file(f"results/{run_id}_{key}.json", payload)

            events_path = artifacts.get("events.jsonl")
            if isinstance(events_path, Path):
                builder.add_file(f"events/{run_id}_events.jsonl", events_path)
                rows: list[list[Any]] = []
                for event in jsonio.iter_jsonl(events_path):
                    rows.append(_event_row(event))
                builder.add_text(
                    f"events/{run_id}_events.csv", to_csv_text(EVENT_COLUMNS, rows)
                )

            task_states_path = artifacts.get("task_states.jsonl")
            if isinstance(task_states_path, Path):
                builder.add_file(f"tasks/{run_id}_task_states.jsonl", task_states_path)

            metrics = run.get("metrics") or {}
            builder.add_text(
                f"metrics/{run_id}_metrics.json", jsonio.dumps_pretty(metrics) + "\n"
            )
            metric_rows.extend(_metric_rows(run_id, metrics))

            failures = _collect_failures(run, {**artifacts, "task_states": _read_jsonl_list(run_dir / "task_states.jsonl")})
            all_failures.extend(failures)
            builder.add_text(
                f"failures/{run_id}_failures.json", jsonio.dumps_pretty(failures) + "\n"
            )
            builder.add_text(
                f"failures/{run_id}_failures.csv",
                to_csv_text(
                    FAILURE_COLUMNS,
                    ([item.get("source"), item.get("object_id"), item.get("reason_code"), item.get("detail")] for item in failures),
                ),
            )

            summary_runs.append(
                {
                    "run_id": run_id,
                    "kind": run.get("kind"),
                    "status": run.get("status"),
                    "created_at": run.get("created_at"),
                    "finished_at": run.get("finished_at"),
                    "input_hash": run.get("input_hash"),
                }
            )

        license_items: list[dict[str, Any]] = []
        for case_id, payload in licenses.items():
            license_items.extend(payload["items"])
        builder.add_text("licenses/DATA_LICENSES.md", _data_license_markdown(license_items))
        builder.add_text("licenses/CODE_LICENSE.txt", CODE_LICENSE_TEXT)
        for case_id, payload in licenses.items():
            bundle = payload["bundle"]
            for item in payload["items"]:
                source_id = str(item.get("source_id") or "source")
                builder.add_text(
                    f"licenses/{case_id}_{_slug(source_id)}.json",
                    jsonio.dumps_pretty(item) + "\n",
                )
            case_dir = _case_dir_for(paths, repo, str(bundle.get("case_id") or case_id))
            if case_dir is not None:
                license_dir = case_dir / "licenses"
                if license_dir.is_dir():
                    for path in sorted(license_dir.iterdir()):
                        if path.is_file() and path.stat().st_size <= 5 * 1024 * 1024:
                            builder.add_file(
                                f"licenses/{_slug(case_id)}_files/{_slug(path.stem)}{path.suffix}",
                                path,
                            )

        for scenario_id, snapshot in scenario_snapshots.items():
            builder.add_text(
                f"scenario/{scenario_id}.json",
                jsonio.dumps_pretty(snapshot) + "\n",
            )

        builder.add_text(
            "summary.html",
            render_summary(
                {
                    "export_id": export_id,
                    "created_at": created_at,
                    "package_type": package_type,
                    "recompute_capable": recompute_capable,
                    "missing_for_recompute": missing_for_recompute,
                    "runs": summary_runs,
                    "metric_rows": metric_rows,
                    "failures": all_failures,
                    "licenses": license_items,
                }
            ),
        )

        included_run_ids = [str(run["run_id"]) for run in runs]
        manifest = {
            "export_id": export_id,
            "created_at": created_at,
            "schema_version": "1.0.0",
            "manifest_version": MANIFEST_VERSION,
            "package_type": package_type,
            "recompute_capable": recompute_capable,
            "missing_for_recompute": missing_for_recompute,
            "report_only_runs": report_only_runs,
            "algorithm_versions": algorithm_versions,
            "scenario_snapshots": scenario_snapshots,
            "requested_run_ids": requested_ids,
            "run_ids": included_run_ids,
            "member_count": len(builder.members),
            "members": builder.members,
            "data_licenses": license_items,
            "notes": [
                "导出内容全部来自已落盘运行结果，未重新计算。",
                "数据许可按来源保留；代码许可单独声明。",
                "manifest_version=2：scenario_snapshots 提供完整冻结场景；仅当具备场景快照、"
                "算法版本、任务与输入参数时才标记 recompute_capable=true。",
                "report_only_runs（decision/experiment/benchmark/prepare）随包做成员哈希校验并"
                "作为报告附件保存，不参与离线复算；被其下游仿真引用的 decision 方案可参与复算。",
            ],
        }
        builder.add_text("manifest.json", jsonio.dumps_pretty(manifest) + "\n")
    finally:
        builder.close()

    artifact = repo.register_artifact(
        artifact_id=_artifact_id(),
        filename=zip_path.name,
        rel_path=paths.relative(zip_path),
        bytes_=zip_path.stat().st_size,
        sha256=file_sha256(zip_path),
        media_type=media_type_for(zip_path),
        export_id=export_id,
    )
    result = {
        "export_id": export_id,
        "artifact_id": artifact["artifact_id"],
        "filename": zip_path.name,
        "bytes": artifact["bytes"],
        "sha256": artifact["sha256"],
        "run_ids": included_run_ids,
        "requested_run_ids": requested_ids,
        "manifest_version": MANIFEST_VERSION,
        "package_type": package_type,
        "recompute_capable": recompute_capable,
        "missing_for_recompute": missing_for_recompute,
        "report_only_runs": report_only_runs,
        "created_at": created_at,
        "file_count": len(builder.members),
    }
    jsonio.write_json_exclusive(directory / "export.json", result)
    return result


def _artifact_id() -> str:
    from lowair.storage.ids import new_opaque_id

    return new_opaque_id("art")


def _slug(value: str) -> str:
    safe = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in value)
    return safe[:64] or "source"


def _read_jsonl_list(path: Path) -> list[Any]:
    if not path.is_file():
        return []
    try:
        return list(jsonio.iter_jsonl(path))
    except Exception:  # noqa: BLE001
        return []


def _case_dir_for(paths: DataPaths, repo: Repository, case_id: str) -> Path | None:
    record = repo.get_case(case_id)
    if record and record.get("case_dir"):
        try:
            return decode_path(paths, str(record["case_dir"]))
        except Exception:  # noqa: BLE001
            return None
    return None


__all__ = ["MAX_EXPORT_RUNS", "build_export"]
