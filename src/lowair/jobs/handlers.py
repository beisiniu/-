"""各 RunKind 的处理器：编排其他模块的冻结接口，并把结果落盘。

原则：
- 服务调用一律惰性（``jobs.services``），模块缺失时抛 UNSUPPORTED_CAPABILITY，
  由 worker 记为作业失败，绝不 500、绝不伪造成功。
- 调用一律按 ``lowair.interfaces`` 的**位置参数顺序**，避免其他角色参数命名差异。
- 业务结果（NO_PATH、NO_RECEIVER、SOLVER_LIMIT 等）是结果或作业失败原因，不是 500。
- 每个阶段都写 ``ctx.check_cancelled()``；已落盘的子结果在取消后保留。
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
import re
import statistics
from typing import Any

from lowair.schemas import (
    BenchmarkResult,
    Capability,
    CaseBundle,
    DecisionResult,
    DemandCell,
    ErrorCode,
    EvidenceStatus,
    LowairError,
    NetworkResult,
    Receiver,
    RoutePolicy,
    RunKind,
    Scenario,
    Site,
    SitingAlgorithm,
    SimulationResult,
    Solution,
    SolverStatus,
    TaskSet,
)
from lowair.schemas.api import (
    BenchmarkRunRequest,
    DecisionRunRequest,
    ExperimentRunRequest,
    NetworkRunRequest,
    PrepareRunRequest,
    SimulationRunRequest,
    SitingRunRequest,
    TaskSetRequest,
)
from lowair.storage import jsonio
from lowair.storage.hashing_bridge import stable_hash
from lowair.storage.layers import discover_case_dir, encode_path, register_case_layers
from lowair.storage.paths import DataPaths
from lowair.storage.repository import Repository

from . import services
from .context import JobCancelled, JobContext
from .registry import register

try:  # 与其他角色共享的教学默认参数（缺失时退回本地常量）
    from lowair.presets import ORDERS_PER_100_RESIDENTS_PER_DAY as DEFAULT_ORDERS_PER_100_RESIDENTS_PER_DAY
except Exception:  # noqa: BLE001
    DEFAULT_ORDERS_PER_100_RESIDENTS_PER_DAY = 5.0

REQUIRED_CAPABILITY: dict[str, Capability] = {
    RunKind.NETWORK.value: Capability.URBAN_ROUTING,
    RunKind.SITING.value: Capability.SITING,
    RunKind.DECISION.value: Capability.SITING,
    RunKind.TASK_SET.value: Capability.SIMULATION,
    RunKind.SIMULATION.value: Capability.SIMULATION,
    RunKind.EXPERIMENT.value: Capability.URBAN_ROUTING,
    RunKind.BENCHMARK.value: Capability.BUSINESS_VALIDATION,
}

REQUIRED_SERVICES: dict[str, tuple[str, ...]] = {
    RunKind.PREPARE.value: ("prepare_case",),
    RunKind.NETWORK.value: ("build_network",),
    RunKind.SITING.value: ("solve",),
    RunKind.DECISION.value: ("decide_add_one", "decide_force_site", "decide_outage"),
    RunKind.TASK_SET.value: ("generate_task_set",),
    RunKind.BENCHMARK.value: ("run_amazon_integrity",),
    RunKind.SIMULATION.value: ("simulate",),
    RunKind.EXPERIMENT.value: ("build_network", "solve", "generate_task_set", "simulate"),
}

DECISION_SERVICES: dict[str, tuple[str, ...]] = {
    "add_one": ("decide_add_one",),
    "force_site": ("decide_force_site",),
    "outage": ("decide_outage",),
}

DEFAULT_HANDLERS: dict[str, Any] = {}

EXPERIMENTS: tuple[str, ...] = (
    "k_budget",
    "siting_algorithms",
    "route_policies",
    "site_outage",
    "demand_multiplier",
    "weather_levels",
    "goods_assumption",
    "missing_data_sensitivity",
    "altitude_levels",
    "fixed_fleet_sensitivity",
    "selection_stability",
    "random_orders_pairing",
    "service_target",
)

#: D17.1：逐实验证明类型（row.evidence_kind）。
EVIDENCE_KINDS: dict[str, str] = {
    "k_budget": "static_siting",
    "siting_algorithms": "static_siting",
    "route_policies": "static_network",
    "site_outage": "dynamic_simulation",
    "demand_multiplier": "dynamic_simulation",
    "weather_levels": "static_network",
    "goods_assumption": "static_network",
    "missing_data_sensitivity": "static_network",
    "altitude_levels": "static_network",
    "fixed_fleet_sensitivity": "dynamic_simulation",
    "selection_stability": "static_network",
    "random_orders_pairing": "dynamic_simulation",
    "service_target": "recommendation",
}

#: 各证明类型证明什么/不证明什么（随实验 payload/结果返回，供前端与导出展示）。
EVIDENCE_KIND_NOTES: dict[str, str] = {
    "static_network": "静态建网：在固定配置/变体参数下重算网络与航线，证明静态可达性与网络结构差异；不含排队、时效等动态表现",
    "static_siting": "静态选址：在冻结服务矩阵上比较选址算法或 K，证明静态覆盖/分配差异；不证明动态服务达标",
    "dynamic_simulation": "动态仿真：在冻结任务集上运行一天事件仿真，给出完成率、准时率、P90、峰值排队、未完成/未释放等动态服务指标",
    "structural_validation": "结构校验：验证输入数据/时间矩阵等结构约束（如 Amazon 完整性校验）",
    "recommendation": "有限枚举建议：只在枚举的 (K, 总机队) 组合、固定选址方法与 D11 机队分配规则内给出达标候选与 Pareto 前沿；不宣称全局联合最优",
}

#: D17.2：随机订单配对实验固定 10 份任务文件，seed = 0..9。
RANDOM_ORDERS_PAIRING_SEEDS: tuple[int, ...] = tuple(range(10))
RANDOM_ORDERS_DELTA_KEYS: tuple[str, ...] = (
    "delivered",
    "completion_rate",
    "on_time_rate",
    "mean_delivery_s",
    "p90_delivery_s",
    "peak_queue",
    "unfinished",
    "rejected",
    "not_released",
)
RANDOM_ORDERS_DIST_KEYS: tuple[str, ...] = RANDOM_ORDERS_DELTA_KEYS + ("released",)

#: D17.4：service_target 默认网格与校验边界（k 取 1..6 整数；fleet 为正整数；组合数受 max_combos 限制）。
SERVICE_TARGET_DEFAULT_K_VALUES: tuple[int, ...] = (1, 2, 3)
SERVICE_TARGET_DEFAULT_FLEET_VALUES: tuple[int, ...] = (2, 4, 8)
SERVICE_TARGET_MIN_K = 1
SERVICE_TARGET_MAX_K = 6
SERVICE_TARGET_DEFAULT_MAX_COMBOS = 16
SERVICE_TARGET_NOTE = (
    "仅对所枚举组合、选址方法与机队分配规则负责；不宣称全局联合最优；无成本来源不比较货币成本"
)

#: T15 多固定高程比较：40/60/80 m NAP（NAP 平面，不是 AGL，也不是许可线）。
#: 每个变体只用其中一个固定平面完整重算网络（每条完整路径只用一个平面）。
ALTITUDE_LEVELS_NAP_M: tuple[float, ...] = (40.0, 60.0, 80.0)

#: 固定总机队敏感性实验的教学常量：K=1..K 的每个变体总机队固定为 4 架无人机，
#: 每站机队 = max(1, FIXED_TOTAL_FLEET // K)。03 契约 §6：K 增大时机队也增长时必须
#: 同时报告总机数；另做固定总机队实验，避免把“资源增多”说成“算法变强”。
FIXED_TOTAL_FLEET = 4

#: 稳定入选率实验的声明参数网格（NAP 巡航高程 × 风速）：3 × 3 = 9 个参数场景。
#: 稳定入选率 = 在该声明网格中的入选频率，不是统计置信概率。
STABILITY_ALTITUDES_NAP_M: tuple[float, ...] = (40.0, 60.0, 80.0)
STABILITY_WINDS_MPS: tuple[float, ...] = (5.0, 10.0, 15.0)


# --------------------------------------------------------------------- 工具
def _as_model(model_cls: Any, value: Any, source: str) -> Any:
    if isinstance(value, model_cls):
        return value
    try:
        return model_cls.model_validate(value)
    except Exception as exc:  # noqa: BLE001
        raise LowairError(
            ErrorCode.VALIDATION_ERROR,
            f"{source} returned an object that does not match {model_cls.__name__}",
            {"source": source, "reason": str(exc)[:400]},
        ) from exc


def _not_found(message: str, details: dict[str, Any] | None = None) -> LowairError:
    return LowairError(ErrorCode.NOT_FOUND, message, details or {}, retryable=False)


def _stale(message: str, details: dict[str, Any] | None = None) -> LowairError:
    return LowairError(ErrorCode.STALE_INPUT, message, details or {}, retryable=False)


def read_model(path: Path, model_cls: Any, what: str) -> Any:
    if not Path(path).is_file():
        raise _not_found(f"{what} file missing", {"path": Path(path).name})
    try:
        payload = jsonio.read_json(Path(path))
        return model_cls.model_validate(payload)
    except LowairError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise LowairError(
            ErrorCode.STALE_INPUT,
            f"{what} could not be loaded",
            {"path": Path(path).name, "reason": str(exc)[:400]},
        ) from exc


def resolve_case(case_id: str) -> CaseBundle:
    """加载案例包；来源不可用/不存在分别映射为 SOURCE_UNAVAILABLE / NOT_FOUND。"""
    try:
        bundle = services.invoke("load_bundle", case_id)
    except LowairError:
        raise
    except (FileNotFoundError, KeyError) as exc:
        raise _not_found(f"case not found: {case_id}", {"case_id": case_id}) from exc
    return _as_model(CaseBundle, bundle, "load_bundle")


def require_capability(bundle: CaseBundle, capability: Capability) -> None:
    if capability not in set(bundle.capabilities):
        raise LowairError(
            ErrorCode.UNSUPPORTED_CAPABILITY,
            f"case {bundle.case_id} does not support {capability.value}",
            {
                "case_id": bundle.case_id,
                "case_type": str(bundle.case_type),
                "required": capability.value,
                "available": [str(item) for item in bundle.capabilities],
            },
            retryable=False,
        )


@dataclass
class ScenarioInputs:
    scenario: Scenario
    case_id: str
    candidates: list[Any]
    receivers: list[Any]
    extras: dict[str, Any]
    matched_cells: list[Any] = field(default_factory=list)


FROZEN_SCENARIO_FILES = ("scenario.json", "candidates.json", "receivers.json", "cells.json")


def resolve_scenario(paths: DataPaths, repo: Repository, scenario_id: str) -> ScenarioInputs:
    """读取冻结场景并做完整摘要核验（D9）。

    - 缺 scenario.json / candidates.json / receivers.json / cells.json → STALE_INPUT，绝不补空列表；
    - 重算 candidate_set_hash / receiver_map_hash / config_hash 并与场景比对；
    - scenario.case_hash 必须与当前案例包 bundle_hash 一致；
    - 旧场景（缺 cells.json 或摘要不符）明确报错并提示重建。
    """
    row = repo.get_scenario(scenario_id)
    if row is None:
        raise _not_found(f"scenario not found: {scenario_id}", {"scenario_id": scenario_id})
    try:
        scenario = _as_model(Scenario, row["snapshot"], "scenario snapshot")
    except LowairError as exc:
        raise _stale(
            "scenario snapshot could not be loaded (旧场景需重建)",
            {"scenario_id": scenario_id, "reason": exc.message},
        ) from exc
    case_id = str(row["case_id"])
    extras_raw = row.get("extras") or {}
    extras = dict(extras_raw) if isinstance(extras_raw, dict) else {}
    directory = paths.scenario_dir(scenario_id)
    missing_files = [
        name for name in FROZEN_SCENARIO_FILES if not (directory / name).is_file()
    ]
    if missing_files:
        raise LowairError(
            ErrorCode.STALE_INPUT,
            f"frozen scenario file missing: {missing_files[0]} (旧场景需重建)",
            {"scenario_id": scenario_id, "missing": missing_files},
            retryable=False,
        )
    try:
        file_scenario = Scenario.model_validate(jsonio.read_json(directory / "scenario.json"))
        candidate_rows = jsonio.read_json(directory / "candidates.json")
        receiver_rows = jsonio.read_json(directory / "receivers.json")
        cell_rows = jsonio.read_json(directory / "cells.json")
        if not (
            isinstance(candidate_rows, list)
            and isinstance(receiver_rows, list)
            and isinstance(cell_rows, list)
        ):
            raise ValueError("candidates.json / receivers.json / cells.json must contain lists")
        candidates = [Site.model_validate(item) for item in candidate_rows]
        receivers = [Receiver.model_validate(item) for item in receiver_rows]
        matched_cells = [DemandCell.model_validate(item) for item in cell_rows]
    except LowairError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise LowairError(
            ErrorCode.STALE_INPUT,
            f"frozen scenario files could not be loaded: {type(exc).__name__} (旧场景需重建)",
            {"scenario_id": scenario_id, "reason": str(exc)[:400]},
            retryable=False,
        ) from exc

    failures: list[dict[str, Any]] = []
    if str(scenario.scenario_id) != str(scenario_id) or str(file_scenario.scenario_id) != str(
        scenario_id
    ):
        failures.append(
            {
                "check": "scenario_id",
                "expected": str(scenario_id),
                "actual": str(scenario.scenario_id),
                "file_scenario_id": str(file_scenario.scenario_id),
            }
        )
    extras_case_id = extras.get("case_id")
    if extras_case_id is not None and str(extras_case_id) != case_id:
        failures.append({"check": "case_id", "expected": case_id, "actual": str(extras_case_id)})
    if file_scenario.model_dump(mode="json") != scenario.model_dump(mode="json"):
        failures.append(
            {"check": "scenario.json", "detail": "scenario.json differs from stored snapshot"}
        )
    if str(row.get("config_hash")) != str(scenario.config_hash):
        failures.append(
            {
                "check": "stored_config_hash",
                "expected": str(scenario.config_hash),
                "actual": str(row.get("config_hash")),
            }
        )

    bundle = resolve_case(case_id)
    if str(scenario.case_hash) != str(bundle.bundle_hash):
        failures.append(
            {
                "check": "case_hash",
                "expected": str(bundle.bundle_hash),
                "actual": str(scenario.case_hash),
                "detail": "case bundle changed; 旧场景需重建",
            }
        )
    candidate_hash = stable_hash(candidate_rows)
    if candidate_hash != scenario.candidate_set_hash:
        failures.append(
            {
                "check": "candidate_set_hash",
                "expected": scenario.candidate_set_hash,
                "actual": candidate_hash,
            }
        )
    cell_ids = [item.get("cell_id") for item in cell_rows]
    receiver_hash = stable_hash(receiver_rows, cell_ids)
    if receiver_hash != scenario.receiver_map_hash:
        failures.append(
            {
                "check": "receiver_map_hash",
                "expected": scenario.receiver_map_hash,
                "actual": receiver_hash,
            }
        )
    config_hash = stable_hash(
        bundle.bundle_hash,
        scenario.candidate_set_hash,
        scenario.receiver_map_hash,
        scenario.route_config,
        scenario.aircraft_config,
        scenario.goods_config,
        scenario.weather_snapshot,
        scenario.siting_config,
        scenario.simulation_config,
        scenario.seed,
        scenario.planning_sla_s,
    )
    if config_hash != scenario.config_hash:
        failures.append(
            {"check": "config_hash", "expected": scenario.config_hash, "actual": config_hash}
        )
    if failures:
        names = sorted({str(item.get("check")) for item in failures})
        raise _stale(
            "frozen scenario integrity check failed: " + ", ".join(names) + " (旧场景需重建)",
            {"scenario_id": scenario_id, "failures": failures, "hint": "旧场景需重建"},
        )
    return ScenarioInputs(
        scenario=scenario,
        case_id=case_id,
        candidates=candidates,
        receivers=receivers,
        extras=extras,
        matched_cells=matched_cells,
    )


def require_run(repo: Repository, run_id: str, kind: RunKind, *, what: str) -> dict[str, Any]:
    run = repo.get_run(run_id)
    if run is None:
        raise _not_found(f"{what} not found: {run_id}", {"run_id": run_id})
    if str(run["kind"]) != kind.value:
        raise _stale(
            f"run {run_id} is not a {kind.value} run",
            {"run_id": run_id, "kind": str(run["kind"]), "expected": kind.value},
        )
    if str(run["status"]) != "succeeded":
        raise _stale(
            f"{what} {run_id} is not usable: status={run['status']}",
            {"run_id": run_id, "status": str(run["status"])},
        )
    return run


def resolve_network_run(paths: DataPaths, repo: Repository, run_id: str) -> tuple[dict[str, Any], NetworkResult]:
    run = require_run(repo, run_id, RunKind.NETWORK, what="network run")
    network = read_model(paths.run_dir(run_id) / "network.json", NetworkResult, "network result")
    return run, network


def resolve_solution(
    paths: DataPaths, repo: Repository, solution_id: str
) -> tuple[dict[str, Any], Solution, dict[str, Any]]:
    entity = repo.get_entity("solution", solution_id)
    if entity is None:
        raise _not_found(f"solution not found: {solution_id}", {"solution_id": solution_id})
    run = repo.get_run(entity["run_id"])
    if run is None:
        raise _not_found(f"solution run missing: {entity['run_id']}", {"solution_id": solution_id})
    if str(run["status"]) != "succeeded":
        raise _stale(
            f"solution {solution_id} belongs to a run with status {run['status']}",
            {"solution_id": solution_id, "run_id": run["run_id"], "status": str(run["status"])},
        )
    solution = read_model(paths.run_dir(run["run_id"]) / "solution.json", Solution, "solution")
    meta = entity.get("meta") or {}
    return run, solution, dict(meta) if isinstance(meta, dict) else {}


def resolve_task_set(
    paths: DataPaths, repo: Repository, task_set_id: str
) -> tuple[dict[str, Any], TaskSet, list[dict[str, Any]]]:
    """解析冻结任务集及其使用关系（D8）。

    返回 ``(目标运行, 任务集, usages)``：目标运行是 ``entities`` 中保留的不可变首指针，
    ``usages`` 列出所有登记过该任务内容的运行/场景；旧数据没有 usage 行时，以首指针
    运行对应的 scenario_id 作为唯一 usage 兜底。
    """
    entity = repo.get_entity("task_set", task_set_id)
    if entity is None:
        raise _not_found(f"task set not found: {task_set_id}", {"task_set_id": task_set_id})
    run = repo.get_run(entity["run_id"])
    if run is None:
        raise _not_found(f"task set run missing: {entity['run_id']}", {"task_set_id": task_set_id})
    if str(run["status"]) != "succeeded":
        raise _stale(
            f"task set {task_set_id} belongs to a run with status {run['status']}",
            {"task_set_id": task_set_id, "run_id": run["run_id"], "status": str(run["status"])},
        )
    task_set = read_model(paths.run_dir(run["run_id"]) / "task_set.json", TaskSet, "task set")
    usages = repo.list_entity_usages("task_set", task_set_id)
    if not usages:
        usages = [
            {
                "object_type": "task_set",
                "object_id": task_set_id,
                "run_id": str(run["run_id"]),
                "scenario_id": run.get("scenario_id"),
                "created_at": run.get("created_at"),
                "meta": dict(entity.get("meta") or {}),
            }
        ]
    else:
        normalized: list[dict[str, Any]] = []
        for usage in usages:
            item = dict(usage)
            if not item.get("scenario_id") and item.get("run_id"):
                usage_run = repo.get_run(str(item["run_id"]))
                if usage_run is not None:
                    item["scenario_id"] = usage_run.get("scenario_id")
            normalized.append(item)
        usages = normalized
    return run, task_set, usages


def planning_sla_s(settings: Any, scenario: Any = None) -> float:
    override = getattr(scenario, "planning_sla_s", None)
    if override is not None:
        try:
            value = float(override)
        except (TypeError, ValueError):
            value = None
        if value is not None and value > 0.0:
            return value
    value = getattr(settings, "default_sla_s", None)
    try:
        return float(value) if value is not None else 3600.0
    except (TypeError, ValueError):
        return 3600.0


def _snapshot_case(ctx: JobContext, bundle: CaseBundle) -> None:
    """把案例包（含来源清单与许可）写进运行目录，保证结果自包含可溯源。"""
    target = ctx.run_dir / "case_bundle.json"
    if not target.exists():
        ctx.write_json("case_bundle.json", bundle)


# --------------------------------------------------------------- 共享计算步骤
def _build_network(
    inputs: ScenarioInputs,
    bundle: CaseBundle,
    *,
    route_config: Any = None,
    weather: Any = None,
    goods_mass_kg: float | None = None,
    sla_s: float = 3600.0,
) -> NetworkResult:
    scenario = inputs.scenario
    buildings = services.invoke("load_buildings", inputs.case_id)
    cells = services.invoke("load_cells", inputs.case_id)
    # 案例包里的原始 cell 没有 receiver_id；场景冻结时已匹配的接收映射必须带进网络计算，
    # 否则选址会把未覆盖原因误判为 NO_RECEIVER。
    receiver_by_cell: dict[str, str] = {}
    for receiver in inputs.receivers:
        for cell_id in getattr(receiver, "matched_cells", None) or []:
            receiver_by_cell[str(cell_id)] = receiver.receiver_id
    if receiver_by_cell:
        cells = [
            cell.model_copy(update={"receiver_id": receiver_by_cell[cell.cell_id]})
            if cell.receiver_id is None and cell.cell_id in receiver_by_cell
            else cell
            for cell in cells
        ]
    result = services.invoke(
        "build_network",
        scenario.scenario_id,
        inputs.case_id,
        bundle.bbox_rd,
        buildings,
        cells,
        inputs.candidates,
        inputs.receivers,
        route_config or scenario.route_config,
        scenario.aircraft_config,
        weather or scenario.weather_snapshot,
        scenario.goods_config.mass_kg_assumed if goods_mass_kg is None else goods_mass_kg,
        sla_s,
    )
    return _as_model(NetworkResult, result, "build_network")


def _solve(
    network: NetworkResult,
    algorithm: SitingAlgorithm,
    k: int,
    siting_config: Any,
    budget_assumed: float | None,
    seed: int,
) -> Solution:
    result = services.invoke("solve", network, algorithm, int(k), siting_config, budget_assumed, int(seed))
    return _as_model(Solution, result, "solve")


def _network_summary(network: NetworkResult) -> dict[str, Any]:
    eligible = [edge for edge in network.edges if edge.eligible]
    reasons: dict[str, int] = {}
    for edge in network.edges:
        if not edge.eligible:
            for code in edge.reason_codes:
                reasons[str(code)] = reasons.get(str(code), 0) + 1
    return {
        "network_id": network.network_id,
        "candidate_count": len(network.candidates),
        "receiver_count": len(network.receivers),
        "cell_count": len(network.cells),
        "route_count": len(network.routes),
        "edge_count": len(network.edges),
        "eligible_edge_count": len(eligible),
        "ineligible_reason_counts": reasons,
        "warnings": list(network.warnings),
        "input_hash": network.input_hash,
        "runtime_ms": network.runtime_ms,
    }


def _solution_proof_dict(solution: Any) -> dict[str, Any]:
    """D6：统一证明状态判定（复用 lowair.siting.milp.solution_proof；不可用时退回最小判定）。"""
    try:
        from lowair.siting.milp import solution_proof as _milp_solution_proof

        proof = _milp_solution_proof(solution)
        gaps = proof.get("stage_gaps") if isinstance(proof, dict) else None
        if not isinstance(gaps, dict):
            gaps = {}
        return {
            "optimality": str(proof.get("optimality")),
            "proven_optimal": bool(proof.get("proven_optimal")),
            "stage_gaps": {"stage1": gaps.get("stage1"), "stage2": gaps.get("stage2")},
        }
    except Exception:  # noqa: BLE001 - siting 模块缺失时的最小诚实判定（绝不声称已证明最优）
        stage_status = getattr(solution, "stage_status", None)
        raw = stage_status.get("optimality") if isinstance(stage_status, dict) else None
        status_value = getattr(solution, "status", None)
        try:
            status_int = int(status_value) if status_value is not None else None
        except (TypeError, ValueError):
            status_int = None
        if raw in {
            "lexicographic_optimal",
            "tolerance_optimal",
            "time_limited_feasible",
            "not_proven",
            "heuristic_not_proven",
        }:
            optimality = str(raw)
        elif raw == "infeasible" or status_int == 2:
            optimality = "no_solution"
        else:
            optimality = "not_proven"
        return {
            "optimality": optimality,
            "proven_optimal": False,
            "stage_gaps": {"stage1": None, "stage2": None},
        }


def _solution_summary(solution: Solution) -> dict[str, Any]:
    proof = _solution_proof_dict(solution)
    return {
        "solution_id": solution.solution_id,
        "algorithm": str(solution.algorithm),
        "selected_sites": list(solution.selected_sites),
        "assignment_count": len(solution.assignments),
        "objective": dict(solution.objective),
        "coverage_metrics": solution.coverage_metrics.model_dump(mode="json"),
        "status": int(solution.status),
        "solver_message": solution.solver_message,
        "mip_gap": solution.mip_gap,
        "dual_bound": solution.dual_bound,
        "runtime_ms": solution.runtime_ms,
        "stage_status": dict(solution.stage_status),
        "optimality": proof["optimality"],
        "proven_optimal": proof["proven_optimal"],
        "solution_proof": proof,
        "input_hash": solution.input_hash,
    }


# ------------------------------------------------------ 实验行/状态/产物辅助
_VARIANT_STATUS_SEVERITY: dict[str, int] = {
    "ok": 0,
    "time_limited": 1,
    "infeasible": 2,
    "failed": 3,
}
_VARIANT_STATUS_REASONS: dict[str, tuple[str, str]] = {
    "infeasible": (
        "SOLVER_INFEASIBLE",
        "求解器返回 INFEASIBLE(status=2) 或未选出可行站点；该变体不得记为 ok",
    ),
    "time_limited": (
        "SOLVER_TIME_LIMITED",
        "求解器到达时限但返回可行解（LIMIT_REACHED，time_limited_feasible）；保留结果但不记为 ok",
    ),
    "failed": (
        "SOLVER_ERROR",
        "求解器返回无界/错误状态（status=3/4）；该变体不得记为 ok",
    ),
}


def _classify_solution_summary(summary: dict[str, Any]) -> str:
    """按 solution_proof 与求解器状态把单个方案摘要归为 ok/infeasible/time_limited/failed。

    - INFEASIBLE(2) 或 optimality=no_solution → infeasible；
    - optimality=time_limited_feasible 或 status=1(LIMIT_REACHED) 且非启发式基线 → time_limited；
    - 启发式基线（random/greedy，optimality=heuristic_not_proven）以 status=1 编码“非最优”，
      属于成功的基线结果，记 ok（不谎称已证明最优，proven_optimal 仍为 False）；
    - status=3/4（UNBOUNDED/ERROR）→ failed。
    """
    status = summary.get("status")
    try:
        status_int = (
            int(status) if status is not None and not isinstance(status, bool) else None
        )
    except (TypeError, ValueError):
        status_int = None
    proof = summary.get("solution_proof")
    optimality = proof.get("optimality") if isinstance(proof, dict) else None
    if not isinstance(optimality, str):
        raw = summary.get("optimality")
        optimality = raw if isinstance(raw, str) else None
    algorithm = str(summary.get("algorithm") or "").lower()
    if status_int == 2 or optimality == "no_solution":
        return "infeasible"
    if optimality == "time_limited_feasible":
        return "time_limited"
    if status_int in (3, 4):
        return "failed"
    if status_int == 1:
        if optimality == "heuristic_not_proven" or algorithm in {"random", "greedy"}:
            return "ok"
        return "time_limited"
    return "ok"


def _iter_solution_summaries(value: Any, depth: int = 0):
    """从变体返回的 metrics（或直接 Solution/DecisionResult）中收集方案摘要。"""
    if depth > 3 or value is None:
        return
    if isinstance(value, Solution):
        yield _solution_summary(value)
        return
    if isinstance(value, DecisionResult):
        yield _solution_summary(value.solution)
        return
    if isinstance(value, dict):
        if (
            "solution_id" in value
            and "status" in value
            and "selected_sites" in value
            and isinstance(value.get("status"), int)
            and not isinstance(value.get("status"), bool)
        ):
            yield value
            return
        for key in (
            "solution",
            "base_solution",
            "derived_solution",
            "milp_solution",
            "greedy_solution",
        ):
            item = value.get(key)
            if item is not None:
                yield from _iter_solution_summaries(item, depth + 1)


def _variant_reason(status: str, summary: Any) -> dict[str, Any] | None:
    if status == "ok":
        return None
    code, message = _VARIANT_STATUS_REASONS.get(
        status, ("SOLVER_STATUS", f"变体状态为 {status}，不得记为 ok")
    )
    reason: dict[str, Any] = {"code": code, "message": message}
    if isinstance(summary, dict):
        for key in ("solution_id", "status", "solver_message", "optimality", "selected_sites"):
            if key in summary:
                reason[key] = summary[key]
        reason["solver_status"] = summary.get("status")
    return reason


def _variant_metrics_status(metrics: Any) -> tuple[str, dict[str, Any] | None]:
    """按变体返回的 metrics 判定行状态：ok / infeasible / time_limited / failed。"""
    if isinstance(metrics, (Solution, DecisionResult)):
        summaries = list(_iter_solution_summaries(metrics))
        statuses = [(_classify_solution_summary(item), item) for item in summaries]
        if not statuses:
            return "ok", None
        worst_status, worst_summary = max(
            statuses, key=lambda pair: _VARIANT_STATUS_SEVERITY.get(pair[0], 0)
        )
        return worst_status, _variant_reason(worst_status, worst_summary)
    if not isinstance(metrics, dict):
        return "ok", None
    statuses: list[tuple[str, dict[str, Any]]] = [
        (_classify_solution_summary(summary), summary)
        for summary in _iter_solution_summaries(metrics)
    ]
    if metrics.get("infeasible") is True and not any(
        status == "infeasible" for status, _ in statuses
    ):
        statuses.append(
            (
                "infeasible",
                {
                    "code": "INFEASIBLE_EMPTY",
                    "message": str(
                        metrics.get("infeasible_reason")
                        or "变体未得到可行站点/解（empty/infeasible），不得记为 ok"
                    ),
                },
            )
        )
    if not statuses:
        return "ok", None
    worst_status, worst_summary = max(
        statuses, key=lambda pair: _VARIANT_STATUS_SEVERITY.get(pair[0], 0)
    )
    if (
        isinstance(worst_summary, dict)
        and worst_summary.get("code") == "INFEASIBLE_EMPTY"
    ):
        return worst_status, {
            "code": "INFEASIBLE_EMPTY",
            "message": str(worst_summary.get("message")),
        }
    return worst_status, _variant_reason(worst_status, worst_summary)


def _safe_variant_token(value: Any) -> str:
    token = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(value)).strip("._")
    return token or "v"


def _subrun_prefix(index: int, experiment: str, variant_id: Any) -> str:
    return f"subruns/{index:03d}_{experiment}_{_safe_variant_token(variant_id)}"


def _save_artifact(
    ctx: Any, artifacts: list[str] | None, name: str, payload: Any
) -> str:
    ctx.write_json(name, payload)
    if artifacts is not None:
        artifacts.append(name)
    return name


def _save_jsonl_artifact(
    ctx: Any, artifacts: list[str] | None, name: str, rows: list[Any]
) -> str:
    ctx.write_jsonl(name, rows)
    if artifacts is not None:
        artifacts.append(name)
    return name


def _simulation_summary_dict(simulation: SimulationResult) -> dict[str, Any]:
    summary = simulation.model_dump(mode="json")
    summary.pop("events", None)
    summary.pop("task_states", None)
    return summary


def _sim_metrics_dict(simulation: SimulationResult) -> dict[str, Any]:
    return simulation.metrics.model_dump(mode="json")


def _events_rows(simulation: SimulationResult) -> list[dict[str, Any]]:
    return [event.model_dump(mode="json") for event in simulation.events]


def _enum_value(value: Any) -> str:
    return str(getattr(value, "value", value))


def _assumed_weather_snapshot(original: Any, *, wind_speed_mps: float) -> Any:
    """D17.1：修改风速的天气变体必须标 assumed、清空 sha256，并记录派生来源。"""
    return original.model_copy(
        update={
            "wind_speed_mps": float(wind_speed_mps),
            "evidence_status": EvidenceStatus.ASSUMED,
            "sha256": None,
            "derived_from_source": original.source,
            "derived_from_sha256": original.sha256,
        }
    )


def _variant_id_for(name: str, params: dict[str, Any]) -> str:
    """未显式传 variant_id（如单元测试直接调用变体）时从参数还原命名。"""
    try:
        if name == "k_budget":
            return f"k{int(params['k'])}"
        if name == "siting_algorithms":
            return str(params.get("algorithm", "algorithm"))
        if name == "route_policies":
            return str(params.get("policy", "policy"))
        if name == "site_outage":
            return "base" if params.get("failed_site") is None else f"outage_{params['failed_site']}"
        if name == "demand_multiplier":
            return f"x{float(params.get('multiplier', 1.0)):g}"
        if name == "weather_levels":
            return f"wind{float(params.get('wind_speed_mps', 0.0)):g}"
        if name == "goods_assumption":
            return f"mass_x{float(params.get('mass_factor', 1.0)):g}"
        if name == "altitude_levels":
            return f"altitude{float(params.get('cruise_nap_m', 0.0)):g}"
        if name == "missing_data_sensitivity":
            return (
                f"grid{float(params.get('grid_step_m', 0.0)):g}"
                f"_unknown{int(bool(params.get('allow_unknown_passage')))}"
            )
        if name == "fixed_fleet_sensitivity":
            return f"k{int(params['k'])}"
        if name == "selection_stability":
            return (
                f"alt{float(params.get('cruise_nap_m', 0.0)):g}"
                f"_wind{float(params.get('wind_speed_mps', 0.0)):g}"
            )
        if name == "random_orders_pairing":
            return f"seed{int(params.get('seed', 0))}"
        if name == "service_target":
            return f"k{int(params.get('k', 0))}_f{int(params.get('fleet', 0))}"
    except (TypeError, ValueError):
        pass
    return "variant"


def _allocate_fleet_by_remainder(fleet: int, selected_sites: Any) -> dict[str, int]:
    """D11 逐站机队分配：按 site_id 升序，base=F//n，rem=F%n，前 rem 站得 base+1。"""
    sites = sorted(str(site_id) for site_id in selected_sites)
    count = len(sites)
    if count <= 0:
        return {}
    base, remainder = divmod(int(fleet), count)
    return {
        site_id: base + (1 if position < remainder else 0)
        for position, site_id in enumerate(sites)
    }


