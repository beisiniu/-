"""三个决策动作：增一站、强制某站、停一站即时恢复。

共同约束（03 契约 §5.3—§5.5 与 T10 验收）：
- 输入对象只读；父方案的网络指纹必须与传入网络一致，否则 STALE_INPUT；
- 每个结果都带 ``parent_solution_id`` 与固定条件；
- 增一站固定原集合枚举（增量建设），并与 K+1 从头重解（规划重设计）分开报告；
- 强制某站是在同一模型上加 ``x_i = 1`` 重解，差异全部实算；
- 停站只用其余已建站重新分配，机队不迁移，并区分“发运失效”与“屋顶整体不可用”；
- 容量约束启用时（``siting_config.capacity_enabled``）三个动作按容量口径执行：
  增一站与停站在固定站点集合上用容量感知启发式分配（不称最优），强制站在同一
  算法（MILP 父方案即容量两阶段 MILP）上追加强制站后重解；均不做事后重分配。
"""

from __future__ import annotations

from typing import Any, Optional

import numpy as np

from ..hashing import stable_hash
from ..schemas import (
    DecisionKind,
    DecisionResult,
    ErrorCode,
    LowairError,
    SitingAlgorithm,
    SitingConfig,
    Solution,
    SolverStatus,
)
from ..schemas.results import NetworkResult
from ..siting.assignment import evaluate_site_set
from ..siting.capacity_assignment import (
    CAPACITY_ASSIGNMENT_RULE,
    CAPACITY_ASSIGNMENT_SOURCE,
    evaluate_site_set_capacity,
)
from ..siting.engine import (
    CAPACITY_HEURISTIC_NOTE,
    CAPACITY_MODEL_TOKEN,
    derive_outage_siting_config,
    require_costs_if_budget,
    resolve_budget,
    run_fixed_site_set,
    run_siting,
)
from ..siting.matrix import build_service_matrix
from ..siting.milp import solution_proof
from .diff import SolutionDiff, diff_solutions

COST_TOLERANCE = 1e-9


def _objective(solution: Solution, key: str, default: float = 0.0) -> float:
    value = solution.objective.get(key)
    return default if value is None else float(value)


def _parent_k(parent: Solution) -> int:
    value = parent.objective.get("k")
    if value is None:
        return len(parent.selected_sites)
    return int(round(float(value)))


def _parent_seed(parent: Solution) -> int:
    value = parent.objective.get("seed")
    return 0 if value is None else int(round(float(value)))


def _parent_budget(parent: Solution, siting_config: SitingConfig) -> Optional[float]:
    """决策沿用父方案实际使用的预算；父方案未记录时回落到场景配置。"""

    if "budget_assumed" in parent.objective:
        return float(parent.objective["budget_assumed"])
    return resolve_budget(siting_config, None)


def _verify_network(parent: Solution, network: NetworkResult) -> list[str]:
    recorded = parent.stage_status.get("network_input_hash")
    if recorded is None:
        return ["父方案未记录网络指纹，无法校验矩阵一致性；请确认未更换网络。"]
    if recorded != network.input_hash:
        raise LowairError(
            ErrorCode.STALE_INPUT,
            "传入网络与父方案使用的网络不一致，决策拒绝在旧矩阵上计算。",
            {
                "parent_network_input_hash": recorded,
                "network_input_hash": network.input_hash,
            },
        )
    return []


def _config_drift_notes(parent: Solution, siting_config: SitingConfig) -> list[str]:
    recorded = parent.stage_status.get("siting_config_hash")
    if recorded is None or recorded == stable_hash(siting_config):
        return []
    return [
        "传入的 siting_config 与父方案记录的配置不同；决策按传入配置执行，"
        "并在 fixed_conditions 中记录。"
    ]


def _capacity_drift_notes(parent: Solution, siting_config: SitingConfig) -> list[str]:
    """容量开关与父方案不一致时如实提示；一致且启用时说明容量口径。"""

    parent_enabled = float(parent.objective.get("capacity_enabled", 0.0)) > 0.5
    config_enabled = bool(siting_config.capacity_enabled)
    if parent_enabled == config_enabled:
        if config_enabled:
            return [
                "容量约束启用：决策按传入 siting_config 的容量参数执行，逐站满足 "
                "Σ q_j ≤ C_i，网格整组不可拆分，不做事后重分配。"
            ]
        return []
    return [
        "注意：父方案的 capacity_enabled 标记与传入 siting_config 不一致；"
        f"决策按传入配置执行（capacity_enabled={str(config_enabled).lower()}），"
        "前后指标差异含容量口径变化，请谨慎解读。"
    ]


