"""离线复算入口（D10）：

    python -m lowair.exports.replay <export.zip> --case-bundle <bundle_dir> [--out report.json]

流程（只读、只写系统临时目录，不触碰正式 data 根）：
1. ``inspect_export`` 完整核验 ZIP 成员名、大小与 sha256（篡改/缺成员/未登记成员直接拒绝）；
2. 解包到干净临时目录，读取完整冻结 ``Scenario`` 快照、任务集、网络/方案/仿真结果与参数；
3. 用 ``--case-bundle`` 指定的案例包目录（含 ``manifest.json``、``raw/*.json`` 原始分页、
   ``normalized/buildings.geojson``、``normalized/demand_cells.geojson``）重建：
   ``extract_roof_faces → screen_sites → stratify_candidates → match_receivers``，
   并核对 candidate_set_hash / receiver_map_hash 与场景快照一致；
4. 用 routing 服务重建网络，与导出网络比较候选/接收点/路线/边/eligible 数及签名；
5. 如导出含 siting 方案，按导出参数同配置重解并比较 selected_sites / coverage_ratio；
6. 对导出的冻结任务集核对内容 hash，并重跑任务生成与 ``run_simulation``，
   比较 delivered/on_time/rejected/unfinished/released 等指标与事件数。

输出 report JSON：``{ok, checks: [{name, expected, actual, within_tolerance, tolerance}], tolerances, ...}``；
退出码 0 表示全部检查通过，1 表示失败或输入错误。
"""

from __future__ import annotations

import argparse
import inspect
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

from lowair.hashing import stable_hash
from lowair.jobs import services
from lowair.schemas import (
    Building,
    DemandCell,
    LowairError,
    NetworkResult,
    RdGeometry,
    Receiver,
    Scenario,
    SimulationConfig,
    SimulationResult,
    Site,
    SitingAlgorithm,
    Solution,
    TaskSet,
)
from lowair.storage import jsonio
from lowair.storage.hashing_bridge import file_sha256

from .importer import ExportPackage, inspect_export
from .zipguard import ZipGuardError, extract_zip

DEFAULT_RECEIVER_MAX_DISTANCE_M = 100.0
TOLERANCES: dict[str, float] = {
    "siting_coverage_ratio_abs": 1e-6,
    "siting_float_abs": 1e-6,
    "simulation_float_abs": 1e-9,
    "count_exact": 0.0,
    "hash_exact": 0.0,
}
SIMULATION_METRIC_KEYS = (
    "released",
    "delivered",
    "on_time",
    "rejected",
    "overdue",
    "unfinished",
    "local_delivered",
    "flight_delivered",
    "completion_rate",
    "on_time_rate",
    "mean_delivery_s",
    "p90_delivery_s",
    "peak_queue",
    "total_drones",
    "not_released",
)


class ReplayError(RuntimeError):
    """复算输入不完整、依赖缺失或数据不一致时的清晰错误。"""


# --------------------------------------------------------------------- 基础工具
def _read_json_file(path: Path) -> Any:
    try:
        return jsonio.read_json(path)
    except Exception as exc:  # noqa: BLE001
        raise ReplayError(f"invalid JSON file {path.name}: {type(exc).__name__}: {exc}") from exc


def _read_member_json(root: Path, relative: str) -> Any:
    path = root / relative
    if not path.is_file():
        raise ReplayError(f"export member missing after extraction: {relative}")
    try:
        return jsonio.read_json(path)
    except Exception as exc:  # noqa: BLE001
        raise ReplayError(f"export member is not valid JSON: {relative}: {exc}") from exc


def _read_member_jsonl(root: Path, relative: str) -> list[Any] | None:
    path = root / relative
    if not path.is_file():
        return None
    rows: list[Any] = []
    try:
        with path.open("r", encoding="utf-8") as handle:
            for line in handle:
                text = line.strip()
                if text:
                    rows.append(jsonio.loads_strict(text))
    except Exception as exc:  # noqa: BLE001
        raise ReplayError(f"export member is not valid JSONL: {relative}: {exc}") from exc
    return rows


def _as_model(model_cls: Any, value: Any, what: str) -> Any:
    if isinstance(value, model_cls):
        return value
    try:
        return model_cls.model_validate(value)
    except Exception as exc:  # noqa: BLE001
        raise ReplayError(f"{what} does not match {model_cls.__name__}: {exc}") from exc


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _within(expected: Any, actual: Any, tolerance: float) -> bool:
    if expected is None or actual is None:
        return expected is None and actual is None
    if isinstance(expected, bool) or isinstance(actual, bool):
        return isinstance(expected, bool) and isinstance(actual, bool) and expected == actual
    if _is_number(expected) and _is_number(actual):
        return abs(float(expected) - float(actual)) <= float(tolerance)
    return expected == actual