def _effective_fleet_map(scenario: Any, sites: list[str]) -> dict[str, int]:
    """按场景配置给出指定站点的逐站机队（不改原配置，不做机队迁移）。"""
    mapping = getattr(scenario.simulation_config, "fleet_by_site", None)
    if mapping is None:
        mapping = getattr(scenario.aircraft_config, "fleet_by_site", None)
    if mapping is not None:
        return {str(site): int(mapping.get(str(site), 0)) for site in sites}
    per_site = int(scenario.simulation_config.fleet_per_site)
    return {str(site): per_site for site in sites}


def _configs_for_sites(scenario: Any, sites: list[str]) -> tuple[Any, Any]:
    """复制场景仿真/机型配置到指定站点集合：保持每站 fleet_per_site；有映射时按站点收敛。"""
    sim_cfg = scenario.simulation_config
    air_cfg = scenario.aircraft_config
    mapping = sim_cfg.fleet_by_site if sim_cfg.fleet_by_site is not None else air_cfg.fleet_by_site
    if mapping is not None:
        restricted = {str(site): int(mapping.get(str(site), 0)) for site in sites}
        sim_cfg = sim_cfg.model_copy(update={"fleet_by_site": dict(restricted)})
        air_cfg = air_cfg.model_copy(update={"fleet_by_site": dict(restricted)})
    return sim_cfg, air_cfg