def _fixed_conditions(
    *,
    parent: Solution,
    network: NetworkResult,
    siting_config: SitingConfig,
    k: int,
    budget: Optional[float],
    seed: int,
    extra: dict[str, Any],
) -> dict[str, Any]:
    conditions: dict[str, Any] = {
        "parent_solution_id": parent.solution_id,
        "parent_selected_sites": list(parent.selected_sites),
        "parent_algorithm": str(parent.algorithm.value),
        "parent_input_hash": parent.input_hash,
        "k": k,
        "budget_assumed": budget,
        "seed": seed,
        "forced_sites": list(siting_config.forced_sites),
        "disabled_sites": list(siting_config.disabled_sites),
        "weight_scale": siting_config.weight_scale,
        "time_limit_s": siting_config.time_limit_s,
        "mip_rel_gap": siting_config.mip_rel_gap,
        "capacity_enabled": bool(siting_config.capacity_enabled),
        "capacity": (
            CAPACITY_MODEL_TOKEN if siting_config.capacity_enabled else "disabled"
        ),
        "network_id": network.network_id,
        "network_input_hash": network.input_hash,
        "scenario_id": network.scenario_id,
        "case_id": network.case_id,
    }
    if siting_config.capacity_enabled:
        conditions["capacity_per_site_tasks"] = (
            siting_config.capacity_per_site_tasks
        )
        conditions["capacity_orders_per_100_residents_per_day"] = (
            siting_config.capacity_orders_per_100_residents_per_day
        )
        conditions["capacity_window_s"] = siting_config.capacity_window_s
    conditions.update(extra)
    return conditions


def _coverage_deltas(parent: Solution, child: Solution) -> dict[str, float]:
    before_ratio = float(parent.coverage_metrics.coverage_ratio)
    after_ratio = float(child.coverage_metrics.coverage_ratio)
    before_weight = float(parent.coverage_metrics.covered_weight)
    after_weight = float(child.coverage_metrics.covered_weight)
    before_mean = _objective(parent, "weighted_mean_delivery_s")
    after_mean = _objective(child, "weighted_mean_delivery_s")
    before_time = _objective(parent, "weighted_service_time_s")
    after_time = _objective(child, "weighted_service_time_s")
    return {
        "coverage_ratio_before": before_ratio,
        "coverage_ratio_after": after_ratio,
        "coverage_ratio_delta": after_ratio - before_ratio,
        "covered_weight_before": before_weight,
        "covered_weight_after": after_weight,
        "covered_weight_delta": after_weight - before_weight,
        "weighted_mean_delivery_s_before": before_mean,
        "weighted_mean_delivery_s_after": after_mean,
        "weighted_mean_delivery_s_delta": after_mean - before_mean,
        "weighted_service_time_s_before": before_time,
        "weighted_service_time_s_after": after_time,
        "weighted_service_time_s_delta": after_time - before_time,
    }


def _diff_deltas(diff: SolutionDiff) -> dict[str, float]:
    return {
        "benefited_cell_count": float(len(diff.newly_covered) + len(diff.improved)),
        "harmed_cell_count": float(len(diff.lost) + len(diff.worsened)),
        "benefited_weight": float(diff.benefited_weight),
        "harmed_weight": float(diff.harmed_weight),
        "newly_covered_cell_count": float(len(diff.newly_covered)),
        "lost_cell_count": float(len(diff.lost)),
        "improved_cell_count": float(len(diff.improved)),
        "worsened_cell_count": float(len(diff.worsened)),
        "reassigned_cell_count": float(len(diff.reassigned)),
    }


def _proven(solution: Solution) -> float:
    """D6：统一由 solution_proof 判定，不再只看 status==0（容差最优/限时可行不算已证）。"""

    return 1.0 if solution_proof(solution)["proven_optimal"] else 0.0