def _check(
    checks: list[dict[str, Any]],
    name: str,
    expected: Any,
    actual: Any,
    *,
    tolerance: float = 0.0,
) -> bool:
    ok = _within(expected, actual, tolerance)
    checks.append(
        {
            "name": name,
            "expected": expected,
            "actual": actual,
            "within_tolerance": bool(ok),
            "tolerance": float(tolerance),
        }
    )
    return ok


def _current_algorithm_versions() -> dict[str, Any]:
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


def _planning_sla_s(scenario: Scenario) -> float:
    override = scenario.planning_sla_s
    if override is not None:
        try:
            value = float(override)
        except (TypeError, ValueError):
            value = None
        if value is not None and value > 0.0:
            return value
    try:
        from lowair.storage.settings import DEFAULT_PLANNING_SLA_S

        return float(DEFAULT_PLANNING_SLA_S)
    except Exception:  # noqa: BLE001
        return 3600.0


def _receiver_max_distance_m() -> float:
    try:
        from lowair.presets import RECEIVER_MAX_DISTANCE_M

        return float(RECEIVER_MAX_DISTANCE_M)
    except Exception:  # noqa: BLE001
        return DEFAULT_RECEIVER_MAX_DISTANCE_M


# ------------------------------------------------------------------ 案例包读取
def _verify_declared_files(bundle_dir: Path, manifest: dict[str, Any]) -> None:
    layers = manifest.get("layers")
    if isinstance(layers, dict):
        for layer_name, entry in sorted(layers.items()):
            if not isinstance(entry, dict) or not entry.get("path"):
                continue
            rel = str(entry["path"])
            path = bundle_dir / rel
            if not path.is_file():
                raise ReplayError(f"case bundle layer file missing: {rel} ({layer_name})")
            expected_bytes = entry.get("bytes")
            if isinstance(expected_bytes, int) and not isinstance(expected_bytes, bool):
                if path.stat().st_size != expected_bytes:
                    raise ReplayError(f"case bundle layer file size mismatch: {rel}")
            expected_sha = entry.get("sha256")
            if isinstance(expected_sha, str) and expected_sha:
                if file_sha256(path) != expected_sha:
                    raise ReplayError(f"case bundle layer file sha256 mismatch: {rel}")
    for entry in manifest.get("raw_files") or []:
        if not isinstance(entry, dict) or not entry.get("raw_path"):
            continue
        rel = str(entry["raw_path"])
        path = bundle_dir / rel
        if not path.is_file():
            raise ReplayError(f"case bundle raw file missing: {rel}")
        expected_bytes = entry.get("bytes")
        if isinstance(expected_bytes, int) and not isinstance(expected_bytes, bool):
            if path.stat().st_size != expected_bytes:
                raise ReplayError(f"case bundle raw file size mismatch: {rel}")
        expected_sha = entry.get("sha256")
        if isinstance(expected_sha, str) and expected_sha:
            if file_sha256(path) != expected_sha:
                raise ReplayError(f"case bundle raw file sha256 mismatch: {rel}")