# ------------------------------------------------------------------- 处理器
def handle_prepare(ctx: JobContext) -> dict[str, Any]:
    request = PrepareRunRequest.model_validate(ctx.params)
    ctx.progress(0.05, "prepare", f"preparing case {request.case_id}")
    ctx.check_cancelled()
    # 只有显式刷新且给了代理时才允许联网；普通路径只读冻结包/本地缓存。
    online = bool(request.refresh and request.proxy)
    try:
        prepared = services.invoke("prepare_case", request, online=online)
    except TypeError:
        prepared = services.invoke("prepare_case", request)
    bundle = _as_model(CaseBundle, prepared, "prepare_case")
    ctx.check_cancelled()
    ctx.write_json("case_bundle.json", bundle)

    case_dir = discover_case_dir(ctx.paths, bundle.case_id)
    layers: list[dict[str, Any]] = []
    if case_dir is not None:
        layers = register_case_layers(ctx.repo, ctx.paths, bundle.case_id, case_dir)
    ctx.repo.upsert_case(
        case_id=bundle.case_id,
        case_type=str(bundle.case_type),
        bundle_hash=bundle.bundle_hash,
        capabilities=[str(item) for item in bundle.capabilities],
        bundle=bundle,
        case_dir=encode_path(ctx.paths, case_dir) if case_dir is not None else None,
    )
    ctx.progress(1.0, "done", "case prepared")
    return {
        "case_id": bundle.case_id,
        "case_type": str(bundle.case_type),
        "bundle_hash": bundle.bundle_hash,
        "capabilities": [str(item) for item in bundle.capabilities],
        "quality_summary": bundle.quality_summary.model_dump(mode="json"),
        "registered_layers": layers,
        "refresh": request.refresh,
    }


def handle_network(ctx: JobContext) -> dict[str, Any]:
    request = NetworkRunRequest.model_validate(ctx.params)
    inputs = resolve_scenario(ctx.paths, ctx.repo, request.scenario_id)
    bundle = resolve_case(inputs.case_id)
    require_capability(bundle, Capability.URBAN_ROUTING)
    _snapshot_case(ctx, bundle)
    ctx.progress(0.1, "load", "loaded scenario and case")
    ctx.check_cancelled()
    network = _build_network(inputs, bundle, sla_s=planning_sla_s(ctx.settings, inputs.scenario))
    ctx.check_cancelled()
    ctx.write_json("network.json", network)
    ctx.repo.put_entity(
        object_type="network",
        object_id=network.network_id,
        run_id=ctx.run_id,
        rel_path=ctx.paths.relative(ctx.run_dir / "network.json"),
        meta={
            "scenario_id": inputs.scenario.scenario_id,
            "case_id": inputs.case_id,
            "input_hash": network.input_hash,
        },
    )
    ctx.progress(1.0, "done", "network built")
    return _network_summary(network)


def handle_siting(ctx: JobContext) -> dict[str, Any]:
    request = SitingRunRequest.model_validate(ctx.params)
    if request.k < 0 or request.k > 1000:
        raise LowairError(
            ErrorCode.VALIDATION_ERROR, "k must be between 0 and 1000", {"k": request.k}
        )
    if request.budget_assumed is not None and request.budget_assumed < 0:
        raise LowairError(
            ErrorCode.VALIDATION_ERROR,
            "budget_assumed must be >= 0",
            {"budget_assumed": request.budget_assumed},
        )
    run, network = resolve_network_run(ctx.paths, ctx.repo, request.network_run_id)
    inputs = resolve_scenario(ctx.paths, ctx.repo, str(run["scenario_id"]))
    bundle = resolve_case(inputs.case_id)
    require_capability(bundle, Capability.SITING)
    _snapshot_case(ctx, bundle)
    ctx.progress(0.15, "solve", f"solving {request.algorithm} k={request.k}")
    ctx.check_cancelled()
    solution = _solve(
        network,
        request.algorithm,
        request.k,
        inputs.scenario.siting_config,
        request.budget_assumed,
        inputs.scenario.seed,
    )
    ctx.check_cancelled()
    ctx.write_json("solution.json", solution)
    ctx.repo.put_entity(
        object_type="solution",
        object_id=solution.solution_id,
        run_id=ctx.run_id,
        rel_path=ctx.paths.relative(ctx.run_dir / "solution.json"),
        meta={
            "network_run_id": request.network_run_id,
            "network_id": network.network_id,
            "scenario_id": inputs.scenario.scenario_id,
            "case_id": inputs.case_id,
            "algorithm": str(request.algorithm),
            "k": request.k,
            "input_hash": solution.input_hash,
        },
    )
    ctx.progress(1.0, "done", "solution written")
    return _solution_summary(solution)


def handle_decision(ctx: JobContext) -> dict[str, Any]:
    request = DecisionRunRequest.model_validate(ctx.params)
    run, parent, meta = resolve_solution(ctx.paths, ctx.repo, request.parent_solution_id)
    network_run_id = str(meta.get("network_run_id") or "")
    if not network_run_id:
        raise _stale(
            "parent solution has no network reference",
            {"solution_id": request.parent_solution_id},
        )
    _, network = resolve_network_run(ctx.paths, ctx.repo, network_run_id)
    inputs = resolve_scenario(ctx.paths, ctx.repo, str(run["scenario_id"]))
    bundle = resolve_case(inputs.case_id)
    require_capability(bundle, Capability.SITING)
    _snapshot_case(ctx, bundle)

    site_ids = {site.site_id for site in network.candidates}
    if request.kind.value in {"force_site", "outage"}:
        if not request.site_id:
            raise LowairError(
                ErrorCode.VALIDATION_ERROR,
                f"site_id is required for decision kind {request.kind.value}",
                {"kind": request.kind.value},
            )
        if request.site_id not in site_ids:
            raise LowairError(
                ErrorCode.VALIDATION_ERROR,
                f"site_id not in network candidates: {request.site_id}",
                {"site_id": request.site_id, "candidate_count": len(site_ids)},
            )

    ctx.progress(0.2, "decide", f"decision {request.kind.value}")
    ctx.check_cancelled()
    siting_config = inputs.scenario.siting_config
    if request.kind.value == "add_one":
        result = services.invoke("decide_add_one", network, parent, siting_config)
    elif request.kind.value == "force_site":
        result = services.invoke("decide_force_site", network, parent, request.site_id, siting_config)
    else:
        result = services.invoke(
            "decide_outage", network, parent, request.site_id, siting_config, request.receiver_unavailable
        )
    decision = _as_model(DecisionResult, result, f"decide_{request.kind.value}")
    ctx.check_cancelled()
    ctx.write_json("decision.json", decision)
    ctx.repo.put_entity(
        object_type="decision",
        object_id=decision.decision_id,
        run_id=ctx.run_id,
        rel_path=ctx.paths.relative(ctx.run_dir / "decision.json"),
        meta={
            "kind": request.kind.value,
            "parent_solution_id": request.parent_solution_id,
            "network_run_id": network_run_id,
            "site_id": request.site_id,
            "receiver_unavailable": request.receiver_unavailable,
        },
    )
    # 反事实方案也要能被后续仿真按 solution_id 解析（前端停站后立即用派生方案仿真）。
    derived = decision.solution
    ctx.write_json("solution.json", derived)
    ctx.repo.put_entity(
        object_type="solution",
        object_id=derived.solution_id,
        run_id=ctx.run_id,
        rel_path=ctx.paths.relative(ctx.run_dir / "solution.json"),
        meta={
            "network_run_id": network_run_id,
            "network_id": network.network_id,
            "scenario_id": inputs.scenario.scenario_id,
            "case_id": inputs.case_id,
            "algorithm": str(getattr(derived.algorithm, "value", derived.algorithm)),
            "k": derived.k,
            "input_hash": derived.input_hash,
            "derived_from_decision": decision.decision_id,
            "decision_kind": request.kind.value,
        },
    )
    ctx.progress(1.0, "done", "decision written")
    return {
        "decision_id": decision.decision_id,
        "kind": str(decision.kind),
        "parent_solution_id": decision.parent_solution_id,
        "fixed_conditions": decision.fixed_conditions,
        "deltas": dict(decision.deltas),
        "notes": list(decision.notes),
        "solution": _solution_summary(decision.solution),
        "network_run_id": network_run_id,
        "network_input_hash": network.input_hash,
    }


def handle_task_set(ctx: JobContext) -> dict[str, Any]:
    request = TaskSetRequest.model_validate(ctx.params)
    if request.orders_per_100_residents_per_day < 0:
        raise LowairError(
            ErrorCode.VALIDATION_ERROR,
            "orders_per_100_residents_per_day must be >= 0",
            {"orders_per_100_residents_per_day": request.orders_per_100_residents_per_day},
        )
    inputs = resolve_scenario(ctx.paths, ctx.repo, request.scenario_id)
    bundle = resolve_case(inputs.case_id)
    require_capability(bundle, Capability.SIMULATION)
    _snapshot_case(ctx, bundle)
    cells = services.invoke("load_cells", inputs.case_id)
    ctx.progress(0.2, "generate", "generating synthetic task set")
    ctx.check_cancelled()
    scenario = inputs.scenario
    task_set = _as_model(
        TaskSet,
        services.invoke(
            "generate_task_set",
            scenario.scenario_id,
            inputs.case_id,
            cells,
            request.orders_per_100_residents_per_day,
            request.seed,
            scenario.goods_config.mass_kg_assumed,
            scenario.goods_config.volume_cm3_assumed,
            scenario.simulation_config.release_window_s,
            planning_sla_s(ctx.settings, scenario),
        ),
        "generate_task_set",
    )
    ctx.check_cancelled()
    ctx.write_json("task_set.json", task_set)
    ctx.repo.put_entity(
        object_type="task_set",
        object_id=task_set.task_set_id,
        run_id=ctx.run_id,
        rel_path=ctx.paths.relative(ctx.run_dir / "task_set.json"),
        scenario_id=scenario.scenario_id,
        meta={
            "scenario_id": scenario.scenario_id,
            "case_id": inputs.case_id,
            "hash": task_set.hash,
            "seed": request.seed,
            "orders_per_100_residents_per_day": request.orders_per_100_residents_per_day,
        },
    )
    ctx.progress(1.0, "done", "task set written")
    return {
        "task_set_id": task_set.task_set_id,
        "hash": task_set.hash,
        "task_count": len(task_set.tasks),
        "generated_at": task_set.generated_at,
        "params": dict(task_set.params),
    }