def _status_token(solution: Solution) -> str:
    return solution.status.name.lower()


def _decision_id(parent: Solution, kind: DecisionKind, extra: Any) -> str:
    return "dec_" + stable_hash(parent.solution_id, str(kind.value), extra)[:16]


class DecisionService:
    """决策动作实现；``siting.service.SitingService`` 继承本类以满足冻结协议。"""

    # ------------------------------------------------------------------
    def decide_add_one(
        self, network: NetworkResult, parent: Solution, siting_config: SitingConfig
    ) -> DecisionResult:
        notes = _verify_network(parent, network)
        notes.extend(_config_drift_notes(parent, siting_config))
        notes.extend(_capacity_drift_notes(parent, siting_config))

        algorithm = parent.algorithm
        if not isinstance(algorithm, SitingAlgorithm):  # pragma: no cover
            raise LowairError(
                ErrorCode.VALIDATION_ERROR, f"父方案算法非法：{algorithm!r}"
            )
        k = _parent_k(parent)
        budget = _parent_budget(parent, siting_config)
        seed = _parent_seed(parent)

        matrix = build_service_matrix(network, siting_config)
        require_costs_if_budget(matrix, budget)
        known = set(matrix.candidate_ids)
        unknown = [site for site in parent.selected_sites if site not in known]
        if unknown:
            raise LowairError(
                ErrorCode.STALE_INPUT,
                "父方案站点不在当前候选集中：" + ",".join(unknown),
                {"unknown_site_ids": unknown},
            )

        capacity_active = matrix.capacity_enabled
        parent_mask = np.array(
            [cid in set(parent.selected_sites) for cid in matrix.candidate_ids],
            dtype=bool,
        )
        if capacity_active:
            # 容量版：父集合与 S∪{c} 都用容量感知分配（不是覆盖并集）
            base = evaluate_site_set_capacity(matrix, parent_mask)
        else:
            base = evaluate_site_set(matrix, parent_mask)

        ranked: list[tuple[float, float, int]] = []
        for candidate in range(matrix.m):
            if parent_mask[candidate] or not matrix.selectable[candidate]:
                continue
            if budget is not None and matrix.costs is not None:
                if (
                    base.total_cost + float(matrix.costs[candidate])
                    > float(budget) + COST_TOLERANCE
                ):
                    continue
            trial = parent_mask.copy()
            trial[candidate] = True
            if capacity_active:
                evaluation = evaluate_site_set_capacity(matrix, trial)
            else:
                evaluation = evaluate_site_set(matrix, trial)
            gain = evaluation.scaled_coverage - base.scaled_coverage
            ranked.append((-gain, evaluation.weighted_time_s, candidate))
        ranked.sort()

        if ranked:
            added_site: Optional[str] = matrix.candidate_ids[ranked[0][2]]
            new_sites = sorted(set(parent.selected_sites) | {added_site})
        else:
            added_site = None
            new_sites = sorted(set(parent.selected_sites))
            notes.append(
                "没有可在预算与停用条件下新增的候选；增量方案与父方案站点集合相同。"
            )

        incremental = run_fixed_site_set(
            network,
            new_sites,
            siting_config,
            algorithm=algorithm,
            budget=budget,
            seed=seed,
            mode="add_one_incremental",
        )
        replan = run_siting(network, algorithm, k + 1, siting_config, budget, seed)

        diff = diff_solutions(parent, incremental)
        deltas = _coverage_deltas(parent, incremental)
        deltas.update(_diff_deltas(diff))
        deltas["candidates_evaluated"] = float(len(ranked))
        deltas["incremental_proven_optimal"] = _proven(incremental)

        replan_deltas = _coverage_deltas(parent, replan)
        deltas.update(
            {
                "replan_k": float(k + 1),
                "replan_coverage_ratio": replan_deltas["coverage_ratio_after"],
                "replan_coverage_ratio_delta": replan_deltas["coverage_ratio_delta"],
                "replan_covered_weight": replan_deltas["covered_weight_after"],
                "replan_covered_weight_delta": replan_deltas["covered_weight_delta"],
                "replan_weighted_mean_delivery_s": replan_deltas[
                    "weighted_mean_delivery_s_after"
                ],
                "replan_weighted_mean_delivery_s_delta": replan_deltas[
                    "weighted_mean_delivery_s_delta"
                ],
                "replan_weighted_service_time_s": replan_deltas[
                    "weighted_service_time_s_after"
                ],
                "replan_shared_sites_with_parent": float(
                    len(set(replan.selected_sites) & set(parent.selected_sites))
                ),
                "replan_proven_optimal": _proven(replan),
            }
        )

        notes.append(
            "增量建设：固定父方案站点集合后枚举新增候选（按新增覆盖、"
            "加权服务时间、站点ID依次判据），分配在 S∪{c} 上重算。"
        )
        if capacity_active:
            notes.append(
                "容量约束启用：候选评估在 S∪{c} 上重算容量感知分配（不是简单取覆盖并集）："
                + CAPACITY_HEURISTIC_NOTE
                + " 增量方案标注 heuristic_not_proven。"
            )
        notes.append(
            "规划重设计：K+1 从头重解，站点集合可能整体变化；两者指标分列，不合并。"
        )
        if replan.status != SolverStatus.OPTIMAL:
            notes.append(
                f"K+1 重解状态为 {_status_token(replan)}，只报告当前可行差异，不作最优性证明。"
            )
        if k + 1 > siting_config.k_max:
            notes.append(
                f"K+1={k + 1} 超过 siting_config.k_max={siting_config.k_max}，"
                "重设计结果仅供参考。"
            )

        fixed_extra: dict[str, Any] = {
            "mode": "incremental_build_vs_replan",
            "added_site": added_site,
            "incremental_sites": new_sites,
            "replan_k": k + 1,
            "replan_algorithm": str(algorithm.value),
            "replan_selected_sites": list(replan.selected_sites),
            "replan_status": _status_token(replan),
            "incremental_status": _status_token(incremental),
            "incremental_optimality": solution_proof(incremental)["optimality"],
            "replan_optimality": solution_proof(replan)["optimality"],
        }
        if capacity_active:
            fixed_extra["incremental_assignment_source"] = CAPACITY_ASSIGNMENT_SOURCE
            fixed_extra["incremental_capacity_assignment"] = CAPACITY_ASSIGNMENT_RULE
        fixed_conditions = _fixed_conditions(
            parent=parent,
            network=network,
            siting_config=siting_config,
            k=k,
            budget=budget,
            seed=seed,
            extra=fixed_extra,
        )
        return DecisionResult(
            decision_id=_decision_id(
                parent, DecisionKind.ADD_ONE, {"added": added_site, "k": k}
            ),
            kind=DecisionKind.ADD_ONE,
            parent_solution_id=parent.solution_id,
            fixed_conditions=fixed_conditions,
            solution=incremental,
            deltas=deltas,
            notes=notes,
        )

    # ------------------------------------------------------------------
    def decide_force_site(
        self,
        network: NetworkResult,
        parent: Solution,
        site_id: str,
        siting_config: SitingConfig,
    ) -> DecisionResult:
        notes = _verify_network(parent, network)
        notes.extend(_config_drift_notes(parent, siting_config))
        notes.extend(_capacity_drift_notes(parent, siting_config))

        algorithm = parent.algorithm
        k = _parent_k(parent)
        budget = _parent_budget(parent, siting_config)
        seed = _parent_seed(parent)

        matrix = build_service_matrix(network, siting_config)
        require_costs_if_budget(matrix, budget)
        if site_id not in set(matrix.candidate_ids):
            raise LowairError(
                ErrorCode.STALE_INPUT,
                f"强制站点不在当前候选集中：{site_id}",
                {"site_id": site_id},
            )
        if site_id in set(siting_config.disabled_sites):
            raise LowairError(
                ErrorCode.VALIDATION_ERROR,
                f"站点 {site_id} 在本场景中已停用，不能同时强制；"
                "如需强制，请先从 disabled_sites 中移除。",
                {"site_id": site_id},
            )

        forced = sorted(set(siting_config.forced_sites) | {site_id})
        forced_config = siting_config.model_copy(update={"forced_sites": forced})
        solution = run_siting(network, algorithm, k, forced_config, budget, seed)

        diff = diff_solutions(parent, solution)
        deltas = _coverage_deltas(parent, solution)
        deltas.update(_diff_deltas(diff))
        deltas["forced_site_already_selected"] = (
            1.0 if site_id in set(parent.selected_sites) else 0.0
        )
        deltas["proven_optimal"] = _proven(solution)

        notes.append(
            f"在同一模型上追加 x[{site_id}]=1 后重解（K={k}、预算、停用与权重不变）。"
        )
        if siting_config.capacity_enabled:
            if algorithm == SitingAlgorithm.MILP:
                notes.append(
                    "容量约束保持启用：反事实为容量 MILP 两阶段重解（追加 x[site]=1），"
                    "阶段 1/2 均含分配变量 y_ij 与容量行 Σ q_j y_ij ≤ C_i x_i；"
                    "分配只来自求解器 y_ij，不做事后重分配，最优性标注见重解 stage_status。"
                )
            else:
                notes.append(
                    f"容量约束保持启用：按父方案算法 {algorithm.value} 在追加强制站点后重解；"
                    "容量下的固定站点分配为启发式（不称最优），不做事后重分配。"
                )
        notes.append(
            "受益/受损为实算结果：新增覆盖与时间改善计入受益，失去覆盖与时间变差计入受损。"
        )
        if solution.status != SolverStatus.OPTIMAL:
            notes.append(
                f"重解状态为 {_status_token(solution)}：只报告当前可行方案差异，"
                "不作证明性结论。"
            )
        if deltas["forced_site_already_selected"] == 1.0:
            notes.append("该站点已在父方案中，差异可能为 0。")

        fixed_extra: dict[str, Any] = {
            "mode": "force_site_counterfactual",
            "forced_site": site_id,
            "forced_sites_after": forced,
            "counterfactual_algorithm": str(algorithm.value),
            "counterfactual_status": _status_token(solution),
            "counterfactual_optimality": solution_proof(solution)["optimality"],
        }
        if siting_config.capacity_enabled:
            fixed_extra["counterfactual_assignment_source"] = (
                solution.stage_status.get("assignment_source", "none")
            )
        fixed_conditions = _fixed_conditions(
            parent=parent,
            network=network,
            siting_config=siting_config,
            k=k,
            budget=budget,
            seed=seed,
            extra=fixed_extra,
        )
        return DecisionResult(
            decision_id=_decision_id(
                parent, DecisionKind.FORCE_SITE, {"site": site_id, "k": k}
            ),
            kind=DecisionKind.FORCE_SITE,
            parent_solution_id=parent.solution_id,
            fixed_conditions=fixed_conditions,
            solution=solution,
            deltas=deltas,
            notes=notes,
        )

    # ------------------------------------------------------------------
    def decide_outage(
        self,
        network: NetworkResult,
        parent: Solution,
        site_id: str,
        siting_config: SitingConfig,
        receiver_unavailable: bool = False,
    ) -> DecisionResult:
        notes = _verify_network(parent, network)
        notes.extend(_config_drift_notes(parent, siting_config))
        notes.extend(_capacity_drift_notes(parent, siting_config))

        algorithm = parent.algorithm
        k = _parent_k(parent)
        budget = _parent_budget(parent, siting_config)
        seed = _parent_seed(parent)

        if site_id not in set(parent.selected_sites):
            raise LowairError(
                ErrorCode.VALIDATION_ERROR,
                f"站点 {site_id} 不在父方案的已选集合中，无法执行停站恢复。",
                {"site_id": site_id, "parent_selected_sites": list(parent.selected_sites)},
            )

        excluded_receivers: set[str] = set()
        if receiver_unavailable:
            site = next(
                (s for s in network.candidates if s.site_id == site_id), None
            )
            if site is None:
                raise LowairError(
                    ErrorCode.STALE_INPUT,
                    f"站点 {site_id} 不在当前候选集中。",
                    {"site_id": site_id},
                )
            excluded_receivers = {
                receiver.receiver_id
                for receiver in network.receivers
                if receiver.roof_id == site.roof_id
            }

        remaining = [s for s in parent.selected_sites if s != site_id]
        # D7：故障派生配置从 forced_sites 移除故障站，并保持 disabled/excluded 排除它；
        # 其余强制站保留（无容量与容量两条路径共用同一派生配置）。
        derived_config = derive_outage_siting_config(siting_config, {site_id})
        solution = run_fixed_site_set(
            network,
            remaining,
            derived_config,
            algorithm=algorithm,
            budget=budget,
            seed=seed,
            mode="outage",
            excluded_candidate_ids={site_id},
            excluded_receiver_ids=excluded_receivers,
        )

        diff = diff_solutions(parent, solution)
        deltas = _coverage_deltas(parent, solution)
        deltas.update(_diff_deltas(diff))

        failed_cells = [
            a for a in parent.assignments if a.site_id == site_id
        ]
        after_ids = {a.cell_id for a in solution.assignments}
        recovered = [a for a in failed_cells if a.cell_id in after_ids]
        unrecoverable = [a for a in failed_cells if a.cell_id not in after_ids]
        deltas.update(
            {
                "failed_site_assigned_cell_count": float(len(failed_cells)),
                "recovered_cell_count": float(len(recovered)),
                "unrecoverable_cell_count": float(len(unrecoverable)),
                "recovered_weight": float(sum(a.weight for a in recovered)),
                "unrecoverable_weight": float(sum(a.weight for a in unrecoverable)),
                "receiver_unavailable": 1.0 if receiver_unavailable else 0.0,
                "drones_migrated": 0.0,
                "remaining_site_count": float(len(remaining)),
                "proven_optimal": _proven(solution),
            }
        )

        notes.append(
            "即时恢复：只允许其余已建站重新分配，不新增站点；"
            "故障站机队随站失效，不迁移到其他站。"
        )
        if site_id in set(siting_config.forced_sites):
            notes.append(
                f"故障站 {site_id} 已从派生配置的 forced_sites 移除并加入 disabled_sites "
                "（继续排除其发运边）；其余强制站保留。"
            )
        if siting_config.capacity_enabled:
            notes.append(
                "容量约束启用：恢复分配在其余已建站点集合上用容量感知固定集合分配重算"
                "（启发式，不称最优；逐站 Σ q_j ≤ C_i，网格整组不可拆分）；"
                "故障站容量随站失效，不新增站点、不迁移机队，不做事后重分配。"
            )
        notes.append(
            "接收屋顶整体不可用：该屋顶上的接收点全部退出服务。"
            if receiver_unavailable
            else "仅发运能力失效：接收屋顶仍然开放，只排除故障站发出的边。"
        )
        if solution.status != SolverStatus.OPTIMAL:
            notes.append(
                f"恢复分配状态为 {_status_token(solution)}：只报告当前可行结果。"
            )
        notes.append(
            "排队、超时与完成率属于仿真口径，需由 simulation 模块在同一任务集上计算；"
            "本决策只给出静态重分配结果。"
        )

        fixed_extra: dict[str, Any] = {
            "mode": "outage_immediate_recovery",
            "failed_site": site_id,
            "receiver_unavailable": bool(receiver_unavailable),
            "excluded_receivers": sorted(excluded_receivers),
            "remaining_sites": remaining,
            "drones_migrated": False,
            "resiting_allowed": False,
            "recovery_status": _status_token(solution),
            "recovery_optimality": solution_proof(solution)["optimality"],
            "failed_site_removed_from_forced": site_id
            in set(siting_config.forced_sites),
            "derived_forced_sites": list(derived_config.forced_sites),
            "derived_disabled_sites": list(derived_config.disabled_sites),
        }
        if siting_config.capacity_enabled:
            fixed_extra["recovery_assignment_source"] = CAPACITY_ASSIGNMENT_SOURCE
            fixed_extra["recovery_capacity_assignment"] = CAPACITY_ASSIGNMENT_RULE
        fixed_conditions = _fixed_conditions(
            parent=parent,
            network=network,
            siting_config=derived_config,
            k=k,
            budget=budget,
            seed=seed,
            extra=fixed_extra,
        )
        return DecisionResult(
            decision_id=_decision_id(
                parent,
                DecisionKind.OUTAGE,
                {"site": site_id, "receiver_unavailable": bool(receiver_unavailable)},
            ),
            kind=DecisionKind.OUTAGE,
            parent_solution_id=parent.solution_id,
            fixed_conditions=fixed_conditions,
            solution=solution,
            deltas=deltas,
            notes=notes,
        )