def _load_case_bundle_dir(bundle_dir: Path) -> dict[str, Any]:
    bundle_dir = Path(bundle_dir)
    if not bundle_dir.is_dir():
        raise ReplayError(f"case bundle directory not found: {bundle_dir}")
    manifest_path = bundle_dir / "manifest.json"
    if not manifest_path.is_file():
        raise ReplayError(f"case bundle manifest.json missing: {manifest_path}")
    manifest = _read_json_file(manifest_path)
    if not isinstance(manifest, dict):
        raise ReplayError("case bundle manifest.json must be an object")
    case_id = str(manifest.get("case_id") or bundle_dir.name)
    bundle_hash = manifest.get("bundle_hash")
    if not isinstance(bundle_hash, str) or not bundle_hash:
        raise ReplayError("case bundle manifest.json has no bundle_hash")
    bbox = manifest.get("bbox_rd")
    if not isinstance(bbox, list) or len(bbox) != 4 or not all(_is_number(v) for v in bbox):
        raise ReplayError("case bundle manifest.json has invalid bbox_rd")
    _verify_declared_files(bundle_dir, manifest)

    layers = manifest.get("layers") if isinstance(manifest.get("layers"), dict) else {}

    def _layer_rel(layer: str, default: str) -> str:
        entry = layers.get(layer)
        if isinstance(entry, dict) and entry.get("path"):
            return str(entry["path"])
        return default

    buildings_path = bundle_dir / _layer_rel("buildings", "normalized/buildings.geojson")
    cells_path = bundle_dir / _layer_rel("demand_cells", "normalized/demand_cells.geojson")
    if not buildings_path.is_file():
        raise ReplayError(f"case bundle buildings layer missing: {buildings_path.name}")
    if not cells_path.is_file():
        raise ReplayError(f"case bundle demand cells layer missing: {cells_path.name}")

    raw_entries = [
        entry
        for entry in (manifest.get("raw_files") or [])
        if isinstance(entry, dict) and entry.get("role") == "cityjson_page"
    ]
    if not raw_entries:
        raise ReplayError("case bundle manifest.json lists no cityjson_page raw files")
    raw_entries.sort(
        key=lambda item: (
            item.get("page_index") is None,
            item.get("page_index") or 0,
            str(item.get("raw_path")),
        )
    )
    raw_paths = [bundle_dir / str(entry["raw_path"]) for entry in raw_entries]
    missing_raw = [str(path) for path in raw_paths if not path.is_file()]
    if missing_raw:
        raise ReplayError("case bundle raw CityJSON pages missing: " + ", ".join(missing_raw[:5]))

    buildings_payload = _read_json_file(buildings_path)
    cells_payload = _read_json_file(cells_path)
    if not isinstance(buildings_payload, dict) or not isinstance(cells_payload, dict):
        raise ReplayError("case bundle normalized GeoJSON layers must be FeatureCollections")
    buildings: list[Building] = []
    try:
        for feature in buildings_payload.get("features", []):
            properties = feature.get("properties") or {}
            buildings.append(
                Building(
                    building_id=str(properties["building_id"]),
                    footprint_rd=RdGeometry(**feature["geometry"]),
                    ground_nap_m=properties.get("ground_nap_m"),
                    roof_max_nap_m=properties.get("roof_max_nap_m"),
                    source_year=properties.get("source_year"),
                    quality_flags=list(properties.get("quality_flags") or []),
                    source_feature_id=str(
                        properties.get("source_feature_id") or properties["building_id"]
                    ),
                )
            )
        cells: list[DemandCell] = []
        for feature in cells_payload.get("features", []):
            properties = feature.get("properties") or {}
            cells.append(
                DemandCell(
                    cell_id=str(properties["cell_id"]),
                    polygon_rd=RdGeometry(**feature["geometry"]),
                    year=int(properties["year"]),
                    population_count=properties.get("population_count"),
                    housing_count=properties.get("housing_count"),
                    unknown_fields=list(properties.get("unknown_fields") or []),
                    clip_fraction=float(properties["clip_fraction"]),
                    demand_weight=float(properties["demand_weight"]),
                    receiver_id=properties.get("receiver_id"),
                )
            )
    except Exception as exc:  # noqa: BLE001
        raise ReplayError(f"case bundle normalized layers could not be loaded: {exc}") from exc
    return {
        "case_id": case_id,
        "bundle_hash": bundle_hash,
        "bbox_rd": [float(value) for value in bbox],
        "buildings": buildings,
        "cells": cells,
        "raw_paths": raw_paths,
    }


# ---------------------------------------------------------------- 复算核心步骤
def _call_match_receivers(
    cells: list[DemandCell],
    faces: list[Any],
    buildings: list[Building],
    scenario: Scenario,
) -> tuple[list[Receiver], list[DemandCell]]:
    """兼容 D2 新签名（buildings/route_config 关键字）与旧三参数签名。"""
    function = services.resolve("match_receivers")
    limit = _receiver_max_distance_m()
    kwargs: dict[str, Any] = {}
    try:
        signature = inspect.signature(function)
        parameters = signature.parameters
        accepts_kwargs = any(
            parameter.kind == inspect.Parameter.VAR_KEYWORD for parameter in parameters.values()
        )
        if "buildings" in parameters or accepts_kwargs:
            kwargs["buildings"] = buildings
        if "route_config" in parameters or accepts_kwargs:
            kwargs["route_config"] = scenario.route_config
    except (TypeError, ValueError):
        kwargs = {}
    if kwargs:
        try:
            result = function(cells, faces, limit, **kwargs)
        except TypeError:
            result = function(cells, faces, limit)
    else:
        result = function(cells, faces, limit)
    try:
        raw_receivers, raw_cells = result
    except Exception as exc:  # noqa: BLE001
        raise ReplayError(f"match_receivers returned invalid result: {exc}") from exc
    receivers = [_as_model(Receiver, item, "matched receiver") for item in raw_receivers]
    matched_cells = [_as_model(DemandCell, item, "matched cell") for item in raw_cells]
    return receivers, matched_cells