def _usage_meta(item: dict[str, Any]) -> dict[str, Any]:
    raw = item.get("meta")
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except Exception:  # noqa: BLE001
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return raw if isinstance(raw, dict) else {}


def handle_simulation(ctx: JobContext) -> dict[str, Any]:
    request = SimulationRunRequest.model_validate(ctx.params)
    solution_run, solution, meta = resolve_solution(ctx.paths, ctx.repo, request.solution_id)
    task_run, task_set, task_usages = resolve_task_set(ctx.paths, ctx.repo, request.task_set_id)

    if request.simulation_config.task_set_hash and request.simulation_config.task_set_hash != task_set.hash:
        raise _stale(
            "simulation_config.task_set_hash does not match the task set",
            {
                "task_set_id": task_set.task_set_id,
                "expected": task_set.hash,
                "received": request.simulation_config.task_set_hash,
            },
        )

    # D8 加固：方案与任务集同样是内容寻址（同内容同 ID 可在多个场景复现）。一致性按
    # “使用关系（entity_usages）的场景交集”判定，而不是只看首指针运行；选中场景后
    # 使用该场景登记的 network_run_id，避免旧场景（可能缺 cells.json）阻断新场景仿真。
    solution_variants: dict[str, dict[str, Any]] = {}

    def _add_solution_variant(
        scenario_id: Any,
        network_run_id: Any,
        created_at: Any,
        fallback_meta: dict[str, Any],
    ) -> None:
        if not scenario_id:
            return
        sid = str(scenario_id)
        entry = solution_variants.setdefault(sid, {"network_run_id": "", "created_at": ""})
        net = network_run_id or fallback_meta.get("network_run_id")
        if net:
            entry["network_run_id"] = str(net)
        if created_at and str(created_at) > str(entry.get("created_at") or ""):
            entry["created_at"] = str(created_at)

    _add_solution_variant(
        solution_run.get("scenario_id"),
        meta.get("network_run_id"),
        solution_run.get("created_at"),
        meta,
    )
    for usage in ctx.repo.list_entity_usages("solution", request.solution_id):
        um = _usage_meta(usage)
        _add_solution_variant(
            usage.get("scenario_id") or um.get("scenario_id"),
            um.get("network_run_id"),
            usage.get("created_at"),
            meta
            if str(usage.get("scenario_id") or "") == str(solution_run.get("scenario_id"))
            else {},
        )

    task_scenarios: dict[str, str] = {}
    for usage in task_usages:
        sid = usage.get("scenario_id")
        if sid:
            prev = task_scenarios.get(str(sid), "")
            task_scenarios[str(sid)] = max(prev, str(usage.get("created_at") or ""))
    if task_run.get("scenario_id"):
        task_scenarios.setdefault(
            str(task_run["scenario_id"]), str(task_run.get("created_at") or "")
        )

    solution_scenario_ids = sorted(solution_variants)
    task_scenario_ids = sorted(task_scenarios)
    common = sorted(
        set(solution_scenario_ids) & set(task_scenario_ids),
        key=lambda sid: (
            solution_variants[sid].get("created_at") or "",
            task_scenarios.get(sid) or "",
            sid,
        ),
        reverse=True,
    )
    if not common:
        raise _stale(
            "task set and solution belong to different scenarios",
            {
                "solution_scenario_id": str(solution_run["scenario_id"]),
                "solution_scenario_ids": solution_scenario_ids,
                "task_set_scenario_id": str(task_run["scenario_id"]),
                "task_set_scenario_ids": task_scenario_ids,
                "solution_run_id": str(solution_run["run_id"]),
                "task_set_run_id": str(task_run["run_id"]),
                "task_set_id": request.task_set_id,
            },
        )

    inputs = None
    last_scenario_error: LowairError | None = None
    for sid in common:
        try:
            inputs = resolve_scenario(ctx.paths, ctx.repo, sid)
            break
        except LowairError as exc:
            last_scenario_error = exc
    if inputs is None:
        assert last_scenario_error is not None
        raise last_scenario_error

    network_run_id = str(
        solution_variants.get(inputs.scenario.scenario_id, {}).get("network_run_id")
        or meta.get("network_run_id")
        or ""
    )
    if not network_run_id:
        raise _stale("solution has no network reference", {"solution_id": request.solution_id})
    network_run, network = resolve_network_run(ctx.paths, ctx.repo, network_run_id)
    if str(network_run.get("scenario_id") or network.scenario_id) != inputs.scenario.scenario_id:
        raise _stale(
            "solution network run belongs to a different scenario",
            {
                "network_run_id": network_run_id,
                "network_scenario_id": str(network_run.get("scenario_id") or network.scenario_id),
                "scenario_id": inputs.scenario.scenario_id,
                "solution_id": request.solution_id,
            },
        )
    bundle = resolve_case(inputs.case_id)
    require_capability(bundle, Capability.SIMULATION)
    _snapshot_case(ctx, bundle)

    ctx.progress(0.2, "simulate", "running one-day simulation")
    ctx.check_cancelled()
    result = _as_model(
        SimulationResult,
        services.invoke(
            "simulate",
            inputs.scenario.scenario_id,
            solution,
            network,
            task_set,
            request.simulation_config,
            inputs.scenario.aircraft_config,
        ),
        "simulate",
    )
    ctx.check_cancelled()
    ctx.write_jsonl("events.jsonl", [event.model_dump(mode="json") for event in result.events])
    ctx.write_jsonl("task_states.jsonl", [task.model_dump(mode="json") for task in result.task_states])
    summary = result.model_dump(mode="json")
    summary.pop("events", None)
    summary.pop("task_states", None)
    ctx.write_json("simulation.json", summary)
    ctx.repo.put_entity(
        object_type="simulation",
        object_id=result.result_id,
        run_id=ctx.run_id,
        rel_path=ctx.paths.relative(ctx.run_dir / "simulation.json"),
        meta={
            "solution_id": request.solution_id,
            "task_set_id": request.task_set_id,
            "network_run_id": network_run_id,
            "scenario_id": inputs.scenario.scenario_id,
        },
    )
    ctx.progress(1.0, "done", "simulation written")
    return {
        "result_id": result.result_id,
        "solution_id": result.solution_id,
        "task_set_id": result.task_set_id,
        "event_count": len(result.events),
        "metrics": result.metrics.model_dump(mode="json"),
        "input_hash": result.input_hash,
        "runtime_ms": result.runtime_ms,
    }


def handle_benchmark(ctx: JobContext) -> dict[str, Any]:
    request = BenchmarkRunRequest.model_validate(ctx.params)
    bundle = resolve_case(request.case_id)
    require_capability(bundle, Capability.BUSINESS_VALIDATION)
    _snapshot_case(ctx, bundle)
    ctx.progress(0.2, "benchmark", f"validating {request.case_id}")
    ctx.check_cancelled()
    result = _as_model(
        BenchmarkResult, services.invoke("run_amazon_integrity", request.case_id), "run_amazon_integrity"
    )
    ctx.check_cancelled()
    ctx.write_json("benchmark.json", result)
    ctx.repo.put_entity(
        object_type="benchmark",
        object_id=f"{result.case_id}:{result.input_hash[:12]}",
        run_id=ctx.run_id,
        rel_path=ctx.paths.relative(ctx.run_dir / "benchmark.json"),
        meta={"case_id": result.case_id, "license_id": result.license_id},
    )
    ctx.progress(1.0, "done", "benchmark written")
    return {
        "case_id": result.case_id,
        "route_count": result.route_count,
        "total_packages": result.total_packages,
        "total_stops": result.total_stops,
        "all_passed": result.all_passed,
        "license_id": result.license_id,
        "notes": list(result.notes),
        "input_hash": result.input_hash,
        "runtime_ms": result.runtime_ms,
    }


# ------------------------------------------------------------------- 实验
def _service_target_grid(request: ExperimentRunRequest) -> tuple[list[int], list[int]]:
    """校验并返回 service_target 的 (k_values, fleet_values) 有效网格（去重保序）。"""
    raw_ks = list(request.k_values) if request.k_values else list(SERVICE_TARGET_DEFAULT_K_VALUES)
    raw_fleets = (
        list(request.fleet_values)
        if request.fleet_values
        else list(SERVICE_TARGET_DEFAULT_FLEET_VALUES)
    )
    ks: list[int] = []
    for k in raw_ks:
        if isinstance(k, bool) or not isinstance(k, int) or k < SERVICE_TARGET_MIN_K or k > SERVICE_TARGET_MAX_K:
            raise LowairError(
                ErrorCode.VALIDATION_ERROR,
                f"service_target k_values 必须是 {SERVICE_TARGET_MIN_K}..{SERVICE_TARGET_MAX_K} 的整数",
                {"k": k, "k_values": raw_ks},
            )
        if int(k) not in ks:
            ks.append(int(k))
    fleets: list[int] = []
    for fleet in raw_fleets:
        if isinstance(fleet, bool) or not isinstance(fleet, int) or fleet < 1:
            raise LowairError(
                ErrorCode.VALIDATION_ERROR,
                "service_target fleet_values 必须是正整数（总机队架数）",
                {"fleet": fleet, "fleet_values": raw_fleets},
            )
        if int(fleet) not in fleets:
            fleets.append(int(fleet))
    max_combos = int(request.max_combos)
    combos = len(ks) * len(fleets)
    if max_combos < 1 or combos > max_combos:
        raise LowairError(
            ErrorCode.VALIDATION_ERROR,
            f"service_target 组合数 {combos} 超过 max_combos={max_combos}",
            {"combos": combos, "max_combos": max_combos, "k_values": ks, "fleet_values": fleets},
        )
    return ks, fleets


def _experiment_plan(request: ExperimentRunRequest) -> list[tuple[str, str, dict[str, Any]]]:
    """返回 (experiment, variant_id, variant_params) 列表。"""
    plan: list[tuple[str, str, dict[str, Any]]] = []
    for name in request.experiments:
        if name == "k_budget":
            values = request.k_values or [1, 2, 3]
            for k in values:
                plan.append((name, f"k{k}", {"k": int(k)}))
        elif name == "siting_algorithms":
            for algorithm in (SitingAlgorithm.RANDOM, SitingAlgorithm.GREEDY, SitingAlgorithm.MILP):
                plan.append((name, str(algorithm), {"algorithm": str(algorithm)}))
        elif name == "route_policies":
            for policy in ("shortest", "low_exposure"):
                plan.append((name, policy, {"policy": policy}))
        elif name == "site_outage":
            plan.append((name, "base", {}))
        elif name == "demand_multiplier":
            multipliers = request.demand_multipliers or [0.5, 1.0, 2.0]
            for multiplier in multipliers:
                plan.append((name, f"x{multiplier:g}", {"multiplier": float(multiplier)}))
        elif name == "weather_levels":
            winds = request.wind_levels_mps or [5.0, 10.0, 15.0]
            for wind in winds:
                plan.append((name, f"wind{wind:g}", {"wind_speed_mps": float(wind)}))
        elif name == "goods_assumption":
            for factor in (0.5, 1.0, 2.0):
                plan.append((name, f"mass_x{factor:g}", {"mass_factor": factor}))
        elif name == "altitude_levels":
            for altitude_nap_m in ALTITUDE_LEVELS_NAP_M:
                plan.append(
                    (
                        name,
                        f"altitude{altitude_nap_m:g}",
                        {"cruise_nap_m": float(altitude_nap_m)},
                    )
                )
        elif name == "missing_data_sensitivity":
            for grid_step in (5.0, 10.0):
                for allow_unknown in (False, True):
                    plan.append(
                        (
                            name,
                            f"grid{grid_step:g}_unknown{int(allow_unknown)}",
                            {"grid_step_m": grid_step, "allow_unknown_passage": allow_unknown},
                        )
                    )
        elif name == "fixed_fleet_sensitivity":
            values = request.k_values or [1, 2, 3]
            for k in values:
                k_int = int(k)
                plan.append(
                    (
                        name,
                        f"k{k_int}",
                        {
                            "k": k_int,
                            "fixed_total_fleet": FIXED_TOTAL_FLEET,
                            "note": (
                                f"教学假设：总机队固定为 {FIXED_TOTAL_FLEET} 架（fixed_total_fleet="
                                f"{FIXED_TOTAL_FLEET}，不是场景默认的每站机队）；按实际选中站数 n "
                                "以商/余数分配：base = "
                                f"{FIXED_TOTAL_FLEET} // n、rem = {FIXED_TOTAL_FLEET} % n，"
                                "site_id 升序前 rem 站得 base+1，其余得 base（如 4 架/3 站 = 2,1,1，总 4）；"
                                "逐站机队以 fleet_by_site 显式映射传入仿真（覆盖 fleet_per_site）；"
                                f"K>{FIXED_TOTAL_FLEET} 的组合不运行并记失败原因 K_EXCEEDS_FIXED_FLEET；"
                                "固定总机队实验与每站固定机队实验分开，不混用"
                            ),
                        },
                    )
                )
        elif name == "selection_stability":
            for altitude_nap_m in STABILITY_ALTITUDES_NAP_M:
                for wind in STABILITY_WINDS_MPS:
                    plan.append(
                        (
                            name,
                            f"alt{altitude_nap_m:g}_wind{wind:g}",
                            {
                                "cruise_nap_m": float(altitude_nap_m),
                                "wind_speed_mps": float(wind),
                            },
                        )
                    )
        elif name == "random_orders_pairing":
            orders = float(DEFAULT_ORDERS_PER_100_RESIDENTS_PER_DAY)
            for seed_value in RANDOM_ORDERS_PAIRING_SEEDS:
                plan.append(
                    (
                        name,
                        f"seed{seed_value}",
                        {
                            "seed": int(seed_value),
                            "orders_per_100": orders,
                            "orders_per_100_residents_per_day": orders,
                            "pair": ["milp", "greedy"],
                            "note": (
                                "每个 seed 生成一份冻结任务集（固定 10 份任务文件，seed=0..9）；"
                                "同一任务集上配对比较 milp 与 greedy（base_k）；"
                                "确定性求解只求解一次后复用，不随 seed 重复凑样本"
                            ),
                        },
                    )
                )
        elif name == "service_target":
            ks, fleets = _service_target_grid(request)
            for k in ks:
                for fleet in fleets:
                    plan.append(
                        (
                            name,
                            f"k{k}_f{fleet}",
                            {
                                "k": int(k),
                                "fleet": int(fleet),
                                "note": (
                                    "MILP 求解 K 站 → 按 D11 商/余数规则把总机队 F 分配到实际选中站"
                                    "（site_id 升序，base=F//n，rem=F%n，前 rem 站 base+1）→ "
                                    "同一冻结任务集仿真"
                                ),
                            },
                        )
                    )
    return plan


def _selection_stability_summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """从成功变体行聚合稳定入选率（03 契约 §6：声明参数网格中的入选频率，不是统计置信概率）。

    分母只计成功（status == "ok"）的 selection_stability 变体；失败/不可行/限时变体逐行保留
    但不进分母。D17.1：同时报告声明网格完成度（declared/ok/failed/completeness）；
    completeness < 1 时明示“声明网格不完整，不能作全网格稳健性结论”。
    """
    experiment_rows = [row for row in rows if row.get("experiment") == "selection_stability"]
    declared = len(experiment_rows)
    ok_rows = [row for row in experiment_rows if row.get("status") == "ok"]
    scenario_count = len(ok_rows)
    infeasible_count = sum(1 for row in experiment_rows if row.get("status") == "infeasible")
    time_limited_count = sum(1 for row in experiment_rows if row.get("status") == "time_limited")
    failed_count = declared - scenario_count
    completeness = (scenario_count / declared) if declared else 0.0
    counts: dict[str, int] = {}
    for row in ok_rows:
        metrics = row.get("metrics") or {}
        selected = {str(site) for site in (metrics.get("selected_sites") or [])}
        for candidate_id in sorted(selected):
            counts[candidate_id] = counts.get(candidate_id, 0) + 1
    selection_frequency = [
        {
            "candidate_id": candidate_id,
            "count": count,
            "frequency": count / scenario_count if scenario_count else 0.0,
        }
        for candidate_id, count in counts.items()
    ]
    selection_frequency.sort(key=lambda item: (-item["frequency"], item["candidate_id"]))
    altitudes = sorted(
        {
            float((row.get("params") or {}).get("cruise_nap_m"))
            for row in experiment_rows
            if (row.get("params") or {}).get("cruise_nap_m") is not None
        }
    )
    winds = sorted(
        {
            float((row.get("params") or {}).get("wind_speed_mps"))
            for row in experiment_rows
            if (row.get("params") or {}).get("wind_speed_mps") is not None
        }
    )
    note = (
        "稳定入选率只表示候选项在所声明参数网格（cruise_nap_m × wind_speed_mps）中的入选频率："
        f"入选的成功场景数 / {scenario_count} 个成功场景；不是统计置信概率。"
        "失败变体逐行保留，但不计入分母（含 failed/infeasible/time_limited）"
    )
    if completeness < 1.0:
        note += (
            f"。声明网格不完整（成功 {scenario_count} / 声明 {declared}，"
            f"completeness={completeness:.3f}），不能作全网格稳健性结论；"
            "stable_candidates 仅表示成功场景内的入选频率"
        )
    return {
        "definition": "稳定入选率 = 在声明的参数场景集合中的入选频率，不是统计置信概率",
        "note": note,
        "denominator": "successful_variants",
        "declared_variant_count": declared,
        "scenario_count": scenario_count,
        "ok_count": scenario_count,
        "failed_variant_count": failed_count,
        "failed_count": failed_count,
        "infeasible_count": infeasible_count,
        "time_limited_count": time_limited_count,
        "completeness": completeness,
        "grid": {"cruise_nap_m": altitudes, "wind_speed_mps": winds},
        "selection_frequency": selection_frequency,
        "stable_candidates": [
            item["candidate_id"] for item in selection_frequency if item["frequency"] == 1.0
        ],
    }


def _distribution_stats(values: list[float]) -> dict[str, Any]:
    if not values:
        return {"count": 0, "mean": None, "std": None, "min": None, "max": None}
    return {
        "count": len(values),
        "mean": statistics.fmean(values),
        "std": statistics.pstdev(values),
        "min": min(values),
        "max": max(values),
    }


def _random_orders_pairing_summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """D17.2：10 个 seed 的分布（mean/std/min/max）与配对差分布（milp - greedy）。"""
    experiment_rows = [
        row for row in rows if row.get("experiment") == "random_orders_pairing"
    ]
    ok_rows = [row for row in experiment_rows if row.get("status") == "ok"]
    seeds: set[int] = set()
    task_hashes: dict[str, str] = {}
    distributions: dict[str, Any] = {}
    for row in experiment_rows:
        metrics = row.get("metrics") or {}
        raw_seed = metrics.get("seed", (row.get("params") or {}).get("seed"))
        if raw_seed is not None:
            try:
                seeds.add(int(raw_seed))
            except (TypeError, ValueError):
                pass
        if metrics.get("task_hash") is not None and raw_seed is not None:
            task_hashes[str(int(raw_seed))] = str(metrics["task_hash"])
    for metric in RANDOM_ORDERS_DIST_KEYS:
        milp_values: list[float] = []
        greedy_values: list[float] = []
        delta_values: list[float] = []
        for row in experiment_rows:
            metrics = row.get("metrics") or {}
            milp_value = (metrics.get("milp") or {}).get(metric)
            greedy_value = (metrics.get("greedy") or {}).get(metric)
            delta_value = (metrics.get("deltas") or {}).get(metric)
            for value, bucket in (
                (milp_value, milp_values),
                (greedy_value, greedy_values),
                (delta_value, delta_values),
            ):
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    bucket.append(float(value))
        distributions[metric] = {
            "milp": _distribution_stats(milp_values),
            "greedy": _distribution_stats(greedy_values),
            "paired_delta": _distribution_stats(delta_values),
        }
    ordered_seeds = sorted(seeds)
    return {
        "definition": (
            "同一 seed 的同一冻结任务集上配对比较 milp 与 greedy（base_k）；"
            "配对差 = milp - greedy；确定性选址/分配只求解一次并复用，不随 seed 重复凑样本"
        ),
        "paired_delta_direction": "milp_minus_greedy",
        "std_definition": "population_std (ddof=0)",
        "declared_seed_count": len(RANDOM_ORDERS_PAIRING_SEEDS),
        "seed_count": len(ordered_seeds),
        "seeds": ordered_seeds,
        "row_count": len(experiment_rows),
        "ok_count": len(ok_rows),
        "not_ok_count": len(experiment_rows) - len(ok_rows),
        "task_hashes": {str(seed): task_hashes[str(seed)] for seed in ordered_seeds if str(seed) in task_hashes},
        "metrics": distributions,
        "note": (
            "10 个 seed 的冻结任务文件均保存在 subruns/ 并逐行记录 task_set_id/task_hash；"
            "mean/std/min/max 只对有效数值统计（含 rejected/not_released）；配对差为 milp - greedy"
        ),
    }


def _service_target_summary(
    rows: list[dict[str, Any]],
    *,
    target_completion_rate: float | None,
    target_on_time_rate: float | None,
) -> dict[str, Any]:
    """D17.4：枚举组合表、Pareto 前沿、达标候选与诚实边界说明。"""
    target_rows = [row for row in rows if row.get("experiment") == "service_target"]
    combos: list[dict[str, Any]] = []
    feasible_items: list[dict[str, Any]] = []
    for row in target_rows:
        metrics = row.get("metrics") or {}
        params = row.get("params") or {}
        solution = metrics.get("solution") if isinstance(metrics.get("solution"), dict) else {}
        item: dict[str, Any] = {
            "variant_id": row.get("variant_id"),
            "status": row.get("status"),
            "k": metrics.get("k", params.get("k")),
            "fleet": params.get("fleet", metrics.get("total_fleet")),
            "selected_site_count": metrics.get("selected_site_count"),
            "total_fleet": metrics.get("total_fleet"),
            "fleet_allocation": metrics.get("fleet_allocation"),
            "selected_sites": metrics.get("selected_sites"),
            "coverage_ratio": metrics.get("coverage_ratio"),
            "completion_rate": metrics.get("completion_rate"),
            "on_time_rate": metrics.get("on_time_rate"),
            "p90_delivery_s": metrics.get("p90_delivery_s"),
            "unfinished": metrics.get("unfinished"),
            "not_released": metrics.get("not_released"),
            "peak_queue": metrics.get("peak_queue"),
            "optimality": metrics.get("optimality"),
            "proven_optimal": metrics.get("proven_optimal"),
            "meets_target": metrics.get("meets_target"),
            "solution_id": solution.get("solution_id"),
            "simulation_result_id": metrics.get("simulation_result_id"),
            "artifacts": list(row.get("artifacts") or []),
        }
        combos.append(item)
        required = ("completion_rate", "on_time_rate", "peak_queue", "total_fleet", "selected_site_count")
        if row.get("status") in {"ok", "time_limited"} and all(
            isinstance(item.get(key), (int, float)) and not isinstance(item.get(key), bool)
            for key in required
        ):
            feasible_items.append(item)

    def _objective_vector(item: dict[str, Any]) -> tuple[float, float, float, float, float]:
        # 目标向量：[completion_rate↑, on_time_rate↑, peak_queue↓, total_fleet↓, selected_site_count↓]
        return (
            float(item["completion_rate"]),
            float(item["on_time_rate"]),
            -float(item["peak_queue"]),
            -float(item["total_fleet"]),
            -float(item["selected_site_count"]),
        )

    def _strictly_dominates(left: dict[str, Any], right: dict[str, Any]) -> bool:
        """严格支配：left 在所有 5 个目标上不劣，且至少一个目标严格更优。"""
        lv = _objective_vector(left)
        rv = _objective_vector(right)
        not_worse = all(a >= b - 1e-12 for a, b in zip(lv, rv))
        strictly_better = any(a > b + 1e-12 for a, b in zip(lv, rv))
        return not_worse and strictly_better

    pareto_front = [
        item["variant_id"]
        for item in feasible_items
        if not any(
            _strictly_dominates(other, item)
            for other in feasible_items
            if other is not item
        )
    ]
    qualified = [item["variant_id"] for item in combos if item.get("meets_target") is True]
    targets_given = target_completion_rate is not None or target_on_time_rate is not None
    all_failed_target = bool(targets_given and not qualified)
    note = SERVICE_TARGET_NOTE
    if not targets_given:
        note += (
            "；未设置服务目标（target_completion_rate / target_on_time_rate 均为空）："
            "meets_target 为 null、qualified 为空、all_failed_target=false"
        )
    elif all_failed_target:
        note += "；所有枚举组合均未达到设定的服务目标，诚实报告：当前枚举范围内无达标组合"
    return {
        "definition": (
            "枚举 (K, F) 组合：MILP 求解 K 站 → 按 D11 商/余数规则把 F 架分配到实际选中站"
            "（site_id 升序，base=F//n，rem=F%n，前 rem 站 base+1）→ 同一冻结任务集仿真"
        ),
        "pareto_definition": (
            "目标向量 = [completion_rate↑, on_time_rate↑, peak_queue↓, total_fleet↓, selected_site_count↓]；"
            "x 被 y 严格支配当且仅当 y 在所有目标上不劣且至少一项严格更优；"
            "完全相等（无严格支配）的组合都保留在前沿；仅 status 为 ok/time_limited 且指标完整的组合参与"
        ),
        "targets": {
            "completion_rate": target_completion_rate,
            "on_time_rate": target_on_time_rate,
        },
        "combos": combos,
        "pareto_front": pareto_front,
        "qualified": qualified,
        "all_failed_target": all_failed_target,
        "note": note,
    }


def _prepare_site_outage(
    *,
    ctx: JobContext,
    inputs: ScenarioInputs,
    base_network: NetworkResult,
    base_k: int,
    sla_s: float,
    index: int,
) -> dict[str, Any]:
    """D17.3：site_outage 共享准备——求 base_k MILP 方案、生成一份冻结任务集并跑基线仿真。"""
    scenario = inputs.scenario
    prefix = _subrun_prefix(index, "site_outage", "base")
    state: dict[str, Any] = {
        "error": None,
        "artifacts": [],
        "base_index": index,
        "base_prefix": prefix,
        "orders": float(DEFAULT_ORDERS_PER_100_RESIDENTS_PER_DAY),
    }
    try:
        base_solution = _solve(
            base_network, SitingAlgorithm.MILP, base_k, scenario.siting_config, None, scenario.seed
        )
        state["base_solution"] = base_solution
        cells = services.invoke("load_cells", inputs.case_id)
        task_set = _as_model(
            TaskSet,
            services.invoke(
                "generate_task_set",
                scenario.scenario_id,
                inputs.case_id,
                cells,
                state["orders"],
                scenario.seed,
                scenario.goods_config.mass_kg_assumed,
                scenario.goods_config.volume_cm3_assumed,
                scenario.simulation_config.release_window_s,
                sla_s,
            ),
            "generate_task_set",
        )
        task_set_name = f"{prefix}_task_set.json"
        ctx.write_json(task_set_name, task_set)
        state["artifacts"].append(task_set_name)
        state["task_set"] = task_set
        state["task_set_name"] = task_set_name
        if int(base_solution.status) != int(SolverStatus.INFEASIBLE):
            sim_cfg, air_cfg = _configs_for_sites(scenario, list(base_solution.selected_sites))
            state["baseline_simulation"] = _as_model(
                SimulationResult,
                services.invoke(
                    "simulate",
                    scenario.scenario_id,
                    base_solution,
                    base_network,
                    task_set,
                    sim_cfg,
                    air_cfg,
                ),
                "simulate",
            )
        else:
            state["baseline_simulation"] = None
    except JobCancelled:
        raise
    except Exception as exc:  # noqa: BLE001 - 由 base 行如实记为 failed，不丢原因
        state["error"] = exc
    return state


def _prepare_random_orders_pairing(
    *,
    inputs: ScenarioInputs,
    base_network: NetworkResult,
    base_k: int,
) -> dict[str, Any]:
    """D17.2：对 base_k 分别求 MILP 与 GREEDY 两方案（只解一次，供 10 个 seed 复用）。"""
    scenario = inputs.scenario
    state: dict[str, Any] = {"error": None}
    try:
        state["milp_solution"] = _solve(
            base_network, SitingAlgorithm.MILP, base_k, scenario.siting_config, None, scenario.seed
        )
        state["greedy_solution"] = _solve(
            base_network, SitingAlgorithm.GREEDY, base_k, scenario.siting_config, None, scenario.seed
        )
    except JobCancelled:
        raise
    except Exception as exc:  # noqa: BLE001
        state["error"] = exc
    return state


def _prepare_service_target(
    *, ctx: JobContext, inputs: ScenarioInputs, sla_s: float
) -> dict[str, Any]:
    """D17.4：生成一份冻结任务集并保存到 run 根目录 task_set.json（所有组合共用）。"""
    scenario = inputs.scenario
    state: dict[str, Any] = {"error": None, "task_set_artifact": "task_set.json"}
    try:
        orders = float(DEFAULT_ORDERS_PER_100_RESIDENTS_PER_DAY)
        cells = services.invoke("load_cells", inputs.case_id)
        task_set = _as_model(
            TaskSet,
            services.invoke(
                "generate_task_set",
                scenario.scenario_id,
                inputs.case_id,
                cells,
                orders,
                scenario.seed,
                scenario.goods_config.mass_kg_assumed,
                scenario.goods_config.volume_cm3_assumed,
                scenario.simulation_config.release_window_s,
                sla_s,
            ),
            "generate_task_set",
        )
        ctx.write_json("task_set.json", task_set)
        state["task_set"] = task_set
        state["orders"] = orders
    except JobCancelled:
        raise
    except Exception as exc:  # noqa: BLE001
        state["error"] = exc
    return state