def _rebuild_scenario_contexts(
    root: Path,
    scenarios: dict[str, Scenario],
    parameters: dict[str, dict[str, Any]],
    case: dict[str, Any],
    checks: list[dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    contexts: dict[str, dict[str, Any]] = {}
    for scenario_id, scenario in scenarios.items():
        exported_case_id = None
        for payload in parameters.values():
            if str(payload.get("scenario_id") or "") == scenario_id and payload.get("case_id"):
                exported_case_id = str(payload["case_id"])
                break
        if exported_case_id is not None:
            _check(
                checks,
                f"scenario:{scenario_id}:case_id",
                exported_case_id,
                case["case_id"],
                tolerance=0.0,
            )
        case_id = exported_case_id or case["case_id"]
        _check(
            checks,
            f"scenario:{scenario_id}:case_hash",
            scenario.case_hash,
            case["bundle_hash"],
        )

        faces = services.invoke("extract_roof_faces", case["raw_paths"], case["buildings"])
        faces = list(faces)
        sites = list(
            services.invoke("screen_sites", faces, case["buildings"], scenario.route_config)
        )
        candidates_raw = list(
            services.invoke(
                "stratify_candidates",
                sites,
                int(scenario.siting_config.candidate_cap),
                list(scenario.siting_config.forced_sites),
            )
        )
        candidates = [_as_model(Site, item, "rebuilt candidate") for item in candidates_raw]
        candidate_rows = [candidate.model_dump(mode="json") for candidate in candidates]
        _check(
            checks,
            f"scenario:{scenario_id}:candidate_set_hash",
            scenario.candidate_set_hash,
            stable_hash(candidate_rows),
        )

        receivers, matched_cells = _call_match_receivers(
            case["cells"], faces, case["buildings"], scenario
        )
        receiver_rows = [receiver.model_dump(mode="json") for receiver in receivers]
        cell_rows = [cell.model_dump(mode="json") for cell in matched_cells]
        _check(
            checks,
            f"scenario:{scenario_id}:receiver_map_hash",
            scenario.receiver_map_hash,
            stable_hash(receiver_rows, [row.get("cell_id") for row in cell_rows]),
        )

        receiver_by_cell: dict[str, str] = {}
        for receiver in receivers:
            for cell_id in receiver.matched_cells or []:
                receiver_by_cell[str(cell_id)] = receiver.receiver_id
        cells_for_network = [
            cell.model_copy(update={"receiver_id": receiver_by_cell[cell.cell_id]})
            if cell.receiver_id is None and cell.cell_id in receiver_by_cell
            else cell
            for cell in case["cells"]
        ]
        contexts[scenario_id] = {
            "scenario": scenario,
            "case_id": case_id,
            "faces": faces,
            "candidates": candidates,
            "receivers": receivers,
            "cells": case["cells"],
            "cells_for_network": cells_for_network,
        }
    return contexts


def _route_signature(routes: list[Any]) -> str:
    rows: list[list[Any]] = []
    for route in routes:
        if hasattr(route, "model_dump"):
            route = route.model_dump(mode="json")
        rows.append(
            [
                route.get("route_id"),
                route.get("from_id"),
                route.get("to_id"),
                str(route.get("policy")),
                str(route.get("model_status")),
            ]
        )
    rows.sort(key=lambda item: [str(value) for value in item])
    return stable_hash(rows)


def _edge_signature(edges: list[Any]) -> str:
    rows: list[list[Any]] = []
    for edge in edges:
        if hasattr(edge, "model_dump"):
            edge = edge.model_dump(mode="json")
        rows.append(
            [
                edge.get("candidate_id"),
                edge.get("cell_id"),
                edge.get("receiver_id"),
                str(edge.get("service_mode")),
                edge.get("outbound_id"),
                edge.get("return_id"),
                bool(edge.get("eligible")),
                sorted(str(code) for code in (edge.get("reason_codes") or [])),
            ]
        )
    rows.sort(key=lambda item: [str(value) for value in item])
    return stable_hash(rows)


def _ids_signature(rows: list[dict[str, Any]], key: str) -> str:
    return stable_hash(sorted(str(row.get(key)) for row in rows))


# ------------------------------------------------------------------- 主入口
def _rebuild_networks(
    root: Path,
    parameters: dict[str, dict[str, Any]],
    scenarios: dict[str, Scenario],
    contexts: dict[str, dict[str, Any]],
    checks: list[dict[str, Any]],
) -> dict[str, NetworkResult]:
    networks: dict[str, NetworkResult] = {}
    for run_id, payload in parameters.items():
        if str(payload.get("kind")) != "network":
            continue
        scenario_id = str(payload.get("scenario_id") or "")
        scenario = scenarios.get(scenario_id)
        context = contexts.get(scenario_id)
        if scenario is None or context is None:
            raise ReplayError(f"network run {run_id}: scenario snapshot missing for {scenario_id}")
        result = services.invoke(
            "build_network",
            scenario.scenario_id,
            context["case_id"],
            list(context.get("bbox_rd") or []),
            context["buildings"],
            context["cells_for_network"],
            context["candidates"],
            context["receivers"],
            scenario.route_config,
            scenario.aircraft_config,
            scenario.weather_snapshot,
            scenario.goods_config.mass_kg_assumed,
            _planning_sla_s(scenario),
        )
        network = _as_model(NetworkResult, result, f"rebuilt network for run {run_id}")
        networks[run_id] = network
        exported_sites = _read_member_json(root, f"candidates/{run_id}_sites.json")
        exported_receivers = _read_member_json(root, f"candidates/{run_id}_receivers.json")
        exported_routes = _read_member_jsonl(root, f"routes/{run_id}_routes.jsonl") or []
        exported_edges = _read_member_jsonl(root, f"routes/{run_id}_edges.jsonl") or []
        if not isinstance(exported_sites, list) or not isinstance(exported_receivers, list):
            raise ReplayError(f"export candidates/receivers for run {run_id} must be lists")
        _check(
            checks,
            f"network:{run_id}:candidate_count",
            len(exported_sites),
            len(network.candidates),
            tolerance=TOLERANCES["count_exact"],
        )
        _check(
            checks,
            f"network:{run_id}:candidate_ids",
            _ids_signature(exported_sites, "site_id"),
            stable_hash(sorted(site.site_id for site in network.candidates)),
        )
        _check(
            checks,
            f"network:{run_id}:receiver_count",
            len(exported_receivers),
            len(network.receivers),
            tolerance=TOLERANCES["count_exact"],
        )
        _check(
            checks,
            f"network:{run_id}:receiver_ids",
            _ids_signature(exported_receivers, "receiver_id"),
            stable_hash(sorted(receiver.receiver_id for receiver in network.receivers)),
        )
        _check(
            checks,
            f"network:{run_id}:route_count",
            len(exported_routes),
            len(network.routes),
            tolerance=TOLERANCES["count_exact"],
        )
        _check(
            checks,
            f"network:{run_id}:route_signature",
            _route_signature(exported_routes),
            _route_signature(list(network.routes)),
        )
        _check(
            checks,
            f"network:{run_id}:edge_count",
            len(exported_edges),
            len(network.edges),
            tolerance=TOLERANCES["count_exact"],
        )
        _check(
            checks,
            f"network:{run_id}:eligible_edge_count",
            sum(1 for edge in exported_edges if edge.get("eligible")),
            sum(1 for edge in network.edges if edge.eligible),
            tolerance=TOLERANCES["count_exact"],
        )
        _check(
            checks,
            f"network:{run_id}:edge_signature",
            _edge_signature(exported_edges),
            _edge_signature(list(network.edges)),
        )
    return networks


def _collect_exported_artifacts(
    root: Path, parameters: dict[str, dict[str, Any]]
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    solutions: dict[str, dict[str, Any]] = {}
    task_sets: dict[str, dict[str, Any]] = {}
    simulations: dict[str, dict[str, Any]] = {}
    decision_solutions: list[tuple[str, dict[str, Any], str]] = []
    for run_id, payload in parameters.items():
        solution_path = root / f"results/{run_id}_solution.json"
        if solution_path.is_file():
            solution = _as_model(
                Solution, _read_member_json(root, f"results/{run_id}_solution.json"), "exported solution"
            )
            params = payload.get("params") if isinstance(payload.get("params"), dict) else {}
            network_run_id = params.get("network_run_id")
            solutions[solution.solution_id] = {
                "solution": solution,
                "run_id": run_id,
                "network_run_id": str(network_run_id) if network_run_id else None,
            }
        decision_path = root / f"results/{run_id}_decision.json"
        if decision_path.is_file():
            decision_payload = _read_member_json(root, f"results/{run_id}_decision.json")
            raw_solution = decision_payload.get("solution") if isinstance(decision_payload, dict) else None
            if isinstance(raw_solution, dict):
                decision_solution = _as_model(
                    Solution, raw_solution, f"exported decision solution for run {run_id}"
                )
                decision_solutions.append(
                    (
                        run_id,
                        {"solution": decision_solution, "run_id": run_id},
                        str(decision_payload.get("parent_solution_id") or ""),
                    )
                )
        task_set_path = root / f"results/{run_id}_task_set.json"
        if task_set_path.is_file():
            task_set = _as_model(
                TaskSet, _read_member_json(root, f"results/{run_id}_task_set.json"), "exported task set"
            )
            task_sets[task_set.task_set_id] = {
                "task_set": task_set,
                "run_id": run_id,
                "parameters": payload,
            }
        simulation_path = root / f"results/{run_id}_simulation.json"
        if simulation_path.is_file():
            summary = _read_member_json(root, f"results/{run_id}_simulation.json")
            if not isinstance(summary, dict):
                raise ReplayError(f"exported simulation summary must be an object: run {run_id}")
            simulations[run_id] = {"summary": summary, "parameters": payload}
    for run_id, entry, parent_solution_id in decision_solutions:
        solution = entry["solution"]
        target = solutions.get(solution.solution_id)
        if target is None:
            target = entry
            solutions[solution.solution_id] = target
        if target.get("network_run_id"):
            continue
        parent_entry = solutions.get(parent_solution_id)
        network_run_id = parent_entry.get("network_run_id") if parent_entry else None
        if not network_run_id:
            network_run_id = (solution.stage_status or {}).get("network_run_id")
        if not network_run_id:
            raise ReplayError(
                f"decision run {run_id}: cannot resolve network run for derived solution "
                f"{solution.solution_id!r}"
            )
        target["network_run_id"] = str(network_run_id)
    return solutions, task_sets, simulations


def _check_siting_runs(
    root: Path,
    parameters: dict[str, dict[str, Any]],
    scenarios: dict[str, Scenario],
    networks: dict[str, NetworkResult],
    checks: list[dict[str, Any]],
) -> None:
    for run_id, payload in parameters.items():
        if str(payload.get("kind")) != "siting":
            continue
        relative = f"results/{run_id}_solution.json"
        if not (root / relative).is_file():
            raise ReplayError(f"siting run {run_id}: exported solution missing ({relative})")
        exported_solution = _as_model(
            Solution, _read_member_json(root, relative), f"exported solution for run {run_id}"
        )
        params = payload.get("params") if isinstance(payload.get("params"), dict) else {}
        network_run_id = str(params.get("network_run_id") or "")
        network = networks.get(network_run_id)
        scenario_id = str(payload.get("scenario_id") or "")
        scenario = scenarios.get(scenario_id)
        if network is None:
            raise ReplayError(
                f"siting run {run_id}: parent network run {network_run_id!r} was not rebuilt"
            )
        if scenario is None:
            raise ReplayError(f"siting run {run_id}: scenario snapshot missing for {scenario_id}")
        algorithm = SitingAlgorithm(str(params.get("algorithm")))
        k = int(params.get("k"))
        budget_value = params.get("budget_assumed")
        budget = None if budget_value is None else float(budget_value)
        result = services.invoke(
            "solve",
            network,
            algorithm,
            k,
            scenario.siting_config,
            budget,
            int(scenario.seed),
        )
        recomputed = _as_model(Solution, result, f"resolved solution for run {run_id}")
        _check(
            checks,
            f"siting:{run_id}:selected_sites",
            sorted(str(site) for site in exported_solution.selected_sites),
            sorted(str(site) for site in recomputed.selected_sites),
        )
        _check(
            checks,
            f"siting:{run_id}:coverage_ratio",
            float(exported_solution.coverage_metrics.coverage_ratio),
            float(recomputed.coverage_metrics.coverage_ratio),
            tolerance=TOLERANCES["siting_coverage_ratio_abs"],
        )
        _check(
            checks,
            f"siting:{run_id}:assignment_count",
            len(exported_solution.assignments),
            len(recomputed.assignments),
            tolerance=TOLERANCES["count_exact"],
        )


def _check_task_sets(
    parameters: dict[str, dict[str, Any]],
    task_sets: dict[str, dict[str, Any]],
    scenarios: dict[str, Scenario],
    contexts: dict[str, dict[str, Any]],
    checks: list[dict[str, Any]],
) -> None:
    try:
        from lowair.simulation.tasks import compute_task_set_hash
    except Exception:  # noqa: BLE001
        compute_task_set_hash = None  # type: ignore[assignment]
    for entry in task_sets.values():
        task_set: TaskSet = entry["task_set"]
        run_id = entry["run_id"]
        payload = entry["parameters"]
        if compute_task_set_hash is not None:
            digest = compute_task_set_hash(task_set.tasks)
            _check(checks, f"task_set:{run_id}:content_hash", task_set.hash, digest)
            _check(
                checks,
                f"task_set:{run_id}:task_set_id",
                task_set.task_set_id,
                f"TS-{digest[:16]}",
            )
        scenario_id = str(payload.get("scenario_id") or task_set.scenario_id)
        scenario = scenarios.get(scenario_id)
        context = contexts.get(scenario_id)
        if scenario is None or context is None:
            raise ReplayError(f"task set run {run_id}: scenario snapshot missing for {scenario_id}")
        params = payload.get("params") if isinstance(payload.get("params"), dict) else {}
        orders = params.get("orders_per_100_residents_per_day")
        seed = params.get("seed")
        if orders is None or seed is None:
            raise ReplayError(f"task set run {run_id}: export parameters lack orders/seed")
        result = services.invoke(
            "generate_task_set",
            scenario.scenario_id,
            context["case_id"],
            context["cells"],
            float(orders),
            int(seed),
            scenario.goods_config.mass_kg_assumed,
            scenario.goods_config.volume_cm3_assumed,
            scenario.simulation_config.release_window_s,
            _planning_sla_s(scenario),
        )
        recomputed = _as_model(TaskSet, result, f"regenerated task set for run {run_id}")
        _check(checks, f"task_set:{run_id}:regenerated_hash", task_set.hash, recomputed.hash)
        _check(
            checks,
            f"task_set:{run_id}:regenerated_task_set_id",
            task_set.task_set_id,
            recomputed.task_set_id,
        )


def _check_simulations(
    root: Path,
    scenarios: dict[str, Scenario],
    networks: dict[str, NetworkResult],
    solutions: dict[str, dict[str, Any]],
    task_sets: dict[str, dict[str, Any]],
    simulations: dict[str, dict[str, Any]],
    checks: list[dict[str, Any]],
) -> None:
    for run_id, entry in simulations.items():
        summary: dict[str, Any] = entry["summary"]
        payload: dict[str, Any] = entry["parameters"]
        params = payload.get("params") if isinstance(payload.get("params"), dict) else {}
        scenario_id = str(summary.get("scenario_id") or payload.get("scenario_id") or "")
        scenario = scenarios.get(scenario_id)
        if scenario is None:
            raise ReplayError(f"simulation run {run_id}: scenario snapshot missing for {scenario_id}")
        solution_id = str(summary.get("solution_id") or params.get("solution_id") or "")
        task_set_id = str(summary.get("task_set_id") or params.get("task_set_id") or "")
        solution_entry = solutions.get(solution_id)
        task_entry = task_sets.get(task_set_id)
        if solution_entry is None:
            raise ReplayError(
                f"simulation run {run_id}: solution {solution_id!r} not included in export"
            )
        if task_entry is None:
            raise ReplayError(
                f"simulation run {run_id}: task set {task_set_id!r} not included in export"
            )
        network_run_id = solution_entry.get("network_run_id")
        network = networks.get(str(network_run_id)) if network_run_id else None
        if network is None:
            raise ReplayError(
                f"simulation run {run_id}: network run {network_run_id!r} for solution {solution_id!r} was not rebuilt"
            )
        exported_config = summary.get("config")
        if not isinstance(exported_config, dict):
            raise ReplayError(f"simulation run {run_id}: exported simulation has no config")
        config = _as_model(SimulationConfig, exported_config, f"simulation config for run {run_id}")
        result = services.invoke(
            "simulate",
            scenario.scenario_id,
            solution_entry["solution"],
            network,
            task_entry["task_set"],
            config,
            scenario.aircraft_config,
        )
        recomputed = _as_model(SimulationResult, result, f"recomputed simulation for run {run_id}")
        exported_metrics = summary.get("metrics")
        if not isinstance(exported_metrics, dict):
            raise ReplayError(f"simulation run {run_id}: exported simulation has no metrics")
        recomputed_metrics = recomputed.metrics.model_dump(mode="json")
        for key in SIMULATION_METRIC_KEYS:
            if key not in exported_metrics and key not in recomputed_metrics:
                continue
            expected = exported_metrics.get(key)
            actual = recomputed_metrics.get(key)
            is_int_pair = (
                isinstance(expected, int)
                and not isinstance(expected, bool)
                and isinstance(actual, int)
                and not isinstance(actual, bool)
            )
            tolerance = (
                TOLERANCES["count_exact"] if is_int_pair else TOLERANCES["simulation_float_abs"]
            )
            _check(
                checks,
                f"simulation:{run_id}:metrics.{key}",
                expected,
                actual,
                tolerance=tolerance,
            )
        exported_events = _read_member_jsonl(root, f"events/{run_id}_events.jsonl")
        if exported_events is None:
            raise ReplayError(f"simulation run {run_id}: exported events file missing")
        _check(
            checks,
            f"simulation:{run_id}:event_count",
            len(exported_events),
            len(recomputed.events),
            tolerance=TOLERANCES["count_exact"],
        )
        result_path = root / f"results/{run_id}_result.json"
        if result_path.is_file():
            exported_result = _read_member_json(root, f"results/{run_id}_result.json")
            if isinstance(exported_result, dict) and isinstance(
                exported_result.get("event_count"), int
            ):
                _check(
                    checks,
                    f"simulation:{run_id}:exported_event_count_matches_events",
                    exported_result["event_count"],
                    len(exported_events),
                    tolerance=TOLERANCES["count_exact"],
                )


def run_replay(export_path: Path | str, case_bundle_dir: Path | str) -> dict[str, Any]:
    """在干净临时目录中离线复算导出包并返回报告 dict；任何输入问题抛 ReplayError/ZipGuardError。"""
    package: ExportPackage = inspect_export(Path(export_path))
    if package.manifest_version != "2" or not package.scenario_snapshots:
        raise ReplayError(
            "export package has no scenario_snapshots; report package is not recompute_capable "
            f"(package_type={package.package_type}); 结果报告包不可作为复算包，请重新导出包含冻结场景的复算包"
        )
    if not package.recompute_capable:
        reasons = "; ".join(package.missing_for_recompute[:5]) or "manifest recompute_capable=false"
        raise ReplayError(f"export package is not marked recompute_capable: {reasons}")
    case = _load_case_bundle_dir(Path(case_bundle_dir))

    checks: list[dict[str, Any]] = []
    manifest_versions = package.manifest.get("algorithm_versions")
    if isinstance(manifest_versions, dict):
        current_versions = _current_algorithm_versions()
        for key in ("routing", "siting", "task_generator", "simulation_engine"):
            if key not in manifest_versions and not current_versions.get(key):
                continue
            _check(
                checks,
                f"export:algorithm_versions.{key}",
                manifest_versions.get(key),
                current_versions.get(key),
            )
    else:
        _check(checks, "export:algorithm_versions", "object", type(manifest_versions).__name__)

    scenarios: dict[str, Scenario] = {}
    for scenario_id, snapshot in package.scenario_snapshots.items():
        scenarios[str(scenario_id)] = _as_model(
            Scenario, snapshot, f"scenario snapshot {scenario_id}"
        )

    with tempfile.TemporaryDirectory(prefix="lowair-replay-") as temp_dir:
        root = Path(temp_dir)
        extract_zip(package.path, root)

        for scenario_id in scenarios:
            member = _read_member_json(root, f"scenario/{scenario_id}.json")
            _check(
                checks,
                f"scenario:{scenario_id}:snapshot_member_matches_manifest",
                stable_hash(package.scenario_snapshots[str(scenario_id)]),
                stable_hash(member),
            )

        parameters: dict[str, dict[str, Any]] = {}
        for run_id in package.run_ids:
            relative = f"parameters/{run_id}.json"
            payload = _read_member_json(root, relative)
            if not isinstance(payload, dict):
                raise ReplayError(f"export parameters/{run_id}.json must be an object")
            parameters[run_id] = payload

        contexts = _rebuild_scenario_contexts(root, scenarios, parameters, case, checks)
        for context in contexts.values():
            context["buildings"] = case["buildings"]
            context["bbox_rd"] = case["bbox_rd"]
        networks = _rebuild_networks(root, parameters, scenarios, contexts, checks)
        solutions, task_sets, simulations = _collect_exported_artifacts(root, parameters)
        _check_siting_runs(root, parameters, scenarios, networks, checks)
        _check_task_sets(parameters, task_sets, scenarios, contexts, checks)
        _check_simulations(root, scenarios, networks, solutions, task_sets, simulations, checks)

    failed = [check["name"] for check in checks if not check["within_tolerance"]]
    ok = bool(checks) and not failed
    return {
        "ok": ok,
        "export_id": package.export_id,
        "package_type": package.package_type,
        "recompute_capable": package.recompute_capable,
        "report_only_runs": package.report_only_runs,
        "case_bundle": str(Path(case_bundle_dir)),
        "tolerances": dict(TOLERANCES),
        "check_count": len(checks),
        "failed_checks": failed,
        "checks": checks,
    }


def _write_report(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
        encoding="utf-8",
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m lowair.exports.replay",
        description="低空物流导出包离线复算（只读导出包与案例包，写入系统临时目录）",
    )
    parser.add_argument("export", help="导出 ZIP 路径（build_export 产物）")
    parser.add_argument(
        "--case-bundle",
        required=True,
        help="案例包目录（含 manifest.json、raw/*.json、normalized/buildings.geojson、normalized/demand_cells.geojson）",
    )
    parser.add_argument("--out", default=None, help="将 report JSON 写到该路径")
    args = parser.parse_args(argv)
    try:
        report = run_replay(args.export, args.case_bundle)
    except (ReplayError, ZipGuardError, LowairError, OSError, ValueError) as exc:
        if args.out:
            _write_report(
                Path(args.out),
                {"ok": False, "error": {"type": type(exc).__name__, "message": str(exc)}},
            )
        print(f"replay failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    if args.out:
        _write_report(Path(args.out), report)
    else:
        print(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False))
    if report["ok"]:
        print(f"replay ok: {report['check_count']} checks passed", file=sys.stderr)
    else:
        print(
            f"replay FAILED: {len(report['failed_checks'])}/{report['check_count']} checks failed: "
            f"{report['failed_checks'][:5]}",
            file=sys.stderr,
        )
    return 0 if report["ok"] else 1


if __name__ == "__main__":  # pragma: no cover - CLI 入口
    raise SystemExit(main())


__all__ = ["ReplayError", "TOLERANCES", "main", "run_replay"]