def handle_experiment(ctx: JobContext) -> dict[str, Any]:
    request = ExperimentRunRequest.model_validate(ctx.params)
    unknown = [name for name in request.experiments if name not in EXPERIMENTS]
    if unknown:
        raise LowairError(
            ErrorCode.VALIDATION_ERROR,
            f"unsupported experiment names: {unknown}",
            {"unsupported": unknown, "supported": list(EXPERIMENTS)},
        )
    if not request.experiments:
        raise LowairError(ErrorCode.VALIDATION_ERROR, "experiments must not be empty", {})
    for label, value in (
        ("target_completion_rate", request.target_completion_rate),
        ("target_on_time_rate", request.target_on_time_rate),
    ):
        if value is not None and not (0.0 <= float(value) <= 1.0):
            raise LowairError(
                ErrorCode.VALIDATION_ERROR,
                f"{label} must be within [0, 1]",
                {label: value},
            )
    if "service_target" in request.experiments:
        _service_target_grid(request)

    inputs = resolve_scenario(ctx.paths, ctx.repo, request.scenario_id)
    bundle = resolve_case(inputs.case_id)
    for capability in (Capability.URBAN_ROUTING, Capability.SITING, Capability.SIMULATION):
        require_capability(bundle, capability)
    _snapshot_case(ctx, bundle)

    plan = _experiment_plan(request)
    limit = int(getattr(ctx.settings, "max_experiment_subruns", 64))
    if len(plan) > limit:
        raise LowairError(
            ErrorCode.VALIDATION_ERROR,
            f"experiment grid too large: {len(plan)} > {limit}",
            {"planned": len(plan), "limit": limit},
        )

    scenario = inputs.scenario
    sla_s = planning_sla_s(ctx.settings, scenario)
    base_k = int(request.k_values[0]) if request.k_values else min(2, int(scenario.siting_config.k_max))
    ctx.progress(0.05, "base", "building base network")
    base_network = _build_network(inputs, bundle, sla_s=sla_s)
    ctx.write_json("base_network.json", base_network)

    # 共享准备（只计算一次）：动态实验共用冻结任务集/求解结果（D17.2/D17.3/D17.4）。
    shared: dict[str, Any] = {}
    if any(name == "site_outage" for name, _, _ in plan):
        anchor = next(i for i, (name, _, _) in enumerate(plan) if name == "site_outage")
        shared["site_outage"] = _prepare_site_outage(
            ctx=ctx,
            inputs=inputs,
            base_network=base_network,
            base_k=base_k,
            sla_s=sla_s,
            index=anchor,
        )
    if any(name == "random_orders_pairing" for name, _, _ in plan):
        shared["random_orders_pairing"] = _prepare_random_orders_pairing(
            inputs=inputs, base_network=base_network, base_k=base_k
        )
    if any(name == "service_target" for name, _, _ in plan):
        service_state = _prepare_service_target(ctx=ctx, inputs=inputs, sla_s=sla_s)
        service_state["target_completion_rate"] = request.target_completion_rate
        service_state["target_on_time_rate"] = request.target_on_time_rate
        service_state["max_combos"] = int(request.max_combos)
        shared["service_target"] = service_state

    # site_outage 按实际入选站展开为 base + 每站一行（D17.3）。
    execution_plan: list[tuple[str, str, dict[str, Any]]] = []
    for name, variant_id, params in plan:
        if name != "site_outage":
            execution_plan.append((name, variant_id, params))
            continue
        execution_plan.append((name, "base", {"k": base_k}))
        outage_state = shared.get("site_outage") or {}
        base_solution = outage_state.get("base_solution")
        if (
            outage_state.get("error") is None
            and base_solution is not None
            and int(base_solution.status) != int(SolverStatus.INFEASIBLE)
        ):
            for site_id in list(base_solution.selected_sites):
                execution_plan.append(
                    (name, f"outage_{site_id}", {"failed_site": str(site_id), "k": base_k})
                )

    rows: list[dict[str, Any]] = []
    for index, (name, variant_id, params) in enumerate(execution_plan):
        ctx.check_cancelled()
        ctx.progress(
            0.1 + 0.8 * (index / max(1, len(execution_plan))), name, f"{name}:{variant_id}"
        )
        artifacts: list[str] = []
        row: dict[str, Any] = {
            "experiment": name,
            "variant_id": variant_id,
            "params": params,
            "evidence_kind": EVIDENCE_KINDS.get(name, "static_network"),
            "status": "ok",
            "reason": None,
            "artifacts": [],
            "metrics": {},
        }
        row_name = f"subruns/{index:03d}_{name}_{_safe_variant_token(variant_id)}.json"
        try:
            metrics = _run_experiment_variant(
                ctx=ctx,
                name=name,
                params=params,
                inputs=inputs,
                bundle=bundle,
                base_network=base_network,
                base_k=base_k,
                sla_s=sla_s,
                index=index,
                variant_id=variant_id,
                shared=shared,
                artifacts=artifacts,
            )
            if isinstance(metrics, Solution):
                metrics = _solution_summary(metrics)
            elif isinstance(metrics, DecisionResult):
                metrics = {
                    "decision_id": metrics.decision_id,
                    "kind": str(metrics.kind),
                    "solution": _solution_summary(metrics.solution),
                    "deltas": dict(metrics.deltas),
                    "notes": list(metrics.notes),
                }
            if not isinstance(metrics, dict):
                metrics = {}
            row["metrics"] = metrics
            status, reason = _variant_metrics_status(metrics)
            row["status"] = status
            if reason is not None:
                row["reason"] = reason
        except JobCancelled:
            raise
        except LowairError as exc:
            row["status"] = "failed"
            row["reason"] = exc.to_dict()
            reason_code = exc.details.get("reason_code") if isinstance(exc.details, dict) else None
            if reason_code:
                row["reason"]["reason_code"] = str(reason_code)
        except Exception as exc:  # noqa: BLE001 - 单个变体失败不应伪造也不应中断全部
            row["status"] = "failed"
            row["reason"] = {"code": "INTERNAL_ERROR", "message": f"{type(exc).__name__}: {exc}"}
        artifacts.append(row_name)
        row["artifacts"] = list(dict.fromkeys(artifacts))
        rows.append(row)
        ctx.write_json(row_name, row)

    counts = {
        "ok": sum(1 for row in rows if row["status"] == "ok"),
        "infeasible": sum(1 for row in rows if row["status"] == "infeasible"),
        "time_limited": sum(1 for row in rows if row["status"] == "time_limited"),
        "failed": sum(1 for row in rows if row["status"] == "failed"),
    }
    experiment_kinds = {
        name: EVIDENCE_KINDS.get(name, "static_network") for name in request.experiments
    }

    stability: dict[str, Any] | None = None
    if any(row["experiment"] == "selection_stability" for row in rows):
        stability = _selection_stability_summary(rows)
    paired_summary: dict[str, Any] | None = None
    if any(row["experiment"] == "random_orders_pairing" for row in rows):
        paired_summary = _random_orders_pairing_summary(rows)
    service_target_summary: dict[str, Any] | None = None
    service_target_task_info: dict[str, Any] | None = None
    if any(row["experiment"] == "service_target" for row in rows):
        service_target_summary = _service_target_summary(
            rows,
            target_completion_rate=request.target_completion_rate,
            target_on_time_rate=request.target_on_time_rate,
        )
        st_state = shared.get("service_target") or {}
        task_set = st_state.get("task_set")
        if task_set is not None:
            service_target_task_info = {
                "task_set_id": task_set.task_set_id,
                "task_hash": task_set.hash,
                "task_count": len(task_set.tasks),
                "task_set_file": "task_set.json",
                "orders_per_100_residents_per_day": st_state.get("orders"),
            }
            service_target_summary.update(
                {
                    "task_set_id": task_set.task_set_id,
                    "task_hash": task_set.hash,
                    "task_set_file": "task_set.json",
                }
            )

    experiment_payload: dict[str, Any] = {
        "scenario_id": scenario.scenario_id,
        "experiment_kinds": experiment_kinds,
        "evidence_kind_notes": EVIDENCE_KIND_NOTES,
        "counts": counts,
        "rows": rows,
    }
    if stability is not None:
        experiment_payload["stability"] = stability
    if paired_summary is not None:
        experiment_payload["paired_summary"] = paired_summary
    if service_target_summary is not None:
        experiment_payload["service_target"] = service_target_summary
        if service_target_task_info is not None:
            experiment_payload["task_set_id"] = service_target_task_info["task_set_id"]
            experiment_payload["task_hash"] = service_target_task_info["task_hash"]
            experiment_payload["service_target_task_set"] = service_target_task_info
    ctx.write_json("experiment.json", experiment_payload)
    ctx.progress(1.0, "done", "experiment written")
    result: dict[str, Any] = {
        "scenario_id": scenario.scenario_id,
        "experiments": list(request.experiments),
        "row_count": len(rows),
        "ok_count": counts["ok"],
        # 旧字段保留：failed_count 为 status=="failed" 的异常失败行；infeasible/time_limited 单列
        "failed_count": counts["failed"],
        "infeasible_count": counts["infeasible"],
        "time_limited_count": counts["time_limited"],
        "not_ok_count": len(rows) - counts["ok"],
        "status_counts": counts,
        "experiment_kinds": experiment_kinds,
        "evidence_kind_notes": EVIDENCE_KIND_NOTES,
        "base_k": base_k,
        "base_network": _network_summary(base_network),
    }
    if stability is not None:
        result["stability"] = stability
    if paired_summary is not None:
        result["paired_summary"] = paired_summary
    if service_target_summary is not None:
        result["service_target"] = service_target_summary
        if service_target_task_info is not None:
            result["task_set_id"] = service_target_task_info["task_set_id"]
            result["task_hash"] = service_target_task_info["task_hash"]
            result["service_target_task_set"] = service_target_task_info
    return result


def _run_experiment_variant(
    *,
    ctx: JobContext,
    name: str,
    params: dict[str, Any],
    inputs: ScenarioInputs,
    bundle: CaseBundle,
    base_network: NetworkResult,
    base_k: int,
    sla_s: float,
    index: int,
    variant_id: str | None = None,
    shared: dict[str, Any] | None = None,
    artifacts: list[str] | None = None,
) -> dict[str, Any]:
    scenario = inputs.scenario
    siting_config = scenario.siting_config
    seed = scenario.seed
    resolved_variant = str(variant_id) if variant_id else _variant_id_for(name, params)
    prefix = _subrun_prefix(index, name, resolved_variant)

    if name == "k_budget":
        solution = _solve(base_network, SitingAlgorithm.MILP, int(params["k"]), siting_config, None, seed)
        _save_artifact(ctx, artifacts, f"{prefix}_solution.json", solution)
        return _solution_summary(solution)

    if name == "siting_algorithms":
        algorithm = SitingAlgorithm(params["algorithm"])
        solution = _solve(base_network, algorithm, base_k, siting_config, None, seed)
        _save_artifact(ctx, artifacts, f"{prefix}_solution.json", solution)
        return _solution_summary(solution)

    if name == "route_policies":
        route_config = scenario.route_config.model_copy(
            update={"policy": RoutePolicy(str(params["policy"]))}
        )
        network = _build_network(inputs, bundle, route_config=route_config, sla_s=sla_s)
        _save_artifact(ctx, artifacts, f"{prefix}_network.json", network)
        solution = _solve(network, SitingAlgorithm.MILP, base_k, siting_config, None, seed)
        _save_artifact(ctx, artifacts, f"{prefix}_solution.json", solution)
        return {"network": _network_summary(network), "solution": _solution_summary(solution)}

    if name == "site_outage":
        # D17.3：base 行 + 每个入选站一行；所有行动态仿真共享同一冻结任务集与基线仿真。
        state = (shared or {}).get("site_outage")
        if state is None:
            state = _prepare_site_outage(
                ctx=ctx,
                inputs=inputs,
                base_network=base_network,
                base_k=base_k,
                sla_s=sla_s,
                index=index,
            )
            if shared is not None:
                shared["site_outage"] = state
        for prepared_name in list(state.get("artifacts") or []):
            if artifacts is not None and prepared_name not in artifacts:
                artifacts.append(prepared_name)
        if state.get("error") is not None:
            error = state["error"]
            if isinstance(error, BaseException):
                raise error
            raise RuntimeError(str(error))
        base_solution = state["base_solution"]
        task_set = state["task_set"]
        baseline_simulation = state.get("baseline_simulation")
        base_prefix = str(state.get("base_prefix") or _subrun_prefix(index, "site_outage", "base"))
        if params.get("failed_site") is None:
            # 基线行：保存基线方案/仿真/事件；基线指标供各停站行对比。
            selected_sites = [str(site) for site in base_solution.selected_sites]
            _save_artifact(ctx, artifacts, f"{base_prefix}_solution.json", base_solution)
            state["base_solution_name"] = f"{base_prefix}_solution.json"
            base_metrics: dict[str, Any] | None = None
            if baseline_simulation is not None:
                base_metrics = _sim_metrics_dict(baseline_simulation)
                _save_artifact(
                    ctx,
                    artifacts,
                    f"{base_prefix}_simulation.json",
                    _simulation_summary_dict(baseline_simulation),
                )
                _save_jsonl_artifact(
                    ctx,
                    artifacts,
                    f"{base_prefix}_events.jsonl",
                    _events_rows(baseline_simulation),
                )
                state["base_simulation_name"] = f"{base_prefix}_simulation.json"
                state["base_events_name"] = f"{base_prefix}_events.jsonl"
            state["base_sim_metrics"] = base_metrics
            return {
                "k": base_k,
                "selected_sites": selected_sites,
                "selected_site_count": len(selected_sites),
                "fleet": {
                    "fleet_per_site": int(scenario.simulation_config.fleet_per_site),
                    "fleet_by_site": _effective_fleet_map(scenario, selected_sites),
                    "total_drones": (base_metrics or {}).get("total_drones"),
                    "baseline_total_drones": (base_metrics or {}).get("total_drones"),
                    "drones_migrated": 0,
                },
                "solution": _solution_summary(base_solution),
                "simulation": base_metrics,
                "simulation_metrics": base_metrics,
                "simulation_result_id": (
                    baseline_simulation.result_id if baseline_simulation is not None else None
                ),
                "task_set_id": task_set.task_set_id,
                "task_hash": task_set.hash,
                "task_count": len(task_set.tasks),
                "orders_per_100_residents_per_day": state.get("orders"),
                "note": (
                    "停站实验基线行：base_k MILP 方案 + 同一冻结任务集上的基线仿真；"
                    "各停站行复用该基线作动态差值对比"
                ),
            }
        site_id = str(params["failed_site"])
        # 复用 base 行已写出的基线产物路径，使本行 artifacts 自包含。
        for key in ("base_solution_name", "base_simulation_name", "base_events_name"):
            artifact_name = state.get(key)
            if artifact_name and artifacts is not None and artifact_name not in artifacts:
                artifacts.append(str(artifact_name))
        decision = _as_model(
            DecisionResult,
            services.invoke("decide_outage", base_network, base_solution, site_id, siting_config, False),
            "decide_outage",
        )
        derived = decision.solution
        _save_artifact(ctx, artifacts, f"{prefix}_decision.json", decision)
        _save_artifact(ctx, artifacts, f"{prefix}_solution.json", derived)
        remaining_sites = [
            str(item)
            for item in (
                decision.fixed_conditions.get("remaining_sites")
                or [site for site in base_solution.selected_sites if str(site) != site_id]
            )
        ]
        base_metrics = state.get("base_sim_metrics")
        if base_metrics is None and baseline_simulation is not None:
            base_metrics = _sim_metrics_dict(baseline_simulation)
        outage_simulation: SimulationResult | None = None
        outage_metrics: dict[str, Any] | None = None
        if int(derived.status) != int(SolverStatus.INFEASIBLE):
            sim_cfg, air_cfg = _configs_for_sites(scenario, list(derived.selected_sites))
            outage_simulation = _as_model(
                SimulationResult,
                services.invoke(
                    "simulate",
                    scenario.scenario_id,
                    derived,
                    base_network,
                    task_set,
                    sim_cfg,
                    air_cfg,
                ),
                "simulate",
            )
            outage_metrics = _sim_metrics_dict(outage_simulation)
            _save_artifact(
                ctx,
                artifacts,
                f"{prefix}_simulation.json",
                _simulation_summary_dict(outage_simulation),
            )
            _save_jsonl_artifact(
                ctx,
                artifacts,
                f"{prefix}_events.jsonl",
                _events_rows(outage_simulation),
            )
        # 受影响任务恢复：原由故障站服务的 cell 集合中的 tasks 在故障仿真中 delivered 的比例。
        affected_cells = sorted(
            {
                str(assignment.cell_id)
                for assignment in base_solution.assignments
                if str(assignment.site_id) == site_id
            }
        )
        if baseline_simulation is not None and baseline_simulation.task_states:
            affected_task_ids = {
                task.task_id
                for task in baseline_simulation.task_states
                if str(task.assigned_site) == site_id
            }
        else:
            affected_task_ids = {
                task.task_id for task in task_set.tasks if str(task.cell_id) in set(affected_cells)
            }
        recovered_task_ids: list[str] = []
        if outage_simulation is not None:
            outage_states = {task.task_id: task for task in outage_simulation.task_states}
            recovered_task_ids = [
                task_id
                for task_id in affected_task_ids
                if task_id in outage_states
                and _enum_value(outage_states[task_id].status) == "delivered"
            ]
        affected_tasks = len(affected_task_ids)
        recovered_tasks = len(recovered_task_ids)
        recovered_ratio = (recovered_tasks / affected_tasks) if affected_tasks else None
        delta_keys = (
            "delivered",
            "completion_rate",
            "on_time_rate",
            "mean_delivery_s",
            "p90_delivery_s",
            "peak_queue",
            "unfinished",
            "overdue",
            "rejected",
            "not_released",
        )
        dynamic_deltas: dict[str, Any] = {}
        for key in delta_keys:
            before = (base_metrics or {}).get(key)
            after = (outage_metrics or {}).get(key)
            if (
                isinstance(before, (int, float))
                and not isinstance(before, bool)
                and isinstance(after, (int, float))
                and not isinstance(after, bool)
            ):
                dynamic_deltas[key] = float(after) - float(before)
            else:
                dynamic_deltas[key] = None
        static_deltas = {str(key): value for key, value in dict(decision.deltas).items()}
        fleet_per_site = int(scenario.simulation_config.fleet_per_site)
        original_mapping = _effective_fleet_map(scenario, [str(s) for s in base_solution.selected_sites])
        remaining_mapping = _effective_fleet_map(scenario, remaining_sites) if remaining_sites else {}
        return {
            "site_id": site_id,
            "k": base_k,
            "remaining_sites": remaining_sites,
            "remaining_site_count": len(remaining_sites),
            "selected_sites": [str(site) for site in derived.selected_sites],
            "fleet": {
                "fleet_per_site": fleet_per_site,
                "original_total_drones": (base_metrics or {}).get("total_drones"),
                "baseline_total_drones": (base_metrics or {}).get("total_drones"),
                "remaining_total_drones": (outage_metrics or {}).get("total_drones"),
                "total_drones": (outage_metrics or {}).get("total_drones"),
                "drones_migrated": 0,
                "original_fleet_by_site": original_mapping,
                "remaining_fleet_by_site": remaining_mapping,
                "fleet_by_site": remaining_mapping,
            },
            "baseline_solution_id": base_solution.solution_id,
            "baseline_metrics": base_metrics,
            "decision_id": decision.decision_id,
            "solution": _solution_summary(derived),
            "simulation": outage_metrics,
            "simulation_metrics": outage_metrics,
            "simulation_result_id": (
                outage_simulation.result_id if outage_simulation is not None else None
            ),
            "deltas": dynamic_deltas,
            "static_deltas": static_deltas,
            "recovered_cell_count": static_deltas.get("recovered_cell_count"),
            "unrecoverable_cell_count": static_deltas.get("unrecoverable_cell_count"),
            "failed_site_assigned_cell_count": static_deltas.get("failed_site_assigned_cell_count"),
            "affected_cells": affected_cells,
            "affected_cells_count": len(affected_cells),
            "affected_tasks": affected_tasks,
            "recovered_tasks": recovered_tasks,
            "recovered_ratio": recovered_ratio,
            "task_set_id": task_set.task_set_id,
            "task_hash": task_set.hash,
            "task_count": len(task_set.tasks),
            "notes": list(decision.notes),
            "note": (
                "停站动态行：decide_outage 派生方案（其余已建站重分配，不迁移机队）在同一冻结任务集上仿真；"
                "总机数 = 剩余站数 × 每站机队；deltas = 故障仿真 - 基线仿真"
                if int(derived.status) != int(SolverStatus.INFEASIBLE)
                else "故障派生方案 INFEASIBLE：无可行重分配，未运行故障仿真"
            ),
        }

    if name == "demand_multiplier":
        base_solution = _solve(base_network, SitingAlgorithm.MILP, base_k, siting_config, None, seed)
        _save_artifact(ctx, artifacts, f"{prefix}_solution.json", base_solution)
        orders = DEFAULT_ORDERS_PER_100_RESIDENTS_PER_DAY * float(params["multiplier"])
        cells = services.invoke("load_cells", inputs.case_id)
        task_set = _as_model(
            TaskSet,
            services.invoke(
                "generate_task_set",
                scenario.scenario_id,
                inputs.case_id,
                cells,
                orders,
                seed,
                scenario.goods_config.mass_kg_assumed,
                scenario.goods_config.volume_cm3_assumed,
                scenario.simulation_config.release_window_s,
                sla_s,
            ),
            "generate_task_set",
        )
        _save_artifact(ctx, artifacts, f"{prefix}_task_set.json", task_set)
        result = _as_model(
            SimulationResult,
            services.invoke(
                "simulate",
                scenario.scenario_id,
                base_solution,
                base_network,
                task_set,
                scenario.simulation_config,
                scenario.aircraft_config,
            ),
            "simulate",
        )
        _save_artifact(ctx, artifacts, f"{prefix}_simulation.json", _simulation_summary_dict(result))
        _save_jsonl_artifact(ctx, artifacts, f"{prefix}_events.jsonl", _events_rows(result))
        return {
            "orders_per_100_residents_per_day": orders,
            "task_set_id": task_set.task_set_id,
            "task_hash": task_set.hash,
            "task_count": len(task_set.tasks),
            "metrics": _sim_metrics_dict(result),
            "simulation_result_id": result.result_id,
            "solution": _solution_summary(base_solution),
        }

    if name == "weather_levels":
        weather = _assumed_weather_snapshot(
            scenario.weather_snapshot, wind_speed_mps=float(params["wind_speed_mps"])
        )
        network = _build_network(inputs, bundle, weather=weather, sla_s=sla_s)
        _save_artifact(ctx, artifacts, f"{prefix}_network.json", network)
        solution = _solve(network, SitingAlgorithm.MILP, base_k, siting_config, None, seed)
        _save_artifact(ctx, artifacts, f"{prefix}_solution.json", solution)
        return {
            "wind_speed_mps": float(params["wind_speed_mps"]),
            "aircraft_max_wind_mps": scenario.aircraft_config.max_wind_mps,
            "weather_snapshot": weather.model_dump(mode="json"),
            "evidence_status": _enum_value(weather.evidence_status),
            "weather_evidence_status": _enum_value(weather.evidence_status),
            "network": _network_summary(network),
            "solution": _solution_summary(solution),
        }

    if name == "goods_assumption":
        mass = scenario.goods_config.mass_kg_assumed * float(params["mass_factor"])
        network = _build_network(inputs, bundle, goods_mass_kg=mass, sla_s=sla_s)
        _save_artifact(ctx, artifacts, f"{prefix}_network.json", network)
        solution = _solve(network, SitingAlgorithm.MILP, base_k, siting_config, None, seed)
        _save_artifact(ctx, artifacts, f"{prefix}_solution.json", solution)
        return {
            "goods_mass_kg_assumed": mass,
            "network": _network_summary(network),
            "solution": _solution_summary(solution),
        }

    if name == "altitude_levels":
        # T15（03 契约 §4 P1）：固定巡航高程逐个平面完整重算网络，不混合多平面。
        # cruise_nap_m 是 NAP 基准面的高程，不是 AGL。
        altitude_nap_m = float(params["cruise_nap_m"])
        route_config = scenario.route_config.model_copy(
            update={"cruise_nap_m": altitude_nap_m}
        )
        network = _build_network(inputs, bundle, route_config=route_config, sla_s=sla_s)
        _save_artifact(ctx, artifacts, f"{prefix}_network.json", network)
        solution = _solve(network, SitingAlgorithm.MILP, base_k, siting_config, None, seed)
        _save_artifact(ctx, artifacts, f"{prefix}_solution.json", solution)
        route_levels = sorted({float(route.cruise_nap_m) for route in network.routes})
        return {
            "cruise_nap_m": altitude_nap_m,
            "altitude_datum": "NAP",
            "note": (
                "cruise_nap_m 是 NAP 基准面上的固定巡航平面高程，不是 AGL；"
                "每条完整路径只采用这一个平面（不在路径中换层）"
            ),
            "route_config": route_config.model_dump(mode="json"),
            "route_cruise_nap_levels_m": route_levels,
            "route_planes_match_variant": all(
                abs(level - altitude_nap_m) < 1e-9 for level in route_levels
            ),
            "network": _network_summary(network),
            "solution": _solution_summary(solution),
        }

    if name == "missing_data_sensitivity":
        update: dict[str, Any] = {
            "grid_step_m": float(params["grid_step_m"]),
            "allow_unknown_passage": bool(params["allow_unknown_passage"]),
        }
        if update["allow_unknown_passage"]:
            # 上界情景必须带预先冻结的显式代理；取有效需求格的最大观测密度（人/km²），
            # 只用于敏感性实验，结果单列 assumed_exposure，不与观测暴露混排。
            from shapely.geometry import shape as _shape

            cells = services.invoke("load_cells", inputs.case_id)
            densities: list[float] = []
            for cell in cells:
                if cell.population_count is None:
                    continue
                polygon = cell.polygon_rd
                geometry = polygon.model_dump() if hasattr(polygon, "model_dump") else polygon
                area = float(_shape(geometry).area)
                if area > 0.0:
                    densities.append(float(cell.population_count) / area * 1_000_000.0)
            update["unknown_upper_bound_proxy"] = float(max(densities)) if densities else 0.0
        route_config = scenario.route_config.model_copy(update=update)
        network = _build_network(inputs, bundle, route_config=route_config, sla_s=sla_s)
        _save_artifact(ctx, artifacts, f"{prefix}_network.json", network)
        return {"route_config": route_config.model_dump(mode="json"), "network": _network_summary(network)}

    if name == "fixed_fleet_sensitivity":
        # D11（03 契约 §6）：总机队固定为 FIXED_TOTAL_FLEET 架；按实际选中站数 n 分配
        # base = F // n、rem = F % n，site_id 升序前 rem 站得 base+1，其余得 base；
        # 逐站机队以显式映射 fleet_by_site 传入仿真，不再用每站固定 fleet_per_site。
        k = int(params["k"])
        if k <= 0:
            raise LowairError(
                ErrorCode.VALIDATION_ERROR,
                "fixed_fleet_sensitivity requires k >= 1",
                {"k": k},
            )
        if k > FIXED_TOTAL_FLEET:
            raise LowairError(
                ErrorCode.VALIDATION_ERROR,
                f"K_EXCEEDS_FIXED_FLEET: k={k} 超过固定总机队 {FIXED_TOTAL_FLEET}，"
                "该组合不得运行（不得静默增加机队）",
                {
                    "reason_code": "K_EXCEEDS_FIXED_FLEET",
                    "k": k,
                    "fixed_total_fleet": FIXED_TOTAL_FLEET,
                },
            )
        solution = _solve(base_network, SitingAlgorithm.MILP, k, siting_config, None, seed)
        _save_artifact(ctx, artifacts, f"{prefix}_solution.json", solution)
        selected_sites = sorted(str(site_id) for site_id in solution.selected_sites)
        selected_count = len(selected_sites)
        if selected_count > FIXED_TOTAL_FLEET:
            raise LowairError(
                ErrorCode.VALIDATION_ERROR,
                f"K_EXCEEDS_FIXED_FLEET: 实际选中站数 {selected_count} 超过固定总机队 "
                f"{FIXED_TOTAL_FLEET}，该组合不得运行",
                {
                    "reason_code": "K_EXCEEDS_FIXED_FLEET",
                    "selected_site_count": selected_count,
                    "fixed_total_fleet": FIXED_TOTAL_FLEET,
                },
            )
        if selected_count == 0:
            fleet_allocation: dict[str, int] = {}
            total_drones = 0
        else:
            base, rem = divmod(FIXED_TOTAL_FLEET, selected_count)
            fleet_allocation = {
                site_id: base + (1 if position < rem else 0)
                for position, site_id in enumerate(selected_sites)
            }
            total_drones = sum(fleet_allocation.values())
        fleet_by_site = dict(fleet_allocation)
        # 存在映射时覆盖 fleet_per_site；两份配置同步推导（fleet_per_site 置 0 避免被误当每站机队）。
        simulation_config = scenario.simulation_config.model_copy(
            update={"fleet_per_site": 0, "fleet_by_site": fleet_by_site}
        )
        aircraft_config = scenario.aircraft_config.model_copy(
            update={"fleet_per_site": 0, "fleet_by_site": fleet_by_site}
        )
        orders = float(DEFAULT_ORDERS_PER_100_RESIDENTS_PER_DAY)
        cells = services.invoke("load_cells", inputs.case_id)
        task_set = _as_model(
            TaskSet,
            services.invoke(
                "generate_task_set",
                scenario.scenario_id,
                inputs.case_id,
                cells,
                orders,
                seed,
                scenario.goods_config.mass_kg_assumed,
                scenario.goods_config.volume_cm3_assumed,
                simulation_config.release_window_s,
                sla_s,
            ),
            "generate_task_set",
        )
        _save_artifact(ctx, artifacts, f"{prefix}_task_set.json", task_set)
        simulation = _as_model(
            SimulationResult,
            services.invoke(
                "simulate",
                scenario.scenario_id,
                solution,
                base_network,
                task_set,
                simulation_config,
                aircraft_config,
            ),
            "simulate",
        )
        sim_metrics = simulation.metrics
        _save_artifact(ctx, artifacts, f"{prefix}_simulation.json", _simulation_summary_dict(simulation))
        _save_jsonl_artifact(ctx, artifacts, f"{prefix}_events.jsonl", _events_rows(simulation))
        return {
            "k": k,
            "fixed_total_fleet": FIXED_TOTAL_FLEET,
            "fleet_allocation": fleet_allocation,
            "fleet_by_site": fleet_by_site,
            "selected_site_count": selected_count,
            "total_drones": total_drones,
            "within_fixed_total_fleet": total_drones <= FIXED_TOTAL_FLEET,
            "note": (
                f"教学假设：总机队固定为 {FIXED_TOTAL_FLEET} 架（fixed_total_fleet="
                f"{FIXED_TOTAL_FLEET}）；按实际选中站数 n={selected_count} 以商/余数分配："
                f"base={FIXED_TOTAL_FLEET} // nsites，rem={FIXED_TOTAL_FLEET} % nsites，"
                "site_id 升序前 rem 站得 base+1、其余得 base；"
                f"fleet_allocation={fleet_allocation}，total_drones=sum(fleet_allocation)="
                f"{total_drones}。逐站机队仅由 fleet_by_site 映射给出（覆盖 fleet_per_site），"
                "simulation_config 与 aircraft_config 的 fleet_by_site 已同步；"
                "固定总机队实验与每站固定机队实验分开，不混用"
            ),
            "orders_per_100_residents_per_day": orders,
            "task_set_id": task_set.task_set_id,
            "task_hash": task_set.hash,
            "task_count": len(task_set.tasks),
            "simulation_config_fleet_by_site": simulation_config.fleet_by_site,
            "aircraft_config_fleet_by_site": aircraft_config.fleet_by_site,
            "solution": _solution_summary(solution),
            "simulation_result_id": simulation.result_id,
            "simulation_metrics": _sim_metrics_dict(simulation),
            "simulation": {
                "result_id": simulation.result_id,
                "solution_id": simulation.solution_id,
                "task_set_id": simulation.task_set_id,
                "released": sim_metrics.released,
                "not_released": sim_metrics.not_released,
                "delivered": sim_metrics.delivered,
                "completion_rate": sim_metrics.completion_rate,
                "on_time_rate": sim_metrics.on_time_rate,
                "mean_delivery_s": sim_metrics.mean_delivery_s,
                "p90_delivery_s": sim_metrics.p90_delivery_s,
                "peak_queue": sim_metrics.peak_queue,
                "total_drones": sim_metrics.total_drones,
                "warnings": list(simulation.warnings),
            },
        }

    if name == "selection_stability":
        # 稳定入选率：在声明的固定参数网格（NAP 巡航高程 × 风速）中逐格重算网络并求解，
        # 汇总在 handle_experiment 里从成功行聚合；单个变体失败如实记为 failed，不中断全部。
        cruise_nap_m = float(params["cruise_nap_m"])
        wind_mps = float(params["wind_speed_mps"])
        route_config = scenario.route_config.model_copy(update={"cruise_nap_m": cruise_nap_m})
        weather = _assumed_weather_snapshot(scenario.weather_snapshot, wind_speed_mps=wind_mps)
        network = _build_network(
            inputs, bundle, route_config=route_config, weather=weather, sla_s=sla_s
        )
        _save_artifact(ctx, artifacts, f"{prefix}_network.json", network)
        solution = _solve(network, SitingAlgorithm.MILP, base_k, siting_config, None, seed)
        _save_artifact(ctx, artifacts, f"{prefix}_solution.json", solution)
        proof = _solution_proof_dict(solution)
        raw_optimality = solution.stage_status.get("optimality")
        return {
            "cruise_nap_m": cruise_nap_m,
            "wind_speed_mps": wind_mps,
            "selected_sites": list(solution.selected_sites),
            "coverage_ratio": float(solution.coverage_metrics.coverage_ratio),
            "eligible_edge_count": sum(1 for edge in network.edges if edge.eligible),
            "optimality": proof["optimality"],
            "raw_optimality": None if raw_optimality is None else str(raw_optimality),
            "proven_optimal": proof["proven_optimal"],
            "solver_status": int(solution.status),
            "mip_gap": solution.mip_gap,
            "weather_snapshot": weather.model_dump(mode="json"),
            "evidence_status": _enum_value(weather.evidence_status),
            "weather_evidence_status": _enum_value(weather.evidence_status),
            "network": _network_summary(network),
            "solution": _solution_summary(solution),
        }

    if name == "random_orders_pairing":
        # D17.2：10 份固定冻结任务文件（seed=0..9）；同一任务集上配对比较 milp 与 greedy。
        state = (shared or {}).get("random_orders_pairing")
        if state is None:
            state = _prepare_random_orders_pairing(
                inputs=inputs, base_network=base_network, base_k=base_k
            )
            if shared is not None:
                shared["random_orders_pairing"] = state
        if state.get("error") is not None:
            error = state["error"]
            if isinstance(error, BaseException):
                raise error
            raise RuntimeError(str(error))
        seed_value = int(params["seed"])
        milp_solution = state["milp_solution"]
        greedy_solution = state["greedy_solution"]
        orders = float(DEFAULT_ORDERS_PER_100_RESIDENTS_PER_DAY)
        cells = services.invoke("load_cells", inputs.case_id)
        task_set = _as_model(
            TaskSet,
            services.invoke(
                "generate_task_set",
                scenario.scenario_id,
                inputs.case_id,
                cells,
                orders,
                seed_value,
                scenario.goods_config.mass_kg_assumed,
                scenario.goods_config.volume_cm3_assumed,
                scenario.simulation_config.release_window_s,
                sla_s,
            ),
            "generate_task_set",
        )
        _save_artifact(ctx, artifacts, f"{prefix}_task_set.json", task_set)
        _save_artifact(ctx, artifacts, f"{prefix}_solution_milp.json", milp_solution)
        _save_artifact(ctx, artifacts, f"{prefix}_solution_greedy.json", greedy_solution)
        milp_summary = _solution_summary(milp_solution)
        greedy_summary = _solution_summary(greedy_solution)
        policy_metrics: dict[str, dict[str, Any] | None] = {}
        policy_result_ids: dict[str, str | None] = {}
        for policy, solution in (("milp", milp_solution), ("greedy", greedy_solution)):
            if int(solution.status) == int(SolverStatus.INFEASIBLE):
                policy_metrics[policy] = None
                policy_result_ids[policy] = None
                continue
            simulation = _as_model(
                SimulationResult,
                services.invoke(
                    "simulate",
                    scenario.scenario_id,
                    solution,
                    base_network,
                    task_set,
                    scenario.simulation_config,
                    scenario.aircraft_config,
                ),
                "simulate",
            )
            policy_metrics[policy] = _sim_metrics_dict(simulation)
            policy_result_ids[policy] = simulation.result_id
            _save_artifact(
                ctx,
                artifacts,
                f"{prefix}_simulation_{policy}.json",
                _simulation_summary_dict(simulation),
            )
            _save_jsonl_artifact(
                ctx,
                artifacts,
                f"{prefix}_events_{policy}.jsonl",
                _events_rows(simulation),
            )

        def _policy_block(
            policy: str, summary: dict[str, Any]
        ) -> dict[str, Any] | None:
            metrics_dict = policy_metrics.get(policy)
            if metrics_dict is None:
                return None
            block = dict(metrics_dict)
            block.update(
                {
                    "solution_id": summary.get("solution_id"),
                    "selected_sites": summary.get("selected_sites"),
                    "optimality": summary.get("optimality"),
                    "proven_optimal": summary.get("proven_optimal"),
                    "solver_status": summary.get("status"),
                    "simulation_result_id": policy_result_ids.get(policy),
                }
            )
            return block

        paired_deltas: dict[str, Any] = {}
        for key in RANDOM_ORDERS_DELTA_KEYS:
            milp_value = (policy_metrics.get("milp") or {}).get(key)
            greedy_value = (policy_metrics.get("greedy") or {}).get(key)
            if (
                isinstance(milp_value, (int, float))
                and not isinstance(milp_value, bool)
                and isinstance(greedy_value, (int, float))
                and not isinstance(greedy_value, bool)
            ):
                paired_deltas[key] = float(milp_value) - float(greedy_value)
            else:
                paired_deltas[key] = None
        return {
            "seed": seed_value,
            "orders_per_100_residents_per_day": orders,
            "base_k": base_k,
            "task_set_id": task_set.task_set_id,
            "task_hash": task_set.hash,
            "task_count": len(task_set.tasks),
            "milp": _policy_block("milp", milp_summary),
            "greedy": _policy_block("greedy", greedy_summary),
            "deltas": paired_deltas,
            "paired_delta": {"direction": "milp_minus_greedy", "metrics": dict(paired_deltas)},
            "milp_solution": milp_summary,
            "greedy_solution": greedy_summary,
            "note": (
                "同一 seed 的同一冻结任务集上配对比较 milp 与 greedy（base_k）；"
                "配对差 = milp - greedy；确定性求解只求解一次并复用"
            ),
        }

    if name == "service_target":
        # D17.4：每个 (K, F)：MILP 求 K 站 → D11 商/余数分配 F 架 → 同一冻结任务集仿真。
        state = (shared or {}).get("service_target")
        if state is None:
            state = _prepare_service_target(ctx=ctx, inputs=inputs, sla_s=sla_s)
            if shared is not None:
                shared["service_target"] = state
        if state.get("error") is not None:
            error = state["error"]
            if isinstance(error, BaseException):
                raise error
            raise RuntimeError(str(error))
        task_set = state["task_set"]
        target_cr = state.get("target_completion_rate")
        target_on_time = state.get("target_on_time_rate")
        k = int(params["k"])
        fleet = int(params["fleet"])
        solution = _solve(base_network, SitingAlgorithm.MILP, k, siting_config, None, seed)
        _save_artifact(ctx, artifacts, f"{prefix}_solution.json", solution)
        solution_summary = _solution_summary(solution)
        proof = solution_summary.get("solution_proof") or {}
        selected_sites = sorted(str(site) for site in solution.selected_sites)
        selected_count = len(selected_sites)
        if selected_count == 0 or int(solution.status) == int(SolverStatus.INFEASIBLE):
            infeasible_reason = (
                f"求解器返回 INFEASIBLE(status={int(solution.status)})：K={k} 未得到可行站点集合"
                if int(solution.status) == int(SolverStatus.INFEASIBLE)
                else f"selected_site_count=0（K={k} 未选中任何站点，empty/infeasible，无可仿真方案）"
            )
            return {
                "k": k,
                "selected_site_count": selected_count,
                "selected_sites": selected_sites,
                "total_fleet": fleet,
                "allocated_fleet": 0,
                "fleet_allocation": {},
                "coverage_ratio": float(solution.coverage_metrics.coverage_ratio),
                "completion_rate": None,
                "on_time_rate": None,
                "mean_delivery_s": None,
                "p90_delivery_s": None,
                "delivered": None,
                "released": None,
                "on_time": None,
                "overdue": None,
                "rejected": None,
                "unfinished": None,
                "not_released": None,
                "peak_queue": None,
                "total_drones": 0,
                "optimality": proof.get("optimality"),
                "proven_optimal": proof.get("proven_optimal"),
                "meets_target": None,
                "solution": solution_summary,
                "simulation": None,
                "simulation_result_id": None,
                "task_set_id": task_set.task_set_id,
                "task_hash": task_set.hash,
                "infeasible": True,
                "infeasible_reason": infeasible_reason,
                "note": "无可行站点/方案，记为 infeasible；不伪造成 ok，也不运行仿真",
            }
        fleet_allocation = _allocate_fleet_by_remainder(fleet, selected_sites)
        simulation_config = scenario.simulation_config.model_copy(
            update={"fleet_by_site": dict(fleet_allocation)}
        )
        aircraft_config = scenario.aircraft_config.model_copy(
            update={"fleet_by_site": dict(fleet_allocation)}
        )
        simulation = _as_model(
            SimulationResult,
            services.invoke(
                "simulate",
                scenario.scenario_id,
                solution,
                base_network,
                task_set,
                simulation_config,
                aircraft_config,
            ),
            "simulate",
        )
        _save_artifact(ctx, artifacts, f"{prefix}_simulation.json", _simulation_summary_dict(simulation))
        _save_jsonl_artifact(ctx, artifacts, f"{prefix}_events.jsonl", _events_rows(simulation))
        sim_metrics = simulation.metrics
        completion_rate = float(sim_metrics.completion_rate)
        on_time_rate = float(sim_metrics.on_time_rate)
        target_checks: list[bool] = []
        if target_cr is not None:
            target_checks.append(completion_rate >= float(target_cr))
        if target_on_time is not None:
            target_checks.append(on_time_rate >= float(target_on_time))
        meets_target = all(target_checks) if target_checks else None
        return {
            "k": k,
            "selected_site_count": selected_count,
            "selected_sites": selected_sites,
            "total_fleet": sum(fleet_allocation.values()),
            "allocated_fleet": sum(fleet_allocation.values()),
            "fleet_allocation": fleet_allocation,
            "coverage_ratio": float(solution.coverage_metrics.coverage_ratio),
            "completion_rate": completion_rate,
            "on_time_rate": on_time_rate,
            "mean_delivery_s": sim_metrics.mean_delivery_s,
            "p90_delivery_s": sim_metrics.p90_delivery_s,
            "delivered": sim_metrics.delivered,
            "released": sim_metrics.released,
            "on_time": sim_metrics.on_time,
            "overdue": sim_metrics.overdue,
            "rejected": sim_metrics.rejected,
            "unfinished": sim_metrics.unfinished,
            "not_released": sim_metrics.not_released,
            "peak_queue": sim_metrics.peak_queue,
            "total_drones": sim_metrics.total_drones,
            "optimality": proof.get("optimality"),
            "proven_optimal": proof.get("proven_optimal"),
            "meets_target": meets_target,
            "target_completion_rate": target_cr,
            "target_on_time_rate": target_on_time,
            "solution": solution_summary,
            "simulation": _sim_metrics_dict(simulation),
            "simulation_result_id": simulation.result_id,
            "task_set_id": task_set.task_set_id,
            "task_hash": task_set.hash,
            "note": (
                "组合 (K, F)：MILP 求解 K 站；按 D11 规则以实际选中站数 n 做商/余数分配"
                "（site_id 升序，前 rem 站 base+1）；同一冻结任务集仿真"
            ),
        }

    raise LowairError(
        ErrorCode.VALIDATION_ERROR, f"unsupported experiment: {name}", {"experiment": name}
    )


def register_defaults() -> None:
    """注册默认处理器；不覆盖已存在的注册（测试替身优先）。"""
    defaults = {
        RunKind.PREPARE.value: handle_prepare,
        RunKind.NETWORK.value: handle_network,
        RunKind.SITING.value: handle_siting,
        RunKind.DECISION.value: handle_decision,
        RunKind.TASK_SET.value: handle_task_set,
        RunKind.BENCHMARK.value: handle_benchmark,
        RunKind.SIMULATION.value: handle_simulation,
        RunKind.EXPERIMENT.value: handle_experiment,
    }
    DEFAULT_HANDLERS.clear()
    DEFAULT_HANDLERS.update(defaults)
    for kind, handler in defaults.items():
        register(kind, handler, override=False)


def is_default_handler(kind: Any) -> bool:
    """当前注册的处理器是否为本模块的默认实现（测试替身返回 False）。"""
    from .registry import _HANDLERS  # noqa: PLC0415 - 避免循环导入

    return _HANDLERS.get(str(kind)) is DEFAULT_HANDLERS.get(str(kind))


def require_services(methods: tuple[str, ...] | list[str]) -> None:
    """提交前确认所需服务可用；缺失时抛 UNSUPPORTED_CAPABILITY（不是 500）。"""
    for method in methods:
        services.resolve(method)


__all__ = [
    "ALTITUDE_LEVELS_NAP_M",
    "DECISION_SERVICES",
    "DEFAULT_HANDLERS",
    "DEFAULT_ORDERS_PER_100_RESIDENTS_PER_DAY",
    "EVIDENCE_KINDS",
    "EVIDENCE_KIND_NOTES",
    "FIXED_TOTAL_FLEET",
    "RANDOM_ORDERS_PAIRING_SEEDS",
    "REQUIRED_SERVICES",
    "EXPERIMENTS",
    "REQUIRED_CAPABILITY",
    "SERVICE_TARGET_DEFAULT_FLEET_VALUES",
    "SERVICE_TARGET_DEFAULT_K_VALUES",
    "SERVICE_TARGET_NOTE",
    "STABILITY_ALTITUDES_NAP_M",
    "STABILITY_WINDS_MPS",
    "ScenarioInputs",
    "handle_benchmark",
    "handle_decision",
    "handle_experiment",
    "handle_network",
    "handle_prepare",
    "handle_simulation",
    "handle_siting",
    "handle_task_set",
    "is_default_handler",
    "planning_sla_s",
    "require_services",
    "read_model",
    "register_defaults",
    "require_capability",
    "require_run",
    "resolve_case",
    "resolve_network_run",
    "resolve_scenario",
    "resolve_solution",
    "resolve_task_set",
    "stable_hash",
]
